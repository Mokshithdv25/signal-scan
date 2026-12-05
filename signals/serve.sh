#!/bin/sh
# Open the signal report with an editable mock portfolio. Stays running until you press Ctrl+C.
set -e
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ] || [ ! -f out/report.html ]; then
  echo "Run signals/run.sh once first, so there is a report to show."
  exit 1
fi
exec .venv/bin/python serve.py --open "$@"
