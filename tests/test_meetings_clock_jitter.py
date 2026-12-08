"""Keeping each source on the computer's clock: real drift is corrected, the
way audio arrives never is.

Found on the Windows test machine (Dec 2026, after round two merged): the
clock keeping took ordinary delivery jitter for drift. Windows hands audio
over in steps (the microphone helper writes 1,024-sample blocks, 64 ms;
timers tick in 15.6 ms steps; WASAPI loopback gives 50 ms buffers; a helper
late now and then delivers two blocks at once), and the old rule corrected
any 20 ms move of a source's lead between two 5-second windows. On an idle
machine it resampled a microphone that had not drifted at all: 3,940
samples put in over five minutes, so what was saved was not what was heard,
and Me fell 0.12 s behind Them. A loaded Mac did the same once in two runs.

Now the drift is a trend: a robust line through each window's lead over up
to fifteen minutes, trusted only when it is clear of the scatter around it
(several standard errors and at least 20 ppm, over at least three minutes),
and the correction follows the line, never one window. These tests drive
the clock keeper with deliveries like Windows' and like CoreAudio's under
load, on a clock of their own: no real scheduling is involved, so they give
the same answer on every machine.
"""
import numpy as np
import pytest

from meetings import recorder as rec

RATE = 16000


def deliveries(seconds, ppm=0.0, block=1024, delay=(0.0, 0.010), granularity=0.015625,
               late_every=5.0, late=(0.15, 0.25), drop_at=None, seed=1):
    """When each block of a device's audio can be pulled, in seconds on the
    computer's clock: made at the device's own rate (`ppm` fast), handed over
    `block` samples at a time after a delay, rounded up to the timer's step,
    and now and then held back by a stall of `late` (the helper busy), after
    which everything waiting arrives at once. `drop_at`: a second of audio
    is lost there (never handed over). Returns (block times, block sizes)."""
    rng = np.random.default_rng(seed)
    rate = RATE * (1.0 + ppm * 1e-6)
    n = int(seconds * rate / block) + 2
    made = (np.arange(n) + 1) * block / rate
    avail = made + rng.uniform(delay[0], delay[1], n)
    if granularity:
        avail = np.ceil(avail / granularity) * granularity
    if late_every:
        s = 0.0
        while s < seconds:
            s += rng.uniform(0.5, 1.5) * late_every
            length = rng.uniform(*late)
            hit = (made >= s) & (made < s + length)
            avail[hit] = np.maximum(avail[hit], s + length)
    sizes = np.full(n, block)
    if drop_at is not None:
        sizes[(made >= drop_at) & (made < drop_at + 1.0)] = 0
    return np.maximum.accumulate(avail), sizes, rate


def run(seconds, *, tick=0.2, granularity=0.015625, load=None, read_step=0.0, read_delay=None, read_growth=None,
        seed=2, **kw):
    """The clock keeper fed as the recorder feeds it: a tick every `tick`
    (on the timer's step; `load`: (most late, chance of a 0.4 s stall) for a
    busy computer), what has arrived pulled, fixed, appended, and its lead
    noted. `read_step`: the clock read in steps of this (time.monotonic on
    Windows before Python 3.13: 15.6 ms). `read_delay`: (most, chance of a
    long one, how long): the clock read that much after the pull, as when
    the thread is put aside between the two (a test's fast clock makes a
    millisecond of that sixty). `read_growth`: (every, up to): that delay
    growing from nothing to `up to` and back every `every` seconds, as the
    work between pull and reading grows with the buffer over each chunk.
    Returns (samples put in or taken out in all,
    the last sample's place against when it was said (s), the worst such
    error after the first hour (s))."""
    avail, sizes, rate = deliveries(seconds, granularity=granularity, seed=seed, **kw)
    rng = np.random.default_rng(seed + 100)
    d = rec._Drift(0.0)
    timeline = given = made_upto = taken = 0
    at = 0
    worst = 0.0
    t = 0.0
    while t < seconds:
        t += tick
        if load:                                          # the recorder's thread kept waiting: every tick after is later
            t += rng.uniform(0.0, load[0]) + (0.4 if rng.random() < load[1] else 0.0)
        if granularity:
            t = np.ceil(t / granularity - 1e-9) * granularity
        now = t
        upto = int(np.searchsorted(avail, now, side="right"))
        n = int(sizes[at:upto].sum())
        # The device's sample index of what arrives, for the error below.
        made_upto += int((upto - at) * sizes[0]) if len(sizes) else 0
        at = max(at, upto)
        if n:
            out, k = d.fix(np.zeros(n, dtype=np.float32))
            taken += k
            timeline += len(out)
            given += n
        read = now
        if read_growth:
            read += read_growth[1] * ((now % read_growth[0]) / read_growth[0])
        if read_delay:
            read += rng.uniform(0.0, read_delay[0]) + (read_delay[2] if rng.random() < read_delay[1] else 0.0)
        if read_step:
            read = np.floor(read / read_step) * read_step
        d.note(timeline / RATE - read, read)
        if given and now > 3600.0:
            said = made_upto / rate                       # when the last sample handed over was made
            worst = max(worst, abs(timeline / RATE - said - (made_upto - given) / RATE))
    said = made_upto / rate
    return taken, timeline / RATE - said - (made_upto - given) / RATE, worst


WINDOWS = dict(block=1024, delay=(0.0, 0.010), granularity=0.015625, late_every=3.0, late=(0.1, 0.3),
               load=(0.016, 0.0), read_step=0.015625)
# The unit tests' own conditions on Windows: the source counts what is due
# at its pull, the clock is read after it, and on a clock running 60 times
# fast a millisecond of the thread put aside is 60 ms (a timer step, 0.94 s).
WINDOWS_FAST_CLOCK = dict(block=16, delay=(0.0, 0.0), granularity=0.0, late_every=0.0,
                          read_delay=(0.06, 0.03, 0.94), read_growth=(21.0, 0.06))
WASAPI = dict(block=800, delay=(0.0, 0.020), granularity=0.015625, late_every=4.0, late=(0.1, 0.3))
COREAUDIO_LOADED = dict(block=512, delay=(0.0, 0.040), granularity=0.0, late_every=3.0, late=(0.2, 0.6),
                        load=(0.08, 0.02))


@pytest.mark.parametrize("pattern", [WINDOWS, WASAPI, COREAUDIO_LOADED, WINDOWS_FAST_CLOCK],
                         ids=["windows", "wasapi", "coreaudio-loaded", "windows-fast-clock"])
def test_jitter_alone_never_moves_a_sample(pattern):
    taken, error, _ = run(2 * 3600, ppm=0.0, **pattern)
    assert taken == 0, f"{taken} samples put in or taken out of a device that kept time"
    assert abs(error) < 1e-6


@pytest.mark.parametrize("ppm", [100.0, -150.0, 600.0])
@pytest.mark.parametrize("pattern", [WINDOWS, COREAUDIO_LOADED, WINDOWS_FAST_CLOCK],
                         ids=["windows", "coreaudio-loaded", "windows-fast-clock"])
def test_real_drift_is_corrected_through_the_jitter(pattern, ppm):
    taken, error, worst = run(3 * 3600, ppm=ppm, **pattern)
    drift = ppm * 1e-6 * 3 * 3600
    assert abs(error) < 0.04, f"the last sample {error * 1000:+.0f} ms off (left alone: {drift * 1000:+.0f} ms)"
    assert worst < 0.07, f"{worst * 1000:.0f} ms off at worst after the first hour"
    assert taken * np.sign(ppm) < 0, "a fast device has samples taken out, a slow one put in"


def test_a_second_lost_at_once_is_not_made_up_for():
    taken, error, _ = run(3600, ppm=0.0, drop_at=1800.0, **WINDOWS)
    assert taken == 0, f"{taken} samples put in for a second the device lost"
