"""Discord webhook destination rules. The URL itself is a bearer secret: never log or return it."""
import logging
import re

from job_radar.config import settings

_WEBHOOK_URL = re.compile(
    r"https://(?:(?:canary|ptb)\.)?(?:discord|discordapp)\.com(?::443)?"
    r"/api/(?:v[0-9]{1,2}/)?webhooks/[0-9]{1,20}/[A-Za-z0-9_-]{1,200}"
    r"(?:\?thread_id=[0-9]{1,20})?"
)


def is_valid_discord_webhook_url(url: str) -> bool:
    return _WEBHOOK_URL.fullmatch(url) is not None


def effective_discord_webhook_url(stored) -> str:
    """Stored value first, then the server environment; empty when neither is set."""
    return (stored.discord_webhook_url or "").strip() or (settings.DISCORD_WEBHOOK_URL or "").strip()


def _drop_webhook_request_logs(record: logging.LogRecord) -> bool:
    return "/webhooks/" not in record.getMessage()


# httpx logs full request URLs at INFO, which would write the webhook token to logs.
logging.getLogger("httpx").addFilter(_drop_webhook_request_logs)
