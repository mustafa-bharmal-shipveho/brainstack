---
title: Recall Quality and Digest Unblock - Plan
type: fix
date: 2026-12-17
artifact_contract: ce-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: ce-plan-bootstrap
execution: code
---

# Recall Quality and Digest Unblock - Plan

## Goal Capsule

- **Objective:** restart the stalled session-digest pipeline, and raise how often auto-recall injects the right memory, proven on the user's real prompts.
- **Authority:** this plan, then repo conventions (`Makefile`, `tests/conftest.py`), then the cited audit evidence. A finding that contradicts a KTD is surfaced, not silently worked around.
- **Stop conditions:** stop and report if any test or tool would write to the live brain (`~/.agent`), the live daemon socket, or the live Qdrant cache. When U5 or U6 does not beat the eval baseline, do not halt: ship that change with its default off and put the eval numbers in the PR.
- **Execution profile:** the live install runs from the `~/Documents/brainstack` checkout. All work happens in the worktree `../brainstack-wt-recall-quality` on branch `fix/recall-quality-digest-unblock`. Never switch branches in the live checkout.
- **Tail ownership:** `ce-work` builds, runs `/simplify`, reviews, and opens the PR. Switching the live config and restarting launchd agents happens after merge, by the user or with their explicit go-ahead (see Operational Notes).

---

## Product Contract

### Summary

Auto-recall injected the correct memory for 4 of 20 real prompts where that memory existed. The causes this plan fixes: the session-digest job has written almost nothing since September, haiku refuses the digest output format, the 0.70 score gate drops correct docs that rank in the top 5, auto-recall wastes fires on prompts it cannot serve, and the reranker has no policy for when it helps. Every recall change is measured first against a new eval built from the user's real prompts.

### Problem Frame

- **Digest stall.** The hourly job processes 3 sessions per run, oldest first. A failed session is never recorded, so the same failing sessions use the whole budget every hour. 1,424 runs wrote 0 digests; digests per month fell from about 200 to 1 to 8.
- **Self-transcripts.** Every summarizer `claude -p` call writes its own session transcript. 634 of the 739 Claude session files modified in the last 7 days are these self-transcripts, and the iterator treats them as normal sessions. So most of the reported 4,205 pending sessions are the digest job's own output, and the real backlog is unknown until they are filtered.
- **Haiku refusals.** 4,060 of 4,342 failures are `claude -p` with claude-haiku-4-5 ending in "schema validation failed after retry". The headless call also fires the global auto-recall hook with the full summarizer prompt, about 196 KB, which the daemon rejects as a broken pipe (55% of all hook fires since October; 54% in December).
- **Gate loss.** The 0.70 gate is applied to an RRF rank score, not a relevance score. In 8 of 12 live misses the correct doc was in the top 5 and the gate dropped it. Use rate is flat across score bands (4.3% to 5.6%).
- **Wasted fires.** Task-notification turns are 25% of answered fires. The same doc under `memory/` and `imports/` injects twice, because dedup keys on path. Imports win ties because the tie-break sorts by path.
- **Reranker.** Reranking every query hurt real prompts (10 better, 14 worse), and the September calibration also kept it off. It may help short question-shaped prompts only.

### Requirements

**Digest pipeline**

- R1. A session whose digest fails is recorded, and is not retried for the same content after 3 failed attempts.
- R2. Sessions are processed newest first, within a configurable window that defaults to the last 60 days. The digest job's own transcripts and sessions modified in the last 60 minutes are never processed or counted as pending.
- R3. `digest_status.json` and the run summary report failed and given-up counts, and `recall health` warns when the pending backlog or failures keep growing across runs.
- R4. The cause of the haiku schema-validation failures is identified and fixed, so a normal session digests successfully.
- R5. Headless `claude -p` calls made by brainstack never fire auto-recall.

**Auto-recall**

- R6. A real-prompt eval scores the production injection path and reports injected-gold rate, gate-pass, abstention correctness, R@1, R@5, and MRR, with a regression gate.
- R7. Auto-recall skips task-notification turns and prompts too large for the daemon, and logs a skip reason for each.
- R8. A rank-based injection rule replaces the fixed score gate when the eval shows it wins.
- R9. Index files, trash, and claims never inject, and a brain doc and its imported copy never both inject.
- R10. On a score tie, brain docs rank ahead of imported copies.
- R11. A reranker policy limited to short, question-shaped prompts exists and stays off unless the eval shows a gain on that subset.
- R12. The injected block header and per-doc line format stay byte-identical, because `recall/utilization.py` parses them.

### Scope Boundaries

**Deferred to follow-up work**

- Nightly harvest-score-alert loop, per-fire candidate log, usage-based boosts, and hub demotion (steps 3 to 5 of the usage-analysis plan).
- Draining sessions older than the 60-day window.
- The multi-hour daemon stalls behind the 800 ms timeouts.
- Splitting long docs into chunks before embedding.
- Filtering headless `codex exec` rollouts from the Codex session source.

**Non-goals**

- Changing the CLI's default reranker for `recall query`.
- Storing real prompt text anywhere in the repo or the brain.

### Success Criteria

- The hourly digest run writes digests again, failed sessions stop recurring at the head of the queue, and hourly capacity exceeds the measured session arrival rate.
- Hook fires reported as unavailable drop from 54% to under 10%.
- On the real-prompt eval, the shipped config gains at least 2 net gold-existed cases over the eval's own default-config row, and no query shape loses more than 1 net case. The live 4 of 20 figure is context only.

### Sources

- Eval seed data (private, mode 600): `~/.local/share/recall/eval/seed-2026-12-17/` holds `real_eval.jsonl` (40 hand-labelled prompts), `real_eval_metrics.json`, `eval_from_logs.jsonl` (248 log-derived cases), `written_after.jsonl`, the usage-analysis `PLAN.md`, and the scripts that built them.
- Prior audits: `~/Documents/brainstack-audit-2026-08-05/fix-prompts/P5-real-eval.md` (eval requirements), `~/Documents/brainstack-audit-2026-09-04/labels/rerank_gate_labels.jsonl` (76 labelled pairs), `eval/rerank_gate_curve.json` and `eval/RESULTS.md` (reranker calibration).

---

## Planning Contract

### Key Technical Decisions

- KTD1. **Record digest failures in a separate failure ledger, not in `_imported.jsonl`.** The success sidecar's last-write-wins loader treats any row with a `content_sha256` as digested (`agent/tools/claude_session_digest_adapter.py`, sidecar loader near line 274). A separate `_failed.jsonl` next to it, keyed by session id and content hash, with attempt count and last error, keeps the success contract untouched. A session whose content hash changes gets a fresh attempt count. Ledger writes happen under the existing `.digest-backfill.lock` that `backfill` holds for the whole run, the same guard as `_imported.jsonl`.
- KTD2. **Failures still count against `--limit`, and the default limit follows the measured arrival rate.** The limit bounds LLM cost per tick, so attempts count, not successes. With skip-after-3, a failing session stops consuming budget after 3 ticks. The default `--limit` is set so hourly capacity exceeds the per-hour arrival rate of real sessions (after the KTD3 filters) with margin; the measured rate goes in the PR.
- KTD3. **One candidate list, newest first, filtered before parsing.** Build a list of (source, path, mtime) from all session roots without parsing, drop files older than `--since-days` (default 60) or modified in the last 60 minutes, sort by mtime descending, and parse each session lazily in `_process`. The normalized session is then skipped when its first user turn starts with the adapter's `SYSTEM_PROMPT` or `CHUNK_SYSTEM_PROMPT`. (session-settled: user-approved; newest first within 60 days, chosen over draining all 4,205: most of the backlog is stale and costs one LLM call each.)
- KTD4. **Mark headless calls with an env var, checked first in the hook.** `agent/tools/llm_providers/claude_code.py` sets `BRAINSTACK_HEADLESS=1` on the `claude -p` subprocess. `runtime/adapters/claude_code/hooks.py` returns before any work when it is set, with no event logged. Hook settings flags on `claude -p` were the alternative; an env var is one seam and is easy to test.
- KTD5. **Diagnose the haiku refusal before choosing a fix.** Two candidate causes: summarizing self-transcripts, which contain the summarizer's own instructions and schema; and recalled memories injected into the summarizer prompt. KTD3 and KTD4 remove both. The fix order for what remains: lower `SINGLE_PASS_TOKEN_LIMIT` so more sessions use the chunked path; then extract the first JSON object from a `result` wrapped in markdown fences or prose (plain `json.loads` of `result` already exists); then switch the digest model. (session-settled: user-approved; switch the model only if prompt fixes fail.)
- KTD6. **The eval scores `build_recall_block` with its own retriever against a private index of a brain copy.** The eval writes a private `XDG_CONFIG_HOME/recall/config.json` whose sources point at the brain copy, builds the index once with private `XDG_CONFIG_HOME` and `XDG_CACHE_HOME`, serially, with one embedder, and refuses to start when either is missing or resolves to a live path. It builds its own `HybridRetriever` with the daemon's reranker model and rerank depth loaded, and passes `rerank` per case the way the daemon would, because `auto_recall._load_retriever` hard-codes no reranker. Gold matches by canonical brain path, with stem fallback only for imports copies. Cases live under `$XDG_DATA_HOME/recall/eval/` with mode 600, never in the repo or the brain. CI runs the scorer on a small synthetic fixture only.
- KTD7. **The injection rule is a config policy, and its default follows the eval.** New runtime keys: `auto_recall_inject_policy` (`score` or `rank`), `auto_recall_rank_top` (default 2), and `auto_recall_rank_ratio` (default 0.8). `rank` takes the top N in the retriever's returned order, plus one more only when its RRF `score` is at least ratio times the top RRF score. `rerank_score` stays with the existing `auto_recall_min_rerank` gate. `auto_recall_min_score` stays as a floor; `rank` is evaluated with the floor at 0.0 and 0.3, never the live 0.70, because at an equal floor `rank` injects a subset of `score`. The PR sets the code default to `rank` only if the eval shows it wins; otherwise the default stays `score`, and the evidence goes in the PR.
- KTD8. **Exclusions and brain/imports dedupe run before the existing dedup store.** Path globs (`**/MEMORY.md`, `**/.trash/**`, `**/semantic/claims/**`) are filtered out after results are normalized. Same-stem candidates collapse only when one is from the `brain` source and the other from `imports`, keeping the brain copy; same-stem docs from the same source both stay. This runs before `dedup_store.split`, which keys on path.
- KTD9. **Fix the tie-break in both sort keys in `recall/core.py`.** On equal primary score, prefer the brain source before comparing paths, in `_rank_key` and in `_temporal_rank_key`, because the default `superseded_policy="demote"` re-sorts with the temporal key. This applies to the CLI too, which is intended.
- KTD10. **The reranker policy is `off` by default and rides the daemon's per-request `rerank` field.** `auto_recall_rerank_policy` is `off` or `shape`. `shape` asks for reranking only for prompts under 300 characters with no ID token, URL, or pasted block. The hook always sends an explicit `rerank` boolean. A daemon started without the reranker treats `rerank=True` as false and reports `reranked: false`, instead of cold-loading the model. The default changes only if the eval shows a gain on the shaped subset.

### High-Level Technical Design

Digest tick with the failure ledger:

```mermaid
flowchart TD
  A[hourly tick] --> L[list session paths + mtimes from all sources, no parsing]
  L --> W[drop older than since-days or modified in last 60 min; sort newest first]
  W --> B[next candidate]
  B --> C{in success sidecar with same hash?}
  C -- yes --> B
  C -- no --> D{failure ledger: attempts >= 3 for same hash?}
  D -- yes --> E[count as given up, skip] --> B
  D -- no --> F{limit or time budget left?}
  F -- no --> G[count pending, stop]
  F -- yes --> P[parse session]
  P --> S{first user turn is the summarizer prompt?}
  S -- yes --> B
  S -- no --> H[summarize with claude -p, BRAINSTACK_HEADLESS=1]
  H -- ok --> I[write digest + success sidecar row]
  H -- LLMError --> J[append failure ledger row, attempts + 1]
  H -- other exception --> J
  I --> B
  J --> B
```

Auto-recall gate order after this plan:

```mermaid
flowchart LR
  P[prompt] --> S{headless env? task-notification? oversize chars or bytes? short or ack?}
  S -- skip --> X[skip event with reason]
  S -- go --> Q[daemon query, explicit rerank bool: true only if policy=shape and prompt is shaped]
  Q --> N[normalize] --> E[exclude globs] --> D[brain/imports same-stem dedupe, keep brain]
  D --> R{inject policy}
  R -- score --> G1[min_score gate]
  R -- rank --> G2[top N + RRF ratio rule, min_score floor]
  G1 --> DD[session dedup store] --> B[render block, byte-stable header]
  G2 --> DD
```

### Assumptions

- The haiku failures are not an account problem, because 33 runs did write digests. Intermittent rate or budget limits are checked in U4's diagnosis.
- The real session arrival rate is unknown until self-transcripts are filtered. Before filtering, about 105 Claude sessions and 549 Codex rollouts arrived in 7 days. U2 measures the filtered rate and sets the default limit from it.

### Risks

- **Ratio rule across collections.** RRF scores are normalized per collection, so "0.8 times the top" compares across lists only approximately. The eval decides whether that matters.
- **Small eval.** About 340 cases, 20 of them hand-labelled with an existing gold doc, so one case flip moves the headline metric 5 points. Gates count net cases, settings are chosen on the train split only, holdout is reported separately, and gate-pass and R@5 are also reported on all cases.
- **One embedder at a time.** Running more than one fastembed ONNX embedder at once on this machine is unsafe, and the embedded Qdrant store takes a per-process lock. The eval runs serially against its private index.

---

## Implementation Units

### U1. Real-prompt eval harness

- **Goal:** one command scores the auto-recall injection path on real prompts and fails on regression.
- **Requirements:** R6, R12.
- **Dependencies:** none.
- **Files:** `eval/real_prompt_eval.py` (new), `eval/auto_recall_harness.py`, `eval/README.md`, `Makefile` (an `eval-real` target, local only), `tests/eval/test_real_prompt_eval.py` (new), `tests/eval/fixtures/real_eval_synthetic.jsonl` (new).
- **Approach:**
  1. Case schema: id, query, query shape, gold paths, gold confidence, gold existed, source, split.
  2. Seed the private store from `~/.local/share/recall/eval/seed-2026-12-17/` (about 340 cases), 20% holdout by hash, plus a frozen `cases_v1` copy.
  3. Set up the private config and index per KTD6.
  4. Run `should_skip` and `build_recall_block` per case with a given runtime config and the KTD6 retriever.
  5. Metrics: injected-gold, gate-pass (gold survives the gate), abstention correctness (scored only on cases whose gold is absent from the brain copy), R@1, R@5, MRR, each split by split, query shape, and gold-existed.
  6. `--baseline <file>` exits non-zero when gold-existed injected-gold loses 2 or more net cases or any query shape loses more than 1 net case. Append each run to `eval_history.jsonl` in the private store.
- **Execution note:** write the scorer test-first against the synthetic fixture; the real run is a manual verification step.
- **Patterns to follow:** `eval/auto_recall_harness.py`, `eval/bench_recall_ab.py` metrics, `tests/test_bench_harness.py` (tmp `XDG_CACHE_HOME`).
- **Test scenarios:**
  - A case whose gold doc is in the injected block counts as injected-gold and gate-pass.
  - A case whose gold is ranked but dropped by the gate counts gate-pass false and appears in R@5.
  - A case whose gold is absent from the brain copy and gets an empty injection counts as correct abstention; with an injection it counts as a false injection.
  - Gold `memory/x/foo.md` matches its imports copy `imports/y/foo.md`; a different `memory/z/foo.md` does not match.
  - The baseline gate exits non-zero at a net loss of 2 gold-existed cases, and zero at a net loss of 1.
  - A `shape`-policy run produces non-null rerank scores for shaped cases and null for others.
  - The run refuses to start when the private config, the cache dir, or the brain root is missing or resolves to a live path.
  - The case store file is created with mode 600 outside the repo.
- **Verification:** a manual run on a brain copy writes the default-config baseline row. Its R@1 and MRR land near the seed metrics (about 0.35 and 0.52); a gap is explained in the PR, not tuned away.

### U2. Digest candidate list, failure ledger, and status history

- **Goal:** failed, self-generated, and in-progress sessions stop blocking the queue, and the backlog is visible.
- **Requirements:** R1, R2, R3.
- **Dependencies:** none.
- **Files:** `agent/tools/claude_session_digest_adapter.py`, `agent/tools/digest_cli.py`, `agent/tools/sync_claude_extras.py`, `recall/health.py`, `docs/operational-notes.md`, `tests/test_session_digest.py`, `tests/test_digest_budget.py`, `tests/recall/test_health.py`.
- **Approach:**
  1. Build the candidate list and filters per KTD3, replacing the per-source sorted walks in `backfill`.
  2. Add the failure ledger per KTD1, written in both the `LLMError` and generic exception branches of `_process`.
  3. Skip sessions with 3 or more failures for the same content hash, and count them as given up.
  4. Measure the filtered arrival rate on a brain copy and set the default `--limit` per KTD2.
  5. `_write_digest_status` reads the previous status and carries forward `consecutive_failed_runs` and `previous_pending`, and adds `failed` and `given_up`. The summary line that `sync_claude_extras.py` scrapes adds the same counts.
  6. Add a `digest_backlog` health check: WARN when `consecutive_failed_runs` is 2 or more, or pending grew past a threshold derived from the arrival rate; PASS with counts otherwise; SKIP when the status file is missing.
- **Execution note:** start with a failing test that reproduces head-of-line blocking: 3 always-failing sessions newer than 1 good session, limit 3, run 4 ticks. Today the good one never digests; after the fix it digests on tick 4.
- **Patterns to follow:** the existing sidecar append in the adapter, `tests/test_digest_budget.py` fake providers.
- **Test scenarios:**
  - Head-of-line case: on tick 4 the good session is digested and the 3 failing ones are given up.
  - A failed session whose file content changes gets a new attempt.
  - The success sidecar loader ignores the failure ledger, and a session that later succeeds is digested once.
  - A session whose first user turn is the summarizer prompt is never processed and not counted as pending.
  - A session modified in the last 60 minutes is not processed while an idle older session is.
  - Ordering: with a newer Codex session and an older Claude session at limit 1, the Codex session is processed first.
  - A session older than `--since-days` is not counted as pending.
  - A second concurrent incremental run exits on the run lock without writing.
  - Writing the status twice with failures carries `consecutive_failed_runs` to 2; readers that only read `processed` and `pending` still work.
  - Health: WARN after 2 failed runs or growing pending, PASS on a clean status, SKIP when the status file is missing.
- **Verification:** on a brain copy, the filtered pending count and arrival rate are recorded, and two consecutive incremental runs write at least one digest.

### U3. Hook skips for headless, task-notification, and oversize prompts

- **Goal:** auto-recall fires only for real user prompts it can serve.
- **Requirements:** R5, R7.
- **Dependencies:** none.
- **Files:** `agent/tools/llm_providers/claude_code.py`, `runtime/adapters/claude_code/hooks.py`, `runtime/adapters/claude_code/auto_recall.py`, `recall/daemon_client.py`, `tests/test_llm_providers.py`, `tests/runtime/test_auto_recall.py`, `tests/runtime/test_hook_daemon_path.py`.
- **Approach:**
  1. Set `BRAINSTACK_HEADLESS=1` in the subprocess env in `_run_once` (KTD4).
  2. In the hook, return immediately when that env var is set.
  3. Mirror the daemon's `MAX_PROMPT_CHARS` and `MAX_REQUEST_BYTES` as literals in `recall/daemon_client.py`, the way it already mirrors the protocol version, so the hook never imports `recall.daemon`.
  4. Extend `should_skip` with `task_notification` (prompt starts with a task-notification tag) and `oversize` (over the char limit, or the encoded request line over the byte limit).
- **Patterns to follow:** existing `should_skip` reasons and `TestShouldSkip`.
- **Test scenarios:**
  - The provider passes `BRAINSTACK_HEADLESS=1` to the subprocess and keeps the rest of the inherited env.
  - The hook with the env var set returns no output, makes no daemon call, and logs no event.
  - A task-notification prompt logs `x_outcome=skip` with `x_skip_reason=task_notification`.
  - A prompt one character over the char limit logs `oversize`; one at the limit proceeds.
  - A non-ASCII prompt under the char limit whose encoded request is over 64 KB logs `oversize`.
  - Importing the hook module does not import `recall.daemon`.
  - A normal prompt still goes through the daemon path unchanged.
- **Verification:** an end-to-end hook call with a 200 KB prompt records a skip, not `unavailable`, and a real `claude -p` call confirms the hook subprocess sees `BRAINSTACK_HEADLESS`.

### U4. Haiku schema-validation root cause and fix

- **Goal:** a normal session digests successfully with the default provider.
- **Requirements:** R4.
- **Dependencies:** U2, U3 (remove the self-transcript and hook-injection factors first).
- **Files:** `agent/tools/llm_providers/claude_code.py`, `agent/tools/claude_session_digest_adapter.py`, `tests/test_llm_providers.py`, `tests/test_session_digest.py`.
- **Approach:**
  1. Reproduce on 3 recorded failing sessions from a brain copy. For each, record whether it is a self-transcript, whether the hook injected a block on that call (hook event log), and the raw `claude -p` envelope, before changing code.
  2. Re-run them with U2 and U3 in place. If they pass, record that as the fix.
  3. Otherwise apply the KTD5 fix order, stopping at the first rung that makes all 3 pass. The fenced or prose JSON extraction ships only if lowering the single-pass limit alone does not.
- **Execution note:** this is diagnosis first. Record the raw envelopes before changing code.
- **Test scenarios:**
  - (If the extraction rung ships) An envelope whose `result` holds JSON inside markdown fences or after a sentence passes validation.
  - An envelope whose `result` text is a refusal with no JSON raises `LLMError` with a preview.
  - (If the limit changes) A session just above the new single-pass limit uses the chunked path.
- **Verification:** the 3 reproduced sessions digest successfully on a brain copy; the cause and fix are written in the PR description.

### U5. Rank-based injection, exclusions, dedupe, and tie-break

- **Goal:** the right doc survives the gate, and no doc injects twice.
- **Requirements:** R8, R9, R10, R12.
- **Dependencies:** U1 (decides the default).
- **Files:** `runtime/adapters/claude_code/config.py`, `runtime/adapters/claude_code/auto_recall.py`, `recall/core.py`, `docs/operational-notes.md`, `tests/runtime/test_runtime_config.py`, `tests/runtime/test_auto_recall.py`, `tests/recall/test_core.py`.
- **Approach:**
  1. Add the KTD7 keys to `RuntimeConfig` and the layered merge.
  2. In `build_recall_block`, after normalizing: exclude globs, collapse brain/imports same-stem pairs, apply the selected policy, then the existing dedup store (KTD8).
  3. Change both sort keys per KTD9.
  4. Run U1 on the train split for `score` at 0.70, and for `rank` at 2 / 0.8 with floors 0.0 and 0.3. Set the code default from the result, and report holdout numbers in the PR.
- **Execution note:** keep `TestTelemetryContractV12` green; header and line format must not change.
- **Patterns to follow:** `TestRelevanceGates` fake retriever, `scalar()` config merge.
- **Test scenarios:**
  - Rank policy with RRF scores 1.0, 0.9, 0.7 injects 2 docs; with 1.0, 0.95, 0.85 injects 3.
  - Rank policy applies the `min_score` floor.
  - Rank policy with negative rerank scores still applies the ratio to RRF scores and injects the top doc.
  - `memory/a/foo.md` and `imports/b/foo.md` with equal scores inject once, as the brain copy.
  - Two same-stem docs from the same source both stay.
  - `MEMORY.md`, a `.trash` path, and a claims path never inject.
  - Score policy with default settings behaves exactly as today.
  - Core tie-break with the default `superseded_policy="demote"`: equal scores return the brain document before the imports document.
  - The rendered header and per-doc lines match the v1.2 regexes.
- **Verification:** the chosen default meets the Success Criteria gate on train and is reported on holdout; numbers go in the PR.

### U6. Shape-gated reranker policy

- **Goal:** rerank only where it helps, if it helps.
- **Requirements:** R11.
- **Dependencies:** U1, U5.
- **Files:** `runtime/adapters/claude_code/config.py`, `runtime/adapters/claude_code/hooks.py`, `runtime/adapters/claude_code/auto_recall.py`, `recall/daemon.py`, `tests/runtime/test_auto_recall.py`, `tests/runtime/test_hook_daemon_path.py`, `tests/recall/test_daemon.py`.
- **Approach:**
  1. Add `auto_recall_rerank_policy` per KTD10 and a shape classifier (length, ID tokens, URLs, pasted blocks).
  2. The hook always sends an explicit `rerank` boolean: true only for shaped prompts under `shape`.
  3. The daemon treats `rerank=True` as false when started without the reranker and reports `reranked: false`; existing resident loading and status reporting stay.
  4. Score with U1 on the shaped subset; leave the default `off` unless it wins there without any shape losing more than 1 net case.
- **Test scenarios:**
  - A short question gets `rerank=True`; prompts with `PKG_123`, a URL, or a pasted log get `rerank=False`.
  - Policy `off` sends `rerank=False` on every request.
  - A daemon started without the reranker answers a `rerank=True` request unranked with `reranked: false` and loads no model.
- **Verification:** U1 results for `off` and `shape` are both in the PR, and the default matches the winner.

---

## Verification Contract

| Gate | Command or check | Applies to |
|---|---|---|
| Setup | create `.venv` in the worktree and install the repo's dev dependencies; check whether `/tmp/agentic-venv` exists, because the Makefile prefers it over `PY` | all units |
| Lint | `make lint-ci` | all units |
| CI test suite | `make test-ci PY=.venv/bin/python` (sets `BRAINSTACK_SKIP_LAUNCHCTL`, excludes `embeddings` and `machine` marks) | all units |
| Full local suite | `.venv/bin/python -m pytest tests/ -q` with a private `XDG_CACHE_HOME`, diffed against a clean baseline run on `main` | all units |
| Real-prompt eval | `make eval-real` against a brain copy; baseline row first, then one row per candidate config | U1, U5, U6 |
| Brain-copy smoke | the `brainstack-fullday` skill, or two `digest_cli.py incremental` runs and hook calls against a copied brain with a private socket and cache | U2, U3, U4 |
| No live writes | `~/.agent`, `~/.agent/runtime/recall.sock`, and `~/.cache/recall/qdrant` have unchanged mtimes after the test and eval runs | all units |

---

## Definition of Done

- All units' test scenarios exist and pass; CI and the full local suite show no new failures against the baseline.
- The eval report in the PR shows the baseline and the chosen defaults on train and holdout, split by query shape and gold-existed.
- U2's filtered backlog and arrival rate, and U4's root cause and evidence, are in the PR description.
- `docs/operational-notes.md` documents the new runtime keys, the failure ledger, and the `digest_backlog` check.
- No real prompt text or eval cases are committed. No abandoned experiment code is left in the diff.

---

## Operational Notes

Rollout after merge, in order. Each step needs the user's go-ahead, because the live install runs from the `~/Documents/brainstack` checkout:

1. Pull the merged `main` into the live checkout.
2. Set the chosen `auto_recall_*` keys in `~/.agent/runtime/pyproject.toml`. If `rank` shipped, replace the live `auto_recall_min_score = 0.70` with the floor the eval chose.
3. Restart `com.brainstack.recall-daemon`, with the reranker loaded only if U6 shipped `shape`.
4. Watch the next 3 hourly digest runs (`digest_status.json`) and `recall stats` for the unavailable rate.
