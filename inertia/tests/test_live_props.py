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
