"""Read-only workspace readiness scoped to the authenticated principal."""

from fastapi import APIRouter, Response

from gpustack.api.exceptions import NotFoundException
from gpustack.gpu_instances.workspace_gate import Readiness, assess, require_personal
from gpustack.gpu_instances.workspaces import configured
from gpustack.routes.gpu_instances_helper import assert_cluster_gpu_service
from gpustack.schemas.clusters import Cluster
from gpustack.server.deps import SessionDep, TenantContextDep

router = APIRouter()


@router.get("/{cluster_id}/readiness", response_model=Readiness)
async def readiness(
    session: SessionDep, ctx: TenantContextDep, cluster_id: int, response: Response
):
    response.headers["Cache-Control"] = "private, no-store"
    require_personal(ctx, ctx.user.id, cluster_id)
    cluster = await Cluster.one_by_id(session, cluster_id)
    if not cluster or cluster.deleted_at:
        raise NotFoundException(message="Cluster not found")
    assert_cluster_gpu_service(cluster)
    policy = configured()
    if not policy or policy.cluster_id != cluster_id:
        return Readiness(
            cluster_id=cluster_id,
            enabled=False,
            mount_path=None,
            reason="not_configured",
        )
    status, _ = await assess(session, ctx.user.id, policy)
    return status
