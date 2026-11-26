#!/usr/bin/env bash
# Startar det grafiska gränssnittet för synken (GTK 4 och libadwaita).
# Kör med --help för att se alla flaggor.
#
# Första gången installeras allt som behövs automatiskt, precis som med
# topplistor_sv.sh.

set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")"

APP_ID=io.github.darkvinge.TopplistorSV
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
DESKTOP="$DATA/applications/$APP_ID.desktop"
ICON="$DATA/icons/hicolor/scalable/apps/$APP_ID.svg"

usage() {
    cat <<USAGE
Användning: ./topplistor_sv_gui.sh [flagga]

Startar Topplistor SV, appen som synkar veckans topplistor från Sveriges Radio och
Sverigetopplistan till spellistor på YouTube Music. Utan flagga startas appen.

Flaggor:
  --install     lägg till Topplistor SV bland dina program, med ikon
  --uninstall   ta bort Topplistor SV från dina program igen
  -h, --help    visa den här hjälpen

Allt annat, som listor, radioordning och Välj själv, ställer du in i appen.
Samma inställningar används av topplistor_sv.sh (se dess --help).
USAGE
}
if (($# > 1)); then
    echo "Ange högst en flagga. Kör ./topplistor_sv_gui.sh --help för att se alla." >&2
    exit 2
fi

case "${1-}" in
    -h|--help)
        usage
        exit
        ;;
    --install)
        mkdir -p "$(dirname "$DESKTOP")" "$(dirname "$ICON")"
        cp topplistor_sv.svg "$ICON"
        cat > "$DESKTOP" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Topplistor SV
Comment=Synka veckans topplistor till YouTube Music
Exec="$PWD/topplistor_sv_gui.sh"
Icon=$APP_ID
Terminal=false
Categories=AudioVideo;Audio;
Keywords=Svensktoppen;Sverigetopplistan;topplista;YouTube;Music;spellista;
StartupNotify=true
DESKTOP
        gtk-update-icon-cache -q -t "$DATA/icons/hicolor" 2>/dev/null || true
        update-desktop-database -q "$DATA/applications" 2>/dev/null || true
        echo "Topplistor SV finns nu bland dina program."
        exit
        ;;
    --uninstall)
        rm -f "$DESKTOP" "$ICON"
        echo "Topplistor SV är borttagen från dina program."
        exit
        ;;
    "")
        ;;
    *)
        echo "Okänd flagga: $1" >&2
        echo "Kör ./topplistor_sv_gui.sh --help för att se alla flaggor." >&2
        exit 2
        ;;
esac


if ! python3 -c "import gi; gi.require_version('Gtk', '4.0'); gi.require_version('Adw', '1')" 2>/dev/null; then
    echo "GTK 4 och libadwaita för Python saknas. Installera dem först:"
    echo "  Fedora:        sudo dnf install python3-gobject gtk4 libadwaita"
    echo "  Debian/Ubuntu: sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1"
    echo "  Arch:          sudo pacman -S python-gobject gtk4 libadwaita"
    exit 1
fi

VENV=.venv

# Appen behöver systemets GTK-bindningar, så miljön skapas med systemets paket synliga.
if ! "$VENV/bin/python" -c "import gi, ytmusicapi, requests, playwright" 2>/dev/null; then
    echo "Installerar det som behövs (bara första gången)..."
    rm -rf "$VENV"
    python3 -m venv --system-site-packages "$VENV"
    "$VENV/bin/pip" install --quiet --upgrade pip
    "$VENV/bin/pip" install --quiet -r requirements.txt
fi

# Gör ingenting om webbläsaren redan är nedladdad.
"$VENV/bin/playwright" install chromium

exec "$VENV/bin/python" topplistor_sv_gui.py
