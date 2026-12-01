"""The meeting's microphone, in a process of its own.

Started by src/meetings/recorder.py (MicSource) as `<app> --meeting-mic
[device]`. It opens the microphone and writes what it hears to stdout as
16-bit mono PCM; the first line on stderr is `ready <sample rate>`. It stops
when its stdin closes (the app closes it, or the app has gone). When the
device stops giving sound (AirPods put away, a microphone unplugged, the
Mac asleep) it says `error device lost` and exits, so the app notices at
once and opens the microphone again.

Why a process: dictation keeps its own microphone stream in the app, and two
streams opened and closed in one process at the same moment (a meeting
toggled while a dictation starts) left dictation's stream dead. Two processes
are how two apps share a microphone every day.
"""
import sys
import threading
import time

# A stream that has called back nothing for this long has lost its device.
SILENT_S = 2.0


def main() -> int:
    import sounddevice as sd
    args = sys.argv[sys.argv.index("--meeting-mic") + 1:]
    device = args[0] if args and args[0] else None
    if device is not None and device.lstrip("-").isdigit():
        device = int(device)
    out = sys.stdout.buffer

    heard = {"at": time.monotonic()}

    def callback(indata, frames, time_info, status):  # noqa: ARG001
        heard["at"] = time.monotonic()
        try:
            out.write(bytes(indata))
            out.flush()
        except (BrokenPipeError, ValueError, OSError):
            raise sd.CallbackAbort from None

    rate = 16000
    try:
        stream = sd.RawInputStream(samplerate=rate, channels=1, dtype="int16",
                                   device=device, callback=callback, blocksize=1024)
    except Exception:
        rate = int(sd.query_devices(device, "input")["default_samplerate"])
        stream = sd.RawInputStream(samplerate=rate, channels=1, dtype="int16",
                                   device=device, callback=callback, blocksize=1024)
    heard["at"] = time.monotonic()
    stream.start()
    sys.stderr.write(f"ready {rate}\n")
    sys.stderr.flush()
    closed = threading.Event()

    def wait_for_app():
        try:
            sys.stdin.buffer.read()        # until the app closes our stdin
        except (OSError, ValueError):
            pass
        closed.set()
    threading.Thread(target=wait_for_app, daemon=True).start()
    code = 0
    try:
        while not closed.wait(0.25):
            if time.monotonic() - heard["at"] > SILENT_S or not getattr(stream, "active", True):
                sys.stderr.write("error device lost\n")
                sys.stderr.flush()
                code = 3
                break
    except KeyboardInterrupt:
        pass
    try:
        stream.stop()
        stream.close()
    except Exception:
        pass
    return code
