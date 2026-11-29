import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fastaction.interfaces import router
from fastaction.providers import bailian_quota, qwen_model_pool
from fastaction.providers.qwen_model_pool import (
    QWEN_FREE_QUOTA_MODEL_NAMES,
    is_qwen_free_quota_expired,
    parse_qwen_free_quota_expires_at,
    record_qwen_failure,
    select_qwen_candidates,
)


def test_qwen_model_pool_includes_latest_bailian_free_quota_chat_models():
    models = set(QWEN_FREE_QUOTA_MODEL_NAMES)

    assert models == {
        "qwen4-max",
        "qwen3.8-max-0902",
        "deepseek-v4.1-flash",
        "deepseek-v4.1-flash-1017",
        "kimi-k3.1-pro",
    }


def test_models_without_current_bailian_free_quota_stay_out_of_pool():
    models = set(QWEN_FREE_QUOTA_MODEL_NAMES)

    assert "mimo-v2.5-pro" not in models
    assert "xiaomi/mimo-v2.5-pro" not in models
    assert "MiniMax/MiniMax-M2.7" not in models
    assert "qwen2.5-14b-instruct-1m" not in models
    assert "qwen2.5-coder-32b-instruct" not in models
    assert "qwen3-4b" not in models
    assert "qwen-plus" not in models
    assert "qwen3.7-max" not in models
    assert "qwen3.8-flash" not in models
    assert "deepseek-r1-distill-qwen-1.5b" not in models


def test_pool_routes_only_with_unexpired_protected_account_quota(tmp_path, monkeypatch):
    quota_file = tmp_path / "quota.json"
    monkeypatch.setattr(
        qwen_model_pool,
        "get_settings",
        lambda: SimpleNamespace(
            qwen_free_quota_file=str(quota_file),
            qwen_quota_url="",
            aliyun_bailian_free_quota_expires_at="",
        ),
    )
    assert select_qwen_candidates() == []
    protected = {
        "state": "available",
        "remaining_tokens": 1000,
        "expires_at": "2099-01-01T00:00:00+08:00",
        "free_tier_only": True,
    }
    snapshot = {
        "region": "cn-beijing",
        "models": {
            "qwen4-max": protected,
            "kimi-k3.1-pro": {**protected, "free_tier_only": False},
            "qwen3.8-max-0902": {**protected, "expires_at": "2020-01-01T00:00:00Z"},
            "deepseek-v4.1-flash": {**protected, "remaining_tokens": 0},
            "deepseek-v4.1-flash-1017": {**protected, "expires_at": "2099-01-01"},
            "qwen-plus": protected,
        },
    }
    quota_file.write_text(json.dumps(snapshot), encoding="utf-8")
    assert [row.model_name for row in select_qwen_candidates()] == ["qwen4-max"]
    quota_file.write_text("{", encoding="utf-8")
    assert select_qwen_candidates() == []


@pytest.mark.asyncio
async def test_official_quota_refresh_discovery_ranking_eviction_and_stale_data(monkeypatch):
    settings = SimpleNamespace(
        aliyun_bailian_free_quota_expires_at="",
        qwen_quota_url="https://quota.example.test/text",
        qwen_quota_max_age_seconds=900,
    )
    monkeypatch.setattr(qwen_model_pool, "get_settings", lambda: settings)
    monkeypatch.setattr(bailian_quota, "get_settings", lambda: settings)
    monkeypatch.setattr(qwen_model_pool, "_MODEL_USAGE", {})
    monkeypatch.setattr(bailian_quota, "_snapshot", None)
    now = datetime.now(UTC)
    valid = {
        "state": "available",
        "total_tokens": 1000,
        "remaining_tokens": 100,
        "expires_at": (now + timedelta(days=1)).isoformat(),
        "free_tier_only": True,
    }
    models = {
        "qwen4-max": valid,
        "new-text-model": {**valid, "remaining_tokens": 800},
        "no-protection": {**valid, "remaining_tokens": 1000, "free_tier_only": False},
        "spent": {**valid, "remaining_tokens": 0},
        "expired": {**valid, "expires_at": (now - timedelta(seconds=1)).isoformat()},
    }
    snapshot = {
        "source": "aliyun_bailian", "region": "cn-beijing",
        "observed_at": now.isoformat(), "models": models,
    }
    status = 200

    def send(request):
        assert request.headers["Authorization"] == "Bearer fixture"
        return httpx.Response(status, json={"data": snapshot})

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        await bailian_quota.refresh_bailian_quota(client, settings.qwen_quota_url, "fixture")
        pool = select_qwen_candidates()
        assert [row.model_name for row in pool] == ["new-text-model", "qwen4-max"]
        assert [row.model_name for row in select_qwen_candidates("qwen4-max")] == [
            "qwen4-max", "new-text-model",
        ]
        record_qwen_failure(pool[0], ValueError("AllocationQuota.FreeTierOnly"))
        assert [row.model_name for row in select_qwen_candidates()] == ["qwen4-max"]
        snapshot["observed_at"] = (now + timedelta(seconds=1)).isoformat()
        snapshot["models"] = {"new-text-model": {**valid, "expires_at": (now + timedelta(days=2)).isoformat()}}
        await bailian_quota.refresh_bailian_quota(client, settings.qwen_quota_url, "fixture")
        assert [row.model_name for row in select_qwen_candidates()] == ["new-text-model"]
        status = 503
        with pytest.raises(httpx.HTTPStatusError):
            await bailian_quota.refresh_bailian_quota(client, settings.qwen_quota_url, "fixture")
        assert [row.model_name for row in select_qwen_candidates()] == ["new-text-model"]
        monkeypatch.setattr(bailian_quota, "_snapshot", {**snapshot, "observed_at": (now - timedelta(minutes=16)).isoformat()})
        assert select_qwen_candidates() == []


def test_included_router_starts_and_stops_quota_refresh(monkeypatch):
    settings = SimpleNamespace(
        qwen_quota_url="https://quota.example.test/text",
        qwen_quota_token="fixture-token-at-least-thirty-two-characters",
        qwen_quota_refresh_seconds=300,
    )
    events = []

    async def poll(url, token, interval):
        events.append((url, token, interval))
        try:
            await asyncio.Event().wait()
        finally:
            events.append("stopped")

    monkeypatch.setattr(bailian_quota, "get_settings", lambda: settings)
    monkeypatch.setattr(bailian_quota, "_poll_bailian_quota", poll)
    app = FastAPI()
    app.include_router(router)

    with TestClient(app) as client:
        assert client.get("/fastaction/health").status_code == 200
        assert events == [(settings.qwen_quota_url, settings.qwen_quota_token, 300)]
    assert events[-1] == "stopped"


def test_free_quota_expiry_date_filter():
    expires_at = parse_qwen_free_quota_expires_at("2026-06-04")

    assert expires_at is not None
    assert is_qwen_free_quota_expired(
        now=datetime(2026, 6, 5, 0, 0, 0),  # noqa: DTZ001 - exercise legacy naive timestamps.
        expires_at=expires_at,
    )
    assert not is_qwen_free_quota_expired(
        now=datetime(2026, 6, 4, 12, 0, 0),  # noqa: DTZ001 - exercise legacy naive timestamps.
        expires_at=expires_at,
    )
