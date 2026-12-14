#!/bin/sh
# Export the rendered chat page and run the shared M7 page behavior tests.
set -eu

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
cd "$REPO"

if [ -x "$REPO/.venv/bin/python" ]; then
  PYTHON="$REPO/.venv/bin/python"
elif command -v python >/dev/null 2>&1; then
  PYTHON=python
else
  PYTHON=python3
fi

PYTHONPATH="$REPO/src${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON" -c \
  "import sys; from debug_agent.web.chat_page import render; sys.stdout.write(render('/agent'))" \
  > "$HERE/page.html"

exec node --test "$HERE/"
