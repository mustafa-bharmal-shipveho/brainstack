"""Digest candidate list, failure ledger, and status history (plan U2).

Contracts pinned here:

  1. Head-of-line: a session whose digest keeps failing is recorded in
     `memory/episodic/digests/_failed.jsonl` (keyed by session id +
     content hash) and given up after 3 attempts, so it stops eating the
     per-tick `limit` and newer/older good sessions get digested.
  2. Candidate list: sessions from all sources are ordered newest first
     by file mtime, filtered by a `since_days` window and a settle window
     (sessions modified in the last N seconds are still in progress), and
     the digest job's own `claude -p` transcripts are skipped.
  3. `digest_status.json` carries `failed`, `given_up`,
     `consecutive_failed_runs`, and `previous_pending` across runs while
     keeping `processed` / `pending` meaning what they always meant.

No real LLM is called: fake in-process providers stand in, the same
pattern as `tests/test_digest_budget.py`.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "agent" / "tools"))
sys.path.insert(0, str(REPO_ROOT / "agent" / "memory"))


@pytest.fixture
def adapter_mod():
    import claude_session_digest_adapter as adapter
    return adapter


@pytest.fixture
def cli_mod():
    import digest_cli
    return digest_cli


_GOOD_PAYLOAD = {
    "title": "Synthetic digest title",
    "domain_tags": ["topic-a"],
    "what_user_did": "Did some work.",
    "what_was_learned": "Learned a thing.",
    "decisions": [],
    "files_touched": [],
    "outcome": "completed",
    "salience": 5,
}


class _SelectiveProvider:
    """Fails (LLMError, or a generic exception when `generic=True`) for
    any prompt whose `Session id:` line names a session in `fail_ids`;
    succeeds otherwise. Records the session ids it was asked about, in
    order."""
    name = "fake"
    default_model = "fake-1"

    def __init__(self, fail_ids=(), *, generic: bool = False):
        self.fail_ids = set(fail_ids)
        self.generic = generic
        self.seen: list[str] = []

    def is_available(self):
        return (True, "")

    def invoke(self, system, prompt, *, model=None, json_schema=None,
               max_budget_usd=0.10, timeout_s=60):
        m = re.search(r"Session id: (\S+)", prompt)
        sid = m.group(1) if m else "?"
        self.seen.append(sid)
        if sid in self.fail_ids:
            if self.generic:
                raise RuntimeError("boom " + "x" * 2000)
            from llm_providers.base import LLMError
            raise LLMError("schema validation failed after retry")
        from llm_providers.base import LLMResult
        return LLMResult(
            text=json.dumps(_GOOD_PAYLOAD), parsed_json=_GOOD_PAYLOAD,
            tokens_in=1, tokens_out=1, provider=self.name,
            model=model or self.default_model, cost_usd=None,
        )


def _set_age(path: Path, seconds_ago: float) -> None:
    t = time.time() - seconds_ago
    os.utime(path, (t, t))


def _claude_session(slug_dir: Path, sid: str, *, first_user: str =
                    "User message about topic",
                    age_s: float = 3 * 3600) -> Path:
    slug_dir.mkdir(parents=True, exist_ok=True)
    path = slug_dir / f"{sid}.jsonl"
    events = [
        {"type": "user", "uuid": "u0", "promptId": "p0",
         "timestamp": "2026-05-01T12:00:00Z", "sessionId": sid,
         "cwd": "/tmp/work", "gitBranch": "main",
         "message": {"role": "user", "content": first_user}},
        {"type": "assistant", "uuid": "a0", "parentUuid": "u0",
         "timestamp": "2026-05-01T12:00:30Z", "sessionId": sid,
         "message": {"role": "assistant", "model": "claude-haiku-4-5",
                     "content": [{"type": "text", "text": "Assistant reply"}],
                     "usage": {"input_tokens": 5, "output_tokens": 10}}},
    ]
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    _set_age(path, age_s)
    return path


def _codex_rollout(codex_root: Path, sid: str, *,
                   age_s: float = 3 * 3600,
                   originator: str | None = None) -> Path:
    d = codex_root / "sessions" / "2026" / "05" / "01"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"rollout-2026-05-01T18-00-00-{sid}.jsonl"
    events = [
        {"timestamp": "2026-05-01T18:00:00Z", "type": "session_meta",
         "payload": {"id": sid, "cwd": "/tmp/work", "cli_version": "0.125.0",
                     "git": {"branch": "main"},
                     **({"originator": originator} if originator else {})}},
        {"timestamp": "2026-05-01T18:00:01Z", "type": "turn_context",
         "payload": {"turn_id": "t1", "model": "gpt-5.5"}},
        {"timestamp": "2026-05-01T18:00:03Z", "type": "response_item",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text",
                                  "text": "Review this code please."}]}},
        {"timestamp": "2026-05-01T18:00:30Z", "type": "response_item",
         "payload": {"type": "message", "role": "assistant",
                     "content": [{"type": "output_text",
                                  "text": "Looks fine, ship it."}]}},
    ]
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    _set_age(path, age_s)
    return path


def _ledger_rows(brain: Path) -> list[dict]:
    p = brain / "memory" / "episodic" / "digests" / "_failed.jsonl"
    if not p.is_file():
        return []
    return [json.loads(line) for line in p.read_text().splitlines()
            if line.strip()]


# ---------------------------------------------------------------------------
# 1. Head-of-line blocking (the execution-note reproduction)
# ---------------------------------------------------------------------------

class TestHeadOfLine:
    def test_failing_sessions_given_up_good_one_digests_on_tick_4(
            self, adapter_mod, tmp_path):
        """3 always-failing sessions newer than 1 good session, limit 3,
        4 ticks. The failing ones sort first under both the old
        (alphabetical) walk and the new newest-first order. Before the
        fix they consume the whole budget forever and the good session
        never digests. After it, each failing session is tried 3 times
        (ticks 1-3), given up on tick 4, and the good one digests."""
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        slug = projects / "p"
        for i in range(3):
            _claude_session(slug, f"a-fail-{i}", age_s=2 * 3600 + i)
        _claude_session(slug, "z-good", age_s=10 * 3600)
        provider = _SelectiveProvider(
            fail_ids={"a-fail-0", "a-fail-1", "a-fail-2"})

        ticks = []
        for _ in range(4):
            ticks.append(adapter_mod.backfill(
                brain_root=brain, projects_root=projects, codex_root=None,
                provider=provider, limit=3))

        assert "z-good" in provider.seen, (
            "head-of-line blocking: the good session never reached the LLM "
            f"in 4 ticks; calls were {provider.seen}")
        assert ticks[3]["digests_written"] == 1
        assert ticks[3]["given_up"] == 3
        assert ticks[3]["failed"] == 0
        # Each failing session was tried exactly 3 times, never a 4th.
        for i in range(3):
            assert provider.seen.count(f"a-fail-{i}") == 3


# ---------------------------------------------------------------------------
# 2. Failure ledger
# ---------------------------------------------------------------------------

class TestFailureLedger:
    def test_ledger_row_recorded_for_llm_error(self, adapter_mod, tmp_path):
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        path = _claude_session(projects / "p", "s-bad")
        stats = adapter_mod.backfill(
            brain_root=brain, projects_root=projects, codex_root=None,
            provider=_SelectiveProvider(fail_ids={"s-bad"}))

        assert stats["failed"] == 1
        rows = _ledger_rows(brain)
        assert len(rows) == 1
        row = rows[0]
        assert row["session_id"] == "s-bad"
        assert row["content_sha256"] == adapter_mod._file_sha256(path)
        assert row["attempts"] == 1
        assert "schema validation failed" in row["last_error"]
        assert row["source"] == "claude"
        assert "ts" in row

    def test_generic_exception_recorded_and_error_truncated(
            self, adapter_mod, tmp_path):
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        _claude_session(projects / "p", "s-bad")
        adapter_mod.backfill(
            brain_root=brain, projects_root=projects, codex_root=None,
            provider=_SelectiveProvider(fail_ids={"s-bad"}, generic=True))

        rows = _ledger_rows(brain)
        assert len(rows) == 1
        err = rows[0]["last_error"]
        assert err.startswith("RuntimeError: boom")
        assert len(err) <= adapter_mod.FAILURE_ERROR_MAX_CHARS
        # No prompt content leaks into the ledger.
        assert "TRANSCRIPT" not in json.dumps(rows[0])
        assert "User message about topic" not in json.dumps(rows[0])

    def test_changed_content_gets_a_fresh_attempt(self, adapter_mod,
                                                  tmp_path):
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        path = _claude_session(projects / "p", "s-bad")
        provider = _SelectiveProvider(fail_ids={"s-bad"})
        for _ in range(3):
            adapter_mod.backfill(brain_root=brain, projects_root=projects,
                                 codex_root=None, provider=provider)
        s = adapter_mod.backfill(brain_root=brain, projects_root=projects,
                                 codex_root=None, provider=provider)
        assert s["given_up"] == 1
        assert provider.seen.count("s-bad") == 3

        # The session grows (new content hash): one more try is allowed.
        extra = json.dumps({
            "type": "user", "uuid": "ux", "promptId": "px",
            "timestamp": "2026-05-01T12:09:00Z", "sessionId": "s-bad",
            "message": {"role": "user", "content": "another turn"},
        }) + "\n"
        path.write_text(path.read_text() + extra)
        _set_age(path, 3 * 3600)
        provider.fail_ids.clear()
        s2 = adapter_mod.backfill(brain_root=brain, projects_root=projects,
                                  codex_root=None, provider=provider)
        assert s2["given_up"] == 0
        assert s2["digests_written"] == 1
        assert provider.seen.count("s-bad") == 4

    def test_success_sidecar_ignores_ledger_and_late_success_digests_once(
            self, adapter_mod, tmp_path):
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        _claude_session(projects / "p", "s-flaky")
        provider = _SelectiveProvider(fail_ids={"s-flaky"})
        adapter_mod.backfill(brain_root=brain, projects_root=projects,
                             codex_root=None, provider=provider)
        # A ledger row exists, but the success loader must not see it
        # as digested.
        assert _ledger_rows(brain)
        assert "s-flaky" not in adapter_mod._load_sidecar(brain)

        provider.fail_ids.clear()
        s2 = adapter_mod.backfill(brain_root=brain, projects_root=projects,
                                  codex_root=None, provider=provider)
        s3 = adapter_mod.backfill(brain_root=brain, projects_root=projects,
                                  codex_root=None, provider=provider)
        assert s2["digests_written"] == 1
        assert s3["digests_written"] == 0
        assert s3["skipped_idempotent"] == 1
        ep = brain / "memory" / "episodic" / "digests" / "AGENT_LEARNINGS.jsonl"
        assert len([ln for ln in ep.read_text().splitlines()
                    if ln.strip()]) == 1

    def test_given_up_sessions_do_not_count_as_pending(self, adapter_mod,
                                                       tmp_path):
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        _claude_session(projects / "p", "s-bad")
        provider = _SelectiveProvider(fail_ids={"s-bad"})
        for _ in range(3):
            adapter_mod.backfill(brain_root=brain, projects_root=projects,
                                 codex_root=None, provider=provider, limit=0)
        # limit=0: nothing may be processed, so the session is pending
        # until it is given up. After 3 real failures it is given up.
        s = adapter_mod.backfill(brain_root=brain, projects_root=projects,
                                 codex_root=None, provider=provider,
                                 limit=0)
        assert s["pending"] == 1  # limit=0 never tried it

        for _ in range(3):
            adapter_mod.backfill(brain_root=brain, projects_root=projects,
                                 codex_root=None, provider=provider)
        s = adapter_mod.backfill(brain_root=brain, projects_root=projects,
                                 codex_root=None, provider=provider, limit=0)
        assert s["pending"] == 0
        assert s["given_up"] == 1


# ---------------------------------------------------------------------------
# 3. Candidate list: order, windows, self-transcripts
# ---------------------------------------------------------------------------

class TestCandidateList:
    def test_newer_codex_processed_before_older_claude(self, adapter_mod,
                                                       tmp_path):
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        codex = tmp_path / "codex"
        _claude_session(projects / "p", "claude-old", age_s=5 * 3600)
        _codex_rollout(codex, "codex-new", age_s=2 * 3600)
        provider = _SelectiveProvider()

        s = adapter_mod.backfill(brain_root=brain, projects_root=projects,
                                 codex_root=codex, provider=provider,
                                 limit=1)
        assert provider.seen == ["codex-new"]
        assert s["pending"] == 1

    def test_self_transcript_never_processed_or_pending(self, adapter_mod,
                                                        tmp_path):
        """A transcript written by the digest job's own `claude -p` call
        starts with the summarizer system prompt (single-pass) or the
        chunk prompt. Neither is a real session."""
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        _claude_session(projects / "p", "self-1",
                        first_user=adapter_mod.SYSTEM_PROMPT
                        + "\n\nSession id: other\nTRANSCRIPT:\n...")
        _claude_session(projects / "p", "self-2",
                        first_user=adapter_mod.CHUNK_SYSTEM_PROMPT
                        + "\n\nSession id: other (CHUNK 1/2)")
        _claude_session(projects / "p", "real-1")
        provider = _SelectiveProvider()

        s = adapter_mod.backfill(brain_root=brain, projects_root=projects,
                                 codex_root=None, provider=provider,
                                 limit=0)
        assert s["pending"] == 1
        assert s["headless_skipped"] == 2

        s = adapter_mod.backfill(brain_root=brain, projects_root=projects,
                                 codex_root=None, provider=provider)
        assert provider.seen == ["real-1"]
        assert s["pending"] == 0

    def test_headless_codex_exec_rollout_never_processed_or_pending(
            self, adapter_mod, tmp_path):
        """`codex exec` runs (originator codex_exec) are headless tool
        calls such as reviews, not user sessions. They are skipped like
        self-transcripts, while an interactive rollout still digests."""
        brain = tmp_path / "brain"
        codex = tmp_path / "codex"
        _codex_rollout(codex, "codex-exec", originator="codex_exec")
        _codex_rollout(codex, "codex-desktop", originator="Codex Desktop")
        _codex_rollout(codex, "codex-legacy")
        provider = _SelectiveProvider()

        s = adapter_mod.backfill(brain_root=brain, projects_root=None,
                                 codex_root=codex, provider=provider)
        assert sorted(provider.seen) == ["codex-desktop", "codex-legacy"]
        assert s["headless_skipped"] == 1
        assert s["pending"] == 0

    def test_recently_modified_session_waits_for_settle_window(
            self, adapter_mod, tmp_path):
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        _claude_session(projects / "p", "active", age_s=5 * 60)
        _claude_session(projects / "p", "idle", age_s=2 * 3600)
        provider = _SelectiveProvider()

        s = adapter_mod.backfill(brain_root=brain, projects_root=projects,
                                 codex_root=None, provider=provider,
                                 settle_seconds=3600)
        assert provider.seen == ["idle"]
        assert s["pending"] == 0
        assert s["digests_written"] == 1

    def test_session_older_than_since_days_not_pending(self, adapter_mod,
                                                      tmp_path):
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        _claude_session(projects / "p", "ancient", age_s=90 * 86400)
        _claude_session(projects / "p", "recent", age_s=2 * 86400)
        provider = _SelectiveProvider()

        s = adapter_mod.backfill(brain_root=brain, projects_root=projects,
                                 codex_root=None, provider=provider,
                                 limit=0, since_days=60)
        assert s["pending"] == 1

        adapter_mod.backfill(brain_root=brain, projects_root=projects,
                             codex_root=None, provider=provider,
                             since_days=60)
        assert provider.seen == ["recent"]

    def test_concurrent_run_exits_on_lock_without_writing(self, adapter_mod,
                                                          tmp_path):
        fcntl = pytest.importorskip("fcntl")
        brain = tmp_path / "brain"
        brain.mkdir()
        projects = tmp_path / "projects"
        _claude_session(projects / "p", "s-bad")
        lock_path = brain / ".digest-backfill.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            provider = _SelectiveProvider(fail_ids={"s-bad"})
            s = adapter_mod.backfill(brain_root=brain, projects_root=projects,
                                     codex_root=None, provider=provider)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        assert provider.seen == []
        assert s["processed"] == 0
        assert s["lock_skipped"] is True
        digests = brain / "memory" / "episodic" / "digests"
        assert not (digests / "_failed.jsonl").exists()
        assert not (digests / "_imported.jsonl").exists()


# ---------------------------------------------------------------------------
# 4. digest_cli incremental: status history + summary line
# ---------------------------------------------------------------------------

class TestStatusHistory:
    def _patch(self, monkeypatch, cli_mod, brain, projects, provider):
        monkeypatch.setattr(cli_mod, "_brain_root", lambda: brain)
        monkeypatch.setattr(cli_mod, "_projects_root", lambda: projects)
        monkeypatch.setattr(cli_mod, "_codex_root",
                            lambda: brain / "no-codex")
        monkeypatch.setattr(cli_mod, "_omp_root", lambda: brain / "no-omp")
        monkeypatch.setattr(cli_mod, "resolve_provider",
                            lambda *a, **k: provider)

    def _status(self, brain: Path) -> dict:
        return json.loads(
            (brain / "runtime" / "digest_status.json").read_text())

    def test_consecutive_failed_runs_carry_forward(self, cli_mod, tmp_path,
                                                   monkeypatch, capsys):
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        _claude_session(projects / "p", "s-bad")
        _claude_session(projects / "p", "s-bad2", age_s=4 * 3600)
        self._patch(monkeypatch, cli_mod, brain, projects,
                    _SelectiveProvider(fail_ids={"s-bad", "s-bad2"}))

        assert cli_mod.main(["incremental", "--limit", "1"]) == 0
        first = self._status(brain)
        assert first["failed"] == 1
        assert first["consecutive_failed_runs"] == 1
        assert first["previous_pending"] is None

        assert cli_mod.main(["incremental", "--limit", "1"]) == 0
        second = self._status(brain)
        assert second["consecutive_failed_runs"] == 2
        assert second["previous_pending"] == first["pending"]
        # Old readers that only look at these keys keep working.
        assert isinstance(second["processed"], int)
        assert isinstance(second["pending"], int)
        assert second["given_up"] == 0

        out = capsys.readouterr().out
        assert re.search(
            r"digests: processed=1 pending=\d+ elapsed_s=[\d.]+ "
            r"budget_hit=(True|False) failed=1 given_up=0", out)

    def test_successful_run_resets_consecutive_failed_runs(
            self, cli_mod, tmp_path, monkeypatch, capsys):
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        _claude_session(projects / "p", "s-bad")
        provider = _SelectiveProvider(fail_ids={"s-bad"})
        self._patch(monkeypatch, cli_mod, brain, projects, provider)
        cli_mod.main(["incremental"])
        assert self._status(brain)["consecutive_failed_runs"] == 1
        provider.fail_ids.clear()
        cli_mod.main(["incremental"])
        st = self._status(brain)
        assert st["consecutive_failed_runs"] == 0
        assert st["failed"] == 0

    def test_incremental_defaults_apply_settle_and_since_windows(
            self, cli_mod, tmp_path, monkeypatch, capsys):
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        _claude_session(projects / "p", "active", age_s=10 * 60)
        _claude_session(projects / "p", "ancient", age_s=61 * 86400)
        _claude_session(projects / "p", "ok", age_s=2 * 3600)
        provider = _SelectiveProvider()
        self._patch(monkeypatch, cli_mod, brain, projects, provider)
        assert cli_mod.main(["incremental"]) == 0
        assert provider.seen == ["ok"]
        assert self._status(brain)["pending"] == 0

    def test_corrupt_previous_status_is_tolerated(self, cli_mod, tmp_path,
                                                  monkeypatch, capsys):
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        (brain / "runtime").mkdir(parents=True)
        (brain / "runtime" / "digest_status.json").write_text("{not json")
        _claude_session(projects / "p", "ok")
        self._patch(monkeypatch, cli_mod, brain, projects,
                    _SelectiveProvider())
        assert cli_mod.main(["incremental"]) == 0
        st = self._status(brain)
        assert st["processed"] == 1
        assert st["previous_pending"] is None
        assert st["consecutive_failed_runs"] == 0


# ---------------------------------------------------------------------------
# 5. Seam: the status digest_cli writes is the status health reads
# ---------------------------------------------------------------------------

def test_two_failed_cli_runs_turn_health_warn(cli_mod, tmp_path, monkeypatch,
                                              capsys):
    from datetime import datetime, timezone

    from recall import health

    brain = tmp_path / "brain"
    projects = tmp_path / "projects"
    _claude_session(projects / "p", "s-bad")
    monkeypatch.setattr(cli_mod, "_brain_root", lambda: brain)
    monkeypatch.setattr(cli_mod, "_projects_root", lambda: projects)
    monkeypatch.setattr(cli_mod, "_codex_root", lambda: brain / "no-codex")
    monkeypatch.setattr(cli_mod, "_omp_root", lambda: brain / "no-omp")
    monkeypatch.setattr(cli_mod, "resolve_provider",
                        lambda *a, **k: _SelectiveProvider(
                            fail_ids={"s-bad"}))

    env = health.HealthEnv(
        brain_root=brain, home=tmp_path, cwd=tmp_path,
        now=datetime.now(timezone.utc), platform="darwin",
        run=lambda argv: (1, "", ""), connect_unix=lambda p, t: False)

    assert health.check_digest_backlog(env).status == "SKIP"
    cli_mod.main(["incremental"])
    assert health.check_digest_backlog(env).status == "PASS"
    cli_mod.main(["incremental"])
    res = health.check_digest_backlog(env)
    assert res.status == "WARN"
    assert "failed=1" in res.evidence
    assert "consecutive_failed_runs=2" in res.evidence


# ---------------------------------------------------------------------------
# 6. Systemic vs content failures, and per-content ledger keys
# ---------------------------------------------------------------------------

class _OutageProvider:
    """Raises a systemic LLMError (CLI exit / timeout / bad envelope) for
    every call, like an expired token or a network outage would. Records
    the session ids it was asked about."""
    name = "fake"
    default_model = "fake-1"

    def __init__(self, message: str = "claude -p exit=1: 401 auth expired"):
        self.message = message
        self.seen: list[str] = []

    def is_available(self):
        return (True, "")

    def invoke(self, system, prompt, *, model=None, json_schema=None,
               max_budget_usd=0.10, timeout_s=60):
        m = re.search(r"Session id: (\S+)", prompt)
        self.seen.append(m.group(1) if m else "?")
        from llm_providers.base import LLMError
        raise LLMError(self.message)


class TestSystemicFailures:
    @pytest.mark.parametrize("message", [
        "claude -p exit=1: 401 auth expired",
        "claude -p timeout after 180s",
        "claude -p returned non-JSON envelope: <html>",
        "codex exec exit=2: network down",
    ])
    def test_systemic_failure_never_gives_a_session_up(
            self, adapter_mod, tmp_path, message):
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        _claude_session(projects / "p", "s-healthy")
        provider = _OutageProvider(message)
        ticks = [adapter_mod.backfill(
            brain_root=brain, projects_root=projects, codex_root=None,
            provider=provider, limit=3) for _ in range(5)]

        assert provider.seen.count("s-healthy") == 5
        assert all(t["given_up"] == 0 for t in ticks)
        assert all(t["systemic_failure"] for t in ticks)
        rows = _ledger_rows(brain)
        assert len(rows) == 5, "every systemic failure still gets a row"
        assert all(r["attempts"] == 0 for r in rows)
        assert all(r["systemic"] is True for r in rows)

        # Once the outage ends the session digests normally.
        ok = adapter_mod.backfill(
            brain_root=brain, projects_root=projects, codex_root=None,
            provider=_SelectiveProvider(), limit=3)
        assert ok["digests_written"] == 1
        assert ok["systemic_failure"] is False

    def test_content_failure_still_gives_up_after_three(
            self, adapter_mod, tmp_path):
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        _claude_session(projects / "p", "s-bad")
        provider = _SelectiveProvider(fail_ids={"s-bad"})
        ticks = [adapter_mod.backfill(
            brain_root=brain, projects_root=projects, codex_root=None,
            provider=provider) for _ in range(4)]
        assert provider.seen.count("s-bad") == 3
        assert ticks[3]["given_up"] == 1
        assert not any(t["systemic_failure"] for t in ticks)
        assert [r["attempts"] for r in _ledger_rows(brain)] == [1, 2, 3]

    def test_no_parsed_digest_is_a_content_failure(self, adapter_mod):
        from llm_providers.base import LLMError
        assert adapter_mod._is_content_failure(
            LLMError("provider returned no parsed digest"))
        assert adapter_mod._is_content_failure(
            LLMError("chunk 2 returned no parsed digest"))
        assert adapter_mod._is_content_failure(
            LLMError("codex schema validation failed after retry; x"))
        assert not adapter_mod._is_content_failure(
            LLMError("claude -p exit=1: boom"))
        assert not adapter_mod._is_content_failure(RuntimeError("boom"))

    def test_systemic_failure_stops_the_tick_after_one_attempt(
            self, adapter_mod, tmp_path):
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        for i in range(3):
            _claude_session(projects / "p", f"s-{i}", age_s=2 * 3600 + i)
        provider = _OutageProvider()
        s = adapter_mod.backfill(
            brain_root=brain, projects_root=projects, codex_root=None,
            provider=provider, limit=3)
        assert provider.seen == ["s-0"]
        assert s["processed"] == 1
        assert s["failed"] == 1
        assert s["systemic_failure"] is True
        # The rest are still owed a digest: pending, not dropped.
        assert s["pending"] == 2

    def test_systemic_run_after_a_success_counts_as_failed_run(
            self, cli_mod, tmp_path, monkeypatch, capsys):
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        _claude_session(projects / "p", "s-ok", age_s=2 * 3600)
        _claude_session(projects / "p", "s-out", age_s=3 * 3600)

        class _OkThenOutage(_SelectiveProvider):
            def invoke(self, system, prompt, **kw):
                if "Session id: s-out" in prompt:
                    from llm_providers.base import LLMError
                    raise LLMError("claude -p timeout after 180s")
                return super().invoke(system, prompt, **kw)

        TestStatusHistory._patch(None, monkeypatch, cli_mod, brain,
                                 projects, _OkThenOutage())
        assert cli_mod.main(["incremental"]) == 0
        st = json.loads(
            (brain / "runtime" / "digest_status.json").read_text())
        assert st["written"] == 1
        assert st["systemic_failure"] is True
        assert st["consecutive_failed_runs"] == 1


class TestLedgerKeyedByContent:
    def test_two_transcripts_sharing_a_session_id_both_give_up(
            self, adapter_mod, tmp_path):
        """Two files with the same session id and different content
        (a resumed session copied into another project dir). Keyed by
        session id alone, each failure reset the other's counter and
        neither was ever given up."""
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        _claude_session(projects / "p1", "dup", first_user="first copy",
                        age_s=2 * 3600)
        _claude_session(projects / "p2", "dup", first_user="second copy",
                        age_s=3 * 3600)
        provider = _SelectiveProvider(fail_ids={"dup"})
        ticks = [adapter_mod.backfill(
            brain_root=brain, projects_root=projects, codex_root=None,
            provider=provider) for _ in range(4)]
        assert provider.seen.count("dup") == 6
        assert ticks[3]["given_up"] == 2
        assert ticks[3]["processed"] == 0

    def test_old_ledger_rows_still_read(self, adapter_mod, tmp_path):
        brain = tmp_path / "brain"
        p = adapter_mod._failed_path(brain)
        p.parent.mkdir(parents=True)
        p.write_text(
            json.dumps({"session_id": "s", "content_sha256": "abc",
                        "attempts": 3}) + "\n"
            + "{torn\n"
            + json.dumps({"session_id": "s", "content_sha256": "def",
                          "attempts": 1}) + "\n")
        f = adapter_mod._load_failures(brain)
        assert f[("s", "abc")] == 3
        assert f[("s", "def")] == 1


class TestUnavailableAndGivenUpStatus:
    def test_provider_unavailable_writes_error_row_and_health_warns(
            self, cli_mod, tmp_path, monkeypatch, capsys):
        from datetime import datetime, timezone

        from llm_providers.base import ProviderNotAvailable
        from recall import health

        brain = tmp_path / "brain"
        (brain / "runtime").mkdir(parents=True)
        (brain / "runtime" / "digest_status.json").write_text(json.dumps({
            "ts": "2026-01-01T00:00:00Z", "processed": 3, "pending": 7,
            "elapsed_s": 1.0, "budget_hit": True, "given_up": 2,
            "consecutive_failed_runs": 0}))
        monkeypatch.setattr(cli_mod, "_brain_root", lambda: brain)

        def _unavailable(*a, **k):
            raise ProviderNotAvailable({"claude-code": "not logged in"})
        monkeypatch.setattr(cli_mod, "resolve_provider", _unavailable)

        assert cli_mod.main(["incremental"]) == 2
        st = json.loads(
            (brain / "runtime" / "digest_status.json").read_text())
        assert "not logged in" in st["error"]
        assert st["processed"] == 0
        assert st["pending"] == 7, "pending is carried, not reset to 0"
        assert st["given_up"] == 2
        assert st["consecutive_failed_runs"] == 1
        assert st["ts"] != "2026-01-01T00:00:00Z"

        env = health.HealthEnv(
            brain_root=brain, home=tmp_path, cwd=tmp_path,
            now=datetime.now(timezone.utc), platform="darwin",
            run=lambda argv: (1, "", ""), connect_unix=lambda p, t: False)
        res = health.check_digest_backlog(env)
        assert res.status == "WARN"
        assert "not logged in" in res.evidence

    def test_previous_given_up_carried_forward(self, cli_mod, tmp_path,
                                               monkeypatch, capsys):
        brain = tmp_path / "brain"
        projects = tmp_path / "projects"
        _claude_session(projects / "p", "s-bad")
        TestStatusHistory._patch(None, monkeypatch, cli_mod, brain,
                                 projects,
                                 _SelectiveProvider(fail_ids={"s-bad"}))
        for _ in range(4):
            cli_mod.main(["incremental"])
        st = json.loads(
            (brain / "runtime" / "digest_status.json").read_text())
        assert st["given_up"] == 1
        assert st["previous_given_up"] == 0
        cli_mod.main(["incremental"])
        st = json.loads(
            (brain / "runtime" / "digest_status.json").read_text())
        assert st["previous_given_up"] == 1
