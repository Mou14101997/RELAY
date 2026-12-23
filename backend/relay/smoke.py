"""One explicit, metadata-only model/tool/model trace. Run as a short-lived process."""

import json
import os
from pathlib import Path
from uuid import uuid4

import sentry_sdk
from sentry_sdk.ai import set_conversation_id
import httpx

from .fixture import REPO, checkout, prepare, read_source

BASE_URLS = {"openai": "https://api.openai.com/v1/", "groq": "https://api.groq.com/openai/v1/"}

TOOL = {"type": "function", "function": {"name": "read_source",
        "description": "Read one file from the disposable fixture.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string",
                       "enum": ["shop/contract.py", "shop/store.py"]}}, "required": ["path"],
                       "additionalProperties": False}}}


def exchange(client, model, tree, emit, provider="openai"):
    messages = [{"role": "user", "content": "Inspect the logout contract using one source read. Summarize what the file establishes."}]
    for turn in range(2):
        with sentry_sdk.start_span(op="gen_ai.chat", name="chat") as span:
            span.set_data("gen_ai.operation.name", "chat")
            span.set_data("gen_ai.provider.name", provider)
            span.set_data("gen_ai.request.model", model)
            payload = dict(model=model, messages=messages, tools=[TOOL], parallel_tool_calls=False,
                           tool_choice="required" if turn == 0 else "none", max_completion_tokens=320)
            result = client.post("chat/completions", json=payload)
            result.raise_for_status()
            response = result.json()
            usage = response.get("usage")
            if usage is None:
                raise ValueError("Provider omitted token usage")
            counts = {"gen_ai.usage.input_tokens": usage["prompt_tokens"],
                      "gen_ai.usage.output_tokens": usage["completion_tokens"]}
            for key, value in counts.items():
                span.set_data(key, value)
            span.set_data("gen_ai.response.model", response["model"])
            emit("model", provider=provider, request_id=response["id"], model=response["model"], span_id=span.span_id, **counts)
        message = response["choices"][0]["message"]
        if turn:
            if message.get("tool_calls") or not message.get("content"):
                raise ValueError("Expected a concluding response")
            return
        if len(message.get("tool_calls", [])) != 1:
            raise ValueError("Expected one tool call")
        call = message["tool_calls"][0]
        with sentry_sdk.start_span(op="gen_ai.execute_tool", name="read_source") as span:
            span.set_data("gen_ai.operation.name", "execute_tool")
            span.set_data("gen_ai.tool.name", "read_source")
            span.set_data("gen_ai.tool.call.id", call["id"])
            args = json.loads(call["function"]["arguments"])
            if call["function"]["name"] != "read_source" or args not in [{"path": p} for p in TOOL["function"]["parameters"]["properties"]["path"]["enum"]]:
                raise ValueError("Invalid tool request")
            source = read_source(tree, args["path"])
            emit("tool", name="read_source", call_id=call["id"], path=args["path"], digest=source["sha256"], span_id=span.span_id)
        messages.extend([{"role": "assistant", "tool_calls": [call]},
                         {"role": "tool", "tool_call_id": call["id"], "content": json.dumps(source)}])


def live():
    required = ("RELAY_MODEL_API_KEY", "RELAY_MODEL_ID", "SENTRY_DSN")
    missing = [name for name in required if not os.getenv(name)]
    if missing:
        raise ValueError("Live smoke disabled. Missing " + ", ".join(missing))
    provider = os.getenv("RELAY_MODEL_PROVIDER", "openai").strip().lower()
    if provider not in BASE_URLS:
        raise ValueError("RELAY_MODEL_PROVIDER must be groq or openai")
    refs = prepare()
    model = os.environ["RELAY_MODEL_ID"]
    client = httpx.Client(base_url=BASE_URLS[provider], timeout=30,
                          headers={"Authorization": "Bearer " + os.environ["RELAY_MODEL_API_KEY"]})
    run = "smoke-" + uuid4().hex
    directory = Path("artifacts") / run
    directory.mkdir()
    def emit(kind, **fields):
        with (directory / "events.jsonl").open("a", encoding="utf8") as stream:
            stream.write(json.dumps({"kind": kind, "run": run, **fields}) + "\n")
    sentry_sdk.init(dsn=os.environ["SENTRY_DSN"], environment="relay-synthetic", traces_sample_rate=1,
                    stream_gen_ai_spans=False,
                    default_integrations=False, auto_enabling_integrations=False, send_default_pii=False,
                    before_send=lambda event, hint: None)
    try:
        with checkout(REPO.resolve(), refs["A"]) as tree:
            with sentry_sdk.start_transaction(name="relay.smoke", op="relay.run") as root:
                root.set_tag("relay.run_id", run)
                session = str(uuid4())
                set_conversation_id(session)
                emit("started", trace_id=root.trace_id, commit=refs["A"], session=session)
                with sentry_sdk.start_span(op="gen_ai.invoke_agent", name="smoke") as span:
                    span.set_data("gen_ai.operation.name", "invoke_agent")
                    span.set_data("gen_ai.agent.name", "smoke")
                    exchange(client, model, tree, emit, provider)
        emit("complete", trace_verified=False)
    except Exception as exc:
        emit("failed", error_type=type(exc).__name__)
        raise RuntimeError(f"{run} failed ({type(exc).__name__})") from None
    finally:
        sentry_sdk.flush(timeout=10)
        client.close()
    return {"run": run, "ledger": str(directory / "events.jsonl"), "trace_verified": False}
