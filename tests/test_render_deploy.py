"""The Render deploy CLI (spec 004 RF-13 to RF-17), against a mock transport."""

import json
from collections.abc import Callable

import httpx
import pytest

from tools.render_deploy import (
    DeployConfig,
    DeployFailed,
    deploy,
    gate_auto,
    gate_manual,
    rollback_check,
)

KEY = "rnd_SECRET_KEY_VALUE_123"
SERVICE = "srv-abc123"
SHA = "a" * 40
BASE = "https://demo.example.test"


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _config(**overrides: object) -> DeployConfig:
    values: dict[str, object] = {
        "api_key": KEY,
        "service_id": SERVICE,
        "image_repo": "ghcr.io/owner/service-monitoring-api",
        "base_url": BASE,
        "timeout": 600.0,
        "poll": 10.0,
        **overrides,
    }
    return DeployConfig(**values)  # type: ignore[arg-type]


def _render(
    statuses: list[str], health: list[int], calls: list[httpx.Request], clock: FakeClock
) -> Callable[[httpx.Request], httpx.Response]:
    status_iter = iter(statuses)
    health_iter = iter(health)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        clock.now += 1
        if request.url.host == "api.render.com":
            assert request.headers["authorization"] == f"Bearer {KEY}"
            if request.method == "POST":
                return httpx.Response(201, json={"id": "dep-1", "status": "created"})
            return httpx.Response(200, json={"id": "dep-1", "status": next(status_iter)})
        return httpx.Response(next(health_iter))

    return handler


class TestDeploy:
    def test_one_deploy_call_then_live_then_healthy(self) -> None:
        clock, calls = FakeClock(), list[httpx.Request]()
        handler = _render(
            ["build_in_progress", "update_in_progress", "live"], [503, 200], calls, clock
        )
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            deploy(client, _config(), SHA, clock, clock.sleep)
        post = calls[0]
        assert post.method == "POST"
        assert post.url.path == f"/v1/services/{SERVICE}/deploys"
        assert json.loads(post.content) == {
            "imageUrl": f"ghcr.io/owner/service-monitoring-api:{SHA}"
        }
        assert [c.url.path for c in calls[1:4]] == [f"/v1/services/{SERVICE}/deploys/dep-1"] * 3
        assert [str(c.url) for c in calls[4:]] == [f"{BASE}/health"] * 2

    def test_a_failed_deploy_status_fails_with_the_stage(self) -> None:
        clock, calls = FakeClock(), list[httpx.Request]()
        handler = _render(["build_in_progress", "update_failed"], [], calls, clock)
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(DeployFailed, match=r"^deploy: Render reported update_failed$"):
                deploy(client, _config(), SHA, clock, clock.sleep)

    def test_live_timeout(self) -> None:
        clock, calls = FakeClock(), list[httpx.Request]()
        handler = _render(["update_in_progress"] * 200, [], calls, clock)
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(DeployFailed, match=r"^deploy: not live within 600 s"):
                deploy(client, _config(), SHA, clock, clock.sleep)

    def test_health_timeout_shares_the_same_limit(self) -> None:
        clock, calls = FakeClock(), list[httpx.Request]()
        handler = _render(["live"], [503] * 200, calls, clock)
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(DeployFailed, match=r"^health: /health not 200 within 600 s"):
                deploy(client, _config(), SHA, clock, clock.sleep)

    def test_an_api_error_is_reported_without_headers_or_key(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401, json={"message": "unauthorized"}, headers={"x-echo": f"Bearer {KEY}"}
            )

        clock = FakeClock()
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(DeployFailed) as raised:
                deploy(client, _config(), SHA, clock, clock.sleep)
        message = str(raised.value)
        assert message == 'trigger: Render API returned 401: {"message":"unauthorized"}'
        assert KEY not in message and "Bearer" not in message

    def test_a_network_error_never_carries_the_key(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError(f"boom {request.headers['authorization']}")

        clock = FakeClock()
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(DeployFailed) as raised:
                deploy(client, _config(), SHA, clock, clock.sleep)
        assert str(raised.value) == "trigger: request failed (ConnectError)"
        assert raised.value.__cause__ is None and raised.value.__suppress_context__

    def test_the_sha_must_be_full(self) -> None:
        with pytest.raises(DeployFailed, match="not a full commit SHA"):
            deploy(httpx.Client(), _config(), "master", FakeClock(), FakeClock().sleep)


class TestGates:
    def test_auto_ok(self) -> None:
        decision = gate_auto(
            event="push",
            conclusion="success",
            head_branch="master",
            head_repository="owner/repo",
            head_sha=SHA,
            repository="owner/repo",
            master_head=SHA,
        )
        assert decision.deploy and decision.reason == "ok"

    def test_auto_superseded(self) -> None:
        decision = gate_auto(
            event="push",
            conclusion="success",
            head_branch="master",
            head_repository="owner/repo",
            head_sha=SHA,
            repository="owner/repo",
            master_head="b" * 40,
        )
        assert not decision.deploy and decision.reason.startswith("superseded")

    def test_manual_reads_the_github_runs_json(self) -> None:
        runs = json.dumps(
            {
                "workflow_runs": [
                    {
                        "head_sha": SHA,
                        "event": "push",
                        "head_branch": "master",
                        "conclusion": "success",
                    }
                ]
            }
        )
        assert gate_manual(SHA, runs, "owner", "owner").deploy
        assert not gate_manual(SHA, '{"workflow_runs": []}', "owner", "owner").deploy

    def test_rollback_check(self) -> None:
        live = "migrations/versions/1_a.py\nmigrations/versions/2_b.py\n"
        target = "migrations/versions/1_a.py\n"
        assert not rollback_check(failing=live, target=target)
        assert rollback_check(failing=target, target=live)
