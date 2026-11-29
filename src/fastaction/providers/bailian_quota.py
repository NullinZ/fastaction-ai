from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta

import httpx

from fastaction.logging import get_logger
from fastaction.settings import get_settings

logger = get_logger("fastaction.bailian_quota")
_snapshot: dict | None = None


def quota_datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


def current_bailian_quota() -> dict | None:
    if _snapshot is None:
        return None
    observed = quota_datetime(_snapshot.get("observed_at"))
    max_age = timedelta(seconds=max(60, get_settings().qwen_quota_max_age_seconds))
    now = datetime.now(UTC)
    return _snapshot if observed and now - max_age < observed <= now + timedelta(seconds=30) else None


async def refresh_bailian_quota(client: httpx.AsyncClient, url: str, token: str) -> None:
    global _snapshot
    async with asyncio.timeout(30):
        response = await client.get(url, headers={"Authorization": f"Bearer {token}"})
        response.raise_for_status()
        payload = response.json()
    snapshot = payload.get("data") if isinstance(payload, dict) else None
    if (
        not isinstance(snapshot, dict)
        or snapshot.get("source") != "aliyun_bailian"
        or snapshot.get("region") != "cn-beijing"
        or not isinstance(snapshot.get("models"), dict)
    ):
        raise ValueError("Invalid Bailian quota snapshot")
    observed = quota_datetime(snapshot.get("observed_at"))
    previous = quota_datetime(_snapshot.get("observed_at")) if _snapshot else None
    if observed is None or observed > datetime.now(UTC) + timedelta(seconds=30) or (previous and observed < previous):
        raise ValueError("Invalid Bailian observation time")
    _snapshot = snapshot


async def _poll_bailian_quota(url: str, token: str, interval: int) -> None:
    async with httpx.AsyncClient(timeout=27, follow_redirects=False) as client:
        while True:
            try:
                await refresh_bailian_quota(client, url, token)
            except (httpx.HTTPError, TimeoutError, ValueError) as error:
                logger.warning("bailian_quota.refresh_failed", error_type=type(error).__name__)
            await asyncio.sleep(interval)


@asynccontextmanager
async def bailian_quota_lifespan(_app: object) -> AsyncIterator[None]:
    settings = get_settings()
    url, token = settings.qwen_quota_url, settings.qwen_quota_token
    if not url:
        yield
        return
    try:
        endpoint = httpx.URL(url)
        configured = (
            endpoint.scheme == "https" and endpoint.host and not endpoint.userinfo
            and not endpoint.query and not endpoint.fragment and len(token) >= 32
        )
    except httpx.InvalidURL:
        configured = False
    if not configured:
        logger.warning("bailian_quota.invalid_configuration")
        yield
        return
    task = asyncio.create_task(_poll_bailian_quota(url, token, max(30, settings.qwen_quota_refresh_seconds)))
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
