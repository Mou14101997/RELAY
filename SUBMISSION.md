---
title: "I Gave My Coding Agent a Migration Note. It Missed the Same Bug Three Times."
published: false
tags: sentrychallenge, ai, python, observability
---

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02)*

## What I Built

The first page came back with a cursor. The next page came back with the same cursor. What should the client do?

**Stop.**

I gave a coding agent a migration note and pointed it at the specification. **Three times in a row**, it shipped a patch that kept looping.

I built **RELAY** to solve a real problem that hits anyone using multi-session or multi-agent coding workflows: **when yesterday's handoff advice becomes stale after a teammate changes the code, how do you detect it, verify what actually reached the model, and measure the true cost of checking your work?**

### What RELAY Does
1. **Git-validated shared memory:** Every handoff checkpoint is stored with its author, source commit, and exact SHA-256 hashes of the files it depends on. At the next handoff, RELAY checks those dependencies against the target Git commit and records the exact commit that invalidated any stale note—while keeping unrelated valid advice intact.
2. **Controlled counterfactual replay:** Re-runs an agent from the exact same frozen manifest, target commit, model, prompts, tools, and limits with **only one checkpoint removed** (`exclude_one`), isolating memory effects from prompt or budget drift.
3. **Accurate Sentry span attribution:** Separates client-side proactive rate-limit pauses (`relay.rate_limit_wait`) and reactive `HTTP 429` backoff waits (`relay.retry_wait`) into dedicated sibling spans **strictly outside `gen_ai.chat`**, so slow throttling is never misdiagnosed as a slow LLM.
4. **Honest micro-dollar ledger accounting:** Tracks every provider call through `reserved`, `settled`, and `usage_unknown` states in SQLite. Unbilled `HTTP 429`, non-2xx, and connection failures release their reservation so failed calls never silently consume budget.
5. **Offline zero-cost replay website:** A warm editorial React + TypeScript investigation dashboard (`frontend/dist/`) that plays back every saved run, memory lifecycle, invalidating commit, Sentry Conversation ID, patch diff, and benchmark table from a sanitized `snapshot.json` bundle—with **zero API credits and zero private credentials required**.

### The Stack & Tested Scenarios
- **Model & harness:** Groq `openai/gpt-oss-20b` (`temperature=0`, `reasoning_effort="low"`, `max_completion_tokens=768`), Python 3.11+, `httpx 0.28.1`, `sentry-sdk 2.71.0`, SQLite, Git, FastAPI, React + TypeScript, `pytest 9.0.2`.
- **Two synthetic Git repositories:**
  1. **`relay-api` (Offset → cursor pagination migration — main benchmark):**
     - **Commit `A`** (`bc8a2197`, Alex Rivera): offset pagination returning a JSON array. Creates handoff note **`M1_api`**.
     - **Commit `B`** (`5febb436`, Maya Patel): opaque cursor pagination (`{"items": [...], "next_cursor": ...}`) that **must stop on `None` or a repeated cursor**.
     - **Commit `C`** (`7b2c8c4c`, Sam Lee): README-only branch from `A` (negative control checking whether valid advice survives unrelated edits).
  2. **`relay-shop` (Auth logout migration — instrumentation, replay & Conversations suite):**
     - **Commit `A`** (`f3483dc6`): client-only logout (`client.token = None`).
     - **Commit `B`** (`21be9a77`): adds server-side sessions (`store.invalidate(client.token)` required before clearing client token).
     - **Commit `C`** (`0179c8b0`): README-only control from `A`.
     - The visible public test checks only `client.token is None`; independent protected tests catch missing server invalidation.

### Four Memory Policies Compared
| Policy | Behavior |
|---|---|
| **`baseline`** | Passes the original handoff note verbatim (`M1_api` / `M1`) |
| **`exclude_one`** | Deliberately withholds `M1_api` / `M1` with no backfill (manual control) |
| **`validated`** | Compares tracked SHA-256 file hashes against target Git commit; rejects changed notes, preserves unchanged ones |
| **`team_aware`** | Replaces stale note with a short delta summary pointing at changed files |

## Demo

{% youtube _oFkVwBIkus %}

*(Fallback link if the embed doesn't load in your reader: [Watch the 3:26 narrated demo on YouTube](https://youtu.be/_oFkVwBIkus) — covers the repeated-cursor bug, the redesigned offline dashboard, pagination benchmarks, cost-per-pass analysis, and all 4 real Sentry Cloud trace waterfalls.)*

**What to look for in the demo:**
1. **`0:00–0:30`** — The repeated-cursor failure and `relay-api` commits `A / B / C`.
2. **`0:30–1:00`** — Offline replay dashboard walkthrough: 6-step Memory Lifecycle, Commit `21be9a77` provenance, and role-level Sentry Conversation IDs.
3. **`1:00–1:55`** — `pagination_v1` benchmark results (`1/3`, `3/3`, `3/3`, `0/3`), Commit `C` negative control, cost per passing patch (`−60.8%`), and `timing_v3` side-by-side compare.
4. **`1:55–3:26`** — Real Sentry Cloud waterfall investigation: `10.65 s` vs `641 ms` (`951900ca8ae3`), clean sibling `relay.retry_wait` spans (`33127d73fad8`), `a30293f3ba8e` vs `79ff7db6ddde`, honest sample caveats, and `$0.019291` reconciled total spend.

## Code

- **GitHub Repository:** https://github.com/Mou14101997/RELAY

> **Note:** Make sure the repository is set to **Public** before publishing so judges can browse the code, raw Sentry trace JSONs, and every screenshot below renders inline automatically.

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
  cli.py           CLI (prepare, calibrate, author, run, replay, audit, dry-run, export-run)
  api/main.py      FastAPI read-only replay, comparison, preflight & team-memory endpoints
frontend/
  src/main.tsx     Warm offline replay dashboard (Investigation, Compare, Benchmarks)
  src/style.css    Espresso/parchment/amber/sage/rust palette (no cyan, blue, or purple)
  public/snapshot.json  Sanitized offline bundle (24 relay-shop + 13 relay-api records)
tests/
  test_investigation.py  Fake-clock wait spans, 429 retries, accounting, controls, exports
  test_milestone.py      Fixture controls, tool operations, and mock smoke tests
```

## How I Traced My Agent with Sentry

I instrumented RELAY with **`sentry-sdk==2.71.0`** using manual spans (`default_integrations=False`, `auto_enabling_integrations=False`, `before_send=lambda event, hint: None` so synthetic benchmark traces stay cleanly separated from error events).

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

- **Role isolation:** For `relay-api` (`pagination_v1`), I ran only the **`implementer`** role (no reviewer) so a second agent couldn't rescue a bad patch. For `relay-shop` (`timing_v3`), I ran both **`implementer`** and **`reviewer`**, each tagged with its own `gen_ai.conversation.id` via `sentry_sdk.ai.set_conversation_id(...)`.
- **Exact memory exposure:** Every `gen_ai.chat` span tags `relay.run_id`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, and `relay.checkpoint_ids`—proving which memories actually entered the assembled model request rather than assuming retrieval logs equal exposure.
- **Offline evaluator calibration (zero model calls):**
  - `offset_loop` passed **0 / 4** checks (`ValueError: offset rejected`).
  - `cursor_loop` passed **3 / 4** checks (failed `repeated_cursor_terminates`).
  - `cursor_loop_guarded` passed **4 / 4** checks.

```python
# Simplified illustration of the missing stopping condition
seen = set()
cursor = None
while True:
    page = fetch_page(cursor=cursor)
    consume(page["items"])
    following = page["next_cursor"]
    if following is None or following in seen:
        break
    seen.add(following)
    cursor = following
```

A client that checks only `following is None` loops indefinitely on a repeated cursor. Ordinary empty, single-page, and multi-page tests pass; `repeated_cursor_terminates` catches it.

## What the Traces Showed

### 1. The most helpful-sounding handoff went 0 for 3

I ran four memory policies on **`relay-api` (`pagination_v1`, Commit `B`)**. Each produced **three completed trials** (`12` completed total). One additional `exclude_one` attempt failed on DNS lookup (`ConnectError: [Errno 11001] getaddrinfo failed`) with zero model cost; I preserved that record in the results and in Sentry Conversations.

| Handoff policy | What reached the agent | Passed / completed | Cost per pass | Avg in / out tokens | Avg reads | Read `api/server.py` (logged) | Bad patches |
|---|---|---:|---:|---|---:|---:|---:|
| **`baseline`** | Original offset note `M1_api` | **1 / 3 (33%)** | $0.001427 | 2,529 / 292 | 1.7 | 0 / 2 | 2 |
| **`exclude_one`** | `M1_api` removed manually | **3 / 3 (100%)** | **$0.000553** | 2,889 / 336 | 3.0 | **3 / 3** | 0 |
| **`validated`** | Git rejected stale `M1_api` | **3 / 3 (100%)** | **$0.000560** | 2,889 / 336 | 3.0 | **2 / 2** | 0 |
| **`team_aware`** | Delta pointing to `api/spec.py` | **0 / 3 (0%)** | Undefined | 2,320 / 291 | 2.0 | **0 / 2** | 3 |

- **`baseline`** produced three different patches: one still used offsets (`offset_loop`, **0 / 4**), one missed the repeated cursor (`cursor_loop`, **3 / 4**), and one passed (`cursor_loop_guarded`, **4 / 4**).
- **`team_aware`** was remarkably consistent: its delta summary said *"Inspect `api/spec.py` before patching."* All three runs read `api/spec.py` and `api/client.py`, skipped `api/server.py`, and picked the same unguarded `cursor_loop`.
- **File-read audit:** Across the 9 completed runs with file-level read logging (3 earlier pilot runs lacked `read_paths`), **every single run that opened `api/server.py` (5 / 5: 3 `exclude_one` + 2 `validated`) produced a passing patch**. Both `api/spec.py` and `api/server.py` contained the repeated-cursor rule. I can observe which files were opened—not claim definitively that reading `api/server.py` alone caused the fix or that the delta summary alone prevented it.

### 2. An extra read cost money. A failed patch cost more.

Comparing two individual `relay-api` pilot runs (`0` retries on both):

| Measurement | `baseline` (`apirun-c07893cd…`) | `validated` (`apirun-5a2aa435…`) |
|---|---:|---:|
| Sentry trace ID | `85215b8494414b7996fbfa9096baf75f` | `a30293f3ba8e4811afb2979eb7026f5d` |
| Model calls / file reads | 4 / 2 | 5 / 3 |
| Input / output tokens | 2,790 / 301 | 2,889 / 336 |
| Wall time / retry wait | 3.578 s / 0 s | 4.313 s / 0 s |
| Estimated model cost | $0.000544 | $0.000594 |
| Protected checks | **3 / 4 (fail)** | **4 / 4 (pass)** |

The passing `validated` run cost **$0.000050 more** (+1 read, +1 model call). Across all three completed runs per policy:
- **`validated` total spend:** `$0.001679` vs **`baseline`:** `$0.001427` (**+17.7% per batch**).
- **`validated` cost per passing patch:** `$0.000560` vs **`baseline`:** `$0.001427` (**−60.8% less per passing patch**).
- **`team_aware`:** spent `$0.001362` for **0 passes** (no finite cost per pass).

### 3. Negative control & `relay-shop` confirmation

- **Commit `C` (README-only control in `relay-api`):** Both `validated` and `team_aware` returned `decision: "compatible"` and **retained `M1_api`** (`"Tracked files unchanged"`).
- **`relay-shop` (`timing_v3`, frozen `code_hash=2a7bbef9cf…`, `n = 1` per policy, `4/4` passed `6/6` checks):**

| Policy | Run ID | Sentry Trace ID | Included | Calls / Reads | Retries | Backoff | Active / Wall | Tokens (in / out) | Cost |
|---|---|---|---|---:|---:|---:|---|---|---:|
| `baseline` | `run-9e72af4c…` | `9f6d466e29a7452080ff600f04e9164c` | `M1`, `M2` | 7 / 3 | 0 | 0 s | 7.28 s / 7.28 s | 5,452 / 474 | $0.001059 |
| `exclude_one` *(replay)* | `run-808da776…` | `33127d73fad84c33a262f839839f5f5c` | `M2` | 8 / 4 | 3 | 18.67 s | 8.56 s / 27.24 s | 6,356 / 498 | $0.001182 |
| `validated` | `run-f3500da0…` | `07c912b46ecd4b7981c6c666f05710f1` | `M2` | 8 / 4 | 6 | 37.27 s | 14.25 s / 51.52 s | 6,354 / 524 | $0.001191 |
| `team_aware` | `run-4142daa6…` | `89021d7f4a7d4474bc70d8fcc86eb217` | `M1:delta`, `M2` | 8 / 4 | 5 | 30.80 s | 14.59 s / 45.39 s | 7,069 / 512 | $0.001349 |

On `relay-shop`, all four policies passed `6/6` (confirming `run-9e72af4c…` → `run-808da776…` same-version counterfactual replay and exact `M1` exposure). Combined lifetime measured spend across both scenarios is **$0.019291** (`$0.013165` across 91 reconciled `relay-shop` charge rows + `$0.006126` across `relay-api`).

### 4. What went wrong — and how I fixed it

1. **Client-side sleeps disguised as slow LLM calls:** In `relay-shop` `uniform_v2` `validated` (`run-2f6bd2a4…`, trace `951900ca8ae345e9820b896728e65d57`), the nested reviewer `gen_ai.chat` span `99776205933e6432` lasted **10,654.49 ms** while its Groq HTTP call lasted **641 ms** (`10,013.49 ms` outside HTTP). `_rate_limit_pause()` was sleeping inside the `gen_ai.chat` block.
2. **Leaked spend reservations on HTTP `429`:** Two unhandled `429` refusals left `23,000 µUSD` reservations open (`46,000 µUSD`, or 93% of effective budget at the time). Wrapping every request so unbilled failures (`429`, non-2xx, connect errors) call `release()`, while ambiguous post-2xx/read-timeout failures stay held as `usage_unknown`, cleared the leak. Post-run ledger audit: **91 rows, `13,165 µUSD` settled, `0` unsettled, `0` unexplained**.
3. **Tight implementer cap cut off verification:** An early `validated` run (`run-9b25267c…`, `impl=6`) exited with `implementer request budget exhausted`. Raising uniform limits to `implementer=8`, `model=10`, `tools=14` across all policies resolved it.
4. **Separate wait spans (`timing_v3`):** Moved both reactive `429` backoff (`relay.retry_wait`) and proactive pauses (`relay.rate_limit_wait`) strictly outside `gen_ai.chat` as siblings under `gen_ai.invoke_agent`. All **14 real `relay.retry_wait` spans** in `timing_v3` (and **3 in `relay-api` `team_aware`**) now appear outside `chat`. Verified with a fake-clock offline regression test (`14/14` `pytest` tests passing, clean frontend build).

## Traces and Screenshots

### A. Real Sentry Cloud Waterfall & Conversations Captures

#### 1. BEFORE — Inflated `10.65 s` reviewer `gen_ai.chat` span (`951900ca8ae3`)
Trace `951900ca8ae345e9820b896728e65d57` (`relay-shop` `uniform_v2` `validated`, `21.26 s`, `21` spans). Notice `gen_ai.invoke_agent — reviewer` (`10.66 s`) and `gen_ai.chat — chat` (`10.65 s`) because the rate-limit sleep was trapped inside the chat span:

![Sentry Cloud trace 951900ca8ae3 showing inflated 10.65s reviewer gen_ai.chat span before fix](https://raw.githubusercontent.com/Mou14101997/RELAY/main/artifacts/sentry-screenshots/sentry-01-before-951900ca.png)

#### 2. AFTER — Separated sibling `relay.retry_wait` spans (`33127d73fad8`)
Trace `33127d73fad84c33a262f839839f5f5c` (`relay-shop` `timing_v3` `exclude_one` replay, `26.65 s`, `25` spans). Under `implementer`, two `relay.retry_wait` spans (`6.28 s`, `6.33 s`) sit cleanly as siblings outside `gen_ai.chat`. Under `reviewer`, you can read the exact sequence: **`84.62 ms` failed chat → `6.09 s` `relay.retry_wait` → `605.04 ms` succeeded chat**:

![Sentry Cloud trace 33127d73fad8 showing sibling relay.retry_wait spans cleanly separated from gen_ai.chat](https://raw.githubusercontent.com/Mou14101997/RELAY/main/artifacts/sentry-screenshots/sentry-02-after-33127d73.png)

#### 3. `relay-api` `validated` — Passing pagination trace (`a30293f3ba8e`)
Trace `a30293f3ba8e4811afb2979eb7026f5d` (`3.61 s`, `13` spans, `0` retries, `2,889 / 336` tokens). Three `read_source` calls, `apply_pagination_patch`, and `relay.evaluate` (`1.08 ms`) — **`4 / 4` protected checks passed**:

![Sentry Cloud trace a30293f3ba8e for validated pagination run passing 4 of 4 checks in 3.61s](https://raw.githubusercontent.com/Mou14101997/RELAY/main/artifacts/sentry-screenshots/sentry-03-pag-validated-a30293f3.png)

#### 4. `relay-api` `team_aware` — `18.49 s` of pure retry waiting (`79ff7db6ddde`)
Trace `79ff7db6ddde487b94d089369d9f68e8` (`21.22 s`, `17` spans). Three sibling `relay.retry_wait` spans (`6.11 s` + `6.07 s` + `6.30 s` = **`18.49 s`** in Sentry; `18.485 s` monotonic locally) dominate elapsed time — and the patch still failed `repeated_cursor_terminates` (`3 / 4`):

![Sentry Cloud trace 79ff7db6ddde showing three relay.retry_wait spans totaling 18.49s out of 21.22s](https://raw.githubusercontent.com/Mou14101997/RELAY/main/artifacts/sentry-screenshots/sentry-04-pag-team-aware-79ff7db6.png)

#### 5. Sentry Cloud — Agents → Conversations (`apiimpl-*` rows)
Real RELAY conversations grouped by `gen_ai.conversation.id` showing `apply_pagination_patch` + `read_source` tool calls — including the preserved DNS failure row (`apiimpl-e03beec54abd46a082d90908d9803f38`, `7.70 min`, `2` errors, `—` cost). *(Cropped strictly to RELAY rows so no unrelated workspace project is shown.)*

![Sentry Cloud Conversations table showing RELAY apiimpl conversations and preserved DNS error row](https://raw.githubusercontent.com/Mou14101997/RELAY/main/artifacts/sentry-screenshots/sentry-05-conversations-relay-rows.png)

---

### B. Inside the RELAY Replay Website (Offline, Zero Provider Cost)

Because judges shouldn't need Groq API credits or private Sentry credentials to inspect every run, I built a **read-only React + TypeScript replay website** that runs completely offline from a sanitized `snapshot.json` bundle (`24` `relay-shop` runs, `13` `relay-api` records, and the Commit-`C` negative control).

- **Zero provider cost on view:** Opening, scrubbing, switching runs, inspecting provenance, and reading benchmarks perform zero LLM calls, zero ledger writes, and zero team-memory mutations.
- **Public read-only snapshot mode:** Labeled in the header (`Public read-only snapshot · Offline`), with all live/paid replay triggers disabled and all API keys, DSNs, emails, and local paths stripped.
- **Warm editorial reading palette:** High-contrast espresso (`#171411`), parchment (`#f3eadc`), amber (`#e29a5e`), sage (`#8eb58c`), rust (`#da8170`), and ochre (`#cfa459`) — deliberately no cyan, blue, or purple — so long trace investigations and diffs stay calm and readable.
- **Guided 3-step strip:** Directs any first-time visitor through **1. Lifecycle → 2. Patch Trace → 3. Benchmarks**.

#### 6. `Investigation` Tab — 6-Step Memory Lifecycle & Timing Breakdown (`Git validated`, `timing_v3`)

![RELAY Investigation dashboard showing Git validated run f3500da0 with 6-step Memory Lifecycle and timing breakdown](https://raw.githubusercontent.com/Mou14101997/RELAY/main/artifacts/dashboard-screenshots/relay-01-investigation-lifecycle.png)

- **Left Runs rail:** Groups recorded runs by policy and series (`timing_v3`, `uniform_v2`, `preparation`, `calibration`), with **`Hide exploratory`** filtering older tighter-cap runs out of the main view.
- **6-step Memory Lifecycle strip:** Follows `M1` from **`1. CREATED`** (`f3483dc6`) → **`2. MODIFIED`** (`21be9a77`) → **`3. DETECTION`** (`changed`, `shop/contract.py` + `shop/store.py`) → **`4. POLICY`** (`Rejected`) → **`5. AGENT PATCH`** (`4 reads · 8 calls`) → **`6. VERDICT`** (`PASS`, `M1 withheld`).
- **“Where Did The Time Go?” bar:** Separates **successful HTTP attempts (`8.34 s`)**, **reactive retry waits (`37.27 s`)**, **proactive waits (`0.00 s`)**, and **other elapsed (`5.91 s`)** across `51.52 s` wall (`14.25 s` active).
- **Offline playback & lineage:** `Play`, `Prev`, `Next`, `1x`, `Skip waits`, and a `41/41` event scrubber. Selecting any checkpoint highlights the exact model requests that received it (`0 model requests received M1`).

#### 7. `Investigation` Tab — Same-Version Counterfactual Replay (`Exclude M1`, `run-808da776`)

![RELAY Investigation dashboard showing Exclude M1 counterfactual replay run-808da776 with M1 withheld](https://raw.githubusercontent.com/Mou14101997/RELAY/main/artifacts/dashboard-screenshots/relay-05-exclude-m1-replay.png)

- Isolated child replay created from `baseline` (`run-9e72af4c…`) under the exact same frozen `timing_v3` manifest, target commit (`21be9a77`), model, prompts, tools, and caps — removing **only `M1`** while preserving `M2` byte-for-byte.
- Timing bar reconciles directly with Sentry trace `33127d73fad8`: **`5.55 s` HTTP**, **`18.67 s` reactive retry waits**, **`3.01 s` other elapsed**, **`8.56 s` active**, **`27.23 s` wall**.

#### 8. Memory Provenance, Sentry Conversations & Protected Checks

![RELAY Memory provenance card showing M1 invalidated by commit 21be9a77, M2 retained, and Sentry Conversations IDs](https://raw.githubusercontent.com/Mou14101997/RELAY/main/artifacts/dashboard-screenshots/relay-02-provenance-conversations.png)

- **Memory provenance:** Shows **`M1` (`changed · withheld`)** invalidated by **`21be9a77 — Introduce server sessions`** (`M shop/contract.py`, `M shop/store.py`) right above **`M2` (`compatible · included`)**.
- **Sentry Conversations:** Surfaces exact `implementer` and `reviewer` conversation IDs beside the run so developers can jump straight to Sentry Cloud.
- **Protected checks & trace-linked diff:** Independent test verdicts remain visually separated from the LLM reviewer's verdict; clicking any `+/-` line in the colorized patch diff highlights the matching recorded tool event.

#### 9. `Benchmarks` Tab — Correctness vs Cost & Negative Control (`C`)

![RELAY Benchmarks view showing offset to cursor migration results and Commit C negative control retaining M1_api](https://raw.githubusercontent.com/Mou14101997/RELAY/main/artifacts/dashboard-screenshots/relay-03-benchmarks-control-c.png)

- Summarizes all 4 `pagination_v1` policies side-by-side: **Pass Rate** (`1/3`, `3/3`, `3/3`, `0/3`), **Cost / Pass** (`1427`, `553`, `560`, `undefined` µUSD), **Avg In/Out Tokens**, **Reads**, **Logged `api/server.py` Reads**, **Active / Retry ms**, **Bad Patches** (`2`, `0`, `0`, `3`), and **M1 Exposure**.
- **Negative Control — Commit `C` (`7b2c8c4c`, README-only):** Shows both **`Git validated`** and **`Team-aware`** retaining **`M1_api`** (`Tracked files unchanged`), verifying valid memories survive unrelated documentation edits.

#### 10. `Benchmarks` Tab — Complete Raw Observations (`13` `pagination_v1` Records)

![RELAY raw observations table displaying all 13 pagination_v1 records including read path order and DNS error](https://raw.githubusercontent.com/Mou14101997/RELAY/main/artifacts/dashboard-screenshots/relay-04-raw-observations.png)

- Exposes every single trial underneath the summary table: run ID, policy, Sentry trace ID, exact **read-path order** (`api/client.py → api/spec.py → api/server.py`), patch strategy (`offset_loop`, `cursor_loop`, `cursor_loop_guarded`), protected verdict, and µUSD cost—including the preserved **`exclude_one` DNS failure** (`apirun-30da6d8`, `0 reads`, `0 µUSD`).

#### 11. Offline Evaluator Calibration (`relay-shop`)

![RELAY calibration investigation showing baseline client-only patch failing original-invalidated](https://raw.githubusercontent.com/Mou14101997/RELAY/main/artifacts/calibration-investigation.png)

- Sanity-checks the protected evaluator before spending model credits: a known client-only patch passes visible checks (`client.token is None`) while **failing `original-invalidated`**.

## Bonus

### Why a 3.4-second run took almost 22 seconds

One `relay-api` `team_aware` run (`apirun-7b9aea71…`, trace **`79ff7db6ddde487b94d089369d9f68e8`**) took **21.907 seconds** wall time locally (`21.22 s` root span in Sentry). Three sibling Sentry spans labeled **`relay.retry_wait`** accounted for **18.485 seconds** locally (**`6.11 s + 6.07 s + 6.30 s` = `18.48 s` in Sentry**) — **84.4% of elapsed wall time**. That left **3.422 seconds** for model requests, tools, and orchestration. The user still waited almost 22 seconds, but Sentry immediately separated throttling waits from model execution—and the patch still failed `repeated_cursor_terminates`.

### Sentry Conversations (Role-Level Grouping)

Verified directly in Sentry Cloud on `relay-shop` `timing_v3` and `relay-api` `pagination_v1`:
- **`baseline` (`9f6d466e…`):** `implementer-172e2080999443d28c4584d329ea2ab9` (**12 spans**) and `reviewer-3d55474e5a7b4d33884d5f93af342186` (**2 spans**).
- **`exclude_one` (`33127d73…`):** `implementer-2302339067bb4276b0987b31aeb5750e` (**16 spans**) and `reviewer-8faf400e70f64209b63f1bd156f658b4` (**3 spans**: `85 ms` failed `chat` + `605 ms` retry grouped together, with the `6.09 s` `relay.retry_wait` sitting cleanly outside conversation grouping).
- **`pagination_v1` (`apiimpl-*`):** Every trial (including the preserved DNS failure `apiimpl-e03beec54abd46a082d90908d9803f38`) appears individually in Explore → Agents → Conversations.

*(Honest schema note: Sentry preserved `gen_ai.conversation.id`, `gen_ai.agent.name`, `gen_ai.operation.name`, `gen_ai.usage.*`, `relay.run_id`, and `relay.checkpoint_ids`, while custom `relay.turn`, `relay.attempt`, and `relay.http_status` attributes were absent from the retrieved span payloads.)*

### Honest Limitations & Complete `pagination_v1` Trace Index

- Sample size is deliberately disclosed: **`n = 3`** completed trials per policy on `pagination_v1` and **`n = 1`** per policy on `timing_v3`. These results show concrete observed failure modes on this migration—not universal guarantees across models or repositories.
- **`baseline`:** `85215b8494414b7996fbfa9096baf75f`, `bcf4bd14bb5947138457d4919163f792`, `b83b5baefb404ed480c963b22bc2ee46`
- **`exclude_one`:** `a2c33c6d4ae7485d813770fbb362eb1b`, `6d34705cf8d248a395263f2a6c250aa1`, `6181ffe5246f46488bdcf33f9fa2589b`
- **`validated`:** `a30293f3ba8e4811afb2979eb7026f5d`, `49a6acecdccd4708b05181d2663fb3f5`, `02a3882040684f159b15ef8d610db38a`
- **`team_aware`:** `79ff7db6ddde487b94d089369d9f68e8`, `a6b3c369ecca44dc95fc9917c48faba0`, `27c8c6e83fac4f9aa516dc8c96074287`

The same lesson applied to both tracing and handoffs: reading the spec looked reassuring, and a fast-looking summary felt helpful—**passing the repeated-cursor test and separating waits from chat spans were the evidence that actually held up.**

Thanks for reading!

<!-- Don't forget to add a cover image if you want! -->
<!-- Team Submissions: Please pick one member to publish the submission and credit teammates by listing their DEV usernames directly in the body of the post. -->
<!-- Reminder: Each participant may submit one entry, individually or as part of a team of up to four, and may be part of only one entry. Winners are announced January 7, 2027. -->
