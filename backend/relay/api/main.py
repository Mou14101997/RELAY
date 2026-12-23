import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from starlette.applications import Starlette
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

load_dotenv(".env")
from .. import experiment, runner
from ..agents import configuration
from ..fixture import REPO, prepare
from ..ledger import Ledger
from ..memory import sync_team_memory, team_checkpoint


def create_app(ledger=None, repo=REPO):
    ledger = ledger or Ledger()
    pool = ThreadPoolExecutor(max_workers=1)

    @asynccontextmanager
    async def lifespan(app):
        runner.recover(ledger)
        yield
        pool.shutdown(wait=True)

    async def scenarios(request):
        try:
            configuration()
            reason = None if ledger.notes() else "Prepare and freeze the author handoff first."
        except ValueError as exc:
            reason = str(exc)
        return JSONResponse(dict(scenarios=list(runner.SCENARIOS), policies=runner.POLICIES,
                                 disabled=reason,budget_usd=os.getenv("RELAY_MAX_BATCH_USD") or None))

    async def team_memory(request):
        prepare(repo)
        if request.method == "GET":
            commit = request.query_params.get("commit", "B")
            topic = request.query_params.get("topic")
            return JSONResponse(sync_team_memory(repo, commit, ledger.list_team_memory(topic), topic))
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).hostname not in ("127.0.0.1", "localhost", "::1"):
            return JSONResponse({"error": "Local requests only"}, 403)
        if request.headers.get("content-type", "").split(";")[0] != "application/json":
            return JSONResponse({"error": "Expected JSON"}, 415)
        data = await request.json()
        entry = team_checkpoint(
            repo,
            data.get("commit", "A"),
            data.get("author", ""),
            data.get("role", "developer"),
            data.get("topic", "auth.logout"),
            data.get("summary", ""),
            data.get("files", []),
            data.get("parent_id"),
        )
        ledger.save_team_memory(entry)
        return JSONResponse(entry, 201)

    async def runs(request):
        return JSONResponse(ledger.list())

    async def detail(request):
        row=ledger.run(request.path_params["id"])
        return JSONResponse({**row,"metrics":experiment.metrics(ledger,row)})

    async def recording_view(request):
        return JSONResponse(experiment.recording(ledger,request.path_params["id"]))

    async def compare_view(request):
        left=request.query_params.get("left")
        right=request.query_params.get("right")
        if not left or not right:
            raise ValueError("Provide both left and right run IDs")
        return JSONResponse(experiment.compare_runs(ledger,left,right))

    async def export_run(request):
        fmt=request.query_params.get("format","json")
        if fmt not in ("json","md"):
            raise ValueError("format must be json or md")
        data=experiment.export_sanitized(ledger,request.path_params["id"],fmt)
        if fmt=="md":
            return PlainTextResponse(data,media_type="text/markdown",
                                     headers={"Content-Disposition":"attachment; filename=relay-run.md"})
        return JSONResponse(data,headers={"Content-Disposition":"attachment; filename=relay-run.json"})

    async def replay_preview(request):
        if request.headers.get("content-type","").split(";")[0]!="application/json":
            return JSONResponse({"error":"Expected JSON"},415)
        data=await request.json()
        if not isinstance(data,dict):
            raise ValueError("Expected JSON object")
        policy=data.get("policy","exclude_one")
        excluded=data.get("exclude_checkpoint_id","M1" if policy=="exclude_one" else None)
        return JSONResponse(runner.replay_preview(ledger,request.path_params["id"],policy,excluded,repo))

    async def events(request):
        run=request.path_params["id"]
        ledger.run(run)
        return JSONResponse(ledger.events(run,int(request.query_params.get("after",0))))

    async def lineage(request):
        return JSONResponse(experiment.lineage(ledger,ledger.run(request.path_params["id"])))

    async def group(request):
        result=experiment.compare(ledger,request.path_params["id"])
        if request.url.path.endswith("export"):
            if request.query_params.get("format")=="csv":
                return PlainTextResponse(experiment.export_csv(result),media_type="text/csv",
                                         headers={"Content-Disposition":"attachment; filename=relay-comparison.csv"})
            return JSONResponse(result,headers={"Content-Disposition":"attachment; filename=relay-comparison.json"})
        return JSONResponse(result)

    async def submit(request):
        origin=request.headers.get("origin")
        if origin and urlsplit(origin).hostname not in ("127.0.0.1","localhost","::1"):
            return JSONResponse({"error":"Local requests only"},403)
        if request.headers.get("content-type","").split(";")[0]!="application/json":
            return JSONResponse({"error":"Expected JSON"},415)
        data=await request.json()
        allowed_fields={"scenario","policy","exclude_checkpoint_id","idempotency_key","expected_manifest_digest","live"}
        if not isinstance(data,dict) or set(data)-allowed_fields:
            raise ValueError("Unexpected request fields")
        if "live" in data and data["live"] is not True:
            raise ValueError("Set live: true to explicitly start a paid provider run")
        policy=data.get("policy","baseline")
        key=data.get("idempotency_key")
        if not isinstance(key,str) or not 1<=len(key)<=150:
            raise ValueError("Expected an idempotency key")
        excluded=data.get("exclude_checkpoint_id")
        if "id" in request.path_params:
            run,new=runner.replay(ledger,request.path_params["id"],policy,excluded,key,repo=repo,
                                  expected_manifest_digest=data.get("expected_manifest_digest"))
        else:
            frozen=runner.preflight(ledger,data.get("scenario"),policy,excluded,repo=repo)
            run,new=ledger.create(frozen,policy,excluded,key=key)
        if new:
            pool.submit(runner.run_trial,ledger,run,repo)
        return JSONResponse({"id":run},202)

    def failure(request,exc):
        code=404 if isinstance(exc,KeyError) else 409 if isinstance(exc,RuntimeError) else 422
        return JSONResponse({"error":"Unknown record" if code==404 else str(exc)},code)

    routes=[Route("/api/scenarios",scenarios),Route("/api/runs",runs),Route("/api/runs",submit,methods=["POST"]),
            Route("/api/runs/{id}",detail),Route("/api/runs/{id}/recording",recording_view),
            Route("/api/runs/{id}/export",export_run),Route("/api/runs/{id}/events",events),
            Route("/api/runs/{id}/lineage",lineage),
            Route("/api/runs/{id}/replay/preview",replay_preview,methods=["POST"]),
            Route("/api/runs/{id}/replay",submit,methods=["POST"]),
            Route("/api/compare",compare_view),
            Route("/api/groups/{id}/compare",group),Route("/api/groups/{id}/export",group),
            Route("/api/team-memory",team_memory,methods=["GET","POST"])]
    assets=Path(__file__).resolve().parents[3]/"frontend"/"dist"
    if assets.is_dir():
        routes.append(Mount("/",app=StaticFiles(directory=assets,html=True)))
    app=Starlette(routes=routes,lifespan=lifespan,exception_handlers={t:failure for t in (KeyError,ValueError,RuntimeError)})
    app.add_middleware(TrustedHostMiddleware,allowed_hosts=["localhost","127.0.0.1","[::1]","testserver"])
    return app


app=create_app()
