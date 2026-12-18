"""CLI for the session-digest layer.

Subcommands:

    digest_cli.py provider list
        Print each registered provider with availability marker + fix-it
        text. Exit 0 if any provider is ready, non-zero otherwise.

    digest_cli.py backfill [--source claude|codex|both]
                            [--limit N] [--dry-run]
        Walk historical sessions and produce per-session digests. Idempotent
        via content-SHA sidecar — safe to re-run.

    digest_cli.py incremental [--limit N] [--max-seconds S]
                              [--since-days D] [--settle-minutes M]
        Same as `backfill` but intended for the hourly LaunchAgent.
        Always considers every source, newest session first, within the
        last D days, skipping sessions modified in the last M minutes
        (still in progress). PROCESSES at most N pending
        (not-yet-digested) sessions and stops cleanly once S seconds
        have elapsed, so a busy hour with many new sessions can't blow
        past the LaunchAgent's own timeout. Prints a
        `digests: processed=P pending=Q elapsed_s=E budget_hit=<bool>
        failed=F given_up=G systemic_failure=<bool>` summary line for
        the log and writes the same
        numbers, plus run-over-run history, to
        `<brain>/runtime/digest_status.json`.
        Defaults: --limit 3, --max-seconds 1500, --since-days 60,
        --settle-minutes 60.

    digest_cli.py status
        Print sidecar stats + counts of episodic lines + markdown
        files on disk.

Auth: uses whatever LLM CLI the user already has authed (claude -p or
codex exec). No separate API key needed.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
from pathlib import Path

# Path setup so we can import the adapter and providers.
_THIS = Path(__file__).resolve()
sys.path.insert(0, str(_THIS.parent))
sys.path.insert(0, str(_THIS.parent.parent / "memory"))

import claude_session_digest_adapter as adapter  # type: ignore
from _atomic import atomic_write_json  # type: ignore  # noqa: E402
from llm_providers import PROVIDERS, resolve_provider  # type: ignore
from llm_providers.base import LLMError, ProviderNotAvailable  # type: ignore


def _brain_root() -> Path:
    env = os.environ.get("BRAIN_ROOT")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".agent"


def _projects_root() -> Path:
    return Path.home() / ".claude" / "projects"


def _codex_root() -> Path:
    return Path.home() / ".codex"


def _omp_root() -> Path:
    return Path.home() / ".omp" / "agent" / "sessions"


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------

def _cmd_provider_list(args) -> int:
    """Print providers with availability marker. Exit 0 if any
    available; non-zero otherwise so install.sh --setup-digests can
    branch on it."""
    any_available = False
    for name, p in PROVIDERS.items():
        ok, reason = p.is_available()
        marker = "✓" if ok else "✗"
        if ok:
            any_available = True
            print(f"  {marker} {name:<12}  default_model={p.default_model}")
        else:
            print(f"  {marker} {name:<12}  {reason}")
    if not any_available:
        print()
        print("No LLM provider available for digests. To enable:")
        print("  • Claude:  run `claude setup-token` "
              "(uses your Claude subscription)")
        print("  • Codex:   run `codex login` "
              "(uses your Codex/ChatGPT account)")
        print("Then re-run `digest_cli.py provider list`.")
        return 1
    return 0


def _cmd_backfill(args, *, source_override: str | None = None) -> int:
    brain = _brain_root()
    src = source_override or args.source

    if args.dry_run:
        # Walk only — no LLM calls, no writes. Useful sanity check.
        from claude_session_digest_adapter import (  # type: ignore
            iter_claude_sessions, iter_codex_sessions, iter_omp_sessions,
        )
        n_claude = n_codex = n_omp = 0

        def _hit_limit() -> bool:
            return bool(args.limit) and \
                (n_claude + n_codex + n_omp) >= args.limit

        projects_root = (Path(args.projects_root) if args.projects_root
                         else _projects_root())
        codex_root = (Path(args.codex_root) if args.codex_root
                      else _codex_root())
        omp_root = (Path(args.omp_root) if args.omp_root
                    else _omp_root())
        if src in ("all", "claude"):
            for _ns in iter_claude_sessions(projects_root):
                n_claude += 1
                if _hit_limit():
                    break
        if src in ("all", "codex") and not _hit_limit():
            for _ns in iter_codex_sessions(codex_root):
                n_codex += 1
                if _hit_limit():
                    break
        if src in ("all", "omp") and not _hit_limit():
            for _ns in iter_omp_sessions(omp_root):
                n_omp += 1
                if _hit_limit():
                    break
        print(f"dry-run: would process claude={n_claude} "
              f"codex={n_codex} omp={n_omp}")
        return 0

    try:
        provider = resolve_provider(args.provider)
    except (ValueError, ProviderNotAvailable) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2

    print(f"using provider: {provider.name} "
          f"(default_model={provider.default_model})")

    projects_root = Path(args.projects_root) if args.projects_root else (
        _projects_root() if src in ("all", "claude") else None)
    codex_root = Path(args.codex_root) if args.codex_root else (
        _codex_root() if src in ("all", "codex") else None)
    omp_root = Path(args.omp_root) if args.omp_root else (
        _omp_root() if src in ("all", "omp") else None)

    try:
        stats = adapter.backfill(
            brain_root=brain,
            projects_root=projects_root,
            codex_root=codex_root,
            omp_root=omp_root,
            provider=provider,
            log=print,
            # --limit N caps sessions actually digested (LLM attempts).
            # Already-digested and given-up sessions are free skips.
            limit=args.limit or None,
        )
    except ProviderNotAvailable as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2

    _print_run_counts(stats)
    return 0


def _print_run_counts(stats: dict) -> None:
    print("---")
    print(f"discovered:    {stats['discovered']}")
    print(f"written:       {stats['digests_written']}")
    print(f"skipped (sha): {stats['skipped_idempotent']}")
    print(f"failed:        {stats['failed']}")
    print(f"given up:      {stats['given_up']}")
    print(f"headless skipped: {stats['headless_skipped']}")


def _write_unavailable_status(brain_root: Path, error: str) -> None:
    """Status row for a run that could not start (no LLM provider), so
    `recall health` sees the outage instead of a stale last-good row.
    `pending` and `given_up` keep the previous run's values: nothing was
    counted this run."""
    prev: dict = {}
    try:
        loaded = json.loads(
            (brain_root / "runtime" / "digest_status.json").read_text())
        if isinstance(loaded, dict):
            prev = loaded
    except (OSError, ValueError):
        pass

    def _prev_int(key: str) -> int:
        v = prev.get(key)
        return v if isinstance(v, int) and not isinstance(v, bool) else 0

    _write_digest_status(brain_root, {
        "processed": 0, "pending": _prev_int("pending"), "elapsed_s": 0.0,
        "budget_hit": False, "failed": 0, "digests_written": 0,
        "given_up": _prev_int("given_up"),
    }, error=error)


def _cmd_incremental(args) -> int:
    """Bounded incremental digest run for the hourly LaunchAgent.

    Like `backfill --limit N`, this caps the number of sessions actually
    PROCESSED (LLM attempts made); it also stops cleanly once
    `--max-seconds` elapses, rather than running until the LaunchAgent's
    own timeout kills the process mid-summarize. Progress is
    sidecar-idempotent either way, so a bounded run never loses work —
    it just leaves the rest for the next hourly tick, reported via the
    `digests: processed=... pending=...` summary line below."""
    brain = _brain_root()
    try:
        provider = resolve_provider(args.provider)
    except (ValueError, ProviderNotAvailable) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        _write_unavailable_status(brain, str(e))
        return 2

    print(f"using provider: {provider.name} "
          f"(default_model={provider.default_model})")

    try:
        stats = adapter.backfill(
            brain_root=brain,
            projects_root=_projects_root(),
            codex_root=_codex_root(),
            omp_root=_omp_root(),
            provider=provider,
            log=print,
            limit=args.limit,
            max_seconds=args.max_seconds,
            since_days=args.since_days,
            settle_seconds=args.settle_minutes * 60,
        )
    except ProviderNotAvailable as e:
        print(f"ERROR: {e}", file=sys.stderr)
        _write_unavailable_status(brain, str(e))
        return 2

    if stats.get("lock_skipped"):
        # Another run holds the lock and will write its own receipt.
        # Writing one for this no-op run would reset the history.
        print("digests: skipped (another digest run holds the lock)")
        return 0

    _print_run_counts(stats)
    # Human-readable receipt in the hourly log. The leading fields keep
    # their historical order; new fields are appended.
    print(
        f"digests: processed={stats['processed']} "
        f"pending={stats['pending']} "
        f"elapsed_s={stats['elapsed_s']:.1f} "
        f"budget_hit={stats['budget_hit']} "
        f"failed={stats['failed']} "
        f"given_up={stats['given_up']} "
        f"systemic_failure={stats.get('systemic_failure', False)}"
    )
    _write_digest_status(brain, stats)
    # Exit 0 even when every attempt failed: a completed bounded run is
    # not a crash. `recall health` (digest_backlog) is the alarm surface,
    # fed by `consecutive_failed_runs` in the status file.
    return 0


def _write_digest_status(brain_root: Path, stats: dict, *,
                         error: str | None = None) -> None:
    """Write `runtime/digest_status.json`, the digest step's
    machine-readable receipt, read by the `digest_backlog` health check.

    Shape: `ts`, `processed`, `pending`, `elapsed_s`, `budget_hit` (the
    original keys, same meaning), plus `written`, `failed`, `given_up`,
    `consecutive_failed_runs` (runs in a row that attempted at least one
    session and wrote no digest; carried forward from the previous
    status), `previous_pending` (`pending` of the previous run, or
    null when there was no readable previous status), `previous_given_up`
    (same, for `given_up`), and `systemic_failure` (the run stopped on a
    failure that was not the transcript's fault: auth, outage, timeout).
    A systemic run counts toward `consecutive_failed_runs` even when it
    wrote a digest before it stopped.

    `error`, when present, says the run could not start at all (no LLM
    provider). Such a row carries `processed=0`, keeps the previous
    `pending`, and counts as a failed run.

    Written here rather than by the hourly wrapper: this is where the
    numbers live. The wrapper used to scrape them back out of the
    printed line, which meant the receipt and the log could disagree
    about a run the wrapper had already seen.

    Best-effort: a status-write failure must never fail the run it
    reports on."""
    status_path = brain_root / "runtime" / "digest_status.json"
    prev: dict = {}
    try:
        loaded = json.loads(status_path.read_text())
        if isinstance(loaded, dict):
            prev = loaded
    except (OSError, ValueError):
        pass
    def _as_int(v, default):
        return v if isinstance(v, int) and not isinstance(v, bool) else default

    prev_runs = _as_int(prev.get("consecutive_failed_runs", 0), 0)
    prev_pending = _as_int(prev.get("pending"), None)
    prev_given_up = _as_int(prev.get("given_up"), None)
    failed = int(stats.get("failed", 0))
    written = int(stats.get("digests_written", 0))
    systemic = bool(stats.get("systemic_failure", False))
    failed_run = (failed > 0 and written == 0) or systemic \
        or error is not None
    row = {
        "ts": datetime.datetime.now(datetime.timezone.utc)
              .strftime("%Y-%m-%dT%H:%M:%SZ"),
        "processed": int(stats["processed"]),
        "pending": int(stats["pending"]),
        "elapsed_s": round(float(stats["elapsed_s"]), 1),
        "budget_hit": bool(stats["budget_hit"]),
        "written": written,
        "failed": failed,
        "given_up": int(stats.get("given_up", 0)),
        "consecutive_failed_runs": prev_runs + 1 if failed_run else 0,
        "previous_pending": prev_pending,
        "previous_given_up": prev_given_up,
        "systemic_failure": systemic,
    }
    if error is not None:
        row["error"] = error
    try:
        atomic_write_json(status_path, row)
    except Exception as e:  # pragma: no cover — best-effort receipt
        print(f"WARN: failed to write digest_status.json: {e}",
              file=sys.stderr)


def _cmd_status(args) -> int:
    brain = _brain_root()
    sidecar = brain / "memory" / "episodic" / "digests" / "_imported.jsonl"
    ep = brain / "memory" / "episodic" / "digests" / "AGENT_LEARNINGS.jsonl"
    md_dir = brain / "memory" / "semantic" / "digests"

    n_sidecar = 0
    if sidecar.is_file():
        n_sidecar = sum(1 for l in sidecar.read_text().splitlines()
                        if l.strip())
    n_ep = 0
    if ep.is_file():
        n_ep = sum(1 for l in ep.read_text().splitlines() if l.strip())
    n_md = 0
    if md_dir.is_dir():
        n_md = len(list(md_dir.glob("*.md")))

    print(f"brain_root:        {brain}")
    print(f"sidecar entries:   {n_sidecar}  ({sidecar})")
    print(f"episodic lines:    {n_ep}  ({ep})")
    print(f"markdown digests:  {n_md}  ({md_dir})")
    return 0


# ---------------------------------------------------------------------------
# argparse + dispatch
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="digest_cli")
    sub = p.add_subparsers(dest="cmd")

    sp = sub.add_parser("provider")
    sp_sub = sp.add_subparsers(dest="subcmd")
    sp_list = sp_sub.add_parser("list")

    sb = sub.add_parser("backfill")
    sb.add_argument("--source", choices=["claude", "codex", "omp", "all"],
                    default="all")
    sb.add_argument("--projects-root", default=None,
                    help="Override Claude transcripts root "
                         "(default: ~/.claude/projects)")
    sb.add_argument("--codex-root", default=None,
                    help="Override Codex root (default: ~/.codex)")
    sb.add_argument("--omp-root", default=None,
                    help="Override OMP sessions root "
                         "(default: ~/.omp/agent/sessions)")
    sb.add_argument("--limit", type=int, default=0)
    sb.add_argument("--dry-run", action="store_true")
    sb.add_argument("--provider", default=None,
                    help="Override resolved provider (claude-code|codex|...)")

    si = sub.add_parser("incremental")
    si.add_argument("--provider", default=None)
    si.add_argument("--limit", type=int, default=3,
                    help="max sessions to actually digest this run "
                         "(default: 3)")
    si.add_argument("--max-seconds", type=float, default=1500,
                    help="stop starting new sessions once this many "
                         "seconds have elapsed (default: 1500)")
    si.add_argument("--since-days", type=float, default=60,
                    help="only consider sessions modified in the last "
                         "D days (default: 60)")
    si.add_argument("--settle-minutes", type=float, default=60,
                    help="skip sessions modified in the last M minutes, "
                         "they are still in progress (default: 60)")

    st = sub.add_parser("status")

    args = p.parse_args(argv)

    if args.cmd == "provider":
        if args.subcmd == "list":
            return _cmd_provider_list(args)
        sp.print_help()
        return 2
    if args.cmd == "backfill":
        return _cmd_backfill(args)
    if args.cmd == "incremental":
        return _cmd_incremental(args)
    if args.cmd == "status":
        return _cmd_status(args)

    p.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
