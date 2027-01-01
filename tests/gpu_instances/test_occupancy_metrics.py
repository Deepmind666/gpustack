"""Check the cluster-client boundary without contacting a worker or a GPU."""

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from kubernetes_asyncio.client import ApiClient

from gpustack.gpu_instances import occupancy_metrics as metrics

_TARGET = dict(
    cluster_id=2,
    namespace="gpustack-user-12",
    name="demo",
    server_api_port=30080,
    cluster_registration_token="test-proxy-credential",
)
_META = {"namespace": _TARGET["namespace"], "name": _TARGET["name"]}


@pytest.mark.asyncio
async def test_reads_only_instance_gpu_cores_by_hardware_id(monkeypatch):
    payload = {
        "metadata": _META,
        "sample": {
            "timestamp": "2026-12-28T12:00:01Z",
            "accelerators": [
                {"id": "GPU-b", "coresUtilizationPercent": 0},
                {"id": "GPU-a", "coresUtilizationPercent": 75},
                {"id": "MIG-c", "memoryUtilizationPercent": 80},
                {"id": "GPU-d", "mode": "Sliced", "coresUtilizationPercent": 120},
            ],
        },
    }
    calls = []

    async def request(self, method, url, *, headers, **kwargs):
        calls.append((self, method, url, headers, kwargs))
        return SimpleNamespace(
            status=200,
            data=json.dumps(payload).encode(),
            getheader={"content-type": "application/json"}.get,
        )

    monkeypatch.setattr(ApiClient, "request", request)
    readings = await metrics.read_metrics(**_TARGET)
    assert readings == {
        "GPU-a": metrics.CardReading(75, None),
        "GPU-b": metrics.CardReading(0, None),
        "MIG-c": metrics.CardReading(None, None),
        "GPU-d": metrics.CardReading(120, None),
    }
    ((client, method, url, headers, kwargs),) = calls
    assert method == "GET"
    assert url == (
        "http://localhost:30080/v2/clusters/2/proxy/apis/worker.gpustack.ai/v1"
        "/namespaces/gpustack-user-12/instances/demo/metrics"
    )
    assert headers["authorization"] == "Bearer test-proxy-credential"
    assert kwargs["_request_timeout"] <= 0.8
    assert client.rest_client.pool_manager.closed


@pytest.mark.parametrize(
    "invalid",
    [
        {"namespace": "gpustack-team"},
        {"namespace": "gpustack-user-12/../other"},
        {"name": "wrong/log"},
        {"name": "wrong%2Flog"},
        {"name": "wrong?watch=1"},
        {"server_api_port": "30080/other"},
        {"cluster_id": "2/proxy"},
        {"cluster_registration_token": ""},
    ],
)
@pytest.mark.asyncio
async def test_rejects_invalid_target_before_opening_client(monkeypatch, invalid):
    factory = Mock()
    monkeypatch.setattr(metrics, "get_k8s_client", factory)
    assert await metrics.read_metrics(**(_TARGET | invalid)) == {}
    factory.assert_not_called()


@pytest.mark.parametrize(
    "metadata",
    [{"name": "other"}, {"namespace": "gpustack-user-13"}],
)
def test_rejects_mismatched_instance(metadata):
    payload = {
        "metadata": _META | metadata,
        "sample": {"accelerators": [{"id": "GPU-a", "coresUtilizationPercent": 92}]},
    }
    assert metrics._readings(payload, **_META) == {}


def test_ambiguous_and_invalid_cards_do_not_mask_valid_readings():
    devices = [
        {"id": str(i), "coresUtilizationPercent": value}
        for i, value in enumerate([False, 101, -1, "12", None, float("nan")])
    ]
    devices.extend(
        [
            {"id": "duplicate", "coresUtilizationPercent": 8},
            {"id": "duplicate", "coresUtilizationPercent": 9},
            {"id": "valid", "coresUtilizationPercent": 100},
            {"coresUtilizationPercent": 30},
            None,
        ]
    )
    readings = metrics._readings(
        {"metadata": _META, "sample": {"accelerators": devices}}, **_META
    )
    assert readings.pop("valid").utilization == 100
    assert len(readings) == 7
    assert all(reading.utilization is None for reading in readings.values())


@pytest.fixture
def fake_client(monkeypatch):
    client = AsyncMock()
    client.__aenter__.return_value = client
    monkeypatch.setattr(metrics, "get_k8s_client", Mock(return_value=client))
    monkeypatch.setattr(metrics, "_SLOTS", asyncio.Semaphore(1))
    return client


@pytest.mark.asyncio
async def test_proxy_failure_does_not_disclose_details(fake_client, caplog):
    fake_client.call_api.side_effect = RuntimeError("private response")
    with caplog.at_level(logging.DEBUG, logger=metrics.__name__):
        assert await metrics.read_metrics(**_TARGET) == {}
    assert "private response" not in caplog.text
    assert _TARGET["cluster_registration_token"] not in caplog.text
    fake_client.__aexit__.assert_awaited_once()


@pytest.mark.asyncio
async def test_timeout_covers_queue_and_request_and_releases_slot(
    monkeypatch, fake_client
):
    monkeypatch.setattr(metrics, "_TIMEOUT", 0.02)
    async with metrics._SLOTS:
        assert await metrics.read_metrics(**_TARGET) == {}
        fake_client.__aenter__.assert_not_awaited()
    fake_client.call_api.side_effect = _blocked_request
    assert await metrics.read_metrics(**_TARGET) == {}
    fake_client.__aexit__.assert_awaited_once()
    assert not metrics._SLOTS.locked()


async def _blocked_request(*args, **kwargs):
    await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_cancellation_propagates_and_closes_client(fake_client):
    started = asyncio.Event()

    async def request(*args, **kwargs):
        started.set()
        await _blocked_request()

    fake_client.call_api.side_effect = request
    task = asyncio.create_task(metrics.read_metrics(**_TARGET))
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    fake_client.__aexit__.assert_awaited_once()
    assert not metrics._SLOTS.locked()
