"""File and connectivity operations shared by both settings editors."""
from __future__ import annotations

import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import httpx
import yaml


def read_settings(path: str, *, allow_missing: bool = False) -> dict[str, Any]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        if allow_missing:
            return {}
        raise
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError("无法解析 YAML，请先修复配置文件") from exc
    if data is None and not text.strip():
        return {}
    if not isinstance(data, dict):
        raise ValueError("配置文件顶层应为映射")
    for name in ("llm", "vlm", "adaptive", "embedding", "preference_memory"):
        if name in data and not isinstance(data[name], dict):
            raise ValueError(f"{name} 应为映射")
    return data


def render_settings(data: dict[str, Any]) -> str:
    content: str = yaml.safe_dump(data, default_flow_style=False, allow_unicode=True, sort_keys=False)
    return content


def write_settings(path: str, data: dict[str, Any], original: str) -> tuple[str, str]:
    """Never truncate a live configuration while serializing or writing it."""
    content = render_settings(data)
    target = Path(path).resolve()
    staging: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            "w", encoding="utf-8", dir=target.parent, prefix=".models-", delete=False,
        ) as stream:
            staging = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staging, target)
    except OSError as exc:
        if staging is not None:
            staging.unlink(missing_ok=True)
        return f"配置错误：{exc}", original
    return "Saved to " + path, content


def check_saved_llm(api_base: str, path: str) -> str:
    """Check the API first, then ping exactly the saved model without a global reload."""
    from app.services.llm_client import generate_llm_text, get_llm_settings

    try:
        response = httpx.get(f"{api_base}/api/status", timeout=5)
        if response.status_code != 200:
            return f"API check failed (HTTP {response.status_code})"
        status = response.json()
        if not isinstance(status, dict) or "media_count" not in status:
            return "API check failed (unexpected status response)"
    except (httpx.RequestError, ValueError) as exc:
        return f"API check failed ({type(exc).__name__})"

    try:
        saved = get_llm_settings(read_settings(path).get("llm", {}))
        result = generate_llm_text("Reply OK", settings=saved, max_tokens=16, timeout=30)
    except httpx.HTTPStatusError as exc:
        return f"FAIL - LLM HTTP {exc.response.status_code}"
    except (ValueError, TypeError, OSError, RuntimeError, httpx.RequestError) as exc:
        return f"FAIL - LLM {type(exc).__name__}: check saved settings and credentials"
    if not result.strip():
        return "FAIL - LLM returned an empty response"
    return f"OK - provider={saved.provider}, model={saved.model}, response={result[:50]!r}"
