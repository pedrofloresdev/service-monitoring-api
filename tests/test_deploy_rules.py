"""Deploy gate and rollback rules (spec 004 RF-13, RF-14, RF-16)."""

import pytest

from tools.deploy_rules import (
    CiRun,
    Decision,
    RunEvent,
    classify_deploy,
    gate,
    manual_gate,
    migration_files,
    passing_commit,
    rollback_allowed,
)

REPO = "owner/service-monitoring-api"
HEAD = "a" * 40
OLD = "b" * 40


def _event(**overrides: str | None) -> RunEvent:
    values: dict[str, str | None] = {
        "event": "push",
        "conclusion": "success",
        "head_branch": "master",
        "head_repository": REPO,
        "head_sha": HEAD,
        **overrides,
    }
    return RunEvent(**values)  # type: ignore[arg-type]


class TestGate:
    def test_a_passing_push_of_the_master_head_deploys(self) -> None:
        assert gate(_event(), REPO, HEAD) == Decision(True, "ok")

    @pytest.mark.parametrize(
        ("overrides", "reason"),
        [
            ({"event": "pull_request"}, "not a push (pull_request)"),
            ({"event": "workflow_dispatch"}, "not a push (workflow_dispatch)"),
            ({"head_branch": "feature/x"}, "not master (feature/x)"),
            ({"head_repository": "someone/fork"}, "fork (someone/fork)"),
            ({"conclusion": "failure"}, "ci failed (failure)"),
            ({"conclusion": "cancelled"}, "ci failed (cancelled)"),
            ({"conclusion": None}, "ci failed (None)"),
        ],
    )
    def test_skips_with_a_reason(self, overrides: dict[str, str | None], reason: str) -> None:
        assert gate(_event(**overrides), REPO, HEAD) == Decision(False, reason)

    def test_a_commit_that_is_no_longer_the_head_never_deploys(self) -> None:
        # e.g. a late green re-run of an older commit: no downgrade (RF-13)
        decision = gate(_event(head_sha=OLD), REPO, HEAD)
        assert decision == Decision(False, f"superseded by {HEAD[:12]}")

    def test_a_pull_request_from_a_fork_named_master_is_still_refused(self) -> None:
        event = _event(event="pull_request", head_repository="someone/fork")
        assert not gate(event, REPO, HEAD).deploy


def _run(sha: str = HEAD, **overrides: str | None) -> CiRun:
    values: dict[str, str | None] = {
        "head_sha": sha,
        "event": "push",
        "head_branch": "master",
        "conclusion": "success",
        **overrides,
    }
    return CiRun(**values)  # type: ignore[arg-type]


class TestPassingCommit:
    def test_a_successful_push_run_makes_it_passing(self) -> None:
        assert passing_commit([_run()], HEAD)

    def test_a_green_re_run_counts(self) -> None:
        assert passing_commit([_run(conclusion="failure"), _run()], HEAD)

    @pytest.mark.parametrize(
        "run",
        [
            _run(conclusion="failure"),
            _run(event="pull_request"),
            _run(head_branch="feature/x"),
            _run(sha=OLD),
        ],
    )
    def test_other_runs_dont(self, run: CiRun) -> None:
        assert not passing_commit([run], HEAD)

    def test_no_runs(self) -> None:
        assert not passing_commit([], HEAD)


class TestManualGate:
    def test_the_owner_may_deploy_a_passing_commit(self) -> None:
        assert manual_gate(HEAD, [_run()], "owner", "owner") == Decision(True, "ok")

    def test_only_the_owner(self) -> None:
        decision = manual_gate(HEAD, [_run()], "someone", "owner")
        assert decision == Decision(False, "not the owner (someone)")

    def test_never_a_commit_that_isnt_passing(self) -> None:
        decision = manual_gate(HEAD, [_run(conclusion="failure")], "owner", "owner")
        assert decision == Decision(False, f"not a passing commit ({HEAD[:12]})")

    def test_the_sha_must_be_a_full_hex_sha(self) -> None:
        assert manual_gate("master", [], "owner", "owner") == Decision(
            False, "not a full commit SHA (master)"
        )


class TestMigrationFiles:
    def test_parses_ls_tree_output(self) -> None:
        listing = (
            "migrations/versions/a62134b6f191_fix_drift.py\n"
            "migrations/versions/a9574b57afaf_demo_state.py\n"
            "migrations/versions/__pycache__\n"
            "migrations/versions/README\n"
            "\n"
        )
        assert migration_files(listing) == frozenset(
            {"a62134b6f191_fix_drift.py", "a9574b57afaf_demo_state.py"}
        )

    def test_empty(self) -> None:
        assert migration_files("") == frozenset()


class TestRollbackAllowed:
    def test_same_files(self) -> None:
        assert rollback_allowed(frozenset({"1.py", "2.py"}), frozenset({"1.py", "2.py"}))

    def test_refused_when_the_failing_commit_adds_a_migration(self) -> None:
        assert not rollback_allowed(frozenset({"1.py", "2.py", "3.py"}), frozenset({"1.py"}))

    def test_target_with_more_files_is_allowed(self) -> None:
        # the failing commit adds nothing the target lacks
        assert rollback_allowed(frozenset({"1.py"}), frozenset({"1.py", "2.py"}))


class TestClassifyDeploy:
    @pytest.mark.parametrize("status", ["live"])
    def test_live(self, status: str) -> None:
        assert classify_deploy(status) == "live"

    @pytest.mark.parametrize(
        "status",
        ["build_failed", "update_failed", "pre_deploy_failed", "canceled", "deactivated"],
    )
    def test_failed(self, status: str) -> None:
        assert classify_deploy(status) == "failed"

    @pytest.mark.parametrize(
        "status", ["created", "queued", "build_in_progress", "update_in_progress", "something_new"]
    )
    def test_pending_including_unknown(self, status: str) -> None:
        assert classify_deploy(status) == "pending"
