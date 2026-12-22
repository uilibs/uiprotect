"""``update_public`` refetches merge into the cached objects and announce changes."""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import orjson
import pytest

from uiprotect.data import (
    Fob,
    LinkStation,
    PublicBridge,
    PublicCamera,
    PublicChime,
    PublicLight,
    PublicNVR,
    PublicSensor,
    PublicViewer,
    Relay,
    RTSPSStreams,
    Siren,
    Speaker,
)
from uiprotect.data.types import ModelType
from uiprotect.data.websocket import WSAction, WSSubscriptionMessage
from uiprotect.devices import DeviceChange, ProtectDeviceChange

from . import test_public_devices_models as models
from .test_api_public import (
    _NVR_RAW_BASE,
    _bridge_raw,
    _mock_update_public_endpoints,
    _speaker_raw,
    _viewer_raw,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from uiprotect import ProtectApiClient

# Snapshot at import: other tests build models from the shared dicts in place.
CAMERA_PAYLOAD = deepcopy(models.CAMERA_PAYLOAD)
CHIME_PAYLOAD = deepcopy(models.CHIME_PAYLOAD)
FOB_PAYLOAD = deepcopy(models.FOB_PAYLOAD)
LIGHT_PAYLOAD = deepcopy(models.LIGHT_PAYLOAD)
LINK_STATION_PAYLOAD = deepcopy(models.LINK_STATION_PAYLOAD)
RELAY_PAYLOAD = deepcopy(models.RELAY_PAYLOAD)
SENSOR_PAYLOAD = deepcopy(models.SENSOR_PAYLOAD)
SIREN_PAYLOAD = deepcopy(models.SIREN_PAYLOAD)
NVR_PAYLOAD = deepcopy(_NVR_RAW_BASE)

CAMERA_ID = CAMERA_PAYLOAD["id"]
STREAMS = RTSPSStreams(high="rtsps://example.com/high")

# (endpoint, model class, payload, wire key, new value, model field, store)
_FAMILIES = [
    ("get_cameras_public", PublicCamera, CAMERA_PAYLOAD, "micVolume", 50,
     "mic_volume", "cameras"),
    ("get_lights_public", PublicLight, LIGHT_PAYLOAD, "isDark", False, "is_dark",
     "lights"),
    ("get_sensors_public", PublicSensor, SENSOR_PAYLOAD, "mountType", "window",
     "mount_type", "sensors"),
    ("get_chimes_public", PublicChime, CHIME_PAYLOAD, "name", "Renamed", "name",
     "chimes"),
    ("get_sirens_public", Siren, SIREN_PAYLOAD, "volume", 10, "volume", "sirens"),
    ("get_relays_public", Relay, RELAY_PAYLOAD, "name", "Renamed", "name",
     "relays"),
    ("get_fobs_public", Fob, FOB_PAYLOAD, "name", "Renamed", "name", "fobs"),
    ("get_speakers_public", Speaker, _speaker_raw(), "volume", 10, "volume",
     "speakers"),
    ("get_link_stations_public", LinkStation, LINK_STATION_PAYLOAD, "name",
     "Renamed", "name", "link_stations"),
    ("get_bridges_public", PublicBridge, _bridge_raw(), "maxClients", 8,
     "max_clients", "bridges"),
    ("get_viewers_public", PublicViewer, _viewer_raw(), "liveview", "other-lv",
     "liveview_id", "viewers"),
    ("get_nvr_public", PublicNVR, NVR_PAYLOAD, "name", "Renamed", "name", "nvr"),
]  # fmt: skip
_FAMILY_IDS = [family[-1] for family in _FAMILIES]


@pytest.fixture(autouse=True)
def _no_stream_retries(protect_client: ProtectApiClient) -> Iterator[None]:
    protect_client.get_camera_rtsps_streams = AsyncMock(return_value=STREAMS)  # type: ignore[method-assign]
    with patch("uiprotect.api.RTSPS_PRIME_RETRIES", 0):
        yield


@pytest.fixture()
def _no_debug() -> Iterator[None]:
    with patch("uiprotect.data.base.is_debug", return_value=False):
        yield


def _build(client: ProtectApiClient, cls: type, payload: dict[str, Any]) -> Any:
    return cls.from_unifi_dict(api=client, **deepcopy(payload))


def _endpoint_value(endpoint: str, obj: Any) -> Any:
    return obj if endpoint == "get_nvr_public" else [obj]


def _cached(client: ProtectApiClient, store: str, obj_id: str) -> Any:
    pb = client.public_bootstrap
    return pb.nvr if store == "nvr" else getattr(pb, store)[obj_id]


def _frame(client: ProtectApiClient, action: str, item: dict[str, Any]) -> None:
    msg = Mock()
    msg.type = aiohttp.WSMsgType.TEXT
    msg.data = orjson.dumps({"type": action, "item": item})
    client._process_devices_ws_message(msg)


def _event_frame(client: ProtectApiClient, action: str, **item: Any) -> None:
    msg = Mock()
    msg.type = aiohttp.WSMsgType.TEXT
    msg.data = orjson.dumps({"type": action, "item": {"modelKey": "event", **item}})
    client._process_events_ws_message(msg)


async def _prime(client: ProtectApiClient, **endpoints: Any) -> None:
    client._public_bootstrap = None
    _mock_update_public_endpoints(
        client,
        **{name: AsyncMock(return_value=value) for name, value in endpoints.items()},
    )
    await client.update_public()


def _refetch(client: ProtectApiClient, endpoint: str, value: Any) -> None:
    setattr(client, endpoint, AsyncMock(return_value=value))


def _capture(client: ProtectApiClient) -> list[WSSubscriptionMessage]:
    captured: list[WSSubscriptionMessage] = []
    client.subscribe_devices_websocket(captured.append)
    return captured


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    ("event", "flag"),
    [
        ({"type": "motion"}, "is_motion_detected"),
        (
            {"type": "smartDetectZone", "smartDetectTypes": ["person"]},
            "is_person_currently_detected",
        ),
        (
            {"type": "smartAudioDetect", "smartDetectTypes": ["alrmSmoke"]},
            "is_smoke_currently_detected",
        ),
    ],
)
async def test_open_detection_survives_refetch(
    protect_client: ProtectApiClient, event: dict[str, Any], flag: str
) -> None:
    """An open detection stays on across a refetch and its end still clears it."""
    client = protect_client
    await _prime(
        client, get_cameras_public=[_build(client, PublicCamera, CAMERA_PAYLOAD)]
    )
    _event_frame(client, "add", id="e1", start=1000, device=CAMERA_ID, **event)
    camera = client.public_bootstrap.cameras[CAMERA_ID]
    assert getattr(camera, flag) is True

    _refetch(
        client, "get_cameras_public", [_build(client, PublicCamera, CAMERA_PAYLOAD)]
    )
    await client.update_public()

    assert client.public_bootstrap.cameras[CAMERA_ID] is camera
    assert getattr(camera, flag) is True

    captured = _capture(client)
    _event_frame(client, "update", id="e1", end=2000)
    assert getattr(camera, flag) is False
    assert [msg.new_obj for msg in captured] == [camera]


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    ("endpoint", "cls", "payload", "wire_key", "value", "field", "store"),
    _FAMILIES,
    ids=_FAMILY_IDS,
)
async def test_refetch_keeps_cached_object_and_announces_change(
    protect_client: ProtectApiClient,
    endpoint: str,
    cls: type,
    payload: dict[str, Any],
    wire_key: str,
    value: Any,
    field: str,
    store: str,
) -> None:
    """One changed field merges in place and yields one update naming that field."""
    client = protect_client
    await _prime(
        client, **{endpoint: _endpoint_value(endpoint, _build(client, cls, payload))}
    )
    cached = _cached(client, store, payload["id"])
    lock = cached._update_sync.lock

    captured = _capture(client)
    changes: list[ProtectDeviceChange] = []
    client.subscribe_devices(changes.append)
    _refetch(
        client,
        endpoint,
        _endpoint_value(endpoint, _build(client, cls, {**payload, wire_key: value})),
    )
    await client.update_public()

    assert _cached(client, store, payload["id"]) is cached
    assert cached._update_sync.lock is lock
    assert getattr(cached, field) == value
    assert len(captured) == 1
    msg = captured[0]
    assert msg.action is WSAction.UPDATE
    assert msg.new_obj is cached
    assert msg.old_obj is not None
    assert msg.old_obj is not cached
    assert msg.changed_data == {
        "modelKey": cached.model.value,
        "id": payload["id"],
        wire_key: value,
    }
    assert [(c.change, c.changed_fields) for c in changes] == [
        (DeviceChange.UPDATED, frozenset({field}))
    ]

    captured.clear()
    _refetch(
        client,
        endpoint,
        _endpoint_value(endpoint, _build(client, cls, {**payload, wire_key: value})),
    )
    await client.update_public()
    assert _cached(client, store, payload["id"]) is cached
    assert captured == []


@pytest.mark.asyncio()
async def test_nvr_with_new_id_replaces_cached_nvr_silently(
    protect_client: ProtectApiClient,
) -> None:
    """A refetched NVR with another id replaces the cached one without a frame."""
    client = protect_client
    await _prime(client, get_nvr_public=_build(client, PublicNVR, NVR_PAYLOAD))
    replacement = _build(client, PublicNVR, {**NVR_PAYLOAD, "id": "other-nvr"})
    captured = _capture(client)
    _refetch(client, "get_nvr_public", replacement)

    await client.update_public()

    assert client.public_bootstrap.nvr is replacement
    assert captured == []


@pytest.mark.asyncio()
async def test_first_prime_emits_no_update(protect_client: ProtectApiClient) -> None:
    """The first prime announces nothing."""
    client = protect_client
    client._public_bootstrap = None
    captured = _capture(client)
    _mock_update_public_endpoints(
        client,
        get_sirens_public=AsyncMock(
            return_value=[_build(client, Siren, SIREN_PAYLOAD)]
        ),
    )

    await client.update_public()

    assert captured == []


@pytest.mark.asyncio()
@pytest.mark.usefixtures("_no_debug")
@pytest.mark.parametrize(
    "broken",
    [
        {"volume": None},
        {"ledSettings": None},
    ],
    ids=["null-required", "null-nested"],
)
async def test_unvalidated_refetch_merges_without_raising(
    protect_client: ProtectApiClient, broken: dict[str, Any]
) -> None:
    """A payload ``from_unifi_dict`` accepts unvalidated still merges and announces."""
    client = protect_client
    other = {**SIREN_PAYLOAD, "id": "siren2", "mac": "AABBCCDDEE99"}
    await _prime(
        client,
        get_sirens_public=[
            _build(client, Siren, SIREN_PAYLOAD),
            _build(client, Siren, other),
        ],
    )
    captured = _capture(client)
    _refetch(
        client,
        "get_sirens_public",
        [
            _build(client, Siren, {**SIREN_PAYLOAD, **broken}),
            _build(client, Siren, {**other, "volume": 5}),
        ],
    )

    await client.update_public()

    assert client.public_bootstrap.sirens["siren2"].volume == 5
    assert {msg.new_update_id: msg.changed_data for msg in captured} == {
        SIREN_PAYLOAD["id"]: {"modelKey": "siren", "id": SIREN_PAYLOAD["id"], **broken},
        "siren2": {"modelKey": "siren", "id": "siren2", "volume": 5},
    }


@pytest.mark.asyncio()
@pytest.mark.usefixtures("_no_debug")
@pytest.mark.parametrize("missing", ["volume", "ledSettings"])
async def test_refetch_missing_field_keeps_cached_value(
    protect_client: ProtectApiClient, missing: str
) -> None:
    """A required field the unvalidated payload lacks keeps its cached value."""
    client = protect_client
    await _prime(client, get_sirens_public=[_build(client, Siren, SIREN_PAYLOAD)])
    siren = client.public_bootstrap.sirens[SIREN_PAYLOAD["id"]]
    before = siren.unifi_dict()[missing]
    payload = {k: v for k, v in SIREN_PAYLOAD.items() if k != missing}
    captured = _capture(client)
    _refetch(
        client, "get_sirens_public", [_build(client, Siren, {**payload, "name": "X"})]
    )

    await client.update_public()

    assert siren.unifi_dict()[missing] == before
    assert [msg.changed_data for msg in captured] == [
        {"modelKey": "siren", "id": SIREN_PAYLOAD["id"], "name": "X"}
    ]


@pytest.mark.asyncio()
async def test_frame_during_fetch_wins_in_changed_data(
    protect_client: ProtectApiClient,
) -> None:
    """A frame replayed after the merge leaves ``changed_data`` matching ``new_obj``."""
    client = protect_client
    await _prime(client, get_sirens_public=[_build(client, Siren, SIREN_PAYLOAD)])
    siren_id = SIREN_PAYLOAD["id"]

    async def sirens() -> list[Siren]:
        _frame(client, "update", {"id": siren_id, "modelKey": "siren", "volume": 30})
        return [_build(client, Siren, {**SIREN_PAYLOAD, "volume": 10})]

    client.get_sirens_public = AsyncMock(side_effect=sirens)  # type: ignore[method-assign]
    captured = _capture(client)

    await client.update_public()

    siren = client.public_bootstrap.sirens[siren_id]
    assert siren.volume == 30
    assert [msg.changed_data["volume"] for msg in captured] == [30, 30]
    assert all(msg.new_obj is siren for msg in captured)


@pytest.mark.asyncio()
async def test_remove_then_add_during_fetch_emits_no_update(
    protect_client: ProtectApiClient,
) -> None:
    """A device a wire remove and add replaced during the fetch gets no update."""
    client = protect_client
    await _prime(client, get_sirens_public=[_build(client, Siren, SIREN_PAYLOAD)])
    siren_id = SIREN_PAYLOAD["id"]

    async def sirens() -> list[Siren]:
        _frame(client, "remove", {"id": siren_id, "modelKey": "siren"})
        _frame(client, "add", {**SIREN_PAYLOAD, "volume": 30})
        return [_build(client, Siren, {**SIREN_PAYLOAD, "volume": 10})]

    client.get_sirens_public = AsyncMock(side_effect=sirens)  # type: ignore[method-assign]
    captured = _capture(client)

    await client.update_public()

    assert [msg.action for msg in captured] == [WSAction.REMOVE, WSAction.ADD]


@pytest.mark.asyncio()
@pytest.mark.parametrize("released", [True, False])
async def test_held_sensor_gets_no_update(
    protect_client: ProtectApiClient, released: bool
) -> None:
    """A sensor held at the merge gets only its ``add`` when released, else nothing."""
    client = protect_client
    await _prime(client)
    flagless = {k: v for k, v in SENSOR_PAYLOAD.items() if k != "featureFlags"}
    held = {**flagless, "state": "DISCONNECTED"}
    client.get_sensor_public = AsyncMock(  # type: ignore[method-assign]
        return_value=_build(client, PublicSensor, held)
    )
    _frame(client, "add", deepcopy(held))
    assert SENSOR_PAYLOAD["id"] in client._sensor_add_pending
    captured = _capture(client)
    refetched = SENSOR_PAYLOAD if released else held
    _refetch(
        client,
        "get_sensors_public",
        [_build(client, PublicSensor, {**refetched, "name": "Renamed"})],
    )

    await client.update_public()

    expected = [WSAction.ADD] if released else []
    assert [msg.action for msg in captured] == expected


@pytest.mark.asyncio()
async def test_update_respects_model_filter(protect_client: ProtectApiClient) -> None:
    """``subscribed_models`` filters the synthetic update out."""
    client = protect_client
    await _prime(client, get_sirens_public=[_build(client, Siren, SIREN_PAYLOAD)])
    client._devices_ws_subscribed_models = {ModelType.CAMERA}
    captured = _capture(client)
    _refetch(
        client,
        "get_sirens_public",
        [_build(client, Siren, {**SIREN_PAYLOAD, "volume": 10})],
    )

    await client.update_public()

    assert client.public_bootstrap.sirens[SIREN_PAYLOAD["id"]].volume == 10
    assert captured == []


@pytest.mark.asyncio()
async def test_streams_survive_refetch_and_stay_out_of_changed_data(
    protect_client: ProtectApiClient,
) -> None:
    """Streams primed by a refetch are kept and announced apart from the merge."""
    client = protect_client
    client.get_camera_rtsps_streams = AsyncMock(return_value=None)  # type: ignore[method-assign]
    await _prime(
        client, get_cameras_public=[_build(client, PublicCamera, CAMERA_PAYLOAD)]
    )
    camera = client.public_bootstrap.cameras[CAMERA_ID]
    assert camera.rtsps_streams is None

    client.get_camera_rtsps_streams = AsyncMock(return_value=STREAMS)  # type: ignore[method-assign]
    captured = _capture(client)
    _refetch(
        client,
        "get_cameras_public",
        [_build(client, PublicCamera, {**CAMERA_PAYLOAD, "micVolume": 5})],
    )
    await client.update_public()

    assert camera.rtsps_streams is STREAMS
    assert [msg.changed_data for msg in captured] == [
        {"modelKey": "camera", "id": CAMERA_ID, "micVolume": 5},
        {"modelKey": "camera", "id": CAMERA_ID, "rtsps_streams": STREAMS.unifi_dict()},
    ]

    seen: list[RTSPSStreams | None] = []

    async def cameras() -> list[PublicCamera]:
        seen.append(camera.rtsps_streams)
        return [_build(client, PublicCamera, {**CAMERA_PAYLOAD, "micVolume": 6})]

    client.get_camera_rtsps_streams = AsyncMock(return_value=None)  # type: ignore[method-assign]
    client.get_cameras_public = AsyncMock(side_effect=cameras)  # type: ignore[method-assign]
    client.subscribe_devices_websocket(lambda _msg: seen.append(camera.rtsps_streams))
    captured.clear()
    await client.update_public()

    assert seen == [STREAMS, STREAMS]
    assert camera.rtsps_streams is STREAMS
    assert [msg.changed_data for msg in captured] == [
        {"modelKey": "camera", "id": CAMERA_ID, "micVolume": 6}
    ]


@pytest.mark.asyncio()
async def test_add_frame_for_cached_camera_keeps_streams(
    protect_client: ProtectApiClient,
) -> None:
    """An ``add`` for a cached camera during the fetch keeps its streams."""
    client = protect_client
    await _prime(
        client, get_cameras_public=[_build(client, PublicCamera, CAMERA_PAYLOAD)]
    )
    assert client.public_bootstrap.cameras[CAMERA_ID].rtsps_streams is STREAMS
    client.get_camera_rtsps_streams = AsyncMock(return_value=None)  # type: ignore[method-assign]

    async def cameras() -> list[PublicCamera]:
        _frame(client, "add", deepcopy(CAMERA_PAYLOAD))
        return [_build(client, PublicCamera, CAMERA_PAYLOAD)]

    client.get_cameras_public = AsyncMock(side_effect=cameras)  # type: ignore[method-assign]

    await client.update_public()

    assert client.public_bootstrap.cameras[CAMERA_ID].rtsps_streams is STREAMS
    client.get_camera_rtsps_streams.assert_not_awaited()


@pytest.mark.asyncio()
async def test_omitted_optional_field_is_cleared_and_announced(
    protect_client: ProtectApiClient,
) -> None:
    """An optional field the refetch omits falls back to its default."""
    client = protect_client
    message = {"type": "CUSTOM_MESSAGE", "text": "Hi", "resetAt": None}
    await _prime(
        client,
        get_cameras_public=[
            _build(client, PublicCamera, {**CAMERA_PAYLOAD, "lcdMessage": message})
        ],
    )
    camera = client.public_bootstrap.cameras[CAMERA_ID]
    assert camera.lcd_message is not None
    payload = {k: v for k, v in CAMERA_PAYLOAD.items() if k != "lcdMessage"}
    captured = _capture(client)
    _refetch(client, "get_cameras_public", [_build(client, PublicCamera, payload)])

    await client.update_public()

    assert camera.lcd_message is None
    assert [msg.changed_data for msg in captured] == [
        {"modelKey": "camera", "id": CAMERA_ID, "lcdMessage": None}
    ]
