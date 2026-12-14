#!/usr/bin/env python3
"""Hämtar veckans topplistor (Svensktoppen från Sveriges Radio och Singlar,
Heatseeker och Svenskt Topp-20 från Sverigetopplistan) och lägger låtarna i
varsin spellista på YouTube Music."""

import argparse
import functools
import hashlib
import html
import importlib.metadata
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import date as Date
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright
from ytmusicapi import YTMusic
from ytmusicapi.exceptions import YTMusicServerError

SR_API = "https://api.sr.se/api/v2"
STL_URL = "https://sverigetopplistan.se/chart/{id}/?dspy={year}&dspp={week}"
# Listorna vi kan synka. Nyckeln är också flaggan, t.ex. --svenskt-topp-20.
# playlist är spellistans namn på YouTube Music. weekday är dagen då en ny
# lista kommer (0 = måndag) och en schemalagd synk väntar den från kl. READY_HOUR.
CHARTS = {
    # Sänds i P4 söndagar kl. 11–13. Låtlistan fylls på under sändningen, så
    # den är komplett först efteråt. Den har också veckans bubblare och ibland
    # återblickar, så listan och ordningen tas från topplistan på
    # sverigesradio.se (toplist), se use_toplist.
    "svensktoppen": {"name": "Svensktoppen", "playlist": "Svensktoppen", "source": "sr",
                     "program_id": 2023, "weekday": 6, "toplist": True},
    # Sverigetopplistan publicerar veckans listor på fredagar.
    # limit är inställningen för hur många av listans låtar som tas med.
    "singlar": {"name": "Singlar", "playlist": "Sverigetopplistan Singlar",
                "source": "stl", "chart_id": 41, "weekday": 4, "limit": "singlar_topp",
                "size": 100},
    "svenskt-topp-20": {"name": "Svenskt Topp-20",
                        "playlist": "Sverigetopplistan Svenskt Topp-20",
                        "source": "stl", "chart_id": 217, "weekday": 4},
    "heatseeker": {"name": "Heatseeker", "playlist": "Sverigetopplistan Heatseeker",
                   "source": "stl", "chart_id": 215, "weekday": 4},
    "dance": {"name": "Dance", "playlist": "Sverigetopplistan Dance",
              "source": "stl", "chart_id": 95, "weekday": 4},
}
SOURCES = {"sr": "Sveriges Radio", "stl": "Sverigetopplistan"}
# Den samlade spellistan med alla låtar från listorna du synkar, utan dubbletter.
COMBINED = "Topplistor (samlad)"
# Spellistan med bara veckans nya låtar från listorna du synkar.
NEW = "Topplistor (veckans nya)"
# Spellistan med låtarna du hoppar över julen, se christmas_songs.
CHRISTMAS = "Topplistor (jul)"
READY_HOUR = 14
# Med topp N söks så här många låtar under strecket i förväg, se sync_chart.
RESERVE = 10
# När den schemalagda synken körs. Den anropar bara Sveriges Radio när en ny
# lista väntas, så de flesta körningar gör ingenting.
SCHEDULE_TIMES = ["*-*-* 14:00", "*-*-* 20:00"]
# Efter inloggning eller när datorn vaknar är nätverket inte alltid uppe än.
# En schemalagd synk väntar så här länge innan den ger upp till nästa gång.
NETWORK_WAIT = 300  # sekunder
NETWORK_HOSTS = ["api.sr.se", "sverigetopplistan.se", "music.youtube.com"]
APP_ID = "io.github.darkvinge.TopplistorSV"
SCHEDULE_UNIT = "topplistor_sv"
PROFILE_DIR = Path(__file__).with_name("browser-profile")
CHOICES_FILE = Path(__file__).with_name("val.json")
SETTINGS_FILE = Path(__file__).with_name("installningar.json")
HISTORY_FILE = Path(__file__).with_name("tidigare-listor.json")
BLOCKED_FILE = Path(__file__).with_name("blockerade.json")
# Flaggornas standardvärden när inget är sparat.
DEFAULTS = {"listor": list(CHARTS), "dry_run": False, "valj": False, "glom_val": False,
            "force": False, "radioordning": False, "direkt": False, "singlar_topp": 100,
            "samlad": False, "nya": False, "jul": False}
YTM_URL = "https://music.youtube.com"
LOGIN_COOKIE = "__Secure-3PAPISID"
LOGIN_TIMEOUT = 300  # sekunder
EPISODES_TO_TRY = 8  # hur många avsnitt bakåt vi letar efter en låtlista
SEARCH_RESULTS = 20  # sökträffar per sökning, och högst så många att välja bland
WARN_BELOW = 90  # procent; träffar under detta markeras med !
VERSION_PENALTY = 0.95  # titeln stämmer bara om man bortser från (Radio Edit) o.d.
MONTHS = ["januari", "februari", "mars", "april", "maj", "juni", "juli",
          "augusti", "september", "oktober", "november", "december"]


class NetworkError(Exception):
    """En tjänst gick inte att nå."""


class NeedsSync(Exception):
    """Spellistan måste synkas innan den kan ändras direkt, eftersom det inte
    finns sparat vilken video varje låt fick. Argumentet är spellistans namn."""


class SyncError(Exception):
    """Synken kan inte fortsätta. Meddelandet visas för användaren."""


def failure_reason(error):
    """Varför ett anrop misslyckades, kort och i ord, för loggen."""
    if isinstance(error, requests.HTTPError) and error.response is not None:
        response = error.response
        return f"HTTP {response.status_code} {response.reason or ''}".strip()
    if isinstance(error, requests.Timeout):
        return "svarade inte inom 30 sekunder"
    if isinstance(error, requests.ConnectionError):
        # Den innersta orsaken, t.ex. "Name or service not known".
        cause = error
        while cause.__cause__ or cause.__context__:
            cause = cause.__cause__ or cause.__context__
        detail = str(cause).rsplit(": ", 1)[-1].strip(" ')\"") if cause is not error else ""
        return f"kunde inte ansluta{': ' + detail if detail else ''}"
    if isinstance(error, ValueError):
        return "svaret gick inte att läsa"
    return type(error).__name__


def network_error(text, error):
    """NetworkError med orsaken, t.ex. "Kunde inte hämta listan (HTTP 503)."."""
    return NetworkError(f"{text} ({failure_reason(error)}).")


def sr_get(path, **params):
    try:
        response = requests.get(f"{SR_API}/{path}", params={**params, "format": "json"},
                                timeout=30)
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError) as e:
        raise network_error("Kunde inte hämta listan från Sveriges Radio", e) from e


def fetch_chart(chart, ui, wait=False):
    """Returnerar (datum, [(artist, titel), ...]) med ettan först, eller None
    om ingen lista finns. Datumet är t.ex. "22 november 2026" för Sveriges
    Radio och "vecka 47 2026" för Sverigetopplistan. Med wait (schemalagd
    synk) blir det None även om Svensktoppens topplista inte är uppdaterad än,
    så att nästa körning försöker igen."""
    if chart["source"] == "stl":
        return fetch_stl_chart(chart, ui)
    return fetch_sr_chart(chart, ui, wait)


def fetch_sr_chart(chart, ui, wait=False):
    """Svensktoppen från Sveriges Radios öppna API."""
    episodes = sr_get("episodes/index", programid=chart["program_id"],
                      size=EPISODES_TO_TRY).get("episodes", [])
    return sr_list(chart, episodes, ui, wait=wait)


def warn(ui, text):
    """Ett meddelande som du bör se även efter en schemalagd synk."""
    getattr(ui, "warn", ui.message)(text)


# Topplistan på sverigesradio.se, som till skillnad från API:ets låtlista
# skiljer på listan och veckans bubblare. Den finns inte i API:et.
SR_TOPLIST_URL = "https://www.sverigesradio.se/topplista.aspx"
# Så länge efter sändningen väntar en schemalagd synk på att topplistan har
# veckans lista. Sedan tas alla låtar som spelades med i stället.
TOPLIST_WAIT = timedelta(days=2)
# Veckor på listan enligt topplistan: {datum: {låt: veckor}}, se chart_stats.
_sr_weeks = {}
# Låtar som kommer tillbaka till listan enligt topplistan, märkta "(Åt)":
# {datum: {låt, ...}}. Saknas datumet är det okänt, se returning_keys.
_sr_returning = {}


def sr_toplist(program_id, day):
    """Topplistan för sändningen day från sverigesradio.se: {"date",
    "list": [("artist - titel", veckor, förra), ...] med ettan först, där
    förra är förra veckans placering, "new", "back" (återkomst) eller None
    om den inte gick att läsa, "bubblers":
    ["artist - titel", ...]}. None om sidan inte gick att läsa, t.ex. för att
    den har gjorts om. Kastar NetworkError om den inte gick att hämta."""
    try:
        response = requests.get(SR_TOPLIST_URL, timeout=30,
                                params={"programid": program_id, "date": day.isoformat()},
                                headers={"User-Agent": "Mozilla/5.0"})
        response.raise_for_status()
    except requests.RequestException as e:
        raise network_error("Kunde inte hämta topplistan från Sveriges Radio", e) from e
    page = response.text

    def text(fragment):
        return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())

    shown = re.search(r"<title>[^<]*?(\d{4}-\d{2}-\d{2})", page)
    listed, _, rest = page.partition("track-contender-title")
    entries = []
    for item in re.findall(r'<li class="track">(.*?)</li>', listed, re.S):
        pos = re.search(r'track__ranking-current">(.*?)</div>', item, re.S)
        name = re.search(r'track__title">(.*?)</span>', item, re.S)
        weeks = re.search(r'track__time-on-list">\s*(\d+)\s*v', item)
        was = re.search(r'track__ranking-previous">(.*?)</div>', item, re.S)
        if pos and name:
            entries.append((text(pos.group(1)), text(name.group(1)),
                            int(weeks.group(1)) if weeks else None,
                            toplist_was(text(was.group(1))) if was else None))
    if (not shown or not entries
            or [e[0] for e in entries] != [str(n) for n in range(1, len(entries) + 1)]
            or any(" - " not in e[1] for e in entries)):
        return None
    try:
        date = Date.fromisoformat(shown.group(1))
    except ValueError:
        return None
    return {"date": date, "list": [entry[1:] for entry in entries],
            "bubblers": [text(m) for m in re.findall(r'track-title">(.*?)</span>', rest, re.S)]}


def toplist_was(text):
    """Förra placeringen på topplistan, t.ex. "(3)", "(Ny)" eller "(Åt)"."""
    text = text.strip("() ").casefold()
    if text.isdigit():
        return int(text)
    return {"ny": "new", "åt": "back"}.get(text)


def remember_toplist(date, listed, page):
    """Sparar veckor på listan och återkomster från topplistan för date.
    Återkomsterna räknas som kända bara om förra placeringen gick att läsa
    för varje låt, annars blir de nya."""
    _sr_weeks[date] = {choice_key(a, t): weeks
                       for (a, t), (_, weeks, _) in zip(listed, page["list"]) if weeks}
    if all(was is not None for _, _, was in page["list"]):
        _sr_returning[date] = {choice_key(a, t) for (a, t), (_, _, was)
                               in zip(listed, page["list"]) if was == "back"}


def toplist_tracks(entries, tracks):
    """Topplistans låtar i listans ordning, med namnen från API:ets låtlista
    tracks, som dina val och tidigare veckor använder. Topplistan skriver ofta
    artisterna annorlunda, t.ex. "A & B" i stället för "B, A". En låt som inte
    går att para ihop får topplistans namn. None om för få gick att para ihop,
    för då har sidan troligen lästs fel."""
    free, result, paired = list(tracks), [], 0
    for name, *_ in entries:
        artist, title = (part.strip() for part in name.split(" - ", 1))
        mine = {normalize(a) for a in split_artists(artist)}

        def score(track):
            same_title = max(similarity(title, track[1]),
                             similarity(strip_version(title), strip_version(track[1])))
            theirs = {normalize(a) for a in split_artists(track[0])}
            return same_title + (0.5 if mine & theirs else 0)

        best = max(free, key=score, default=None)
        if best and score(best) >= 1.35:
            free.remove(best)
            result.append(best)
            paired += 1
        else:
            result.append((artist, title))
    return result if paired * 2 >= len(entries) else None


def use_toplist(chart, date, tracks, ui, wait):
    """Svensktoppens låtar enligt topplistan på sverigesradio.se: listan i
    rätt ordning, utan veckans bubblare och andra låtar som spelades. Går
    topplistan inte att använda tas alla låtar som spelades med, i den
    ordning de spelades, med en varning. ui None betyder en tidigare vecka,
    utan meddelanden. Ger None om en schemalagd synk (wait) ska vänta på att
    topplistan uppdateras."""
    day = parse_date(date)
    try:
        page = sr_toplist(chart["program_id"], day)
        fetched = True
    except NetworkError:
        page, fetched = None, False
    listed = toplist_tracks(page["list"], tracks) if page else None
    if listed is not None and page["date"] == day:
        remember_toplist(date, listed, page)
        skipped = [t for t in tracks if t not in listed]
        if ui and skipped:
            ui.message("Hoppar över låtar som inte är med på listan, som veckans bubblare: "
                       + ", ".join(f"{a} - {t}" for a, t in skipped))
        return listed
    if ui is None:
        return tracks
    waiting = wait and Date.today() <= day + TOPLIST_WAIT
    if not fetched or listed is not None:
        # Sidan gick inte att nå, eller har inte veckans lista än.
        if waiting:
            ui.message("Svensktoppens topplista på sverigesradio.se gick inte att nå eller "
                       "har inte veckans lista än. Försöker igen vid nästa körning.")
            return None
        warn(ui, "Svensktoppens topplista på sverigesradio.se gick inte att nå eller har "
                 "inte veckans lista än. Alla låtar som spelades tas med, även veckans "
                 "bubblare. Synka Svensktoppen med tvingad uppdatering senare.")
    else:
        warn(ui, "Kunde inte läsa Svensktoppens topplista på sverigesradio.se. Sidan kan "
                 "ha gjorts om, och då behöver sr_toplist i topplistor_sv.py rättas. Tills "
                 "dess tas alla låtar som spelades med, även veckans bubblare.")
    return tracks


def sr_list(chart, episodes, ui, before=None, wait=False):
    """(datum, [(artist, titel), ...]) för det senaste avsnittet som har en
    låtlista, eller None. Med before tas det senaste avsnittet som sändes
    före det datumet, alltså förra veckans lista.

    Tar senaste avsnittet som har en låtlista, eftersom listan för ett nyss
    sänt avsnitt inte alltid är publicerad än. Flödet innehåller också
    webbinslag utan låtlista, som hoppas över på samma sätt."""
    for episode in episodes:
        if before and parse_date(episode_date(episode)) >= parse_date(before):
            continue
        songs = sr_get("playlists/getplaylistbyepisodeid", id=episode["id"]).get("song", [])
        if songs:
            break
        if not before:
            ui.message(f"Ingen låtlista för '{episode['title']}', provar föregående avsnitt.")
    else:
        if not before:
            ui.message("Hittade ingen låtlista hos Sveriges Radio, spellistan lämnas orörd.")
        return None

    # Listan räknas ner i sändning, så den senast spelade låten är etta.
    songs.sort(key=lambda s: s["starttimeutc"], reverse=True)

    tracks, seen = [], set()
    for s in songs:
        key = (s["artist"].lower(), s["title"].lower())
        if key not in seen:
            seen.add(key)
            tracks.append((s["artist"], s["title"]))

    date = episode_date(episode)
    if chart.get("toplist"):
        tracks = use_toplist(chart, date, tracks, None if before else ui, wait)
        if tracks is None:
            return None
    return date, tracks


def fetch_previous(chart, date):
    """Listan veckan före date, hämtad från källan: {"date", "tracks"} eller
    None. Hämtas i stället för att lita på den sparade historiken, som kan
    sakna en vecka."""
    if chart["source"] == "stl":
        _, week, year = date.split()
        year, week, _ = (Date.fromisocalendar(int(year), int(week), 1)
                         - timedelta(weeks=1)).isocalendar()
        tracks = stl_tracks(chart["chart_id"], year, week)
        found = (f"vecka {week} {year}", tracks) if tracks else None
    else:
        episodes = sr_get("episodes/index", programid=chart["program_id"],
                          size=EPISODES_TO_TRY).get("episodes", [])
        found = sr_list(chart, episodes, None, before=date)
    if not found:
        return None
    return {"date": found[0], "tracks": found[1], "fetched": True,
            **({"toplist": True} if chart.get("toplist") else {})}


def returning_keys(chart, date, tracks, previous):
    """Låtarna på listan som kommer tillbaka efter att ha varit borta, enligt
    källan: en sorterad lista med låtarnas nycklar. None om det inte går att
    veta, och då räknas de som nya. Svensktoppens topplista märker dem
    "(Åt)". Sverigetopplistan märker i stället de nya, så där kommer en låt
    tillbaka om den varken är märkt som ny eller låg på förra veckans lista.
    Hämtar sidan om den inte redan är hämtad, t.ex. för en sparad lista."""
    if not previous:
        return None
    if chart["source"] == "sr":
        if not chart.get("toplist"):
            return None
        if date not in _sr_returning:
            try:
                page = sr_toplist(chart["program_id"], parse_date(date))
            except NetworkError:
                page = None
            listed = toplist_tracks(page["list"], tracks) if page else None
            if listed and page["date"] == parse_date(date):
                remember_toplist(date, listed, page)
        found = _sr_returning.get(date)
        return None if found is None else sorted(found)
    _, week, year = date.split()
    week_key = (chart["chart_id"], int(year), int(week))
    if week_key not in _stl_new:
        with suppress(NetworkError):
            stl_tracks(*week_key)
    new = _stl_new.get(week_key)
    if new is None:
        return None
    before = {choice_key(a, t) for a, t in previous["tracks"]}
    return sorted(key for key in (choice_key(a, t) for a, t in tracks)
                  if key not in new and key not in before)


def fetch_stl_chart(chart, ui):
    """En lista från sverigetopplistan.se. Den har inget API, så vi läser
    webbsidan. Veckans lista kommer på fredagen, så finns den inte än tar vi
    förra veckans."""
    today = Date.today()
    for weeks_back in range(2):
        year, week, _ = (today - timedelta(weeks=weeks_back)).isocalendar()
        tracks = stl_tracks(chart["chart_id"], year, week)
        if tracks:
            return f"vecka {week} {year}", tracks
        if weeks_back == 0:
            ui.message(f"Listan för vecka {week} är inte publicerad än, tar förra veckans.")
    ui.message("Hittade ingen lista hos Sverigetopplistan, spellistan lämnas orörd.")
    return None


# Sverigetopplistans id för låtarna, (lista, år, vecka) -> {låt: id}, för
# statistiken. Sparas bara för listor som fanns.
_stl_ids = {}
# Låtarna som Sverigetopplistan märker som nya, (lista, år, vecka) -> {låt}.
# En låt som inte är märkt och inte låg på förra veckans lista kommer
# tillbaka. Saknas veckan gick märkningen inte att läsa, se returning_keys.
_stl_new = {}


def stl_tracks(chart_id, year, week):
    """[(artist, titel), ...] för en vecka, eller en tom lista om veckans
    lista inte finns än."""
    try:
        response = requests.get(STL_URL.format(id=chart_id, year=year, week=week),
                                headers={"User-Agent": "topplistor_sv"}, timeout=30)
        response.raise_for_status()
    except requests.RequestException as e:
        raise network_error("Kunde inte hämta listan från Sverigetopplistan", e) from e
    page = response.text
    if "charts-list" not in page:
        # Sidan har bytt utseende, eller visar "ingen lista för vald period (ännu)".
        if "ingen lista" in page.casefold():
            return []
        raise NetworkError("Kunde inte läsa listan från Sverigetopplistan, sidan har "
                           "kanske ändrats.")

    def text(fragment):
        return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())

    tracks, ids, new = [], {}, set()
    for item in page.split('<li class="charts-list__item')[1:]:
        title = re.search(r'<h2 class="title"[^>]*>(.*?)</h2>', item, re.S)
        artist = re.search(r'<p class="artist[^"]*">(.*?)</p>', item, re.S)
        if title and artist:
            track = (nice_case(text(artist.group(1))), nice_case(text(title.group(1))))
            tracks.append(track)
            sart = re.search(r'data-sart="(\d+)"', item)
            if sart:
                ids[choice_key(*track)] = sart.group(1)
            if re.search(r'class="badge badge-new"', item):
                new.add(choice_key(*track))
    if tracks:
        _stl_ids[(chart_id, year, week)] = ids
        # Utan märken alls (t.ex. certifieringar) har sidan troligen gjorts
        # om, och då går det inte att säga vilka låtar som är nya.
        if 'class="badge' in page:
            _stl_new[(chart_id, year, week)] = new
    return tracks


STL_STATS_URL = "https://sverigetopplistan.se/wp-admin/admin-ajax.php"


def stl_song_stats(chart_id, year, week, sart):
    """Sverigetopplistans statistik för en låt: {"weeks", "peak", "first"},
    eller None om den inte gick att läsa. Samma uppgifter som under
    Statistik på webbsidan."""
    try:
        response = requests.post(STL_STATS_URL, timeout=30,
                                 headers={"User-Agent": "topplistor_sv"},
                                 data={"action": "preload_item", "liid": chart_id,
                                       "sart": sart, "dspy": year, "dspp": week,
                                       "search": ""})
        response.raise_for_status()
    except requests.RequestException:
        return None
    page = html.unescape(re.sub(r"<[^>]+>", " ", response.text))
    weeks = re.search(r"(\d+)\s+Veckor på listan", page)
    peak = re.search(r"(\d+)\s+Högsta placering", page)
    first = re.search(r"Första placering:\s*Vecka\s+(\d+),\s*\d+\s+\w+\s+(\d{4})", page)
    if not weeks:
        return None
    # En låt på sin första vecka har ingen högsta placering eller första
    # placering än. Då fyller chart_stats i veckans.
    return {"weeks": int(weeks.group(1)), "peak": int(peak.group(1)) if peak else None,
            "first": f"vecka {first.group(1)} {first.group(2)}" if first else None}


def nice_case(text):
    """Sverigetopplistan skriver allt med versaler: "SOMBR - MY BODY ISN'T
    READY" blir "Sombr - My Body Isn't Ready"."""
    if text != text.upper():
        return text
    return re.sub(r"\w[\w']*", lambda m: m.group()[0].upper() + m.group()[1:].lower(), text)


def date_heading(date):
    """T.ex. "Sändes 22 november 2026" eller "Vecka 47 2026"."""
    return date[0].upper() + date[1:] if date.startswith("vecka") else f"Sändes {date}"


def episode_date(episode):
    """Gör om SR:s "/Date(1791709380000)/" till t.ex. "11 oktober 2026"."""
    ms = int(re.search(r"\d+", episode["publishdateutc"]).group())
    d = datetime.fromtimestamp(ms / 1000)
    return f"{d.day} {MONTHS[d.month - 1]} {d.year}"


def login_value(cookies):
    return next((c["value"] for c in cookies if c["name"] == LOGIN_COOKIE), None)


# Chromium kan bara ha profilen öppen i en process åt gången, och appen
# kollar inloggningen i flera trådar.
_profile_lock = threading.Lock()


def read_cookies(headless, stale=None):
    """Öppnar Chromium med den sparade profilen och returnerar YouTube-cookies.

    I synligt läge väntar den tills användaren har loggat in. En utgången
    inloggning (stale) räknas inte, utan då väntar den på en ny."""
    with _profile_lock:
        return _read_cookies(headless, stale)


def _read_cookies(headless, stale):
    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            PROFILE_DIR,
            headless=headless,
            # Utan detta vägrar Google ibland inloggning i automatiserade webbläsare.
            ignore_default_args=["--enable-automation"],
            args=["--disable-blink-features=AutomationControlled"],
        )
        page = context.pages[0] if context.pages else context.new_page()
        try:
            page.goto(YTM_URL)
        except PlaywrightError as e:
            context.close()
            raise NetworkError("Kunde inte nå YouTube Music.") from e

        deadline = time.time() + (0 if headless else LOGIN_TIMEOUT)
        try:
            while True:
                cookies = context.cookies(YTM_URL)
                value = login_value(cookies)
                if value is not None and value != stale:
                    return cookies
                if time.time() > deadline:
                    return None
                page.wait_for_timeout(1000)
        except PlaywrightError:
            # Användaren stängde fönstret.
            return None
        finally:
            with suppress(PlaywrightError):
                context.close()


def make_ytmusic(cookies):
    return YTMusic({
        "cookie": "; ".join(f"{c['name']}={c['value']}" for c in cookies),
        "x-goog-authuser": "0",
        "origin": YTM_URL,
        # Räknas om av ytmusicapi vid varje anrop, men måste finnas.
        "authorization": "SAPISIDHASH 0",
    })


def login(ui, stale=None):
    ui.message("Logga in på YouTube Music i webbläsarfönstret som öppnas...")
    cookies = read_cookies(headless=False, stale=stale)
    if cookies is None:
        raise SyncError("Ingen inloggning gjordes, avbryter.")
    return make_ytmusic(cookies)


def connect_ytmusic(ui, interactive=True):
    """Loggar in på YouTube Music. Om inloggningen saknas öppnas ett fönster
    att logga in i, men inte när interactive är False."""
    cookies = read_cookies(headless=True)
    stale = None
    if cookies is not None:
        yt = make_ytmusic(cookies)
        try:
            yt.get_library_playlists(limit=1)
            return remember_login(yt)
        except requests.RequestException:
            raise
        except Exception:
            # Cookies finns men sessionen har gått ut.
            stale = login_value(cookies)
    if not interactive:
        raise SyncError("Inloggningen på YouTube Music har gått ut. Öppna Topplistor SV "
                        "och synka en gång för att logga in igen.")
    return remember_login(login(ui, stale=stale))


def remember_login(yt):
    """Sparar inloggningen från en synk, så att optional_login använder den."""
    global _login
    _login = yt
    return yt


def account_name(yt):
    """Namnet på kontot som yt är inloggat med, eller None om det inte går att
    ta reda på."""
    try:
        info = yt.get_account_info()
    except Exception:  # noqa: BLE001 – namnet är bara till för att visas
        return None
    return info.get("accountName") or info.get("channelHandle")


def logout():
    """Loggar ut från YouTube Music genom att ta bort webbläsarprofilen med
    inloggningen. Nästa synk ber dig logga in igen."""
    global _login
    with _profile_lock, _login_lock:
        _login = None
        shutil.rmtree(PROFILE_DIR, ignore_errors=True)


def normalize(text):
    return " ".join(re.sub(r"[^\w\s]", " ", text.casefold()).split())


def strip_version(title):
    """Tar bort t.ex. "(Radio Edit)", "[Remix]" och "- Live" från en titel."""
    return re.sub(r"\s*(\(.*?\)|\[.*?\]|\s-\s.*)", "", title)


def similarity(a, b):
    return SequenceMatcher(None, normalize(a), normalize(b)).ratio()


def split_artists(artists):
    parts = re.split(r",|&| feat\.? | ft\.? | x | och ", artists, flags=re.IGNORECASE)
    return [p.strip() for p in parts if p.strip()]


def title_score(wanted, found):
    exact = similarity(wanted, found)
    if exact == 1:
        return 1.0
    return max(exact, VERSION_PENALTY * similarity(strip_version(wanted), strip_version(found)))


# Ord som binder ihop artister och inte ingår i namnen.
CONNECTORS = {"and", "och", "feat", "ft", "featuring", "with", "x", "med"}


def artist_words(artists):
    """Alla artisters namn som ett ord-set utan bindeord, så att "Prince And
    The Revolution" och "Prince & The Revolution" blir samma."""
    return " ".join(sorted(w for w in normalize(" ".join(artists)).split()
                           if w not in CONNECTORS))


def artist_score(wanted, found):
    """Hur väl artistlistorna täcker varandra, åt båda hållen. Jämför också
    alla artister tillsammans, eftersom listor och YouTube Music delar upp
    namn med "and", "&" och "+" på olika sätt."""
    if not wanted or not found:
        return 0.0
    best = [max(similarity(w, f) for f in found) for w in wanted]
    best += [max(similarity(f, w) for w in wanted) for f in found]
    each = sum(best) / len(best)
    together = SequenceMatcher(None, artist_words(wanted), artist_words(found)).ratio()
    return max(each, together)


def split_title(title):
    """Flyttar gästartister ur titeln: "Låt + A (feat. B)" -> ("Låt", ["A", "B"])."""
    guests = []
    feat = r"\s*[\(\[](?:feat\.?|ft\.?|with)\s+([^\)\]]+)[\)\]]"
    guests += re.findall(feat, title, flags=re.IGNORECASE)
    title = re.sub(feat, "", title, flags=re.IGNORECASE)
    title, *plus = title.split(" + ", 1)
    guests += plus
    return title.strip(), [a for g in guests for a in split_artists(g)]


def match_score(artist, title, result):
    wanted_title, wanted_guests = split_title(title)
    found_title, found_guests = split_title(result.get("title", ""))
    wanted_artists = list(dict.fromkeys(split_artists(artist) + wanted_guests))
    found_artists = [a for r in result.get("artists") or [] for a in split_artists(r["name"])]
    found_artists = list(dict.fromkeys(found_artists + found_guests))
    return title_score(wanted_title, found_title) * artist_score(wanted_artists, found_artists)


@functools.cache
def search_client():
    """YouTube Music utan inloggning, för sökningar."""
    return YTMusic()


_login = None
_login_lock = threading.Lock()


def optional_login():
    """Inloggad YouTube Music om du redan är inloggad, annars None. Öppnar
    aldrig något fönster. Används för att söka även vid en provkörning.

    Bara en lyckad inloggning sparas. Ett None sparas inte, eftersom du kan
    logga in efteråt med en synk, och då ska direktändringar och sökningar
    börja använda inloggningen utan att appen startas om. Låset hindrar två
    trådar från att öppna webbläsarprofilen samtidigt."""
    global _login
    with _login_lock:
        if _login is None:
            try:
                _login = connect_ytmusic(None, interactive=False)
            except (SyncError, NetworkError, requests.RequestException):
                return None
        return _login


def video_id_from(text):
    """videoId ur en länk till en låt på YouTube Music eller YouTube, som den
    du får med Dela, till exempel
    https://music.youtube.com/watch?v=eQEmTzYaiG0&si=srwFl1-U5z79TDuP, eller
    None om texten inte är en sådan länk."""
    text = text.strip()
    if " " in text:
        return None
    url = urlparse(text if "://" in text else "https://" + text)
    host = (url.hostname or "").removeprefix("www.").removeprefix("m.")
    if url.scheme not in ("http", "https"):
        return None
    if host == "youtu.be":
        video = url.path.strip("/")
    elif host in ("youtube.com", "music.youtube.com"):
        video = parse_qs(url.query).get("v", [""])[0]
    else:
        return None
    return video if re.fullmatch(r"[\w-]{11}", video) else None


def song_from_link(clients, artist, title, video):
    """Låten som en inklistrad länk pekar på, som en sökträff med matchning."""
    track = None
    for yt in clients:
        try:
            tracks = yt.get_watch_playlist(videoId=video, limit=1).get("tracks") or []
        except YTMusicServerError:
            # Länken pekar inte på någon låt som finns, eller inte för den här klienten.
            continue
        if tracks and tracks[0].get("videoId") == video:
            track = tracks[0]
            break
    if track is None:
        return []
    return [(track, round(100 * match_score(artist, title, track)))]


def search_songs(clients, artist, title, query=None):
    """Söker med alla clients och returnerar [(sökträff, matchning 0–100), ...]
    med bästa matchningen först, högst SEARCH_RESULTS stycken.

    Vi söker både med och utan inloggning, eftersom ingen av dem är pålitlig
    ensam: inloggad saknas ibland originalet helt (t.ex. Billie Jean med
    Michael Jackson) och utan inloggning saknas andra (t.ex. Dancing On My
    Own med Robyn). Varje sökning ger 20 träffar i ett anrop.

    Blir bästa träffen svag och låten har flera artister söks det också på
    varje artist för sig med titeln. Ett felstavat namn kan annars stjälpa
    hela sökningen, som "Sissel Kyrkjebö" (rätt är Kyrkjebø) på
    Sverigetopplistan.

    Är query en länk till en låt, som den du får med Dela på YouTube Music,
    blir just den låten enda träffen."""
    video = video_id_from(query) if query else None
    if video:
        return song_from_link(clients, artist, title, video)
    results, seen = [], set()

    def search(q):
        for yt in clients:
            for r in yt.search(q, filter="songs", limit=SEARCH_RESULTS):
                if r.get("videoId") and r["videoId"] not in seen:
                    seen.add(r["videoId"])
                    results.append(r)
        scored = [(r, round(100 * match_score(artist, title, r))) for r in results]
        # sort() är stabil, så YouTubes ordning avgör vid lika värde.
        scored.sort(key=lambda rs: rs[1], reverse=True)
        return scored

    scored = search(query or f"{artist} {title}")
    if query is None:
        bare_title, guests = split_title(title)
        artists = list(dict.fromkeys(split_artists(artist) + guests))
        for one in artists if len(artists) > 1 else []:
            if scored and scored[0][1] >= WARN_BELOW:
                break
            scored = search(f"{one} {bare_title}")
    return scored[:SEARCH_RESULTS]


def choose_song(scored, search):
    """Låter användaren välja bland sökträffarna i terminalen. search(fråga) gör
    en ny sökning. Returnerar (sökträff, matchning, spara), där sökträffen är
    None om låten
    hoppas över, och om valet ska sparas: inte när det inte fanns några
    träffar att välja bland."""
    indent = " " * 12
    while True:
        if scored:
            for n, (result, score) in enumerate(scored, 1):
                print(f"{indent}{n}. {score:3}%  {describe(result)}")
        else:
            print(f"{indent}Inga träffar.")
        answer = input(f"{indent}Välj [Enter = 1, s = hoppa över, annat = sök på nytt "
                       "eller klistra in en länk]: ").strip()
        if not answer:
            return (*scored[0], True) if scored else (None, 0, False)
        if answer.lower() == "s":
            return None, 0, bool(scored)
        if answer.isdigit() and 1 <= int(answer) <= len(scored):
            return (*scored[int(answer) - 1], True)
        scored = search(answer)


def describe(result):
    artists = ", ".join(a["name"] for a in result.get("artists") or [])
    return f"{artists} - {result.get('title', '')}"


def choice_key(artist, title):
    return f"{artist} - {title}".casefold()


def load_choices():
    """Dina tidigare val från -i: {"artist - titel": {"videoId", "match"} eller
    {"skip"}}. En överhoppning kan ha ett slutdatum, {"skip", "until":
    "2027-01-06"}, och gäller då till och med det datumet. Utgångna val tas
    inte med, och försvinner ur filen nästa gång valen sparas."""
    try:
        choices = json.loads(CHOICES_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        print(f"Kunde inte läsa {CHOICES_FILE.name}, struntar i sparade val.")
        return {}
    today = Date.today().isoformat()
    kept = {}
    for key, value in choices.items():
        if value.get("until", today) >= today:
            kept[key] = value
        elif value.get("videoId"):
            # Överhoppningen är slut, men versionen du valde gäller.
            kept[key] = {"videoId": value["videoId"], "match": value.get("match")}
    return kept


def short_date(iso):
    """T.ex. "6 januari 2027" för "2027-01-06", utan år om det är i år."""
    when = Date.fromisoformat(iso)
    text = f"{when.day} {MONTHS[when.month - 1]}"
    return text if when.year == Date.today().year else f"{text} {when.year}"


def choice_text(value):
    """Ett sparat val i ord, t.ex. "hoppas över till och med 6 januari"."""
    if value.get("skip"):
        until = value.get("until")
        return f"hoppas över till och med {short_date(until)}" if until else "hoppas över"
    return f"-> {value.get('match')}"


def christmas_season(today=None):
    """November till januari, då spellistan med jullåtarna och "över julen"
    visas. Resten av året syns de inte."""
    return (today or Date.today()).month in (11, 12, 1)


def skip_periods(today=None):
    """Hur länge en låt kan hoppas över tillfälligt: [(text, datum), ...].
    Under julsäsongen (november till trettonhelgen) finns "över julen", som
    gäller till och med 6 januari."""
    today = today or Date.today()
    periods = [("I en vecka", today + timedelta(days=7)),
               ("I fyra veckor", today + timedelta(days=28))]
    if christmas_season(today) and not (today.month == 1 and today.day >= 6):
        epiphany = Date(today.year + (today.month >= 10), 1, 6)
        periods.append(("Över julen, till och med 6 januari", epiphany))
    return [(text, when.isoformat()) for text, when in periods]


def skip_date(text):
    """Slutdatum för --till: ÅÅÅÅ-MM-DD, eller ett antal veckor som "4v"."""
    m = re.fullmatch(r"(\d+)\s*v", text.strip().casefold())
    try:
        when = (Date.today() + timedelta(weeks=int(m.group(1))) if m
                else Date.fromisoformat(text.strip()))
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{text} är inget datum; skriv t.ex. 2027-01-06 eller 4v") from None
    if when < Date.today():
        raise argparse.ArgumentTypeError(f"{text} har redan varit")
    return when.isoformat()


def save_choices(choices):
    CHOICES_FILE.write_text(json.dumps(choices, ensure_ascii=False, indent=2, sort_keys=True)
                            + "\n", encoding="utf-8")


def load_blocked():
    """Blockerade artister, som de skrevs in, t.ex. ["Humlan Djojj"]."""
    try:
        data = json.loads(BLOCKED_FILE.read_text(encoding="utf-8"))
        return [a for a in data.get("artister", []) if isinstance(a, str) and a.strip()]
    except FileNotFoundError:
        return []
    except (ValueError, AttributeError):
        print(f"Kunde inte läsa {BLOCKED_FILE.name}, blockerar inga artister.")
        return []


def save_blocked(artists):
    BLOCKED_FILE.write_text(json.dumps({"artister": artists}, ensure_ascii=False, indent=2)
                            + "\n", encoding="utf-8")


def block_artist(artist):
    """Blockerar en artist. Returnerar False om den redan var blockerad."""
    artists = load_blocked()
    if any(normalize(a) == normalize(artist) for a in artists):
        return False
    save_blocked(sorted(artists + [artist.strip()], key=str.casefold))
    return True


def unblock_artist(artist):
    """Tar bort en blockering. Returnerar False om artisten inte var blockerad."""
    artists = load_blocked()
    kept = [a for a in artists if normalize(a) != normalize(artist)]
    if len(kept) == len(artists):
        return False
    save_blocked(kept)
    return True


def track_artists(artist, title):
    """Alla artister för en låt, även gästartister i titeln."""
    guests = split_title(title)[1]
    return list(dict.fromkeys(split_artists(artist) + guests))


def block_pattern(text):
    """En blockering som reguljärt uttryck. Den gäller var som helst bland
    artisterna, så "humlan djojj" blockerar även "Humlan Djojj & Josefine
    Götestam", och * står för vad som helst, t.ex. "humlan*götestam".
    Skiftläge och skiljetecken spelar ingen roll."""
    parts = [normalize(part) for part in text.split("*")]
    return re.compile(".*".join(re.escape(part) for part in parts))


def blocked_by(artist, title, blocked):
    """Den blockering som gör att låten hoppas över, eller None. Jämför med
    alla artister, även gästartister i titeln."""
    haystack = normalize(" ".join([artist, *split_title(title)[1]]))
    for pattern in blocked:
        if normalize(pattern.replace("*", " ")) and block_pattern(pattern).search(haystack):
            return pattern
    return None


def save_choice(artist, title, result, until=None):
    """Sparar ditt val för en låt: en sökträff, eller None för att hoppa över.
    Med until (ÅÅÅÅ-MM-DD) hoppas låten bara över till och med det datumet.

    En tillfällig överhoppning behåller versionen du har valt, och att välja
    version för en låt som hoppas över julen behåller överhoppningen. Versionen
    används i spellistan med jullåtarna och när överhoppningen är slut."""
    choices = load_choices()
    key = choice_key(artist, title)
    old = choices.get(key) or {}
    version = {"videoId": result["videoId"], "match": describe(result)} if result else \
        {k: old[k] for k in ("videoId", "match") if k in old and until}
    if result is None:
        choices[key] = {"skip": True, **({"until": until} if until else {}), **version}
    elif christmas_skip(old):
        choices[key] = {**old, **version}
    else:
        choices[key] = version
    save_choices(choices)


def rechoose(args, artist, title):
    """Ska du välja om låten med --valj-om, även om den matchar eller redan
    har ett sparat val?"""
    key = choice_key(artist, title)
    return any(text.casefold().strip() in key for text in getattr(args, "valj_om", None) or [])


def rechoose_any(args):
    return bool(getattr(args, "valj_om", None))


def remove_choice(key):
    """Tar bort ett sparat val. Returnerar det borttagna, för att kunna ångra."""
    choices = load_choices()
    removed = choices.pop(key, None)
    if removed is not None:
        save_choices(choices)
    return removed


def restore_choices(saved):
    """Lägger tillbaka val, t.ex. för att ångra en borttagning: {nyckel: val}."""
    choices = load_choices()
    choices.update(saved)
    save_choices(choices)


def choice_names():
    """Valen sparas med gemener, t.ex. "robyn - dancing on my own". Det här
    ger låtarna som de står på listorna: {nyckel: (artist, titel)}, från
    den här och förra veckans listor."""
    names = {}
    for entry in load_history().values():
        for week in (entry.get("previous") or {}, entry):
            for artist, title in week.get("tracks", []):
                names[choice_key(artist, title)] = (artist, title)
    return names


def block_songs(text, until=None):
    """Blockerar låtarna på veckans listor vars "artist - titel" innehåller
    text, genom att spara ett val att hoppa över dem, med until bara till och
    med det datumet. Returnerar låtarna."""
    needle = text.casefold().strip()
    songs = [song for key, song in choice_names().items() if needle and needle in key]
    for artist, title in songs:
        save_choice(artist, title, None, until)
    return songs


def forget_choices(text):
    """Glömmer sparade val för låtar vars "artist - titel" innehåller text.
    Returnerar de glömda låtarna."""
    choices = load_choices()
    needle = text.casefold().strip()
    forgotten = [k for k in choices if needle and needle in k]
    for k in forgotten:
        del choices[k]
    if forgotten:
        save_choices(choices)
    return forgotten


EXPORT_FORMAT = "topplistor_sv"


def export_data(path):
    """Sparar dina val, blockerade artister och inställningar i en fil, för
    att flytta dem till en annan dator med import_data. Inloggningen tas inte
    med. Returnerar (antal val, antal blockerade)."""
    choices, blocked = load_choices(), load_blocked()
    data = {"format": EXPORT_FORMAT, "version": 1,
            "exporterad": datetime.now().isoformat(timespec="seconds"),
            "val": choices, "blockerade": blocked, "installningar": load_settings()}
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)
                          + "\n", encoding="utf-8")
    return len(choices), len(blocked)


def read_export(path):
    """Läser en fil från export_data: (val, blockerade, inställningar).
    Kastar ValueError om filen inte är en sådan export."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ValueError("Filen är ingen export från Topplistor SV.") from e
    if not isinstance(data, dict) or data.get("format") != EXPORT_FORMAT:
        raise ValueError("Filen är ingen export från Topplistor SV.")
    choices = {k: v for k, v in (data.get("val") or {}).items()
               if isinstance(k, str) and isinstance(v, dict)
               and (v.get("skip") is True or isinstance(v.get("videoId"), str))}
    blocked = [a for a in data.get("blockerade") or [] if isinstance(a, str) and a.strip()]
    settings = {k: v for k, v in (data.get("installningar") or {}).items() if k in DEFAULTS}
    return choices, blocked, settings


def import_data(path):
    """Lägger till val, blockerade artister och inställningar från en fil
    från export_data. Ett val för samma låt ersätts av det importerade,
    blockeringarna läggs till de du har, och importerade inställningar
    ersätter dina. Returnerar (antal val, antal nya blockeringar)."""
    choices, blocked, settings = read_export(path)
    today = Date.today().isoformat()
    choices = {k: v for k, v in choices.items() if v.get("until", today) >= today}
    if choices:
        save_choices({**load_choices(), **choices})
    mine = load_blocked()
    have = {normalize(a) for a in mine}
    new = [a.strip() for a in blocked if normalize(a) not in have]
    if new:
        save_blocked(sorted(mine + new, key=str.casefold))
    if settings:
        save_settings({**load_settings(), **settings})
        settings = load_settings()  # rensar bort listor som inte finns
    return len(choices), len(new)


def fingerprint(tracks, choices, blocked):
    """Sammanfattar det som avgör spellistans innehåll utöver listan själv:
    dina val för listans låtar och blockerade artister. Ändras något av det
    ska spellistan uppdateras, även om veckans lista redan är synkad."""
    data = [sorted(normalize(b) for b in blocked),
            [choices.get(choice_key(a, t)) for a, t in tracks]]
    return hashlib.sha1(json.dumps(data, sort_keys=True).encode()).hexdigest()[:12]


def load_history():
    """Tidigare listor: {"Svensktoppen": {"date", "tracks", "synced",
    "previous": {"date", "tracks"}}}, med listans namn som nyckel."""
    try:
        return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        print(f"Kunde inte läsa {HISTORY_FILE.name}, kan inte visa förändringar.")
        return {}


def previous_for(chart, history, date):
    """Förra veckans lista att jämföra med. Hämtas från källan en gång per ny
    lista och sparas, så att samma vecka inte hämtar den igen. Går den inte
    att hämta används den sparade historiken."""
    saved = history.get(chart["name"]) or {}
    kept = saved.get("previous") or {}
    # Svensktoppens förra vecka hämtas igen om den sparades med bubblarna,
    # innan topplistan på sverigesradio.se användes.
    if saved.get("date") == date and kept.get("fetched") and \
            (kept.get("toplist") or not chart.get("toplist")):
        return kept
    try:
        previous = fetch_previous(chart, date)
    except NetworkError:
        previous = None
    return previous or previous_chart(history, chart["name"], date)


def cutoff(tracks, limit, choices, blocked):
    """Hur många placeringar som behövs för limit låtar i spellistan, räknat
    bara bland låtar som inte är blockerade eller överhoppade. Med topp 40 och
    två blockerade låtar bland de 40 första blir det alltså 42."""
    if not limit:
        return len(tracks)
    count = 0
    for position, (artist, title) in enumerate(tracks, 1):
        if blocked_by(artist, title, blocked) or \
                (choices.get(choice_key(artist, title)) or {}).get("skip"):
            continue
        count += 1
        if count == limit:
            return position
    return len(tracks)


def visible_part(tracks, previous, limit, choices, blocked):
    """Listan och förra veckans lista så långt som den visas med limit,
    så att "ny" och "ut" gäller samma placeringar båda veckorna."""
    shown = cutoff(tracks, limit, choices, blocked)
    if previous and limit:
        previous = {**previous, "tracks": previous["tracks"][:shown]}
    return tracks[:shown], previous


def previous_chart(history, name, date):
    """Listan att jämföra med: förra veckans, även om den här veckan redan är sparad."""
    saved = history.get(name)
    if saved and saved["date"] == date:
        return saved.get("previous")
    return saved


def remember_chart(history, name, date, tracks, previous, limit=None, returning=None):
    """Sparar veckans lista, listan den jämförs med och låtarna som kommer
    tillbaka. Är de okända (None) saknas "returning", så att de hämtas igen
    senare, se refresh_returning."""
    saved = history.get(name)
    entry = {"date": date, "tracks": tracks}
    if limit:
        entry["limit"] = limit
    if returning is not None:
        entry["returning"] = returning
    if saved and saved["date"] == date:
        for key in ("synced", "fingerprint", "blocked", "videos", "reverse", "playlist_id",
                    "matches", "stats", "stats_date", "stats_toplist", "returning"):
            if key == "returning" and returning is not None:
                continue
            if key in saved:
                entry[key] = saved[key]
    if previous:
        entry["previous"] = previous
    # Jullåtarnas videor gäller samma låt nästa vecka också, se christmas_songs.
    keys = {choice_key(a, t) for a, t in tracks}
    # En låt som inte hittades söks igen.
    kept = {k: v for k, v in ((saved or {}).get("christmas_videos") or {}).items()
            if k in keys and v.get("videoId")}
    if kept:
        entry["christmas_videos"] = kept
    history[name] = entry
    save_history(history)


STATS_WEEKS_BACK = 52  # så långt bakåt Svensktoppens statistik räknas första gången
# Svensktoppens statistik räknas om när den sparades av en äldre version:
# 1 räknade inte veckorna före ett uppehåll för låtar som kommer tillbaka.
STATS_TOPLIST = 2


class _Quiet:
    def message(self, text):
        pass


def chart_stats(chart, date, tracks, previous, old_entry):
    """Statistik för veckans låtar: {låt: {"weeks", "peak", "first"}}, med
    antal veckor på listan, högsta placering och första veckan.

    Har förra veckans statistik sparats räknas den upp: en låt som låg på
    förra veckans lista får en vecka till och kanske en ny högsta placering.
    Bara övriga låtar behöver hämtas. Sverigetopplistan har statistiken för
    varje låt. Sveriges Radio har den inte, så för Svensktoppen räknas den
    fram ur tidigare veckors listor, som veckor i rad på listan."""
    keys = [choice_key(a, t) for a, t in tracks]
    if chart.get("toplist") and old_entry.get("stats_toplist") != STATS_TOPLIST:
        old_entry = {}  # räknad med bubblarna, eller utan återkomsterna
    old = old_entry.get("stats") or {}
    same_week = old_entry.get("stats_date") == date
    on_previous = {choice_key(a, t) for a, t in (previous or {}).get("tracks", [])}
    counted = bool(previous) and old_entry.get("stats_date") == previous["date"]
    stats, missing = {}, []
    for pos, key in enumerate(keys, 1):
        if same_week and key in old:
            # Samma vecka igen: bara låtar som inte fick någon statistik hämtas.
            stats[key] = old[key]
        elif counted and key in old and key in on_previous:
            was = old[key]
            stats[key] = {**was, "weeks": was["weeks"] + 1, "peak": min(was["peak"], pos)}
        elif counted and key not in on_previous and chart["source"] == "sr" \
                and _sr_weeks.get(date, {}).get(key, 1) == 1:
            # Ny på listan. En låt som kommer tillbaka räknas fram nedan.
            stats[key] = {"weeks": 1, "peak": pos, "first": date}
        else:
            missing.append((pos, key))
    if not missing:
        return sr_page_weeks(date, stats)
    if chart["source"] == "stl":
        _, week, year = date.split()
        ids = _stl_ids.get((chart["chart_id"], int(year), int(week)))
        if ids is None:
            stl_tracks(chart["chart_id"], int(year), int(week))
            ids = _stl_ids.get((chart["chart_id"], int(year), int(week)), {})
        wanted = [(pos, key, ids[key]) for pos, key in missing if key in ids]
        with ThreadPoolExecutor(max_workers=6) as pool:
            found = pool.map(lambda item: (item[0], item[1], stl_song_stats(
                chart["chart_id"], int(year), int(week), item[2])), wanted)
            for pos, key, value in found:
                if value:
                    stats[key] = {**value, "peak": min(value["peak"] or pos, pos),
                                  "first": value["first"] or date}
    else:
        stats.update(sr_backfill(chart, date, tracks, missing))
    return sr_page_weeks(date, stats)


def sr_page_weeks(date, stats):
    """Topplistan på sverigesradio.se har antalet veckor på listan, även för
    en låt som kommer tillbaka. Det används när det finns. Stämmer det inte
    med veckorna som räknades fram är första veckan okänd, eftersom låten
    låg på listan längre tillbaka än så."""
    for key, weeks in _sr_weeks.get(date, {}).items():
        if key in stats:
            first = stats[key]["first"] if stats[key]["weeks"] == weeks else None
            stats[key] = {**stats[key], "weeks": weeks, "first": first}
    return stats


def sr_backfill(chart, date, tracks, missing):
    """Räknar fram veckor på Svensktoppen för låtarna i missing,
    [(placering, låt), ...], genom att gå bakåt bland tidigare veckors listor
    tills ingen av dem finns kvar. Veckor i rad, utom när topplistan säger
    att låten har legat fler veckor: då hoppar den över veckorna då låten var
    borta, tills alla veckor är hittade."""
    stats = {key: {"weeks": 1, "peak": pos, "first": date} for pos, key in missing}
    target = _sr_weeks.get(date, {})
    still = set(stats)
    episodes = sr_get("episodes/index", programid=chart["program_id"],
                      size=STATS_WEEKS_BACK * 2).get("episodes", [])
    before = date
    for _ in range(STATS_WEEKS_BACK):
        if not still:
            break
        found = sr_list(chart, episodes, _Quiet(), before=before)
        if found is None:
            break
        before, week = found
        positions = {choice_key(a, t): pos for pos, (a, t) in enumerate(week, 1)}
        for key in list(still):
            if key in positions:
                stats[key]["weeks"] += 1
                stats[key]["peak"] = min(stats[key]["peak"], positions[key])
                stats[key]["first"] = before
                if stats[key]["weeks"] >= target.get(key, 0) > 1:
                    still.discard(key)
            elif stats[key]["weeks"] >= target.get(key, 0):
                still.discard(key)
    return stats


def update_stats(chart, date, tracks, previous, old_entry, ui):
    """Räknar fram statistiken för listan och visar den. Den sparas om listan
    är den som är sparad, vilket den inte alltid är vid en provkörning."""
    try:
        stats = chart_stats(chart, date, tracks, previous, old_entry)
    except (NetworkError, requests.RequestException, ValueError, KeyError):
        ui.message("Kunde inte hämta statistiken för listan, försöker igen nästa gång.")
        return
    history = load_history()
    entry = history.get(chart["name"])
    if entry and entry.get("date") == date:
        entry["stats"] = stats
        entry["stats_date"] = date
        if chart.get("toplist"):
            entry["stats_toplist"] = STATS_TOPLIST
        save_history(history)
    ui.chart_stats(chart["name"], stats)


def needs_stats(entry, chart):
    """Saknar den sparade listan statistik för någon låt? Svensktoppens
    statistik räknas om en gång om den räknades fram innan topplistan på
    sverigesradio.se användes."""
    stats = entry.get("stats") or {}
    return (entry.get("stats_date") != entry.get("date") or len(stats) < len(entry["tracks"])
            or bool(chart.get("toplist") and entry.get("stats_toplist") != STATS_TOPLIST))


def refresh_returning():
    """Hämtar låtarna som kommer tillbaka för de sparade listorna där det var
    okänt vid synken, t.ex. för att sidan inte gick att nå. Hittas de märks
    listan med "collections_stale", så att nästa schemalagda synk tar bort
    dem ur veckans nya. Returnerar namnen på listorna som fick dem."""
    found = []
    for chart in CHARTS.values():
        entry = load_history().get(chart["name"])
        if not entry or not entry.get("tracks") or not entry.get("previous") \
                or "returning" in entry:
            continue
        try:
            returning = returning_keys(chart, entry["date"],
                                       [tuple(t) for t in entry["tracks"]], entry["previous"])
        except (requests.RequestException, ValueError, KeyError):
            continue
        if returning is None:
            continue
        history = load_history()
        saved = history.get(chart["name"])
        if saved and saved.get("date") == entry["date"]:
            saved["returning"] = returning
            if returning and saved.get("synced"):
                saved["collections_stale"] = True
            save_history(history)
            found.append(chart["name"])
    return found


def collections_stale():
    """Har någon lista fått veta om återkomster efter att den synkades?"""
    return any(isinstance(entry, dict) and entry.get("collections_stale")
               for entry in load_history().values())


def collections_updated():
    history = load_history()
    stale = [entry for entry in history.values()
             if isinstance(entry, dict) and entry.pop("collections_stale", None)]
    if stale:
        save_history(history)


def refresh_stats(ui):
    """Hämtar statistiken som saknas för de sparade listorna, utan att synka.
    Statistiken kommer från Sverigetopplistan och Sveriges Radio, inte från
    YouTube Music, så det behövs ingen inloggning. Hämtar först låtarna som
    kommer tillbaka, om de var okända."""
    with suppress(Exception):
        refresh_returning()
    for chart in CHARTS.values():
        entry = load_history().get(chart["name"])
        if entry and entry.get("tracks") and needs_stats(entry, chart):
            update_stats(chart, entry["date"], [tuple(t) for t in entry["tracks"]],
                         entry.get("previous"), entry, ui)


def stats_text(stat):
    """T.ex. "12 veckor · som bäst 1", eller "1 vecka"."""
    if not stat:
        return None
    weeks = stat["weeks"]
    if weeks == 1:
        return "1 vecka"
    return f"{weeks} veckor · som bäst {stat['peak']}"


def save_history(history):
    HISTORY_FILE.write_text(json.dumps(history, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")


def mark_synced(name, date, fingerprint_now, videos=None, reverse=None, playlist_id=None,
                matches=None):
    """Spellistan har listan från date, med val och blockeringar enligt
    fingerprint_now. Då behöver en schemalagd synk inte hämta listan igen
    förrän nästa vecka, om du inte har blockerat någon artist.

    videos är {låt: videoId} för låtarna som sökningen hittade (inte dina
    val), och reverse om spellistan är i radioordning. Med dem kan spellistan
    ändras direkt utan att söka igen, se update_playlist."""
    history = load_history()
    if name in history:
        history[name]["synced"] = date
        history[name]["fingerprint"] = fingerprint_now
        history[name]["blocked"] = sorted(normalize(b) for b in load_blocked())
        if videos is not None:
            history[name]["videos"] = videos
        if reverse is not None:
            history[name]["reverse"] = reverse
        if playlist_id:
            history[name]["playlist_id"] = playlist_id
        if matches is not None:
            history[name]["matches"] = matches
        save_history(history)


def parse_date(text):
    """Gör om t.ex. "11 oktober 2026" till ett datum, och "vecka 47 2026" till
    fredagen den veckan, då Sverigetopplistan publicerar listan."""
    first, middle, year = text.split()
    if first == "vecka":
        return Date.fromisocalendar(int(year), int(middle), 5)
    return Date(int(year), MONTHS.index(middle) + 1, int(first))


def is_due(chart, history, now=None):
    """Väntas en ny lista som inte är synkad? Det är den om senaste
    sändningsdagen har passerat READY_HOUR utan att listan synkats."""
    now = now or datetime.now()
    ready = now.replace(hour=READY_HOUR, minute=0, second=0, microsecond=0)
    ready -= timedelta(days=(now.weekday() - chart["weekday"]) % 7)
    if ready > now:
        ready -= timedelta(weeks=1)
    saved = history.get(chart["name"], {})
    synced = saved.get("synced")
    # Har du blockerat eller släppt en artist sedan synken ska spellistan ändras.
    if saved.get("blocked", []) != sorted(normalize(b) for b in load_blocked()):
        return True
    # Har du ändrat hur många låtar som tas med ska spellistan ändras.
    if "limit" in chart and saved.get("limit") != chart_limit(chart, load_settings()):
        return True
    try:
        return synced is None or parse_date(synced) < ready.date()
    except ValueError:
        return True


def compute_changes(previous, tracks, returning=None):
    """Jämför med förra veckans lista. Returnerar None om ingen finns, annars
    {"date", "was": [förra placeringen, "back" för en låt som kommer
    tillbaka eller None för nya, per låt], "out": [(artist, titel, förra
    placeringen), ...]}. returning är nycklarna för låtarna som kommer
    tillbaka, se returning_keys."""
    if previous is None:
        return None

    def key(track):
        return f"{normalize(track[0])} - {normalize(track[1])}"

    was = {key(t): pos for pos, t in enumerate(previous["tracks"], 1)}
    now = {key(t) for t in tracks}
    back = set(returning or ())
    return {
        "date": previous["date"],
        "was": [was.get(key(t), "back" if choice_key(*t) in back else None)
                for t in tracks],
        "out": [(a, t, was[key((a, t))]) for a, t in previous["tracks"]
                if key((a, t)) not in now],
    }


def print_changes(changes, tracks):
    """Visar nya låtar, klättrare, fallare och låtar som lämnat listan."""
    if changes is None:
        print("Ingen tidigare lista sparad, förändringar visas från nästa vecka.")
        return

    lines = []
    for pos, ((artist, title), old) in enumerate(zip(tracks, changes["was"]), 1):
        if old is None:
            lines.append(f"    ny {pos:3}. {artist} - {title}")
        elif old == "back":
            lines.append(f"  åter {pos:3}. {artist} - {title}")
        elif old != pos:
            move = f"↑{old - pos}" if old > pos else f"↓{pos - old}"
            lines.append(f"  {move:>4} {pos:3}. {artist} - {title}  (var {old})")
    for artist, title, old in changes["out"]:
        lines.append(f"    ut      {artist} - {title}  (var {old})")

    if lines:
        print(f"Förändringar sedan {changes['date']}:")
        print("\n".join(lines))
    else:
        print(f"Inga förändringar sedan {changes['date']}.")


SUMMARY_LABELS = {"exact": "exakta träffar", "chosen": "dina val", "uncertain": "osäkra",
                  "missing": "saknas", "skipped": "överhoppade", "blocked": "blockerade"}


def summary_text(counts):
    """T.ex. "Exakta träffar: 34, dina val: 1, osäkra: 0, saknas: 0"."""
    summary = ", ".join(f"{SUMMARY_LABELS[k]}: {n}" for k, n in counts.items()
                        if n or k in ("exact", "uncertain", "missing"))
    return f"{summary[0].upper()}{summary[1:]}"


class ConsoleReporter:
    """Visar synken i terminalen. Det grafiska gränssnittet har en egen
    variant med samma metoder."""

    def __init__(self):
        self.charts = 0

    def message(self, text):
        print(text)

    def warn(self, text):
        print(f"Varning: {text}")

    def chart_stats(self, name, stats):
        pass

    def chart_started(self, name):
        if self.charts:
            print()
        self.charts += 1
        print(f"=== {name} ===")

    def chart_fetched(self, name, date, tracks, changes):
        print(f"{date_heading(date)}: {len(tracks)} låtar")
        print_changes(changes, tracks)

    def begin_tracks(self, total):
        print()

    def track(self, pos, artist, title, *, saved=None, result=None, score=0, pending=False,
              blocked=None):
        """En låt är klar, eller väntar på att användaren väljer (pending).
        blocked är den blockerade artist som gör att låten hoppas över."""
        if blocked:
            print(f"{pos:3}.    x   {artist} - {title}  (blockerad: {blocked})")
        elif saved and saved.get("skip"):
            print(f"{pos:3}.   val  {artist} - {title}  ({choice_text(saved)})")
        elif saved:
            print(f"{pos:3}.   val  {artist} - {title}")
            print(f"{'':12}-> {saved['match']}")
        elif result is None:
            print(f"{pos:3}.    -   {artist} - {title}  (hittades inte)")
        else:
            mark = "!" if score < WARN_BELOW else " "
            print(f"{pos:3}. {mark}{score:3}%  {artist} - {title}")
            if score < 100 and not pending:
                print(f"{'':12}-> {describe(result)}")

    def choose(self, pos, artist, title, scored, search):
        return choose_song(scored, search)

    def track_chosen(self, pos, result, remember):
        pass

    def playlist_updated(self, name, count):
        pass

    def summary(self, counts, valj):
        print(f"\n{summary_text(counts)}. ! = under {WARN_BELOW} %.")
        if (counts["uncertain"] or counts["missing"]) and not valj:
            print("Kör med -i för att själv välja bland träffarna för osäkra låtar.")


def find_playlist(yt, name):
    """Returnerar (spellistans id, spellistan) eller (None, None) om den inte finns."""
    for p in yt.get_library_playlists(limit=None):
        if p["title"] == name:
            try:
                return p["playlistId"], yt.get_playlist(p["playlistId"], limit=None)
            except KeyError:
                # ytmusicapi klarar inte tomma (t.ex. nyss skapade) spellistor.
                return p["playlistId"], {"tracks": []}
    return None, None


def sync_chart(get_yt, chart, args, choices, ui):
    """Synkar en lista. get_yt() loggar in på YouTube Music första gången den
    anropas, så att inget görs där om listan inte har ändrats."""
    name = chart["name"]
    ui.chart_started(name)
    fetched = fetch_chart(chart, ui, wait=args.schemalagd)
    if fetched is None:
        return
    date, full = fetched
    blocked = load_blocked()
    # Med topp N tas N låtar som inte är blockerade, så listan kortas efter
    # blockeringarna. Hela listan sparas, så att nästa låt kan ta en blockerad
    # låts plats om du blockerar en till.
    limit = chart_limit(chart, args)
    # Ordningen och antalet står i beskrivningen, så att en ändring av dem
    # uppdaterar spellistan.
    order = ", i radioordning" if args.radioordning else ""
    top = f", topp {limit}" if limit else ""
    description = f"{chart['playlist']} {date}{top}{order} ({SOURCES[chart['source']]})"

    current = fingerprint(full, choices, blocked)
    history = load_history()
    saved_entry = history.get(name, {})
    unchanged = saved_entry.get("fingerprint") == current
    if args.schemalagd and saved_entry.get("synced") == date and unchanged:
        ui.message(f"Ingen ny {name} hos {SOURCES[chart['source']]} än, försöker igen "
                   "vid nästa körning.")
        return
    previous = previous_for(chart, history, date)
    returning = returning_keys(chart, date, full, previous)
    tracks, shown_previous = visible_part(full, previous, limit, choices, blocked)
    ui.chart_fetched(name, date, tracks, compute_changes(shown_previous, tracks, returning))
    if not args.dry_run:
        remember_chart(history, name, date, full, previous, limit, returning)
    # Statistiken hämtas även vid en provkörning, eftersom den inte rör YouTube Music.
    if saved_entry.get("date") != date or needs_stats(saved_entry, chart):
        update_stats(chart, date, full, previous, saved_entry, ui)
    else:
        ui.chart_stats(name, saved_entry["stats"])

    yt = get_yt()
    # Sök både utan och med inloggning. En provkörning loggar inte in, men
    # använder inloggningen om den redan finns.
    login = optional_login() if args.dry_run else yt
    clients = [search_client()] + ([login] if login else [])
    playlist_id = playlist = None
    same_week = False
    if not args.dry_run:
        playlist_id, playlist = find_playlist(yt, chart["playlist"])
        # Beskrivningen innehåller sändningsdatumet, så samma beskrivning
        # betyder att spellistan redan har den här veckans lista. Med -i eller
        # --glom-val kan valen ändras, och har du blockerat en artist eller
        # glömt ett val sedan synken ändras innehållet. Då söker vi och
        # jämför låtarna nedan. Med -f uppdateras spellistan alltid.
        same_week = (bool(playlist) and playlist.get("description") == description
                     and not args.force)
        # Saknas uppgiften om vilken video varje låt fick (spellistan synkades
        # med en äldre version) söker vi en gång, så att spellistan sedan kan
        # ändras direkt.
        recorded = "videos" in saved_entry
        if same_week and unchanged and recorded and \
                not (args.valj or args.glom_val or rechoose_any(args)):
            ui.message(f"Spellistan '{chart['playlist']}' har redan den här listan, inget att göra.")
            mark_synced(name, date, current, playlist_id=playlist_id)
            return
    ui.begin_tracks(len(tracks))

    video_ids = []
    counts = {"exact": 0, "chosen": 0, "uncertain": 0, "missing": 0, "skipped": 0,
              "blocked": 0}
    found = {}  # låt -> videoId, för det sökningen hittade
    # låt -> {"score", "match"}, så att appen kan visa matchningen även efter
    # en omstart. score 0 och match None betyder att låten saknas.
    matched = {}
    for i, (artist, title) in enumerate(tracks, 1):
        blocker = blocked_by(artist, title, blocked)
        if blocker:
            # Söks inte ens, så blockerade låtar kostar inga anrop.
            ui.track(i, artist, title, blocked=blocker)
            counts["blocked"] += 1
            continue
        key = choice_key(artist, title)
        again = rechoose(args, artist, title)
        saved = None if again else choices.get(key)
        if saved:
            ui.track(i, artist, title, saved=saved)
            if saved.get("skip"):
                counts["skipped"] += 1
            else:
                video_ids.append(saved["videoId"])
                counts["chosen"] += 1
            continue

        scored = search_songs(clients, artist, title)
        result, score = scored[0] if scored else (None, 0)
        interactive = (args.valj and score < 100) or again
        ui.track(i, artist, title, result=result, score=score, pending=interactive)

        if interactive:
            result, score, remember = ui.choose(
                i, artist, title, scored,
                lambda query, a=artist, t=title: search_songs(clients, a, t, query=query))
            ui.track_chosen(i, result, remember)
            # Utan träffar finns inget att välja, och då hoppas låten bara över
            # den här gången. Annars blir en tillfällig miss ett permanent val.
            if remember and not args.dry_run:
                choices[key] = ({"skip": True} if result is None else
                                {"videoId": result["videoId"], "match": describe(result)})
                save_choices(choices)
            if result is None:
                counts["skipped" if remember else "missing"] += 1
                if not remember:
                    matched[key] = {"score": 0, "match": None}
                continue
            video_ids.append(result["videoId"])
            counts["chosen"] += 1
            continue

        if result is None:
            counts["missing"] += 1
            matched[key] = {"score": 0, "match": None}
            continue
        video_ids.append(result["videoId"])
        found[key] = result["videoId"]
        matched[key] = {"score": score, "match": describe(result)}
        counts["exact" if score == 100 else "uncertain"] += 1

    ui.summary(counts, args.valj)

    if args.dry_run:
        return

    if limit:
        # Reserver: nästa låtar under strecket söks också, så att de kan ta en
        # låts plats direkt om du blockerar den. Bara säkra träffar sparas, så
        # att du aldrig får frågor om låtar som inte är med i spellistan.
        reserve = [(a, t) for a, t in full[len(tracks):]
                   if not blocked_by(a, t, blocked) and choice_key(a, t) not in choices]
        for artist, title in reserve[:RESERVE]:
            scored = search_songs(clients, artist, title)
            if scored and scored[0][1] == 100:
                found[choice_key(artist, title)] = scored[0][0]["videoId"]
                matched[choice_key(artist, title)] = {"score": 100,
                                                      "match": describe(scored[0][0])}

    if not video_ids:
        ui.message("Inga låtar hittades på YouTube Music, spellistan lämnas orörd.")
        return

    if args.radioordning:
        # Som i sändningen: sista placeringen först och ettan sist.
        video_ids.reverse()

    if same_week and [t.get("videoId") for t in playlist["tracks"]] == video_ids:
        ui.message(f"Spellistan '{chart['playlist']}' har redan de här låtarna, inget att göra.")
        mark_synced(name, date, fingerprint(full, choices, blocked), found, args.radioordning,
                    playlist_id, matched)
        return

    if playlist_id is None:
        ui.message(f"Skapar spellistan '{chart['playlist']}'")
        playlist_id = yt.create_playlist(chart["playlist"], description, privacy_status="PRIVATE")
    elif playlist["tracks"]:
        # Byt ut innehållet så att spellistan alltid speglar veckans lista.
        yt.remove_playlist_items(playlist_id, playlist["tracks"])
    yt.add_playlist_items(playlist_id, video_ids, duplicates=True)
    yt.edit_playlist(playlist_id, description=description)

    mark_synced(name, date, fingerprint(full, choices, blocked), found, args.radioordning,
                    playlist_id, matched)
    ui.message(f"Lade till {len(video_ids)} låtar i '{chart['playlist']}'.")
    ui.playlist_updated(name, len(video_ids))


def load_settings():
    try:
        settings = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        print(f"Kunde inte läsa {SETTINGS_FILE.name}, struntar i sparade inställningar.")
        return {}
    settings = {k: v for k, v in settings.items() if k in DEFAULTS}
    if "listor" in settings:
        listor = [k for k in CHARTS if k in settings["listor"]]
        settings["listor"] = listor
        if not listor:
            del settings["listor"]
    return settings


def save_settings(settings):
    SETTINGS_FILE.write_text(json.dumps(settings, ensure_ascii=False, indent=2, sort_keys=True)
                             + "\n", encoding="utf-8")


def describe_settings(settings):
    """Visar inställningar som de flaggor man skriver, t.ex. "--singlar -r"."""
    flags = []
    for key, value in sorted(settings.items()):
        if key == "listor":
            flags.append("--alla" if value == list(CHARTS)
                         else " ".join(f"--{k}" for k in value))
        elif isinstance(value, bool):
            flag = key.replace("_", "-")
            flags.append(f"--{flag}" if value else f"--no-{flag}")
        else:
            flags.append(f"--{key.replace('_', '-')} {value}")
    return " ".join(flags) or "(inga)"


def top_count(text):
    """Antal låtar för --singlar-topp: ett heltal 1–100."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text} är inget heltal") from None
    if not 1 <= value <= 100:
        raise argparse.ArgumentTypeError("ange ett antal mellan 1 och 100")
    return value


def parse_args():
    """Returnerar (flaggor, flaggor angivna på kommandoraden) med sparade
    inställningar som standardvärden."""
    # SUPPRESS gör att bara flaggor som faktiskt angavs hamnar i resultatet.
    parser = argparse.ArgumentParser(description=__doc__, add_help=False,
                                     argument_default=argparse.SUPPRESS)
    parser._optionals.title = "flaggor"
    parser.add_argument("-h", "--help", action="help",
                        help="visa den här hjälpen och avsluta")
    on_off = argparse.BooleanOptionalAction
    which = parser.add_argument_group(
        "listor", "Utan någon av de här synkas alla listor. Flera går att kombinera, "
                  "t.ex. --singlar --svensktoppen.")
    for key, chart in CHARTS.items():
        which.add_argument(f"--{key}", dest="listor", action="append_const", const=key,
                           help=f"synka {chart['name']} från {SOURCES[chart['source']]} "
                                f"till spellistan \"{chart['playlist']}\"")
    which.add_argument("--alla", dest="listor", action="store_const", const=list(CHARTS),
                       help="synka alla listor (standard)")
    parser.add_argument("--dry-run", action=on_off,
                        help="visa låtarna och sökträffarna utan att ändra något på YouTube Music")
    parser.add_argument("-i", "--valj", action=on_off,
                        help="välj själv bland sökträffarna för låtar som inte matchar till 100 %%; "
                             "valen sparas och används automatiskt nästa gång")
    parser.add_argument("--valj-om", metavar="TEXT", action="append",
                        help="välj själv för låtar vars \"artist - titel\" innehåller TEXT, "
                             "även om de matchar till 100 %% eller redan har ett sparat val, "
                             "t.ex. för att rätta en felaktig träff; går att ange flera gånger")
    parser.add_argument("--glom-val", action=on_off,
                        help="glöm alla sparade val från -i")
    parser.add_argument("-f", "--force", action=on_off,
                        help="uppdatera spellistan även om den redan har veckans lista")
    parser.add_argument("--singlar-topp", metavar="N", type=top_count,
                        help="ta bara med topp N av Singlars 100 låtar, t.ex. 40 (standard 100)")
    parser.add_argument("--samlad", action=on_off,
                        help=f"skapa även spellistan \"{COMBINED}\" med alla låtar från "
                             "listorna du synkar, utan dubbletter")
    parser.add_argument("--nya", action=on_off,
                        help=f"skapa även spellistan \"{NEW}\" med låtarna som är nya sedan "
                             "förra veckan på listorna du synkar")
    parser.add_argument("--jul", action=on_off,
                        help=f"skapa även spellistan \"{CHRISTMAS}\" med låtarna på listorna "
                             "som du hoppar över julen, till och med 6 januari; gäller "
                             "november till januari")
    parser.add_argument("--direkt", action=on_off,
                        help="med --blockera och --blockera-lat: ta bort låtarna ur "
                             "spellistorna direkt, utan att söka, i stället för vid nästa synk")
    parser.add_argument("-r", "--radioordning", action=on_off,
                        help="lägg låtarna i samma ordning som i radio, med ettan sist")
    schedule = parser.add_argument_group("schemaläggning")
    schedule.add_argument("--schemalagg", action="store_true",
                          help="synka automatiskt när nya listor väntas (kollar kl. "
                               + " och ".join(t.split()[-1] for t in SCHEDULE_TIMES)
                               + " när datorn är igång) med sparade inställningar")
    schedule.add_argument("--ta-bort-schema", action="store_true",
                          help="sluta synka automatiskt")
    schedule.add_argument("--schemalagd", action="store_true",
                          help="det schemat kör: synka bara listor där en ny lista väntas, "
                               "utan att fråga eller öppna något fönster")
    manage = parser.add_argument_group(
        "blockera och glömma", "De här ändrar bara det sparade och avslutar sedan. Nästa synk "
                               "uppdaterar spellistorna, även om veckans lista redan är synkad.")
    manage.add_argument("--blockera", metavar="ARTIST", action="append",
                        help="lägg aldrig till låtar där ARTIST finns någonstans bland "
                             "artisterna, i någon lista; \"humlan djojj\" tar alla låtar med "
                             "Humlan Djojj, och * står för vad som helst; går att ange "
                             "flera gånger")
    manage.add_argument("--blockera-lat", metavar="TEXT", action="append",
                        help="lägg aldrig till låtar vars \"artist - titel\" innehåller TEXT "
                             "(bland veckans listor); sparas som ett val att hoppa över")
    manage.add_argument("--till", metavar="DATUM", type=skip_date,
                        help="med --blockera-lat: hoppa bara över låtarna till och med "
                             "DATUM, skrivet som 2027-01-06 eller som antal veckor, t.ex. 4v")
    manage.add_argument("--avblockera", metavar="ARTIST", action="append",
                        help="ta bort en blockering, skriven som när den lades till")
    manage.add_argument("--visa-blockerade", action="store_true",
                        help="visa blockerade artister")
    manage.add_argument("--visa-val", action="store_true",
                        help="visa dina sparade val från -i och Välj själv")
    manage.add_argument("--glom-val-for", metavar="TEXT", action="append",
                        help="glöm dina sparade val (även överhoppningar) för låtar vars "
                             "\"artist - titel\" innehåller TEXT, t.ex. --glom-val-for "
                             "\"billie jean\"")
    account = parser.add_argument_group("konto och flytt mellan datorer")
    account.add_argument("--logga-ut", action="store_true",
                         help="logga ut från YouTube Music; nästa synk ber dig logga in igen")
    account.add_argument("--exportera", metavar="FIL",
                         help="spara dina val, blockerade artister och inställningar i FIL, "
                              "för att flytta dem till en annan dator")
    account.add_argument("--importera", metavar="FIL",
                         help="lägg till val, blockerade artister och inställningar från FIL "
                              "från --exportera; val för samma låt ersätts")
    packages = parser.add_argument_group(
        "appens paket", "Python-paketen som appen installerar själv (ytmusicapi, playwright "
                        "med flera). Paket från systemet, som dnf, uppdateras med systemet.")
    packages.add_argument("--kolla-paket", action="store_true",
                          help="visa om det finns nya versioner av appens paket")
    packages.add_argument("--uppdatera-paket", action="store_true",
                          help="uppdatera appens paket och webbläsaren för inloggningen")
    settings = parser.add_argument_group("inställningar")
    settings.add_argument("--spara", action="store_true",
                          help="spara flaggorna i det här kommandot som standard och kör sedan; "
                               "stäng av en sparad flagga med t.ex. --spara --no-radioordning")
    settings.add_argument("--visa-installningar", action="store_true",
                          help="visa sparade inställningar")
    settings.add_argument("--rensa-installningar", action="store_true",
                          help="ta bort alla sparade inställningar")

    given = vars(parser.parse_args())
    flags = {k: v for k, v in given.items() if k in DEFAULTS}
    if "listor" in flags:
        flags["listor"] = [k for k in CHARTS if k in flags["listor"]]
    meta = {k: given.get(k, False) for k in ("spara", "visa_installningar", "rensa_installningar",
                                             "schemalagg", "ta_bort_schema", "schemalagd")}

    if given.get("till") and not given.get("blockera_lat"):
        parser.error("--till gäller bara tillsammans med --blockera-lat")
    if given.get("kolla_paket") or given.get("uppdatera_paket"):
        if given.get("uppdatera_paket"):
            upgrade_packages()
        else:
            packages = outdated_packages(force=True)
            if packages is None:
                sys.exit("Kunde inte nå PyPI för att se om det finns nya versioner.")
            print("Nya versioner finns:\n" + package_lines(packages)
                  + "\nUppdatera med ./topplistor_sv.sh --uppdatera-paket."
                  if packages else "Appens paket är redan de senaste.")
        sys.exit()
    if given.get("logga_ut") or given.get("exportera") or given.get("importera"):
        if given.get("logga_ut"):
            logout()
            print("Utloggad från YouTube Music. Nästa synk ber dig logga in igen.")
        if given.get("exportera"):
            try:
                count, blocked = export_data(given["exportera"])
            except OSError as e:
                sys.exit(f"Kunde inte spara {given['exportera']}: {e.strerror}")
            print(f"Sparade {count} val, {blocked} blockerade artister och inställningarna "
                  f"i {given['exportera']}.")
        if given.get("importera"):
            try:
                count, blocked = import_data(given["importera"])
            except OSError as e:
                sys.exit(f"Kunde inte läsa {given['importera']}: {e.strerror}")
            except ValueError as e:
                sys.exit(str(e))
            print(f"Importerade {count} val, {blocked} nya blockerade artister och "
                  "inställningarna. Spellistorna ändras vid nästa synk.")
        sys.exit()

    if any(given.get(k) for k in ("blockera", "blockera_lat", "avblockera", "visa_blockerade",
                                  "glom_val_for", "visa_val")):
        for artist in given.get("blockera") or []:
            print(f"Blockerar {artist}." if block_artist(artist)
                  else f"{artist} är redan blockerad.")
        until = given.get("till")
        for text in given.get("blockera_lat") or []:
            songs = block_songs(text, until)
            print(f"Blockerar {', '.join(' - '.join(s) for s in songs)}"
                  + (f" till och med {short_date(until)}." if until else ".") if songs
                  else f"Hittade ingen låt på veckans listor som innehåller \"{text}\".")
        for artist in given.get("avblockera") or []:
            print(f"{artist} är inte längre blockerad." if unblock_artist(artist)
                  else f"{artist} var inte blockerad.")
        for text in given.get("glom_val_for") or []:
            forgotten = forget_choices(text)
            print(f"Glömde valet för {', '.join(forgotten)}." if forgotten
                  else f"Hittade inget sparat val som innehåller \"{text}\".")
        if given.get("visa_val"):
            choices, names = load_choices(), choice_names()
            print(f"Sparade val ({len(choices)}):" if choices else "Inga sparade val.")
            for key, value in sorted(choices.items()):
                song = " - ".join(names[key]) if key in names else key
                print(f"  {song}\n      {choice_text(value)}")
        direkt = given.get("direkt", load_settings().get("direkt", False))
        if direkt and (given.get("blockera") or given.get("blockera_lat")):
            yt = optional_login()
            if yt is None:
                print("Inte inloggad, spellistorna ändras vid nästa synk.")
            else:
                messages, needs_sync = update_playlists(yt)
                for message in messages or ([] if needs_sync
                                            else ["Spellistorna var redan uppdaterade."]):
                    print(message[0].upper() + message[1:] + ".")
                if needs_sync:
                    print(needs_sync_text(needs_sync) + " Kör ./topplistor_sv.sh för att synka.")
        if given.get("visa_blockerade") or given.get("blockera") or given.get("avblockera"):
            print("Blockerade artister: " + (", ".join(load_blocked()) or "(inga)"))
        sys.exit()

    if meta["schemalagg"] or meta["ta_bort_schema"]:
        if meta["ta_bort_schema"]:
            disable_schedule()
            print("Den automatiska synken är avstängd.")
        else:
            try:
                enable_schedule()
            except SyncError as e:
                sys.exit(str(e))
            print(f"Synkar automatiskt. Nästa koll: {format_time(schedule_next())}.")
        sys.exit()

    saved = load_settings()
    if meta["rensa_installningar"]:
        SETTINGS_FILE.unlink(missing_ok=True)
        saved = {}
        print("Sparade inställningar är borttagna.")
    if meta["spara"]:
        # Värden som är samma som standard behöver inte sparas.
        saved = {k: v for k, v in {**saved, **flags}.items() if v != DEFAULTS[k]}
        save_settings(saved)
        print(f"Sparade inställningar: {describe_settings(saved)}")
        if saved.get("glom_val"):
            print("Obs: med --glom-val sparad glöms dina val från -i vid varje körning.")
    if meta["visa_installningar"]:
        print(f"Sparade inställningar: {describe_settings(saved)}")
    if meta["visa_installningar"] or (meta["rensa_installningar"] and not flags):
        sys.exit()
    if saved and not meta["spara"]:
        print(f"Använder sparade inställningar: {describe_settings(saved)}")

    args = argparse.Namespace(**{**DEFAULTS, **saved, **flags}, schemalagd=meta["schemalagd"],
                              valj_om=given.get("valj_om"))
    if args.schemalagd:
        # Ingen att fråga, och ingen anledning att tvinga eller bara titta.
        args.valj = args.dry_run = args.force = args.glom_val = False
        args.valj_om = None
    return args


WEEKDAYS = ["mån", "tis", "ons", "tor", "fre", "lör", "sön"]


def format_time(when):
    """T.ex. "lör 28 nov 14:05", eller "okänd"."""
    if when is None:
        return "okänd"
    return (f"{WEEKDAYS[when.weekday()]} {when.day} {MONTHS[when.month - 1][:3]} "
            f"{when:%H:%M}")


def chart_songs(entry, choices, blocked):
    """Låtarna i en synkad listas spellista, utan att söka: ([(låt, videoId,
    artist, titel, placering), ...] med ettan först, antal låtar som saknar
    video). Bygger på listan, dina val, blockeringarna och det sökningen
    hittade vid senaste synken."""
    videos, limit = entry.get("videos") or {}, entry.get("limit")
    songs, pending = [], 0
    for position, (artist, title) in enumerate((tuple(t) for t in entry.get("tracks", [])), 1):
        if limit and len(songs) + pending >= limit:
            break  # topp N är full; nästa låtar är reserver
        if blocked_by(artist, title, blocked):
            continue
        key = choice_key(artist, title)
        choice = choices.get(key)
        if choice:
            if not choice.get("skip"):
                songs.append((key, choice["videoId"], artist, title, position))
        elif key in videos:
            songs.append((key, videos[key], artist, title, position))
        else:
            pending += 1  # har aldrig sökts, läggs till vid nästa synk
    return songs, pending


def new_keys(entry, choices, blocked):
    """Låtarna som är nya på listan sedan förra veckan, räknat på de
    placeringar som visas (med topp N). Tom om förra veckan inte är känd.
    Låtar som kommer tillbaka efter att ha varit borta är inte nya."""
    tracks, previous = visible_part([tuple(t) for t in entry.get("tracks", [])],
                                    entry.get("previous"), entry.get("limit"), choices, blocked)
    changes = compute_changes(previous, tracks, entry.get("returning"))
    if not changes:
        return set()
    return {choice_key(a, t) for (a, t), was in zip(tracks, changes["was"]) if was is None}


def christmas_skip(choice):
    """Hoppas låten över julen, alltså till och med 6 januari?"""
    until = (choice or {}).get("until") if (choice or {}).get("skip") else None
    return bool(until) and until[5:] == "01-06"


def christmas_songs(entry, choices, blocked):
    """Låtarna på en lista som du hoppar över julen och som har en video:
    [(låt, videoId, artist, titel, placering), ...]. Hela listan räknas, även
    under strecket med topp N. Videorna söks fram av find_christmas_videos,
    eftersom synken inte söker låtar som hoppas över."""
    videos = entry.get("christmas_videos") or {}
    songs = []
    for position, (artist, title) in enumerate((tuple(t) for t in entry.get("tracks", [])), 1):
        key = choice_key(artist, title)
        choice = choices.get(key)
        video = (choice or {}).get("videoId") or (videos.get(key) or {}).get("videoId")
        if christmas_skip(choice) and video and not blocked_by(artist, title, blocked):
            songs.append((key, video, artist, title, position))
    return songs


def find_christmas_videos(clients, listor):
    """Söker video för jullåtarna på listor som inte har någon än och sparar
    den i listans "christmas_videos": {låt: {"videoId", "score", "match"}}.
    En låt som inte hittas sparas med videoId None, så att den inte söks
    igen. Returnerar antalet sökningar."""
    choices, blocked, searched = load_choices(), load_blocked(), 0
    for chart in charts_for(listor):
        entry = load_history().get(chart["name"]) or {}
        known = entry.get("christmas_videos") or {}
        wanted = [(a, t) for a, t in (tuple(x) for x in entry.get("tracks", []))
                  if christmas_skip(choices.get(choice_key(a, t)))
                  and not choices[choice_key(a, t)].get("videoId")
                  and not blocked_by(a, t, blocked) and choice_key(a, t) not in known]
        if not wanted:
            continue
        found = {}
        for artist, title in wanted:
            scored = search_songs(clients, artist, title)
            searched += 1
            result, score = scored[0] if scored else (None, 0)
            found[choice_key(artist, title)] = {
                "videoId": result["videoId"] if result else None, "score": score,
                "match": describe(result) if result else None}
        history = load_history()
        saved = history.get(chart["name"])
        if saved and saved.get("date") == entry.get("date"):
            saved["christmas_videos"] = {**(saved.get("christmas_videos") or {}), **found}
            save_history(history)
    return searched


def combined_songs(listor, only_new=False, christmas=False):
    """Låtarna i den samlade spellistan, i spellistans ordning, och namnen på
    listorna de kommer från. Varje låt är {"key", "video", "artist", "title",
    "sources": [(lista, placering), ...]}. Allas ettor kommer först, sedan
    allas tvåor, och en låt som finns på flera listor kommer med en gång.
    Med only_new bara låtar som är nya på sin lista sedan förra veckan, och
    med christmas bara låtarna du hoppar över julen."""
    history, choices, blocked = load_history(), load_choices(), load_blocked()
    per_chart = []
    for chart in charts_for(listor):
        entry = history.get(chart["name"]) or {}
        if entry.get("synced"):
            songs = (christmas_songs(entry, choices, blocked) if christmas
                     else chart_songs(entry, choices, blocked)[0])
            if only_new:
                fresh = new_keys(entry, choices, blocked)
                songs = [song for song in songs if song[0] in fresh]
            per_chart.append((chart["name"], songs))
    songs, by_key, by_video = [], {}, {}
    for rank in range(max((len(s) for _, s in per_chart), default=0)):
        for name, chart_list in per_chart:
            if rank >= len(chart_list):
                continue
            key, video, artist, title, position = chart_list[rank]
            song = by_key.get(key) or by_video.get(video)
            if song is None:
                song = {"key": key, "video": video, "artist": artist, "title": title,
                        "sources": []}
                songs.append(song)
                by_key[key], by_video[video] = song, song
            song["sources"].append((name, position))
    return songs, [name for name, _ in per_chart]


def update_combined(yt, listor):
    """Uppdaterar den samlade spellistan med låtarna från listor, utan
    dubbletter och utan att söka. Varvar listorna efter placering: allas
    ettor först, sedan allas tvåor, så att varje listas topp kommer tidigt.
    Returnerar ett meddelande, eller None om inget ändrades."""
    songs, names = combined_songs(listor)
    return write_collection(yt, COMBINED, [song["video"] for song in songs],
                            f"Alla låtar från {', '.join(names)}, utan dubbletter "
                            "(Topplistor SV)")


def update_new(yt, listor):
    """Uppdaterar spellistan "veckans nya" med låtarna som är nya sedan förra
    veckan på listor, i samma ordning och utan dubbletter som den samlade."""
    songs, names = combined_songs(listor, only_new=True)
    return write_collection(yt, NEW, [song["video"] for song in songs],
                            f"Nya låtar sedan förra veckan från {', '.join(names)} "
                            "(Topplistor SV)")


def update_christmas(yt, listor):
    """Uppdaterar spellistan med jullåtarna, låtarna på listor som du hoppar
    över julen, i samma ordning och utan dubbletter som den samlade. Söker
    först de jullåtar som inte har någon video. Finns inga jullåtar, t.ex.
    efter trettonhelgen, lämnas spellistan som den är till nästa jul."""
    find_christmas_videos([search_client(), yt], listor)
    songs, names = combined_songs(listor, christmas=True)
    if not songs:
        return None
    return write_collection(yt, CHRISTMAS, [song["video"] for song in songs],
                            f"Jullåtarna från {', '.join(names)} (Topplistor SV)")


def update_collections(yt, settings, listor=None):
    """Uppdaterar den samlade spellistan, veckans nya och jullåtarna, om de
    är påslagna. Returnerar meddelandena."""
    listor = listor or settings.get("listor", DEFAULTS["listor"])
    get = settings.get if isinstance(settings, dict) else lambda k: getattr(settings, k, False)
    updates = [(get("samlad"), update_combined), (get("nya"), update_new),
               (get("jul") and christmas_season(), update_christmas)]
    return [m for on, update in updates if on for m in [update(yt, listor)] if m]


def write_collection(yt, name, wanted, description):
    """Skriver om en samlad spellista om innehållet har ändrats. Returnerar
    ett meddelande, eller None om inget ändrades."""
    playlist_id, playlist = find_playlist(yt, name)
    if playlist_id is None:
        if not wanted:
            return None
        playlist_id = yt.create_playlist(name, description, privacy_status="PRIVATE")
        playlist = {"tracks": [], "description": None}
    current = [t.get("videoId") for t in playlist["tracks"]]
    if current == wanted and playlist.get("description") == description:
        save_collection_id(name, playlist_id)
        return None
    if playlist["tracks"]:
        yt.remove_playlist_items(playlist_id, playlist["tracks"])
    if wanted:
        yt.add_playlist_items(playlist_id, wanted, duplicates=True)
    yt.edit_playlist(playlist_id, description=description)
    save_collection_id(name, playlist_id)
    return f"{name}: {len(wanted)} {'låt' if len(wanted) == 1 else 'låtar'}"


def save_collection_id(name, playlist_id):
    history = load_history()
    if (history.get(name) or {}).get("playlist_id") != playlist_id:
        history[name] = {"playlist_id": playlist_id}
        save_history(history)


def update_playlist(chart, yt):
    """Ändrar en redan synkad spellista direkt efter dina blockeringar och val,
    utan att söka. Bygger om den från listan, dina val och det sökningen hittade
    vid förra synken. Returnerar ett meddelande, eller None om inget ändrades.

    Låtar som behöver sökas, t.ex. efter att du slutat blockera en artist eller
    glömt ett val, kan inte läggas till här. Då markeras listan som osynkad,
    så att nästa synk söker dem."""
    history = load_history()
    entry = history.get(chart["name"]) or {}
    if not entry.get("synced") or entry.get("synced") != entry.get("date") \
            or "videos" not in entry:
        raise NeedsSync(chart["playlist"])
    tracks = [tuple(t) for t in entry["tracks"]]
    choices, blocked = load_choices(), load_blocked()
    songs, pending = chart_songs(entry, choices, blocked)
    wanted = [song[1] for song in songs]
    if entry.get("reverse"):
        wanted.reverse()

    playlist_id, playlist = find_playlist(yt, chart["playlist"])
    if playlist_id is None:
        return None
    current = [t.get("videoId") for t in playlist["tracks"]]
    if current != wanted:
        if playlist["tracks"]:
            yt.remove_playlist_items(playlist_id, playlist["tracks"])
        if wanted:
            yt.add_playlist_items(playlist_id, wanted, duplicates=True)
    if not pending:
        mark_synced(chart["name"], entry["date"], fingerprint(tracks, choices, blocked))
    removed = len([v for v in current if v not in wanted])
    added = len([v for v in wanted if v not in current])
    parts = ([f"tog bort {removed}"] if removed else []) + ([f"lade till {added}"] if added else [])
    if current != wanted and not parts:
        parts.append("ändrade ordningen")
    if pending:
        parts.append("1 låt läggs till vid nästa synk" if pending == 1 else
                     f"{pending} låtar läggs till vid nästa synk")
    return f"{chart['playlist']}: {', '.join(parts)}" if parts else None


def update_playlists(yt):
    """update_playlist för alla synkade listor. Returnerar (meddelanden,
    spellistor som måste synkas först)."""
    messages, needs_sync = [], []
    for chart in CHARTS.values():
        if (load_history().get(chart["name"]) or {}).get("synced"):
            try:
                message = update_playlist(chart, yt)
            except NeedsSync:
                needs_sync.append(chart["playlist"])
                continue
            if message:
                messages.append(message)
    messages += update_collections(yt, load_settings())
    return messages, needs_sync


def needs_sync_text(playlists):
    """Förklaring till varför spellistor inte kunde ändras direkt."""
    return (f"{', '.join(playlists)} måste synkas en gång till innan "
            f"{'den' if len(playlists) == 1 else 'de'} kan ändras direkt. Det behövs "
            "bara första gången, och då kommer ändringen med.")


def chart_limit(chart, settings):
    """Hur många av listans låtar som tas med, eller None för alla. settings
    är flaggorna eller de sparade inställningarna."""
    if "limit" not in chart:
        return None
    value = settings.get(chart["limit"]) if isinstance(settings, dict) \
        else getattr(settings, chart["limit"], None)
    value = max(1, min(int(value or chart["size"]), chart["size"]))
    return None if value >= chart["size"] else value


def playlist_url(playlist_id):
    return f"https://music.youtube.com/playlist?list={playlist_id}"


def video_url(video_id):
    """Låten på YouTube Music, i exakt den här versionen."""
    return f"https://music.youtube.com/watch?v={video_id}"


def thumbnail_url(video_id):
    """YouTubes bild för videon, 320×180. För låtar ur YouTube Musics katalog
    är skivomslaget mitt i bilden."""
    return f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg"


def search_url(artist, title):
    """En sökning på YouTube Music, för låtar som inte har någon träff än."""
    from urllib.parse import quote_plus
    return f"https://music.youtube.com/search?q={quote_plus(f'{artist} {title}')}"


def saved_playlist_id(chart):
    """Spellistans id från senaste synken, eller None."""
    return (load_history().get(chart["name"]) or {}).get("playlist_id")


def find_playlist_id(chart, yt):
    """Letar upp spellistans id på YouTube Music och sparar det, för listor
    som synkades innan id:t sparades. Returnerar None om spellistan saknas."""
    for p in yt.get_library_playlists(limit=None):
        if p["title"] == chart["playlist"]:
            history = load_history()
            if chart["name"] in history:
                history[chart["name"]]["playlist_id"] = p["playlistId"]
                save_history(history)
            return p["playlistId"]
    return None


def video_for(chart, artist, title):
    """Videon för en låt i spellistan: ditt val eller det sökningen hittade
    vid senaste synken. None om den inte är känd."""
    choice = load_choices().get(choice_key(artist, title)) or {}
    if choice.get("videoId"):
        return choice["videoId"]
    entry = load_history().get(chart["name"]) or {}
    return (entry.get("videos") or {}).get(choice_key(artist, title))


def charts_for(listor):
    return [chart for key, chart in CHARTS.items() if key in listor]


def network_up():
    """Går någon av tjänsterna att nå? Öppnar bara en anslutning, utan att
    anropa något, så det kostar inga anrop mot tjänsterna."""
    for host in NETWORK_HOSTS:
        try:
            socket.create_connection((host, 443), timeout=5).close()
            return True
        except OSError:
            continue
    return False


def wait_for_network(ui, timeout=NETWORK_WAIT, interval=10):
    """Väntar tills nätverket är uppe, högst timeout sekunder. Returnerar
    False om det aldrig kom upp."""
    deadline = time.monotonic() + timeout
    if network_up():
        return True
    ui.message("Väntar på nätverket...")
    while time.monotonic() < deadline:
        time.sleep(interval)
        if network_up():
            return True
    return False


def run(args, ui):
    """Synkar listorna enligt flaggorna. Visar förloppet med ui (se
    ConsoleReporter) och kastar SyncError om synken inte kan genomföras."""
    if args.glom_val:
        CHOICES_FILE.unlink(missing_ok=True)
        ui.message("Sparade val är borttagna.")

    charts = charts_for(args.listor)
    collect = (getattr(args, "samlad", False) or getattr(args, "nya", False)
               or (getattr(args, "jul", False) and christmas_season())) and not args.dry_run
    if args.schemalagd:
        # Låtar som kommer tillbaka och var okända vid synken, se refresh_returning.
        with suppress(Exception):
            refresh_returning()
        # Hämta inget förrän en ny lista väntas.
        history = load_history()
        charts = [c for c in charts if is_due(c, history)]
        stale = collect and collections_stale()
        if not charts and not stale:
            ui.message("Ingen ny lista väntas än, inget att göra.")
            return
        if not charts:
            ui.message("Fick veta vilka låtar som kommer tillbaka till listorna, "
                       "uppdaterar de samlade spellistorna.")
        if not wait_for_network(ui):
            ui.message("Inget nätverk, försöker igen vid nästa körning.")
            return

    choices = load_choices()

    @functools.cache
    def get_yt():
        # Sökning kräver ingen inloggning, så en provkörning klarar sig utan.
        if args.dry_run:
            return YTMusic()
        return connect_ytmusic(ui, interactive=not args.schemalagd)

    try:
        for chart in charts:
            try:
                sync_chart(get_yt, chart, args, choices, ui)
            except NetworkError as e:
                ui.message(f"{e} Försök igen senare.")
        if collect:
            # De samlade spellistorna gäller alla listor du synkar, även när bara
            # en av dem synkas nu (samlad_listor sätts av appens "Synka listan").
            for message in update_collections(
                    get_yt(), args, getattr(args, "samlad_listor", None) or args.listor):
                ui.message(f"Uppdaterade {message}.")
            collections_updated()
    except (NetworkError, requests.RequestException, YTMusicServerError) as e:
        raise SyncError("Kunde inte nå YouTube Music. Försök igen senare.") from e


class ScheduledReporter(ConsoleReporter):
    """Skriver till terminalen (journalen) och kommer ihåg det som ska
    visas som skrivbordsnotis efter en schemalagd synk."""

    def __init__(self):
        super().__init__()
        self.updated = []
        self.warnings = []
        self.uncertain = 0
        self.new = set()  # en låt som är ny på flera listor räknas en gång

    def chart_fetched(self, name, date, tracks, changes):
        super().chart_fetched(name, date, tracks, changes)
        if changes:
            self.new |= {choice_key(a, t) for (a, t), was in zip(tracks, changes["was"])
                         if was is None}

    def summary(self, counts, valj):
        super().summary(counts, valj)
        self.uncertain += counts["uncertain"] + counts["missing"]

    def playlist_updated(self, name, count):
        self.updated.append(f"{name}: {count} låtar")

    def warn(self, text):
        super().warn(text)
        self.warnings.append(text)


def notify(title, body):
    """Visar en skrivbordsnotis, om notify-send finns."""
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "--app-name=Topplistor SV", f"--icon={APP_ID}",
                        title, body], check=False)


# Kontrollen av nya versioner av appens egna Python-paket, de i .venv. Paket
# som systemet har installerat (dnf) räknas inte, de uppdateras med systemet.
# Svaret sparas i miljön, så att PyPI frågas högst en gång per dygn.
VENV_DIR = Path(__file__).with_name(".venv")
PACKAGE_CHECK_FILE = VENV_DIR / "paketkontroll.json"
PACKAGE_CHECK_AGE = timedelta(days=1)


def _package_check():
    try:
        data = json.loads(PACKAGE_CHECK_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_package_check(data):
    with suppress(OSError):
        PACKAGE_CHECK_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                                      encoding="utf-8")


def _installed_version(name):
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def browser_ready():
    """Sant om webbläsaren som den installerade playwright vill ha finns."""
    try:
        out = subprocess.run([str(VENV_DIR / "bin" / "playwright"), "install", "--dry-run",
                              "chromium"], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    places = re.findall(r"Install location:\s+(.+)", out)
    return bool(places) and all((Path(p.strip()) / "INSTALLATION_COMPLETE").exists()
                                for p in places)


def install_browser(progress):
    """Hämtar webbläsaren som playwright vill ha. progress(procent) anropas
    under nedladdningen. Ger None när det gick, annars felet som text."""
    try:
        proc = subprocess.Popen([str(VENV_DIR / "bin" / "playwright"), "install", "chromium"],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                bufsize=1)
    except OSError as e:
        return str(e)
    lines = []
    for line in proc.stdout:
        lines.append(line.strip())
        m = re.search(r"(\d+)% of", line)
        if m:
            progress(int(m.group(1)))
    if proc.wait():
        return next((line for line in reversed(lines) if line), "okänt fel")
    return None

def outdated_packages(force=False):
    """Appens egna paket som har en nyare version på PyPI, som en lista med
    {"name", "version", "latest"}. Kollar högst en gång per dygn, utom med
    force; annars används förra svaret. Går PyPI inte att nå blir det ett
    nytt försök nästa gång, men med force blir svaret None. pip själv räknas
    inte, men uppdateras samtidigt."""
    data = _package_check()
    try:
        fresh = datetime.now() - datetime.fromisoformat(data["checked"]) < PACKAGE_CHECK_AGE
    except (KeyError, TypeError, ValueError):
        fresh = False
    if force or not fresh:
        try:
            result = subprocess.run(
                [sys.executable, "-m", "pip", "list", "--local", "--outdated",
                 "--format=json", "--disable-pip-version-check"],
                capture_output=True, text=True, timeout=120, check=False)
            found = json.loads(result.stdout) if result.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired, ValueError):
            found = None
        if isinstance(found, list):
            data["outdated"] = [{"name": p["name"], "version": p["version"],
                                 "latest": p["latest_version"]}
                                for p in found if p.get("name", "").lower() != "pip"]
            data["checked"] = datetime.now().isoformat(timespec="seconds")
            _save_package_check(data)
        elif force:
            return None
    # Ett paket som har uppdaterats sedan kontrollen räknas inte längre.
    return [p for p in data.get("outdated", []) if _installed_version(p["name"]) == p["version"]]


def package_names(packages):
    names = [p["name"] for p in packages]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " och " + names[-1]


def package_lines(packages):
    return "\n".join(f"{p['name']} {p['version']} → {p['latest']}" for p in packages)


def notify_package_updates():
    """Efter en schemalagd synk: säg till en gång per ny version."""
    packages = outdated_packages()
    data = _package_check()
    notified = data.get("notified", {})
    unseen = [p for p in packages if notified.get(p["name"]) != p["latest"]]
    if not unseen:
        return
    print("Nya versioner av appens paket:\n" + package_lines(packages))
    notify("Nya versioner av appens paket",
           f"{package_names(packages)} kan uppdateras. Öppna Topplistor SV och välj "
           "Uppdatera, eller kör ./topplistor_sv.sh --uppdatera-paket.")
    data["notified"] = {**notified, **{p["name"]: p["latest"] for p in unseen}}
    _save_package_check(data)


def upgrade_packages():
    """Uppdaterar appens egna paket i terminalen, och hämtar sedan den
    webbläsare som en ny playwright vill ha."""
    packages = outdated_packages(force=True)
    if packages is None:
        sys.exit("Kunde inte nå PyPI för att se om det finns nya versioner.")
    if not packages:
        print("Appens paket är redan de senaste.")
        return
    print("Uppdaterar:\n" + package_lines(packages))
    pip = [sys.executable, "-m", "pip", "--disable-pip-version-check", "install", "--upgrade"]
    steps = [pip + ["pip"] + [p["name"] for p in packages],
             [str(VENV_DIR / "bin" / "playwright"), "install", "chromium"]]
    for cmd in steps:
        if subprocess.run(cmd, check=False).returncode:
            sys.exit("Uppdateringen misslyckades. Det som stod ovan visar vad som hände.")
    with suppress(OSError):
        PACKAGE_CHECK_FILE.unlink()
    print("Klart. Starta om appen om den är öppen.")


def run_scheduled(args):
    try:
        _run_scheduled(args)
    finally:
        # Får aldrig hindra synken, och körs även när den misslyckas.
        with suppress(Exception):
            notify_package_updates()


def _run_scheduled(args):
    ui = ScheduledReporter()
    try:
        run(args, ui)
    except SyncError as e:
        print(e)
        notify("Topplistorna kunde inte synkas", str(e))
        sys.exit(1)
    finally:
        if ui.warnings:
            notify("Varning från Topplistor SV", "\n".join(ui.warnings))
    if ui.updated:
        body = "\n".join(ui.updated)
        if ui.new:
            count = len(ui.new)
            body = (f"{count} {'ny låt' if count == 1 else 'nya låtar'} den här veckan.\n"
                    + body)
        if ui.uncertain:
            body += (f"\n{ui.uncertain} låtar matchade osäkert. Öppna Topplistor SV och "
                     "synka med Välj själv för att välja dem.")
        notify("Spellistorna är uppdaterade", body)


def systemd_dir():
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config / "systemd" / "user"


def systemctl(*args):
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True,
                          check=False)


def enable_schedule():
    """Skapar och startar en systemd-timer för användaren som kör
    topplistor_sv.sh --schemalagd. Kastar SyncError om det inte går."""
    script = Path(__file__).resolve().with_name("topplistor_sv.sh")
    folder = systemd_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{SCHEDULE_UNIT}.service").write_text(f"""\
[Unit]
Description=Synka topplistorna till YouTube Music

[Service]
Type=oneshot
ExecStart="{script}" --schemalagd
# En synk tar några minuter, plus väntan på nätverket. Hänger den sig avbryts
# den, och nästa körning försöker igen.
TimeoutStartSec=30min
""", encoding="utf-8")
    calendars = "".join(f"OnCalendar={t}\n" for t in SCHEDULE_TIMES)
    (folder / f"{SCHEDULE_UNIT}.timer").write_text(f"""\
[Unit]
Description=Synka topplistorna när nya listor väntas

[Timer]
{calendars}# Kör i efterhand om datorn var avstängd eller sov.
Persistent=true
RandomizedDelaySec=10min

[Install]
WantedBy=timers.target
""", encoding="utf-8")
    systemctl("daemon-reload")
    result = systemctl("enable", "--now", f"{SCHEDULE_UNIT}.timer")
    if result.returncode:
        raise SyncError(f"Kunde inte starta schemaläggningen: {result.stderr.strip()}")


def disable_schedule():
    systemctl("disable", "--now", f"{SCHEDULE_UNIT}.timer")
    # Tidsstämpeln för Persistent= ligger kvar annars, och då kan en timer som
    # slås på igen köra direkt för en "missad" körning (se systemd.timer(5)).
    systemctl("clean", "--what=state", f"{SCHEDULE_UNIT}.timer")
    for suffix in ("timer", "service"):
        (systemd_dir() / f"{SCHEDULE_UNIT}.{suffix}").unlink(missing_ok=True)
    systemctl("daemon-reload")


def schedule_next():
    """Nästa schemalagda körning som datetime, eller None om ingen
    schemaläggning är aktiv."""
    if systemctl("is-enabled", f"{SCHEDULE_UNIT}.timer").stdout.strip() != "enabled":
        return None
    value = systemctl("show", f"{SCHEDULE_UNIT}.timer", "--timestamp=unix",
                      "--property=NextElapseUSecRealtime", "--value").stdout.strip()
    try:
        return datetime.fromtimestamp(int(value.lstrip("@")))
    except ValueError:
        return None


def main():
    args = parse_args()
    if args.schemalagd:
        run_scheduled(args)
        return
    if (args.valj or args.valj_om) and not sys.stdin.isatty():
        sys.exit("--valj och --valj-om kräver en terminal att svara i.")
    try:
        run(args, ConsoleReporter())
    except SyncError as e:
        sys.exit(str(e))
    except KeyboardInterrupt:
        sys.exit("\nAvbrutet.")


if __name__ == "__main__":
    main()
