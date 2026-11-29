from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastaction.providers.bailian_quota import current_bailian_quota, quota_datetime
from fastaction.settings import get_settings

QWEN_FREE_QUOTA_MODEL_NAMES = [
    "qwen4-max",
    "qwen3.8-max-0902",
    "deepseek-v4.1-flash",
    "deepseek-v4.1-flash-1017",
    "kimi-k3.1-pro",
]

QWEN_SESSION_IDLE_MINUTES = 5



@dataclass
class QwenModelUsage:
    model_name: str
    quota_tokens: int = 1_000_000
    used_tokens: int = 0
    official_remaining_tokens: int = 0
    expires_at: datetime | None = None
    observed_at: datetime | None = None
    tokens_since_observation: int = 0
    request_count: int = 0
    success_count: int = 0
    fail_count: int = 0
    is_enabled: bool = True
    is_exhausted: bool = False
    last_status: str | None = None
    last_error: str | None = None
    last_latency_ms: int | None = None
    last_used_at: datetime | None = None


_MODEL_USAGE: dict[str, QwenModelUsage] = {}


def parse_qwen_free_quota_expires_at(raw_value: str | None) -> datetime | None:
    raw = (raw_value or "").strip()
    if not raw:
        return None
    normalized = raw.replace("Z", "+00:00")
    if len(normalized) == 10:
        normalized = f"{normalized}T23:59:59"
    try:
        return datetime.fromisoformat(normalized)
    except ValueError:
        return None


def qwen_free_quota_expires_at() -> datetime | None:
    return parse_qwen_free_quota_expires_at(
        get_settings().aliyun_bailian_free_quota_expires_at,
    )


def is_qwen_free_quota_expired(
    now: datetime | None = None,
    expires_at: datetime | None = None,
) -> bool:
    expiration = expires_at if expires_at is not None else qwen_free_quota_expires_at()
    if expiration is None:
        return False
    current = now or (datetime.now(UTC) if expiration.tzinfo else datetime.now().astimezone().replace(tzinfo=None))
    if expiration.tzinfo and current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    if current.tzinfo and expiration.tzinfo is None:
        current = current.replace(tzinfo=None)
    return current > expiration


def usage_total_tokens(usage: dict[str, Any] | None) -> int:
    if not usage:
        return 0
    for key in ("total_tokens", "totalTokens"):
        value = usage.get(key)
        if isinstance(value, int):
            return max(0, value)
    prompt = usage.get("prompt_tokens") or usage.get("input_tokens") or usage.get("inputTokens") or 0
    completion = (
        usage.get("completion_tokens")
        or usage.get("output_tokens")
        or usage.get("outputTokens")
        or 0
    )
    try:
        return max(0, int(prompt) + int(completion))
    except (TypeError, ValueError):
        return 0


def _account_quota() -> dict | None:
    settings = get_settings()
    if settings.qwen_quota_url:
        return current_bailian_quota()
    if not settings.qwen_free_quota_file:
        return None
    try:
        snapshot = json.loads(Path(settings.qwen_free_quota_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return snapshot if isinstance(snapshot, dict) else None


def qwen_quota_observed_at() -> str | None:
    snapshot = _account_quota()
    observed = quota_datetime(snapshot.get("observed_at")) if snapshot else None
    return observed.isoformat() if observed else None


def _eligible_quota(snapshot: dict, now: datetime) -> list[QwenModelUsage]:
    models = snapshot.get("models")
    if snapshot.get("region") != "cn-beijing" or not isinstance(models, dict):
        return []
    live = get_settings().qwen_quota_url
    observed = quota_datetime(snapshot.get("observed_at"))
    active = []
    for model, record in models.items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", model):
            continue
        if not live and model not in QWEN_FREE_QUOTA_MODEL_NAMES:
            continue
        if not isinstance(record, dict) or record.get("free_tier_only") is not True:
            continue
        remaining = record.get("remaining_tokens")
        total = record.get("total_tokens", max(remaining, 1_000_000) if type(remaining) is int else 0)
        if record.get("state") != "available" or type(remaining) is not int or type(total) is not int:
            continue
        expires_at = quota_datetime(record.get("expires_at"))
        if not 0 < remaining <= total or expires_at is None or now >= expires_at:
            continue
        row = _MODEL_USAGE.setdefault(model, QwenModelUsage(model_name=model))
        if row.expires_at != expires_at:
            row.is_exhausted = False
        if row.expires_at != expires_at or (observed and (not row.observed_at or observed > row.observed_at)):
            row.is_enabled = True
            row.tokens_since_observation = 0
        row.quota_tokens = total
        row.official_remaining_tokens = remaining
        row.expires_at = expires_at
        row.observed_at = observed
        if row.is_enabled and not row.is_exhausted and row.tokens_since_observation < remaining:
            active.append(row)
    return active


def select_qwen_candidates(preferred_model: str | None = None) -> list[QwenModelUsage]:
    if is_qwen_free_quota_expired():
        return []
    snapshot = _account_quota()
    if not snapshot:
        return []
    candidates = _eligible_quota(snapshot, datetime.now(UTC))
    preferred = (preferred_model or "").strip()
    return sorted(
        candidates,
        key=lambda row: (
            row.model_name != preferred,
            -row.official_remaining_tokens,
            row.tokens_since_observation,
            row.model_name,
        ),
    )


def record_qwen_success(
    row: QwenModelUsage,
    *,
    usage: dict[str, Any],
    latency_ms: int,
) -> dict[str, Any]:
    now = datetime.now().astimezone().replace(tzinfo=None)
    tokens = usage_total_tokens(usage)
    row.used_tokens += tokens
    row.tokens_since_observation += tokens
    row.request_count += 1
    row.success_count += 1
    row.last_status = "success"
    row.last_error = None
    row.last_latency_ms = latency_ms
    row.last_used_at = now
    return serialize_qwen_usage(row)


def record_qwen_failure(row: QwenModelUsage, error: Exception) -> None:
    row.request_count += 1
    row.fail_count += 1
    row.last_status = "failed"
    row.last_error = str(error)[:500]
    row.last_used_at = datetime.now().astimezone().replace(tzinfo=None)
    if is_free_quota_exhausted_error(error):
        row.is_exhausted = True
        row.last_status = "free_quota_exhausted"
    elif is_model_unavailable_error(error):
        row.is_enabled = False
        row.last_status = "model_unavailable"


def serialize_qwen_usage(row: QwenModelUsage) -> dict[str, Any]:
    remaining = row.official_remaining_tokens
    return {
        "model": row.model_name,
        "quota_tokens": row.quota_tokens,
        "used_tokens": row.quota_tokens - remaining,
        "local_used_tokens": row.used_tokens,
        "remaining_tokens": remaining,
        "usage_ratio": round(1 - remaining / max(1, row.quota_tokens), 6),
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "request_count": row.request_count,
        "success_count": row.success_count,
        "fail_count": row.fail_count,
        "is_enabled": row.is_enabled,
        "is_exhausted": row.is_exhausted,
        "last_status": row.last_status,
        "last_error": row.last_error,
        "last_latency_ms": row.last_latency_ms,
        "last_used_at": row.last_used_at.isoformat() if row.last_used_at else None,
        "supports_chat": True,
    }


def is_free_quota_exhausted_error(error: Exception) -> bool:
    text = str(error)
    return "AllocationQuota.FreeTierOnly" in text or "FreeTierOnly" in text


def is_model_unavailable_error(error: Exception) -> bool:
    text = str(error).lower()
    return (
        "model" in text
        and any(
            marker in text
            for marker in (
                "not exist",
                "not found",
                "not support",
                "unsupported",
                "invalid",
                "does not",
                "no access",
                "permission",
            )
        )
    )

