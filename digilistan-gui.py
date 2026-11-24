#!/usr/bin/env python3
"""Grafiskt gränssnitt (GTK 4 och libadwaita) för synken av Digilistan och
Svensktoppen till YouTube Music. Själva synken görs av digilistan.py."""

import argparse
import queue
import sys
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk  # noqa: E402

import digilistan as dl  # noqa: E402

APP_ID = "io.github.darkvinge.Digilistan"
VERSION = "1.0"
LISTS = [("digilistan", "Digilistan"), ("svensktoppen", "Svensktoppen"), ("alla", "Båda")]
# Inställningar som sparas i installningar.json, precis som med --spara.
# Tvinga och provkörning gäller bara en körning i taget.
SAVED_KEYS = ("lista", "radioordning", "valj")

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

    def track(self, pos, artist, title, *, saved=None, result=None, score=0, pending=False):
        self.check()
        if saved:
            state = ("skipped", None) if saved.get("skip") else ("chosen", saved["match"])
        elif result is None:
            state = ("missing", None)
        elif pending:
            state = ("pending", dl.describe(result))
        else:
            state = ("found", dl.describe(result))
        on_main(self.win.on_track, pos, artist, title, state, score)

    def choose(self, pos, artist, title, scored, search):
        while True:
            on_main(self.win.ask_choice, pos, artist, title,
                    [(dl.describe(r), s) for r, s in scored], self.answers)
            kind, value = self.answers.get()
            if kind == "cancel":
                raise Cancelled
            if kind == "pick":
                answer = scored[value]
                break
            if kind == "skip":
                answer = (None, 0)
                break
            scored = search(value)
        on_main(self.win.close_choice)
        return answer

    def track_chosen(self, pos, result):
        on_main(self.win.on_track_chosen, pos, dl.describe(result) if result else None)

    def summary(self, counts, valj):
        on_main(self.win.on_summary, counts, valj)


def badge(text, *classes):
    label = Gtk.Label(label=text, valign=Gtk.Align.CENTER)
    label.add_css_class("badge")
    for c in classes:
        label.add_css_class(c)
    return label


class TrackRow(Adw.ActionRow):
    def __init__(self, pos, artist, title, was):
        super().__init__(use_markup=False, title=title, subtitle=artist,
                         subtitle_lines=2, title_lines=1)
        self.artist = artist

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
        self.add_prefix(prefix)
        self.suffix = None

    def set_suffix(self, widget):
        if self.suffix:
            self.remove(self.suffix)
        self.suffix = widget
        if widget:
            self.add_suffix(widget)

    def set_match(self, match):
        self.set_subtitle(f"{self.artist}\n→ {match}" if match else self.artist)

    def set_state(self, state, match, score=0):
        self.remove_css_class("skipped-row")
        self.set_match(None)
        if state == "skipped":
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


class ChartPage(Gtk.Stack):
    """En lista: tom, laddar eller med låtar."""

    def __init__(self, name):
        super().__init__(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.name = name
        self.rows = {}
        self.pending = []  # meddelanden som kom innan listan visades

        self.empty = Adw.StatusPage(
            icon_name="view-list-bullet-symbolic", title="Ingen lista ännu",
            description=f"Tryck på <b>Synka</b> för att hämta veckans {name}.")
        self.add_named(self.empty, "empty")

        self.loading = Adw.StatusPage(title=f"Hämtar {name}",
                                      paintable=Adw.SpinnerPaintable(widget=self))
        self.add_named(self.loading, "loading")

        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        clamp = Adw.Clamp(maximum_size=760, tightening_threshold=560)
        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                               margin_top=24, margin_bottom=32,
                               margin_start=12, margin_end=12)
        clamp.set_child(self.content)
        scroller.set_child(clamp)
        self.add_named(scroller, "list")

        heading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        title = Gtk.Label(label=name, xalign=0)
        title.add_css_class("chart-title")
        heading.append(title)
        self.subtitle = Gtk.Label(xalign=0, wrap=True)
        self.subtitle.add_css_class("dim-label")
        heading.append(self.subtitle)
        self.content.append(heading)

        self.notes = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, visible=False)
        self.notes.add_css_class("boxed-list")
        self.content.append(self.notes)

        self.tracks = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.tracks.add_css_class("boxed-list")
        self.content.append(self.tracks)

        self.out = Adw.PreferencesGroup(title="Lämnade listan", visible=False)
        self.content.append(self.out)
        self.out_rows = []

        self.summary = Gtk.Label(xalign=0, wrap=True, visible=False)
        self.summary.add_css_class("dim-label")
        self.content.append(self.summary)

    def show_loading(self, text=None):
        self.pending = []
        self.loading.set_description(text)
        self.set_visible_child_name("loading")

    def show_chart(self, date, tracks, changes, note=None):
        self.notes.remove_all()
        self.notes.set_visible(False)
        self.tracks.remove_all()
        for row in self.out_rows:
            self.out.remove(row)
        self.out_rows = []
        self.rows = {}
        self.summary.set_visible(False)

        parts = [f"Sändes {date}", f"{len(tracks)} låtar"]
        if changes:
            parts.append(f"jämfört med {changes['date']}")
        self.subtitle.set_label(" · ".join(parts))

        was = changes["was"] if changes else [None] * len(tracks)
        for pos, ((artist, title), old) in enumerate(zip(tracks, was), 1):
            row = TrackRow(pos, artist, title,
                           None if not changes else "new" if old is None else old)
            self.rows[pos] = row
            self.tracks.append(row)

        if changes:
            for artist, title, old in changes["out"]:
                row = Adw.ActionRow(use_markup=False, title=title, subtitle=artist)
                row.add_suffix(badge(f"Var {old}"))
                self.out.add(row)
                self.out_rows.append(row)
        self.out.set_visible(bool(self.out_rows))
        if note:
            self.add_note(note, "document-open-recent-symbolic")
        for text in self.pending:
            self.add_note(text)
        self.pending = []
        self.set_visible_child_name("list")

    def add_note(self, text, icon="dialog-information-symbolic"):
        row = Adw.ActionRow(use_markup=False, title=text, title_lines=0)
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

    def __init__(self, on_answer):
        super().__init__(title="Välj låt", content_width=560, can_close=False)
        self.on_answer = on_answer
        self.selected = 0

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        stop = Gtk.Button(label="Avbryt synken")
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

        self.results = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.results.add_css_class("boxed-list")
        self.results.set_placeholder(Gtk.Label(label="Inga träffar", margin_top=18,
                                               margin_bottom=18,
                                               css_classes=["dim-label"]))
        self.spinner = Adw.Spinner(height_request=48, visible=False)
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                      propagate_natural_height=True,
                                      max_content_height=360, vexpand=True)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        inner.append(self.results)
        inner.append(self.spinner)
        scroller.set_child(inner)
        box.append(scroller)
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
        self.heading.set_label(f"{pos}. {title}")
        self.artist.set_label(artist)
        if not self.search.get_text():
            self.search.set_text(f"{artist} {title}")
        self.results.remove_all()
        group = None
        for n, (text, score) in enumerate(candidates):
            check = Gtk.CheckButton(valign=Gtk.Align.CENTER, active=n == 0)
            if group:
                check.set_group(group)
            group = group or check
            check.connect("toggled", self.on_toggled, n)
            row = Adw.ActionRow(use_markup=False, title=text, activatable_widget=check)
            row.add_prefix(check)
            kind = "exact" if score == 100 else "warning" if score < dl.WARN_BELOW else None
            row.add_suffix(badge(f"{score} %", *([kind] if kind else [])))
            self.results.append(row)
        self.selected = 0
        self.set_busy(False)
        self.use.set_sensitive(bool(candidates))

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
        for w in (self.search, self.skip, self.use):
            w.set_sensitive(not busy)


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Digilistan",
                         default_width=1040, default_height=760,
                         width_request=360, height_request=400)
        self.reporter = None
        self.choice = None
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

        # Smalt fönster: inställningarna glider in från sidan och flikarna
        # flyttar till en list längst ned.
        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 720sp"))
        bp.add_setter(self.split, "collapsed", True)
        bp.add_setter(self.content_header, "title-widget", Adw.WindowTitle(title="Digilistan"))
        bp.add_setter(self.switcher_bar, "reveal", True)
        self.add_breakpoint(bp)

        self.load_history()

    # --- Uppbyggnad -------------------------------------------------------

    def build_sidebar(self):
        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title="Digilistan",
                                                subtitle="Sveriges Radio → YouTube Music"))
        view.add_top_bar(header)

        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup()
        self.lista = Adw.ComboRow(title="Lista",
                                  model=Gtk.StringList.new([label for _, label in LISTS]))
        self.lista.set_selected([k for k, _ in LISTS].index(self.state["lista"]))
        self.lista.connect("notify::selected", self.on_lista)
        group.add(self.lista)
        page.add(group)

        group = Adw.PreferencesGroup(title="Alternativ")
        self.switches = {}
        for key, title, subtitle in [
            ("radioordning", "Radioordning", "Ettan sist, som i sändningen"),
            ("valj", "Välj själv", "Fråga vid träffar som inte matchar till 100 %"),
            ("force", "Tvinga uppdatering", "Även om spellistan redan har veckans lista"),
            ("dry_run", "Provkörning", "Visa listan utan att ändra på YouTube Music"),
        ]:
            row = Adw.SwitchRow(title=title, subtitle=subtitle, active=self.state[key])
            row.connect("notify::active", self.on_switch, key)
            group.add(row)
            self.switches[key] = row
        page.add(group)
        self.options = page
        view.set_content(page)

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
        self.content_header = header = Adw.HeaderBar()
        self.stack = Adw.ViewStack()
        self.pages = {}
        for chart in dl.CHARTS.values():
            page = ChartPage(chart["name"])
            self.pages[chart["name"]] = page
            self.stack.add_titled_with_icon(page, chart["name"], chart["name"],
                                            "view-list-ordered-symbolic")
        switcher = Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)

        toggle = Gtk.ToggleButton(icon_name="sidebar-show-symbolic",
                                  tooltip_text="Inställningar")
        self.split.bind_property("show-sidebar", toggle, "active",
                                 GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE)
        self.split.bind_property("collapsed", toggle, "visible",
                                 GObject.BindingFlags.SYNC_CREATE)
        header.pack_start(toggle)

        menu = Gio.Menu()
        menu.append("Glöm sparade val…", "win.forget")
        menu.append("Om Digilistan", "win.about")
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu,
                                       tooltip_text="Meny", primary=True))
        view.add_top_bar(header)

        self.progress = Gtk.ProgressBar(visible=False)
        self.progress.add_css_class("osd")
        overlay = Gtk.Overlay(child=self.stack)
        self.progress.set_valign(Gtk.Align.START)
        overlay.add_overlay(self.progress)
        view.set_content(overlay)
        self.switcher_bar = Adw.ViewSwitcherBar(stack=self.stack)
        view.add_bottom_bar(self.switcher_bar)

        for name, func in (("forget", self.on_forget), ("about", self.on_about)):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", func)
            self.add_action(action)
        return view

    def load_history(self):
        history = dl.load_history()
        for name, page in self.pages.items():
            saved = history.get(name)
            if saved:
                tracks = [tuple(t) for t in saved["tracks"]]
                page.show_chart(saved["date"], tracks,
                                dl.compute_changes(saved.get("previous"), tracks),
                                note="Senast synkade lista. Tryck på Synka för att "
                                     "hämta veckans.")
        if self.state["lista"] == "svensktoppen":
            self.stack.set_visible_child_name("Svensktoppen")

    # --- Inställningar ----------------------------------------------------

    def on_lista(self, row, _):
        self.state["lista"] = LISTS[row.get_selected()][0]
        self.save_settings()
        if self.state["lista"] != "alla":
            self.stack.set_visible_child_name(dl.CHARTS[self.state["lista"]]["name"])

    def on_switch(self, row, _, key):
        self.state[key] = row.get_active()
        if key in SAVED_KEYS:
            self.save_settings()

    def save_settings(self):
        saved = {**dl.load_settings(), **{k: self.state[k] for k in SAVED_KEYS}}
        dl.save_settings({k: v for k, v in saved.items() if v != dl.DEFAULTS[k]})

    def on_forget(self, *_):
        count = len(dl.load_choices())
        if not count:
            self.toast("Det finns inga sparade val.")
            return
        dialog = Adw.AlertDialog(
            heading="Glöm sparade val?",
            body=f"Dina val för {count} låtar tas bort. Med Välj själv påslaget "
                 "frågar synken igen nästa gång låtarna är med på listan.")
        dialog.add_response("cancel", "Avbryt")
        dialog.add_response("forget", "Glöm")
        dialog.set_response_appearance("forget", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_close_response("cancel")

        def response(_, answer):
            if answer == "forget":
                dl.CHOICES_FILE.unlink(missing_ok=True)
                self.toast("Sparade val är borttagna.")
        dialog.connect("response", response)
        dialog.present(self)

    def on_about(self, *_):
        Adw.AboutDialog(
            application_name="Digilistan", application_icon=APP_ID, version=VERSION,
            comments="Synkar Digilistan i P3 och Svensktoppen från Sveriges Radio "
                     "till spellistor på YouTube Music.",
            website="https://github.com/darkvinge/ytm-digilistan",
            license_type=Gtk.License.GPL_3_0).present(self)

    # --- Synk -------------------------------------------------------------

    def on_sync(self, *_):
        if self.reporter:
            self.reporter.cancel()
            self.sync_button.set_sensitive(False)
            self.sync_button.set_label("Avbryter…")
            return

        args = argparse.Namespace(**self.state)
        self.reporter = reporter = GuiReporter(self)
        self.current = None
        self.options.set_sensitive(False)
        self.sync_button.set_label("Avbryt")
        self.sync_button.remove_css_class("suggested-action")
        self.set_status("Startar…")
        self.start_pulse()
        if self.split.get_collapsed():
            self.split.set_show_sidebar(False)
        for chart in dl.charts_for(args.lista):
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

    def on_finished(self, error, args):
        self.reporter = None
        self.close_choice()
        self.stop_pulse()
        self.progress.set_visible(False)
        self.options.set_sensitive(True)
        self.sync_button.set_sensitive(True)
        self.sync_button.set_label("Synka")
        self.sync_button.add_css_class("suggested-action")
        for page in self.pages.values():
            page.finish(error or "Inget att visa.")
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
        self.current.show_loading("Hämtar listan från Sveriges Radio…")
        self.set_status(f"Hämtar {name}…")
        self.start_pulse()

    def on_chart_fetched(self, name, date, tracks, changes):
        self.pages[name].show_chart(date, tracks, changes)

    def on_begin_tracks(self, total):
        self.total, self.done = total, 0
        self.stop_pulse()
        self.progress.set_fraction(0)
        self.set_status("Söker låtarna på YouTube Music…")

    def on_track(self, pos, artist, title, state, score):
        row = self.current.rows.get(pos)
        if row:
            row.set_state(*state, score=score)
        if state[0] != "pending":
            self.advance()

    def on_track_chosen(self, pos, match):
        row = self.current.rows.get(pos)
        if row:
            row.set_state("chosen" if match else "skipped", match)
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

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text)))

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
        GLib.set_application_name("Digilistan")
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

    def do_activate(self):
        win = self.get_active_window() or Window(self)
        win.present()


if __name__ == "__main__":
    sys.exit(App().run(sys.argv))
