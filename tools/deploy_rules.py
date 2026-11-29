"""Pure rules for the demo deploy workflow (spec 004 RF-13, RF-14, RF-16).

No I/O: the workflow's CLI (`tools.render_deploy`) gathers the facts and these functions
decide.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

MAIN_BRANCH = "master"
FULL_SHA = re.compile(r"[0-9a-f]{40}")

DeployState = Literal["pending", "live", "failed"]
LIVE_STATUSES = frozenset({"live"})
FAILED_STATUSES = frozenset(
    {"build_failed", "update_failed", "pre_deploy_failed", "canceled", "deactivated"}
)


@dataclass(frozen=True)
class RunEvent:
    """The CI run that triggered the deploy workflow (`workflow_run`)."""

    event: str
    conclusion: str | None
    head_branch: str | None
    head_repository: str | None
    head_sha: str


@dataclass(frozen=True)
class CiRun:
    """One CI run of a commit, as listed by the GitHub API."""

    head_sha: str
    event: str
    head_branch: str | None
    conclusion: str | None


@dataclass(frozen=True)
class Decision:
    deploy: bool
    reason: str


def gate(run: RunEvent, repository: str, master_head: str) -> Decision:
    """Automatic deploys: only a passing push run of the current master head (RF-13, RF-14)."""
    if run.event != "push":
        return Decision(False, f"not a push ({run.event})")
    if run.head_repository != repository:
        return Decision(False, f"fork ({run.head_repository})")
    if run.head_branch != MAIN_BRANCH:
        return Decision(False, f"not master ({run.head_branch})")
    if run.conclusion != "success":
        return Decision(False, f"ci failed ({run.conclusion})")
    if run.head_sha != master_head:
        # A late green re-run of an older commit: never deployed, so no downgrade.
        return Decision(False, f"superseded by {master_head[:12]}")
    return Decision(True, "ok")


def passing_commit(runs: Iterable[CiRun], sha: str) -> bool:
    """A push run on master for this commit concluded success (a green re-run counts)."""
    return any(
        run.head_sha == sha
        and run.event == "push"
        and run.head_branch == MAIN_BRANCH
        and run.conclusion == "success"
        for run in runs
    )


def manual_gate(sha: str, runs: Iterable[CiRun], actor: str, owner: str) -> Decision:
    """Owner-run deploys and rollbacks: only the owner, only a passing commit (RF-14)."""
    if actor != owner:
        return Decision(False, f"not the owner ({actor})")
    if not FULL_SHA.fullmatch(sha):
        return Decision(False, f"not a full commit SHA ({sha})")
    if not passing_commit(runs, sha):
        return Decision(False, f"not a passing commit ({sha[:12]})")
    return Decision(True, "ok")


def migration_files(listing: str) -> frozenset[str]:
    """Migration file names from `git ls-tree --name-only <sha> migrations/versions/`."""
    names = (line.strip().rsplit("/", 1)[-1] for line in listing.splitlines())
    return frozenset(name for name in names if name.endswith(".py"))


def rollback_allowed(failing: frozenset[str], target: frozenset[str]) -> bool:
    """Roll back only if the failing commit adds no migration file the target lacks (RF-16)."""
    return failing <= target


def classify_deploy(status: str) -> DeployState:
    """Render deploy status -> pending, live or failed; unknown statuses stay pending."""
    if status in LIVE_STATUSES:
        return "live"
    if status in FAILED_STATUSES:
        return "failed"
    return "pending"
