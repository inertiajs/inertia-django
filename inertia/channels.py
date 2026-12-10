"""Optional Django Channels backend for Inertia live props."""

import json
from typing import Any

from asgiref.sync import async_to_sync
from channels.generic import websocket  # type: ignore[import-untyped]
from channels.layers import get_channel_layer  # type: ignore[import-untyped]
from django.core.exceptions import ImproperlyConfigured

from .live_props import LiveChannel
from .settings import settings


class LivePropsConsumer(websocket.AsyncJsonWebsocketConsumer):  # type: ignore[misc]
    async def connect(self) -> None:
        if self.channel_layer is None:
            raise ImproperlyConfigured(
                "Inertia live props require a Channels channel layer"
            )
        self.subscriptions: set[str] = set()
        await self.accept()

    async def authorize(self, channel: LiveChannel) -> bool:
        """Override to check access to private channels using self.scope."""
        return False

    async def receive_json(self, content: Any, **kwargs: Any) -> None:
        if not isinstance(content, dict):
            return
        action = content.get("action")
        if action == "sync":
            await self.send_json({"ready": True})
            return
        if action not in ("subscribe", "unsubscribe"):
            return
        name, channel_type = content.get("name"), content.get("type")
        if not isinstance(name, str) or channel_type not in ("public", "private"):
            return
        try:
            channel = LiveChannel(
                name, "public" if channel_type == "public" else "private"
            )
        except ValueError:
            return
        group = channel.group_name
        if action == "unsubscribe":
            if group in self.subscriptions:
                await self.channel_layer.group_discard(group, self.channel_name)
                self.subscriptions.remove(group)
        elif group not in self.subscriptions and (
            channel.type == "public" or await self.authorize(channel)
        ):
            await self.channel_layer.group_add(group, self.channel_name)
            self.subscriptions.add(group)

    async def receive(
        self,
        text_data: str | None = None,
        bytes_data: bytes | None = None,
        **kwargs: Any,
    ) -> None:
        if text_data is None:
            return
        try:
            payload = json.loads(text_data)
        except ValueError:
            return
        await self.receive_json(payload)

    async def disconnect(self, code: int) -> None:
        for group in self.subscriptions:
            await self.channel_layer.group_discard(group, self.channel_name)

    async def inertia_live_event(self, message: dict[str, Any]) -> None:
        if message["group"] in self.subscriptions:
            await self.send(text_data=message["frame"])


async def abroadcast(
    channel: LiveChannel, event: str, *, props: dict[str, Any] | None = None
) -> None:
    """Broadcast an invalidation or push JSON-serializable prop values."""
    if not isinstance(event, str) or not event:
        raise ValueError("Broadcast event name must be a non-empty string")
    layer = get_channel_layer()
    if layer is None:
        raise ImproperlyConfigured(
            "Inertia live props require a Channels channel layer"
        )
    envelope: dict[str, Any] = {"event": event}
    if props is not None:
        envelope["props"] = props
    frame = json.dumps(
        {
            "name": channel.name,
            "type": channel.type,
            "payload": {"__inertia": envelope},
        },
        cls=settings.INERTIA_JSON_ENCODER,
        allow_nan=False,
    )
    await layer.group_send(
        channel.group_name,
        {"type": "inertia.live.event", "group": channel.group_name, "frame": frame},
    )


def broadcast(
    channel: LiveChannel, event: str, *, props: dict[str, Any] | None = None
) -> None:
    async_to_sync(abroadcast)(channel, event, props=props)
