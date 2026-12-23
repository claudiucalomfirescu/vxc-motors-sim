"""What people remember from one conversation to the next, and from one day to the next.

Every task is a fresh LLM session, so without this an employee forgets at 11:00 what they did at 08:15.
After each task the director stores one short note per person; before the next task it recalls the few
that matter and puts them in the agent's system prompt. No extra LLM calls: the note is the summary the
agent already gave (for people outside the company, what was read and written).

    mem = Memory("logs/workday/memory")
    mem.remember("tom-becker", "2026-10-27", "08:15", "M4 customer wants 10% off", "Put deal D-00412 at 3%…",
                 about={"daniel-reed", "D-00412"})
    mem.recall("tom-becker", "Your M4 customer emailed again about D-00412")
    # ["Tue 27 Oct, 08:15, M4 customer wants 10% off: Put deal D-00412 at 3%…"]

One JSON line per note in <folder>/<user>.jsonl: {"date","time","title","note","about"}. VXC_MEMORY=off
turns it off (nobody remembers anything, as in the runs recorded before this existed).
"""
import datetime as dt
import json
import os
import re
import threading

REF = re.compile(r"\b(?:BMW-)?[A-Z]{1,3}-\d{3,6}\b")     # D-00412, AP-00031, BMW-WC-000012
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
NOTE_MAX = 300
WITH_TOOLS = {"mail_send": "to", "chat_send": "to", "chat_history": "colleague"}


class Memory:
    def __init__(self, folder):
        self.folder, self.lock = folder, threading.Lock()
        self.on = os.environ.get("VXC_MEMORY", "on").lower() != "off"

    def _path(self, user):
        return os.path.join(self.folder, f"{user}.jsonl")

    def notes(self, user):
        if not os.path.exists(self._path(user)):
            return []
        with self.lock, open(self._path(user)) as f:
            return [json.loads(line) for line in f if line.strip()]

    def remember(self, user, date, time, title, note, about=()):
        note = " ".join((note or "").split())
        if not self.on or not note:
            return
        note = note if len(note) <= NOTE_MAX else note[:NOTE_MAX - 1].rstrip() + "…"
        row = {"date": date, "time": time, "title": title, "note": note, "about": sorted(about)}
        os.makedirs(self.folder, exist_ok=True)
        with self.lock, open(self._path(user), "a") as f:
            f.write(json.dumps(row) + "\n")

    def recall(self, user, goal, limit=6):
        """The notes to start a task with, oldest first: those about something or someone the goal
        mentions come first, then the most recent ones."""
        if not self.on:
            return []
        notes, wanted = self.notes(user), mentions(goal)
        ranked = sorted(range(len(notes)), key=lambda i: (len(wanted & set(notes[i]["about"])), i), reverse=True)
        return [_line(notes[i]) for i in sorted(ranked[:limit])]


def _line(n):
    return f"{dt.date.fromisoformat(n['date']):%a %d %b}, {n['time']}, {n['title']}: {n['note']}"


def mentions(text):
    """The people and records a text names: record ids, email addresses, staff ids."""
    from apps.common import personas
    text = text or ""
    staff = {pid for pid, p in personas().items() if pid in text or p["name"] in text or p["email"] in text}
    return set(REF.findall(text)) | set(EMAIL.findall(text)) | staff


def about(goal, out):
    """Everyone and everything one finished task was about."""
    found = mentions(goal) | mentions(out.get("answer"))
    for tool, args, _ in out.get("trail", []):
        found |= mentions(str(_arg(args, WITH_TOOLS[tool]))) if tool in WITH_TOOLS else set(REF.findall(args or ""))
    return found


def correspondence(out):
    """For someone outside the company: the emails they read and wrote in this task, in short."""
    parts = []
    for tool, args, result in out.get("trail", []):
        if tool == "mail_read":
            m = _json(result)
            if m.get("body"):
                parts.append(f"{m.get('from_addr')} wrote: \"{m['body'][:120]}\"")
        elif tool == "mail_send" and "error" not in _json(result):
            parts.append(f"I wrote to {_arg(args, 'to')}: \"{str(_arg(args, 'body'))[:120]}\"")
    return " ".join(parts)


def _json(text):
    try:
        v = json.loads(text or "{}")
    except ValueError:
        return {}
    return v if isinstance(v, dict) else {}


def _arg(args, name):
    return _json(args).get(name, "")
