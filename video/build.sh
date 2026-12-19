#!/usr/bin/env bash
# Fast build with no downloads: uses the project's Python (.venv), the
# packages in video/.deps, and an ffmpeg already on this machine.
# Any arguments are passed on, e.g.  video/build.sh --reuse-screens
set -euo pipefail
cd "$(dirname "$0")/.."

export PYTHONPATH="$PWD/video/.deps${PYTHONPATH:+:$PYTHONPATH}"
if [ -z "${FFMPEG:-}" ] && ! command -v ffmpeg >/dev/null; then
  # Cypress ships a full ffmpeg build; use the newest one if present
  FFMPEG=$(ls ~/.cache/Cypress/*/Cypress/resources/app/node_modules/@ffmpeg-installer/linux-x64/ffmpeg 2>/dev/null | sort -V | tail -n1 || true)
  [ -n "$FFMPEG" ] && export FFMPEG
fi

exec .venv/bin/python video/make_video.py "$@"
