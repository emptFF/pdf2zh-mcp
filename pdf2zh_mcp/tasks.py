"""Asynchronous translation task management with JSON persistence and concurrency limits."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pdf2zh_mcp.security import (
    SecurityError,
    download_pdf_from_url,
    validate_id,
    validate_language_code,
    validate_model_name,
    validate_pages,
    validate_safe_filename,
)
from pdf2zh_mcp.services import AvailableService
from pdf2zh_mcp.settings import ServerSettings

logger = logging.getLogger(__name__)

_PERCENT_RE = re.compile(r"(?<!\d)(\d{1,3})\s*%")
_SECRET_REDACT_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{8,}|Bearer\s+[A-Za-z0-9._~+/=-]{8,}|api[_-]?key\s*[:=]\s*\S+)",
    re.IGNORECASE,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_line(line: str) -> str:
    cleaned = line.strip()
    if len(cleaned) > 300:
        cleaned = cleaned[:300] + "..."
    return _SECRET_REDACT_RE.sub("[REDACTED]", cleaned)


@dataclass
class OutputFile:
    filename: str
    kind: str  # "mono" | "dual" | "other"
    size_bytes: int

    def to_public_dict(self, base_url: str, download_token: str) -> dict[str, Any]:
        rel = f"/downloads/{download_token}/{self.filename}"
        url = f"{base_url}{rel}" if base_url else rel
        return {
            "filename": self.filename,
            "kind": self.kind,
            "size_bytes": self.size_bytes,
            "download_url": url,
        }


@dataclass
class TaskRecord:
    task_id: str
    download_token: str
    status: str  # "queued" | "downloading" | "running" | "completed" | "failed"
    service: str
    service_flag: str
    lang_in: str
    lang_out: str
    model: str | None = None
    model_cli_flag: str | None = None
    pages: str | None = None
    source_type: str = "url"  # "url" | "upload"
    progress: int = 0
    progress_message: str = "Queued"
    created_at: str = field(default_factory=_utc_now_iso)
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    output_files: list[OutputFile] = field(default_factory=list)

    def to_storage_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["output_files"] = [asdict(f) for f in self.output_files]
        return data

    @classmethod
    def from_storage_dict(cls, data: dict[str, Any]) -> TaskRecord:
        raw_files = data.get("output_files") or []
        files = [
            OutputFile(
                filename=str(item["filename"]),
                kind=str(item.get("kind", "other")),
                size_bytes=int(item.get("size_bytes", 0)),
            )
            for item in raw_files
            if isinstance(item, dict) and "filename" in item
        ]
        return cls(
            task_id=str(data["task_id"]),
            download_token=str(data["download_token"]),
            status=str(data["status"]),
            service=str(data["service"]),
            service_flag=str(data.get("service_flag", str(data["service"]).lower())),
            lang_in=str(data.get("lang_in", "auto")),
            lang_out=str(data.get("lang_out", "zh-CN")),
            model=data.get("model"),
            model_cli_flag=data.get("model_cli_flag"),
            pages=data.get("pages"),
            source_type=str(data.get("source_type", "url")),
            progress=int(data.get("progress", 0)),
            progress_message=str(data.get("progress_message", "")),
            created_at=str(data.get("created_at", "")),
            started_at=data.get("started_at"),
            finished_at=data.get("finished_at"),
            error=data.get("error"),
            output_files=files,
        )

    def to_public_dict(self, base_url: str) -> dict[str, Any]:
        files_public = [
            f.to_public_dict(base_url, self.download_token) for f in self.output_files
        ]
        mono = next((f for f in files_public if f["kind"] == "mono"), None)
        dual = next((f for f in files_public if f["kind"] == "dual"), None)

        result: dict[str, Any] = {
            "task_id": self.task_id,
            "status": self.status,
            "progress": self.progress,
            "progress_message": self.progress_message,
            "service": self.service,
            "model": self.model,
            "lang_in": self.lang_in,
            "lang_out": self.lang_out,
            "pages": self.pages,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
        }
        if self.status == "completed":
            result["files"] = {
                "mono": mono,
                "dual": dual,
                "all": files_public,
            }
        return result


class TaskManager:
    """Manages queued/running/completed translation tasks with disk persistence."""

    def __init__(self, settings: ServerSettings) -> None:
        self.settings = settings
        self.output_dir = settings.output_dir
        self.uploads_dir = self.output_dir / "_uploads"
        self._semaphore = asyncio.Semaphore(settings.max_concurrent)
        self._tasks: dict[str, TaskRecord] = {}
        self._token_index: dict[str, str] = {}
        self._pending_uploads: dict[str, tuple[str, float]] = {}
        self._task_jobs: dict[str, asyncio.Task[Any]] = {}
        self._task_procs: dict[str, asyncio.subprocess.Process] = {}
        self._cancelled_tasks: set[str] = set()
        self._background_jobs: set[asyncio.Task[Any]] = set()

        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.load_existing_tasks()

    def _task_dir(self, task_id: str) -> Path:
        return self.output_dir / task_id

    def _task_json_path(self, task_id: str) -> Path:
        return self._task_dir(task_id) / "task.json"

    def _persist(self, task: TaskRecord) -> None:
        task_dir = self._task_dir(task.task_id)
        task_dir.mkdir(parents=True, exist_ok=True)
        target = self._task_json_path(task.task_id)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(task.to_storage_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, target)

    def load_existing_tasks(self) -> None:
        """Load persisted tasks from output_dir so restarts preserve history & downloads."""
        if not self.output_dir.is_dir():
            return

        loaded = 0
        for child in self.output_dir.iterdir():
            if not child.is_dir() or child.name.startswith("_"):
                continue
            meta_file = child / "task.json"
            if not meta_file.is_file():
                continue
            try:
                raw = json.loads(meta_file.read_text(encoding="utf-8"))
                record = TaskRecord.from_storage_dict(raw)
            except Exception as exc:
                logger.warning("Skipping unreadable task metadata %s: %s", meta_file, exc)
                continue

            if record.status in ("queued", "downloading", "running"):
                record.status = "failed"
                record.error = "Server restarted while task was in progress"
                record.progress_message = "Interrupted by server restart"
                record.finished_at = _utc_now_iso()
                self._persist(record)

            self._tasks[record.task_id] = record
            self._token_index[record.download_token] = record.task_id
            loaded += 1

        logger.info("Loaded %d persisted task(s) from %s", loaded, self.output_dir)

    def get_task(self, task_id: str) -> TaskRecord | None:
        cleaned = validate_id(task_id, "task_id")
        if cleaned in self._tasks:
            return self._tasks[cleaned]

        meta_file = self._task_json_path(cleaned)
        if meta_file.is_file():
            try:
                record = TaskRecord.from_storage_dict(
                    json.loads(meta_file.read_text(encoding="utf-8"))
                )
                self._tasks[record.task_id] = record
                self._token_index[record.download_token] = record.task_id
                return record
            except Exception as exc:
                logger.warning("Failed to read task %s from disk: %s", cleaned, exc)
        return None

    def resolve_download(self, download_token: str, filename: str) -> Path | None:
        """Resolve a download token + filename to a verified output PDF path."""
        try:
            safe_name = validate_safe_filename(filename)
        except SecurityError:
            return None

        task_id = self._token_index.get(download_token)
        if task_id is None:
            # Refresh from disk in case another instance wrote a task
            self.load_existing_tasks()
            task_id = self._token_index.get(download_token)
        if task_id is None:
            return None

        task = self._tasks.get(task_id)
        if task is None or task.status != "completed":
            return None

        allowed_names = {f.filename for f in task.output_files}
        if safe_name not in allowed_names:
            return None

        file_path = (self._task_dir(task_id) / safe_name).resolve()
        expected_dir = self._task_dir(task_id).resolve()
        if file_path.parent != expected_dir or not file_path.is_file():
            return None

        return file_path

    def save_uploaded_pdf(
        self, data: bytes, upload_id: str | None = None
    ) -> tuple[str, int]:
        """Validate and persist an uploaded PDF, returning (upload_id, size_bytes)."""
        if not data:
            raise ValueError("Uploaded file is empty")
        if len(data) > self.settings.max_file_size_bytes:
            max_mb = self.settings.max_file_size_bytes // (1024 * 1024)
            raise ValueError(f"Uploaded file exceeds maximum allowed size of {max_mb} MB")
        if not data.startswith(b"%PDF-"):
            raise ValueError("Uploaded file is not a valid PDF (missing %PDF- header)")

        effective_id = upload_id or uuid.uuid4().hex
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        dest = self.uploads_dir / f"{effective_id}.pdf"
        tmp = dest.with_suffix(".pdf.part")
        tmp.write_bytes(data)
        os.replace(tmp, dest)
        logger.info("Saved uploaded PDF upload_id=%s (%d bytes)", effective_id, len(data))
        return effective_id, len(data)

    def create_presigned_upload(self, ttl_seconds: int = 900) -> tuple[str, str, int]:
        """Create a single-use, short-lived upload token for gateway-friendly uploads."""
        now = time.monotonic()
        expired = [k for k, (_, exp) in self._pending_uploads.items() if exp <= now]
        for key in expired:
            self._pending_uploads.pop(key, None)

        upload_id = uuid.uuid4().hex
        upload_token = secrets.token_urlsafe(32)
        self._pending_uploads[upload_token] = (upload_id, now + ttl_seconds)
        logger.info(
            "Issued presigned upload token for upload_id=%s (ttl=%ds)",
            upload_id,
            ttl_seconds,
        )
        return upload_id, upload_token, ttl_seconds

    def consume_presigned_upload(self, upload_token: str, data: bytes) -> tuple[str, int]:
        """Validate a single-use upload token and persist the uploaded PDF."""
        entry = self._pending_uploads.get(upload_token)
        if entry is None:
            raise PermissionError("Invalid or already used upload token")

        upload_id, expires_at = entry
        if time.monotonic() > expires_at:
            self._pending_uploads.pop(upload_token, None)
            raise PermissionError("Upload token has expired")

        saved_id, size_bytes = self.save_uploaded_pdf(data, upload_id=upload_id)
        self._pending_uploads.pop(upload_token, None)
        return saved_id, size_bytes

    def submit_task(
        self,
        *,
        service: AvailableService,
        lang_in: str,
        lang_out: str,
        pages: str | None,
        model: str | None = None,
        file_url: str | None = None,
        upload_id: str | None = None,
    ) -> TaskRecord:
        """Validate parameters, create and persist a queued task, and schedule execution."""
        clean_lang_in = validate_language_code(lang_in, "lang_in")
        clean_lang_out = validate_language_code(lang_out, "lang_out")
        clean_pages = validate_pages(pages)
        clean_model = validate_model_name(model)

        model_cli_flag: str | None = None
        effective_model: str | None = service.model
        if clean_model is not None:
            if not service.model_cli_flag:
                raise ValueError(
                    f"Service {service.name!r} does not support overriding 'model'"
                )
            model_cli_flag = service.model_cli_flag
            effective_model = clean_model

        if bool(file_url) == bool(upload_id):
            raise ValueError("Provide exactly one of 'file_url' or 'upload_id'")

        clean_upload_id: str | None = None
        if upload_id is not None:
            clean_upload_id = validate_id(upload_id, "upload_id")
            upload_path = self.uploads_dir / f"{clean_upload_id}.pdf"
            if not upload_path.is_file():
                raise ValueError(f"Uploaded file not found for upload_id={clean_upload_id!r}")

        task_id = uuid.uuid4().hex
        download_token = secrets.token_urlsafe(32)
        record = TaskRecord(
            task_id=task_id,
            download_token=download_token,
            status="queued",
            service=service.name,
            service_flag=service.cli_flag,
            lang_in=clean_lang_in,
            lang_out=clean_lang_out,
            model=effective_model,
            model_cli_flag=model_cli_flag,
            pages=clean_pages,
            source_type="upload" if clean_upload_id else "url",
            progress=0,
            progress_message="Queued for translation",
        )
        self._tasks[task_id] = record
        self._token_index[download_token] = task_id
        self._persist(record)

        job = asyncio.create_task(
            self._run_task(record, file_url=file_url, upload_id=clean_upload_id),
            name=f"pdf2zh-task-{task_id}",
        )
        self._task_jobs[task_id] = job
        self._background_jobs.add(job)

        def _cleanup_job(done_task: asyncio.Task[Any]) -> None:
            self._background_jobs.discard(done_task)
            self._task_jobs.pop(task_id, None)

        job.add_done_callback(_cleanup_job)
        logger.info(
            "Submitted task_id=%s service=%s model=%s lang_in=%s lang_out=%s pages=%s",
            task_id,
            service.name,
            effective_model,
            clean_lang_in,
            clean_lang_out,
            clean_pages,
        )
        return record

    async def cancel_task(self, task_id: str) -> TaskRecord:
        """Cancel a queued, downloading, or running task and release its worker slot."""
        record = self.get_task(task_id)
        if record is None:
            raise ValueError(f"Task not found: {task_id}")
        if record.status in ("completed", "failed", "cancelled"):
            return record

        self._cancelled_tasks.add(record.task_id)
        proc = self._task_procs.get(record.task_id)
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass

        job = self._task_jobs.get(record.task_id)
        if job is not None and not job.done():
            job.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(job), timeout=5.0)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                if proc is not None and proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass

        record.status = "cancelled"
        record.error = "Cancelled by user"
        record.progress_message = "Cancelled"
        if record.finished_at is None:
            record.finished_at = _utc_now_iso()
        self._persist(record)
        logger.info("Cancelled task_id=%s", record.task_id)
        return record

    def _build_cli_command(self, task: TaskRecord, input_pdf: Path, task_dir: Path) -> list[str]:
        """Build subprocess argument list (never a shell string)."""
        cmd: list[str] = [
            self.settings.pdf2zh_bin,
            f"--{task.service_flag}",
            "--lang-out",
            task.lang_out,
            "--output",
            str(task_dir),
        ]
        if task.model_cli_flag and task.model:
            cmd.extend([task.model_cli_flag, task.model])
        if task.lang_in and task.lang_in.lower() != "auto":
            cmd.extend(["--lang-in", task.lang_in])
        if task.pages:
            cmd.extend(["--pages", task.pages])
        if self.settings.config_file is not None:
            cmd.extend(["--config-file", str(self.settings.config_file)])
        cmd.append(str(input_pdf))
        return cmd

    def _subprocess_env(self) -> dict[str, str]:
        env = dict(os.environ)
        # Ensure subprocess runs in unbuffered CLI mode and does not inherit MCP server secrets
        env["PYTHONUNBUFFERED"] = "1"
        env.pop("PDF2ZH_GUI", None)
        env.pop("GRADIO_MCP_SERVER", None)
        env.pop("MCP_BEARER_TOKEN", None)
        return env

    def _collect_output_pdfs(self, task_dir: Path, input_pdf: Path) -> list[OutputFile]:
        outputs: list[OutputFile] = []
        for entry in sorted(task_dir.iterdir()):
            if not entry.is_file():
                continue
            if entry.resolve() == input_pdf.resolve():
                continue
            if entry.suffix.lower() != ".pdf":
                continue

            lower_name = entry.name.lower()
            if "mono" in lower_name:
                kind = "mono"
            elif "dual" in lower_name:
                kind = "dual"
            else:
                kind = "other"

            outputs.append(
                OutputFile(
                    filename=entry.name,
                    kind=kind,
                    size_bytes=entry.stat().st_size,
                )
            )
        return outputs

    async def _run_task(
        self,
        task: TaskRecord,
        *,
        file_url: str | None,
        upload_id: str | None,
    ) -> None:
        task_dir = self._task_dir(task.task_id)
        input_pdf = task_dir / "input.pdf"

        async with self._semaphore:
            task.started_at = _utc_now_iso()
            try:
                task_dir.mkdir(parents=True, exist_ok=True)
                if file_url is not None:
                    task.status = "downloading"
                    task.progress = 5
                    task.progress_message = "Downloading source PDF"
                    self._persist(task)
                    size = await download_pdf_from_url(
                        file_url,
                        input_pdf,
                        max_bytes=self.settings.max_file_size_bytes,
                        timeout_seconds=self.settings.download_timeout_seconds,
                        allow_private_ips=self.settings.allow_private_ips,
                    )
                    logger.info("Task %s downloaded input PDF (%d bytes)", task.task_id, size)
                elif upload_id is not None:
                    upload_path = self.uploads_dir / f"{upload_id}.pdf"
                    if not upload_path.is_file():
                        raise ValueError("Uploaded PDF is no longer available")
                    shutil.move(str(upload_path), str(input_pdf))

                task.status = "running"
                task.progress = 10
                task.progress_message = f"Running translation with {task.service}"
                self._persist(task)

                cmd = self._build_cli_command(task, input_pdf, task_dir)
                logger.info("Task %s executing CLI: %s", task.task_id, cmd[0])

                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    env=self._subprocess_env(),
                )
                self._task_procs[task.task_id] = proc

                tail_lines: list[str] = []
                last_persist_at = time.monotonic()

                async def _consume_output() -> None:
                    nonlocal last_persist_at
                    assert proc.stdout is not None
                    buffer = ""
                    while True:
                        chunk = await proc.stdout.read(4096)
                        if not chunk:
                            break
                        buffer += chunk.decode("utf-8", errors="replace")
                        parts = re.split(r"[\r\n]+", buffer)
                        buffer = parts.pop()
                        for raw_line in parts:
                            clean_line = _sanitize_line(raw_line)
                            if not clean_line:
                                continue
                            tail_lines.append(clean_line)
                            if len(tail_lines) > 20:
                                tail_lines.pop(0)
                            logger.info("Task %s output: %s", task.task_id, clean_line)
                            match = _PERCENT_RE.search(clean_line)
                            now = time.monotonic()
                            if match:
                                pct = min(99, max(10, int(match.group(1))))
                                if pct != task.progress or clean_line != task.progress_message:
                                    task.progress = pct
                                    task.progress_message = clean_line
                                    self._persist(task)
                                    last_persist_at = now
                            elif clean_line != task.progress_message and (now - last_persist_at) >= 2.0:
                                task.progress_message = clean_line
                                self._persist(task)
                                last_persist_at = now
                    if buffer.strip():
                        clean_tail = _sanitize_line(buffer)
                        tail_lines.append(clean_tail)
                        logger.info("Task %s output: %s", task.task_id, clean_tail)

                try:
                    await asyncio.wait_for(
                        asyncio.gather(_consume_output(), proc.wait()),
                        timeout=self.settings.task_timeout_seconds,
                    )
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                    raise TimeoutError(
                        f"Translation timed out after {self.settings.task_timeout_seconds} seconds"
                    )
                finally:
                    self._task_procs.pop(task.task_id, None)

                if proc.returncode != 0:
                    detail = tail_lines[-1] if tail_lines else f"exit code {proc.returncode}"
                    raise RuntimeError(
                        f"pdf2zh exited with code {proc.returncode}: {detail}"
                    )

                outputs = self._collect_output_pdfs(task_dir, input_pdf)
                if not outputs:
                    raise RuntimeError("pdf2zh completed without producing any output PDF files")

                task.output_files = outputs
                task.status = "completed"
                task.progress = 100
                task.progress_message = "Translation completed"
                task.finished_at = _utc_now_iso()
                self._persist(task)
                logger.info(
                    "Task %s completed with %d output file(s)",
                    task.task_id,
                    len(outputs),
                )

            except asyncio.CancelledError:
                proc = self._task_procs.pop(task.task_id, None)
                if proc is not None and proc.returncode is None:
                    try:
                        proc.kill()
                        await proc.wait()
                    except ProcessLookupError:
                        pass
                if task.task_id in self._cancelled_tasks:
                    task.status = "cancelled"
                    task.error = "Cancelled by user"
                else:
                    task.status = "failed"
                    task.error = "Task cancelled during server shutdown"
                task.progress_message = "Cancelled"
                task.finished_at = _utc_now_iso()
                self._persist(task)
                raise
            except Exception as exc:
                safe_error = _sanitize_line(str(exc))
                task.status = "failed"
                task.error = safe_error
                task.progress_message = "Translation failed"
                task.finished_at = _utc_now_iso()
                self._persist(task)
                logger.error("Task %s failed: %s", task.task_id, safe_error)

    async def shutdown(self) -> None:
        jobs = list(self._background_jobs)
        for job in jobs:
            job.cancel()
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
