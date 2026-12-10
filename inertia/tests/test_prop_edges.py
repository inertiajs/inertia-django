from datetime import datetime, timedelta, timezone
from json import loads

import pytest
from django.test import RequestFactory

from inertia import LiveChannel, LiveListener, always, defer, merge, once, render
from inertia.helpers import deep_transform_callables
from inertia.http import InertiaResponse
from inertia.prop_classes import DeferredProp, MergeableProp, ScrollProp


def inertia_request(**headers):
    request = RequestFactory().get("/", headers={"X-Inertia": "true", **headers})
    request.session = {}
    return request


def test_deep_transform_evaluates_nested_callbacks_in_place():
    props = {"nested": {"value": lambda: 1, "literal": 2}}
    assert deep_transform_callables(props) is props
    assert props == {"nested": {"value": 1, "literal": 2}}


def test_empty_and_wrapped_props_during_a_partial_reload_without_filters():
    page = loads(
        render(
            inertia_request(**{"X-Inertia-Partial-Component": "Items"}),
            "Items",
            {
                "empty": {},
                "loadedEmpty": dict,
                "items": [always(1)],
                "wrapped": lambda: always(2),
            },
        ).content
    )
    assert page["props"] == {"empty": {}, "loadedEmpty": {}, "items": [1], "wrapped": 2}


def test_regular_prop_errors_are_propagated():
    def fail():
        raise RuntimeError("prop unavailable")

    with pytest.raises(RuntimeError, match="prop unavailable"):
        render(inertia_request(), "Items", {"error": fail})


def test_nested_merge_wrapper_cannot_reuse_live_prop_path():
    listener = LiveListener(LiveChannel("items"), "updated")
    prop = always(lambda: merge([])).live(listener)
    with pytest.raises(ValueError, match="Live props cannot merge"):
        render(inertia_request(), "Items", {"items": prop})


def test_prepend_paths_are_exposed_in_page_metadata():
    page = loads(
        render(
            inertia_request(), "Items", {"items": merge({"data": []}, prepend="data")}
        ).content
    )
    assert page["prependProps"] == ["items.data"]
    assert "mergeProps" not in page


def test_inertia_response_accepts_positional_content_and_status_keyword():
    response = InertiaResponse(
        inertia_request(), "Items", None, None, {"X-Extra": "yes"}, "custom", status=202
    )
    assert response.status_code == 202
    assert response.content == b"custom"
    assert response.headers["X-Extra"] == "yes"
    assert response.headers["X-Inertia"] == "true"


@pytest.mark.parametrize(
    "expires_at, expected",
    [
        (datetime(2030, 1, 1), 1893456000000),
        (datetime(2030, 1, 1, tzinfo=timezone.utc), 1893456000000),
        (timedelta(seconds=2), 1893456002000),
        (2.5, 1893456002500),
    ],
)
def test_once_expiry_formats(monkeypatch, expires_at, expected):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2030, 1, 1, tzinfo=tz)

    monkeypatch.setattr("inertia.prop_classes.datetime", FixedDateTime)
    if isinstance(expires_at, datetime):
        expires_at = FixedDateTime.fromisoformat(expires_at.isoformat())
    assert once(1, expires_at=expires_at).once_expires_at() == expected


def test_once_rejects_an_invalid_expiry():
    with pytest.raises(TypeError, match="expires_at must be"):
        once(1, expires_at="tomorrow").once_expires_at()


def test_merge_configuration_rejects_incompatible_options():
    with pytest.raises(ValueError, match="deep_merge cannot be combined"):
        merge([], append=True, deep_merge=True)
    with pytest.raises(ValueError, match="append and prepend cannot both"):
        merge([], append=True, prepend=True)


def test_deferred_and_scroll_merge_paths():
    prop = defer(lambda: [], merge=True)
    assert isinstance(prop, DeferredProp)
    assert prop.merge_paths("items") == ["items"]
    assert prop.merge_paths("items", prepend=True) == []
    assert ScrollProp([], {}).merge_paths("items", prepend=True) == []


def test_mergeable_prop_extension_defaults():
    class CustomMergeProp(MergeableProp):
        def should_merge(self):
            return super().should_merge() is None

    prop = CustomMergeProp()
    assert prop.should_merge()
    assert not prop.should_deep_merge()
    assert prop.match_on() == []
