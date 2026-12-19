# Evaluation harnesses

## `bench_recall_ab.py`: does recall surface the right memory?

A reproducible auto-recall A/B. The honest precondition for "memory makes the
agent better" is "memory surfaces the right note when asked," and that is what
this measures, on a labeled set, comparing:

- **A (no memory):** an empty brain surfaces nothing, so every memory-grounded
  metric is 0 by construction.
- **B (with recall):** a `HybridRetriever` over the labeled corpus, queried
  with each question.

```bash
make bench                 # ships a labeled synthetic set (16 docs, 21 questions)
python eval/bench_recall_ab.py --json
python eval/bench_recall_ab.py --dataset eval/data/longmemeval_s_cleaned.json
python eval/bench_recall_ab.py --dataset eval/bench_dataset_contradictions.json
python eval/bench_recall_ab.py --dataset eval/data/lme_v2   # LongMemEval-V2 root
python eval/bench_recall_ab.py --dataset X --limit 50       # cheap smoke of a big set
```

Metrics (condition B): recall@1/3/5 and MRR over questions with `supports`
labels; answer-coverage@5 over all questions (the "re-explanation avoided" /
retrieval-sufficiency proxy); and, on contradiction-labelled sets such as
`bench_dataset_contradictions.json`, stale-ahead rate (an outdated doc
outranks the current one) and stale-answer-coverage@5 (the outdated answer
text reaches the injected context). Latest numbers and methodology are in
[`RESULTS.md`](RESULTS.md); `--write-results` refreshes the marked block.

`--dataset` accepts three shapes (conversion in `longmemeval_convert.py`):
native `{corpus, questions}` JSON, LongMemEval v1 JSON (each session becomes
one doc; each question retrieves within its own haystack), or a prepared
LongMemEval-V2 data directory (`questions.jsonl` + `trajectories.jsonl` +
`haystacks/lme_v2_<tier>.json`; V2 has no answer-trajectory labels, so its
questions are coverage-only). Small labeled sets ship in `eval/`; large
downloaded benchmarks live in `eval/data/`, which is gitignored — download
LongMemEval-S from
`https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned` and V2 from
`https://huggingface.co/datasets/xiaowu0162/longmemeval-v2`.

### Honest scope

This is a **retrieval-grounded** benchmark, not an end-to-end task-success
score with an LLM judge. It proves the right memory is surfaced; it does not by
itself prove the agent's final answer is better. The shipped set is synthetic
and small, with distractor documents and indirect phrasing added so the score
is not a trivial 1.000. The same code path runs the public **LongMemEval-S**
(500 questions, per-question haystacks) and **LongMemEval-V2** (451 questions,
coverage-only) sets; per-run numbers and caveats live in
[`RESULTS.md`](RESULTS.md).

## `calibrate_rerank_gate.py`: what should `auto_recall_min_rerank` be?

Auto-recall can refuse to inject a memory whose cross-encoder score is below
`auto_recall_min_rerank`. That threshold is **model-specific** — cross-encoder
outputs are raw logits, not probabilities — so it has to be measured, not
guessed. This script sweeps every distinct score in a labelled set and reports
precision, strict precision, relevance-2 recall and harmful (irrelevant)
injections at each candidate threshold.

```bash
# Heavy: loads a real cross-encoder. Never runs in `make test-ci`.
.venv/bin/python3 eval/calibrate_rerank_gate.py \
    --labels eval/labels/rerank_gate_labels.jsonl \
    --model jinaai/jina-reranker-v1-turbo-en \
    --min-recall2 0.7 --write-results \
    --curve-out eval/rerank_gate_curve.json

# Compare a second model (omit --write-results so it doesn't clobber the report)
.venv/bin/python3 eval/calibrate_rerank_gate.py \
    --labels eval/labels/rerank_gate_labels.jsonl \
    --model Xenova/ms-marco-MiniLM-L-6-v2 --min-recall2 0.7
```

Labels are JSONL, one `{"prompt", "path", "relevance", "set"}` per line, with
`relevance` in `{0: irrelevant, 1: tangential, 2: directly relevant}`. Each
pair is scored on the same text the daemon reranks:
`_build_indexed_text(name, description, body)` truncated to
`recall.qdrant_backend.RERANK_TEXT_CAP` (2000) chars. The chosen point is the
highest-precision threshold that still recalls at least `--min-recall2` of the
relevance-2 pairs; ties prefer the tighter threshold. `--write-results`
replaces the block between `<!-- rerank-gate:start -->` and
`<!-- rerank-gate:end -->` in [`RESULTS.md`](RESULTS.md); `--scores-cache PATH`
reuses scores so you can re-sweep without reloading the model.

Exit code: 0 when a viable threshold exists, 1 when none does, 2 on bad input.
Re-run it whenever `ranking.reranker_model` changes — an old threshold on a new
model is worse than no gate. Latest numbers, the model comparison and the
measured rerank latency are in [`RESULTS.md`](RESULTS.md).

## `real_prompt_eval.py`: does auto-recall inject the right memory?

Scores the production injection path (`should_skip` then `build_recall_block`)
on the user's real prompts, with a given runtime config, against a private
index of a brain COPY. It reports, for all cases and split by split, query
shape, and gold-existed:

- **injected-gold**: a gold doc is in the rendered block.
- **gate-pass**: a gold doc survives every gate when the token budget is
  lifted. The gap to injected-gold is budget loss.
- **abstention**: only on cases whose gold is absent from the brain copy. An
  empty injection is correct; anything else is a false injection.
- **R@1, R@5, MRR**: over a deep ranking query (`--rank-depth`, default 50),
  on cases whose gold is present.

Gold matches by canonical path relative to the brain root (`memory/...`,
`imports/...`). A brain doc also matches its imports copy by stem, but two
different brain docs with the same stem do not match. A bare stem (the
hand-labelled seed format) matches any doc with that stem.

### Privacy and isolation

Cases hold real prompt text. They live only in the private store,
`$XDG_DATA_HOME/recall/eval/` (default `~/.local/share/recall/eval/`), with
files at mode 600 and directories at mode 700. The store refuses a path
inside the repo or the live brain. Run files and `eval_history.jsonl` hold
case ids, paths, and metrics, never prompt text.

`setup` and `run` refuse to start when the brain copy, the private
`XDG_CONFIG_HOME`, or the private `XDG_CACHE_HOME` is missing, or resolves
(after symlinks) to, inside, or around `~/.config/recall`, `~/.cache/recall`,
or `~/.agent`. The run points the daemon socket at a path that never exists.
Build the index serially: only one fastembed embedder may run at a time, and
the embedded Qdrant store takes a per-process lock.

### Usage

```bash
E=~/.local/share/recall/eval
# 1. Build the case store once (about 300 cases; 20% holdout by hash; a
#    frozen cases_v1.jsonl copy that later seeds never overwrite).
.venv/bin/python eval/real_prompt_eval.py seed --seed-dir $E/seed-2026-12-17 \
    --rerank-labels ~/Documents/brainstack-audit-2026-09-04/labels/rerank_gate_labels.jsonl

# 2. Copy the brain, then write the private config and build the index.
rsync -a --exclude runtime/ ~/.agent/ $E/brain-copy/
.venv/bin/python eval/real_prompt_eval.py setup --brain-copy $E/brain-copy \
    --xdg-config $E/xdg-config --xdg-cache $E/xdg-cache \
    --from-config ~/.config/recall/config.json --build-index

# 3. The default-config baseline row, then candidate configs.
make eval-real PY=.venv/bin/python EVAL_ARGS="--label baseline"
make eval-real PY=.venv/bin/python \
    EVAL_ARGS="--set auto_recall_min_score=0.70 --baseline $E/runs/<baseline-id>.json"
make eval-real PY=.venv/bin/python EVAL_ARGS="--split holdout --rerank-policy shape"
```

`run` starts from the code defaults (`RuntimeConfig()`), not the layered user
config; pass `--runtime-config FILE` to start from a specific pyproject.toml.
`--set KEY=VALUE` (repeatable) and `--overrides-json FILE` take `auto_recall_*`
keys. Every `auto_recall_*` config field whose name, without the prefix,
matches a `build_recall_block` or `should_skip` parameter flows through, so
new keys work without a harness change. A key that RuntimeConfig lacks, a
value that does not coerce, or a key with no effect on the eval (such as
`auto_recall_timeout_ms`) is refused with exit 2.

`--rerank-policy` is `off`, `shape` (rerank prompts under 300 characters with
no ID token, URL, or pasted block), or `all`. It defaults to
`auto_recall_rerank_policy` when the config has that key, else `off`. Every
retrieval sends an explicit `rerank` boolean, as the hook does to the daemon.

Each run writes `runs/<id>.json` and appends one row to `eval_history.jsonl`.
`--baseline <run file>` compares injected-gold per case over the shared case
ids, and exits 1 when gold-existed cases lose 2 or more net cases, or any
query shape loses more than 1 net case. `--split` defaults to `train`; choose
settings on train and report holdout separately.

CI runs only the hermetic scorer tests (`tests/eval/test_real_prompt_eval.py`)
on a synthetic fixture with a fake retriever.

## `auto_recall_harness.py`: manual side-by-side grading

Generates prompt pairs (with/without injected context) for human grading. See
its module docstring.

## `load_test_locking.py`

Stress test for the brain lock under concurrent writers.
