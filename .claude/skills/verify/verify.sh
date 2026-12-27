#!/bin/bash
# Waffler's checks, run side by side. See SKILL.md.
#   verify.sh quick | tests | meetings | all
# Everything uses throwaway data folders; a running Waffler is not touched.
set -u
MODE="${1:-all}"
case "$MODE" in quick|tests|meetings|all) ;; *) echo "usage: verify.sh quick|tests|meetings|all"; exit 2 ;; esac
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
cd "$ROOT" || exit 2

# A worktree has no venv of its own: use the main checkout's.
MAIN="$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")"
PY="${WAFFLER_PYTHON:-}"
for p in "$ROOT/venv/bin/python" "$MAIN/venv/bin/python" "$ROOT/venv/Scripts/python.exe" "$MAIN/venv/Scripts/python.exe"; do [ -z "$PY" ] && [ -x "$p" ] && PY="$p"; done
[ -n "$PY" ] || { echo "No venv found: set WAFFLER_PYTHON"; exit 2; }

OUT="$(mktemp -d "${TMPDIR:-/tmp}/waffler-verify.XXXXXX")"
export PYTHONDONTWRITEBYTECODE=1 WAFFLER_DATA_DIR="$OUT/data"
mkdir -p "$WAFFLER_DATA_DIR"
# The wall clock runs on while a Mac sleeps and the monotonic one does not.
asleep() { "$PY" -c 'import time; print(int(time.time() - time.monotonic()))'; }
SLEPT_BEFORE="$(asleep)"
NAMES=(); PIDS=()
run() {  # name command...
  local name="$1"; shift
  ( s=$SECONDS; "$@" >"$OUT/$name.log" 2>&1; code=$?; echo "$((SECONDS - s))" >"$OUT/$name.secs"; exit $code ) &
  NAMES+=("$name"); PIDS+=($!)
}
undefined_names() {
  local raw; raw="$("$PY" -m pyflakes src/*.py src/meetings/*.py app.py)"
  # 0 or 1 is pyflakes' own answer; "No module named" is not a clean result.
  [ -n "$raw" ] || "$PY" -m pyflakes --version >/dev/null || return 1
  ! grep "undefined name" <<<"$raw" | grep -vE "overlay_process_windows|windows_hotkey|wintypes"
}
tests_part() { PYTHONPATH=src "$PY" -m pytest $("$PY" scripts/test_part.py "$1" 4) -q -p no:cacheprovider; }

run loads "$PY" app.py --load-check
run names undefined_names
run docs "$PY" scripts/check_doc_drift.py
if [ "$MODE" = tests ] || [ "$MODE" = all ]; then
  for i in 1 2 3 4; do run "tests-$i" tests_part "$i"; done
fi
if [ "$MODE" = meetings ] || [ "$MODE" = all ]; then
  # Made once, before the three parts share it.
  "$PY" scripts/e2e/make_audio.py "$("$PY" -c 'import tempfile; print(tempfile.gettempdir())')/waffler-e2e-audio" >/dev/null || exit 2
  mkdir -p "$OUT"/meeting "$OUT"/meeting-quit "$OUT"/meeting-kill
  run meeting "$PY" scripts/e2e_meeting_check.py --only meeting --run-dir "$OUT/meeting"
  run meeting-quit "$PY" scripts/e2e_meeting_check.py --only quit --run-dir "$OUT/meeting-quit"
  run meeting-kill "$PY" scripts/e2e_meeting_check.py --only kill --run-dir "$OUT/meeting-kill"
fi

FAILED=0
for i in "${!PIDS[@]}"; do
  n="${NAMES[$i]}"
  if wait "${PIDS[$i]}"; then r=PASS; else r=FAIL; FAILED=1; fi
  echo "$r  $n  $(cat "$OUT/$n.secs")s  $(grep -v '^[[:space:]]*$' "$OUT/$n.log" | tail -1 | cut -c1-120)"
done
# A check that could not run is not a pass.
grep -h "skipped: no" "$OUT"/meeting*.log 2>/dev/null | sed 's/^ *PASS/NOT RUN/'
if [ "$FAILED" = 1 ]; then grep -hE "^FAILED|^ERROR|^  FAIL" "$OUT"/*.log; fi
echo "Logs and page pictures: $OUT"
SLEPT=$(( $(asleep) - SLEPT_BEFORE ))
if [ "$SLEPT" -gt 2 ]; then
  echo "NOT RELIABLE: the computer slept for ${SLEPT}s during this run (lid closed?). Run it again awake."
  exit 3
fi
exit $FAILED
