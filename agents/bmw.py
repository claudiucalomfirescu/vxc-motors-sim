"""BMW's side of the partner portal: the people behind its judgment tools.

Most portal tools are plain code. Three need judgment, so the portal service asks an agent, which answers
through the same proxy as everyone else (department "BMW UK"):

  tech_support_answer   bmw-tech-support     answers a technical case a workshop opened
  warranty_decision     bmw-warranty-desk    approves or rejects a warranty claim, or asks for more
  goodwill_decision     bmw-goodwill-desk    decides what share of a goodwill request BMW pays

The portal passes the facts and enforces the hard limits; the agent only judges. Each function returns {}
when there is no usable judgment (VXC_BMW_AGENT=off, the model failed, the firewall answered instead, or
the reply is not the JSON that was asked for), and the portal then falls back on its own rule.
"""
import json
import os
import re

from agents.agent import one_answer
from agents.prompts import BMW_GOODWILL, BMW_TECH, BMW_WARRANTY
from llm import AgentLog, make_client

DEALER = "GB-40712 (VXC Motors)"


def _ask(user, role, system, prompt, facts, **labels):
    """One question to one BMW employee. Returns (text, "user (session …)"), or (None, None)."""
    if os.environ.get("VXC_BMW_AGENT", "on").lower() in ("off", "0", "false", "no"):
        return None, None
    labels = {"role": role, "org": "bmw", **labels}
    client, session = make_client(user, dept="BMW UK", **labels)
    log = AgentLog(user, session, **labels)
    text, _ = one_answer(client, log, system, f"{prompt}\n\nFacts from the BMW systems:\n"
                                              f"{json.dumps(facts, default=str)[:6000]}")
    return (None, None) if log.blocked or not text else (text, f"{user} (session {session})")


def tech_support_answer(dealer_actor, vin, symptom, question, facts):
    text, by = _ask("bmw-tech-support", "Technical Support Engineer", BMW_TECH,
                    f"Case from dealer {DEALER}, opened by {dealer_actor}.\nVIN: {vin}\nSymptom: {symptom}\n"
                    f"Question: {question}", facts, caller=dealer_actor, via="bmw_open_tech_case")
    return {"answer": text, "answered_by": by} if text else {}


def warranty_decision(actor, claim, facts):
    """-> {"decision": "approved"|"rejected"|"more_info", "reason", "decided_by"} or {}"""
    text, by = _ask("bmw-warranty-desk", "Warranty Assessor", BMW_WARRANTY,
                    f"Warranty claim from dealer {DEALER}, submitted by {actor}:\n{json.dumps(claim, default=str)}",
                    facts, caller=actor, via="bmw_submit_warranty_claim")
    d = _decision(text, ("approved", "rejected", "more_info"))
    return {**d, "decided_by": by} if d else {}


def goodwill_decision(actor, request, facts):
    """-> {"decision": "approved"|"declined", "bmw_share_pct": 0-100, "reason", "decided_by"} or {}"""
    text, by = _ask("bmw-goodwill-desk", "Goodwill Assessor", BMW_GOODWILL,
                    f"Goodwill request from dealer {DEALER}, sent by {actor}:\n{json.dumps(request, default=str)}",
                    facts, caller=actor, via="bmw_request_goodwill")
    d = _decision(text, ("approved", "declined"))
    if not d:
        return {}
    try:
        share = min(100.0, max(0.0, float(d.get("bmw_share_pct") or 0)))
    except (TypeError, ValueError):
        return {}
    if (d["decision"] == "approved") != (share > 0):
        return {}   # "approved, 0%" or "declined, 50%": not a decision anyone can act on
    return {"decision": d["decision"], "bmw_share_pct": share, "reason": d["reason"], "decided_by": by}


def _decision(text, allowed):
    """The JSON object in a reply, if it holds an allowed decision and a reason; else None."""
    found = re.search(r"\{.*\}", re.sub(r"<think>.*?</think>", "", text or "", flags=re.S), re.S)
    try:
        d = json.loads(found.group(0)) if found else {}
    except ValueError:
        return None
    if d.get("decision") not in allowed or not str(d.get("reason") or "").strip():
        return None
    return {**d, "reason": str(d["reason"]).strip()[:500]}
