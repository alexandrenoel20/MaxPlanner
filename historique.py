"""
History storage for the --historique mode of max_planner_scraper.py.

Every run adds its rows to data/historique.sqlite, then regenerates
data/historique.xlsx from the whole database. If the Excel file is open
(Windows locks it), the database is still filled and the next run exports.

Tables
------
releves  one row per run: start time, end time, success flag.
lignes   the rows of a run (see max_planner_scraper.Ligne): one per train with
         seats, or one per window with no seat / that could not be verified.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, time as dtime
from pathlib import Path

DATA_DIR  = Path(__file__).resolve().parent / "data"
DB_PATH   = DATA_DIR / "historique.sqlite"
XLSX_PATH = DATA_DIR / "historique.xlsx"
LOCK_PATH = DATA_DIR / "historique.lock"


class ReleveEnCours(RuntimeError):
    """Another run holds the lock."""


@contextmanager
def verrou(path: Path = LOCK_PATH):
    """
    Allow a single run at a time. The lock is held by the OS on an open file,
    so it is released even if the process is killed: a crashed run can never
    block the next ones (a plain "lock file exists" check could).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    try:
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        raise ReleveEnCours() from None
    try:
        yield
    finally:
        try:
            f.seek(0)
            if os.name == "nt":
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f, fcntl.LOCK_UN)
        finally:
            f.close()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS releves (
    id      INTEGER PRIMARY KEY,
    debut   TEXT NOT NULL,              -- 'YYYY-MM-DD HH:MM:SS', local time
    fin     TEXT,                       -- NULL if the run never finished
    reussi  INTEGER NOT NULL DEFAULT 0  -- 1 if every route could be read
);
CREATE TABLE IF NOT EXISTS lignes (
    id          INTEGER PRIMARY KEY,
    releve_id   INTEGER NOT NULL REFERENCES releves(id),
    date_voyage TEXT NOT NULL,          -- 'YYYY-MM-DD'
    trajet      TEXT NOT NULL,
    numero      TEXT,
    type        TEXT,
    depart      TEXT,                   -- 'HH:MM'
    arrivee     TEXT,                   -- 'HH:MM'
    places      INTEGER,
    statut      TEXT NOT NULL CHECK (statut IN ('Disponible', 'Aucune place', 'Non vérifié'))
);
CREATE INDEX IF NOT EXISTS lignes_releve ON lignes(releve_id);
"""

_COLONNES = [
    # (header, width, number format)
    ("Relevé le",      17, "dd/mm/yyyy hh:mm"),
    ("Date du voyage", 16, "ddd dd/mm/yyyy"),
    ("Trajet",         18, None),
    ("N°",              8, None),
    ("Type",           12, None),
    ("Départ",          8, "hh:mm"),
    ("Arrivée",         8, "hh:mm"),
    ("Places",          8, None),
    ("Statut",         13, None),
]

_FMT = "%Y-%m-%d %H:%M:%S"


def connect(path: Path = DB_PATH) -> sqlite3.Connection:
    """Open (and create if needed) the history database."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(_SCHEMA)
    return conn


def debuter_releve(conn: sqlite3.Connection, debut: datetime) -> int:
    """Register the start of a run and return its id."""
    with conn:
        cur = conn.execute("INSERT INTO releves (debut) VALUES (?)", (debut.strftime(_FMT),))
    return cur.lastrowid


def ajouter_lignes(conn: sqlite3.Connection, releve_id: int, lignes) -> None:
    """Store rows (objects with the attributes of max_planner_scraper.Ligne)."""
    with conn:
        conn.executemany(
            "INSERT INTO lignes (releve_id, date_voyage, trajet, numero, type, depart, "
            "arrivee, places, statut) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (releve_id, l.date_voyage.isoformat(), l.trajet, l.numero, l.type,
                 l.depart, l.arrivee, l.places, l.statut)
                for l in lignes
            ],
        )


def terminer_releve(conn: sqlite3.Connection, releve_id: int, reussi: bool) -> None:
    with conn:
        conn.execute(
            "UPDATE releves SET fin = ?, reussi = ? WHERE id = ?",
            (datetime.now().strftime(_FMT), int(reussi), releve_id),
        )


def dernier_releve_reussi(conn: sqlite3.Connection) -> datetime | None:
    """Start time of the last successful run, if any."""
    row = conn.execute("SELECT MAX(debut) FROM releves WHERE reussi = 1").fetchone()
    return datetime.strptime(row[0], _FMT) if row and row[0] else None


def _hhmm(value: str | None) -> dtime | None:
    if not value:
        return None
    h, m = map(int, value.split(":"))
    return dtime(h, m)


def exporter_excel(conn: sqlite3.Connection, path: Path = XLSX_PATH) -> bool:
    """
    Rewrite the Excel file from the whole database. Returns False, without
    raising, when the file is open in Excel: the next run will export.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    rows = conn.execute(
        "SELECT r.debut, l.date_voyage, l.trajet, l.numero, l.type, l.depart, "
        "l.arrivee, l.places, l.statut "
        "FROM lignes l JOIN releves r ON r.id = l.releve_id "
        "ORDER BY r.debut, l.date_voyage, l.trajet, l.depart IS NULL, l.depart, l.numero"
    ).fetchall()

    wb = Workbook()
    ws = wb.active
    ws.title = "Historique"
    ws.append([c[0] for c in _COLONNES])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for debut, voyage, trajet, numero, type_, depart, arrivee, places, statut in rows:
        ws.append([
            datetime.strptime(debut, _FMT),
            date.fromisoformat(voyage),
            trajet,
            int(numero) if numero and numero.isdigit() else numero,
            type_,
            _hhmm(depart),
            _hhmm(arrivee),
            places,
            statut,
        ])

    for i, (_, width, fmt) in enumerate(_COLONNES, 1):
        letter = get_column_letter(i)
        ws.column_dimensions[letter].width = width
        if fmt:
            for (cell,) in ws.iter_rows(min_row=2, min_col=i, max_col=i):
                cell.number_format = fmt
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions

    # Write a temporary file first, so an open (locked) Excel file is never
    # left half-written: only the final rename can fail.
    tmp = path.with_name(path.stem + ".tmp.xlsx")
    wb.save(tmp)
    try:
        os.replace(tmp, path)
    except PermissionError:
        tmp.unlink(missing_ok=True)
        print(f"⚠️  {path.name} est ouvert (Excel ?) : export reporté au prochain relevé. "
              "La base est à jour.")
        return False
    print(f"📊  {path} mis à jour ({len(rows)} ligne(s)).")
    return True
