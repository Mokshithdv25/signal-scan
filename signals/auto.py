#!/usr/bin/env python3
"""Keep the signal report current without anyone having to run it.

    signals/auto.sh on       # macOS checks in the background from now on
    signals/auto.sh off      # stop that
    signals/auto.sh status   # is it on, and what did it last do
    signals/auto.sh now      # check right now, in this window

Once on, macOS itself runs the check: at login and every ten minutes while the laptop is on.
No other app has to be open. A scan only starts while the laptop is really awake, never
during the few-second background wakes macOS makes with the lid shut.

A check is cheap. It asks NSE whether it has published the closing file of a trading day
newer than the report. Only then does the full scan run, so the report is rebuilt once per
trading day, soon after NSE publishes that day's closes, whatever time zone the laptop is in.
It reads public market data only: no broker connection, no orders.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / "cache"
OUT = ROOT / "out"
STATE = CACHE / "auto_state.json"
SCAN_OUTPUT = CACHE / "auto_last_scan.log"
WHATS_NEW = OUT / "whats_new.txt"

LABEL = "local.signal-scan"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
# Kept outside the project folder: macOS will not let its job starter write into Documents.
LOG = (Path.home() / "Library" / "Logs" / "signal-scan.log") if sys.platform == "darwin" else CACHE / "auto.log"
CHECK_MINUTES = (7, 17, 27, 37, 47, 57)  # minutes past each hour at which macOS runs the check
ASK_EVERY = 25 * 60  # seconds: NSE is not asked more often than this, however often the check runs

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))  # India has no daylight saving
SESSION_FINAL = dt.time(16, 0)  # India time; scan.py treats a day's prices as closes only after this
# The same daily file the scan reads its index closes from. NSE publishes it after the close.
NSE_INDEX_CLOSE = "https://nsearchives.nseindia.com/content/indices/ind_close_all_{d:%d%m%Y}.csv"
BUSY = 3  # scan.py's exit code when another scan is already running

# (heading, key in signals.json, field that names a row)
LISTS = [
    ("NSE sectors moving", "nse_sectors", "name"),
    ("Industries moving", "sectors", "industry"),
    ("Up big", "movers", "sym"),
    ("Cheap growth", "growth", "sym"),
    ("Deep dips", "dips", "sym"),
    ("On 2+ lists", "multi", "sym"),
]


class Unreachable(Exception):
    """NSE could not be asked (no network yet, or it is not answering)."""


def day_text(d: dt.date) -> str:
    return f"{d:%a} {d.day} {d:%b}"


def log(msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as fh:
        fh.write(f"{dt.datetime.now():%Y-%m-%d %H:%M}  {msg}\n")
    if sys.stdout.isatty():
        print(msg, flush=True)


def trim_log(keep: int = 400) -> None:
    try:
        if LOG.stat().st_size > 300_000:
            LOG.write_text("\n".join(LOG.read_text(errors="replace").splitlines()[-keep:]) + "\n")
    except OSError:
        pass


def load_state() -> dict:
    try:
        state = json.loads(STATE.read_text())
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    CACHE.mkdir(exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE)


def read_report() -> dict | None:
    try:
        data = json.loads((OUT / "signals.json").read_text())
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def report_date(data: dict | None) -> dt.date | None:
    """The trading day the report fully covers, or None when there is no usable report."""
    try:
        return min(dt.date.fromisoformat(data[k]) for k in ("asof", "idx_asof"))
    except (KeyError, TypeError, ValueError):
        return None


def newest_published(after: dt.date, state: dict) -> dt.date | None:
    """The newest trading day later than `after` whose closing file NSE has published."""
    import requests  # imported here so a check with nothing to ask stays light

    now = dt.datetime.now(IST)
    absent = set(state.get("absent", []))
    days, day = [], now.date()
    while day > after and len(days) < 10:
        if now >= dt.datetime.combine(day, SESSION_FINAL, IST) and day.isoformat() not in absent:
            days.append(day)
        day -= dt.timedelta(days=1)
    found = None
    for day in days:  # newest first
        try:
            r = requests.get(NSE_INDEX_CLOSE.format(d=day), headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
        except requests.RequestException as exc:
            raise Unreachable(type(exc).__name__) from None
        if r.status_code == 200 and b"Index Name" in r.content[:300]:
            if f"{day:%d-%m-%Y}".encode() in r.content[:400]:
                found = day
                break
            # otherwise NSE served another day's file under this name: no session that day
        elif r.status_code != 404:
            raise Unreachable(f"NSE answered {r.status_code}")
        # No file. By the next morning in India that is final: the market was shut that day.
        if now >= dt.datetime.combine(day + dt.timedelta(days=1), dt.time(9, 0), IST):
            absent.add(day.isoformat())
    state["absent"] = sorted(absent)[-40:]
    return found


def ask_nse(after: dt.date, state: dict) -> dt.date | None:
    """newest_published, patient enough for a laptop that has only just woken up."""
    for pause in (0, 15, 30, 60):
        time.sleep(pause)
        try:
            return newest_published(after, state)
        except Unreachable as exc:
            last = exc
    raise last


def wait_hours(tries: int) -> int:
    return min(12, 2 ** max(tries - 1, 0))


def fully_awake() -> bool:
    """False during a 'dark wake': macOS awake for a few seconds with the lid shut, to fetch mail
    and the like. A scan started then is cut off mid-download when the laptop sleeps again."""
    if sys.platform != "darwin":
        return True
    try:
        out = subprocess.run(["/usr/bin/pmset", "-g", "systemstate"], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return True
    line = next((ln for ln in out.splitlines() if "Capabilities" in ln), "")
    return not line or "Graphics" in line  # the display side is only powered in a real wake


def run_scan() -> tuple[int, str]:
    """Run the full scan. Returns its exit code and the last line it printed."""
    CACHE.mkdir(exist_ok=True)
    cmd = [sys.executable, str(ROOT / "scan.py"), "--fresh"]
    if Path("/usr/bin/caffeinate").exists():
        cmd = ["/usr/bin/caffeinate", "-i"] + cmd  # no idle sleep for the few minutes a scan takes
    with SCAN_OUTPUT.open("w") as fh:
        try:
            code = subprocess.run(cmd, cwd=ROOT,
                                  stdout=fh, stderr=subprocess.STDOUT, timeout=90 * 60).returncode
        except subprocess.TimeoutExpired:
            code = -1
            fh.write("\nstopped after 90 minutes\n")
    lines = [ln.strip() for ln in SCAN_OUTPUT.read_text(errors="replace").splitlines() if ln.strip()]
    return code, (lines[-1] if lines else "no output")


def members(data: dict | None) -> dict[str, list[str]]:
    """What is on each list: stock symbols, or the names of the sectors that are moving."""
    out = {}
    for _, key, field in LISTS:
        out[key] = [r[field] for r in (data or {}).get(key) or [] if r.get(field) and r.get("hot", True)]
    return out


def write_whats_new(before: dict | None, after: dict) -> list[tuple[str, int]]:
    """Save what joined each list since the previous scan. Returns (heading, how many)."""
    if not before:
        return []
    old, new = members(before), members(after)
    lines = [f"New since the previous scan (close of {before.get('asof')}).",
             f"The report now shows the close of {after.get('asof')}.", ""]
    counts = []
    for title, key, _ in LISTS:
        seen = set(old[key])
        added = [x for x in new[key] if x not in seen]
        if added:
            counts.append((title, len(added)))
            lines.append(f"{title} ({len(added)}): {', '.join(added)}")
    if not counts:
        lines.append("Nothing joined any list.")
    lines += ["", "Rows that dropped off a list are not shown here. The report has the full lists."]
    WHATS_NEW.write_text("\n".join(lines) + "\n")
    return counts


def notify(title: str, text: str) -> None:
    """A macOS notification, when the check was started by macOS and not from a terminal."""
    if sys.platform != "darwin" or sys.stdout.isatty():
        return

    def quoted(s: str) -> str:
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'

    try:
        subprocess.run(["/usr/bin/osascript", "-e",
                        f"display notification {quoted(text)} with title {quoted(title)}"],
                       capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        pass


def check(by_hand: bool = False) -> int:
    trim_log()
    state = load_state()
    state["last_check"] = f"{dt.datetime.now():%Y-%m-%d %H:%M}"

    def done(result: str, code: int = 0, quiet: bool = False) -> int:
        # A result repeated at every check ("up to date") is logged once, not each time.
        if not quiet or (by_hand and sys.stdout.isatty()):
            log(result)
        elif result != state.get("last_result"):
            log(result)
        state["last_result"] = result
        save_state(state)
        return code

    before = read_report()
    current = report_date(before)
    if current is None:
        target, key = None, "first report"
    else:
        # A day found published at an earlier check, when the laptop was not awake enough to scan.
        try:
            target = dt.date.fromisoformat(state.get("pending") or "")
        except ValueError:
            target = None
        if target is None or target <= current:
            state.pop("pending", None)
            if not by_hand and time.time() - state.get("asked_at", 0) < ASK_EVERY:
                save_state(state)  # asked NSE a few minutes ago; the answer stands
                return 0
            try:
                target = ask_nse(current, state)
            except Unreachable as exc:
                return done(f"Could not reach NSE ({exc}). Will try again at the next check.", 1, quiet=True)
            state["asked_at"] = time.time()
            if target is None:
                return done(f"Up to date: the report shows the close of {day_text(current)}, "
                            "the newest day NSE has published.", quiet=True)
        key = target.isoformat()

    if not by_hand and not fully_awake():
        if target is not None:
            state["pending"] = key
        return done(("There is no report yet." if target is None else f"NSE has published {day_text(target)}.")
                    + " The scan will run once the laptop is open.", quiet=True)

    tries = state.get("tries", 0) if state.get("target") == key else 0
    if tries and not by_hand:
        wait = wait_hours(tries)
        if time.time() - state.get("last_try", 0) < wait * 3600:
            return done(f"The last scan did not bring the report up to date. Waiting {wait} h before the next try.",
                        1, quiet=True)

    if target is None:
        log("There is no report yet. Running the scan; the first one takes about 15 minutes.")
    else:
        log(f"NSE has published {day_text(target)}; the report shows {day_text(current)}. "
            "Running the scan, which takes a few minutes.")
    code, last_line = run_scan()
    if code == BUSY:
        return done("Another scan is already running. Will check again later.", 1)

    after = read_report()
    now_at = report_date(after)
    if code != 0 or now_at is None or (target is not None and now_at < target):
        state.update(target=key, tries=tries + 1, last_try=time.time())
        why = last_line if code != 0 else f"the report still shows {day_text(now_at) if now_at else 'nothing'}"
        return done(f"The scan did not bring the report up to date ({why}). "
                    f"Trying again in {wait_hours(tries + 1)} h. Full output: {SCAN_OUTPUT}", 1)

    for k in ("target", "tries", "last_try", "pending"):
        state.pop(k, None)
    counts = write_whats_new(before, after)
    summary = ", ".join(f"{n} on {title}" for title, n in counts)
    if before is None:
        news = "First report built."
    elif counts:
        news = f"New: {summary}."
    else:
        news = "Nothing joined any list."
    notify("Signal scan", f"Updated to the close of {day_text(now_at)}. {news}")
    return done(f"Updated to the close of {day_text(now_at)}. {news}")


# ---------------------------------------------------------------------------
# Turning the background check on and off (macOS)
# ---------------------------------------------------------------------------
def _domain() -> str:
    return f"gui/{os.getuid()}"


def _loaded() -> bool:
    return subprocess.run(["launchctl", "print", f"{_domain()}/{LABEL}"], capture_output=True).returncode == 0


def _unload() -> None:
    subprocess.run(["launchctl", "bootout", f"{_domain()}/{LABEL}"], capture_output=True)
    for _ in range(25):  # it goes away a moment after being told to
        if not _loaded():
            return
        time.sleep(0.2)


def turn_on() -> int:
    if sys.platform != "darwin":
        print("The background check is set up for macOS only. Elsewhere, schedule 'auto.py check' yourself.")
        return 1
    job = {
        "Label": LABEL,
        "ProgramArguments": [str(ROOT / ".venv" / "bin" / "python"), str(ROOT / "auto.py"), "check"],
        "RunAtLoad": True,  # at login, and once right now
        # Every ten minutes. macOS runs a check it slept through as soon as the laptop wakes.
        "StartCalendarInterval": [{"Minute": m} for m in CHECK_MINUTES],
        "ProcessType": "Background",  # low priority, so a scan does not slow other work
        "StandardOutPath": str(LOG),
        "StandardErrorPath": str(LOG),
    }
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    _unload()
    PLIST.write_bytes(plistlib.dumps(job))
    r = subprocess.run(["launchctl", "bootstrap", _domain(), str(PLIST)], capture_output=True, text=True)
    if r.returncode:
        print(f"macOS did not accept the background job: {(r.stderr or r.stdout).strip()}")
        return 1
    print("On. macOS now checks at login and every ten minutes while the laptop is on.\n"
          "The first check is running now. If macOS asks whether Python may access files in your\n"
          "Documents folder, allow it: the project lives there.\n"
          f"  What it did:  signals/auto.sh status   (log: {LOG})\n"
          "  Turn it off:  signals/auto.sh off")
    return 0


def turn_off() -> int:
    if sys.platform == "darwin":
        _unload()
    was_on = PLIST.exists()
    PLIST.unlink(missing_ok=True)
    print("Off. Nothing runs in the background now." if was_on else "It was not on.")
    return 0


def status() -> int:
    if sys.platform == "darwin":
        on = PLIST.exists() and _loaded()
        print("Background check: " + ("on (at login, and every ten minutes while the laptop is on)" if on else "off"))
    data = read_report()
    shown = report_date(data)
    print("Report shows:     " + (f"close of {day_text(shown)} {shown.year}, built {data.get('generated')}"
                                  if shown else "no report yet"))
    state = load_state()
    if state.get("last_check"):
        print(f"Last check:       {state['last_check']}  {state.get('last_result', '')}")
    try:
        recent = LOG.read_text(errors="replace").splitlines()[-8:]
    except OSError:
        recent = []
    if recent:
        print("Recent activity:")
        for line in recent:
            print("  " + line)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Keep the signal report current in the background.")
    ap.add_argument("action", nargs="?", default="status", choices=["on", "off", "status", "now", "check"],
                    help="'check' is what macOS runs; 'now' is the same check started by hand")
    action = ap.parse_args().action
    if action == "on":
        return turn_on()
    if action == "off":
        return turn_off()
    if action == "status":
        return status()
    return check(by_hand=action == "now")


if __name__ == "__main__":
    raise SystemExit(main())
