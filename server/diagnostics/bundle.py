"""Assemble the one file a bug report needs.

A report that is a screenshot costs a round trip to ask for the build label, a
second to ask which backend solved it, and a third for the log -- by which time
the user has usually stopped answering. This module produces all of it at once,
and produces it as an ordinary zip the reporter can open and read before they
send it, because "trust me, it is only logs" is not an argument anybody should
have to accept.

Everything here is synchronous and takes its inputs explicitly. The event loop
calls it through ``asyncio.to_thread``; the suite calls it directly with a
temporary data directory and no application at all.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import platform
import sys
from typing import Any
import zipfile

from server.cadlink.operations import user_hold
from server.jobs.models import JobStatusName
from server.platform.incidents import redact_names, summary as incident_summary, whole_lines
from server.platform.paths import DataPaths
from .scrub import ScrubRules, scrub_text, scrub_value


SCHEMA_VERSION = 1

#: The one job status a failed run has (``server.jobs.models.JobStatusName``).
#: A held request waits for the user and is not a failure.
FAILED_JOB_STATUS: JobStatusName = "error"

#: The whole application log, both generations. ``RotatingFileHandler`` already
#: caps each at 5 MB (``server/platform/logging_setup.py``), so this ceiling is
#: a guard against a hand-placed file rather than a policy.
MAX_APP_LOG_BYTES = 6 * 1024 * 1024

#: Job logs have no rotation and no ceiling -- a long sweep with per-frequency
#: progress writes a lot -- so the bundle keeps the tail, which is where a
#: failure is.
MAX_JOB_LOG_BYTES = 2 * 1024 * 1024

#: What the reporter is told, verbatim, in the zip itself.
SCRUB_STATEMENT = (
    "Home directory and application-data roots are rewritten to ~ or %VAR% in "
    "every file above, so this report does not name the account it came from. "
    "Folder names below those roots are kept, because path shape is itself a "
    "cause of several defects."
)

#: Settings namespaces that describe how WG is configured. Everything outside
#: this list is reported by size only.
#:
#: This is an allowlist and not a blocklist on purpose. ``ui_settings.json``
#: holds the autosaved design draft and the user's whole driver library beside
#: the interface preferences (``frontend/src/stores/durableSettings.ts``), so a
#: rule that shipped everything it did not recognise would put the design in
#: the report the checkbox exists to keep out of it -- and would do so again the
#: next time a namespace is added.
SETTINGS_ALLOWLIST = (
    "preferences",
    "solveOptions",
    "viewer",
    "theme",
    "workspaceMode",
    "dockviewMode",
    "paramHelp",
    "paramSections",
    "crossoverView",
    "crossoverGainUnit",
)

#: Namespaces held back unless the reporter ticks "include my design".
DESIGN_NAMESPACES = ("designDraft",)

_MEMBER_NOTES = {
    "description.txt": "What happened, as entered in the report dialog; home and data paths rewritten.",
    "missing.txt": "What WG could not read for this report.",
    "manifest.json": "This file: what the report contains and what was rewritten.",
    "summary.json": "Build, platform, solver availability, recent runs.",
    "system.json": "Operating system, Python, WG2_* environment variables.",
    "capabilities.json": "Which backends this machine can solve with, and module drift.",
    "settings.json": "Interface configuration; design and driver data withheld.",
    "workspace.json": "Export and CAD folder locations, scrubbed.",
    "frontend-errors.json": "Interface errors this session reported to the server.",
    "incidents.json": "WG's own recent unexpected failures, one line each (details under incidents/).",
    "logs/server.log": "The application log.",
    "logs/server.log.1": "The previous application log, kept across rotation.",
    "logs/update.log": "The updater's log: installs, rollbacks and healthy-start cleanup (its last 64 KB).",
    "logs/update-handoff.log": "What the update helper printed as it started (its last 64 KB).",
    "logs/rollback-handoff.log": "What the rollback helper printed as it started (its last 64 KB).",
}

#: The updater's own logs, in ``<data>/logs``: ``update.log`` from the helper
#: and the healthy-start settlement, and the two handoff logs the launcher
#: writes a helper's output to. "Copy update diagnostics" and the problem
#: report carry the same tails of them (the updater review §3.3).
UPDATE_LOG_NAMES = ("update.log", "update-handoff.log", "rollback-handoff.log")
#: Each is its last 64 KB: the most recent attempts, which are the ones a
#: report about an update is about.
MAX_UPDATE_LOG_BYTES = 64 * 1024


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def flush_log_sinks() -> None:
    """Push buffered records to disk before the log is read.

    The application log is written by a ``RotatingFileHandler`` behind a
    ``QueueListener``, so the most recent lines -- which are the ones about
    whatever just went wrong -- may still be in the handler's buffer when
    somebody asks for a report. Records still queued for the listener are not
    waited for: draining the queue would mean synchronising with a thread that
    is servicing the whole application, to gain the milliseconds between the
    failure and the click.
    """

    try:
        from server.platform.logging_setup import log_sinks

        for handler in log_sinks():
            try:
                handler.flush()
            except (OSError, ValueError):  # a closed or broken sink
                continue
    except Exception:
        # Reporting must not depend on logging being healthy; a report from a
        # process whose logging is broken is a report worth having.
        return


def _read_log_bytes(path: Path, *, limit: int, tail: bool) -> tuple[bytes, int] | None:
    """Read the retained log bytes and close the file before packaging them.

    Read at most the positive byte limit and release the handle before building
    the zip. ``RotatingFileHandler`` rolls over by renaming, and on Windows a
    rename fails outright while any other handle is open on the source -- so a
    lazily-consumed handle would turn "somebody asked for a report" into
    "logging stopped", which is precisely backwards.
    """

    start = 0
    try:
        with path.open("rb") as handle:
            if limit > 0:
                if tail:
                    start = max(0, handle.seek(0, io.SEEK_END) - limit)
                    handle.seek(start)
                raw = handle.read(limit)
            else:
                # Preserve the original slicing semantics for nonpositive
                # limits; diagnostic callers all supply a positive ceiling.
                raw = handle.read()
    except (OSError, ValueError):
        return None
    if len(raw) > limit:
        raw = raw[-limit:] if tail else raw[:limit]
    return raw, start


def read_log_text(path: Path, *, limit: int, tail: bool = False) -> str | None:
    """The retained log window, keeping partial UTF-8 bytes readable."""

    window = _read_log_bytes(path, limit=limit, tail=tail)
    if window is None:
        return None
    raw, _ = window
    # Log files are UTF-8 by handler configuration, but a crashed native
    # solver can leave a partial sequence at the end of one. Losing the report
    # over the last three bytes of it would be an absurd trade.
    return raw.decode("utf-8", errors="replace")


def update_log_tails(logs_dir: Path, rules: ScrubRules) -> dict[str, str | None]:
    """The last ``MAX_UPDATE_LOG_BYTES`` of each updater log, scrubbed; ``None`` when absent.

    A log longer than the limit starts at its first whole line in the tail,
    never part-way through one (``incidents.whole_lines``).
    """

    tails: dict[str, str | None] = {}
    for name in UPDATE_LOG_NAMES:
        # Only the tail is read: update.log is appended to for the life of an
        # installation, and each "Copy update diagnostics" reads it.
        window = _read_log_bytes(
            Path(logs_dir) / name, limit=MAX_UPDATE_LOG_BYTES, tail=True
        )
        if window is None:
            tails[name] = None
            continue
        raw, start = window
        if start > 0:
            raw = whole_lines(raw)
        tails[name] = scrub_text(raw.decode("utf-8", errors="replace"), rules)
    return tails


def collect_system(*, environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Platform facts that cost nothing to gather.

    No memory or GPU probe. WG has no dependency that reports either, the
    solver capability list already discriminates the failures those numbers
    would explain, and a ctypes call written for a bug-report nicety is a
    ctypes call to maintain.
    """

    import os

    env = os.environ if environ is None else environ
    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": sys.version,
        "cpu_count": os.cpu_count(),
        # Only WG's own switches, by name and value. The rest of the
        # environment is the user's business and routinely holds credentials.
        "wg2_environment": {
            name: value for name, value in sorted(env.items()) if name.startswith("WG2_")
        },
    }


def collect_settings(envelope: Mapping[str, Any] | None) -> dict[str, Any]:
    """Split the settings envelope into what is reported and what is counted."""

    namespaces = {}
    if isinstance(envelope, Mapping):
        raw = envelope.get("namespaces")
        if isinstance(raw, Mapping):
            namespaces = raw

    included: dict[str, Any] = {}
    withheld: dict[str, Any] = {}
    for name, value in sorted(namespaces.items()):
        if name in SETTINGS_ALLOWLIST:
            included[name] = _decoded_setting(value)
        else:
            withheld[name] = {"bytes": len(str(value)), "reported": False}
    return {
        "schemaVersion": (envelope or {}).get("schemaVersion"),
        "included": included,
        "withheld": withheld,
        "note": (
            "Namespaces under 'withheld' hold your design, driver library, CAD "
            "project identity or window layout. Only their size is reported."
        ),
    }


def _decoded_setting(value: Any) -> Any:
    """Settings payloads are opaque strings; show them as what they are.

    ``SettingsStore`` stores each namespace exactly as the frontend wrote it,
    which is a JSON string inside JSON. Left alone it reads as one long escaped
    line and nobody diagnoses anything from it.
    """

    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (json.JSONDecodeError, ValueError):
        return value


def build_summary(
    *,
    build: Mapping[str, Any],
    version: str,
    data_dir: Path | str,
    capabilities: Mapping[str, Any] | None,
    jobs: Sequence[Mapping[str, Any]] = (),
    frontend_error_count: int = 0,
    rules: ScrubRules,
    system: Mapping[str, Any] | None = None,
    incidents: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """The short form: what a maintainer reads first, and what pastes anywhere."""

    resolved_system = dict(system) if system is not None else collect_system()
    engines: Any
    dependencies: Any
    storage: Any
    if capabilities is None:
        engines = {"status": "unavailable", "reason": "The solver probe did not complete."}
        dependencies = None
        storage = None
    else:
        engines = [
            {
                "name": engine.get("name"),
                "available": engine.get("available"),
                "reason": engine.get("reason"),
                "version": engine.get("version"),
            }
            for engine in capabilities.get("engines", ())
            if isinstance(engine, Mapping)
        ]
        raw_dependencies = capabilities.get("dependencies") or {}
        dependencies = {
            "drift": list(raw_dependencies.get("drift") or ()),
            "pinned": raw_dependencies.get("pinned") or {},
            "installed": raw_dependencies.get("installed") or {},
        }
        storage = capabilities.get("storage")

    return {
        "schema": SCHEMA_VERSION,
        "createdAt": _now_iso(),
        "version": version,
        "build": dict(build),
        "system": {
            "platform": resolved_system.get("platform"),
            "machine": resolved_system.get("machine"),
            "python": (resolved_system.get("python") or "").split()[0] or None,
            "cpuCount": resolved_system.get("cpu_count"),
        },
        "dataDir": scrub_text(str(data_dir), rules),
        "engines": engines,
        "dependencies": dependencies,
        "storage": storage,
        "recentJobs": [_job_digest(job, rules) for job in jobs],
        "frontendErrors": frontend_error_count,
        "recentIncidents": [scrub_value(dict(incident), rules) for incident in incidents],
    }


def _job_digest(job: Mapping[str, Any], rules: ScrubRules) -> dict[str, Any]:
    """One run, reduced to what identifies a failure without describing a design."""

    summary = job.get("config_summary_json")
    engine = None
    if isinstance(summary, Mapping):
        engine = summary.get("engine") or summary.get("solver")
    metadata = job.get("task_metadata")
    cad = metadata.get("cad") if isinstance(metadata, Mapping) else None
    return {
        "id": job.get("id"),
        "run": job.get("run_number"),
        "status": job.get("status"),
        # A request kept for the user, even one saved as an error before holds
        # had their own status (``operations.user_hold``), is not a failure.
        "held": user_hold(str(job.get("status") or ""), cad) if isinstance(cad, Mapping) else False,
        "engine": engine,
        "stage": job.get("stage"),
        "createdAt": job.get("created_at"),
        # Pasted anywhere: the model's name (its snapshot's) and ids are replaced.
        "error": redact_names(scrub_text(str(job["error_message"]), rules), _job_names(cad))
        if job.get("error_message") else None,
    }


def _job_names(cad: Any) -> list[str]:
    snapshot = cad.get("snapshot") if isinstance(cad, Mapping) else None
    name = snapshot.get("document_name") if isinstance(snapshot, Mapping) else None
    return [str(name)] if name else []


def summary_text(summary: Mapping[str, Any]) -> str:
    """The clipboard form, and the body of a prefilled issue.

    Plain text rather than the JSON above because its destination is a forum
    post or an issue written by somebody who should not have to explain a
    payload they did not choose to paste.
    """

    build = summary.get("build") or {}
    system = summary.get("system") or {}
    lines = [
        f"Waveguide Generator {summary.get('version')} ({build.get('label') or build.get('commit') or 'unknown build'})",
        f"Source: {build.get('source') or 'unknown'}",
        f"Platform: {system.get('platform')} · {system.get('machine')} · Python {system.get('python')}",
    ]

    engines = summary.get("engines")
    if isinstance(engines, Mapping):
        lines.append(f"Solvers: {engines.get('reason') or 'unavailable'}")
    elif engines:
        available = [str(engine.get("name")) for engine in engines if engine.get("available")]
        blocked = [
            f"{engine.get('name')} ({engine.get('reason')})"
            for engine in engines
            if not engine.get("available") and engine.get("reason")
        ]
        lines.append(f"Solvers available: {', '.join(available) or 'none'}")
        if blocked:
            lines.append(f"Solvers unavailable: {'; '.join(blocked)}")

    dependencies = summary.get("dependencies") or {}
    drift = dependencies.get("drift") if isinstance(dependencies, Mapping) else None
    if drift:
        lines.append(f"Module drift: {', '.join(str(item) for item in drift)}")

    jobs = summary.get("recentJobs") or []
    failed = [job for job in jobs if job.get("status") == FAILED_JOB_STATUS and not job.get("held")]
    if failed:
        lines.append("")
        lines.append("Recent failures:")
        for job in failed[:3]:
            lines.append(f"  run {job.get('run')} · {job.get('engine') or 'engine unknown'} · {job.get('error') or 'no message'}")

    incidents = summary.get("recentIncidents") or []
    if incidents:
        lines.append("")
        lines.append("Recent internal problems (developer records):")
        for incident in incidents[:3]:
            lines.append(
                f"  {incident.get('id')} · {incident.get('phase')} · seen {incident.get('count')}× · "
                f"last {incident.get('lastSeen')}"
                + (f" · {incident['message']}" if incident.get("message") else "")
            )

    if summary.get("frontendErrors"):
        lines.append(f"Interface errors this session: {summary['frontendErrors']}")
    return "\n".join(lines)


def build_bundle(
    *,
    paths: DataPaths,
    summary: Mapping[str, Any],
    system: Mapping[str, Any],
    capabilities: Mapping[str, Any] | None,
    settings_envelope: Mapping[str, Any] | None,
    rules: ScrubRules,
    job_id: str | None = None,
    job_log: str | None = None,
    job_request: Any = None,
    design_draft: Any = None,
    include_design: bool = False,
    frontend_errors: Sequence[Mapping[str, Any]] = (),
    incidents: Sequence[Mapping[str, Any]] = (),
    description: str | None = None,
    missing: Sequence[str] = (),
) -> bytes:
    """Zip every available member, and never fail because one was missing.

    A report is produced by somebody whose application is already misbehaving.
    Every member is therefore optional: a machine with no job logs, no settings
    file, a solver probe that timed out and a log that was deleted a moment ago
    still gets a report, and the manifest says which of those happened.
    ``missing`` names what the caller could not read, for the reporter.
    """

    members: dict[str, bytes] = {}
    if missing:
        members["missing.txt"] = (
            "WG could not read these parts, so this report does not have them:\n"
            + "".join(f"- {item}\n" for item in missing)
            + "If WG was only busy, save the report again to include them. Otherwise send it as it is.\n"
        ).encode("utf-8")
    if description is not None:
        members["description.txt"] = scrub_text(description, rules).encode("utf-8")

    def add_json(name: str, value: Any) -> None:
        members[name] = (
            json.dumps(scrub_value(value, rules), indent=2, sort_keys=True, default=str) + "\n"
        ).encode("utf-8")

    add_json("summary.json", summary)
    add_json("system.json", system)
    add_json(
        "capabilities.json",
        capabilities
        if capabilities is not None
        else {"status": "unavailable", "reason": "The solver probe did not complete in time."},
    )
    add_json("settings.json", collect_settings(settings_envelope))
    add_json("workspace.json", _workspace_state(paths))
    add_json("frontend-errors.json", list(frontend_errors))
    # Incident records outlive the runs they name: a run deleted by Clear
    # failed still has its evidence here, with the tail of its log.
    add_json("incidents.json", [incident_summary(record) for record in incidents])
    for record in incidents:
        add_json(f"incidents/{_member_safe(str(record.get('id') or 'incident'))}.json", record)

    flush_log_sinks()
    for name, path, tail in (
        ("logs/server.log", paths.logs / "server.log", False),
        ("logs/server.log.1", paths.logs / "server.log.1", False),
    ):
        text = read_log_text(path, limit=MAX_APP_LOG_BYTES, tail=tail)
        if text is not None:
            members[name] = scrub_text(text, rules).encode("utf-8")
    # The server's log stops where an update's handoff starts; the updater's
    # own logs carry the rest (already scrubbed, and bounded to their tails).
    for name, text in update_log_tails(paths.logs, rules).items():
        if text is not None:
            members[f"logs/{name}"] = text.encode("utf-8")

    if job_id and job_log is not None:
        members[f"logs/job-{_member_safe(job_id)}.log"] = scrub_text(job_log, rules).encode("utf-8")

    if include_design:
        if job_id and job_request is not None:
            add_json(f"design/job-{_member_safe(job_id)}.request.json", job_request)
        if design_draft is not None:
            add_json("design/design-draft.json", _decoded_setting(design_draft))

    members["manifest.json"] = (
        json.dumps(
            {
                "schema": SCHEMA_VERSION,
                "createdAt": _now_iso(),
                "generator": "Waveguide Generator problem report",
                "build": dict(summary.get("build") or {}),
                "includesDesign": any(name.startswith("design/") for name in members),
                "scrubbed": SCRUB_STATEMENT,
                "members": [
                    {
                        "name": name,
                        "bytes": len(payload),
                        "note": _member_note(name),
                    }
                    for name, payload in sorted(members.items())
                ],
            },
            indent=2,
        )
        + "\n"
    ).encode("utf-8")

    buffer = io.BytesIO()
    # Level 6, not 9: logs are the bulk of this and they are text. Measured
    # across the two application logs the last three levels buy under a percent
    # for several times the CPU, and this runs while somebody waits for a
    # download to start.
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for name, payload in sorted(members.items()):
            archive.writestr(name, payload)
    return buffer.getvalue()


def _member_note(name: str) -> str:
    if name in _MEMBER_NOTES:
        return _MEMBER_NOTES[name]
    if name.startswith("incidents/"):
        return ("One incident record: versions, ids, evidence and stack, and the names of the model it is "
                "about (redactionNames, as its evidence may name them); the newest ten and any naming "
                "the selected run also keep the tails of the run logs they name.")
    if name.startswith("logs/job-"):
        return "The log of the run selected in the report dialog."
    if name.startswith("design/"):
        return "Your design, included because the report dialog's design box was ticked."
    return ""


def _member_safe(name: str) -> str:
    return "".join(character if character.isalnum() or character in "-._" else "-" for character in name)[:80]


def _workspace_state(paths: DataPaths) -> dict[str, Any]:
    """The export and CAD folder settings, which are paths and nothing else."""

    state: dict[str, Any] = {}
    for key, name in (("workspace", "workspace_settings.json"), ("cadlink", "cadlink_settings.json")):
        path = paths.root / name
        try:
            state[key] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            state[key] = None
    return state


def bundle_filename(summary: Mapping[str, Any]) -> str:
    """A name that says which build produced it, without a space in it."""

    build = summary.get("build") or {}
    label = str(build.get("commit_short") or build.get("label") or summary.get("version") or "unknown")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    safe = "".join(character if character.isalnum() or character in "-._" else "-" for character in label)
    return f"wg-report-{safe[:32]}-{stamp}.zip"


__all__ = [
    "DESIGN_NAMESPACES",
    "FAILED_JOB_STATUS",
    "MAX_APP_LOG_BYTES",
    "MAX_UPDATE_LOG_BYTES",
    "UPDATE_LOG_NAMES",
    "update_log_tails",
    "MAX_JOB_LOG_BYTES",
    "SCHEMA_VERSION",
    "SCRUB_STATEMENT",
    "SETTINGS_ALLOWLIST",
    "build_bundle",
    "build_summary",
    "bundle_filename",
    "collect_settings",
    "collect_system",
    "flush_log_sinks",
    "read_log_text",
    "summary_text",
]
