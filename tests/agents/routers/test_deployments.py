"""Host inventory remains per-container and visible through the Agents refresh."""

from datetime import UTC, datetime, timedelta

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from phaze.config import ControlSettings
from phaze.database import get_session
from phaze.models.deployment import Deployment
from phaze.routers import admin_agents, deployments


_API_ID = "a" * 64
_WORKER_ID = "b" * 64
_ANALYZE_ID = "c" * 64
_META_ID = "d" * 64
_CLOUD_ID = "f" * 64
_DIGEST = "sha256:" + "e" * 64
_TOKEN = "reporter-token-for-tests"
_AUTH = {"Authorization": f"Bearer {_TOKEN}"}


def _pin_token(monkeypatch: pytest.MonkeyPatch, token: str | None) -> None:
    """Pin the router's settings to a ControlSettings with (or without) the reporter token."""
    settings = ControlSettings.model_construct(deployment_report_token=SecretStr(token) if token is not None else None)
    monkeypatch.setattr("phaze.routers.deployments.get_settings", lambda: settings)


@pytest.fixture(autouse=True)
def _reporter_token(monkeypatch: pytest.MonkeyPatch) -> None:
    _pin_token(monkeypatch, _TOKEN)


def _app(session: AsyncSession) -> FastAPI:
    app = FastAPI()
    app.include_router(deployments.router)
    app.include_router(admin_agents.router)
    app.dependency_overrides[get_session] = lambda: session
    return app


@pytest.mark.asyncio
async def test_mixed_versions_and_unknown_metadata_survive_refresh(session: AsyncSession) -> None:
    """Each lane has its own immutable identity and older report shapes remain accepted."""
    async with AsyncClient(transport=ASGITransport(app=_app(session)), base_url="http://test") as client:
        first = await client.post(
            "/api/internal/deployments",
            headers=_AUTH,
            json={
                "host": "host-prod",
                "containers": [
                    {"container_id": _API_ID, "service": "api", "app_version": "2026.9.7", "image_ref": "phaze:current", "image_digest": _DIGEST},
                    {"container_id": _WORKER_ID, "service": "worker", "role": "control", "app_version": "2026.9.7"},
                    {"container_id": _ANALYZE_ID, "service": "worker-analyze", "app_version": "2026.9.6", "future_field": "ignored"},
                    {"container_id": _META_ID, "service": "worker-meta", "app_version": "2026.9.7", "image_digest": _DIGEST},
                    {"container_id": _CLOUD_ID, "service": "worker", "role": "agent", "lane": "analyze", "app_version": "2026.9.6"},
                ],
            },
        )
        assert first.status_code == 204
        rows = (await session.execute(select(Deployment).order_by(Deployment.container_id))).scalars().all()
        assert len(rows) == 5
        assert {row.app_version for row in rows} == {"2026.9.6", "2026.9.7"}
        assert next(row for row in rows if row.container_id == _ANALYZE_ID).lane == "analyze"
        assert next(row for row in rows if row.container_id == _ANALYZE_ID).role == "agent"
        assert next(row for row in rows if row.container_id == _CLOUD_ID).role == "agent"
        assert next(row for row in rows if row.container_id == _WORKER_ID).role == "control"
        assert next(row for row in rows if row.container_id == _WORKER_ID).image_digest is None

        html = (await client.get("/admin/agents/_table")).text
        assert "Deployments" in html
        assert "host-prod" in html
        assert "2026.9.6" in html
        assert "Unknown" in html
        assert _DIGEST in html
        assert "Current" in html
        assert "control" in html
        assert "agent · analyze" in html

        await session.execute(
            Deployment.__table__.update().where(Deployment.host == "host-prod").values(observed_at=datetime.now(UTC) - timedelta(minutes=3))
        )
        await session.commit()
        session.expire_all()
        stale_html = (await client.get("/admin/agents/_table")).text
        assert "Stale" in stale_html


@pytest.mark.asyncio
async def test_snapshot_removes_only_stopped_containers_on_reporting_host(session: AsyncSession) -> None:
    """A new report removes a stopped lane, without touching another host's containers."""
    async with AsyncClient(transport=ASGITransport(app=_app(session)), base_url="http://test") as client:
        for host, container_id in (("host-prod", _API_ID), ("host-store", _ANALYZE_ID)):
            assert (
                await client.post(
                    "/api/internal/deployments", headers=_AUTH, json={"host": host, "containers": [{"container_id": container_id, "service": "api"}]}
                )
            ).status_code == 204
        assert (await client.post("/api/internal/deployments", headers=_AUTH, json={"host": "host-prod", "containers": []})).status_code == 204
        rows = (await session.execute(select(Deployment))).scalars().all()
        assert [row.container_id for row in rows] == [_ANALYZE_ID]


@pytest.mark.asyncio
async def test_inventory_rejects_unbounded_and_non_phaze_data(session: AsyncSession) -> None:
    """Host reports cannot smuggle archive paths, credentials, or foreign services."""
    async with AsyncClient(transport=ASGITransport(app=_app(session)), base_url="http://test") as client:
        for report in (
            {"host": "../../archive", "containers": []},
            {"host": "host-prod", "containers": [{"container_id": _API_ID, "service": "postgres"}]},
            {"host": "host-prod", "containers": [{"container_id": _API_ID, "service": "api", "image_ref": "user:password@registry/phaze:tag"}]},
        ):
            assert (await client.post("/api/internal/deployments", headers=_AUTH, json=report)).status_code == 422


_REPORT = {"host": "host-prod", "containers": [{"container_id": _API_ID, "service": "api"}]}


async def _rows(session: AsyncSession) -> list[Deployment]:
    return list((await session.execute(select(Deployment))).scalars().all())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="no-token"),
        pytest.param({"Authorization": "Bearer wrong-token"}, id="wrong-token"),
        pytest.param({"Authorization": f"Basic {_TOKEN}"}, id="wrong-scheme"),
        pytest.param({"Authorization": "Bearer "}, id="empty-bearer"),
    ],
)
async def test_report_without_the_right_token_is_refused_and_writes_nothing(session: AsyncSession, headers: dict[str, str]) -> None:
    """A missing or wrong reporter token gets 401 and the inventory is untouched."""
    async with AsyncClient(transport=ASGITransport(app=_app(session)), base_url="http://test") as client:
        response = await client.post("/api/internal/deployments", headers=headers, json=_REPORT)
    assert response.status_code == 401
    assert await _rows(session) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("unset", [None, ""], ids=["unset", "empty"])
async def test_unset_server_token_refuses_every_report_even_a_matching_empty_one(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, unset: str | None
) -> None:
    """Fail closed: with no server token configured nothing is accepted, including a bearer built from nothing."""
    _pin_token(monkeypatch, unset)
    async with AsyncClient(transport=ASGITransport(app=_app(session)), base_url="http://test") as client:
        for headers in ({}, _AUTH, {"Authorization": "Bearer "}):
            assert (await client.post("/api/internal/deployments", headers=headers, json=_REPORT)).status_code == 401
    assert await _rows(session) == []


@pytest.mark.asyncio
async def test_right_token_writes_the_inventory(session: AsyncSession) -> None:
    """The dedicated bearer is accepted and the inventory is written."""
    async with AsyncClient(transport=ASGITransport(app=_app(session)), base_url="http://test") as client:
        response = await client.post("/api/internal/deployments", headers=_AUTH, json=_REPORT)
    assert response.status_code == 204
    assert [row.container_id for row in await _rows(session)] == [_API_ID]
