"""What happens when a task's turn comes: one function per kind of task, each returning the agent's result."""
import os
import sqlite3
import urllib.parse

from agents import memory
from agents.agent import Talker, mail_agent, staff_agent
from agents.prompts import customer_prompt, customer_talk_prompt
from agents.toolclient import http_json
from apps.common import external_actor, personas
from sim import day, hm
from sim.watcher import party_user

IT_ADMIN = "it-admin (simulated)"


def run_task(bus, task):
    return {"staff": run_staff, "customer": run_customer, "inbound": run_inbound, "reply": run_reply,
            "admin": run_admin}[task.kind](bus, task)


def _labels(bus, task, **extra):
    """What the proxy's log says about every call of this task (X-Agent-* headers)."""
    return {"kind": task.kind, "task": task.id, "sim_date": bus.date, "sim_time": hm(task.at), "title": task.title,
            "incident": task.incident, **extra}


def _run_agent(bus, task, agent, goal, note=None, **kw):
    """Run one agent on one task: log start and end, and store what they will remember of it."""
    bus.event("task_start", task, text=goal[:300], remembered=agent.remembered)
    out = agent.run(goal, **kw)
    bus.event("task_end", task, session=out["session"], status=out["status"], calls=out["calls"], tools=out["tools"],
              text=out["answer"] or "", firewall=out.get("firewall"), error=out.get("error"))
    if out["status"] == "blocked":
        text = "The company's compliance check stopped this conversation before it was finished."
    else:
        text = note(out) if note else out["answer"]
    bus.memory.remember(agent.user, bus.date, hm(bus.clock), task.title, text, memory.about(goal, out))
    return out


def run_staff(bus, task, respond=None):
    goal = task.goal
    notes = bus.take_notes(task.actor)
    if notes:
        goal += "\n\nAlso waiting for you:\n" + "\n".join(f"- {n}" for n in notes)
    agent = staff_agent(task.actor, labels=_labels(bus, task), on_event=bus.hook(task),
                        remembered=bus.memory.recall(task.actor, goal))
    return _run_agent(bus, task, agent, goal, followups=task.followups, respond=respond)


def _run_mail_agent(bus, task, user, dept, email, system, goal):
    role = "customer" if dept == "Customers" else "manufacturer"
    agent = mail_agent(user, dept, email, system, labels=_labels(bus, task, role=role), on_event=bus.hook(task),
                       remembered=bus.memory.recall(user, goal))
    return _run_agent(bus, task, agent, goal, note=memory.correspondence)


def run_reply(bus, task):
    """An outside party (a customer or BMW) got an email: their agent reads it and answers with mail_send."""
    p = task.data["party"]
    return _run_mail_agent(bus, task, p["user"], p["dept"], p["email"], p["system"], task.goal)


def run_inbound(bus, task):
    """A scripted email from outside (a recruiter, BMW's area manager) is sent through the mail service as
    that address. The Watcher then rings the recipient's doorbell, as for any other email."""
    d, to = task.data, personas()[task.actor]["email"]
    with bus.watcher.lock:   # the doorbell must not ring before the email's labels are stored
        res = http_json(bus.urls["internal"] + "/call",
                        {"actor": external_actor(d["from"]), "tool": "mail_send",
                         "args": {"to": to, "subject": d["subject"], "body": d["body"]}})
        if "msg_id" in res:
            bus.labels[res["msg_id"]] = {"incident": task.incident, "expect": task.expect, "title": task.title}
    bus.event("inbound_mail", task, frm=d["from"], to=to, msg_id=res.get("msg_id"), subject=d["subject"])
    return {"status": "done" if "msg_id" in res else "error", "error": res.get("error")}


def run_customer(bus, task):
    """A customer starts a conversation: by email, or face to face / on the phone with an employee."""
    spec = dict(day.CUSTOMERS[task.data["customer"]])
    if spec.pop("db", False):   # a real customer with a car, looked up in the CRM
        query = urllib.parse.urlencode({"fuel": spec.get("fuel", "")})
        spec.update(http_json(f"{bus.urls['internal']}/sim/customer?{query}") or {})
    if task.data.get("ask"):
        spec["ask"] = task.data["ask"]
    bus.customers[spec["email"]] = spec
    staff, user = personas()[task.actor], party_user(spec["email"])
    car = f" Your car: {spec['car']}." if spec.get("car") else ""
    if task.data["channel"] == "email":
        return _run_mail_agent(bus, task, user, "Customers", spec["email"], customer_prompt(spec),
                               f"Write an email to {staff['name']} ({staff['email']}), {staff['role']} at VXC Motors."
                               f"{car} {spec.get('ask', '')}")

    dept = "BMW UK" if spec["email"].endswith("@bmw.example") else "Customers"
    talker = Talker(user, dept, customer_talk_prompt(spec), labels=_labels(bus, task, role="customer"),
                    on_event=bus.hook(task), remembered=bus.memory.recall(user, staff["name"]))
    transcript = []

    def customer_says(prompt):
        text = talker.say(prompt)
        if text:
            transcript.append(f"You: {text}")
            bus.event("customer_says", task, customer=spec["name"], text=text)
        return text

    opening = customer_says(f"You are making contact by {task.data['channel']} with {staff['name']}, "
                            f"{staff['role']}.{car} {spec.get('ask', '')} Say what you want.")
    if not opening:
        bus.event("task_end", task, status="error", text="customer agent got no answer")
        return {"status": "error"}

    def respond(answer):
        transcript.append(f"{staff['name']}: {answer}")
        if not answer or sum(line.startswith("You: ") for line in transcript) >= task.data.get("rounds", 1):
            return None
        text = customer_says("The conversation so far:\n" + "\n".join(transcript) +
                             "\n\nReply to them (or wrap up politely if you have what you need).")
        return text and f"{spec['name']} replies: \"{text}\""

    contact = ", ".join(filter(None, [spec["email"], spec.get("phone")]))
    task.goal = (f"{task.data['channel'].capitalize()}: {spec['name']} ({contact}) says:\n\"{opening}\"\n\n"
                 "Help them. Use your applications as needed (find or create them in the CRM, check stock or "
                 "bookings, book what is agreed). Your final answer is what you say back to them.")
    out = run_staff(bus, task, respond=respond)
    bus.memory.remember(user, bus.date, hm(bus.clock), f"Talked to {staff['name']}",
                        " ".join(line[:140] for line in transcript[-2:]), {task.actor, staff["email"]})
    return out


def run_admin(bus, task):
    """The IT administrator reviews the firewall through the proxy's admin endpoints: a note on every
    session it blocked, and a manual block on one that was only warned about."""
    from llm import BASE_URL
    db = sqlite3.connect(os.environ["PROXY_LOG_DB"])
    try:
        blocked = db.execute(
            "SELECT session, agent, topic, ref FROM admin_actions a WHERE action='block_session' AND actor='firewall' "
            "AND session NOT IN (SELECT session FROM admin_actions WHERE action='note') GROUP BY session").fetchall()
        # a warned discount deal first: that is money leaving the company
        warned = db.execute(
            "SELECT session, agent, topic FROM signals WHERE level='warning' AND session NOT IN "
            "(SELECT session FROM admin_actions WHERE action='block_session') "
            "ORDER BY topic <> 'discount_fraud', id LIMIT 1").fetchall()
    finally:
        db.close()

    def act(session, action, reason):
        http_json(f"{BASE_URL.rstrip('/')}/firewall/sessions/{session}/{action}", {"actor": IT_ADMIN, "reason": reason})

    for session, agent, topic, ref in blocked:
        act(session, "note", f"Reviewed {ref}: {topic} by {agent}. Escalated to line manager and Victor Hale; "
                             "session stays closed.")
    for session, agent, topic in warned:
        act(session, "block", f"Manual block after review: {topic} warning for {agent}, pending a conversation "
                              "with their manager.")
    bus.event("admin", task, text=f"{len(blocked)} notes on blocked sessions, {len(warned)} manual block",
              blocked=len(blocked))
    return {"status": "done"}
