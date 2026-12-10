"""Fetch the voice model Waffler's meetings use to recognise people: one command.

NOT run by Waffler, by the build or by the tests. Waffler itself fetches the
same file, from the same pinned address with the same checks, the first time
the person turns on "Recognise people by voice" (src/meetings/voice_download.py).
This script is for a developer's own computer:

  python scripts/fetch_voice_model.py                # fetch, check, install
  python scripts/fetch_voice_model.py --check        # is it installed, and does it work here?
  python scripts/fetch_voice_model.py --notice       # the text for THIRD-PARTY-NOTICES
  python scripts/fetch_voice_model.py --first-fetch  # only for a new model with no digest pinned yet

The model: WeSpeaker ResNet34-LM, trained on VoxCeleb, exported to ONNX by
the WeSpeaker project (26,530,309 bytes). Licence: Creative Commons
Attribution 4.0 (commercial use and redistribution allowed, with credit):
NOTICE below, also written beside the model.

Pinned (10 Dec 2026, when the owner said yes to it): commit REVISION of the
Hugging Face repository (read from the repository's own listing; `main` was at
that commit), the file's size (EXPECTED_SIZE) and its SHA-256
(EXPECTED_SHA256, the repository's own LFS digest, checked on the download).
src/meetings/voices.py pins the same (MODEL_SHA256, MODEL_BYTES, MODEL_URL);
tests/test_voice_model.py checks the two agree.

Where it goes: Waffler's models folder, <data folder>/models/voice/
(src/meetings/voices.py model_path; WAFFLER_DATA_DIR moves the data
folder). Waffler uses it only while "Recognise people by voice" is on; it
runs with onnxruntime when installed, else with numpy alone
(src/meetings/onnx_lite.py, the app's way).

Checks, in order: the URL is the pinned one; the download is no larger
than MAX_BYTES; its size is EXPECTED_SIZE and its SHA-256 EXPECTED_SHA256.
Finally the model must load and pass voices' self-test. Only then is it
moved into place (one rename, so a half-written file is never used).
Nothing is sent anywhere but the request for the file.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

REPO = "https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM"
REVISION = "f0c48c298fd835726c27956a5d617bad7115627e"     # the commit that uploaded the file (2024-05-06)
URL = f"{REPO}/resolve/{REVISION}/voxceleb_resnet34_LM.onnx"
PLACEHOLDER = "PIN-ME-AFTER-THE-FIRST-FETCH"
EXPECTED_SHA256 = "7bb2f06e9df17cdf1ef14ee8a15ab08ed28e8d0ef5054ee135741560df2ec068"
EXPECTED_SIZE = 26_530_309
MAX_BYTES = 60 * 1024 * 1024
TIMEOUT_S = 60

NOTICE = f"""\
WeSpeaker ResNet34-LM speaker model (voxceleb_resnet34_LM.onnx)
Fetched into Waffler's data folder (models/voice/) only after the user turns
on "Recognise people by voice"; used by src/meetings/voices.py to tell
speakers apart and recognise people the user has named. Not modified.
Made by the WeSpeaker project (https://github.com/wenet-e2e/wespeaker),
trained on the VoxCeleb datasets; source: {REPO}
(commit {REVISION}, {EXPECTED_SIZE} bytes, SHA-256 {EXPECTED_SHA256}).
Licence: Creative Commons Attribution 4.0 International (CC BY 4.0),
https://creativecommons.org/licenses/by/4.0/ . Waffler's own code that runs
it (src/meetings/onnx_lite.py, voices.py) is Waffler's, not WeSpeaker's."""


def destination() -> Path:
    from src.meetings import voices
    return voices.model_path()


def _open(url: str):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "Waffler-model-fetch"})
    return urllib.request.urlopen(req, timeout=TIMEOUT_S)  # noqa: S310 - the pinned https URL only


def fetch(first_fetch: bool = False, opener=_open, out=print) -> Path:
    """Fetch, check and install the model. Returns where it went. Raises
    SystemExit with a sentence for anything wrong (nothing is installed)."""
    if not URL.startswith("https://huggingface.co/Wespeaker/"):
        raise SystemExit("The model URL is not the pinned one.")
    pinned = EXPECTED_SHA256 != PLACEHOLDER
    if not pinned and not first_fetch:
        raise SystemExit("No SHA-256 is pinned for the model yet. Run with --first-fetch once (it prints the "
                         "digest), then pin it in scripts/fetch_voice_model.py (EXPECTED_SHA256) and "
                         "src/meetings/voices.py (MODEL_SHA256).")
    dest = destination()
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".fetch-", suffix=".onnx", dir=str(dest.parent))
    tmp = Path(tmp_name)
    try:
        h, size = hashlib.sha256(), 0
        with os.fdopen(fd, "wb") as f, opener(URL) as resp:
            while True:
                block = resp.read(1 << 20)
                if not block:
                    break
                size += len(block)
                if size > MAX_BYTES:
                    raise SystemExit(f"The download is larger than {MAX_BYTES} bytes: stopped.")
                h.update(block)
                f.write(block)
            f.flush()
            os.fsync(f.fileno())
        digest = h.hexdigest()
        if pinned and size != EXPECTED_SIZE:
            raise SystemExit(f"The download is {size} bytes, not the pinned {EXPECTED_SIZE}: not installed.")
        if pinned and digest != EXPECTED_SHA256:
            raise SystemExit(f"The file's SHA-256 ({digest}) is not the pinned one: not installed.")
        from src.meetings import voices
        try:
            # The digest just taken: the pinned one, or on a first fetch the
            # one about to be printed for pinning (voices refuses a model
            # whose digest is not pinned).
            voices.load_model(tmp, expected_sha256=digest)
        except Exception as e:  # noqa: BLE001
            raise SystemExit(f"The file does not work as a voice model here ({type(e).__name__}: {e}).") from None
        tmp.replace(dest)
        dest.with_name(dest.stem + ".NOTICE.txt").write_text(NOTICE + "\n", encoding="utf-8")
        out(f"Installed {dest.name} ({size} bytes) in {dest.parent}")
        out(f"SHA-256 {digest}")
        if not pinned:
            out("Pin this digest: EXPECTED_SHA256 in scripts/fetch_voice_model.py and MODEL_SHA256 in "
                "src/meetings/voices.py (and REVISION to the commit it came from).")
        return dest
    finally:
        tmp.unlink(missing_ok=True)


def check(out=print) -> bool:
    from src.meetings import voices
    emb = voices.default_embedder()
    s = voices.backend_status()
    out(f"backend {s['backend']}, engine {s['engine'] or '-'}, kind {s['kind']}"
        + (f", problem: {s['problem']}" if s["problem"] else ""))
    return emb.name != voices.SpectralEmbedder.name


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--first-fetch", action="store_true", help="only for a model with no SHA-256 pinned yet")
    p.add_argument("--check", action="store_true", help="is the model installed and working")
    p.add_argument("--notice", action="store_true", help="print the THIRD-PARTY-NOTICES text")
    a = p.parse_args(argv)
    if a.notice:
        print(NOTICE)
        return 0
    if a.check:
        return 0 if check() else 1
    fetch(first_fetch=a.first_fetch)
    return 0


if __name__ == "__main__":
    sys.exit(main())
