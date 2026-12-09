"""resolve_attachment_url: cookie-bearing hops only, stop at the signed URL."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from tahuti.client import ManageBacClient, SessionExpiredError
from tahuti.exceptions import CommandError
from tahuti.mcp_server import resolve_attachment_url

BASE = "https://myschool.managebac.cn"
ATT = f"{BASE}/attachments/abc--def"
SIGNED = "https://bucket.s3.amazonaws.com/file.docx?X-Amz-Signature=zzz"


def _resp(status: int, location: str | None = None) -> MagicMock:
    r = MagicMock()
    r.status_code = status
    r.headers = {"Location": location} if location else {}
    return r


@pytest.fixture()
def client():
    c = ManageBacClient("myschool", "managebac.cn")
    c.request_delay = 0
    c.session = MagicMock()
    return c


def test_returns_first_off_host_location_without_requesting_it(client):
    client.session.request.side_effect = [_resp(302, SIGNED)]
    assert client.resolve_attachment_url(ATT) == {"resolved": True, "url": SIGNED}
    assert client.session.request.call_count == 1
    assert client.session.request.call_args.args[1] == ATT


def test_follows_same_host_hops_then_resolves(client):
    client.session.request.side_effect = [
        _resp(302, "/attachments/next"),
        _resp(302, SIGNED),
    ]
    assert client.resolve_attachment_url(ATT)["url"] == SIGNED
    assert client.session.request.call_args.args[1] == f"{BASE}/attachments/next"


def test_login_redirect_raises_session_expired(client):
    client.session.request.side_effect = [_resp(302, f"{BASE}/login")]
    with pytest.raises(SessionExpiredError):
        client.resolve_attachment_url(ATT)


def test_direct_200_is_unresolved(client):
    client.session.request.side_effect = [_resp(200)]
    out = client.resolve_attachment_url(ATT)
    assert out["resolved"] is False and out["url"] == ATT


def test_http_error_raises(client):
    client.session.request.side_effect = [_resp(404)]
    with pytest.raises(CommandError):
        client.resolve_attachment_url(ATT)


def test_downgrade_to_http_is_blocked(client):
    client.session.request.side_effect = [_resp(302, "http://evil.example/x")]
    with pytest.raises(CommandError):
        client.resolve_attachment_url(ATT)


@pytest.mark.parametrize(
    "bad",
    ["https://evil.example/attachments/x", f"http://myschool.managebac.cn/a", "/attachments/x"],
)
def test_refuses_foreign_or_insecure_start_url_before_any_request(client, bad):
    with pytest.raises(CommandError):
        client.resolve_attachment_url(bad)
    client.session.request.assert_not_called()


def test_mcp_tool_returns_json_and_errors():
    fake = MagicMock()
    fake.resolve_attachment_url.return_value = {"resolved": True, "url": SIGNED}
    with patch("tahuti.mcp_server.build_client", return_value=(MagicMock(), fake, "e")):
        assert json.loads(resolve_attachment_url(ATT))["url"] == SIGNED
        fake.resolve_attachment_url.side_effect = SessionExpiredError("expired")
        assert "error" in json.loads(resolve_attachment_url(ATT))
