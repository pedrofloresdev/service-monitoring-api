"""`GET /` for browsers and for everyone else (spec 006 RF-1 to RF-3, RF-5; plan §3)."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from app import main
from app.core import config as config_module
from app.services import demo_reset

BROWSER = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
KEYS = {"name", "version", "docs"}


@pytest.mark.parametrize("accept", [BROWSER, "text/html", "Text/HTML;charset=utf-8"])
def test_a_browser_is_redirected_to_the_docs(client: TestClient, accept: str) -> None:
    response = client.get("/", headers={"Accept": accept}, follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/docs"
    assert response.headers["vary"] == "Accept"
    assert response.content == b""


def test_the_query_string_is_not_carried_over(client: TestClient) -> None:
    response = client.get("/?x=1", headers={"Accept": BROWSER}, follow_redirects=False)
    assert response.status_code == 307 and response.headers["location"] == "/docs"


@pytest.mark.parametrize(
    "accept",
    [
        None,
        "*/*",
        "application/json",
        "text/html, application/json",
        "text/html;q=0.5, application/json;q=0.9",
        "image/png",
        "text/html;q=banana",
    ],
)
def test_everyone_else_gets_the_json(client: TestClient, accept: str | None) -> None:
    headers = {} if accept is None else {"Accept": accept}
    response = client.get("/", headers=headers, follow_redirects=False)
    assert response.status_code == 200
    assert response.headers["vary"] == "Accept"
    assert response.json() == {
        "name": "Service Monitoring API",
        "version": "1.0.0",
        "docs": "/docs",
    }


def test_two_accept_headers_are_read_together(client: TestClient) -> None:
    response = client.get(
        "/",
        headers=[("Accept", "application/json;q=0.1"), ("Accept", "text/html")],
        follow_redirects=False,
    )
    assert response.status_code == 307


@pytest.mark.parametrize("method", ["HEAD", "POST"])
def test_other_methods_answer_405_as_before(client: TestClient, method: str) -> None:
    response = client.request(method, "/", headers={"Accept": BROWSER})
    assert response.status_code == 405 and response.headers["allow"] == "GET"


def test_docs_path_matches_the_app() -> None:
    assert main.app.docs_url == main.DOCS_PATH == "/docs"


class TestDemoMode:
    NOW = datetime(2026, 11, 28, 15, 0, tzinfo=UTC)

    def _demo(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class FakeCoordinator:
            def notice(self, now: datetime) -> dict[str, str]:
                return {"demo_notice": "Demo data resets every 24 hours.", "next_reset_at": "x"}

        monkeypatch.setattr(config_module.settings, "DEMO_MODE", "true")
        monkeypatch.setattr(demo_reset, "coordinator", FakeCoordinator())

    def test_a_browser_is_redirected(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._demo(monkeypatch)
        response = client.get("/", headers={"Accept": BROWSER}, follow_redirects=False)
        assert response.status_code == 307 and response.headers["location"] == "/docs"

    def test_other_clients_get_the_notice(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._demo(monkeypatch)
        response = client.get("/", headers={"Accept": "*/*"}, follow_redirects=False)
        assert response.status_code == 200 and response.headers["vary"] == "Accept"
        assert set(response.json()) == KEYS | {"demo_notice", "next_reset_at"}
