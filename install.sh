#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
python_bin=${PYTHON:-python3}
"$python_bin" -c 'import sys; sys.exit("Python 3.12 or later is required") if sys.version_info < (3,12) else None'
"$python_bin" -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m playwright install chromium
chmod +x lastfm-clean
if [ ! -e .env ]; then
    cp .env.example .env
    echo 'Fill in LASTFM_USERNAME and LASTFM_API_KEY in .env.'
fi
echo 'Run ./lastfm-clean for interactive cleanup or ./lastfm-clean --dry-run for a report only.'
