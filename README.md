# MaxPlanner

A Selenium scraper for the SNCF **MAX JEUNE / TGV INOUI Max Planner**
(<https://www.maxjeune-tgvinoui.sncf/sncf-connect/max-planner>). It checks how many
free MAX JEUNE seats are left on a route over the next ~30 days and can **email you**
when a train matches conditions you set (day of week, departure time window, stations,
minimum seats).

It also has a **history mode** (`--historique`): instead of emailing, it records the seats
left on fixed departure windows twice a day into a SQLite database exported to Excel. See
[History mode](#history-mode---historique).

## Why a browser?

The Max Planner is a React single-page app with no public API: the URL never changes and
all results appear in the page only after the search form is submitted. The scraper
therefore drives a real Chrome browser, fills the form the way a user would and reads the
page.

## How it works

`max_planner_scraper.py` runs these steps:

1. **Opens the page** in Chrome. Selenium Manager (bundled with Selenium) provides a matching chromedriver
   automatically. The cookie banner is dismissed if one appears (*"Continuer sans
   accepter"*), and some basic automation fingerprints are hidden.
2. **Fills the form**: departure station, arrival station (both MUI autocomplete fields,
   first suggestion picked) and today's date. Then it clicks *Rechercher*.
3. **Reads the 30-day calendar.** It waits until every day has finished loading
   (*"Chargement en cours"*), then reads the availability of each day. The window usually
   covers two months, so it also moves to the next month with the arrow:

   | Label on the site                          | Shown as     |
   |--------------------------------------------|--------------|
   | Plus de 50% des trains                     | 🟢 >50%      |
   | Entre 10% et 50% des trains                | 🟡 10-50%    |
   | Moins de 10% des trains                    | 🔴 <10%      |
   | Toutes les places MAX ont été réservées    | ⚫ Complet   |
   | Not available                              | –            |

4. **Opens each available day** from that day's own month and checks that the panel
   header shows that exact date. Only then does it read the train cards: train number, type,
   departure/arrival times, stations and remaining seats (e.g. *"40 places restantes"*).
   If a day can't be verified, it is retried once, then reported as *non vérifié*. It is
   never reported as "no seats".
5. **Prints the results**: every train with MAX seats, grouped by day.
6. **Checks the notification rules** (optional). It collects every train that matches at
   least one rule and sends **one** summary email over SMTP.

## Project layout

| File                     | Purpose                                                          |
|--------------------------|------------------------------------------------------------------|
| `max_planner_scraper.py` | The scraper, rule matching and email sending (all the logic).     |
| `notify_rules.toml`      | Email settings and notification rules.                           |
| `run_daily.cmd`          | Launcher used by the Windows scheduled task (logs to `logs/`).    |
| `script.sh`              | Same check for Git Bash/Linux shells.                             |
| `.env`                   | SMTP credentials (`SNCF_SMTP_USER`, `SNCF_SMTP_PASS`). Ignored by git. |
| `historique_rules.toml`  | History mode: routes, days and departure windows to record.      |
| `historique.py`          | History mode: SQLite storage and Excel export.                   |
| `run_historique.cmd`     | History mode launcher used by its scheduled task (logs to `logs/`). |
| `creer_tache.ps1`        | Creates the history mode's Windows scheduled task (run once).    |
| `arreter_tache.ps1`      | Stops and removes that scheduled task. The history is kept.      |
| `data/`                  | History database and Excel file. Ignored by git.                 |
| `pyproject.toml` / `uv.lock` | Project metadata and pinned dependencies (managed by `uv`).  |
| `main.py`                | Placeholder left by `uv init`; not used.                          |

## Requirements

- Python **3.13+** (the code uses `tomllib` and modern type hints)
- [uv](https://docs.astral.sh/uv/)
- Google Chrome installed
- Dependencies: `selenium`, and `openpyxl` for the history mode's Excel export

```bash
uv sync
```

## Usage

```bash
# Default route: METZ -> PARIS EST
uv run python max_planner_scraper.py

# Choose the route
uv run python max_planner_scraper.py --origin "LYON PART DIEU" --destination "MARSEILLE SAINT CHARLES"

# Every [[routes]] entry of the config + one report email (what the daily task runs)
uv run python max_planner_scraper.py --notify-config notify_rules.toml

# With email notifications
uv run python max_planner_scraper.py --origin "METZ" --destination "PARIS EST" \
    --notify-config notify_rules.toml
```

| Option            | Default      | Description                                                         |
|-------------------|--------------|---------------------------------------------------------------------|
| `--origin`        | see below    | Departure station (text typed into the autocomplete field).          |
| `--destination`   | see below    | Arrival station.                                                    |
| `--headless`      | off          | Run Chrome without a window. **Blocked by the site's DataDome bot protection**, so it doesn't work in practice. |
| `--notify-config` | none         | Path to a TOML rules file. When set, matching trains are emailed.    |
| `--show-browser`  | off          | Keep the Chrome window on screen. By default it is placed off-screen. |
| `--debug`         | off          | Print each calendar cell's raw `aria-label` and what was parsed from it. Useful when a day is missing. |
| `--historique`    | none         | Path to a history rules file: runs the [history mode](#history-mode---historique) instead. Cannot be combined with `--origin`, `--destination` or `--notify-config`. |
| `--skip-recent`   | off          | History mode only: do nothing if the last successful run is less than an hour old. |

Searches always start **today**. Without `--origin`/`--destination`, the script checks every
`[[routes]]` entry in the config file (`METZ → PARIS EST` if there are none).

The site blocks headless browsers, so Chrome runs as a real window, placed **off-screen**.
It can't be minimized (a minimized page is paused by Chrome, so no day could be read). If it
is minimized anyway from the taskbar, the script puts it back off-screen. A run takes about
1 minute. The output (in French) shows progress, then a table:

```
Thu 26/11/2026  🔴 <10%
    16:58 METZ           → 18:21 PARIS EST      TGV INOUI  n°12152  19 places restantes
Sun 29/11/2026  ⚫ Complet  — aucune place MAX
```

## Email notifications

### Credentials

The SMTP login is **never** read from the TOML file or the command line. It comes only from
environment variables:

```bash
export SNCF_SMTP_USER="you@gmail.com"
export SNCF_SMTP_PASS="your16charapppassword"   # Gmail app password, without spaces
```

With Gmail, you need an [app password](https://myaccount.google.com/apppasswords): 2-step
verification must be on, and your normal account password will not work. The script warns
you if the password contains spaces.

When `--notify-config` is used, the script also reads a `.env` file next to it
(`KEY=value` or `KEY = "value"`). Variables already set in the environment take
precedence.

### Rules file

```toml
[[routes]]
origin = "METZ"
destination = "PARIS EST"

[[routes]]
origin = "PARIS EST"
destination = "METZ"

[email]
to = "you@example.com"
from = "you@example.com"
smtp_host = "smtp.gmail.com"   # smtp.office365.com for Outlook, etc.
smtp_port = 587
use_tls = true

# A train that matches ANY rule triggers the email.
[[rules]]
name = "Friday evening Paris -> Metz"
weekdays = ["friday"]
after = "17:00"
origin = "PARIS EST"
destination = "METZ"
min_seats = 1

[[rules]]
name = "Sunday afternoon Metz -> Paris"
weekdays = ["sunday"]
after = "13:00"
before = "23:59"
origin = "METZ"
destination = "PARIS EST"
```

Rule fields (all optional):

| Field         | Meaning                                                                                 |
|---------------|-----------------------------------------------------------------------------------------|
| `name`        | Label shown in the email.                                                               |
| `weekdays`    | Day names, full or 3-letter, any case (`"friday"`, `"Fri"`). Empty or missing = every day. |
| `after` / `before` | `"HH:MM"` bounds on the **departure** time, both inclusive. Leave one out for an open range. |
| `origin` / `destination` | Case-insensitive substring matched against the station names on the train card. |
| `min_seats`   | Minimum free seats, read from *"N places restantes"*. Default `1`.                      |

A report email is sent on **every** run, even when nothing matches; see the subject markers
under *Scheduled task*. If the credentials are missing, the script prints a warning and skips
the email; the scrape itself still completes.

## Scheduled task (Windows)

A Windows scheduled task named **MaxPlanner** runs `run_daily.cmd` **every day at 8:30**:

- If the PC was off or you weren't logged in at 8:30, it runs as soon as possible afterwards
  (*"Start when available"*), once the network is up.
- It only runs while you're logged in, because Chrome needs a real (off-screen) window.
- Its console is hidden, so it can't be closed by accident. Closing it mid-run once left a
  stale webdriver-manager lock that blocked the next runs; the script now uses Selenium
  Manager, whose lock is released by Windows when a process dies.
- It checks every `[[routes]]` entry in `notify_rules.toml` and sends **one** report email.
  The subject starts with ✅ (trains matched), ❌ (nothing matched) or ⚠️ (the check failed;
  a failed route is retried once after 1 minute).
- The output is appended to `logs/maxplanner.log`.

Useful commands (PowerShell):

```powershell
Start-ScheduledTask -TaskName MaxPlanner                      # run it now
Get-ScheduledTaskInfo -TaskName MaxPlanner                    # last/next run, last result (0 = OK)
Disable-ScheduledTask -TaskName MaxPlanner                    # pause
Unregister-ScheduledTask -TaskName MaxPlanner -Confirm:$false # remove
```

The task calls `C:\miniconda\Scripts\uv.exe` by its full path. Update `run_daily.cmd` if uv
moves.

## History mode (`--historique`)

Records, twice a day, the MAX JEUNE seats left on fixed departure windows, and keeps every
reading. No email, no booking. It is separate from the email mode above, which works exactly
as before.

The provided `historique_rules.toml` watches:

| Route                          | Day    | Departure     | Trains recorded             |
|--------------------------------|--------|---------------|-----------------------------|
| Rennes → Paris Montparnasse    | Friday | 13:00 – 14:00 | TGV INOUI and OUIGO         |
| Paris Montparnasse → Rennes    | Sunday | 20:00 – 22:00 | TGV INOUI and OUIGO         |
| Paris Montparnasse → Rennes    | Monday | 06:00 – 07:00 | TGV INOUI and OUIGO         |

*OUIGO Train Classique* (Paris Austerlitz, about 4 h) is excluded. Every other train of the
window is recorded, whatever its number.

### Setup

```bash
uv sync                                                        # installs selenium and openpyxl
uv run python max_planner_scraper.py --historique historique_rules.toml   # one run, by hand
```

A run takes about 2 minutes. It only opens the days of each route (4 or 5 per route) instead
of the ~30 days of the booking window.

### Rules file

```toml
[[trajets]]
nom              = "Rennes → Paris"
depart_saisie    = "RENNES"
arrivee_saisie   = "PARIS MONTPARNASSE 1 ET 2"
depart_resultat  = "RENNES"
arrivee_resultat = "PARIS - MONTPARNASSE - HALL 1 & 2"
jours            = ["vendredi"]
de               = "13:00"
a                = "14:00"
types_exclus     = ["OUIGO Train Classique"]
```

| Field | Meaning |
|-------|---------|
| `nom` | Route name, shown in the history. Must be unique. Renaming a route does not rename the rows already recorded. |
| `depart_saisie` / `arrivee_saisie` | Stations typed into the search form. The suggestion with **exactly** this name is picked; if the site offers none, the route fails instead of picking another station. |
| `depart_resultat` / `arrivee_resultat` | Stations as the site writes them on the train cards (not the same spelling as in the form). |
| `jours` | French day names: `lundi` … `dimanche`. |
| `de` / `a` | `"HH:MM"` bounds on the **departure** time, both inclusive. |
| `types_exclus` | Train types to ignore, as written on the cards. Optional. |

All fields are checked when the file is read: a misspelled day, key or time stops the run
with a message saying which route and which field is wrong.

### What is recorded

Each run adds rows to `data/historique.sqlite`, then rewrites `data/historique.xlsx` from the
whole database. If the Excel file is open, the database is still filled and the Excel file is
updated by the next run.

| Column | Content |
|--------|---------|
| Relevé le | Date and time of the run |
| Date du voyage | The travel day concerned (Friday, Sunday or Monday) |
| Trajet | Route name from the rules |
| N° / Type | Train number; TGV INOUI or OUIGO |
| Départ / Arrivée | Times shown by the site |
| Places | Seats left, as shown by the site |
| Statut | `Disponible`, `Aucune place` or `Non vérifié` |

- **Disponible**: one row per train number with MAX seats. Two numbers at the same time
  (coupled trains) give two rows.
- **Aucune place**: one row for the whole window, without a number: the site does not list
  trains that are full.
- **Non vérifié**: the page was blocked, the date shown was not the right one, a train card
  could not be read, or a train of the window showed an unexpected station. Never mixed up
  with *Aucune place*. The reason is in the log.

Today is skipped once its window has begun, since a train already gone would wrongly read as
*Aucune place*. The "no MAX seat" message is read twice before being believed, as the site can
briefly keep showing the previous day.

### Scheduled task (Windows)

Run once, from the project folder, in a normal PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File .\creer_tache.ps1
```

It creates the task **MaxPlanner Historique**, which runs `run_historique.cmd` **every day at
9:00 and 14:00**:

- only while you are logged in (Chrome needs a real window, placed off-screen);
- as soon as possible after a missed time (PC off or asleep), on battery too;
- one run at a time, and a run is skipped if the last successful one is less than an hour
  old (so a late 9:00 catch-up does not run again at 14:00);
- in a hidden console; `uv` is found on the `PATH` or in its usual install folders;
- the output is appended to `logs/historique.log`.

Consequence of the windows: the last useful reading is Friday's 9:00 run for the Friday
trains, Sunday's 14:00 run for the Sunday trains, and also Sunday's 14:00 run for the Monday
trains.

```powershell
Start-ScheduledTask -TaskName "MaxPlanner Historique"                       # run it now
Get-ScheduledTaskInfo -TaskName "MaxPlanner Historique"                     # last/next run, last result (0 = OK)
Disable-ScheduledTask -TaskName "MaxPlanner Historique"                     # pause
```

To stop the readings for good, remove the task (the history and the logs are kept; run
`creer_tache.ps1` again to restart):

```powershell
powershell -ExecutionPolicy Bypass -File .\arreter_tache.ps1
```

A last result of `1` means the run finished with errors or *Non vérifié* rows: check the log.

## Limitations

- Scraping depends on the site's current markup (French `aria-label`s, `react-datepicker`
  classes, `trainNumber` CSS classes, *"Rechercher"* button text). A redesign of the site
  will break it. Try `--debug` first.
- The site is protected by DataDome. Running too often from the same IP can get you
  temporarily blocked (*"Accès temporairement restreint"*).
- The first autocomplete suggestion is always selected, so use station names specific
  enough to land on the right station.
- Use it reasonably: one run every few hours is plenty.
- History mode: a series of *Non vérifié* rows usually means the site changed. Between two
  runs, a seat can appear and disappear without being seen.
