"""Tests for the gate on background work started by devices-websocket frames."""

from __future__ import annotations

import asyncio
import time
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import aiohttp
import orjson
import pytest

from uiprotect import ProtectApiClient
from uiprotect._task_map import TaskMap
from uiprotect.data import PublicBootstrap, PublicCamera, PublicSensor, RTSPSStreams
from uiprotect.data.public_devices import Siren
from uiprotect.data.types import DeviceState
from uiprotect.websocket import WebsocketState

from . import test_public_devices_models as models
from .test_api_public import _mock_update_public_endpoints

if TYPE_CHECKING:
    from collections.abc import Callable

CAMERA_ID = models.CAMERA_PAYLOAD["id"]
SIREN_ID = models.SIREN_PAYLOAD["id"]
SENSOR_ID = models.SENSOR_PAYLOAD["id"]
LIGHT_ID = models.LIGHT_PAYLOAD["id"]
STREAMS = RTSPSStreams(high="rtsps://example.com/high")

KINDS = ["rtsps", "siren", "sensor", "device"]
STOPS = [
    "disconnect",
    "close_session",
    "close_public_api_session",
    "async_disconnect_ws",
]


@pytest.fixture(autouse=True)
def _no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("uiprotect.api.SENSOR_FETCH_RETRY_DELAYS", (0.0, 0.0, 0.0))
    monkeypatch.setattr("uiprotect.api.RTSPS_PRIME_RETRIES", 0)


@dataclass
class _Mocks:
    rtsps: AsyncMock
    sensor: AsyncMock
    device: AsyncMock


def _payload(base: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {**deepcopy(base), **changes}


def _client() -> tuple[ProtectApiClient, _Mocks]:
    client = ProtectApiClient.public_only("127.0.0.1", 0, api_key="test_key")
    client._public_bootstrap = PublicBootstrap()
    gate = asyncio.Event()

    async def _block(*args: Any, **kwargs: Any) -> Any:
        await gate.wait()

    mocks = _Mocks(
        rtsps=AsyncMock(side_effect=_block),
        sensor=AsyncMock(side_effect=_block),
        device=AsyncMock(side_effect=_block),
    )
    client.get_camera_rtsps_streams = mocks.rtsps  # type: ignore[method-assign]
    client.get_sensor_public = mocks.sensor  # type: ignore[method-assign]
    client.api_request_obj = mocks.device  # type: ignore[method-assign]
    return client, mocks


def _snapshot(client: ProtectApiClient) -> dict[str, Any]:
    """Endpoints listing an offline camera and sensor and an idle siren."""
    sensor = _payload(models.SENSOR_PAYLOAD, state="DISCONNECTED")
    sensor.pop("featureFlags", None)
    camera = _payload(models.CAMERA_PAYLOAD, state="DISCONNECTED")
    return {
        "get_cameras_public": AsyncMock(
            return_value=[PublicCamera.from_unifi_dict(api=client, **camera)]
        ),
        "get_sirens_public": AsyncMock(
            return_value=[
                Siren.from_unifi_dict(api=client, **deepcopy(models.SIREN_PAYLOAD))
            ]
        ),
        "get_sensors_public": AsyncMock(
            return_value=[PublicSensor.from_unifi_dict(api=client, **sensor)]
        ),
    }


def _seed(client: ProtectApiClient) -> None:
    pb = client.public_bootstrap
    for get, store in (
        ("get_cameras_public", pb.cameras),
        ("get_sirens_public", pb.sirens),
        ("get_sensors_public", pb.sensors),
    ):
        for device in _snapshot(client)[get].return_value:
            store[device.id] = device


def _frame(client: ProtectApiClient, kind: str) -> None:
    if kind == "rtsps":
        item = {"id": CAMERA_ID, "modelKey": "camera", "state": "CONNECTED"}
    elif kind == "siren":
        item = {
            "id": SIREN_ID,
            "modelKey": "siren",
            "sirenStatus": {
                "isActive": True,
                "activatedAt": int(time.time() * 1000),
                "duration": 30000,
            },
        }
    elif kind == "sensor":
        item = {"id": SENSOR_ID, "modelKey": "sensor", "state": "CONNECTED"}
    else:
        item = {"id": LIGHT_ID, "modelKey": "light", "state": "CONNECTED"}
    msg = Mock()
    msg.type = aiohttp.WSMsgType.TEXT
    msg.data = orjson.dumps({"type": "update", "item": item})
    client._process_devices_ws_message(msg)


def _tasks(client: ProtectApiClient, kind: str) -> TaskMap:
    return {
        "rtsps": client._rtsps_refresh_tasks,
        "siren": client._siren_off_tasks,
        "sensor": client._sensor_fetch_tasks,
        "device": client._device_fetch_tasks,
    }[kind]


def _started(mocks: _Mocks, kind: str) -> bool:
    if kind == "siren":
        raise AssertionError("a siren timer makes no request")
    return bool(getattr(mocks, kind).await_count)


def _assert_cached(client: ProtectApiClient, kind: str) -> None:
    pb = client.public_bootstrap
    if kind == "rtsps":
        assert pb.cameras[CAMERA_ID].state is DeviceState.CONNECTED
    elif kind == "siren":
        assert pb.sirens[SIREN_ID].siren_status.is_active is True
    elif kind == "sensor":
        assert pb.sensors[SENSOR_ID].state is DeviceState.CONNECTED
    else:
        assert LIGHT_ID not in pb.lights


async def _tick() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def _stop(client: ProtectApiClient, stop: str) -> None:
    if stop == "disconnect":
        client._on_devices_websocket_state_change(WebsocketState.DISCONNECTED)
    else:
        await getattr(client, stop)()


async def _replay_frame(
    client: ProtectApiClient, kind: str, between: Callable[[], Any]
) -> None:
    """Buffer ``kind``'s frame during ``update_public``, run ``between``, finish."""
    nvr = asyncio.Event()
    _mock_update_public_endpoints(client, **_snapshot(client))
    nvr_value = client.get_nvr_public.return_value  # type: ignore[attr-defined]

    async def _get_nvr() -> Any:
        await nvr.wait()
        return nvr_value

    client.get_nvr_public = AsyncMock(side_effect=_get_nvr)  # type: ignore[method-assign]
    # The stream requests ``update_public`` makes itself are not frame work.
    client._prime_rtsps_streams = AsyncMock()  # type: ignore[method-assign]
    refresh = asyncio.create_task(client.update_public())
    await _tick()
    _frame(client, kind)
    assert client._prime_ws_buffer
    await between()
    nvr.set()
    await refresh
    await _tick()


@pytest.mark.asyncio()
@pytest.mark.parametrize("stop", STOPS)
@pytest.mark.parametrize("kind", KINDS)
async def test_replayed_frame_starts_nothing_after_stop(kind: str, stop: str) -> None:
    """A frame replayed after a disconnect or close is cached but starts no task."""
    client, mocks = _client()

    await _replay_frame(client, kind, lambda: _stop(client, stop))

    _assert_cached(client, kind)
    assert _tasks(client, kind) == {}
    if kind != "siren":
        assert not _started(mocks, kind)
    assert client._public_api_session is None
    await client.close_session()


@pytest.mark.asyncio()
@pytest.mark.parametrize("kind", KINDS)
async def test_replayed_frame_starts_task_after_reconnect(kind: str) -> None:
    """A disconnect followed by a reconnect lets a replayed frame start its task."""
    client, mocks = _client()

    async def _flap() -> None:
        client._on_devices_websocket_state_change(WebsocketState.DISCONNECTED)
        client._on_devices_websocket_state_change(WebsocketState.CONNECTED)

    await _replay_frame(client, kind, _flap)

    _assert_cached(client, kind)
    if kind == "siren":
        assert SIREN_ID in client._siren_off_tasks
    else:
        assert _started(mocks, kind)
    await client.close_session()


@pytest.mark.asyncio()
@pytest.mark.parametrize("kind", KINDS)
async def test_replayed_frame_starts_task(kind: str) -> None:
    """Without a disconnect or close a replayed frame starts its task."""
    client, mocks = _client()

    async def _nothing() -> None:
        return None

    await _replay_frame(client, kind, _nothing)

    _assert_cached(client, kind)
    if kind == "siren":
        assert SIREN_ID in client._siren_off_tasks
    else:
        assert _started(mocks, kind)
    await client.close_session()


def _start_all(client: ProtectApiClient) -> dict[str, asyncio.Task[None]]:
    _seed(client)
    for kind in KINDS:
        _frame(client, kind)
    return {kind: _tasks(client, kind)[_id] for kind, _id in _IDS.items()}


_IDS = {"rtsps": CAMERA_ID, "siren": SIREN_ID, "sensor": SENSOR_ID, "device": LIGHT_ID}


@pytest.mark.asyncio()
@pytest.mark.parametrize("stop", STOPS[1:])
async def test_close_cancels_every_kind(stop: str) -> None:
    """Each way to close cancels the running tasks of all four kinds."""
    client, _mocks = _client()
    tasks = _start_all(client)
    await _tick()

    await _stop(client, stop)

    for kind, task in tasks.items():
        assert task.cancelled(), kind
        assert _tasks(client, kind) == {}
    assert client._sensor_fetch_states == {}


@pytest.mark.asyncio()
async def test_disconnect_keeps_running_sensor_fetch_and_stream_request() -> None:
    """A disconnect cancels siren timers and device fetches, not the rest."""
    client, _mocks = _client()
    tasks = _start_all(client)
    await _tick()

    client._on_devices_websocket_state_change(WebsocketState.DISCONNECTED)
    await _tick()

    assert tasks["siren"].cancelled()
    assert tasks["device"].cancelled()
    assert not tasks["sensor"].done()
    assert not tasks["rtsps"].done()
    await client.close_session()


def test_start_without_running_loop_starts_nothing() -> None:
    """Outside a running loop ``start`` returns ``None`` and records nothing."""
    tasks = TaskMap(lambda: True)
    func = AsyncMock()

    assert tasks.start("dev1", func) is None
    assert tasks == {}
    func.assert_not_called()


@pytest.mark.asyncio()
async def test_start_replaces_and_cancels_existing_task() -> None:
    """Starting a task for a device with one running cancels the old one."""
    tasks = TaskMap(lambda: True)
    gate = asyncio.Event()

    first = tasks.start("dev1", gate.wait)
    second = tasks.start("dev1", gate.wait)
    await asyncio.sleep(0)

    assert first is not None and first.cancelled()
    assert tasks == {"dev1": second}
    tasks.cancel_all()
