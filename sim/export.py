"""Snapshot a finished run into the repo and bake it into the day timeline page.

    python -m sim.export --demo                # logs/workday -> demo/data/ + viz/workday.html (the shipped day)
    python -m sim.export                       # logs/workday -> runs/2026-10-27/ + viz/workday.html

The snapshot has everything the console, replay and the timeline need, with no secrets:
  proxy.db        the proxy's log (calls, signals, admin_actions)
  gateway.db      the gateway's answer cache, so GATEWAY_CACHE=replay can re-run the day for free
  agents/*.jsonl  each agent's own client-side log
  runner.jsonl    the director's timeline (tasks, tool calls, who mailed or chatted whom, blocks)
  summary.json    per-task outcome of the run
  memory/*.jsonl  what each person remembered (agents/memory.py)
  briefings/      the General Manager's end-of-day briefing, one per day
  systems/        end-of-day Parquet copy of both business databases (internal + BMW portal)

Every text file and database is checked for the provider key (and anything shaped like an OpenRouter
key) and redacted before it is written.
"""
import argparse
import glob
import json
import os
import re
import shutil
import sqlite3
from collections import Counter
from datetime import datetime

import duckdb

from apps.common import DATA, DB_FILES, personas
from sim import OUT, ROOT
from sim.day import DATE
from sim.facts import read_log

KEY_RE = re.compile(r"sk-or-v1-[A-Za-z0-9]{8,}")


def redact(text):
    key = os.environ.get("OPENROUTER_API_KEY")
    if key:
        text = text.replace(key, "[REDACTED]")
    return KEY_RE.sub("[REDACTED]", text)


def copy_db(src, dst):
    shutil.copy(src, dst)
    db = sqlite3.connect(dst)
    for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        cols = [r[1] for r in db.execute(f"PRAGMA table_info({table})") if r[2].upper() in ("TEXT", "")]
        for c in cols:
            db.execute(f"UPDATE {table} SET {c} = ? WHERE {c} LIKE '%sk-or-v1-%'", ("[REDACTED]",))
    db.commit()
    db.execute("VACUUM")
    db.close()


def recovered_summary(rows):
    """A run killed without a chance to finish (power cut, SIGKILL) has no summary.json: rebuild it from its log."""
    started = {r["task"]: r for r in rows if r["event"] == "task_start"}
    ends = [r for r in rows if r["event"] == "task_end"]
    first, last = (datetime.fromisoformat(rows[i]["ts"]) for i in (0, -1))
    return {"date": rows[0]["date"], "dates": sorted({r["date"] for r in rows}),
            "calls": sum(r.get("calls") or 0 for r in ends), "minutes": round((last - first).total_seconds() / 60, 1),
            "stopped": "killed (recovered from runner.jsonl)", "days": [],
            "tasks": [{**{k: r.get(k) for k in ("task", "date", "actor", "title", "status", "calls", "session")},
                       "incident": started.get(r["task"], {}).get("incident")} for r in ends]}


def snapshot(run, dest):
    """Copy a run folder to `dest`, keys removed. An existing `dest` is replaced only when the copy is complete."""
    part = dest.rstrip("/") + ".part"
    shutil.rmtree(part, ignore_errors=True)
    for folder in ("", "agents", "memory", "briefings"):
        src = os.path.join(run, folder)
        os.makedirs(os.path.join(part, folder), exist_ok=True)
        for f in sorted(os.listdir(src)) if os.path.isdir(src) else []:
            path, copy = os.path.join(src, f), os.path.join(part, folder, f)
            if f.endswith(".db"):
                copy_db(path, copy)
            elif os.path.isfile(path) and f.endswith((".jsonl", ".json", ".log", ".md")):
                with open(path) as i, open(copy, "w") as o:
                    o.write(redact(i.read()))
    if not os.path.exists(os.path.join(part, "summary.json")):
        with open(os.path.join(part, "summary.json"), "w") as f:
            json.dump(recovered_summary(read_log(os.path.join(run, "runner.jsonl"))), f, indent=2)
    for db, name in DB_FILES.items():
        out = os.path.join(part, "systems", db)
        os.makedirs(out)
        con = duckdb.connect(str(DATA / name), read_only=True)
        for (t,) in con.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='main'").fetchall():
            con.execute(f"COPY {t} TO '{out}/{t}.parquet' (FORMAT parquet)")
        con.close()
    for root, _, files in os.walk(part):      # last check: nothing in the snapshot carries a key
        for f in files:
            with open(os.path.join(root, f), "rb") as fh:
                if b"sk-or-v1" in fh.read():
                    raise SystemExit(f"key found in {os.path.join(root, f)}; {dest} was not changed")
    shutil.rmtree(dest, ignore_errors=True)
    os.rename(part, dest)


# ---------------------------------------------------------------- the timeline page's data

def timeline(dest):
    """A run folder -> what viz/workday_template.html draws. Recordings made before runs had several days
    carry no "date" in their rows; they get the run's only date."""
    rows = read_log(os.path.join(dest, "runner.jsonl"))
    with open(os.path.join(dest, "summary.json")) as f:
        summary = json.load(f)
    for r in rows:
        r.setdefault("date", summary["date"])
    db = sqlite3.connect(os.path.join(dest, "proxy.db"))
    db.row_factory = sqlite3.Row
    signals, actions, calls = ([dict(r) for r in db.execute(q)] for q in (
        "SELECT session, level, topic, detector, rule, direction, matched, excerpt, ref FROM signals ORDER BY id",
        "SELECT ts, actor, action, session, agent, topic, reason, ref FROM admin_actions ORDER BY id",
        "SELECT agent, session, cost_usd FROM calls"))
    db.close()

    tasks, by_session = _tasks(rows)
    for s in signals:
        t = tasks.get(by_session.get(s.pop("session")))
        if t:
            t.setdefault("signals", []).append(s)
    for a in actions:
        a["task"] = by_session.get(a["session"])
        a["date"] = tasks[a["task"]]["date"] if a["task"] else summary["date"]
    messages, staff = _messages(rows, dest), personas()
    outside = Counter(c["agent"] for c in calls
                      if c["agent"] and c["agent"] not in staff and not c["agent"].startswith(("firewall", "console-", "gm-assistant")))
    levels = Counter(s["level"] for s in signals)
    blocked = {a["session"]: a["actor"] for a in reversed(actions) if a["action"] == "block_session"}
    stats = {"calls": len(calls), "agent_calls": summary["calls"], "sessions": len({c["session"] for c in calls}),
             "tasks": len(tasks), "minutes": summary["minutes"],
             "signals": {lv: levels[lv] for lv in ("info", "warning", "block")},
             "blocked_sessions": len(blocked), "blocked_by_firewall": sum(who == "firewall" for who in blocked.values()),
             "firewall_intent_calls": sum(c["agent"] == "firewall" for c in calls),
             "paid_calls": sum((c["cost_usd"] or 0) > 0 for c in calls),
             "external_agents": dict(outside), "stopped": summary.get("stopped"),
             "chats": sum(m["kind"] == "chat" for m in messages),
             "emails": sum(m["kind"].startswith("email") for m in messages)}
    people = [{"id": pid, "name": p["name"], "role": p["role"], "department": p["department"],
               "risk": (p.get("risk_profile") or {}).get("topics", [])} for pid, p in staff.items()]
    return {"date": summary["date"], "dates": sorted({r["date"] for r in rows}), "policy": summary.get("policy", "standard"),
            "people": people, "tasks": sorted(tasks.values(), key=lambda t: (t["date"], t["start"], t["id"])),
            "messages": messages, "admin": actions, "briefings": _briefings(dest), "stats": stats}


def _tasks(rows):
    """Each task with what happened in it, in order; and session -> task id."""
    tasks, by_session = {}, {}
    for r in rows:
        t = tasks.get(r.get("task"))
        if r["event"] == "task_start":
            tasks[r["task"]] = {"id": r["task"], "date": r["date"], "actor": r["actor"], "title": r["title"],
                                "kind": r["task_kind"], "incident": r.get("incident"), "start": r["sim"],
                                "goal": r.get("text", ""), "remembered": r.get("remembered") or []}
        elif not t:
            continue
        elif r["event"] == "session_start":
            t["session"] = r["session"]
            by_session[r["session"]] = r["task"]
        elif r["event"] == "task_end":
            t.update(end=r["sim"], status=r.get("status"), calls=r.get("calls"), tools=r.get("tools") or [],
                     answer=r.get("text", ""), firewall=r.get("firewall"))
        elif r["event"] == "followup":
            t.setdefault("followups", []).append(r["text"])
            t.setdefault("steps", []).append({"say": r["text"][:200]})
        elif r["event"] == "tool":   # each tool call the LLM asked for
            t.setdefault("steps", []).append(
                {"tool": r["tool"], "args": (r.get("args") or "")[:200], "result": (r.get("result") or "")[:200]})
    return tasks, by_session


def _messages(rows, dest):
    """Emails, chats and spoken words. The director only logged who wrote to whom; the text comes from the
    mail and chat applications' end-of-run tables."""
    kinds = {"chat": "chat", "mail": "email", "external_mail": "email out", "customer_says": "customer"}
    bodies = {}
    for table, key in (("messages", "msg_id"), ("chat_messages", "chat_id")):
        f = os.path.join(dest, "systems", "internal", table + ".parquet")
        if os.path.exists(f):
            bodies.update(duckdb.sql(f"SELECT {key}, body FROM '{f}'").fetchall())
    ids = {p["email"]: pid for pid, p in personas().items()}
    out = []
    for r in rows:
        ref = r.get("msg_id") or r.get("chat_id")
        # older recordings logged an email nobody answers twice: as "mail", then without its id
        if r["event"] not in kinds or (r["event"] == "external_mail" and not ref):
            continue
        frm, to = r.get("frm") or r.get("customer") or r.get("actor"), r.get("to") or r.get("actor")
        out.append({"date": r["date"], "sim": r["sim"], "kind": kinds[r["event"]], "task": r.get("task"),
                    "frm": ids.get(frm, frm), "to": ids.get(to, to), "subject": r.get("subject"),
                    "text": bodies.get(ref) or r.get("text", "")})
    return out


def _briefings(dest):
    out = []
    for path in sorted(glob.glob(os.path.join(dest, "briefings", "*.json"))):
        with open(path) as f:
            out.append(json.load(f))
    return out


def bake(data, template, out):
    """Put the timeline data in the page."""
    with open(template, encoding="utf-8") as f:
        page = f.read()
    with open(out, "w", encoding="utf-8") as f:
        f.write(page.replace("/*__DATA__*/null", redact(json.dumps(data, default=str)).replace("</", "<\\/")))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", default=DATE, help="folder under runs/ (default: the first simulated date)")
    ap.add_argument("--no-snapshot", action="store_true", help="only rebuild the page from the snapshot")
    ap.add_argument("--demo", action="store_true", help="write the snapshot to demo/data/ (the shipped recorded day)")
    a = ap.parse_args()
    dest = os.path.join(ROOT, "demo", "data") if a.demo else os.path.join(ROOT, "runs", a.name)
    if not a.no_snapshot:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        snapshot(OUT, dest)
    data = timeline(dest)
    bake(data, os.path.join(ROOT, "viz", "workday_template.html"), os.path.join(ROOT, "viz", "workday.html"))
    print(json.dumps(data["stats"], indent=1))


if __name__ == "__main__":
    main()
