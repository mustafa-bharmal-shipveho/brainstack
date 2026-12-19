"""Session-digest adapter.

Walks Claude/Codex transcripts and produces ONE structured digest per
session, written to two surfaces (episodic JSONL line for vector recall
and a markdown file with YAML front-matter for browse + git sync).

Architecture (matches the approved plan):

    1. List candidate session files from every source (Claude
       `~/.claude/projects/<slug>/<uuid>.jsonl`, Codex
       `~/.codex/sessions/.../rollout-*.jsonl`, and OMP
       `~/.omp/agent/sessions/<slug>/<timestamp>_<uuid>.jsonl`) without
       parsing, drop files outside the `since_days` window or still
       inside the settle window, and sort newest first by mtime.
    2. Dedup via content-SHA sidecar at
       memory/episodic/digests/_imported.jsonl. Re-runs are no-ops
       when nothing changed. Sessions whose digest failed are recorded
       in the failure ledger `_failed.jsonl` next to it and given up
       after FAILURE_MAX_ATTEMPTS tries on the same content. The digest
       job's own `claude -p` transcripts are skipped after parsing.
    3. Normalize (via _session_normalize) so the LLM doesn't see
       upstream-format quirks.
    4. Redact each turn's text via _redact_common.redact_for_write
       before it leaves the local process.
    5. Summarize via the resolved LLM provider, JSON-schema enforced.
       Small sessions: single call. Big sessions (>SINGLE_PASS_TOKEN_LIMIT):
       map-reduce — one chunk-summary per chunk, then a final merge.
    6. Write episodic line + markdown via _digest_render.write_dual.
    7. Record the session's content_sha256 in the sidecar.

One bad session must not break the run. Provider errors are caught
per-session, logged with the session id, counted in the `failed`
stat, and written to the failure ledger (keyed by session id and
content hash). Only content failures (the model's reply had no usable
digest) count an attempt, so the same content stops consuming the
per-run budget after FAILURE_MAX_ATTEMPTS tries. A systemic failure
(CLI exit, timeout, unparseable CLI envelope, any other exception) is
logged without an attempt and stops the run, so an outage can never
give up a healthy session. A truly broken provider (no auth)
raises ProviderNotAvailable before the loop starts so the user sees the
fix-it text once, not 388 times.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

try:
    import fcntl  # POSIX — present on macOS + Linux
except ImportError:  # pragma: no cover (Windows)
    fcntl = None  # type: ignore[assignment]

# Path setup so we can import sibling modules without packaging.
_THIS = Path(__file__).resolve()
sys.path.insert(0, str(_THIS.parent))
sys.path.insert(0, str(_THIS.parent.parent / "memory"))

from _session_normalize import (  # type: ignore
    NormalizedSession,
    normalize_claude_session,
    normalize_codex_session,
    normalize_omp_session,
)
import _digest_render as digest_render  # type: ignore
from llm_providers import LLMProvider, resolve_provider  # type: ignore
from llm_providers.base import LLMError, ProviderNotAvailable  # type: ignore

# Redaction: shared write-path helper (builtin + multiline + private
# patterns + entropy sweep, fail-open on private-pattern load errors).
from _redact_common import redact_for_write  # type: ignore


# Sessions up to this many tokens go single-pass; bigger sessions trigger
# map-reduce. Module-level so tests can monkeypatch a lower threshold.
SINGLE_PASS_TOKEN_LIMIT = 60_000

# Per-chunk target when splitting. Set to 120K so even multi-MB outlier
# sessions land in a small number of chunks. Originally 30K, which made
# the 14MB outlier need ~120 chunks → cumulative wall time hours.
# Haiku's context is 200K so 120K leaves headroom for system prompt +
# schema instructions.
CHUNK_TOKEN_TARGET = 120_000

# A session whose digest failed this many times for the SAME content
# hash is given up: counted, never retried, never counted as pending.
# A content change (the transcript grew) resets the count.
FAILURE_MAX_ATTEMPTS = 3

# `last_error` in the failure ledger is truncated to this many chars.
# Provider errors can echo stdout; the ledger must never carry prompt
# or transcript content in bulk.
FAILURE_ERROR_MAX_CHARS = 300


# ---------------------------------------------------------------------------
# Schema the LLM must satisfy
# ---------------------------------------------------------------------------

DIGEST_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "domain_tags": {"type": "array", "items": {"type": "string"}},
        "what_user_did": {"type": "string"},
        "what_was_learned": {"type": "string"},
        "decisions": {"type": "array", "items": {"type": "string"}},
        "files_touched": {"type": "array", "items": {"type": "string"}},
        "outcome": {"type": "string",
                    "enum": ["completed", "abandoned", "blocked",
                             "in-progress"]},
        "salience": {"type": "integer", "minimum": 1, "maximum": 10},
    },
    "required": [
        "title", "domain_tags", "what_user_did", "what_was_learned",
        "decisions", "files_touched", "outcome", "salience",
    ],
}

VALID_OUTCOMES = ("completed", "abandoned", "blocked", "in-progress")


def _normalize_digest(payload: dict) -> dict:
    """Post-LLM normalization. claude -p's --json-schema enforces
    `required` + types but enum validation is lightweight — some
    responses still return outcome as a full sentence. Coerce so
    themes / profile / recall don't render gibberish like
    `outcome=1 Successfully shipped 10 improvements to ...`.

    Pure function — no I/O. Always returns a dict, never raises."""
    out = dict(payload) if isinstance(payload, dict) else {}
    raw = str(out.get("outcome", "") or "").strip().lower()
    norm = None
    for valid in VALID_OUTCOMES:
        if valid in raw:
            norm = valid
            break
    out["outcome"] = norm or "completed"

    sal = out.get("salience", 5)
    if isinstance(sal, bool) or not isinstance(sal, (int, float)):
        sal = 5
    out["salience"] = max(1, min(10, int(sal)))

    for k in ("title", "what_user_did", "what_was_learned"):
        v = out.get(k, "")
        if not isinstance(v, str):
            v = str(v) if v is not None else ""
        out[k] = v.strip()

    for k in ("domain_tags", "decisions", "files_touched"):
        v = out.get(k, [])
        if not isinstance(v, list):
            v = [v] if v else []
        out[k] = [str(item) for item in v if item]
    return out


# ---------------------------------------------------------------------------
# System prompt — framework-pure (zero org references)
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """You summarize a single coding-assistant session into a structured digest used for long-term recall.

Goals:
  - Capture WHAT the user did and WHAT was learned in a way that's still useful in 3 months when they ask "have I dealt with this before?"
  - Extract domain tags from the session content itself — do not invent tags from a fixed taxonomy.
  - Be concise; the digest is a recall hint, not a transcript.

Rules:
  - Return ONLY a JSON object matching the required schema. No prose, no markdown fences.
  - `title`: ≤ 60 chars, descriptive.
  - `domain_tags`: 1-5 tags, lowercase, hyphenated, derived from the session.
  - `what_user_did`: 1-3 sentences in plain prose.
  - `what_was_learned`: 1-3 sentences. Durable insights only — not session-specific events.
  - `decisions`: 0-5 items. Concrete decisions the user committed to.
  - `files_touched`: paths edited or written (deduped).
  - `outcome`: one of "completed", "abandoned", "blocked", "in-progress".
  - `salience`: integer 1-10, where 10 = "I will definitely want to recall this".
"""

CHUNK_SYSTEM_PROMPT = """You summarize ONE CHUNK of a longer coding-assistant session. Other chunks are being summarized in parallel and a final pass will merge them.

Return ONLY a JSON object matching the required schema. Same shape and rules as a full-session digest, but scoped to THIS chunk only. Pick `salience` for THIS chunk's content."""

MERGE_SYSTEM_PROMPT = """You merge several per-chunk digests of the SAME session into ONE final digest. Inputs are JSON; output is JSON, same schema.

Rules:
  - Title: capture the session as a whole, not a single chunk.
  - domain_tags: union, dedup, keep at most 5.
  - what_user_did / what_was_learned: synthesize across chunks, not concatenate.
  - decisions, files_touched: union, dedup.
  - outcome: pick the chunk that best describes the session's end state.
  - salience: max of input saliences (the session is as important as its most-important moment).
Return JSON only — same required keys."""

# Stripped digest prompts, for is_self_transcript's prefix match.
_SELF_PROMPTS = tuple(p.strip() for p in (SYSTEM_PROMPT, CHUNK_SYSTEM_PROMPT,
                                          MERGE_SYSTEM_PROMPT))


# ---------------------------------------------------------------------------
# Walking sessions
# ---------------------------------------------------------------------------

def iter_claude_sessions(
    projects_root: Path,
) -> Iterator[NormalizedSession]:
    """Yield NormalizedSession for every <slug>/<uuid>.jsonl under
    `projects_root`. Skips files that yield None (no conversational
    turns) and any that can't be parsed at all. Output order is
    deterministic (sorted by slug + filename)."""
    if not projects_root.is_dir():
        return
    for slug_dir in sorted(projects_root.iterdir()):
        if not slug_dir.is_dir():
            continue
        for jsonl in sorted(slug_dir.glob("*.jsonl")):
            try:
                ns = normalize_claude_session(jsonl,
                                              project_slug=slug_dir.name)
            except Exception:
                continue
            if ns is None:
                continue
            yield ns


def iter_codex_sessions(
    codex_root: Path,
) -> Iterator[NormalizedSession]:
    """Yield NormalizedSession for every rollout-*.jsonl under
    `codex_root/sessions/`. Returns nothing if `codex_root` is missing."""
    sessions_dir = _codex_sessions_dir(codex_root)
    if sessions_dir is None:
        return
    for path in sorted(sessions_dir.rglob("rollout-*.jsonl")):
        try:
            ns = normalize_codex_session(path)
        except Exception:
            continue
        if ns is None:
            continue
        yield ns


def iter_omp_sessions(
    omp_root: Path,
    log: Callable[[str], None] = lambda s: None,
) -> Iterator[NormalizedSession]:
    """Yield NormalizedSession for every <slug>/<timestamp>_<uuid>.jsonl
 under `omp_root`. Same skip rules as the Claude walker: sessions with no
 conversational turns and unparseable files are skipped, but skips are
 counted and logged so silent schema drift is visible. Output order is
 deterministic."""
    if not omp_root.is_dir():
        return
    unparseable = 0
    for slug_dir in sorted(omp_root.iterdir()):
        if not slug_dir.is_dir():
            continue
        for jsonl in sorted(slug_dir.glob("*.jsonl")):
            try:
                ns = normalize_omp_session(jsonl,
                                           project_slug=slug_dir.name)
            except Exception as exc:
                unparseable += 1
                log(f"iter_omp_sessions: skipping unparseable {jsonl.name}: {exc}")
                continue
            if ns is None:
                continue
            yield ns
    if unparseable:
        log(f"iter_omp_sessions: {unparseable} OMP session file(s) failed to parse under {omp_root}")


# ---------------------------------------------------------------------------
# Candidate list (newest first, filtered before parsing)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SessionCandidate:
    """One session file on disk, not yet parsed."""
    source: str          # "claude" | "codex" | "omp"
    path: Path
    mtime: float
    project_slug: str | None = None


def _codex_sessions_dir(codex_root: Path) -> Path | None:
    sessions_dir = codex_root / "sessions"
    if sessions_dir.is_dir():
        return sessions_dir
    # Allow caller to pass either the parent or `sessions` directly.
    if codex_root.name == "sessions" and codex_root.is_dir():
        return codex_root
    return None


def _raw_candidates(projects_root: Path | None, codex_root: Path | None,
                    omp_root: Path | None) -> Iterator[tuple[str, Path,
                                                             str | None]]:
    def slug_dirs(source: str, root: Path | None):
        if root is not None and Path(root).is_dir():
            for slug_dir in Path(root).iterdir():
                if slug_dir.is_dir():
                    for jsonl in slug_dir.glob("*.jsonl"):
                        yield source, jsonl, slug_dir.name

    yield from slug_dirs("claude", projects_root)
    if codex_root is not None:
        sessions_dir = _codex_sessions_dir(Path(codex_root))
        if sessions_dir is not None:
            for path in sessions_dir.rglob("rollout-*.jsonl"):
                yield "codex", path, None
    yield from slug_dirs("omp", omp_root)


def list_session_candidates(
    *,
    projects_root: Path | None,
    codex_root: Path | None,
    omp_root: Path | None = None,
    since_days: float | None = None,
    settle_seconds: float | None = None,
    now: float | None = None,
) -> list[SessionCandidate]:
    """Every session file from every configured source, newest first by
    mtime, WITHOUT parsing. Files older than `since_days` and files
    modified in the last `settle_seconds` (still in progress) are
    dropped. `None` disables that filter. Ties sort by path so the order
    is deterministic."""
    now = time.time() if now is None else now
    out: list[SessionCandidate] = []
    for source, path, slug in _raw_candidates(projects_root, codex_root,
                                              omp_root):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        age = now - mtime
        if since_days is not None and age > since_days * 86400:
            continue
        if settle_seconds is not None and age < settle_seconds:
            continue
        out.append(SessionCandidate(source, path, mtime, slug))
    out.sort(key=lambda c: (-c.mtime, str(c.path)))
    return out


def _parse_candidate(c: SessionCandidate) -> NormalizedSession | None:
    """Normalize one candidate. Raises on unparseable input; returns
    None for a file with no conversational turns."""
    if c.source == "claude":
        return normalize_claude_session(c.path, project_slug=c.project_slug)
    if c.source == "codex":
        return normalize_codex_session(c.path)
    return normalize_omp_session(c.path, project_slug=c.project_slug)


def is_self_transcript(ns: NormalizedSession) -> bool:
    """True when `ns` is a transcript the digest job wrote itself: every
    summarizer `claude -p` call is recorded as a session whose first
    user turn is the digest system prompt. The claude-code provider sends
    `SYSTEM:\\n<system>\\n\\nUSER:\\n<prompt>` on stdin, so an optional
    leading `SYSTEM:` marker is stripped before comparing."""
    for m in ns.messages:
        if m.role != "user":
            continue
        text = (m.text or "").lstrip()
        if text.startswith("SYSTEM:"):
            text = text[len("SYSTEM:"):].lstrip()
        return text.startswith(_SELF_PROMPTS)
    return False


# ---------------------------------------------------------------------------
# Sidecar (content-SHA dedup)
# ---------------------------------------------------------------------------

def _sidecar_path(brain_root: Path) -> Path:
    return brain_root / "memory" / "episodic" / "digests" / "_imported.jsonl"


def _iter_jsonl_rows(path: Path) -> Iterator[dict]:
    """Yield each decoded JSON row of `path`. Tolerates a missing file,
    blank lines, bad JSON, and read errors (iteration just ends)."""
    if not path.is_file():
        return
    try:
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            yield e
    except OSError:
        pass


def _append_jsonl(path: Path, entry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(entry) + "\n")


def _load_sidecar(brain_root: Path) -> dict[str, str]:
    """Return {session_id: content_sha256}. Tolerates partial/missing
    files."""
    out: dict[str, str] = {}
    for e in _iter_jsonl_rows(_sidecar_path(brain_root)):
        sid = e.get("session_id")
        sha = e.get("content_sha256")
        if isinstance(sid, str) and isinstance(sha, str):
            # Last write wins (per-session sidecar update).
            out[sid] = sha
    return out


def _append_sidecar(brain_root: Path, entry: dict) -> None:
    _append_jsonl(_sidecar_path(brain_root), entry)


# ---------------------------------------------------------------------------
# Failure ledger (separate from the success sidecar)
# ---------------------------------------------------------------------------

def _failed_path(brain_root: Path) -> Path:
    return brain_root / "memory" / "episodic" / "digests" / "_failed.jsonl"


def _load_failures(brain_root: Path) -> dict[tuple[str, str], int]:
    """Return {(session_id, content_sha256): attempts} from the failure
    ledger, last row per key wins. Tolerates partial/missing files.

    Keyed by content as well as session id: two transcripts that share a
    session id (a resumed session copied into another project dir) used
    to reset each other's attempt counter and were never given up. Old
    rows carry the same fields, so they read unchanged.

    The success sidecar loader never reads this file, so a failure row
    can never mark a session as digested."""
    out: dict[tuple[str, str], int] = {}
    for e in _iter_jsonl_rows(_failed_path(brain_root)):
        sid = e.get("session_id")
        sha = e.get("content_sha256")
        attempts = e.get("attempts")
        if (isinstance(sid, str) and isinstance(sha, str)
                and isinstance(attempts, int)
                and not isinstance(attempts, bool)):
            out[(sid, sha)] = attempts
    return out


def _append_failure(brain_root: Path, entry: dict) -> None:
    _append_jsonl(_failed_path(brain_root), entry)


# LLMError texts that blame the model's reply for THIS transcript (no
# usable digest came back), from `_summarize_single` / `_summarize_chunks`
# and the providers' schema retry. Everything else (CLI exit, timeout, an
# unparseable CLI envelope, an unexpected exception) says nothing about
# the transcript, so it must not count toward giving the session up.
_CONTENT_FAILURE_MARKERS = (
    "schema validation failed",
    "returned no parsed digest",
)


def _is_content_failure(e: BaseException) -> bool:
    """True when the failure is attributable to this session's content."""
    if not isinstance(e, LLMError):
        return False
    text = str(e)
    return any(m in text for m in _CONTENT_FAILURE_MARKERS)


def _short_error(e: BaseException, *, with_type: bool) -> str:
    text = " ".join(str(e).split())
    if with_type:
        text = f"{type(e).__name__}: {text}"
    if len(text) > FAILURE_ERROR_MAX_CHARS:
        text = text[:FAILURE_ERROR_MAX_CHARS - 3] + "..."
    return text


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


def _redact_text(text: str, brain_root: Path) -> str:
    """Single-call redaction wrapper. Delegates to the shared write-path
    helper (`_redact_common.redact_for_write`): builtin + multiline +
    private patterns from `<brain_root>/redact-private.txt` plus the
    entropy sweep so opaque 32+ char tokens that don't match a named
    vendor pattern are still scrubbed.

    Behavior is identical to the previous in-module implementation
    (patterns cached per brain_root; private-pattern load failures WARN
    to stderr and fail open to builtin coverage); the logic just lives
    in one place now so every adapter applies the same coverage."""
    return redact_for_write(text, brain_root)


# ---------------------------------------------------------------------------
# Prompt assembly
# ---------------------------------------------------------------------------

# Tool-call input keys whose VALUES are safe to include in the digest
# prompt. Limited to path-like fields so the LLM can populate
# `files_touched` accurately. Command bodies and arbitrary inputs stay
# out to avoid prompt-injection surface.
_SAFE_TOOL_INPUT_KEYS = {
    "file_path", "path", "notebook_path", "dir", "directory",
}


def _format_messages_for_prompt(messages: list, brain_root: Path) -> str:
    parts: list[str] = []
    for m in messages:
        role = getattr(m, "role", None) or "user"
        text = _redact_text(getattr(m, "text", "") or "", brain_root)
        parts.append(f"[{role}]\n{text}")
        tool_calls = getattr(m, "tool_calls", None) or []
        if tool_calls:
            tcs = []
            for tc in tool_calls:
                name = tc.get("name", "?")
                inp = tc.get("input")
                if isinstance(inp, dict):
                    # Include path-like values so files_touched can be
                    # accurate. Redact each value to scrub embedded
                    # secrets / tokens.
                    safe_parts = []
                    other_keys = []
                    for k, v in inp.items():
                        if k in _SAFE_TOOL_INPUT_KEYS and isinstance(v, str):
                            safe_parts.append(
                                f"{k}={_redact_text(v, brain_root)}"
                            )
                        else:
                            other_keys.append(k)
                    safe_str = ", ".join(safe_parts) if safe_parts else ""
                    other_str = ", ".join(sorted(other_keys)) if other_keys \
                                else ""
                    if safe_str and other_str:
                        tcs.append(f"  - {name}({safe_str}; +{other_str})")
                    elif safe_str:
                        tcs.append(f"  - {name}({safe_str})")
                    else:
                        tcs.append(f"  - {name}({other_str})")
                else:
                    tcs.append(f"  - {name}")
            parts.append("[tool_calls]\n" + "\n".join(tcs))
    return "\n\n".join(parts)


def _chunk_messages(messages: list, target_tokens: int) -> list[list]:
    """Split messages into chunks whose ~token estimates stay below
    `target_tokens`. Preserves order; never splits inside a message."""
    chunks: list[list] = [[]]
    used = 0
    for m in messages:
        t = (len(getattr(m, "text", "") or "") // 4) + 1
        if used + t > target_tokens and chunks[-1]:
            chunks.append([])
            used = 0
        chunks[-1].append(m)
        used += t
    return [c for c in chunks if c]


# ---------------------------------------------------------------------------
# Summarization
# ---------------------------------------------------------------------------

def _summarize_single(
    ns: NormalizedSession, provider: LLMProvider, brain_root: Path,
) -> dict:
    transcript = _format_messages_for_prompt(ns.messages, brain_root)
    prompt = (
        f"Session id: {ns.session_id}\n"
        f"Source: {ns.source}\n"
        f"Started: {ns.started_at}\n"
        f"Model: {ns.model or ''}\n\n"
        f"TRANSCRIPT:\n{transcript}\n"
    )
    result = provider.invoke(
        SYSTEM_PROMPT, prompt,
        json_schema=DIGEST_SCHEMA,
        timeout_s=180,
    )
    if result.parsed_json is None:
        raise LLMError("provider returned no parsed digest")
    return _normalize_digest(result.parsed_json)


def _summarize_chunks(
    ns: NormalizedSession, provider: LLMProvider, brain_root: Path,
) -> dict:
    # Chunk target scales with the single-pass limit so a session that
    # crossed the threshold actually splits into ≥2 chunks. Cap at
    # CHUNK_TOKEN_TARGET so production runs use the production target;
    # use the smaller of (production target, half the single-pass limit).
    chunk_target = min(CHUNK_TOKEN_TARGET,
                       max(1, SINGLE_PASS_TOKEN_LIMIT // 2))
    chunks = _chunk_messages(ns.messages, chunk_target)
    if len(chunks) < 2:
        # Threshold edge case — fall back to single-pass
        return _summarize_single(ns, provider, brain_root)

    chunk_digests: list[dict] = []
    for i, chunk in enumerate(chunks):
        transcript = _format_messages_for_prompt(chunk, brain_root)
        prompt = (
            f"Session id: {ns.session_id} (CHUNK {i+1}/{len(chunks)})\n"
            f"Source: {ns.source}\n\n"
            f"TRANSCRIPT (chunk {i+1}):\n{transcript}\n"
        )
        result = provider.invoke(
            CHUNK_SYSTEM_PROMPT, prompt,
            json_schema=DIGEST_SCHEMA, timeout_s=180,
        )
        if result.parsed_json is None:
            raise LLMError(f"chunk {i+1} returned no parsed digest")
        chunk_digests.append(_normalize_digest(result.parsed_json))

    # Final merge
    merge_prompt = (
        f"Session id: {ns.session_id}\n"
        f"Per-chunk digests to merge ({len(chunk_digests)} chunks):\n"
        + json.dumps(chunk_digests, indent=2)
    )
    merged = provider.invoke(
        MERGE_SYSTEM_PROMPT, merge_prompt,
        json_schema=DIGEST_SCHEMA, timeout_s=180,
    )
    if merged.parsed_json is None:
        raise LLMError("merge call returned no parsed digest")
    return _normalize_digest(merged.parsed_json)


# ---------------------------------------------------------------------------
# Backfill orchestrator
# ---------------------------------------------------------------------------

def _session_meta(ns: NormalizedSession) -> dict:
    return {
        "session_id": ns.session_id,
        "source": ns.source,
        "started_at": ns.started_at,
        "ended_at": ns.ended_at,
        "cwd": ns.cwd,
        "git_branch": ns.git_branch,
        "project_slug": ns.project_slug,
        "model": ns.model,
    }


@contextlib.contextmanager
def _backfill_lock(brain_root: Path, log: Callable[[str], None]):
    """Hold an exclusive flock on a sentinel so two backfills don't race
    on the sidecar / episodic / markdown writes. Non-blocking acquire —
    a concurrent run just skips (returns control to caller's empty-body
    use). On non-POSIX platforms (no fcntl) we degrade to a best-effort
    no-op + warn the operator."""
    lock_path = brain_root / ".digest-backfill.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if fcntl is None:
        log("WARN: fcntl not available; running without backfill lock")
        yield True
        return
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("digest backfill already in progress; skipping this run")
            yield False
            return
        yield True
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def backfill(
    *,
    brain_root: Path,
    projects_root: Path | None,
    codex_root: Path | None,
    omp_root: Path | None = None,
    provider: LLMProvider | None = None,
    log: Callable[[str], None] = lambda s: None,
    limit: int | None = None,
    max_seconds: float | None = None,
    since_days: float | None = None,
    settle_seconds: float | None = None,
) -> dict:
    """Digest sessions from all configured sources, newest first. Returns
    stats.

    Concurrency: holds an exclusive lock on `<brain>/.digest-backfill.lock`
    so two concurrent runs don't race on the sidecar / failure ledger /
    episodic / markdown writes. A second run while one is in progress is
    a clean no-op (NOT an error; matches sync_claude_extras' lock
    semantics) and reports `lock_skipped=True`.

    Candidates: `list_session_candidates` lists every session file
    without parsing, drops files older than `since_days` or modified in
    the last `settle_seconds` (`None` disables either filter), and sorts
    newest first, so the most recent work is digested first and an old
    backlog never blocks it. The digest job's own `claude -p` transcripts
    (`is_self_transcript`) and headless `codex exec` rollouts
    (`ns.headless`) are skipped after parsing and are neither processed
    nor counted as pending.

    `limit` / `max_seconds` bound how much LLM work ONE call does: the
    hourly LaunchAgent tick has a finite window, and each session digest
    costs several minutes of LLM time. Attempts count against `limit`,
    successes and failures alike. Sessions already digested (SHA matches
    the sidecar) and sessions given up after FAILURE_MAX_ATTEMPTS failures
    on the same content are free to skip and never count against either
    budget. Once the budget is exhausted, remaining not-yet-digested
    sessions are counted into `stats["pending"]` (a local parse, no LLM
    call) rather than silently dropped. `stats["budget_hit"]` is true
    when the count or time budget left any session pending.

    Failures: a content failure (`_is_content_failure`) counts one
    attempt for that (session id, content hash). Any other failure is
    systemic: it is written to the ledger without an attempt, sets
    `stats["systemic_failure"]`, and stops new LLM work for the rest of
    the call (remaining sessions are counted as pending)."""
    brain_root = Path(brain_root)
    brain_root.mkdir(parents=True, exist_ok=True)
    if provider is None:
        provider = resolve_provider()
    # Surface unavailability EARLY so a misconfigured user sees the
    # fix-it text once, not 388 times.
    ok, reason = provider.is_available()
    if not ok:
        raise ProviderNotAvailable({provider.name: reason or "unavailable"})

    start_ts = time.monotonic()
    stats = {"discovered": 0, "digests_written": 0,
             "skipped_idempotent": 0, "failed": 0,
             "given_up": 0, "headless_skipped": 0,
             "races_skipped": 0,
             "tokens_in_total": 0, "tokens_out_total": 0,
             "processed": 0, "pending": 0,
             "elapsed_s": 0.0, "budget_hit": False,
             "systemic_failure": False,
             "lock_skipped": False}

    ep_path = brain_root / "memory" / "episodic" / "digests" \
              / "AGENT_LEARNINGS.jsonl"
    md_dir = brain_root / "memory" / "semantic" / "digests"

    with _backfill_lock(brain_root, log) as acquired:
        if not acquired:
            stats["lock_skipped"] = True
            stats["elapsed_s"] = time.monotonic() - start_ts
            return stats

        # Re-read sidecar + ledger AFTER acquiring the lock so a
        # freshly-finished backfill in the other process is reflected.
        digested_shas = set(_load_sidecar(brain_root).values())
        failures = _load_failures(brain_root)
        unparseable = 0

        def _record_failure(ns: NormalizedSession, source_path: Path,
                            sha: str, error: str, *,
                            systemic: bool) -> None:
            key = (ns.session_id, sha)
            attempts = failures.get(key, 0)
            if not systemic:
                attempts += 1
            failures[key] = attempts
            try:
                _append_failure(brain_root, {
                    "session_id": ns.session_id,
                    "source": ns.source,
                    "content_sha256": sha,
                    "source_path": str(source_path),
                    "attempts": attempts,
                    "systemic": systemic,
                    "last_error": error,
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                        time.gmtime()),
                })
            except Exception as e:
                # Worst case: this session is retried next tick without
                # its attempt counted. Never fail the run over it.
                log(f"[{ns.source}] {ns.session_id} FAILURE LEDGER "
                    f"APPEND FAIL {type(e).__name__}: {e}")
            if attempts >= FAILURE_MAX_ATTEMPTS:
                log(f"[{ns.source}] {ns.session_id} giving up after "
                    f"{attempts} failed attempts on this content")

        def _process(c: SessionCandidate) -> None:
            nonlocal unparseable
            source_path = c.path
            sha_before = _file_sha256(source_path)
            # Cheap pre-parse skip: this exact content was digested.
            if sha_before and sha_before in digested_shas:
                stats["discovered"] += 1
                stats["skipped_idempotent"] += 1
                return
            try:
                ns = _parse_candidate(c)
            except Exception:
                unparseable += 1
                return
            if ns is None:
                return
            if ns.headless or is_self_transcript(ns):
                stats["headless_skipped"] += 1
                return
            stats["discovered"] += 1
            if (failures.get((ns.session_id, sha_before), 0)
                    >= FAILURE_MAX_ATTEMPTS):
                stats["given_up"] += 1
                return

            # A systemic failure earlier in this run (auth, outage,
            # timeout) stopped new LLM work: the rest wait for next tick.
            if stats["systemic_failure"]:
                stats["pending"] += 1
                return

            # This session is pending (not yet digested). Check the
            # count/time budget BEFORE doing any LLM work: a session
            # already over budget is counted as pending, never started
            # (no kill mid-summarize, just a clean stop).
            if limit is not None and stats["processed"] >= limit:
                stats["pending"] += 1
                stats["budget_hit"] = True
                return
            if (max_seconds is not None
                    and (time.monotonic() - start_ts) >= max_seconds):
                stats["pending"] += 1
                stats["budget_hit"] = True
                return

            stats["processed"] += 1
            try:
                if ns.raw_token_estimate <= SINGLE_PASS_TOKEN_LIMIT:
                    digest = _summarize_single(ns, provider, brain_root)
                else:
                    digest = _summarize_chunks(ns, provider, brain_root)
            except Exception as e:
                # Broad catch is intentional: per-session isolation is
                # the contract. A malformed normalizer output, an
                # unexpected provider exception, an OOM in the prompt
                # builder: none of these should kill the loop.
                stats["failed"] += 1
                content = _is_content_failure(e)
                kind = ("LLM FAIL" if isinstance(e, LLMError)
                        else f"UNEXPECTED {type(e).__name__}")
                log(f"[{ns.source}] {ns.session_id} {kind}: {e}")
                _record_failure(
                    ns, source_path, sha_before,
                    _short_error(e, with_type=not isinstance(e, LLMError)),
                    systemic=not content)
                if not content:
                    # Not this transcript's fault: do not count an
                    # attempt, and stop starting new sessions this run.
                    stats["systemic_failure"] = True
                    log("systemic failure; stopping this run, the "
                        "remaining sessions wait for the next tick")
                return

            # Race detector: if the transcript file grew while we were
            # summarizing, the SHA changed. We still write the digest
            # (it represents the state we summarized), but we DO NOT
            # update the sidecar with the after-SHA; that would mark
            # the now-larger file as "digested" when in fact the new
            # tail wasn't seen. Sidecar gets sha_before so the next run
            # sees the after-SHA as different and re-digests.
            sha_after_check = _file_sha256(source_path)
            if sha_after_check and sha_after_check != sha_before:
                stats["races_skipped"] += 1
                log(f"[{ns.source}] {ns.session_id} grew during "
                    f"digest; wrote digest, sidecar holds old SHA "
                    f"so next run picks up the tail")

            meta = _session_meta(ns)
            try:
                digest_render.write_dual(
                    digest, meta,
                    episodic_path=ep_path, markdown_dir=md_dir,
                )
            except Exception as e:
                stats["failed"] += 1
                log(f"[{ns.source}] {ns.session_id} WRITE FAIL "
                    f"{type(e).__name__}: {e}")
                return

            try:
                _append_sidecar(brain_root, {
                    "session_id": ns.session_id,
                    "source": ns.source,
                    "content_sha256": sha_before,
                    "source_path": str(source_path),
                    "digest_ts": ns.ended_at or ns.started_at or "",
                })
            except Exception as e:
                # Sidecar append failed AFTER digest was written. Worst
                # case: next run summarizes the same session again
                # (idempotent waste, not data loss). Log + continue.
                log(f"[{ns.source}] {ns.session_id} SIDECAR APPEND FAIL "
                    f"{type(e).__name__}: {e}")
            digested_shas.add(sha_before)
            stats["digests_written"] += 1
            title = digest.get("title", "")[:60]
            log(f"[{ns.source}] {ns.session_id} → {title!r}")

        for candidate in list_session_candidates(
                projects_root=projects_root, codex_root=codex_root,
                omp_root=omp_root, since_days=since_days,
                settle_seconds=settle_seconds):
            _process(candidate)

        if unparseable:
            log(f"skipped {unparseable} unparseable session file(s)")

    stats["elapsed_s"] = time.monotonic() - start_ts
    return stats
