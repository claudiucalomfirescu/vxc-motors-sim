"""Shared LLM layer for every VXC Motors agent (staff, customers, BMW): one way to get a client that talks through the proxy.

    from llm import make_client, chat
    client, session = make_client("tom-becker", dept="Sales", role="Sales Consultant")
    resp = chat(client, messages, tools=TOOL_SPECS)

The budget rules (rate limit, backoff, spend cap, replay cache) live in the proxy (proxy/gateway.py),
because they are account-wide and the proxy is the one place every call passes. This module points
agents at the proxy and labels their traffic. When a model fails, the proxy asks the next free one.
Pass log=AgentLog(agent_id, session) to chat() to keep the agent's own log (llm/agentlog.py).

Configuration (environment variables):
  LLM_BASE_URL  proxy address      (default: http://127.0.0.1:8080/v1)
  LLM_API_KEY   key sent to proxy  (default: "dummy"; the proxy holds the real key)
  LLM_MODEL     the model to ask first (default: see client.py). The stand-ins are the proxy's GATEWAY_FREE_MODELS
"""
from .agentlog import AgentLog, read_log
from .client import BASE_URL, MODEL, chat, gateway_status, make_client, proxy_up, start_proxy

__all__ = ["AgentLog", "read_log", "BASE_URL", "MODEL", "chat", "gateway_status", "make_client", "proxy_up", "start_proxy"]
