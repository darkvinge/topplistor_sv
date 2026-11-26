#!/usr/bin/env python3
"""Grafiskt gränssnitt (GTK 4 och libadwaita) för topplistor_sv, som synkar
veckans topplistor till YouTube Music. Själva synken görs av topplistor_sv.py."""

import argparse
import os
import queue
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, GObject, Gtk  # noqa: E402
import requests  # noqa: E402

import topplistor_sv as dl  # noqa: E402

APP_ID = dl.APP_ID
VERSION = "1.0"
# Inställningar som sparas i installningar.json, precis som med --spara.
# Tvinga och provkörning gäller bara en körning i taget.
SAVED_KEYS = ("listor", "radioordning", "valj", "direkt", "singlar_topp", "samlad")
# Den samlade spellistan, i samma form som en lista så att samma kod kan spela den.
COMBINED_CHART = {"name": dl.COMBINED, "playlist": dl.COMBINED}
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

    def chart_started(self, name):
        self.check()
        on_main(self.win.on_chart_started, name)

    def chart_fetched(self, name, date, tracks, changes):
        on_main(self.win.on_chart_fetched, name, date, list(tracks), changes)

    def begin_tracks(self, total):
        on_main(self.win.on_begin_tracks, total)

    def track(self, pos, artist, title, *, saved=None, result=None, score=0, pending=False,
              blocked=None):
        self.check()
        video = (result or {}).get("videoId") or (saved or {}).get("videoId")
        if blocked:
            state = ("blocked", blocked)
        elif saved:
            state = ("skipped", None) if saved.get("skip") else ("chosen", saved["match"])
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
        lines = [self.artist] + ([f"→ {match}"] if match else []) \
            + ([self.info] if getattr(self, "info", None) else [])
        self.set_subtitle("\n".join(lines))

    def set_state(self, state, match, score=0):
        """state är found, pending, chosen, skipped, missing, blocked, later
        (ändrad, söks vid nästa synk) eller stopped (synken avbröts innan du
        valde)."""
        self.state = state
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
            self.add_css_class("skipped-row")
            self.set_suffix(badge("Hoppas över"))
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
            return not self.query  # vid sökning visas träffarna, även blockerade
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
            return
        hidden = sum(1 for row in self.rows.values() if row.state in HIDDEN_STATES)
        parts = [self.subtitle_date, f"{len(self.rows) - hidden} låtar",
                 f"{hidden} dolda" if hidden else None, self.subtitle_changes]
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

        self.search = Gtk.SearchEntry(placeholder_text="Sök på YouTube Music")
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
                               "finns på listan.")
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
        self.count.set_label(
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
            if value.get("skip"):
                subtitle = "Hoppas över"
            else:
                subtitle = f"→ {value.get('match')}"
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
                         default_width=1220, default_height=900,
                         width_request=360, height_request=400)
        self.reporter = None
        self.choice = None
        self.choices_dialog = None
        self.blocked_dialog = None
        self.live_running = self.live_dirty = False
        self.needs_sync_toast = None
        self.current = None
        self.pulse_id = 0
        self.total = self.done = 0

        saved = dl.load_settings()
        self.state = {**dl.DEFAULTS, **{k: saved[k] for k in SAVED_KEYS if k in saved}}

        self.toasts = Adw.ToastOverlay()
        self.split = Adw.OverlaySplitView(min_sidebar_width=300, max_sidebar_width=340)
        self.toasts.set_child(self.split)
        self.set_content(self.toasts)

        self.split.set_sidebar(self.build_sidebar())
        self.split.set_content(self.build_content())

        # Ganska smalt fönster: flikarna får inte plats i huvudlisten utan att
        # kortas, så de flyttar till en list längst ned.
        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 1180sp"))
        bp.add_setter(self.content_header, "title-widget", Adw.WindowTitle(title="Topplistor SV"))
        bp.add_setter(self.switcher_bar, "reveal", True)
        self.add_breakpoint(bp)
        # Smalt fönster: dessutom glider inställningarna in från sidan. Den
        # senast tillagda brytpunkten som passar gäller, så den här kommer sist.
        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 720sp"))
        bp.add_setter(self.split, "collapsed", True)
        bp.add_setter(self.content_header, "title-widget", Adw.WindowTitle(title="Topplistor SV"))
        bp.add_setter(self.switcher_bar, "reveal", True)
        self.add_breakpoint(bp)

        self.load_history()

    # --- Uppbyggnad -------------------------------------------------------

    def build_sidebar(self):
        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title="Topplistor SV",
                                                subtitle="Topplistor → YouTube Music"))
        view.add_top_bar(header)

        # Egen rullning i stället för Adw.PreferencesPage, så att
        # rullningslisten alltid syns och det märks att det finns mer nedåt.
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                       margin_top=12, margin_bottom=24, margin_start=12, margin_end=12)
        page.add = page.append
        group = Adw.PreferencesGroup(title="Listor")
        for key, chart in dl.CHARTS.items():
            if "limit" in chart:
                group.add(self.build_limited_row(key, chart))
                continue
            row = Adw.SwitchRow(title=chart["name"], subtitle=dl.SOURCES[chart["source"]],
                                active=key in self.state["listor"])
            row.set_tooltip_text(f"Synkas till spellistan \"{chart['playlist']}\"")
            row.connect("notify::active", lambda r, _, k=key: self.on_lista(r.get_active(), k))
            group.add(row)
        row = Adw.SwitchRow(title="Alla listor samlat", subtitle="Utan dubbletter",
                            active=self.state["samlad"],
                            tooltip_text=f"Skapa även spellistan \"{dl.COMBINED}\" med alla "
                                         "låtar från listorna ovan, utan dubbletter. Listornas "
                                         "ettor kommer först, sedan tvåorna och så vidare.")
        row.connect("notify::active", self.on_switch, "samlad")
        group.add(row)
        page.add(group)

        group = Adw.PreferencesGroup(title="Alternativ")
        self.switches = {}
        for key, title, subtitle, tooltip in [
            ("radioordning", "Radioordning", "Ettan sist",
             "Lägg låtarna i samma ordning som när listan räknas ner, med ettan sist"),
            ("valj", "Välj själv", "Vid osäkra träffar",
             "Fråga vilken träff som är rätt när en låt inte matchar till 100 %"),
            ("force", "Tvinga uppdatering", "Även om listan är synkad",
             "Sök om alla låtar och skriv om spellistan, även om den redan har veckans lista"),
            ("dry_run", "Provkörning", "Ändra inget",
             "Visa listan och träffarna utan att ändra något på YouTube Music"),
            ("direkt", "Ändra spellistorna direkt", "Vid blockering och omval",
             "Ta bort blockerade låtar och byt till valda versioner i spellistorna direkt, "
             "utan att söka, i stället för vid nästa synk"),
        ]:
            row = Adw.SwitchRow(title=title, subtitle=subtitle, active=self.state[key],
                                tooltip_text=tooltip)
            row.connect("notify::active", self.on_switch, key)
            group.add(row)
            self.switches[key] = row
        # Automatisk synk är sista raden bland alternativen, så att hela
        # sidopanelen får plats utan att rulla.
        times = " och ".join(t.split()[-1] for t in dl.SCHEDULE_TIMES)
        self.schedule = Adw.SwitchRow(
            title="Synka automatiskt",
            tooltip_text=f"Kollar kl. {times} när datorn är igång, med listorna ovan, men "
                         "hämtar bara när en ny lista väntas: Sverigetopplistan på fredagar "
                         "och Svensktoppen på söndagar.")
        self.schedule_handler = self.schedule.connect("notify::active", self.on_schedule)
        group.add(self.schedule)
        page.add(group)
        self.update_schedule_row()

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
        self.sync_button = Gtk.Button(label="Synka")
        self.sync_button.add_css_class("pill")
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
            self.stack.add_titled_with_icon(page, chart["name"], chart["name"],
                                            "view-list-ordered-symbolic")
        # Bara text, så att alla listor får plats i huvudlisten. I ett smalt
        # fönster visas de i stället med ikon i en list längst ned.
        switcher = Adw.InlineViewSwitcher(
            stack=self.stack, display_mode=Adw.InlineViewSwitcherDisplayMode.LABELS,
            homogeneous=False)
        switcher.add_css_class("flat")
        header.set_title_widget(switcher)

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
        menu.append("Visa sparade val…", "win.choices")
        menu.append("Blockerade artister…", "win.blocked")
        menu.append("Spela samlade spellistan", "win.play-combined")
        menu.append("Om Topplistor SV", "win.about")
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu,
                                       tooltip_text="Meny", primary=True))
        view.add_top_bar(header)
        view.add_top_bar(self.search_bar)

        self.progress = Gtk.ProgressBar(visible=False)
        self.progress.add_css_class("osd")
        overlay = Gtk.Overlay(child=self.stack)
        self.progress.set_valign(Gtk.Align.START)
        overlay.add_overlay(self.progress)
        view.set_content(overlay)
        self.switcher_bar = Adw.ViewSwitcherBar(stack=self.stack)
        self.build_combined_page()
        view.add_bottom_bar(self.switcher_bar)

        for name, func in (("choices", self.on_show_choices), ("blocked", self.on_show_blocked),
                           ("about", self.on_about),
                           ("search", lambda *_: self.search_bar.set_search_mode(True)),
                           ("play-combined", lambda *_: self.on_play_playlist(COMBINED_CHART))):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", func)
            self.add_action(action)
        for name, func in (("block", self.on_block), ("unblock", self.on_unblock),
                           ("forget-choice", self.on_forget_choice)):
            action = Gio.SimpleAction.new(name, GLib.VariantType.new("s"))
            action.connect("activate", lambda _, value, f=func: f(value.get_string()))
            self.add_action(action)
        for name, func in (("rematch", self.on_rematch), ("block-song", self.on_block_song)):
            action = Gio.SimpleAction.new(name, GLib.VariantType.new("(ss)"))
            action.connect("activate", lambda _, value, f=func: f(*value.unpack()))
            self.add_action(action)
        return view

    def build_combined_page(self):
        """Fliken Samlat: den samlade spellistan, som de andra listorna."""
        page = ChartPage("Alla listor samlat")
        page.sync_list.get_child().set_label("Synka alla")
        page.sync_list.set_tooltip_text("Synka alla listor du synkar, och den samlade")
        page.empty_sync.set_label("Synka alla")
        for button in (page.sync_list, page.empty_sync):
            button.connect("clicked", lambda *_: None if self.reporter else self.on_sync())
        page.play_playlist.connect("clicked", lambda *_: self.on_play_playlist(COMBINED_CHART))
        self.stack.add_titled_with_icon(page, dl.COMBINED, "Samlat", "view-list-symbolic")
        self.pages[dl.COMBINED] = page
        self.combined_page = page
        self.combined_pending = False

    def show_combined(self, keep=False):
        """Visar den samlade spellistan. Räknas fram lokalt, utan anrop, så den
        visar direkt vad en blockering eller ett nytt val gör."""
        self.combined_pending = False
        page = self.combined_page
        self.stack.get_page(page).set_visible(self.state["samlad"])
        if not self.state["samlad"]:
            return GLib.SOURCE_REMOVE
        songs, names = dl.combined_songs(self.state["listor"])
        if not songs:
            page.show_message("Synka listorna först, så samlas deras låtar här.")
            page.finish("Synka listorna först, så samlas deras låtar här.")
            return GLib.SOURCE_REMOVE
        page.show_chart(None, [(s["artist"], s["title"]) for s in songs], None, keep=keep,
                        subtitle=f"{len(songs)} låtar från {', '.join(names)}, "
                                 "utan dubbletter")
        for position, song in enumerate(songs, 1):
            row = page.rows[position]
            row.info = " · ".join(f"{name} {pos}" for name, pos in song["sources"])
            row.set_match(None)
            row.set_video(song["video"])
        return GLib.SOURCE_REMOVE

    def refresh_combined(self):
        """Uppdaterar fliken Samlat, en gång per varv även vid många ändringar."""
        if not self.combined_pending:
            self.combined_pending = True
            GLib.idle_add(lambda: self.show_combined(keep=True))

    def load_history(self):
        self.show_saved(list(CHARTS_BY_NAME))
        self.show_combined()
        selected = dl.charts_for(self.state["listor"])
        if selected:
            self.stack.set_visible_child_name(selected[0]["name"])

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
                page.show_chart(saved["date"], tracks, dl.compute_changes(previous, tracks),
                                note="Senast synkade lista. Tryck på Synka för att "
                                     "hämta veckans.", keep=keep)
                videos = saved.get("videos") or {}
                for row in page.rows.values():
                    key = dl.choice_key(row.artist, row.song_title)
                    row.set_video((choices.get(key) or {}).get("videoId") or videos.get(key))
                    blocker = dl.blocked_by(row.artist, row.song_title, blocked)
                    choice = choices.get(dl.choice_key(row.artist, row.song_title)) or {}
                    if blocker:
                        row.set_state("blocked", blocker)
                    elif choice.get("skip"):
                        row.set_state("skipped", None)

    # --- Inställningar ----------------------------------------------------

    def on_play_playlist(self, chart):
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
        self.refresh_combined()
        self.sync_button.set_sensitive(bool(self.state["listor"]))
        if active:
            self.stack.set_visible_child_name(dl.CHARTS[key]["name"])

    def build_limited_row(self, key, chart):
        """En lista där du väljer hur många låtar som tas med, t.ex. Singlar.
        Raden har ett reglage som de andra och fälls ut för antalet."""
        setting = chart["limit"]
        row = Adw.ExpanderRow(title=chart["name"], show_enable_switch=True,
                              enable_expansion=key in self.state["listor"])
        row.set_tooltip_text(f"Synkas till spellistan \"{chart['playlist']}\"")
        spin = Adw.SpinRow.new_with_range(1, chart["size"], 5)
        spin.set_title("Antal låtar")
        spin.set_subtitle(f"Av listans {chart['size']}")
        spin.set_value(self.state.get(setting) or chart["size"])

        def subtitle():
            count = int(spin.get_value())
            row.set_subtitle(f"Alla {chart['size']}" if count >= chart["size"]
                             else f"Topp {count} av {chart['size']}")

        def changed(*_):
            self.state[setting] = int(spin.get_value())
            self.save_settings()
            subtitle()
        spin.connect("notify::value", changed)
        row.connect("notify::enable-expansion",
                    lambda r, _: self.on_lista(r.get_enable_expansion(), key))
        row.add_row(spin)
        subtitle()
        return row

    def on_switch(self, row, _, key):
        self.state[key] = row.get_active()
        if key in SAVED_KEYS:
            self.save_settings()
        if key == "samlad":
            self.show_combined()
            if row.get_active():
                self.stack.set_visible_child_name(dl.COMBINED)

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
        self.refresh_combined()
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
        self.refresh_combined()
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
        self.refresh_combined()
        if self.state["direkt"] and not self.reporter:
            self.changed("")

    def set_choices_editable(self, editable):
        """Under en synk sparar synken sina egna val när den är klar, så
        ändringar av valen under tiden skulle skrivas över."""
        for name in ("rematch", "block-song", "forget-choice", "choices"):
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
            for page in self.pages.values():
                for row in page.rows.values():
                    if dl.choice_key(row.artist, row.song_title) == key:
                        row.set_state("chosen" if chosen else "skipped", match)
                        row.set_video(chosen["videoId"] if chosen else None)
            self.changed("Valet är sparat.")

        dialog = ChoiceDialog(answer, stop_label="Avbryt")
        dialog.show(None, artist, title, [])
        dialog.set_busy(True)
        dialog.present(self)
        search()

    def on_block_song(self, artist, title):
        """Blockerar en enstaka låt. Det är samma sak som att hoppa över den, så
        den syns bland sparade val och kan ångras där."""
        key = dl.choice_key(artist, title)
        before = dl.load_choices().get(key)
        dl.save_choice(artist, title, None)
        for page in self.pages.values():
            for row in page.rows.values():
                if dl.choice_key(row.artist, row.song_title) == key:
                    row.set_state("skipped", None)
        later = "" if self.state["direkt"] else " Spellistan ändras vid nästa synk."
        toast = Adw.Toast(title=GLib.markup_escape_text(f"{title} är blockerad.{later}"),
                          button_label="Ångra")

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
        self.schedule.set_subtitle(f"Nästa koll: {dl.format_time(upcoming)}" if upcoming
                                   else "Av")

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
                                      value.get("match"))
            self.changed_quietly()
        toast.connect("button-clicked", undo)
        self.toast_overlay().add_toast(toast)

    def on_about(self, *_):
        Adw.AboutDialog(
            application_name="Topplistor SV", application_icon=APP_ID, version=VERSION,
            comments="Synkar Svensktoppen från Sveriges Radio och Singlar, Heatseeker "
                     "och Svenskt Topp-20 från Sverigetopplistan till spellistor på "
                     "YouTube Music.",
            website="https://github.com/darkvinge/ytm-digilistan",
            license_type=Gtk.License.GPL_3_0).present(self)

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

    def start_sync(self, listor):
        # Den samlade spellistan ska fortsätta gälla alla listor du synkar,
        # även när bara en av dem synkas nu.
        args = argparse.Namespace(**{**self.state, "listor": listor}, schemalagd=False,
                                  valj_om=None, samlad_listor=self.state["listor"])
        self.set_list_buttons(False)
        self.set_choices_editable(False)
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
        """"Synka listan" går inte att trycka på medan en synk pågår."""
        for page in self.pages.values():
            page.sync_list.set_sensitive(sensitive)
            page.empty_sync.set_sensitive(sensitive)

    def on_finished(self, error, args):
        self.reporter = None
        self.refresh_combined()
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
            self.toast(done)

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

    def on_summary(self, counts, valj):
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

    def do_activate(self):
        win = self.get_active_window() or Window(self)
        win.present()


if __name__ == "__main__":
    sys.exit(App().run(sys.argv))
