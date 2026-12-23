"""The firewall: decides what happens to each chat completion, and remembers which sessions are closed.

    inspect_request(...)    what the agent is about to send, in two parts: the person's own words, and the
                            text the agent is reading (tool results)
    inspect_response(...)   what the LLM answered: its text, and its tool calls

Each returns a Decision: a level (None, info, warning, block) and the findings behind it. Four layers look at
a text, cheapest first; the highest level wins:
  1. keyword           one regex of an `any:` rule                                  policy.py
  2. intent_heuristic  several ideas in one text, an `all:` rule                    policy.py
  3. intent_llm        the judge, asked only about text a rule flagged              judge.py
  4. grounding         "the manager approved it" against the records (optional)     grounding.py
Then two rules about sessions:
  escalation   `warnings_to_block` warnings on one topic close the session
  received     text the agent only reads is flagged but never closes the session (unless a `hard` rule that
               does not mask says so): the firewall stops whoever does the forbidden thing, not whoever reads it

A blocked request is not forwarded. The caller gets an ordinary chat completion saying the session is closed
(block_completion), and so does every later request of that session until an administrator reopens it.
Secrets matched by `mask:` rules are replaced before anything is forwarded, judged or logged (mask).

Configuration (environment variables):
  FIREWALL_TOPICS     policy file              (default: proxy/firewall_topics.yaml)
  FIREWALL_INTENT     auto|heuristic|off       (default: auto = ask the judge; the others = rules only)
The proxy's own switches (FIREWALL, FIREWALL_ADMIN_TOKEN...) are listed in proxy.py.
"""
import os
import sqlite3
import sys
import threading
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field

from grounding import ground
from judge import Judge
from logstore import now
from messages import answer_parts, evidence, map_text, new_text, turn_of
from policy import RANK, Policy, excerpt, top

SIGNAL_COLUMNS = ("level", "topic", "detector", "rule", "matched", "rationale", "confidence", "excerpt")


def new_ref():
    return "FW-" + uuid.uuid4().hex[:8].upper()


@dataclass
class Decision:
    direction: str               # request | response
    session: str
    agent: str
    user: str
    turn: int
    hits: list = field(default_factory=list)
    level: str = None
    topic: str = None
    ref: str = None              # FW-XXXXXXXX on a block
    actions: list = field(default_factory=list)  # admin_actions rows to write

    @property
    def blocked(self):
        return self.level == "block"

    @property
    def warned(self):
        """Topics with a warning that counts towards closing the session: not for text the agent only read."""
        return {h["topic"] for h in self.hits if h["level"] == "warning" and not h.get("received")}


class Firewall:
    def __init__(self, store, llm=None, policy=None, intent_mode=None):
        """store: LogStore. llm(messages) -> answer text or None: the judge's way to a model."""
        self.store, self.policy = store, policy or Policy.load()
        self.intent_mode = (intent_mode or os.environ.get("FIREWALL_INTENT", "auto")).lower()
        self.judge = Judge(self.policy, None if self.intent_mode in ("off", "heuristic") else llm)
        self.lock = threading.Lock()
        self.blocked = self._restore()   # session -> {"topic", "ref", "ts", "agent", "user"}
        self.warnings = Counter()        # (session, topic) -> warnings so far
        self.stats = Counter()

    def _restore(self):
        """Closed sessions, replayed from admin_actions, so restarting the proxy does not reopen them."""
        closed = {}
        try:
            rows = self.store.query("SELECT session, user, agent, action, topic, ref, ts FROM admin_actions "
                                    "WHERE action IN ('block_session', 'unblock_session') ORDER BY id")
        except sqlite3.Error as e:
            print(f"closed sessions not restored, the log cannot be read: {e}", file=sys.stderr, flush=True)
            rows = []
        for r in rows:
            closed.pop(r["session"], None)
            if r["action"] == "block_session":
                closed[r["session"]] = {k: r[k] for k in ("topic", "ref", "ts", "agent", "user")}
        return closed

    # ---- detection ------------------------------------------------------------------------------
    def mask(self, body):
        """A request or a response with every secret the policy masks replaced, older turns included (agents
        resend the whole conversation on every turn)."""
        return map_text(body, self.policy.mask)

    def _inspect(self, text, source):
        """Findings in one piece of text. source: request, received, response or action (see judge.AUTHORS)."""
        text, hits = self.policy.scan(text)
        if not hits:
            return hits
        level = top(h["level"] for h in hits)
        # Not worth a judge call: a block nobody may lower, a secret that is masked by now when nothing else is
        # wrong with the text, and a passing mention in an ordinary answer.
        serious = [h for h in hits if h["level"] != "info"]
        settled = any(h["hard"] and h["level"] == "block" for h in hits) or (serious and all(h["hard"] and h["mask"] for h in serious))
        if not settled and not (source == "response" and level == "info"):
            self.judge.review(text, hits, source)
        if source == "received":
            for h in hits:
                h["received"] = True
                if h["level"] == "block" and (h["mask"] or not h["hard"]):
                    h["level"] = "warning"
                    h["rationale"] = " ".join(filter(None, [
                        "lowered from block: received text (a tool result), not the person's own words.", h.get("rationale")]))
        return hits

    def inspect_request(self, agent, session, req, user=None):
        """Call before forwarding. A closed session stays closed."""
        d = Decision("request", session, agent, user, turn_of(req))
        own, received = new_text(req)
        held = self.blocked.get(session)
        if held:
            d.level, d.topic, d.ref = "block", held["topic"], held["ref"]
            d.hits = [{"topic": held["topic"], "rule": "session-blocked", "level": "block", "detector": "session",
                       "rationale": f"session blocked earlier ({held['ref']})", "excerpt": excerpt(self.policy.mask(own or received))}]
            self.stats["block"] += 1
            return d
        return self._decide(d, self._inspect(own, "request") + self._inspect(received, "received"))

    def inspect_response(self, agent, session, req, resp, user=None, asked=None):
        """Call before the caller sees the answer. asked: the decision on the request it answers. An answer
        that repeats the question's words is not a second warning."""
        d = Decision("response", session, agent, user, turn_of(req))
        text, actions = answer_parts(resp)
        return self._decide(d, self._inspect(text, "response") + self._inspect(actions, "action")
                            + ground("\n".join((text, actions)), *evidence(req), self.policy.grounding),
                            counted=asked.warned if asked else frozenset())

    def _decide(self, d, hits, counted=frozenset()):
        """The level of a set of findings, and what follows from it."""
        d.hits = hits
        with self.lock:
            for topic in d.warned - counted:
                self.warnings[d.session, topic] += 1
                n = self.warnings[d.session, topic]
                if n >= self.policy.warnings_to_block:
                    hits.append({"topic": topic, "rule": "warnings-to-block", "level": "block", "detector": "escalation",
                                 "rationale": f"{n} warnings on {topic} in this session"})
            self.stats.update(h["level"] for h in hits)
            if not hits:
                return d
            # a rule names the topic more reliably than the judge
            worst = max(hits, key=lambda h: (RANK[h["level"]], h["detector"] != "intent_llm"))
            d.level, d.topic = worst["level"], worst["topic"]
            if d.blocked:
                d.ref = new_ref()
                self.blocked[d.session] = {"topic": d.topic, "ref": d.ref, "ts": now(), "agent": d.agent, "user": d.user}
        if d.blocked:
            d.actions.append({"action": "block_session", "topic": d.topic,
                              "reason": "; ".join(f"{h['detector']}:{h['rule']}" for h in hits if h["level"] == "block")})
            if d.direction == "response":
                d.actions.append({"action": "replace_response", "topic": d.topic,
                                  "reason": "LLM answer withheld; agent received the block message"})
        return d

    def commit(self, d, call_id=None, signals=True):
        """Write the decision down, now that its call has a row to point at. signals=False (logging is off)
        keeps only the block itself, which holds no conversation text."""
        base = {"ts": now(), "session": d.session, "user": d.user, "agent": d.agent, "call_id": call_id}
        for h in d.hits if signals else ():
            self.store.insert("signals", base | {"turn": d.turn, "direction": d.direction}
                              | {c: h.get(c) for c in SIGNAL_COLUMNS} | {"ref": d.ref if h["level"] == "block" else None})
        for a in d.actions:
            self.store.insert("admin_actions", base | {"actor": "firewall", "ref": d.ref} | a)

    # ---- enforcement ----------------------------------------------------------------------------
    def block_completion(self, req, d):
        """An ordinary chat completion carrying the block message, so the agent's SDK reads it like any other."""
        return {"id": "gen-" + uuid.uuid4().hex[:24], "object": "chat.completion", "created": int(time.time()), "model": req.get("model"),
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": self.policy.block_message(d.topic, d.ref)}}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}

    # ---- administrator --------------------------------------------------------------------------
    def admin(self, action, session, actor, reason=None):
        """An administrator closes or reopens a session by hand, or leaves a note."""
        with self.lock:
            held = self.blocked.get(session) or {}
            row = {"ts": now(), "actor": actor or "admin", "action": action, "session": session, "user": held.get("user"),
                   "agent": held.get("agent"), "topic": held.get("topic"), "reason": reason, "ref": held.get("ref")}
            if action == "block_session":
                row |= {"topic": "manual", "ref": new_ref()}
                self.blocked[session] = {k: row[k] for k in ("topic", "ref", "ts", "agent", "user")}
            elif action == "unblock_session":
                self.blocked.pop(session, None)
                for key in [k for k in self.warnings if k[0] == session]:
                    del self.warnings[key]
            elif action != "note":
                raise ValueError(f"unknown action {action}")
        return row | {"id": self.store.insert("admin_actions", row)}

    def status(self):
        return {"intent_mode": self.intent_mode, "judge": self.judge.ask is not None,
                "topics": {tid: {"title": t["title"], "rules": len(t["rules"])} for tid, t in self.policy.topics.items()},
                "blocked_sessions": self.blocked, "counters": dict(self.stats + self.judge.stats)}
