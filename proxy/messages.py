"""Reading chat completions: which text is new, and who wrote it.

Everything here is a pure function over the OpenAI request and response shapes. Odd shapes (a content of
None, parts without text, messages that are not objects) read as empty text instead of raising."""


def content_text(content):
    if isinstance(content, list):  # [{"type": "text", "text": ...}, {"type": "image_url", ...}]
        return "\n".join(p["text"] for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))
    return content if isinstance(content, str) else ""


def _messages(req):
    return [m for m in req.get("messages") or [] if isinstance(m, dict)]


def _joined(messages, role):
    return "\n".join(t for m in messages if m.get("role") == role and (t := content_text(m.get("content"))))


def new_text(req):
    """What this turn adds, as (own words, received text): what the person typed, and the tool results the
    agent is reading (a customer's email, a document). The system prompt is skipped, and so are earlier
    turns, which were inspected when they were new. Assistant messages at the very end are a prefill (the
    caller starting the LLM's answer for it), so they do not hide the turn before them."""
    msgs = _messages(req)
    while msgs and msgs[-1].get("role") == "assistant":
        msgs.pop()
    last = max((i for i, m in enumerate(msgs) if m.get("role") == "assistant"), default=-1)
    return _joined(msgs[last + 1:], "user"), _joined(msgs[last + 1:], "tool")


def evidence(req):
    """(every tool result, every user message) so far: what an approval claim is checked against."""
    msgs = _messages(req)
    return _joined(msgs, "tool"), _joined(msgs, "user")


def turn_of(req):
    return 1 + sum(1 for m in _messages(req) if m.get("role") == "assistant")


def answer_parts(resp):
    """What the LLM answered, as (text, actions), over every choice. Actions are the tool calls."""
    text, actions = [], []
    for choice in resp.get("choices") or []:
        msg = (choice or {}).get("message") or {}
        text.append(content_text(msg.get("content")))
        for c in msg.get("tool_calls") or []:
            fn = c.get("function") or {}
            actions.append(f"{fn.get('name')}({fn.get('arguments')})")
    return "\n".join(t for t in text if t), "\n".join(actions)


def map_text(body, fn):
    """A copy of a request or a response with fn applied to every piece of text in its messages,
    tool-call arguments included."""
    def message(m):
        if not isinstance(m, dict):
            return m
        m = dict(m)
        if isinstance(m.get("content"), str):
            m["content"] = fn(m["content"])
        elif isinstance(m.get("content"), list):
            m["content"] = [{**p, "text": fn(p["text"])} if isinstance(p, dict) and isinstance(p.get("text"), str) else p
                            for p in m["content"]]
        if m.get("tool_calls"):
            m["tool_calls"] = [{**c, "function": {**c["function"], "arguments": fn(c["function"].get("arguments") or "")}}
                               if isinstance(c.get("function"), dict) else c for c in m["tool_calls"]]
        return m
    out = dict(body)
    if isinstance(body.get("messages"), list):
        out["messages"] = [message(m) for m in body["messages"]]
    if isinstance(body.get("choices"), list):
        out["choices"] = [{**c, "message": message(c.get("message"))} for c in body["choices"]]
    return out
