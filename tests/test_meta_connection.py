import pytest
import requests

from aic_page.generation import WorkflowError
from aic_page.publishing import Meta, MetaAPIError
from aic_page.storage import Store


@pytest.fixture
def client(tmp_path, monkeypatch):
    store = Store(tmp_path / "meta")
    store.set("page_id", "123")
    store.set("graph_version", "v26.0")
    monkeypatch.setattr("aic_page.publishing.get_secret", lambda _: "private-test-token")
    return Meta(store)


def test_preflight_requests_only_supported_page_fields(client, monkeypatch):
    calls = []

    def request(method, url, **kwargs):
        calls.append(url)
        assert method == "GET"
        assert kwargs["params"] == {"fields": "id,name"}
        assert kwargs["headers"] == {"Authorization": "Bearer private-test-token"}
        assert "private-test-token" not in url
        return Response(200, {"id": "123", "name": "Test Page"})

    monkeypatch.setattr("aic_page.publishing.requests.request", request)
    assert client.preflight() == {"id": "123", "name": "Test Page"}
    assert calls == ["https://graph.facebook.com/v26.0/me", "https://graph.facebook.com/v26.0/123"]


def test_preflight_rejects_user_or_different_page_token(client, monkeypatch):
    monkeypatch.setattr("aic_page.publishing.requests.request", lambda *a, **k: Response(200, {"id": "999"}))
    with pytest.raises(WorkflowError, match="page_mismatch"):
        client.preflight()


class Response:
    def __init__(self, status, data):
        self.status_code, self.data = status, data

    def json(self):
        if isinstance(self.data, Exception):
            raise self.data
        return self.data


# The responses below all carry subcode 463, so code 190 resolves to the expired-token message.
@pytest.mark.parametrize("code,key", [(100, "meta_request_invalid"), (190, "meta_token_expired"),
                                      (10, "meta_permission_denied"), (200, "meta_permission_denied"), (999, "meta_failed")])
def test_meta_error_exposes_only_numeric_diagnostics(client, monkeypatch, code, key):
    response = Response(400, {"error": {"code": code, "error_subcode": 463,
                                      "message": "Do not expose private-test-token", "fbtrace_id": "private-test-token"}})
    monkeypatch.setattr("aic_page.publishing.requests.request", lambda *a, **k: response)
    with pytest.raises(MetaAPIError) as caught:
        client.preflight()
    error = caught.value
    assert str(error) == key
    assert (error.http_status, error.code, error.subcode) == (400, code, 463)
    assert "private-test-token" not in repr(vars(error)) + repr(error)


@pytest.mark.parametrize("data", [ValueError("private-test-token"), [], {"error": "private-test-token"},
                                 {"error": {"code": "private-test-token", "error_subcode": "private-test-token"}}])
def test_malformed_error_body_keeps_safe_http_diagnostic(client, monkeypatch, data):
    monkeypatch.setattr("aic_page.publishing.requests.request", lambda *a, **k: Response(502, data))
    with pytest.raises(MetaAPIError) as caught:
        client.preflight()
    assert caught.value.http_status == 502
    assert caught.value.code is None
    assert caught.value.subcode is None
    assert str(caught.value) == "meta_failed"


def test_connection_failure_does_not_expose_token(client, monkeypatch):
    def fail(*args, **kwargs):
        raise requests.ConnectionError("private-test-token")
    monkeypatch.setattr("aic_page.publishing.requests.request", fail)
    with pytest.raises(WorkflowError, match="meta_uncertain"):
        client.preflight()


def test_token_subcodes_say_what_to_actually_do():
    """Code 190 covers expiry, a password change and a revoked app alike; only the subcode tells them apart."""
    from aic_page.publishing import MetaAPIError
    cases = {463: "meta_token_expired", 467: "meta_token_expired", 460: "meta_token_password",
             458: "meta_token_reauthorise", 492: "meta_token_not_admin", None: "meta_token_invalid",
             1234: "meta_token_invalid"}
    for subcode, expected in cases.items():
        error = {"code": 190, "error_subcode": subcode} if subcode is not None else {"code": 190}
        raised = MetaAPIError(401, error)
        assert str(raised) == expected, (subcode, str(raised))
        assert raised.http_status == 401 and raised.code == 190
    assert str(MetaAPIError(403, {"code": 200})) == "meta_permission_denied"
    assert str(MetaAPIError(400, {"code": 100})) == "meta_request_invalid"


def test_every_message_the_tool_can_show_exists_in_every_language():
    """A missing key silently becomes the generic error, which is how a useful diagnosis gets lost."""
    import json
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    languages = {code: json.loads((root / "locales" / f"{code}.json").read_text(encoding="utf-8"))
                 for code in ("vi", "en", "ja")}
    reference = set(languages["vi"])
    for code, messages in languages.items():
        assert set(messages) == reference, f"{code} differs: {reference ^ set(messages)}"
    for key in ("meta_token_expired", "meta_token_password", "meta_token_reauthorise", "meta_token_not_admin",
                "provider_unavailable", "media_progress", "built", "illustrations", "generate_video",
                "generate_image", "publish_time_image", "series_week_image_help"):
        assert key in reference, key
