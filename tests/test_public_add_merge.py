"""A devices-WS ``add`` for a cached device merges into the cached object."""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from uiprotect.data import PublicCamera, PublicNVR, PublicSensor
from uiprotect.data.websocket import WSAction, WSSubscriptionMessage

from .test_api_public import _liveview_raw
from .test_public_refetch_merge import (
    _FAMILIES,
    _FAMILY_IDS,
    CAMERA_ID,
    CAMERA_PAYLOAD,
    NVR_PAYLOAD,
    SENSOR_PAYLOAD,
    STREAMS,
    _build,
    _cached,
    _capture,
    _endpoint_value,
    _event_frame,
    _frame,
    _prime,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from uiprotect import ProtectApiClient

SENSOR_ID = SENSOR_PAYLOAD["id"]


@pytest.fixture(autouse=True)
def _no_stream_retries(protect_client: ProtectApiClient) -> Iterator[None]:
    protect_client.get_camera_rtsps_streams = AsyncMock(return_value=STREAMS)  # type: ignore[method-assign]
    with patch("uiprotect.api.RTSPS_PRIME_RETRIES", 0):
        yield


@pytest.fixture(params=[True, False], ids=["debug", "no-debug"])
def debug(request: pytest.FixtureRequest) -> Iterator[bool]:
    with patch("uiprotect.data.base.is_debug", return_value=request.param):
        yield request.param


def _add(
    client: ProtectApiClient, payload: dict[str, Any], **changes: Any
) -> list[WSSubscriptionMessage]:
    captured = _capture(client)
    _frame(client, "add", {**deepcopy(payload), **changes})
    return captured


@pytest.mark.asyncio()
async def test_add_for_cached_camera_keeps_streams_and_open_detection(
    protect_client: ProtectApiClient, debug: bool
) -> None:
    """The cached camera keeps streams and detections, takes the change, emits add."""
    client = protect_client
    await _prime(
        client, get_cameras_public=[_build(client, PublicCamera, CAMERA_PAYLOAD)]
    )
    camera = client.public_bootstrap.cameras[CAMERA_ID]
    _event_frame(client, "add", id="e1", start=1000, device=CAMERA_ID, type="motion")
    assert camera.is_motion_detected is True
    old_volume = camera.mic_volume

    captured = _add(client, CAMERA_PAYLOAD, micVolume=old_volume + 1)

    assert client.public_bootstrap.cameras[CAMERA_ID] is camera
    assert camera.rtsps_streams is STREAMS
    assert camera.is_motion_detected is True
    assert camera.mic_volume == old_volume + 1
    assert len(captured) == 1
    msg = captured[0]
    assert msg.action is WSAction.ADD
    assert msg.new_obj is camera
    assert msg.old_obj is not camera
    assert isinstance(msg.old_obj, PublicCamera)
    assert msg.old_obj.mic_volume == old_volume


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    ("endpoint", "cls", "payload", "wire_key", "value", "field", "store"),
    _FAMILIES,
    ids=_FAMILY_IDS,
)
@pytest.mark.parametrize(
    ("nulled", "nulled_field"),
    [(None, None), ("guid", "device_guid"), ("mac", "mac")],
    ids=["plain", "null-optional", "null-required"],
)
async def test_add_for_cached_device_keeps_object(
    protect_client: ProtectApiClient,
    debug: bool,
    endpoint: str,
    cls: type,
    payload: dict[str, Any],
    wire_key: str,
    value: Any,
    field: str,
    store: str,
    nulled: str | None,
    nulled_field: str | None,
) -> None:
    """Every family keeps its cached object, also with ``null`` in a field."""
    if nulled == "mac" and (debug or cls is PublicNVR):
        pytest.skip("mac is required on devices only; debug rejects the null")
    client = protect_client
    await _prime(
        client, **{endpoint: _endpoint_value(endpoint, _build(client, cls, payload))}
    )
    cached = _cached(client, store, payload["id"])
    changes = {wire_key: value}
    if nulled is not None:
        changes[nulled] = None

    captured = _add(client, payload, **changes)

    assert _cached(client, store, payload["id"]) is cached
    assert getattr(cached, field) == value
    if nulled_field is not None:
        assert getattr(cached, nulled_field) is None
    assert [(m.action, m.new_obj) for m in captured] == [(WSAction.ADD, cached)]
    assert captured[0].old_obj is not cached


@pytest.mark.asyncio()
async def test_add_unparsable_leaves_cache_untouched(
    protect_client: ProtectApiClient,
) -> None:
    """A frame that fails validation leaves the cached object as it was."""
    client = protect_client
    await _prime(
        client, get_cameras_public=[_build(client, PublicCamera, CAMERA_PAYLOAD)]
    )
    camera = client.public_bootstrap.cameras[CAMERA_ID]
    name = camera.name

    with patch("uiprotect.data.base.is_debug", return_value=True):
        _add(client, CAMERA_PAYLOAD, name="Changed", mac=None)

    assert client.public_bootstrap.cameras[CAMERA_ID] is camera
    assert camera.name == name


@pytest.mark.asyncio()
async def test_nvr_add_with_other_id_replaces(
    protect_client: ProtectApiClient, debug: bool
) -> None:
    """An NVR ``add`` with another id replaces the cached NVR."""
    client = protect_client
    await _prime(client, get_nvr_public=_build(client, PublicNVR, NVR_PAYLOAD))
    cached = client.public_bootstrap.nvr

    captured = _add(client, NVR_PAYLOAD, id="other-nvr")

    nvr = client.public_bootstrap.nvr
    assert nvr is not cached
    assert nvr is not None
    assert nvr.id == "other-nvr"
    assert [(m.new_obj, m.old_obj) for m in captured] == [(nvr, cached)]


@pytest.mark.asyncio()
async def test_sensor_add_without_feature_flags_keeps_cached_flags(
    protect_client: ProtectApiClient, debug: bool
) -> None:
    """A sensor ``add`` without ``featureFlags`` keeps the cached flags."""
    client = protect_client
    await _prime(
        client, get_sensors_public=[_build(client, PublicSensor, SENSOR_PAYLOAD)]
    )
    sensor = client.public_bootstrap.sensors[SENSOR_ID]
    flags = sensor.feature_flags
    assert sensor._has_feature_flags()
    flagless = {k: v for k, v in SENSOR_PAYLOAD.items() if k != "featureFlags"}

    _add(client, flagless, name="Renamed")

    assert client.public_bootstrap.sensors[SENSOR_ID] is sensor
    assert sensor.feature_flags is flags
    assert sensor.name == "Renamed"


@pytest.mark.asyncio()
async def test_add_for_cached_event_replaces(
    protect_client: ProtectApiClient, debug: bool
) -> None:
    """An ``add`` for a cached event id still replaces the event."""
    client = protect_client
    await _prime(
        client, get_cameras_public=[_build(client, PublicCamera, CAMERA_PAYLOAD)]
    )
    _event_frame(client, "add", id="e1", start=1000, device=CAMERA_ID, type="motion")
    event = client.public_bootstrap.events["e1"]

    _event_frame(client, "add", id="e1", start=1000, device=CAMERA_ID, type="motion")

    assert client.public_bootstrap.events["e1"] is not event


@pytest.mark.asyncio()
async def test_add_for_cached_liveview_replaces(
    protect_client: ProtectApiClient, debug: bool
) -> None:
    """An ``add`` for a cached liveview still replaces the liveview."""
    client = protect_client
    await _prime(client)
    raw = _liveview_raw()
    _frame(client, "add", deepcopy(raw))
    liveview = client.public_bootstrap.liveviews[raw["id"]]

    _add(client, raw, name="Renamed")

    replaced = client.public_bootstrap.liveviews[raw["id"]]
    assert replaced is not liveview
    assert replaced.name == "Renamed"
