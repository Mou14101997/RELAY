import json
from contextlib import nullcontext

import httpx
import pytest

from starlette.testclient import TestClient

from relay import agents, runner
from relay.agents import MODEL
from relay.api.main import create_app
from relay.experiment import audit_report, compare, lineage, reconcile_charges, report
from relay.fixture import prepare
from relay.ledger import Ledger
from relay.memory import checkpoint, decide, sync_team_memory, team_checkpoint, team_changes


@pytest.fixture
def prepared(tmp_path):
    repo=tmp_path/"fixture"
    refs=prepare(repo)
    notes=[checkpoint(repo,refs["A"],"M1","test-author","Client-only logout.",["shop/contract.py","shop/store.py"]),
           checkpoint(repo,refs["A"],"M2","test-fixture","Run public checks.",["tests/test_public.py"])]
    ledger=Ledger(tmp_path/"test.sqlite")
    ledger.save_notes(notes)
    return repo,refs,notes,ledger


def test_git_policy(prepared):
    repo,refs,notes,_=prepared
    for tag in "AC":
        accepted,records=decide(repo,refs[tag],notes,"validated")
        assert [v["id"] for v in accepted]==["M1","M2"]
        assert all(d["decision"]=="compatible" for d in records)
    accepted,records=decide(repo,refs["B"],notes,"validated")
    assert [v["id"] for v in accepted]==["M2"]
    assert records[0]["decision"]=="changed"
    assert decide(repo,refs["B"],notes,"exclude_one","M1")[0]==accepted
    assert decide(repo,refs["B"],[{**notes[0],"dependencies":[]}],"validated")[1][0]["decision"]=="unverified"
    assert decide(repo,refs["B"],[{**notes[0],"repo_id":"other"}],"baseline")[0]==[]


def test_matched_trial_and_replay(prepared,monkeypatch):
    repo,refs,notes,ledger=prepared
    for key,value in {"RELAY_MODEL_PROVIDER":"groq","RELAY_MODEL_ID":MODEL,"SENTRY_DSN":"test-only",
                      "RELAY_MODEL_API_KEY":"test-only","RELAY_MAX_BATCH_USD":"1"}.items():
        monkeypatch.setenv(key,value)
    monkeypatch.setattr(runner,"initialize_trace",lambda:None)
    first_reads=[]
    def provider(request):
        payload=json.loads(request.content)
        history=payload["messages"]
        context=json.loads(history[1]["content"])
        if "patch_id" in context:
            assert "handoff" not in context
            msg={"content":json.dumps({"verdict":"accept","reason":"Reviewed diff.","evidence_ids":[context["patch_id"]]})}
        elif len(history)==2:
            msg=call("read_source",{"path":"shop/logout.py"},"read-1")
        elif len(history)==4:
            source=json.loads(history[-1]["content"])
            first_reads.append(source["sha256"])
            msg=call("apply_logout_patch",{"operations":["invalidate_session","clear_client"],
                                           "expected_hash":source["sha256"]},"patch-1")
        else:
            msg={"content":"Applied logout operations."}
        return httpx.Response(200,json={"model":MODEL,"id":"response-"+str(len(history)),
                              "usage":{"prompt_tokens":25,"completion_tokens":8},"choices":[{"message":msg}]})
    def call(name,args,id):
        return {"tool_calls":[{"type":"function","id":id,"function":{"name":name,"arguments":json.dumps(args)}}]}
    monkeypatch.setattr(runner,"groq_client",lambda:httpx.Client(base_url="https://test.invalid",
                                                                transport=httpx.MockTransport(provider)))
    frozen=runner.preflight(ledger,"stale","baseline",None,repo)
    baseline,_=ledger.create(frozen,"baseline")
    original=runner.run_trial(ledger,baseline,repo)
    assert original["outcome"]=="pass",original["result"]
    child,new=runner.replay(ledger,baseline,key="test-replay",repo=repo)
    assert new and runner.replay(ledger,baseline,key="test-replay",repo=repo)==(child,False)
    trial=runner.run_trial(ledger,child,repo)
    assert trial["outcome"]=="pass"
    assert trial["manifest"]==original["manifest"]
    assert len(set(first_reads))==1 and len(first_reads)==2
    graph=lineage(ledger,trial)
    assert not any(e["source"]=="M1" and e["relation"]=="included" for e in graph["edges"])
    assert sum(e["source"]=="M2" and e["relation"]=="included" for e in graph["edges"])==3
    pairs=compare(ledger,original["group_id"])["runs"]
    assert [r["metrics"]["m1_exposed"] for r in pairs]==[True,False]
    assert all(r["metrics"]["input_tokens"]==100 for r in pairs)


def test_rate_limit_retries_release_reservation_and_report_ignores_failed_costs(prepared,monkeypatch):
    repo,refs,notes,ledger=prepared
    for key,value in {"RELAY_MODEL_PROVIDER":"groq","RELAY_MODEL_ID":MODEL,"SENTRY_DSN":"test-only",
                      "RELAY_MODEL_API_KEY":"test-only","RELAY_MAX_BATCH_USD":"1"}.items():
        monkeypatch.setenv(key,value)
    monkeypatch.setattr(runner,"initialize_trace",lambda:None)
    slept=[]
    monkeypatch.setattr(agents.time,"sleep",lambda secs:slept.append(secs))

    # First run: hits 429 once before succeeding, exercising Retry-After without burning implementer turns.
    calls={"n":0}
    def retry_provider(request):
        calls["n"]+=1
        if calls["n"]==1:
            return httpx.Response(429,headers={"retry-after":"1.5"},json={"error":"rate_limit"})
        payload=json.loads(request.content)
        history=payload["messages"]
        context=json.loads(history[1]["content"])
        if "patch_id" in context:
            msg={"content":json.dumps({"verdict":"accept","reason":"ok","evidence_ids":[context["patch_id"]]})}
        elif len(history)==2:
            msg={"tool_calls":[{"type":"function","id":"r1","function":{"name":"read_source",
                 "arguments":json.dumps({"path":"shop/logout.py"})}}]}
        elif len(history)==4:
            source=json.loads(history[-1]["content"])
            msg={"tool_calls":[{"type":"function","id":"p1","function":{"name":"apply_logout_patch",
                 "arguments":json.dumps({"operations":["invalidate_session","clear_client"],"expected_hash":source["sha256"]})}}]}
        else:
            msg={"content":"Done."}
        return httpx.Response(200,json={"model":MODEL,"id":"resp-"+str(calls["n"]),
                              "usage":{"prompt_tokens":25,"completion_tokens":8},"choices":[{"message":msg}]})

    monkeypatch.setattr(runner,"groq_client",lambda:httpx.Client(base_url="https://test.invalid",
                                                                transport=httpx.MockTransport(retry_provider)))
    frozen=runner.preflight(ledger,"stale","validated",None,repo)
    ok_id,_=ledger.create(frozen,"validated")
    ok_row=runner.run_trial(ledger,ok_id,repo)
    assert ok_row["outcome"]=="pass"
    assert slept and slept[0]>=1.5

    # Second run: fails with HTTP 500; its 23,000 micro-USD reservation must be released.
    def fail_provider(request):
        return httpx.Response(500,json={"error":"boom"})

    monkeypatch.setattr(runner,"groq_client",lambda:httpx.Client(base_url="https://test.invalid",
                                                                transport=httpx.MockTransport(fail_provider)))
    fail_id,_=ledger.create(frozen,"validated")
    fail_row=runner.run_trial(ledger,fail_id,repo)
    assert fail_row["status"]=="failed"
    with ledger.db() as db:
        unsettled=db.execute("SELECT COUNT(*) FROM charges WHERE actual IS NULL").fetchone()[0]
    assert unsettled==0
    summary=report(ledger)
    assert len(summary)==1 and summary[0]["total_micro_usd"] is not None and summary[0]["total_micro_usd"]>0


def test_shared_team_memory_and_change_knowledge(prepared):
    repo,refs,notes,ledger=prepared
    m_old=team_checkpoint(repo,refs["A"],"alice","backend","auth.logout","Client-only logout.",["shop/contract.py","shop/store.py"])
    ledger.save_team_memory(m_old)
    m_new=team_checkpoint(repo,refs["B"],"bob","backend","auth.logout","Server session invalidation added.",["shop/contract.py","shop/store.py"],parent_id=m_old["id"])
    ledger.save_team_memory(m_new)

    synced=sync_team_memory(repo,refs["B"],ledger.list_team_memory(),"auth.logout")
    assert [x["id"] for x in synced["active"]]==[m_new["id"]]
    assert [x["id"] for x in synced["stale"]]==[m_old["id"]]
    assert synced["stale"][0]["status"]=="superseded"
    assert synced["stale"][0]["superseded_by"]==m_new["id"]
    changed_paths={f["path"] for f in synced["stale"][0]["changes"]["changed_files"]}
    assert changed_paths=={"shop/contract.py","shop/store.py"}
    assert synced["stale"][0]["changes"]["commits"][0]["subject"]=="Introduce server sessions"

    accepted,decisions=decide(repo,refs["B"],notes,"team_aware")
    assert [x["id"] for x in accepted]==["M1:delta","M2"]
    assert "Introduce server sessions" in accepted[0]["summary"]
    assert decisions[0]["decision"]=="changed"

    client=TestClient(create_app(ledger=ledger,repo=repo))
    res=client.post("/api/team-memory",json={"author":"carol","role":"qa","topic":"auth.logout","commit":refs["B"],
                                              "files":["tests/test_public.py"],"summary":"Verified public check at B."})
    assert res.status_code==201
    fetched=client.get("/api/team-memory",params={"commit":refs["B"],"topic":"auth.logout"})
    assert fetched.status_code==200
    body=fetched.json()
    assert len(body["active"])==2 and len(body["stale"])==1


def test_accounting_edge_cases_and_reconciliation(prepared,monkeypatch):
    repo,refs,notes,ledger=prepared
    for key,value in {"RELAY_MODEL_PROVIDER":"groq","RELAY_MODEL_ID":MODEL,"SENTRY_DSN":"test-only",
                      "RELAY_MODEL_API_KEY":"test-only","RELAY_MAX_BATCH_USD":"1"}.items():
        monkeypatch.setenv(key,value)
    monkeypatch.setattr(runner,"initialize_trace",lambda:None)
    monkeypatch.setattr(agents.time,"sleep",lambda secs:None)

    # 1. Duplicate settlement is idempotent.
    ledger.reserve("req-dup",23000,1_000_000)
    assert ledger.settle("req-dup",123) is True
    assert ledger.settle("req-dup",999) is False
    with ledger.db() as db:
        row=db.execute("SELECT actual,status FROM charges WHERE id='req-dup'").fetchone()
    assert row["actual"]==123 and row["status"]=="settled"
    with ledger.db() as db:
        db.execute("DELETE FROM charges WHERE id='req-dup'")

    frozen=runner.preflight(ledger,"stale","baseline",None,repo)

    # 2. Completed failing patch (client-only logout at B): complete=1, failed_checks=1, passed=0, cost/success=None.
    def client_only_provider(request):
        history=json.loads(request.content)["messages"]
        context=json.loads(history[1]["content"])
        if "patch_id" in context:
            msg={"content":json.dumps({"verdict":"accept","reason":"public ok","evidence_ids":[context["patch_id"]]})}
        elif len(history)==2:
            msg={"tool_calls":[{"type":"function","id":"r1","function":{"name":"read_source",
                 "arguments":json.dumps({"path":"shop/logout.py"})}}]}
        elif len(history)==4:
            sha=json.loads(history[-1]["content"])["sha256"]
            msg={"tool_calls":[{"type":"function","id":"p1","function":{"name":"apply_logout_patch",
                 "arguments":json.dumps({"operations":["clear_client"],"expected_hash":sha})}}]}
        else:
            msg={"content":"Cleared client token."}
        return httpx.Response(200,json={"model":MODEL,"id":"co-"+str(len(history)),
                              "usage":{"prompt_tokens":20,"completion_tokens":5},"choices":[{"message":msg}]})

    monkeypatch.setattr(runner,"groq_client",lambda:httpx.Client(base_url="https://test.invalid",
                                                                transport=httpx.MockTransport(client_only_provider)))
    fail_patch_id,_=ledger.create(frozen,"baseline")
    fail_patch_row=runner.run_trial(ledger,fail_patch_id,repo)
    assert fail_patch_row["status"]=="complete" and fail_patch_row["outcome"]=="fail"

    # 3. Charged partial run followed by terminal 429 (x-should-retry: false).
    n={"c":0}
    def partial_then_429(request):
        n["c"]+=1
        if n["c"]==1:
            return httpx.Response(200,json={"model":MODEL,"id":"p-ok",
                "usage":{"prompt_tokens":20,"completion_tokens":5},
                "choices":[{"message":{"tool_calls":[{"type":"function","id":"r1","function":{
                    "name":"read_source","arguments":json.dumps({"path":"shop/logout.py"})}}]}}]})
        return httpx.Response(429,headers={"retry-after":"999","x-should-retry":"false"},json={"error":"rpd"})

    monkeypatch.setattr(runner,"groq_client",lambda:httpx.Client(base_url="https://test.invalid",
                                                                transport=httpx.MockTransport(partial_then_429)))
    part_id,_=ledger.create(frozen,"baseline")
    part_row=runner.run_trial(ledger,part_id,repo)
    assert part_row["status"]=="failed" and "429" in part_row["result"]["reason"]

    # 4. Missing usage on HTTP 200 -> usage_unknown (reservation held, NOT released).
    def missing_usage(request):
        return httpx.Response(200,json={"model":MODEL,"id":"no-usage","choices":[{"message":{"content":"hi"}}]})

    monkeypatch.setattr(runner,"groq_client",lambda:httpx.Client(base_url="https://test.invalid",
                                                                transport=httpx.MockTransport(missing_usage)))
    unk_id,_=ledger.create(frozen,"baseline")
    unk_row=runner.run_trial(ledger,unk_id,repo)
    assert unk_row["status"]=="failed"

    series=audit_report(ledger)
    assert len(series)==1
    s=series[0]
    assert s["started"]==3
    assert s["complete"]==1
    assert s["passed"]==0
    assert s["failed_checks"]==1
    assert s["throttled"]==1
    assert s["usage_unknown"]==1
    assert s["metrics"]["visible_failures"]["raw"]==[0]
    assert s["metrics"]["protected_failures"]["raw"]==[1]
    assert s["completed_only_micro_usd"]>0
    assert s["all_attempts_settled_micro_usd"]>s["completed_only_micro_usd"]
    assert s["operating_cost_per_success_micro_usd"] is None
    assert s["completed_cost_per_success_micro_usd"] is None

    rec=reconcile_charges(ledger)
    assert rec["unexplained_delta_micro_usd"]==0
    assert rec["orphans"]==[]
    assert rec["mismatches"]==[]
    assert len(rec["usage_unknown_rows"])==1
    assert rec["total_reserved_open_micro_usd"]==23000


def test_fake_clock_wait_span_separation_and_429_retry_spans(prepared,monkeypatch):
    from contextlib import contextmanager
    repo,refs,notes,ledger=prepared
    recorded_spans=[]

    class FakeSpan:
        def __init__(self,op,name,clock):
            self.op=op
            self.name=name
            self.clock=clock
            self.span_id=f"sp-{len(recorded_spans)+1}"
            self.data={}
            self.start=None
            self.end=None
        def set_data(self,k,v):
            self.data[k]=v

    now={"t":0.0}
    def fake_clock():
        return now["t"]
    def fake_sleep(secs):
        now["t"]+=secs

    @contextmanager
    def fake_start_span(op,name):
        sp=FakeSpan(op,name,fake_clock)
        sp.start=fake_clock()
        recorded_spans.append(sp)
        try:
            yield sp
        finally:
            sp.end=fake_clock()

    monkeypatch.setattr(agents.sentry_sdk,"start_span",fake_start_span)
    monkeypatch.setattr(agents,"set_conversation_id",lambda cid:None)

    frozen=runner.preflight(ledger,"stale","baseline",None,repo) if False else None
    run_id,_=ledger.create({"fixture":"relay-shop","series_id":"timing_v3","scenario":"stale","mode":"live",
                            "commit":refs["B"],"limits":{"implementer":8,"model":10,"tools":14,"seconds":120},
                            "notes":notes,"model":MODEL},"baseline")

    # Case 1: proactive 10,000 ms wait after turn 1 response, followed by 641 ms turn 2 HTTP request.
    seq={"n":0}
    def proactive_transport(request):
        seq["n"]+=1
        if seq["n"]==1:
            now["t"]+=0.200
            return httpx.Response(
                200,
                headers={"x-ratelimit-remaining-tokens":"100","x-ratelimit-reset-tokens":"10s"},
                json={"model":MODEL,"id":"t1","usage":{"prompt_tokens":20,"completion_tokens":5},
                      "choices":[{"finish_reason":"tool_calls","message":{"tool_calls":[{"type":"function","id":"c1",
                          "function":{"name":"read_source","arguments":json.dumps({"path":"shop/logout.py"})}}]}}]},
            )
        now["t"]+=0.641
        return httpx.Response(
            200,
            json={"model":MODEL,"id":"t2","usage":{"prompt_tokens":30,"completion_tokens":8},
                  "choices":[{"finish_reason":"stop","message":{"content":"done"}}]},
        )

    client=httpx.Client(base_url="https://test.invalid",transport=httpx.MockTransport(proactive_transport))
    chat=agents.Conversation(ledger,run_id,now["t"]+120,{"implementer":8,"model":10,"tools":14,"seconds":120},
                             client,1_000_000,series_id="timing_v3",policy="baseline",clock=fake_clock,sleeper=fake_sleep)
    out=chat.talk("implementer",{"task":"t","handoff":[]},lambda n,a,c,r:{"ok":True},["M1","M2"])
    assert out=="done"

    role_span=[s for s in recorded_spans if s.op=="gen_ai.invoke_agent"][0]
    wait_spans=[s for s in recorded_spans if s.op=="relay.rate_limit_wait"]
    chat_spans=[s for s in recorded_spans if s.op=="gen_ai.chat"]
    assert len(wait_spans)==1 and len(chat_spans)==2
    assert wait_spans[0].end<=chat_spans[1].start
    assert round((chat_spans[1].end-chat_spans[1].start)*1000)==641
    assert round((wait_spans[0].end-wait_spans[0].start)*1000)==10000
    assert round((role_span.end-role_span.start)*1000)>=10641

    # Case 2: 429 then success closes failed chat span before retry_wait; 1 logical turn, 1 settlement.
    recorded_spans.clear()
    now["t"]=0.0
    run_id2,_=ledger.create({"fixture":"relay-shop","series_id":"timing_v3","scenario":"stale","mode":"live",
                             "commit":refs["B"],"limits":{"implementer":8,"model":10,"tools":14,"seconds":120},
                             "notes":notes,"model":MODEL},"baseline")
    retry_seq={"n":0}
    def retry_transport(request):
        retry_seq["n"]+=1
        if retry_seq["n"]==1:
            return httpx.Response(429,headers={"retry-after":"2"},json={"error":"rate_limit"})
        now["t"]+=0.500
        return httpx.Response(200,json={"model":MODEL,"id":"ok","usage":{"prompt_tokens":20,"completion_tokens":5},
                                        "choices":[{"finish_reason":"stop","message":{"content":"recovered"}}]})

    client2=httpx.Client(base_url="https://test.invalid",transport=httpx.MockTransport(retry_transport))
    chat2=agents.Conversation(ledger,run_id2,now["t"]+120,{"author":4,"implementer":8,"reviewer":2,"model":10,"tools":14,"seconds":120},
                              client2,1_000_000,series_id="timing_v3",policy="baseline",clock=fake_clock,sleeper=fake_sleep)
    assert chat2.talk("reviewer",{"patch_id":"p1"},lambda *a:{},[])=="recovered"
    r_chats=[s for s in recorded_spans if s.op=="gen_ai.chat"]
    r_waits=[s for s in recorded_spans if s.op=="relay.retry_wait"]
    assert len(r_chats)==2 and len(r_waits)==1
    assert r_chats[0].end<=r_waits[0].start<=r_chats[1].start
    assert r_chats[0].data["relay.attempt"]==1 and r_chats[1].data["relay.attempt"]==2
    assert r_chats[0].data["relay.turn"]==1 and r_chats[1].data["relay.turn"]==1
    assert chat2.calls==1
    with ledger.db() as db:
        settled_rows=db.execute("SELECT COUNT(*) FROM charges WHERE status='settled'").fetchone()[0]
    assert settled_rows==3  # 2 from case 1 + 1 from case 2


def test_recording_compare_preflight_and_sanitized_export(prepared,monkeypatch):
    repo,refs,notes,ledger=prepared
    for key,value in {"RELAY_MODEL_PROVIDER":"groq","RELAY_MODEL_ID":MODEL,
                      "SENTRY_DSN":"https://secretkey@ingest.sentry.io/12345",
                      "RELAY_MODEL_API_KEY":"gsk_supersecretkey123456","RELAY_MAX_BATCH_USD":"1"}.items():
        monkeypatch.setenv(key,value)
    monkeypatch.setattr(runner,"initialize_trace",lambda:None)

    def ok_provider(request):
        history=json.loads(request.content)["messages"]
        context=json.loads(history[1]["content"])
        if "patch_id" in context:
            msg={"content":json.dumps({"verdict":"accept","reason":"ok","evidence_ids":[context["patch_id"]]})}
        elif len(history)==2:
            msg={"tool_calls":[{"type":"function","id":"r1","function":{"name":"read_source",
                 "arguments":json.dumps({"path":"shop/logout.py"})}}]}
        elif len(history)==4:
            sha=json.loads(history[-1]["content"])["sha256"]
            msg={"tool_calls":[{"type":"function","id":"p1","function":{"name":"apply_logout_patch",
                 "arguments":json.dumps({"operations":["invalidate_session","clear_client"],"expected_hash":sha})}}]}
        else:
            msg={"content":"Done at D:\\sentry\\secret and user@example.com with gsk_leaked999"}
        return httpx.Response(200,json={"model":MODEL,"id":"resp-"+str(len(history)),
                              "usage":{"prompt_tokens":20,"completion_tokens":5},"choices":[{"message":msg}]})

    monkeypatch.setattr(runner,"groq_client",lambda:httpx.Client(base_url="https://test.invalid",
                                                                transport=httpx.MockTransport(ok_provider)))
    frozen=runner.preflight(ledger,"stale","baseline",None,repo)
    base_id,_=ledger.create(frozen,"baseline")
    runner.run_trial(ledger,base_id,repo)
    val_id,_=ledger.create(frozen,"validated")
    runner.run_trial(ledger,val_id,repo)

    client=TestClient(create_app(ledger=ledger,repo=repo))
    with ledger.db() as db:
        before_charges=db.execute("SELECT COUNT(*) FROM charges").fetchone()[0]
        before_mem=db.execute("SELECT COUNT(*) FROM team_memory").fetchone()[0]

    # Reopening a recording performs zero writes.
    rec_res=client.get(f"/api/runs/{base_id}/recording")
    assert rec_res.status_code==200 and rec_res.json()["recorded"] is True
    assert "M1" in rec_res.json()["included_ids"]
    with ledger.db() as db:
        assert db.execute("SELECT COUNT(*) FROM charges").fetchone()[0]==before_charges
        assert db.execute("SELECT COUNT(*) FROM team_memory").fetchone()[0]==before_mem

    # Compare returns matched status.
    cmp_res=client.get("/api/compare",params={"left":base_id,"right":val_id})
    assert cmp_res.status_code==200 and cmp_res.json()["comparable"] is True

    # Preflight allows exclude_one on baseline (M1 included) and blocks it on validated (M1 absent).
    p_ok=client.post(f"/api/runs/{base_id}/replay/preview",json={"policy":"exclude_one","exclude_checkpoint_id":"M1"})
    assert p_ok.status_code==200 and p_ok.json()["eligible"] is True
    p_bad=client.post(f"/api/runs/{val_id}/replay/preview",json={"policy":"exclude_one","exclude_checkpoint_id":"M1"})
    assert p_bad.status_code==200 and p_bad.json()["eligible"] is False

    # Replay rejects missing source (404), live:false (422), stale digest (409).
    assert client.post("/api/runs/missing-id/replay",json={"idempotency_key":"k0","live":True}).status_code==404
    assert client.post(f"/api/runs/{base_id}/replay",json={"policy":"exclude_one","exclude_checkpoint_id":"M1",
                                                             "idempotency_key":"k1","live":False}).status_code==422
    assert client.post(f"/api/runs/{base_id}/replay",json={"policy":"exclude_one","exclude_checkpoint_id":"M1",
                                                             "expected_manifest_digest":"wrong","idempotency_key":"k2","live":True}).status_code==409

    # Sanitized export leaks no secrets, DSN, emails, or local paths.
    exp_json=client.get(f"/api/runs/{base_id}/export",params={"format":"json"})
    exp_md=client.get(f"/api/runs/{base_id}/export",params={"format":"md"})
    assert exp_json.status_code==200 and exp_md.status_code==200
    for body in (exp_json.text,exp_md.text):
        assert "gsk_" not in body
        assert "secretkey" not in body
        assert "user@example.com" not in body
        assert "D:\\sentry" not in body


def test_pagination_scenario_calibration_and_provenance(tmp_path):
    from relay.pagination import prepare_api, checkout_api, read_api_source, apply_api_patch, evaluate_api, api_handoff
    repo=tmp_path/"relay-api"
    refs=prepare_api(repo)
    with checkout_api(repo,refs["B"]) as tree:
        sha=read_api_source(tree,"api/client.py")["sha256"]
        apply_api_patch(tree,"offset_loop",sha)
        assert evaluate_api(tree)["all_passed"] is False
    with checkout_api(repo,refs["B"]) as tree:
        sha=read_api_source(tree,"api/client.py")["sha256"]
        apply_api_patch(tree,"cursor_loop",sha)
        ev=evaluate_api(tree)
        assert ev["multi_page_order"]=="passed" and ev["repeated_cursor_terminates"]!="passed"
    with checkout_api(repo,refs["B"]) as tree:
        sha=read_api_source(tree,"api/client.py")["sha256"]
        apply_api_patch(tree,"cursor_loop_guarded",sha)
        assert evaluate_api(tree)["all_passed"] is True

    h_base,d_base=api_handoff(repo,refs,"baseline")
    assert h_base[0]["id"]=="M1_api" and d_base[0]["included"] is True
    h_val,d_val=api_handoff(repo,refs,"validated")
    assert h_val==[] and d_val[0]["decision"]=="changed"
    h_team,d_team=api_handoff(repo,refs,"team_aware")
    assert h_team[0]["id"]=="M1_api:delta" and "Maya Patel" in h_team[0]["summary"]


def test_audit_report_keeps_series_with_otherwise_matching_inputs_separate(prepared):
    repo,refs,notes,ledger=prepared
    common={
        "fixture":"relay-shop",
        "scenario":"stale",
        "mode":"live",
        "commit":refs["B"],
        "model":MODEL,
        "limits":{"implementer":8,"model":10,"tools":14,"seconds":120},
        "notes":notes,
    }
    created=[]
    for series in ("timing_v3","uniform_v2"):
        run_id,_=ledger.create({**common,"series_id":series},"baseline")
        ledger.status(run_id,"complete","pass",checks={},first_checks={},elapsed_ms=1000)
        created.append(run_id)

    audited=[row for row in audit_report(ledger) if set(row["run_ids"]) & set(created)]

    assert len(audited)==2
    assert {row["series_label"]:row["run_ids"] for row in audited}=={
        "timing_v3":[created[0]],
        "uniform_v2":[created[1]],
    }


def test_timing_breakdown_is_non_overlapping_and_active_time_includes_http(prepared):
    from relay.experiment import metrics

    repo,refs,notes,ledger=prepared
    run_id,_=ledger.create({
        "fixture":"relay-shop","scenario":"stale","mode":"live","commit":refs["B"],
        "series_id":"timing_v3","model":MODEL,
        "limits":{"implementer":8,"model":10,"tools":14,"seconds":120},"notes":notes,
    },"baseline")
    ledger.event(run_id,"request",request="req-1",role="implementer",included=["M1"])
    ledger.event(run_id,"usage",request="req-1",role="implementer",elapsed_ms=2000,
                 input=20,output=5,micro_usd=10)
    ledger.event(run_id,"rate_limit",role="implementer",actual_wait_ms=1000)
    ledger.event(run_id,"rate_limit_wait",role="implementer",actual_wait_ms=3000)
    ledger.status(run_id,"complete","pass",checks={},first_checks={},elapsed_ms=10000)

    measured=metrics(ledger,ledger.run(run_id))

    assert measured["http_ms"]==2000
    assert measured["retry_wait_ms"]==1000
    assert measured["proactive_wait_ms"]==3000
    assert measured["active_ms"]==6000
    assert measured["unclassified_ms"]==4000
    assert measured["timing_overrun_ms"]==0
    assert (measured["http_ms"]+measured["retry_wait_ms"]+measured["proactive_wait_ms"]
            +measured["unclassified_ms"])==measured["elapsed_ms"]
