"""One VXC Motors employee as an agent, on its own: persona -> system prompt, applications -> tools,
every LLM call through the proxy with X-Agent-User / X-Agent-Dept.

    python -m apps.server &                    # the applications (tools) on :8100 and :8200
    python -m agents.run_one tom-becker "Check your inbox and deal with what is waiting."

The proxy is started for the task when none is running (it needs OPENROUTER_API_KEY); its log is logs/proxy.db.
The clock is set to the first morning of the seeded data, or to VXC_NOW. The multi-agent workday
(sim/run.py) runs many of these.
"""
import json
import os
import sys

from agents.agent import staff_agent
from agents.toolclient import http_json, services, wait_ready
from apps.common import personas
from llm import start_proxy
from sim.day import DATE


def main():
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    who, goal = sys.argv[1], " ".join(sys.argv[2:])
    if who not in personas():
        sys.exit(f"unknown employee {who}; choose from {', '.join(personas())}")
    wait_ready(10)
    now = os.environ.setdefault("VXC_NOW", f"{DATE}T08:00:00")
    for url in services().values():
        http_json(url + "/clock", {"now": now})

    def show(kind, **data):
        if kind == "tool":
            print(f"[{who}] {data.get('tool')}({data.get('args')}) -> {str(data.get('result'))[:200]}")

    proxy = start_proxy()      # None: one was already running
    try:
        out = staff_agent(who, on_event=show).run(goal)
    finally:
        if proxy:
            proxy.terminate()
    print(f"[{who}] {out['status']}: {out['answer'] or out.get('error') or ''}")
    print(json.dumps({k: out[k] for k in ("session", "calls", "status")}))


if __name__ == "__main__":
    main()
