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
    """0 when the app closed stdin, 3 when the device went away, 2 when no
    microphone could be opened. Each failure is one "error ..." line on
    stderr, never an exception: in the built Windows app an exception that
    escapes shows a box and waits for someone to close it, and MicSource
    would wait for "ready" until it gives up."""
    try:
        return _main()
    except _Unopened as e:
        sys.stderr.write(f"error {e}\n")
        sys.stderr.flush()
        return 2


class _Unopened(Exception):
    """No microphone could be opened: the chosen one gone, none at all."""

    def __init__(self, cause: BaseException):
        super().__init__(" ".join(str(cause).split()) or type(cause).__name__)


def _main() -> int:
    try:
        import sounddevice as sd
    except Exception as e:  # noqa: BLE001 - PortAudio missing from the build
        raise _Unopened(e) from e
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
        try:
            stream = sd.RawInputStream(samplerate=rate, channels=1, dtype="int16",
                                       device=device, callback=callback, blocksize=1024)
        except Exception:
            rate = int(sd.query_devices(device, "input")["default_samplerate"])
            stream = sd.RawInputStream(samplerate=rate, channels=1, dtype="int16",
                                       device=device, callback=callback, blocksize=1024)
        heard["at"] = time.monotonic()
        stream.start()
    except Exception as e:  # noqa: BLE001 - no such device, none at all, or it would not start
        raise _Unopened(e) from e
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
