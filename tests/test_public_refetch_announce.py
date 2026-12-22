"""``update_public`` announces a refresh before the RTSPS streams load."""

from __future__ import annotations

import asyncio
import time
from copy import deepcopy
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from uiprotect.data import PublicCamera, PublicChime, PublicLight, Siren
from uiprotect.data.types import ModelType
from uiprotect.data.websocket import WSAction, WSSubscriptionMessage
from uiprotect.exceptions import NvrError

from .test_public_refetch_merge import (
    CAMERA_ID,
    CAMERA_PAYLOAD,
    CHIME_PAYLOAD,
    LIGHT_PAYLOAD,
    SIREN_PAYLOAD,
    STREAMS,
    _build,
    _capture,
    _frame,
    _prime,
    _refetch,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from uiprotect import ProtectApiClient
    from uiprotect.devices import ProtectDeviceChange

SIREN_ID = SIREN_PAYLOAD["id"]


@pytest.fixture(autouse=True)
def _no_stream_retries(protect_client: ProtectApiClient) -> Iterator[None]:
    protect_client.get_camera_rtsps_streams = AsyncMock(return_value=STREAMS)  # type: ignore[method-assign]
    with patch("uiprotect.api.RTSPS_PRIME_RETRIES", 0):
        yield


def _camera(client: ProtectApiClient, camera_id: str, **fields: Any) -> PublicCamera:
    payload = {**deepcopy(CAMERA_PAYLOAD), "id": camera_id, **fields}
    return PublicCamera.from_unifi_dict(api=client, **payload)


def _rtsps_update(camera_id: str) -> dict[str, Any]:
    return {
        "modelKey": "camera",
        "id": camera_id,
        "rtsps_streams": STREAMS.unifi_dict(),
    }


def _frames(captured: list[WSSubscriptionMessage]) -> list[tuple[WSAction, str]]:
    return [(msg.action, msg.new_update_id) for msg in captured]


def _streams_by_id(
    handlers: dict[str, Callable[[], Awaitable[Any]]],
) -> AsyncMock:
    async def fetch(camera_id: str) -> Any:
        return await handlers[camera_id]()

    return AsyncMock(side_effect=fetch)


async def _until(condition: Callable[[], bool]) -> None:
    for _ in range(100):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never met")


@pytest.mark.asyncio()
async def test_slow_camera_does_not_hold_back_the_refresh(
    protect_client: ProtectApiClient,
) -> None:
    """Every other frame, a fast camera's ``add`` included, precedes a slow one."""
    client = protect_client
    await _prime(
        client,
        get_sirens_public=[_build(client, Siren, SIREN_PAYLOAD)],
        get_chimes_public=[_build(client, PublicChime, CHIME_PAYLOAD)],
    )
    release = asyncio.Event()

    async def slow() -> Any:
        await release.wait()
        return STREAMS

    async def fast() -> Any:
        return STREAMS

    client.get_camera_rtsps_streams = _streams_by_id({"slow": slow, "fast": fast})  # type: ignore[method-assign]
    _refetch(
        client,
        "get_sirens_public",
        [_build(client, Siren, {**SIREN_PAYLOAD, "volume": 10})],
    )
    _refetch(client, "get_chimes_public", [])
    _refetch(client, "get_lights_public", [_build(client, PublicLight, LIGHT_PAYLOAD)])
    _refetch(
        client, "get_cameras_public", [_camera(client, "slow"), _camera(client, "fast")]
    )
    captured = _capture(client)

    task = asyncio.create_task(client.update_public())
    await _until(lambda: len(captured) == 4)

    assert not task.done()
    assert _frames(captured) == [
        (WSAction.ADD, LIGHT_PAYLOAD["id"]),
        (WSAction.REMOVE, CHIME_PAYLOAD["id"]),
        (WSAction.UPDATE, SIREN_ID),
        (WSAction.ADD, "fast"),
    ]
    assert captured[3].new_obj.rtsps_streams is STREAMS

    release.set()
    await task

    assert _frames(captured)[4:] == [(WSAction.ADD, "slow")]
    assert captured[4].new_obj.rtsps_streams is STREAMS


@pytest.mark.asyncio()
async def test_cancel_from_subscriber_still_announces_and_next_refresh_streams(
    protect_client: ProtectApiClient,
) -> None:
    """Cancelled from a callback: held ``add``s go out and streams follow later."""
    client = protect_client
    await _prime(client, get_sirens_public=[_build(client, Siren, SIREN_PAYLOAD)])
    _refetch(
        client,
        "get_sirens_public",
        [_build(client, Siren, {**SIREN_PAYLOAD, "volume": 10})],
    )
    _refetch(
        client,
        "get_cameras_public",
        [_camera(client, "cam-a"), _camera(client, "cam-b")],
    )
    captured: list[WSSubscriptionMessage] = []
    task: asyncio.Task[Any] | None = None

    def on_message(msg: WSSubscriptionMessage) -> None:
        captured.append(msg)
        if msg.action is WSAction.UPDATE and msg.new_update_id == SIREN_ID:
            assert task is not None
            task.cancel()

    client.subscribe_devices_websocket(on_message)
    task = asyncio.create_task(client.update_public())
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _frames(captured) == [
        (WSAction.UPDATE, SIREN_ID),
        (WSAction.ADD, "cam-a"),
        (WSAction.ADD, "cam-b"),
    ]
    assert all(msg.new_obj.rtsps_streams is None for msg in captured[1:])

    captured.clear()
    await client.update_public()

    assert [msg.changed_data for msg in captured] == [
        _rtsps_update("cam-a"),
        _rtsps_update("cam-b"),
    ]


@pytest.mark.asyncio()
async def test_cancel_while_streams_queue_announces_every_camera(
    protect_client: ProtectApiClient,
) -> None:
    """Cancelled mid-prime with cameras queued on the semaphore, none is lost."""
    client = protect_client
    await _prime(client, get_sirens_public=[_build(client, Siren, SIREN_PAYLOAD)])
    started: list[str] = []

    async def hang(camera_id: str) -> Any:
        started.append(camera_id)
        await asyncio.Event().wait()

    ids = [f"cam-{i}" for i in range(4)]
    client.get_camera_rtsps_streams = AsyncMock(side_effect=hang)  # type: ignore[method-assign]
    _refetch(
        client,
        "get_sirens_public",
        [_build(client, Siren, {**SIREN_PAYLOAD, "volume": 10})],
    )
    _refetch(client, "get_cameras_public", [_camera(client, i) for i in ids])
    captured = _capture(client)

    with patch("uiprotect.api.RTSPS_PRIME_CONCURRENCY", 2):
        task = asyncio.create_task(client.update_public())
        await _until(lambda: len(started) == 2)
        assert _frames(captured) == [(WSAction.UPDATE, SIREN_ID)]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert sorted(_frames(captured)[1:]) == [(WSAction.ADD, i) for i in ids]
    assert len(started) == 2

    client.get_camera_rtsps_streams = AsyncMock(return_value=STREAMS)  # type: ignore[method-assign]
    captured.clear()
    await client.update_public()

    assert [msg.changed_data for msg in captured] == [_rtsps_update(i) for i in ids]


@pytest.mark.asyncio()
async def test_failed_stream_request_still_adds_the_camera(
    protect_client: ProtectApiClient,
) -> None:
    """A new camera whose streams cannot load is added without them."""
    client = protect_client
    await _prime(client)
    client.get_camera_rtsps_streams = AsyncMock(side_effect=NvrError("down"))  # type: ignore[method-assign]
    _refetch(client, "get_cameras_public", [_camera(client, CAMERA_ID)])
    captured = _capture(client)

    await client.update_public()

    assert _frames(captured) == [(WSAction.ADD, CAMERA_ID)]
    assert captured[0].new_obj.rtsps_streams is None


@pytest.mark.asyncio()
async def test_camera_removed_while_streams_load_is_not_added(
    protect_client: ProtectApiClient,
) -> None:
    """A held ``add`` is dropped once a frame removed the camera."""
    client = protect_client
    await _prime(client)

    async def removed() -> Any:
        _frame(client, "remove", {"id": CAMERA_ID, "modelKey": "camera"})
        return STREAMS

    client.get_camera_rtsps_streams = _streams_by_id({CAMERA_ID: removed})  # type: ignore[method-assign]
    _refetch(client, "get_cameras_public", [_camera(client, CAMERA_ID)])
    captured = _capture(client)

    await client.update_public()

    assert CAMERA_ID not in client.public_bootstrap.cameras
    assert _frames(captured) == [(WSAction.REMOVE, CAMERA_ID)]


@pytest.mark.asyncio()
@pytest.mark.parametrize("loads", [True, False])
async def test_wire_add_while_streams_load(
    protect_client: ProtectApiClient, loads: bool
) -> None:
    """A wire ``add`` replaces the held one; loaded streams get their own update."""
    client = protect_client
    await _prime(client)

    async def added() -> Any:
        _frame(client, "add", deepcopy(CAMERA_PAYLOAD))
        if not loads:
            raise NvrError("down")
        return STREAMS

    client.get_camera_rtsps_streams = _streams_by_id({CAMERA_ID: added})  # type: ignore[method-assign]
    _refetch(client, "get_cameras_public", [_camera(client, CAMERA_ID)])
    captured = _capture(client)

    await client.update_public()

    expected = [(WSAction.ADD, CAMERA_ID)]
    if loads:
        expected.append((WSAction.UPDATE, CAMERA_ID))
        assert captured[1].changed_data == _rtsps_update(CAMERA_ID)
    assert _frames(captured) == expected


@pytest.mark.asyncio()
@pytest.mark.parametrize("refresh_first", [True, False])
async def test_camera_removed_and_added_again_gets_one_streams_update(
    protect_client: ProtectApiClient, refresh_first: bool
) -> None:
    """Whoever writes the streams first, exactly one update announces them."""
    client = protect_client
    await _prime(client, get_cameras_public=[_camera(client, CAMERA_ID)])
    calls = 0

    async def fetch(_camera_id: str) -> Any:
        nonlocal calls
        calls += 1
        # The ``add`` frame's background refresh asks first.
        if (calls == 1) != refresh_first:
            await asyncio.sleep(0.01)
        return STREAMS

    async def cameras() -> list[PublicCamera]:
        _frame(client, "remove", {"id": CAMERA_ID, "modelKey": "camera"})
        _frame(client, "add", deepcopy(CAMERA_PAYLOAD))
        return [_camera(client, CAMERA_ID)]

    client.get_camera_rtsps_streams = AsyncMock(side_effect=fetch)  # type: ignore[method-assign]
    client.get_cameras_public = AsyncMock(side_effect=cameras)  # type: ignore[method-assign]
    captured = _capture(client)

    await client.update_public()
    await asyncio.gather(*client._rtsps_refresh_tasks.values())

    assert calls == 2
    assert _frames(captured) == [
        (WSAction.REMOVE, CAMERA_ID),
        (WSAction.ADD, CAMERA_ID),
        (WSAction.UPDATE, CAMERA_ID),
    ]
    assert captured[2].changed_data == _rtsps_update(CAMERA_ID)
    assert client.public_bootstrap.cameras[CAMERA_ID].rtsps_streams is STREAMS


@pytest.mark.asyncio()
async def test_camera_coming_online_between_refreshes_announces_streams(
    protect_client: ProtectApiClient,
) -> None:
    """A cached camera gets a ``state`` update, then one for its streams."""
    client = protect_client
    await _prime(
        client,
        get_cameras_public=[_camera(client, CAMERA_ID, state="DISCONNECTED")],
    )
    assert client.public_bootstrap.cameras[CAMERA_ID].rtsps_streams is None
    captured = _capture(client)
    changes: list[ProtectDeviceChange] = []
    client.subscribe_devices(changes.append)
    _refetch(client, "get_cameras_public", [_camera(client, CAMERA_ID)])

    await client.update_public()

    assert _frames(captured) == [
        (WSAction.UPDATE, CAMERA_ID),
        (WSAction.UPDATE, CAMERA_ID),
    ]
    assert captured[0].changed_data["state"] == "CONNECTED"
    assert "rtsps_streams" not in captured[0].changed_data
    assert captured[1].changed_data.keys() == _rtsps_update(CAMERA_ID).keys()
    assert changes[-1].changed_fields == frozenset({"rtsps_streams"})


@pytest.mark.asyncio()
async def test_failed_cameras_endpoint_adds_no_cached_camera(
    protect_client: ProtectApiClient,
) -> None:
    """A cached camera still loading streams is not re-added on a failed fetch."""
    client = protect_client
    client.get_camera_rtsps_streams = AsyncMock(return_value=None)  # type: ignore[method-assign]
    await _prime(client, get_cameras_public=[_camera(client, CAMERA_ID)])
    client.get_camera_rtsps_streams = AsyncMock(return_value=STREAMS)  # type: ignore[method-assign]
    client.get_cameras_public = AsyncMock(side_effect=NvrError("down"))  # type: ignore[method-assign]
    captured = _capture(client)

    await client.update_public()

    assert WSAction.ADD not in [msg.action for msg in captured]
    assert [msg.changed_data for msg in captured] == [_rtsps_update(CAMERA_ID)]


@pytest.mark.asyncio()
async def test_expired_siren_run_is_reported_active_before_streams_load(
    protect_client: ProtectApiClient,
) -> None:
    """The reported run comes first, its expiry second, despite a stream to load."""
    client = protect_client
    await _prime(client, get_sirens_public=[_build(client, Siren, SIREN_PAYLOAD)])
    ended = {
        **deepcopy(SIREN_PAYLOAD),
        "sirenStatus": {
            "isActive": True,
            "activatedAt": int((time.time() - 30) * 1000),
            "duration": 5000,
        },
    }

    async def fetch(_camera_id: str) -> Any:
        await asyncio.sleep(0.01)
        return STREAMS

    client.get_camera_rtsps_streams = AsyncMock(side_effect=fetch)  # type: ignore[method-assign]
    _refetch(client, "get_sirens_public", [_build(client, Siren, ended)])
    _refetch(client, "get_cameras_public", [_camera(client, CAMERA_ID)])
    captured = _capture(client)

    await client.update_public()

    sirens = [msg for msg in captured if msg.new_update_id == SIREN_ID]
    assert len(sirens) == 2
    assert sirens[0].changed_data["sirenStatus"]["isActive"] is True
    assert sirens[1].changed_data["sirenStatus"]["isActive"] is False


@pytest.mark.asyncio()
async def test_model_filter_without_cameras_hides_stream_frames(
    protect_client: ProtectApiClient,
) -> None:
    """``subscribed_models`` without cameras filters the held ``add`` and updates."""
    client = protect_client
    client.get_camera_rtsps_streams = AsyncMock(return_value=None)  # type: ignore[method-assign]
    await _prime(client, get_cameras_public=[_camera(client, CAMERA_ID)])
    client.get_camera_rtsps_streams = AsyncMock(return_value=STREAMS)  # type: ignore[method-assign]
    client._devices_ws_subscribed_models = {ModelType.SIREN}
    _refetch(
        client,
        "get_cameras_public",
        [_camera(client, CAMERA_ID), _camera(client, "new-cam")],
    )
    captured = _capture(client)

    await client.update_public()

    assert client.public_bootstrap.cameras["new-cam"].rtsps_streams is STREAMS
    assert client.public_bootstrap.cameras[CAMERA_ID].rtsps_streams is STREAMS
    assert captured == []


@pytest.mark.asyncio()
async def test_first_prime_stays_silent(protect_client: ProtectApiClient) -> None:
    """The first prime announces neither cameras nor their streams."""
    client = protect_client
    client._public_bootstrap = None
    captured = _capture(client)

    await _prime(client, get_cameras_public=[_camera(client, CAMERA_ID)])

    assert client.public_bootstrap.cameras[CAMERA_ID].rtsps_streams is STREAMS
    assert captured == []


@pytest.mark.asyncio()
async def test_held_add_survives_a_callback_that_settles_the_camera(
    protect_client: ProtectApiClient,
) -> None:
    """A held ``add`` still goes out when no camera is left to prime."""
    client = protect_client
    await _prime(client, get_sirens_public=[_build(client, Siren, SIREN_PAYLOAD)])
    _refetch(
        client,
        "get_sirens_public",
        [_build(client, Siren, {**SIREN_PAYLOAD, "volume": 10})],
    )
    _refetch(client, "get_cameras_public", [_camera(client, CAMERA_ID)])
    captured: list[WSSubscriptionMessage] = []

    def on_message(msg: WSSubscriptionMessage) -> None:
        captured.append(msg)
        if msg.new_update_id == SIREN_ID:
            client.public_bootstrap.cameras[CAMERA_ID].rtsps_streams = STREAMS

    client.subscribe_devices_websocket(on_message)

    await client.update_public()

    client.get_camera_rtsps_streams.assert_not_awaited()
    assert _frames(captured) == [
        (WSAction.UPDATE, SIREN_ID),
        (WSAction.ADD, CAMERA_ID),
    ]
