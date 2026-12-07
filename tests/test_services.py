"""Tests for translation service discovery and secret non-leakage."""

from __future__ import annotations

from pathlib import Path

import pytest

from pdf2zh_mcp.services import discover_available_services, resolve_service


def test_keyless_services_available_without_config(tmp_path: Path):
    services = discover_available_services(
        config_file=tmp_path / "missing.toml",
        default_user_config_file=tmp_path / "missing_user.toml",
    )
    names = {s.name for s in services}
    assert {"Google", "Bing", "SiliconFlowFree"}.issubset(names)
    assert "DeepSeek" not in names


def test_configured_services_discovered_and_no_secrets_leaked(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        """
deepseek = true

[deepseek_detail]
deepseek_model = "deepseek-chat"
deepseek_api_key = "sk-real-secret-value"

[openaicompatible_detail]
openai_compatible_model = "gpt-4o-mini"
openai_compatible_base_url = "https://api.example.com/v1"
openai_compatible_api_key = "REPLACE_ME"
""",
        encoding="utf-8",
    )

    services = discover_available_services(
        config_file=cfg,
        default_user_config_file=tmp_path / "nonexistent.toml",
    )
    by_name = {s.name: s for s in services}
    assert "DeepSeek" in by_name
    assert by_name["DeepSeek"].model == "deepseek-chat"
    assert by_name["DeepSeek"].is_default is True
    assert services[0].name == "DeepSeek"
    assert resolve_service(None, services).name == "DeepSeek"
    assert "OpenAICompatible" not in by_name  # REPLACE_ME placeholder ignored

    serialized = str([s.to_dict() for s in services])
    assert "sk-real-secret-value" not in serialized


def test_env_var_service_discovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PDF2ZH_GEMINI_API_KEY", "real-gemini-key")
    services = discover_available_services(
        config_file=tmp_path / "missing.toml",
        default_user_config_file=tmp_path / "missing2.toml",
    )
    names = {s.name for s in services}
    assert "Gemini" in names


def test_allowed_services_filter_and_resolve(tmp_path: Path):
    services = discover_available_services(
        config_file=tmp_path / "missing.toml",
        default_user_config_file=tmp_path / "missing2.toml",
        allowed_services=("Google", "DeepSeek"),
    )
    assert [s.name for s in services] == ["Google"]
    assert resolve_service("google", services).cli_flag == "google"

    with pytest.raises(ValueError):
        resolve_service("DeepSeek", services)
    with pytest.raises(ValueError):
        resolve_service("ClaudeCode", services)
