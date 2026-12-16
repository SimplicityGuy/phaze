"""Receive a host-side inventory without exposing Docker to application containers."""

import hmac
from typing import TYPE_CHECKING, Annotated, cast

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
import structlog

from phaze.config import get_settings
from phaze.database import get_session
from phaze.models.deployment import Deployment
from phaze.runtime_config import effective_settings
from phaze.schemas.deployment import ContainerReport, DeploymentReport


if TYPE_CHECKING:
    from phaze.config import ControlSettings


logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/internal/deployments", tags=["deployment"])


async def require_report_token(request: Request) -> None:
    """Refuse a report unless it carries the dedicated reporter bearer (fail closed).

    An unset server token refuses every report, so a deployment that never configured one cannot be
    written to by anyone. Comparison is constant-time.
    """
    settings = cast("ControlSettings", effective_settings(get_settings()))
    secret = getattr(settings, "deployment_report_token", None)
    expected = secret.get_secret_value() if secret is not None else ""
    if not expected:
        logger.error("deployment_report_refused", reason="PHAZE_DEPLOYMENT_REPORT_TOKEN is not set; every report is refused")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="deployment reporting is not configured")
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not supplied or not hmac.compare_digest(supplied.strip().encode(), expected.encode()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid deployment report token", headers={"WWW-Authenticate": "Bearer"}
        )


def _role_and_lane(container: ContainerReport) -> tuple[str | None, str | None]:
    """Fixed Compose services imply a role; only `worker` needs a reported role."""
    if container.service == "api":
        return "api", None
    if container.service == "worker":
        role = container.role if container.role in {"control", "agent"} else None
        return role, container.lane if role == "agent" else None
    if container.service.startswith("worker-"):
        return "agent", container.service.removeprefix("worker-")
    return "agent", None


@router.post("", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(require_report_token)])
async def report_deployments(body: DeploymentReport, session: Annotated[AsyncSession, Depends(get_session)]) -> Response:
    """Replace one host's running inventory; absence from a new report removes a stopped container.

    Requires the dedicated ``PHAZE_DEPLOYMENT_REPORT_TOKEN`` bearer. The host reporter only sends
    allowlisted Phaze Compose services and never sends Docker environment or mount fields.
    """
    ids = {container.container_id for container in body.containers}
    await session.execute(delete(Deployment).where(Deployment.host == body.host, Deployment.container_id.not_in(ids)))
    for container in body.containers:
        role, lane = _role_and_lane(container)
        statement = insert(Deployment).values(
            container_id=container.container_id,
            host=body.host,
            service=container.service,
            role=role,
            lane=lane,
            app_version=container.app_version,
            image_ref=container.image_ref,
            image_digest=container.image_digest,
        )
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=[Deployment.container_id],
                set_={
                    "host": body.host,
                    "service": container.service,
                    "role": statement.excluded.role,
                    "lane": statement.excluded.lane,
                    "app_version": container.app_version,
                    "image_ref": container.image_ref,
                    "image_digest": container.image_digest,
                    "observed_at": statement.excluded.observed_at,
                },
            )
        )
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
