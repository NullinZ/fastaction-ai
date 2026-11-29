import json
from datetime import datetime
from types import SimpleNamespace

from fastaction.providers import qwen_model_pool
from fastaction.providers.qwen_model_pool import (
    QWEN_FREE_QUOTA_MODEL_NAMES,
    is_qwen_free_quota_expired,
    parse_qwen_free_quota_expires_at,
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
