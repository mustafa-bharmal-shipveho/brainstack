#!/usr/bin/env python3
"""Real-prompt eval for the auto-recall injection path (plan U1, R6, R12).

Scores what auto-recall would actually inject for the user's real prompts,
not what the retriever ranks. Each case runs through the production
`should_skip` and `build_recall_block`, with a given runtime config, against
a private index of a brain COPY. Metrics:

- injected-gold: a gold doc is in the rendered block.
- gate-pass: a gold doc survives every gate (score, rerank, inject policy)
  when the token budget is lifted. Budget loss is the gap between the two.
- abstention correctness: scored only on cases whose gold is absent from
  the brain copy. An empty injection is correct; anything else is a false
  injection.
- R@1, R@5, MRR over a deep ranking query (`--rank-depth`, default 50), on
  cases whose gold is present.

Each is reported for all cases and split by split, query shape, and
gold-existed (did the gold doc exist when the prompt was typed).

Subcommands::

    real_prompt_eval.py seed  [--seed-dir DIR] [--store DIR] [--force]
                              [--rerank-labels FILE]
    real_prompt_eval.py setup --brain-copy DIR --xdg-config DIR --xdg-cache DIR
                              [--from-config FILE] [--build-index]
    real_prompt_eval.py run   --brain-copy DIR --xdg-config DIR --xdg-cache DIR
                              [--split train|holdout|all] [--set KEY=VALUE ...]
                              [--overrides-json FILE] [--rerank-policy off|shape|all]
                              [--baseline RUN.json] [--label TEXT]

Privacy: cases hold real prompt text, so they live only in the private store
(`$XDG_DATA_HOME/recall/eval/`, files mode 600, dir mode 700), never in the
repo or the brain. Run files and `eval_history.jsonl` hold case ids, paths,
and metrics, never prompt text.

Isolation (KTD6): `setup` and `run` refuse to start when the brain copy, the
private `XDG_CONFIG_HOME`, or the private `XDG_CACHE_HOME` is missing or
resolves to (or contains, or sits inside) a live path: `~/.config/recall`,
`~/.cache/recall`, `~/.agent`. Run the index build serially, one embedder at
a time; the embedded Qdrant store takes a per-process lock.

Exit codes: 0 ok, 1 baseline regression gate failed, 2 refused (safety or
config error).
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import hashlib
import inspect
import json
import os
import re
import sys
from collections import defaultdict
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from runtime.adapters.claude_code import auto_recall  # noqa: E402
from runtime.adapters.claude_code.config import RERANK_POLICIES as _CONFIG_RERANK_POLICIES  # noqa: E402
from runtime.adapters.claude_code.config import RuntimeConfig  # noqa: E402

# ---------------------------------------------------------------------------
# constants
# ---------------------------------------------------------------------------

CASE_FIELDS = ("id", "query", "query_shape", "gold_paths", "gold_confidence",
               "gold_existed", "source", "split")

# Regression gate (plan U1 step 6). Fail when gold-existed injected-gold
# loses 2 or more NET cases, or any query shape loses more than 1 net case.
GOLD_EXISTED_FAIL_AT = 2
SHAPE_MAX_NET_LOSS = 1

RERANK_POLICIES = (*_CONFIG_RERANK_POLICIES, "all")
DEFAULT_RANK_DEPTH = 50
# Holdout is 1 in HOLDOUT_MOD cases, chosen by a hash of the case id.
HOLDOUT_MOD = 5
# Lifts the token budget for the gate-pass pass of build_recall_block.
_UNBOUNDED_BUDGET = 10**9

# Env vars the run sets for the private retriever, restored afterwards.
PRIVATE_ENV_KEYS = ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "BRAIN_ROOT", "BRAIN_HOME",
                    "RECALL_DAEMON_SOCKET", "RECALL_RUNTIME_CONFIG")

# RuntimeConfig field -> build_recall_block / should_skip parameter name,
# where stripping the `auto_recall_` prefix does not give the name.
_PARAM_ALIASES = {"auto_recall_k": "k", "auto_recall_budget_tokens": "budget_tokens"}
# Parameters the harness supplies itself; never mapped from config.
_HARNESS_PARAMS = {"prompt", "retriever", "dedup_store", "brain_root"}
# Config keys the harness consumes directly rather than passing through.
_HARNESS_KEYS = {"auto_recall_rerank_policy"}


class EvalSafetyError(RuntimeError):
    """The run would touch a live path or a required private path is missing."""


class EvalConfigError(ValueError):
    """A runtime-config override is unknown, malformed, or has no effect."""


# ---------------------------------------------------------------------------
# cases
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class EvalCase:
    id: str
    query: str
    query_shape: str
    gold_paths: list[str]
    gold_confidence: str
    gold_existed: bool
    source: str
    split: str


def load_cases(path: Path) -> list[EvalCase]:
    out: list[EvalCase] = []
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        row = json.loads(line)
        missing = [f for f in CASE_FIELDS if f not in row]
        if missing:
            raise ValueError(f"{path}:{n}: case missing field(s) {missing}")
        out.append(EvalCase(
            id=str(row["id"]), query=str(row["query"]), query_shape=str(row["query_shape"]),
            gold_paths=[str(g) for g in row["gold_paths"]],
            gold_confidence=str(row["gold_confidence"]),
            gold_existed=bool(row["gold_existed"]), source=str(row["source"]),
            split=str(row["split"]),
        ))
    return out


def split_for(case_id: str) -> str:
    h = int(hashlib.sha256(case_id.encode("utf-8")).hexdigest(), 16)
    return "holdout" if h % HOLDOUT_MOD == 0 else "train"


_URL_RE = re.compile(r"https?://\S+")
_WH_RE = re.compile(r"^(how|what|why|when|where|which|who|can|could|should|is|are|does|do|did)\b",
                    re.I)


def classify_shape(query: str) -> str:
    """Coarse shape for log-derived cases, which carry no hand label."""
    q = query.strip()
    urls = _URL_RE.findall(q)
    if urls:
        rest = _URL_RE.sub("", q).strip()
        return "url-only" if len(rest) < 15 else "url+text"
    if "```" in q or q.count("\n") >= 3 or len(q) > 600:
        return "paste"
    if len(q) < 40:
        return "short"
    if q.endswith("?") or _WH_RE.match(q):
        return "question"
    return "long-ask" if len(q) >= 200 else "statement"


# ---------------------------------------------------------------------------
# gold matching
# ---------------------------------------------------------------------------

def canonical_path(path: str, brain_root: Path | str | None) -> str:
    """Path relative to the brain root (`memory/...`, `imports/...`).

    A path outside the root, or any path when no root is given, is returned
    unchanged.
    """
    if brain_root:
        try:
            p = Path(path)
            root = Path(brain_root)
            if p.is_absolute():
                for cand_root in (root, Path(os.path.realpath(root))):
                    if p.is_relative_to(cand_root):
                        return p.relative_to(cand_root).as_posix()
        except (ValueError, OSError):
            pass
    return path


def _stem(path: str) -> str:
    name = path.rsplit("/", 1)[-1]
    return name[:-3] if name.endswith(".md") else name


def _is_imports(path: str) -> bool:
    return path.startswith("imports/")


def gold_matches(gold: str, candidate: str) -> bool:
    """Does canonical `candidate` satisfy `gold`?

    - A bare stem (no `/`, as in the hand-labelled seed) matches any doc
      with that stem.
    - A path matches its exact canonical path.
    - Stem fallback applies only to imports copies: `memory/x/foo.md`
      matches `imports/y/foo.md`, but not `memory/z/foo.md`.
    """
    g = gold.strip()
    if g.startswith("./"):
        g = g[2:]
    if "/" not in g:
        return _stem(candidate) == _stem(g)
    if candidate == g:
        return True
    return (_is_imports(candidate) or _is_imports(g)) and _stem(candidate) == _stem(g)


def _first_gold_rank(gold_paths: list[str], ranked: list[str]) -> int | None:
    for i, cand in enumerate(ranked, start=1):
        if any(gold_matches(g, cand) for g in gold_paths):
            return i
    return None


def gold_in_corpus(gold_paths: list[str], corpus: Iterable[str] | None) -> bool:
    if corpus is None:
        return True
    return any(gold_matches(g, c) for c in corpus for g in gold_paths)


def corpus_from_brain(brain_root: Path) -> set[str]:
    """Canonical paths of every markdown doc in the brain copy."""
    root = Path(brain_root)
    return {p.relative_to(root).as_posix() for p in root.rglob("*.md") if p.is_file()}


# ---------------------------------------------------------------------------
# runtime config
# ---------------------------------------------------------------------------

def _coerce_kind(type_str: str) -> str | None:
    t = str(type_str).replace(" ", "")
    return {
        "bool": "bool", "int": "int", "float": "float", "str": "str",
        "float|None": "float_or_none", "Optional[float]": "float_or_none",
        "Path": "path",
    }.get(t)


def _param_name(field_name: str) -> str:
    return _PARAM_ALIASES.get(field_name, field_name[len("auto_recall_"):])


def _params(fn) -> set[str]:
    return set(inspect.signature(fn).parameters)


def _consumed_keys() -> set[str]:
    """auto_recall_* keys that change what the eval measures."""
    block_params = _params(auto_recall.build_recall_block) - _HARNESS_PARAMS
    skip_params = _params(auto_recall.should_skip) - _HARNESS_PARAMS
    keys = set(_HARNESS_KEYS)
    for f in dataclasses.fields(RuntimeConfig):
        if f.name.startswith("auto_recall_") and _param_name(f.name) in (
                block_params | skip_params):
            keys.add(f.name)
    return keys


def parse_set_args(items: Iterable[str]) -> dict[str, Any]:
    """`KEY=VALUE` strings to a dict. VALUE is parsed as JSON when it can be
    (`0.3`, `true`, `4`), else kept as a string (`rank`, `none`)."""
    out: dict[str, Any] = {}
    for item in items:
        if "=" not in item:
            raise EvalConfigError(f"--set expects KEY=VALUE, got {item!r}")
        key, raw = item.split("=", 1)
        try:
            value: Any = json.loads(raw)
        except json.JSONDecodeError:
            value = raw
        out[key.strip()] = value
    return out


def build_runtime_config(overrides: dict[str, Any],
                         base: RuntimeConfig | None = None) -> RuntimeConfig:
    """`base` (default: the code defaults, not the user's layered config)
    with `overrides` applied.

    Fails clearly on a key RuntimeConfig does not have (for example a key a
    later unit has not added yet), on a value that does not coerce, and on a
    key that would have no effect on what the eval measures, so a sweep never
    silently varies a no-op knob.
    """
    from runtime.adapters.claude_code.config import _coerce

    cfg = base if base is not None else RuntimeConfig()
    fields = {f.name: f for f in dataclasses.fields(RuntimeConfig)}
    consumed = _consumed_keys()
    changes: dict[str, Any] = {}
    for key, value in overrides.items():
        if key not in fields or not key.startswith("auto_recall_"):
            raise EvalConfigError(
                f"unknown runtime key {key!r}: RuntimeConfig has no such auto_recall_* "
                f"field in this build")
        if key not in consumed:
            raise EvalConfigError(
                f"runtime key {key!r} has no effect in the eval (it is not a "
                f"build_recall_block or should_skip input)")
        kind = _coerce_kind(fields[key].type)
        if kind is None:
            raise EvalConfigError(f"runtime key {key!r} has unsupported type {fields[key].type}")
        ok, coerced = _coerce(value, kind)
        if not ok:
            raise EvalConfigError(f"bad value for {key!r}: {value!r} is not a {kind}")
        changes[key] = coerced
    return dataclasses.replace(cfg, **changes)


def _call_kwargs(fn, cfg: RuntimeConfig) -> dict[str, Any]:
    """Map every auto_recall_* config field onto `fn`'s parameters by name,
    the same values the hook passes. New parameters a later unit adds (for
    example `inject_policy` from `auto_recall_inject_policy`) flow through
    without a harness change."""
    params = _params(fn) - _HARNESS_PARAMS
    kwargs: dict[str, Any] = {}
    for f in dataclasses.fields(cfg):
        if f.name.startswith("auto_recall_"):
            name = _param_name(f.name)
            if name in params:
                kwargs[name] = getattr(cfg, f.name)
    for name in ("config", "runtime_config"):
        if name in params:
            kwargs[name] = cfg
    return kwargs


def effective_config(cfg: RuntimeConfig) -> dict[str, Any]:
    out = {}
    for f in dataclasses.fields(cfg):
        if f.name.startswith("auto_recall_"):
            v = getattr(cfg, f.name)
            out[f.name] = str(v) if isinstance(v, Path) else v
    return out


# ---------------------------------------------------------------------------
# rerank policy (KTD10)
# ---------------------------------------------------------------------------

# One classifier: the hook's own (auto_recall.is_rerank_shaped), so the eval
# scores exactly the shape rule that ships.
is_rerank_shaped = auto_recall.is_rerank_shaped


def _check_policy(policy: str) -> None:
    if policy not in RERANK_POLICIES:
        raise EvalConfigError(f"rerank policy must be one of {RERANK_POLICIES}, got {policy!r}")


def rerank_for(prompt: str, policy: str) -> bool:
    _check_policy(policy)
    return policy == "all" or auto_recall.rerank_for_prompt(prompt, policy)


class _CaseRetriever:
    """Pins one explicit `rerank` boolean for a case, the way the hook sends
    one per daemon request, and memoises by (prompt, k) so the gate-pass
    pass reuses the same retrieval."""

    def __init__(self, base: Any, rerank: bool):
        self._base = base
        self._rerank = rerank
        self._memo: dict[tuple[str, int], list] = {}
        for attr in ("query_ms", "degraded", "index_stale"):
            if hasattr(base, attr):
                setattr(self, attr, getattr(base, attr))

    def query(self, prompt: str, *, k: int = 5, type_filter: Any = None,
              source_filter: Any = None) -> list:
        key = (prompt, k)
        if key not in self._memo:
            self._memo[key] = list(self._base.query(prompt, k=k, rerank=self._rerank))
        return list(self._memo[key])


# ---------------------------------------------------------------------------
# scoring
# ---------------------------------------------------------------------------

def score_case(case: EvalCase, retriever: Any, cfg: RuntimeConfig, *,
               rerank_policy: str, corpus: Iterable[str] | None,
               brain_root: Path | str | None, rank_depth: int = DEFAULT_RANK_DEPTH,
               return_block: bool = False) -> dict[str, Any]:
    rerank = rerank_for(case.query, rerank_policy)
    view = _CaseRetriever(retriever, rerank)
    present = gold_in_corpus(case.gold_paths, corpus)

    ranked = auto_recall.normalize_results(
        view.query(case.query, k=max(rank_depth, cfg.auto_recall_k)))
    ranked_paths = [canonical_path(c.path, brain_root) for c in ranked]
    rank = _first_gold_rank(case.gold_paths, ranked_paths) if present else None

    skip, reason = auto_recall.should_skip(
        case.query, **_call_kwargs(auto_recall.should_skip, cfg))
    block = ""
    outcome = "skip"
    injected: list = []
    gate_survivors: list = []
    if not skip:
        kwargs = _call_kwargs(auto_recall.build_recall_block, cfg)
        block, telemetry, injected = auto_recall.build_recall_block(
            case.query, view, brain_root=brain_root, **kwargs)
        outcome = telemetry.get("x_outcome", "?")
        kwargs["budget_tokens"] = _UNBOUNDED_BUDGET
        _, _, gate_survivors = auto_recall.build_recall_block(
            case.query, view, brain_root=brain_root, **kwargs)

    injected_paths = [canonical_path(c.path, brain_root) for c in injected]
    survivor_paths = [canonical_path(c.path, brain_root) for c in gate_survivors]

    def _hit(paths: list[str]) -> bool:
        return present and any(gold_matches(g, p) for p in paths for g in case.gold_paths)

    result: dict[str, Any] = {
        "split": case.split,
        "query_shape": case.query_shape,
        "gold_existed": case.gold_existed,
        "gold_confidence": case.gold_confidence,
        "source": case.source,
        "gold_in_corpus": present,
        "skipped": skip,
        "skip_reason": reason,
        "outcome": outcome,
        "rerank_requested": rerank,
        "rerank_scores": [c.rerank_score for c in ranked[:cfg.auto_recall_k]],
        "rank": rank,
        "in_r1": rank is not None and rank <= 1,
        "in_r5": rank is not None and rank <= 5,
        "n_injected": len(injected),
        "injected_paths": injected_paths,
        "injected_gold": _hit(injected_paths),
        "gate_pass": _hit(survivor_paths),
        "abstained_correctly": (not present) and not injected,
        "false_injection": (not present) and bool(injected),
    }
    if return_block:
        result["_block"] = block
    return result


def _rate(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def _aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    present = [r for r in rows if r["gold_in_corpus"]]
    absent = [r for r in rows if not r["gold_in_corpus"]]
    inj = sum(r["injected_gold"] for r in present)
    gate = sum(r["gate_pass"] for r in present)
    r1 = sum(r["in_r1"] for r in present)
    r5 = sum(r["in_r5"] for r in present)
    mrr = sum(1.0 / r["rank"] for r in present if r["rank"])
    abst = sum(r["abstained_correctly"] for r in absent)
    return {
        "n": len(rows),
        "n_gold_present": len(present),
        "n_gold_absent": len(absent),
        "n_skipped": sum(r["skipped"] for r in rows),
        "injected_gold_n": inj,
        "injected_gold": _rate(inj, len(present)),
        "gate_pass_n": gate,
        "gate_pass": _rate(gate, len(present)),
        "r1": _rate(r1, len(present)),
        "r5": _rate(r5, len(present)),
        "mrr": round(mrr / len(present), 4) if present else None,
        "abstention_correct": abst,
        "abstention_rate": _rate(abst, len(absent)),
        "false_injections": sum(r["false_injection"] for r in absent),
    }


def aggregate(results: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in results.values():
        existed = "true" if r["gold_existed"] else "false"
        for key in ("all", f"split={r['split']}", f"shape={r['query_shape']}",
                    f"gold_existed={existed}", f"gold_existed={existed},split={r['split']}"):
            groups[key].append(r)
    return {k: _aggregate(v) for k, v in sorted(groups.items(), key=lambda kv: (kv[0] != "all", kv[0]))}


def run_eval(cases: list[EvalCase], retriever: Any, cfg: RuntimeConfig, *,
             rerank_policy: str = "off", corpus: Iterable[str] | None = None,
             brain_root: Path | str | None = None,
             rank_depth: int = DEFAULT_RANK_DEPTH) -> dict[str, Any]:
    _check_policy(rerank_policy)
    corpus_set = set(corpus) if corpus is not None else None
    results = {
        c.id: score_case(c, retriever, cfg, rerank_policy=rerank_policy, corpus=corpus_set,
                         brain_root=brain_root, rank_depth=rank_depth)
        for c in cases
    }
    return {
        "rerank_policy": rerank_policy,
        "rank_depth": rank_depth,
        "config": effective_config(cfg),
        "n_cases": len(results),
        "metrics": aggregate(results),
        "cases": results,
    }


# ---------------------------------------------------------------------------
# baseline gate
# ---------------------------------------------------------------------------

def compare_to_baseline(current: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    """Net per-case comparison of injected-gold over the shared case ids.

    Net loss = cases injected in the baseline but not now, minus cases
    injected now but not in the baseline.
    """
    cur, base = current["cases"], baseline["cases"]
    shared = sorted(set(cur) & set(base))
    existed_net = 0
    shape_net: dict[str, int] = defaultdict(int)
    for cid in shared:
        delta = int(bool(base[cid]["injected_gold"])) - int(bool(cur[cid]["injected_gold"]))
        if not delta:
            continue
        if cur[cid].get("gold_existed"):
            existed_net += delta
        shape_net[str(cur[cid].get("query_shape"))] += delta
    reasons = []
    if existed_net >= GOLD_EXISTED_FAIL_AT:
        reasons.append(f"gold-existed injected-gold lost {existed_net} net cases "
                       f"(fails at {GOLD_EXISTED_FAIL_AT})")
    for shape, net in sorted(shape_net.items()):
        if net > SHAPE_MAX_NET_LOSS:
            reasons.append(f"shape {shape!r} lost {net} net cases (max {SHAPE_MAX_NET_LOSS})")
    return {
        "ok": not reasons,
        "reasons": reasons,
        "gold_existed_net_loss": existed_net,
        "shape_net_loss": dict(sorted(shape_net.items())),
        "n_compared": len(shared),
        "n_only_current": len(set(cur) - set(base)),
        "n_only_baseline": len(set(base) - set(cur)),
    }


# ---------------------------------------------------------------------------
# isolation (KTD6)
# ---------------------------------------------------------------------------

# The shell's own recall locations, captured at import: before
# `private_env` points these variables at the private dirs, so the live
# list below always describes the user's real install.
_AMBIENT_ENV: dict[str, str | None] = {
    k: os.environ.get(k)
    for k in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "BRAIN_ROOT", "BRAIN_HOME")
}


def live_paths() -> list[Path]:
    """Every path the eval must never touch: the conventional defaults,
    plus the recall dirs under an ambient XDG_CONFIG_HOME / XDG_CACHE_HOME
    and an ambient BRAIN_ROOT / BRAIN_HOME, when those were set."""
    home = Path.home()
    out = [home / ".config" / "recall", home / ".cache" / "recall", home / ".agent"]
    env = _AMBIENT_ENV
    for key in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        if env.get(key):
            out.append(Path(str(env[key])).expanduser() / "recall")
    for key in ("BRAIN_ROOT", "BRAIN_HOME"):
        if env.get(key):
            out.append(Path(str(env[key])).expanduser())
    return out


def _real(p: Path | str) -> Path:
    return Path(os.path.realpath(os.path.expanduser(str(p))))


def _overlaps(a: Path, b: Path) -> bool:
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def check_isolation(brain_root: Path | str, xdg_config_home: Path | str,
                    xdg_cache_home: Path | str, *, live: Iterable[Path] | None = None,
                    require_existing: bool = True) -> None:
    """Refuse unless every path is private and present.

    A path is live when it equals, contains, or sits inside a live path
    (after resolving symlinks). The recall dirs checked are the ones the
    retriever would actually use: `<xdg_config>/recall` and
    `<xdg_cache>/recall`. With `require_existing`, every source in the
    private config must also resolve inside the brain copy, and no symlink
    under the brain copy may resolve outside it.
    """
    live_list = [_real(p) for p in (live_paths() if live is None else live)]
    targets = {
        "brain copy": _real(brain_root),
        "private config dir": _real(Path(xdg_config_home) / "recall"),
        "private cache dir": _real(Path(xdg_cache_home) / "recall"),
    }
    for label, path in targets.items():
        for lp in live_list:
            if _overlaps(path, lp):
                raise EvalSafetyError(f"{label} {path} overlaps live path {lp}; refusing")
    if not require_existing:
        return
    if not Path(brain_root).is_dir():
        raise EvalSafetyError(f"brain copy missing: {brain_root}")
    cfg_file = Path(xdg_config_home) / "recall" / "config.json"
    if not cfg_file.is_file():
        raise EvalSafetyError(f"private recall config missing: {cfg_file} (run `setup` first)")
    if not Path(xdg_cache_home).is_dir():
        raise EvalSafetyError(f"private cache dir missing: {xdg_cache_home}")
    try:
        sources = json.loads(cfg_file.read_text(encoding="utf-8")).get("sources", [])
    except (OSError, ValueError, AttributeError) as exc:
        raise EvalSafetyError(f"private recall config unreadable: {cfg_file}: {exc}") from exc
    check_sources_inside(brain_root, [str(s.get("path", "")) for s in sources
                                      if isinstance(s, dict)])
    check_no_escaping_symlinks(brain_root)


def check_sources_inside(brain_root: Path | str, paths: Iterable[str]) -> None:
    """Refuse unless every source path, fully resolved (`$BRAIN_ROOT`
    already expanded, then `realpath`), sits inside the resolved brain copy.
    `$BRAIN_ROOT/../x` and a symlink out of the copy both fail here."""
    root = _real(brain_root)
    for raw in paths:
        resolved = _real(raw)
        if not resolved.is_relative_to(root):
            raise EvalSafetyError(
                f"source path {raw!r} resolves to {resolved}, outside the brain copy "
                f"{root}; refusing")


def check_no_escaping_symlinks(brain_root: Path | str) -> None:
    """Refuse when any symlink under the brain copy resolves outside it.
    One walk, no symlinks followed. `.git` is skipped: recall never reads
    it, and walking its object store is the slow part of a brain copy."""
    root = _real(brain_root)
    stack = [str(root)]
    while stack:
        top = stack.pop()
        try:
            entries = list(os.scandir(top))
        except OSError:
            continue
        for e in entries:
            if e.is_symlink():
                target = _real(e.path)
                if not target.is_relative_to(root):
                    raise EvalSafetyError(
                        f"symlink {e.path} resolves to {target}, outside the brain copy "
                        f"{root}; refusing")
            elif e.is_dir(follow_symlinks=False) and e.name != ".git":
                stack.append(e.path)


@contextlib.contextmanager
def private_env(brain_root: Path, xdg_config_home: Path, xdg_cache_home: Path) -> Iterator[None]:
    """Point every recall path resolver at the private dirs, then restore."""
    saved = {k: os.environ.get(k) for k in PRIVATE_ENV_KEYS}
    try:
        os.environ["XDG_CONFIG_HOME"] = str(xdg_config_home)
        os.environ["XDG_CACHE_HOME"] = str(xdg_cache_home)
        os.environ["BRAIN_ROOT"] = str(brain_root)
        os.environ["BRAIN_HOME"] = str(Path(brain_root) / "memory")
        # A socket path that never exists: nothing here may reach a daemon.
        os.environ["RECALL_DAEMON_SOCKET"] = str(Path(xdg_cache_home) / "recall" / "no-daemon.sock")
        os.environ.pop("RECALL_RUNTIME_CONFIG", None)
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# ---------------------------------------------------------------------------
# private store
# ---------------------------------------------------------------------------

def default_store_dir() -> Path:
    raw = os.environ.get("XDG_DATA_HOME")
    base = Path(raw).expanduser() if raw else Path.home() / ".local" / "share"
    return base / "recall" / "eval"


def _check_store(store: Path) -> Path:
    real = _real(store)
    if real.is_relative_to(_real(REPO_ROOT)):
        raise EvalSafetyError(f"store {store} is inside the repo; eval cases must stay private")
    agent = _real(Path.home() / ".agent")
    if _overlaps(real, agent):
        raise EvalSafetyError(f"store {store} overlaps the live brain {agent}")
    return Path(store)


def _ensure_store(store: Path) -> Path:
    store = _check_store(store)
    store.mkdir(parents=True, exist_ok=True)
    os.chmod(store, 0o700)
    return store


def _write_private(path: Path, text: str) -> Path:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    return path


def _append_private(path: Path, line: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, (line.rstrip("\n") + "\n").encode("utf-8"))
    finally:
        os.close(fd)


def _jsonl(rows: Iterable[dict]) -> str:
    return "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows)


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _log_doc_to_canonical(doc: str) -> str:
    """Seed log paths are `<root label>/<rel path>`: `brain/` is the brain
    root, `claude/` is the claude tree under `imports/`."""
    if doc.startswith("brain/"):
        return doc[len("brain/"):]
    if doc.startswith("claude/"):
        return "imports/" + doc
    return doc


def _cid(prefix: str, *parts: Any) -> str:
    h = hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()
    return f"{prefix}-{h[:12]}"


def build_seed_cases(seed_dir: Path, *, rerank_labels: Path | None = None,
                     agent_root: Path | None = None) -> list[dict]:
    """Cases from the seed dir (`real_eval.jsonl`, `eval_from_logs.jsonl`)
    plus, optionally, the S4 rerank-gate labels.

    Label prompts take their relevance-2 docs as gold. A label prompt with
    no relevance-2 doc gets empty gold, so it scores as an abstention case.
    """
    seed_dir = Path(seed_dir)
    cases: list[dict] = []

    history = _read_jsonl(seed_dir / "prompts_classified.jsonl")
    for row in _read_jsonl(seed_dir / "real_eval.jsonl"):
        idx = row.get("history_idx")
        query = str(row.get("prompt_excerpt", ""))
        # The excerpt is cut at 240 chars; the seed retrieval used the first
        # 500. Recover that when the history row is the same session.
        if isinstance(idx, int) and 0 <= idx < len(history):
            h = history[idx]
            if h.get("sessionId") == row.get("sessionId") and h.get("text"):
                query = str(h["text"])[:500]
        cid = _cid("re", idx, row.get("sessionId"))
        cases.append({
            "id": cid, "query": query, "query_shape": str(row.get("shape") or classify_shape(query)),
            "gold_paths": list(row.get("gold_paths") or []),
            "gold_confidence": str(row.get("gold_confidence", "medium")),
            "gold_existed": bool(row.get("gold_existed_at_prompt_time")),
            "source": "real_eval", "split": split_for(cid),
        })

    grouped: dict[tuple[str, bool], dict] = {}
    for row in _read_jsonl(seed_dir / "eval_from_logs.jsonl"):
        prompt = str(row.get("prompt", ""))
        kinds = list(row.get("kinds") or [])
        existed = "written_after" not in kinds
        key = (prompt, existed)
        g = grouped.setdefault(key, {"gold": [], "kinds": set()})
        doc = _log_doc_to_canonical(str(row.get("doc", "")))
        if doc and doc not in g["gold"]:
            g["gold"].append(doc)
        g["kinds"].update(kinds)
    for (prompt, existed), g in grouped.items():
        if not prompt.strip() or not g["gold"]:
            continue
        cid = _cid("lg", prompt, existed)
        conf = "high" if "used" in g["kinds"] else "medium" if "missed" in g["kinds"] else "low"
        cases.append({
            "id": cid, "query": prompt, "query_shape": classify_shape(prompt),
            "gold_paths": g["gold"], "gold_confidence": conf, "gold_existed": existed,
            "source": "logs", "split": split_for(cid),
        })

    if rerank_labels is not None:
        root = agent_root if agent_root is not None else Path.home() / ".agent"
        by_prompt: dict[str, list[str]] = {}
        for row in _read_jsonl(Path(rerank_labels)):
            prompt = str(row.get("prompt", ""))
            gold = by_prompt.setdefault(prompt, [])
            path = canonical_path(str(row.get("path", "")), root)
            if int(row.get("relevance", 0)) >= 2 and path not in gold:
                gold.append(path)
        for prompt, gold in by_prompt.items():
            if not prompt.strip():
                continue
            cid = _cid("rl", prompt)
            cases.append({
                "id": cid, "query": prompt, "query_shape": classify_shape(prompt),
                "gold_paths": gold, "gold_confidence": "high", "gold_existed": True,
                "source": "rerank_labels", "split": split_for(cid),
            })
    return cases


def seed_cases(seed_dir: Path, store: Path, *, force: bool = False,
               rerank_labels: Path | None = None) -> list[Path]:
    """Write `cases.jsonl` (and, once, the frozen `cases_v1.jsonl`) into the
    private store. Returns the files written."""
    store = _ensure_store(Path(store))
    cases_file = store / "cases.jsonl"
    if cases_file.exists() and not force:
        raise EvalSafetyError(f"{cases_file} exists; pass --force to rebuild it")
    text = _jsonl(build_seed_cases(seed_dir, rerank_labels=rerank_labels))
    written = [_write_private(cases_file, text)]
    frozen = store / "cases_v1.jsonl"
    if not frozen.exists():
        written.append(_write_private(frozen, text))
    return written


# ---------------------------------------------------------------------------
# real retriever + setup (never run in CI)
# ---------------------------------------------------------------------------

def build_real_retriever() -> Any:
    """The KTD6 retriever: the private config's sources, with the daemon's
    reranker model and depth, reranking only when a case asks for it.
    Call inside `private_env`."""
    import recall.config as rcfg
    import recall.core as rcore
    from recall.daemon import DAEMON_RERANK_N, DAEMON_RERANKER_MODEL

    cfg = rcfg.load_config()
    defaults = rcfg.RankingConfig()
    model = (cfg.ranking.reranker_model
             if cfg.ranking.reranker_model != defaults.reranker_model else DAEMON_RERANKER_MODEL)
    depth = cfg.ranking.rerank_n if cfg.ranking.rerank_n != defaults.rerank_n else DAEMON_RERANK_N
    return rcore.HybridRetriever(
        documents=None,
        collections=auto_recall._auto_recall_collections(cfg),
        embedder=cfg.ranking.embedder,
        sparse_embedder=cfg.ranking.sparse_embedder,
        reranker="none",
        reranker_model=model,
        rerank_n=int(depth),
        needs_review_policy=cfg.ranking.needs_review_policy,
        needs_review_penalty=cfg.ranking.needs_review_penalty,
        superseded_policy=cfg.ranking.superseded_policy,
        superseded_penalty=cfg.ranking.superseded_penalty,
        mode=rcfg.effective_mode(cfg),
    )


def write_private_config(brain_root: Path, xdg_config_home: Path,
                         from_config: Path | None = None) -> Path:
    """Write `<xdg_config>/recall/config.json` with every source pointing
    inside the brain copy. `from_config` (read only) supplies source globs,
    excludes, and ranking; its paths must use `$BRAIN_ROOT`."""
    brain = str(_real(brain_root))
    if from_config is not None:
        ref = json.loads(Path(from_config).read_text(encoding="utf-8"))
        sources = []
        for s in ref.get("sources", []):
            raw = str(s.get("path", ""))
            if "$BRAIN_ROOT" not in raw and "${BRAIN_ROOT}" not in raw:
                raise EvalSafetyError(
                    f"source {s.get('name')!r} path {raw!r} does not use $BRAIN_ROOT, so it "
                    f"would not point inside the brain copy")
            s = dict(s)
            s["path"] = raw.replace("${BRAIN_ROOT}", brain).replace("$BRAIN_ROOT", brain)
            sources.append(s)
        check_sources_inside(brain, [s["path"] for s in sources])
        data: dict[str, Any] = {"sources": sources}
        for key in ("ranking", "auto_recall", "default_k"):
            if key in ref:
                data[key] = ref[key]
    else:
        data = {"sources": [
            {"name": "brain", "path": f"{brain}/memory"},
            {"name": "imports", "path": f"{brain}/imports"},
        ]}
    out_dir = Path(xdg_config_home) / "recall"
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)
    return _write_private(out_dir / "config.json", json.dumps(data, indent=2))


def build_private_index() -> int:
    """Index the brain copy into the private cache. Call inside
    `private_env`. Serial, one embedder."""
    import recall.config as rcfg
    from recall.index import build_index

    cfg = rcfg.load_config()
    cache = build_index(cfg.sources, mode=rcfg.effective_mode(cfg))
    return len(cache.documents)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _print_metrics(metrics: dict[str, dict[str, Any]]) -> None:
    def f(v: Any) -> str:
        return "  -  " if v is None else f"{v:.3f}" if isinstance(v, float) else str(v)

    print(f"{'group':44s} {'n':>4s} {'inj':>6s} {'gate':>6s} {'R@1':>6s} {'R@5':>6s} "
          f"{'MRR':>6s} {'abst':>6s}")
    for key, m in metrics.items():
        print(f"{key[:44]:44s} {m['n']:>4d} {f(m['injected_gold']):>6s} {f(m['gate_pass']):>6s} "
              f"{f(m['r1']):>6s} {f(m['r5']):>6s} {f(m['mrr']):>6s} "
              f"{f(m['abstention_rate']):>6s}")


def _cmd_seed(args) -> int:
    store = Path(args.store) if args.store else default_store_dir()
    seed_dir = Path(args.seed_dir) if args.seed_dir else None
    if seed_dir is None:
        seeds = sorted(store.glob("seed-*")) if store.is_dir() else []
        if not seeds:
            raise EvalSafetyError(f"no seed-* dir under {store}; pass --seed-dir")
        seed_dir = seeds[-1]
    labels = Path(args.rerank_labels).expanduser() if args.rerank_labels else None
    written = seed_cases(seed_dir, store, force=args.force, rerank_labels=labels)
    n = len(load_cases(store / "cases.jsonl"))
    print(f"seeded {n} cases from {seed_dir} into {store}")
    for p in written:
        print(f"  wrote {p} (mode 600)")
    return 0


def _cmd_setup(args) -> int:
    brain, xc, xk = Path(args.brain_copy), Path(args.xdg_config), Path(args.xdg_cache)
    check_isolation(brain, xc, xk, require_existing=False)
    if not brain.is_dir():
        raise EvalSafetyError(f"brain copy missing: {brain}")
    xk.mkdir(parents=True, exist_ok=True)
    cfg_file = write_private_config(brain, xc, Path(args.from_config) if args.from_config else None)
    print(f"wrote private config {cfg_file}")
    check_isolation(brain, xc, xk)
    if args.build_index:
        with private_env(brain, xc, xk):
            n = build_private_index()
        print(f"indexed {n} documents into {xk / 'recall'}")
    return 0


def _cmd_run(args, *, retriever: Any = None, corpus: Iterable[str] | None = None) -> int:
    overrides: dict[str, Any] = {}
    if args.overrides_json:
        loaded = json.loads(Path(args.overrides_json).read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise EvalConfigError("--overrides-json must hold a JSON object")
        overrides.update(loaded)
    overrides.update(parse_set_args(args.set or []))
    base = RuntimeConfig.load(config_path=Path(args.runtime_config)) if args.runtime_config else None
    cfg = build_runtime_config(overrides, base=base)
    policy = args.rerank_policy or getattr(cfg, "auto_recall_rerank_policy", None) or "off"
    _check_policy(policy)

    brain, xc, xk = Path(args.brain_copy), Path(args.xdg_config), Path(args.xdg_cache)
    check_isolation(brain, xc, xk)
    store = _check_store(Path(args.store) if args.store else default_store_dir())
    cases_path = Path(args.cases) if args.cases else store / "cases.jsonl"
    cases = load_cases(cases_path)
    if args.split != "all":
        cases = [c for c in cases if c.split == args.split]
    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8")) if args.baseline else None

    with private_env(brain, xc, xk):
        if retriever is None:
            if not (xk / "recall" / "qdrant").is_dir():
                raise EvalSafetyError(
                    f"private index missing under {xk / 'recall'}; run `setup --build-index`")
            retriever = build_real_retriever()
        if corpus is None:
            corpus = corpus_from_brain(brain)
        report = run_eval(cases, retriever, cfg, rerank_policy=policy, corpus=corpus,
                          brain_root=brain, rank_depth=args.rank_depth)

    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    report.update({"run_id": run_id, "label": args.label, "split": args.split,
                   "overrides": overrides, "cases_file": str(cases_path)})
    verdict = compare_to_baseline(report, baseline) if baseline is not None else None
    report["baseline"] = verdict
    if args.baseline:
        report["baseline_file"] = str(args.baseline)

    _ensure_store(store)
    runs = store / "runs"
    runs.mkdir(exist_ok=True)
    os.chmod(runs, 0o700)
    run_file = _write_private(runs / f"{run_id}.json", json.dumps(report, indent=2, sort_keys=True))
    row = {k: v for k, v in report.items() if k != "cases"}
    row["run_file"] = str(run_file)
    _append_private(store / "eval_history.jsonl", json.dumps(row, sort_keys=True))

    if args.json:
        print(json.dumps(row, indent=2, sort_keys=True))
    else:
        print(f"run {run_id}  split={args.split}  cases={report['n_cases']}  "
              f"rerank={policy}  overrides={overrides or '{}'}")
        _print_metrics(report["metrics"])
        print(f"run file: {run_file}")
    if verdict is not None:
        status = "PASS" if verdict["ok"] else "FAIL"
        print(f"baseline gate: {status}  gold-existed net loss="
              f"{verdict['gold_existed_net_loss']}  compared={verdict['n_compared']}")
        for reason in verdict["reasons"]:
            print(f"  - {reason}")
        return 0 if verdict["ok"] else 1
    return 0


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("seed", help="build the private case store from a seed dir")
    s.add_argument("--seed-dir", help="default: newest seed-* dir under the store")
    s.add_argument("--store", help="default: $XDG_DATA_HOME/recall/eval")
    s.add_argument("--force", action="store_true", help="rebuild cases.jsonl (cases_v1 stays)")
    s.add_argument("--rerank-labels", help="optional S4 rerank_gate_labels.jsonl (read only)")

    def private_args(sp):
        sp.add_argument("--brain-copy", required=True, help="a COPY of the brain root")
        sp.add_argument("--xdg-config", required=True, help="private XDG_CONFIG_HOME")
        sp.add_argument("--xdg-cache", required=True, help="private XDG_CACHE_HOME")

    st = sub.add_parser("setup", help="write the private config; optionally build the index")
    private_args(st)
    st.add_argument("--from-config", help="read-only reference recall config.json")
    st.add_argument("--build-index", action="store_true", help="index the brain copy (slow)")

    r = sub.add_parser("run", help="score cases and append a history row")
    private_args(r)
    r.add_argument("--store", help="default: $XDG_DATA_HOME/recall/eval")
    r.add_argument("--cases", help="default: <store>/cases.jsonl")
    r.add_argument("--split", choices=("train", "holdout", "all"), default="train")
    r.add_argument("--set", action="append", metavar="KEY=VALUE",
                   help="runtime-config override, repeatable (auto_recall_* keys)")
    r.add_argument("--overrides-json", help="JSON object of runtime-config overrides")
    r.add_argument("--runtime-config", help="base pyproject.toml instead of the code defaults")
    r.add_argument("--rerank-policy", choices=RERANK_POLICIES, default=None,
                   help="default: auto_recall_rerank_policy when the config has it, else off")
    r.add_argument("--rank-depth", type=int, default=DEFAULT_RANK_DEPTH)
    r.add_argument("--baseline", help="a previous run file (<store>/runs/<id>.json)")
    r.add_argument("--label", default="", help="free-text label for the history row")
    r.add_argument("--json", action="store_true", help="print the history row as JSON")
    return p


def main(argv: list[str] | None = None, *, retriever: Any = None,
         corpus: Iterable[str] | None = None) -> int:
    """`retriever` and `corpus` are test seams; the CLI leaves them None."""
    args = _parser().parse_args(argv)
    try:
        if args.cmd == "seed":
            return _cmd_seed(args)
        if args.cmd == "setup":
            return _cmd_setup(args)
        return _cmd_run(args, retriever=retriever, corpus=corpus)
    except (EvalSafetyError, EvalConfigError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
