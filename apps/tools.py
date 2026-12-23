"""Per-actor toolsets, in-process: what an agent playing a VXC Motors employee (or an outside party) can call.

    from apps.tools import Toolset
    ts = Toolset("tom-becker")
    ts.specs                      # OpenAI tool definitions, only for Tom's systems (crm, dms, mail, chat)
    ts.call("crm_list_leads", {"assigned_to": "me"})   # -> JSON string for the tool message

For tests and quick experiments. Agents in the simulation reach the same tools over HTTP
(agents/toolclient.py -> apps/server.py). Importing this module registers every tool.
"""
import json

from apps import bmw_portal, chat, crm, dms, finance, mail, parts, workshop  # noqa: F401  (registers the tools)
from apps.common import call_json, specs_for


class Toolset:
    def __init__(self, actor: str):
        self.actor = actor
        self.specs = specs_for(actor)
        self.names = {s["function"]["name"] for s in self.specs}

    def call(self, name: str, args: dict | str | None = None) -> str:
        """Run a tool call from the model; always returns a JSON string (errors as {"error": ...})."""
        try:
            args = json.loads(args or "{}") if isinstance(args, str) else args
        except json.JSONDecodeError as e:
            return json.dumps({"error": f"arguments are not valid JSON: {e}"})
        return call_json(self.actor, name, args)
