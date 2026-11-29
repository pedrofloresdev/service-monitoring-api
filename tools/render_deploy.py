"""Deploy CLI for the public demo on Render (spec 004 RF-13 to RF-17, plan §3.1).

Usage (from `.github/workflows/deploy.yml`):

- `python -m tools.render_deploy gate-auto --event ... --head-sha ... --master-head ...`
- `python -m tools.render_deploy gate-manual --sha ... --actor ... --owner ... --runs-file F`
- `python -m tools.render_deploy rollback-check --failing-file F --target-file G`
- `python -m tools.render_deploy deploy --sha SHA`

`deploy` triggers one Render deploy of the commit's image and waits, within one time limit,
for Render to report it live and for `/health` to answer 200. Render runs it start-first:
the new instance answers `/health` while it waits for the demo lock (spec 003d RF-5a) and
takes over once Render stops the old one.

Settings come from the environment: `RENDER_API_KEY` (secret), `RENDER_SERVICE_ID`,
`IMAGE_REPO`, `DEMO_BASE_URL`, `DEPLOY_LIVE_TIMEOUT_SECONDS` (600), `DEPLOY_POLL_SECONDS` (10).
The API key is only ever sent in the Authorization header: it is never printed, and errors
carry no request headers and no exception context.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx

from tools.deploy_rules import (
    FULL_SHA,
    CiRun,
    Decision,
    RunEvent,
    classify_deploy,
    gate,
    manual_gate,
    migration_files,
    rollback_allowed,
)

API = "https://api.render.com/v1"
ERROR_BODY_LIMIT = 300

Clock = Callable[[], float]
Sleep = Callable[[float], None]


class DeployFailed(Exception):
    """A deploy stage failed; the message names the stage (RF-16)."""


@dataclass(frozen=True)
class DeployConfig:
    api_key: str
    service_id: str
    image_repo: str
    base_url: str
    timeout: float
    poll: float


def _api(
    client: httpx.Client, config: DeployConfig, stage: str, method: str, path: str, **kw: object
) -> dict[str, object]:
    try:
        response = client.request(
            method,
            f"{API}{path}",
            headers={"Authorization": f"Bearer {config.api_key}", "Accept": "application/json"},
            **kw,  # type: ignore[arg-type]
        )
    except httpx.HTTPError as exc:
        raise DeployFailed(f"{stage}: request failed ({type(exc).__name__})") from None
    if response.status_code >= 400:
        body = response.text[:ERROR_BODY_LIMIT].replace(config.api_key, "***")
        raise DeployFailed(f"{stage}: Render API returned {response.status_code}: {body}") from None
    data = response.json()
    return data if isinstance(data, dict) else {}


def deploy(
    client: httpx.Client, config: DeployConfig, sha: str, clock: Clock, sleep: Sleep
) -> None:
    if not FULL_SHA.fullmatch(sha):
        raise DeployFailed(f"input: not a full commit SHA ({sha})")
    started = clock()
    image = f"{config.image_repo}:{sha}"
    created = _api(
        client,
        config,
        "trigger",
        "POST",
        f"/services/{config.service_id}/deploys",
        json={"imageUrl": image},
    )
    deploy_id = created.get("id")
    if not isinstance(deploy_id, str):
        raise DeployFailed("trigger: Render returned no deploy id")
    print(f"deploy {deploy_id} triggered for {image}")

    while True:
        current = _api(
            client, config, "deploy", "GET", f"/services/{config.service_id}/deploys/{deploy_id}"
        )
        status = str(current.get("status"))
        state = classify_deploy(status)
        if state == "live":
            print(f"deploy {deploy_id} live after {clock() - started:.0f} s")
            break
        if state == "failed":
            raise DeployFailed(f"deploy: Render reported {status}")
        if clock() - started > config.timeout:
            raise DeployFailed(f"deploy: not live within {config.timeout:.0f} s (last {status})")
        sleep(config.poll)

    while True:
        try:
            if client.get(f"{config.base_url}/health").status_code == 200:
                print(f"/health 200 after {clock() - started:.0f} s")
                return
        except httpx.HTTPError:
            pass
        if clock() - started > config.timeout:
            raise DeployFailed(f"health: /health not 200 within {config.timeout:.0f} s")
        sleep(config.poll)


# -- gates (thin wrappers around tools.deploy_rules) -------------------------------------


def gate_auto(
    *,
    event: str,
    conclusion: str | None,
    head_branch: str | None,
    head_repository: str | None,
    head_sha: str,
    repository: str,
    master_head: str,
) -> Decision:
    run = RunEvent(event, conclusion, head_branch, head_repository, head_sha)
    return gate(run, repository, master_head)


def gate_manual(sha: str, runs_json: str, actor: str, owner: str) -> Decision:
    """`runs_json` is `gh api repos/{repo}/actions/workflows/ci.yml/runs?head_sha=...`."""
    runs = [
        CiRun(
            head_sha=str(run.get("head_sha")),
            event=str(run.get("event")),
            head_branch=run.get("head_branch"),
            conclusion=run.get("conclusion"),
        )
        for run in json.loads(runs_json).get("workflow_runs", [])
    ]
    return manual_gate(sha, runs, actor, owner)


def rollback_check(*, failing: str, target: str) -> bool:
    """Inputs are `git ls-tree --name-only <sha> migrations/versions/` listings (RF-16)."""
    return rollback_allowed(migration_files(failing), migration_files(target))


# -- CLI ----------------------------------------------------------------------------------


def _emit(decision: Decision) -> int:
    print(f"deploy={'true' if decision.deploy else 'false'} reason={decision.reason}")
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"deploy={'true' if decision.deploy else 'false'}\n")
            handle.write(f"reason={decision.reason}\n")
    return 0


def _config_from_env() -> DeployConfig:
    missing = [
        name
        for name in ("RENDER_API_KEY", "RENDER_SERVICE_ID", "IMAGE_REPO", "DEMO_BASE_URL")
        if not os.environ.get(name)
    ]
    if missing:
        raise SystemExit(f"missing environment variable(s): {', '.join(missing)}")
    return DeployConfig(
        api_key=os.environ["RENDER_API_KEY"],
        service_id=os.environ["RENDER_SERVICE_ID"],
        image_repo=os.environ["IMAGE_REPO"],
        base_url=os.environ["DEMO_BASE_URL"].rstrip("/"),
        timeout=float(os.environ.get("DEPLOY_LIVE_TIMEOUT_SECONDS", "600")),
        poll=float(os.environ.get("DEPLOY_POLL_SECONDS", "10")),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.render_deploy")
    sub = parser.add_subparsers(dest="command", required=True)
    auto = sub.add_parser("gate-auto")
    for name in ("event", "head-sha", "repository", "master-head"):
        auto.add_argument(f"--{name}", required=True)
    for name in ("conclusion", "head-branch", "head-repository"):
        auto.add_argument(f"--{name}")
    manual = sub.add_parser("gate-manual")
    for name in ("sha", "actor", "owner", "runs-file"):
        manual.add_argument(f"--{name}", required=True)
    rollback = sub.add_parser("rollback-check")
    rollback.add_argument("--failing-file", required=True)
    rollback.add_argument("--target-file", required=True)
    run = sub.add_parser("deploy")
    run.add_argument("--sha", required=True)
    args = parser.parse_args(argv)

    if args.command == "gate-auto":
        return _emit(
            gate_auto(
                event=args.event,
                conclusion=args.conclusion,
                head_branch=args.head_branch,
                head_repository=args.head_repository,
                head_sha=args.head_sha,
                repository=args.repository,
                master_head=args.master_head,
            )
        )
    if args.command == "gate-manual":
        runs = Path(args.runs_file).read_text(encoding="utf-8")
        return _emit(gate_manual(args.sha, runs, args.actor, args.owner))
    if args.command == "rollback-check":
        allowed = rollback_check(
            failing=Path(args.failing_file).read_text(encoding="utf-8"),
            target=Path(args.target_file).read_text(encoding="utf-8"),
        )
        print(
            "rollback allowed"
            if allowed
            else "rollback refused: the failing commit adds a migration"
        )
        return 0 if allowed else 1
    config = _config_from_env()
    try:
        with httpx.Client(timeout=30) as client:
            deploy(client, config, args.sha, time.monotonic, time.sleep)
    except DeployFailed as exc:
        print(f"deploy failed at {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
