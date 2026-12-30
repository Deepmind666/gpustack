"""Read whole-card utilization from explicitly trusted Worker exporters."""

import asyncio
import logging
import os
from ipaddress import IPv4Address
from typing import Dict

import httpx
from prometheus_client.parser import text_string_to_metric_families

from gpustack.utils.name import metric_name
from gpustack.utils.url_security import (
    disallowed_ip_reason,
    make_ssrf_request_hook,
    validate_http_url,
)

logger = logging.getLogger(__name__)

_TIMEOUT = 0.8
_MAX_BYTES = 2 * 1024 * 1024
_UTILIZATION = metric_name("worker_node_gpu_utilization_rate")
_CHECK_REQUEST = make_ssrf_request_hook(block_loopback=True, block_reserved=True)


def trusted_exporter(ip: str, port: int) -> bool:
    """Allow only literal IPv4 endpoints pinned by the server administrator."""
    if not isinstance(ip, str) or type(port) is not int or not 1 <= port <= 65535:
        return False
    try:
        address = IPv4Address(ip)
    except ValueError:
        return False
    if address.packed[0] == 0 or disallowed_ip_reason(
        ip, block_loopback=True, block_reserved=True
    ):
        return False
    allowed = os.environ.get("GPUSTACK_OCCUPANCY_EXPORTERS", "")
    return any(item.strip() == f"{address}:{port}" for item in allowed.split(","))


def _utilization(text: str, worker_id: int) -> Dict[int, float]:
    # Worker labels gpu_index by position in its device inventory. A whole
    # card has exactly one reading at that position and chip index zero.
    lines = (line for line in text.splitlines() if line.startswith(_UTILIZATION + "{"))
    readings = {}
    seen = set()
    for family in text_string_to_metric_families("\n".join(lines)):
        for sample in family.samples:
            labels = sample.labels
            if sample.name != _UTILIZATION or labels.get("worker_id") != str(worker_id):
                continue
            slot = labels.get("gpu_index", "")
            if not slot.isascii() or not slot.isdecimal():
                continue
            index = int(slot)
            if index in seen:
                readings.pop(index, None)
                continue
            seen.add(index)
            if labels.get("gpu_chip_index") == "0" and 0 <= sample.value <= 100:
                readings[index] = float(sample.value)
    return readings


async def read_worker(worker_id: int, ip: str, port: int) -> Dict[int, float]:
    """Fetch one live scrape without credentials, proxy settings or redirects."""
    if not trusted_exporter(ip, port):
        return {}
    url = f"http://{ip}:{port}/metrics"
    try:
        validate_http_url(url, allow_query=False, allow_fragment=False)
        async with (
            asyncio.timeout(_TIMEOUT),
            httpx.AsyncClient(
                timeout=_TIMEOUT,
                trust_env=False,
                follow_redirects=False,
                event_hooks={"request": [_CHECK_REQUEST]},
                headers={"Accept-Encoding": "identity"},
            ) as client,
        ):
            async with client.stream("GET", url) as response:
                if (
                    response.status_code != 200
                    or response.headers.get("content-encoding", "identity")
                    != "identity"
                ):
                    return {}
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > _MAX_BYTES:
                        return {}
                    body.extend(chunk)
        return _utilization(body.decode("utf-8"), worker_id)
    except Exception as exc:
        # Transport and parser errors may include exporter content or addresses.
        logger.debug("Worker GPU metrics unavailable (%s)", type(exc).__name__)
        return {}
