import asyncio
import json
from decimal import Decimal
from unittest.mock import Mock

import pytest
from asgiref.testing import ApplicationCommunicator
from django.test import RequestFactory, override_settings

from inertia import LiveChannel, LiveListener, defer, live, merge, optional, render


def test_live_metadata_survives_deferred_and_optional_props():
    listener = LiveListener(LiveChannel("orders.1"), "order.updated", "order.shipped")
    loader = Mock(return_value=3)
    props = {
        "order": {"count": defer(loader).live(listener, throttle=0)},
        "details": optional(loader).live(listener),
    }
    request = RequestFactory().get("/orders/1", HTTP_X_INERTIA="true")
    request.session = {}
    page = json.loads(render(request, "Orders/Show", props).content)
    listener_data = {
        "channel": {"type": "private", "name": "orders.1"},
        "events": ["order.updated", "order.shipped"],
    }
    assert page["props"] == {}
    assert page["deferredProps"] == {"default": ["order.count"]}
    assert page["liveProps"] == {
        "order.count": {"listeners": [listener_data], "throttle": 0},
        "details": {"listeners": [listener_data]},
    }
    loader.assert_not_called()

    request = RequestFactory().get(
        "/orders/1",
        HTTP_X_INERTIA="true",
        HTTP_X_INERTIA_PARTIAL_COMPONENT="Orders/Show",
        HTTP_X_INERTIA_PARTIAL_DATA="order.count",
    )
    request.session = {}
    partial = json.loads(render(request, "Orders/Show", props).content)
    assert partial["props"] == {"order": {"count": 3}}
    assert partial["liveProps"] == {"order.count": page["liveProps"]["order.count"]}
    loader.assert_called_once()


def test_rescued_partial_reload_omits_only_the_failed_props_live_listeners():
    listener = LiveListener(LiveChannel("orders.1"), "order.updated")
    loader = Mock(side_effect=RuntimeError("unavailable"))
    props = {
        "order": defer(loader, rescue=True).live(listener),
        "count": live(1, on=listener),
    }
    factory = RequestFactory()
    initial = factory.get("/orders/1", HTTP_X_INERTIA="true")
    initial.session = {}
    page = json.loads(render(initial, "Orders/Show", props).content)
    assert set(page["liveProps"]) == {"order", "count"}
    loader.assert_not_called()

    request = factory.get(
        "/orders/1",
        HTTP_X_INERTIA="true",
        HTTP_X_INERTIA_PARTIAL_COMPONENT="Orders/Show",
        HTTP_X_INERTIA_PARTIAL_DATA="order,count",
    )
    request.session = {}
    partial = json.loads(render(request, "Orders/Show", props).content)
    assert partial["props"] == {"count": 1}
    assert partial["rescuedProps"] == ["order"]
    assert partial["liveProps"] == {"count": page["liveProps"]["count"]}


def test_live_prop_configuration_preserves_original_and_rejects_merge():
    listener = LiveListener(LiveChannel("orders", "public"), "order.updated")
    prop = defer(lambda: [])
    assert prop.live(listener) is not prop
    assert prop.live_metadata is None
    with pytest.raises(ValueError, match="cannot merge"):
        live(merge([]), on=listener)
    with pytest.raises(ValueError, match="at least one listener"):
        live([], on=[])


@override_settings(
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
)
def test_channels_authorization_broadcast_and_unsubscribe():
    pytest.importorskip("channels")
    from inertia.channels import LivePropsConsumer, abroadcast

    class Consumer(LivePropsConsumer):
        async def authorize(self, channel):
            return channel.name == "orders.1" and self.scope["owner"]

    channel = LiveChannel("orders.1")

    async def send(socket, **message):
        await socket.send_input(
            {"type": "websocket.receive", "text": json.dumps(message)}
        )

    async def listen(socket, action):
        await send(socket, action=action, name=channel.name, type=channel.type)
        await send(socket, action="sync")
        response = await socket.receive_output()
        assert json.loads(response["text"]) == {"ready": True}

    async def run():
        allowed, denied = [
            ApplicationCommunicator(
                Consumer.as_asgi(), {"type": "websocket", "owner": owner}
            )
            for owner in (True, False)
        ]
        for socket in (allowed, denied):
            await socket.send_input({"type": "websocket.connect"})
            assert (await socket.receive_output())["type"] == "websocket.accept"
            await listen(socket, "subscribe")

        await abroadcast(channel, "order.updated", props={"total": Decimal("10.50")})
        event = await allowed.receive_output()
        assert json.loads(event["text"]) == {
            "name": "orders.1",
            "type": "private",
            "payload": {
                "__inertia": {"event": "order.updated", "props": {"total": "10.50"}}
            },
        }
        assert await denied.receive_nothing()

        await listen(allowed, "unsubscribe")
        await abroadcast(channel, "order.updated")
        assert await allowed.receive_nothing()
        for socket in (allowed, denied):
            await socket.send_input({"type": "websocket.disconnect", "code": 1000})
            await socket.wait()

    asyncio.run(run())


def test_live_configuration_validates_inputs_and_inherits_throttle():
    with pytest.raises(ValueError, match="type must be"):
        LiveChannel("orders", "protected")
    with pytest.raises(ValueError, match="Invalid live channel name"):
        LiveChannel("orders/1")

    channel = LiveChannel("orders")
    with pytest.raises(ValueError, match="non-empty event name"):
        LiveListener(channel, "")
    listener = LiveListener(channel, "updated")
    with pytest.raises(ValueError, match="non-negative integer"):
        live(1, on=listener, throttle=-1)

    prop = live(1, on=listener, throttle=50)
    extended = prop.live(LiveListener(channel, "deleted"))
    assert extended.live_metadata["throttle"] == 50
    assert [entry["events"] for entry in extended.live_metadata["listeners"]] == [
        ["updated"],
        ["deleted"],
    ]
    assert len(prop.live_metadata["listeners"]) == 1


def test_channels_ignores_malformed_messages_and_denies_private_subscriptions():
    from unittest.mock import AsyncMock

    pytest.importorskip("channels")
    from channels.layers import InMemoryChannelLayer

    from inertia.channels import LivePropsConsumer

    async def run():
        consumer = LivePropsConsumer()
        consumer.channel_layer = InMemoryChannelLayer()
        consumer.channel_name = await consumer.channel_layer.new_channel()
        consumer.accept = AsyncMock()
        await consumer.connect()
        consumer.accept.assert_awaited_once()

        for message in (
            {"bytes_data": b"binary"},
            {"text_data": "malformed JSON"},
            {"text_data": "[]"},
            {"text_data": '{"action": "unknown"}'},
            {"text_data": '{"action": "subscribe", "name": 1, "type": "public"}'},
            {"text_data": '{"action": "subscribe", "name": "/", "type": "public"}'},
            {
                "text_data": '{"action": "subscribe", "name": "orders", "type": "private"}'
            },
        ):
            await consumer.receive(**message)
        assert consumer.subscriptions == set()

        channel = LiveChannel("orders", "public")
        await consumer.receive_json(
            {"action": "subscribe", "name": channel.name, "type": channel.type}
        )
        assert consumer.subscriptions == {channel.group_name}
        assert (
            consumer.channel_name in consumer.channel_layer.groups[channel.group_name]
        )

        await consumer.disconnect(1000)
        assert channel.group_name not in consumer.channel_layer.groups

    asyncio.run(run())


@override_settings(CHANNEL_LAYERS={})
def test_channels_requires_a_layer_and_valid_event():
    from django.core.exceptions import ImproperlyConfigured

    pytest.importorskip("channels")
    from inertia.channels import LivePropsConsumer, abroadcast

    async def run():
        consumer = LivePropsConsumer()
        consumer.channel_layer = None
        with pytest.raises(
            ImproperlyConfigured, match="require a Channels channel layer"
        ):
            await consumer.connect()
        with pytest.raises(
            ImproperlyConfigured, match="require a Channels channel layer"
        ):
            await abroadcast(LiveChannel("orders"), "updated")
        with pytest.raises(ValueError, match="non-empty string"):
            await abroadcast(LiveChannel("orders"), "")

    asyncio.run(run())


@override_settings(
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
)
def test_sync_broadcast_delivers_an_invalidation():
    pytest.importorskip("channels")
    from channels.layers import get_channel_layer

    from inertia.channels import broadcast

    channel = LiveChannel("orders")
    layer = get_channel_layer()

    async def subscribe():
        name = await layer.new_channel()
        await layer.group_add(channel.group_name, name)
        return name

    name = asyncio.run(subscribe())
    broadcast(channel, "updated")

    async def receive():
        return await asyncio.wait_for(layer.receive(name), timeout=1)

    event = asyncio.run(receive())
    assert event["type"] == "inertia.live.event"
    assert json.loads(event["frame"])["payload"] == {"__inertia": {"event": "updated"}}
