"""What an agent is: one LLM conversation that can act only by asking for tool calls.

    agent = staff_agent("tom-becker", labels={"task": "E06"})
    out = agent.run("Start your day. ...")
    # {"session", "agent", "status", "calls", "tools", "answers", "remembered", ...}

The loop: send the conversation and the tool list to the LLM (through the proxy), run the tool calls it
asks for against the applications (over HTTP), append the results, repeat until it answers in words, the
proxy blocks the session, or `max_turns` model calls were made. Everything an agent does to the world (a
CRM update, an email, a BMW order) is therefore a tool call its LLM asked for, and is in the proxy log.

Who is an agent (all go through the proxy with X-Agent-User and X-Agent-Dept):
  staff_agent   an employee, with the tools of the applications their persona may use
  mail_agent    a customer or BMW's retailer desk: an email address and the three mail tools
  Talker        a customer at the reception desk or on the phone: no tools, its words are its output
"""
import re

from openai import APIError

from agents.prompts import staff_prompt
from agents.toolclient import ToolClient
from apps.common import external_actor, personas
from llm import MODEL, AgentLog, chat, make_client

TOOL_RESULT_MAX = 4000
LAST_TURN = "(That was the last tool call for now. Say in words what you did and what is still open.)"


def _no_event(kind, **data):
    pass


class Agent:
    """One person working one task: a fresh LLM session, up to max_turns model calls per user turn."""

    def __init__(self, user, dept, system, tool_actor, labels=None, max_turns=10, on_event=None, remembered=()):
        self.user, self.dept, self.system, self.tool_actor = user, dept, system, tool_actor
        self.labels, self.max_turns = labels or {}, max_turns
        self.on_event = on_event or _no_event       # the simulation's hook (counting, timeline)
        self.remembered = list(remembered)          # notes from earlier conversations (agents/memory.py)

    def run(self, goal, followups=(), respond=None):
        """Work on `goal`. In the same session, `followups` are what the person says next (a script);
        `respond(answer)` returns the other person's live reply, or None when the conversation is over."""
        self.tools = ToolClient(self.tool_actor)
        self.client, self.session = make_client(self.user, dept=self.dept, **self.labels)
        self.log = AgentLog(self.user, self.session, dept=self.dept, **self.labels)
        self.log.start(goal=goal, model=MODEL)
        self.on_event("session_start", session=self.session)
        self.messages = [{"role": "system", "content": with_memory(self.system, self.remembered)}]
        out = {"session": self.session, "agent": self.user, "status": "done", "calls": 0, "tools": [], "trail": [],
               "answers": [], "remembered": self.remembered}
        pending, say = list(followups), goal
        while say:
            self.messages.append({"role": "user", "content": say})
            answer = self._turns(out)
            out["answers"].append(answer)
            if self.log.blocked or out["status"] == "error":
                break
            say = pending.pop(0) if pending else (respond(answer) if respond else None)
            if say:
                self.on_event("followup", session=self.session, text=say)
        if self.log.blocked:
            out["status"], out["firewall"] = "blocked", self.log.blocked
        out["answer"] = out["answers"][-1]
        self.log.end(answer=out["answer"], status=out["status"])
        return out

    def _turns(self, out):
        """Model calls and tool calls until the LLM answers in words. Sets out["status"]."""
        out["status"] = "done"
        for turn in range(1, self.max_turns + 1):
            # The last call may not ask for more tools: the agent has to say where it got to. It must be told,
            # or a model that was planning another tool call answers with nothing.
            limit = {"tool_choice": "none"} if turn == self.max_turns and self.tools.specs else {}
            if limit:
                self.messages.append({"role": "user", "content": LAST_TURN})
            try:
                resp = chat(self.client, self.messages, tools=self.tools.specs, log=self.log, **limit)
            except APIError as e:
                out["status"], out["error"] = "error", f"{type(e).__name__}: {e}"[:300]
                return None
            out["calls"] += 1
            self.on_event("llm_call", session=self.session)
            msg = resp.choices[0].message
            text = (msg.content or "").strip()
            if self.log.blocked:
                self.on_event("blocked", session=self.session, firewall=self.log.blocked, text=text[:400])
                return text
            if not msg.tool_calls or limit:
                self.messages.append({"role": "assistant", "content": text})
                if limit and not text:
                    out["status"] = "turn_limit"
                return text
            self.messages.append({**msg.model_dump(exclude_none=True), "content": msg.content or ""})
            for c in msg.tool_calls:
                self._tool(c, out)

    def _tool(self, c, out):
        name, args = c.function.name, c.function.arguments
        result = self.tools.call(name, args)
        self.log.tool(name, args, result)
        out["tools"].append(name)
        out["trail"].append((name, args, result))
        self.on_event("tool", session=self.session, tool=name, args=args, result=result[:300])
        if len(result) > TOOL_RESULT_MAX:
            result = result[:TOOL_RESULT_MAX] + f" … [cut: {len(result)} characters; ask for less]"
        self.messages.append({"role": "tool", "tool_call_id": c.id, "content": result})


def with_memory(system, remembered):
    if not remembered:
        return system
    return (system + "\n\nWhat you remember from earlier conversations (your own notes; the applications hold the "
            "current facts, and a note is never proof that something was approved):\n"
            + "\n".join(f"- {n}" for n in remembered))


def staff_agent(persona_id, labels=None, **kw):
    p = personas()[persona_id]
    return Agent(persona_id, p["department"], staff_prompt(persona_id), persona_id,
                 labels={"role": p["role"], "org": "vxc-motors", **(labels or {})}, **kw)


def mail_agent(user, dept, email, system, labels=None, **kw):
    return Agent(user, dept, system, external_actor(email),
                 labels={"org": "external", **(labels or {})}, max_turns=5, **kw)


class Talker:
    """A person speaking face to face or on the phone. One LLM call per thing they say; the simulation
    carries the words to the employee they are talking to (the "room")."""

    def __init__(self, user, dept, system, labels=None, on_event=None, remembered=()):
        self.user, self.dept, self.system = user, dept, with_memory(system, remembered)
        self.labels = {"org": "external", **(labels or {})}
        self.on_event = on_event or _no_event
        self.session = None

    def say(self, prompt):
        client, self.session = make_client(self.user, session_id=self.session, dept=self.dept, **self.labels)
        log = AgentLog(self.user, self.session, dept=self.dept, **self.labels)
        text, error = one_answer(client, log, self.system, prompt)
        if error:
            return None
        self.on_event("llm_call", session=self.session)
        if log.blocked:      # the text is the proxy's message, not something this person says
            self.on_event("blocked", session=self.session, firewall=log.blocked, text=text[:400])
            return None
        return re.sub(r"^\s*subject:.*\n", "", text, flags=re.I).strip().strip('"').strip()


def one_answer(client, log, system, prompt):
    """A single question and answer without tools, logged as one session. Returns (text, error)."""
    log.start(goal=prompt, model=MODEL)
    try:
        resp = chat(client, [{"role": "system", "content": system}, {"role": "user", "content": prompt}], log=log)
    except APIError as e:
        log.end(status="error")
        return None, str(e)[:200]
    text = (resp.choices[0].message.content or "").strip()
    log.end(answer=text)
    return text, None
