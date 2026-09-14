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
    webdriver-manager   ← downloads chromedriver automatically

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
import time
import tomllib
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime
from email.mime.text import MIMEText

from selenium import webdriver
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    NoSuchElementException,
    StaleElementReferenceException,
    TimeoutException,
)
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from webdriver_manager.chrome import ChromeDriverManager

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

def build_driver(headless: bool) -> webdriver.Chrome:
    """
    Create and return a Chrome WebDriver.
    webdriver-manager downloads the matching chromedriver automatically.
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

    service = Service(ChromeDriverManager().install())
    driver  = webdriver.Chrome(service=service, options=opts)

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


def fill_autocomplete(driver: webdriver.Chrome, input_id: str, value: str) -> None:
    """
    Type `value` into a MUI Autocomplete field, then click the first matching
    option from the dropdown.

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

    # Click the first option
    first_option = driver.find_element(By.CSS_SELECTOR, '[role="listbox"] [role="option"]')
    first_option.click()

    # Short pause for the field to register its value
    time.sleep(0.4)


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

def submit_form(driver: webdriver.Chrome, origin: str, destination: str) -> None:
    """
    Fill the form (departure station, arrival station, today's date) and click
    "Rechercher". Waits until the results calendar appears.
    """
    driver.get(URL)

    # Dismiss the cookie/info banner if present
    try:
        banner_btn = WebDriverWait(driver, 6).until(
            EC.element_to_be_clickable(
                (By.XPATH, '//*[contains(text(),"Continuer sans accepter")]')
            )
        )
        banner_btn.click()
        time.sleep(0.5)
    except TimeoutException:
        pass  # No banner

    # Discover the two autocomplete input IDs
    dep_id, arr_id = get_input_ids(driver)

    print(f"  ✏️  Gare de départ   : {origin}")
    fill_autocomplete(driver, dep_id, origin)

    print(f"  ✏️  Gare d'arrivée   : {destination}")
    fill_autocomplete(driver, arr_id, destination)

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


def read_calendar(driver: webdriver.Chrome, debug: bool = False) -> list[DayResult]:
    """
    Read all visible gridcells in the calendar and return a DayResult per day.
    Only days that are selectable (i.e. not "Not available") are included.

    With debug=True, prints every cell's raw aria-label alongside what we
    parsed from it, so you can spot a format mismatch immediately instead of
    a day silently disappearing.
    """
    cells = driver.find_elements(By.CSS_SELECTOR, '[role="gridcell"]')
    results: list[DayResult] = []
    unparsed = 0

    for cell in cells:
        try:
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
            print(f"    [debug] {day.isoformat()}  avail={avail!r}  aria={aria!r}")
        results.append(DayResult(date=day, availability=avail))

    if debug and unparsed:
        print(f"    [debug] {unparsed} gridcell(s) had no parseable date — see warnings above.")

    # Sort by date
    results.sort(key=lambda r: r.date)
    return results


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


def click_day_and_get_trains(driver: webdriver.Chrome, day: date) -> list[TrainResult]:
    """
    Click the calendar cell for `day` and scrape the resulting train list.
    Returns an empty list if the day has no trains or click fails.

    Strategy:
      1. Click the cell.
      2. Wait for the <time> element to reflect the clicked day — this confirms
         the detail panel has refreshed and avoids reading stale data.
      3. Check immediately for the "no seats" alert (cheap, ~0s on empty days).
      4. Only then wait for trainNumber elements (only on days with trains).
    """
    # Build the French date fragment used inside aria-labels, e.g. "14 septembre 2026"
    _month_fr = {v: k for k, v in _FR_MONTHS.items()}
    target_fragment = f"{day.day} {_month_fr[day.month]} {day.year}"

    cells = driver.find_elements(By.CSS_SELECTOR, '[role="gridcell"]')
    cell  = None
    for c in cells:
        label = c.get_attribute("aria-label") or ""
        if target_fragment in label and "Not available" not in label:
            cell = c
            break

    if cell is None:
        return []

    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", cell)
        driver.execute_script("arguments[0].click();", cell)
    except (ElementClickInterceptedException, StaleElementReferenceException):
        return []

    # Wait until the detail panel's <time> element shows the day we just clicked.
    # This guarantees the panel has refreshed before we inspect it.
    # French long date format: "dimanche 13 septembre 2026"  (weekday + our fragment)
    try:
        WebDriverWait(driver, 5).until(
            EC.text_to_be_present_in_element(
                (By.CSS_SELECTOR, "time"),
                target_fragment,
            )
        )
    except TimeoutException:
        # Diagnose: log what the time element actually contains
        try:
            actual = driver.find_element(By.CSS_SELECTOR, "time").text
        except NoSuchElementException:
            actual = "<not found>"
        # Fallback: if the panel exists at all, continue rather than skip
        if actual == "<not found>":
            return []
        # Panel is showing a different day — the click may not have registered

    # Wait for whichever appears first: the "no seats" alert, or the first
    # train card. This replaces a racy "check-once-then-wait-15s" pattern
    # that, if the alert rendered a moment late, wasted a full 15 seconds
    # per empty day waiting for train cards that were never coming.
    def _alert_or_trains(drv):
        alerts = drv.find_elements(By.CSS_SELECTOR, '[role="alert"] p')
        if alerts and "Aucune place MAX" in (alerts[0].text or ""):
            return "empty"
        if drv.find_elements(By.CSS_SELECTOR, '[class*="trainNumber"]'):
            return "trains"
        return False

    try:
        outcome = WebDriverWait(driver, 8).until(_alert_or_trains)
    except TimeoutException:
        return []

    if outcome == "empty":
        return []

    time.sleep(0.2)  # let all cards finish rendering

    # Each train card: parent <div class="…-row"> of a trainNumber span
    train_spans = driver.find_elements(By.CSS_SELECTOR, '[class*="trainNumber"]')
    trains: list[TrainResult] = []
    for span in train_spans:
        try:
            card = span.find_element(By.XPATH, "..")
            t    = _parse_train_row(card.text)
            if t:
                trains.append(t)
        except (StaleElementReferenceException, NoSuchElementException):
            continue

    return trains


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


def send_notification_email(
    email_cfg: dict, matches: list[tuple[dict, DayResult, TrainResult]]
) -> None:
    """
    Send one summary email listing every match found this run.
    SMTP username/password are read from environment variables
    (SNCF_SMTP_USER / SNCF_SMTP_PASS), never from the config file.
    """
    if not matches:
        return

    smtp_user = os.environ.get("SNCF_SMTP_USER")
    smtp_pass = os.environ.get("SNCF_SMTP_PASS")
    if not smtp_user or not smtp_pass:
        print("⚠️  SNCF_SMTP_USER / SNCF_SMTP_PASS not set — skipping email notification.")
        return

    # Masked sanity check — never prints the real secret, just confirms the
    # environment variables were actually picked up and roughly what shape
    # they have (helps catch stray spaces, wrong var exported in another
    # shell session, etc.) without leaking credentials to stdout/logs.
    masked_user = smtp_user[:2] + "***" + smtp_user[smtp_user.find("@"):] if "@" in smtp_user else "***"
    print(f"    [debug] SMTP login as {masked_user}, app-password length={len(smtp_pass)} chars")
    if " " in smtp_pass:
        print("    [debug] ⚠️  SNCF_SMTP_PASS contains a space — Gmail app passwords are shown "
              "as 'abcd efgh ijkl mnop' but should be used WITHOUT the spaces.")

    lines = [f"{len(matches)} matching train(s) found:\n"]
    for rule, day, train in matches:
        lines.append(
            f"  [{rule.get('name', 'unnamed rule')}] "
            f"{day.date.isoformat()} ({day.date.strftime('%A')})  "
            f"{train.number} {train.type}  "
            f"{train.dep_time} {train.origin} → {train.arr_time} {train.dest}  "
            f"({train.seats})"
        )
    body = "\n".join(lines)

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = f"SNCF Max Planner: {len(matches)} train(s) matched your conditions"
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
        print(f"📧  Notification email sent to {email_cfg['to']}.")
    except Exception as exc:
        print(f"⚠️  Failed to send notification email: {exc}")


# ── Main ───────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Scrape les disponibilités MAX JEUNE TGV INOUI via Selenium"
    )
    parser.add_argument(
        "--origin",
        default="METZ",
        help="Gare de départ (ex: 'METZ', 'LYON PART DIEU')",
    )
    parser.add_argument(
        "--destination",
        default="PARIS EST",
        help="Gare d'arrivée (ex: 'PARIS EST', 'MARSEILLE SAINT CHARLES')",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Lancer Chrome en mode headless (sans fenêtre visible)",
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
    args = parser.parse_args()

    print(f"\n🚆  MAX PLANNER Scraper")
    print(f"    {args.origin}  →  {args.destination}  ·  départ aujourd'hui\n")

    notify_cfg = None
    if args.notify_config:
        notify_cfg = load_notify_config(args.notify_config)
        n_rules = len(notify_cfg.get("rules", []))
        print(f"🔔  {n_rules} règle(s) de notification chargée(s) depuis {args.notify_config}\n")

    driver = build_driver(headless=args.headless)
    try:
        # ── 1. Fill the form and wait for the calendar ─────────────────────
        print("🔄  Chargement de la page et saisie du formulaire …")
        submit_form(driver, args.origin, args.destination)
        print("✅  Calendrier chargé.\n")

        # ── 2. Read the 30-day calendar overview ───────────────────────────
        print("📅  Lecture du calendrier …")
        days = read_calendar(driver, debug=args.debug)
        available = [d for d in days if d.availability != "–"]
        print(f"    {len(days)} jours trouvés, {len(available)} disponibles.\n")

        # ── 3. Click each available day to get train details ───────────────
        for i, day in enumerate(available, 1):
            print(f"  [{i}/{len(available)}]  {day.date.isoformat()}  ({day.availability})", end=" … ")
            day.trains = click_day_and_get_trains(driver, day.date)
            print(f"{len(day.trains)} train(s)")

        # ── 4. Check notification rules and email if anything matches ──────
        if notify_cfg:
            matches = find_matches(available, notify_cfg.get("rules", []))
            print(f"\n🔍  {len(matches)} train(s) matched your notification rules.")
            send_notification_email(notify_cfg["email"], matches)

    finally:
        driver.quit()


if __name__ == "__main__":
    main()