"""Tests for input validation, SSRF protection, and Bearer auth."""

from __future__ import annotations

import pytest

from pdf2zh_mcp.security import (
    SecurityError,
    validate_id,
    validate_language_code,
    validate_model_name,
    validate_pages,
    validate_safe_filename,
    validate_url_ssrf,
    verify_bearer_token,
)


def test_validate_language_code():
    assert validate_language_code("en") == "en"
    assert validate_language_code("zh-CN") == "zh-CN"
    assert validate_language_code("auto") == "auto"
    for bad in ("", "a", "en; rm -rf /", "zh CN", "../etc"):
        with pytest.raises(ValueError):
            validate_language_code(bad)


def test_validate_pages():
    assert validate_pages(None) is None
    assert validate_pages("   ") is None
    assert validate_pages("1") == "1"
    assert validate_pages("1-5") == "1-5"
    assert validate_pages("1, 3-5, 10-") == "1,3-5,10-"
    assert validate_pages("-3") == "-3"

    for bad in ("1;echo", "abc", "1--3", ",1", "1,", "1-2-3"):
        with pytest.raises(ValueError):
            validate_pages(bad)


def test_validate_model_name():
    assert validate_model_name(None) is None
    assert validate_model_name("  ") is None
    assert validate_model_name("deepseek-v4.1-flash") == "deepseek-v4.1-flash"
    assert validate_model_name("Qwen/Qwen2.5-7B-Instruct") == "Qwen/Qwen2.5-7B-Instruct"
    assert validate_model_name("llama3:8b") == "llama3:8b"

    for bad in ("--evil-flag", "model; rm -rf /", "has space", "$(whoami)"):
        with pytest.raises(ValueError):
            validate_model_name(bad)


def test_validate_id_and_filename():
    assert validate_id("abcdef1234567890") == "abcdef1234567890"
    with pytest.raises(ValueError):
        validate_id("../secret")

    assert validate_safe_filename("input-mono.pdf") == "input-mono.pdf"
    for bad in ("../a.pdf", "a/b.pdf", "a.txt", "task.json"):
        with pytest.raises(SecurityError):
            validate_safe_filename(bad)


def test_verify_bearer_token():
    assert verify_bearer_token("Bearer secret-token", "secret-token") is True
    assert verify_bearer_token("bearer secret-token", "secret-token") is True
    assert verify_bearer_token(None, "secret-token") is False
    assert verify_bearer_token("Basic secret-token", "secret-token") is False
    assert verify_bearer_token("Bearer wrong-token", "secret-token") is False


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://example.com/a.pdf",
        "http://user:pass@93.184.216.34/a.pdf",
    ],
)
async def test_url_blocks_invalid_scheme_or_credentials(bad_url: str):
    with pytest.raises(SecurityError):
        await validate_url_ssrf(bad_url, allow_private_ips=True)


@pytest.mark.parametrize(
    "private_url",
    [
        "http://127.0.0.1/a.pdf",
        "http://10.0.0.1/a.pdf",
        "http://172.16.0.1/a.pdf",
        "http://192.168.1.10/a.pdf",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/a.pdf",
        "http://[::ffff:127.0.0.1]/a.pdf",
    ],
)
async def test_private_ips_allowed_by_default_and_blocked_when_strict(private_url: str):
    assert await validate_url_ssrf(private_url, allow_private_ips=True) == private_url
    with pytest.raises(SecurityError):
        await validate_url_ssrf(private_url, allow_private_ips=False)


async def test_ssrf_allows_public_ip():
    url = "https://93.184.216.34/sample.pdf"
    assert await validate_url_ssrf(url, allow_private_ips=False) == url
