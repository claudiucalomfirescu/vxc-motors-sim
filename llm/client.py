"""Point an agent at the proxy, label its traffic, and move to the next free model when one fails."""
import json
import os
import subprocess
import sys
import time
import urllib.request
import uuid

from openai import APIConnectionError, APIError, APIStatusError, APITimeoutError, OpenAI

BASE_URL = os.environ.get("LLM_BASE_URL", "http://127.0.0.1:8080/v1")
API_KEY = os.environ.get("LLM_API_KEY", "dummy")
# Tried in this order; the first is the one that answered a whole day in the bake-off (D-020). All free.
MODELS = [m.strip() for m in os.environ.get(
    "LLM_MODELS", "nvidia/nemotron-3.5-super-vl:free,recursive/flint-v1.1:free,"
                  "nvidia/nemotron-3.5-lightning:free,particle-ai/particle-1:free").split(",") if m.strip()]
if os.environ.get("LLM_MODEL"):
    MODELS = [os.environ["LLM_MODEL"]] + [m for m in MODELS if m != os.environ["LLM_MODEL"]]
MODEL = MODELS[0]
BUDGET_ERRORS = ("spend_cap", "daily_cap", "cache_miss")   # another free model would not help
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def make_client(agent_id, session_id=None, user=None, dept=None, **labels):
    """An OpenAI client that goes through the proxy and names its traffic.

    Every request carries the identity headers the proxy and the console read:
      X-Agent-User   who is talking (defaults to agent_id), e.g. tom-becker, customer-hannah-clarke
      X-Agent-Dept   their department, e.g. Sales, Customers, BMW UK
      X-Session-Id   one id per conversation
      X-Agent-Id     the agent's name (same as the user here; kept for older proxies)
    Extra keyword labels become X-Agent-<Label> headers (task="E07" -> X-Agent-Task: E07). The proxy
    stores them and strips them before forwarding. Returns (client, session_id)."""
    session_id = session_id or uuid.uuid4().hex[:12]
    headers = {"X-Agent-Id": agent_id, "X-Agent-User": user or agent_id, "X-Session-Id": session_id}
    if dept:
        headers["X-Agent-Dept"] = str(dept)
    for k, v in labels.items():
        if v is not None:
            headers["X-Agent-" + k.replace("_", "-").title()] = str(v)
    # The proxy already waits and retries; the SDK's own retries would only multiply requests.
    return OpenAI(base_url=BASE_URL, api_key=API_KEY, default_headers=headers, max_retries=0, timeout=600), session_id


def chat(client, messages, tools=None, model=None, log=None, **kwargs):
    """One chat completion. The gateway has already waited and retried, so when a model still fails here
    (busy, down, or an empty answer) the next free model in MODELS is asked. A `model` given by the caller
    is the only one tried. Raises the last APIError when every model failed.
    log: an llm.AgentLog; the request, the answer (with the proxy's X-Firewall verdict) and errors go there."""
    args = {"messages": messages, **kwargs}
    if tools:
        args["tools"] = tools
    if log:
        log.request(messages)
    models = [model] if model else MODELS
    for i, name in enumerate(models):
        try:
            raw = client.chat.completions.with_raw_response.create(model=name, **args)
            resp = raw.parse()
            if not resp.choices:   # some providers answer 200 with an error body
                raise APIError(f"{name} answered without choices", raw.http_request, body=None)
        except APIError as e:
            if log:
                log.error(e)
            if i == len(models) - 1 or not _worth_another_model(e):
                raise
            continue
        if log:
            log.response(resp, {k.lower(): v for k, v in raw.headers.items()})
        return resp


def _worth_another_model(e):
    if isinstance(e, APIConnectionError):
        return isinstance(e, APITimeoutError)   # a hung model, yes; an unreachable proxy, no
    if not isinstance(e, APIStatusError):
        return True
    error = e.body if isinstance(e.body, dict) else {}
    error = error["error"] if isinstance(error.get("error"), dict) else error
    if (error.get("metadata") or {}).get("gateway") in BUDGET_ERRORS:
        return False
    return e.status_code in (400, 404, 408, 429) or e.status_code >= 500   # 400/404: this model refuses or is gone


def gateway_status():
    """The proxy's budget view: free requests left today, fallback spend, limiter load, cache size."""
    with urllib.request.urlopen(BASE_URL.rstrip("/") + "/gateway/status", timeout=20) as r:
        return json.loads(r.read())


def proxy_up():
    try:
        gateway_status()
        return True
    except OSError:
        return False


def start_proxy(logging=True, **env):
    """Start proxy/proxy.py as a child process (if it is not already running) and wait until it answers.
    Extra keyword arguments become environment variables, e.g. GATEWAY_CACHE="replay".
    Returns the Popen, or None if a proxy was already up."""
    if proxy_up():
        return None
    child_env = {**os.environ, "PROXY_LOGGING": "on" if logging else "off", **{k: str(v) for k, v in env.items()}}
    proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "proxy", "proxy.py")], cwd=ROOT, env=child_env)
    for _ in range(50):
        if proxy_up():
            return proc
        if proc.poll() is not None:
            raise RuntimeError("proxy exited at start; is OPENROUTER_API_KEY set?")
        time.sleep(0.2)
    proc.terminate()
    raise RuntimeError("proxy did not start")
