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
  --uppdatera   uppdatera appens Python-paket och starta sedan appen
  --reparera    installera om det som saknas och starta sedan appen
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
    --uppdatera)
        update=1
        ;;
    --reparera)
        repair=1
        ;;
    "")
        ;;
    *)
        echo "Okänd flagga: $1" >&2
        echo "Kör ./topplistor_sv_gui.sh --help för att se alla flaggor." >&2
        exit 2
        ;;
esac


# Finns miljön startar appen direkt, utan att vänta på någon kontroll.
# Webbläsaren kontrolleras i appen, i bakgrunden. Saknas paketen startar
# appen om skriptet med --reparera.
if [[ -z ${update-} && -z ${repair-} && -x .venv/bin/python ]]; then
    exec .venv/bin/python topplistor_sv_gui.py
fi

if ! python3 -c "import gi; gi.require_version('Gtk', '4.0'); gi.require_version('Adw', '1')" 2>/dev/null; then
    echo "GTK 4 och libadwaita för Python saknas. Installera dem först:"
    echo "  Fedora:        sudo dnf install python3-gobject gtk4 libadwaita"
    echo "  Debian/Ubuntu: sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1"
    echo "  Arch:          sudo pacman -S python-gobject gtk4 libadwaita"
    # Startad från programmenyn syns ingen terminal, så säg till med en notis också.
    if [[ ! -t 1 ]]; then
        notify-send -i dialog-error "Topplistor SV kunde inte starta" \
            "GTK 4 och libadwaita för Python saknas. Kör ./topplistor_sv_gui.sh i en terminal för att se hur du installerar dem." \
            2>/dev/null || true
    fi
    exit 1
fi

# Uppdatera i appen startar om den med --uppdatera. Går uppdateringen inte
# startar appen ändå, med paketen du har.
if [[ ${update-} ]]; then
    status=0
    python3 topplistor_sv_setup.py --uppdatera || status=$?
    [[ $status == 3 ]] && exit 0  # appen är fortfarande öppen
fi

# Första gången installeras allt som behövs, i ett fönster som visar förloppet.
# Finns allt redan avslutas det direkt utan att visa något.
status=0
python3 topplistor_sv_setup.py || status=$?
case $status in
    0) ;;
    3) exit 0 ;;  # installationen pågår redan i ett annat fönster
    *) exit "$status" ;;
esac

exec env TOPPLISTOR_SV_REPARERAD=1 .venv/bin/python topplistor_sv_gui.py
