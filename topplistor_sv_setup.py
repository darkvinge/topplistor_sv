#!/usr/bin/env python3
"""Gör i ordning allt som Topplistor SV behöver, med ett fönster som visar förloppet.

Körs av topplistor_sv_gui.sh med systemets Python (som har GTK), innan appen startar.
Finns allt redan avslutas skriptet direkt utan att visa något.

Med --uppdatera uppdateras i stället appens egna paket till de senaste
versionerna, och webbläsaren om den nya playwright vill ha en annan. Det startar
appen när du väljer Uppdatera i den.

Slutkoder: 0 = klart, 1 = misslyckades eller avbröts, 3 = installationen pågår redan
i ett annat fönster (som då har visats i stället).
"""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

APP_ID = "io.github.darkvinge.TopplistorSV"
HERE = Path(__file__).resolve().parent
VENV = HERE / ".venv"
PYTHON = VENV / "bin" / "python"
PLAYWRIGHT = VENV / "bin" / "playwright"
IMPORTS = "import gi, ytmusicapi, requests, playwright"


def venv_ready():
    if not PYTHON.exists():
        return False
    return subprocess.run([PYTHON, "-c", IMPORTS], capture_output=True).returncode == 0


def browser_ready():
    """Sant om webbläsarna som den installerade playwright vill ha redan finns."""
    try:
        out = subprocess.run([PLAYWRIGHT, "install", "--dry-run", "chromium"],
                             capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    places = re.findall(r"Install location:\s+(.+)", out)
    return bool(places) and all((Path(p.strip()) / "INSTALLATION_COMPLETE").exists()
                                for p in places)


# (nyckel, rubrik, underrubrik)
STEPS = {
    "venv": ("Python-miljö", "En egen miljö för appens paket"),
    "paket": ("Paket", "ytmusicapi, requests och playwright"),
    "webblasare": ("Webbläsare", "Chromium, som används för att logga in på YouTube Music"),
}


def outdated():
    """Namnen på paketen i appens miljö som har nyare versioner. Bara de
    uppdateras, så att paket som systemet har installerat lämnas åt systemet."""
    out = subprocess.run([str(PYTHON), "-m", "pip", "list", "--local", "--outdated",
                          "--format=json", "--disable-pip-version-check"],
                         capture_output=True, text=True, timeout=120, check=True).stdout
    return [p["name"] for p in json.loads(out)]


def commands(step, update=False):
    if step == "venv":
        shutil.rmtree(VENV, ignore_errors=True)
        # Appen behöver systemets GTK-bindningar, så miljön ser systemets paket.
        return [[sys.executable, "-m", "venv", "--system-site-packages", str(VENV)]]
    if step == "paket":
        pip = [str(PYTHON), "-m", "pip", "--disable-pip-version-check", "install",
               "--progress-bar", "off"]
        if update:
            names = outdated()
            return [pip + ["--upgrade", *names]] if names else []
        return [pip + ["--upgrade", "pip"],
                pip + ["-r", str(HERE / "requirements.txt")]]
    return [[str(PLAYWRIGHT), "install", "chromium"]]


def run_gui(steps, update=False):
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gio, GLib, Gtk, Pango

    class SetupWindow(Adw.ApplicationWindow):
        def __init__(self, app):
            super().__init__(application=app, title="Topplistor SV",
                             default_width=480, resizable=False)
            self.proc = None
            self.cancelled = False
            self.ok = False

            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                          margin_start=24, margin_end=24, margin_bottom=24)

            icon = Gtk.Image(pixel_size=96, margin_bottom=6)
            svg = HERE / "topplistor_sv.svg"
            if svg.exists():
                icon.set_from_file(str(svg))
            else:
                icon.set_from_icon_name(APP_ID)
            box.append(icon)

            title = Gtk.Label(label="Topplistor SV")
            title.add_css_class("title-1")
            box.append(title)

            self.intro = ("Uppdaterar appens paket. Appen startar igen när det är klart."
                          if update else
                          "Gör i ordning allt som appen behöver. Det görs bara första "
                          "gången och kan ta några minuter.")
            self.message = Gtk.Label(
                label=self.intro,
                wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=44)
            self.message.add_css_class("dim-label")
            box.append(self.message)

            rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, margin_top=12)
            rows.add_css_class("boxed-list")
            self.states = {}
            for step in steps:
                heading, subtitle = STEPS[step]
                row = Adw.ActionRow(title=heading, subtitle=subtitle)
                state = Gtk.Stack()
                waiting = Gtk.Image(icon_name="content-loading-symbolic")
                waiting.add_css_class("dim-label")
                state.add_named(waiting, "vantar")
                state.add_named(Adw.Spinner(), "pagar")
                done = Gtk.Image(icon_name="object-select-symbolic")
                done.add_css_class("success")
                state.add_named(done, "klar")
                failed = Gtk.Image(icon_name="dialog-error-symbolic")
                failed.add_css_class("error")
                state.add_named(failed, "fel")
                row.add_suffix(state)
                rows.append(row)
                self.states[step] = state
            box.append(rows)

            self.bar = Gtk.ProgressBar(margin_top=6)
            box.append(self.bar)
            self.detail = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
            self.detail.add_css_class("caption")
            self.detail.add_css_class("dim-label")
            box.append(self.detail)

            self.log = Gtk.TextView(editable=False, cursor_visible=False, monospace=True,
                                    wrap_mode=Gtk.WrapMode.WORD_CHAR,
                                    top_margin=6, bottom_margin=6,
                                    left_margin=6, right_margin=6)
            scroll = Gtk.ScrolledWindow(child=self.log, min_content_height=160)
            scroll.add_css_class("card")
            self.scroll = scroll
            self.expander = Gtk.Expander(label="Visa detaljer", child=scroll)
            box.append(self.expander)

            self.buttons = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER,
                                   margin_top=6, visible=False)
            close = Gtk.Button(label="Stäng")
            close.add_css_class("pill")
            close.connect("clicked", lambda *_: self.close())
            retry = Gtk.Button(label="Försök igen")
            retry.add_css_class("pill")
            retry.add_css_class("suggested-action")
            retry.connect("clicked", lambda *_: self.start())
            self.buttons.append(close)
            self.buttons.append(retry)
            box.append(self.buttons)

            view = Adw.ToolbarView(content=box)
            header = Adw.HeaderBar(show_title=False)
            view.add_top_bar(header)
            self.set_content(view)

            self.connect("close-request", self.on_close)
            self.pulse = 0
            self.pulsing = True
            self.downloading = "Laddar ner"

        # Allt nedan som uppdaterar fönstret körs i GTK:s tråd via GLib.idle_add.

        def start(self):
            self.buttons.set_visible(False)
            self.message.remove_css_class("error")
            self.message.add_css_class("dim-label")
            self.message.set_label(self.intro)
            for state in self.states.values():
                if state.get_visible_child_name() != "klar":
                    state.set_visible_child_name("vantar")
            self.pulse = GLib.timeout_add(120, self.on_pulse)
            threading.Thread(target=self.work, daemon=True).start()

        def on_pulse(self):
            if self.pulsing:
                self.bar.pulse()
            return GLib.SOURCE_CONTINUE

        def append(self, text):
            buf = self.log.get_buffer()
            buf.insert(buf.get_end_iter(), text)
            adj = self.scroll.get_vadjustment()
            GLib.idle_add(lambda: adj.set_value(adj.get_upper()))

        def set_state(self, step, name):
            self.states[step].set_visible_child_name(name)

        def on_line(self, step, line):
            self.append(line)
            text = line.strip()
            if not text or text.startswith("BEWARE"):
                return
            m = re.search(r"(\d+)% of ([\d.]+ ?\w+)", text)
            if m:
                self.pulsing = False
                self.bar.set_fraction(int(m.group(1)) / 100)
                self.detail.set_label(f"{self.downloading} · {m.group(1)} % av {m.group(2)}")
                return
            m = re.match(r"Downloading (.+?) (?:[\d.]+ )?\(playwright", text)
            if m:
                self.downloading = f"Laddar ner {m.group(1)}"
                self.pulsing = False
                self.bar.set_fraction(0)
                self.detail.set_label(self.downloading)
                return
            m = re.match(r"(Collecting|Downloading|Installing collected packages:|"
                         r"Successfully installed) ?(.*)", text)
            if m:
                verb = {"Collecting": "Hämtar", "Downloading": "Laddar ner",
                        "Installing collected packages:": "Installerar",
                        "Successfully installed": "Installerade"}[m.group(1)]
                what = m.group(2).split(" (")[0].rsplit("/", 1)[-1]
                self.detail.set_label(f"{verb} {what}".strip())

        def work(self):
            for step in steps:
                if self.states[step].get_visible_child_name() == "klar":
                    continue
                GLib.idle_add(self.set_state, step, "pagar")
                self.pulsing = True
                GLib.idle_add(self.bar.set_fraction, 0)
                GLib.idle_add(self.detail.set_label, STEPS[step][1])
                try:
                    cmds = commands(step, update)
                except (OSError, ValueError, subprocess.SubprocessError) as e:
                    GLib.idle_add(self.append, f"{e}\n")
                    GLib.idle_add(self.failed, step)
                    return
                for cmd in cmds:
                    GLib.idle_add(self.append, "$ " + " ".join(cmd) + "\n")
                    try:
                        self.proc = subprocess.Popen(
                            cmd, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1, env={**os.environ, "PYTHONUNBUFFERED": "1"})
                    except OSError as e:
                        GLib.idle_add(self.append, f"{e}\n")
                        GLib.idle_add(self.failed, step)
                        return
                    for line in self.proc.stdout:
                        GLib.idle_add(self.on_line, step, line)
                    code = self.proc.wait()
                    if self.cancelled:
                        return
                    if code != 0:
                        GLib.idle_add(self.failed, step)
                        return
                GLib.idle_add(self.set_state, step, "klar")
            GLib.idle_add(self.finished)

        def stop_pulse(self):
            if self.pulse:
                GLib.source_remove(self.pulse)
                self.pulse = 0

        def failed(self, step):
            self.stop_pulse()
            self.set_state(step, "fel")
            self.bar.set_fraction(0)
            self.detail.set_label("")
            self.message.remove_css_class("dim-label")
            self.message.add_css_class("error")
            verb = "uppdatera" if update else "installera"
            after = (" Stänger du fönstret startar appen med de paket du har."
                     if update else "")
            self.message.set_label(f"Det gick inte att {verb}: {STEPS[step][0].lower()}. "
                                   "Kontrollera internetanslutningen och försök igen. "
                                   f"Detaljerna nedan visar vad som hände.{after}")
            self.expander.set_expanded(True)
            self.buttons.set_visible(True)

        def finished(self):
            self.stop_pulse()
            self.bar.set_fraction(1)
            self.detail.set_label("Klart! Startar appen…")
            self.ok = True
            GLib.timeout_add(600, self.close)

        def on_close(self, *_):
            if not self.ok:
                self.cancelled = True
                if self.proc and self.proc.poll() is None:
                    self.proc.terminate()
            return False

    app = Adw.Application(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
    result = {"code": 1}

    def on_activate(app):
        win = app.get_active_window()
        if win:
            win.present()
            return
        win = SetupWindow(app)
        win.connect("close-request", lambda w: result.update(code=0 if w.ok else 1) or False)
        win.present()
        win.start()

    app.connect("activate", on_activate)
    app.register(None)
    if app.get_is_remote():
        # Appen eller installationen är redan igång. Visa det fönstret i stället.
        app.activate()
        return 3
    app.run([sys.argv[0]])
    return result["code"]


def main():
    if "--uppdatera" in sys.argv[1:]:
        if not venv_ready():
            return 0  # Inget att uppdatera; den vanliga installationen tar hand om det.
        return run_gui(["paket", "webblasare"], update=True)
    needed = []
    if not venv_ready():
        needed = ["venv", "paket", "webblasare"]
    elif not browser_ready():
        needed = ["webblasare"]
    if not needed:
        return 0
    return run_gui(needed)


if __name__ == "__main__":
    sys.exit(main())
