"""Tests for `eval/real_prompt_eval.py` (U1: real-prompt eval harness).

Everything here is hermetic. The scorer takes an injectable retriever, so a
fake stands in for Qdrant and the embedder. The cases come from a synthetic
fixture of made-up prompts; no real prompt text is read or written. Every
path the harness writes goes under pytest's `tmp_path`.
"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from eval import real_prompt_eval as rpe

FIXTURE = Path(__file__).parent / "fixtures" / "real_eval_synthetic.jsonl"
REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------

def _doc(path: str, score: float, *, source: str = "brain", rr: float | None = None,
         body: str = "synthetic body text") -> dict:
    return {"path": path, "source": source, "score": score, "body": body,
            "title": Path(path).stem, "_rr": rr}


class FakeRetriever:
    """Answers from a {query: [doc, ...]} table. When asked to rerank, it
    fills `rerank_score` from the row's `_rr` value; otherwise it leaves
    `rerank_score` as None, the same as `HybridRetriever` with rerank off."""

    def __init__(self, table: dict[str, list[dict]]):
        self.table = table
        self.calls: list[tuple[str, int, object]] = []

    def query(self, prompt, *, k=5, type_filter=None, source_filter=None, rerank=None):
        self.calls.append((prompt, k, rerank))
        out = []
        for row in self.table.get(prompt, []):
            d = {key: val for key, val in row.items() if key != "_rr"}
            d["rerank_score"] = (row["_rr"] if row["_rr"] is not None else 0.0) if rerank else None
            out.append(d)
        return out[:k]


CORPUS = {
    "memory/kb_widget_cache_rotation.md",
    "memory/kb_gizmo_exporter_midnight.md",
    "imports/y/doohickey_retry_budget.md",
    "memory/unrelated_note.md",
}


@pytest.fixture
def cases() -> list[rpe.EvalCase]:
    return rpe.load_cases(FIXTURE)


@pytest.fixture
def by_id(cases) -> dict[str, rpe.EvalCase]:
    return {c.id: c for c in cases}


def _table(by_id) -> dict[str, list[dict]]:
    q = {cid: c.query for cid, c in by_id.items()}
    return {
        q["syn-hit"]: [
            _doc("memory/kb_widget_cache_rotation.md", 0.91, rr=2.0),
            _doc("memory/unrelated_note.md", 0.40, rr=-3.0),
        ],
        # Gold is ranked 2nd but scores under the 0.70 gate.
        q["syn-gated"]: [
            _doc("memory/unrelated_note.md", 0.80, rr=-1.0),
            _doc("memory/kb_gizmo_exporter_midnight.md", 0.55, rr=1.0),
        ],
        q["syn-absent-quiet"]: [_doc("memory/unrelated_note.md", 0.20)],
        q["syn-absent-noisy"]: [_doc("memory/unrelated_note.md", 0.95)],
        q["syn-imports"]: [
            _doc("imports/y/doohickey_retry_budget.md", 0.88, source="imports", rr=1.5),
        ],
        q["syn-url"]: [_doc("memory/kb_widget_cache_rotation.md", 0.75, rr=0.5)],
        q["syn-paste"]: [_doc("memory/kb_gizmo_exporter_midnight.md", 0.72, rr=0.1)],
        q["syn-ack"]: [_doc("memory/kb_widget_cache_rotation.md", 0.99)],
    }


def _run(cases, by_id, *, overrides=None, rerank_policy="off", **kw):
    cfg = rpe.build_runtime_config(overrides or {})
    return rpe.run_eval(
        cases, FakeRetriever(_table(by_id)), cfg,
        rerank_policy=rerank_policy, corpus=CORPUS, brain_root=None, **kw,
    )


# ---------------------------------------------------------------------------
# case loading
# ---------------------------------------------------------------------------

class TestCaseSchema:
    def test_fixture_loads_with_every_field(self, cases):
        assert len(cases) == 8
        c = cases[0]
        for field in ("id", "query", "query_shape", "gold_paths", "gold_confidence",
                      "gold_existed", "source", "split"):
            assert hasattr(c, field)
        assert isinstance(c.gold_paths, list)

    def test_missing_field_fails_clearly(self, tmp_path):
        bad = tmp_path / "bad.jsonl"
        bad.write_text(json.dumps({"id": "x", "query": "q"}) + "\n", encoding="utf-8")
        with pytest.raises(ValueError, match="missing"):
            rpe.load_cases(bad)


# ---------------------------------------------------------------------------
# scorer
# ---------------------------------------------------------------------------

class TestScorer:
    def test_gold_in_injected_block_is_injected_gold_and_gate_pass(self, cases, by_id):
        report = _run(cases, by_id, overrides={"auto_recall_min_score": 0.70})
        r = report["cases"]["syn-hit"]
        assert r["injected_gold"] is True
        assert r["gate_pass"] is True
        assert r["rank"] == 1

    def test_gold_ranked_but_gated_is_gate_fail_and_in_r5(self, cases, by_id):
        report = _run(cases, by_id, overrides={"auto_recall_min_score": 0.70})
        r = report["cases"]["syn-gated"]
        assert r["injected_gold"] is False
        assert r["gate_pass"] is False
        assert r["rank"] == 2
        assert r["in_r5"] is True
        assert r["in_r1"] is False

    def test_absent_gold_with_empty_injection_is_correct_abstention(self, cases, by_id):
        report = _run(cases, by_id, overrides={"auto_recall_min_score": 0.70})
        r = report["cases"]["syn-absent-quiet"]
        assert r["gold_in_corpus"] is False
        assert r["n_injected"] == 0
        assert r["abstained_correctly"] is True
        assert r["false_injection"] is False

    def test_absent_gold_with_injection_is_false_injection(self, cases, by_id):
        report = _run(cases, by_id, overrides={"auto_recall_min_score": 0.70})
        r = report["cases"]["syn-absent-noisy"]
        assert r["gold_in_corpus"] is False
        assert r["n_injected"] == 1
        assert r["abstained_correctly"] is False
        assert r["false_injection"] is True

    def test_skipped_prompt_injects_nothing_and_records_reason(self, cases, by_id):
        report = _run(cases, by_id)
        r = report["cases"]["syn-ack"]
        assert r["skipped"] is True
        assert r["skip_reason"] == "ack"
        assert r["injected_gold"] is False
        assert r["n_injected"] == 0

    def test_abstention_cases_excluded_from_rank_metrics(self, cases, by_id):
        report = _run(cases, by_id, overrides={"auto_recall_min_score": 0.70})
        g = report["metrics"]["all"]
        assert g["n"] == 8
        assert g["n_gold_present"] == 6
        assert g["n_gold_absent"] == 2
        assert g["abstention_correct"] == 1
        assert g["abstention_rate"] == pytest.approx(0.5)

    def test_metrics_split_by_split_shape_and_gold_existed(self, cases, by_id):
        report = _run(cases, by_id, overrides={"auto_recall_min_score": 0.70})
        m = report["metrics"]
        for key in ("all", "split=train", "split=holdout", "shape=question",
                    "gold_existed=true", "gold_existed=false"):
            assert key in m, key
            for metric in ("injected_gold", "gate_pass", "r1", "r5", "mrr",
                           "abstention_rate", "n"):
                assert metric in m[key], (key, metric)
        assert m["shape=question"]["n"] == 2
        # syn-hit at rank 1, syn-gated at rank 2.
        assert m["shape=question"]["mrr"] == pytest.approx((1 + 0.5) / 2)

    def test_report_carries_no_prompt_text(self, cases, by_id):
        report = _run(cases, by_id)
        blob = json.dumps(report)
        for c in cases:
            assert c.query not in blob

    def test_block_header_stays_parseable_by_utilization(self, cases, by_id):
        """R12: the eval scores the real build_recall_block, whose header and
        per-doc lines are the public interface utilization.py parses."""
        from recall import utilization

        cfg = rpe.build_runtime_config({})
        result = rpe.score_case(
            by_id["syn-hit"], FakeRetriever(_table(by_id)), cfg,
            rerank_policy="off", corpus=CORPUS, brain_root=None, return_block=True,
        )
        block = result["_block"]
        header = utilization._HEADER_RE.search(block)
        assert header is not None and header.group(1) == str(result["n_injected"])
        paths = [m.group(1) for m in utilization._DOC_RE.finditer(block)]
        assert paths == result["injected_paths"]


# ---------------------------------------------------------------------------
# gold matching
# ---------------------------------------------------------------------------

class TestGoldMatching:
    def test_brain_gold_matches_its_imports_copy(self):
        assert rpe.gold_matches("memory/x/foo.md", "imports/y/foo.md") is True

    def test_different_brain_doc_with_same_stem_does_not_match(self):
        assert rpe.gold_matches("memory/x/foo.md", "memory/z/foo.md") is False

    def test_exact_canonical_path_matches(self):
        assert rpe.gold_matches("memory/x/foo.md", "memory/x/foo.md") is True

    def test_bare_stem_gold_matches_by_stem(self):
        assert rpe.gold_matches("foo", "memory/z/foo.md") is True
        assert rpe.gold_matches("foo", "memory/z/foobar.md") is False

    def test_canonical_path_strips_brain_root(self, tmp_path):
        root = tmp_path / "brain"
        p = root / "memory" / "x" / "foo.md"
        assert rpe.canonical_path(str(p), root) == "memory/x/foo.md"
        assert rpe.canonical_path("/elsewhere/foo.md", root) == "/elsewhere/foo.md"

    def test_imports_copy_counts_as_injected_gold(self, cases, by_id):
        report = _run(cases, by_id)
        assert report["cases"]["syn-imports"]["injected_gold"] is True


# ---------------------------------------------------------------------------
# runtime config overrides
# ---------------------------------------------------------------------------

class TestRuntimeOverrides:
    def test_known_key_is_coerced(self):
        cfg = rpe.build_runtime_config({"auto_recall_min_score": "0.3", "auto_recall_k": 7})
        assert cfg.auto_recall_min_score == pytest.approx(0.3)
        assert cfg.auto_recall_k == 7

    def test_min_rerank_none_sentinel(self):
        cfg = rpe.build_runtime_config({"auto_recall_min_rerank": "none"})
        assert cfg.auto_recall_min_rerank is None

    def test_unknown_key_fails_clearly(self):
        with pytest.raises(rpe.EvalConfigError, match="auto_recall_no_such_knob"):
            rpe.build_runtime_config({"auto_recall_no_such_knob": 1})

    def test_key_without_effect_in_eval_fails_clearly(self):
        with pytest.raises(rpe.EvalConfigError, match="no effect"):
            rpe.build_runtime_config({"auto_recall_timeout_ms": 900})

    def test_bad_value_fails_clearly(self):
        with pytest.raises(rpe.EvalConfigError, match="auto_recall_k"):
            rpe.build_runtime_config({"auto_recall_k": "lots"})

    def test_parse_set_args(self):
        got = rpe.parse_set_args(["auto_recall_min_score=0.3", "auto_recall_k=4"])
        assert got == {"auto_recall_min_score": 0.3, "auto_recall_k": 4}
        with pytest.raises(rpe.EvalConfigError):
            rpe.parse_set_args(["no_equals_sign"])

    def test_min_score_override_changes_outcome(self, cases, by_id):
        loose = _run(cases, by_id, overrides={"auto_recall_min_score": 0.0})
        strict = _run(cases, by_id, overrides={"auto_recall_min_score": 0.70})
        assert loose["cases"]["syn-gated"]["injected_gold"] is True
        assert strict["cases"]["syn-gated"]["injected_gold"] is False


# ---------------------------------------------------------------------------
# rerank policy
# ---------------------------------------------------------------------------

class TestRerankPolicy:
    def test_shape_policy_reranks_shaped_cases_only(self, cases, by_id):
        report = _run(cases, by_id, rerank_policy="shape")
        shaped = report["cases"]["syn-hit"]
        assert shaped["rerank_requested"] is True
        assert shaped["rerank_scores"] and all(s is not None for s in shaped["rerank_scores"])
        for cid in ("syn-url", "syn-paste"):
            r = report["cases"][cid]
            assert r["rerank_requested"] is False, cid
            assert r["rerank_scores"] and all(s is None for s in r["rerank_scores"]), cid

    def test_off_policy_never_reranks(self, cases, by_id):
        report = _run(cases, by_id, rerank_policy="off")
        for r in report["cases"].values():
            assert r["rerank_requested"] is False

    def test_retriever_always_gets_explicit_rerank_bool(self, cases, by_id):
        fake = FakeRetriever(_table(by_id))
        rpe.run_eval(cases, fake, rpe.build_runtime_config({}), rerank_policy="shape",
                     corpus=CORPUS, brain_root=None)
        assert fake.calls
        assert all(isinstance(rr, bool) for _, _, rr in fake.calls)

    @pytest.mark.parametrize("prompt,shaped", [
        ("how do I rotate the widget cache keys?", True),
        ("what is in PKG_01ABC123 right now", False),
        ("look at https://example.invalid/x please", False),
        ("seeing this\n```\nboom\n```", False),
        ("x" * 400, False),
    ])
    def test_shape_classifier(self, prompt, shaped):
        assert rpe.is_rerank_shaped(prompt) is shaped

    def test_unknown_policy_fails(self, cases, by_id):
        with pytest.raises(rpe.EvalConfigError):
            _run(cases, by_id, rerank_policy="sometimes")


# ---------------------------------------------------------------------------
# baseline gate
# ---------------------------------------------------------------------------

def _case_row(shape: str, existed: bool, injected: bool) -> dict:
    return {"query_shape": shape, "gold_existed": existed, "gold_in_corpus": True,
            "injected_gold": injected}


def _report(rows: dict[str, dict]) -> dict:
    return {"cases": rows}


class TestBaselineGate:
    def _baseline(self):
        # Three gold-existed cases injected, each a different shape, so a
        # loss of two never trips the per-shape rule on its own.
        return _report({
            "a": _case_row("question", True, True),
            "b": _case_row("long-ask", True, True),
            "c": _case_row("url-only", True, True),
            "d": _case_row("question", False, False),
        })

    def test_net_loss_of_two_gold_existed_fails(self):
        cur = _report({
            "a": _case_row("question", True, False),
            "b": _case_row("long-ask", True, False),
            "c": _case_row("url-only", True, True),
            "d": _case_row("question", False, False),
        })
        verdict = rpe.compare_to_baseline(cur, self._baseline())
        assert verdict["ok"] is False
        assert verdict["gold_existed_net_loss"] == 2

    def test_net_loss_of_one_passes(self):
        cur = _report({
            "a": _case_row("question", True, False),
            "b": _case_row("long-ask", True, True),
            "c": _case_row("url-only", True, True),
            "d": _case_row("question", False, False),
        })
        verdict = rpe.compare_to_baseline(cur, self._baseline())
        assert verdict["ok"] is True
        assert verdict["gold_existed_net_loss"] == 1

    def test_gains_offset_losses(self):
        cur = _report({
            "a": _case_row("question", True, False),
            "b": _case_row("long-ask", True, False),
            "c": _case_row("url-only", True, True),
            "d": _case_row("question", False, True),
            "e": _case_row("other", True, True),
        })
        base = self._baseline()
        base["cases"]["e"] = _case_row("other", True, False)
        verdict = rpe.compare_to_baseline(cur, base)
        assert verdict["gold_existed_net_loss"] == 1
        assert verdict["ok"] is True

    def test_shape_losing_two_net_fails_even_when_gold_existed_is_fine(self):
        base = _report({
            "a": _case_row("question", False, True),
            "b": _case_row("question", False, True),
        })
        cur = _report({
            "a": _case_row("question", False, False),
            "b": _case_row("question", False, False),
        })
        verdict = rpe.compare_to_baseline(cur, base)
        assert verdict["gold_existed_net_loss"] == 0
        assert verdict["ok"] is False
        assert verdict["shape_net_loss"]["question"] == 2

    def test_cli_exit_code_follows_gate(self, tmp_path, cases, by_id, monkeypatch):
        env = _private_env(tmp_path)
        store = tmp_path / "store"
        # Baseline: everything loose, so syn-gated and syn-paste inject.
        base_rc = rpe.main(
            _run_argv(env, store, ["--set", "auto_recall_min_score=0.0", "--label", "base"]),
            retriever=FakeRetriever(_table(by_id)), corpus=CORPUS,
        )
        assert base_rc == 0
        runs = sorted((store / "runs").glob("*.json"))
        assert len(runs) == 1
        # Strict gate loses syn-gated only (net 1): passes.
        rc1 = rpe.main(
            _run_argv(env, store, ["--set", "auto_recall_min_score=0.60",
                                   "--baseline", str(runs[0])]),
            retriever=FakeRetriever(_table(by_id)), corpus=CORPUS,
        )
        assert rc1 == 0
        # Stricter gate also loses syn-paste and syn-url (net 3): fails.
        rc2 = rpe.main(
            _run_argv(env, store, ["--set", "auto_recall_min_score=0.80",
                                   "--baseline", str(runs[0])]),
            retriever=FakeRetriever(_table(by_id)), corpus=CORPUS,
        )
        assert rc2 != 0
        history = (store / "eval_history.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(history) == 3
        rows = [json.loads(h) for h in history]
        assert rows[0]["label"] == "base"
        assert rows[2]["baseline"]["ok"] is False
        for c in cases:
            assert all(c.query not in h for h in history)


# ---------------------------------------------------------------------------
# isolation (KTD6)
# ---------------------------------------------------------------------------

def _private_env(tmp_path: Path) -> dict[str, Path]:
    brain = tmp_path / "brain-copy"
    (brain / "memory").mkdir(parents=True)
    xdg_config = tmp_path / "eval-config"
    (xdg_config / "recall").mkdir(parents=True)
    (xdg_config / "recall" / "config.json").write_text('{"sources": []}', encoding="utf-8")
    xdg_cache = tmp_path / "eval-cache"
    xdg_cache.mkdir()
    return {"brain": brain, "config": xdg_config, "cache": xdg_cache}


def _run_argv(env: dict[str, Path], store: Path, extra: list[str]) -> list[str]:
    return ["run", "--brain-copy", str(env["brain"]), "--xdg-config", str(env["config"]),
            "--xdg-cache", str(env["cache"]), "--store", str(store),
            "--cases", str(FIXTURE), "--split", "all", *extra]


class TestIsolation:
    def test_private_paths_pass(self, tmp_path):
        env = _private_env(tmp_path)
        rpe.check_isolation(env["brain"], env["config"], env["cache"],
                            live=[tmp_path / "live-config", tmp_path / "live-agent"])

    @pytest.mark.parametrize("missing", ["brain", "config", "cache", "config_json"])
    def test_refuses_when_missing(self, tmp_path, missing):
        env = _private_env(tmp_path)
        if missing == "config_json":
            (env["config"] / "recall" / "config.json").unlink()
        else:
            target = env[missing]
            for p in sorted(target.rglob("*"), reverse=True):
                p.unlink() if p.is_file() else p.rmdir()
            target.rmdir()
        with pytest.raises(rpe.EvalSafetyError, match="missing"):
            rpe.check_isolation(env["brain"], env["config"], env["cache"], live=[])

    @pytest.mark.parametrize("which", ["brain", "config", "cache"])
    def test_refuses_live_paths(self, tmp_path, which):
        env = _private_env(tmp_path)
        live = {"brain": env["brain"], "config": env["config"] / "recall",
                "cache": env["cache"] / "recall"}[which]
        with pytest.raises(rpe.EvalSafetyError, match="live"):
            rpe.check_isolation(env["brain"], env["config"], env["cache"], live=[live])

    def test_refuses_brain_inside_live_agent(self, tmp_path):
        env = _private_env(tmp_path)
        with pytest.raises(rpe.EvalSafetyError, match="live"):
            rpe.check_isolation(env["brain"], env["config"], env["cache"],
                                live=[tmp_path])

    def test_refuses_real_live_defaults(self, tmp_path):
        """With the real default live list, pointing XDG_CONFIG_HOME at
        ~/.config must be refused before anything is read or written."""
        env = _private_env(tmp_path)
        with pytest.raises(rpe.EvalSafetyError, match="live"):
            rpe.check_isolation(env["brain"], Path.home() / ".config", env["cache"])
        with pytest.raises(rpe.EvalSafetyError, match="live"):
            rpe.check_isolation(Path.home() / ".agent", env["config"], env["cache"])

    def test_symlink_to_live_is_refused(self, tmp_path):
        env = _private_env(tmp_path)
        real_live = tmp_path / "live-cache-home"
        (real_live / "recall").mkdir(parents=True)
        link = tmp_path / "sneaky-cache"
        link.symlink_to(real_live)
        with pytest.raises(rpe.EvalSafetyError, match="live"):
            rpe.check_isolation(env["brain"], env["config"], link,
                                live=[real_live / "recall"])

    def test_run_refuses_before_scoring(self, tmp_path, by_id):
        env = _private_env(tmp_path)
        (env["config"] / "recall" / "config.json").unlink()
        fake = FakeRetriever(_table(by_id))
        rc = rpe.main(_run_argv(env, tmp_path / "store", []), retriever=fake, corpus=CORPUS)
        assert rc == 2
        assert fake.calls == []
        assert not (tmp_path / "store" / "eval_history.jsonl").exists()

    def test_setup_refuses_live_paths(self, tmp_path):
        env = _private_env(tmp_path)
        rc = rpe.main(["setup", "--brain-copy", str(Path.home() / ".agent"),
                       "--xdg-config", str(env["config"]), "--xdg-cache", str(env["cache"])])
        assert rc == 2


class TestAmbientLivePaths:
    """The live list also holds what the shell had set before the eval ran:
    a user whose live recall lives under a custom XDG dir or BRAIN_ROOT is
    protected the same as one on the conventional defaults."""

    def test_ambient_env_captured_at_import(self):
        assert set(rpe._AMBIENT_ENV) == {
            "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "BRAIN_ROOT", "BRAIN_HOME"}

    def test_live_paths_include_ambient_dirs(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rpe, "_AMBIENT_ENV", {
            "XDG_CONFIG_HOME": str(tmp_path / "xc"),
            "XDG_CACHE_HOME": str(tmp_path / "xk"),
            "BRAIN_ROOT": str(tmp_path / "br"),
            "BRAIN_HOME": str(tmp_path / "bh"),
        })
        live = rpe.live_paths()
        for p in (tmp_path / "xc" / "recall", tmp_path / "xk" / "recall",
                  tmp_path / "br", tmp_path / "bh",
                  Path.home() / ".agent", Path.home() / ".config" / "recall"):
            assert p in live

    def test_unset_ambient_vars_add_nothing(self, monkeypatch):
        monkeypatch.setattr(rpe, "_AMBIENT_ENV", {
            "XDG_CONFIG_HOME": None, "XDG_CACHE_HOME": "",
            "BRAIN_ROOT": None, "BRAIN_HOME": None})
        assert len(rpe.live_paths()) == 3

    @pytest.mark.parametrize("which", ["config", "cache"])
    def test_ambient_xdg_dir_as_private_dir_refused(self, tmp_path, monkeypatch, which):
        env = _private_env(tmp_path)
        key = {"config": "XDG_CONFIG_HOME", "cache": "XDG_CACHE_HOME"}[which]
        monkeypatch.setattr(rpe, "_AMBIENT_ENV", {key: str(env[which])})
        with pytest.raises(rpe.EvalSafetyError, match="live"):
            rpe.check_isolation(env["brain"], env["config"], env["cache"])

    def test_ambient_brain_root_as_brain_copy_refused(self, tmp_path, monkeypatch):
        env = _private_env(tmp_path)
        monkeypatch.setattr(rpe, "_AMBIENT_ENV", {"BRAIN_ROOT": str(env["brain"])})
        with pytest.raises(rpe.EvalSafetyError, match="live"):
            rpe.check_isolation(env["brain"], env["config"], env["cache"])


class TestBrainContainment:
    def _ref(self, tmp_path: Path, path: str) -> Path:
        ref = tmp_path / "ref-config.json"
        ref.write_text(json.dumps({"sources": [{"name": "x", "path": path}]}),
                       encoding="utf-8")
        return ref

    def test_source_inside_brain_copy_is_written(self, tmp_path):
        env = _private_env(tmp_path)
        cfg = rpe.write_private_config(
            env["brain"], env["config"], self._ref(tmp_path, "$BRAIN_ROOT/memory"))
        data = json.loads(cfg.read_text())
        assert data["sources"][0]["path"] == f"{os.path.realpath(env['brain'])}/memory"

    @pytest.mark.parametrize("raw", ["$BRAIN_ROOT/../x", "${BRAIN_ROOT}/memory/../../x",
                                     "$BRAIN_ROOT/../brain-copy-sibling"])
    def test_source_escaping_brain_copy_refused(self, tmp_path, raw):
        env = _private_env(tmp_path)
        cfg_file = env["config"] / "recall" / "config.json"
        before = cfg_file.read_text()
        with pytest.raises(rpe.EvalSafetyError, match="outside the brain copy"):
            rpe.write_private_config(env["brain"], env["config"], self._ref(tmp_path, raw))
        assert cfg_file.read_text() == before, "nothing is written on refusal"

    def test_source_through_symlink_escaping_refused(self, tmp_path):
        env = _private_env(tmp_path)
        outside = tmp_path / "outside"
        outside.mkdir()
        (env["brain"] / "linked").symlink_to(outside)
        with pytest.raises(rpe.EvalSafetyError, match="outside the brain copy"):
            rpe.write_private_config(env["brain"], env["config"],
                                     self._ref(tmp_path, "$BRAIN_ROOT/linked"))

    def test_symlinked_memory_dir_pointing_outside_refused(self, tmp_path):
        env = _private_env(tmp_path)
        outside = tmp_path / "live-memory"
        outside.mkdir()
        (env["brain"] / "memory").rmdir()
        (env["brain"] / "memory").symlink_to(outside)
        with pytest.raises(rpe.EvalSafetyError, match="symlink"):
            rpe.check_isolation(env["brain"], env["config"], env["cache"], live=[])

    def test_nested_symlinked_file_pointing_outside_refused(self, tmp_path):
        env = _private_env(tmp_path)
        secret = tmp_path / "secret.md"
        secret.write_text("x")
        deep = env["brain"] / "memory" / "a" / "b"
        deep.mkdir(parents=True)
        (deep / "note.md").symlink_to(secret)
        with pytest.raises(rpe.EvalSafetyError, match="symlink"):
            rpe.check_isolation(env["brain"], env["config"], env["cache"], live=[])

    def test_symlink_inside_brain_copy_is_fine(self, tmp_path):
        env = _private_env(tmp_path)
        (env["brain"] / "memory" / "real.md").write_text("x")
        (env["brain"] / "memory" / "alias.md").symlink_to(env["brain"] / "memory" / "real.md")
        rpe.check_isolation(env["brain"], env["config"], env["cache"], live=[])

    def test_hand_edited_config_escaping_brain_refused_at_run(self, tmp_path):
        env = _private_env(tmp_path)
        (env["config"] / "recall" / "config.json").write_text(json.dumps(
            {"sources": [{"name": "x", "path": str(tmp_path / "elsewhere")}]}))
        with pytest.raises(rpe.EvalSafetyError, match="outside the brain copy"):
            rpe.check_isolation(env["brain"], env["config"], env["cache"], live=[])

    def test_setup_refuses_escaping_source(self, tmp_path):
        env = _private_env(tmp_path)
        rc = rpe.main(["setup", "--brain-copy", str(env["brain"]),
                       "--xdg-config", str(env["config"]), "--xdg-cache", str(env["cache"]),
                       "--from-config", str(self._ref(tmp_path, "$BRAIN_ROOT/../x"))])
        assert rc == 2


# ---------------------------------------------------------------------------
# private case store
# ---------------------------------------------------------------------------

def _fake_seed_dir(tmp_path: Path) -> Path:
    """A seed dir with the same SHAPE as the real one, filled with made-up
    rows. Field names mirror the real seed files; no real text."""
    seed = tmp_path / "seed"
    seed.mkdir()
    real = [
        {"prompt_excerpt": "how do I rotate the widget cache keys?", "shape": "question",
         "gold_confidence": "high", "gold_paths": ["kb_widget_cache_rotation"],
         "gold_missing_from_corpus": [], "gold_existed_at_prompt_time": True,
         "history_idx": 0, "sessionId": "s-1"},
        {"prompt_excerpt": "summarise the sprocket vendor terms", "shape": "long-ask",
         "gold_confidence": "medium", "gold_paths": ["sprocket_terms"],
         "gold_missing_from_corpus": [], "gold_existed_at_prompt_time": False,
         "history_idx": 1, "sessionId": "s-2"},
    ]
    (seed / "real_eval.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in real), encoding="utf-8")
    logs = [
        {"kinds": ["used"], "prompt": "why does the gizmo exporter drop rows",
         "doc": "brain/memory/kb_gizmo_exporter_midnight.md", "session_id": "s-3"},
        {"kinds": ["written_after"], "prompt": "why does the gizmo exporter drop rows",
         "doc": "claude/projects/p/memory/gizmo_followup.md", "session_id": "s-3"},
        {"kinds": ["missed"], "prompt": "what did we decide on doohickey retries",
         "doc": "imports/kb/doohickey_retry_budget.md", "session_id": "s-4"},
    ]
    (seed / "eval_from_logs.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in logs), encoding="utf-8")
    prompts = [
        {"text": "how do I rotate the widget cache keys? full version", "sessionId": "s-1"},
        {"text": "unrelated", "sessionId": "other"},
    ]
    (seed / "prompts_classified.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in prompts), encoding="utf-8")
    return seed


class TestCaseStore:
    def test_seed_writes_mode_600_outside_repo(self, tmp_path):
        store = tmp_path / "xdg-data" / "recall" / "eval"
        written = rpe.seed_cases(_fake_seed_dir(tmp_path), store)
        cases_file = store / "cases.jsonl"
        assert cases_file in written
        for p in written:
            assert stat.S_IMODE(p.stat().st_mode) == 0o600, p
            assert not p.resolve().is_relative_to(REPO_ROOT.resolve())
        assert stat.S_IMODE(store.stat().st_mode) == 0o700

    def test_seed_builds_schema_and_frozen_copy(self, tmp_path):
        store = tmp_path / "store"
        rpe.seed_cases(_fake_seed_dir(tmp_path), store)
        cases = rpe.load_cases(store / "cases.jsonl")
        frozen = rpe.load_cases(store / "cases_v1.jsonl")
        assert [c.id for c in cases] == [c.id for c in frozen]
        by_src = {}
        for c in cases:
            by_src.setdefault(c.source, []).append(c)
        assert len(by_src["real_eval"]) == 2
        # The full prompt is recovered via history_idx when the session matches.
        assert by_src["real_eval"][0].query.endswith("full version")
        assert by_src["real_eval"][1].query == "summarise the sprocket vendor terms"
        logs = by_src["logs"]
        # Same prompt splits by gold_existed: used (existed) vs written_after.
        existed = [c for c in logs if c.gold_existed]
        later = [c for c in logs if not c.gold_existed]
        assert {g for c in existed for g in c.gold_paths} == {
            "memory/kb_gizmo_exporter_midnight.md", "imports/kb/doohickey_retry_budget.md"}
        assert [g for c in later for g in c.gold_paths] == [
            "imports/claude/projects/p/memory/gizmo_followup.md"]
        for c in cases:
            assert c.split in ("train", "holdout")
            assert c.query_shape

    def test_seed_takes_rerank_labels(self, tmp_path):
        agent = tmp_path / "agent"
        labels = tmp_path / "labels.jsonl"
        rows = [
            {"prompt": "what is the sprocket rollout plan", "relevance": 2, "set": "s",
             "path": str(agent / "memory" / "project_sprocket_rollout.md")},
            {"prompt": "what is the sprocket rollout plan", "relevance": 0, "set": "s",
             "path": str(agent / "memory" / "unrelated.md")},
            {"prompt": "tell me a joke about gears", "relevance": 1, "set": "s",
             "path": str(agent / "imports" / "kb" / "gears.md")},
        ]
        labels.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        cases = rpe.build_seed_cases(_fake_seed_dir(tmp_path), rerank_labels=labels,
                                     agent_root=agent)
        lab = {c["query"]: c for c in cases if c["source"] == "rerank_labels"}
        assert lab["what is the sprocket rollout plan"]["gold_paths"] == [
            "memory/project_sprocket_rollout.md"]
        # No directly relevant doc: an abstention case.
        assert lab["tell me a joke about gears"]["gold_paths"] == []
        assert rpe.gold_in_corpus([], {"memory/a.md"}) is False

    def test_split_is_stable_and_roughly_twenty_percent(self):
        ids = [f"case-{i}" for i in range(1000)]
        splits = [rpe.split_for(i) for i in ids]
        assert splits == [rpe.split_for(i) for i in ids]
        frac = splits.count("holdout") / len(splits)
        assert 0.15 < frac < 0.25

    def test_reseed_never_overwrites_frozen_copy(self, tmp_path):
        store = tmp_path / "store"
        seed = _fake_seed_dir(tmp_path)
        rpe.seed_cases(seed, store)
        before = (store / "cases_v1.jsonl").read_bytes()
        (seed / "eval_from_logs.jsonl").write_text("", encoding="utf-8")
        rpe.seed_cases(seed, store, force=True)
        assert (store / "cases_v1.jsonl").read_bytes() == before

    def test_store_inside_repo_is_refused(self, tmp_path):
        with pytest.raises(rpe.EvalSafetyError, match="repo"):
            rpe.seed_cases(_fake_seed_dir(tmp_path), REPO_ROOT / "eval" / "_store")
        assert not (REPO_ROOT / "eval" / "_store").exists()

    def test_default_store_follows_xdg_data_home(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xd"))
        assert rpe.default_store_dir() == tmp_path / "xd" / "recall" / "eval"

    def test_history_rows_are_mode_600(self, tmp_path, by_id):
        env = _private_env(tmp_path)
        store = tmp_path / "store"
        rc = rpe.main(_run_argv(env, store, []), retriever=FakeRetriever(_table(by_id)),
                      corpus=CORPUS)
        assert rc == 0
        hist = store / "eval_history.jsonl"
        assert stat.S_IMODE(hist.stat().st_mode) == 0o600
        for run in (store / "runs").glob("*.json"):
            assert stat.S_IMODE(run.stat().st_mode) == 0o600

    def test_run_does_not_leak_env(self, tmp_path, by_id):
        env = _private_env(tmp_path)
        before = {k: os.environ.get(k) for k in rpe.PRIVATE_ENV_KEYS}
        rpe.main(_run_argv(env, tmp_path / "store", []),
                 retriever=FakeRetriever(_table(by_id)), corpus=CORPUS)
        after = {k: os.environ.get(k) for k in rpe.PRIVATE_ENV_KEYS}
        assert before == after
