"""Read utilization of the accelerators assigned to one personal instance."""

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, Optional

from gpustack.gpu_instances.cluster_apis_util import get_k8s_client
from gpustack.gpu_instances.validation import validate_k8s_object_name

logger = logging.getLogger(__name__)

_TIMEOUT = 0.8
_SLOTS = asyncio.Semaphore(8)
_METRICS_PATH = (
    "/apis/worker.gpustack.ai/v1/namespaces/{namespace}/instances/{name}/metrics"
)


@dataclass(frozen=True)
class CardReading:
    utilization: Optional[float]
    # The operator expires old device snapshots itself. sample.timestamp belongs
    # to the kubelet's CPU/memory/storage sample, not to the GPU measurement.
    sampled_at: Optional[datetime] = None


def _readings(payload: dict, namespace: str, name: str) -> Dict[str, CardReading]:
    metadata = payload.get("metadata")
    if (
        not isinstance(metadata, dict)
        or metadata.get("namespace") != namespace
        or metadata.get("name") != name
    ):
        return {}

    sample = payload.get("sample")
    cards = sample.get("accelerators") if isinstance(sample, dict) else None
    if not isinstance(cards, list):
        return {}

    result = {}
    for card in cards:
        if not isinstance(card, dict):
            continue
        device_id = card.get("id")
        if not isinstance(device_id, str) or not device_id:
            continue
        # A slice can exceed its own quota. The smallest nonzero cap is 1%.
        maximum = 10000 if card.get("mode") == "Sliced" else 100
        value = card.get("coresUtilizationPercent")
        if (
            device_id in result
            or type(value) not in (int, float)
            or not 0 <= value <= maximum
        ):
            value = None
        result[device_id] = CardReading(value)
    return result


async def read_metrics(
    cluster_id: int,
    namespace: str,
    name: str,
    *,
    server_api_port: int,
    cluster_registration_token: str,
) -> Dict[str, CardReading]:
    """Read one authorized instance through the local cluster proxy.

    The caller verifies cluster access and derives the namespace from the owner.
    The timeout includes time in the queue so a slow cluster cannot build up
    overlapping batches of reads on a one-second polling interval.
    """
    if (
        type(cluster_id) is not int
        or cluster_id <= 0
        or type(server_api_port) is not int
        or not 1 <= server_api_port <= 65535
        or not cluster_registration_token
        or not isinstance(namespace, str)
        or not re.fullmatch(r"gpustack-user-[1-9][0-9]*", namespace)
    ):
        return {}

    try:
        validate_k8s_object_name(name)
        async with asyncio.timeout(_TIMEOUT), _SLOTS:
            async with get_k8s_client(
                server_api_port, cluster_id, cluster_registration_token
            ) as client:
                payload = await client.call_api(
                    _METRICS_PATH,
                    "GET",
                    path_params={"namespace": namespace, "name": name},
                    header_params={"Accept": "application/json"},
                    response_types_map={200: "object"},
                    auth_settings=["BearerToken"],
                    _return_http_data_only=True,
                    _request_timeout=_TIMEOUT,
                )
        return _readings(payload, namespace, name) if isinstance(payload, dict) else {}
    except Exception as exc:
        # Proxy exceptions may contain response bodies and request headers.
        logger.debug("Instance GPU metrics unavailable (%s)", type(exc).__name__)
        return {}
