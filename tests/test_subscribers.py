"""Tests for the subscriber lists every ``subscribe_*`` method shares."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest

from tests.test_api_devices_public import CAMERA_ID, _camera_payload
from uiprotect._subscribers import Subscribers
from uiprotect.api import ProtectApiClient
from uiprotect.data import RTSPSStreams
from uiprotect.data.public_bootstrap import PublicBootstrap, PublicStoreChange
from uiprotect.data.public_devices import PublicCamera
from uiprotect.data.public_event import PublicEvent
from uiprotect.data.types import EventType
from uiprotect.data.websocket import WSAction, WSSubscriptionMessage
from uiprotect.websocket import WebsocketState

if TYPE_CHECKING:
    from uiprotect.devices import ProtectDeviceChange

_Subscribe = Callable[[ProtectApiClient, Callable[..., None]], Callable[[], None]]
_Fire = Callable[[ProtectApiClient], Awaitable[None]]


def _make_client() -> ProtectApiClient:
    client = ProtectApiClient(
        host="127.0.0.1",
        port=443,
        username="u",
        password="p",  # noqa: S106
        verify_ssl=False,
        store_sessions=False,
    )
    client._public_bootstrap = PublicBootstrap()
    camera = PublicCamera.from_unifi_dict(api=client, **_camera_payload())
    client._public_bootstrap.cameras[CAMERA_ID] = camera
    client._get_websocket = Mock()  # type: ignore[method-assign]
    client._get_events_websocket = Mock()  # type: ignore[method-assign]
    client._get_devices_websocket = Mock()  # type: ignore[method-assign]
    client.update_public = AsyncMock()  # type: ignore[method-assign]
    return client


def _message() -> WSSubscriptionMessage:
    return WSSubscriptionMessage(
        action=WSAction.UPDATE,
        new_update_id="1",
        changed_data={"name": "x"},
    )


def _camera_update(client: ProtectApiClient) -> WSSubscriptionMessage:
    return WSSubscriptionMessage(
        action=WSAction.UPDATE,
        new_update_id="1",
        changed_data={"modelKey": "camera", "id": CAMERA_ID, "name": "x"},
        new_obj=client.public_bootstrap.cameras[CAMERA_ID],
    )


def _event_add(client: ProtectApiClient) -> WSSubscriptionMessage:
    event = PublicEvent(
        api=client,
        id="ev-1",
        type=EventType.MOTION,
        start=datetime(2026, 1, 1, tzinfo=UTC),
        device_id=CAMERA_ID,
    )
    return WSSubscriptionMessage(
        action=WSAction.ADD,
        new_update_id="1",
        changed_data={"id": "ev-1"},
        new_obj=event,
    )


async def _fire_ws(client: ProtectApiClient) -> None:
    client.emit_message(_message())


async def _fire_events_ws(client: ProtectApiClient) -> None:
    client.emit_events_message(_message())


async def _fire_devices_ws(client: ProtectApiClient) -> None:
    client.emit_devices_message(_message())


async def _fire_ws_state(client: ProtectApiClient) -> None:
    client._on_websocket_state_change(WebsocketState.DISCONNECTED)


async def _fire_events_ws_state(client: ProtectApiClient) -> None:
    client._on_events_websocket_state_change(WebsocketState.DISCONNECTED)


async def _fire_devices_ws_state(client: ProtectApiClient) -> None:
    client._on_devices_websocket_state_change(WebsocketState.DISCONNECTED)


async def _fire_public_resync(client: ProtectApiClient) -> None:
    await client._resync_public_bootstrap()


async def _fire_external_arm_live(client: ProtectApiClient) -> None:
    client._external_arm_live_notified = True
    client._report_external_arm_live()


async def _fire_public_store(client: ProtectApiClient) -> None:
    client._emit_public_store_change(
        PublicStoreChange(
            store="liveviews",
            added=frozenset({"lv-1"}),
            removed=frozenset(),
            updated=frozenset(),
        )
    )


async def _fire_events(client: ProtectApiClient) -> None:
    client.emit_events_message(_event_add(client))


async def _fire_devices(client: ProtectApiClient) -> None:
    client.emit_devices_message(_camera_update(client))


SUBSCRIPTIONS: list[tuple[_Subscribe, _Fire]] = [
    (ProtectApiClient.subscribe_websocket, _fire_ws),
    (ProtectApiClient.subscribe_events_websocket, _fire_events_ws),
    (ProtectApiClient.subscribe_devices_websocket, _fire_devices_ws),
    (ProtectApiClient.subscribe_websocket_state, _fire_ws_state),
    (ProtectApiClient.subscribe_events_websocket_state, _fire_events_ws_state),
    (ProtectApiClient.subscribe_devices_websocket_state, _fire_devices_ws_state),
    (ProtectApiClient.subscribe_public_resync, _fire_public_resync),
    (ProtectApiClient.subscribe_external_arm_profiles_live, _fire_external_arm_live),
    (ProtectApiClient.subscribe_public_store_changes, _fire_public_store),
    (ProtectApiClient.subscribe_events, _fire_events),
    (ProtectApiClient.subscribe_devices, _fire_devices),
]
IDS = [subscribe.__name__ for subscribe, _ in SUBSCRIPTIONS]


@pytest.mark.asyncio
@pytest.mark.parametrize(("subscribe", "fire"), SUBSCRIPTIONS, ids=IDS)
async def test_self_unsubscribe_does_not_skip_next(
    subscribe: _Subscribe, fire: _Fire
) -> None:
    """A callback unsubscribing itself leaves the next one notified."""
    client = _make_client()
    first_calls: list[tuple[Any, ...]] = []
    second_calls: list[tuple[Any, ...]] = []

    def first(*args: Any) -> None:
        first_calls.append(args)
        unsub_first()

    unsub_first = subscribe(client, first)
    subscribe(client, lambda *args: second_calls.append(args))

    await fire(client)
    assert len(first_calls) == 1
    assert len(second_calls) == 1

    await fire(client)
    assert len(first_calls) == 1
    assert len(second_calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("subscribe", "fire"), SUBSCRIPTIONS, ids=IDS)
async def test_raising_callback_does_not_skip_next(
    subscribe: _Subscribe, fire: _Fire, caplog: pytest.LogCaptureFixture
) -> None:
    """A raising callback is logged and the next one is still notified."""
    client = _make_client()
    second_calls: list[tuple[Any, ...]] = []

    def first(*args: Any) -> None:
        raise RuntimeError("boom")

    subscribe(client, first)
    subscribe(client, lambda *args: second_calls.append(args))

    with caplog.at_level("ERROR"):
        await fire(client)
    assert len(second_calls) == 1
    assert "boom" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("subscribe", "fire"), SUBSCRIPTIONS, ids=IDS)
async def test_unsubscribe_twice_is_noop(subscribe: _Subscribe, fire: _Fire) -> None:
    """Calling the unsubscribe function twice neither raises nor drops others."""
    client = _make_client()
    calls: list[tuple[Any, ...]] = []
    other_calls: list[tuple[Any, ...]] = []

    unsub = subscribe(client, lambda *args: calls.append(args))
    subscribe(client, lambda *args: other_calls.append(args))
    unsub()
    unsub()

    await fire(client)
    assert calls == []
    assert len(other_calls) == 1


@pytest.mark.asyncio
# The typed subscribe_events / subscribe_devices handles remove by equality.
@pytest.mark.parametrize(("subscribe", "fire"), SUBSCRIPTIONS[:-2], ids=IDS[:-2])
async def test_repeated_unsubscribe_keeps_equal_registration(
    subscribe: _Subscribe, fire: _Fire
) -> None:
    """A repeated unsubscribe leaves another registration of the callback."""
    client = _make_client()
    calls: list[tuple[Any, ...]] = []

    def callback(*args: Any) -> None:
        calls.append(args)

    unsub = subscribe(client, callback)
    subscribe(client, callback)
    unsub()
    unsub()

    await fire(client)
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subscribe", "get_websocket"),
    [
        (ProtectApiClient.subscribe_websocket, "_get_websocket"),
        (ProtectApiClient.subscribe_events_websocket, "_get_events_websocket"),
        (ProtectApiClient.subscribe_devices_websocket, "_get_devices_websocket"),
    ],
)
async def test_websocket_stopped_once_with_last_subscriber(
    subscribe: _Subscribe, get_websocket: str
) -> None:
    """The websocket stops once, after its last subscriber is removed."""
    client = _make_client()
    ws = getattr(client, get_websocket).return_value

    unsub_a = subscribe(client, lambda msg: None)
    unsub_b = subscribe(client, lambda msg: None)
    assert ws.start.call_count == 2

    unsub_a()
    unsub_a()
    ws.stop.assert_not_called()

    unsub_b()
    unsub_b()
    ws.stop.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("typed_first", [True, False])
async def test_rtsps_update_keeps_raw_changed_data(typed_first: bool) -> None:
    """The typed devices dispatcher leaves the nested raw ``changed_data`` intact."""
    client = _make_client()
    camera = client.public_bootstrap.cameras[CAMERA_ID]
    streams = RTSPSStreams(
        high="rtsps://192.168.1.1:7441/high", low="rtsps://192.168.1.1:7441/low"
    )
    raw: list[WSSubscriptionMessage] = []
    typed: list[ProtectDeviceChange] = []

    if typed_first:
        client.subscribe_devices(typed.append)
        client.subscribe_devices_websocket(raw.append)
    else:
        client.subscribe_devices_websocket(raw.append)
        client.subscribe_devices(typed.append)

    client.emit_devices_message(client._build_rtsps_update(camera, streams))

    assert raw[0].changed_data["rtsps_streams"] == {
        "high": "rtsps://192.168.1.1:7441/high",
        "low": "rtsps://192.168.1.1:7441/low",
    }
    assert typed[0].changed_fields == {"rtsps_streams"}


def test_subscribers_discard_reports_membership() -> None:
    """``discard`` returns whether the callback was subscribed."""
    subscribers: Subscribers[[int]] = Subscribers("test")
    callback = Mock()

    subscribers.subscribe(callback)
    assert subscribers == [callback]
    assert subscribers.discard(callback) is True
    assert subscribers.discard(callback) is False

    subscribers.notify(1)
    callback.assert_not_called()


def test_subscribers_notify_passes_arguments(caplog: pytest.LogCaptureFixture) -> None:
    """``notify`` passes its arguments and logs a raising callback with its name."""
    subscribers: Subscribers[[int, str]] = Subscribers("test")
    callback = Mock()
    subscribers.subscribe(Mock(side_effect=RuntimeError("boom")))
    subscribers.subscribe(callback)

    subscribers.notify(1, "a")

    callback.assert_called_once_with(1, "a")
    assert "Exception while running test handler" in caplog.text


def test_subscribers_unsubscribe_is_one_shot() -> None:
    """A repeated unsubscribe keeps another registration of the same callback."""
    subscribers: Subscribers[[int]] = Subscribers("test")
    callback = Mock()
    on_discard = Mock()

    unsub = subscribers.subscribe(callback, on_discard)
    subscribers.subscribe(callback)
    unsub()
    unsub()

    assert subscribers == [callback]
    on_discard.assert_called_once_with()
