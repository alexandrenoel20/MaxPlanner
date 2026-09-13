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

Dependencies (managed by uv)
-----------------------------
    selenium
    webdriver-manager   ← downloads chromedriver automatically

Usage
-----
    uv run python max_planner_scraper.py --origin "METZ" --destination "PARIS EST"
    uv run python max_planner_scraper.py --origin "LYON" --destination "MARSEILLE" --headless
"""

from __future__ import annotations

import argparse
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime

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


def _parse_cell_date(aria_label: str) -> date | None:
    """
    Parse a date from a gridcell aria-label like:
      "Choisissez le lundi 14 septembre 2026"
      "Not available mercredi 2 septembre 2026"
    Returns None if the label cannot be parsed.
    """
    # Match: <any text> <weekday> <day> <month_fr> <year>
    m = re.search(r"(\d{1,2})\s+(\w+)\s+(\d{4})$", aria_label)
    if not m:
        return None
    day_n  = int(m.group(1))
    month  = _FR_MONTHS.get(m.group(2).lower())
    year_n = int(m.group(3))
    if not month:
        return None
    return date(year_n, month, day_n)


def _cell_availability(aria_label: str, cell_text: str) -> str:
    """Derive the display availability string from the cell's aria-label and text."""
    if "Not available" in aria_label:
        return "–"
    for label, short in AVAILABILITY_LABELS.items():
        if label in cell_text:
            return short
    return "❓"


def read_calendar(driver: webdriver.Chrome) -> list[DayResult]:
    """
    Read all visible gridcells in the calendar and return a DayResult per day.
    Only days that are selectable (i.e. not "Not available") are included.
    """
    cells = driver.find_elements(By.CSS_SELECTOR, '[role="gridcell"]')
    results: list[DayResult] = []

    for cell in cells:
        try:
            aria = cell.get_attribute("aria-label") or ""
            text = cell.text
        except StaleElementReferenceException:
            continue

        day = _parse_cell_date(aria)
        if day is None:
            continue

        avail = _cell_availability(aria, text)
        results.append(DayResult(date=day, availability=avail))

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
        WebDriverWait(driver, DEFAULT_WAIT).until(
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

    # Fast-path: no trains → the alert is already showing "Aucune place MAX …"
    try:
        alert_el = driver.find_element(By.CSS_SELECTOR, '[role="alert"] p')
        if "Aucune place MAX" in (alert_el.text or ""):
            return []
    except NoSuchElementException:
        pass

    # Trains are present — wait for the first card to be visible
    try:
        WebDriverWait(driver, DEFAULT_WAIT).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, '[class*="trainNumber"]'))
        )
    except TimeoutException:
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
    args = parser.parse_args()

    print(f"\n🚆  MAX PLANNER Scraper")
    print(f"    {args.origin}  →  {args.destination}  ·  départ aujourd'hui\n")

    driver = build_driver(headless=args.headless)
    try:
        # ── 1. Fill the form and wait for the calendar ─────────────────────
        print("🔄  Chargement de la page et saisie du formulaire …")
        submit_form(driver, args.origin, args.destination)
        print("✅  Calendrier chargé.\n")

        # ── 2. Read the 30-day calendar overview ───────────────────────────
        print("📅  Lecture du calendrier …")
        days = read_calendar(driver)
        available = [d for d in days if d.availability != "–"]
        print(f"    {len(days)} jours trouvés, {len(available)} disponibles.\n")

        # ── 3. Click each available day to get train details ───────────────
        for i, day in enumerate(available, 1):
            print(f"  [{i}/{len(available)}]  {day.date.isoformat()}  ({day.availability})", end=" … ")
            day.trains = click_day_and_get_trains(driver, day.date)
            print(f"{len(day.trains)} train(s)")

    finally:
        driver.quit()


if __name__ == "__main__":
    main()
