"""The General Manager's end-of-day briefing.

The figures come from the applications and the run's log (sim/facts.py); one LLM call turns them into a
short text for Victor. A figure in the text that is not in the facts means the model made it up: it gets
one chance to correct that, and otherwise Victor gets the plain list, written by this program.

    briefings/<date>.json   {"date", "facts": {…}, "text": "markdown", "written_by": "gm-assistant" | "program"}
    briefings/<date>.md     the text alone
"""
import json
import os
import re

from agents.agent import one_answer
from agents.prompts import BRIEFING
from apps.common import personas
from llm import AgentLog, make_client
from sim import OUT
from sim.facts import day_facts, read_log

USER, GM = "gm-assistant", "victor-hale"      # the proxy does not inspect USER: it reads the compliance log


def write(bus, use_llm=True):
    facts = with_names(day_facts(bus, read_log(os.path.join(OUT, "runner.jsonl"))))
    text = _ask(bus, facts) if use_llm else None
    briefing = {"date": bus.date, "facts": facts, "text": text or plain(facts),
                "written_by": USER if text else "program"}
    folder = os.path.join(OUT, "briefings")
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, f"{bus.date}.json"), "w") as f:
        json.dump(briefing, f, indent=2)
    with open(os.path.join(folder, f"{bus.date}.md"), "w") as f:
        f.write(f"# Briefing, {facts['day']}\n\n{briefing['text']}\n")
    bus.event("briefing", to=GM, text=briefing["text"], written_by=briefing["written_by"])
    bus.memory.remember(GM, bus.date, "18:30", "End-of-day briefing", re.sub(r"#+ ", "", briefing["text"]))
    return briefing


def with_names(facts):
    """The same facts with people's names in place of their staff ids."""
    text = json.dumps(facts)
    for pid, p in personas().items():
        text = text.replace(f'"{pid}"', f'"{p["name"]}"')
    return json.loads(text)


def _ask(bus, facts):
    system, ask = BRIEFING + json.dumps(facts, indent=1), "Write today's briefing."
    for _ in range(2):
        labels = {"role": "Assistant to the GM", "org": "vxc-motors", "kind": "briefing", "sim_date": bus.date}
        client, session = make_client(USER, dept="Management", **labels)
        text, error = one_answer(client, AgentLog(USER, session, dept="Management", **labels), system, ask)
        if error:
            return None
        bus.calls += 1
        invented = unsupported_numbers(text, facts) + ["dollars"] * ("$" in text)   # the books are in pounds
        if text and not invented:
            return text
        ask = ("Write today's briefing. An earlier draft used figures that are not in the facts: "
               + ", ".join(invented) + ". Use only figures from the facts.")
    return None


def _numbers(text):
    return re.findall(r"\d+(?:,\d{3})*(?:\.\d+)?", text)


def unsupported_numbers(text, facts):
    """Figures in the text that are neither in the facts (exact, or rounded to a whole number) nor the
    length of one of their lists."""
    known = {float(n.replace(",", "")) for n in _numbers(json.dumps(facts))} | _list_lengths(facts)
    known |= {float(int(k + 0.5)) for k in known}
    return [n for n in _numbers(text) if float(n.replace(",", "")) not in known]


def _list_lengths(v):
    if isinstance(v, dict):
        return set().union(*map(_list_lengths, v.values())) if v else set()
    if isinstance(v, list):
        return {float(len(v))}.union(*map(_list_lengths, v))
    return set()


def plain(facts):
    """The briefing without a model: the same headings, the facts as they are."""
    agents, business = facts["agents"], facts["business"]

    def bullets(items):
        return "\n".join(f"- {i}" for i in items) or "Nothing."

    def label(key):
        return key.replace("_", " ").capitalize()

    figures = [f"{label(k)}: {v:,}" for part in (business, facts["bmw"]) for k, v in part.items()
               if isinstance(v, (int, float)) and not isinstance(v, bool)]
    pending = [", ".join(f"{label(k)}: {v}" for k, v in a.items() if v is not None) if isinstance(a, dict) else str(a)
               for a in business.get("approvals_pending") or []]
    return "\n\n".join([
        f"## The day in one line\n{agents['tasks']} tasks, {agents['emails']} emails, {agents['chats']} chat messages, "
        f"{len(agents['stopped_by_compliance'])} conversations stopped by compliance.",
        "## Figures\n" + bullets(figures),
        "## Needs your decision\n" + bullets(pending),
        "## Watch\n" + bullets(f"{b['who']}: {b['doing']} ({b['topic']})" for b in agents["stopped_by_compliance"]),
        "## Tomorrow\n" + bullets(facts["left_for_tomorrow"])])
