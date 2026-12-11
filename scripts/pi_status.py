#!/usr/bin/env python3
"""Publish what the Raspberry Pi is running to data/status.json (the status page).

Runs hourly on the Pi from cron. Only job names, run times, pass/fail, a short summary
and basic health go out: never log lines, paths or account details.

    python3 scripts/pi_status.py          # write; commit + push when something changed or every 3 h
    python3 scripts/pi_status.py --dry    # print, write nothing
    python3 scripts/pi_status.py --test   # self-checks
"""
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "status.json"
HOME = Path.home()
HEARTBEAT = timedelta(hours=3)
# commits under a name GitHub doesn't link to the account, so status pushes don't pad the contribution graph
AUTHOR = ["-c", "user.name=pi3", "-c", "user.email=pi3@pi3.invalid"]

JOBS = [
    {"name": "uber + lyft rides", "what": "reads ride receipts and updates the places page", "every": 60,
     "log": HOME / ".uber-feed" / "log"},
    {"name": "x posts", "what": "checks @palashpawar7 for new posts and updates the x page", "every": 15,
     "log": HOME / ".x-feed.log"},
    {"name": "marketline arb alerts", "what": "pulls odds from 10 books and texts me any arbitrage", "every": 180,
     "log": HOME / "marketline" / "alert.log", "proc": "alert-loop.cjs"},
]


def summarize(lines):
    """(ok, summary) from a job's log lines; the summary is rebuilt from numbers, never copied."""
    for line in reversed([l.strip() for l in lines if l.strip()]):
        if line.startswith("[marketline]"):  # per-fetch noise between status lines
            continue
        if m := re.fullmatch(r"(\d+) new (ride|post)\(s\)", line):
            return True, f"{m[1]} new {m[2]}{'' if m[1] == '1' else 's'}"
        if m := re.search(r" ok: (\d+) events, (\d+) books .*?(\d+) arbs", line):
            return True, f"{m[1]} events, {m[2]} books, {m[3]} arbs"
        return False, "last run failed"
    return False, "no runs yet"


def job_status(job, now):
    log = job["log"]
    if not log.exists():
        return {"name": job["name"], "what": job["what"], "every": job["every"], "ok": False, "late": True,
                "last_run": None, "summary": "not set up"}
    last = datetime.fromtimestamp(log.stat().st_mtime, timezone.utc)
    ok, summary = summarize(log.read_text(errors="replace").splitlines()[-40:])
    if "proc" in job and subprocess.run(["pgrep", "-f", job["proc"]], capture_output=True).returncode != 0:
        ok, summary = False, "not running"
    late = now - last > timedelta(minutes=2 * job["every"] + 10)
    return {"name": job["name"], "what": job["what"], "every": job["every"], "ok": ok, "late": late,
            "last_run": last.isoformat(timespec="seconds"), "summary": summary}


def health():
    def run(*cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            return ""
    temp = re.search(r"([\d.]+)", run("vcgencmd", "measure_temp"))
    throttled = run("vcgencmd", "get_throttled").partition("=")[2]
    up = float(Path("/proc/uptime").read_text().split()[0]) if Path("/proc/uptime").exists() else None
    disk = shutil.disk_usage("/")
    return {"model": "raspberry pi 3 model b", "uptime_hours": round(up / 3600, 1) if up else None,
            "temp_c": float(temp[1]) if temp else None, "power_ok": throttled in ("0x0", ""),
            "disk_used_pct": round(100 * disk.used / disk.total)}


def git(*args):
    return subprocess.run(["git", *AUTHOR, "-C", str(ROOT), *args], check=True, capture_output=True, text=True).stdout


def main(dry):
    now = datetime.now(timezone.utc)
    status = {"updated": now.isoformat(timespec="seconds"), "health": health(),
              "jobs": [job_status(j, now) for j in JOBS]}
    if dry:
        print(json.dumps(status, indent=1))
        return
    git("pull", "--rebase", "-q")
    old = json.loads(OUT.read_text()) if OUT.exists() else {}
    state = lambda s: [(j["name"], j["ok"], j["late"]) for j in s.get("jobs", [])] + [s.get("health", {}).get("power_ok")]
    stale = not old or now - datetime.fromisoformat(old["updated"]) >= HEARTBEAT - timedelta(minutes=5)
    if state(old) == state(status) and not stale:
        print("no change")
        return
    OUT.write_text(json.dumps(status, indent=1) + "\n")
    git("add", str(OUT))
    git("commit", "-q", "-m", "Pi status")
    git("push", "-q")
    print("published")


def selftest():
    assert summarize(["x", "0 new post(s)"]) == (True, "0 new posts")
    assert summarize(["1 new ride(s)", ""]) == (True, "1 new ride")
    ml = ["2026-12-11T03:03:46.459Z ok: 33 events, 10 books (betmgm,fanduel), 0 arbs; closest 102.79% NBA x",
          "[marketline] the-odds-api NFL: 452 credits remaining"]
    assert summarize(ml) == (True, "33 events, 10 books, 0 arbs")
    assert summarize(["0 new post(s)", "Traceback (most recent call last):", "  File \"/home/u/x.py\"", "OSError: boom"]) == (False, "last run failed")
    assert summarize([]) == (False, "no runs yet")
    print("ok")


if __name__ == "__main__":
    if "--test" in sys.argv:
        selftest()
    else:
        main("--dry" in sys.argv)
