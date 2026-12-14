#!/usr/bin/env python3
"""Grafiskt gränssnitt (GTK 4 och libadwaita) för topplistor_sv, som synkar
veckans topplistor till YouTube Music. Själva synken görs av topplistor_sv.py."""

import argparse
import os
import queue
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, GObject, Gtk  # noqa: E402
import requests  # noqa: E402

try:
    import topplistor_sv as dl  # noqa: E402
except ImportError:
    # Appen startas direkt, utan att installationen kontrolleras först. Saknas
    # paketen eller är de trasiga får installationsfönstret laga dem, och
    # startar sedan appen igen. Bara en gång, så att det inte blir en loop.
    if __name__ != "__main__" or os.environ.get("TOPPLISTOR_SV_REPARERAD"):
        raise
    _launcher = str(Path(__file__).resolve().with_name("topplistor_sv_gui.sh"))
    os.execv(_launcher, [_launcher, "--reparera"])

APP_ID = dl.APP_ID
VERSION = "1.0"
# Inställningar som sparas i installningar.json, precis som med --spara.
# Tvinga och provkörning gäller bara en körning i taget.
SAVED_KEYS = ("listor", "radioordning", "valj", "direkt", "singlar_topp", "samlad", "nya",
              "jul")
# Den samlade spellistan, i samma form som en lista så att samma kod kan spela den.
# Flikar som samlar låtar från listorna du synkar. key är reglaget som slår på
# dem, och spellistan har samma namn som name.
COLLECTIONS = [
    {"key": "samlad", "name": dl.COMBINED, "tab": "Samlat", "title": "Alla listor samlat",
     "only_new": False, "update": dl.update_combined,
     "subtitle": "{n} låtar från {names}, utan dubbletter",
     "empty": "Synka listorna först, så samlas deras låtar här."},
    {"key": "nya", "name": dl.NEW, "tab": "Nya", "title": "Veckans nya",
     "only_new": True, "update": dl.update_new,
     "subtitle": "{n} nya låtar sedan förra veckan från {names}",
     "empty": "Inga nya låtar sedan förra veckan på listorna du synkar."},
    {"key": "jul", "name": dl.CHRISTMAS, "tab": "Jul", "title": "Jullåtar",
     "only_new": False, "christmas": True, "update": dl.update_christmas,
     "subtitle": "{n} jullåtar från {names}, utan dubbletter",
     "empty": "Inga jullåtar här än. Välj Hoppa över tillfälligt → Över julen i en "
              "jullåts meny, så hamnar den här i stället för i de andra spellistorna."},
]


def in_season(collection):
    """Jullåtarna visas bara november till januari, se dl.christmas_season."""
    return not collection.get("christmas") or dl.christmas_season()


# Fliken med låtarna att granska från alla listor, se show_review.
REVIEW = "Att granska"
# Listorna efter namn, som flikarna heter.
CHARTS_BY_NAME = {chart["name"]: chart for chart in dl.CHARTS.values()}

# Höjden på listan med träffar i valrutan: drygt fem rader, så att en halv
# sjätte rad visar att det går att rulla.
LIST_HEIGHT = 310

CSS = """
.position {
  font-weight: 800;
  font-feature-settings: "tnum";
  min-width: 1.8em;
}
.move {
  font-size: 0.8em;
  font-weight: 800;
  font-feature-settings: "tnum";
  min-width: 2.6em;
}
.move.up { color: var(--success-color); }
.move.down { color: var(--error-color); }
.move.new { color: var(--accent-color); }
.move.back { color: var(--accent-color); opacity: 0.75; }
.badge {
  font-size: 0.8em;
  font-weight: 700;
  font-feature-settings: "tnum";
  padding: 3px 9px;
  border-radius: 999px;
  background: color-mix(in srgb, currentColor 10%, transparent);
}
.badge.exact { color: var(--success-color); }
.badge.warning { color: var(--warning-color); }
.badge.missing { color: var(--error-color); }
.badge.chosen { color: var(--accent-color); }
.skipped-row { opacity: 0.5; }
.chip, .chip-count { min-height: 26px; padding: 0 10px; font-weight: normal; box-shadow: none;
  background: color-mix(in srgb, currentColor 7%, transparent); }
.chip { border-radius: 999px; }
.chip:checked, .chip-count { color: var(--accent-color); font-weight: 600;
  background: color-mix(in srgb, var(--accent-bg-color) 16%, transparent); }
.chip:checked:hover, .chip-count:hover {
  background: color-mix(in srgb, var(--accent-bg-color) 24%, transparent); }
.chip-count { border-radius: 0 999px 999px 0; padding: 0 8px; }
.linked .chip { border-radius: 999px 0 0 999px; }

.thumb { border-radius: 6px; background: color-mix(in srgb, currentColor 8%, transparent); }
.gap-row { min-height: 0; padding: 1px 0; }
.gap-row .gap-dots { color: var(--error-color); font-weight: 900; letter-spacing: 1px;
                     min-width: 1.8em; }
.gap-row .gap-count { color: var(--error-color); font-size: 0.8em; font-weight: 700; }
.choice-list { border-radius: 12px; }
.choice-list > scrolledwindow { border-radius: 12px; }
.chart-title { font-size: 2em; font-weight: 800; }
.note { padding: 10px 14px; }
"""


class Cancelled(Exception):
    """Användaren avbröt synken."""


def on_main(func, *args):
    """Kör func i GTK:s tråd. Allt som rör gränssnittet måste göras där."""
    def call():
        func(*args)
        return GLib.SOURCE_REMOVE
    GLib.idle_add(call)


class GuiReporter:
    """Samma metoder som dl.ConsoleReporter, men anropas från synktråden och
    skickar vidare till fönstret."""

    def __init__(self, win):
        self.win = win
        self.cancelled = threading.Event()
        self.answers = queue.Queue()

    def cancel(self):
        self.cancelled.set()
        self.answers.put(("cancel", None))

    def check(self):
        if self.cancelled.is_set():
            raise Cancelled

    def message(self, text):
        on_main(self.win.on_message, text)

    def warn(self, text):
        # Står kvar på listans sida, och syns som notis även om du tittar på
        # en annan lista.
        on_main(self.win.on_message, text)
        on_main(self.win.toast, "Varning: " + text.split(". ")[0] + ".")

    def chart_started(self, name):
        self.check()
        on_main(self.win.on_chart_started, name)

    def chart_fetched(self, name, date, tracks, changes):
        on_main(self.win.on_chart_fetched, name, date, list(tracks), changes)

    def chart_stats(self, name, stats):
        on_main(self.win.on_chart_stats, name, stats)

    def begin_tracks(self, total):
        on_main(self.win.on_begin_tracks, total)

    def track(self, pos, artist, title, *, saved=None, result=None, score=0, pending=False,
              blocked=None):
        self.check()
        video = (result or {}).get("videoId") or (saved or {}).get("videoId")
        if blocked:
            state = ("blocked", blocked)
        elif saved:
            state = (("skipped", saved.get("until")) if saved.get("skip")
                     else ("chosen", saved["match"]))
        elif result is None:
            state = ("missing", None)
        elif pending:
            state = ("pending", dl.describe(result))
        else:
            state = ("found", dl.describe(result))
        on_main(self.win.on_track, pos, artist, title, state, score, video)

    def choose(self, pos, artist, title, scored, search):
        while True:
            on_main(self.win.ask_choice, pos, artist, title,
                    candidates(scored), self.answers)
            kind, value = self.answers.get()
            if kind == "cancel":
                raise Cancelled
            if kind == "pick":
                answer = (*scored[value], True)
                break
            if kind == "skip":
                # Utan träffar hoppas låten bara över den här gången.
                answer = (None, 0, bool(scored))
                break
            scored = search(value)
        on_main(self.win.close_choice)
        return answer

    def track_chosen(self, pos, result, remember):
        on_main(self.win.on_track_chosen, pos, dl.describe(result) if result else None,
                remember, (result or {}).get("videoId"))

    def playlist_updated(self, name, count):
        pass

    def summary(self, counts, valj):
        on_main(self.win.on_summary, counts, valj)


def candidates(scored):
    """Sökträffar som valrutan visar dem: (text, matchning, videoId)."""
    return [(dl.describe(r), score, r["videoId"]) for r, score in scored]


def play_url(video_id):
    """Låten på YouTube Music, i exakt den här versionen."""
    return dl.video_url(video_id)


def open_in_browser(widget, uri):
    """Öppnar uri i webbläsaren, där YouTube Music börjar spela."""
    Gtk.UriLauncher(uri=uri).launch(widget.get_root(), None, None)


def play_button(tooltip, on_click):
    button = Gtk.Button(icon_name="media-playback-start-symbolic", valign=Gtk.Align.CENTER,
                        tooltip_text=tooltip)
    button.add_css_class("flat")
    button.add_css_class("circular")
    button.connect("clicked", lambda *_: on_click())
    return button


def plain_row(title, subtitle=None, **props):
    """En rad vars text visas som den är. use_markup måste vara av innan
    texten sätts, annars tolkas t.ex. "&" i ett artistnamn som markup."""
    row = Adw.ActionRow(**props)
    row.set_use_markup(False)
    row.set_title(title)
    if subtitle:
        row.set_subtitle(subtitle)
    return row


def heading(text, **props):
    label = Gtk.Label(label=text, xalign=0, **props)
    label.add_css_class("heading")
    return label


def chip_box(**props):
    """Knappar sida vid sida som radbryts när de inte får plats på en rad."""
    return Adw.WrapBox(child_spacing=6, line_spacing=6, **props)


def chip(label, active, on_toggled):
    """En liten knapp för en lista: ✓ när den synkas, + när den inte gör det."""
    button = Gtk.ToggleButton(active=active, halign=Gtk.Align.START, child=Adw.ButtonContent(
        icon_name="object-select-symbolic" if active else "list-add-symbolic", label=label))
    button.add_css_class("chip")
    button.connect("toggled", lambda b: on_toggled(b.get_active()))
    return button


class Thumbnails:
    """Små omslagsbilder från YouTube, en per video. Hämtas i bakgrunden,
    högst fyra åt gången, och sparas på disk så att varje bild bara hämtas en
    gång. Bilden beskärs till en kvadrat från mitten, vilket för låtar från
    YouTube Musics katalog är just skivomslaget."""

    SIZE = 96  # bildpunkter, så att de blir skarpa även på skärmar med hög upplösning

    def __init__(self):
        cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        self.folder = cache / "topplistor_sv" / "omslag"
        self.textures = {}
        self.waiting = {}
        self.pool = ThreadPoolExecutor(max_workers=4)

    def get(self, video, callback):
        """Anropar callback(texture) i GTK:s tråd när bilden finns."""
        if video in self.textures:
            callback(self.textures[video])
            return
        if video in self.waiting:
            self.waiting[video].append(callback)
            return
        self.waiting[video] = [callback]
        self.pool.submit(self.load, video)

    def load(self, video):
        pixbuf = None
        try:
            path = self.folder / f"{video}.jpg"
            if path.exists():
                data = path.read_bytes()
            else:
                response = requests.get(dl.thumbnail_url(video), timeout=15)
                response.raise_for_status()
                data = response.content
                self.folder.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            loader = GdkPixbuf.PixbufLoader()
            loader.write(data)
            loader.close()
            image = loader.get_pixbuf()
            side = min(image.get_width(), image.get_height())
            pixbuf = image.new_subpixbuf((image.get_width() - side) // 2,
                                         (image.get_height() - side) // 2, side, side) \
                .scale_simple(self.SIZE, self.SIZE, GdkPixbuf.InterpType.BILINEAR)
        except (requests.RequestException, OSError, GLib.Error):
            pass  # då står musiknoten kvar
        on_main(self.loaded, video, pixbuf)

    def loaded(self, video, pixbuf):
        callbacks = self.waiting.pop(video, [])
        if pixbuf is None:
            return
        texture = Gdk.Texture.new_for_pixbuf(pixbuf)
        self.textures[video] = texture
        for callback in callbacks:
            callback(texture)


THUMBNAILS = Thumbnails()


class Thumb(Gtk.Box):
    """En liten rundad omslagsbild, eller en musiknot tills bilden finns."""

    def __init__(self, video=None, size=40):
        # Fast storlek åt alla håll, så att bildens egen storlek aldrig spelar roll.
        super().__init__(width_request=size, height_request=size, valign=Gtk.Align.CENTER,
                         halign=Gtk.Align.CENTER, hexpand=False, vexpand=False,
                         overflow=Gtk.Overflow.HIDDEN)
        self.add_css_class("thumb")
        self.size = size
        self.video = None
        self.set_video(video)

    def set_video(self, video):
        if video == self.video and self.get_first_child():
            return
        self.video = video
        self.show_widget(Gtk.Image(icon_name="audio-x-generic-symbolic", hexpand=True,
                                   pixel_size=self.size // 2, css_classes=["dim-label"]))
        if video:
            THUMBNAILS.get(video, lambda texture, v=video: self.show_picture(v, texture))

    def show_picture(self, video, texture):
        if video == self.video:  # raden kan ha bytt version medan bilden hämtades
            # En bild med pixel_size ritas alltid exakt så stor, och bilden
            # (som är kvadratisk och större) blir ändå skarp på täta skärmar.
            self.show_widget(Gtk.Image(paintable=texture, pixel_size=self.size))

    def show_widget(self, widget):
        child = self.get_first_child()
        if child:
            self.remove(child)
        self.append(widget)


def badge(text, *classes):
    label = Gtk.Label(label=text, valign=Gtk.Align.CENTER)
    label.add_css_class("badge")
    for c in classes:
        label.add_css_class(c)
    return label


class TrackRow(Adw.ActionRow):
    def __init__(self, pos, artist, title, was):
        super().__init__(subtitle_lines=2, title_lines=1)
        # Som plain_row: use_markup av innan texten sätts.
        self.set_use_markup(False)
        self.set_title(title)
        self.set_subtitle(artist)
        self.artist = artist
        self.song_title = title

        prefix = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER)
        number = Gtk.Label(label=str(pos), xalign=1)
        number.add_css_class("position")
        prefix.append(number)
        move = Gtk.Label(xalign=0.5)
        move.add_css_class("move")
        if was is not None:
            if was == "new":
                move.set_label("NY")
                move.add_css_class("new")
                move.set_tooltip_text("Ny på listan")
            elif was == "back":
                move.set_label("ÅTER")
                move.add_css_class("back")
                move.set_tooltip_text("Tillbaka på listan efter att ha varit borta")
            elif was > pos:
                move.set_label(f"↑{was - pos}")
                move.add_css_class("up")
                move.set_tooltip_text(f"Var {was} förra veckan")
            elif was < pos:
                move.set_label(f"↓{pos - was}")
                move.add_css_class("down")
                move.set_tooltip_text(f"Var {was} förra veckan")
            else:
                move.set_label("–")
                move.add_css_class("dim-label")
                move.set_tooltip_text("Samma placering som förra veckan")
        prefix.append(move)
        self.thumb = Thumb()
        prefix.append(self.thumb)
        self.add_prefix(prefix)
        self.suffix = None
        self.state = None

        # Menyn byggs när den öppnas, så att den visar dagens val och blockeringar.
        self.menu = Gtk.MenuButton(icon_name="view-more-symbolic", valign=Gtk.Align.CENTER,
                                   tooltip_text="Blockera artist eller glöm val")
        self.menu.add_css_class("flat")
        self.menu.set_create_popup_func(self.build_menu)
        self.video = None
        self.play = play_button("Sök efter låten på YouTube Music", self.on_play)
        # ▶ och menyn ligger alltid sist, efter märket.
        self.tail = Gtk.Box(spacing=0, valign=Gtk.Align.CENTER)
        self.tail.append(self.play)
        self.tail.append(self.menu)
        self.add_suffix(self.tail)

    def needs_review(self):
        """Låtar att granska: de som saknas och de som matchar osäkert."""
        return self.state == "missing" or (self.state == "found"
                                           and (self.score or 0) < dl.WARN_BELOW)

    def set_video(self, video):
        """Videon som spelas med ▶: den i spellistan, eller en sökning om den
        inte är känd."""
        self.video = video
        self.thumb.set_video(video)
        self.play.set_tooltip_text("Lyssna på versionen i spellistan på YouTube Music"
                                   if video else "Sök efter låten på YouTube Music")

    def on_play(self):
        open_in_browser(self, dl.video_url(self.video) if self.video
                        else dl.search_url(self.artist, self.song_title))

    def build_menu(self, button):
        menu = Gio.Menu()
        blocker = dl.blocked_by(self.artist, self.song_title, dl.load_blocked())

        # Låten: välj om eller glöm valet.
        song = Gio.Menu()
        if not blocker:
            pair = GLib.Variant("(ss)", (self.artist, self.song_title)).print_(False)
            song.append("Välj annan låt…", f"win.rematch({pair})")
        key = dl.choice_key(self.artist, self.song_title)
        saved = dl.load_choices().get(key)
        if not blocker and not (saved and saved.get("skip")):
            song.append("Blockera låten", f"win.block-song({pair})")
            temporary = Gio.Menu()
            for text, until in dl.skip_periods():
                args = GLib.Variant("(sss)", (self.artist, self.song_title, until))
                temporary.append(text, f"win.skip-until({args.print_(False)})")
            song.append_submenu("Hoppa över tillfälligt", temporary)
        if saved:
            song.append("Glöm sparat val",
                        f"win.forget-choice({GLib.Variant('s', key).print_(False)})")
        if song.get_n_items():
            menu.append_section(None, song)

        # Artisten: blockera eller sluta blockera.
        artists = Gio.Menu()
        if blocker:
            artists.append(f"Sluta blockera {blocker}",
                           f"win.unblock({GLib.Variant('s', blocker).print_(False)})")
        else:
            for artist in dl.track_artists(self.artist, self.song_title):
                artists.append(f"Blockera {artist}",
                               f"win.block({GLib.Variant('s', artist).print_(False)})")
        menu.append_section(None, artists)
        button.set_menu_model(menu)

    def set_suffix(self, widget):
        """Byter märket till höger. ▶ och menyn ligger alltid sist."""
        if self.suffix:
            self.remove(self.suffix)
        self.suffix = widget
        if widget:
            self.remove(self.tail)
            self.add_suffix(widget)
            self.add_suffix(self.tail)

    def set_match(self, match):
        self.match = match
        stats = getattr(self, "stats", None)
        first = self.artist + (f" · {stats}" if stats else "")
        lines = [first] + ([f"→ {match}"] if match else []) \
            + ([self.info] if getattr(self, "info", None) else [])
        self.set_subtitle("\n".join(lines))

    def set_stats(self, stat):
        """Visar veckor på listan och högsta placering efter artisten."""
        self.stats = dl.stats_text(stat)
        first = (stat or {}).get("first")
        self.set_tooltip_text(f"På listan sedan {first}" if first and stat["weeks"] > 1
                              else None)
        self.set_match(getattr(self, "match", None))

    def set_state(self, state, match, score=0):
        """state är found, pending, chosen, skipped, missing, blocked, later
        (ändrad, söks vid nästa synk) eller stopped (synken avbröts innan du
        valde)."""
        self.state = state
        self.score = score
        if getattr(self, "page", None):
            self.page.schedule_gaps()
        self.remove_css_class("skipped-row")
        self.set_match(None)
        if state == "stopped":
            b = badge("Avbruten")
            b.set_tooltip_text("Synken avbröts innan låten var klar")
            self.set_suffix(b)
        elif state == "later":
            b = badge("Söks vid nästa synk")
            b.set_tooltip_text("Spellistan uppdateras vid nästa synk")
            self.set_suffix(b)
        elif state == "blocked":
            self.add_css_class("skipped-row")
            b = badge("Blockerad")
            b.set_tooltip_text(f"{match} är blockerad")
            self.set_suffix(b)
        elif state == "skipped":
            # match är slutdatumet för en tillfällig överhoppning, annars None.
            self.add_css_class("skipped-row")
            if match:
                b = badge(f"Till {dl.short_date(match)}")
                b.set_tooltip_text(f"Hoppas över till och med {dl.short_date(match)}")
            else:
                b = badge("Hoppas över")
            self.set_suffix(b)
        elif state == "chosen":
            self.set_match(match)
            self.set_suffix(badge("Ditt val", "chosen"))
        elif state == "missing":
            self.set_suffix(badge("Saknas", "missing"))
        elif state == "pending":
            self.set_suffix(Adw.Spinner(valign=Gtk.Align.CENTER))
        else:
            if score < 100:
                self.set_match(match)
            kind = "exact" if score == 100 else "warning" if score < dl.WARN_BELOW else None
            b = badge(f"{score} %", *([kind] if kind else []))
            b.set_tooltip_text("Matchning mot sökträffen på YouTube Music")
            self.set_suffix(b)


# Låtar i de här lägena döljs bakom en röd ••• i listan.
HIDDEN_STATES = ("blocked", "skipped")


class GapRow(Gtk.ListBoxRow):
    """En tunn rad med röda ••• där blockerade låtar i följd är dolda. Tryck
    för att visa dem på sina platser, och igen för att dölja dem."""

    def __init__(self, positions, expanded):
        super().__init__(activatable=True, selectable=False)
        self.positions = positions
        self.add_css_class("gap-row")
        # Prickarna står under placeringarna: samma vänstermarginal som raderna
        # och samma bredd som siffrorna, högerställda som de.
        box = Gtk.Box(spacing=8, halign=Gtk.Align.START, margin_start=12)
        dots = Gtk.Label(label="▴" if expanded else "•••", xalign=1)
        dots.add_css_class("gap-dots")
        count = len(positions)
        what = "blockerad låt" if count == 1 else "blockerade låtar"
        text = Gtk.Label(label=f"Dölj {count}" if expanded else str(count))
        text.add_css_class("gap-count")
        box.append(dots)
        box.append(text)
        self.set_child(box)
        where = (f"plats {positions[0]}" if count == 1
                 else f"plats {positions[0]}–{positions[-1]}")
        self.set_tooltip_text(f"{count} {what} på {where}. Klicka för att "
                              + ("dölja dem." if expanded else "visa dem."))


class ChartPage(Gtk.Stack):
    """En lista: tom, laddar eller med låtar."""

    def __init__(self, name):
        super().__init__(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.name = name
        self.rows = {}
        self.pending = []  # meddelanden som kom innan listan visades
        self.custom_subtitle = self.subtitle_date = self.subtitle_changes = None

        self.empty = Adw.StatusPage(
            icon_name="view-list-bullet-symbolic", title="Ingen lista ännu",
            description="Tryck på <b>Synka</b> för att hämta veckans lista.")
        self.empty_sync = Gtk.Button(label=f"Synka {name}", halign=Gtk.Align.CENTER)
        self.empty_sync.add_css_class("pill")
        self.empty_sync.add_css_class("suggested-action")
        self.empty.set_child(self.empty_sync)
        self.add_named(self.empty, "empty")

        self.loading = Adw.StatusPage(title=f"Hämtar {name}",
                                      paintable=Adw.SpinnerPaintable(widget=self))
        self.add_named(self.loading, "loading")

        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.scroller = scroller
        clamp = Adw.Clamp(maximum_size=760, tightening_threshold=560)
        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                               margin_top=24, margin_bottom=32,
                               margin_start=12, margin_end=12)
        clamp.set_child(self.content)
        scroller.set_child(clamp)
        self.add_named(scroller, "list")

        heading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        title = Gtk.Label(label=name, xalign=0)
        title.add_css_class("chart-title")
        heading.append(title)
        self.subtitle = Gtk.Label(xalign=0, wrap=True)
        self.subtitle.add_css_class("dim-label")
        heading.append(self.subtitle)
        top = Gtk.Box(spacing=12)
        top.append(heading)
        self.play_playlist = Gtk.Button(
            child=Adw.ButtonContent(icon_name="media-playback-start-symbolic",
                                    label="Spela spellistan"),
            valign=Gtk.Align.CENTER, tooltip_text="Öppna spellistan på YouTube Music")
        self.play_playlist.add_css_class("pill")
        self.sync_list = Gtk.Button(
            child=Adw.ButtonContent(icon_name="view-refresh-symbolic", label="Synka listan"),
            valign=Gtk.Align.CENTER, tooltip_text=f"Synka bara {name}")
        self.sync_list.add_css_class("pill")
        top.append(self.sync_list)
        top.append(self.play_playlist)
        self.content.append(top)

        self.notes = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, visible=False)
        self.notes.add_css_class("boxed-list")
        self.content.append(self.notes)

        self.query = ""
        self.on_review_count = None
        self.expanded = set()   # placeringar vars dolda låtar visas
        self.gaps = []
        self.gaps_pending = False
        self.tracks = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.tracks.connect("row-activated", self.on_row_activated)
        self.tracks.add_css_class("boxed-list")
        self.tracks.set_filter_func(lambda row: self.matches(row))
        self.tracks.set_placeholder(Gtk.Label(label="Inga låtar matchar sökningen",
                                              margin_top=18, margin_bottom=18,
                                              css_classes=["dim-label"]))
        self.content.append(self.tracks)

        self.out = Adw.PreferencesGroup(title="Lämnade listan", visible=False)
        self.content.append(self.out)
        self.out_rows = []

        self.summary = Gtk.Label(xalign=0, wrap=True, visible=False)
        self.summary.add_css_class("dim-label")
        self.content.append(self.summary)

    def matches(self, row):
        if isinstance(row, GapRow):
            # vid sökning visas träffarna, även blockerade
            return not self.query
        if self.query:
            text = f"{row.get_title()} {row.get_subtitle()}"
            return self.query in text.casefold()
        return getattr(row, "state", None) not in HIDDEN_STATES \
            or getattr(row, "position", None) in self.expanded

    def schedule_gaps(self):
        """Bygger om grupperna med dolda låtar, en gång per varv i GTK:s loop
        även om många rader ändras på en gång."""
        if not self.gaps_pending:
            self.gaps_pending = True
            GLib.idle_add(self.refresh_gaps)

    def update_subtitle(self):
        """T.ex. "Vecka 47 2026 · 50 låtar · 22 dolda · jämfört med vecka 46".
        Dolda låtar (blockerade och överhoppade) räknas för sig, så att antalet
        stämmer med spellistan."""
        if self.custom_subtitle:
            self.subtitle.set_label(self.custom_subtitle)
        hidden = sum(1 for row in self.rows.values() if row.state in HIDDEN_STATES)
        review = sum(1 for row in self.rows.values() if row.needs_review())
        if self.on_review_count:
            self.on_review_count(self, review)
        if self.custom_subtitle:
            return
        parts = [self.subtitle_date, f"{len(self.rows) - hidden} låtar",
                 f"{hidden} dolda" if hidden else None,
                 f"{review} att granska" if review else None, self.subtitle_changes]
        self.subtitle.set_label(" · ".join(p for p in parts if p))

    def keep_scroll(self):
        """Behåller rullningen när listan ändras under dig, t.ex. när du
        blockerar en låt längre ned. Annars flyttar GTK fokus, och därmed
        rullningen, till början av listan när raden med fokus döljs.
        Återställs två gånger: direkt, och efter att en meny har stängts och
        lämnat tillbaka fokus."""
        adjustment = self.scroller.get_vadjustment()
        value = adjustment.get_value()

        def restore():
            adjustment.set_value(min(value, adjustment.get_upper() - adjustment.get_page_size()))
            return GLib.SOURCE_REMOVE
        GLib.idle_add(restore)
        GLib.timeout_add(150, restore)

    def refresh_gaps(self):
        self.gaps_pending = False
        focused = self.focused_row()
        if focused:
            # Bara när du arbetar i listan, så att det inte stör om du rullar
            # själv medan synken uppdaterar raderna.
            self.keep_scroll()
        for gap in self.gaps:
            self.tracks.remove(gap)
        self.gaps = []
        runs, run = [], []
        for pos in sorted(self.rows):
            if self.rows[pos].state in HIDDEN_STATES:
                run.append(pos)
            elif run:
                runs.append(run)
                run = []
        if run:
            runs.append(run)
        for run in runs:
            expanded = run[0] in self.expanded
            gap = GapRow(run, expanded)
            self.tracks.insert(gap, self.rows[run[0]].get_index())
            self.gaps.append(gap)
        self.update_subtitle()
        # Glöm utfällningar för grupper som inte längre finns.
        self.expanded &= {pos for run in runs if run[0] in self.expanded for pos in run}
        self.tracks.invalidate_filter()
        # Döljs raden du stod på får gruppen som ersätter den fokus i stället.
        if focused and not self.matches(focused):
            gap = next((g for g in self.gaps if focused.position in g.positions), None)
            if gap:
                gap.grab_focus()
        return GLib.SOURCE_REMOVE

    def focused_row(self):
        """Låtraden som har fokus, eller None."""
        root = self.get_root()
        widget = root.get_focus() if root else None
        while widget and not isinstance(widget, TrackRow):
            widget = widget.get_parent()
        return widget if widget and getattr(widget, "page", None) is self else None

    def on_row_activated(self, _listbox, row):
        if not isinstance(row, GapRow):
            return
        if row.positions[0] in self.expanded:
            self.expanded -= set(row.positions)
        else:
            self.expanded |= set(row.positions)
        self.refresh_gaps()

    def set_filter(self, query):
        """Visar bara låtar där artist, titel eller träff innehåller query."""
        self.query = query.casefold().strip()
        self.tracks.invalidate_filter()
        for row in self.out_rows:
            row.set_visible(self.matches(row))
        self.out.set_visible(any(row.get_visible() for row in self.out_rows))

    def show_loading(self, text=None):
        self.pending = []
        self.loading.set_description(text)
        self.set_visible_child_name("loading")

    def show_chart(self, date, tracks, changes, note=None, keep=False, subtitle=None):
        """Visar en lista. Med keep behålls rullningen och utfällda grupper,
        t.ex. när listan ritas om efter en direktändring."""
        expanded = set(self.expanded) if keep else set()
        if keep:
            self.keep_scroll()
        self.custom_subtitle = self.subtitle_date = self.subtitle_changes = None
        self.notes.remove_all()
        self.notes.set_visible(False)
        self.tracks.remove_all()
        self.gaps, self.expanded = [], expanded
        for row in self.out_rows:
            self.out.remove(row)
        self.out_rows = []
        self.rows = {}
        self.summary.set_visible(False)

        # Underrubriken räknar låtarna när de dolda är kända, i refresh_gaps.
        self.custom_subtitle = subtitle
        self.subtitle_date = dl.date_heading(date) if date else None
        self.subtitle_changes = f"jämfört med {changes['date']}" if changes else None
        self.update_subtitle()

        was = changes["was"] if changes else [None] * len(tracks)
        for pos, ((artist, title), old) in enumerate(zip(tracks, was), 1):
            row = TrackRow(pos, artist, title,
                           None if not changes else "new" if old is None else old)
            row.position, row.page = pos, self
            self.rows[pos] = row
            self.tracks.append(row)

        if changes:
            for artist, title, old in changes["out"]:
                row = plain_row(title, artist)
                row.add_suffix(badge(f"Var {old}"))
                self.out.add(row)
                self.out_rows.append(row)
        self.out.set_visible(bool(self.out_rows))
        self.set_filter(self.query)
        self.update_subtitle()  # nu när raderna finns
        if note:
            self.add_note(note, "document-open-recent-symbolic")
        for text in self.pending:
            self.add_note(text)
        self.pending = []
        self.set_visible_child_name("list")

    def add_note(self, text, icon="dialog-information-symbolic"):
        row = plain_row(text, title_lines=0)
        row.add_prefix(Gtk.Image(icon_name=icon))
        self.notes.append(row)
        self.notes.set_visible(True)

    def show_message(self, text):
        if self.get_visible_child_name() == "list":
            self.add_note(text)
        else:
            self.pending.append(text)
            self.loading.set_description(text)

    def finish(self, fallback):
        """Synken är slut. Visar meddelandena om listan aldrig hämtades."""
        if self.get_visible_child_name() != "loading":
            return
        self.empty.set_title(self.name)
        self.empty.set_icon_name("dialog-information-symbolic")
        self.empty.set_description(GLib.markup_escape_text("\n".join(self.pending or [fallback])))
        self.pending = []
        self.set_visible_child_name("empty")


class ChoiceDialog(Adw.Dialog):
    """Låter användaren välja sökträff för en låt, som -i i terminalen."""

    def __init__(self, on_answer, stop_label="Avbryt synken"):
        super().__init__(title="Välj låt", content_width=560, can_close=False)
        self.on_answer = on_answer
        self.selected = 0

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        stop = Gtk.Button(label=stop_label)
        stop.connect("clicked", lambda *_: self.on_answer(("cancel", None)))
        header.pack_start(stop)
        toolbar.add_top_bar(header)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=6, margin_bottom=18, margin_start=18, margin_end=18)
        self.heading = Gtk.Label(xalign=0, wrap=True)
        self.heading.add_css_class("title-3")
        box.append(self.heading)
        self.artist = Gtk.Label(xalign=0, wrap=True)
        self.artist.add_css_class("dim-label")
        box.append(self.artist)

        self.search = Gtk.SearchEntry(
            placeholder_text="Sök på YouTube Music eller klistra in en länk",
            tooltip_text="Hittar du inte rätt låt kan du klistra in en länk till den, "
                         "från Dela på YouTube Music, och trycka Enter.")
        self.search.connect("activate", self.on_search)
        box.append(self.search)

        self.count = Gtk.Label(xalign=0)
        self.count.add_css_class("dim-label")
        self.count.add_css_class("caption")
        box.append(self.count)

        # En ram med fast höjd för drygt fem träffar och en rullningslist som
        # alltid syns, så att det är tydligt att det finns fler att rulla till.
        # Höjden är fast eftersom rutan ibland öppnas innan träffarna kommit.
        self.results = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                   show_separators=True)
        self.results.set_placeholder(Gtk.Label(label="Inga träffar", margin_top=18,
                                               margin_bottom=18,
                                               css_classes=["dim-label"]))
        self.spinner = Adw.Spinner(height_request=48, visible=False, vexpand=True,
                                   valign=Gtk.Align.CENTER)
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                      overlay_scrolling=False,
                                      min_content_height=LIST_HEIGHT,
                                      max_content_height=LIST_HEIGHT, vexpand=True)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        inner.append(self.results)
        inner.append(self.spinner)
        scroller.set_child(inner)
        frame = Gtk.Frame(child=scroller)
        frame.add_css_class("choice-list")
        box.append(frame)
        hint = Gtk.Label(xalign=0, wrap=True,
                         label="Valet sparas och används automatiskt nästa gång låten "
                               "finns på listan. Hittar du inte rätt låt kan du klistra "
                               "in en länk från Dela på YouTube Music i sökfältet.")
        hint.add_css_class("dim-label")
        hint.add_css_class("caption")
        box.append(hint)
        toolbar.set_content(box)

        buttons = Gtk.Box(spacing=12, halign=Gtk.Align.END,
                          margin_top=12, margin_bottom=12, margin_start=18, margin_end=18)
        self.skip = Gtk.Button(label="Hoppa över låten")
        self.skip.connect("clicked", lambda *_: self.answer(("skip", None)))
        self.use = Gtk.Button(label="Använd vald")
        self.use.add_css_class("suggested-action")
        self.use.connect("clicked", lambda *_: self.answer(("pick", self.selected)))
        buttons.append(self.skip)
        buttons.append(self.use)
        toolbar.add_bottom_bar(buttons)
        self.set_child(toolbar)
        self.set_default_widget(self.use)

    def show(self, pos, artist, title, candidates):
        self.heading.set_label(f"{pos}. {title}" if pos else title)
        self.artist.set_label(artist)
        if not self.search.get_text():
            self.search.set_text(f"{artist} {title}")
        self.results.remove_all()
        group = None
        for n, (text, score, video_id) in enumerate(candidates):
            check = Gtk.CheckButton(valign=Gtk.Align.CENTER, active=n == 0)
            if group:
                check.set_group(group)
            group = group or check
            check.connect("toggled", self.on_toggled, n)
            row = plain_row(text, activatable_widget=check)
            # add_prefix lägger till längst in, så valknappen läggs till sist
            # för att hamna först, före omslaget.
            row.add_prefix(Thumb(video_id))
            row.add_prefix(check)
            kind = "exact" if score == 100 else "warning" if score < dl.WARN_BELOW else None
            row.add_suffix(badge(f"{score} %", *([kind] if kind else [])))
            play = Gtk.Button(icon_name="media-playback-start-symbolic",
                              valign=Gtk.Align.CENTER,
                              tooltip_text="Lyssna på den här versionen på YouTube Music")
            play.add_css_class("flat")
            play.add_css_class("circular")
            play.connect("clicked", self.on_play, video_id)
            row.add_suffix(play)
            self.results.append(row)
        self.selected = 0
        self.set_busy(False)
        link = dl.video_id_from(self.search.get_text())
        self.count.set_label(
            ("Låten från länken." if candidates else
             "Hittade ingen låt på YouTube Music med den länken.") if link else
            "Inga träffar. Prova att söka på något annat." if not candidates else
            "1 träff" if len(candidates) == 1 else
            f"{len(candidates)} träffar, bäst först"
            + (". Rulla för att se alla." if len(candidates) > 5 else ""))
        self.use.set_sensitive(bool(candidates))
        # Ett val sparas bara när det fanns träffar att välja bland.
        self.skip.set_label("Hoppa över låten" if candidates else "Hoppa över den här gången")
        self.skip.set_tooltip_text(
            "Valet sparas, så låten hoppas över även i fortsättningen. Ångra med "
            "Glöm sparat val i låtens meny." if candidates else
            "Inget sparas, så låten söks på nytt nästa gång.")

    def on_play(self, _button, video_id):
        """Öppnar låten i webbläsaren, där YouTube Music börjar spela den.
        Är du inloggad där spelas den med ditt konto."""
        Gtk.UriLauncher(uri=play_url(video_id)).launch(self.get_root(), None, None)

    def on_toggled(self, check, n):
        if check.get_active():
            self.selected = n

    def on_search(self, *_):
        query = self.search.get_text().strip()
        if query:
            self.answer(("search", query))

    def answer(self, answer):
        self.set_busy(True)
        self.on_answer(answer)

    def set_busy(self, busy):
        self.results.set_visible(not busy)
        self.spinner.set_visible(busy)
        if busy:
            self.count.set_label("Söker på YouTube Music…")
        for w in (self.search, self.skip, self.use):
            w.set_sensitive(not busy)


class BlockedDialog(Adw.Dialog):
    """Blockerade artister: lägg till och ta bort."""

    def __init__(self, on_block, on_unblock):
        super().__init__(title="Blockerade artister", content_width=520, content_height=560)
        self.on_unblock = on_unblock

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            description="Låtar där texten finns någonstans bland artisterna läggs aldrig "
                        "till, i någon lista. \"humlan djojj\" tar alla låtar med Humlan "
                        "Djojj, även tillsammans med andra, och * står för vad som helst. "
                        "Du kan också blockera från menyn vid en låt.")
        entry = Adw.EntryRow(title="Blockera artist", show_apply_button=True)

        def apply(row):
            artist = row.get_text().strip()
            if artist:
                row.set_text("")
                on_block(artist)
        entry.connect("apply", apply)
        group.add(entry)
        page.add(group)
        self.group = Adw.PreferencesGroup(title="Blockerade")
        page.add(self.group)
        self.rows = []
        toolbar.set_content(page)
        self.toasts = Adw.ToastOverlay(child=toolbar)
        self.set_child(self.toasts)
        self.refresh()

    def refresh(self):
        for row in self.rows:
            self.group.remove(row)
        self.rows = []
        blocked = dl.load_blocked()
        for artist in blocked:
            row = plain_row(artist)
            remove = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER,
                                tooltip_text=f"Sluta blockera {artist}")
            remove.add_css_class("flat")
            remove.connect("clicked", lambda _, a=artist: self.on_unblock(a))
            row.add_suffix(remove)
            self.group.add(row)
            self.rows.append(row)
        self.set_title(f"Blockerade artister ({len(blocked)})" if blocked
                       else "Blockerade artister")
        if not blocked:
            row = plain_row("Inga blockerade artister")
            row.add_css_class("dim-label")
            self.group.add(row)
            self.rows.append(row)


class SavedChoicesDialog(Adw.Dialog):
    """Dina sparade val, med möjlighet att ta bort enstaka eller alla."""

    def __init__(self, on_remove, on_clear):
        super().__init__(title="Sparade val", content_width=600, content_height=640)
        self.on_remove = on_remove

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        self.clear = Gtk.Button(label="Rensa alla")
        self.clear.add_css_class("destructive-action")
        self.clear.connect("clicked", lambda *_: on_clear())
        header.pack_start(self.clear)
        toolbar.add_top_bar(header)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=6, margin_bottom=18, margin_start=18, margin_end=18)
        intro = Gtk.Label(xalign=0, wrap=True, label=(
            "Låtar där du har valt träff eller hoppat över. De söks inte igen förrän "
            "du tar bort valet. Spellistorna ändras vid nästa synk."))
        intro.add_css_class("dim-label")
        box.append(intro)
        self.filter = Gtk.SearchEntry(placeholder_text="Sök bland valen")
        self.filter.connect("search-changed", lambda *_: self.list.invalidate_filter())
        box.append(self.filter)

        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.list.add_css_class("boxed-list")
        self.list.set_filter_func(self.matches)
        self.list.set_placeholder(Gtk.Label(label="Inga val matchar sökningen",
                                            margin_top=18, margin_bottom=18,
                                            css_classes=["dim-label"]))
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        scroller.set_child(self.list)

        self.empty = Adw.StatusPage(icon_name="emblem-ok-symbolic", title="Inga sparade val",
                                    description="Val du gör med Välj själv eller Välj "
                                                "annan låt hamnar här.", vexpand=True)
        self.stack = Gtk.Stack()
        self.stack.add_named(scroller, "list")
        self.stack.add_named(self.empty, "empty")
        box.append(self.stack)
        toolbar.set_content(box)
        # Egna notiser, så att Ångra går att trycka på medan dialogen är öppen.
        self.toasts = Adw.ToastOverlay(child=toolbar)
        self.set_child(self.toasts)
        self.refresh()

    def matches(self, row):
        text = self.filter.get_text().casefold().strip()
        return not text or text in row.search_text

    def refresh(self):
        self.list.remove_all()
        choices, names = dl.load_choices(), dl.choice_names()
        songs = sorted(choices.items(), key=lambda kv: " - ".join(names.get(kv[0], (kv[0],)))
                       .casefold())
        for key, value in songs:
            artist, title = names.get(key, (None, None))
            text = dl.choice_text(value)
            subtitle = text[0].upper() + text[1:] if value.get("skip") \
                else f"→ {value.get('match')}"
            row = plain_row(title or key, f"{artist}\n{subtitle}" if artist else subtitle,
                            subtitle_lines=2)
            row.search_text = f"{key} {value.get('match', '')}".casefold()
            row.add_prefix(Thumb(value.get("videoId")))
            if value.get("videoId"):
                play = Gtk.Button(icon_name="media-playback-start-symbolic",
                                  valign=Gtk.Align.CENTER,
                                  tooltip_text="Lyssna på den valda versionen på YouTube Music")
                play.add_css_class("flat")
                play.add_css_class("circular")
                play.connect("clicked", lambda _, v=value["videoId"]: Gtk.UriLauncher(
                    uri=play_url(v)).launch(self.get_root(), None, None))
                row.add_suffix(play)
            remove = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER,
                                tooltip_text="Ta bort valet, så att låten söks på nytt")
            remove.add_css_class("flat")
            remove.add_css_class("circular")
            remove.connect("clicked", lambda _, k=key: self.on_remove(k))
            row.add_suffix(remove)
            self.list.append(row)
        self.stack.set_visible_child_name("list" if choices else "empty")
        self.clear.set_sensitive(bool(choices))
        self.set_title(f"Sparade val ({len(choices)})" if choices else "Sparade val")


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Topplistor SV",
                         default_width=1240, default_height=960,
                         width_request=360, height_request=400)
        self.reporter = None
        self.choice = None
        self.choices_dialog = None
        self.blocked_dialog = None
        self.live_running = self.live_dirty = False
        self.report = {}
        self.needs_sync_toast = None
        self.current = None
        self.pulse_id = 0
        self.total = self.done = 0
        self.checks = {}
        self.schedule_timer = 0

        saved = dl.load_settings()
        self.state = {**dl.DEFAULTS, **{k: saved[k] for k in SAVED_KEYS if k in saved}}

        self.toasts = Adw.ToastOverlay()
        self.split = Adw.OverlaySplitView(min_sidebar_width=300, max_sidebar_width=340)
        self.toasts.set_child(self.split)
        self.set_content(self.toasts)

        self.split.set_sidebar(self.build_sidebar())
        self.split.set_content(self.build_content())

        # Ganska smalt fönster: flikarnas rad får inte plats utan att namnen
        # kortas, så de flyttar till en list längst ned.
        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 1100sp"))
        bp.add_setter(self.tab_row, "visible", False)
        bp.add_setter(self.switcher_bar, "reveal", True)
        self.add_breakpoint(bp)
        # Smalt fönster: dessutom glider inställningarna in från sidan. Den
        # senast tillagda brytpunkten som passar gäller, så den här kommer sist.
        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 720sp"))
        bp.add_setter(self.split, "collapsed", True)
        bp.add_setter(self.content_header, "title-widget", Adw.WindowTitle(title="Topplistor SV"))
        bp.add_setter(self.tab_row, "visible", False)
        bp.add_setter(self.switcher_bar, "reveal", True)
        self.add_breakpoint(bp)

        # En timer i appen står still medan datorn sover, så när fönstret
        # används igen kan "Nästa koll" ha passerat.
        self.connect("notify::is-active",
                     lambda win, _: win.is_active() and win.update_schedule_row())

        # Fönstret visas först. Listorna fylls i och kontrollerna i bakgrunden
        # startar strax efter, se load_history.
        self.browser_busy = False
        if dl.PROFILE_DIR.exists():
            self.show_login("checking")
        else:
            self.show_login("out")
        self.load_history()

    def start_background(self):
        """Det som behöver nätverket eller andra program, när fönstret är ifyllt."""
        self.check_login()
        self.check_browser()
        self.refresh_stats()
        self.check_packages()

    # --- Uppbyggnad -------------------------------------------------------

    def build_sidebar(self):
        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title="Topplistor SV",
                                                subtitle="Topplistor → YouTube Music"))
        view.add_top_bar(header)

        # Egen rullning, så att rullningslisten alltid syns om det inte får plats.
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                       margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)

        # Listorna som synkas är ifyllda knappar; de andra ligger under
        # "Ej synkat". Ett klick flyttar en lista mellan dem.
        page.append(heading("Listor"))
        self.synced_box = chip_box()
        page.append(self.synced_box)
        self.collections_heading = heading("Samlade spellistor")
        page.append(self.collections_heading)
        self.collections_box = chip_box()
        page.append(self.collections_box)
        self.unsynced = Gtk.Expander(margin_top=6)
        self.unsynced_box = chip_box(margin_top=6)
        self.unsynced.set_child(self.unsynced_box)
        page.append(self.unsynced)
        self.refresh_chips()

        # Alternativen är kryssrutor på en rad var.
        page.append(heading("Alternativ", margin_top=12))
        for key, label, tooltip in [
            ("valj", "Välj själv vid osäkra träffar",
             "Fråga vilken träff som är rätt när en låt inte matchar till 100 %"),
            ("direkt", "Ändra spellistorna direkt",
             "Ta bort blockerade låtar och byt till valda versioner i spellistorna direkt, "
             "utan att söka, i stället för vid nästa synk"),
            ("radioordning", "Radioordning, ettan sist",
             "Lägg låtarna i samma ordning som när listan räknas ner, med ettan sist"),
        ]:
            check = Gtk.CheckButton(label=label, active=self.state[key], tooltip_text=tooltip)
            check.connect("toggled", lambda b, k=key: self.on_switch(b, None, k))
            page.append(check)
            self.checks[key] = check
        times = " och ".join(t.split()[-1] for t in dl.SCHEDULE_TIMES)
        self.schedule = Gtk.CheckButton(
            label="Synka automatiskt",
            tooltip_text=f"Kollar kl. {times} när datorn är igång, med listorna ovan, men "
                         "hämtar bara när en ny lista väntas: Sverigetopplistan på fredagar "
                         "och Svensktoppen på söndagar.")
        self.schedule_handler = self.schedule.connect(
            "toggled", lambda b: self.on_schedule(b, None))
        page.append(self.schedule)
        self.schedule_next = Gtk.Label(xalign=0, margin_start=28)
        self.schedule_next.add_css_class("dim-label")
        self.schedule_next.add_css_class("caption")
        page.append(self.schedule_next)
        self.update_schedule_row()

        # Inloggningen på YouTube Music, med knapp för att logga in eller ut.
        page.append(heading("YouTube Music", margin_top=12))
        account = Gtk.Box(spacing=12)
        self.account_label = Gtk.Label(xalign=0, wrap=True, hexpand=True)
        self.account_label.add_css_class("dim-label")
        account.append(self.account_label)
        self.account_button = Gtk.Button(valign=Gtk.Align.CENTER)
        account.append(self.account_button)
        page.append(account)

        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                      overlay_scrolling=False, vexpand=True)
        scroller.set_child(page)
        self.options = scroller
        view.set_content(scroller)
        # Skugga ovanför Synka-knappen när innehållet fortsätter under den.
        view.set_bottom_bar_style(Adw.ToolbarStyle.RAISED)

        bottom = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                         margin_top=12, margin_bottom=18, margin_start=18, margin_end=18)
        self.status = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER, visible=False)
        self.status.add_css_class("dim-label")
        self.status.add_css_class("caption")
        bottom.append(self.status)
        # Tvinga uppdatering och Provkörning gäller en enda synk, så de startar
        # en sådan direkt från knappens meny i stället för att vara reglage.
        once = Gio.Menu()
        once.append("Synka med tvingad uppdatering", "win.sync-force")
        once.append("Provkör (ändra inget)", "win.sync-dry")
        self.sync_button = Adw.SplitButton(label="Synka", menu_model=once,
                                           dropdown_tooltip="Fler sätt att synka")
        self.sync_button.add_css_class("suggested-action")
        self.sync_button.connect("clicked", self.on_sync)
        bottom.append(self.sync_button)
        view.add_bottom_bar(bottom)
        return view

    def build_content(self):
        view = Adw.ToolbarView(top_bar_style=Adw.ToolbarStyle.RAISED)
        # Lös centrering: flikarna får använda det lediga utrymmet till vänster
        # i stället för att kortas för att stå exakt i mitten.
        self.content_header = header = Adw.HeaderBar(
            centering_policy=Adw.CenteringPolicy.LOOSE)
        self.stack = Adw.ViewStack()
        self.pages = {}
        for key, chart in dl.CHARTS.items():
            page = ChartPage(chart["name"])
            page.play_playlist.connect("clicked", lambda _, c=chart: self.on_play_playlist(c))
            for button in (page.sync_list, page.empty_sync):
                button.connect("clicked", lambda _, k=key: self.on_sync_one(k))
            self.pages[chart["name"]] = page
            self.wire_page(page)
            self.stack.add_titled_with_icon(page, chart["name"], chart["name"],
                                            "view-list-ordered-symbolic")
        # Flikarna har en egen rad under huvudlisten, så att alla listor får
        # plats med hela namnet. I ett smalt fönster flyttar de i stället till
        # en list längst ned.
        switcher = Adw.InlineViewSwitcher(
            stack=self.stack, display_mode=Adw.InlineViewSwitcherDisplayMode.LABELS,
            homogeneous=False)
        switcher.add_css_class("flat")
        self.tab_row = Gtk.Box(halign=Gtk.Align.CENTER, margin_top=2, margin_bottom=6)
        self.tab_row.append(switcher)
        header.set_title_widget(Adw.WindowTitle(title=""))

        toggle = Gtk.ToggleButton(icon_name="sidebar-show-symbolic",
                                  tooltip_text="Inställningar")
        self.split.bind_property("show-sidebar", toggle, "active",
                                 GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE)
        self.split.bind_property("collapsed", toggle, "visible",
                                 GObject.BindingFlags.SYNC_CREATE)
        header.pack_start(toggle)

        search_button = Gtk.ToggleButton(icon_name="system-search-symbolic",
                                         tooltip_text="Sök i listan (Ctrl+F)")
        header.pack_start(search_button)
        self.review_button = Gtk.ToggleButton(
            icon_name="dialog-warning-symbolic",
            tooltip_text="Granska låtar som saknas eller matchar osäkert på alla listor "
                         "(Ctrl+U)")
        self.review_button.connect("toggled", self.on_review)
        header.pack_start(self.review_button)
        self.search_entry = Gtk.SearchEntry(placeholder_text="Sök artist eller låt",
                                            hexpand=True)
        self.search_entry.connect("search-changed", self.on_search_list)
        self.search_bar = Gtk.SearchBar(child=Adw.Clamp(maximum_size=500,
                                                        child=self.search_entry))
        self.search_bar.connect_entry(self.search_entry)
        # Börja skriva var som helst i fönstret för att söka.
        self.search_bar.set_key_capture_widget(self)
        self.search_bar.bind_property("search-mode-enabled", search_button, "active",
                                      GObject.BindingFlags.BIDIRECTIONAL
                                      | GObject.BindingFlags.SYNC_CREATE)
        self.search_bar.connect("notify::search-mode-enabled", self.on_search_toggled)

        menu = Gio.Menu()
        saved = Gio.Menu()
        saved.append("Visa sparade val…", "win.choices")
        saved.append("Blockerade artister…", "win.blocked")
        menu.append_section(None, saved)
        move = Gio.Menu()
        move.append("Exportera val och inställningar…", "win.export")
        move.append("Importera val och inställningar…", "win.import")
        menu.append_section(None, move)
        about = Gio.Menu()
        about.append("Kortkommandon", "win.shortcuts")
        about.append("Om Topplistor SV", "win.about")
        menu.append_section(None, about)
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu,
                                       tooltip_text="Meny", primary=True))
        view.add_top_bar(header)
        view.add_top_bar(self.tab_row)
        # Visas när appens egna paket har nya versioner, se check_packages.
        self.updates = []
        self.update_banner = Adw.Banner(button_label="Visa")
        self.update_banner.connect("button-clicked", self.on_show_updates)
        view.add_top_bar(self.update_banner)
        view.add_top_bar(self.search_bar)

        self.progress = Gtk.ProgressBar(visible=False)
        self.progress.add_css_class("osd")
        overlay = Gtk.Overlay(child=self.stack)
        self.progress.set_valign(Gtk.Align.START)
        overlay.add_overlay(self.progress)
        view.set_content(overlay)
        self.switcher_bar = Adw.ViewSwitcherBar(stack=self.stack)
        self.build_collection_pages()
        self.build_review_page()
        view.add_bottom_bar(self.switcher_bar)

        for name, func in (("choices", self.on_show_choices), ("blocked", self.on_show_blocked),
                           ("about", self.on_about), ("export", self.on_export),
                           ("import", self.on_import), ("login", self.on_login),
                           ("logout", self.on_logout),
                           ("search", lambda *_: self.search_bar.set_search_mode(True)),
                           ("sync", lambda *_: None if self.reporter else self.on_sync()),
                           ("review", lambda *_: self.review_button.set_active(
                               not self.review_button.get_active())),
                           ("shortcuts", self.on_shortcuts),
                           ("sync-force", lambda *_: None if self.reporter else
                            self.start_sync(self.state["listor"], force=True)),
                           ("sync-dry", lambda *_: None if self.reporter else
                            self.start_sync(self.state["listor"], dry_run=True))):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", func)
            self.add_action(action)
        for name, func in (("block", self.on_block), ("unblock", self.on_unblock),
                           ("forget-choice", self.on_forget_choice)):
            action = Gio.SimpleAction.new(name, GLib.VariantType.new("s"))
            action.connect("activate", lambda _, value, f=func: f(value.get_string()))
            self.add_action(action)
        for number in range(1, 10):
            action = Gio.SimpleAction.new(f"tab-{number}", None)
            action.connect("activate", lambda *_, n=number: self.on_tab(n))
            self.add_action(action)
        for name, func in (("rematch", self.on_rematch), ("block-song", self.on_block_song)):
            action = Gio.SimpleAction.new(name, GLib.VariantType.new("(ss)"))
            action.connect("activate", lambda _, value, f=func: f(*value.unpack()))
            self.add_action(action)
        action = Gio.SimpleAction.new("skip-until", GLib.VariantType.new("(sss)"))
        action.connect("activate", lambda _, value: self.on_block_song(*value.unpack()))
        self.add_action(action)
        return view

    def build_collection_pages(self):
        """Flikarna Samlat och Nya: samlade spellistor som visas som de andra
        listorna."""
        self.collection_pages = {}
        self.collections_pending = False
        for collection in COLLECTIONS:
            page = ChartPage(collection["title"])
            page.sync_list.get_child().set_label("Synka alla")
            page.sync_list.set_tooltip_text("Synka alla listor du synkar")
            page.empty_sync.set_label("Synka alla")
            for button in (page.sync_list, page.empty_sync):
                button.connect("clicked", lambda *_: None if self.reporter else self.on_sync())
            chart = {"name": collection["name"], "playlist": collection["name"]}
            page.play_playlist.connect("clicked", lambda *_, c=chart: self.on_play_playlist(c))
            self.stack.add_titled_with_icon(page, collection["name"], collection["tab"],
                                            "view-list-symbolic")
            self.pages[collection["name"]] = page
            self.wire_page(page)
            self.collection_pages[collection["key"]] = page

    def build_review_page(self):
        """Fliken Att granska, som bara syns när ⚠ är intryckt."""
        page = ChartPage(REVIEW)
        for button in (page.sync_list, page.play_playlist, page.empty_sync):
            button.set_visible(False)
        self.stack.add_titled_with_icon(page, REVIEW, REVIEW, "dialog-warning-symbolic")
        self.stack.get_page(page).set_visible(False)
        self.pages[REVIEW] = page
        self.wire_page(page)
        self.review_page = page
        self.review_return = None
        self.stack.connect("notify::visible-child-name", self.on_tab_changed)

    def on_tab_changed(self, *_):
        # Går du till en annan flik stängs granskningen, och fliken döljs.
        if self.stack.get_visible_child_name() != REVIEW and self.review_button.get_active():
            self.review_return = None
            self.review_button.set_active(False)

    def show_review(self, keep=False):
        """Låtarna som saknas eller matchar osäkert på alla listor som visas,
        och jullåtarna, utan dubbletter. Byggs av raderna i flikarna, så den
        visar samma sak som de. En låt du har rättat försvinner härifrån."""
        found = {}
        for name, page in self.pages.items():
            stack_page = self.stack.get_page(page)
            christmas = page is self.collection_pages["jul"]
            if not stack_page.get_visible() or (name not in CHARTS_BY_NAME and not christmas):
                continue  # Samlat och Nya har samma rader som listorna
            label = "Jul" if christmas else name
            for row in page.rows.values():
                if row.needs_review():
                    key = dl.choice_key(row.artist, row.song_title)
                    found.setdefault(key, {"row": row, "sources": []})["sources"].append(
                        (label, row.position))
        page = self.review_page
        if not found:
            page.rows = {}
            page.empty.set_title("Inget att granska")
            page.empty.set_description("Alla låtar på listorna har säkra träffar.")
            page.set_visible_child_name("empty")
            self.on_review_count(page, 0)
            return
        songs = list(found.values())
        page.show_chart(None, [(s["row"].artist, s["row"].song_title) for s in songs], None,
                        keep=keep, subtitle=f"{len(songs)} låtar som saknas eller matchar "
                                            "osäkert, från alla listor")
        for position, song in enumerate(songs, 1):
            row, source = page.rows[position], song["row"]
            row.info = " · ".join(f"{name} {pos}" for name, pos in song["sources"])
            row.set_state(source.state, getattr(source, "match", None), score=source.score)
            row.set_video(source.video)

    def show_collections(self, keep=False):
        """Visar Samlat och Nya. Räknas fram lokalt, utan anrop, så de visar
        direkt vad en blockering eller ett nytt val gör."""
        self.collections_pending = False
        history, choices, blocked = dl.load_history(), dl.load_choices(), dl.load_blocked()
        for collection in COLLECTIONS:
            page = self.collection_pages[collection["key"]]
            on = self.state[collection["key"]] and in_season(collection)
            self.stack.get_page(page).set_visible(on)
            if not on:
                continue
            christmas = collection.get("christmas", False)
            songs, names = dl.combined_songs(self.state["listor"],
                                             only_new=collection["only_new"],
                                             christmas=christmas)
            if not songs:
                page.show_message(collection["empty"])
                page.finish(collection["empty"])
                continue
            page.show_chart(None, [(s["artist"], s["title"]) for s in songs], None, keep=keep,
                            subtitle=collection["subtitle"].format(n=len(songs),
                                                                   names=", ".join(names)))
            for position, song in enumerate(songs, 1):
                row = page.rows[position]
                row.info = " · ".join(f"{name} {pos}" for name, pos in song["sources"])
                source = history.get(song["sources"][0][0]) or {}
                if christmas:
                    # Jullåtarna hoppas över på listorna, men inte här.
                    # En vald version visas som ditt val.
                    self.restore_state(row, {k: {"videoId": v["videoId"],
                                                 "match": v.get("match")}
                                             for k, v in choices.items() if v.get("videoId")},
                                       blocked, source.get("christmas_videos") or {})
                else:
                    self.restore_state(row, choices, blocked, source.get("matches") or {})
                if row.state is None:
                    row.set_match(None)  # visar källraden även utan sparad matchning
                row.set_video(song["video"])
        if self.review_button.get_active():
            self.show_review(keep=True)
        return GLib.SOURCE_REMOVE

    def refresh_collections(self):
        """Uppdaterar Samlat och Nya, en gång per varv även vid många ändringar."""
        if not self.collections_pending:
            self.collections_pending = True
            GLib.idle_add(lambda: self.show_collections(keep=True))

    def write_collection(self, collection):
        """Skapar eller uppdaterar en samlad spellista direkt, utan synk. Den
        byggs av det listorna redan har hittat, så det krävs bara inloggningen
        och två anrop, inga sökningar."""
        if self.reporter:
            return  # synken som pågår uppdaterar den när den är klar

        def work():
            try:
                yt = dl.optional_login()
                if yt is None:
                    on_main(self.toast, f"Inte inloggad. {collection['name']} skapas vid "
                                        "nästa synk.")
                    return
                message = collection["update"](yt, self.state["listor"])
                on_main(self.toast, f"Uppdaterade {message}." if message
                        else f"{collection['name']} är redan aktuell.")
                on_main(self.refresh_collections)  # t.ex. jullåtar som just söktes fram
            except Exception as e:  # noqa: BLE001 – visa felet i stället för att tyst misslyckas
                on_main(self.toast, f"Kunde inte uppdatera {collection['name']}: {e}")
        threading.Thread(target=work, daemon=True).start()

    def load_history(self):
        """Visar de sparade listorna, Samlat och Nya. Det görs efter att
        fönstret har visats: fliken som syns först, sedan de andra en i taget.
        Därefter startar kontrollerna i bakgrunden."""
        self.show_tabs()
        selected = dl.charts_for(self.state["listor"])
        if selected:
            self.stack.set_visible_child_name(selected[0]["name"])
        first = self.stack.get_visible_child_name()
        history = dl.load_history()
        names = [name for name in CHARTS_BY_NAME if history.get(name)]
        for name in names:
            self.pages[name].show_loading("Läser in…")
        for collection in COLLECTIONS:
            if self.state[collection["key"]] and in_season(collection):
                self.collection_pages[collection["key"]].show_loading("Läser in…")
        order = sorted(names, key=lambda name: name != first) + [None]

        def step():
            name = order.pop(0)
            if name:
                self.show_saved([name])
                return GLib.SOURCE_CONTINUE
            self.show_collections()
            self.watch_history()
            self.start_background()
            return GLib.SOURCE_REMOVE

        # Låg prioritet, så att GTK hinner rita fönstret mellan varje lista.
        def begin(*_):
            self.disconnect(handler)
            GLib.idle_add(step, priority=GLib.PRIORITY_LOW)
        handler = self.connect("map", begin)

    @staticmethod
    def history_signature(history):
        """Det i de sparade listorna som syns i flikarna: vecka, låtar och
        vilka som kommer tillbaka."""
        return {name: (entry.get("date"), entry.get("tracks"), entry.get("limit"),
                       entry.get("returning"))
                for name, entry in history.items() if isinstance(entry, dict)}

    def watch_history(self):
        """Den automatiska synken kan köra medan appen är öppen. När den har
        sparat en ny lista visas den här också, utan att appen startas om."""
        self.history_seen = self.history_signature(dl.load_history())
        self.history_timer = 0
        self.history_monitor = Gio.File.new_for_path(str(dl.HISTORY_FILE)).monitor_file(
            Gio.FileMonitorFlags.WATCH_MOVES, None)
        self.history_monitor.connect("changed", self.on_history_changed)

    def on_history_changed(self, *_):
        # Filen skrivs i flera steg. Vänta tills det har varit tyst en stund.
        if self.history_timer:
            GLib.source_remove(self.history_timer)
        self.history_timer = GLib.timeout_add(1000, self.reload_history)

    def reload_history(self):
        self.history_timer = 0
        history = dl.load_history()
        if not history or self.reporter:
            # Halvskriven fil, eller appens egen synk, som redan visar listorna.
            return GLib.SOURCE_REMOVE
        seen, self.history_seen = self.history_seen, self.history_signature(history)
        changed = [name for name, value in self.history_seen.items()
                   if name in CHARTS_BY_NAME and seen.get(name) != value]
        if changed:
            self.show_saved(changed, keep=True)
            self.refresh_collections()
            self.refresh_stats()
        return GLib.SOURCE_REMOVE

    def show_saved(self, names, keep=False):
        """Visar de sparade listorna för names. Med keep behålls rullningen."""
        history, choices, blocked = dl.load_history(), dl.load_choices(), dl.load_blocked()
        for name in names:
            page, saved = self.pages[name], history.get(name)
            if saved:
                # Med topp N visas bara de placeringar som behövs för N låtar.
                tracks, previous = dl.visible_part(
                    [tuple(t) for t in saved["tracks"]], saved.get("previous"),
                    saved.get("limit"), choices, blocked)
                page.show_chart(saved["date"], tracks,
                                dl.compute_changes(previous, tracks, saved.get("returning")),
                                note="Senast synkade lista. Tryck på Synka för att "
                                     "hämta veckans.", keep=keep)
                videos, stats = saved.get("videos") or {}, saved.get("stats") or {}
                for row in page.rows.values():
                    key = dl.choice_key(row.artist, row.song_title)
                    row.set_stats(stats.get(key))
                    row.set_video((choices.get(key) or {}).get("videoId") or videos.get(key))
                    self.restore_state(row, choices, blocked, saved.get("matches") or {})

    @staticmethod
    def restore_state(row, choices, blocked, matches):
        """Visar samma sak som efter synken: blockerad, ditt val, eller
        matchningsvärdet och versionen som sökningen hittade."""
        key = dl.choice_key(row.artist, row.song_title)
        choice = choices.get(key) or {}
        blocker = dl.blocked_by(row.artist, row.song_title, blocked)
        if blocker:
            row.set_state("blocked", blocker)
        elif choice.get("skip"):
            row.set_state("skipped", choice.get("until"))
        elif choice:
            row.set_state("chosen", choice.get("match"))
        elif key in matches:
            found = matches[key]
            if found.get("match"):
                row.set_state("found", found["match"], score=found.get("score", 0))
            else:
                row.set_state("missing", None)

    # --- Inställningar ----------------------------------------------------

    def on_play_playlist(self, chart):
        collection = next((c for c in COLLECTIONS if c["name"] == chart["name"]), None)
        if collection:
            self.play_collection(collection)
            return
        playlist_id = dl.saved_playlist_id(chart)
        if playlist_id:
            open_in_browser(self, dl.playlist_url(playlist_id))
            return
        self.toast(f"Letar upp {chart['playlist']} på YouTube Music…")

        def work():
            try:
                yt = dl.optional_login()
                found = dl.find_playlist_id(chart, yt) if yt else None
                on_main(done, found, yt is not None)
            except Exception as e:  # noqa: BLE001 – visa felet i stället för att tyst misslyckas
                on_main(self.toast, f"Kunde inte nå YouTube Music: {e}")

        def done(found, logged_in):
            if found:
                open_in_browser(self, dl.playlist_url(found))
            elif not logged_in:
                self.toast("Inte inloggad på YouTube Music. Synka en gång för att logga in.")
            else:
                self.toast(f"{chart['playlist']} finns inte på YouTube Music än. Synka först.")
        threading.Thread(target=work, daemon=True).start()

    def play_collection(self, collection):
        """Spelar Samlat eller Nya. Spellistan skapas om den saknas och
        uppdateras om den är gammal, utan att söka, och öppnas sedan."""
        chart = {"name": collection["name"], "playlist": collection["name"]}
        self.toast(f"Förbereder {collection['name']}…")

        def work():
            try:
                yt = dl.optional_login()
                if yt is None:
                    on_main(self.toast, "Inte inloggad på YouTube Music. Synka en gång för "
                                        "att logga in.")
                    return
                message = collection["update"](yt, self.state["listor"])
                on_main(done, dl.saved_playlist_id(chart), message)
            except Exception as e:  # noqa: BLE001 – visa felet i stället för att tyst misslyckas
                on_main(self.toast, f"Kunde inte nå YouTube Music: {e}")

        def done(playlist_id, message):
            if not playlist_id:
                self.toast(f"Det finns inga låtar att lägga i {collection['name']} än.")
                return
            if message:
                self.toast(f"Uppdaterade {message}.")
            open_in_browser(self, dl.playlist_url(playlist_id))
        threading.Thread(target=work, daemon=True).start()

    def wire_page(self, page):
        """Kopplar en flik till fönstret: siffran för låtar att granska, och
        Delete och Ctrl+P för låten du står på i listan."""
        page.on_review_count = self.on_review_count
        keys = Gtk.ShortcutController()
        for trigger, action in (("Delete", self.block_focused), ("<Control>p", self.play_focused)):
            keys.add_shortcut(Gtk.Shortcut(
                trigger=Gtk.ShortcutTrigger.parse_string(trigger),
                action=Gtk.CallbackAction.new(lambda *_, a=action, p=page: a(p) or True)))
        page.tracks.add_controller(keys)

    def block_focused(self, page):
        row = page.focused_row()
        if row and row.state not in HIDDEN_STATES:
            self.on_block_song(row.artist, row.song_title)

    def play_focused(self, page):
        row = page.focused_row()
        if row:
            row.on_play()

    def on_review_count(self, page, count):
        """Fliken visar hur många låtar som behöver granskas, t.ex. "Singlar (2)".
        Siffran står i namnet, eftersom flikarnas egna märken ritas ovanpå
        texten och trycker ihop den."""
        stack_page = self.stack.get_page(page)
        base = getattr(page, "tab_title", None) or stack_page.get_title()
        page.tab_title = base
        stack_page.set_title(f"{base} ({count})" if count else base)

    def on_review(self, button):
        """⚠ visar fliken Att granska, med låtarna från alla listor."""
        stack_page = self.stack.get_page(self.review_page)
        if button.get_active():
            current = self.stack.get_visible_child_name()
            if current != REVIEW:
                self.review_return = current
            self.show_review()
            stack_page.set_visible(True)
            self.stack.set_visible_child_name(REVIEW)
        else:
            back = self.review_return
            self.review_return = None
            stack_page.set_visible(False)
            if back and self.stack.get_child_by_name(back) and \
                    self.stack.get_page(self.stack.get_child_by_name(back)).get_visible():
                self.stack.set_visible_child_name(back)

    def show_report(self, done):
        """En kort sammanfattning efter synken, med en knapp till det som
        behöver granskas."""
        parts = []
        for name, report in self.report.items():
            bits = ([f"{report['new']} nya"] if report["new"] else []) \
                + ([f"{report['review']} att granska"] if report["review"] else [])
            if bits:
                parts.append(f"{name} {' · '.join(bits)}")
        text = f"{done} {'; '.join(parts)}." if parts else done
        review = any(r["review"] for r in self.report.values())
        toast = Adw.Toast(title=GLib.markup_escape_text(text), timeout=8,
                          button_label="Granska" if review else None)
        if review:
            def go(*_):
                if self.review_button.get_active():
                    self.show_review()
                else:
                    self.review_button.set_active(True)
            toast.connect("button-clicked", go)
        self.toast_overlay().add_toast(toast)

    def on_tab(self, number):
        """Ctrl+1–9 byter till flik nummer number bland de synliga."""
        pages = [page.get_name() for page in self.stack.get_pages() if page.get_visible()]
        if number <= len(pages):
            self.stack.set_visible_child_name(pages[number - 1])

    def on_shortcuts(self, *_):
        dialog = Adw.ShortcutsDialog()
        for title, items in (
            ("Synka och lyssna", [("Synka", "<Control>r"),
                                  ("Spela låten du står på", "<Control>p")]),
            ("Listor", [("Byt flik", "<Control>1...<Control>9"),
                        ("Sök i listan", "<Control>f"),
                        ("Granska låtar från alla listor", "<Control>u"),
                        ("Blockera låten du står på", "Delete")]),
            ("Programmet", [("Kortkommandon", "<Control>question"),
                            ("Stäng fönstret", "<Control>w"),
                            ("Avsluta", "<Control>q")]),
        ):
            section = Adw.ShortcutsSection(title=title)
            for label, accel in items:
                section.add(Adw.ShortcutsItem(title=label, accelerator=accel))
            dialog.add(section)
        dialog.present(self)

    def on_search_list(self, entry):
        for page in self.pages.values():
            page.set_filter(entry.get_text())

    def on_search_toggled(self, bar, _):
        if not bar.get_search_mode():
            self.search_entry.set_text("")

    def on_lista(self, active, key):
        chosen = set(self.state["listor"]) | {key} if active \
            else set(self.state["listor"]) - {key}
        self.state["listor"] = [k for k in dl.CHARTS if k in chosen]
        self.save_settings()
        self.refresh_chips()
        self.show_tabs()
        self.refresh_collections()
        self.sync_button.set_sensitive(bool(self.state["listor"]))
        if active:
            self.stack.set_visible_child_name(dl.CHARTS[key]["name"])

    def show_tabs(self):
        """Flikar visas bara för listor som synkas. Står du på en lista som
        slutar synkas byter fönstret till den första som syns."""
        for key, chart in dl.CHARTS.items():
            self.stack.get_page(self.pages[chart["name"]]).set_visible(
                key in self.state["listor"])
        visible = [p.get_name() for p in self.stack.get_pages() if p.get_visible()]
        if visible and self.stack.get_visible_child_name() not in visible:
            self.stack.set_visible_child_name(visible[0])

    def refresh_chips(self):
        """Lägger listorna som synkas överst och de andra under "Ej synkat"."""
        for box in (self.synced_box, self.collections_box, self.unsynced_box):
            box.remove_all()
        unsynced = 0
        for key, chart in dl.CHARTS.items():
            active = key in self.state["listor"]
            widget = self.list_chip(key, chart, active)
            (self.synced_box if active else self.unsynced_box).append(widget)
            unsynced += not active
        for collection in COLLECTIONS:
            if not in_season(collection):
                continue
            active = self.state[collection["key"]]
            widget = chip(collection["tab"], active,
                          lambda on, c=collection: self.later(self.on_collection, c, on))
            widget.set_tooltip_text(f"Spellistan \"{collection['name']}\": "
                                    f"{collection['subtitle'].format(n='alla', names='listorna')}"
                                    .replace("alla nya", "de nya"))
            (self.collections_box if active else self.unsynced_box).append(widget)
            unsynced += not active
        if not self.state["listor"]:
            self.synced_box.append(Gtk.Label(label="Inga listor synkas", css_classes=["dim-label"]))
        self.collections_heading.set_visible(any(self.state[c["key"]] and in_season(c)
                                                 for c in COLLECTIONS))
        self.collections_box.set_visible(self.collections_heading.get_visible())
        self.unsynced.set_label(f"Ej synkat ({unsynced})")
        self.unsynced.set_visible(bool(unsynced))

    def list_chip(self, key, chart, active):
        """Knappen för en lista. Singlar har dessutom antalet låtar bredvid."""
        button = chip(chart["name"], active, lambda on: self.later(self.on_lista, on, key))
        button.set_tooltip_text(f"{dl.SOURCES[chart['source']]}, synkas till spellistan "
                                f"\"{chart['playlist']}\"" if active else
                                f"Klicka för att synka {chart['name']}")
        if not active or "limit" not in chart:
            return button
        setting = chart["limit"]
        count = Gtk.MenuButton(label=str(self.state.get(setting) or chart["size"]),
                               tooltip_text=f"Hur många av listans {chart['size']} låtar "
                                            "som tas med")
        count.add_css_class("chip-count")
        spin = Adw.SpinRow.new_with_range(1, chart["size"], 5)
        spin.set_title("Antal låtar")
        spin.set_subtitle(f"Av listans {chart['size']}, räknat bland låtar som inte är "
                          "blockerade")
        spin.set_value(self.state.get(setting) or chart["size"])

        def changed(*_):
            value = int(spin.get_value())
            self.state[setting] = value
            self.save_settings()
            count.set_label(str(value))
        spin.connect("notify::value", changed)
        listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, width_request=280,
                              css_classes=["boxed-list"])
        listbox.append(spin)
        count.set_popover(Gtk.Popover(child=listbox))
        linked = Gtk.Box(css_classes=["linked"], halign=Gtk.Align.START)
        linked.append(button)
        linked.append(count)
        return linked

    @staticmethod
    def later(func, *args):
        """Kör func när knappens klick är klart, eftersom knapparna byggs om."""
        GLib.idle_add(lambda: func(*args) or GLib.SOURCE_REMOVE)

    def on_collection(self, collection, on):
        self.state[collection["key"]] = on
        self.save_settings()
        self.refresh_chips()
        self.show_collections()
        if on:
            self.stack.set_visible_child_name(collection["name"])
            self.write_collection(collection)

    def on_switch(self, row, _, key):
        self.state[key] = row.get_active()
        if key in SAVED_KEYS:
            self.save_settings()
        collection = next((c for c in COLLECTIONS if c["key"] == key), None)
        if collection:
            self.show_collections()
            if row.get_active():
                self.stack.set_visible_child_name(collection["name"])
                self.write_collection(collection)

    def update_blocked_rows(self):
        """Visar ändrade blockeringar i dialogen, om den är öppen."""
        if self.blocked_dialog:
            self.blocked_dialog.refresh()

    def on_show_blocked(self, *_):
        self.blocked_dialog = BlockedDialog(self.on_block, self.on_unblock)
        self.blocked_dialog.connect("closed", lambda *_: setattr(self, "blocked_dialog", None))
        self.blocked_dialog.present(self)

    def mark_blocked_rows(self):
        """Visar direkt vilka låtar som blockeras. Spellistorna ändras vid
        nästa synk."""
        self.refresh_collections()
        blocked = dl.load_blocked()
        for page in self.pages.values():
            for row in page.rows.values():
                blocker = dl.blocked_by(row.artist, row.song_title, blocked)
                if blocker:
                    row.set_state("blocked", blocker)

    def on_block(self, artist):
        if not dl.block_artist(artist):
            self.toast(f"{artist} är redan blockerad.")
            return
        self.update_blocked_rows()
        self.mark_blocked_rows()
        later = "" if self.state["direkt"] else " Spellistorna ändras vid nästa synk."
        toast = Adw.Toast(title=GLib.markup_escape_text(f"{artist} är blockerad.{later}"),
                          button_label="Ångra")
        toast.connect("button-clicked", lambda *_: self.on_unblock(artist, quiet=True))
        self.toast_overlay().add_toast(toast)
        if self.state["direkt"]:
            self.changed("")

    def on_unblock(self, artist, quiet=False):
        dl.unblock_artist(artist)
        self.update_blocked_rows()
        blocked = dl.load_blocked()
        for page in self.pages.values():
            for row in page.rows.values():
                if row.state == "blocked" and \
                        not dl.blocked_by(row.artist, row.song_title, blocked):
                    row.set_state("later", None)
        self.changed("" if quiet else f"{artist} är inte längre blockerad.")

    def changed(self, what):
        """Något som påverkar spellistorna har ändrats. Med "Ändra spellistorna
        direkt" uppdateras de nu, annars vid nästa synk."""
        self.refresh_collections()
        if not self.state["direkt"]:
            self.toast(f"{what} Spellistorna ändras vid nästa synk.".strip())
            return
        if self.reporter:
            self.toast(f"{what} Spellistorna ändras när synken är klar.".strip())
            return
        self.toast(f"{what} Uppdaterar spellistorna…".strip())
        self.live_dirty = True
        if self.live_running:
            return  # körningen som pågår tar med ändringen
        self.live_running = True

        def work():
            messages, needs_sync, error = [], [], None
            while self.live_dirty:
                self.live_dirty = False
                try:
                    yt = dl.optional_login()
                    if yt is None:
                        error = "Inte inloggad på YouTube Music. Spellistorna ändras vid nästa synk."
                        break
                    messages, needs_sync = dl.update_playlists(yt)
                except Exception as e:  # noqa: BLE001 – visa felet i stället för att tyst misslyckas
                    error = f"Kunde inte ändra spellistorna: {e}. De ändras vid nästa synk."
                    break
            on_main(done, messages, needs_sync, error)

        def done(messages, needs_sync, error):
            self.live_running = False
            if error:
                self.toast(error)
                return
            self.refresh_collections()  # t.ex. jullåtar som just söktes fram
            if messages:
                self.toast("Uppdaterat: " + "; ".join(messages) + ".")
                # Med topp N kan en ny låt ha kommit in under strecket.
                self.show_saved([c["name"] for c in dl.CHARTS.values() if "limit" in c],
                                keep=True)
            if needs_sync:
                self.dismiss_needs_sync()
                toast = Adw.Toast(title=GLib.markup_escape_text(dl.needs_sync_text(needs_sync)),
                                  button_label="Synka nu", timeout=0)
                toast.connect("button-clicked",
                              lambda *_: None if self.reporter else self.on_sync())
                toast.connect("dismissed", lambda t: setattr(self, "needs_sync_toast", None)
                              if self.needs_sync_toast is t else None)
                self.needs_sync_toast = toast
                self.toast_overlay().add_toast(toast)
            elif not messages:
                self.toast("Spellistorna var redan uppdaterade.")
        threading.Thread(target=work, daemon=True).start()

    def dismiss_needs_sync(self):
        """Tar bort notisen om att spellistorna måste synkas, om den visas."""
        if self.needs_sync_toast:
            toast, self.needs_sync_toast = self.needs_sync_toast, None
            toast.dismiss()

    def changed_quietly(self):
        """Som changed, men utan egen notis när det redan visas en (med Ångra)."""
        self.refresh_collections()
        if self.state["direkt"] and not self.reporter:
            self.changed("")

    def set_choices_editable(self, editable):
        """Under en synk sparar synken sina egna val när den är klar, så
        ändringar av valen under tiden skulle skrivas över."""
        for name in ("rematch", "block-song", "skip-until", "forget-choice", "choices",
                     "import"):
            self.lookup_action(name).set_enabled(editable)

    def on_rematch(self, artist, title):
        """Välj en annan träff för en låt, utan att synka."""
        found = []

        def search(query=None):
            def work():
                try:
                    clients = [dl.search_client()]
                    login = dl.optional_login()
                    if login:
                        clients.append(login)
                    result = dl.search_songs(clients, artist, title, query=query)
                    on_main(show, result)
                except Exception as e:  # noqa: BLE001 – visa felet i stället för att hänga
                    on_main(failed, e)
            threading.Thread(target=work, daemon=True).start()

        def show(result):
            found[:] = result
            dialog.show(None, artist, title, candidates(result))

        def failed(error):
            dialog.force_close()
            self.toast(f"Kunde inte söka på YouTube Music: {error}")

        def answer(reply):
            kind, value = reply
            if kind == "search":
                search(value)
                return
            dialog.force_close()
            if kind == "cancel" or (kind == "skip" and not found):
                return
            chosen = found[value][0] if kind == "pick" else None
            dl.save_choice(artist, title, chosen)
            match = dl.describe(chosen) if chosen else None
            key = dl.choice_key(artist, title)
            # En jullåt får sin version men hoppas fortfarande över på listorna.
            saved = dl.load_choices().get(key) or {}
            christmas = self.collection_pages["jul"]
            for page in self.pages.values():
                for row in page.rows.values():
                    if dl.choice_key(row.artist, row.song_title) == key:
                        if saved.get("skip") and chosen and page is not christmas \
                                and page is not self.review_page:
                            row.set_state("skipped", saved.get("until"))
                            continue
                        row.set_state("chosen" if chosen else "skipped", match)
                        row.set_video(chosen["videoId"] if chosen else None)
            self.changed("Valet är sparat.")

        dialog = ChoiceDialog(answer, stop_label="Avbryt")
        dialog.show(None, artist, title, [])
        dialog.set_busy(True)
        dialog.present(self)
        search()

    def on_block_song(self, artist, title, until=None):
        """Blockerar en enstaka låt. Det är samma sak som att hoppa över den, så
        den syns bland sparade val och kan ångras där. Med until (ÅÅÅÅ-MM-DD)
        hoppas den bara över till och med det datumet."""
        key = dl.choice_key(artist, title)
        before = dl.load_choices().get(key)
        dl.save_choice(artist, title, None, until)
        for page in self.pages.values():
            for row in page.rows.values():
                if dl.choice_key(row.artist, row.song_title) == key:
                    row.set_state("skipped", until)
        later = "" if self.state["direkt"] else " Spellistan ändras vid nästa synk."
        done = (f"{title} hoppas över till och med {dl.short_date(until)}." if until
                else f"{title} är blockerad.")
        toast = Adw.Toast(title=GLib.markup_escape_text(done + later), button_label="Ångra")

        def undo(*_):
            if before:
                dl.restore_choices({key: before})
            else:
                dl.remove_choice(key)
            for page in self.pages.values():
                for row in page.rows.values():
                    if dl.choice_key(row.artist, row.song_title) == key:
                        if before:
                            row.set_state("chosen", before.get("match"))
                        else:
                            row.set_state("later", None)
            self.changed_quietly()
        toast.connect("button-clicked", undo)
        self.toast_overlay().add_toast(toast)
        self.changed_quietly()

    def on_forget_choice(self, key):
        dl.forget_choices(key)
        for page in self.pages.values():
            for row in page.rows.values():
                if dl.choice_key(row.artist, row.song_title) == key:
                    row.set_state("later", None)
        self.changed("Valet är glömt.")

    def update_schedule_row(self):
        """Visar om schemat är aktivt och när det körs nästa gång."""
        upcoming = dl.schedule_next()
        with self.schedule.handler_block(self.schedule_handler):
            self.schedule.set_active(upcoming is not None)
        self.schedule_next.set_visible(upcoming is not None)
        self.schedule_next.set_label(f"Nästa koll: {dl.format_time(upcoming)}" if upcoming
                                   else "Av")
        # Läs om tiden när den har passerat, annars står den kvar på en
        # körning som redan har varit.
        if self.schedule_timer:
            GLib.source_remove(self.schedule_timer)
            self.schedule_timer = 0
        if upcoming:
            wait = max(int((upcoming - datetime.now()).total_seconds()) + 30, 30)
            self.schedule_timer = GLib.timeout_add_seconds(wait, self.on_schedule_timer)

    def on_schedule_timer(self):
        self.schedule_timer = 0
        self.update_schedule_row()
        return GLib.SOURCE_REMOVE

    def on_schedule(self, row, _):
        try:
            if row.get_active():
                dl.enable_schedule()
                if not dl.PROFILE_DIR.exists():
                    self.toast("Synka en gång först, så att du loggar in på YouTube Music.")
                else:
                    self.toast("Synkar automatiskt efter sändningarna.")
            else:
                dl.disable_schedule()
                self.toast("Den automatiska synken är avstängd.")
        except (dl.SyncError, OSError) as e:
            self.toast(str(e))
        self.update_schedule_row()

    def save_settings(self):
        saved = {**dl.load_settings(), **{k: self.state[k] for k in SAVED_KEYS}}
        dl.save_settings({k: v for k, v in saved.items() if v != dl.DEFAULTS[k]})

    def on_show_choices(self, *_):
        self.choices_dialog = SavedChoicesDialog(self.remove_saved_choice,
                                                 self.clear_saved_choices)
        self.choices_dialog.connect("closed", lambda *_: setattr(self, "choices_dialog", None))
        self.choices_dialog.present(self)

    def refresh_choices(self):
        """Visar ändrade val överallt: i dialogen och på låtarnas rader."""
        if getattr(self, "choices_dialog", None):
            self.choices_dialog.refresh()
        choices = dl.load_choices()
        for page in self.pages.values():
            for row in page.rows.values():
                if row.state in ("chosen", "skipped") and \
                        dl.choice_key(row.artist, row.song_title) not in choices:
                    row.set_state("later", None)

    def remove_saved_choice(self, key):
        removed = dl.remove_choice(key)
        if removed is None:
            return
        self.refresh_choices()
        artist, title = dl.choice_names().get(key, (None, key))
        self.undo_toast(f"Valet för {title} är borttaget.", {key: removed})
        self.changed_quietly()

    def clear_saved_choices(self):
        choices = dl.load_choices()
        dialog = Adw.AlertDialog(
            heading="Rensa alla sparade val?",
            body=f"Dina val för {len(choices)} låtar tas bort, även låtar du har hoppat "
                 "över. De söks på nytt vid nästa synk.")
        dialog.add_response("cancel", "Avbryt")
        dialog.add_response("clear", "Rensa alla")
        dialog.set_response_appearance("clear", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_close_response("cancel")

        def response(_, answer):
            if answer == "clear":
                dl.CHOICES_FILE.unlink(missing_ok=True)
                self.refresh_choices()
                self.undo_toast(f"Alla {len(choices)} sparade val är borttagna.", choices)
                self.changed_quietly()
        dialog.connect("response", response)
        dialog.present(self.choices_dialog or self)

    def undo_toast(self, text, removed):
        """En notis med Ångra, som lägger tillbaka de borttagna valen."""
        toast = Adw.Toast(title=GLib.markup_escape_text(text), button_label="Ångra",
                          timeout=8)

        def undo(*_):
            dl.restore_choices(removed)
            if self.choices_dialog:
                self.choices_dialog.refresh()
            for page in self.pages.values():
                for row in page.rows.values():
                    value = removed.get(dl.choice_key(row.artist, row.song_title))
                    if value and row.state == "later":
                        row.set_state("skipped" if value.get("skip") else "chosen",
                                      value.get("until") or value.get("match"))
            self.changed_quietly()
        toast.connect("button-clicked", undo)
        self.toast_overlay().add_toast(toast)

    def on_about(self, *_):
        Adw.AboutDialog(
            application_name="Topplistor SV", application_icon=APP_ID, version=VERSION,
            comments="Synkar Svensktoppen från Sveriges Radio och Singlar, Heatseeker "
                     "och Svenskt Topp-20 från Sverigetopplistan till spellistor på "
                     "YouTube Music.",
            website="https://github.com/darkvinge/topplistor_sv",
            license_type=Gtk.License.GPL_3_0).present(self)

    def refresh_stats(self):
        """Hämtar statistiken som saknas för de sparade listorna i bakgrunden,
        så att den syns utan att synka."""
        window = self

        class Stats:
            def message(self, text):
                pass

            def chart_stats(self, name, stats):
                on_main(window.on_chart_stats, name, stats)

        threading.Thread(target=dl.refresh_stats, args=(Stats(),), daemon=True).start()

    # --- Appens paket ------------------------------------------------------

    def check_packages(self):
        """Kollar i bakgrunden om appens egna Python-paket har nya versioner,
        högst en gång per dygn, och visar i så fall en banner."""
        def work():
            on_main(self.show_updates, dl.outdated_packages())
        threading.Thread(target=work, daemon=True).start()

    def show_updates(self, packages):
        self.updates = packages
        if packages:
            self.update_banner.set_title(GLib.markup_escape_text(
                f"Nya versioner av {dl.package_names(packages)} finns."))
        self.update_banner.set_revealed(bool(packages))

    def on_show_updates(self, *_):
        busy = bool(self.reporter or self.live_running)
        body = (f"{dl.package_lines(self.updates)}\n\nAppen stängs och startar igen när "
                "paketen är uppdaterade. Det tar oftast under en minut, längre om "
                "webbläsaren för inloggningen också behöver uppdateras.")
        if busy:
            body += "\n\nVänta tills synken eller ändringen av spellistorna är klar."
        dialog = Adw.AlertDialog(heading="Uppdatera appens paket?", body=body)
        dialog.add_response("later", "Inte nu")
        dialog.add_response("update", "Uppdatera")
        dialog.set_response_appearance("update", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_response_enabled("update", not busy)
        dialog.set_default_response("update")
        dialog.connect("response", self.on_update_response)
        dialog.present(self)

    def on_update_response(self, _dialog, response):
        if response == "later":
            # Bara tills appen startas nästa gång, så att den påminner igen.
            self.update_banner.set_revealed(False)
        elif response == "update" and not (self.reporter or self.live_running):
            app = self.get_application()
            app.update_after_quit = True
            app.quit()

    # --- Inloggning ---------------------------------------------------------

    def show_login(self, state, name=None):
        """state är "checking", "waiting" (webbläsaren är öppen), "in" eller "out"."""
        label, button, action = {
            "checking": ("Kontrollerar inloggningen…", "Logga in", None),
            "waiting": ("Logga in i webbläsarfönstret som öppnades.", "Logga in", None),
            "in": (f"Inloggad som {name}" if name else "Inloggad", "Logga ut", "win.logout"),
            "out": ("Inte inloggad. Inloggningen behövs för att ändra spellistorna.",
                    "Logga in", "win.login"),
        }[state]
        self.account_label.set_label(label)
        self.account_button.set_label(button)
        self.account_button.set_action_name(action)
        self.account_button.set_sensitive(action is not None)
        if state == "out":
            self.account_button.add_css_class("suggested-action")
        else:
            self.account_button.remove_css_class("suggested-action")

    def check_login(self):
        """Tar reda på om du är inloggad, utan att öppna något fönster."""
        if not dl.PROFILE_DIR.exists():
            self.show_login("out")
            return
        self.show_login("checking")

        def work():
            yt = dl.optional_login()
            name = dl.account_name(yt) if yt else None
            on_main(self.show_login, "in" if yt else "out", name)
        threading.Thread(target=work, daemon=True).start()

    def check_browser(self):
        """Webbläsaren för inloggningen ska finnas. Saknas den, till exempel
        efter en ny playwright, hämtas den i bakgrunden."""
        def work():
            if dl.browser_ready():
                return
            on_main(self.browser_started)
            error = dl.install_browser(lambda pct: on_main(self.browser_progress, pct))
            on_main(self.browser_finished, error)
        threading.Thread(target=work, daemon=True).start()

    def browser_started(self):
        self.browser_busy = True
        self.sync_button.set_sensitive(False)
        self.account_button.set_sensitive(False)
        self.set_status("Hämtar webbläsaren för inloggningen…")

    def browser_progress(self, percent):
        self.set_status(f"Hämtar webbläsaren för inloggningen… {percent} %")

    def browser_finished(self, error):
        self.browser_busy = False
        self.sync_button.set_sensitive(bool(self.state["listor"]))
        if error:
            self.set_status(f"Kunde inte hämta webbläsaren: {error}")
            self.toast("Kunde inte hämta webbläsaren för inloggningen. Den hämtas igen "
                       "nästa gång appen startar.")
        else:
            self.status.set_visible(False)
        self.check_login()

    def browser_wait(self):
        """Sant, och säger till, om webbläsaren hämtas just nu."""
        if self.browser_busy:
            self.toast("Vänta tills webbläsaren för inloggningen är hämtad.")
        return self.browser_busy

    def on_login(self, *_):
        if self.reporter or self.browser_wait():
            return
        self.show_login("waiting")

        class Quiet:
            def message(self, text):
                pass

        def work():
            try:
                yt = dl.connect_ytmusic(Quiet())
            except dl.SyncError:
                on_main(self.show_login, "out")
                on_main(self.toast, "Ingen inloggning gjordes.")
                return
            except Exception as e:  # noqa: BLE001 – visa felet i stället för att hänga
                on_main(self.show_login, "out")
                on_main(self.toast, f"Kunde inte logga in: {e}")
                return
            name = dl.account_name(yt)
            on_main(self.show_login, "in", name)
            on_main(self.toast, f"Inloggad som {name}." if name else "Inloggad.")
        threading.Thread(target=work, daemon=True).start()

    def on_logout(self, *_):
        if self.reporter:
            return
        dialog = Adw.AlertDialog(
            heading="Logga ut från YouTube Music?",
            body="Inloggningen tas bort från den här datorn. Nästa synk ber dig logga in "
                 "igen, och den automatiska synken väntar tills du har gjort det. Dina "
                 "spellistor, val och inställningar påverkas inte.")
        dialog.add_response("cancel", "Avbryt")
        dialog.add_response("logout", "Logga ut")
        dialog.set_response_appearance("logout", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_close_response("cancel")

        def response(_, answer):
            if answer != "logout":
                return
            self.show_login("checking")

            def work():
                dl.logout()
                on_main(self.show_login, "out")
                on_main(self.toast, "Utloggad från YouTube Music.")
            threading.Thread(target=work, daemon=True).start()
        dialog.connect("response", response)
        dialog.present(self)

    # --- Flytta mellan datorer ----------------------------------------------

    def on_export(self, *_):
        dialog = Gtk.FileDialog(title="Exportera val och inställningar",
                                initial_name="topplistor_sv-"
                                + GLib.DateTime.new_now_local().format("%F") + ".json")

        def done(dialog, result):
            try:
                path = dialog.save_finish(result).get_path()
            except GLib.Error:
                return  # avbrutet
            try:
                count, blocked = dl.export_data(path)
            except OSError as e:
                self.toast(f"Kunde inte spara filen: {e.strerror}")
                return
            self.toast(f"Sparade {count} val, {blocked} blockerade artister och "
                       f"inställningarna i {Path(path).name}.")
        dialog.save(self, None, done)

    def on_import(self, *_):
        if self.reporter:
            return
        json_filter = Gtk.FileFilter(name="Export från Topplistor SV")
        json_filter.add_pattern("*.json")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(json_filter)
        dialog = Gtk.FileDialog(title="Importera val och inställningar", filters=filters)

        def done(dialog, result):
            try:
                path = dialog.open_finish(result).get_path()
            except GLib.Error:
                return
            try:
                choices, blocked, settings = dl.read_export(path)
            except (OSError, ValueError) as e:
                self.toast(f"Kunde inte läsa {Path(path).name}: "
                           f"{getattr(e, 'strerror', None) or e}")
                return
            self.confirm_import(path, choices, blocked, settings)
        dialog.open(self, None, done)

    def confirm_import(self, path, choices, blocked, settings):
        parts = [f"{len(choices)} sparade val", f"{len(blocked)} blockerade artister"]
        if settings:
            parts.append("inställningarna")
        dialog = Adw.AlertDialog(
            heading="Importera val och inställningar?",
            body=f"{Path(path).name} innehåller {', '.join(parts[:-1])} och {parts[-1]}. "
                 "Ett val för samma låt ersätts av det importerade, blockeringarna läggs "
                 "till dina, och inställningarna ersätter dina. Inloggningen flyttas inte "
                 "med.")
        dialog.add_response("cancel", "Avbryt")
        dialog.add_response("import", "Importera")
        dialog.set_response_appearance("import", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_close_response("cancel")

        def response(_, answer):
            if answer != "import":
                return
            try:
                count, new = dl.import_data(path)
            except (OSError, ValueError) as e:
                self.toast(f"Kunde inte importera: {getattr(e, 'strerror', None) or e}")
                return
            self.apply_imported()
            self.changed(f"Importerade {count} val och {new} nya blockerade artister.")
        dialog.connect("response", response)
        dialog.present(self)

    def apply_imported(self):
        """Visar importerade inställningar, val och blockeringar i fönstret."""
        saved = dl.load_settings()
        self.state.update({k: saved.get(k, dl.DEFAULTS[k]) for k in SAVED_KEYS})
        for key, check in self.checks.items():
            check.set_active(self.state[key])
        self.refresh_chips()
        self.show_tabs()
        self.show_collections()
        self.sync_button.set_sensitive(bool(self.state["listor"]))
        self.show_saved(list(CHARTS_BY_NAME), keep=True)
        self.refresh_choices()
        self.update_blocked_rows()

    # --- Synk -------------------------------------------------------------

    def on_sync(self, *_):
        # Synken gör det notisen ber om, så den behövs inte längre.
        self.dismiss_needs_sync()
        if self.reporter:
            self.reporter.cancel()
            self.sync_button.set_sensitive(False)
            self.sync_button.set_label("Avbryter…")
            return
        self.start_sync(self.state["listor"])

    def on_sync_one(self, key):
        """Synkar bara en lista, oavsett reglagen i sidopanelen."""
        self.dismiss_needs_sync()
        if not self.reporter:
            self.start_sync([key])

    def start_sync(self, listor, force=False, dry_run=False):
        """Startar en synk. force och dry_run gäller bara den här synken."""
        if self.browser_wait():
            return
        # Den samlade spellistan ska fortsätta gälla alla listor du synkar,
        # även när bara en av dem synkas nu.
        args = argparse.Namespace(**{**self.state, "listor": listor, "force": force,
                                     "dry_run": dry_run},
                                  schemalagd=False, valj_om=None,
                                  samlad_listor=self.state["listor"])
        self.set_list_buttons(False)
        self.set_choices_editable(False)
        self.report = {}  # lista -> {"new", "review"}, för sammanfattningen
        self.reporter = reporter = GuiReporter(self)
        self.current = None
        self.options.set_sensitive(False)
        self.sync_button.set_label("Avbryt")
        self.sync_button.remove_css_class("suggested-action")
        self.set_status("Startar…")
        self.start_pulse()
        if self.split.get_collapsed():
            self.split.set_show_sidebar(False)
        for chart in dl.charts_for(args.listor):
            self.pages[chart["name"]].show_loading("Väntar…")

        def work():
            try:
                dl.run(args, reporter)
                outcome = None
            except Cancelled:
                outcome = "Synken avbröts."
            except dl.SyncError as e:
                outcome = str(e)
            except Exception as e:  # noqa: BLE001 – visa allt i stället för att tyst dö
                outcome = f"Något gick fel: {e}"
            on_main(self.on_finished, outcome, args)

        threading.Thread(target=work, daemon=True).start()

    def set_list_buttons(self, sensitive):
        """"Synka listan" och Synka-knappens meny går inte att använda medan
        en synk pågår."""
        for name in ("sync-force", "sync-dry"):
            self.lookup_action(name).set_enabled(sensitive)
        for page in self.pages.values():
            page.sync_list.set_sensitive(sensitive)
            page.empty_sync.set_sensitive(sensitive)

    def on_finished(self, error, args):
        self.reporter = None
        # Listorna synken sparade visas redan, så de ska inte läsas in igen.
        if hasattr(self, "history_seen"):
            self.history_seen = self.history_signature(dl.load_history())
        self.refresh_collections()
        self.set_list_buttons(True)
        self.set_choices_editable(True)
        self.close_choice()
        self.stop_pulse()
        self.progress.set_visible(False)
        self.options.set_sensitive(True)
        self.sync_button.set_sensitive(bool(self.state["listor"]))
        self.sync_button.set_label("Synka")
        self.sync_button.add_css_class("suggested-action")
        for page in self.pages.values():
            page.finish(error or "Inget att visa.")
            # En låt som väntade på ditt val när synken avbröts ska inte
            # fortsätta snurra.
            for row in page.rows.values():
                if row.state == "pending":
                    row.set_state("stopped", None)
        if error:
            self.set_status(error)
            self.toast(error)
        else:
            done = "Provkörningen är klar." if args.dry_run else "Synken är klar."
            self.set_status(done)
            self.show_report(done)
        # Synken kan ha loggat in.
        self.check_login()

    def on_message(self, text):
        self.set_status(text)
        if self.current:
            self.current.show_message(text)
        else:
            self.toast(text)

    def on_chart_started(self, name):
        self.current = self.pages[name]
        self.stack.set_visible_child_name(name)
        source = dl.SOURCES[CHARTS_BY_NAME[name]["source"]]
        self.current.show_loading(f"Hämtar listan från {source}…")
        self.set_status(f"Hämtar {name}…")
        self.start_pulse()

    def on_chart_fetched(self, name, date, tracks, changes):
        self.pages[name].show_chart(date, tracks, changes)
        new = sum(1 for was in changes["was"] if was is None) if changes else 0
        self.report[name] = {"new": new, "review": 0}

    def on_chart_stats(self, name, stats):
        self.pages[name].stats = stats
        for row in self.pages[name].rows.values():
            row.set_stats(stats.get(dl.choice_key(row.artist, row.song_title)))

    def on_begin_tracks(self, total):
        self.total, self.done = total, 0
        self.stop_pulse()
        self.progress.set_fraction(0)
        self.set_status("Söker låtarna på YouTube Music…")

    def on_track(self, pos, artist, title, state, score, video):
        row = self.current.rows.get(pos)
        if row:
            row.set_state(*state, score=score)
            if state[0] != "pending":
                row.set_video(video)
        if state[0] != "pending":
            self.advance()

    def on_track_chosen(self, pos, match, remember, video):
        row = self.current.rows.get(pos)
        if row:
            row.set_state("chosen" if match else "skipped" if remember else "missing", match)
            row.set_video(video)
        self.advance()

    def advance(self):
        self.done += 1
        if self.total:
            self.progress.set_fraction(self.done / self.total)
            self.set_status(f"{self.current.name} · {self.done} av {self.total}")

    def on_summary(self, counts, valj):
        if self.current.name in self.report:
            self.report[self.current.name]["review"] = counts["uncertain"] + counts["missing"]
        text = dl.summary_text(counts) + "."
        if (counts["uncertain"] or counts["missing"]) and not valj:
            text += " Slå på Välj själv för att välja bland träffarna för osäkra låtar."
        self.current.summary.set_label(text)
        self.current.summary.set_visible(True)

    def ask_choice(self, pos, artist, title, candidates, answers):
        if self.choice:
            self.choice.show(pos, artist, title, candidates)
        else:
            self.choice = ChoiceDialog(answers.put)
            self.choice.show(pos, artist, title, candidates)
            self.choice.present(self)

    def close_choice(self):
        if self.choice:
            self.choice.force_close()
            self.choice = None

    # --- Hjälp ------------------------------------------------------------

    def set_status(self, text):
        self.status.set_label(text)
        self.status.set_visible(True)

    def toast_overlay(self):
        """Notiser visas i den öppna dialogen, annars hamnar de bakom den."""
        for dialog in (self.blocked_dialog, self.choices_dialog):
            if dialog:
                return dialog.toasts
        return self.toasts

    def toast(self, text):
        self.toast_overlay().add_toast(Adw.Toast(title=GLib.markup_escape_text(text)))

    def start_pulse(self):
        self.progress.set_visible(True)
        if not self.pulse_id:
            self.pulse_id = GLib.timeout_add(120, self.pulse)

    def pulse(self):
        self.progress.pulse()
        return GLib.SOURCE_CONTINUE

    def stop_pulse(self):
        if self.pulse_id:
            GLib.source_remove(self.pulse_id)
            self.pulse_id = 0



class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.update_after_quit = False

    def do_startup(self):
        Adw.Application.do_startup(self)
        GLib.set_application_name("Topplistor SV")
        Gtk.Window.set_default_icon_name(APP_ID)
        css = Gtk.CssProvider()
        css.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self.quit())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<Control>q"])
        self.set_accels_for_action("window.close", ["<Control>w"])
        self.set_accels_for_action("win.search", ["<Control>f"])
        self.set_accels_for_action("win.sync", ["<Control>r"])
        self.set_accels_for_action("win.review", ["<Control>u"])
        self.set_accels_for_action("win.shortcuts", ["<Control>question"])
        for number in range(1, 10):
            self.set_accels_for_action(f"win.tab-{number}", [f"<Control>{number}"])

    def do_activate(self):
        win = self.get_active_window() or Window(self)
        win.present()


if __name__ == "__main__":
    app = App()
    code = app.run(sys.argv)
    if app.update_after_quit:
        # Paketen uppdateras i installationsfönstret, som sedan startar appen
        # igen. Det kan inte visas medan appen är igång, eftersom de delar id.
        launcher = str(Path(__file__).resolve().with_name("topplistor_sv_gui.sh"))
        os.execv(launcher, [launcher, "--uppdatera"])
    sys.exit(code)
