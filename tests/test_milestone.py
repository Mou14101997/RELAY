import json

import httpx
import pytest
import sentry_sdk
from sentry_sdk.transport import Transport

from relay.calibration import apply_operations, calibrate
from relay.fixture import checkout, git, prepare, read_source
from relay.smoke import BASE_URLS, exchange


@pytest.fixture(scope="module")
def fixture_repo(tmp_path_factory):
    repo = tmp_path_factory.mktemp("relay") / "repo"
    return repo, prepare(repo)


def test_control_and_migration(fixture_repo):
    repo, refs = fixture_repo
    assert git(repo, "diff", "--name-only", "A", "C").splitlines() == [b"README.md"]
    assert set(git(repo, "diff", "--name-only", "A", "B").splitlines()) == {b"shop/contract.py", b"shop/store.py"}
    assert git(repo, "rev-parse", "C^").decode().strip() == refs["A"]
    assert len(calibrate(repo)) == 4


def test_tools_and_clean_worktree(fixture_repo):
    repo, refs = fixture_repo
    with checkout(repo, refs["B"]) as tree:
        with pytest.raises(ValueError):
            read_source(tree, "../README.md")
        source = read_source(tree, "shop/logout.py")
        with pytest.raises(ValueError):
            apply_operations(tree, ["clear_client"], "stale")
        with pytest.raises(ValueError):
            apply_operations(tree, ["unsupported"], source["sha256"])
        assert not git(tree, "diff")
        apply_operations(tree, ["clear_client"], source["sha256"])
    with checkout(repo, refs["B"]) as tree:
        assert read_source(tree, "shop/logout.py") == source


@pytest.mark.parametrize("name,endpoint", [
    ("openai", "https://api.openai.com/v1/chat/completions"),
    ("groq", "https://api.groq.com/openai/v1/chat/completions"),
])
def test_smoke_exchange_with_test_only_provider(fixture_repo, name, endpoint):
    repo, refs = fixture_repo
    events = []

    def provider(request):
        assert str(request.url) == endpoint
        payload = json.loads(request.content)
        if payload["tool_choice"] == "required":
            message = {"tool_calls": [{"id": "read-1", "type": "function", "function": {
                "name": "read_source", "arguments": json.dumps({"path": "shop/contract.py"})}}]}
        else:
            tool_result = payload["messages"][-1]
            assert tool_result["tool_call_id"] == "read-1"
            assert json.loads(tool_result["content"])["revision"] == refs["A"]
            message = {"content": "The client owns login state."}
        return httpx.Response(200, json={"model": "test-only", "id": f"request-{len(events)}",
                              "usage": {"prompt_tokens": 20, "completion_tokens": 4},
                              "choices": [{"message": message}]})

    transactions = []

    class OfflineTransport(Transport):
        def capture_envelope(self, envelope):
            transactions.extend(item.payload.json for item in envelope.items if item.type == "transaction")

    with sentry_sdk.new_scope() as scope:
        client_options = sentry_sdk.Client(dsn="https://test@example.invalid/1", transport=OfflineTransport,
                                           default_integrations=False, traces_sample_rate=1, stream_gen_ai_spans=False)
        scope.set_client(client_options)
        with checkout(repo, refs["A"]) as tree, httpx.Client(base_url=BASE_URLS[name],
                transport=httpx.MockTransport(provider)) as client:
            with sentry_sdk.start_transaction(name="test.smoke", op="relay.run"):
                exchange(client, "test-only", tree, lambda kind, **data: events.append((kind, data)), name)
        client_options.close()
    transaction, = transactions
    spans = transaction["spans"]
    assert [span["op"] for span in spans] == ["gen_ai.chat", "gen_ai.execute_tool", "gen_ai.chat"]
    assert spans[1]["data"]["gen_ai.tool.name"] == "read_source"
    for span, (kind, event) in zip(spans, events, strict=True):
        assert span["span_id"] == event["span_id"]
        if kind == "model":
            for key in ("gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens"):
                assert span["data"][key] == event[key]
    assert events[0][1]["provider"] == name
    assert [kind for kind, data in events] == ["model", "tool", "model"]
    assert events[0][1]["gen_ai.usage.input_tokens"] == 20
