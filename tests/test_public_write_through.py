"""PATCH responses are applied to the object and the cache for every device family."""

from __future__ import annotations

import time
from copy import deepcopy
from typing import TYPE_CHECKING, Any, NamedTuple
from unittest.mock import AsyncMock, patch

import pytest

from uiprotect.data import (
    Fob,
    LinkStation,
    PublicBridge,
    PublicCamera,
    PublicChime,
    PublicLight,
    PublicSensor,
    PublicViewer,
    Relay,
    Siren,
    Speaker,
)
from uiprotect.exceptions import BadRequest

from . import test_public_devices_models as models
from .test_api_public import _bridge_raw, _speaker_raw, _viewer_raw
from .test_public_refetch_merge import STREAMS, _build, _prime
from .test_public_refresh_writes import _during_refresh, _hold

if TYPE_CHECKING:
    from collections.abc import Iterator

    from uiprotect import ProtectApiClient

NEW_NAME = "Renamed"


class _Family(NamedTuple):
    endpoint: str
    cls: type
    payload: dict[str, Any]
    store: str
    update: str
    has_setter: bool = True
    inserts: bool = False


# Snapshot at import: other tests build models from the shared dicts in place.
_FAMILIES = {
    "camera": _Family(
        "get_cameras_public",
        PublicCamera,
        deepcopy(models.CAMERA_PAYLOAD),
        "cameras",
        "update_camera_public",
    ),
    "light": _Family(
        "get_lights_public",
        PublicLight,
        deepcopy(models.LIGHT_PAYLOAD),
        "lights",
        "update_light_public",
    ),
    "sensor": _Family(
        "get_sensors_public",
        PublicSensor,
        deepcopy(models.SENSOR_PAYLOAD),
        "sensors",
        "update_sensor_public",
    ),
    "chime": _Family(
        "get_chimes_public",
        PublicChime,
        deepcopy(models.CHIME_PAYLOAD),
        "chimes",
        "update_chime_public",
    ),
    "siren": _Family(
        "get_sirens_public",
        Siren,
        deepcopy(models.SIREN_PAYLOAD),
        "sirens",
        "update_siren_public",
    ),
    "relay": _Family(
        "get_relays_public",
        Relay,
        deepcopy(models.RELAY_PAYLOAD),
        "relays",
        "update_relay_public",
    ),
    "fob": _Family(
        "get_fobs_public",
        Fob,
        deepcopy(models.FOB_PAYLOAD),
        "fobs",
        "update_fob_public",
        has_setter=False,
    ),
    "speaker": _Family(
        "get_speakers_public",
        Speaker,
        _speaker_raw(),
        "speakers",
        "update_speaker_public",
    ),
    "link_station": _Family(
        "get_link_stations_public",
        LinkStation,
        deepcopy(models.LINK_STATION_PAYLOAD),
        "link_stations",
        "update_link_station_public",
    ),
    "alarm_hub": _Family(
        "get_alarm_hubs_public",
        LinkStation,
        {**deepcopy(models.LINK_STATION_PAYLOAD), "id": "hub1", "isAlarmHub": True},
        "link_stations",
        "update_alarm_hub_public",
    ),
    "bridge": _Family(
        "get_bridges_public",
        PublicBridge,
        _bridge_raw(),
        "bridges",
        "update_bridge_public",
        inserts=True,
    ),
    "viewer": _Family(
        "get_viewers_public",
        PublicViewer,
        _viewer_raw(),
        "viewers",
        "update_viewer_public",
        inserts=True,
    ),
}
_SETTER_FAMILIES = [name for name, family in _FAMILIES.items() if family.has_setter]


@pytest.fixture(autouse=True)
def _no_stream_retries(protect_client: ProtectApiClient) -> Iterator[None]:
    protect_client.get_camera_rtsps_streams = AsyncMock(return_value=STREAMS)  # type: ignore[method-assign]
    with patch("uiprotect.api.RTSPS_PRIME_RETRIES", 0):
        yield


def _respond(client: ProtectApiClient, payload: dict[str, Any]) -> AsyncMock:
    mock = AsyncMock(return_value={**deepcopy(payload), "name": NEW_NAME})
    client.api_request_obj = mock  # type: ignore[method-assign]
    return mock


async def _prime_with(client: ProtectApiClient, family: _Family) -> Any:
    await _prime(
        client, **{family.endpoint: [_build(client, family.cls, family.payload)]}
    )
    return getattr(client.public_bootstrap, family.store)[family.payload["id"]]


@pytest.mark.asyncio()
@pytest.mark.parametrize("name", list(_FAMILIES))
async def test_update_method_applies_response_to_cached_device(
    protect_client: ProtectApiClient, name: str
) -> None:
    """``update_*_public`` keeps the cached object and gives it the new value."""
    family = _FAMILIES[name]
    cached = await _prime_with(protect_client, family)
    _respond(protect_client, family.payload)

    await getattr(protect_client, family.update)(family.payload["id"], name=NEW_NAME)

    store = getattr(protect_client.public_bootstrap, family.store)
    assert store[family.payload["id"]] is cached
    assert cached.name == NEW_NAME


@pytest.mark.asyncio()
@pytest.mark.parametrize("name", list(_FAMILIES))
async def test_update_method_for_uncached_device(
    protect_client: ProtectApiClient, name: str
) -> None:
    """An uncached device is not inserted, except bridges and viewers."""
    family = _FAMILIES[name]
    await _prime(protect_client)
    _respond(protect_client, family.payload)

    await getattr(protect_client, family.update)(family.payload["id"], name=NEW_NAME)

    store = getattr(protect_client.public_bootstrap, family.store)
    assert (family.payload["id"] in store) is family.inserts


@pytest.mark.asyncio()
@pytest.mark.parametrize("cached", [True, False])
@pytest.mark.parametrize("name", _SETTER_FAMILIES)
async def test_setter_applies_response_and_returns_object(
    protect_client: ProtectApiClient, name: str, cached: bool
) -> None:
    """``set_name`` gives the object the new value and returns that object."""
    family = _FAMILIES[name]
    if cached:
        obj = await _prime_with(protect_client, family)
    else:
        await _prime(protect_client)
        obj = _build(protect_client, family.cls, family.payload)
    mock = _respond(protect_client, family.payload)

    result = await obj.set_name(NEW_NAME)

    assert result is obj
    assert obj.name == NEW_NAME
    assert mock.call_args.kwargs["url"].endswith(family.payload["id"])


@pytest.mark.asyncio()
@pytest.mark.parametrize("name", list(_FAMILIES))
async def test_update_method_during_refresh_keeps_new_value(
    protect_client: ProtectApiClient, name: str
) -> None:
    """A refresh fetching the old value does not undo the PATCH response."""
    family = _FAMILIES[name]
    cached = await _prime_with(protect_client, family)
    release = _hold(
        protect_client,
        family.endpoint,
        [_build(protect_client, family.cls, family.payload)],
    )
    _respond(protect_client, family.payload)

    await _during_refresh(
        protect_client,
        release,
        lambda: getattr(protect_client, family.update)(
            family.payload["id"], name=NEW_NAME
        ),
    )

    store = getattr(protect_client.public_bootstrap, family.store)
    assert store[family.payload["id"]] is cached
    assert cached.name == NEW_NAME


@pytest.mark.asyncio()
@pytest.mark.parametrize("via_setter", [False, True])
async def test_siren_response_keeps_run_state(
    protect_client: ProtectApiClient, via_setter: bool
) -> None:
    """A PATCH response reporting idle leaves a running siren's status and timer."""
    family = _FAMILIES["siren"]
    siren_id = family.payload["id"]
    running = {
        **family.payload,
        "sirenStatus": {
            "isActive": True,
            "activatedAt": int(time.time() * 1000),
            "duration": 30000,
        },
    }
    await _prime_with(protect_client, family._replace(payload=running))
    siren = protect_client.public_bootstrap.sirens[siren_id]
    protect_client._schedule_siren_off(siren_id)
    timer = protect_client._siren_off_tasks.get(siren_id)
    assert timer is not None
    status = siren.siren_status
    new_volume = siren.volume + 1
    mock = AsyncMock(
        return_value={
            **deepcopy(family.payload),
            "volume": new_volume,
            "sirenStatus": {"isActive": False},
        }
    )
    protect_client.api_request_obj = mock  # type: ignore[method-assign]

    if via_setter:
        await siren.set_volume(new_volume)
    else:
        await protect_client.update_siren_public(siren_id, volume=new_volume)

    assert siren.volume == new_volume
    assert siren.siren_status is status
    assert protect_client._siren_off_tasks.get(siren_id) is timer
    protect_client._siren_off_tasks.cancel_all()


@pytest.mark.asyncio()
@pytest.mark.parametrize("name", list(_FAMILIES))
async def test_generic_mutation_path_is_blocked(
    protect_client: ProtectApiClient, name: str
) -> None:
    """``_api_update`` names the family without the ``Public`` prefix."""
    family = _FAMILIES[name]
    obj = _build(protect_client, family.cls, family.payload)
    label = family.cls.__name__.removeprefix("Public")
    with pytest.raises(BadRequest, match=f"^{label} mutations"):
        await obj._api_update({"name": NEW_NAME})
