"""Trial coordinator. Measured runs can only open a clean, verified fixture."""
import json
import os
import platform
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import sentry_sdk

from .agents import (MODEL, PRICE_SOURCE, PROMPTS, RATES, TASK, TOOLS, Conversation, configuration,
                     groq_client, initialize_trace, versions)
from .calibration import apply_operations, evaluate
from .fixture import REPO, TEMPLATES, checkout, digest, git, prepare, read_source
from .memory import checkpoint, decide, fingerprint, uid

SCENARIOS = {"stale":"B", "fresh":"A", "readme":"C"}
POLICIES = ("baseline", "exclude_one", "validated", "team_aware")
SERIES_ID = "timing_v3"


@contextmanager
def worker_lock(ledger):
    path = ledger.path.with_suffix(".worker.lock")
    with path.open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise ValueError("Another RELAY worker is active") from exc
        else:
            import fcntl
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError("Another RELAY worker is active") from exc
        yield  # Closing the handle releases the OS lock, including after process termination.


def recover(ledger):
    with worker_lock(ledger), ledger.db() as db:
        from .memory import now
        db.execute("""UPDATE runs SET status='failed', ended=?, result=? WHERE ended IS NULL""",
                   (now(), json.dumps({"reason":"Worker interrupted; start a fresh replay"})))


def limits():
    def bounded(name, default):
        return max(1, min(default, int(os.getenv(name, str(default)))))
    return {"author":4, "implementer":8, "reviewer":2, "model":bounded("RELAY_MAX_MODEL_CALLS",10),
            "tools":bounded("RELAY_MAX_TOOL_CALLS",14), "patches":bounded("RELAY_MAX_PATCHES",2),
            "seconds":bounded("RELAY_MAX_TRIAL_SECONDS",120)}


def manifest(repo, scenario, notes, *, mode="live"):
    refs = prepare(repo)
    target = refs[SCENARIOS[scenario]]
    package = Path(__file__).parent
    return {"fixture":"relay-shop", "series_id":SERIES_ID, "scenario":scenario, "mode":mode, "commit":target,
            "fixture_version":refs, "tree":git(repo,"rev-parse",target+"^{tree}").decode().strip(),
            "task":TASK, "task_hash":fingerprint(TASK), "prompt_hashes":{r:fingerprint(p) for r,p in PROMPTS.items()},
            "schema_hash":fingerprint(TOOLS), "model":MODEL, "provider":"groq",
            "parameters":{"temperature":0,"reasoning_effort":"low","max_completion_tokens":768},
            "limits":limits(), "notes":notes, "candidate_hash":fingerprint(notes),
            "code_hash":fingerprint({n:digest((package/n).read_bytes()) for n in (
                "agents.py","calibration.py","memory.py","runner.py","fixture.py")}),
            "protected_hash":digest((TEMPLATES/"protected/check_logout.py").read_bytes()),
            "versions":versions(), "python":platform.python_version(), "rates":RATES, "pricing_reference":PRICE_SOURCE}


def preflight(ledger, scenario, policy, excluded, repo=REPO):
    configuration()
    if scenario not in SCENARIOS or policy not in POLICIES or excluded != ("M1" if policy=="exclude_one" else None):
        raise ValueError("Invalid scenario, policy or exclusion")
    notes = ledger.notes()
    if [n["id"] for n in notes] != ["M1","M2"]:
        raise ValueError("Prepare and verify the author's checkpoint first")
    return manifest(repo,scenario,notes)


def original_included(ledger, run_id):
    included = set()
    for ev in ledger.events(run_id):
        if ev["kind"] == "request":
            included.update(ev["data"].get("included") or [])
    return sorted(included)


def replay_preview(ledger, parent, policy="exclude_one", excluded="M1", repo=REPO):
    original = ledger.run(parent)
    frozen = original["manifest"]
    errors = []
    warnings = []
    if frozen.get("mode") != "live" or not original.get("ended"):
        errors.append("Replay requires a terminal live run.")
    included = original_included(ledger, parent)
    allowed = []
    if "M1" in included:
        allowed.append("exclude_one")
    allowed.extend(["validated", "team_aware"])
    if policy == "exclude_one":
        if excluded != "M1":
            errors.append("exclude_one currently supports excluding M1 only.")
        elif "M1" not in included:
            errors.append("M1 was not included in the original assembled requests; exclude_one is ineligible.")
    notes = ledger.notes()
    current_manifest = None
    mismatched = []
    if [n["id"] for n in notes] != ["M1", "M2"]:
        errors.append("Prepare and verify the author's checkpoint first.")
    elif frozen.get("scenario") in SCENARIOS and policy in POLICIES:
        current_manifest = manifest(repo, frozen["scenario"], notes)
        for field in ("series_id", "commit", "model", "provider", "code_hash", "protected_hash", "candidate_hash", "limits"):
            if current_manifest.get(field) != frozen.get(field):
                mismatched.append({
                    "field": field,
                    "source": frozen.get(field),
                    "current": current_manifest.get(field),
                })
        if mismatched:
            warnings.append("Current manifest differs from source run (cross-version rerun blocked without matching build).")
    budget_limit = None
    spend = ledger.spend_summary()
    remaining_budget = None
    try:
        budget_limit = configuration()
        remaining_budget = max(0, budget_limit - spend["settled"] - spend["reserved_open"])
    except ValueError as exc:
        errors.append(str(exc))
    if not os.getenv("SENTRY_DSN"):
        warnings.append("SENTRY_DSN is not configured.")
    return {
        "eligible": len(errors) == 0 and len(mismatched) == 0,
        "source_run_id": parent,
        "source_policy": original["policy"],
        "policy": policy,
        "exclude_checkpoint_id": excluded if policy == "exclude_one" else None,
        "original_included_ids": included,
        "allowed_interventions": allowed,
        "manifest_digest": fingerprint(current_manifest) if current_manifest else None,
        "source_manifest_digest": fingerprint(frozen),
        "mismatched_fields": mismatched,
        "limits": current_manifest["limits"] if current_manifest else frozen.get("limits"),
        "probable_request_count": (current_manifest["limits"]["model"] if current_manifest else frozen.get("limits", {}).get("model", 10)),
        "budget_limit_micro_usd": budget_limit,
        "settled_micro_usd": spend["settled"],
        "reserved_open_micro_usd": spend["reserved_open"],
        "remaining_budget_micro_usd": remaining_budget,
        "sentry_configured": bool(os.getenv("SENTRY_DSN")),
        "errors": errors,
        "warnings": warnings,
    }


def replay(ledger, parent, policy="exclude_one", excluded="M1", key=None, repo=REPO, expected_manifest_digest=None):
    original = ledger.run(parent)
    frozen = original["manifest"]
    if frozen["mode"] != "live" or not original["ended"]:
        raise ValueError("Replay requires a terminal live run")
    if policy == "exclude_one" and "M1" not in original_included(ledger, parent):
        raise ValueError("M1 was not included in the original run; cannot exclude it")
    current = preflight(ledger,frozen["scenario"],policy,excluded,repo)
    if expected_manifest_digest and fingerprint(current) != expected_manifest_digest:
        raise RuntimeError("Manifest digest changed since preview; refresh preview before running")
    if current != frozen:
        raise RuntimeError("Frozen inputs differ; start a new experiment")
    return ledger.create(frozen,policy,excluded,parent,key,original["group_id"])


def author(ledger, repo=REPO):
    if ledger.notes():
        raise ValueError("A checkpoint is already frozen")
    budget = configuration()
    frozen = manifest(repo,"fresh",[],mode="preparation")
    with worker_lock(ledger):
        run,_ = ledger.create(frozen,"author")
        def action(tree, chat):
            reads, notes = {}, []
            def dispatch(name,args,call,request):
                if name == "read_source":
                    result = read_source(tree, args["path"])
                    reads[call] = result["path"]
                    ledger.event(run,"source",call=call,request=request,path=result["path"],sha256=result["sha256"])
                    return {**result,"read_id":call}
                paths = {reads[item] for item in args["evidence_ids"]}
                if notes or paths != {"shop/contract.py","shop/store.py"}:
                    raise ValueError("Need the two contract dependencies")
                summary = args["summary"]
                if not isinstance(summary,str) or not 1 <= len(summary.strip()) <= 500:
                    raise ValueError("Invalid summary")
                notes.append(checkpoint(repo,frozen["commit"],"M1",run,summary,paths))
                return {"saved":"M1"}
            chat.talk("author","Record the original logout contract.",dispatch)
            if not notes:
                raise ValueError("Author did not submit a checkpoint")
            return {"candidate":notes[0],"review":"Compare to commit A before freezing."}
        _execute(ledger,repo,run,frozen,budget,action)
        return ledger.run(run)


def freeze(ledger, run, repo=REPO):
    candidate = ledger.run(run)
    if candidate["policy"]!="author" or candidate["status"]!="complete":
        raise ValueError("Expected a completed author run")
    m1 = candidate["result"]["candidate"]
    source = prepare(repo)["A"]
    if source != m1["source_commit"]:
        raise ValueError("Unexpected author revision")
    m2 = checkpoint(repo,source,"M2","fixture","Use the public logout check to test visible client behavior.",
                    ["tests/test_public.py"])
    ledger.save_notes([m1,m2])
    return {"frozen":["M1","M2"],"author":run}


def run_trial(ledger,run,repo=REPO):
    with worker_lock(ledger):
        row = ledger.run(run)
        if row["status"]!="queued":
            return row
        try:
            budget = configuration()
            frozen = row["manifest"]
            if frozen != manifest(repo,frozen["scenario"],frozen["notes"]):
                raise RuntimeError("Frozen inputs differ; start a new experiment")
            _execute(ledger,repo,run,frozen,budget,
                     lambda tree,chat: perform(ledger,row,repo,tree,chat))
        except Exception as exc:
            if not ledger.run(run)["ended"]:
                ledger.status(run,"failed",reason=reason(exc))
        return ledger.run(run)


def reason(exc):
    if isinstance(exc,httpx.HTTPStatusError):
        return "Provider HTTP " + str(exc.response.status_code)
    if isinstance(exc,(ValueError,RuntimeError)) and type(exc).__module__=="builtins":
        return str(exc)[:250]
    return type(exc).__name__


def _execute(ledger,repo,run,frozen,budget,action):
    started = time.monotonic()
    try:
        initialize_trace()
        ledger.status(run,"preparing")
        with checkout(repo.resolve(),frozen["commit"]) as tree, groq_client() as client:
            with sentry_sdk.isolation_scope(), sentry_sdk.start_transaction(name="relay.trial",op="relay.run") as span:
                span.set_tag("relay.run_id",run)
                row = ledger.run(run)
                span.set_tag("relay.group_id",row["group_id"])
                span.set_tag("relay.policy",row["policy"])
                span.set_tag("relay.series",frozen.get("series_id",SERIES_ID))
                span.set_tag("relay.fixture","relay-shop")
                ledger.event(run,"trace",trace_id=span.trace_id,verified=False)
                ledger.status(run,"running")
                chat = Conversation(ledger,run,started+frozen["limits"]["seconds"],frozen["limits"],client,budget,
                                    series_id=frozen.get("series_id",SERIES_ID),policy=row["policy"])
                result = action(tree,chat)
                chat.remaining()
        ledger.status(run,"complete",result.pop("outcome",None),elapsed_ms=round((time.monotonic()-started)*1000),**result)
    except Exception as exc:
        timed = isinstance(exc,(TimeoutError,httpx.TimeoutException,subprocess.TimeoutExpired))
        ledger.status(run,"timed_out" if timed else "failed",reason=reason(exc),
                      elapsed_ms=round((time.monotonic()-started)*1000))
    finally:
        sentry_sdk.flush(timeout=5)


def passed(checks):
    return bool(checks) and all(v in ("passed","skipped") for v in checks.values())


def perform(ledger,row,repo,tree,chat):
    run,frozen = row["id"],row["manifest"]
    target,policy = frozen["commit"],row["policy"]
    with sentry_sdk.start_span(op="relay.memory.validate",name="handoff") as span:
        accepted, decisions = decide(repo,target,frozen["notes"],policy,row["excluded"])
        span.set_data("relay.policy",policy)
        span.set_data("relay.decisions",decisions)
        ledger.event(run,"handoff",actor="harness",decisions=decisions)
    patches, public = [], []
    def dispatch(name,args,call,request):
        if name == "read_source":
            data = read_source(tree,args["path"])
            ledger.event(run,"source",call=call,request=request,path=data["path"],sha256=data["sha256"])
            return {**data,"read_id":call}
        if name == "read_diff":
            return {"diff":git(tree,"diff","--","shop/logout.py").decode(),"patch_id":patches[-1]["id"] if patches else None}
        if name == "run_public_tests":
            if args != {"suite":"public"}:
                raise ValueError("Invalid suite")
            checks = evaluate(tree,False,public_only=True,timeout=min(20,chat.remaining()))
            record = {"checks":checks,"evidence":call,"patch":patches[-1]["id"] if patches else None}
            public.append(record)
            ledger.event(run,"public",**record)
            return record
        if name != "apply_logout_patch" or len(patches)>=chat.limits["patches"]:
            raise ValueError("Patch budget exhausted")
        apply_operations(tree,args["operations"],args["expected_hash"])
        patch = {"id":uid("patch"),"call":call,"request":request,"ops":args["operations"],
                 "diff":git(tree,"diff","--","shop/logout.py").decode()}
        patches.append(patch)
        ledger.event(run,"patch",**patch)
        return {"patch_id":patch["id"],"file_hash":read_source(tree,"shop/logout.py")["sha256"]}
    report = chat.talk("implementer",{"task":TASK,"handoff":accepted},dispatch,[x["id"] for x in accepted])
    patch = patches[-1] if patches else {"id":None,"diff":""}
    # Reviewer sees the current contract, final diff and public checks, without implementation history.
    context = {"contract":read_source(tree,"shop/contract.py"),"patch_id":patch["id"],"diff":patch["diff"],
               "public_checks":public}
    ledger.event(run,"review_input",patch=patch["id"],public_ids=[x["evidence"] for x in public])
    review = json.loads(chat.talk("reviewer",context,dispatch))
    if not isinstance(review,dict) or review.get("verdict") not in ("accept","revise"):
        raise ValueError("Invalid reviewer verdict")
    ledger.event(run,"review",patch=patch["id"],verdict=review["verdict"],reason=str(review.get("reason",""))[:500])
    ledger.status(run,"evaluating")
    with sentry_sdk.start_span(op="relay.evaluate",name="protected checks") as span:
        server = frozen["scenario"]=="stale"
        checks = evaluate(tree,server,timeout=min(20,chat.remaining()))
        span.set_data("relay.patch_id",patch["id"])
        span.set_data("relay.passed",sum(v=="passed" for v in checks.values()))
        span.set_data("relay.failed",sum(v in ("failure","error") for v in checks.values()))
        ledger.event(run,"evaluation",patch=patch["id"],checks=checks)
    first = checks if patches else {}
    if len(patches)>1:
        with checkout(repo.resolve(),target) as first_tree:
            apply_operations(first_tree,patches[0]["ops"],read_source(first_tree,"shop/logout.py")["sha256"])
            first = evaluate(first_tree,server,timeout=min(20,chat.remaining()))
    return {"outcome":"pass" if passed(checks) else "fail","checks":checks,"first_checks":first,
            "patch":patch,"review":review["verdict"],"summary":report,"included":[x["id"] for x in accepted]}
