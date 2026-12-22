"""``update_public`` does not merge over cached objects the library wrote meanwhile."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from uiprotect.data import (
    PublicBridge,
    PublicCamera,
    PublicChime,
    PublicNVR,
    PublicViewer,
    Siren,
)
from uiprotect.data.types import ModelType, NvrArmModeStatus
from uiprotect.data.websocket import WSAction, WSSubscriptionMessage

from .test_api_public import (
    _NVR_RAW_BASE,
    BRIDGE_ID,
    LIVEVIEW_ID,
    VIEWER_ID,
    _arm_mode_raw,
    _bridge_raw,
    _viewer_raw,
)
from .test_public_refetch_merge import (
    CAMERA_PAYLOAD,
    CHIME_PAYLOAD,
    SIREN_PAYLOAD,
    STREAMS,
    _build,
    _capture,
    _prime,
    _refetch,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from uiprotect import ProtectApiClient

CHIME_ID = CHIME_PAYLOAD["id"]
CAMERA_ID = CAMERA_PAYLOAD["id"]
SIREN_ID = SIREN_PAYLOAD["id"]
NEW_LIVEVIEW_ID = "d65bb41c14d6aa92bfa4a6d2"


@pytest.fixture(autouse=True)
def _no_stream_retries(protect_client: ProtectApiClient) -> Iterator[None]:
    protect_client.get_camera_rtsps_streams = AsyncMock(return_value=STREAMS)  # type: ignore[method-assign]
    with patch("uiprotect.api.RTSPS_PRIME_RETRIES", 0):
        yield


def _ring(volume_a: int, volume_b: int) -> list[dict[str, Any]]:
    return [
        {"cameraId": "cam1", "repeatTimes": 1, "ringtoneId": "rt1", "volume": volume_a},
        {"cameraId": "cam2", "repeatTimes": 1, "ringtoneId": "rt1", "volume": volume_b},
    ]


def _chime(client: ProtectApiClient, volume_a: int, volume_b: int) -> PublicChime:
    return _build(
        client,
        PublicChime,
        {**CHIME_PAYLOAD, "ringSettings": _ring(volume_a, volume_b)},
    )


def _nvr(client: ProtectApiClient, name: str, status: str) -> PublicNVR:
    raw = {**deepcopy(_NVR_RAW_BASE), "name": name, "armMode": _arm_mode_raw(status)}
    return PublicNVR.from_unifi_dict(**raw, api=client)


def _hold(client: ProtectApiClient, endpoint: str, value: Any) -> asyncio.Event:
    """Make ``endpoint`` wait for the returned event before answering."""
    release = asyncio.Event()

    async def fetch(*_args: Any) -> Any:
        await release.wait()
        return value

    setattr(client, endpoint, AsyncMock(side_effect=fetch))
    return release


async def _during_refresh(
    client: ProtectApiClient,
    release: asyncio.Event,
    write: Callable[[], Awaitable[Any]],
) -> None:
    """Run ``write`` while ``update_public`` waits for a held endpoint."""
    task = asyncio.create_task(client.update_public())
    await asyncio.sleep(0)
    await write()
    release.set()
    await task


def _frames(captured: list[WSSubscriptionMessage]) -> list[tuple[WSAction, str]]:
    return [(msg.action, msg.new_update_id) for msg in captured]


@pytest.mark.asyncio()
async def test_chime_volume_set_during_refresh_is_sent_by_the_next_patch(
    protect_client: ProtectApiClient,
) -> None:
    """The second PATCH sends the volume the first one set for the other camera."""
    client = protect_client
    await _prime(client, get_chimes_public=[_chime(client, 10, 10)])
    chime = client.public_bootstrap.chimes[CHIME_ID]
    release = _hold(client, "get_chimes_public", [_chime(client, 10, 10)])
    client.update_chime_public = AsyncMock(return_value=_chime(client, 80, 10))  # type: ignore[method-assign]
    captured = _capture(client)

    await _during_refresh(
        client, release, lambda: chime.set_volume_for_camera("cam1", 80)
    )

    assert client.public_bootstrap.chimes[CHIME_ID] is chime
    assert chime.get_ring_setting("cam1").volume == 80
    assert captured == []
    client.update_chime_public = AsyncMock(return_value=_chime(client, 80, 50))  # type: ignore[method-assign]
    await chime.set_volume_for_camera("cam2", 50)
    body = client.update_chime_public.call_args.kwargs["ring_settings"]
    assert [entry["volume"] for entry in body] == [80, 50]


@pytest.mark.asyncio()
async def test_other_devices_of_the_list_still_merge(
    protect_client: ProtectApiClient,
) -> None:
    """Only the written chime is skipped; another one in the list merges."""
    client = protect_client
    other = {**CHIME_PAYLOAD, "id": "chime2", "ringSettings": _ring(10, 10)}
    await _prime(
        client,
        get_chimes_public=[_chime(client, 10, 10), _build(client, PublicChime, other)],
    )
    chime = client.public_bootstrap.chimes[CHIME_ID]
    release = _hold(
        client,
        "get_chimes_public",
        [
            _chime(client, 10, 10),
            _build(client, PublicChime, {**other, "name": "Renamed"}),
        ],
    )
    client.update_chime_public = AsyncMock(return_value=_chime(client, 80, 10))  # type: ignore[method-assign]
    captured = _capture(client)

    await _during_refresh(
        client, release, lambda: chime.set_volume_for_camera("cam1", 80)
    )

    assert chime.get_ring_setting("cam1").volume == 80
    assert client.public_bootstrap.chimes["chime2"].name == "Renamed"
    assert _frames(captured) == [(WSAction.UPDATE, "chime2")]
    assert captured[0].changed_data["name"] == "Renamed"


@pytest.mark.asyncio()
async def test_write_before_refresh_does_not_block_a_newer_fetch(
    protect_client: ProtectApiClient,
) -> None:
    """A write that precedes the refresh lets the fetched value merge."""
    client = protect_client
    await _prime(client, get_chimes_public=[_chime(client, 10, 10)])
    chime = client.public_bootstrap.chimes[CHIME_ID]
    client.update_chime_public = AsyncMock(return_value=_chime(client, 80, 10))  # type: ignore[method-assign]
    await chime.set_volume_for_camera("cam1", 80)
    _refetch(client, "get_chimes_public", [_chime(client, 30, 10)])
    captured = _capture(client)

    await client.update_public()

    assert chime.get_ring_setting("cam1").volume == 30
    assert _frames(captured) == [(WSAction.UPDATE, CHIME_ID)]


@pytest.mark.asyncio()
@pytest.mark.parametrize("first_fails", [False, True])
async def test_write_protects_only_the_running_refresh(
    protect_client: ProtectApiClient, first_fails: bool
) -> None:
    """The next refresh merges the written object again, also after a failure."""
    client = protect_client
    await _prime(client, get_chimes_public=[_chime(client, 10, 10)])
    chime = client.public_bootstrap.chimes[CHIME_ID]
    release = _hold(client, "get_chimes_public", [_chime(client, 10, 10)])
    if first_fails:
        client.get_nvr_public = AsyncMock(side_effect=ValueError("boom"))  # type: ignore[method-assign]
    client.update_chime_public = AsyncMock(return_value=_chime(client, 80, 10))  # type: ignore[method-assign]

    if first_fails:
        with pytest.raises(ValueError, match="boom"):
            await _during_refresh(
                client, release, lambda: chime.set_volume_for_camera("cam1", 80)
            )
        client.get_nvr_public = AsyncMock(return_value=_nvr(client, "NVR", "disabled"))  # type: ignore[method-assign]
    else:
        await _during_refresh(
            client, release, lambda: chime.set_volume_for_camera("cam1", 80)
        )
    assert chime.get_ring_setting("cam1").volume == 80
    assert client._public_writes is None
    _refetch(client, "get_chimes_public", [_chime(client, 30, 10)])

    await client.update_public()

    assert chime.get_ring_setting("cam1").volume == 30


@pytest.mark.asyncio()
async def test_setter_on_an_uncached_object_does_not_protect_the_cached_one(
    protect_client: ProtectApiClient,
) -> None:
    """A stale chime's setter leaves the refresh merging the cached chime."""
    client = protect_client
    await _prime(client, get_chimes_public=[_chime(client, 10, 10)])
    stale = client.public_bootstrap.chimes[CHIME_ID]
    cached = _chime(client, 10, 10)
    client.public_bootstrap.chimes[CHIME_ID] = cached
    release = _hold(client, "get_chimes_public", [_chime(client, 30, 10)])
    client.update_chime_public = AsyncMock(return_value=_chime(client, 80, 10))  # type: ignore[method-assign]
    captured = _capture(client)

    await _during_refresh(
        client, release, lambda: stale.set_volume_for_camera("cam1", 80)
    )

    assert client.public_bootstrap.chimes[CHIME_ID] is cached
    assert cached.get_ring_setting("cam1").volume == 30
    assert _frames(captured) == [(WSAction.UPDATE, CHIME_ID)]


@pytest.mark.asyncio()
@pytest.mark.parametrize("cached", [True, False])
async def test_viewer_liveview_set_during_refresh_stays(
    protect_client: ProtectApiClient, cached: bool
) -> None:
    """A refresh with the old liveview keeps the new one and announces only the PATCH."""
    client = protect_client
    old = _viewer_raw()
    await _prime(
        client,
        get_viewers_public=[PublicViewer.from_unifi_dict(**old, api=client)]
        if cached
        else [],
    )
    release = _hold(
        client,
        "get_viewers_public",
        [PublicViewer.from_unifi_dict(**old, api=client)],
    )
    client.api_request_obj = AsyncMock(  # type: ignore[method-assign]
        return_value=_viewer_raw(liveview=NEW_LIVEVIEW_ID)
    )
    captured = _capture(client)

    await _during_refresh(
        client,
        release,
        lambda: client.update_viewer_public(VIEWER_ID, liveview=NEW_LIVEVIEW_ID),
    )

    viewer = client.public_bootstrap.viewers[VIEWER_ID]
    assert viewer.liveview_id == NEW_LIVEVIEW_ID
    assert _frames(captured) == [
        (WSAction.UPDATE if cached else WSAction.ADD, VIEWER_ID)
    ]
    assert captured[0].new_obj is viewer
    assert old["liveview"] == LIVEVIEW_ID


@pytest.mark.asyncio()
async def test_bridge_renamed_during_refresh_stays(
    protect_client: ProtectApiClient,
) -> None:
    """The PATCH merges into the cached bridge, and the refresh keeps it."""
    client = protect_client
    await _prime(
        client,
        get_bridges_public=[PublicBridge.from_unifi_dict(**_bridge_raw(), api=client)],
    )
    bridge = client.public_bootstrap.bridges[BRIDGE_ID]
    release = _hold(
        client,
        "get_bridges_public",
        [PublicBridge.from_unifi_dict(**_bridge_raw(), api=client)],
    )
    client.api_request_obj = AsyncMock(return_value=_bridge_raw(name="New"))  # type: ignore[method-assign]
    captured = _capture(client)
    returned: list[PublicBridge] = []

    async def write() -> None:
        returned.append(await client.update_bridge_public(BRIDGE_ID, name="New"))

    await _during_refresh(client, release, write)

    assert client.public_bootstrap.bridges[BRIDGE_ID] is bridge
    assert returned == [bridge]
    assert bridge.name == "New"
    assert captured == []


@pytest.mark.asyncio()
async def test_uncached_bridge_set_during_refresh_stays(
    protect_client: ProtectApiClient,
) -> None:
    """A bridge the PATCH cached is not merged by the running refresh."""
    client = protect_client
    await _prime(client)
    release = _hold(
        client,
        "get_bridges_public",
        [PublicBridge.from_unifi_dict(**_bridge_raw(), api=client)],
    )
    client.api_request_obj = AsyncMock(return_value=_bridge_raw(name="New"))  # type: ignore[method-assign]

    await _during_refresh(
        client, release, lambda: client.update_bridge_public(BRIDGE_ID, name="New")
    )

    assert client.public_bootstrap.bridges[BRIDGE_ID].name == "New"


@pytest.mark.asyncio()
async def test_viewer_cached_during_refresh_that_predates_it_is_not_removed(
    protect_client: ProtectApiClient,
) -> None:
    """A fetch without the viewer the PATCH cached keeps it and announces no remove."""
    client = protect_client
    await _prime(client)
    release = _hold(client, "get_viewers_public", [])
    client.api_request_obj = AsyncMock(return_value=_viewer_raw())  # type: ignore[method-assign]
    captured = _capture(client)

    await _during_refresh(
        client, release, lambda: client.update_viewer_public(VIEWER_ID, name="New")
    )

    assert VIEWER_ID in client.public_bootstrap.viewers
    assert _frames(captured) == [(WSAction.ADD, VIEWER_ID)]


@pytest.mark.asyncio()
async def test_get_bridge_merges_into_the_cached_bridge(
    protect_client: ProtectApiClient,
) -> None:
    """``get_bridge_public`` keeps the cached object and does not protect it."""
    client = protect_client
    await _prime(
        client,
        get_bridges_public=[PublicBridge.from_unifi_dict(**_bridge_raw(), api=client)],
    )
    bridge = client.public_bootstrap.bridges[BRIDGE_ID]
    release = _hold(
        client,
        "get_bridges_public",
        [PublicBridge.from_unifi_dict(**_bridge_raw(name="Fetched"), api=client)],
    )
    client.api_request_obj = AsyncMock(return_value=_bridge_raw(name="Got"))  # type: ignore[method-assign]

    async def write() -> None:
        assert await client.get_bridge_public(BRIDGE_ID) is bridge
        assert bridge.name == "Got"

    await _during_refresh(client, release, write)

    assert client.public_bootstrap.bridges[BRIDGE_ID] is bridge
    assert bridge.name == "Fetched"


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    ("call", "status", "profile_id"),
    [
        ("enable_arm_alarm_public", NvrArmModeStatus.ARMING, None),
        ("disable_arm_alarm_public", NvrArmModeStatus.DISABLED, None),
        ("set_current_arm_profile_public", NvrArmModeStatus.ARMED, "profile"),
    ],
)
async def test_arm_mode_set_during_refresh_stays(
    protect_client: ProtectApiClient,
    call: str,
    status: NvrArmModeStatus,
    profile_id: str | None,
) -> None:
    """``arm_mode`` keeps the alarm write; the other NVR fields merge and announce."""
    client = protect_client
    await _prime(client, get_nvr_public=_nvr(client, "NVR", "armed"))
    nvr = client.public_bootstrap.nvr
    release = _hold(client, "get_nvr_public", _nvr(client, "Renamed", "armed"))
    client.api_request_raw = AsyncMock(return_value=b"")  # type: ignore[method-assign]
    captured = _capture(client)
    args = (profile_id,) if profile_id is not None else ()

    await _during_refresh(client, release, lambda: getattr(client, call)(*args))

    assert client.public_bootstrap.nvr is nvr
    assert nvr.name == "Renamed"
    assert nvr.arm_mode.status is status
    assert nvr.arm_mode.arm_profile_id == profile_id
    assert _frames(captured) == [(WSAction.UPDATE, nvr.id)]
    assert captured[0].changed_data["name"] == "Renamed"
    assert "armMode" not in captured[0].changed_data


@pytest.mark.asyncio()
async def test_arm_mode_changed_without_alarm_write_merges_and_announces(
    protect_client: ProtectApiClient,
) -> None:
    """Without an alarm method call, a fetched ``arm_mode`` merges and announces."""
    client = protect_client
    await _prime(client, get_nvr_public=_nvr(client, "NVR", "armed"))
    nvr = client.public_bootstrap.nvr
    _refetch(client, "get_nvr_public", _nvr(client, "NVR", "disabled"))
    captured = _capture(client)

    await client.update_public()

    assert client.public_bootstrap.nvr is nvr
    assert nvr.arm_mode.status is NvrArmModeStatus.DISABLED
    assert _frames(captured) == [(WSAction.UPDATE, nvr.id)]
    assert "armMode" in captured[0].changed_data


@pytest.mark.asyncio()
async def test_delete_streams_while_refresh_loads_them(
    protect_client: ProtectApiClient,
) -> None:
    """Streams deleted while the refresh loads them stay unset until the next one."""
    client = protect_client
    await _prime(
        client,
        get_cameras_public=[
            PublicCamera.from_unifi_dict(api=client, **deepcopy(CAMERA_PAYLOAD))
        ],
    )
    camera = client.public_bootstrap.cameras[CAMERA_ID]
    camera.rtsps_streams = None
    started = asyncio.Event()
    release = asyncio.Event()

    async def fetch(_camera_id: str) -> Any:
        started.set()
        await release.wait()
        return STREAMS

    client.get_camera_rtsps_streams = AsyncMock(side_effect=fetch)  # type: ignore[method-assign]
    client.api_request_raw = AsyncMock(return_value=b"")  # type: ignore[method-assign]
    captured = _capture(client)
    task = asyncio.create_task(client.update_public())
    await started.wait()

    assert await client.delete_camera_rtsps_streams(CAMERA_ID, "high")
    release.set()
    await task

    assert camera.rtsps_streams is None
    assert captured == []
    client.get_camera_rtsps_streams = AsyncMock(return_value=STREAMS)  # type: ignore[method-assign]
    await client.update_public()
    assert camera.rtsps_streams is STREAMS


@pytest.mark.asyncio()
async def test_delete_streams_while_the_background_request_loads_them(
    protect_client: ProtectApiClient,
) -> None:
    """The single-camera stream request does not write after a delete."""
    client = protect_client
    await _prime(
        client,
        get_cameras_public=[
            PublicCamera.from_unifi_dict(api=client, **deepcopy(CAMERA_PAYLOAD))
        ],
    )
    camera = client.public_bootstrap.cameras[CAMERA_ID]
    camera.rtsps_streams = None
    started = asyncio.Event()
    release = asyncio.Event()

    async def fetch(_camera_id: str) -> Any:
        started.set()
        await release.wait()
        return STREAMS

    client.get_camera_rtsps_streams = AsyncMock(side_effect=fetch)  # type: ignore[method-assign]
    client.api_request_raw = AsyncMock(return_value=b"")  # type: ignore[method-assign]
    captured = _capture(client)
    client._schedule_rtsps_refresh(CAMERA_ID)
    task = client._rtsps_refresh_tasks[CAMERA_ID]
    await started.wait()

    assert await client.delete_camera_rtsps_streams(CAMERA_ID, "high")
    release.set()
    await task

    assert camera.rtsps_streams is None
    assert captured == []
    client.get_camera_rtsps_streams = AsyncMock(return_value=STREAMS)  # type: ignore[method-assign]
    await client.update_public()
    assert camera.rtsps_streams is STREAMS


@pytest.mark.asyncio()
async def test_hanging_stream_request_does_not_hold_back_other_new_cameras(
    protect_client: ProtectApiClient,
) -> None:
    """A disconnected camera and one whose request fails are added first."""
    client = protect_client
    await _prime(client, get_sirens_public=[_build(client, Siren, SIREN_PAYLOAD)])
    release = asyncio.Event()

    async def fetch(camera_id: str) -> Any:
        if camera_id == "failing":
            raise ValueError("boom")
        await release.wait()
        return STREAMS

    def camera(camera_id: str, **fields: Any) -> PublicCamera:
        payload = {**deepcopy(CAMERA_PAYLOAD), "id": camera_id, **fields}
        return PublicCamera.from_unifi_dict(api=client, **payload)

    client.get_camera_rtsps_streams = AsyncMock(side_effect=fetch)  # type: ignore[method-assign]
    _refetch(
        client,
        "get_cameras_public",
        [
            camera("hanging"),
            camera("offline", state="DISCONNECTED"),
            camera("failing"),
        ],
    )
    captured = _capture(client)
    task = asyncio.create_task(client.update_public())
    for _ in range(100):
        if len(captured) == 2:
            break
        await asyncio.sleep(0)

    assert not task.done()
    assert sorted(_frames(captured)) == [
        (WSAction.ADD, "failing"),
        (WSAction.ADD, "offline"),
    ]
    release.set()
    await task
    assert _frames(captured)[2:] == [(WSAction.ADD, "hanging")]
    assert client.public_bootstrap.get(ModelType.CAMERA, "hanging").rtsps_streams is (
        STREAMS
    )
