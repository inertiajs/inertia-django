import json
from unittest.mock import Mock, patch

from django.test import override_settings

from inertia.test import InertiaTestCase, inertia_div, inertia_page


@override_settings(
    INERTIA_SSR_ENABLED=True,
    INERTIA_SSR_URL="ssr-url",
    INERTIA_VERSION="1.0",
)
class SSRTestCase(InertiaTestCase):
    @patch("inertia.http.httpx2")
    def test_it_returns_ssr_calls(self, mock_request):
        mock_response = Mock()
        mock_response.json.return_value = {
            "body": "<div>Body Works</div>",
            "head": "<title>Head works</title>",
        }

        mock_request.Client.return_value.__enter__.return_value.post.return_value = (
            mock_response
        )

        response = self.client.get("/props/")

        mock_request.Client.return_value.__enter__.return_value.post.assert_called_once_with(
            "ssr-url/render",
            content=json.dumps(
                inertia_page("props", props={"name": "Brandon", "sport": "Hockey"})
            ),
            headers={"Content-Type": "application/json"},
        )
        self.assertTemplateUsed("inertia_ssr.html")
        self.assertContains(response, "<div>Body Works</div>")
        self.assertContains(response, "head--<title>Head works</title>--head")

    @patch("inertia.http.httpx2")
    def test_it_returns_ssr_calls_with_template_data(self, mock_request):
        mock_response = Mock()
        mock_response.json.return_value = {
            "body": "<div>Body Works</div>",
            "head": "<title>Head works</title>",
        }

        mock_request.Client.return_value.__enter__.return_value.post.return_value = (
            mock_response
        )

        response = self.client.get("/template_data/")

        self.assertTemplateUsed("inertia_ssr.html")
        self.assertContains(response, "<div>Body Works</div>")
        self.assertContains(response, "head--<title>Head works</title>--head")
        self.assertContains(response, "Brian, Basketball")

    @patch("inertia.http.httpx2")
    def test_it_uses_inertia_if_inertia_requests_are_made(self, mock_requests):
        response = self.inertia.get("/props/")

        mock_requests.Client.return_value.__enter__.return_value.post.assert_not_called()
        self.assertJSONResponse(
            response,
            inertia_page("props", props={"name": "Brandon", "sport": "Hockey"}),
        )

    @patch("inertia.http.httpx2")
    def test_it_fallsback_on_failure(self, mock_requests):
        def uh_oh(*args, **kwargs):
            raise ValueError()  # SSR errors are logged and fall back to client-side rendering

        mock_response = Mock()
        mock_response.raise_for_status.side_effect = uh_oh
        mock_requests.Client.return_value.__enter__.return_value.post.return_value = (
            mock_response
        )

        response = self.client.get("/props/")
        self.assertContains(
            response, inertia_div("props", props={"name": "Brandon", "sport": "Hockey"})
        )

    @patch("inertia.http.logger")
    @patch("inertia.http.httpx2")
    def test_it_logs_exception_on_ssr_failure(self, mock_requests, mock_logger):
        error = ValueError("SSR rendering failed")

        mock_response = Mock()
        mock_response.raise_for_status.side_effect = error
        mock_requests.Client.return_value.__enter__.return_value.post.return_value = (
            mock_response
        )

        self.client.get("/props/")

        mock_logger.exception.assert_called_once_with("SSR render request failed")


def test_optional_ssr_dependency_falls_back(monkeypatch, caplog):
    import sys
    from importlib.util import module_from_spec, spec_from_file_location

    from django.test import RequestFactory, override_settings

    import inertia.http

    monkeypatch.setitem(sys.modules, "httpx2", None)
    spec = spec_from_file_location("inertia._http_without_ssr", inertia.http.__file__)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)

    request = RequestFactory().get("/props/")
    request.session = {}
    with override_settings(INERTIA_SSR_ENABLED=True):
        response = module.render(request, "Props", {"name": "Fallback"})

    assert b'"name": "Fallback"' in response.content
    assert "Install inertia-django[ssr] to enable SSR" in caplog.text
