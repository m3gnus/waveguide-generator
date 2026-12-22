"""WG's half of Fusion delivery, version 3.

WG publishes each return request and handoff as one file with ``schemaVersion``
3 -- no single-slot marker and no twin -- and advertises version 3 in its
capability file. It refuses an add-in whose heartbeat reports less, and at
every start it removes what an older WG left for its add-in
(docs/architecture/CAD-OPERATIONS.md, "Delivery version" and "WG-produced
Fusion requests").

The add-in is played by ``Addin``, which takes files the way that contract
tells a version-3 add-in to. The contract strings are spelled out here rather
than imported, so a rename on WG's side shows up as a failure.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable

import pytest

from server.cadlink.fusion.fusion_delivery import capabilities
from server.cadlink.intake.solve_command import collect_solve_deliveries
from server.cadlink.store import CadLinkStore
from server.exports.cad_handoff import publish_fusion_handoff
from server.tests._symlinks import requires_symlinks


CAPABILITIES = "wg-capabilities.json"
SEQUENCE = "deliverySequence"
# Pull from WG (retired): only an earlier WG wrote return requests.
RETURNS = "return"
HANDOFFS = "handoff"
# kind -> (per-request folder, the single slot a WG before version 3 wrote)
KINDS = {
    RETURNS: (".fusion-return-requests", ".fusion-return-request.json"),
    HANDOFFS: (".fusion-handoffs", ".fusion-handoff.json"),
}
SESSION = "session-a"


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _requests(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted(
        path for path in folder.iterdir()
        if path.is_file() and path.suffix == ".json" and not path.name.startswith(".")
    )


def _sequence_of(payload: Any) -> int | None:
    value = payload.get(SEQUENCE) if isinstance(payload, dict) else None
    valid = isinstance(value, int) and not isinstance(value, bool) and value >= 1
    return value if valid else None


class Addin:
    """An add-in that follows delivery version 3.

    One pass takes the request files in sequence order: claim by renaming to a
    hidden name, run, delete the claim. Files of another schema, or without a
    sequence, are left alone. ``after_claim`` runs after each claim, before the
    request runs.
    """

    def __init__(self, ipc: Path, session_id: str = SESSION) -> None:
        self.ipc = ipc
        self.session_id = session_id
        self.ran: list[str] = []

    def take(self, kind: str, after_claim: Callable[[str], object] | None = None) -> list[str]:
        folder = self.ipc / KINDS[kind][0]
        ran: list[str] = []

        def order(path: Path) -> tuple[int, str]:
            return (_sequence_of(_read(path)) or 0, path.name)

        def pending() -> list[Path]:
            # Listed afresh after every request, as the real add-in's next tick
            # does: a request published while one ran is taken in this pass.
            return [
                path for path in sorted(_requests(folder), key=order)
                if path.stem not in self.ran
            ]

        while candidates := pending():
            path = candidates[0]
            payload = _read(path)
            if (
                not isinstance(payload, dict)
                or payload.get("schemaVersion") != 3
                or payload.get("target") != "fusion360"
                or not payload.get("requestId")
                or payload.get("operationId") != payload.get("requestId")
                or _sequence_of(payload) is None
            ):
                self.ran.append(path.stem)  # left alone, and not looked at again
                continue
            request_id = str(payload["requestId"])
            claim = path.with_name(f".wglink-claim-{request_id}.json")
            os.rename(path, claim)
            if after_claim is not None:
                after_claim(request_id)
            self.ran.append(request_id)
            ran.append(request_id)
            claim.unlink()
        return ran


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "data"


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    return tmp_path / "workspace"


def _ipc(data_dir: Path) -> Path:
    return data_dir / "ipc" / "wglink"


def _folder(kind: str, data_dir: Path) -> Path:
    return _ipc(data_dir) / KINDS[kind][0]


def _publish(
    kind: str,
    data_dir: Path,
    workspace: Path,
    n: int,
    *,
    instance: str | None = "instance-a",
    document: str = "fusion:doc-a",
):
    """Publish handoff number ``n``; return its ``PublishedRequest``."""

    assert kind == HANDOFFS, "WG publishes only handoffs; Pull from WG is retired"
    bundle = workspace / "wglink" / f"horn-{n}.wglink"
    bundle.mkdir(parents=True, exist_ok=True)
    return publish_fusion_handoff(
        data_dir,
        workspace,
        CadLinkStore.for_data_dir(data_dir),
        {
            "bundlePath": str(bundle),
            "bundleId": f"wgb_{n}",
            "exportId": f"wge_{n}",
            "sequence": n,
            "identity": {"designId": "wgd_a"},
        },
        expected_document_id=document if instance else None,
        expected_instance_id=instance,
        expected_return_state_hash=f"sha256:state-{n}" if instance else None,
    )


def _files(kind: str, data_dir: Path) -> list[str]:
    return [path.stem for path in _requests(_folder(kind, data_dir))]


def _run_cadlink_startup(data_dir: Path, workspace: Path) -> None:
    """Run the startup work the CAD Link routes register, and nothing else.

    The whole startup also refreshes the Fusion add-in and warms native
    workers, which a unit test must not do.
    """

    from server.app import create_app

    application = create_app(data_dir=data_dir, workspace_dir=workspace / "runs")
    handlers = [
        handler for handler in application.router.on_startup
        if getattr(handler, "__name__", "") == "advertise_fusion_delivery_on_startup"
    ]
    assert len(handlers) == 1, "CAD Link registers one startup step for Fusion delivery"
    for handler in handlers:
        result = handler()
        if asyncio.iscoroutine(result):
            asyncio.run(result)


# -- the capability file --------------------------------------------------------


def test_wg_advertises_its_delivery_versions_at_startup(
    data_dir: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The suite turns the request consumer off; a WG that runs it advertises it.
    monkeypatch.delenv("WG2_CAD_DELIVERY", raising=False)
    _run_cadlink_startup(data_dir, workspace)

    # The values themselves are spelled out in test_cad_fusion_operations.py.
    advertised = _read(_ipc(data_dir) / CAPABILITIES)
    assert advertised == capabilities(solve_delivery=True)
    assert advertised["solveCommandDelivery"] == 4


def test_wg_whose_consumer_is_off_does_not_advertise_solve_delivery(
    data_dir: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WG2_CAD_DELIVERY", "0")
    _run_cadlink_startup(data_dir, workspace)

    advertised = _read(_ipc(data_dir) / CAPABILITIES)
    assert "solveCommandDelivery" not in advertised
    assert "solveAcknowledgement" not in advertised
    assert "requestStatus" not in advertised
    assert "showRequest" not in advertised
    assert "solveSettings" not in advertised
    assert advertised["fusionRequestDelivery"] == 3
    assert [path.name for path in _ipc(data_dir).iterdir() if path.name.endswith(".tmp")] == []


def test_a_solve_command_the_addin_writes_after_startup_is_one_operation(
    data_dir: Path, workspace: Path
) -> None:
    _run_cadlink_startup(data_dir, workspace)
    body = b'{"document": {}}'
    bundle = workspace / "wgreturn" / "speaker.wgreturn"
    bundle.mkdir(parents=True)
    (bundle / "wgreturn.json").write_bytes(body)
    folder = _ipc(data_dir) / ".wg-solve-requests"
    folder.mkdir(parents=True)
    written = folder / "cmd-1.json"
    written.write_text(json.dumps({
        "schemaVersion": 3,
        "target": "waveguide-generator",
        "commandId": "cmd-1",
        "operationId": "cmd-1",
        "returnId": "wgr_1",
        "bundlePath": "wgreturn/speaker.wgreturn",
        "manifestSha256": f"sha256:{hashlib.sha256(body).hexdigest()}",
        "requestedAt": "2026-09-13T01:00:00Z",
    }), encoding="utf-8")

    store = CadLinkStore.for_data_dir(data_dir)
    try:
        assert collect_solve_deliveries(data_dir, store) is None
        waiting = store.list_operations(states={"received"}, oldest_first=True)
        assert [row["operation_id"] for row in waiting] == ["cmd-1"]
        assert not written.exists()
        assert len(store.list_operations()) == 1
    finally:
        store.close()


# -- WG-produced requests: one file each ------------------------------------------


def test_the_sequence_keeps_rising_while_requests_wait(data_dir: Path, workspace: Path) -> None:
    first = _publish(HANDOFFS, data_dir, workspace, 1, instance="instance-a").request_id
    second = _publish(HANDOFFS, data_dir, workspace, 2, instance="instance-b").request_id

    folder = _folder(HANDOFFS, data_dir)
    assert _read(folder / f"{first}.json")[SEQUENCE] == 1
    assert _read(folder / f"{second}.json")[SEQUENCE] == 2


# -- supersession: an unstarted update of the same link --------------------------


def test_a_newer_update_of_the_same_link_withdraws_one_not_yet_started(
    data_dir: Path, workspace: Path, caplog
) -> None:
    older = _publish(HANDOFFS, data_dir, workspace, 1, instance="instance-a")
    other_link = _publish(HANDOFFS, data_dir, workspace, 2, instance="instance-b")
    insert = _publish(HANDOFFS, data_dir, workspace, 3, instance=None)

    with caplog.at_level(logging.INFO):
        newer = _publish(HANDOFFS, data_dir, workspace, 4, instance="instance-a")

    assert newer.withdrawn == (older.request_id,)
    assert sorted(_files(HANDOFFS, data_dir)) == sorted(
        [other_link.request_id, insert.request_id, newer.request_id]
    )
    assert any(
        older.request_id in record.getMessage() and "superseded" in record.getMessage()
        for record in caplog.records
    )


def test_an_update_is_not_withdrawn_by_the_same_link_in_another_document(
    data_dir: Path, workspace: Path
) -> None:
    """A copied Fusion document keeps the link's instance id."""
    older = _publish(HANDOFFS, data_dir, workspace, 1, document="fusion:doc-a")
    copied = _publish(HANDOFFS, data_dir, workspace, 2, document="fusion:doc-b")
    assert copied.withdrawn == ()

    newer = _publish(HANDOFFS, data_dir, workspace, 3, document="fusion:doc-a")

    assert newer.withdrawn == (older.request_id,)
    assert sorted(_files(HANDOFFS, data_dir)) == sorted([copied.request_id, newer.request_id])
    store = CadLinkStore.for_data_dir(data_dir)
    assert store.get_operation(older.request_id)["reason"] == "superseded"
    assert store.get_operation(copied.request_id)["state"] == "received"


def test_an_update_the_addin_has_already_claimed_is_never_superseded(
    data_dir: Path, workspace: Path
) -> None:
    older = _publish(HANDOFFS, data_dir, workspace, 1, instance="instance-a")
    started: list[object] = []

    def publish_while_running(_running: str) -> None:
        if not started:
            started.append(_publish(HANDOFFS, data_dir, workspace, 2, instance="instance-a"))

    ran = Addin(_ipc(data_dir)).take(HANDOFFS, after_claim=publish_while_running)

    assert started[0].withdrawn == ()
    assert ran == [older.request_id, started[0].request_id]


def test_inserts_are_never_superseded(data_dir: Path, workspace: Path) -> None:
    first = _publish(HANDOFFS, data_dir, workspace, 1, instance=None)
    second = _publish(HANDOFFS, data_dir, workspace, 2, instance=None)

    assert second.withdrawn == ()
    assert sorted(_files(HANDOFFS, data_dir)) == sorted([first.request_id, second.request_id])


# -- what an older WG left behind ------------------------------------------------


def _older_wg_left(data_dir: Path, workspace: Path) -> dict[str, Path]:
    """What a WG with delivery version 2 left in the folder when it stopped."""

    ipc = _ipc(data_dir)
    left: dict[str, Path] = {}
    for kind, (folder_name, slot_name) in KINDS.items():
        folder = ipc / folder_name
        folder.mkdir(parents=True, exist_ok=True)
        body = {"target": "fusion360", "requestId": f"old-{kind}", "operationId": f"old-{kind}",
                SEQUENCE: 1}
        (folder / f"old-{kind}.json").write_text(json.dumps({**body, "schemaVersion": 2}))
        (ipc / slot_name).write_text(json.dumps({**body, "schemaVersion": 1}))
        (folder / ".legacy-slot.json").write_text(json.dumps({"operationId": f"old-{kind}", SEQUENCE: 1}))
        left[f"{kind}-file"] = folder / f"old-{kind}.json"
        left[f"{kind}-slot"] = ipc / slot_name
        left[f"{kind}-record"] = folder / ".legacy-slot.json"
    return left


def test_startup_removes_what_an_older_wg_left_and_keeps_current_requests(
    data_dir: Path, workspace: Path, caplog
) -> None:
    left = _older_wg_left(data_dir, workspace)
    current = _publish(HANDOFFS, data_dir, workspace, 5).request_id
    claim = _folder(HANDOFFS, data_dir) / ".wglink-claim-req-9-abc.json"
    claim.write_text("{}")

    with caplog.at_level(logging.INFO):
        _run_cadlink_startup(data_dir, workspace)

    assert [name for name, path in left.items() if path.exists()] == []
    assert _files(HANDOFFS, data_dir) == [current]
    # The add-in's own claim is the add-in's to settle.
    assert claim.exists()
    assert any("earlier WG left" in record.getMessage() for record in caplog.records)


def test_startup_removes_unstarted_pull_requests_an_earlier_wg_left(
    data_dir: Path, workspace: Path
) -> None:
    """Pull from WG is retired: an unstarted current-schema return request goes,
    and the add-in's own claim in that folder stays the add-in's to settle."""

    folder = _folder(RETURNS, data_dir)
    folder.mkdir(parents=True)
    body = {"schemaVersion": 3, "target": "fusion360", "requestId": "pull-1",
            "operationId": "pull-1", "sessionId": SESSION, SEQUENCE: 1}
    unstarted = folder / "pull-1.json"
    unstarted.write_text(json.dumps(body))
    staged = folder / ".pull-2.json.abc.tmp"
    staged.write_text(json.dumps({**body, "requestId": "pull-2", "operationId": "pull-2"}))
    claim = folder / ".wglink-claim-pull-3-abc.json"
    claim.write_text("{}")

    _run_cadlink_startup(data_dir, workspace)

    assert not unstarted.exists()
    assert not staged.exists()
    assert claim.exists()


@requires_symlinks
def test_startup_never_follows_a_linked_pull_request_folder(
    data_dir: Path, workspace: Path, tmp_path: Path
) -> None:
    """WG never makes the retired Pull from WG folder a link; if one is there,
    clearing it would delete files wherever it points, so it is left alone."""

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    body = {"schemaVersion": 3, "target": "fusion360", "requestId": "pull-1",
            "operationId": "pull-1", "sessionId": SESSION, SEQUENCE: 1}
    kept = [elsewhere / "notes.json", elsewhere / KINDS[RETURNS][1],
            elsewhere / ".pull-2.json.abc.tmp"]
    kept[0].write_text(json.dumps(body))
    kept[1].write_text("{}")
    kept[2].write_text(json.dumps({**body, "requestId": "pull-2", "operationId": "pull-2"}))
    folder = _folder(RETURNS, data_dir)
    folder.parent.mkdir(parents=True)
    folder.symlink_to(elsewhere, target_is_directory=True)

    _run_cadlink_startup(data_dir, workspace)

    assert folder.is_symlink()
    assert [path for path in kept if not path.exists()] == []
