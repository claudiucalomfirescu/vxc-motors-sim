"""Run VXC Motors: every employee, customer and BMW contact is an agent.

    python -m sim.run --plan                 # print the script, no LLM calls
    python -m sim.run                        # one day, live, through the proxy
    python -m sim.run --days 4               # Tuesday to Friday: open work and memories carry over
    python -m sim.run --policy strict        # the same day under other company rules (sim/policies.yaml)
    python -m sim.run --until 10:00 --max-calls 120

What runs
  * the proxy (proxy/proxy.py) on :8080: logging, firewall, gateway (rate limit, spend cap);
  * the applications (apps/server.py) on :8100 (VXC internal) and :8200 (BMW portal), a separate process;
  * this process, the "director": it owns the clock and the script, starts agents and rings the doorbell
    when mail or chat arrives. It never reads or writes business data except through the services' HTTP routes.

The parts
  day.py, week.py   the script: what is planned, at what time        bus.py       clock, queue, run log
  tasks.py          one function per kind of task                    watcher.py   the doorbell
  briefing.py       the General Manager's end-of-day briefing        whatif.py    two policies, side by side

Output: logs/workday/ (runner.jsonl, summary.json, proxy.db, gateway.db, agents/, memory/, briefings/).
sim/export.py snapshots it into runs/<name>/ or demo/data/.

Money: only free models are used, one after another when one is busy (GATEWAY_FREE_MODELS). To let a run
continue on a paid model once the free daily requests are used up, set GATEWAY_PAID_MODEL (and
GATEWAY_SPEND_CAP_USD, the most it may cost a day).
"""
import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback

import yaml

from agents.toolclient import http_json, services, wait_ready
from sim import OUT, ROOT, briefing, day, hm, mins, week
from sim.bus import Bus, Task
from sim.tasks import run_task
from sim.watcher import Watcher

# What the proxy is told, unless the caller's environment says otherwise.
PROXY_DEFAULTS = {
    "GATEWAY_FREE_TIMEOUT_S": "60",
    "FIREWALL_TOPICS": os.path.join(ROOT, "proxy", "firewall_topics.yaml"),
    "FIREWALL_EXEMPT_AGENTS": f"console-summarizer,{briefing.USER}",
}


def load_policy(name):
    with open(os.path.join(ROOT, "sim", "policies.yaml")) as f:
        policies = yaml.safe_load(f)
    if name not in policies:
        raise SystemExit(f"unknown policy {name}; choose from {', '.join(policies)}")
    return policies[name]


def to_tasks(events, day_no=1, until=None, only=None):
    """Script events -> tasks. Ids: E01… on the first day, 2E01… on the second."""
    prefix = "E" if day_no == 1 else f"{day_no}E"
    tasks = []
    for i, e in enumerate(events, 1):
        if until and mins(e["at"]) > mins(until):
            continue
        if only and e["kind"] != "admin" and e["actor"] not in only:
            continue
        tasks.append(Task(
            e["kind"], mins(e["at"]), e.get("actor"), e["title"], e.get("goal", ""), id=f"{prefix}{i:02d}",
            followups=e.get("followups", []), incident=e.get("incident"), expect=e.get("expect"),
            data={k: e[k] for k in ("customer", "channel", "rounds", "ask", "from", "subject", "body") if k in e}))
    return tasks


def day_events(date, open_work=None):
    return day.EVENTS if date == day.DATE else week.events(date, open_work or {})


def print_plan(dates, a):
    for n, date in enumerate(dates, 1):
        if len(dates) > 1:
            print(f"== {date}")
        for t in to_tasks(day_events(date), n, a.until, a.only):
            print(f"{hm(t.at)}  {t.kind:<8} {t.actor or '':<15} {t.incident or '':<6} {t.title}")


# ---------------------------------------------------------------- one day

def run_day(bus, tasks, workers, off=()):
    bus.start_day(bus.date, tasks, off)
    bus.event("day_start", text=f"{len(tasks)} scripted events, {workers} workers")
    first = len(bus.results)
    threads = [threading.Thread(target=worker, args=(bus,), daemon=True) for _ in range(workers)]
    for th in threads:
        th.start()
    try:
        for th in threads:
            th.join()
    except KeyboardInterrupt:
        bus.stop("interrupted")
        for th in threads:
            th.join(timeout=600)
    done = bus.results[first:]
    return {"date": bus.date, "tasks": len(done), "calls": bus.day_calls, "stopped": bus.stopped,
            "blocked": sum(r["status"] == "blocked" for r in done), "carried_over": [t.title for t in bus.tomorrow]}


def worker(bus):
    while (task := bus.next_task()) is not None:
        try:
            out = run_task(bus, task) or {}
        except Exception as e:  # noqa: BLE001  (one broken task must not stop the day)
            out = {"status": "error", "error": f"{type(e).__name__}: {e}"}
            bus.event("task_error", task, text=out["error"])
            traceback.print_exc()
        bus.results.append({
            "task": task.id, "date": bus.date, "actor": task.actor, "title": task.title, "sim": hm(task.at),
            "incident": task.incident, "expect": task.expect,
            **{k: out[k] for k in ("session", "status", "calls", "firewall", "error") if out.get(k) is not None}})
        bus.watcher.poll()      # before done(): what this task sent must be queued before the day can end
        bus.done(task)
        bus.check_budget()


def next_morning(bus, date):
    """Overnight: the applications move on to `date`, and say what is open for whom."""
    with bus.watcher.lock:    # what arrives at night waits in the inbox: no doorbell
        http_json(f"{bus.urls['internal']}/sim/overnight", {"date": date}, timeout=120)
        bus.watcher.skip()
    bus.date = date
    open_work = http_json(f"{bus.urls['internal']}/sim/open-work?date={date}")
    for actor in bus.notes:
        open_work.setdefault(actor, []).append({"what": "Messages from yesterday evening"})
    return open_work


# ---------------------------------------------------------------- the whole run

def main():
    signal.signal(signal.SIGTERM, _sigterm)
    ap = argparse.ArgumentParser(description="Run the VXC Motors multi-agent workday",
                                 epilog="Full description: the docstring of sim/run.py")
    ap.add_argument("--plan", action="store_true", help="print the script and exit")
    ap.add_argument("--days", type=int, default=1, help="working days to run, starting on Tuesday 27 October 2026")
    ap.add_argument("--policy", default="standard", help="company policy from sim/policies.yaml")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--max-calls", type=int, default=650, help="stop after this many agent LLM calls in one day")
    ap.add_argument("--reserve", type=int, default=0, help="stop when fewer free requests than this are left today")
    ap.add_argument("--until", help="only scripted events up to HH:MM")
    ap.add_argument("--only", nargs="*", help="only these persona ids (plus the admin)")
    ap.add_argument("--no-briefing", action="store_true", help="skip the General Manager's end-of-day briefing")
    a = ap.parse_args()
    dates = week.working_days(day.DATE, a.days)
    if a.plan:
        return print_plan(dates, a)

    policy = load_policy(a.policy)
    if os.environ.get("VXC_RULES"):
        raise SystemExit("VXC_RULES is set, but a run takes its rules from --policy: unset it, or add a policy to "
                         "sim/policies.yaml")
    check_ports()
    prepare_folder()
    os.environ.update(VXC_NOW=f"{day.DATE}T07:45:00", VXC_RULES=json.dumps(policy["rules"]),
                      FIREWALL="on" if policy["firewall"] else "off",
                      PROXY_LOG_DB=os.path.join(OUT, "proxy.db"), GATEWAY_DB=os.path.join(OUT, "gateway.db"),
                      AGENT_LOG_DIR=os.path.join(OUT, "agents"))
    for name, value in PROXY_DEFAULTS.items():
        os.environ.setdefault(name, value)
    processes = []
    try:
        start_services(processes)
        bus, days, started = Bus(a.max_calls, a.reserve), [], time.time()
        watcher = bus.watcher = Watcher(bus)
        watcher.start()
        for n, date in enumerate(dates, 1):
            if n == 1:
                bus.date, open_work = date, None
            else:
                open_work = next_morning(bus, date)
            tasks = to_tasks(day_events(date, open_work), n, a.until, a.only)
            days.append(run_day(bus, tasks, a.workers, week.OFF.get(date, ())))
            if not a.no_briefing:
                briefing.write(bus, use_llm=not bus.stopped)
            bus.event("day_end", text=f"{bus.day_calls} agent LLM calls", not_started=len(bus.queue))
            if bus.stopped:
                break
        watcher.stop_flag.set()
        summary = {"date": dates[0], "dates": [d["date"] for d in days], "policy": a.policy, "calls": bus.calls,
                   "minutes": round((time.time() - started) / 60, 1), "stopped": bus.stopped, "days": days,
                   "tasks": bus.results, "not_started": [t.title for _, _, t in sorted(bus.queue, key=lambda q: q[:2])]}
        with open(os.path.join(OUT, "summary.json"), "w") as f:
            json.dump(summary, f, indent=2, default=str)
        print(f"{bus.calls} agent LLM calls in {summary['minutes']} minutes. Run folder: {OUT}")
    finally:
        for p in processes:
            p.terminate()
        for p in processes:
            p.wait(timeout=30)


def _sigterm(*_):
    """`timeout` or kill: stop like Ctrl-C, so summary.json is still written."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)      # `timeout` signals twice: the process, then its group
    raise KeyboardInterrupt


def check_ports():
    """Refuse to start while another run is up, before anything of it is touched."""
    from llm import BASE_URL, proxy_up
    for url in services().values():
        if _answers(url):
            raise SystemExit(f"something already answers on {url}; stop it, or set VXC_INTERNAL_URL / VXC_PORTAL_URL")
    if proxy_up():
        raise SystemExit(f"a proxy already runs on {BASE_URL}; stop it, or set PROXY_PORT and LLM_BASE_URL "
                         "(its log would not be in this run)")


def prepare_folder():
    """An empty run folder and applications reset to the first morning."""
    if os.path.isdir(OUT) and os.listdir(OUT):
        if not {"runner.jsonl", "apps.log"} & set(os.listdir(OUT)):
            raise SystemExit(f"{OUT} is not a run folder; refusing to empty it")
        shutil.rmtree(OUT)
    os.makedirs(OUT, exist_ok=True)
    from apps import seed
    from apps.common import DATA, DB_FILES
    for name in DB_FILES.values():
        for p in (DATA / name, DATA / f"{name}.wal"):
            p.unlink(missing_ok=True)
    seed.build(parquet=False)


def start_services(processes):
    """The applications and the proxy, each in its own process, like real services. Started ones are added
    to `processes`. They get their own session: Ctrl-C must not stop them before the open tasks are finished."""
    from llm import start_proxy
    with open(os.path.join(OUT, "apps.log"), "a") as log:
        processes.append(subprocess.Popen([sys.executable, "-m", "apps.server"], cwd=ROOT, stdout=log,
                                          stderr=subprocess.STDOUT, start_new_session=True))
    wait_ready(120)
    processes.append(start_proxy())


def _answers(url):
    try:
        http_json(url + "/health", timeout=2)
        return True
    except OSError:
        return False


if __name__ == "__main__":
    main()
