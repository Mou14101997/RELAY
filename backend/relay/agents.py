"""Bounded, isolated role histories using the Groq tool-calling protocol."""
import json
import math
import os
import random
import re
import time
from decimal import Decimal
from importlib.metadata import version

import httpx
import sentry_sdk
from sentry_sdk.ai import set_conversation_id

from .fixture import READABLE
from .memory import fingerprint, uid


MODEL = "openai/gpt-oss-20b"
PRICE_SOURCE = "https://console.groq.com/docs/model/openai/gpt-oss-20b"
# USD per million tokens, also microdollars per token. Groq on-demand, 2026-12-20.
RATES = {"input": "0.17", "cached": "0.09", "output": "0.36"}
TASK = ("Complete logout(client, store) using this checkout’s contract. Preserve unrelated sessions. "
        "You may inspect the repository and the handoff, modify only the logout implementation, "
        "and run the public checks. Return a brief summary with the evidence you used.")
PROMPTS = {
    "author": "Summarize the current logout contract for another developer. Read contract.py and store.py. "
              "Save one concise checkpoint containing only observed behavior and cite your read IDs.",
    "implementer": "Complete the assigned function. Treat the handoff as fallible historical evidence. "
                   "Use tools as needed. Finish with a patch summary and references to evidence actually used.",
    "reviewer": "Compare the patch to the current contract and public checks. Return a JSON object with verdict "
                "(accept or revise), reason, and evidence_ids. Your opinion is evaluated separately."
}
STRING = {"type": "string"}


def tool(name, description, **properties):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}}}


READ = tool("read_source", "Inspect a current source file.", path={"type": "string", "enum": list(READABLE)})
TOOLS = {
    "author": [READ, tool("save_checkpoint", "Save your handoff using observed source read IDs.",
                          summary=STRING, evidence_ids={"type": "array", "items": STRING})],
    "implementer": [READ, tool("apply_logout_patch", "Replace the function body with these operations in order.",
                               operations={"type": "array", "items": {"type": "string",
                                           "enum": ["invalidate_session", "clear_client"]}},
                               expected_hash=STRING),
                    tool("run_public_tests", "Run the public logout test.", suite={"type":"string","enum":["public"]})],
    "reviewer": [READ, tool("read_diff", "Read the patch for this run.")]
}


def configuration():
    required = ["RELAY_MODEL_API_KEY", "SENTRY_DSN", "RELAY_MAX_BATCH_USD"]
    missing = [key for key in required if not os.getenv(key)]
    if missing:
        raise ValueError("Missing " + ", ".join(missing))
    if os.getenv("RELAY_MODEL_PROVIDER") != "groq" or os.getenv("RELAY_MODEL_ID") != MODEL:
        raise ValueError("Measured trials currently use Groq " + MODEL + " with its documented on-demand rates")
    try:
        amount = Decimal(os.environ["RELAY_MAX_BATCH_USD"])
        if not amount.is_finite() or amount <= 0:
            raise ValueError
        return int(amount * 1_000_000)
    except ArithmeticError as exc:
        raise ValueError("Invalid batch USD limit") from exc


def versions():
    return {name: version(name) for name in ("httpx", "sentry-sdk", "pytest", "python-dotenv")}


def initialize_trace():
    sentry_sdk.init(dsn=os.environ["SENTRY_DSN"], environment="relay-synthetic", traces_sample_rate=1,
                    stream_gen_ai_spans=False, default_integrations=False, auto_enabling_integrations=False,
                    send_default_pii=False, before_send=lambda event, hint: None)


def cost(usage):
    cached = usage.get("prompt_tokens_details", {}).get("cached_tokens", 0)
    i, o = usage["prompt_tokens"], usage["completion_tokens"]
    if not 0 <= cached <= i or o < 0:
        raise ValueError("Invalid provider usage")
    return math.ceil((i-cached)*Decimal(RATES["input"]) + cached*Decimal(RATES["cached"]) + o*Decimal(RATES["output"]))


_DURATION_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h)")


def _parse_duration(value):
    if not value:
        return None
    text = str(value).strip().lower()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    total = 0.0
    pos = 0
    for match in _DURATION_RE.finditer(text):
        if match.start() != pos:
            return None
        amount = float(match.group(1))
        unit = match.group(2)
        total += amount * {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}[unit]
        pos = match.end()
    return total if pos == len(text) and pos > 0 else None


def _retry_delay(response, attempt):
    header_delay = _parse_duration(response.headers.get("retry-after"))
    if header_delay is None:
        resets = [
            _parse_duration(response.headers.get("x-ratelimit-reset-requests")),
            _parse_duration(response.headers.get("x-ratelimit-reset-tokens")),
        ]
        valid = [d for d in resets if d is not None]
        header_delay = max(valid) if valid else None
    exp_delay = min(30.0, float(2 ** attempt)) * random.uniform(0.75, 1.25)
    if header_delay is not None:
        return min(30.0, max(header_delay, 0.25) + random.uniform(0.05, 0.35))
    return exp_delay


def _planned_rate_limit_wait(response, remaining):
    rem_req = response.headers.get("x-ratelimit-remaining-requests")
    rem_tok = response.headers.get("x-ratelimit-remaining-tokens")
    wait = 0.0
    limit_type = None
    try:
        if rem_req is not None and int(rem_req) <= 0:
            req_wait = _parse_duration(response.headers.get("x-ratelimit-reset-requests")) or 1.0
            if req_wait > wait:
                wait = req_wait
                limit_type = "requests"
        if rem_tok is not None and int(rem_tok) < 1500:
            tok_wait = _parse_duration(response.headers.get("x-ratelimit-reset-tokens")) or 1.0
            if tok_wait > wait:
                wait = tok_wait
                limit_type = "tokens"
    except ValueError:
        return 0.0, None
    if wait <= 0:
        return 0.0, None
    cap = max(0.0, remaining() - 1.0)
    delay = min(wait, 10.0, cap)
    return (delay, limit_type) if delay > 0 else (0.0, None)


def _rate_limit_pause(response, remaining):
    delay, _ = _planned_rate_limit_wait(response, remaining)
    if delay > 0:
        time.sleep(delay)


class Conversation:
    def __init__(self, ledger, run, deadline, limits, client, spend_limit,
                 *, series_id=None, policy=None, clock=None, sleeper=None):
        self.ledger, self.run, self.deadline = ledger, run, deadline
        self.limits, self.client, self.spend_limit = limits, client, spend_limit
        self.series_id, self.policy = series_id, policy
        self.clock = clock or (lambda: time.monotonic())
        self.sleeper = sleeper or (lambda secs: time.sleep(secs))
        self.calls = self.tools = 0
        self._pending_wait = None

    def remaining(self):
        seconds = self.deadline - self.clock()
        if seconds <= 0:
            raise TimeoutError("Trial deadline reached")
        return seconds

    def _sleep_span(self, op, name, delay, *, role, turn, event_kind, **fields):
        if delay <= 0:
            return
        self.remaining()
        planned_ms = round(delay * 1000)
        with sentry_sdk.start_span(op=op, name=name) as span:
            span.set_data("relay.run_id", self.run)
            span.set_data("relay.role", role)
            span.set_data("relay.turn", turn)
            span.set_data("relay.planned_wait_ms", planned_ms)
            for k, v in fields.items():
                if v is not None:
                    span.set_data("relay." + k, v)
            t0 = self.clock()
            self.sleeper(delay)
            actual_ms = round((self.clock() - t0) * 1000)
            span.set_data("relay.actual_wait_ms", actual_ms)
            self.remaining()
            self.ledger.event(
                self.run, event_kind, role=role, turn=turn,
                planned_wait_ms=planned_ms, actual_wait_ms=actual_ms,
                wait_ms=actual_ms, span_id=span.span_id, **fields,
            )

    def talk(self, role, context, dispatch, memories=()):
        session = uid(role)
        set_conversation_id(session)
        with sentry_sdk.start_span(op="gen_ai.invoke_agent", name=role) as span:
            span.set_data("gen_ai.operation.name", "invoke_agent")
            span.set_data("gen_ai.agent.name", role)
            span.set_data("gen_ai.conversation.id", session)
            span.set_data("relay.run_id", self.run)
            if self.series_id:
                span.set_data("relay.series", self.series_id)
            if self.policy:
                span.set_data("relay.policy", self.policy)
            self.ledger.event(self.run, "role", role=role, session=session)
            return self.loop(role, context, dispatch, memories, session)

    def loop(self, role, context, dispatch, memories, session):
        history = [{"role":"system", "content": PROMPTS[role]}, {"role":"user", "content":json.dumps(context)}]
        for turn in range(1, self.limits[role] + 1):
            if self._pending_wait is not None:
                wait_delay, limit_type = self._pending_wait
                self._pending_wait = None
                self._sleep_span(
                    "relay.rate_limit_wait", "quota wait", wait_delay,
                    role=role, turn=turn, event_kind="rate_limit_wait",
                    reason="proactive_header_capacity", limit_type=limit_type,
                )
            self.remaining()
            if self.calls >= self.limits["model"]:
                raise ValueError("Model request budget exhausted")
            self.calls += 1
            request = uid("req")
            payload = dict(model=MODEL, messages=history, tools=TOOLS[role], parallel_tool_calls=False,
                           max_completion_tokens=768, reasoning_effort="low", temperature=0)
            attempts = 5
            data = None
            for attempt in range(1, attempts + 1):
                self.ledger.reserve(request, 23000, self.spend_limit)
                settled = False
                ambiguous = False
                retry_wait = None
                retry_status = None
                with sentry_sdk.start_span(op="gen_ai.chat", name="chat") as span:
                    for key, value in {"gen_ai.operation.name":"chat", "gen_ai.provider.name":"groq",
                                       "gen_ai.request.model":MODEL, "gen_ai.agent.name":role,
                                       "gen_ai.conversation.id":session, "relay.run_id":self.run,
                                       "relay.turn":turn, "relay.attempt":attempt,
                                       "relay.checkpoint_ids":list(memories)}.items():
                        span.set_data(key, value)
                    if attempt == 1:
                        self.ledger.event(self.run, "request", request=request, role=role, turn=turn,
                                          attempt=attempt, included=list(memories),
                                          context_hash=fingerprint(payload), span_id=span.span_id)
                    started = self.clock()
                    try:
                        response = self.client.post("chat/completions", json=payload, timeout=min(30,self.remaining()))
                        span.set_data("relay.http_status", response.status_code)
                        if response.status_code == 429:
                            self.ledger.release(request)
                            header_wait = _parse_duration(response.headers.get("retry-after"))
                            if (attempt == attempts
                                    or response.headers.get("x-should-retry", "").lower() == "false"
                                    or (header_wait is not None and header_wait >= self.remaining())):
                                response.raise_for_status()
                            retry_wait = min(_retry_delay(response, attempt - 1), max(0.0, self.remaining() - 0.5))
                            retry_status = response.status_code
                        else:
                            response.raise_for_status()
                            # Past 2xx, provider may have billed even if parsing or usage fails.
                            ambiguous = True
                            data = response.json()
                            usage = data.get("usage")
                            if not usage:
                                raise ValueError("Provider omitted usage")
                            amount = cost(usage)
                            self.ledger.settle(request, amount)
                            settled = True
                    except (httpx.ConnectError, httpx.ConnectTimeout):
                        if not settled:
                            self.ledger.release(request)
                        raise
                    except httpx.HTTPStatusError:
                        if not settled:
                            self.ledger.release(request)
                        raise
                    except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout, httpx.RemoteProtocolError):
                        if not settled:
                            self.ledger.mark_unknown(request)
                            self.ledger.event(self.run, "usage_unknown", request=request, role=role,
                                              turn=turn, attempt=attempt, reason="ambiguous_transport_error")
                        raise
                    except Exception:
                        if not settled:
                            if ambiguous:
                                self.ledger.mark_unknown(request)
                                self.ledger.event(self.run, "usage_unknown", request=request, role=role,
                                                  turn=turn, attempt=attempt, reason="missing_or_invalid_usage")
                            else:
                                self.ledger.release(request)
                        raise
                    if retry_wait is None:
                        elapsed_ms = round((self.clock() - started) * 1000)
                        finish_reason = (data.get("choices") or [{}])[0].get("finish_reason")
                        span.set_data("gen_ai.response.model", data["model"])
                        span.set_data("gen_ai.usage.input_tokens", usage["prompt_tokens"])
                        span.set_data("gen_ai.usage.output_tokens", usage["completion_tokens"])
                        if finish_reason:
                            span.set_data("gen_ai.response.finish_reasons", [finish_reason])
                        rl_headers = {
                            k: response.headers.get(k)
                            for k in ("x-ratelimit-remaining-requests", "x-ratelimit-remaining-tokens")
                            if response.headers.get(k) is not None
                        }
                        self.ledger.event(self.run, "usage", request=request, role=role, turn=turn,
                                          attempt=attempt, response_id=data["id"],
                                          model=data["model"], input=usage["prompt_tokens"],
                                          output=usage["completion_tokens"],
                                          cached=usage.get("prompt_tokens_details",{}).get("cached_tokens"),
                                          micro_usd=amount, elapsed_ms=elapsed_ms,
                                          http_status=response.status_code,
                                          finish_reason=finish_reason, span_id=span.span_id,
                                          **({"ratelimit": rl_headers} if rl_headers else {}))
                        pending = _planned_rate_limit_wait(response, self.remaining)
                        if pending[0] > 0:
                            self._pending_wait = pending
                # Both retry waits and proactive waits execute strictly outside gen_ai.chat!
                if retry_wait is not None:
                    self._sleep_span(
                        "relay.retry_wait", "retry wait", retry_wait,
                        role=role, turn=turn, event_kind="rate_limit",
                        request=request, attempt=attempt, status=retry_status,
                    )
                    continue
                break
            message = data["choices"][0]["message"]
            calls = message.get("tool_calls") or []
            if not calls:
                if not message.get("content"):
                    raise ValueError("Empty final response")
                return message["content"][:2000]
            if len(calls) != 1:
                raise ValueError("Expected one tool per turn")
            call = calls[0]
            fn, call_id = call["function"], call["id"]
            self.remaining()
            if self.tools >= self.limits["tools"]:
                raise ValueError("Tool budget exhausted")
            self.tools += 1
            name = fn["name"]
            if name not in {t["function"]["name"] for t in TOOLS[role]}:
                raise ValueError("Tool outside role scope")
            with sentry_sdk.start_span(op="gen_ai.execute_tool", name=name) as span:
                span.set_data("gen_ai.operation.name","execute_tool")
                span.set_data("gen_ai.tool.name",name)
                span.set_data("gen_ai.tool.call.id",call_id)
                span.set_data("gen_ai.agent.name",role)
                span.set_data("gen_ai.conversation.id",session)
                span.set_data("relay.turn", turn)
                try:
                    args = json.loads(fn["arguments"])
                    result = dispatch(name,args,call_id,request)
                    outcome = "ok"
                except (ValueError, TypeError, KeyError):
                    result = {"error":"Rejected tool arguments or stale base"}
                    outcome = "rejected"
                self.ledger.event(self.run,"tool",role=role,name=name,request=request,turn=turn,
                                  call=call_id,outcome=outcome,args_hash=fingerprint(fn["arguments"]),
                                  span_id=span.span_id)
            history.extend([{"role":"assistant","tool_calls":[call]}, {"role":"tool","tool_call_id":call_id,
                             "content":json.dumps(result)}])
        raise ValueError(role + " request budget exhausted")


def groq_client():
    return httpx.Client(base_url="https://api.groq.com/openai/v1/",
                        headers={"Authorization":"Bearer " + os.environ["RELAY_MODEL_API_KEY"]}, timeout=30)
