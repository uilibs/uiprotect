"""Tests for the background fetch of unknown devices the devices websocket reports."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import orjson
import pytest

from uiprotect import ProtectApiClient
from uiprotect.data import PublicBootstrap, PublicCamera, RTSPSStreams
from uiprotect.data.types import ModelType
from uiprotect.data.websocket import WSAction, WSSubscriptionMessage
from uiprotect.exceptions import NotAuthorized, NvrError, PermissionDenied
from uiprotect.websocket import WebsocketState

from . import test_public_devices_models as models
from .test_api_public import _mock_update_public_endpoints, _speaker_raw, _viewer_raw

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

# Snapshot at import: other tests build models from the shared dicts in place.
CAMERA_PAYLOAD = deepcopy(models.CAMERA_PAYLOAD)
SIREN_PAYLOAD = deepcopy(models.SIREN_PAYLOAD)
CAMERA_ID = CAMERA_PAYLOAD["id"]
CAMERA_URL = f"/v1/cameras/{CAMERA_ID}"
STREAMS = RTSPSStreams(high="rtsps://example.com/high")

# (payload, store, url prefix)
_FAMILIES = [
    (CAMERA_PAYLOAD, "cameras", "/v1/cameras"),
    (deepcopy(models.LIGHT_PAYLOAD), "lights", "/v1/lights"),
    (deepcopy(models.CHIME_PAYLOAD), "chimes", "/v1/chimes"),
    (SIREN_PAYLOAD, "sirens", "/v1/sirens"),
    (deepcopy(models.RELAY_PAYLOAD), "relays", "/v1/relays"),
    (deepcopy(models.FOB_PAYLOAD), "fobs", "/v1/fobs"),
    (_speaker_raw(), "speakers", "/v1/speakers"),
    (_viewer_raw(), "viewers", "/v1/viewers"),
]


@pytest.fixture(autouse=True, params=[True, False], ids=["debug", "no-debug"])
def _debug(request: pytest.FixtureRequest) -> Iterator[None]:
    with patch("uiprotect.data.base.is_debug", return_value=request.param):
        yield


@pytest.fixture(autouse=True)
def _no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("uiprotect.api.SENSOR_FETCH_RETRY_DELAYS", (0.0, 0.0, 0.0))
    monkeypatch.setattr("uiprotect.api.RTSPS_PRIME_RETRIES", 0)


def _client() -> ProtectApiClient:
    client = ProtectApiClient.public_only("127.0.0.1", 0, api_key="test_key")
    client._public_bootstrap = PublicBootstrap()
    client.get_camera_rtsps_streams = AsyncMock(  # type: ignore[method-assign]
        return_value=STREAMS
    )
    return client


def _camera(state: str = "CONNECTED", **changes: Any) -> dict[str, Any]:
    return {**deepcopy(CAMERA_PAYLOAD), "state": state, **changes}


def _frame(client: ProtectApiClient, action: str, item: dict[str, Any]) -> None:
    msg = Mock()
    msg.type = aiohttp.WSMsgType.TEXT
    msg.data = orjson.dumps({"type": action, "item": item})
    client._process_devices_ws_message(msg)


def _update(
    client: ProtectApiClient,
    device_id: str = CAMERA_ID,
    model_key: str = "camera",
    **fields: Any,
) -> None:
    _frame(client, "update", {"id": device_id, "modelKey": model_key, **fields})


def _connected(client: ProtectApiClient) -> None:
    _update(client, state="CONNECTED")


def _capture(client: ProtectApiClient) -> list[WSSubscriptionMessage]:
    messages: list[WSSubscriptionMessage] = []
    client._devices_ws_subscriptions.append(messages.append)
    return messages


def _adds(messages: list[WSSubscriptionMessage]) -> list[WSSubscriptionMessage]:
    return [m for m in messages if m.action is WSAction.ADD]


def _removes(messages: list[WSSubscriptionMessage]) -> list[WSSubscriptionMessage]:
    return [m for m in messages if m.action is WSAction.REMOVE]


def _announced(messages: list[WSSubscriptionMessage]) -> list[WSSubscriptionMessage]:
    return [m for m in messages if m.new_obj is not None]


def _respond(client: ProtectApiClient, *responses: Any) -> AsyncMock:
    request = AsyncMock(
        side_effect=[deepcopy(r) if isinstance(r, dict) else r for r in responses]
    )
    client.api_request_obj = request  # type: ignore[method-assign]
    return request


def _blocking(
    client: ProtectApiClient, response: Callable[[str], dict[str, Any]]
) -> tuple[asyncio.Event, AsyncMock]:
    release = asyncio.Event()

    async def _get(url: str, **kwargs: Any) -> dict[str, Any]:
        await release.wait()
        return response(url)

    request = AsyncMock(side_effect=_get)
    client.api_request_obj = request  # type: ignore[method-assign]
    return release, request


def _blocking_cameras(
    client: ProtectApiClient, cameras: list[dict[str, Any]]
) -> asyncio.Event:
    release = asyncio.Event()

    async def _get() -> list[PublicCamera]:
        await release.wait()
        return [PublicCamera.from_unifi_dict(api=client, **c) for c in cameras]

    _mock_update_public_endpoints(
        client, get_cameras_public=AsyncMock(side_effect=_get)
    )
    return release


async def _drain(client: ProtectApiClient) -> None:
    while pending := [t for t in client._device_fetch_tasks.values() if not t.done()]:
        await asyncio.gather(*pending, return_exceptions=True)
    while client._rtsps_refresh_tasks:
        await asyncio.gather(
            *client._rtsps_refresh_tasks.values(), return_exceptions=True
        )


async def _tick() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio()
async def test_connected_update_for_unknown_camera_adds_it() -> None:
    """One request, one ``add`` and then the streams, despite repeated frames."""
    client = _client()
    messages = _capture(client)
    release, request = _blocking(client, lambda _url: _camera())

    _connected(client)
    _connected(client)
    await _tick()
    _connected(client)
    release.set()
    await _drain(client)

    camera = client.public_bootstrap.cameras[CAMERA_ID]
    request.assert_awaited_once_with(CAMERA_URL, public_api=True)
    announced = _announced(messages)
    assert [m.action for m in announced] == [WSAction.ADD, WSAction.UPDATE]
    assert announced[0].new_obj is camera
    assert announced[0].old_obj is None
    assert announced[0].changed_data["modelKey"] == "camera"
    assert "rtsps_streams" in announced[1].changed_data
    assert camera.rtsps_streams == STREAMS
    client.get_camera_rtsps_streams.assert_awaited_once_with(CAMERA_ID)
    assert client._device_fetch_tasks == {}
    assert client._device_fetch_failed == set()


@pytest.mark.parametrize(
    ("payload", "store", "prefix"), _FAMILIES, ids=[f[1] for f in _FAMILIES]
)
@pytest.mark.asyncio()
async def test_each_family_is_fetched_and_added(
    payload: dict[str, Any], store: str, prefix: str
) -> None:
    """Every supported family is fetched by id and announced as ``add``."""
    client = _client()
    messages = _capture(client)
    request = _respond(client, payload)

    _update(client, payload["id"], payload["modelKey"], state="CONNECTED")
    await _drain(client)

    device = getattr(client.public_bootstrap, store)[payload["id"]]
    request.assert_awaited_once_with(f"{prefix}/{payload['id']}", public_api=True)
    assert [(m.action, m.new_obj) for m in _announced(messages)][:1] == [
        (WSAction.ADD, device)
    ]


@pytest.mark.asyncio()
async def test_sounding_siren_gets_its_timer() -> None:
    """A fetched siren that is sounding arms its expiry timer."""
    client = _client()
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    status = {"isActive": True, "activatedAt": now_ms, "duration": 60000}
    _respond(client, {**SIREN_PAYLOAD, "sirenStatus": status})

    _update(client, SIREN_PAYLOAD["id"], "siren", state="CONNECTED")
    await _drain(client)

    assert SIREN_PAYLOAD["id"] in client.public_bootstrap.sirens
    assert set(client._siren_off_tasks) == {SIREN_PAYLOAD["id"]}
    await client.close_session()


@pytest.mark.parametrize(
    "item",
    [
        {"id": CAMERA_ID, "modelKey": "camera", "state": "DISCONNECTED"},
        {"id": CAMERA_ID, "modelKey": "camera", "state": "CONNECTING"},
        {"id": CAMERA_ID, "modelKey": "camera", "name": "No state"},
        {"id": "bridge1", "modelKey": "bridge", "state": "CONNECTED"},
        {"id": "ls1", "modelKey": "linkStation", "state": "CONNECTED"},
    ],
    ids=["disconnected", "connecting", "no-state", "unsupported", "link-station"],
)
@pytest.mark.asyncio()
async def test_frames_that_fetch_nothing(item: dict[str, Any]) -> None:
    """No request for another state, no state, or a model without the fetch."""
    client = _client()
    request = _respond(client)

    _frame(client, "update", item)
    await _tick()

    request.assert_not_called()
    assert client._device_fetch_tasks == {}


@pytest.mark.asyncio()
async def test_known_device_is_not_fetched() -> None:
    """A CONNECTED update for a cached device merges without a request."""
    client = _client()
    request = _respond(client)
    _frame(client, "add", _camera("DISCONNECTED"))

    _connected(client)
    await _tick()

    request.assert_not_called()
    assert client.public_bootstrap.cameras[CAMERA_ID].state == "CONNECTED"


@pytest.mark.parametrize(
    "first",
    [_camera("DISCONNECTED"), NvrError("timeout")],
    ids=["disconnected", "error"],
)
@pytest.mark.asyncio()
async def test_lagging_rest_is_retried(first: Any) -> None:
    """A response with another state or a failed request is retried."""
    client = _client()
    messages = _capture(client)
    request = _respond(client, first, _camera())

    _connected(client)
    await _drain(client)

    assert request.await_count == 2
    camera = client.public_bootstrap.cameras[CAMERA_ID]
    assert [m.new_obj for m in _adds(messages)] == [camera]


@pytest.mark.parametrize(
    "response", [_camera("DISCONNECTED"), NvrError("timeout")], ids=["state", "error"]
)
@pytest.mark.parametrize("reset", ["state", "remove", "reconnect"])
@pytest.mark.asyncio()
async def test_failed_fetch_waits_for_change(response: Any, reset: str) -> None:
    """A fetch that never brings the device stops until the state changes."""
    client = _client()
    messages = _capture(client)
    request = _respond(client, *[response] * 4)

    _connected(client)
    await _drain(client)
    _connected(client)
    await _drain(client)

    assert request.await_count == 4
    assert _announced(messages) == []
    assert CAMERA_ID not in client.public_bootstrap.cameras
    assert client._device_fetch_failed == {CAMERA_ID}

    if reset == "state":
        _update(client, state="DISCONNECTED")
    elif reset == "remove":
        _frame(client, "remove", {"id": CAMERA_ID, "modelKey": "camera"})
    else:
        _mock_update_public_endpoints(client)
        client._devices_ws_has_been_connected = True
        client._on_devices_websocket_state_change(WebsocketState.DISCONNECTED)
        client._on_devices_websocket_state_change(WebsocketState.CONNECTED)
        assert client._public_resync_task is not None
        await client._public_resync_task
    assert client._device_fetch_failed == set()
    _respond(client, _camera())
    _connected(client)
    await _drain(client)

    assert CAMERA_ID in client.public_bootstrap.cameras


@pytest.mark.parametrize(
    "error", [NotAuthorized("revoked"), PermissionDenied("no permission")]
)
@pytest.mark.asyncio()
async def test_not_authorized_is_not_retried(error: Exception) -> None:
    """``NotAuthorized`` ends the fetch after one request, with no refetch."""
    client = _client()
    request = _respond(client, error, _camera())

    _connected(client)
    await _drain(client)
    _connected(client)
    await _drain(client)

    request.assert_awaited_once()
    assert CAMERA_ID not in client.public_bootstrap.cameras


@pytest.mark.parametrize(
    "item",
    [
        {"id": CAMERA_ID, "modelKey": "camera"},
        {"id": CAMERA_ID, "modelKey": "camera", "state": "DISCONNECTED"},
        {"id": CAMERA_ID, "modelKey": "camera", "state": "CONNECTING"},
    ],
    ids=["remove", "disconnected", "connecting"],
)
@pytest.mark.parametrize("buffered", [False, True], ids=["live", "buffered"])
@pytest.mark.asyncio()
async def test_frame_during_request_cancels_fetch(
    item: dict[str, Any], buffered: bool
) -> None:
    """A ``remove`` or another state during the request drops the response."""
    client = _client()
    messages = _capture(client)
    release, _request = _blocking(client, lambda _url: _camera())
    action = "remove" if "state" not in item else "update"
    _connected(client)
    await _tick()

    if buffered:
        cameras = _blocking_cameras(client, [])
        refresh = asyncio.create_task(client.update_public())
        await _tick()
        _frame(client, action, item)
        release.set()
        await _tick()
        assert client._prime_ws_buffer
        cameras.set()
        await refresh
    else:
        _frame(client, action, item)
        release.set()
    await _drain(client)

    assert CAMERA_ID not in client.public_bootstrap.cameras
    assert _adds(messages) == []
    assert client._device_fetch_tasks == {}


@pytest.mark.asyncio()
async def test_frame_without_state_during_request_keeps_fetch() -> None:
    """A frame without ``state`` during the request leaves the fetch running."""
    client = _client()
    messages = _capture(client)
    release, request = _blocking(client, lambda _url: _camera())
    _connected(client)
    await _tick()

    _update(client, name="Renamed")
    _connected(client)
    release.set()
    await _drain(client)

    request.assert_awaited_once()
    camera = client.public_bootstrap.cameras[CAMERA_ID]
    assert [m.new_obj for m in _adds(messages)] == [camera]


@pytest.mark.asyncio()
async def test_response_without_model_key_is_added() -> None:
    """A response lacking ``id`` and ``modelKey`` still becomes the device."""
    client = _client()
    messages = _capture(client)
    response = _camera()
    del response["modelKey"], response["id"]
    _respond(client, response)

    _connected(client)
    await _drain(client)

    camera = client.public_bootstrap.cameras[CAMERA_ID]
    assert camera.id == CAMERA_ID
    assert [m.new_obj for m in _adds(messages)] == [camera]


@pytest.mark.asyncio()
async def test_unparsable_response_is_not_refetched() -> None:
    """A response that is no device announces none and stops the fetch."""
    client = _client()
    messages = _capture(client)
    request = _respond(client, _camera(featureFlags={"videoModes": 5}))

    _connected(client)
    await _drain(client)
    _connected(client)
    await _drain(client)

    request.assert_awaited_once()
    assert CAMERA_ID not in client.public_bootstrap.cameras
    assert _announced(messages) == []
    assert client._device_fetch_failed == {CAMERA_ID}


@pytest.mark.asyncio()
async def test_real_add_during_request_wins() -> None:
    """A real ``add`` cancels the fetch; a later change stays and streams load once."""
    client = _client()
    messages = _capture(client)
    release, _request = _blocking(client, lambda _url: _camera(name="Stale"))
    _connected(client)
    await _tick()

    _frame(client, "add", _camera())
    _update(client, name="Renamed")
    release.set()
    await _drain(client)

    camera = client.public_bootstrap.cameras[CAMERA_ID]
    assert camera.name == "Renamed"
    assert [m.new_obj for m in _adds(messages)] == [camera]
    client.get_camera_rtsps_streams.assert_awaited_once_with(CAMERA_ID)


@pytest.mark.asyncio()
async def test_viewer_write_during_request_wins() -> None:
    """A viewer written during the request keeps its new liveview, one ``add``."""
    client = _client()
    messages = _capture(client)
    viewer_id = _viewer_raw()["id"]
    release = asyncio.Event()

    async def _request(url: str, method: str = "get", **kwargs: Any) -> Any:
        if method == "patch":
            return _viewer_raw(liveview="new-lv")
        await release.wait()
        return _viewer_raw()

    client.api_request_obj = AsyncMock(side_effect=_request)  # type: ignore[method-assign]
    _update(client, viewer_id, "viewer", state="CONNECTED")
    await _tick()

    await client.update_viewer_public(viewer_id, liveview="new-lv")
    release.set()
    await _drain(client)

    viewer = client.public_bootstrap.viewers[viewer_id]
    assert viewer.liveview_id == "new-lv"
    assert [m.new_obj for m in _adds(messages)] == [viewer]


@pytest.mark.parametrize(
    "listed",
    [None, "CONNECTED", "DISCONNECTED"],
    ids=["unlisted", "connected", "disconnected"],
)
@pytest.mark.parametrize("response", ["during", "after"])
@pytest.mark.asyncio()
async def test_update_public_during_request(listed: str | None, response: str) -> None:
    """A refresh overlapping the request yields one ``add`` and a live camera."""
    client = _client()
    messages = _capture(client)
    release, request = _blocking(client, lambda _url: _camera())
    _connected(client)
    await _tick()
    cameras = _blocking_cameras(client, [] if listed is None else [_camera(listed)])
    refresh = asyncio.create_task(client.update_public())
    await _tick()

    if response == "during":
        release.set()
        await _tick()
        assert client._prime_ws_buffer
        cameras.set()
        await refresh
    else:
        cameras.set()
        await refresh
        release.set()
    await _drain(client)

    camera = client.public_bootstrap.cameras[CAMERA_ID]
    request.assert_awaited_once()
    assert [m.new_obj for m in _adds(messages)] == [camera]
    assert _removes(messages) == []
    assert camera.state == "CONNECTED"
    assert camera.rtsps_streams == STREAMS
    assert client._device_fetch_tasks == {}


@pytest.mark.asyncio()
async def test_frame_during_update_public_for_listed_device() -> None:
    """A frame buffered during a refresh that lists the device fetches nothing."""
    client = _client()
    messages = _capture(client)
    request = _respond(client)
    cameras = _blocking_cameras(client, [_camera()])
    refresh = asyncio.create_task(client.update_public())
    await _tick()

    _connected(client)
    cameras.set()
    await refresh
    await _drain(client)

    request.assert_not_called()
    camera = client.public_bootstrap.cameras[CAMERA_ID]
    assert [m.new_obj for m in _adds(messages)] == [camera]


@pytest.mark.asyncio()
async def test_hanging_request_does_not_block_update_public() -> None:
    """``update_public`` finishes while a device request hangs."""
    client = _client()
    _release, _request = _blocking(client, lambda _url: _camera())
    _connected(client)
    await _tick()
    _mock_update_public_endpoints(client)

    await asyncio.wait_for(client.update_public(), 5)

    assert CAMERA_ID in client._device_fetch_tasks
    await client.close_session()


@pytest.mark.asyncio()
async def test_reconnect_during_request_keeps_snapshot_state() -> None:
    """A reconnect cancels the fetch; the resync's DISCONNECTED state stays."""
    client = _client()
    release, _request = _blocking(client, lambda _url: _camera())
    _connected(client)
    await _tick()
    task = client._device_fetch_tasks[CAMERA_ID]
    _mock_update_public_endpoints(
        client,
        get_cameras_public=AsyncMock(
            return_value=[
                PublicCamera.from_unifi_dict(api=client, **_camera("DISCONNECTED"))
            ]
        ),
    )

    client._devices_ws_has_been_connected = True
    client._on_devices_websocket_state_change(WebsocketState.DISCONNECTED)
    client._on_devices_websocket_state_change(WebsocketState.CONNECTED)
    assert client._public_resync_task is not None
    await client._public_resync_task
    release.set()
    await _drain(client)

    assert task.cancelled()
    assert client.public_bootstrap.cameras[CAMERA_ID].state == "DISCONNECTED"


@pytest.mark.asyncio()
async def test_disconnect_during_request_leaves_no_siren_timer() -> None:
    """A devices WS disconnect cancels the fetch; no siren timer is armed after."""
    client = _client()
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    status = {"isActive": True, "activatedAt": now_ms, "duration": 60000}
    siren_id = SIREN_PAYLOAD["id"]
    release, _request = _blocking(
        client, lambda _url: {**SIREN_PAYLOAD, "sirenStatus": status}
    )
    _update(client, siren_id, "siren", state="CONNECTED")
    await _tick()
    task = client._device_fetch_tasks[siren_id]

    client._on_devices_websocket_state_change(WebsocketState.DISCONNECTED)
    release.set()
    await _tick()

    assert task.cancelled()
    assert client._device_fetch_tasks == {}
    assert siren_id not in client.public_bootstrap.sirens
    assert client._siren_off_tasks == {}


@pytest.mark.asyncio()
async def test_lagging_list_only_gets_state_replaced() -> None:
    """A device a lagging refresh listed keeps its fields; only ``state`` changes."""
    client = _client()
    messages = _capture(client)
    release, _request = _blocking(client, lambda _url: _camera(name="Fetched"))
    _connected(client)
    await _tick()
    cameras = _blocking_cameras(client, [_camera("DISCONNECTED", name="Listed")])
    refresh = asyncio.create_task(client.update_public())
    await _tick()
    cameras.set()
    await refresh
    messages.clear()

    release.set()
    await _drain(client)

    camera = client.public_bootstrap.cameras[CAMERA_ID]
    assert camera.name == "Listed"
    assert camera.state == "CONNECTED"
    updates = [m for m in messages if m.action is WSAction.UPDATE]
    assert updates[0].changed_data == {
        "id": CAMERA_ID,
        "modelKey": "camera",
        "state": "CONNECTED",
    }
    assert _adds(messages) == []


@pytest.mark.asyncio()
async def test_standalone_bootstrap_does_not_fetch() -> None:
    """Frames applied to a bootstrap that is not the client's start no fetch."""
    client = _client()
    client._public_bootstrap = None
    request = _respond(client)

    PublicBootstrap().process_devices_ws_messages(
        client,
        {
            "type": "update",
            "item": {"id": CAMERA_ID, "modelKey": "camera", "state": "CONNECTED"},
        },
    )
    await _tick()

    request.assert_not_called()
    assert client._device_fetch_tasks == {}


@pytest.mark.asyncio()
async def test_bulk_frame_fetches_each_device() -> None:
    """A bulk frame naming two unknown cameras adds both."""
    client = _client()
    messages = _capture(client)
    request = AsyncMock(
        side_effect=lambda url, **kwargs: _camera(id=url.rsplit("/", 1)[1])
    )
    client.api_request_obj = request  # type: ignore[method-assign]

    _frame(
        client,
        "update",
        {"id": ["cam-a", "cam-b"], "modelKey": "camera", "state": "CONNECTED"},
    )
    await _drain(client)

    assert request.await_count == 2
    assert sorted(m.new_update_id for m in _adds(messages)) == ["cam-a", "cam-b"]


@pytest.mark.asyncio()
async def test_filtered_model_is_not_fetched() -> None:
    """A model excluded by ``subscribed_models`` is not fetched."""
    client = _client()
    client._subscribed_models = {ModelType.LIGHT}
    request = _respond(client)

    _connected(client)
    await _tick()

    request.assert_not_called()


@pytest.mark.asyncio()
async def test_no_cache_is_not_fetched() -> None:
    """Without a public bootstrap nothing is fetched."""
    client = _client()
    client._public_bootstrap = None
    request = _respond(client)

    _connected(client)
    await _tick()

    request.assert_not_called()


@pytest.mark.asyncio()
async def test_thread_without_loop_is_not_fetched() -> None:
    """A frame processed outside a running loop schedules nothing."""
    client = _client()
    request = _respond(client)

    await asyncio.to_thread(_connected, client)

    request.assert_not_called()
    assert client._device_fetch_tasks == {}


@pytest.mark.asyncio()
async def test_close_session_during_request_leaves_nothing() -> None:
    """``close_session`` leaves no stream request and no siren timer behind."""
    client = _client()
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    status = {"isActive": True, "activatedAt": now_ms, "duration": 60000}
    siren_id = SIREN_PAYLOAD["id"]
    release, _request = _blocking(
        client,
        lambda url: (
            _camera() if url == CAMERA_URL else {**SIREN_PAYLOAD, "sirenStatus": status}
        ),
    )
    # A stream request already running makes ``close_session`` yield.
    streams_release = asyncio.Event()

    async def _streams(camera_id: str) -> RTSPSStreams:
        await streams_release.wait()
        return STREAMS

    client.get_camera_rtsps_streams = AsyncMock(  # type: ignore[method-assign]
        side_effect=_streams
    )
    _frame(client, "add", _camera(id="other-cam"))
    _connected(client)
    _update(client, siren_id, "siren", state="CONNECTED")
    await _tick()
    assert set(client._rtsps_refresh_tasks) == {"other-cam"}

    release.set()
    await client.close_session()
    await _tick()

    assert client._rtsps_refresh_tasks == {}
    assert client._siren_off_tasks == {}
    assert client._device_fetch_tasks == {}
    client.get_camera_rtsps_streams.assert_awaited_once_with("other-cam")
