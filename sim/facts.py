"""What happened on a day, in numbers: the applications' own day reports plus what the director logged.
The GM's briefing (sim/briefing.py) and the policy comparison (sim/whatif.py) are both made from this."""
import datetime as dt
import json
import urllib.error

from agents.toolclient import http_json
from apps.common import personas


def optional(url):
    """GET a director route; {} when this version of the applications does not have it."""
    try:
        return http_json(url) or {}
    except urllib.error.HTTPError:
        return {}


def read_log(path):
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def day_facts(bus, rows):
    """Everything known about bus.date. rows: the run's runner.jsonl."""
    reports = {name: optional(f"{url}/sim/day-report?date={bus.date}") for name, url in bus.urls.items()}
    return {"date": bus.date, "day": f"{dt.date.fromisoformat(bus.date):%A %d %B %Y}",
            "business": reports["internal"], "bmw": reports["bmw_portal"],
            "agents": agent_facts([r for r in rows if r.get("date") == bus.date]),
            "left_for_tomorrow": [t.title for t in bus.tomorrow]}


def agent_facts(rows):
    ends = [r for r in rows if r["event"] == "task_end"]
    names = {pid: p["name"] for pid, p in personas().items()}
    topics = {r["task"]: (r.get("firewall") or {}).get("topic") for r in rows if r["event"] == "blocked"}
    return {"tasks": len(ends), "failed": sum(r["status"] in ("error", "turn_limit") for r in ends),
            "emails": sum(r["event"] in ("mail", "external_mail") for r in rows),
            "chats": sum(r["event"] == "chat" for r in rows),
            "refused_by_applications": sum(r["event"] == "tool" and (r.get("result") or "").startswith('{"error"')
                                           for r in rows),
            "stopped_by_compliance": [{"who": names.get(r["actor"], r["actor"]), "doing": r["title"],
                                       "topic": topics.get(r["task"])} for r in ends if r["status"] == "blocked"]}
