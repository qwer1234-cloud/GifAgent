"""Legacy batch status and process inspection shared by the control and review layouts."""

from __future__ import annotations

from subprocess import CompletedProcess
from types import ModuleType
from typing import Any


def is_batch_command_line(command_line: str | None) -> bool:
    if not command_line:
        return False
    normalized = command_line.replace("\\", "/").lower()
    return "test_video_batch.py" in normalized


def read_process_command_line(pid: int, *, platform: str, process: ModuleType) -> str | None:
    """Use the calling layout's process module so either can substitute it locally."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None

    result: CompletedProcess[str]
    try:
        if platform == "nt":
            flags = getattr(process, "CREATE_NO_WINDOW", 0)
            result = process.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    f"(Get-CimInstance Win32_Process -Filter 'ProcessId = {pid}').CommandLine",
                ],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=flags,
            )
        else:
            result = process.run(
                ["ps", "-p", str(pid), "-o", "args="],
                capture_output=True,
                text=True,
                timeout=3,
            )
    except Exception:
        return None

    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def summarize_checkpoint_status(cp: dict[str, Any]) -> dict[str, Any]:
    """Summarize checkpoint data into a flat status dict."""
    run = cp.get("last_run")
    if isinstance(run, dict):
        completed = sum(
            int(run.get(field) or 0)
            for field in (
                "succeeded",
                "dedup_skipped",
                "skipped_reusable",
                "skipped_limit",
            )
        )
        failed = int(run.get("failed") or 0)
        processed = int(run.get("processed") or 0)
        planned = int(run.get("planned") or 0)
        return {
            "completed": completed,
            "failed": failed,
            "total": max(planned, processed, completed + failed),
            "current_video": run.get("current_video") or "",
        }

    completed = 0
    for info in cp.get("completed", {}).values():
        item_status = info.get("status") if isinstance(info, dict) else None
        if item_status in {"ok", "dedup_skipped"}:
            completed += 1
    return {
        "completed": completed,
        "failed": 0,
        "total": completed,
        "current_video": "",
    }
