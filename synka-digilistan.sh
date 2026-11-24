#!/usr/bin/env bash
# Synkar senaste Digilistan och/eller Svensktoppen från Sveriges Radio till
# spellistorna "Digilistan" och "Svensktoppen" på YouTube Music.
# Det här är det enda skriptet du behöver köra.
#
# Första gången installeras allt som behövs automatiskt.
#
# Flaggor:
#   --digilistan          synka Digilistan (standard)
#   --svensktoppen        synka Svensktoppen i stället för Digilistan
#   --alla                synka både Digilistan och Svensktoppen
#   --dry-run             visa låtar och sökträffar utan att ändra spellistan
#   -i, --valj            välj själv bland sökträffarna för låtar under 100 %
#                         matchning (valen sparas och används automatiskt nästa gång)
#   --glom-val            glöm alla sparade val
#   -f, --force           uppdatera spellistan även om den redan har veckans lista
#   -r, --radioordning    samma ordning som i radio, med ettan sist
#
# Varje flagga kan stängas av med --no-..., t.ex. --no-radioordning.
#
# Inställningar:
#   --spara               spara flaggorna i kommandot som standard och kör sedan
#   --visa-installningar  visa sparade inställningar
#   --rensa-installningar ta bort alla sparade inställningar

set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")"

VENV=.venv

if ! "$VENV/bin/python" -c "import ytmusicapi, requests, playwright" 2>/dev/null; then
    echo "Installerar det som behövs (bara första gången)..."
    rm -rf "$VENV"
    # Med systemets paket synliga kan digilistan-gui.sh använda samma miljö.
    python3 -m venv --system-site-packages "$VENV"
    "$VENV/bin/pip" install --quiet --upgrade pip
    "$VENV/bin/pip" install --quiet -r requirements.txt
fi

# Gör ingenting om webbläsaren redan är nedladdad.
"$VENV/bin/playwright" install chromium

exec "$VENV/bin/python" digilistan.py "$@"
