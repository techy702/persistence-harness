"""Which day the record of money is in (cloud_money.py): one daily limit for one real day, also
when the clock of this PC is wrong for a while.

A new day begins when the clock passes midnight. Setting the clock is not the passing of time: the
day then goes on to the next midnight, so a wrong clock costs what is left of one day at most. How
long the PC has been on (which nobody can set) tells the two apart while it stays on. After it was
off nothing does, and a later date is believed. Once the clock went back, only the day after one
that was real is, and no date is given twice."""

import ctypes
import sys
from datetime import datetime, timedelta

_DAY = 86_400.0
SLACK = 300.0
TABLES = """
CREATE TABLE IF NOT EXISTS days (  -- each day that was begun, with the clock's time then
    day TEXT PRIMARY KEY, date TEXT NOT NULL, at REAL NOT NULL, sure INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS clock (
    one INTEGER PRIMARY KEY CHECK (one = 1),
    day TEXT NOT NULL,
    until REAL NOT NULL,        -- the midnight that ends it, by the clock
    at REAL NOT NULL,           -- when the clock was looked at last
    boot INTEGER, up REAL,      -- and since when the PC was on then
    due REAL,                   -- the midnight of the clock as it was first, in time the PC was on
    moved INTEGER NOT NULL,     -- 1: the clock was set since, so both have to pass
    after TEXT);                -- the last date that was real, once the clock went back
"""
_BOOTS = (
    r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management\PrefetchParameters"
)


def since_start() -> tuple[int, float] | None:
    """The number of this start of Windows, and the seconds since then, sleep included."""
    if sys.platform != "win32":
        from .unix_runtime import boot_stamp

        return boot_stamp()
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _BOOTS) as key:
            boot = winreg.QueryValueEx(key, "BootId")[0]
    except OSError:
        return None
    ticks = ctypes.windll.kernel32.GetTickCount64
    ticks.restype = ctypes.c_ulonglong
    return int(boot), ticks() / 1000


def date(at: float) -> str:
    return datetime.fromtimestamp(at).date().isoformat()


def midnight(at: float) -> float:
    """The next one."""
    day = datetime.fromtimestamp(at).date() + timedelta(days=1)
    return datetime(day.year, day.month, day.day).timestamp()


def _next(day: str) -> str:
    return (datetime.fromisoformat(day) + timedelta(days=1)).date().isoformat()


def today(db, now: float, ran: tuple[int, float] | None) -> str:
    """The name of the day that a request counts in now. `db`: the record, in one change."""
    boot, up = ran or (None, None)
    seen = db.execute("SELECT * FROM clock").fetchone() or _from_before(db)
    if seen is None:
        return _begin(db, now, boot, up)
    on = up is not None and seen["boot"] == boot and up >= seen["up"]
    expected = seen["at"] + (up - seen["up"] if on else 0.0)
    until, after = seen["until"], seen["after"]
    due, moved = (seen["due"], seen["moved"]) if on else (None, 0)
    if now < expected - SLACK or (on and now > expected + SLACK):
        until, wrong = midnight(now), False
        if now < expected:
            wrong, after = _went_back(db, seen["day"], now)
        moved = int(due is not None and not wrong)
        due = due if moved else None
    elif now >= until:
        if on and (due is None or up >= due - SLACK):
            return _begin(db, now, boot, up, due if moved else None, sure=True)
        if not on and _believed(db, now, until, after):
            return _begin(db, now, boot, up)
        if not on:
            until = midnight(now)

    if due is None and up is not None and not (after and date(now) < after):
        due = up + until - now
    db.execute(
        "UPDATE clock SET until=?, at=?, boot=?, up=?, due=?, moved=?, after=?",
        (until, now, boot, up, due, moved, after),
    )
    return seen["day"]


def _from_before(db):
    """A record without a clock: its last request tells."""
    last = db.execute("SELECT day, at FROM requests ORDER BY id DESC LIMIT 1").fetchone()
    if last is None:
        return None
    _keep(db, last["day"], date(last["at"]), last["at"], None, None)
    return db.execute("SELECT * FROM clock").fetchone()


def _begin(db, now, boot, up, due=None, *, sure=False) -> str:
    """`due`: that of the day before, where it still counts."""
    day = began = date(now)
    while db.execute("SELECT 1 FROM days WHERE day=?", (day,)).fetchone():
        day += "+"
    _keep(db, day, began, now, boot, up, due, sure=sure)
    return day


def _keep(db, day, began, at, boot, up, due=None, *, sure=False) -> None:
    db.execute("INSERT INTO days VALUES(?,?,?,?)", (day, began, at, int(sure)))
    until, moved = midnight(at), int(due is not None)
    if moved:
        due += _DAY * (1 + max(0, (up - due) // _DAY))
    elif up is not None:
        due = up + until - at
    db.execute(
        "INSERT OR REPLACE INTO clock VALUES(1,?,?,?,?,?,?,?,NULL)",
        (day, until, at, boot, up, due, moved),
    )


def _went_back(db, day: str, now: float) -> tuple[bool, str]:
    """(whether the day was begun by a wrong clock, the last date that was real). What was spent
    before such a day counts in it."""
    here, *before = db.execute(
        "SELECT * FROM days WHERE rowid <= (SELECT rowid FROM days WHERE day=?)"
        " ORDER BY rowid DESC LIMIT 2",
        (day,),
    ).fetchall()
    if here["sure"] or here["at"] <= now or not before or now < before[0]["at"]:
        return False, here["date"]
    db.execute("UPDATE requests SET day=? WHERE day=?", (day, before[0]["day"]))
    wrong = here["date"] != _next(before[0]["date"])
    return wrong, before[0]["date"] if wrong else here["date"]


def _believed(db, now: float, until: float, after: str | None) -> bool:
    """Whether a later date is a new day, when nothing but the clock says so."""
    then = date(now)
    if db.execute("SELECT 1 FROM days WHERE date=?", (then,)).fetchone():
        return False
    return after is None or then in (date(until), _next(after))
