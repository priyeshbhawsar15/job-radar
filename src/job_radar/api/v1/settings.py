import hmac
import logging
from typing import Callable, List, Optional

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, field_validator

from job_radar.config import settings as app_config
from job_radar.services.discord_webhook import effective_discord_webhook_url, is_valid_discord_webhook_url
from job_radar.services.settings_store import load_settings, save_settings
from job_radar.services.scheduler import scheduler_service
from job_radar.services.scheduler_alignment import ALLOWED_INTERVAL_HOURS, DEFAULT_ANCHOR_TIME, is_valid_anchor_time

logger = logging.getLogger(__name__)

PROXY_TOKEN_HEADER = "X-Radar-Proxy-Token"


def _require_proxy_token(request: Request) -> None:
    """Only the authenticating reverse proxy may reach Settings; closed when no token is configured."""
    expected = (app_config.JOB_RADAR_PROXY_TOKEN or "").strip()
    if not expected:
        logger.error("JOB_RADAR_PROXY_TOKEN is not configured; refusing Settings request.")
        raise HTTPException(status_code=403, detail="Forbidden")
    supplied = request.headers.getlist(PROXY_TOKEN_HEADER)
    # Starlette decodes header bytes as latin-1, so this recovers the raw bytes.
    if len(supplied) != 1 or not hmac.compare_digest(supplied[0].encode("latin-1"), expected.encode("utf-8")):
        raise HTTPException(status_code=403, detail="Forbidden")


class SettingsRoute(APIRoute):
    """Authenticates before the body is read, and strips submitted values from validation errors."""

    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()

        async def secured_handler(request: Request):
            _require_proxy_token(request)
            try:
                return await handler(request)
            except RequestValidationError as exc:
                detail = [{key: err[key] for key in ("loc", "msg", "type")} for err in exc.errors()]
            return JSONResponse(status_code=422, content={"detail": detail})

        return secured_handler


router = APIRouter(prefix="/settings", tags=["Settings"], route_class=SettingsRoute)


class SettingsResponse(BaseModel):
    scheduler_enabled: bool
    scheduler_interval_hours: Optional[int] = None
    scheduler_anchor_time: str = DEFAULT_ANCHOR_TIME
    selected_board_ids: List[str] = []
    handoff_enabled: bool
    jobops_endpoint: Optional[str] = None
    jobops_username: Optional[str] = None
    jobops_password_configured: bool = False
    discord_webhook_enabled: bool = False
    discord_webhook_url_configured: bool = False
    global_browser_concurrency: int = 10
    jobops_import_batch_size: int = 50
    next_scheduled_run_at: Optional[str] = None


class UpdateSettingsRequest(BaseModel):
    scheduler_enabled: Optional[bool] = None
    scheduler_interval_hours: Optional[int] = None
    scheduler_anchor_time: Optional[str] = None
    selected_board_ids: Optional[List[str]] = None
    handoff_enabled: Optional[bool] = None
    # Accepted only when blank or equal to the server-configured endpoint.
    jobops_endpoint: Optional[str] = None
    jobops_username: Optional[str] = None
    # Write-only: blank, null or missing preserves the stored value.
    jobops_password: Optional[str] = None
    discord_webhook_enabled: Optional[bool] = None
    discord_webhook_url: Optional[str] = None
    global_browser_concurrency: Optional[int] = None
    jobops_import_batch_size: Optional[int] = None

    @field_validator("discord_webhook_url")
    @classmethod
    def _validate_discord_webhook_url(cls, value: Optional[str]) -> Optional[str]:
        value = (value or "").strip()
        if value and not is_valid_discord_webhook_url(value):
            raise ValueError("discord_webhook_url must be an https Discord webhook URL")
        return value or None

    @field_validator("scheduler_anchor_time")
    @classmethod
    def _validate_anchor_time(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and not is_valid_anchor_time(value):
            raise ValueError("scheduler_anchor_time must be a strict HH:mm value (00:00-23:59)")
        return value

    @field_validator("scheduler_interval_hours")
    @classmethod
    def _validate_interval_hours(cls, value: Optional[int]) -> Optional[int]:
        if value is not None and value not in ALLOWED_INTERVAL_HOURS:
            raise ValueError(f"scheduler_interval_hours must be one of {ALLOWED_INTERVAL_HOURS} or None")
        return value


class TestJobOpsResponse(BaseModel):
    status: str
    detail: Optional[str] = None


class TestDiscordWebhookResponse(BaseModel):
    ok: bool
    message: str


def _is_set(value: Optional[str]) -> bool:
    return bool(value and value.strip())


def _to_response(stored) -> SettingsResponse:
    next_run_iso = None
    try:
        jobs = scheduler_service.scheduler.get_jobs()
        if jobs:
            next_time = jobs[0].next_run_time
            if next_time:
                next_run_iso = next_time.isoformat()
    except Exception:
        pass

    return SettingsResponse(
        scheduler_enabled=stored.scheduler_enabled,
        scheduler_interval_hours=stored.scheduler_interval_hours,
        scheduler_anchor_time=stored.scheduler_anchor_time,
        selected_board_ids=stored.selected_board_ids,
        handoff_enabled=stored.handoff_enabled,
        jobops_endpoint=app_config.JOBOPS_ENDPOINT,
        jobops_username=stored.jobops_username,
        jobops_password_configured=_is_set(stored.jobops_password) or _is_set(app_config.JOBOPS_PASSWORD),
        discord_webhook_enabled=stored.discord_webhook_enabled,
        discord_webhook_url_configured=bool(effective_discord_webhook_url(stored)),
        global_browser_concurrency=stored.global_browser_concurrency,
        jobops_import_batch_size=stored.jobops_import_batch_size,
        next_scheduled_run_at=next_run_iso,
    )


@router.get("", response_model=SettingsResponse)
async def get_settings():
    stored = load_settings()
    return _to_response(stored)


@router.patch("", response_model=SettingsResponse)
async def update_settings(req: UpdateSettingsRequest):
    update_data = req.model_dump(exclude_unset=True)

    endpoint = (update_data.pop("jobops_endpoint", None) or "").strip()
    if endpoint and endpoint.rstrip("/") != (app_config.JOBOPS_ENDPOINT or "").rstrip("/"):
        raise HTTPException(
            status_code=400,
            detail="The Job Ops endpoint is managed by server configuration (JOBOPS_ENDPOINT).",
        )
    for secret in ("jobops_password", "discord_webhook_url"):
        if not _is_set(update_data.get(secret)):
            update_data.pop(secret, None)

    updated = load_settings().model_copy(update=update_data)
    save_settings(updated)
    scheduler_service.sync_pipeline_job()

    app_config.HANDOFF_ENABLED = updated.handoff_enabled

    return _to_response(updated)


@router.post("/test-jobops", response_model=TestJobOpsResponse)
async def test_jobops_connection():
    """Test saved credentials against the server-configured endpoint; request values are never used."""
    stored = load_settings()
    endpoint = app_config.JOBOPS_ENDPOINT
    username = stored.jobops_username or app_config.JOBOPS_USERNAME
    password = stored.jobops_password or app_config.JOBOPS_PASSWORD
    if not endpoint:
        raise HTTPException(status_code=400, detail="Job Ops endpoint not configured")

    url = f"{endpoint.rstrip('/')}/api/auth/login"
    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as http_client:
            resp = await http_client.post(
                url, json={"username": username, "password": password}
            )
    except (httpx.RequestError, httpx.InvalidURL):
        return TestJobOpsResponse(status="unreachable", detail="Could not reach Job Ops")

    try:
        body = resp.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}

    if (
        resp.status_code == 200
        and body.get("ok") is True
        and body.get("data", {}).get("token")
    ):
        return TestJobOpsResponse(status="connected", detail="Authentication successful")
    if resp.status_code in (400, 401, 403) or body.get("ok") is False:
        return TestJobOpsResponse(status="unauthorized", detail="Invalid credentials")
    return TestJobOpsResponse(status="unreachable", detail=f"HTTP {resp.status_code}")


@router.post("/test-discord-webhook", response_model=TestDiscordWebhookResponse)
async def test_discord_webhook():
    """Test the saved webhook; request values are never used."""
    webhook_url = effective_discord_webhook_url(load_settings())
    if not webhook_url:
        return TestDiscordWebhookResponse(
            ok=False, message="Discord webhook is not configured. Save a webhook URL first."
        )
    if not is_valid_discord_webhook_url(webhook_url):
        return TestDiscordWebhookResponse(
            ok=False, message="The configured webhook is not a valid Discord webhook URL."
        )

    payload = {
        "embeds": [
            {
                "title": "🎯 Job Radar Discord Webhook Test Connection",
                "color": 0x10B981,
                "description": "This is a test notification from Job Radar's Settings page.",
            }
        ]
    }

    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as http_client:
            response = await http_client.post(webhook_url, json=payload)
            response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        return TestDiscordWebhookResponse(
            ok=False, message=f"Webhook test failed: HTTP {exc.response.status_code}"
        )
    except httpx.RequestError:
        return TestDiscordWebhookResponse(ok=False, message="Webhook test failed: could not reach Discord")

    return TestDiscordWebhookResponse(ok=True, message="Test notification delivered to Discord successfully!")
