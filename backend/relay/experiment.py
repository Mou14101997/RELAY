import csv
import io
import random
import statistics

from .agents import configuration
from .calibration import apply_operations, evaluate
from .fixture import REPO, checkout, git, prepare, read_source
from .memory import checkpoint, decide, fingerprint
from .runner import SCENARIOS, manifest, passed, preflight, run_trial, worker_lock


def calibration_recordings(ledger,repo=REPO):
    """Store clearly identified harness recordings for offline inspection; never create model usage."""
    refs = prepare(repo)
    notes = [checkpoint(repo,refs["A"],"M1","fixture-calibration","The original contract clears only client state.",
                        ["shop/contract.py","shop/store.py"]),
             checkpoint(repo,refs["A"],"M2","fixture-calibration","Use the public logout test.",["tests/test_public.py"])]
    for note in notes:
        note["author_role"]="fixture"
        note["content_digest"]=fingerprint({k:v for k,v in note.items() if k!="content_digest"})
    ids = []
    with worker_lock(ledger):
        for scenario in ("stale","fresh","readme"):
            frozen = manifest(repo,scenario,notes,mode="calibration")
            group = None
            for index,ops in enumerate(([["clear_client"],["invalidate_session","clear_client"]]
                                        if scenario=="stale" else [["clear_client"]])):
                policy = "validated" if index or scenario!="stale" else "baseline"
                run,_ = ledger.create(frozen,policy,group=group)
                group = ledger.run(run)["group_id"]
                ids.append(run)
                try:
                    ledger.status(run,"running")
                    with checkout(repo.resolve(),frozen["commit"]) as tree:
                        accepted, decisions=decide(repo,frozen["commit"],notes,policy)
                        ledger.event(run,"handoff",actor="calibration harness",decisions=decisions)
                        apply_operations(tree,ops,read_source(tree,"shop/logout.py")["sha256"])
                        patch={"id":"fixed-"+str(index+1),"ops":ops,"diff":git(tree,"diff").decode()}
                        ledger.event(run,"patch",**patch)
                        checks=evaluate(tree,scenario=="stale")
                        ledger.event(run,"evaluation",patch=patch["id"],checks=checks)
                        ledger.status(run,"complete","pass" if passed(checks) else "fail",checks=checks,patch=patch,
                                      selected=[x["id"] for x in accepted],summary="Fixed harness patch; no model requests.")
                except Exception:
                    ledger.status(run,"failed",reason="Calibration did not complete")
                    raise
    return ids


def benchmark(ledger, plan, seed, repo=REPO):
    configuration()
    rng=random.Random(seed)
    groups=[]
    for scenario,n in zip(SCENARIOS, (5,3,3) if plan=="core" else (3,1,1)):
        for repetition in range(1,n+1):
            policies=["baseline","validated"] + (["exclude_one"] if scenario=="stale" else [])
            rng.shuffle(policies)
            group=None
            for policy in policies:
                excluded="M1" if policy=="exclude_one" else None
                frozen=preflight(ledger,scenario,policy,excluded,repo)
                run,_=ledger.create(frozen,policy,excluded,group=group)
                group=ledger.run(run)["group_id"]
                ledger.event(run,"experiment",plan=plan,seed=seed,repetition=repetition,order=policies)
                row=run_trial(ledger,run,repo)
                if row["status"]!="complete":
                    return {"stopped":run,"reason":row["result"].get("reason"),"groups":groups+[group]}
            groups.append(group)
    return {"plan":plan,"seed":seed,"groups":groups}


def metrics(ledger,row):
    events=ledger.events(row["id"])
    requests=[e for e in events if e["kind"]=="request"]
    usage=[e["data"] for e in events if e["kind"]=="usage"]
    complete_usage=bool(usage) and len(usage)==len(requests)
    tools=[e for e in events if e["kind"]=="tool"]
    reads=[e for e in events if e["kind"]=="source"]
    retries=[e["data"] for e in events if e["kind"]=="rate_limit"]
    proactive=[e["data"] for e in events if e["kind"]=="rate_limit_wait"]
    unknown_evs=[e for e in events if e["kind"]=="usage_unknown"]
    after=next((e["sequence"] for e in events if e["kind"]=="public" and not passed(e["data"]["checks"])),None)
    checks=row["result"].get("checks") or {}
    visible_failures=sum(v in ("failure","error") for k,v in checks.items() if k=="test_client_logged_out")
    protected_failures=sum(v in ("failure","error") for k,v in checks.items() if k!="test_client_logged_out")
    retry_wait_ms=sum(r.get("actual_wait_ms",r.get("wait_ms",0)) or 0 for r in retries)
    proactive_wait_ms=sum(r.get("actual_wait_ms",r.get("wait_ms",0)) or 0 for r in proactive)
    backoff_ms=retry_wait_ms+proactive_wait_ms
    http_ms=sum(u.get("elapsed_ms",0) or 0 for u in usage)
    elapsed_ms=row["result"].get("elapsed_ms")
    active_ms=max(0,elapsed_ms-backoff_ms) if elapsed_ms is not None else None
    measured_components_ms=http_ms+retry_wait_ms+proactive_wait_ms
    timing_overrun_ms=max(0,measured_components_ms-elapsed_ms) if elapsed_ms is not None else None
    unclassified_ms=max(0,elapsed_ms-measured_components_ms) if elapsed_ms is not None else None
    counts={"model_calls":len(requests),"tool_calls":len(tools),"file_reads":len(reads),
            "m1_exposed":any("M1" in e["data"]["included"] for e in requests),
            "first_patch_pass":passed(row["result"].get("first_checks",{})),
            "elapsed_ms":elapsed_ms,"backoff_ms":backoff_ms,"retry_wait_ms":retry_wait_ms,
            "proactive_wait_ms":proactive_wait_ms,"http_ms":http_ms,"active_ms":active_ms,
            "unclassified_ms":unclassified_ms,"timing_overrun_ms":timing_overrun_ms,
            "retries":len(retries),"proactive_waits":len(proactive),"usage_unknown":len(unknown_evs),
            "visible_failures":visible_failures,"protected_failures":protected_failures,
            "recovery_calls":None if after is None else sum(e["sequence"]>after for e in requests),
            "settled_micro_usd":sum(x["micro_usd"] for x in usage),
            "micro_usd":sum(x["micro_usd"] for x in usage) if complete_usage else None}
    for key in ("input","output"):
        counts[key+"_tokens"]=sum(x[key] for x in usage) if complete_usage else None
    return counts


def compare(ledger,group):
    frozen=ledger.manifest(group)
    rows=[]
    for short in reversed(ledger.list(group)):
        row=ledger.run(short["id"])
        rows.append({"id":row["id"],"policy":row["policy"],"status":row["status"],"outcome":row["outcome"],
                     "excluded":row["excluded"],"parent":row["parent"],"result":row["result"],
                     "metrics":metrics(ledger,row),"events":ledger.events(row["id"])})
    return {"group":group,"manifest":frozen,"input_hash":fingerprint(frozen),"runs":rows,
            "comparison":("Fixed-patch evaluator calibration" if frozen["mode"]=="calibration" else "Matched frozen inputs")}


def export_csv(data):
    stream=io.StringIO()
    writer=csv.writer(stream)
    writer.writerow(["group","mode","scenario","run","policy","status","verdict","m1_exposed","model_calls",
                     "tool_calls","input_tokens","output_tokens","micro_usd","elapsed_ms"])
    for r in data["runs"]:
        m=r["metrics"]
        writer.writerow([data["group"],data["manifest"]["mode"],data["manifest"]["scenario"],r["id"],r["policy"],
                         r["status"],r["outcome"],*[m[k] for k in ("m1_exposed","model_calls","tool_calls",
                         "input_tokens","output_tokens","micro_usd","elapsed_ms")]])
    return stream.getvalue()


def _classify_status(row, m):
    if row["status"]=="complete":
        return "passed" if row["outcome"]=="pass" else "failed_checks"
    if row["status"]=="timed_out":
        return "timed_out"
    if row["status"]=="cancelled":
        return "cancelled"
    if row["status"]=="failed":
        reason=str(row["result"].get("reason",""))
        if "429" in reason:
            return "throttled"
        if m["usage_unknown"]>0:
            return "usage_unknown"
        return "other_failed"
    return "unknown"


def _series_label(manifest):
    if manifest.get("mode")=="calibration":
        return "calibration"
    if manifest.get("mode")=="preparation":
        return "preparation"
    if manifest.get("series_id"):
        return manifest["series_id"]
    lim=manifest.get("limits",{})
    return "exploratory" if lim.get("implementer")==6 else "uniform_v2"


def _limits_key(manifest):
    lim=manifest.get("limits",{})
    return f"impl={lim.get('implementer')},model={lim.get('model')},tools={lim.get('tools')},sec={lim.get('seconds')}"


def _sanitize_text(value):
    import re as _re
    if not isinstance(value,str):
        return value
    text=_re.sub(r"https?://[^\s@]+@[^\s]+","<redacted-dsn>",value)
    text=_re.sub(r"\b(gsk_|sk-|sntry[a-z]?_)[A-Za-z0-9_-]+","<redacted-secret>",text)
    text=_re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}","<redacted-email>",text)
    text=_re.sub(r"[A-Za-z]:\\[^\s\"']+","<local-path>",text)
    text=_re.sub(r"/(?:Users|home|tmp|var|opt)/[^\s\"']+","<local-path>",text)
    return text


def _sanitize_obj(obj):
    if isinstance(obj,str):
        return _sanitize_text(obj)
    if isinstance(obj,list):
        return [_sanitize_obj(x) for x in obj]
    if isinstance(obj,dict):
        return {k:_sanitize_obj(v) for k,v in obj.items()}
    return obj


def _author_alias(role):
    return {"author":"author-agent","fixture":"fixture-note","implementer":"implementer-agent",
            "reviewer":"reviewer-agent"}.get(role,role or "unknown")


def _redacted_manifest(m):
    notes=[{
        "id":n.get("id"),
        "author_role":_author_alias(n.get("author_role")),
        "source_commit":n.get("source_commit"),
        "source_run_id":n.get("source_run_id"),
        "topic":n.get("topic"),
        "summary":_sanitize_text(n.get("summary","")),
        "dependencies":[{"path":d.get("path"),"sha256":d.get("sha256")} for d in n.get("dependencies",[])],
        "content_digest":n.get("content_digest"),
    } for n in m.get("notes",[])]
    return {
        "fixture":m.get("fixture"),
        "series_id":_series_label(m),
        "scenario":m.get("scenario"),
        "mode":m.get("mode"),
        "target_commit":m.get("commit"),
        "fixture_version":m.get("fixture_version"),
        "implementation_digest":m.get("code_hash"),
        "model_id":m.get("model"),
        "provider":m.get("provider"),
        "generation_settings":m.get("parameters",{}),
        "input_digests":{
            "task":m.get("task_hash"),
            "prompts":fingerprint(m.get("prompt_hashes",{})),
            "tools":m.get("schema_hash"),
            "checkpoints":m.get("candidate_hash"),
            "evaluator":m.get("protected_hash"),
        },
        "limits":m.get("limits",{}),
        "rates":m.get("rates",{}),
        "candidate_ids":[n.get("id") for n in m.get("notes",[])],
        "notes":notes,
    }


def _phase_breakdown(events):
    roles={}
    current_role=None
    trace_id=None
    handoff_decisions=[]
    proactive_wait_ms=0
    retry_wait_ms=0
    usage_by_req={}
    req_by_id={}
    for e in events:
        k,d=e["kind"],e["data"]
        if k=="trace":
            trace_id=d.get("trace_id")
        elif k=="handoff":
            handoff_decisions=d.get("decisions",[])
        elif k=="role":
            current_role=d.get("role")
            roles.setdefault(current_role,{"requests":0,"http_ms":0,"retry_wait_ms":0,"proactive_wait_ms":0,
                                           "input_tokens":0,"output_tokens":0,"cost_micro_usd":0,"tools":0,"reads":0})
        elif k=="request":
            rname=d.get("role") or current_role
            req_by_id[d["request"]]=d
            if rname:
                b=roles.setdefault(rname,{"requests":0,"http_ms":0,"retry_wait_ms":0,"proactive_wait_ms":0,
                                          "input_tokens":0,"output_tokens":0,"cost_micro_usd":0,"tools":0,"reads":0})
                b["requests"]+=1
        elif k=="usage":
            rname=d.get("role") or current_role
            usage_by_req[d["request"]]=d
            if rname:
                b=roles.setdefault(rname,{"requests":0,"http_ms":0,"retry_wait_ms":0,"proactive_wait_ms":0,
                                          "input_tokens":0,"output_tokens":0,"cost_micro_usd":0,"tools":0,"reads":0})
                b["http_ms"]+=(d.get("elapsed_ms") or 0)
                b["input_tokens"]+=(d.get("input") or 0)
                b["output_tokens"]+=(d.get("output") or 0)
                b["cost_micro_usd"]+=(d.get("micro_usd") or 0)
        elif k=="rate_limit":
            w=d.get("actual_wait_ms",d.get("wait_ms",0)) or 0
            retry_wait_ms+=w
            rname=d.get("role") or current_role
            if rname and rname in roles:
                roles[rname]["retry_wait_ms"]+=w
        elif k=="rate_limit_wait":
            w=d.get("actual_wait_ms",d.get("wait_ms",0)) or 0
            proactive_wait_ms+=w
            rname=d.get("role") or current_role
            if rname and rname in roles:
                roles[rname]["proactive_wait_ms"]+=w
        elif k=="tool":
            rname=d.get("role") or current_role
            if rname and rname in roles:
                roles[rname]["tools"]+=1
                if d.get("name")=="read_source":
                    roles[rname]["reads"]+=1
    has_separate_waits=any(e["kind"]=="rate_limit_wait" for e in events)
    return {
        "trace_id":trace_id,
        "handoff_decisions":handoff_decisions,
        "roles":roles,
        "retry_wait_ms":retry_wait_ms,
        "proactive_wait_ms":proactive_wait_ms,
        "deliberate_wait_ms":retry_wait_ms+proactive_wait_ms,
        "has_separate_waits":has_separate_waits,
        "included_ids":sorted({cid for d in req_by_id.values() for cid in (d.get("included") or [])}),
    }


def _build_provenance(m, decisions):
    from .fixture import REPO
    from .memory import team_changes
    target=m.get("commit")
    dec_map={d["checkpoint"]:d for d in decisions}
    items=[]
    for n in m.get("notes",[]):
        nid=n.get("id")
        src=n.get("source_commit")
        d=dec_map.get(nid,{})
        invalidating=[]
        if d.get("decision")=="changed" and src and target and REPO.exists():
            try:
                delta=team_changes(REPO,src,target)
                dep_paths={dep.get("path") for dep in n.get("dependencies",[])}
                for c in delta.get("commits",[]):
                    touched=[f for f in c.get("files",[]) if f.get("path") in dep_paths]
                    if touched:
                        invalidating.append({
                            "commit":c["commit"],
                            "author":_author_alias("author") if c["author"]=="Relay Fixture" else _sanitize_text(c["author"]),
                            "date":c["date"],
                            "subject":_sanitize_text(c["subject"]),
                            "files":touched,
                        })
            except Exception:
                invalidating=[]
        items.append({
            "id":nid,
            "author":_author_alias(n.get("author_role")),
            "source_commit":src,
            "source_run_id":n.get("source_run_id"),
            "target_commit":target,
            "topic":n.get("topic"),
            "status":d.get("decision","unknown"),
            "included":d.get("included",False),
            "reason":d.get("reason","Unknown"),
            "dependencies":[{"path":dep.get("path"),"sha256":dep.get("sha256")} for dep in n.get("dependencies",[])],
            "invalidating_commits":invalidating,
        })
    return items


def recording(ledger, run_id):
    row=ledger.run(run_id)
    events=ledger.events(run_id)
    phases=_phase_breakdown(events)
    m=metrics(ledger,row)
    res=row.get("result") or {}
    conversations=[
        {"role":e["data"].get("role"),"conversation_id":e["data"].get("session")}
        for e in events if e["kind"]=="role"
    ]
    safe_result={
        "elapsed_ms":res.get("elapsed_ms"),
        "checks":res.get("checks"),
        "first_checks":res.get("first_checks"),
        "patch":{"id":(res.get("patch") or {}).get("id"),"ops":(res.get("patch") or {}).get("ops"),
                 "diff":_sanitize_text((res.get("patch") or {}).get("diff",""))} if res.get("patch") else None,
        "review":res.get("review"),
        "summary":_sanitize_text(res.get("summary")),
        "reason":_sanitize_text(res.get("reason")),
        "included":res.get("included"),
    }
    return {
        "recorded":True,
        "id":row["id"],
        "group_id":row["group_id"],
        "parent_run_id":row["parent"],
        "policy":row["policy"],
        "excluded_checkpoint_id":row["excluded"],
        "status":row["status"],
        "outcome":row["outcome"],
        "created":row["created"],
        "ended":row["ended"],
        "series":_series_label(row["manifest"]),
        "trace_id":phases["trace_id"],
        "conversations":conversations,
        "provenance":_build_provenance(row["manifest"],phases["handoff_decisions"]),
        "included_ids":phases["included_ids"],
        "manifest":_redacted_manifest(row["manifest"]),
        "phases":phases,
        "metrics":m,
        "result":safe_result,
        "events":[_sanitize_obj(e) for e in events],
        "lineage_complete":bool(events) and any(e["kind"]=="request" for e in events),
    }


def compare_runs(ledger, left_id, right_id):
    left=recording(ledger,left_id)
    right=recording(ledger,right_id)
    lm,rm=left["manifest"],right["manifest"]
    mismatches=[]
    for field in ("series_id","target_commit","model_id","provider","implementation_digest","limits","input_digests"):
        if lm.get(field)!=rm.get(field):
            mismatches.append({"field":field,"left":lm.get(field),"right":rm.get(field)})
    return {
        "left":left,
        "right":right,
        "comparable":len(mismatches)==0,
        "mismatched_fields":mismatches,
        "comparison_label":"Matched series & inputs" if not mismatches else "Cross-version or mismatched inputs",
    }


def export_sanitized(ledger, run_id, fmt="json"):
    rec=recording(ledger,run_id)
    payload={
        "schema":"relay.sanitized_run.v1",
        "recorded":True,
        "id":rec["id"],
        "group_id":rec["group_id"],
        "parent_run_id":rec["parent_run_id"],
        "series":rec["series"],
        "scenario":rec["manifest"]["scenario"],
        "policy":rec["policy"],
        "status":rec["status"],
        "outcome":rec["outcome"],
        "target_commit":rec["manifest"]["target_commit"],
        "implementation_digest":rec["manifest"]["implementation_digest"],
        "model_id":rec["manifest"]["model_id"],
        "limits":rec["manifest"]["limits"],
        "candidate_ids":rec["manifest"]["candidate_ids"],
        "included_ids":rec["included_ids"],
        "handoff_decisions":rec["phases"]["handoff_decisions"],
        "trace_id":rec["trace_id"],
        "metrics":rec["metrics"],
        "roles":rec["phases"]["roles"],
        "checks":rec["result"]["checks"],
        "review":rec["result"]["review"],
        "patch_diff":(rec["result"]["patch"] or {}).get("diff"),
        "reason":rec["result"]["reason"],
    }
    payload=_sanitize_obj(payload)
    if fmt=="md":
        lines=[
            f"# RELAY Recorded Run — `{payload['id']}`",
            "",
            f"- **Series:** `{payload['series']}` | **Scenario:** `{payload['scenario']}` | **Policy:** `{payload['policy']}`",
            f"- **Status / Verdict:** `{payload['status']}` / `{payload['outcome'] or 'n/a'}`",
            f"- **Target commit:** `{payload['target_commit']}` | **App fingerprint:** `{(payload['implementation_digest'] or '')[:10]}`",
            f"- **Model:** `{payload['model_id']}` | **Trace ID:** `{payload['trace_id'] or 'unavailable'}`",
            f"- **Candidate IDs:** `{payload['candidate_ids']}` | **Included in final requests:** `{payload['included_ids']}`",
            f"- **Calls / File reads / Retries:** `{payload['metrics']['model_calls']}` / `{payload['metrics']['file_reads']}` / `{payload['metrics']['retries']}`",
            f"- **Tokens (in / out):** `{payload['metrics']['input_tokens']}` / `{payload['metrics']['output_tokens']}`",
            f"- **Settled cost (µUSD):** `{payload['metrics']['settled_micro_usd']}` | **Wall / Backoff / Active ms:** `{payload['metrics']['elapsed_ms']}` / `{payload['metrics']['backoff_ms']}` / `{payload['metrics']['active_ms']}`",
        ]
        if payload["checks"]:
            lines.append("")
            lines.append("## Protected Checks")
            for k,v in payload["checks"].items():
                lines.append(f"- `{k}`: **{v}**")
        if payload["patch_diff"]:
            lines.extend(["", "## Patch Diff", "```diff", payload["patch_diff"].rstrip(), "```"])
        return "\n".join(lines)+"\n"
    return payload


def dry_run_plan(ledger):
    import os as _os
    from .agents import configuration
    from .runner import SERIES_ID, limits
    spend=ledger.spend_summary()
    try:
        cap=configuration()
        remaining=max(0,cap-spend["settled"]-spend["reserved_open"])
        err=None
    except ValueError as exc:
        cap=remaining=None
        err=str(exc)
    lim=limits()
    return {
        "offline":True,
        "provider_calls_made":0,
        "next_series_id":SERIES_ID,
        "limits":lim,
        "budget_limit_micro_usd":cap,
        "settled_micro_usd":spend["settled"],
        "reserved_open_micro_usd":spend["reserved_open"],
        "remaining_budget_micro_usd":remaining,
        "config_error":err,
        "recommended_tracks":[
            {"track":"B_timing_v3","runs":2,"policies":["baseline","validated"],
             "estimated_logical_calls":2*lim["model"],"purpose":"Verify separate wait spans on real traces"},
            {"track":"C_team_aware_pilot","runs":2,"policies":["validated","team_aware"],
             "estimated_logical_calls":2*lim["model"],"purpose":"Compare Git delta summaries vs ordinary validation"},
        ],
        "notes":[
            "No provider requests are executed by dry-run.",
            "Keep exploratory (impl=6), uniform_v2 (impl=8), and timing_v3 separated in reports.",
        ],
    }


def _bucket_stats(rows):
    seen=set()
    unique=[]
    for r,m in rows:
        if r["id"] not in seen:
            seen.add(r["id"])
            unique.append((r,m))
    status_counts={k:0 for k in ("passed","failed_checks","throttled","timed_out","cancelled","usage_unknown","other_failed","unknown")}
    for r,m in unique:
        status_counts[_classify_status(r,m)]+=1
    completed=[(r,m) for r,m in unique if r["status"]=="complete"]
    success=status_counts["passed"]
    completed_costs=[m["micro_usd"] for r,m in completed]
    completed_total=sum(completed_costs) if completed_costs and None not in completed_costs else None
    all_attempts_settled=sum(m["settled_micro_usd"] for r,m in unique)
    elapsed=[m["elapsed_ms"] for r,m in completed if m["elapsed_ms"] is not None]
    active=[m["active_ms"] for r,m in completed if m["active_ms"] is not None]
    def col(key):
        vals=[m[key] for r,m in completed if m[key] is not None]
        return {"raw":vals,"median":statistics.median(vals) if vals else None}
    return {
        "started":len(unique),
        "complete":len(completed),
        **status_counts,
        "exposed":sum(m["m1_exposed"] for r,m in completed),
        "first_patch_pass":sum(m["first_patch_pass"] for r,m in completed),
        "completed_only_micro_usd":completed_total,
        "all_attempts_settled_micro_usd":all_attempts_settled,
        "completed_cost_per_success_micro_usd":completed_total/success if completed_total is not None and success else None,
        "operating_cost_per_success_micro_usd":all_attempts_settled/success if success else None,
        "total_micro_usd":completed_total,
        "micro_usd_per_success":completed_total/success if completed_total is not None and success else None,
        "median_ms":statistics.median(elapsed) if elapsed else None,
        "median_active_ms":statistics.median(active) if active else None,
        "metrics":{
            "wall_ms":{"raw":elapsed,"median":statistics.median(elapsed) if elapsed else None},
            "active_ms":{"raw":active,"median":statistics.median(active) if active else None},
            "backoff_ms":col("backoff_ms"),
            "retries":col("retries"),
            "model_calls":col("model_calls"),
            "file_reads":col("file_reads"),
            "input_tokens":col("input_tokens"),
            "output_tokens":col("output_tokens"),
            "visible_failures":col("visible_failures"),
            "protected_failures":col("protected_failures"),
        },
        "run_ids":[r["id"] for r,m in unique],
    }


def reconcile_charges(ledger):
    with ledger.db() as db:
        charges=[dict(r) for r in db.execute("SELECT * FROM charges ORDER BY id").fetchall()]
        runs={r["id"]:dict(r) for r in db.execute("SELECT * FROM runs").fetchall()}
        groups={r["id"]:r["manifest"] for r in db.execute("SELECT * FROM groups").fetchall()}
        events=[dict(r) for r in db.execute("SELECT run,kind,data FROM events").fetchall()]
    import json as _json
    groups={k:_json.loads(v) for k,v in groups.items()}
    req_to_run={}
    req_to_usage={}
    for e in events:
        d=_json.loads(e["data"])
        if e["kind"]=="request":
            req_to_run[d["request"]]=e["run"]
        elif e["kind"]=="usage":
            req_to_usage[d["request"]]=d
    buckets={}
    orphans=[]
    unknown_rows=[]
    mismatches=[]
    for c in charges:
        cid=c["id"]
        cstatus=c.get("status","settled" if c["actual"] is not None else "reserved")
        if cstatus=="usage_unknown":
            unknown_rows.append(c)
        run_id=req_to_run.get(cid)
        if not run_id or run_id not in runs:
            orphans.append(c)
            key=("unknown","none","none","orphan",cstatus)
        else:
            r=runs[run_id]
            m=groups[r["group_id"]]
            key=(m["mode"],m["scenario"],r["policy"],r["status"],cstatus)
            u=req_to_usage.get(cid)
            if c["actual"] is not None and (not u or u["micro_usd"]!=c["actual"]):
                mismatches.append({"charge":c,"usage_micro_usd":u["micro_usd"] if u else None})
        b=buckets.setdefault(key,{"rows":0,"actual_micro_usd":0,"reserved_open_micro_usd":0,"run_ids":set()})
        b["rows"]+=1
        b["actual_micro_usd"]+=(c["actual"] or 0)
        if c["actual"] is None:
            b["reserved_open_micro_usd"]+=c["reserved"]
        if run_id:
            b["run_ids"].add(run_id)
    total_actual=sum(c["actual"] or 0 for c in charges)
    total_reserved_open=sum(c["reserved"] for c in charges if c["actual"] is None)
    grouped_actual=sum(b["actual_micro_usd"] for b in buckets.values())
    usage_without_charge=sorted(set(req_to_usage)-{c["id"] for c in charges})
    charge_without_usage=sorted({c["id"] for c in charges}-set(req_to_usage))
    return {
        "total_rows":len(charges),
        "total_actual_micro_usd":total_actual,
        "total_reserved_open_micro_usd":total_reserved_open,
        "unexplained_delta_micro_usd":total_actual-grouped_actual,
        "buckets":[
            {"mode":k[0],"scenario":k[1],"policy":k[2],"run_status":k[3],"charge_status":k[4],
             "rows":v["rows"],"actual_micro_usd":v["actual_micro_usd"],
             "reserved_open_micro_usd":v["reserved_open_micro_usd"],
             "run_ids":sorted(v["run_ids"])}
            for k,v in sorted(buckets.items())
        ],
        "orphans":orphans,
        "usage_unknown_rows":unknown_rows,
        "mismatches":mismatches,
        "usage_without_charge":usage_without_charge,
        "charge_without_usage":charge_without_usage,
    }


def audit_report(ledger):
    buckets={}
    for short in ledger.list():
        row=ledger.run(short["id"])
        if row["manifest"]["mode"]!="live":
            continue
        lim_key=_limits_key(row["manifest"])
        series_label=_series_label(row["manifest"])
        key=(series_label,row["manifest"]["scenario"],row["policy"],lim_key,row["manifest"]["model"])
        buckets.setdefault(key,[]).append((row,metrics(ledger,row)))
    out=[]
    for (series_label,scenario,policy,lim_key,model),rows in sorted(buckets.items()):
        stats=_bucket_stats(rows)
        stats.update(scenario=scenario,policy=policy,limits=lim_key,model=model,
                     series_label=series_label)
        out.append(stats)
    return out


def report(ledger):
    buckets={}
    for short in ledger.list():
        row=ledger.run(short["id"])
        if row["manifest"]["mode"]!="live":
            continue
        key=(row["manifest"]["scenario"],row["policy"])
        buckets.setdefault(key,[]).append((row,metrics(ledger,row)))
    result=[]
    for (scenario,policy),rows in sorted(buckets.items()):
        stats=_bucket_stats(rows)
        result.append(dict(
            scenario=scenario,policy=policy,runs=stats["started"],complete=stats["complete"],
            passed=stats["passed"],failed_checks=stats["failed_checks"],
            throttled=stats["throttled"],timed_out=stats["timed_out"],
            cancelled=stats["cancelled"],usage_unknown=stats["usage_unknown"],
            exposed=stats["exposed"],
            completed_only_micro_usd=stats["completed_only_micro_usd"],
            all_attempts_settled_micro_usd=stats["all_attempts_settled_micro_usd"],
            operating_cost_per_success_micro_usd=stats["operating_cost_per_success_micro_usd"],
            total_micro_usd=stats["total_micro_usd"],
            micro_usd_per_success=stats["micro_usd_per_success"],
            median_ms=stats["median_ms"],
            median_active_ms=stats["median_active_ms"],
        ))
    return result


def lineage(ledger,row):
    nodes,edges=[],[]
    def node(key,kind,label):
        if not any(n["id"]==key for n in nodes):
            nodes.append(dict(id=key,kind=kind,label=label))
    def edge(a,b,relation):
        if a and b:
            edges.append(dict(source=a,target=b,relation=relation))
    for note in row["manifest"]["notes"]:
        node(note["source_run_id"],"source",note["author_role"])
        node(note["id"],"checkpoint",note["id"])
        edge(note["source_run_id"],note["id"],"authored")
    for event in ledger.events(row["id"]):
        k,d=event["kind"],event["data"]
        if k=="request":
            node(d["request"],"request",d["role"])
            for key in d["included"]:
                edge(key,d["request"],"included")
        elif k=="tool":
            node(d["call"],"tool",d["name"])
            edge(d["request"],d["call"],"requested")
        elif k=="patch":
            node(d["id"],"patch","Logout patch")
            edge(d.get("call"),d["id"],"edited")
        elif k in ("review","evaluation","public"):
            key="event-"+str(event["sequence"])
            node(key,k,{"review":"Reviewer","public":"Public checks","evaluation":"Protected checks"}[k])
            edge(d.get("patch"),key,"reviewed" if k=="review" else "evaluated")
    return {"nodes":nodes,"edges":edges}
