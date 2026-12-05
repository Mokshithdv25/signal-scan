#!/bin/sh
# Keep the report current in the background:  auto.sh on | off | status | now
set -e
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  echo "Run signals/run.sh once first; it sets up Python and builds the first report."
  exit 1
fi
exec .venv/bin/python auto.py "$@"
