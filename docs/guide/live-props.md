# Live Props

Live props refresh when your application broadcasts an event over Django
Channels. Inertia batches affected props into a partial reload, so the view
returns fresh values under the same permissions as a regular visit. Live props
require Inertia.js 3.11 or later. [Inertia Live Props](https://inertiajs.com/docs/v3/data-props/live-props)

## Install and configure Channels

```sh
pip install "inertia-django[channels]"
```

Set `ASGI_APPLICATION = "myproject.asgi.application"` and configure a channel layer.
For local development in a single process, use this setting.

```python
CHANNEL_LAYERS = {
    "default": {"BACKEND": "channels.layers.InMemoryChannelLayer"},
}
```

Run the application with a WebSocket-capable ASGI server. Use a shared channel
layer such as `channels_redis` when HTTP, WebSocket, or background workers run
in separate processes. [Channels channel layers](https://channels.readthedocs.io/en/stable/topics/channel_layers.html)

## Route and authorize subscriptions

In this example, `Order.owner_id` identifies the user allowed to view the order.
Private subscriptions are denied by default. Override `authorize()` for the
private channel names your app uses. A channel created with
`LiveChannel("metrics", "public")` is open to any client that can connect.

```python
# myproject/asgi.py
import os

from channels.auth import AuthMiddlewareStack
from channels.routing import ProtocolTypeRouter, URLRouter
from channels.security.websocket import AllowedHostsOriginValidator
from django.core.asgi import get_asgi_application
from django.urls import path

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "myproject.settings")
django_asgi_app = get_asgi_application()

from inertia.channels import LivePropsConsumer
from orders.models import Order


class OrderLiveConsumer(LivePropsConsumer):
    async def authorize(self, channel):
        user = self.scope["user"]
        prefix, _, order_id = channel.name.partition(".")
        if (
            not user.is_authenticated
            or prefix != "orders"
            or not order_id.isdecimal()
        ):
            return False
        return await Order.objects.filter(pk=int(order_id), owner_id=user.pk).aexists()


application = ProtocolTypeRouter({
    "http": django_asgi_app,
    "websocket": AllowedHostsOriginValidator(
        AuthMiddlewareStack(
            URLRouter([path("ws/inertia/", OrderLiveConsumer.as_asgi())])
        )
    ),
})
```

## Connect the browser

The adapter ships an ES module at `inertia/channels.js` in Django static files.
With `django.contrib.staticfiles` and `inertia` installed, expose its URL in
the Django layout. Serve the asset with the rest of your static files.

```html
{% load static %}
<meta name="inertia-channels-module" content="{% static 'inertia/channels.js' %}">
```

Load the transport in your browser entry and pass it to the existing
`createInertiaApp()` options. This Vue example uses a runtime import so Vite
loads the module from Django's static files. The same transport works with the
React and Svelte adapters.

```js
import { createInertiaApp } from '@inertiajs/vue3'

async function start() {
  const moduleUrl = document.querySelector('meta[name="inertia-channels-module"]').content
  const { djangoChannels } = await import(/* @vite-ignore */ moduleUrl)

  await createInertiaApp({
    live: djangoChannels('/ws/inertia/'),
    // Keep your existing resolve and setup options here.
  })
}

start()
```

The transport opens a connection when the page has a live subscription and
rejoins its channels after a dropped connection. Inertia handles refreshes
after reconnecting, event batching, and throttling.

## Mark props as live

```python
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404

from inertia import LiveChannel, LiveListener, defer, live, render

from .models import Order


@login_required
def show_order(request, order_id):
    order = get_object_or_404(Order, pk=order_id, owner=request.user)
    updated = LiveListener(LiveChannel(f"orders.{order.pk}"), "order.updated")
    return render(request, "Orders/Show", {
        "order": live(lambda: {"id": order.pk, "status": order.status}, on=updated),
        "itemCount": defer(lambda: order.items.count()).live(updated, throttle=2000),
    })
```

A listener can take multiple event names. Pass a list of listeners to
`live(..., on=[...])` or multiple listeners to `.live(...)` for other channels.
Live props work with `defer()`, `optional()`, `once()`, and `always()`.
Optional props refresh once loaded. Merge and scroll props cannot be live.
`throttle` is in milliseconds.

## Broadcast changes

Publish after the database transaction commits so the partial reload can read
the new state.

```python
from django.db import transaction

from inertia import LiveChannel
from inertia.channels import broadcast


def ship(order):
    order.status = "shipped"
    order.save(update_fields=["status"])
    channel = LiveChannel(f"orders.{order.pk}")
    transaction.on_commit(lambda: broadcast(channel, "order.updated"))
```

In async code, use `await abroadcast(channel, "order.updated")`. To deliver a
value directly, pass `props={"order": {"id": order.pk, "status": order.status}}`.
Inertia reloads any other affected props that the broadcast omitted. Every
subscriber receives the same payload, so use partial reloads for values that
depend on the viewer's permissions.
