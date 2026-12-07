"""Translation service discovery from pdf2zh-next TOML config and environment."""

from __future__ import annotations

import logging
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_PLACEHOLDER_VALUES = {
    "",
    "replace_me",
    "your_api_key",
    "your-api-key",
    "changeme",
    "none",
    "null",
}


@dataclass(frozen=True)
class ServiceSpec:
    """Static metadata for a pdf2zh-next translation engine."""

    name: str
    cli_flag: str
    detail_section: str | None
    keyless: bool = False
    key_fields: tuple[str, ...] = ()
    model_field: str | None = None


# Derived from pdf2zh_next/config/translate_engine_model.py.
# Dangerous local-command translators (ClaudeCode, CLITranslator) are intentionally excluded.
KNOWN_SERVICES: tuple[ServiceSpec, ...] = (
    ServiceSpec("Google", "google", "google_detail", keyless=True),
    ServiceSpec("Bing", "bing", "bing_detail", keyless=True),
    ServiceSpec("SiliconFlowFree", "siliconflowfree", "siliconflowfree_detail", keyless=True),
    ServiceSpec(
        "OpenAI",
        "openai",
        "openai_detail",
        key_fields=("openai_api_key",),
        model_field="openai_model",
    ),
    ServiceSpec(
        "OpenAICompatible",
        "openaicompatible",
        "openaicompatible_detail",
        key_fields=("openai_compatible_api_key",),
        model_field="openai_compatible_model",
    ),
    ServiceSpec(
        "DeepSeek",
        "deepseek",
        "deepseek_detail",
        key_fields=("deepseek_api_key",),
        model_field="deepseek_model",
    ),
    ServiceSpec(
        "AliyunDashScope",
        "aliyundashscope",
        "aliyundashscope_detail",
        key_fields=("aliyun_dashscope_api_key",),
        model_field="aliyun_dashscope_model",
    ),
    ServiceSpec(
        "SiliconFlow",
        "siliconflow",
        "siliconflow_detail",
        key_fields=("siliconflow_api_key",),
        model_field="siliconflow_model",
    ),
    ServiceSpec(
        "Gemini",
        "gemini",
        "gemini_detail",
        key_fields=("gemini_api_key",),
        model_field="gemini_model",
    ),
    ServiceSpec(
        "Zhipu",
        "zhipu",
        "zhipu_detail",
        key_fields=("zhipu_api_key",),
        model_field="zhipu_model",
    ),
    ServiceSpec(
        "DeepL",
        "deepl",
        "deepl_detail",
        key_fields=("deepl_auth_key",),
    ),
    ServiceSpec(
        "QwenMt",
        "qwenmt",
        "qwenmt_detail",
        key_fields=("qwenmt_api_key",),
        model_field="qwenmt_model",
    ),
    ServiceSpec(
        "AzureOpenAI",
        "azureopenai",
        "azureopenai_detail",
        key_fields=("azure_openai_api_key",),
        model_field="azure_openai_model",
    ),
    ServiceSpec(
        "Azure",
        "azure",
        "azure_detail",
        key_fields=("azure_api_key",),
    ),
    ServiceSpec(
        "Grok",
        "grok",
        "grok_detail",
        key_fields=("grok_api_key",),
        model_field="grok_model",
    ),
    ServiceSpec(
        "Groq",
        "groq",
        "groq_detail",
        key_fields=("groq_api_key",),
        model_field="groq_model",
    ),
    ServiceSpec(
        "ModelScope",
        "modelscope",
        "modelscope_detail",
        key_fields=("modelscope_api_key",),
        model_field="modelscope_model",
    ),
    ServiceSpec(
        "Ollama",
        "ollama",
        "ollama_detail",
        key_fields=("ollama_host", "ollama_model"),
        model_field="ollama_model",
    ),
    ServiceSpec(
        "Xinference",
        "xinference",
        "xinference_detail",
        key_fields=("xinference_host", "xinference_model"),
        model_field="xinference_model",
    ),
    ServiceSpec(
        "TencentMechineTranslation",
        "tencentmechinetranslation",
        "tencentmechinetranslation_detail",
        key_fields=("tencent_secret_id", "tencent_secret_key"),
    ),
    ServiceSpec(
        "AnythingLLM",
        "anythingllm",
        "anythingllm_detail",
        key_fields=("anythingllm_apikey", "anythingllm_url"),
    ),
    ServiceSpec(
        "Dify",
        "dify",
        "dify_detail",
        key_fields=("dify_apikey", "dify_url"),
    ),
)

SERVICE_BY_KEY: dict[str, ServiceSpec] = {}
for _spec in KNOWN_SERVICES:
    SERVICE_BY_KEY[_spec.name.lower()] = _spec
    SERVICE_BY_KEY[_spec.cli_flag.lower()] = _spec


@dataclass(frozen=True)
class AvailableService:
    """Safe, non-secret description of an available translation service."""

    name: str
    cli_flag: str
    requires_config: bool
    model: str | None = None
    model_cli_flag: str | None = None
    is_default: bool = False

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "name": self.name,
            "cli_flag": self.cli_flag,
            "requires_config": self.requires_config,
            "supports_model_override": self.model_cli_flag is not None,
            "is_default": self.is_default,
        }
        if self.model:
            data["model"] = self.model
        return data


def _is_non_placeholder(value: Any) -> bool:
    if value is None:
        return False
    text = str(value).strip()
    return text.lower() not in _PLACEHOLDER_VALUES


def _load_toml_safe(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        # Never log raw file contents because they contain API keys.
        logger.warning("Failed to parse TOML config at %s: %s", path, type(exc).__name__)
        return {}


def _merged_config(
    config_file: Path | None,
    default_user_config_file: Path | None,
) -> dict[str, Any]:
    """Merge userconfig and explicit PDF2ZH_CONFIG_FILE (higher priority)."""
    merged: dict[str, Any] = {}
    for candidate in (default_user_config_file, config_file):
        parsed = _load_toml_safe(candidate)
        for key, value in parsed.items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key] = {**merged[key], **value}
            else:
                merged[key] = value
    return merged


def _has_env_key(field_name: str) -> bool:
    env_name = f"PDF2ZH_{field_name.upper()}"
    return _is_non_placeholder(os.environ.get(env_name))


def _section_is_configured(spec: ServiceSpec, section: dict[str, Any] | None) -> bool:
    if spec.keyless:
        return True

    if section is not None and isinstance(section, dict) and section:
        if not spec.key_fields:
            return True
        # Configured if at least one required key/host field has a real value
        for field_name in spec.key_fields:
            if _is_non_placeholder(section.get(field_name)):
                return True

    # Also support keys passed via PDF2ZH_<FIELD> environment variables
    for field_name in spec.key_fields:
        if _has_env_key(field_name):
            return True

    return False


def _detect_default_flag(config: dict[str, Any]) -> str | None:
    """Detect the default translation engine flag from top-level '<flag> = true' in TOML."""
    for spec in KNOWN_SERVICES:
        if config.get(spec.cli_flag) is True:
            return spec.cli_flag
    return None


def discover_available_services(
    config_file: Path | None = None,
    default_user_config_file: Path | None = None,
    allowed_services: tuple[str, ...] | None = None,
) -> list[AvailableService]:
    """Return available translation services sorted with default and configured ones first."""
    config = _merged_config(config_file, default_user_config_file)
    explicit_default_flag = _detect_default_flag(config)

    allowed_keys: set[str] | None = None
    if allowed_services is not None:
        allowed_keys = {item.strip().lower() for item in allowed_services if item.strip()}

    raw_available: list[AvailableService] = []
    for spec in KNOWN_SERVICES:
        if allowed_keys is not None:
            if spec.name.lower() not in allowed_keys and spec.cli_flag.lower() not in allowed_keys:
                continue

        section = config.get(spec.detail_section) if spec.detail_section else None
        if not _section_is_configured(spec, section if isinstance(section, dict) else None):
            continue

        model_name: str | None = None
        if spec.model_field:
            raw_model = None
            if isinstance(section, dict):
                raw_model = section.get(spec.model_field)
            if not _is_non_placeholder(raw_model):
                raw_model = os.environ.get(f"PDF2ZH_{spec.model_field.upper()}")
            if _is_non_placeholder(raw_model):
                model_name = str(raw_model).strip()

        raw_available.append(
            AvailableService(
                name=spec.name,
                cli_flag=spec.cli_flag,
                requires_config=not spec.keyless,
                model=model_name,
                model_cli_flag=(
                    f"--{spec.model_field.replace('_', '-')}"
                    if spec.model_field
                    else None
                ),
                is_default=(spec.cli_flag == explicit_default_flag),
            )
        )

    # If no explicit default matched an available service, prefer first configured service,
    # otherwise fall back to SiliconFlowFree (pdf2zh-next built-in default) or first item.
    if raw_available and not any(s.is_default for s in raw_available):
        fallback_flag: str | None = None
        configured = [s for s in raw_available if s.requires_config]
        if configured:
            fallback_flag = configured[0].cli_flag
        elif any(s.cli_flag == "siliconflowfree" for s in raw_available):
            fallback_flag = "siliconflowfree"
        else:
            fallback_flag = raw_available[0].cli_flag

        raw_available = [
            AvailableService(
                name=s.name,
                cli_flag=s.cli_flag,
                requires_config=s.requires_config,
                model=s.model,
                model_cli_flag=s.model_cli_flag,
                is_default=(s.cli_flag == fallback_flag),
            )
            for s in raw_available
        ]

    # Sort: default first, then configured services, then keyless services
    raw_available.sort(key=lambda s: (not s.is_default, not s.requires_config))
    return raw_available


def resolve_service(
    service_name: str | None,
    available_services: list[AvailableService],
) -> AvailableService:
    """Resolve user-supplied service name (or default if omitted) against available whitelist."""
    if not available_services:
        raise ValueError("No translation services are currently available")

    if service_name is None or not service_name.strip():
        default_svc = next((s for s in available_services if s.is_default), available_services[0])
        return default_svc

    cleaned = service_name.strip().lower()
    for svc in available_services:
        if svc.name.lower() == cleaned or svc.cli_flag.lower() == cleaned:
            return svc

    names = ", ".join(svc.name for svc in available_services)
    raise ValueError(
        f"Service {service_name!r} is not available. Available services: {names or '(none)'}"
    )
