"""FastAPI routes for revision-bound geometry file exports."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from server.cadlink.limits import MAX_STEP_INPUT_BYTES
from server.cadlink.store import CadLinkStore
from server.workspace.api import WorkspaceState
from server.jobs.operation_progress import request_operation
from server.jobs.request_cancellation import ClientDisconnected

from server.platform.cad_launch import focus_cad
from server.cadlink.fusion.fusion_status import ADDIN_OUTDATED_MESSAGE, read_fusion_status

from .cad_handoff import UPDATE_TARGET_REQUIRED
from .core import build_profiles, build_step, build_step_solid, build_stl
from .returned_step import ReturnedStepUnavailable, read_returned_step
from .wglink_publication import recover_publications
from .wglink_service import (
    ExportRequest as ExportRequest,
    WgLinkExportRequest as WgLinkExportRequest,
    export_error as _export_error,
    export_wglink_sync,
    normalize_base_name,
)


logger = logging.getLogger(__name__)


router = APIRouter(prefix="/api/export", tags=["exports"])
#: The size at which a geometry export says how big it is.
#:
#: Not a limit and not a gate. A STEP file is about 97% ``CARTESIAN_POINT``
#: records, so its size is the grid the fidelity search chose and nothing else;
#: a design that needs a fine grid gets a big file and gets it in full. What the
#: note buys is that a 30 MB download stops being a surprise, and that a user
#: whose next step is to send the same geometry back through the CAD link knows
#: it is heading toward ``MAX_STEP_INPUT_BYTES`` -- the 64 MiB refusal budget on
#: CAD *input*, which is a real gate and stays exactly where it is.
EXPORT_SIZE_NOTE_BYTES = 16 * 1024 * 1024


def _mib(size_bytes: int) -> str:
    return f"{size_bytes / (1024 * 1024):.1f} MiB"


def _size_note(payload: bytes | None) -> str | None:
    """Say how large a served export is, once it is worth remarking on.

    Returns ``None`` for everything at or below the threshold: the warning
    header means a compromise was made, so a note that fired on ordinary
    exports would train the reader to ignore it.
    """

    if payload is None or len(payload) <= EXPORT_SIZE_NOTE_BYTES:
        return None
    return (
        f"This export is {_mib(len(payload))}, above the "
        f"{_mib(EXPORT_SIZE_NOTE_BYTES)} an export of this kind is normally "
        "expected to reach. It was written in full and nothing was coarsened "
        "or refused for its size; expect a slow open in CAD, and note that "
        f"reading a file this large back in approaches the "
        f"{_mib(MAX_STEP_INPUT_BYTES)} ceiling on CAD input."
    )


def _headers(
    request: ExportRequest,
    filename: str,
    warning: str | None = None,
    payload: bytes | None = None,
) -> dict[str, str]:
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "X-Design-Revision": str(request.design_revision),
    }
    note = _size_note(payload)
    if note:
        # Joined with a space, the way the sizing planners already stack their
        # own notes: a compromised grid and a large file are two facts about
        # the same export and the user should get both.
        warning = f"{warning} {note}" if warning else note
    if warning:
        # A sizing backstop reports itself rather than refusing the export, so
        # the file is always served and the note rides with it. Header values
        # are latin-1 on the wire; the messages are ASCII, but encode
        # defensively rather than 500 on a stray character.
        headers["X-Export-Warning"] = warning.encode("ascii", "replace").decode()
    return headers


class ReturnedStepAvailability(BaseModel):
    available: bool
    reason: str | None = None


def _run_step(request: Request, job_id: str, operation: Any, *, check_only: bool) -> bytes:
    row = request.app.state.jobs_runtime.store.get_job_row(job_id)
    if row is None:
        raise HTTPException(404, "This run no longer exists. Select another run.")
    try:
        return read_returned_step(
            row, request.app.state.cadlink_store, Path(request.app.state.data_dir),
            request.app.state.workspace.path,
            check_only=check_only, cancel_cb=operation.check, progress_cb=operation.progress,
        )
    except OSError as exc:
        logger.warning("Could not read returned STEP for run %s", job_id, exc_info=True)
        raise ReturnedStepUnavailable(
            "WG could not read this run's saved STEP. Reconnect its Runs folder and try again, "
            "or send the model again from Fusion and solve it."
        ) from exc


@router.post("/runs/{job_id}/step/availability", response_model=ReturnedStepAvailability)
async def returned_step_availability(job_id: str, request: Request, response: Response) -> ReturnedStepAvailability:
    """Check the same identity and checksum as the eventual returned-STEP export."""

    with request_operation(request, ("locate", "verify")) as operation:
        try:
            await asyncio.to_thread(_run_step, request, job_id, operation, check_only=True)
        except ReturnedStepUnavailable as exc:
            return ReturnedStepAvailability(available=False, reason=_export_error(exc).detail)
        except (ClientDisconnected, HTTPException):
            raise
        except Exception as exc:
            raise _export_error(exc) from exc
        operation.attach(response)
        return ReturnedStepAvailability(available=True)


@router.post("/runs/{job_id}/step", response_class=Response,
             responses={200: {"content": {"model/step": {"schema": {"type": "string", "format": "binary"}}}}})
async def export_returned_step(job_id: str, request: Request) -> Response:
    """Read exact returned bytes; the existing run bundle owns publication."""

    with request_operation(request, ("locate", "verify", "write")) as operation:
        try:
            payload = await asyncio.to_thread(_run_step, request, job_id, operation, check_only=False)
        except (ClientDisconnected, HTTPException):
            raise
        except Exception as exc:
            raise _export_error(exc) from exc
        operation.check()
        response = Response(content=payload, media_type="model/step", headers={"Cache-Control": "no-store"})
        operation.progress("write")
        operation.attach(response)
        return response


@router.post("/step")
async def export_step(
    request: ExportRequest,
    http_request: Request = None,
    body: Literal["solid", "surface"] = Query(default="solid"),
) -> Response:
    """Export STEP. ``solid`` is the manufacturable part; ``surface`` the bore."""

    with request_operation(http_request, ("resolve", "mesh", "check", "write")) as operation:
        callbacks = {"cancel_cb": operation.check, "progress_cb": operation.progress} if http_request else {}
        try:
            if body == "solid":
                solid = await build_step_solid(request.design, **callbacks)
                content, warning = solid.step_text, solid.warning
            else:
                surface = await build_step(request.design, **callbacks)
                content, warning = surface.step_text, surface.warning
        except ClientDisconnected:
            raise
        except Exception as exc:
            raise _export_error(exc, request.design) from exc
        # Both bodies size themselves and both can end up on a grid that missed the
        # target or was never measured against it. The file is still served -- an
        # export is never refused for this -- and the note rides with it, exactly as
        # the STL's sizing backstop already did.
        if warning:
            logger.warning("STEP %s export sizing: %s", body, warning)
        # Encoded once, here, so the size the note quotes is the size of the bytes
        # that go out rather than a second measurement of the same text.
        payload = content.encode("utf-8")
        operation.check()
        operation.progress("check")
        response = Response(
            content=payload,
            media_type="model/step",
            headers=_headers(
                request, f"{normalize_base_name(request.base_name)}.step", warning, payload
            ),
        )
        operation.progress("write")
        operation.attach(response)
        return response


@router.post("/stl")
async def export_stl(request: ExportRequest, http_request: Request = None) -> Response:
    with request_operation(http_request, ("resolve", "mesh", "check", "write")) as operation:
        callbacks = {"cancel_cb": operation.check, "progress_cb": operation.progress} if http_request else {}
        try:
            result = await build_stl(request.design, request.model_name, **callbacks)
        except ClientDisconnected:
            raise
        except Exception as exc:
            raise _export_error(exc, request.design) from exc
        if result.warning:
            logger.warning("STL export sizing: %s", result.warning)
        operation.check()
        operation.progress("check")
        response = Response(
            content=result.data,
            media_type="application/sla",
            headers=_headers(
                request, f"{normalize_base_name(request.base_name)}.stl", result.warning, result.data
            ),
        )
        operation.progress("write")
        operation.attach(response)
        return response


@router.post("/profiles")
async def export_profiles(
    request: ExportRequest,
    kind: Literal["profiles", "slices", "pair"] = Query(default="profiles"),
    http_request: Request = None,
) -> Response:
    with request_operation(http_request, ("resolve", "mesh", "check", "write")) as operation:
        callbacks = {"cancel_cb": operation.check, "progress_cb": operation.progress} if http_request else {}
        try:
            content = await asyncio.to_thread(build_profiles, request.design, kind, **callbacks)
        except ClientDisconnected:
            raise
        except Exception as exc:
            raise _export_error(exc, request.design) from exc
        operation.check()
        base_name = normalize_base_name(request.base_name)
        if kind == "pair":
            files = []
            for suffix, text in content.items():
                filename = f"{base_name}_{suffix}.csv"
                warning = _headers(request, filename, None, text.encode("utf-8")).get("X-Export-Warning")
                files.append({"filename": filename, "text": text, **({"warning": warning} if warning else {})})
            response = JSONResponse({"files": files}, headers={"X-Design-Revision": str(request.design_revision)})
        else:
            payload = content.encode("utf-8")
            response = Response(content=payload, media_type="text/csv", headers=_headers(
                request, f"{base_name}_{kind}.csv", None, payload,
            ))
        operation.progress("write")
        operation.attach(response)
        return response


@router.post("/wglink")
async def export_wglink(
    payload: WgLinkExportRequest,
    request: Request,
    idempotency_key: str = Header(min_length=1, max_length=240, alias="Idempotency-Key"),
    response: Response = None,
) -> dict[str, Any]:
    """Write an identity-bearing CAD-link bundle into the selected workspace."""

    if payload.expected_fusion_instance_id and not (
        payload.expected_fusion_document_id and payload.expected_fusion_return_state_hash
    ):
        # An update names its exact link and the model state WG measured, so the
        # add-in can refuse a model that moved. Refused before anything is built.
        raise HTTPException(status_code=422, detail=UPDATE_TARGET_REQUIRED)
    workspace: WorkspaceState = request.app.state.cad_workspace
    selected = workspace.selected_path()
    if selected is None:
        raise HTTPException(
            status_code=409,
            detail="No WGLink folder has been selected. Choose one in Settings → CAD Link first.",
        )
    store: CadLinkStore = request.app.state.cadlink_store
    with request_operation(request, ("resolve", "mesh", "check", "publish")) as operation:
        result = await asyncio.to_thread(
            export_wglink_sync,
            payload,
            store,
            selected.resolve(),
            idempotency_key,
            handoff={"dataDir": str(request.app.state.data_dir),
                     "documentId": payload.expected_fusion_document_id,
                     "instanceId": payload.expected_fusion_instance_id,
                     "returnStateHash": payload.expected_fusion_return_state_hash},
            cancel_cb=operation.check, progress_cb=operation.progress, commit_cb=operation.begin_commit,
        )
        if response is not None:
            operation.attach(response)
    # Startup repairs artifacts only. A live request earns the delivery outcome
    # above before this courtesy focus operation.
    data_dir = Path(request.app.state.data_dir)
    # Before Fusion is raised or started: a WGLink too old to take the request
    # is brought to the shipped one while Fusion is still closed, so the start
    # below loads an add-in that can pick it up.
    await asyncio.to_thread(_activate_wglink_for_send, data_dir)
    waiting = await asyncio.to_thread(_handoff_waiting_notice, data_dir)
    if waiting is not None:
        result["cadHandoffWaiting"] = waiting
    # The bundle is already on disk and the response is already earned, so
    # raising Fusion is strictly a courtesy. It runs off the event loop and
    # returns at once: macOS `open` hands off to Launch Services, and Windows
    # starts Fusion detached without waiting for it.
    result["cadLaunch"] = await asyncio.to_thread(focus_cad)
    return result


def _activate_wglink_for_send(data_dir: Path) -> tuple[str, str] | None:
    """Count this Send as CAD Link use and run one WGLink activation pass.

    Automatic activation waits for durable CAD Link use, and a Send used to
    record none. An add-in WG did not install -- copied in by hand, or left by
    an older WG whose shipped add-in cannot pick up a Send -- therefore stayed
    in Fusion for good, and every Send ended in "restart Fusion", which could
    not help. The pass is the one the CAD Link panel's install action runs; it
    changes nothing while Fusion is open, only records the work as pending.
    """

    from server.cadlink.fusion.addin_update import refresh_and_log
    from server.cadlink.usage import read_usage, record_usage

    try:
        if read_usage(data_dir) is None:
            record_usage(data_dir, "send-to-cad")
        return refresh_and_log(data_dir)
    except Exception:  # noqa: BLE001 - the bundle is published; this is a repair
        logger.warning("WGLink activation before Send to CAD failed", exc_info=True)
        return None


#: The remedy for each activation verdict, when the add-in that last reported
#: cannot pick up a Send. ``None``: Fusion is closed and its next start loads an
#: add-in that can, so there is nothing to tell.
PICKUP_PENDING_MESSAGE = (
    "WGLink in Fusion is too old to take this model. Close Fusion so WG can update "
    "WGLink, then open Fusion and send the model again."
)
PICKUP_RESTART_MESSAGE = (
    "WG has updated WGLink, but Fusion is still running the old one. Restart Fusion, "
    "then send the model again."
)


def _pickup_remedy(activation: tuple[str, str], fusion_open: bool) -> str | None:
    from server.cadlink.fusion.addin_update import ACTIVATED_VERDICTS

    verdict, detail = activation
    if verdict in ACTIVATED_VERDICTS or verdict == "current":
        return PICKUP_RESTART_MESSAGE if fusion_open else None
    if verdict == "pending":
        return PICKUP_PENDING_MESSAGE
    reason = f" ({detail})" if detail else ""
    return (
        f"WGLink in Fusion is too old to take this model, and WG could not update it{reason}. "
        "Install the add-in from the CAD Link panel, restart Fusion, then send the model again."
    )


def _handoff_waiting_notice(data_dir: Path) -> str | None:
    """The remedy when the add-in Fusion runs is too old to take the handoff.

    The handoff is published anyway: an add-in that can take it does so once
    Fusion loads it. Until then nothing happens in Fusion, so the user is told
    why rather than left waiting.

    Two kinds of add-in cannot take it: one older than the delivery version,
    and one with automatic coordination off (the default) from before
    explicit Send pickup (``wgRequestPickup``), such as the add-ins WG 0.3.5
    and 0.3.6 shipped. The second reports a current delivery version, so the
    remedy follows what the latest activation pass (``last_refresh``, the
    one this Send just ran) did about it.
    """

    from server.cadlink.fusion.addin_update import last_refresh

    from server.cadlink.fusion.fusion_status import (
        FUSION_CLOSED, OBSERVATION_POLICY_COMMAND, fusion_process_state, last_fusion_heartbeat,
        observation_policy, wg_request_pickup,
    )

    status = read_fusion_status(
        data_dir, current_design_hash="", current_formula="", design_id=None
    )
    if status.get("state") == "addin_outdated":
        return ADDIN_OUTDATED_MESSAGE
    report = last_fusion_heartbeat(data_dir)
    if (
        report is None
        or wg_request_pickup(report) is not None
        or observation_policy(report) != OBSERVATION_POLICY_COMMAND
    ):
        return None
    refresh = last_refresh() or {}
    activation = (str(refresh.get("verdict") or ""), str(refresh.get("detail") or ""))
    return _pickup_remedy(activation, fusion_process_state() != FUSION_CLOSED)


def mount_exports(application: FastAPI) -> None:
    application.include_router(router)

    async def recover_on_startup() -> None:
        await asyncio.to_thread(recover_publications, application.state.cadlink_store)

    application.router.add_event_handler("startup", recover_on_startup)


__all__ = ["ExportRequest", "WgLinkExportRequest", "mount_exports", "router"]
