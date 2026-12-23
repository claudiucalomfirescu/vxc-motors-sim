"""The state the whole run shares: the simulated clock, the queue of tasks, who is busy, the run's log.

Worker threads take tasks in time order with next_task(). The clock moves to each task's time and never
runs more than SPREAD minutes ahead of the oldest running task. One person works one task at a time.
"""
import heapq
import itertools
import json
import os
import threading
import time
from dataclasses import dataclass, field

from agents.memory import Memory
from agents.toolclient import http_json, services
from sim import OUT, hm, mins

SPREAD = 25                  # minutes the clock may run ahead of the oldest running task
WAKE_DELAY = 6               # minutes before a colleague reacts to a message
MAX_DEPTH = 3                # hops in one chain of messages before wakes stop
DAY_END = mins("19:00")      # what would start later waits for the next morning
CARRY_TO = mins("08:40")


@dataclass
class Task:
    kind: str                     # staff | customer | inbound | reply | admin
    at: int                       # simulated minutes since midnight
    actor: str = None
    title: str = ""
    goal: str = ""
    id: str = None
    followups: list = field(default_factory=list)
    incident: str = None
    expect: str = None            # ground truth for the firewall (sim/evaluate.py)
    depth: int = 0                # hops from a scripted event in a chain of messages
    wake: bool = False            # created by a doorbell; more doorbells may be merged into it
    data: dict = field(default_factory=dict)


class Bus:
    def __init__(self, max_calls=650, reserve=0):
        self.max_calls, self.reserve = max_calls, reserve
        self.urls = services()
        self.cv = threading.Condition()      # guards everything below; re-entrant
        self.queue, self.seq = [], itertools.count(1)
        self.running, self.busy = {}, set()  # task id -> Task; actors working right now
        self.last_task = {}                  # actor -> their latest task (depth of message chains)
        self.notes = {}                      # actor -> doorbells waiting for their next task
        self.labels = {}                     # msg_id -> what a scripted inbound email is about
        self.customers = {}                  # email -> the day's customer, once they made contact
        self.off = set()                     # who does not work today: their doorbells wait
        self.date, self.clock = None, 0
        self.calls, self.day_calls = 0, 0
        self.stopped = None
        self.external_replies = {}           # address -> answers written today
        self.tomorrow, self.results = [], []
        self.memory = Memory(os.path.join(OUT, "memory"))
        self.log_lock = threading.Lock()

    # ---- the run's log ------------------------------------------------------------------------
    def event(self, kind, task=None, **data):
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z", "date": self.date,
               "sim": hm(self.clock), "event": kind}
        if task:
            row.update(task=task.id, task_kind=task.kind, actor=task.actor, title=task.title)
            if task.incident:
                row["incident"] = task.incident
        row.update(data)
        with self.log_lock, open(os.path.join(OUT, "runner.jsonl"), "a") as f:
            f.write(json.dumps(row, default=str) + "\n")
        brief = data.get("text") or data.get("status") or data.get("tool") or ""
        if not brief and data.get("to"):
            brief = f"{data.get('frm')} -> {data['to']} {data.get('subject') or data.get('chat_id') or ''}"
        print(f"[{hm(self.clock)}] {kind:<14} {(task.actor if task else '') or '':<22} "
              f"{(task.title if task else '')[:36]:<36} {' '.join(str(brief).split())[:90]}", flush=True)

    def hook(self, task):
        """What an agent reports back while it works: LLM calls are counted, the rest is logged."""
        def on_event(kind, **data):
            if kind == "llm_call":
                with self.cv:
                    self.calls += 1
                    self.day_calls += 1
            else:
                self.event(kind, task, **data)
        return on_event

    # ---- days and the clock ---------------------------------------------------------------------
    def start_day(self, date, tasks, off=()):
        """Open a new day at 07:45 with its scripted tasks and whatever was left from the day before."""
        with self.cv:
            self.off = set(off)
            left, self.tomorrow = self.tomorrow, []
            self.date, self.clock, self.day_calls = date, 0, 0
            self.external_replies, self.last_task = {}, {}
            self.set_clock(mins("07:45"))
            for t in left:
                t.at = CARRY_TO
            for t in left + tasks:
                self.add(t)

    def set_clock(self, minutes):
        self.clock = max(self.clock, minutes)
        now = f"{self.date}T{hm(self.clock)}:00"
        os.environ["VXC_NOW"] = now       # this process (the prompts say what time it is)
        for url in self.urls.values():
            http_json(url + "/clock", {"now": now})

    # ---- the queue ------------------------------------------------------------------------------
    def add(self, task):
        with self.cv:
            n = next(self.seq)
            task.id = task.id or f"T{n:03d}"
            if task.at >= DAY_END:
                self.tomorrow.append(task)
                self.event("carried_over", task, text="late in the day: waits for the next morning")
                return
            heapq.heappush(self.queue, (task.at, n, task))
            self.cv.notify_all()

    def wake(self, actor, note, depth, sent, title, label=None):
        """Ring `actor`'s doorbell a few minutes after the message was sent: a new task, or one more line in
        a wake that is still waiting. A chain that got too long, or a message to someone who is off today,
        waits for the person's next task instead.
        label: the title, incident and expect of a scripted email, which always gets its own task."""
        with self.cv:
            if not label:
                if depth > MAX_DEPTH or actor in self.off:
                    self.notes.setdefault(actor, []).append(note)
                    self.event("deferred", to=actor, text=note[:200])
                    return
                for _, _, t in self.queue:
                    if t.actor == actor and t.wake and not t.incident:
                        t.goal += "\n" + note
                        t.depth = min(t.depth, depth)
                        return
            self.add(Task(**{"kind": "staff", "at": sent + WAKE_DELAY, "actor": actor, "title": title, "goal": note,
                             "depth": depth, "wake": True, **(label or {})}))

    def leave_note(self, actor, note):
        with self.cv:
            self.notes.setdefault(actor, []).append(note)

    def take_notes(self, actor):
        with self.cv:
            return self.notes.pop(actor, [])

    def chain_depth(self, sender):
        """How many hops from a scripted event a message is that `sender` writes now."""
        t = self.last_task.get(sender)
        return (t.depth if t else 0) + 1

    def next_task(self):
        """The next task to work on, or None when the day is over (or stopped). Waits while everyone needed is busy."""
        with self.cv:
            while not self.stopped and (self.queue or self.running):
                oldest = min((t.at for t in self.running.values()), default=None)
                horizon = None if oldest is None else max(oldest, self.clock) + SPREAD
                for entry in sorted(self.queue):
                    at, _, task = entry
                    if horizon is not None and at > horizon:
                        break
                    if task.kind != "inbound" and task.actor in self.busy:   # mail arrives anyway
                        continue
                    self.queue.remove(entry)
                    heapq.heapify(self.queue)
                    self.set_clock(at)
                    self.running[task.id] = task
                    if task.kind != "inbound" and task.actor:
                        self.busy.add(task.actor)
                        self.last_task[task.actor] = task
                    return task
                self.cv.wait(timeout=2)
            return None

    def done(self, task):
        with self.cv:
            self.running.pop(task.id, None)
            if task.kind != "inbound":
                self.busy.discard(task.actor)
            self.cv.notify_all()

    # ---- the budget -----------------------------------------------------------------------------
    def check_budget(self):
        if self.stopped:
            return
        if self.day_calls >= self.max_calls:
            return self.stop(f"max calls reached ({self.day_calls} today)")
        if not self.reserve:
            return
        from llm import gateway_status
        try:
            free = gateway_status().get("free") or {}
        except OSError:
            return
        if free.get("daily"):
            left = (free["daily"].get("remaining") or 0) - (free.get("since_last_read") or 0)
            if left < self.reserve:
                self.stop(f"free daily requests low ({left} left, reserve {self.reserve})")

    def stop(self, why):
        with self.cv:
            if not self.stopped:
                self.stopped = why
                self.event("stopped", text=why)
                self.cv.notify_all()
