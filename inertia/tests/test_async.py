from json import loads
from threading import get_ident
from unittest.mock import AsyncMock, Mock, patch

from django.http import HttpResponseRedirect
from django.test import SimpleTestCase, override_settings
from django.urls import path

from inertia import apreserve_fragment, arender, defer, inertia, share
from inertia.http import render_to_string
from inertia.middleware import InertiaMiddleware


async def async_prop():
    return "async value"


async def broken_prop():
    raise ValueError("deferred prop failed")


@inertia("AsyncPage")
async def page(request):
    share(request, shared=async_prop)
    return {
        "nested": {"value": async_prop},
        "deferred": defer(async_prop),
        "rescued": defer(broken_prop, rescue=True),
        "session": lambda: request.session.get("example", "sync value"),
    }


async def html(request):
    return await arender(request, "AsyncPage", {"value": async_prop})


@inertia("AsyncPage")
async def redirect(request):
    await apreserve_fragment(request)
    return HttpResponseRedirect("/async/")


urlpatterns = [
    path("async/", page),
    path("html/", html),
    path("redirect/", redirect),
]


@override_settings(ROOT_URLCONF=__name__)
class AsyncRenderingTests(SimpleTestCase):
    async def test_async_view_and_props(self):
        response = await self.async_client.get("/async/", headers={"X-Inertia": "true"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Inertia"], "true")
        self.assertIn("X-Inertia", response.headers["Vary"])
        self.assertEqual(
            response.json()["props"],
            {
                "shared": "async value",
                "nested": {"value": "async value"},
                "session": "sync value",
            },
        )

    async def test_async_partial_reload_and_rescue(self):
        response = await self.async_client.get(
            "/async/",
            headers={
                "X-Inertia": "true",
                "X-Inertia-Partial-Component": "AsyncPage",
                "X-Inertia-Partial-Data": "deferred,rescued",
            },
        )
        self.assertEqual(response.json()["props"], {"deferred": "async value"})
        self.assertEqual(response.json()["rescuedProps"], ["rescued"])

    @override_settings(SESSION_ENGINE="django.contrib.sessions.backends.signed_cookies")
    async def test_async_middleware_and_session_flags(self):
        redirect_response = await self.async_client.put(
            "/redirect/", headers={"X-Inertia": "true"}
        )
        self.assertEqual(redirect_response.status_code, 303)
        response = await self.async_client.get("/async/", headers={"X-Inertia": "true"})
        self.assertTrue(response.json()["preserveFragment"])
        response = await self.async_client.get("/async/", headers={"X-Inertia": "true"})
        self.assertNotIn("preserveFragment", response.json())

    @override_settings(INERTIA_SSR_ENABLED=True, INERTIA_SSR_URL="https://ssr.example")
    async def test_async_ssr_and_client_fallback(self):
        event_loop_thread = get_ident()

        def read_ssr_json():
            self.assertNotEqual(get_ident(), event_loop_thread)
            return {"head": "", "body": "<main>SSR result</main>"}

        def render_template(*args, **kwargs):
            self.assertNotEqual(get_ident(), event_loop_thread)
            return render_to_string(*args, **kwargs)

        process_response = InertiaMiddleware.process_response

        def process_in_worker(*args, **kwargs):
            self.assertNotEqual(get_ident(), event_loop_thread)
            return process_response(*args, **kwargs)

        with (
            patch("inertia.http.httpx2") as httpx2,
            patch("inertia.http.render_to_string", side_effect=render_template),
            patch.object(InertiaMiddleware, "process_response", process_in_worker),
        ):
            client = httpx2.AsyncClient.return_value.__aenter__.return_value
            ssr = Mock()
            ssr.json.side_effect = read_ssr_json

            async def post(*args, **kwargs):
                self.assertEqual(get_ident(), event_loop_thread)
                return ssr

            client.post = AsyncMock(side_effect=post)

            response = await self.async_client.get("/html/")
            self.assertContains(response, "<main>SSR result</main>")
            httpx2.AsyncClient.assert_called_once_with(
                follow_redirects=True, timeout=None
            )
            client.post.assert_awaited_once()
            self.assertEqual(
                client.post.call_args.args, ("https://ssr.example/render",)
            )
            self.assertIn("async value", client.post.call_args.kwargs["content"])

            client.post.side_effect = OSError("SSR unavailable")
            with self.assertLogs("inertia.http", level="ERROR"):
                response = await self.async_client.get("/html/")
            self.assertContains(response, "async value")

    async def test_async_clear_history_is_consumed_once(self):
        from django.contrib.sessions.backends.signed_cookies import SessionStore
        from django.test import RequestFactory

        from inertia.http import aclear_history

        request = RequestFactory().get("/async/", headers={"X-Inertia": "true"})
        request.session = SessionStore()
        await aclear_history(request)

        response = await arender(request, "AsyncPage")
        self.assertTrue(loads(response.content)["clearHistory"])
        response = await arender(request, "AsyncPage")
        self.assertFalse(loads(response.content)["clearHistory"])
