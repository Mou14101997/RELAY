# RELAY

**Git-validated agent handoff memory, offline replay, and Sentry span attribution for coding agents.**

> *The first page came back with a cursor. The next page came back with the same cursor. What should the client do? **Stop.***  
> *I gave a coding agent a migration note and pointed it at the spec. Three times in a row, it shipped a patch that kept looping.*

**RELAY** investigates how much of yesterday's handoff advice a coding agent should trust after a teammate changes the code. It stores each memory note alongside its author, source commit, and exact SHA-256 hashes of the files it depends on. At the next handoff, RELAY compares those dependencies against the target Git revision, records which checkpoints actually entered the assembled model request, separates client-side rate-limit/retry waits from `gen_ai.chat` spans in Sentry, and lets anyone replay every investigation **offline at zero provider cost**.

- **Demo Video (3:26, 1080p):** https://youtu.be/_oFkVwBIkus
- **Repository:** https://github.com/Mou14101997/RELAY
- **Challenge Entry:** [SUBMISSION.md](SUBMISSION.md) (Sentry Agent Tracing Challenge, `#sentrychallenge`)

![RELAY Investigation dashboard showing Git validated run f3500da0 with 6-step Memory Lifecycle and timing breakdown](artifacts/dashboard-screenshots/relay-01-investigation-lifecycle.png)

---

## Key Results

### 1. Offset → Cursor Pagination Migration (`relay-api`, `pagination_v1`)

Four memory policies × `n = 3` completed trials (`12` completed total + `1` preserved DNS failure at `$0`, implementer-only on Groq `openai/gpt-oss-20b`, Commit `B` `5febb436`):

| Policy | What reached the agent | Passed / completed | Cost per pass | Avg in / out tokens | Avg reads | Bad patches |
|---|---|---:|---:|---|---:|---:|
| **`baseline`** | Original offset note `M1_api` | **1 / 3 (33%)** | `$0.001427` | `2,529 / 292` | `1.7` | `2` |
| **`exclude_one`** | `M1_api` removed manually | **3 / 3 (100%)** | **`$0.000553`** | `2,889 / 336` | `3.0` | `0` |
| **`validated`** | Git rejected stale `M1_api` | **3 / 3 (100%)** | **`$0.000560`** | `2,889 / 336` | `3.0` | `0` |
| **`team_aware`** | Delta pointing to `api/spec.py` | **0 / 3 (0%)** | Undefined | `2,320 / 291` | `2.0` | `3` |

- **`validated` cost `+17.7%` more per batch (`$0.001679` vs `$0.001427`) and `−60.8%` less per passing patch (`$0.000560` vs `$0.001427`) than `baseline`.**
- Across the 9 runs with file-level logging (3 early pilots lacked `read_paths`), **5 / 5 runs that opened `api/server.py` passed all 4 checks**.
- **Negative control — Commit `C` (`7b2c8c4c`, README-only edit):** Both `validated` and `team_aware` returned `compatible` and **retained `M1_api`** (`Tracked files unchanged`).

![RELAY Benchmarks view showing offset to cursor migration results and Commit C negative control retaining M1_api](artifacts/dashboard-screenshots/relay-03-benchmarks-control-c.png)

### 2. Sentry Span Separation (`uniform_v2` → `timing_v3`)

- **Before (`uniform_v2`, trace `951900ca8ae345e9820b896728e65d57`):** Nested reviewer `gen_ai.chat` span `99776205933e6432` reported **`10,654.49 ms`** while its Groq HTTP request lasted **`641 ms`** (`10,013.49 ms` outside HTTP) because `_rate_limit_pause()` slept inside `gen_ai.chat`.
- **After (`timing_v3`, trace `33127d73fad84c33a262f839839f5f5c`):** Moved both proactive pauses (`relay.rate_limit_wait`) and reactive `429` backoffs (`relay.retry_wait`) into dedicated sibling spans outside `gen_ai.chat`. All **14 `relay.retry_wait` spans** in `timing_v3` and **3 in `pagination_v1` `team_aware`** now sit cleanly outside chat:
  - Example `timing_v3` reviewer: `84.62 ms` failed `gen_ai.chat` → **`6.09 s` `relay.retry_wait`** → `605.04 ms` succeeded `gen_ai.chat` (`540 / 189` tokens).
  - Example `pagination_v1` `team_aware` (`79ff7db6ddde487b94d089369d9f68e8`): **`18.49 s`** (`6.11 + 6.07 + 6.30 s`) in 3 sibling `relay.retry_wait` spans out of `21.22 s` (`21.907 s` local wall, `84.4%` pure waiting).

| BEFORE — Inflated `10.65 s` `gen_ai.chat` (`951900ca8ae3`) | AFTER — Sibling `relay.retry_wait` spans (`33127d73fad8`) |
|---|---|
| ![Sentry trace 951900ca8ae3 before fix](artifacts/sentry-screenshots/sentry-01-before-951900ca.png) | ![Sentry trace 33127d73fad8 after fix](artifacts/sentry-screenshots/sentry-02-after-33127d73.png) |

### 3. Cost Reconciliation & Audit

- **Combined lifetime measured spend:** **`$0.019291`** (`$0.013165` across `91` reconciled `relay-shop` SQLite charge rows + `$0.006126` across `relay-api`).
- **Reservation states:** `reserved`, `settled`, and `usage_unknown` — unbilled `HTTP 429`, non-2xx, and connect failures call `release()` so failed calls never leak local budget (`0` unsettled, `0` unexplained).
- **Honest sample caveat:** `n = 3` completed runs per policy on `pagination_v1` and `n = 1` per policy on `timing_v3` (`4/4` passed `6/6` checks).

---

## Architecture & Span Hierarchy

```mermaid
flowchart TD
    T["relay.run (relay.trial / relay.pagination)"] --> H["relay.memory.validate (handoff)"]
    T --> I["gen_ai.invoke_agent (implementer)"]
    I --> C1["gen_ai.chat (attempt 1)"]
    I --> W["relay.retry_wait / relay.rate_limit_wait"]
    I --> C2["gen_ai.chat (attempt 2, if retried)"]
    I --> TL["gen_ai.execute_tool (read_source / patch / test)"]
    T --> R["gen_ai.invoke_agent (reviewer, relay-shop only)"]
    T --> E["relay.evaluate (protected checks)"]
```

### Repository Layout

```text
backend/relay/
  agents.py        Span-separated Groq runner, monotonic clock, header-aware 429 retries
  ledger.py        SQLite ledger (reserved / settled / usage_unknown) + team_memory CRUD
  memory.py        Git SHA-256 dependency checks, team_changes, and team_aware deltas
  runner.py        Uniform timing_v3 limits, frozen manifests, isolated counterfactual replay
  experiment.py    Charge reconciliation, audit reports, provenance, sanitized export
  pagination.py    Isolated relay-api offset -> cursor migration fixture & evaluator
  calibration.py   Offline evaluator calibration against known synthetic patches
  smoke.py         Two-request live Sentry/Groq smoke verification
  cli.py           CLI commands (prepare, calibrate, author, run, replay, audit, dry-run, ...)
  api/main.py      FastAPI read-only replay, comparison, preflight & team-memory endpoints
frontend/
  src/main.tsx     Warm offline replay dashboard (Investigation, Compare, Benchmarks)
  src/style.css    Espresso/parchment/amber/sage/rust palette (no cyan, blue, or purple)
  public/snapshot.json  Sanitized offline recording bundle (zero credentials)
tests/
  test_investigation.py  Fake-clock wait spans, 429 retries, accounting, controls, exports
  test_milestone.py      Fixture controls, tool operations, and mock smoke tests
artifacts/
  sentry-traces/         5 raw sanitized Sentry Cloud trace JSONs
  sentry-screenshots/    5 real Sentry Cloud waterfall & Conversations captures
  dashboard-screenshots/ 5 redesigned RELAY replay dashboard captures
```

---

## Quick Start (Offline — Zero Credits Required)

Requires **Python 3.11+**, **Git**, and **Node.js 22.12+** (only if rebuilding the frontend).

```powershell
# 1. Install backend and run the full offline test suite (14 tests)
python -m venv .venv
.\.venv\Scripts\python -m pip install -e "./backend[dev]"
.\.venv\Scripts\python -m relay.cli prepare --fixture relay-shop
.\.venv\Scripts\python -m relay.cli calibrate
.\.venv\Scripts\python -m pytest

# 2. Build and serve the warm offline replay dashboard
Push-Location frontend
npm ci
npm run build
Pop-Location
.\.venv\Scripts\python -m uvicorn relay.api.main:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000` to explore:
- **Investigation tab:** 6-step Memory Lifecycle (`Created → Modified → Detection → Policy → Patch → Verdict`), separated HTTP vs retry-wait timing bar, playback scrubber, Memory Provenance (`Invalidated by 21be9a77` vs preserved `M2`), Sentry Conversations IDs, protected checks, and trace-linked patch diff.
- **Benchmarks tab:** Full `pagination_v1` Correctness vs Cost comparison, Commit-`C` negative control cards, and all `13` raw trial records (including read-path order and the preserved `$0` DNS failure).
- **Offline fallback:** Serving `frontend/dist/` statically works with no backend at all by loading `snapshot.json` in read-only mode.

---

## Live Tracing & Experiments (Optional)

Copy `.env.example` to `.env` and set your own keys (never commit `.env`):
- `RELAY_MODEL_PROVIDER=groq`
- `RELAY_MODEL_API_KEY=<your-groq-key>`
- `RELAY_MODEL_ID=openai/gpt-oss-20b`
- `SENTRY_DSN=<your-sentry-dsn>`
- `RELAY_MAX_BATCH_USD=1.00`

```powershell
# Verify live Groq + Sentry ingestion (2 requests max)
.\.venv\Scripts\python -m relay.cli smoke --live

# Author checkpoint, freeze, run policies, replay, and audit
.\.venv\Scripts\python -m relay.cli author
.\.venv\Scripts\python -m relay.cli freeze --author-run AUTHOR_RUN_ID
.\.venv\Scripts\python -m relay.cli run --scenario stale --policy baseline
.\.venv\Scripts\python -m relay.cli replay-preview --run BASELINE_RUN_ID --exclude M1
.\.venv\Scripts\python -m relay.cli replay --run BASELINE_RUN_ID --exclude M1
.\.venv\Scripts\python -m relay.cli audit
.\.venv\Scripts\python -m relay.cli report
.\.venv\Scripts\python -m relay.cli dry-run
.\.venv\Scripts\python -m relay.cli export-run --run RUN_ID --format json
```

### Shared Team Memory Commands

```powershell
.\.venv\Scripts\python -m relay.cli team-add --help
.\.venv\Scripts\python -m relay.cli team-sync --help
.\.venv\Scripts\python -m relay.cli run --scenario stale --policy team_aware
```

### API Endpoints (`backend/relay/api/main.py`)

- `GET /api/runs/{id}/recording` — redacted manifest, ordered events, trace IDs, and results
- `GET /api/runs/{id}/lineage` — evidence-backed lineage graph
- `GET /api/compare?left={id}&right={id}` — side-by-side phase timings, diff, exposure, and mismatches
- `POST /api/runs/{id}/replay/preview` — read-only manifest & quota preflight
- `POST /api/runs/{id}/replay` — explicit isolated child replay (requires `live: true` + `expected_manifest_digest` + `idempotency_key`)
- `GET /api/runs/{id}/export` — sanitized JSON or Markdown export
- `GET/POST /api/team-memory` — shared team checkpoint ledger

---

## Verified Sentry Trace Index

- **`relay-shop` `uniform_v2` `validated` (BEFORE fix):** `951900ca8ae345e9820b896728e65d57` (`21.26 s`, `21` spans)
- **`relay-shop` `timing_v3` `exclude_one` (AFTER fix):** `33127d73fad84c33a262f839839f5f5c` (`26.65 s`, `25` spans)
- **`relay-shop` `timing_v3` `baseline`:** `9f6d466e29a7452080ff600f04e9164c`
- **`relay-shop` `timing_v3` `validated`:** `07c912b46ecd4b7981c6c666f05710f1`
- **`relay-shop` `timing_v3` `team_aware`:** `89021d7f4a7d4474bc70d8fcc86eb217`
- **`relay-api` `pagination_v1` `baseline` pilot:** `85215b8494414b7996fbfa9096baf75f` (`2.79 s`, `11` spans, `3/4` fail)
- **`relay-api` `pagination_v1` `validated` pilot:** `a30293f3ba8e4811afb2979eb7026f5d` (`3.61 s`, `13` spans, `4/4` pass)
- **`relay-api` `pagination_v1` `team_aware` pilot:** `79ff7db6ddde487b94d089369d9f68e8` (`21.22 s`, `17` spans, `3/4` fail)

All 5 saved trace JSONs live in [`artifacts/sentry-traces/`](artifacts/sentry-traces/). Full methodology, screenshots, and write-up live in [`SUBMISSION.md`](SUBMISSION.md).

## Security & Privacy Notes

- Never commit `.env`, `artifacts/relay.sqlite*`, API keys, or Sentry DSNs.
- Public snapshot exports and `SUBMISSION.md` are verified free of credentials, personal emails, and local machine paths.
- Manual tracing sets `default_integrations=False`, `auto_enabling_integrations=False`, and `before_send=lambda event, hint: None` so synthetic benchmark traces remain separated from error events.
