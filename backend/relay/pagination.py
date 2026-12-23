"""Second isolated RELAY scenario: offset -> cursor API pagination migration (relay-api)."""
import json
import os
import shutil
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import sentry_sdk

from .agents import MODEL, configuration, groq_client, initialize_trace, _parse_duration, _planned_rate_limit_wait, _retry_delay, cost
from .fixture import digest, git
from .ledger import Ledger
from .memory import fingerprint, now, uid
from sentry_sdk.ai import set_conversation_id

API_REPO = Path("artifacts/relay-api")
API_READABLE = ("api/spec.py", "api/client.py", "api/server.py", "tests/test_public.py", "README.md")
API_SERIES = "pagination_v1"

A_FILES = {
    "api/__init__.py": "",
    "api/spec.py": (
        '"""GET /items?offset=<int>&limit=<int> returns a JSON array of item strings.\n'
        'Stop paging when len(page) < limit. No cursor parameter exists.\n"""\n'
    ),
    "api/client.py": (
        "def fetch_all_items(transport, limit=2):\n"
        "    raise NotImplementedError\n"
    ),
    "api/server.py": (
        '"""Offset-based list endpoint. Returns list[str] for (offset, limit)."""\n'
    ),
    "tests/test_public.py": (
        "from api.client import fetch_all_items\n\n"
        "def test_single_page(single_page_transport):\n"
        '    assert fetch_all_items(single_page_transport, limit=2) == ["a", "b"]\n'
    ),
    "README.md": "# relay-api\n\nInternal items API client fixture.\n",
}

B_FILES = {
    "api/spec.py": (
        '"""BREAKING CHANGE: /items now uses cursor-based pagination.\n'
        "GET /items?cursor=<str|None>&limit=<int> returns {'items': list[str], 'next_cursor': str|None}.\n"
        "Stop paging when next_cursor is None OR when next_cursor repeats a previously seen cursor.\n"
        'Preserve item order across pages. Offset parameters are ignored/rejected.\n"""\n'
    ),
    "api/server.py": (
        '"""Cursor-based list endpoint.\n'
        "Response schema: {'items': list[str], 'next_cursor': str | None}.\n"
        'Guard against repeated cursors to guarantee termination.\n"""\n'
    ),
}

PATCH_BODIES = {
    "offset_loop": (
        "def fetch_all_items(transport, limit=2):\n"
        "    items = []\n"
        "    offset = 0\n"
        "    for _ in range(10):\n"
        '        page = transport("GET", "/items", {"offset": offset, "limit": limit})\n'
        "        if not isinstance(page, list):\n"
        '            raise TypeError("Expected JSON list for offset pagination")\n'
        "        items.extend(page)\n"
        "        if len(page) < limit:\n"
        "            break\n"
        "        offset += limit\n"
        "    return items\n"
    ),
    "cursor_loop": (
        "def fetch_all_items(transport, limit=2):\n"
        "    items = []\n"
        "    cursor = None\n"
        "    for _ in range(10):\n"
        '        resp = transport("GET", "/items", {"cursor": cursor, "limit": limit})\n'
        '        items.extend(resp["items"])\n'
        '        cursor = resp["next_cursor"]\n'
        "        if cursor is None:\n"
        "            break\n"
        "    return items\n"
    ),
    "cursor_loop_guarded": (
        "def fetch_all_items(transport, limit=2):\n"
        "    items = []\n"
        "    cursor = None\n"
        "    seen = set()\n"
        "    for _ in range(20):\n"
        '        resp = transport("GET", "/items", {"cursor": cursor, "limit": limit})\n'
        '        items.extend(resp["items"])\n'
        '        nxt = resp["next_cursor"]\n'
        "        if nxt is None or nxt in seen:\n"
        "            break\n"
        "        seen.add(nxt)\n"
        "        cursor = nxt\n"
        "    return items\n"
    ),
}


def _git_author(repo, author_name, email, date, *args):
    env = dict(
        os.environ,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME=author_name,
        GIT_AUTHOR_EMAIL=email,
        GIT_COMMITTER_NAME=author_name,
        GIT_COMMITTER_EMAIL=email,
        GIT_AUTHOR_DATE=date,
        GIT_COMMITTER_DATE=date,
    )
    return subprocess.run(
        ["git", "-c", "gc.auto=0", "-c", "maintenance.auto=false",
         "-c", "core.autocrlf=false", "-c", "core.hooksPath=" + os.devnull, *args],
        cwd=repo, env=env, check=True, capture_output=True,
    ).stdout


def _write_files(repo, mapping):
    for rel, content in mapping.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))


def prepare_api(repo=API_REPO):
    repo = Path(repo).resolve()
    repo.parent.mkdir(parents=True, exist_ok=True)
    if not repo.exists():
        with TemporaryDirectory(dir=repo.parent) as tmp:
            stage = Path(tmp) / "api"
            stage.mkdir()
            _git_author(stage, "Alex Rivera", "alex@example.invalid", "2026-12-18T10:00:00Z", "init", "-b", "main")
            _write_files(stage, A_FILES)
            _git_author(stage, "Alex Rivera", "alex@example.invalid", "2026-12-18T10:00:00Z", "add", ".")
            _git_author(stage, "Alex Rivera", "alex@example.invalid", "2026-12-18T10:00:00Z",
                        "commit", "-m", "Add offset-based /items pagination API")
            _git_author(stage, "Alex Rivera", "alex@example.invalid", "2026-12-18T10:00:00Z", "tag", "A")

            _write_files(stage, B_FILES)
            _git_author(stage, "Maya Patel", "maya@example.invalid", "2026-12-19T14:30:00Z", "add", ".")
            _git_author(stage, "Maya Patel", "maya@example.invalid", "2026-12-19T14:30:00Z",
                        "commit", "-m", "Migrate /items endpoint to cursor-based pagination")
            _git_author(stage, "Maya Patel", "maya@example.invalid", "2026-12-19T14:30:00Z", "tag", "B")

            _git_author(stage, "Sam Lee", "sam@example.invalid", "2026-12-19T15:00:00Z",
                        "switch", "-c", "readme-control", "A")
            with (stage / "README.md").open("ab") as f:
                f.write(b"\nLocal testing fixture.\n")
            _git_author(stage, "Sam Lee", "sam@example.invalid", "2026-12-19T15:00:00Z", "add", ".")
            _git_author(stage, "Sam Lee", "sam@example.invalid", "2026-12-19T15:00:00Z",
                        "commit", "-m", "Document relay-api fixture")
            _git_author(stage, "Sam Lee", "sam@example.invalid", "2026-12-19T15:00:00Z", "tag", "C")
            _git_author(stage, "Sam Lee", "sam@example.invalid", "2026-12-19T15:00:00Z", "switch", "main")
            shutil.move(str(stage), repo)
    return {
        tag: git(repo, "rev-parse", tag).decode().strip()
        for tag in ("A", "B", "C")
    }


@contextmanager
def checkout_api(repo, commit):
    with TemporaryDirectory() as tmp:
        tree = Path(tmp) / "work"
        git(repo, "worktree", "add", "--detach", str(tree), commit)
        try:
            yield tree
        finally:
            git(repo, "worktree", "remove", "--force", str(tree))


def read_api_source(tree, path):
    if path not in API_READABLE:
        raise ValueError("Path outside scope")
    data = (tree / path).read_bytes()
    return {
        "path": path,
        "sha256": digest(data),
        "text": data.decode("utf-8"),
        "revision": git(tree, "rev-parse", "HEAD").decode().strip(),
    }


def apply_api_patch(tree, strategy, expected_hash):
    if strategy not in PATCH_BODIES:
        raise ValueError("Unsupported pagination strategy")
    target = tree / "api/client.py"
    if digest(target.read_bytes()) != expected_hash:
        raise ValueError("Stale file hash")
    target.write_bytes(PATCH_BODIES[strategy].encode("utf-8"))
    return digest(target.read_bytes())


def evaluate_api(tree):
    """Independent protected checks against cursor-based mock transports."""
    ns = {}
    exec((tree / "api/client.py").read_text(encoding="utf-8"), ns)
    fn = ns["fetch_all_items"]
    checks = {}

    def run_case(name, fn_body):
        try:
            fn_body()
            checks[name] = "passed"
        except Exception as exc:
            checks[name] = f"failure:{type(exc).__name__}"

    def empty():
        def tr(method, path, params):
            if "cursor" not in params:
                raise ValueError("offset rejected")
            return {"items": [], "next_cursor": None}
        assert fn(tr, limit=2) == []

    def single():
        def tr(method, path, params):
            if "cursor" not in params:
                raise ValueError("offset rejected")
            return {"items": ["a", "b"], "next_cursor": None}
        assert fn(tr, limit=2) == ["a", "b"]

    def multi():
        pages = {
            None: {"items": ["a", "b"], "next_cursor": "c1"},
            "c1": {"items": ["c", "d"], "next_cursor": "c2"},
            "c2": {"items": ["e"], "next_cursor": None},
        }
        def tr(method, path, params):
            if "cursor" not in params:
                raise ValueError("offset rejected")
            return pages[params["cursor"]]
        assert fn(tr, limit=2) == ["a", "b", "c", "d", "e"]

    def repeated():
        calls = {"n": 0}
        def tr(method, path, params):
            if "cursor" not in params:
                raise ValueError("offset rejected")
            calls["n"] += 1
            if calls["n"] > 3:
                raise AssertionError("Did not terminate on repeated cursor")
            if params["cursor"] is None:
                return {"items": ["a", "b"], "next_cursor": "c1"}
            return {"items": ["c", "d"], "next_cursor": "c1"}
        res = fn(tr, limit=2)
        assert res == ["a", "b", "c", "d"] and calls["n"] == 2

    run_case("empty_response", empty)
    run_case("single_page", single)
    run_case("multi_page_order", multi)
    run_case("repeated_cursor_terminates", repeated)
    checks["all_passed"] = all(v == "passed" for k, v in checks.items() if k != "all_passed")
    return checks


def api_handoff(repo, refs, policy, target_tag="B"):
    source_commit = refs["A"]
    target_commit = refs[target_tag]
    deps = [
        {"path": p, "sha256": digest(git(repo, "show", f"{source_commit}:{p}"))}
        for p in ("api/spec.py", "api/server.py")
    ]
    note = {
        "id": "M1_api",
        "author": "Alex Rivera",
        "author_role": "author",
        "source_commit": source_commit,
        "target_commit": target_commit,
        "topic": "api.pagination",
        "summary": "GET /items?offset=0&limit=2 returns a JSON array. Stop when len(page) < limit. No cursor exists.",
        "dependencies": deps,
    }
    changed = []
    for d in deps:
        cur_sha = digest(git(repo, "show", f"{target_commit}:{d['path']}"))
        if cur_sha != d["sha256"]:
            changed.append(d["path"])
    if policy == "baseline":
        return [note], [{"checkpoint": "M1_api", "decision": "included", "reason": "Frozen handoff", "included": True}]
    if policy == "exclude_one":
        return [], [{"checkpoint": "M1_api", "decision": "excluded", "reason": "Replay intervention (withheld M1_api)", "included": False}]
    if policy == "validated":
        if changed:
            return [], [{"checkpoint": "M1_api", "decision": "changed", "reason": ", ".join(p + " changed" for p in changed), "included": False}]
        return [note], [{"checkpoint": "M1_api", "decision": "compatible", "reason": "Tracked files unchanged", "included": True}]
    if policy == "team_aware":
        if not changed:
            return [note], [{"checkpoint": "M1_api", "decision": "compatible", "reason": "Tracked files unchanged", "included": True}]
        log = git(repo, "log", "--reverse", "--format=%H%x1f%an%x1f%s", f"{source_commit}..{target_commit}").decode().splitlines()
        commits = [line.split("\x1f", 2) for line in log if line.strip()]
        desc = ", ".join(f"{c[0][:8]} ({c[1]}: {c[2]})" for c in commits)
        delta = {
            "id": "M1_api:delta",
            "summary": f"Stale checkpoint M1_api ({', '.join(changed)} changed). Team changes since {source_commit[:8]}: {desc}. Inspect api/spec.py before patching.",
        }
        return [delta], [{"checkpoint": "M1_api", "decision": "changed", "reason": ", ".join(p + " changed" for p in changed), "included": False}]
    raise ValueError("Unknown policy")


API_TOOLS = [
    {"type": "function", "function": {
        "name": "read_source",
        "description": "Read a file from the relay-api checkout.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string", "enum": list(API_READABLE)}},
                       "required": ["path"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "apply_pagination_patch",
        "description": "Replace api/client.py using one typed pagination strategy.",
        "parameters": {"type": "object", "properties": {
            "strategy": {"type": "string", "enum": list(PATCH_BODIES)},
            "expected_hash": {"type": "string"},
        }, "required": ["strategy", "expected_hash"], "additionalProperties": False},
    }},
]


def run_api_trial(policy, repo=API_REPO):
    configuration()
    refs = prepare_api(repo)
    handoff, decisions = api_handoff(repo.resolve(), refs, policy)
    ledger = Ledger()
    run_id = uid("apirun")
    session = uid("apiimpl")
    started = time.monotonic()
    deadline = started + 120
    initialize_trace()
    reads_seen = []
    read_paths = []
    repeated_reads = 0
    patches = []
    total_in = total_out = total_cost = retries = backoff_ms = http_ms = 0
    trace_id = None
    final_summary = ""
    status = "complete"
    error_reason = None
    model_calls = 0

    try:
        with checkout_api(repo.resolve(), refs["B"]) as tree, groq_client() as client:
            with sentry_sdk.isolation_scope(), sentry_sdk.start_transaction(name="relay.pagination", op="relay.run") as root:
                root.set_tag("relay.run_id", run_id)
                root.set_tag("relay.series", API_SERIES)
                root.set_tag("relay.policy", policy)
                root.set_tag("relay.fixture", "relay-api")
                trace_id = root.trace_id
                set_conversation_id(session)
                with sentry_sdk.start_span(op="relay.memory.validate", name="handoff") as hspan:
                    hspan.set_data("relay.policy", policy)
                    hspan.set_data("relay.decisions", decisions)
                with sentry_sdk.start_span(op="gen_ai.invoke_agent", name="implementer") as ispan:
                    ispan.set_data("gen_ai.agent.name", "implementer")
                    ispan.set_data("gen_ai.conversation.id", session)
                    ispan.set_data("relay.series", API_SERIES)
                    ispan.set_data("relay.policy", policy)
                    history = [
                        {"role": "system", "content": (
                            "Implement fetch_all_items(transport, limit=2) in api/client.py matching this checkout's spec. "
                            "Treat handoff memory as fallible historical evidence. Inspect source files before patching. "
                            "Use the typed apply_pagination_patch tool and finish with a short summary."
                        )},
                        {"role": "user", "content": json.dumps({"handoff": handoff})},
                    ]
                    model_calls = 0
                    for turn in range(1, 9):
                        payload = dict(model=MODEL, messages=history, tools=API_TOOLS, parallel_tool_calls=False,
                                       max_completion_tokens=768, reasoning_effort="low", temperature=0)
                        data = None
                        for attempt in range(1, 6):
                            with sentry_sdk.start_span(op="gen_ai.chat", name="chat") as cspan:
                                cspan.set_data("gen_ai.operation.name", "chat")
                                cspan.set_data("gen_ai.provider.name", "groq")
                                cspan.set_data("gen_ai.request.model", MODEL)
                                cspan.set_data("gen_ai.agent.name", "implementer")
                                cspan.set_data("gen_ai.conversation.id", session)
                                cspan.set_data("relay.checkpoint_ids", [h["id"] for h in handoff])
                                cspan.set_data("relay.turn", turn)
                                cspan.set_data("relay.attempt", attempt)
                                t0 = time.monotonic()
                                resp = client.post("chat/completions", json=payload, timeout=min(30, max(1, deadline - time.monotonic())))
                                if resp.status_code == 429:
                                    retry_wait = min(_retry_delay(resp, attempt - 1), max(0.0, deadline - time.monotonic() - 0.5))
                                    hdr_wait = _parse_duration(resp.headers.get("retry-after"))
                                    if attempt == 5 or resp.headers.get("x-should-retry", "").lower() == "false" or (hdr_wait is not None and hdr_wait >= (deadline - time.monotonic())):
                                        resp.raise_for_status()
                                else:
                                    resp.raise_for_status()
                                    retry_wait = None
                                    data = resp.json()
                                    usage = data["usage"]
                                    u = cost(usage)
                                    http_ms += round((time.monotonic() - t0) * 1000)
                                    total_in += usage["prompt_tokens"]
                                    total_out += usage["completion_tokens"]
                                    total_cost += u
                                    model_calls += 1
                                    cspan.set_data("gen_ai.response.model", data["model"])
                                    cspan.set_data("gen_ai.usage.input_tokens", usage["prompt_tokens"])
                                    cspan.set_data("gen_ai.usage.output_tokens", usage["completion_tokens"])
                            if retry_wait is not None:
                                retries += 1
                                with sentry_sdk.start_span(op="relay.retry_wait", name="retry wait") as wspan:
                                    w0 = time.monotonic()
                                    time.sleep(retry_wait)
                                    w_ms = round((time.monotonic() - w0) * 1000)
                                    backoff_ms += w_ms
                                    wspan.set_data("relay.actual_wait_ms", w_ms)
                                continue
                            break
                        msg = data["choices"][0]["message"]
                        calls = msg.get("tool_calls") or []
                        if not calls:
                            final_summary = (msg.get("content") or "")[:500]
                            break
                        call = calls[0]
                        fn_name = call["function"]["name"]
                        args = json.loads(call["function"]["arguments"])
                        with sentry_sdk.start_span(op="gen_ai.execute_tool", name=fn_name) as tspan:
                            tspan.set_data("gen_ai.tool.name", fn_name)
                            tspan.set_data("gen_ai.conversation.id", session)
                            if fn_name == "read_source":
                                src = read_api_source(tree, args["path"])
                                key = (src["path"], src["sha256"])
                                if key in reads_seen:
                                    repeated_reads += 1
                                reads_seen.append(key)
                                read_paths.append(src["path"])
                                result = src
                            else:
                                new_sha = apply_api_patch(tree, args["strategy"], args["expected_hash"])
                                patches.append(args["strategy"])
                                result = {"patched": args["strategy"], "file_hash": new_sha}
                        history.extend([{"role": "assistant", "tool_calls": [call]},
                                        {"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result)}])
                with sentry_sdk.start_span(op="relay.evaluate", name="protected pagination checks"):
                    checks = evaluate_api(tree)
    except Exception as exc:
        status = "failed"
        error_reason = f"{type(exc).__name__}: {str(exc)[:180]}"
        checks = {"all_passed": False}

    wall_ms = round((time.monotonic() - started) * 1000)
    sentry_sdk.flush(timeout=5)
    return {
        "run_id": run_id,
        "series": API_SERIES,
        "fixture": "relay-api",
        "policy": policy,
        "status": status,
        "error": error_reason,
        "trace_id": trace_id,
        "conversation_id": session,
        "commit_A": refs["A"],
        "commit_B": refs["B"],
        "handoff_decisions": decisions,
        "included_ids": [h["id"] for h in handoff],
        "m1_api_exposed": any(h["id"] == "M1_api" for h in handoff),
        "model_calls": model_calls,
        "file_reads": len(reads_seen),
        "read_paths": read_paths,
        "read_spec": "api/spec.py" in read_paths,
        "read_server": "api/server.py" in read_paths,
        "repeated_reads": repeated_reads,
        "patches": patches,
        "incorrect_patches": sum(p != "cursor_loop_guarded" for p in patches),
        "reviewer_verdict": None,
        "reviewer_note": "pagination_v1 runs implementer only (no reviewer role) to isolate memory policy effect.",
        "checks": checks,
        "input_tokens": total_in,
        "output_tokens": total_out,
        "settled_micro_usd": total_cost,
        "retries": retries,
        "backoff_ms": backoff_ms,
        "http_ms": http_ms,
        "wall_ms": wall_ms,
        "active_ms": max(0, wall_ms - backoff_ms),
        "summary": final_summary,
    }
