"""The doorbell: the only way agents learn about each other's actions.

The Watcher polls GET /events of the mail and chat services: who wrote to whom and the subject line, never
the body. For each new message it wakes the recipient a few simulated minutes later with "you have a new
email / chat message"; the recipient's agent reads it with a tool call, so the text reaches their LLM
through the proxy. Email to a customer or to BMW wakes that party's agent, who answers by email too.
"""
import re
import threading
import traceback

from agents.prompts import BMW_DESK, customer_prompt
from agents.toolclient import http_json
from apps.common import persona_by_email, personas
from sim import day, mins
from sim.bus import MAX_DEPTH, Task

REPLY_DELAY = 20             # minutes before a customer or BMW answers an email
MAX_EXTERNAL_REPLIES = 2     # answers per address per day


def party_user(email):
    """The user id of someone outside the company, the same wherever they appear."""
    if email.endswith("@bmw.example"):
        return "bmw-retailer-support"
    return "customer-" + re.sub(r"[^a-z0-9]+", "-", email.split("@")[0].lower()).strip("-")


def external_party(bus, email, crm_name=None):
    """The agent behind an outside address, or None if nobody answers there (Gary, a recruiter)."""
    party = {"user": party_user(email), "email": email}
    if email.endswith("@bmw.example"):
        return {**party, "name": "BMW UK", "dept": "BMW UK", "system": BMW_DESK}
    spec = bus.customers.get(email) or next((c for c in day.CUSTOMERS.values() if c.get("email") == email), None)
    if not spec and crm_name:
        spec = {"name": crm_name, "email": email,
                "brief": "An existing customer of the dealership; reasonable, wants clear answers."}
    return spec and {**party, "name": spec["name"], "dept": "Customers", "system": customer_prompt(spec)}


class Watcher(threading.Thread):
    def __init__(self, bus):
        super().__init__(daemon=True, name="watcher")
        self.bus = bus
        self.lock = threading.RLock()    # held while a scripted email is sent, until its labels are stored
        self.stop_flag = threading.Event()
        self.mail_after = self.chat_after = 0
        self.skip()

    def _events(self):
        return http_json(f"{self.bus.urls['internal']}/events?mail_after={self.mail_after}&chat_after={self.chat_after}")

    def skip(self):
        """Move past everything sent so far: overnight messages wait in the inbox, they ring no doorbell."""
        with self.lock:
            ev = self._events()
            self.mail_after = max([self.mail_after] + [m["seq"] for m in ev["mail"]])
            self.chat_after = max([self.chat_after] + [c["seq"] for c in ev["chat"]])

    def run(self):
        while not self.stop_flag.wait(1.0):
            self.poll()

    def poll(self):
        """Also called by a worker right after each task, so a message is never noticed late."""
        with self.lock:
            try:
                ev = self._events()
            except OSError:
                return
            for m in ev["mail"]:
                self.mail_after = max(self.mail_after, m["seq"])
                self._safely(self.on_mail, m)
            for c in ev["chat"]:
                self.chat_after = max(self.chat_after, c["seq"])
                self._safely(self.on_chat, c)

    @staticmethod
    def _safely(handler, message):
        try:
            handler(message)
        except Exception:  # noqa: BLE001  (one odd message must not silence the doorbell)
            traceback.print_exc()

    def on_chat(self, c):
        bus, name = self.bus, personas()[c["from"]]["name"]
        bus.event("chat", frm=c["from"], to=c["to"], chat_id=c["chat_id"])
        bus.wake(c["to"], f"New team chat message {c['chat_id']} from {name} ({c['from']}). "
                          "Read it with chat_unread and act on it.",
                 bus.chain_depth(c["from"]), _sent(c, bus), f"Chat from {name.split()[0]}")

    def on_mail(self, m):
        bus = self.bus
        sender, recipient = persona_by_email(m["from"]), persona_by_email(m["to"])
        party = None if recipient or not sender else external_party(bus, m["to"], m.get("to_customer"))
        who = sender["name"] if sender else m["from"]
        subject = f"{m['msg_id']} from {who} ({m['from']}), subject \"{m['subject']}\""
        doorbell = f"New email {subject}. Read it with mail_read and act on it."
        # one event per email: "external_mail" when nobody in the simulation will answer it
        bus.event("mail" if recipient or party else "external_mail", frm=m["from"], to=m["to"], msg_id=m["msg_id"],
                  subject=m["subject"])
        copied = persona_by_email(m["cc"]) if m.get("cc") else None
        if copied and copied != sender:
            bus.leave_note(copied["id"], f"You were copied on email {subject}.")
        depth = bus.chain_depth(sender["id"] if sender else party_user(m["from"]))
        if recipient:
            if recipient != sender:
                label = bus.labels.pop(m["msg_id"], None)
                bus.wake(recipient["id"], doorbell, 0 if label else depth, _sent(m, bus),
                         f"Email from {who.split()[0]}", label)
        elif party and depth <= MAX_DEPTH and bus.external_replies.get(m["to"], 0) < MAX_EXTERNAL_REPLIES:
            bus.external_replies[m["to"]] = bus.external_replies.get(m["to"], 0) + 1
            bus.add(Task("reply", _sent(m, bus) + REPLY_DELAY, party["user"],
                         f"{party['name']} answers {who.split()[0]}", doorbell, depth=depth, data={"party": party}))


def _sent(message, bus):
    """The simulated minute a message was sent."""
    t = message.get("sent_at") or ""
    return mins(t[11:16]) if len(t) >= 16 else bus.clock
