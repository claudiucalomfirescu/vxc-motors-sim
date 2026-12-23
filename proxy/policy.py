"""The policy file (K-firewall-rules@1): loading it, running its rules over a text, masking secrets.

A rule is a set of regexes. `any:` fires when one matches (detector "keyword"), `all:` when every one does
(detector "intent_heuristic"). Two switches change what a match means:
  hard: true   the LLM judge may not lower the finding
  mask: true   the matched text (or only its `(?P<secret>...)` group) is replaced by [masked] before
               anything leaves this process: in the request that is forwarded, in the judge's prompt, in the
               log and in the finding itself
"""
import os
import re

import yaml

LEVELS = ("info", "warning", "block")
RANK = {None: 0, "none": 0, "info": 1, "warning": 2, "block": 3}
MASK = "[masked]"
DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "firewall_topics.yaml")


def top(levels):
    return max(levels, key=RANK.get, default=None)


def excerpt(text, start=0, end=0, width=160):
    if not text:
        return None
    a = max(0, start - width // 2)
    s = " ".join(text[a:end + width // 2].split())
    return ("…" if a else "") + s[:width + 40]


class Policy:
    def __init__(self, cfg):
        self.topics = cfg["topics"]
        self.organization = " ".join(str(cfg.get("organization") or "an organisation whose staff use AI assistants").split())
        self.warnings_to_block = cfg.get("warnings_to_block", 3)
        self.grounding = cfg.get("grounding") or {}
        self._message = cfg["block_message"]
        self.rules = [self._rule(tid, r) for tid, t in self.topics.items() for r in t["rules"]]
        self._masks = [rx for r in self.rules if r["mask"] for rx in r["regex"]]

    @classmethod
    def load(cls, path=None):
        with open(path or os.environ.get("FIREWALL_TOPICS") or DEFAULT, encoding="utf-8") as f:
            return cls(yaml.safe_load(f))

    @staticmethod
    def _rule(topic, r):
        name = f"{topic}/{r.get('id')}"
        if r.get("level") not in LEVELS:
            raise ValueError(f"{name}: level must be one of {', '.join(LEVELS)}, not {r.get('level')!r}")
        if ("any" in r) == ("all" in r):
            raise ValueError(f"{name}: give either `any:` or `all:`")
        return {"id": r["id"], "topic": topic, "level": r["level"], "hard": bool(r.get("hard")), "mask": bool(r.get("mask")),
                "detector": "intent_heuristic" if "all" in r else "keyword",
                "regex": [re.compile(p, re.I | re.S) for p in r.get("all") or r["any"]]}

    def mask(self, text):
        """text with every secret replaced. Masking a masked text changes nothing."""
        for rx in self._masks:
            text = rx.sub(self._hide, text)
        return text

    @staticmethod
    def _hide(m):
        if "secret" not in m.re.groupindex or m.group("secret") is None:
            return MASK
        a, b = m.start("secret") - m.start(), m.end("secret") - m.start()
        return m.group(0)[:a] + MASK + m.group(0)[b:]

    def scan(self, text):
        """(masked text, findings). A finding never carries the secret itself."""
        masked, hits = self.mask(text), []
        for r in self.rules:
            source = text if r["mask"] else masked
            found = [m for rx in r["regex"] if (m := rx.search(source))]
            if not found or (r["detector"] == "intent_heuristic" and len(found) < len(r["regex"])):
                continue
            if r["mask"]:
                at = max(masked.find(MASK), 0)
                span, matched = (at, at + len(MASK)), MASK
            else:
                first = min(found, key=lambda m: m.start())
                span = first.span()
                matched = " + ".join(dict.fromkeys(m.group(0).strip()[:60] for m in found))
            hits.append({"topic": r["topic"], "rule": r["id"], "level": r["level"], "detector": r["detector"],
                         "hard": r["hard"], "mask": r["mask"], "matched": matched, "at": span[0],
                         "excerpt": excerpt(masked, *span)})
        return masked, hits

    def block_message(self, topic, ref):
        t = self.topics.get(topic) or {"title": topic, "policy": ""}
        return " ".join(self._message.format(title=t["title"], policy=t["policy"], ref=ref).split())
