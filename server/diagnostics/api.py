"""REST surface for problem reports."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Mapping
import logging
from pathlib import Path
import subprocess
import time
from typing import Any

from fastapi import APIRouter, Body, FastAPI, HTTPException, Query
from fastapi.responses import Response

from server.platform.incidents import (
    INTERFACE_ERROR_KIND,
    bounded,
    configure_incidents,
    record_incident,
    summary as incident_summary,
    whole_lines,
)
from server.platform.paths import app_root, data_paths
from server.platform.process import background_process_kwargs
from server.workspace.api import open_folder_command
from .bundle import (
    MAX_JOB_LOG_BYTES,
    build_bundle,
    build_summary,
    bundle_filename,
    collect_system,
    summary_text,
)
from .capabilities import PROBE_TIMEOUT_SECONDS, capabilities_or_none
from .incidents import (
    SUMMARY_INCIDENTS,
    IncidentNames,
    bundle_incidents,
    incident_versions,
    recent_incidents,
)
from .scrub import scrub_rules, scrub_text, scrub_value


log = logging.getLogger("wg.diagnostics")
client_log = logging.getLogger("wg.frontend")

#: How many recent runs the summary describes. Enough to show the failure and
#: the successes around it; not so many that the clipboard form stops being
#: something a person will paste.
RECENT_JOB_COUNT = 10

#: One interface error is a fact; a render loop is a denial of service against
#: the 5 MB log the report exists to carry. The buffer forgets, and the rate
#: limit stops the log itself from filling.
MAX_CLIENT_ERRORS = 50
MAX_CLIENT_ERROR_BYTES = 8 * 1024
MAX_REPORT_DESCRIPTION_CHARS = 64_000
#: What a report holds in place of a log that no whole line of fits its limit.
LOG_LINE_TOO_LONG = "The last line of this log is longer than this report can hold, so it was left out.\n"
BUNDLE_PATH = "/api/diagnostics/bundle"
# Enough for 64,000 characters even when JSON uses escaped surrogate pairs.
MAX_REPORT_BODY_BYTES = 1024 * 1024

#: The client-log path and its own body ceiling.
#:
#: The endpoint truncates what it stores, but truncation happens after the body
#: has been read and parsed. The global limit is 64 MB, which is right for a
#: mesh upload and absurd for an error message, so this one is enforced by the
#: body-limit middleware before any of it is buffered.
CLIENT_LOG_PATH = "/api/diagnostics/client-log"
MAX_CLIENT_LOG_BODY_BYTES = 64 * 1024
CLIENT_ERROR_RATE = 30
CLIENT_ERROR_WINDOW_SECONDS = 60.0


class ClientErrorLog:
    """The interface's own errors, kept where a report can reach them.

    The frontend's error boundary and its window handlers report here. Records
    go to the application log, which is what a maintainer greps, *and* to a
    bounded buffer, which is what survives the log rotating between the crash
    and the report.
    """

    def __init__(self, *, capacity: int = MAX_CLIENT_ERRORS) -> None:
        self._entries: deque[dict[str, Any]] = deque(maxlen=capacity)
        self._window_started = 0.0
        self._window_count = 0

    def record(self, entry: Mapping[str, Any], *, now: float | None = None) -> bool:
        """Keep one report, or refuse it because too many just arrived."""

        current = time.monotonic() if now is None else now
        if current - self._window_started >= CLIENT_ERROR_WINDOW_SECONDS:
            self._window_started = current
            self._window_count = 0
        self._window_count += 1
        if self._window_count > CLIENT_ERROR_RATE:
            return False
        self._entries.append(dict(entry))
        return True

    def snapshot(self) -> list[dict[str, Any]]:
        return list(self._entries)

    def __len__(self) -> int:
        return len(self._entries)


def create_diagnostics_router(
    *,
    data_dir: Path,
    version: str,
    build: Mapping[str, Any],
    engine_registry: Any,
    settings: Any = None,
    jobs: Any = None,
    client_errors: ClientErrorLog | None = None,
    probe_timeout: float = PROBE_TIMEOUT_SECONDS,
) -> APIRouter:
    router = APIRouter(prefix="/api/diagnostics", tags=["diagnostics"])
    paths = data_paths(data_dir)
    errors = client_errors if client_errors is not None else ClientErrorLog()
    router.client_errors = errors  # type: ignore[attr-defined]

    def _store() -> Any:
        return getattr(jobs, "store", None)

    def _recent_jobs() -> list[dict[str, Any]] | None:
        """The newest runs, or ``None`` when the job database cannot list them."""

        store = _store()
        if store is None:
            return []
        try:
            rows, _total = store.list_jobs(limit=RECENT_JOB_COUNT)
        except Exception:
            # A database too damaged to list is itself worth reporting, and it
            # is exactly the state somebody would be reporting from.
            log.warning("Recent jobs could not be listed for a problem report", exc_info=True)
            return None
        return rows

    def _settings_envelope() -> dict[str, Any] | None:
        if settings is None:
            return None
        try:
            return settings.envelope()
        except Exception:
            log.warning("Settings could not be read for a problem report", exc_info=True)
            return None

    async def _summary() -> dict[str, Any]:
        capabilities = await capabilities_or_none(engine_registry, timeout=probe_timeout)
        rules = scrub_rules()
        jobs_rows = await asyncio.to_thread(_recent_jobs) or []
        incidents = await asyncio.to_thread(recent_incidents, paths.root)
        return build_summary(
            build=build,
            version=version,
            data_dir=paths.root,
            capabilities=capabilities,
            jobs=jobs_rows,
            frontend_error_count=len(errors),
            rules=rules,
            incidents=incidents,
        )

    @router.get("/summary")
    async def read_summary() -> dict[str, Any]:
        summary = await _summary()
        return {"summary": summary, "text": summary_text(summary)}

    @router.get("/bundle")
    async def download_bundle(
        job: str | None = Query(default=None),
        design: bool = Query(default=False),
    ) -> Response:
        # Crash reporting still needs a description-free ordinary GET.
        return await _bundle(job=job, design=design)

    @router.post("/bundle")
    async def download_described_bundle(
        entry: Any = Body(...),
        job: str | None = Query(default=None),
        design: bool = Query(default=False),
    ) -> Response:
        description = entry.get("description", "") if isinstance(entry, Mapping) else None
        if not isinstance(description, str):
            raise HTTPException(
                status_code=400,
                detail="WG could not read the report description. Enter text in What happened, then save again.",
            )
        if len(description) > MAX_REPORT_DESCRIPTION_CHARS:
            raise HTTPException(
                status_code=413,
                detail=f"The report description is too long. Keep What happened to at most {MAX_REPORT_DESCRIPTION_CHARS:,} characters, then save again.",
            )
        return await _bundle(job=job, design=design, description=description)

    async def _bundle(*, job: str | None, design: bool, description: str | None = None) -> Response:
        capabilities = await capabilities_or_none(engine_registry, timeout=probe_timeout)
        rules = scrub_rules()
        system = collect_system()
        jobs_rows = await asyncio.to_thread(_recent_jobs)
        missing = ["The list of recent runs"] if jobs_rows is None else []
        incidents = await asyncio.to_thread(bundle_incidents, paths.root, job_id=job)
        summary = build_summary(
            build=build,
            version=version,
            data_dir=paths.root,
            capabilities=capabilities,
            jobs=jobs_rows or [],
            frontend_error_count=len(errors),
            rules=rules,
            system=system,
            incidents=[incident_summary(record, public=True) for record in incidents[:SUMMARY_INCIDENTS]],
        )

        job_log: str | None = None
        job_request: Any = None
        if job:
            store = _store()
            if store is None:
                raise HTTPException(status_code=404, detail="This copy of WG cannot include runs in a report.")
            selected = await asyncio.to_thread(_read_job, store, job)
            if selected is None:
                raise HTTPException(status_code=404, detail="This run no longer exists. Choose another run for the report.")
            job_log, job_request, row_read = selected
            if design and not row_read:
                missing.append("The design of the selected run")
            if job_log is None:
                missing.append("The log of the selected run")

        envelope = await asyncio.to_thread(_settings_envelope)
        draft = None
        if design and isinstance(envelope, Mapping):
            namespaces = envelope.get("namespaces")
            if isinstance(namespaces, Mapping):
                draft = namespaces.get("designDraft")

        payload = await asyncio.to_thread(
            build_bundle,
            paths=paths,
            summary=summary,
            system=system,
            capabilities=capabilities,
            settings_envelope=envelope,
            rules=rules,
            job_id=job,
            job_log=job_log,
            job_request=job_request,
            design_draft=draft,
            include_design=design,
            frontend_errors=errors.snapshot(),
            incidents=incidents,
            description=description,
            missing=missing,
        )
        log.info(
            "Problem report built: %d bytes, job=%s, design=%s", len(payload), job or "-", design
        )
        return Response(
            content=payload,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{bundle_filename(summary)}"',
                # The payload is already deflated. Declaring the encoding is
                # what makes ``GZipMiddleware`` pass it through instead of
                # spending event-loop CPU re-compressing it for no bytes.
                "Content-Encoding": "identity",
                "Cache-Control": "no-store",
            },
        )

    @router.post("/open-logs")
    async def open_logs() -> dict[str, str]:
        try:
            paths.logs.mkdir(parents=True, exist_ok=True)
            subprocess.Popen(open_folder_command(paths.logs), **background_process_kwargs())
        except Exception as exc:
            log.warning("Could not open the logs folder: %s", exc)
            raise HTTPException(
                status_code=500, detail="WG could not open the logs folder. Download a problem report instead."
            ) from exc
        return {"status": "opened"}

    @router.post("/client-log")
    async def record_client_error(entry: Any = Body(...)) -> dict[str, Any]:
        if not isinstance(entry, Mapping):
            raise HTTPException(status_code=400, detail="Expected an object.")
        message = str(entry.get("message") or "").strip()
        if not message:
            raise HTTPException(status_code=400, detail="Describe the problem, then send the report.")
        # Scrubbed before any cut: no rule recognises a home path cut short.
        rules = scrub_rules()
        record = {
            "message": scrub_text(message, rules)[:MAX_CLIENT_ERROR_BYTES],
            "stack": scrub_text(str(entry.get("stack") or ""), rules)[:MAX_CLIENT_ERROR_BYTES] or None,
            "source": str(entry.get("source") or "unknown")[:64],
            "at": str(entry.get("at") or "")[:64] or None,
        }
        # A caught failure of a named operation (an export, an archive, a CAD
        # automation step) also says which, and with what.
        operation = str(entry.get("operation") or "")[:64] or None
        context = entry.get("context") if isinstance(entry.get("context"), Mapping) else None
        if operation:
            record["operation"] = operation
        if context:
            try:
                record["context"] = bounded(scrub_value(context, rules), limit=512)
            except RecursionError:
                record["context"] = "[nested too deeply to keep]"
        if not errors.record(record):
            # 202, not 429: the interface is already failing, and a rejected
            # error report is not a second failure it should try to handle.
            return {"recorded": False, "reason": "rate limited"}
        client_log.warning(
            "Interface error (%s): %s", record["source"], record["message"].splitlines()[0][:400]
        )
        if operation:
            # Kept beyond this session, like the server's own incidents.
            await asyncio.to_thread(
                record_incident, INTERFACE_ERROR_KIND, operation,
                ids={key: (context or {}).get(key) for key in ("job_id", "operation_id", "ingest_id")},
                evidence=record, signature={"operation": operation, "message": record["message"]},
                # Its context never names a design (``ClientErrorReport``);
                # the runs and ingests its ids name add theirs.
                redaction_names=(),
            )
        return {"recorded": True}

    return router


def _read_job(store: Any, job_id: str) -> tuple[str | None, Any, bool] | None:
    """One run's log, its stored request and whether its row could be read; ``None`` if unknown.

    A run that cannot be read is not unknown: a locked job database is often
    what is being reported. Its log is a file of its own and is still kept; the
    log is ``None`` when that cannot be read either.
    """

    request = None
    row_read = False
    try:
        row = store.get_job_row(job_id)
        if row is None:
            return None
        request, row_read = row.get("config_json"), True
    except Exception:
        log.warning("Run %s could not be read for a problem report", job_id, exc_info=True)
    try:
        text = store.get_job_log(job_id)
        # The ceiling counts bytes, and one character can be four of them.
        raw = text.encode("utf-8", errors="replace")
    except Exception:
        log.warning("The log of run %s could not be read for a problem report", job_id, exc_info=True)
        return None, request, row_read
    if len(raw) > MAX_JOB_LOG_BYTES:
        text = whole_lines(raw[-MAX_JOB_LOG_BYTES:]).decode("utf-8") or LOG_LINE_TOO_LONG
    return text, request, row_read


def mount_diagnostics(
    application: FastAPI,
    *,
    version: str,
    build: Mapping[str, Any],
    data_dir: str | Path,
) -> APIRouter:
    """Attach the report surface to an assembled application.

    Mounted last, after the stores it reads: the settings store, the job
    runtime and the engine registry all live on ``application.state`` by the
    time ``create_app`` reaches this, and reading them through the state means
    the report describes the application that is actually running rather than
    a second copy of it.
    """

    # From here on, WG's own unexpected failures are kept as incident records
    # in this data directory, beside the report that carries them.
    configure_incidents(
        Path(data_dir), app_root=app_root(), versions=incident_versions(version=version, build=build),
        names=IncidentNames(Path(data_dir)),
    )
    router = create_diagnostics_router(
        data_dir=Path(data_dir),
        version=version,
        build=build,
        engine_registry=application.state.engine_registry,
        settings=getattr(application.state, "settings", None),
        jobs=getattr(application.state, "jobs_runtime", None),
    )
    application.state.client_errors = router.client_errors  # type: ignore[attr-defined]
    application.include_router(router)
    return router


__all__ = [
    "BUNDLE_PATH",
    "CLIENT_ERROR_RATE",
    "CLIENT_LOG_PATH",
    "MAX_CLIENT_LOG_BODY_BYTES",
    "MAX_CLIENT_ERRORS",
    "MAX_CLIENT_ERROR_BYTES",
    "MAX_REPORT_BODY_BYTES",
    "MAX_REPORT_DESCRIPTION_CHARS",
    "ClientErrorLog",
    "create_diagnostics_router",
    "mount_diagnostics",
]
