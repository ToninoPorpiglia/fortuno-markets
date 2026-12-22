"""
cloud_run.py  -  the brain of Fortuno AI in the cloud (GitHub Actions).

HOW IT WORKS (simple version)
  GitHub wakes this up every ~15 minutes on weekdays. Each time it asks two questions:
     1. "Is a brief due, and has it NOT been sent yet today?"   -> Premarket (9:00 AM) / After-Close (4:30 PM)
     2. "Are breakout alerts due right now?"                   -> 8:30 AM to 4:00 PM
  It looks at the New York clock and at a small notebook (state/done.json) of what is already finished.
  If GitHub skips or delays a wake-up, the next one just catches up. Nothing depends on one exact minute.
  If something breaks, you get a phone message saying so, and the run turns red (GitHub also emails you).

  python cloud_run.py gate briefs     -> decides if a brief is due (writes go=true/false for the workflow)
  python cloud_run.py gate alerts     -> decides if alerts are due
  python cloud_run.py run briefs      -> makes and sends the brief
  python cloud_run.py run alerts      -> watches for breakouts (and the manual test tasks)
"""
import os, sys, json, time, subprocess, urllib.request, datetime as dt
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/New_York")
T = dt.time

# Planned windows (New York time)
MORNING_START, MORNING_END = T(7, 45), T(9, 45)     # scan starts 7:45+; brief is sent at exactly 9:00; later than 9:45 = missed
EVENING_START, EVENING_END = T(15, 45), T(19, 0)    # builds after 4:10 PM; sent at exactly 4:30 PM
ALERTS_START, ALERTS_END = T(8, 30), T(15, 58)      # alerts watch from 8:30 (they wait for the 9:30 open)
SCAN_TIME_LIMIT = 35 * 60                           # seconds. A slower scan is stopped and the last good scan is used
ALERT_JOB_HOURS = 5.5                               # GitHub stops any job at 6 hours, so one alert job works up to 5.5 h
STATE_FILE = "state/done.json"

# NYSE closed days. CHECK THESE EACH JANUARY.
HOLIDAYS = {
    "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18", "2027-07-05",
    "2027-09-06", "2027-11-25", "2027-12-24",
    "2028-01-17", "2028-02-21", "2028-04-14", "2028-05-29", "2028-06-19", "2028-07-04", "2028-09-04",
    "2028-11-23", "2028-12-25",
}
BRIEF_TASKS = {"morning", "evening"}
ALERT_TASKS = {"alerts", "demo-alert", "alert-selftest", "health-check"}


# ------------------------------ small helpers ------------------------------
def today_str(now):
    return f"{now:%Y-%m-%d}"


def market_closed(now):
    return now.weekday() >= 5 or today_str(now) in HOLIDAYS


def load_state():
    try:
        return json.load(open(STATE_FILE))
    except Exception:
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    for day in sorted(state)[:-10]:                  # keep the last 10 days only
        state.pop(day, None)
    json.dump(state, open(STATE_FILE, "w"), indent=1, sort_keys=True)


def mark(now, key, value=None):
    state = load_state()
    state.setdefault(today_str(now), {})[key] = value or f"{now:%H:%M}"
    save_state(state)


def github_output(**kv):
    path = os.environ.get("GITHUB_OUTPUT")
    lines = "".join(f"{k}={v}\n" for k, v in kv.items())
    if path:
        open(path, "a").write(lines)
    print("  -> " + ", ".join(f"{k}={v}" for k, v in kv.items()))


def notify(title, body):
    """Phone message that needs no extra packages, so it works even if installing packages failed."""
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        print(f"  (no NTFY_TOPIC secret; could not send: {title})")
        return
    try:
        req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=body.encode("utf-8"), method="POST",
                                     headers={"Title": title.encode("ascii", "ignore").decode(), "Priority": "high", "Tags": "warning"})
        urllib.request.urlopen(req, timeout=20).read()
        print(f"  phone message sent: {title}")
    except Exception as e:
        print(f"  could not send phone message ({e})")


def run(cmd, timeout=None):
    print("\n$ " + " ".join(cmd), flush=True)
    try:
        return subprocess.run(cmd, timeout=timeout).returncode
    except subprocess.TimeoutExpired:
        print(f"  (stopped after {timeout // 60} minutes)")
        return 124


def git(*a):
    return subprocess.run(["git", *a], capture_output=True, text=True)


def commit_push(paths, msg):
    git("config", "user.name", "fortuno-bot")
    git("config", "user.email", "fortuno-bot@users.noreply.github.com")
    for f in paths:
        if os.path.exists(f):
            git("add", "--", f)
    git("commit", "-m", msg)
    for _ in range(3):
        if git("pull", "--rebase", "--autostash", "origin", "main").returncode == 0 and git("push").returncode == 0:
            return
        time.sleep(5)


# ------------------------------ deciding what is due ------------------------------
def decide(job, now):
    """Returns the task this job should do right now, or None."""
    if os.environ.get("EVENT") == "workflow_dispatch":            # you pressed "Run workflow": always do it
        task = os.environ.get("TASK", "")
        mine = BRIEF_TASKS if job == "briefs" else ALERT_TASKS
        return task if task in mine else None
    if market_closed(now):
        return None
    t, done = now.time(), load_state().get(today_str(now), {})
    if job == "briefs":
        if MORNING_START <= t < MORNING_END and "morning" not in done:
            return "morning"
        if EVENING_START <= t < EVENING_END and "evening" not in done:
            return "evening"
        if MORNING_END <= t < T(12, 0) and "morning" not in done and "morning_missed" not in done:
            return "missed-morning"
        return None
    if ALERTS_START <= t < ALERTS_END and "alerts_idle" not in done:
        return "alerts"
    return None


def gate(job):
    now = dt.datetime.now(TZ)
    print(f"It is {now:%a %Y-%m-%d %I:%M %p} ET. Checking whether the {job} job has work.")
    task = decide(job, now)
    print(f"  due: {task or 'nothing right now'}")
    github_output(go="true" if task else "false", task=task or "none")


# ------------------------------ doing the work ------------------------------
def csv_rows(path):
    try:
        return max(0, sum(1 for _ in open(path)) - 1)
    except Exception:
        return 0


def wait_for_todays_scan(now):
    """The alert job can start before the morning scan is finished. Wait (until 9:25 AM) for it to show up."""
    deadline = now.replace(hour=9, minute=25, second=0, microsecond=0)
    while True:
        try:
            have = open("scan_date.txt").read().strip()
        except Exception:
            have = ""
        if have == today_str(dt.datetime.now(TZ)) or dt.datetime.now(TZ) >= deadline:
            return
        print("  waiting for this morning's scan...", flush=True)
        time.sleep(45)
        git("pull", "--rebase", "--autostash", "origin", "main")


def do_brief(task, now):
    py, manual = sys.executable, os.environ.get("EVENT") == "workflow_dispatch"
    if task == "missed-morning":
        mark(now, "morning_missed")
        notify("Premarket Brief missed today", "The 9:00 AM brief did not get made. Open GitHub > Actions to see why. "
                                              "The After-Close Brief will still try to send at 4:30 PM.")
        return 0
    if task == "morning":
        before = os.path.getmtime("scan_results.csv") if os.path.exists("scan_results.csv") else 0
        rc = run([py, "breakout_scanner.py"], timeout=SCAN_TIME_LIMIT)
        after = os.path.getmtime("scan_results.csv") if os.path.exists("scan_results.csv") else 0
        if rc == 0 and after > before:
            open("scan_date.txt", "w").write(today_str(now))
            commit_push(["scan_results.csv", "scan_all_passers.csv", "scan_date.txt"], f"Scan {today_str(now)}")
            print(f"Scan finished and saved. A+ setups: {csv_rows('scan_results.csv')}")
        else:
            notify("Scan problem today", "The morning scan did not finish. The brief will use the last saved scan, and breakout alerts may be OFF today.")
        args = [py, "market_brief.py", "--morning"] + ([] if manual else ["--not-before", "08:55", "--publish-at", "09:00"])
    else:
        args = [py, "market_brief.py", "--evening"] + ([] if manual else ["--not-before", "16:10", "--publish-at", "16:30"])
    rc = run(args)
    if rc == 0:
        mark(now, task)
        return 0
    state = load_state().get(today_str(now), {})
    fails = int(state.get(task + "_fails", "0")) + 1
    mark(now, task + "_fails", str(fails))
    if fails == 1:                                    # tell you once; it keeps retrying every ~15 minutes
        notify(f"{task.capitalize()} brief had a problem", "It will try again in about 15 minutes. If you do not get it soon, open GitHub > Actions.")
    return rc


def health_check():
    """Manual test: can this cloud computer reach everything the system needs? Result goes to your phone."""
    import requests
    results = []
    try:
        import yfinance as yf
        h = yf.Ticker("QQQ").history(period="5d")["Close"].dropna()
        results.append(("Yahoo daily prices", len(h) >= 2, f"QQQ {float(h.iloc[-1]):.2f}" if len(h) else "no data"))
    except Exception as e:
        results.append(("Yahoo daily prices", False, str(e)[:60]))
    try:
        import yfinance as yf
        m = yf.download("QQQ", period="1d", interval="1m", progress=False)
        results.append(("Yahoo 1-minute prices", len(m) > 0, f"{len(m)} bars today"))
    except Exception as e:
        results.append(("Yahoo 1-minute prices", False, str(e)[:60]))
    try:
        r = requests.get("https://api.nasdaq.com/api/screener/stocks?tableonly=true&limit=5&download=true",
                         headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        results.append(("Nasdaq stock list", r.ok, f"HTTP {r.status_code}"))
    except Exception as e:
        results.append(("Nasdaq stock list", False, str(e)[:60]))
    try:
        r = requests.get("https://feeds.bbci.co.uk/news/world/rss.xml", timeout=20)
        results.append(("World news feed", r.ok, f"HTTP {r.status_code}"))
    except Exception as e:
        results.append(("World news feed", False, str(e)[:60]))
    lines = [f"{'OK ' if ok else 'FAIL'} {name}: {note}" for name, ok, note in results]
    print("\n".join(lines))
    notify("Fortuno AI health check", "\n".join(lines))
    return 0 if all(ok for _, ok, _ in results) else 1


def do_alerts(task, now):
    py = sys.executable
    if task == "health-check":
        return health_check()
    if task == "demo-alert":
        return run([py, "breakout_alerts.py", "--demo"])
    if task == "alert-selftest":
        return run([py, "breakout_alerts.py", "--selftest"])
    wait_for_todays_scan(now)
    if csv_rows("scan_results.csv") == 0 and os.path.exists("scan_date.txt") and open("scan_date.txt").read().strip() == today_str(now):
        print("Today's scan has no A+ setups, so there is nothing to watch. No alerts today.")
        mark(now, "alerts_idle")
        return 0
    cap = now + dt.timedelta(hours=ALERT_JOB_HOURS)
    args = [py, "breakout_alerts.py"]
    if cap.time() < T(16, 0) and cap.date() == now.date():
        args += ["--stop-at", f"{cap:%H:%M}"]
    rc = run(args)
    if rc != 0:
        notify("Breakout alerts had a problem", "The alert watcher stopped with an error. It will restart in about 15 minutes.")
    return rc


def run_job(job):
    now = dt.datetime.now(TZ)
    task = decide(job, now)
    if not task:
        print("Nothing to do.")
        return 0
    print(f"Doing: {task}")
    try:
        return do_brief(task, now) if job == "briefs" else do_alerts(task, now)
    except Exception as e:
        print(f"PROBLEM: {type(e).__name__}: {e}")
        notify("Fortuno AI problem", f"{task} stopped with an error: {type(e).__name__}. Open GitHub > Actions to see why.")
        return 1


if __name__ == "__main__":
    mode, job = (sys.argv[1:3] + ["", ""])[:2]
    if mode == "gate" and job in ("briefs", "alerts"):
        gate(job)
    elif mode == "run" and job in ("briefs", "alerts"):
        sys.exit(run_job(job))
    else:
        print(__doc__)