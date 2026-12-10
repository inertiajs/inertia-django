from __future__ import annotations

import logging
from bisect import bisect_left
from contextlib import closing, contextmanager
from functools import wraps
from http import HTTPStatus
from inspect import isawaitable
from json import dumps as json_encode
from typing import (
    Any,
    Awaitable,
    Callable,
    Generator,
    Iterator,
    ParamSpec,
    Protocol,
    TypedDict,
    overload,
)

from asgiref.sync import iscoroutinefunction, sync_to_async
from django.contrib.messages import get_messages
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpRequest, HttpResponse
from django.template.loader import render_to_string
from django.utils.cache import patch_vary_headers

from .prop_classes import (
    AlwaysProp,
    CallableProp,
    DeferredProp,
    IgnoreOnFirstLoadProp,
    MergeableProp,
    ScrollProp,
)
from .settings import settings

try:
    import httpx2
except ImportError:
    httpx2 = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

INERTIA_REQUEST_ENCRYPT_HISTORY = "_inertia_encrypt_history"
INERTIA_SESSION_CLEAR_HISTORY = "_inertia_clear_history"
INERTIA_SESSION_PRESERVE_FRAGMENT = "_inertia_preserve_fragment"

INERTIA_TEMPLATE = "inertia.html"
INERTIA_SSR_TEMPLATE = "inertia_ssr.html"
SSR_HEADERS = {"Content-Type": "application/json"}
SKIP_PROP = object()


class _SSRClientOptions(TypedDict):
    follow_redirects: bool
    timeout: None


SSR_CLIENT_OPTIONS: _SSRClientOptions = {"follow_redirects": True, "timeout": None}


@contextmanager
def _log_ssr_failure() -> Iterator[None]:
    try:
        yield
    except Exception:
        logger.exception("SSR render request failed")


def _ssr_url() -> str:
    if httpx2 is None:
        raise ImproperlyConfigured("Install inertia-django[ssr] to enable SSR")
    return f"{settings.INERTIA_SSR_URL}/render"


class InertiaRequest(HttpRequest):
    def __init__(self, request: HttpRequest):
        super().__init__()
        self.__dict__.update(request.__dict__)

    @property
    def inertia(self) -> dict[str, Any]:
        inertia_attr = self.__dict__.get("inertia")
        return (
            inertia_attr.all() if inertia_attr and hasattr(inertia_attr, "all") else {}
        )

    @property
    def shared_keys(self) -> list[str]:
        inertia_attr = self.__dict__.get("inertia")
        return (
            inertia_attr.keys()
            if inertia_attr and hasattr(inertia_attr, "keys")
            else []
        )

    def is_a_partial_render(self, component: str) -> bool:
        return self.headers.get("X-Inertia-Partial-Component", "") == component

    def header_list(self, name: str) -> list[str] | None:
        if name not in self.headers:
            return None
        return [
            value.strip() for value in self.headers[name].split(",") if value.strip()
        ]

    def partial_keys(self) -> list[str] | None:
        return self.header_list("X-Inertia-Partial-Data")

    def partial_except_keys(self) -> list[str] | None:
        return self.header_list("X-Inertia-Partial-Except")

    def reset_keys(self) -> list[str]:
        return self.header_list("X-Inertia-Reset") or []

    def except_once_prop_keys(self) -> list[str]:
        """
        Return the list of once prop keys that the client reports as already
        loaded, sourced from the X-Inertia-Except-Once-Props request header.
        """
        return self.header_list("X-Inertia-Except-Once-Props") or []

    def infinite_scroll_merge_intent(self) -> str:
        """
        Return the merge intent for infinite scroll requests.

        The X-Inertia-Infinite-Scroll-Merge-Intent header is set by the client
        to indicate whether merge-able props in this partial reload should be
        appended to or prepended before existing client-side data.  Returns
        "append" when the header is absent.
        """
        return self.headers.get("X-Inertia-Infinite-Scroll-Merge-Intent", "append")

    def is_inertia(self) -> bool:
        return "X-Inertia" in self.headers

    def should_encrypt_history(self) -> bool:
        should_encrypt = getattr(
            self, INERTIA_REQUEST_ENCRYPT_HISTORY, settings.INERTIA_ENCRYPT_HISTORY
        )
        if not isinstance(should_encrypt, bool):
            raise TypeError(
                f"Expected bool for encrypt_history, got {type(should_encrypt).__name__}"
            )
        return should_encrypt


class PropsResolver:
    """Resolve props once and collect Inertia v3 metadata by dotted path."""

    def __init__(self, request: InertiaRequest, component: str, props: dict[str, Any]):
        self.request = request
        self.component = component
        self.props = props
        self.partial = request.is_a_partial_render(component)
        only = request.partial_keys() if self.partial else None
        self.partial_only = None if only is None else set(only)
        self.partial_sorted = sorted(self.partial_only or ())
        self.partial_except = (
            set(request.partial_except_keys() or ()) if self.partial else set()
        )
        self.metadata: dict[str, Any] = {
            "deferredProps": {},
            "mergeProps": [],
            "prependProps": [],
            "deepMergeProps": [],
            "matchPropsOn": [],
            "scrollProps": {},
            "onceProps": {},
            "liveProps": {},
            "rescuedProps": [],
        }

    def resolve(self) -> tuple[dict[str, Any], dict[str, Any]]:
        with closing(self._resolve_mapping(self.props)) as traversal:
            try:
                prop = next(traversal)
                while True:
                    try:
                        value = prop() if callable(prop) else prop
                    except Exception as error:
                        prop = traversal.throw(error)
                    else:
                        prop = traversal.send(value)
            except StopIteration as done:
                return done.value, self._metadata()

    async def aresolve(self) -> tuple[dict[str, Any], dict[str, Any]]:
        # The traversal owns filtering, metadata, and deferred error handling.
        # It yields only values that need to be evaluated.
        with closing(self._resolve_mapping(self.props)) as traversal:
            try:
                prop = next(traversal)
                while True:
                    try:
                        value = await self._evaluate_async(prop)
                    except Exception as error:
                        prop = traversal.throw(error)
                    else:
                        prop = traversal.send(value)
            except StopIteration as done:
                return done.value, self._metadata()

    def _metadata(self) -> dict[str, Any]:
        return {key: value for key, value in self.metadata.items() if value}

    @staticmethod
    async def _evaluate_async(prop: Any) -> Any:
        if (
            isinstance(prop, CallableProp)
            and type(prop).__call__ is CallableProp.__call__
        ):
            prop = prop.prop
        if callable(prop):
            if iscoroutinefunction(prop) or iscoroutinefunction(prop.__call__):
                prop = prop()
            else:
                prop = await sync_to_async(prop, thread_sensitive=True)()
        return await prop if isawaitable(prop) else prop

    def _resolve_mapping(
        self, props: dict[str, Any], prefix: str = "", parent_resolved: bool = False
    ) -> Generator[Any, Any, dict[str, Any]]:
        resolved: dict[str, Any] = {}
        for key, prop in props.items():
            path = f"{prefix}.{key}" if prefix else key
            value = yield from self._resolve_prop(prop, path, parent_resolved)
            if value is not SKIP_PROP:
                resolved[key] = value
        return resolved

    def _resolve_prop(
        self, prop: Any, path: str, parent_resolved: bool = False
    ) -> Generator[Any, Any, Any]:
        if (
            not parent_resolved
            and not isinstance(prop, AlwaysProp)
            and self._excluded_by_partial_request(path)
        ):
            return SKIP_PROP

        if isinstance(prop, dict):
            if not prop:
                return {}
            resolved = yield from self._resolve_mapping(prop, path, parent_resolved)
            return resolved if resolved else SKIP_PROP
        if isinstance(prop, list):
            return (yield from self._resolve_list(prop, path, parent_resolved))

        is_cached_once_prop = self._should_skip_loaded_once_prop(prop, path)
        self._collect_metadata(
            prop,
            path,
            include_deferred=not is_cached_once_prop,
        )
        if is_cached_once_prop:
            return SKIP_PROP
        if not self._is_partial() and (
            isinstance(prop, IgnoreOnFirstLoadProp)
            or isinstance(prop, ScrollProp)
            and prop.defer
        ):
            return SKIP_PROP

        try:
            value = (yield prop) if callable(prop) or isawaitable(prop) else prop
        except Exception:
            if isinstance(prop, DeferredProp) and prop.rescue:
                self.metadata["rescuedProps"].append(path)
                self.metadata["liveProps"].pop(path, None)
                return SKIP_PROP
            raise

        if isinstance(value, CallableProp):
            return (yield from self._resolve_prop(value, path, parent_resolved=True))
        if isinstance(value, dict):
            if not value:
                return {}
            resolved = yield from self._resolve_mapping(
                value, path, parent_resolved=True
            )
            return resolved if resolved else SKIP_PROP
        if isinstance(value, list):
            return (yield from self._resolve_list(value, path, parent_resolved=True))
        return value

    def _resolve_list(
        self, values: list[Any], path: str, parent_resolved: bool
    ) -> Generator[Any, Any, list[Any]]:
        resolved: list[Any] = []
        for index, value in enumerate(values):
            item = yield from self._resolve_list_item(
                value, path, index, parent_resolved
            )
            if item is not SKIP_PROP:
                resolved.append(item)
        return resolved

    def _resolve_list_item(
        self, value: Any, path: str, index: int, parent_resolved: bool
    ) -> Generator[Any, Any, Any]:
        item_path = f"{path}.{index}"
        if isinstance(value, dict):
            return (yield from self._resolve_mapping(value, item_path, parent_resolved))
        if isinstance(value, CallableProp):
            return (yield from self._resolve_prop(value, item_path, parent_resolved))
        return (yield value) if callable(value) or isawaitable(value) else value

    def _is_partial(self) -> bool:
        return self.partial

    def _excluded_by_partial_request(self, path: str) -> bool:
        if not self._is_partial():
            return False
        if self.partial_only is None and not self.partial_except:
            return False
        if (
            self.partial_only is not None
            and path not in self.partial_only
            and not self._has_selected_descendant(path)
            and self.partial_only.isdisjoint(self._parent_paths(path))
        ):
            return True
        return path in self.partial_except or not self.partial_except.isdisjoint(
            self._parent_paths(path)
        )

    def _has_selected_descendant(self, path: str) -> bool:
        prefix = f"{path}."
        index = bisect_left(self.partial_sorted, prefix)
        return index < len(self.partial_sorted) and self.partial_sorted[
            index
        ].startswith(prefix)

    @staticmethod
    def _parent_paths(path: str) -> Iterator[str]:
        parent, separator, _ = path.rpartition(".")
        while separator:
            yield parent
            parent, separator, _ = parent.rpartition(".")

    def _should_skip_loaded_once_prop(self, prop: Any, path: str) -> bool:
        return (
            self.request.is_inertia()
            and not self._is_partial()
            and isinstance(prop, CallableProp)
            and prop.should_resolve_once()
            and not prop.should_be_fresh()
            and prop.once_key(path) in self.request.except_once_prop_keys()
        )

    def _collect_metadata(
        self, prop: Any, path: str, *, include_deferred: bool = True
    ) -> None:
        if not isinstance(prop, CallableProp):
            return
        if prop.live_metadata is not None:
            self.metadata["liveProps"][path] = prop.live_metadata
        if (
            include_deferred
            and (
                isinstance(prop, DeferredProp)
                or isinstance(prop, ScrollProp)
                and prop.defer
            )
            and not self._is_partial()
        ):
            self.metadata["deferredProps"].setdefault(prop.group, []).append(path)
        if isinstance(prop, MergeableProp) and prop.should_merge():
            if path in self.metadata["liveProps"]:
                raise ValueError("Live props cannot merge")
            self._collect_merge_metadata(prop, path)
        if prop.should_resolve_once():
            self.metadata["onceProps"][prop.once_key(path)] = {
                "prop": path,
                "expiresAt": prop.once_expires_at(),
            }

    def _collect_merge_metadata(self, prop: MergeableProp, path: str) -> None:
        reset = path in self.request.reset_keys()
        if isinstance(prop, ScrollProp):
            self.metadata["scrollProps"][path] = {**prop.metadata, "reset": reset}
        if reset:
            return
        if prop.should_deep_merge():
            self.metadata["deepMergeProps"].append(path)
        else:
            prepend_paths = prop.merge_paths(path, prepend=True)
            append_paths = prop.merge_paths(path)
            if prepend_paths:
                self.metadata["prependProps"].extend(prepend_paths)
            elif (
                self._is_partial()
                and self.request.infinite_scroll_merge_intent() == "prepend"
            ):
                self.metadata["prependProps"].extend(append_paths)
            else:
                self.metadata["mergeProps"].extend(append_paths)
        self.metadata["matchPropsOn"].extend(
            f"{path}.{match}" for match in prop.match_on()
        )


class BaseInertiaResponseMixin:
    request: InertiaRequest
    component: str
    props: dict[str, Any]
    template_data: dict[str, Any]

    def page_data(self) -> dict[str, Any]:
        clear_history = self._history_flag(
            "clear_history",
            self.request.session.pop(INERTIA_SESSION_CLEAR_HISTORY, False),
        )
        preserve_fragment = self._history_flag(
            "preserve_fragment",
            self.request.session.pop(INERTIA_SESSION_PRESERVE_FRAGMENT, False),
        )
        return self._build_page(clear_history, preserve_fragment, self.resolve_props())

    @staticmethod
    def _history_flag(name: str, value: Any) -> bool:
        if not isinstance(value, bool):
            raise TypeError(f"Expected bool for {name}, got {type(value).__name__}")
        return value

    def _build_page(
        self,
        clear_history: bool,
        should_preserve_fragment: bool,
        resolved: tuple[dict[str, Any], dict[str, Any]],
    ) -> dict[str, Any]:
        resolved_props, metadata = resolved
        _page: dict[str, Any] = {
            "component": self.component,
            "props": resolved_props,
            "url": self.request.get_full_path(),
            "version": settings.INERTIA_VERSION,
            "encryptHistory": self.request.should_encrypt_history(),
            "clearHistory": clear_history,
        }

        if should_preserve_fragment:
            _page["preserveFragment"] = True

        if self.request.shared_keys:
            _page["sharedProps"] = self.request.shared_keys
        flash = self.build_flash()
        if flash:
            _page["flash"] = flash
        _page.update(metadata)

        return _page

    def resolve_props(self) -> tuple[dict[str, Any], dict[str, Any]]:
        return self.props_resolver().resolve()

    def props_resolver(self) -> PropsResolver:
        return PropsResolver(
            self.request,
            self.component,
            {**self.request.inertia, **self.props},
        )

    def build_flash(self) -> dict[str, Any]:
        messages = [
            {"level": message.level_tag, "message": str(message)}
            for message in get_messages(self.request)
        ]
        return {"messages": messages} if messages else {}

    def build_first_load(self, data: Any) -> str:
        return self.render_first_load(*self.build_first_load_context_and_template(data))

    def render_first_load(self, context: dict[str, Any], template: str) -> str:
        try:
            layout = settings.INERTIA_LAYOUT
            if not layout:
                raise AttributeError("INERTIA_LAYOUT is set, but has a falsy value")
        except AttributeError as ae:
            raise ImproperlyConfigured(
                "INERTIA_LAYOUT must be set in your Django settings"
            ) from ae

        return render_to_string(
            template,
            {
                "inertia_layout": layout,
                **context,
            },
            self.request,
            using=None,
        )

    def build_first_load_context_and_template(
        self, data: Any
    ) -> tuple[dict[str, Any], str]:
        response = None
        if settings.INERTIA_SSR_ENABLED:
            with _log_ssr_failure():
                url = _ssr_url()
                with httpx2.Client(**SSR_CLIENT_OPTIONS) as client:
                    ssr_response = client.post(url, content=data, headers=SSR_HEADERS)
                response = ssr_response
        return self._first_load_context(data, response)

    async def abuild_first_load(self, data: str) -> str:
        response = None
        if settings.INERTIA_SSR_ENABLED:
            with _log_ssr_failure():
                url = _ssr_url()
                async with httpx2.AsyncClient(**SSR_CLIENT_OPTIONS) as client:
                    ssr_response = await client.post(
                        url, content=data, headers=SSR_HEADERS
                    )
                response = ssr_response
        return await sync_to_async(
            self._render_first_load_response, thread_sensitive=True
        )(data, response)

    def _render_first_load_response(
        self, data: str, response: httpx2.Response | None
    ) -> str:
        return self.render_first_load(*self._first_load_context(data, response))

    def _first_load_context(
        self, data: str, response: httpx2.Response | None
    ) -> tuple[dict[str, Any], str]:
        if response is not None:
            with _log_ssr_failure():
                return self.ssr_context(response)
        return self.client_context(data)

    def ssr_context(self, response: httpx2.Response) -> tuple[dict[str, Any], str]:
        response.raise_for_status()
        return {**response.json(), **self.template_data}, INERTIA_SSR_TEMPLATE

    def client_context(self, data: str) -> tuple[dict[str, Any], str]:
        return {"page": data, **self.template_data}, INERTIA_TEMPLATE


class InertiaResponse(BaseInertiaResponseMixin, HttpResponse):
    json_encoder = None

    def __init__(
        self,
        request: HttpRequest,
        component: str,
        props: dict[str, Any] | None = None,
        template_data: dict[str, Any] | None = None,
        headers: dict[str, Any] | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        self._set_page(request, component, props, template_data)
        data = self._encode_page(self.page_data())
        content = data if self.request.is_inertia() else self.build_first_load(data)
        self._init_response(content, headers, *args, **kwargs)

    @classmethod
    async def create_async(
        cls,
        request: HttpRequest,
        component: str,
        props: dict[str, Any] | None = None,
        template_data: dict[str, Any] | None = None,
    ) -> InertiaResponse:
        response = cls.__new__(cls)
        response._set_page(request, component, props, template_data)
        data = await response._aencode_page()
        content = (
            data
            if response.request.is_inertia()
            else await response.abuild_first_load(data)
        )
        response._init_response(content, None)
        return response

    async def _aencode_page(self) -> str:
        clear_history = self._history_flag(
            "clear_history",
            await self.request.session.apop(INERTIA_SESSION_CLEAR_HISTORY, False),
        )
        preserve_fragment = self._history_flag(
            "preserve_fragment",
            await self.request.session.apop(INERTIA_SESSION_PRESERVE_FRAGMENT, False),
        )
        resolved = await self.props_resolver().aresolve()

        def build_and_encode() -> str:
            return self._encode_page(
                self._build_page(clear_history, preserve_fragment, resolved)
            )

        return await sync_to_async(build_and_encode, thread_sensitive=True)()

    def _set_page(
        self,
        request: HttpRequest,
        component: str,
        props: dict[str, Any] | None,
        template_data: dict[str, Any] | None,
    ) -> None:
        self.request = InertiaRequest(request)
        self.component = component
        self.props = props or {}
        self.template_data = template_data or {}

    def _encode_page(self, page: dict[str, Any]) -> str:
        data = json_encode(page, cls=self.json_encoder or settings.INERTIA_JSON_ENCODER)
        # Page data is embedded in a JSON script tag for Inertia v3 clients.
        return (
            data.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
        )

    def _init_response(
        self,
        content: str,
        headers: dict[str, Any] | None,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        _headers = headers or {}
        if self.request.is_inertia():
            _headers = {
                **_headers,
                "X-Inertia": "true",
                "Content-Type": "application/json",
            }

        if args:
            super().__init__(
                *args,
                headers=_headers,
                **kwargs,
            )
        else:
            super().__init__(
                content=content,
                headers=_headers,
                **kwargs,
            )
        patch_vary_headers(self, ("X-Inertia",))


def render(
    request: HttpRequest,
    component: str,
    props: dict[str, Any] | None = None,
    template_data: dict[str, Any] | None = None,
) -> InertiaResponse:
    return InertiaResponse(request, component, props or {}, template_data or {})


async def arender(
    request: HttpRequest,
    component: str,
    props: dict[str, Any] | None = None,
    template_data: dict[str, Any] | None = None,
) -> InertiaResponse:
    return await InertiaResponse.create_async(request, component, props, template_data)


def location(location: str) -> HttpResponse:
    return HttpResponse(
        "",
        status=HTTPStatus.CONFLICT,
        headers={
            "X-Inertia-Location": location,
        },
    )


def encrypt_history(request: HttpRequest, value: bool = True) -> None:
    setattr(request, INERTIA_REQUEST_ENCRYPT_HISTORY, value)


def clear_history(request: HttpRequest) -> None:
    request.session[INERTIA_SESSION_CLEAR_HISTORY] = True


def preserve_fragment(request: HttpRequest) -> None:
    """
    Signal that the URL fragment should be preserved across the next redirect.

    Call this before returning a redirect response from a view.  On the
    subsequent Inertia page response the page object will include
    ``preserveFragment: true``, instructing the client to carry the original
    request's URL fragment to the redirected destination.
    """
    request.session[INERTIA_SESSION_PRESERVE_FRAGMENT] = True


async def aclear_history(request: HttpRequest) -> None:
    await request.session.aset(INERTIA_SESSION_CLEAR_HISTORY, True)


async def apreserve_fragment(request: HttpRequest) -> None:
    await request.session.aset(INERTIA_SESSION_PRESERVE_FRAGMENT, True)


_P = ParamSpec("_P")
_ViewResult = HttpResponse | dict[str, Any]


class _InertiaDecorator(Protocol):
    @overload
    def __call__(
        self, func: Callable[_P, Awaitable[_ViewResult]]
    ) -> Callable[_P, Awaitable[HttpResponse]]: ...

    @overload
    def __call__(
        self, func: Callable[_P, _ViewResult]
    ) -> Callable[_P, HttpResponse]: ...


def inertia(component: str) -> _InertiaDecorator:
    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        if iscoroutinefunction(func):

            @wraps(func)
            async def process_async_response(
                request: HttpRequest, *args: Any, **kwargs: Any
            ) -> HttpResponse:
                props = await func(request, *args, **kwargs)
                if isinstance(props, HttpResponse):
                    return props
                return await arender(request, component, props)

            return process_async_response

        @wraps(func)
        def process_inertia_response(
            request: HttpRequest, *args: Any, **kwargs: Any
        ) -> HttpResponse:
            props = func(request, *args, **kwargs)
            if isinstance(props, HttpResponse):
                return props
            return render(request, component, props)

        return process_inertia_response

    return decorator
