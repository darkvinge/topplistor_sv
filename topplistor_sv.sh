#!/usr/bin/env bash
# topplistor_sv: synkar veckans topplistor (Svensktoppen från Sveriges Radio och
# Singlar, Svenskt Topp-20 och Heatseeker från Sverigetopplistan) till varsin
# spellista på YouTube Music. Kör med --help för att se alla flaggor.
#
# Första gången installeras allt som behövs automatiskt.

set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")"

VENV=.venv

if ! "$VENV/bin/python" -c "import ytmusicapi, requests, playwright" 2>/dev/null; then
    echo "Installerar det som behövs (bara första gången)..."
    rm -rf "$VENV"
    # Med systemets paket synliga kan topplistor_sv_gui.sh använda samma miljö.
    python3 -m venv --system-site-packages "$VENV"
    "$VENV/bin/pip" install --quiet --upgrade pip
    "$VENV/bin/pip" install --quiet -r requirements.txt
fi

# Gör ingenting om webbläsaren redan är nedladdad.
"$VENV/bin/playwright" install chromium

exec "$VENV/bin/python" topplistor_sv.py "$@"
