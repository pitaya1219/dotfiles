#!/usr/bin/env python3
"""Collection window for the digest, kept in the team's timezone.

    open [YYYY-MM-DD|Nd]   -> shell assignments for START/END of this run
    commit <END_UNIX>      -> record END as where the next run starts

Without an argument the window starts where the last committed run ended, so
a Monday run covers the weekend and a missed day is picked up by the next one.
With no state yet, or a state older than MAX_GAP_DAYS, it falls back to the
previous business day, which keeps a machine that was off for a month from
asking for a month of Slack in one run.

An explicit argument is an ad-hoc look-back and is reported as such
(COMMIT=0), so the caller leaves the state alone and the daily chain is not
moved by a manual run.
"""

import json
import os
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TEAM_TZ = ZoneInfo("Asia/Tokyo")
SATURDAY = 5
MAX_GAP_DAYS = 14
STATE_FILE = os.path.join(
    os.environ.get("DIGEST_HOME", os.path.expanduser("~/.config/elec-team-activity-digest")),
    "state.json",
)


def previous_business_day_midnight(now):
    day = now.date() - timedelta(days=1)
    while day.weekday() >= SATURDAY:
        day -= timedelta(days=1)
    return datetime(day.year, day.month, day.day, tzinfo=TEAM_TZ)


def business_days_back_midnight(now, count):
    day = now.date()
    for _ in range(count):
        day -= timedelta(days=1)
        while day.weekday() >= SATURDAY:
            day -= timedelta(days=1)
    return datetime(day.year, day.month, day.day, tzinfo=TEAM_TZ)


def read_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f).get("last_end_unix")
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def open_window(arg):
    now = datetime.now(TEAM_TZ)
    arg = (arg or "").strip()
    commit = 0
    if arg.endswith("d") and arg[:-1].isdigit():
        start = business_days_back_midnight(now, int(arg[:-1]))
    elif arg:
        try:
            d = datetime.strptime(arg, "%Y-%m-%d").date()
        except ValueError:
            raise SystemExit(f"window: cannot read {arg!r}. Expected nothing, YYYY-MM-DD, or Nd.")
        start = datetime(d.year, d.month, d.day, tzinfo=TEAM_TZ)
    else:
        commit = 1
        last = read_state()
        floor = now - timedelta(days=MAX_GAP_DAYS)
        if last and datetime.fromtimestamp(last, TEAM_TZ) > floor:
            start = datetime.fromtimestamp(last, TEAM_TZ)
        else:
            start = previous_business_day_midnight(now)

    utc = ZoneInfo("UTC")
    print(f"START_UNIX={int(start.timestamp())}")
    print(f"START_UTC={start.astimezone(utc).strftime('%Y-%m-%dT%H:%M:%SZ')}")
    print(f"START_JST='{start.strftime('%Y-%m-%d %H:%M')}'")
    print(f"END_UNIX={int(now.timestamp())}")
    print(f"END_UTC={now.astimezone(utc).strftime('%Y-%m-%dT%H:%M:%SZ')}")
    print(f"END_JST='{now.strftime('%Y-%m-%d %H:%M')}'")
    print(f"RUN_DATE={now.strftime('%Y-%m-%d')}")
    print(f"COMMIT={commit}")


def commit(end_unix):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"last_end_unix": int(end_unix)}, f)
    os.replace(tmp, STATE_FILE)


def main(argv):
    if len(argv) < 2:
        raise SystemExit(__doc__)
    if argv[1] == "open":
        open_window(argv[2] if len(argv) > 2 else None)
    elif argv[1] == "commit" and len(argv) > 2:
        commit(argv[2])
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
