"""Tests for HTTP 403 (``PermissionDenied``) handling on the public API."""

from __future__ import annotations

import logging
from copy import deepcopy
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest

import uiprotect
from uiprotect import ProtectApiClient
from uiprotect.data import PublicNVR
from uiprotect.exceptions import NotAuthorized, PermissionDenied

from .test_api_public import _NVR_RAW_BASE, _mock_update_public_endpoints
from .test_public_refresh import _tick

# label -> (mocked fetch, PublicBootstrap attribute)
_ENDPOINTS: dict[str, tuple[str, str]] = {
    "cameras": ("get_cameras_public", "cameras"),
    "lights": ("get_lights_public", "lights"),
    "chimes": ("get_chimes_public", "chimes"),
    "sensors": ("get_sensors_public", "sensors"),
    "sirens": ("get_sirens_public", "sirens"),
    "relays": ("get_relays_public", "relays"),
    "fobs": ("get_fobs_public", "fobs"),
    "speakers": ("get_speakers_public", "speakers"),
    "liveviews": ("_fetch_liveviews", "liveviews"),
    "bridges": ("get_bridges_public", "bridges"),
    "viewers": ("get_viewers_public", "viewers"),
    "ulp-users": ("get_ulp_users_public", "ulp_users"),
    "arm-profiles": ("_fetch_arm_profiles", "arm_profiles"),
    "external-arm-profiles": (
        "_fetch_external_arm_profiles",
        "external_arm_profiles",
    ),
}
_NOT_AUTHORIZED_TOLERATED = {"ulp-users", "external-arm-profiles"}


def _external_alarm_nvr(client: ProtectApiClient) -> PublicNVR:
    raw = deepcopy(_NVR_RAW_BASE)
    raw["featureFlags"] = {"useExternalAlarmManager": True}
    return PublicNVR.from_unifi_dict(**raw, api=client)


def _seed(client: ProtectApiClient) -> None:
    pb = client.public_bootstrap
    for _fetch, attr in _ENDPOINTS.values():
        getattr(pb, attr)["cached"] = Mock(
            id="cached", **{"siren_status.turn_off_at": None}
        )
    pb.link_stations["station"] = Mock(id="station", is_alarm_hub=False)
    pb.link_stations["hub"] = Mock(id="hub", is_alarm_hub=True)


async def _primed(client: ProtectApiClient, **overrides: Any) -> None:
    _mock_update_public_endpoints(
        client, get_nvr_public=AsyncMock(return_value=_external_alarm_nvr(client))
    )
    await client.update_public()
    _seed(client)
    _mock_update_public_endpoints(
        client,
        get_nvr_public=AsyncMock(return_value=_external_alarm_nvr(client)),
        **overrides,
    )


def _response(status: int) -> Mock:
    response = Mock()
    response.status = status
    response.url = "https://127.0.0.1/proxy/protect/api/nvr"
    return response


def test_permission_denied_is_exported() -> None:
    assert uiprotect.PermissionDenied is PermissionDenied
    assert issubclass(PermissionDenied, NotAuthorized)


@pytest.mark.asyncio()
@pytest.mark.parametrize("public", [True, False])
@pytest.mark.parametrize(
    ("status", "exc"), [(401, NotAuthorized), (403, PermissionDenied)]
)
async def test_request_maps_status(
    public: bool, status: int, exc: type[NotAuthorized]
) -> None:
    client = ProtectApiClient("127.0.0.1", 443, "user", "pw", api_key="key")
    with (
        patch.object(client, "request", new=AsyncMock(return_value=_response(status))),
        patch("uiprotect.api.get_response_reason", return_value="denied"),
        pytest.raises(NotAuthorized) as err,
    ):
        await client.api_request_raw("nvr", require_auth=False, public_api=public)
    assert type(err.value) is exc


@pytest.mark.asyncio()
@pytest.mark.parametrize("label", list(_ENDPOINTS))
async def test_update_public_skips_permission_denied_endpoint(
    protect_client: ProtectApiClient, label: str
) -> None:
    fetch, attr = _ENDPOINTS[label]
    await _primed(protect_client, **{fetch: AsyncMock(side_effect=PermissionDenied())})

    pb = await protect_client.update_public()

    assert list(getattr(pb, attr)) == ["cached"]
    for _fetch, other_attr in _ENDPOINTS.values():
        if other_attr != attr:
            assert getattr(pb, other_attr) == {}
    assert pb.link_stations == {}
    assert protect_client._public_failed_endpoints == frozenset()


@pytest.mark.asyncio()
@pytest.mark.parametrize("label", list(_ENDPOINTS))
async def test_update_public_not_authorized_endpoint(
    protect_client: ProtectApiClient, label: str
) -> None:
    fetch, attr = _ENDPOINTS[label]
    await _primed(protect_client, **{fetch: AsyncMock(side_effect=NotAuthorized())})

    if label in _NOT_AUTHORIZED_TOLERATED:
        pb = await protect_client.update_public()
        assert list(getattr(pb, attr)) == ["cached"]
        assert pb.cameras == {}
    else:
        with pytest.raises(NotAuthorized):
            await protect_client.update_public()
        assert "cached" in protect_client.public_bootstrap.cameras


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    ("fetch", "kept"),
    [("get_link_stations_public", "station"), ("get_alarm_hubs_public", "hub")],
)
async def test_update_public_link_station_permission_denied(
    protect_client: ProtectApiClient, fetch: str, kept: str
) -> None:
    applied = Mock(id="new", is_alarm_hub=kept == "station")
    other = (
        "get_alarm_hubs_public"
        if fetch == "get_link_stations_public"
        else "get_link_stations_public"
    )
    await _primed(
        protect_client,
        **{
            fetch: AsyncMock(side_effect=PermissionDenied()),
            other: AsyncMock(return_value=[applied]),
        },
    )
    pb = await protect_client.update_public()

    assert sorted(pb.link_stations) == sorted([kept, "new"])


@pytest.mark.asyncio()
async def test_update_public_nvr_permission_denied_raises(
    protect_client: ProtectApiClient,
) -> None:
    _mock_update_public_endpoints(
        protect_client, get_nvr_public=AsyncMock(side_effect=PermissionDenied())
    )
    with pytest.raises(PermissionDenied):
        await protect_client.update_public()
    assert protect_client.has_public_bootstrap is False


@pytest.mark.asyncio()
async def test_resync_with_permission_denied_endpoint_succeeds(
    protect_client: ProtectApiClient,
) -> None:
    await _primed(
        protect_client, _fetch_arm_profiles=AsyncMock(side_effect=PermissionDenied())
    )
    protect_client._refresh_all_cached_rtsps = AsyncMock()  # type: ignore[method-assign]
    results: list[bool] = []
    protect_client.subscribe_public_resync(results.append)

    await protect_client._resync_public_bootstrap()

    assert results == [True]
    assert protect_client._public_resync_retry_timer is None


def _warnings(caplog: pytest.LogCaptureFixture, label: str) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING and label in r.getMessage()
    ]


@pytest.mark.asyncio()
@pytest.mark.parametrize("label", ["arm-profiles", "liveviews"])
@pytest.mark.parametrize("refresh_first", [False, True])
async def test_permission_denied_warns_once_per_client(
    protect_client: ProtectApiClient,
    caplog: pytest.LogCaptureFixture,
    label: str,
    refresh_first: bool,
) -> None:
    fetch, store = _ENDPOINTS[label]
    await _primed(protect_client, **{fetch: AsyncMock(side_effect=PermissionDenied())})

    async def _refresh_turn() -> None:
        while await _tick(protect_client) != store:
            pass

    with caplog.at_level(logging.DEBUG, logger="uiprotect.api"):
        if refresh_first:
            await _refresh_turn()
        await protect_client.update_public()
        await protect_client.update_public()
        if not refresh_first:
            await _refresh_turn()

    assert len(_warnings(caplog, label)) == 1
    assert "still not permitted" in caplog.text
    assert label not in protect_client._public_refresh_failing
    assert list(getattr(protect_client.public_bootstrap, store)) == ["cached"]
    await protect_client.close_session()


@pytest.mark.asyncio()
@pytest.mark.parametrize("label", ["ulp-users", "external-arm-profiles"])
async def test_permission_denied_tolerated_labels_never_warn(
    protect_client: ProtectApiClient,
    caplog: pytest.LogCaptureFixture,
    label: str,
) -> None:
    fetch, store = _ENDPOINTS[label]
    await _primed(protect_client, **{fetch: AsyncMock(side_effect=PermissionDenied())})

    with caplog.at_level(logging.DEBUG, logger="uiprotect.api"):
        await protect_client.update_public()
        while await _tick(protect_client) != store:
            pass

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert label not in protect_client._public_refresh_failing
    await protect_client.close_session()
