"""
MaxPlanner SNCF – Scraper
=========================
Scrapes seat availability from the MAX JEUNE TGV INOUI Max Planner:
  https://www.maxjeune-tgvinoui.sncf/sncf-connect/max-planner

How it works
------------
The page is a React SPA — the URL never changes regardless of what you search.
There are no public API endpoints to call: all data is rendered into the DOM
after the form is submitted.

This scraper drives a real Chrome browser via Selenium, fills the two station
fields and the date (always today), submits the form, then:

  1. Reads the 30-day calendar to get the daily availability label for every day.
  2. Clicks each available day to load the train list and reads each train card.

Output is printed to stdout in a human-readable table.

Optionally, it can send you an email when a train matches conditions you
define in a JSON rules file (day of week, time window, origin/destination,
minimum seats). See --notify-config below.

Dependencies (managed by uv)
-----------------------------
    selenium

Usage
-----
    uv run python max_planner_scraper.py --origin "METZ" --destination "PARIS EST"
    uv run python max_planner_scraper.py --origin "LYON" --destination "MARSEILLE" --headless

    # With email notifications:
    uv run python max_planner_scraper.py --origin "METZ" --destination "PARIS EST" \\
        --notify-config notify_rules.toml

Email credentials
------------------
Never put your SMTP password in the JSON config or on the command line.
Set it as an environment variable instead:

    export SNCF_SMTP_USER="you@gmail.com"
    export SNCF_SMTP_PASS="app-specific-password"

The TOML config only holds non-secret settings (host, port, from/to addresses)
plus your matching rules.
"""

from __future__ import annotations

import argparse
import os
import re
import smtplib
import sys
import time
import tomllib
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta
from email.header import Header
from email.mime.text import MIMEText

from selenium import webdriver
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    NoSuchElementException,
    StaleElementReferenceException,
    TimeoutException,
)
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

# ── Constants ──────────────────────────────────────────────────────────────────

URL = "https://www.maxjeune-tgvinoui.sncf/sncf-connect/max-planner"

# Availability labels as they appear in gridcell aria-labels / inner text
AVAILABILITY_LABELS = {
    "Plus de 50% des trains":                    "🟢 >50%",
    "Entre 10% et 50% des trains":               "🟡 10-50%",
    "Moins de 10% des trains":                   "🔴 <10%",
    "Toutes les places MAX ont été réservées":   "⚫ Complet",
    "Not available":                              "–",
}

# How long to wait (seconds) for elements to appear after interactions
DEFAULT_WAIT = 15

_FR_DAYS = ["lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim."]

# Weekday name -> Python weekday() index (Monday=0 ... Sunday=6)
_WEEKDAY_NAMES = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
    "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
}


# ── Data classes ───────────────────────────────────────────────────────────────

@dataclass
class TrainResult:
    number:    str
    type:      str
    dep_time:  str
    origin:    str
    arr_time:  str
    dest:      str
    seats:     str   # e.g. "40 places restantes" or "Aucune place"


@dataclass
class DayResult:
    date:         date
    availability: str          # one of the AVAILABILITY_LABELS values
    trains:       list[TrainResult] = field(default_factory=list)


# ── Browser setup ──────────────────────────────────────────────────────────────

# Where the window goes when not shown: off-screen but NOT minimized. A minimized
# (or hidden) page is paused by Chrome and the train panel stops refreshing
# (0/30 days readable), while an off-screen window stays "visible" to the page.
# Headless would be simpler but is always blocked by the site (DataDome).
_OFFSCREEN_RECT = {"x": -10000, "y": 0, "width": 1600, "height": 1000}


def ensure_page_visible(driver: webdriver.Chrome) -> None:
    """Restore the window (off-screen) if it was minimized, e.g. from the taskbar."""
    try:
        if driver.execute_script("return document.visibilityState") == "hidden":
            driver.set_window_rect(**_OFFSCREEN_RECT)
            time.sleep(0.5)
    except Exception:
        pass


def build_driver(headless: bool, show: bool = False) -> webdriver.Chrome:
    """
    Create and return a Chrome WebDriver.
    Selenium Manager (bundled with selenium) finds/downloads the matching
    chromedriver. Unlike webdriver-manager, its cache lock is released by the
    OS when a process dies, so an interrupted run cannot block later runs.
    """
    opts = Options()
    if headless:
        opts.add_argument("--headless=new")
    # A wide, tall window ensures the full form and calendar fit in the viewport,
    # preventing MUI elements from being clipped or off-screen during interaction.
    opts.add_argument("--window-size=1600,1000")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)
    opts.add_argument("--lang=fr-FR")

    driver = webdriver.Chrome(options=opts)

    if not show:
        driver.set_window_rect(**_OFFSCREEN_RECT)

    # Mask navigator.webdriver to reduce bot detection
    driver.execute_cdp_cmd(
        "Page.addScriptToEvaluateOnNewDocument",
        {"source": "Object.defineProperty(navigator,'webdriver',{get:()=>false})"},
    )
    return driver


# ── Page helpers ───────────────────────────────────────────────────────────────

def wait_for(driver: webdriver.Chrome, by: str, selector: str, timeout: int = DEFAULT_WAIT):
    """Wait until an element is present and visible, then return it."""
    return WebDriverWait(driver, timeout).until(
        EC.visibility_of_element_located((by, selector))
    )


def _norm(text: str) -> str:
    """Case- and spacing-insensitive form of a station or train type name."""
    return " ".join(text.split()).casefold()


def fill_autocomplete(
    driver: webdriver.Chrome, input_id: str, value: str, exact: bool = False
) -> None:
    """
    Type `value` into a MUI Autocomplete field, then click the first matching
    option from the dropdown.

    With exact=True, click the option whose text is `value` (ignoring case and
    spacing) instead, and raise RuntimeError if the site offers none: the first
    suggestion is not always the station that was meant.

    The input IDs are dynamic (_r_5_ for departure, _r_a_ for arrival) — they
    are found via the aria-label on the surrounding combobox instead.
    """
    inp = wait_for(driver, By.ID, input_id)
    inp.clear()
    inp.send_keys(value)

    # Wait for the listbox to appear
    WebDriverWait(driver, DEFAULT_WAIT).until(
        EC.presence_of_element_located((By.CSS_SELECTOR, '[role="listbox"] [role="option"]'))
    )

    if exact:
        _pick_exact_option(driver, inp, value)
        return

    # Click the first option
    first_option = driver.find_element(By.CSS_SELECTOR, '[role="listbox"] [role="option"]')
    first_option.click()

    # Short pause for the field to register its value
    time.sleep(0.4)


def _pick_exact_option(driver: webdriver.Chrome, inp, value: str) -> None:
    """Click the suggestion named exactly `value`; raise RuntimeError if there is none."""
    target = _norm(value)

    def _options(drv) -> list:
        return drv.find_elements(By.CSS_SELECTOR, '[role="listbox"] [role="option"]')

    def _exact_option(drv):
        # The list is refreshed while the site searches, so poll until the
        # exact name shows up instead of reading the first list displayed.
        try:
            for option in _options(drv):
                if _norm(option.text) == target:
                    return option
        except StaleElementReferenceException:
            pass
        return False

    try:
        option = WebDriverWait(driver, 8, poll_frequency=0.3).until(_exact_option)
    except TimeoutException:
        try:
            offered = [o.text for o in _options(driver)]
        except StaleElementReferenceException:
            offered = []
        raise RuntimeError(
            f"Gare « {value} » absente des suggestions du site : {offered}"
        ) from None
    option.click()
    time.sleep(0.4)

    shown = inp.get_attribute("value") or ""
    if _norm(shown) != target:
        raise RuntimeError(f"Le champ affiche « {shown} » au lieu de « {value} »")


def fill_date_today(driver: webdriver.Chrome) -> None:
    """
    Fill the MUI date picker with today's date.

    The date field uses three contenteditable <span> spinbuttons for day/month/year.
    Selenium can't .send_keys() into contenteditable spans directly; we use
    JavaScript clicks + Keys to drive the spinbuttons instead.
    """
    today = date.today()

    for aria_label, value in [
        ("Jour",  str(today.day)),
        ("Mois",  str(today.month)),
        ("Année", str(today.year)),
    ]:
        span = wait_for(driver, By.CSS_SELECTOR, f'span[aria-label="{aria_label}"]')
        driver.execute_script("arguments[0].click();", span)
        time.sleep(0.15)
        span.send_keys(value)
        time.sleep(0.15)


def get_input_ids(driver: webdriver.Chrome) -> tuple[str, str]:
    """
    Return the DOM ids of the departure and arrival combobox inputs.
    The MUI ids are stable within a page load (_r_5_ and _r_a_) but we
    discover them dynamically to be safe.
    """
    inputs = driver.find_elements(
        By.CSS_SELECTOR,
        'input[role="combobox"]',
    )
    if len(inputs) < 2:
        raise RuntimeError("Could not find the two station autocomplete inputs.")
    return inputs[0].get_attribute("id"), inputs[1].get_attribute("id")


# ── Form submission ────────────────────────────────────────────────────────────

def submit_form(
    driver: webdriver.Chrome, origin: str, destination: str, exact_station: bool = False
) -> None:
    """
    Fill the form (departure station, arrival station, today's date) and click
    "Rechercher". Waits until the results calendar appears.

    exact_station: pick the station suggestions by exact name (see
    fill_autocomplete) instead of taking the first one.
    """
    driver.get(URL)

    # The SPA (behind a DataDome check) can take ~10s before the form exists.
    # Wait for the form FIRST: the cookie banner is rendered by the app too, so
    # looking for it before the app has loaded just times out and leaves the
    # banner covering the form afterwards.
    try:
        WebDriverWait(driver, 40).until(
            lambda d: len(d.find_elements(By.CSS_SELECTOR, 'input[role="combobox"]')) >= 2
        )
    except TimeoutException:
        if "captcha-delivery" in driver.page_source:
            raise RuntimeError(
                "Blocked by the site's bot protection (DataDome). Headless mode is "
                "always blocked; run without --headless, and avoid running too often."
            )
        raise

    # Dismiss the cookie/info banner if present
    try:
        banner_btn = WebDriverWait(driver, 8).until(
            EC.element_to_be_clickable(
                (By.XPATH, '//*[contains(text(),"Continuer sans accepter")]')
            )
        )
        driver.execute_script("arguments[0].click();", banner_btn)
        WebDriverWait(driver, 5).until(
            EC.invisibility_of_element_located(
                (By.XPATH, '//*[contains(text(),"Continuer sans accepter")]')
            )
        )
    except TimeoutException:
        pass  # No banner

    # Discover the two autocomplete input IDs
    dep_id, arr_id = get_input_ids(driver)

    print(f"  ✏️  Gare de départ   : {origin}")
    fill_autocomplete(driver, dep_id, origin, exact=exact_station)

    print(f"  ✏️  Gare d'arrivée   : {destination}")
    fill_autocomplete(driver, arr_id, destination, exact=exact_station)

    print(f"  ✏️  Départ le        : {date.today().strftime('%d/%m/%Y')}  (today)")
    fill_date_today(driver)

    # Click "Rechercher"
    search_btn = wait_for(driver, By.XPATH, '//button[contains(text(),"Rechercher")]')
    driver.execute_script("arguments[0].click();", search_btn)

    # Wait until the calendar grid appears
    WebDriverWait(driver, DEFAULT_WAIT).until(
        EC.presence_of_element_located((By.CSS_SELECTOR, '[role="gridcell"]'))
    )
    time.sleep(0.8)  # let all cells fully render


# ── Calendar scraping ──────────────────────────────────────────────────────────

# Maps French month names to month numbers
_FR_MONTHS = {
    "janvier": 1, "février": 2, "mars": 3, "avril": 4,
    "mai": 5, "juin": 6, "juillet": 7, "août": 8,
    "septembre": 9, "octobre": 10, "novembre": 11, "décembre": 12,
}


# Built once: a regex alternation of the real French month names, so the date
# pattern can be found *anywhere* inside the aria-label instead of requiring
# it to be the last thing in the string. Anchoring to "$" broke as soon as the
# real widget appended anything after the year (e.g. the availability phrase).
_MONTH_ALTERNATION = "|".join(re.escape(m) for m in _FR_MONTHS)
_DATE_IN_LABEL_RE = re.compile(
    rf"(\d{{1,2}})\s+({_MONTH_ALTERNATION})\s+(\d{{4}})", re.IGNORECASE
)


def _parse_cell_date(aria_label: str) -> date | None:
    """
    Find a "<day> <month_fr> <year>" date pattern anywhere inside a gridcell's
    aria-label, e.g.:
      "Choisissez le lundi 14 septembre 2026"
      "Not available mercredi 2 septembre 2026"
      "dimanche 20 septembre 2026, Moins de 10% des trains"   <- trailing text OK
    Returns None if no such pattern is present.
    """
    m = _DATE_IN_LABEL_RE.search(aria_label)
    if not m:
        return None
    day_n  = int(m.group(1))
    month  = _FR_MONTHS.get(m.group(2).lower())
    year_n = int(m.group(3))
    if not month:
        return None
    return date(year_n, month, day_n)


def _cell_availability(aria_label: str, cell_text: str) -> str:
    """
    Derive the display availability string. Checked against BOTH the
    aria-label and the on-screen cell text, because the SNCF widget encodes
    the category as a colour and only exposes the wording to screen readers
    (via aria-label) — the visible cell_text is often just the day number.
    """
    if "Not available" in aria_label:
        return "–"
    haystack = f"{aria_label} {cell_text}"
    for label, short in AVAILABILITY_LABELS.items():
        if label in haystack:
            return short
    return "❓"


# While a day's availability is still being fetched, its cell shows this text
# instead of the availability wording.
_LOADING_TEXT = "Chargement en cours"


def _is_outside_month(cell) -> bool:
    """Greyed-out days of the previous/next month shown to fill the grid."""
    return "outside-month" in (cell.get_attribute("class") or "")


def wait_calendar_loaded(driver: webdriver.Chrome, timeout: int = 20) -> bool:
    """
    Wait until no calendar cell says "Chargement en cours" any more.
    The grid appears immediately but each day's availability arrives a few
    seconds later; reading too early yields unknown (❓) availabilities.
    """
    def _done(drv):
        cells = drv.find_elements(By.CSS_SELECTOR, '[role="gridcell"]')
        if not cells:
            return False
        try:
            return all(_LOADING_TEXT not in c.text for c in cells)
        except StaleElementReferenceException:
            return False

    try:
        WebDriverWait(driver, timeout, poll_frequency=0.3).until(_done)
        return True
    except TimeoutException:
        return False


def _visible_month(driver: webdriver.Chrome) -> tuple[int, int] | None:
    """(year, month) currently displayed, deduced from the in-month cells."""
    try:
        for cell in driver.find_elements(By.CSS_SELECTOR, '[role="gridcell"]'):
            if _is_outside_month(cell):
                continue
            d = _parse_cell_date(cell.get_attribute("aria-label") or "")
            if d:
                return d.year, d.month
    except StaleElementReferenceException:
        pass
    return None


def go_to_month(driver: webdriver.Chrome, year: int, month: int) -> bool:
    """
    Navigate the calendar with the "Mois précédent"/"Mois suivant" arrows
    until it shows (year, month). Returns False if it cannot get there.

    Clicking a greyed-out day of another month only switches the view — it does
    NOT select that day — so days must always be clicked from their own month.
    """
    for _ in range(4):
        current = _visible_month(driver)
        if current is None:
            return False
        if current == (year, month):
            return True
        label = "Mois suivant" if (year, month) > current else "Mois précédent"
        try:
            btn = driver.find_element(By.CSS_SELECTOR, f'button[aria-label="{label}"]')
        except NoSuchElementException:
            return False
        if not btn.is_enabled():
            return False
        driver.execute_script("arguments[0].click();", btn)
        try:
            WebDriverWait(driver, 8).until(lambda d: _visible_month(d) not in (None, current))
        except TimeoutException:
            return False
        wait_calendar_loaded(driver)
    return False


def read_calendar(driver: webdriver.Chrome, debug: bool = False) -> list[DayResult]:
    """
    Read the availability of every day of the 30-day window and return one
    DayResult per day (non-selectable days get availability "–").

    The window usually spans two calendar months, so after reading the
    current month this moves to the next one, until a month ends with an
    unavailable day. Greyed-out cells of neighbouring months are ignored here:
    they are read from their own month's view.

    With debug=True, prints every cell's raw aria-label alongside what we
    parsed from it, so you can spot a format mismatch immediately instead of
    a day silently disappearing.
    """
    results: dict[date, DayResult] = {}
    unparsed = 0

    for _ in range(3):  # 30 days never span more than 2 months; 3 is a safety margin
        if not wait_calendar_loaded(driver):
            print("    ⚠️  Le calendrier n'a pas fini de charger — disponibilités incomplètes.")

        last_in_month: DayResult | None = None
        for cell in driver.find_elements(By.CSS_SELECTOR, '[role="gridcell"]'):
            try:
                if _is_outside_month(cell):
                    continue
                aria = cell.get_attribute("aria-label") or ""
                text = cell.text
            except StaleElementReferenceException:
                continue

            day = _parse_cell_date(aria)
            if day is None:
                unparsed += 1
                if debug:
                    print(f"    [debug] ⚠️  could not parse a date from aria-label: {aria!r}")
                continue

            avail = _cell_availability(aria, text)
            if debug:
                print(f"    [debug] {day.isoformat()}  avail={avail!r}  aria={aria!r}  text={text!r}")
            results[day] = DayResult(date=day, availability=avail)
            if last_in_month is None or day > last_in_month.date:
                last_in_month = results[day]

        # The window ended inside this month -> nothing more to read.
        if last_in_month is None or last_in_month.availability == "–":
            break
        nxt = last_in_month.date.replace(day=28)
        nxt = date(nxt.year + (nxt.month == 12), nxt.month % 12 + 1, 1)
        if not go_to_month(driver, nxt.year, nxt.month):
            break

    if debug and unparsed:
        print(f"    [debug] {unparsed} gridcell(s) had no parseable date — see warnings above.")

    return sorted(results.values(), key=lambda r: r.date)


# ── Train detail scraping ──────────────────────────────────────────────────────

def _parse_train_row(raw_text: str) -> TrainResult | None:
    """
    Parse a train card's innerText into a TrainResult.

    Expected format (lines after stripping):
        2650
        TGV INOUI
        06:23
        METZ
        07:50
        PARIS EST
        (blank)
        40 places restantes
    """
    lines = [l.strip() for l in raw_text.splitlines() if l.strip()]
    if len(lines) < 7:
        return None
    return TrainResult(
        number   = lines[0],
        type     = lines[1],
        dep_time = lines[2],
        origin   = lines[3],
        arr_time = lines[4],
        dest     = lines[5],
        seats    = lines[6],
    )


def _panel_date(driver: webdriver.Chrome) -> date | None:
    """
    Date shown in the train panel header, e.g. "Mercredi 02 Décembre 2026".
    Note the capitalised month and zero-padded day: it does not match the
    calendar's aria-label format, so it is parsed rather than string-compared.
    """
    try:
        for el in driver.find_elements(By.CSS_SELECTOR, "time"):
            d = _parse_cell_date(el.text or "")
            if d:
                return d
    except StaleElementReferenceException:
        pass
    return None


def _read_cards(driver: webdriver.Chrome) -> list[str]:
    texts = []
    for span in driver.find_elements(By.CSS_SELECTOR, '[class*="trainNumber"]'):
        try:
            texts.append(span.find_element(By.XPATH, "..").text)
        except (StaleElementReferenceException, NoSuchElementException):
            continue
    return texts


def click_day_and_get_trains(driver: webdriver.Chrome, day: date) -> list[TrainResult] | None:
    """
    Click the calendar cell for `day` and scrape the resulting train list.

    Returns [] when the site says no MAX seat is left that day, and None when
    the result could not be verified (cell missing, panel never switched to
    that day, …). None must never be read as "no trains": that is how stale
    data from the previously shown day used to leak into the results.

    Cards that cannot be parsed are left out (see _open_day for the strategy).
    """
    cards = _open_day(driver, day)
    if cards is None:
        return None
    return [t for t in (_parse_train_row(txt) for txt in cards) if t]


def _no_seat_alert(driver: webdriver.Chrome) -> bool:
    return any(
        "Aucune place MAX" in (p.text or "")
        for p in driver.find_elements(By.CSS_SELECTOR, '[role="alert"] p')
    )


def _empty_confirmed(driver: webdriver.Chrome, day: date) -> bool:
    """
    Read the "Aucune place MAX" alert again after a pause: right after a click
    the site can still be showing the previous day's alert for a moment.
    """
    time.sleep(1.5)
    try:
        return (
            _panel_date(driver) == day
            and not driver.find_elements(By.CSS_SELECTOR, '[class*="trainNumber"]')
            and _no_seat_alert(driver)
        )
    except StaleElementReferenceException:
        return False


def _open_day(driver: webdriver.Chrome, day: date, strict: bool = False) -> list[str] | None:
    """
    Click the calendar cell for `day` and return the raw text of its train
    cards: [] when the site says no MAX seat is left, None when the result
    could not be verified.

    strict=True (history mode) adds two checks: the "no seats" alert is read
    a second time before being believed, and a train list that empties
    while it is being read is reported as unverified rather than [].

    Strategy:
      1. Show the day's own month (clicking a greyed-out day of another
         month only switches the view, it does not select the day).
      2. Click the cell and wait until the panel header shows that exact date.
      3. Wait for either the "no seats" alert or the train cards.
      4. Read the cards until two consecutive reads agree (fully rendered).
    """
    ensure_page_visible(driver)
    if not go_to_month(driver, day.year, day.month):
        return None

    _month_fr = {v: k for k, v in _FR_MONTHS.items()}
    target_fragment = f"{day.day} {_month_fr[day.month]} {day.year}"

    cell = None
    for c in driver.find_elements(By.CSS_SELECTOR, '[role="gridcell"]'):
        try:
            label = c.get_attribute("aria-label") or ""
            if (_parse_cell_date(label) == day and "Not available" not in label
                    and not _is_outside_month(c)):
                cell = c
                break
        except StaleElementReferenceException:
            continue
    if cell is None:
        return None

    if _panel_date(driver) != day:
        try:
            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", cell)
            driver.execute_script("arguments[0].click();", cell)
        except (ElementClickInterceptedException, StaleElementReferenceException):
            return None
        try:
            WebDriverWait(driver, 10, poll_frequency=0.2).until(lambda d: _panel_date(d) == day)
        except TimeoutException:
            print(f"(⚠️ panneau resté sur {_panel_date(driver)}, attendu {target_fragment})", end=" ")
            return None

    def _alert_or_trains(drv):
        for p in drv.find_elements(By.CSS_SELECTOR, '[role="alert"] p'):
            if "Aucune place MAX" in (p.text or ""):
                return "empty"
        if drv.find_elements(By.CSS_SELECTOR, '[class*="trainNumber"]'):
            return "trains"
        return False

    try:
        outcome = WebDriverWait(driver, 8, poll_frequency=0.2).until(_alert_or_trains)
    except (TimeoutException, StaleElementReferenceException):
        return None

    if outcome == "empty":
        if not strict or _empty_confirmed(driver, day):
            return []
        # The alert did not hold: go on only if the day's trains are now shown.
        if _panel_date(driver) != day or not driver.find_elements(
            By.CSS_SELECTOR, '[class*="trainNumber"]'
        ):
            return None

    # Re-read until the list stops changing, so a half-rendered list
    # (or the tail of the previous day's list) is never returned.
    previous = None
    for _ in range(10):
        current = _read_cards(driver)
        if current == previous:
            break
        previous = current
        time.sleep(0.3)

    if _panel_date(driver) != day:
        return None
    if strict and not previous:
        return None

    return previous or []


# ── Notification rules ──────────────────────────────────────────────────────────
#
# Rules live in a TOML file you edit by hand — no code changes needed to add,
# remove, or tweak a condition. Example file (see notify_rules.example.toml):
#
#   [email]
#   to = "you@example.com"
#   from = "sncf-bot@example.com"
#   smtp_host = "smtp.gmail.com"
#   smtp_port = 587
#   use_tls = true
#
#   [[rules]]
#   name = "Friday evening Metz -> Paris"
#   weekdays = ["friday"]
#   after = "17:00"
#   origin = "METZ"
#   destination = "PARIS EST"
#   min_seats = 1
#
#   [[rules]]
#   name = "Any weekend morning train"
#   weekdays = ["saturday", "sunday"]
#   after = "06:00"
#   before = "12:00"
#
# Notes on fields (all optional except "weekdays" is recommended):
#   weekdays     list of day names (case-insensitive, full or 3-letter).
#                Omit or use [] to match every day.
#   after/before "HH:MM" strings, compared against the train's departure time.
#                Omit either bound to leave it open-ended.
#   origin       Substring to match against the train's origin station.
#                Omit to match whatever --origin was searched.
#   destination  Same, for destination station.
#   min_seats    Minimum number of free seats required (parsed from the
#                "N places restantes" text). Omit to just require > 0 seats.

def _parse_hhmm(value: str | None) -> dtime | None:
    if not value:
        return None
    h, m = value.split(":")
    return dtime(int(h), int(m))


def _extract_seat_count(seats_text: str) -> int:
    """
    "40 places restantes" -> 40
    "Aucune place"         -> 0
    Anything unparseable    -> 0 (treated as unavailable, safest default)
    """
    m = re.search(r"(\d+)", seats_text)
    return int(m.group(1)) if m else 0


def load_notify_config(path: str) -> dict:
    with open(path, "rb") as f:
        return tomllib.load(f)


def rule_matches(rule: dict, day: DayResult, train: TrainResult) -> bool:
    """Check a single rule dict against one train on one day."""
    # Weekday filter
    weekdays = rule.get("weekdays") or []
    if weekdays:
        allowed = {_WEEKDAY_NAMES[w.lower()] for w in weekdays if w.lower() in _WEEKDAY_NAMES}
        if day.date.weekday() not in allowed:
            return False

    # Time window filter (compares against departure time, e.g. "17:42")
    try:
        dep = datetime.strptime(train.dep_time, "%H:%M").time()
    except ValueError:
        return False  # can't evaluate a time condition without a parseable time

    after  = _parse_hhmm(rule.get("after"))
    before = _parse_hhmm(rule.get("before"))
    if after and dep < after:
        return False
    if before and dep > before:
        return False

    # Station filters (case-insensitive substring match)
    if rule.get("origin") and rule["origin"].lower() not in train.origin.lower():
        return False
    if rule.get("destination") and rule["destination"].lower() not in train.dest.lower():
        return False

    # Seat count filter
    seats = _extract_seat_count(train.seats)
    min_seats = rule.get("min_seats", 1)
    if seats < min_seats:
        return False

    return True


def find_matches(
    days: list[DayResult], rules: list[dict]
) -> list[tuple[dict, DayResult, TrainResult]]:
    """Return every (rule, day, train) combination that satisfies a rule."""
    matches = []
    for day in days:
        for train in day.trains:
            for rule in rules:
                if rule_matches(rule, day, train):
                    matches.append((rule, day, train))
    return matches


def build_report(
    routes: list[tuple[str, str]],
    matches: list[tuple[dict, DayResult, TrainResult]],
    errors: list[str],
    unverified: list[str],
) -> tuple[str, str]:
    """
    Build the (subject, body) of the run report. The subject starts with a
    status marker so the email can be triaged from the inbox:
      ✅ trains matched · ❌ nothing matched · ⚠️ the run failed (result unknown)
    """
    # A train matching several rules must only be listed once.
    trains: dict[tuple, tuple[date, TrainResult]] = {}
    for _, day, train in matches:
        key = (day.date, train.dep_time, train.origin, train.dest, train.number)
        trains.setdefault(key, (day.date, train))
    trains_sorted = sorted(trains.values(), key=lambda dt: (dt[0], dt[1].dep_time))

    today = date.today().strftime("%d/%m")
    n = len(trains_sorted)
    if n:
        subject = f"✅ MAX Planner {today} : {n} train(s) disponible(s)"
    elif errors:
        subject = f"⚠️ MAX Planner {today} : échec de la vérification"
    else:
        subject = f"❌ MAX Planner {today} : aucun train disponible"
    if n and errors:
        subject += f" (+ {len(errors)} erreur(s))"

    # One line per train: "ven. 13/11/2026   17:20   PARIS EST → METZ",
    # with a blank line between days so each day reads as a block.
    lines: list[str] = []
    previous_day = None
    for day, t in trains_sorted:
        if previous_day is not None and day != previous_day:
            lines.append("")
        lines.append(f"{_FR_DAYS[day.weekday()]} {day:%d/%m/%Y}   {t.dep_time}   {t.origin} → {t.dest}")
        previous_day = day
    if not trains_sorted and not errors:
        lines.append("Aucun train disponible.")
    if errors:
        lines += ["", "⚠️ Vérification incomplète :"] + [f"  {e}" for e in errors]
    if unverified:
        lines += ["", "⚠️ Jours non vérifiés : " + ", ".join(unverified)]
    return subject, "\n".join(lines).strip()


def send_report_email(email_cfg: dict, subject: str, body: str) -> bool:
    """
    Send the run report. SMTP username/password are read from environment
    variables (SNCF_SMTP_USER / SNCF_SMTP_PASS), never from the config file.
    Returns True if the email was sent.
    """
    smtp_user = os.environ.get("SNCF_SMTP_USER")
    smtp_pass = os.environ.get("SNCF_SMTP_PASS")
    if not smtp_user or not smtp_pass:
        print("⚠️  SNCF_SMTP_USER / SNCF_SMTP_PASS not set — skipping email notification.")
        return False

    # Masked sanity check — never prints the real secret, just confirms the
    # environment variables were actually picked up and roughly what shape
    # they have (helps catch stray spaces, wrong var exported in another
    # shell session, etc.) without leaking credentials to stdout/logs.
    masked_user = smtp_user[:2] + "***" + smtp_user[smtp_user.find("@"):] if "@" in smtp_user else "***"
    print(f"    [debug] SMTP login as {masked_user}, app-password length={len(smtp_pass)} chars")
    if " " in smtp_pass:
        print("    [debug] ⚠️  SNCF_SMTP_PASS contains a space — Gmail app passwords are shown "
              "as 'abcd efgh ijkl mnop' but should be used WITHOUT the spaces.")

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = email_cfg.get("from", smtp_user)
    msg["To"] = email_cfg["to"]

    host = email_cfg.get("smtp_host", "smtp.gmail.com")
    port = int(email_cfg.get("smtp_port", 587))
    use_tls = email_cfg.get("use_tls", True)

    try:
        with smtplib.SMTP(host, port, timeout=20) as server:
            if use_tls:
                server.starttls()
            server.login(smtp_user, smtp_pass)
            server.sendmail(msg["From"], [email_cfg["to"]], msg.as_string())
        print(f"📧  Email « {subject} » envoyé à {email_cfg['to']}.")
        return True
    except Exception as exc:
        print(f"⚠️  Failed to send notification email: {exc}")
        return False


def load_dotenv(path: str) -> None:
    """
    Minimal .env reader (no extra dependency): lines like KEY=value or
    KEY = "value". Variables already set in the environment take precedence.
    """
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip().removeprefix("export ").strip()
            value = value.strip().strip('"').strip("'")
            os.environ.setdefault(key, value)


# ── History mode (--historique) ────────────────────────────────────────────────
#
# Records the MAX JEUNE seats of fixed departure windows (historique_rules.toml)
# instead of emailing matches. Only the days named in the rules are opened.

STATUT_DISPONIBLE   = "Disponible"
STATUT_AUCUNE_PLACE = "Aucune place"
STATUT_NON_VERIFIE  = "Non vérifié"

_JOURS_FR = {
    "lundi": 0, "mardi": 1, "mercredi": 2, "jeudi": 3,
    "vendredi": 4, "samedi": 5, "dimanche": 6,
}
_JOURS_FR_NOMS = {v: k for k, v in _JOURS_FR.items()}

_TRAJET_TEXTES = ("nom", "depart_saisie", "arrivee_saisie", "depart_resultat", "arrivee_resultat")
_TRAJET_CLES = set(_TRAJET_TEXTES) | {"jours", "de", "a", "types_exclus"}

# Days the site lets you book, today included (today + 0 … today + 29).
_FENETRE_JOURS = 30

_HHMM_RE  = re.compile(r"\d{2}:\d{2}")
_SEATS_RE = re.compile(r"(\d+) places? restantes?", re.IGNORECASE)


class RulesError(ValueError):
    """A mistake in the history rules file."""


@dataclass
class Trajet:
    nom:              str
    depart_saisie:    str
    arrivee_saisie:   str
    depart_resultat:  str
    arrivee_resultat: str
    jours:            set[int]     # Python weekday() numbers
    de:               dtime
    a:                dtime
    types_exclus:     list[str]


@dataclass
class Ligne:
    """
    One row of the history. "Disponible": one train with seats.
    "Aucune place" / "Non vérifié": the whole window of that day, no train.
    """
    date_voyage: date
    trajet:      str
    statut:      str
    numero:      str | None = None
    type:        str | None = None
    depart:      str | None = None
    arrivee:     str | None = None
    places:      int | None = None


def _heure_regle(value, where: str) -> dtime:
    if isinstance(value, str) and _HHMM_RE.fullmatch(value.strip()):
        h, m = map(int, value.strip().split(":"))
        if h <= 23 and m <= 59:
            return dtime(h, m)
    raise RulesError(f"{where} : heure « {value} » invalide, format attendu \"HH:MM\" (ex. \"13:00\")")


def load_historique_rules(path: str) -> list[Trajet]:
    """Read and check the history rules; raise RulesError with a clear message."""
    try:
        with open(path, "rb") as f:
            cfg = tomllib.load(f)
    except FileNotFoundError:
        raise RulesError("fichier introuvable") from None
    except tomllib.TOMLDecodeError as exc:
        raise RulesError(f"syntaxe TOML invalide : {exc}") from None

    inconnues = set(cfg) - {"trajets"}
    if inconnues:
        raise RulesError(f"section(s) inconnue(s) : {', '.join(sorted(inconnues))}")
    blocs = cfg.get("trajets")
    if not isinstance(blocs, list) or not blocs:
        raise RulesError("aucun bloc [[trajets]]")

    trajets: list[Trajet] = []
    for i, t in enumerate(blocs, 1):
        where = f"trajet n°{i}"
        if isinstance(t.get("nom"), str):
            where += f" (« {t['nom']} »)"

        inconnues = set(t) - _TRAJET_CLES
        if inconnues:
            raise RulesError(f"{where} : clé(s) inconnue(s) : {', '.join(sorted(inconnues))}")
        for cle in _TRAJET_TEXTES:
            if not isinstance(t.get(cle), str) or not t[cle].strip():
                raise RulesError(f"{where} : « {cle} » manquant ou vide")

        jours = t.get("jours")
        if not isinstance(jours, list) or not jours:
            raise RulesError(f"{where} : « jours » doit être une liste non vide, ex. [\"vendredi\"]")
        numeros = set()
        for j in jours:
            if not isinstance(j, str) or j.strip().lower() not in _JOURS_FR:
                raise RulesError(
                    f"{where} : jour « {j} » inconnu (attendu : {', '.join(_JOURS_FR)})"
                )
            numeros.add(_JOURS_FR[j.strip().lower()])

        for cle in ("de", "a"):
            if cle not in t:
                raise RulesError(f"{where} : « {cle} » manquant")
        de = _heure_regle(t["de"], f"{where}, « de »")
        a = _heure_regle(t["a"], f"{where}, « a »")
        if de > a:
            raise RulesError(f"{where} : « de » ({t['de']}) est après « a » ({t['a']})")

        types = t.get("types_exclus", [])
        if not isinstance(types, list) or not all(isinstance(x, str) for x in types):
            raise RulesError(f"{where} : « types_exclus » doit être une liste de textes")

        if any(x.nom == t["nom"] for x in trajets):
            raise RulesError(f"{where} : nom déjà utilisé par un autre trajet")

        trajets.append(Trajet(
            nom=t["nom"], depart_saisie=t["depart_saisie"], arrivee_saisie=t["arrivee_saisie"],
            depart_resultat=t["depart_resultat"], arrivee_resultat=t["arrivee_resultat"],
            jours=numeros, de=de, a=a, types_exclus=types,
        ))
    return trajets


def _creneau_commence(trajet: Trajet, now: datetime) -> bool:
    """True if today is a day of the route and its window has already begun."""
    return now.weekday() in trajet.jours and now.time() >= trajet.de


def _dates_attendues(trajet: Trajet, now: datetime) -> list[date]:
    """
    The days of the route inside the booking window. Today is left out once
    its window has begun: a train already gone would wrongly read as "no seat".
    """
    today = now.date()
    days = [today + timedelta(days=i) for i in range(_FENETRE_JOURS)]
    return [
        d for d in days
        if d.weekday() in trajet.jours and not (d == today and _creneau_commence(trajet, now))
    ]


def _parse_train_card_strict(raw_text: str) -> TrainResult | None:
    """
    Like _parse_train_row, but returns None unless the card has exactly the
    expected 7 lines with a numeric train number, HH:MM times and a
    "N places restantes" seat count, so a change on the site is noticed.
    """
    lines = [l.strip() for l in raw_text.splitlines() if l.strip()]
    if len(lines) != 7:
        return None
    number, type_, dep, origin, arr, dest, seats = lines
    if not (number.isdigit() and _HHMM_RE.fullmatch(dep) and _HHMM_RE.fullmatch(arr)
            and _SEATS_RE.fullmatch(seats)):
        return None
    return TrainResult(number=number, type=type_, dep_time=dep, origin=origin,
                       arr_time=arr, dest=dest, seats=seats)


def _lignes_du_creneau(
    trajet: Trajet, jour: date, cards: list[str]
) -> tuple[list[Ligne], list[str]]:
    """
    Turn one day's train cards into history rows for the route's window.
    Returns (rows, notes to print). A card that cannot be read, or a train of
    the window at an unexpected station, makes the window "Non vérifié":
    it is never reported as "Aucune place".
    """
    exclus = {_norm(x) for x in trajet.types_exclus}
    lignes: list[Ligne] = []
    notes: list[str] = []
    douteux = False

    for raw in cards:
        t = _parse_train_card_strict(raw)
        if t is None:
            douteux = True
            notes.append(f"⚠️  train au format inattendu : {raw!r}")
            continue
        h, m = map(int, t.dep_time.split(":"))
        if not trajet.de <= dtime(h, m) <= trajet.a:
            continue
        label = f"{t.dep_time} {t.type} n°{t.number} ({t.origin} → {t.dest})"
        if _norm(t.type) in exclus:
            notes.append(f"exclu : {label}")
            continue
        if (_norm(t.origin) != _norm(trajet.depart_resultat)
                or _norm(t.dest) != _norm(trajet.arrivee_resultat)):
            douteux = True
            notes.append(f"⚠️  gare inattendue : {label}")
            continue
        if any(l.numero == t.number and l.depart == t.dep_time for l in lignes):
            continue
        lignes.append(Ligne(
            date_voyage=jour, trajet=trajet.nom, statut=STATUT_DISPONIBLE,
            numero=t.number, type=t.type, depart=t.dep_time, arrivee=t.arr_time,
            places=int(_SEATS_RE.fullmatch(t.seats).group(1)),
        ))

    if douteux:
        lignes.append(Ligne(date_voyage=jour, trajet=trajet.nom, statut=STATUT_NON_VERIFIE))
    elif not lignes:
        lignes.append(Ligne(date_voyage=jour, trajet=trajet.nom, statut=STATUT_AUCUNE_PLACE))
    return lignes, notes


def releve_trajet(
    trajet: Trajet, headless: bool, debug: bool, show: bool = False
) -> list[Ligne]:
    """Record one route in a fresh browser: one or more rows per expected day."""
    now = datetime.now()
    print(f"\n━━━  {trajet.nom}  ·  {trajet.de:%H:%M}-{trajet.a:%H:%M}  ━━━\n")
    if _creneau_commence(trajet, now):
        print(f"    Aujourd'hui ignoré : le créneau a commencé à {trajet.de:%H:%M}.")
    attendues = _dates_attendues(trajet, now)
    if not attendues:
        return []

    driver = build_driver(headless=headless, show=show)
    try:
        print("🔄  Chargement de la page et saisie du formulaire …")
        submit_form(driver, trajet.depart_saisie, trajet.arrivee_saisie, exact_station=True)
        print("✅  Calendrier chargé.\n")

        print("📅  Lecture du calendrier …")
        calendrier = {d.date: d for d in read_calendar(driver, debug=debug)}
        if not any(d.availability != "–" for d in calendrier.values()):
            raise RuntimeError("Calendrier vide — gare introuvable ou page modifiée ?")

        lignes: list[Ligne] = []
        for jour in attendues:
            prefix = f"  {_JOURS_FR_NOMS[jour.weekday()]} {jour:%d/%m/%Y}"
            cell = calendrier.get(jour)
            if cell is None:
                print(f"{prefix}  ⚠️  absent du calendrier — non vérifié")
                lignes.append(Ligne(date_voyage=jour, trajet=trajet.nom, statut=STATUT_NON_VERIFIE))
                continue
            if cell.availability == "–":
                print(f"{prefix}  –  non réservable sur le site, ignoré")
                continue

            print(f"{prefix}  ({cell.availability})", end=" … ", flush=True)
            cards = _open_day(driver, jour, strict=True)
            if cards is None:  # one retry: transient render/click issues happen
                cards = _open_day(driver, jour, strict=True)
            if cards is None:
                print("⚠️  non vérifié")
                lignes.append(Ligne(date_voyage=jour, trajet=trajet.nom, statut=STATUT_NON_VERIFIE))
                continue

            du_jour, notes = _lignes_du_creneau(trajet, jour, cards)
            statuts = {l.statut for l in du_jour}
            if STATUT_NON_VERIFIE in statuts:
                print("⚠️  non vérifié")
            elif STATUT_AUCUNE_PLACE in statuts:
                print("aucune place dans le créneau")
            else:
                print(f"{len(du_jour)} train(s) dans le créneau")
            for note in notes:
                print(f"      {note}")
            lignes += du_jour
        return lignes
    finally:
        driver.quit()


def print_lignes(lignes: list[Ligne]) -> None:
    """Print the history rows of a run."""
    print("\n" + "═" * 78)
    for l in sorted(lignes, key=lambda l: (l.trajet, l.date_voyage, l.depart or "")):
        head = f"{l.trajet:<18} {_JOURS_FR_NOMS[l.date_voyage.weekday()][:3]}. {l.date_voyage:%d/%m/%Y}"
        if l.statut == STATUT_DISPONIBLE:
            print(f"{head}  {l.depart} → {l.arrivee}  {l.type:<10} n°{l.numero:<6} "
                  f"{l.places} place(s)")
        else:
            print(f"{head}  {l.statut}")
    print("═" * 78)


def _releve_tous_trajets(
    trajets: list[Trajet], args: argparse.Namespace, conn, releve_id: int
) -> tuple[list[Ligne], list[str]]:
    """
    Record every route, storing its rows as soon as it is done (a crash later
    in the run does not lose them). A route that fails twice is stored as
    "Non vérifié" on each of its expected days. Returns (rows, errors).
    """
    import historique

    lignes: list[Ligne] = []
    erreurs: list[str] = []
    for trajet in trajets:
        for attempt in (1, 2):  # one retry, e.g. network not ready right after boot
            try:
                du_trajet = releve_trajet(trajet, args.headless, args.debug, args.show_browser)
                break
            except Exception as exc:
                msg = f"{trajet.nom} : {type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"
                print(f"⚠️  Tentative {attempt}/2 échouée — {msg}")
                if attempt == 2:
                    erreurs.append(msg)
                    du_trajet = [
                        Ligne(date_voyage=d, trajet=trajet.nom, statut=STATUT_NON_VERIFIE)
                        for d in _dates_attendues(trajet, datetime.now())
                    ]
                else:
                    time.sleep(60)
        historique.ajouter_lignes(conn, releve_id, du_trajet)
        lignes += du_trajet
    return lignes, erreurs


def run_historique(args: argparse.Namespace) -> int:
    """The --historique mode. Returns the process exit code."""
    try:
        trajets = load_historique_rules(args.historique)
    except RulesError as exc:
        print(f"❌  {args.historique} : {exc}")
        return 2
    print(f"📋  {len(trajets)} trajet(s) chargé(s) depuis {args.historique}")

    # Imported here so that the email mode does not depend on it.
    import historique
    from contextlib import closing

    try:
        with historique.verrou(), closing(historique.connect()) as conn:
            if args.skip_recent:
                dernier = historique.dernier_releve_reussi(conn)
                if dernier and datetime.now() - dernier < timedelta(hours=1):
                    print(f"⏭️  Dernier relevé réussi à {dernier:%H:%M} (moins d'une heure) : "
                          "relevé ignoré.")
                    return 0
            releve_id = historique.debuter_releve(conn, datetime.now())
            lignes, erreurs = _releve_tous_trajets(trajets, args, conn, releve_id)
            historique.terminer_releve(conn, releve_id, reussi=not erreurs)
            historique.exporter_excel(conn)
    except historique.ReleveEnCours:
        print("⏭️  Un autre relevé est en cours : celui-ci est ignoré.")
        return 0

    print_lignes(lignes)
    for msg in erreurs:
        print(f"❌  {msg}")
    non_verifies = sum(l.statut == STATUT_NON_VERIFIE for l in lignes)
    if non_verifies:
        print(f"⚠️  {non_verifies} créneau(x) non vérifié(s).")
    return 1 if erreurs or non_verifies else 0


# ── Output ─────────────────────────────────────────────────────────────────────

def print_results(days: list[DayResult], failed: list[DayResult]) -> None:
    """Print every train with MAX seats, grouped by day."""
    failed_dates = {d.date for d in failed}
    print("\n" + "═" * 78)
    for day in days:
        header = f"{day.date.strftime('%a %d/%m/%Y')}  {day.availability}"
        if day.date in failed_dates:
            print(f"{header}  ⚠️  impossible de lire les trains de ce jour")
            continue
        if not day.trains:
            print(f"{header}  — aucune place MAX")
            continue
        print(header)
        for t in day.trains:
            print(f"    {t.dep_time} {t.origin:<14} → {t.arr_time} {t.dest:<14} "
                  f"{t.type:<10} n°{t.number:<6} {t.seats}")
    print("═" * 78)
    if failed:
        print(f"⚠️  {len(failed)} jour(s) non vérifié(s) : "
              + ", ".join(d.date.isoformat() for d in failed))


# ── Main ───────────────────────────────────────────────────────────────────────

def main() -> None:
    # Emojis in the output crash on Windows when stdout is redirected (cp1252).
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except AttributeError:
            pass

    parser = argparse.ArgumentParser(
        description="Scrape les disponibilités MAX JEUNE TGV INOUI via Selenium"
    )
    parser.add_argument(
        "--origin",
        default=None,
        help="Gare de départ (ex: 'METZ'). Par défaut : les [[routes]] du fichier "
             "--notify-config, sinon METZ.",
    )
    parser.add_argument(
        "--destination",
        default=None,
        help="Gare d'arrivée (ex: 'PARIS EST'). Par défaut : les [[routes]] du "
             "fichier --notify-config, sinon PARIS EST.",
    )
    parser.add_argument(
        "--show-browser",
        action="store_true",
        help="Garder la fenêtre Chrome visible à l'écran (par défaut elle est "
             "placée hors de l'écran pour ne pas gêner ni être minimisée).",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Lancer Chrome en mode headless (sans fenêtre visible). Attention : "
             "le site (DataDome) bloque systématiquement ce mode.",
    )
    parser.add_argument(
        "--notify-config",
        default=None,
        help="Chemin vers un fichier TOML de règles de notification par email "
             "(voir la doc en tête du fichier pour le format).",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Affiche l'aria-label brut de chaque case du calendrier et ce qui "
             "en a été extrait — utile pour diagnostiquer un jour manquant.",
    )
    parser.add_argument(
        "--historique",
        default=None,
        metavar="REGLES_TOML",
        help="Mode historique : relève les places des créneaux du fichier "
             "(ex. historique_rules.toml) au lieu d'envoyer un email.",
    )
    parser.add_argument(
        "--skip-recent",
        action="store_true",
        help="Avec --historique : ne rien faire si le dernier relevé réussi a "
             "moins d'une heure (utilisé par la tâche planifiée).",
    )
    args = parser.parse_args()
    if args.historique and (args.origin or args.destination or args.notify_config):
        parser.error("--historique ne se combine pas avec --origin, --destination "
                     "ni --notify-config.")
    if args.skip_recent and not args.historique:
        parser.error("--skip-recent ne s'utilise qu'avec --historique.")

    print(f"\n🚆  MAX PLANNER Scraper  ·  {datetime.now():%d/%m/%Y %H:%M}")

    if args.historique:
        sys.exit(run_historique(args))

    notify_cfg = None
    if args.notify_config:
        load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
        notify_cfg = load_notify_config(args.notify_config)
        n_rules = len(notify_cfg.get("rules", []))
        print(f"🔔  {n_rules} règle(s) de notification chargée(s) depuis {args.notify_config}")

    # Routes: --origin/--destination win; otherwise [[routes]] from the config;
    # otherwise the historical default METZ -> PARIS EST.
    if args.origin or args.destination:
        routes = [(args.origin or "METZ", args.destination or "PARIS EST")]
    elif notify_cfg and notify_cfg.get("routes"):
        routes = [(r["origin"], r["destination"]) for r in notify_cfg["routes"]]
    else:
        routes = [("METZ", "PARIS EST")]

    all_days: list[DayResult] = []
    errors: list[str] = []
    unverified: list[str] = []

    for origin, destination in routes:
        for attempt in (1, 2):  # one retry, e.g. network not ready right after boot
            try:
                available, failed = scrape_route(origin, destination, args.headless, args.debug, args.show_browser)
                all_days += available
                unverified += [f"{d.date:%d/%m} ({origin} → {destination})" for d in failed]
                break
            except Exception as exc:
                msg = f"{origin} → {destination} : {type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"
                print(f"⚠️  Tentative {attempt}/2 échouée — {msg}")
                if attempt == 2:
                    errors.append(msg)
                else:
                    time.sleep(60)

    exit_code = 1 if errors else 0
    if notify_cfg:
        matches = find_matches(all_days, notify_cfg.get("rules", []))
        print(f"\n🔍  {len(matches)} train(s) matched your notification rules.")
        subject, body = build_report(routes, matches, errors, unverified)
        if not send_report_email(notify_cfg["email"], subject, body):
            exit_code = 1
    sys.exit(exit_code)


def scrape_route(
    origin: str, destination: str, headless: bool, debug: bool, show: bool = False
) -> tuple[list[DayResult], list[DayResult]]:
    """Scrape one direction in a fresh browser. Returns (days, unverified days)."""
    print(f"\n━━━  {origin}  →  {destination}  ·  départ aujourd'hui  ━━━\n")
    driver = build_driver(headless=headless, show=show)
    try:
        # ── 1. Fill the form and wait for the calendar ─────────────────────
        print("🔄  Chargement de la page et saisie du formulaire …")
        submit_form(driver, origin, destination)
        print("✅  Calendrier chargé.\n")

        # ── 2. Read the 30-day calendar overview ───────────────────────────
        print("📅  Lecture du calendrier …")
        days = read_calendar(driver, debug=debug)
        available = [d for d in days if d.availability != "–"]
        print(f"    {len(available)} jours dans la fenêtre de réservation.\n")
        if not available:
            raise RuntimeError("Calendrier vide — gare introuvable ou page modifiée ?")

        # ── 3. Click each available day to get train details ───────────────
        failed: list[DayResult] = []
        for i, day in enumerate(available, 1):
            print(f"  [{i}/{len(available)}]  {day.date.isoformat()}  ({day.availability})", end=" … ", flush=True)
            trains = click_day_and_get_trains(driver, day.date)
            if trains is None:  # one retry: transient render/click issues happen
                trains = click_day_and_get_trains(driver, day.date)
            if trains is None:
                failed.append(day)
                print("⚠️  non vérifié")
            else:
                day.trains = trains
                print(f"{len(trains)} train(s)")

        print_results(available, failed)
        return available, failed
    finally:
        driver.quit()


if __name__ == "__main__":
    main()