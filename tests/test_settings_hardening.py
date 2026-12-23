"""Security regression tests for the Settings API. All secrets are synthetic; no network."""
import json
import logging
import stat
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from httpx import AsyncClient

from job_radar.config import settings as app_config
from job_radar.services import settings_store
from job_radar.services.discord_webhook import is_valid_discord_webhook_url
from job_radar.services.handoff import JobOpsClient
from job_radar.services.settings_store import AppSettingsModel, load_settings, save_settings

SETTINGS_URL = "/api/v1/settings"
HEADER = "X-Radar-Proxy-Token"
TOKEN = "synthetic-proxy-token"
AUTH = {HEADER: TOKEN}
PASSWORD = "synthetic-stored-password"
ENV_PASSWORD = "synthetic-env-password"
WEBHOOK = "https://discord.com/api/webhooks/123/synthetic-hook-secret"
ENV_WEBHOOK = "https://discord.com/api/webhooks/456/synthetic-env-secret"
PINNED = "http://pinned-jobops.test:3005"

ROUTES = [
    ("GET", SETTINGS_URL),
    ("PATCH", SETTINGS_URL),
    ("POST", f"{SETTINGS_URL}/test-jobops"),
    ("POST", f"{SETTINGS_URL}/test-discord-webhook"),
]

_ORIGINAL_POST = httpx.AsyncClient.post


@pytest.fixture(autouse=True)
def isolated_settings_file(tmp_path, monkeypatch):
    monkeypatch.delenv("SETTINGS_FILE_PATH", raising=False)
    path = tmp_path / "app_settings.json"
    monkeypatch.setattr(settings_store, "DEFAULT_CONFIG_PATH", path)
    monkeypatch.setattr(app_config, "JOB_RADAR_PROXY_TOKEN", TOKEN)
    monkeypatch.setattr(app_config, "JOBOPS_ENDPOINT", PINNED)
    monkeypatch.setattr(app_config, "JOBOPS_USERNAME", None)
    monkeypatch.setattr(app_config, "JOBOPS_PASSWORD", None)
    monkeypatch.setattr(app_config, "DISCORD_WEBHOOK_URL", None)
    monkeypatch.setattr(app_config, "HANDOFF_ENABLED", False)
    return path


def _capture_outbound(calls, status_code=200, body=None, side_effect=None, headers=None):
    """Record and stub every outbound POST, passing only the ASGI test client through."""

    async def _fake_post(self, url, *args, **kwargs):
        if str(url).startswith("/"):
            return await _ORIGINAL_POST(self, url, *args, **kwargs)
        calls.append({"url": str(url), "json": kwargs.get("json"), "follow_redirects": self.follow_redirects})
        if side_effect is not None:
            raise side_effect
        return httpx.Response(status_code, json=body, headers=headers, request=httpx.Request("POST", url))

    return patch("httpx.AsyncClient.post", new=_fake_post)


# --- Proxy authentication -------------------------------------------------


@pytest.mark.parametrize("method,url", ROUTES)
@pytest.mark.parametrize("headers", [{}, {HEADER: ""}, {HEADER: "wrong"}, {HEADER: TOKEN + "x"}, {HEADER: b"\xff\xfe"}])
async def test_routes_reject_missing_or_wrong_token(client: AsyncClient, method, url, headers):
    calls = []
    with _capture_outbound(calls):
        resp = await client.request(method, url, headers=headers)
    assert resp.status_code == 403
    assert TOKEN not in resp.text
    assert calls == []


@pytest.mark.parametrize("method,url", ROUTES)
@pytest.mark.parametrize("configured", [None, "", "   "])
@pytest.mark.parametrize("supplied", [None, "", "   ", TOKEN])
async def test_routes_fail_closed_when_token_unset(client: AsyncClient, monkeypatch, method, url, configured, supplied):
    monkeypatch.setattr(app_config, "JOB_RADAR_PROXY_TOKEN", configured)
    headers = {} if supplied is None else {HEADER: supplied}
    resp = await client.request(method, url, headers=headers)
    assert resp.status_code == 403


async def test_duplicate_token_headers_rejected(client: AsyncClient):
    resp = await client.get(SETTINGS_URL, headers=[(HEADER, TOKEN), (HEADER, "other")])
    assert resp.status_code == 403


async def test_auth_precedes_body_parsing(client: AsyncClient):
    resp = await client.patch(SETTINGS_URL, content=b"{bad", headers={"Content-Type": "application/json"})
    assert resp.status_code == 403


async def test_correct_token_accepted_and_other_routes_unaffected(client: AsyncClient):
    assert (await client.get(SETTINGS_URL, headers=AUTH)).status_code == 200
    assert (await client.get("/api/v1/boards")).status_code == 200


# --- Write-only secrets ---------------------------------------------------


def _assert_no_secret_fields(resp):
    data = resp.json()
    assert "jobops_password" not in data
    assert "discord_webhook_url" not in data
    for secret in (PASSWORD, ENV_PASSWORD, WEBHOOK, ENV_WEBHOOK):
        assert secret not in resp.text
    return data


async def test_responses_only_expose_configured_booleans(client: AsyncClient):
    data = _assert_no_secret_fields(await client.get(SETTINGS_URL, headers=AUTH))
    assert data["jobops_password_configured"] is False
    assert data["discord_webhook_url_configured"] is False

    body = {"jobops_password": PASSWORD, "discord_webhook_url": WEBHOOK}
    patched = _assert_no_secret_fields(await client.patch(SETTINGS_URL, json=body, headers=AUTH))
    fetched = _assert_no_secret_fields(await client.get(SETTINGS_URL, headers=AUTH))
    for data in (patched, fetched):
        assert data["jobops_password_configured"] is True
        assert data["discord_webhook_url_configured"] is True

    assert load_settings().jobops_password == PASSWORD
    assert load_settings().discord_webhook_url == WEBHOOK


async def test_env_secrets_report_configured_but_are_never_persisted(
    client: AsyncClient, monkeypatch, isolated_settings_file
):
    monkeypatch.setattr(app_config, "JOBOPS_PASSWORD", ENV_PASSWORD)
    monkeypatch.setattr(app_config, "DISCORD_WEBHOOK_URL", ENV_WEBHOOK)

    data = _assert_no_secret_fields(await client.get(SETTINGS_URL, headers=AUTH))
    assert data["jobops_password_configured"] is True
    assert data["discord_webhook_url_configured"] is True

    resp = await client.patch(
        SETTINGS_URL,
        json={"handoff_enabled": True, "jobops_password": "", "discord_webhook_url": ""},
        headers=AUTH,
    )
    _assert_no_secret_fields(resp)
    persisted = isolated_settings_file.read_text()
    assert ENV_PASSWORD not in persisted
    assert ENV_WEBHOOK not in persisted
    assert PINNED not in persisted


@pytest.mark.parametrize("value", ["", "   ", None, "missing"])
async def test_blank_null_or_missing_secrets_are_preserved(client: AsyncClient, value):
    save_settings(AppSettingsModel(jobops_password=PASSWORD, discord_webhook_url=WEBHOOK))
    body = {"handoff_enabled": True}
    if value != "missing":
        body.update(jobops_password=value, discord_webhook_url=value)

    resp = await client.patch(SETTINGS_URL, json=body, headers=AUTH)
    assert resp.status_code == 200
    stored = load_settings()
    assert stored.handoff_enabled is True
    assert stored.jobops_password == PASSWORD
    assert stored.discord_webhook_url == WEBHOOK


@pytest.mark.parametrize("preexisting", [False, True])
async def test_settings_file_is_owner_only(client: AsyncClient, isolated_settings_file, preexisting):
    if preexisting:
        isolated_settings_file.write_text(json.dumps({"scheduler_anchor_time": "09:15", "padding": "x" * 5000}))
        isolated_settings_file.chmod(0o644)
    resp = await client.patch(SETTINGS_URL, json={"jobops_password": PASSWORD}, headers=AUTH)
    assert resp.status_code == 200
    assert stat.S_IMODE(isolated_settings_file.stat().st_mode) == 0o600
    assert json.loads(isolated_settings_file.read_text())["jobops_password"] == PASSWORD


# --- Validation never echoes input ----------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"jobops_password": [PASSWORD]},
        {"jobops_password": {"nested": PASSWORD}},
        {"discord_webhook_url": f"https://evil.test/{PASSWORD}"},
        [PASSWORD],
        {"scheduler_interval_hours": 5, "jobops_password": PASSWORD},
    ],
)
async def test_validation_errors_do_not_echo_input(client: AsyncClient, isolated_settings_file, caplog, body):
    with caplog.at_level(logging.DEBUG):
        resp = await client.patch(SETTINGS_URL, json=body, headers=AUTH)
    assert resp.status_code == 422
    assert PASSWORD not in resp.text
    assert PASSWORD not in caplog.text
    assert all(set(err) == {"loc", "msg", "type"} for err in resp.json()["detail"])
    assert not isolated_settings_file.exists()


async def test_malformed_json_does_not_echo_input(client: AsyncClient):
    resp = await client.patch(
        SETTINGS_URL,
        content=f'{{"jobops_password": "{PASSWORD}"'.encode(),
        headers={**AUTH, "Content-Type": "application/json"},
    )
    assert resp.status_code == 422
    assert PASSWORD not in resp.text


# --- Job Ops endpoint pinning ---------------------------------------------


async def test_patch_rejects_endpoint_change(client: AsyncClient, isolated_settings_file):
    resp = await client.patch(SETTINGS_URL, json={"jobops_endpoint": "http://evil.test"}, headers=AUTH)
    assert resp.status_code == 400
    assert "evil.test" not in resp.text
    assert not isolated_settings_file.exists()
    assert app_config.JOBOPS_ENDPOINT == PINNED


@pytest.mark.parametrize("value", [PINNED, PINNED + "/", "", None])
async def test_patch_tolerates_unchanged_or_blank_endpoint(client: AsyncClient, value):
    resp = await client.patch(SETTINGS_URL, json={"jobops_endpoint": value}, headers=AUTH)
    assert resp.status_code == 200
    assert resp.json()["jobops_endpoint"] == PINNED
    assert load_settings().jobops_endpoint is None


async def test_jobops_test_uses_only_server_values(client: AsyncClient):
    save_settings(
        AppSettingsModel(jobops_endpoint="http://evil-stored.test", jobops_username="user", jobops_password=PASSWORD)
    )
    calls = []
    with _capture_outbound(calls, body={"ok": True, "data": {"token": "synthetic"}}):
        resp = await client.post(
            f"{SETTINGS_URL}/test-jobops",
            json={"jobops_endpoint": "http://evil.test", "jobops_password": "other"},
            headers=AUTH,
        )
    assert resp.json()["status"] == "connected"
    assert calls == [
        {
            "url": f"{PINNED}/api/auth/login",
            "json": {"username": "user", "password": PASSWORD},
            "follow_redirects": False,
        }
    ]


async def test_jobops_test_ignores_stored_endpoint_when_server_unset(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(app_config, "JOBOPS_ENDPOINT", None)
    save_settings(AppSettingsModel(jobops_endpoint="http://evil-stored.test", jobops_password=PASSWORD))
    calls = []
    with _capture_outbound(calls):
        resp = await client.post(f"{SETTINGS_URL}/test-jobops", headers=AUTH)
    assert resp.status_code == 400
    assert calls == []


@pytest.mark.parametrize("exc", [httpx.ConnectError(f"boom {PASSWORD}"), httpx.InvalidURL(f"bad {PASSWORD}")])
async def test_jobops_test_errors_are_generic(client: AsyncClient, exc):
    with _capture_outbound([], side_effect=exc):
        resp = await client.post(f"{SETTINGS_URL}/test-jobops", headers=AUTH)
    assert resp.json()["status"] == "unreachable"
    assert PASSWORD not in resp.text


def test_handoff_client_pins_endpoint_and_withholds_credentials_elsewhere():
    save_settings(
        AppSettingsModel(jobops_endpoint="http://evil-stored.test", jobops_username="user", jobops_password=PASSWORD)
    )
    pinned = JobOpsClient()
    assert pinned.base_endpoint == PINNED
    assert pinned.password == PASSWORD

    other = JobOpsClient(endpoint="http://other.test")
    assert other.username is None
    assert other.password is None

    explicit = JobOpsClient(endpoint="http://other.test", username="u", password="p")
    assert (explicit.username, explicit.password) == ("u", "p")


async def test_handoff_does_not_follow_redirects():
    save_settings(AppSettingsModel(handoff_enabled=True, jobops_username="user", jobops_password=PASSWORD))
    calls = []
    with _capture_outbound(calls, status_code=307, headers={"Location": "http://evil.test"}):
        with pytest.raises(httpx.HTTPStatusError):
            await JobOpsClient().push_candidate({"job": {}})
    assert calls
    assert all(c["url"].startswith(PINNED) and c["follow_redirects"] is False for c in calls)


async def test_handoff_auth_failure_log_is_generic(caplog):
    save_settings(AppSettingsModel(jobops_username="user", jobops_password=PASSWORD))
    http_client = AsyncMock()
    http_client.post.side_effect = httpx.ConnectError(f"boom {PASSWORD}")
    with caplog.at_level(logging.DEBUG):
        assert await JobOpsClient()._ensure_token(http_client) is None
    assert "authentication failed" in caplog.text
    assert PASSWORD not in caplog.text


# --- Discord destinations -------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        WEBHOOK,
        "https://discordapp.com/api/webhooks/1/a-b_C",
        "https://ptb.discord.com/api/v10/webhooks/1/abc",
        "https://canary.discord.com:443/api/webhooks/1/abc?thread_id=99",
    ],
)
def test_valid_discord_urls(url):
    assert is_valid_discord_webhook_url(url)


INVALID_WEBHOOKS = [
    "http://discord.com/api/webhooks/1/abc",
    "https://evil.test/api/webhooks/1/abc",
    "https://discord.com.evil.test/api/webhooks/1/abc",
    "https://evildiscord.com/api/webhooks/1/abc",
    "https://discord.com@evil.test/api/webhooks/1/abc",
    "https://user:pw@discord.com/api/webhooks/1/abc",
    "https://discord.com:8443/api/webhooks/1/abc",
    "https://discord.com/api/users/@me",
    "https://discord.com/api/webhooks/1/abc/../../../x",
    "https://discord.com/api/webhooks/1/abc#frag",
    "https://discord.com/api/webhooks/1/abc\n",
    "http://127.0.0.1/api/webhooks/1/abc",
]


@pytest.mark.parametrize("url", INVALID_WEBHOOKS)
def test_invalid_discord_urls(url):
    assert not is_valid_discord_webhook_url(url)


async def test_patch_rejects_non_discord_webhook(client: AsyncClient):
    save_settings(AppSettingsModel(discord_webhook_url=WEBHOOK))
    resp = await client.patch(
        SETTINGS_URL, json={"discord_webhook_url": "https://evil.test/api/webhooks/1/abc"}, headers=AUTH
    )
    assert resp.status_code == 422
    assert load_settings().discord_webhook_url == WEBHOOK


async def test_discord_test_refuses_invalid_stored_url(client: AsyncClient):
    save_settings(AppSettingsModel(discord_webhook_url="https://evil.test/secret-path"))
    calls = []
    with _capture_outbound(calls):
        resp = await client.post(f"{SETTINGS_URL}/test-discord-webhook", headers=AUTH)
    assert resp.json()["ok"] is False
    assert "evil.test" not in resp.text
    assert calls == []


@pytest.mark.parametrize("stored,expected", [(WEBHOOK, WEBHOOK), ("", ENV_WEBHOOK)])
async def test_discord_test_uses_stored_then_env(client: AsyncClient, monkeypatch, stored, expected):
    monkeypatch.setattr(app_config, "DISCORD_WEBHOOK_URL", ENV_WEBHOOK)
    save_settings(AppSettingsModel(discord_webhook_url=stored))
    calls = []
    with _capture_outbound(calls, status_code=204):
        resp = await client.post(
            f"{SETTINGS_URL}/test-discord-webhook",
            json={"discord_webhook_url": "https://discord.com/api/webhooks/999/other"},
            headers=AUTH,
        )
    assert resp.json()["ok"] is True
    assert [c["url"] for c in calls] == [expected]
    assert calls[0]["follow_redirects"] is False


async def test_discord_test_redirect_is_failure(client: AsyncClient):
    save_settings(AppSettingsModel(discord_webhook_url=WEBHOOK))
    with _capture_outbound([], status_code=302, headers={"Location": "http://evil.test"}):
        resp = await client.post(f"{SETTINGS_URL}/test-discord-webhook", headers=AUTH)
    assert resp.json() == {"ok": False, "message": "Webhook test failed: HTTP 302"}


def test_httpx_request_log_does_not_leak_webhook(caplog):
    with caplog.at_level(logging.INFO, logger="httpx"):
        logging.getLogger("httpx").info('HTTP Request: %s %s', "POST", httpx.URL(WEBHOOK))
        logging.getLogger("httpx").info('HTTP Request: %s %s', "GET", httpx.URL("https://example.test/ok"))
    assert "synthetic-hook-secret" not in caplog.text
    assert "https://example.test/ok" in caplog.text
