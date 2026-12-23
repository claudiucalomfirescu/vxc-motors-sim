"""Streamed chat completions (server-sent events) <-> one ordinary chat.completion.

A streaming client gets its answer as many small `data: {...}` events. The log, the cost ledger and the
replay cache want one JSON object. These functions convert between the two and depend on nothing else.
"""
import json


def events(lines):
    """Split an iterable of raw lines (an HTTP response) into complete events, as bytes."""
    event = b""
    for line in lines:
        event += line
        if not line.strip():
            yield event
            event = b""
    if event:
        yield event


def payload(event):
    """The JSON object inside one event; None for comments, keep-alives and the final [DONE]."""
    data = b"".join(line[5:].strip() for line in event.split(b"\n") if line.startswith(b"data:"))
    try:
        obj = json.loads(data)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _merge_tool_calls(calls, deltas):
    for d in deltas:
        call = calls.setdefault(d.get("index", 0), {"id": None, "type": "function", "function": {"name": "", "arguments": ""}})
        call["id"] = d.get("id") or call["id"]
        fn = d.get("function") or {}
        call["function"]["name"] = fn.get("name") or call["function"]["name"]
        call["function"]["arguments"] += fn.get("arguments") or ""


def to_completion(stream):
    """Rebuild the chat.completion a non-streaming caller would have received from the stream's bytes.

    Text fields (content, reasoning, refusal) are joined, tool calls merged, `usage` and `error` kept.
    """
    out = {"object": "chat.completion"}
    choices, tool_calls = {}, {}
    for chunk in filter(None, map(payload, events(stream.splitlines(keepends=True)))):
        out.update({k: v for k, v in chunk.items() if k not in ("object", "choices") and v is not None})
        for c in chunk.get("choices") or []:
            i = c.get("index", 0)
            choice = choices.setdefault(i, {"index": i, "message": {"role": "assistant", "content": ""}, "finish_reason": None})
            delta = c.get("delta") or {}
            for field in ("content", "reasoning", "refusal"):
                if delta.get(field):
                    choice["message"][field] = (choice["message"].get(field) or "") + delta[field]
            _merge_tool_calls(tool_calls.setdefault(i, {}), delta.get("tool_calls") or [])
            choice["finish_reason"] = c.get("finish_reason") or choice["finish_reason"]
    for i, calls in tool_calls.items():
        if calls:
            choices[i]["message"]["tool_calls"] = [calls[n] for n in sorted(calls)]
    out["choices"] = [choices[i] for i in sorted(choices)]
    return out


def from_completion(completion):
    """The other way round: the events that stream a finished completion (used for cached answers)."""
    head = {k: v for k, v in completion.items() if k not in ("choices", "usage", "object")}
    head["object"] = "chat.completion.chunk"
    texts, ends = [], []
    for c in completion.get("choices") or []:
        delta = dict(c.get("message") or {})
        if delta.get("tool_calls"):
            delta["tool_calls"] = [{"index": n, **call} for n, call in enumerate(delta["tool_calls"])]
        texts.append({"index": c.get("index", 0), "delta": delta, "finish_reason": None})
        ends.append({"index": c.get("index", 0), "delta": {}, "finish_reason": c.get("finish_reason")})
    last = {**head, "choices": ends}
    if completion.get("usage"):
        last["usage"] = completion["usage"]
    for obj in ({**head, "choices": texts}, last):
        yield f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode()
    yield b"data: [DONE]\n\n"
