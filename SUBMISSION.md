---
title: "I Gave My Coding Agent a Migration Note. It Missed the Same Bug Three Times."
published: false
tags: sentrychallenge, ai, python, observability
---

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02)*

## What I Built

The first page came back with a cursor. The next page came back with the same cursor. What should the client do?

**Stop.**

I gave a coding agent a note about an API migration and pointed it at the specification. **Three times in a row**, it picked a patch that kept going.

I built **RELAY** to answer a question that comes up whenever I hand work from one coding session to the next: **how much of yesterday's advice should an agent trust after someone else changes the code?**

RELAY stores each handoff note alongside its author, source commit, and exact SHA-256 hashes of the files it depends on. At the next handoff, it compares those tracked files against the target Git revision and shows exactly which commit changed them. It runs isolated agent roles (`author`, `implementer`, `reviewer`) on Groq's `openai/gpt-oss-20b` (`temperature=0`, `reasoning_effort="low"`, `max_completion_tokens=768`), orchestrated in Python (`httpx 0.28.1`, `sentry-sdk 2.71.0`, `pytest 9.0.2`), logged to a local SQLite ledger, and explored through a **read-only React + TypeScript replay dashboard**.

I tested it on two synthetic Git repositories:

1. **`relay-api` (Offset → cursor pagination migration — main experiment):**
   - **Commit `A`** (`bc8a2197`, Alex Rivera): offset pagination. The client requests `GET /items?offset=<int>&limit=<int>` and receives a JSON array.
   - **Commit `B`** (`5febb436`, Maya Patel): replaces offsets with opaque cursors (`{"items": [...], "next_cursor": ...}`). The client must stop on a missing (`None`) or **repeated** cursor.
   - **Commit `C`** (`7b2c8c4c`, Sam Lee): branches from `A` and edits only `README.md`, testing whether RELAY discards advice that is still valid.
   - The original memory, **`M1_api`**, came from `A`. The coding task ran against `B`.
2. **`relay-shop` (Auth logout migration — instrumentation & Conversations suite):**
   - **Commit `A`** (`f3483dc6`): client-only logout (`client.token = None`).
   - **Commit `B`** (`21be9a77`): adds server-side sessions (`store.invalidate(client.token)` required before clearing the client).
   - **Commit `C`** (`0179c8b0`): README-only control from `A`.
   - The visible public test checks only `client.token is None`, so independent protected tests catch missing server invalidation.

## Demo

- **Demo video (3:26, 1080p, narrated walkthrough with real Sentry Cloud waterfalls + live dashboard):** `[UPLOAD artifacts/relay-demo-v2.mp4 TO YOUTUBE / LOOM / VIMEO AND PASTE PUBLIC LINK HERE]`
- **Public read-only replay snapshot (optional):** `[OPTIONAL: DEPLOY frontend/dist/ AND PASTE PUBLIC URL HERE]` *(loads the sanitized `snapshot.json` bundle offline with zero credentials and all paid API operations disabled — 24 `relay-shop` runs, 13 `relay-api` records, and commit-`C` negative control)*

Start with the **`team_aware`** pagination run, open the **Memory Lifecycle** and **Provenance** panels, follow the file reads, and compare the patch against the **`validated`** run in the **Benchmarks** tab. The protected test to watch is `repeated_cursor_terminates`.

## Code

`[OPTIONAL: INSERT PUBLIC REPOSITORY LINK HERE — not required for this challenge]`

Core modules: `backend/relay/agents.py` (span-separated Groq runner + header-aware retries), `backend/relay/ledger.py` (SQLite charges with `reserved` / `settled` / `usage_unknown` + `team_memory`), `backend/relay/memory.py` (Git dependency checks + `team_changes`), `backend/relay/pagination.py` (isolated `relay-api` fixture & evaluator), `backend/relay/experiment.py` (reconciliation, audit, comparison, sanitized export), and `frontend/src/main.tsx` (offline replay, provenance, `DiffView`, and Benchmarks UI).

## How I Traced My Agent with Sentry

I instrumented RELAY with **`sentry-sdk==2.71.0`** using manual spans (`default_integrations=False`, `auto_enabling_integrations=False`, `before_send=lambda event, hint: None` so synthetic experiment traces stay separate from error events).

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

- **Role isolation:** For `relay-api` (`pagination_v1`), I ran only the **`implementer`** role (no reviewer) so a second agent couldn't rescue a bad patch. For `relay-shop` (`timing_v3`), I ran both **`implementer`** and **`reviewer`**, each with its own `gen_ai.conversation.id` via `sentry_sdk.ai.set_conversation_id(...)`.
- **Exact memory exposure:** Every `gen_ai.chat` span tags `relay.run_id`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, and `relay.checkpoint_ids`—proving which memories actually entered the assembled model request.
- **Evaluator calibration (offline, zero model calls):**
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

On `relay-shop`, all four policies passed `6/6` (verifying `run-9e72af4c…` → `run-808da776…` same-version counterfactual replay and exact `M1` exposure). Combined lifetime measured spend across both scenarios is **$0.019291** (`$0.013165` across 91 reconciled `relay-shop` charge rows + `$0.006126` across `relay-api`).

### 4. What went wrong — and the fixes

1. **Client-side sleeps disguised as slow LLM calls:** In `relay-shop` `uniform_v2` `validated` (`run-2f6bd2a4…`, trace `951900ca8ae345e9820b896728e65d57`), the nested reviewer `gen_ai.chat` span `99776205933e6432` lasted **10,654.49 ms** while its Groq HTTP call lasted **641 ms** (`10,013.49 ms` outside HTTP). `_rate_limit_pause()` was sleeping inside the `gen_ai.chat` block.
2. **Leaked spend reservations on HTTP `429`:** Two unhandled `429` refusals left `23,000 µUSD` reservations open (`46,000 µUSD`, or 93% of effective budget at the time). I wrapped every request so unbilled failures (`429`, non-2xx, connect errors) call `release()`, while ambiguous post-2xx/read-timeout failures are held as `usage_unknown`. Post-run ledger audit: **91 rows, `13,165 µUSD` settled, `0` unsettled, `0` unexplained**.
3. **Tight implementer cap cut off verification:** An early `validated` run (`run-9b25267c…`, `impl=6`) exited with `implementer request budget exhausted`. Raising uniform limits to `implementer=8`, `model=10`, `tools=14` across all policies resolved it.
4. **Separate wait spans (`timing_v3`):** Moved both reactive `429` backoff (`relay.retry_wait`) and proactive pauses (`relay.rate_limit_wait`) strictly outside `gen_ai.chat` as siblings under `gen_ai.invoke_agent`. All **14 real `relay.retry_wait` spans** in `timing_v3` (and **3 in `relay-api` `team_aware`**) now appear outside `chat`. Verified with a fake-clock offline regression test (`14/14` `pytest` tests passing, clean frontend build).

## Traces and Screenshots

### A. Real Sentry Cloud Waterfall Traces

#### 1. BEFORE — Inflated `10.65 s` reviewer `gen_ai.chat` span (`951900ca8ae3`)
Trace `951900ca8ae345e9820b896728e65d57` (`relay-shop` `uniform_v2` `validated`, `21.26 s`, `21` spans). Notice `gen_ai.invoke_agent — reviewer` (`10.66 s`) and `gen_ai.chat — chat` (`10.65 s`) because the rate-limit sleep was trapped inside the chat span:

![Sentry Cloud trace 951900ca8ae3 showing inflated 10.65s reviewer gen_ai.chat span before fix](artifacts/sentry-screenshots/sentry-01-before-951900ca.png)

#### 2. AFTER — Separated sibling `relay.retry_wait` spans (`33127d73fad8`)
Trace `33127d73fad84c33a262f839839f5f5c` (`relay-shop` `timing_v3` `exclude_one` replay, `26.65 s`, `25` spans). Under `implementer`, two `relay.retry_wait` spans (`6.28 s`, `6.33 s`) sit cleanly as siblings outside `gen_ai.chat`. Under `reviewer`, you can read the exact sequence: **`84.62 ms` failed chat → `6.09 s` `relay.retry_wait` → `605.04 ms` succeeded chat**:

![Sentry Cloud trace 33127d73fad8 showing sibling relay.retry_wait spans cleanly separated from gen_ai.chat](artifacts/sentry-screenshots/sentry-02-after-33127d73.png)

#### 3. `relay-api` `validated` — Passing pagination trace (`a30293f3ba8e`)
Trace `a30293f3ba8e4811afb2979eb7026f5d` (`3.61 s`, `13` spans, `0` retries, `2,889 / 336` tokens). Three `read_source` calls, `apply_pagination_patch`, and `relay.evaluate` (`1.08 ms`) — **`4 / 4` protected checks passed**:

![Sentry Cloud trace a30293f3ba8e for validated pagination run passing 4 of 4 checks in 3.61s](artifacts/sentry-screenshots/sentry-03-pag-validated-a30293f3.png)

#### 4. `relay-api` `team_aware` — `18.49 s` of pure retry waiting (`79ff7db6ddde`)
Trace `79ff7db6ddde487b94d089369d9f68e8` (`21.22 s`, `17` spans). Three sibling `relay.retry_wait` spans (`6.11 s` + `6.07 s` + `6.30 s` = **`18.49 s`** in Sentry; `18.485 s` monotonic locally) dominate elapsed time — and the patch still failed `repeated_cursor_terminates` (`3 / 4`):

![Sentry Cloud trace 79ff7db6ddde showing three relay.retry_wait spans totaling 18.49s out of 21.22s](artifacts/sentry-screenshots/sentry-04-pag-team-aware-79ff7db6.png)

#### 5. Sentry Cloud — Agents → Conversations (`apiimpl-*` rows)
Real RELAY conversations grouped by `gen_ai.conversation.id` showing `apply_pagination_patch` + `read_source` tool calls — including the preserved DNS failure row (`apiimpl-e03beec54abd46a082d90908d9803f38`, `7.70 min`, `2` errors, `—` cost). *(Cropped to the RELAY rows only so no unrelated workspace project is shown.)*

![Sentry Cloud Conversations table showing RELAY apiimpl conversations and preserved DNS error row](artifacts/sentry-screenshots/sentry-05-conversations-relay-rows.png)

---

## Inside the RELAY Replay Dashboard (Website Walkthrough)

Because judges shouldn't need Groq API credits or private Sentry credentials to inspect every run, I built a **read-only React + TypeScript replay website** (`frontend/src/main.tsx` + `style.css`) that runs completely offline from a sanitized `snapshot.json` bundle (`24` `relay-shop` runs, `13` `relay-api` records, and the Commit-`C` negative control).

**Design & Privacy Guarantees:**
- **Zero provider cost on view:** Opening, scrubbing, switching runs, inspecting provenance, and reading benchmarks perform zero LLM calls, zero ledger writes, and zero team-memory mutations.
- **Public read-only snapshot mode:** Marked visibly in the header (`Public read-only snapshot · Offline`), with all live/paid replay triggers disabled and all API keys, DSNs, emails, and local machine paths stripped before export.
- **Warm editorial reading palette:** High-contrast warm espresso (`#171411`), parchment (`#f3eadc`), amber (`#e29a5e`), sage (`#8eb58c`), rust (`#da8170`), and ochre (`#cfa459`) — deliberately no cyan, blue, or purple — so long trace investigations and diffs stay calm and readable.
- **Guided 3-step onboarding strip:** Top bar directs any first-time visitor directly through **1. Lifecycle → 2. Patch Trace → 3. Benchmarks**.

---

#### 6. `Investigation` Tab — 6-Step Memory Lifecycle & Timing Breakdown (`Git validated`, `timing_v3`)

![RELAY Investigation dashboard showing Git validated run f3500da0 with 6-step Memory Lifecycle and timing breakdown](artifacts/dashboard-screenshots/relay-01-investigation-lifecycle.png)

**What you're looking at:**
- **Left Runs rail:** Lists recorded runs grouped by policy and series (`timing_v3`, `uniform_v2`, `preparation`, `calibration`), with a **`Hide exploratory`** toggle so older tighter-cap runs stay out of the main comparison by default.
- **6-step Memory Lifecycle strip:** Walks a single memory (`M1`) end to end across the top of every run:
  1. **`1. CREATED`** — `Commit f3483dc6` (Author checkpoint)
  2. **`2. MODIFIED`** — `Commit 21be9a77` (Introduce server sessions)
  3. **`3. DETECTION`** — `changed` (`shop/contract.py` and `shop/store.py` SHA-256 mismatch)
  4. **`4. POLICY`** — `Rejected (changed)` by `Git validated`
  5. **`5. AGENT PATCH`** — `invalidate_session → clear_client` (`4 reads · 8 calls`)
  6. **`6. VERDICT`** — `PASS` (`M1 withheld`)
- **“Where Did The Time Go?” bar:** Separates **successful HTTP attempts (`8.34 s`)**, **reactive retry waits (`37.27 s`)**, **proactive rate-limit waits (`0.00 s`)**, and **other elapsed time (`5.91 s`)** across the `51.52 s` wall time (`14.25 s` active elapsed).
- **Offline playback controls:** `Play`, `Prev`, `Next`, `1x` speed selector, `Skip waits` toggle (keeps true duration labels visible while skipping wait animations), and an event scrubber (`41/41` events).
- **Evidence lineage & Checkpoint inspector:** Clicking any node highlights the exact model requests that actually received that checkpoint — here confirming **`0 model requests received M1`**.

---

#### 7. `Investigation` Tab — Same-Version Counterfactual Replay (`Exclude M1`, `run-808da776`)

![RELAY Investigation dashboard showing Exclude M1 counterfactual replay run-808da776 with M1 withheld](artifacts/dashboard-screenshots/relay-05-exclude-m1-replay.png)

**What you're looking at:**
- This is the **isolated child replay** created from `baseline` (`run-9e72af4c…`) under the exact same frozen `timing_v3` manifest, target commit (`21be9a77`), model ID, prompts, tools, and caps — with **only `M1` deliberately removed** and `M2` preserved byte-for-byte (no backfill).
- The lifecycle strip explicitly records **`3. DETECTION: excluded (Replay intervention)` → `4. POLICY: Rejected (excluded)` → `6. VERDICT: PASS`**, confirming why counterfactual testing matters: it isolates *removing one note* from *changing the model or prompt*.
- The timing bar matches the real Sentry Cloud trace `33127d73fad8` above: **`5.55 s` HTTP**, **`18.67 s` reactive retry waits**, **`3.01 s` other elapsed**, **`8.56 s` active**, **`27.23 s` wall**.

---

#### 8. Memory Provenance, Sentry Conversations & Protected Checks

![RELAY Memory provenance card showing M1 invalidated by commit 21be9a77, M2 retained, and Sentry Conversations IDs](artifacts/dashboard-screenshots/relay-02-provenance-conversations.png)

**What you're looking at:**
- **Memory provenance panel:** Connects every handoff note to its author, source commit, target commit, and the exact Git commit that broke it:
  - **`M1` (`changed · withheld`):** *`Invalidated by 21be9a77 — Introduce server sessions (author-agent)`*, with file badges **`M shop/contract.py`** and **`M shop/store.py`**.
  - **`M2` (`compatible · included`):** *`Tracked files unchanged`* — proving unrelated valid guidance survives invalidation untouched.
- **Sentry Conversations panel:** Surfaces the exact role-level conversation IDs right beside the run (`implementer-0c46617c4b26484e9fa7e4580e1f95ca` and `reviewer-1b3187c909c948759f4c783752893746`) so a developer can jump straight from a bad memory decision to the matching conversation in Sentry Cloud.
- **Protected checks & trace-linked diff:** Independent test verdicts (`client logged out`, `repeat and empty`, `original-invalidated`, `second-device-preserved`, `other-user-preserved`, `scope`) stay visibly separated from the LLM reviewer's verdict. Directly below, clicking any `+/-` line in the colorized patch diff jumps to the recorded tool event that produced or informed it.

---

#### 9. `Benchmarks` Tab — Correctness vs Cost & Negative Control (`C`)

![RELAY Benchmarks view showing offset to cursor migration results and Commit C negative control retaining M1_api](artifacts/dashboard-screenshots/relay-03-benchmarks-control-c.png)

**What you're looking at:**
- **Root-cause & reviewer context banner:** States upfront that in `relay-api` Commit `B`, the repeated-cursor rule lives in both `api/spec.py` and `api/server.py`, and that `pagination_v1` intentionally runs **implementer-only** (no reviewer) so a second agent can't mask memory effects.
- **Correctness vs Cost table:** Shows every key metric side-by-side for all 4 policies — **Pass Rate bar** (`1/3`, `3/3`, `3/3`, `0/3`), **Cost / Pass** (`1427 µUSD`, `553 µUSD`, `560 µUSD`, `undefined`), **Avg In/Out Tokens**, **Avg File Reads**, **Logged `api/server.py` Reads**, **Active / Retry ms**, **Bad Patch Count** (`2`, `0`, `0`, `3`), and **M1 Exposure**.
- **Negative Control — Commit `C` (README-only edit):** Displays side-by-side confirmation cards for both **`Git validated`** and **`Team-aware`** on Commit `C` (`7b2c8c4c`) showing **`✓ M1_api retained — Tracked files unchanged`**. That directly answers the skeptic's question: *"Does your validator just throw away all memory?"* No — it keeps valid advice when tracked dependencies didn't move.

---

#### 10. `Benchmarks` Tab — Complete Raw Observations (`13` `pagination_v1` Records)

![RELAY raw observations table displaying all 13 pagination_v1 records including read path order and DNS error](artifacts/dashboard-screenshots/relay-04-raw-observations.png)

**What you're looking at:**
- With a small sample (`n = 3` completed runs per policy), averages can hide important stories — so the dashboard exposes **every single raw trial** underneath the summary table.
- Each row shows: short run ID, policy, **Sentry trace ID**, **exact read-path order** (e.g. `api/client.py → api/spec.py → api/server.py` vs `api/spec.py → api/client.py`), selected patch strategy (`offset_loop`, `cursor_loop`, `cursor_loop_guarded`), protected verdict (`pass 4/4` / `fail`), and micro-USD cost.
- Crucially, the failed **`exclude_one` DNS attempt** (`apirun-30da6d8`, trace `7eb3c7decfe2`, `0 reads`, `none`, `fail`, `0 µUSD`) is kept visible right alongside the 12 completed runs — never hidden to make the pass rate look cleaner.

---

#### 11. Offline Evaluator Calibration (`relay-shop`)

![RELAY calibration investigation showing baseline client-only patch failing original-invalidated](artifacts/calibration-investigation.png)

**What you're looking at:** Before spending model credits on live runs, I calibrated the independent protected evaluator against known synthetic patches — confirming a client-only logout patch passes visible checks (`client.token is None`) while **failing `original-invalidated`**, so the benchmark itself couldn't falsely reward broken code.

## Bonus

### Why a 3.4-second run took almost 22 seconds

One `relay-api` `team_aware` run (`apirun-7b9aea71…`, trace **`79ff7db6ddde487b94d089369d9f68e8`**) took **21.907 seconds** wall time locally (`21.22 s` root span in Sentry). Three sibling Sentry spans labeled **`relay.retry_wait`** accounted for **18.485 seconds** locally (**`6.11 s + 6.07 s + 6.30 s` = `18.48 s` in Sentry**) — **84.4% of elapsed wall time**. That left **3.422 seconds** for model requests, tools, and orchestration. The user still waited almost 22 seconds, but Sentry immediately separated throttling waits from model execution—and the patch still failed `repeated_cursor_terminates`.

### Sentry Conversations (Role-Level Grouping)

Verified directly in Sentry Cloud on `relay-shop` `timing_v3` and `relay-api` `pagination_v1`:
- **`baseline` (`9f6d466e…`):** `implementer-172e2080999443d28c4584d329ea2ab9` (**12 spans**) and `reviewer-3d55474e5a7b4d33884d5f93af342186` (**2 spans**).
- **`exclude_one` (`33127d73…`):** `implementer-2302339067bb4276b0987b31aeb5750e` (**16 spans**) and `reviewer-8faf400e70f64209b63f1bd156f658b4` (**3 spans**: `85 ms` failed `chat` + `605 ms` retry grouped together, with the `6.09 s` `relay.retry_wait` sitting cleanly outside conversation grouping).
- **`pagination_v1` (`apiimpl-*`):** Every trial (including the preserved DNS failure `apiimpl-e03beec54abd46a082d90908d9803f38`) appears individually in Explore → Agents → Conversations.

*(Honest schema note: Sentry preserved `gen_ai.conversation.id`, `gen_ai.agent.name`, `gen_ai.operation.name`, `gen_ai.usage.*`, `relay.run_id`, and `relay.checkpoint_ids`, while custom `relay.turn`, `relay.attempt`, and `relay.http_status` attributes were absent from the retrieved span payloads.)*

### Complete `pagination_v1` Trace Index (`12` Completed Runs)

- **`baseline`:** `85215b8494414b7996fbfa9096baf75f`, `bcf4bd14bb5947138457d4919163f792`, `b83b5baefb404ed480c963b22bc2ee46`
- **`exclude_one`:** `a2c33c6d4ae7485d813770fbb362eb1b`, `6d34705cf8d248a395263f2a6c250aa1`, `6181ffe5246f46488bdcf33f9fa2589b`
- **`validated`:** `a30293f3ba8e4811afb2979eb7026f5d`, `49a6acecdccd4708b05181d2663fb3f5`, `02a3882040684f159b15ef8d610db38a`
- **`team_aware`:** `79ff7db6ddde487b94d089369d9f68e8`, `a6b3c369ecca44dc95fc9917c48faba0`, `27c8c6e83fac4f9aa516dc8c96074287`

The same lesson applied to both tracing and handoffs: reading the spec looked reassuring, and a fast-looking summary felt helpful—**passing the repeated-cursor test and separating waits from chat spans were the evidence that actually held up.**

Thanks for participating and reading!

<!-- Don't forget to add a cover image if you want! -->
<!-- Team Submissions: Please pick one member to publish the submission and credit teammates by listing their DEV usernames directly in the body of the post. -->
<!-- Reminder: Each participant may submit one entry, individually or as part of a team of up to four, and may be part of only one entry. Winners are announced January 7, 2027. -->
