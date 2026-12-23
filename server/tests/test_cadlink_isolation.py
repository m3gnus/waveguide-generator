"""The untrusted-STEP process boundary, demonstrated rather than asserted.

Each test here corresponds to a line in the acceptance list of
``docs/plans/STEP-PARSER-ISOLATION.md``.  They drive the real harness -- real
``subprocess``, real deadline, real process-group kill -- with a child that
misbehaves on purpose (``server/tests/isolation_doubles.py``), because a gate
that is only unit-tested against a mock is not a gate.
"""

from __future__ import annotations

from dataclasses import dataclass
from contextlib import nullcontext
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import signal
import subprocess
import sys
import time

import pytest

from server.cadlink.intake import isolation
from server.cadlink.intake.isolation import (
    ChildBudget,
    ChildRefusal,
    child_environment,
    isolated_step_task,
    process_group_rss_bytes,
)
from server.cadlink.limits import MAX_STEP_INPUT_BYTES


DOUBLE = "server.tests.isolation_doubles"
_MINIMAL_STEP = (
    b"ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION(('x'),'2;1');\nENDSEC;\n"
    b"DATA;\n#1=CARTESIAN_POINT('p',(0.,0.,0.));\nENDSEC;\nEND-ISO-10303-21;\n"
)


@pytest.fixture
def step_file(tmp_path: Path) -> Path:
    path = tmp_path / "source.step"
    path.write_bytes(_MINIMAL_STEP)
    return path


def _budget(**overrides: float | int) -> ChildBudget:
    defaults: dict[str, float | int] = {
        "wall_time_s": 30.0,
        "memory_bytes": 2 * 1024**3,
        "result_bytes": 64 * 1024,
        "artifact_bytes": 64 * 1024,
    }
    defaults.update(overrides)
    return ChildBudget(**defaults)  # type: ignore[arg-type]


@dataclass(frozen=True)
class _Snapshot:
    """What survives the harness context, since staging does not."""

    result: dict
    artifacts: dict[str, bytes]
    diagnostics: str


def _run(
    step: Path, behaviour: str, *, budget: ChildBudget | None = None, **payload: object
) -> _Snapshot:
    with isolated_step_task(
        "mesh",
        {"misbehaviour": behaviour, **payload},
        step_path=step,
        budget=budget or _budget(),
        allowed_artifacts=("mesh.msh",),
        stage="stage 7 meshing",
        entrypoint=DOUBLE,
    ) as outcome:
        return _Snapshot(
            result=outcome.result,
            artifacts={name: path.read_bytes() for name, path in outcome.artifacts.items()},
            diagnostics=outcome.diagnostics,
        )


# -- the happy path the rest of the tests are a deviation from ---------------


def test_a_well_behaved_child_hands_back_a_verified_artifact(step_file: Path) -> None:
    outcome = _run(step_file, "ok")
    assert outcome.result == {"built": {"ok": True}}
    assert set(outcome.artifacts) == {"mesh.msh"}
    assert outcome.artifacts["mesh.msh"].startswith(b"$MeshFormat")


def test_staging_is_destroyed_when_the_invocation_ends(step_file: Path) -> None:
    with isolated_step_task(
        "mesh",
        {"misbehaviour": "ok"},
        step_path=step_file,
        budget=_budget(),
        allowed_artifacts=("mesh.msh",),
        stage="stage 7 meshing",
        entrypoint=DOUBLE,
    ) as outcome:
        staged = outcome.artifacts["mesh.msh"]
        assert staged.is_file()
    assert not staged.exists()
    assert not staged.parent.exists()


@pytest.mark.parametrize(
    ("platform", "qualified", "enabled"),
    [
        # Qualified nowhere yet: serial on every platform.
        ("linux", frozenset(), False),
        ("darwin", frozenset(), False),
        ("win32", frozenset(), False),
        # Positive control: the gate turns it on once a platform qualifies.
        ("linux", frozenset({"linux"}), True),
    ],
)
def test_mesher_child_enables_parallel_occ_only_on_qualified_platforms(
    monkeypatch, platform: str, qualified: frozenset[str], enabled: bool
) -> None:
    from server.cadlink.intake import child_main

    monkeypatch.setattr(child_main, "_OCC_PARALLEL_QUALIFIED_PLATFORMS", qualified)

    calls: list[tuple[str, float]] = []

    class Option:
        @staticmethod
        def setNumber(name: str, value: float) -> None:
            calls.append((name, value))

    fake_gmsh = type("FakeGmsh", (), {
        "option": Option(),
        "isInitialized": staticmethod(lambda: False),
        "initialize": staticmethod(lambda **_kwargs: None),
    })()
    monkeypatch.setitem(sys.modules, "gmsh", fake_gmsh)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(
        "server.mesh.gmsh_worker._preserve_native_windows_path", nullcontext
    )

    assert child_main._open_gmsh_session() is fake_gmsh
    assert (("Geometry.OCCParallel", 1) in calls) is enabled


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_the_shipped_mesher_child_never_enables_parallel_occ(
    monkeypatch, platform: str
) -> None:
    """Pins the SHIPPED gate, not a patched one: parallel OCC is qualified on
    no platform. A platform is added to ``_OCC_PARALLEL_QUALIFIED_PLATFORMS``
    only by the qualification follow-up (a real-STEP serial/parallel test
    through this child on hosted Windows, ubuntu and macOS)."""

    from server.cadlink.intake import child_main

    assert child_main._OCC_PARALLEL_QUALIFIED_PLATFORMS == frozenset()

    calls: list[tuple[str, float]] = []

    class Option:
        @staticmethod
        def setNumber(name: str, value: float) -> None:
            calls.append((name, value))

    fake_gmsh = type("FakeGmsh", (), {
        "option": Option(),
        "isInitialized": staticmethod(lambda: False),
        "initialize": staticmethod(lambda **_kwargs: None),
    })()
    monkeypatch.setitem(sys.modules, "gmsh", fake_gmsh)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(
        "server.mesh.gmsh_worker._preserve_native_windows_path", nullcontext
    )

    assert child_main._open_gmsh_session() is fake_gmsh
    assert not any(name == "Geometry.OCCParallel" for name, _ in calls)


@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.parametrize("close_fails", [False, True])
def test_the_child_closes_gmsh_after_its_answer_is_written(
    monkeypatch, step_file: Path, tmp_path: Path, refused: bool, close_fails: bool
) -> None:
    """Gmsh 5 on Windows never lets a process end that leaves OCC's session open."""

    from server.cadlink.intake import child_main

    result_path = tmp_path / "result.json"
    session = {"open": False, "closed": 0}

    def finalize() -> None:
        assert json.loads(result_path.read_text())["ok"] is not refused
        session["closed"] += 1
        if close_fails:
            raise RuntimeError("gmsh could not close")
        session["open"] = False

    def task(_envelope, _source, _out_dir):
        assert session["open"]
        if refused:
            raise child_main.ChildTaskError("no")
        return {"built": {}}, {}

    fake_gmsh = type("FakeGmsh", (), {
        "option": type("Option", (), {"setNumber": staticmethod(lambda *_: None)})(),
        "isInitialized": staticmethod(lambda: session["open"]),
        "initialize": staticmethod(lambda **_: session.update(open=True)),
        "finalize": staticmethod(finalize),
    })()
    monkeypatch.setitem(sys.modules, "gmsh", fake_gmsh)
    monkeypatch.setattr("server.mesh.gmsh_worker._preserve_native_windows_path", nullcontext)
    monkeypatch.setattr(child_main, "_watch_parent", lambda: None)
    monkeypatch.setitem(child_main._TASKS, "mesh", task)
    data = step_file.read_bytes()
    envelope = json.dumps({
        "protocol": child_main.PROTOCOL_VERSION, "task": "mesh",
        "result_path": str(result_path), "out_dir": str(tmp_path),
        "source": {"path": str(step_file), "size_bytes": len(data),
                   "sha256": "sha256:" + hashlib.sha256(data).hexdigest()},
    }).encode()
    monkeypatch.setattr(sys, "stdin", type("Stdin", (), {"buffer": io.BytesIO(envelope)})())

    assert child_main.main() == (1 if refused else 0)
    assert session["closed"] == 1


def test_occ_parallel_preserves_small_fixture_mesh_arrays() -> None:
    """Small Boolean control. The real STEP comparison is in test_cadlink_ingest_symmetry."""

    gmsh = pytest.importorskip("gmsh")
    import numpy as np

    def mesh(parallel: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        gmsh.clear()
        gmsh.option.setNumber("Geometry.OCCParallel", parallel)
        gmsh.model.add("occ-parallel-determinism")
        left = gmsh.model.occ.addBox(0, 0, 0, 2, 1, 1)
        right = gmsh.model.occ.addBox(1, 0, 0, 2, 1, 1)
        fused, _ = gmsh.model.occ.fuse([(3, left)], [(3, right)])
        gmsh.model.occ.synchronize()
        boundary = sorted(
            tag for dim, tag in gmsh.model.getBoundary(fused, oriented=False)
            if dim == 2
        )
        gmsh.model.addPhysicalGroup(2, boundary, 101)
        gmsh.option.setNumber("Mesh.MeshSizeMin", 0.4)
        gmsh.option.setNumber("Mesh.MeshSizeMax", 0.4)
        gmsh.model.mesh.generate(2)
        node_tags, coordinates, _ = gmsh.model.mesh.getNodes()
        element_tags, triangle_nodes = gmsh.model.mesh.getElementsByType(2)
        # Read the physical groups back from gmsh, per triangle, rather than
        # assuming them: a parallel build that retags a surface must fail.
        surface_group: dict[int, int] = {}
        for dim, group in gmsh.model.getPhysicalGroups(2):
            for surface in gmsh.model.getEntitiesForPhysicalGroup(dim, group):
                surface_group[int(surface)] = int(group)
        physical_by_element: dict[int, int] = {}
        for surface in gmsh.model.getEntities(2):
            tags, _ = gmsh.model.mesh.getElementsByType(2, surface[1])
            for element in tags:
                physical_by_element[int(element)] = surface_group.get(int(surface[1]), 0)
        physical = np.asarray(
            [physical_by_element[int(element)] for element in element_tags], dtype=np.int32
        )
        order = np.argsort(np.asarray(element_tags, dtype=np.int64))
        nodes = np.column_stack((node_tags, np.asarray(coordinates).reshape(-1, 3)))
        triangles = np.column_stack(
            (np.asarray(element_tags), np.asarray(triangle_nodes).reshape(-1, 3))
        )[order]
        return nodes[np.argsort(nodes[:, 0])], triangles, physical[order]

    from server.mesh.gmsh_worker import _run_in_gmsh_session

    def compare():
        # A session opened by this qualification must close afterwards. An
        # existing caller-owned session must get all changed options back;
        # gmsh.clear() removes models but does not reset native options.
        saved = {
            name: gmsh.option.getNumber(name)
            for name in (
                "General.Terminal", "Geometry.OCCParallel",
                "Mesh.MeshSizeMin", "Mesh.MeshSizeMax",
            )
        }
        try:
            gmsh.option.setNumber("General.Terminal", 0)
            return mesh(0), mesh(1)
        finally:
            gmsh.clear()
            for name, value in saved.items():
                gmsh.option.setNumber(name, value)

    serial, parallel = _run_in_gmsh_session(compare)

    # The tags were read back from gmsh, not assumed: every triangle carries
    # the one boundary group, so a lost or changed group shows here too.
    assert set(serial[2].tolist()) == {101}
    for serial_array, parallel_array in zip(serial, parallel, strict=True):
        np.testing.assert_array_equal(serial_array, parallel_array)


def test_the_sandbox_is_made_in_the_servers_temporary_session_and_removed_whole(
    step_file: Path, tmp_path: Path
) -> None:
    """A forced exit skips the harness's cleanup, so the sandbox must be where
    the next start's sweep looks. A normal end removes all of it -- the
    read-only staged STEP too, which on Windows a plain ``rmtree`` cannot."""

    from server.platform.temp_session import TemporarySession

    session = TemporarySession.create(tmp_path)
    session.activate()
    try:
        with isolated_step_task(
            "mesh",
            {"misbehaviour": "ok"},
            step_path=step_file,
            budget=_budget(),
            allowed_artifacts=("mesh.msh",),
            stage="stage 7 meshing",
            entrypoint=DOUBLE,
        ) as outcome:
            root = outcome.artifacts["mesh.msh"].parents[2]
            assert root.parent == session.path
            assert root.name.startswith("wg-cad-child-")
            assert (root / "input" / "source.step").is_file()
        assert not root.exists()
    finally:
        session.close(remove=True)


# -- deadline and process-tree termination -----------------------------------


def test_a_hanging_child_and_its_descendants_are_killed_at_the_deadline(
    step_file: Path, tmp_path: Path
) -> None:
    marker = tmp_path / "descendant.txt"
    started = time.monotonic()
    with pytest.raises(ChildRefusal, match="deadline"):
        _run(step_file, "hang", budget=_budget(wall_time_s=3.0), descendant_marker=str(marker))
    elapsed = time.monotonic() - started
    assert elapsed < 20.0, "the deadline did not stop the child promptly"

    # The grandchild is what a naive terminate() would leave running.
    assert marker.is_file(), "the double never started its descendant"
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if not _any_descendant_alive(marker):
            break
        time.sleep(0.2)
    assert not _any_descendant_alive(marker), "a descendant outlived the process-tree kill"


def test_descendants_are_killed_before_a_clean_child_result_is_trusted(
    step_file: Path, tmp_path: Path
) -> None:
    marker = tmp_path / "clean-exit-descendant.txt"
    outcome = _run(
        step_file,
        "clean_exit_with_descendant",
        descendant_marker=str(marker),
    )
    assert outcome.result == {"built": {"ok": True}}
    assert marker.is_file(), "the double never started its descendant"
    assert not _any_descendant_alive(marker), "a clean-exit descendant survived verification"


def test_a_result_is_refused_when_the_tree_cannot_be_confirmed_gone(
    step_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = isolation.terminate_process_tree

    def unconfirmed(*args: object, **kwargs: object) -> bool:
        real(*args, **kwargs)  # type: ignore[arg-type]
        return False

    monkeypatch.setattr(isolation, "terminate_process_tree", unconfirmed)
    with pytest.raises(ChildRefusal, match="could not be confirmed stopped"):
        _run(step_file, "ok")


def _any_descendant_alive(marker: Path) -> bool:
    """True while the child PID recorded in the marker still exists."""

    try:
        pid = int(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return _pid_is_alive(pid)


def _pid_is_alive(pid: int) -> bool:
    if platform.system() != "Windows":
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True

    import ctypes
    from ctypes import wintypes

    synchronize = 0x00100000
    wait_timeout = 0x00000102
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(synchronize, False, pid)
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(handle, 0) == wait_timeout
    finally:
        kernel32.CloseHandle(handle)


def _wait_for_pid_markers(*markers: Path, timeout: float = 15.0) -> list[int]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if all(marker.is_file() for marker in markers):
            return [int(marker.read_text(encoding="utf-8")) for marker in markers]
        time.sleep(0.05)
    return []


def _wait_for_pids_to_exit(pids: list[int], timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        alive = [pid for pid in pids if _pid_is_alive(pid)]
        if not alive:
            return True
        time.sleep(0.1)
    return False


@pytest.mark.skipif(platform.system() != "Windows", reason="job objects are Windows-only")
def test_windows_kill_on_job_close_removes_the_tree_when_the_parent_dies(
    step_file: Path, tmp_path: Path
) -> None:  # pragma: no cover - Windows only
    """The child has no Windows parent watchdog; the job handle is the gate."""

    child_marker = tmp_path / "child-pid.txt"
    grandchild_marker = tmp_path / "grandchild-pid.txt"
    repo_root = Path(__file__).resolve().parents[2]
    probe = "\n".join(
        [
            "import sys",
            "from server.cadlink.intake.isolation import ChildBudget, isolated_step_task",
            "with isolated_step_task(",
            "    'mesh',",
            "    {'misbehaviour': 'hang', 'child_marker': sys.argv[2], "
            "'descendant_marker': sys.argv[3]},",
            "    step_path=sys.argv[1],",
            "    budget=ChildBudget(wall_time_s=600.0, memory_bytes=512 * 1024**2, "
            "result_bytes=64 * 1024, artifact_bytes=64 * 1024),",
            "    allowed_artifacts=('mesh.msh',),",
            "    stage='stage 7 meshing',",
            "    entrypoint='server.tests.isolation_doubles',",
            "):",
            "    pass",
        ]
    )
    parent = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            "-s",
            "-B",
            "-c",
            probe,
            str(step_file),
            str(child_marker),
            str(grandchild_marker),
        ],
        cwd=repo_root,
        env={**os.environ, "PYTHONPATH": str(repo_root)},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pids: list[int] = []
    try:
        pids = _wait_for_pid_markers(child_marker, grandchild_marker)
        assert len(pids) == 2, "the isolated child tree did not start"
        assert all(_wait_for_pids_to_exit([pid], timeout=0.01) is False for pid in pids)

        parent.kill()
        parent.wait(timeout=10)
        assert _wait_for_pids_to_exit(pids), "the parent's closed job left an orphan"
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=10)
        for pid in pids:
            try:
                os.kill(pid, 9)
            except OSError:
                pass


def test_a_normal_import_succeeds_after_a_deadline_kill(step_file: Path, tmp_path: Path) -> None:
    """The gate's wording: killed at the deadline, *after which* a normal import works.

    This is really a test of the concurrency slot: a refusal that forgot to
    release it would deadlock the very next import rather than fail it.
    """

    with pytest.raises(ChildRefusal):
        _run(
            step_file,
            "hang",
            budget=_budget(wall_time_s=2.0),
            descendant_marker=str(tmp_path / "descendant.txt"),
        )
    assert _run(step_file, "ok").result == {"built": {"ok": True}}


# -- native crash ------------------------------------------------------------


def test_a_native_crash_becomes_a_refusal_and_leaves_the_parent_healthy(
    step_file: Path,
) -> None:
    with pytest.raises(ChildRefusal, match="without writing a structured result"):
        _run(step_file, "crash")
    # The parent is a normal, working process afterwards; a SIGABRT inside the
    # boundary is data about one file, not an event in this interpreter.
    assert _run(step_file, "ok").result == {"built": {"ok": True}}


# -- result and artifact limits ----------------------------------------------


def test_an_oversized_child_result_is_refused_at_its_stated_boundary(
    step_file: Path,
) -> None:
    with pytest.raises(ChildRefusal, match="byte limit for a child's structured result"):
        _run(
            step_file,
            "oversized_result",
            budget=_budget(result_bytes=4096),
            padding_bytes=16384,
        )


def test_an_oversized_artifact_is_refused_at_its_stated_boundary(step_file: Path) -> None:
    with pytest.raises(ChildRefusal, match="byte limit for one staged artifact"):
        _run(
            step_file,
            "oversized_artifact",
            budget=_budget(artifact_bytes=1024),
            artifact_bytes=4096,
        )


@pytest.mark.parametrize(
    ("behaviour", "message"),
    [
        ("not_json", "not readable JSON"),
        ("wrong_protocol", "declares protocol"),
        ("no_result", "without writing a structured result"),
        ("nonfinite", "not readable JSON"),
        ("checksum_mismatch", "declared checksum"),
        ("undeclared_artifact", "undeclared file"),
    ],
)
def test_a_malformed_child_answer_is_refused(
    step_file: Path, behaviour: str, message: str
) -> None:
    with pytest.raises(ChildRefusal, match=message):
        _run(step_file, behaviour)


def test_a_child_that_dies_without_answering_leaves_its_exit_code_and_output(
    step_file: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A Windows RC gate refusal once arrived as its wording and nothing else.

    The child's output and exit code were dropped on the way to the HTTP
    refusal, so a child that could not import its package looked exactly like
    one OCC killed. Both now reach the refusal and the server log.
    """

    with caplog.at_level("WARNING", logger=isolation.__name__):
        with pytest.raises(ChildRefusal) as refused:
            _run(step_file, "dies_talking")

    assert refused.value.returncode == 3
    assert refused.value.detail == (
        "the child exited with code 3 without writing a structured result"
    )
    logged = [
        record
        for record in caplog.records
        if record.name == isolation.__name__ and record.levelname == "WARNING"
    ]
    assert len(logged) == 1
    message = logged[0].getMessage()
    assert "isolated CAD mesh task refused at stage 7 meshing" in message
    assert "exited with code 3" in message
    # The child's own text is quoted, so it cannot pass for a server record.
    assert "    | ModuleNotFoundError: the double's last words" in message.splitlines()
    assert not any(line.startswith("ModuleNotFoundError") for line in message.splitlines())


@pytest.mark.parametrize(
    ("returncode", "wording"),
    [
        (0, "with code 0"),
        (3, "with code 3"),
        # Signal numbers are the platform's own: SIGABRT is 6 on POSIX and 22 on
        # Windows, where a literal -6 names no signal at all.
        (-int(signal.SIGABRT), f"on signal SIGABRT ({-int(signal.SIGABRT)})"),
        (3221225477, "with code 0xC0000005"),
        (None, "with no recorded code"),
    ],
)
def test_an_exit_is_described_in_the_words_a_reader_can_look_up(
    returncode: int | None, wording: str
) -> None:
    """A POSIX signal and a Windows NTSTATUS are unreadable as decimals."""

    assert isolation.describe_exit(returncode) == wording


def test_an_artifact_name_outside_the_allowed_set_is_refused(step_file: Path) -> None:
    with pytest.raises(ChildRefusal, match="unexpected artifact"):
        with isolated_step_task(
            "mesh",
            {"misbehaviour": "unexpected_artifact_name"},
            step_path=step_file,
            budget=_budget(),
            allowed_artifacts=("viewport.msh",),
            stage="stage 7 meshing",
            entrypoint=DOUBLE,
        ):
            pass


# -- escape attempts ---------------------------------------------------------


def test_an_absolute_artifact_path_cannot_escape_staging(
    step_file: Path, tmp_path: Path
) -> None:
    escape = tmp_path / "escaped.msh"
    with pytest.raises(ChildRefusal, match="unsafe artifact name"):
        _run(step_file, "absolute_artifact", escape_target=str(escape))


def test_a_traversing_artifact_path_cannot_escape_staging(step_file: Path) -> None:
    with pytest.raises(ChildRefusal, match="unsafe artifact name"):
        _run(step_file, "traversal_artifact")


def test_a_symlinked_artifact_cannot_smuggle_a_file_out_of_staging(
    step_file: Path, tmp_path: Path
) -> None:
    secret = tmp_path / "secret.txt"
    with pytest.raises(ChildRefusal, match="symlink"):
        _run(step_file, "symlink_artifact", escape_target=str(secret))


# -- child authority ---------------------------------------------------------


def test_the_child_inherits_no_credentials_and_no_data_directory(
    step_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ONSHAPE_ACCESS_KEY", "must-not-leak")
    monkeypatch.setenv("ONSHAPE_SECRET_KEY", "must-not-leak-either")
    monkeypatch.setenv("WG_DATA_DIR", "/somewhere/private")
    monkeypatch.setenv("DATABASE_URL", "postgres://nope")
    monkeypatch.setenv("USERPROFILE", r"C:\Users\real-profile")
    monkeypatch.setenv("APPDATA", r"C:\Users\real-profile\AppData\Roaming")
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\real-profile\AppData\Local")

    outcome = _run(step_file, "report_environment")
    environment = outcome.result["environment"]

    assert "ONSHAPE_ACCESS_KEY" not in environment
    assert "ONSHAPE_SECRET_KEY" not in environment
    assert "WG_DATA_DIR" not in environment
    assert "DATABASE_URL" not in environment
    assert "must-not-leak" not in json.dumps(environment)
    # A library hunting the platform's profile directories sees only the
    # child's empty staging home, never the real user's credential store.
    if platform.system() == "Windows":
        assert Path(environment["USERPROFILE"]).parts[-2:] == ("staging", "home")
        assert Path(environment["APPDATA"]).parts[-4:] == (
            "staging",
            "home",
            "AppData",
            "Roaming",
        )
        assert Path(environment["LOCALAPPDATA"]).parts[-4:] == (
            "staging",
            "home",
            "AppData",
            "Local",
        )
        assert "real-profile" not in json.dumps(environment)
        assert Path(environment["TMPDIR"]).parts[-2:] == ("staging", "tmp")
    else:
        assert environment.get("HOME", "").endswith("staging/home")
        assert environment["TMPDIR"].endswith("staging/tmp")
    assert Path(outcome.result["cwd"]).parts[-2:] == ("staging", "tmp")


def test_the_child_reads_the_checksum_bound_copy_not_the_original(
    step_file: Path,
) -> None:
    outcome = _run(step_file, "report_environment")
    assert outcome.result["source_head"].startswith("ISO-10303-21;")


def test_the_child_runs_in_its_own_session_so_the_group_is_the_tree(
    step_file: Path,
) -> None:
    if os.name != "posix":  # pragma: no cover - POSIX-only assertion
        pytest.skip("process sessions are a POSIX concept")
    outcome = _run(step_file, "report_environment")
    assert outcome.result["session_leader"] is True


def test_python_level_network_access_is_refused_inside_the_child(
    step_file: Path,
) -> None:
    """Only true for children that go through the real entrypoint's confinement.

    The double deliberately applies none, so this asserts on the production
    child instead: it is the one that ever touches a STEP. Confinement is keyed
    on the harness's environment marker, because it is process-wide and
    irreversible -- importing the child module in the server must not take the
    server's own sockets away.
    """

    repo_root = Path(__file__).resolve().parents[2]
    probe = (
        "import sys, socket\n"
        "import server.cadlink.intake.child_main  # noqa: F401 - imported for its confinement\n"
        "try:\n"
        "    socket.create_connection(('127.0.0.1', 9), timeout=0.2)\n"
        "except OSError as exc:\n"
        "    sys.stdout.write(str(exc))\n"
    )
    refused = subprocess.run(
        [sys.executable, "-s", "-B", "-c", probe],
        capture_output=True,
        text=True,
        env={
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(repo_root),
            "WG_ISOLATED_CAD_CHILD": "1",
        },
        check=False,
    )
    assert "not allowed to use the network" in refused.stdout

    # And the same module imported without the marker leaves sockets alone, so
    # inspecting it from the server does not disarm the server.
    unconfined = subprocess.run(
        [sys.executable, "-s", "-B", "-c", probe],
        capture_output=True,
        text=True,
        env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(repo_root)},
        check=False,
    )
    assert "not allowed to use the network" not in unconfined.stdout


def test_native_chatter_is_retained_only_as_a_bounded_tail(step_file: Path) -> None:
    outcome = _run(step_file, "noisy_then_ok", noise_lines=20000)
    assert outcome.result == {"fine": True}
    assert len(outcome.diagnostics.encode("utf-8")) <= 9 * 1024
    assert "earlier output discarded" in outcome.diagnostics


# -- the environment builder, in isolation from any process ------------------


def test_the_child_environment_is_an_allowlist_on_every_platform(tmp_path: Path) -> None:
    hostile = {
        "PATH": "/usr/bin",
        "ONSHAPE_ACCESS_KEY": "k",
        "AWS_SECRET_ACCESS_KEY": "k",
        "WG_DATA_DIR": "/data",
        "SYSTEMROOT": r"C:\Windows",
        "HOME": "/Users/someone",
        "USERPROFILE": r"C:\Users\someone",
    }
    for system in ("Darwin", "Linux", "Windows"):
        env = child_environment(tmp_path / "staging", environ=hostile, system=system)
        assert env["PATH"] == "/usr/bin"
        assert "ONSHAPE_ACCESS_KEY" not in env
        assert "AWS_SECRET_ACCESS_KEY" not in env
        assert "WG_DATA_DIR" not in env
        assert env["PYTHONDONTWRITEBYTECODE"] == "1"
        assert env["TEMP"].endswith("tmp")
        if system == "Windows":
            assert env["USERPROFILE"] != r"C:\Users\someone"
        else:
            assert env["HOME"] != "/Users/someone"
        # The launch command makes ``server`` importable; an inherited or
        # stale search path must not reach the child at all.
        assert "PYTHONPATH" not in env


# -- a bundled interpreter ----------------------------------------------------


def _pth_interpreter(layout: Path) -> Path:
    """This interpreter, laid out as the Windows bundle's are: a ``._pth`` beside it.

    CPython reads ``<executable>._pth`` on every platform. With one it runs
    isolated: PYTHONPATH and the user site are ignored, safe_path keeps the
    working directory and a script's directory off ``sys.path``, and only the
    listed entries count. They mirror the bundled runtime's ``python._pth``
    (``scripts/build_bundle.py``): the standard library, its extension
    modules, site-packages and ``import site`` -- and, like it, no app
    directory. The interpreter is linked rather than copied, so a
    shared-library build still finds its library beside the real executable.
    """

    layout.mkdir()
    python = layout / "python"
    python.symlink_to(os.path.realpath(sys._base_executable))
    entries = [
        entry
        for entry in sys.path
        if entry
        and os.path.exists(entry)
        and not os.path.isfile(os.path.join(entry, "server", "__init__.py"))
    ]
    (layout / "python._pth").write_text(
        "\n".join([*entries, "import site"]) + "\n", encoding="utf-8"
    )
    return python


@pytest.mark.skipif(
    os.name == "nt", reason="the bundle's own ._pth runtime is proven by the RC gate"
)
def test_the_real_child_starts_under_a_pth_interpreter_that_lists_no_app(
    step_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Windows bundle's interpreters each carry an isolated ``._pth``.

    The runtime interpreter's lists no ``app``, so a server started under it
    (the installed RC gate does) had a child -- launched as ``-m`` with
    PYTHONPATH -- that could not import ``server`` and died before writing a
    result. This drives the production entrypoint and launch command through
    the real harness under a real ``._pth`` interpreter. An unknown task is the
    fastest answer the real child gives, and a structured one: it proves the
    child imported and ran.
    """

    python = _pth_interpreter(tmp_path / "runtime")
    repo_root = Path(__file__).resolve().parents[2]
    # The premise, asked of the layout itself: isolated and safe-path, and
    # nothing but the launch makes ``server`` importable -- not PYTHONPATH,
    # not the working directory, not an editable install in site-packages.
    premise = subprocess.run(
        [
            str(python),
            "-c",
            "import sys; print(sys.flags.isolated, sys.flags.safe_path, flush=True); "
            "import server",
        ],
        cwd=repo_root,
        # The loader's own variables pass through, as the child's allowlist
        # passes them; an isolated interpreter ignores every PYTHON* one.
        env={**os.environ, "PYTHONPATH": str(repo_root)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert premise.stdout.split() == ["1", "True"], premise.stdout + premise.stderr
    assert "No module named 'server'" in premise.stderr, premise.stderr

    launch = isolation.start_child_process
    commands: list[list[str]] = []

    def under_the_pth_interpreter(
        command: list[str], popen_kwargs: dict[str, object], *, stage: str
    ) -> subprocess.Popen[bytes]:
        commands.append(command)
        return launch([str(python), *command[1:]], popen_kwargs, stage=stage)

    monkeypatch.setattr(isolation, "start_child_process", under_the_pth_interpreter)
    with pytest.raises(ChildRefusal) as refused:
        with isolated_step_task(
            "not-a-task",
            {},
            step_path=step_file,
            budget=_budget(),
            stage="stage 7 meshing",
        ):
            pass

    assert commands and commands[0][0] == sys.executable
    assert refused.value.detail == "unknown isolated CAD task 'not-a-task'", (
        refused.value.diagnostics
    )


# -- memory containment ------------------------------------------------------


@pytest.mark.skipif(os.name != "posix", reason="the RSS sampler shells out to ps")
def test_resident_memory_is_sampled_and_over_budget_is_contained(step_file: Path) -> None:
    """Containment on macOS and Linux.

    ``RLIMIT_AS`` is not the mechanism -- a Python process with gmsh imported
    reserves hundreds of gigabytes of address space against tens of megabytes
    resident, so an address-space cap at the gate's resident figure refuses
    every legitimate import. The parent samples resident memory instead, which
    is the number the gate actually names. Windows gets the same containment
    from the job object's commit limit, which this platform cannot exercise.
    """

    assert process_group_rss_bytes(os.getpgid(0)) is not None
    with pytest.raises(ChildRefusal, match="resident"):
        _run(
            step_file,
            "memory_hog",
            budget=_budget(wall_time_s=60.0, memory_bytes=192 * 1024 * 1024),
        )


@pytest.mark.skipif(platform.system() != "Windows", reason="job objects are Windows-only")
def test_windows_contains_memory_with_a_job_object(step_file: Path) -> None:  # pragma: no cover
    started = time.monotonic()
    with pytest.raises(ChildRefusal) as caught:
        _run(
            step_file,
            "memory_hog",
            budget=_budget(wall_time_s=60.0, memory_bytes=192 * 1024 * 1024),
        )
    assert caught.value.stage == "stage 7 meshing"
    assert time.monotonic() - started < 20.0, "the kernel memory cap did not stop the child"
    assert _run(step_file, "ok").result == {"built": {"ok": True}}


@pytest.mark.skipif(platform.system() != "Windows", reason="job objects are Windows-only")
def test_windows_job_api_uses_pointer_sized_signatures() -> None:  # pragma: no cover
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    isolation._configure_windows_job_api(kernel32, ctypes, wintypes)

    assert kernel32.CreateJobObjectW.restype is wintypes.HANDLE
    assert kernel32.CreateJobObjectW.argtypes == [ctypes.c_void_p, wintypes.LPCWSTR]
    assert kernel32.SetInformationJobObject.argtypes[0] is wintypes.HANDLE
    assert kernel32.SetInformationJobObject.argtypes[2] is ctypes.c_void_p
    assert kernel32.AssignProcessToJobObject.argtypes == [
        wintypes.HANDLE,
        ctypes.c_void_p,
    ]
    assert kernel32.TerminateJobObject.argtypes[0] is wintypes.HANDLE
    assert kernel32.CloseHandle.argtypes == [wintypes.HANDLE]


@pytest.mark.skipif(platform.system() != "Windows", reason="job objects are Windows-only")
def test_windows_child_waits_for_its_envelope_until_after_job_assignment(
    tmp_path: Path,
) -> None:  # pragma: no cover - Windows only
    staging = tmp_path / "staging"
    for directory in (staging / "tmp", staging / "home"):
        directory.mkdir(parents=True)
    # Launch through the production helper, not a hand-rolled Popen: a runner
    # inside a job object refuses CREATE_BREAKAWAY_FROM_JOB, and reimplementing
    # only the first attempt here made this test fail on hosted Windows CI while
    # the product itself retried correctly.
    process = isolation.start_child_process(
        isolation.child_command(),
        {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "cwd": staging / "tmp",
            "env": child_environment(staging),
            "close_fds": True,
            "creationflags": isolation._windows_creation_flags(),
        },
        stage="test",
    )
    started = time.monotonic()
    job = isolation._assign_windows_job(process, _budget())
    assigned_in = time.monotonic() - started
    try:
        time.sleep(0.2)
        assert process.poll() is None, "the child ran before it received an envelope"
        assert int(job._handle) > 0
        assert assigned_in < 2.0, "job assignment left a material unconfined window"
    finally:
        isolation.terminate_process_tree(process, job)
        if process.stdin is not None:
            process.stdin.close()
        if process.stdout is not None:
            process.stdout.close()
        job.close()


@pytest.mark.skipif(platform.system() != "Windows", reason="job objects are Windows-only")
def test_windows_breakaway_failure_retries_and_remains_memory_contained(
    step_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # pragma: no cover - Windows only
    """The first launch failure is injected; the fallback child and job are real.

    The production child never asks for breakaway: the status window's job
    allows it for the official BEAT host alone. The retry stays for callers
    that do ask, and it must still leave a contained child.
    """

    real_popen = subprocess.Popen
    attempts: list[int] = []

    def popen_with_forbidden_breakaway(*args: object, **kwargs: object) -> object:
        flags = int(kwargs.get("creationflags", 0))
        attempts.append(flags)
        if len(attempts) == 1:
            raise OSError(5, "the parent job forbids breakaway")
        return real_popen(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(isolation.subprocess, "Popen", popen_with_forbidden_breakaway)
    started = time.monotonic()
    with pytest.raises(ChildRefusal) as caught:
        _run(
            step_file,
            "memory_hog",
            budget=_budget(wall_time_s=60.0, memory_bytes=192 * 1024 * 1024),
        )
    assert len(attempts) == 2
    assert not any(flags & 0x01000000 for flags in attempts)
    assert caught.value.stage == "stage 7 meshing"
    assert "could not confine" not in str(caught.value)
    assert time.monotonic() - started < 20.0


def test_windows_job_assignment_failure_stops_the_uncontained_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = object()
    stopped: list[object] = []
    monkeypatch.setattr(isolation, "_assign_windows_job", lambda *_args: None)
    monkeypatch.setattr(
        isolation,
        "terminate_process_tree",
        lambda child, _job=None, **_kwargs: stopped.append(child),
    )

    with pytest.raises(ChildRefusal, match="could not confine.*Windows job"):
        isolation._required_windows_job(  # type: ignore[arg-type]
            process, _budget(), stage="stage 7 meshing"
        )
    assert stopped == [process]


# -- typed refusals survive the boundary -------------------------------------


def test_a_child_refusal_keeps_its_wording_and_its_remedy(step_file: Path) -> None:
    with pytest.raises(ChildRefusal) as caught:
        _run(
            step_file,
            "refuse",
            error_type="RoleResolutionError",
            error_message="role resolution: two sources claim face 7",
            area_drift_sources=["source-hf"],
        )
    assert "two sources claim face 7" in caught.value.detail
    assert caught.value.error_type == "RoleResolutionError"
    assert caught.value.details["area_drift_sources"] == ["source-hf"]


def test_a_missing_source_step_is_refused_before_any_child_starts(tmp_path: Path) -> None:
    with pytest.raises(ChildRefusal, match="not a regular file"):
        _run(tmp_path / "absent.step", "ok")


def test_step_staging_enforces_its_size_ceiling_before_starting_a_child(
    tmp_path: Path,
) -> None:
    oversized = tmp_path / "oversized.step"
    with oversized.open("wb") as handle:
        handle.truncate(MAX_STEP_INPUT_BYTES + 1)
    with pytest.raises(ChildRefusal, match="limit for one STEP input"):
        _run(oversized, "ok")


def test_verified_step_size_and_hash_are_rechecked_during_staging(
    step_file: Path,
) -> None:
    verified = step_file.read_bytes()
    expected_hash = "sha256:" + hashlib.sha256(verified).hexdigest()
    expected_size = len(verified)

    # A same-sized replacement defeats a stat-only check but not the verified
    # digest carried from the bundle reader.
    step_file.write_bytes(b"X" * expected_size)
    with pytest.raises(ChildRefusal, match="checksum changed after bundle verification"):
        with isolated_step_task(
            "mesh",
            {"misbehaviour": "ok"},
            step_path=step_file,
            budget=_budget(),
            allowed_artifacts=("mesh.msh",),
            stage="stage 7 meshing",
            entrypoint=DOUBLE,
            expected_sha256=expected_hash,
            expected_size_bytes=expected_size,
        ):
            pass

    step_file.write_bytes(verified + b"changed")
    with pytest.raises(ChildRefusal, match="expected .* bytes, found"):
        with isolated_step_task(
            "mesh",
            {"misbehaviour": "ok"},
            step_path=step_file,
            budget=_budget(),
            allowed_artifacts=("mesh.msh",),
            stage="stage 7 meshing",
            entrypoint=DOUBLE,
            expected_sha256=expected_hash,
            expected_size_bytes=expected_size,
        ):
            pass


def test_only_one_external_step_child_runs_at_a_time(step_file: Path) -> None:
    """The gate allows exactly one concurrent external-STEP child.

    Two threads race into the harness; the overlap counter proves the second
    waited rather than doubling the memory and CPU an ingest can claim.
    """

    import threading

    from server.cadlink.limits import MAX_CONCURRENT_STEP_CHILDREN

    assert MAX_CONCURRENT_STEP_CHILDREN == 1

    inside = 0
    peak = 0
    guard = threading.Lock()
    failures: list[BaseException] = []

    def run() -> None:
        nonlocal inside, peak
        try:
            with isolated_step_task(
                "mesh",
                {"misbehaviour": "noisy_then_ok", "noise_lines": 200},
                step_path=step_file,
                budget=_budget(),
                allowed_artifacts=("mesh.msh",),
                stage="stage 7 meshing",
                entrypoint=DOUBLE,
            ):
                with guard:
                    inside += 1
                    peak = max(peak, inside)
                time.sleep(0.3)
                with guard:
                    inside -= 1
        except BaseException as exc:  # noqa: BLE001 - reported on the main thread
            failures.append(exc)

    threads = [threading.Thread(target=run) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=90)

    assert not failures, failures
    assert peak == 1


def test_numpy_values_cross_the_boundary_as_plain_json(tmp_path: Path) -> None:
    """The mesher's records carry numpy scalars; JSON does not.

    Importing the child entrypoint here is safe on purpose: its confinement is
    keyed on the harness's environment marker, so reading the module in the
    server does not confine the server.
    """

    import numpy as np

    from server.cadlink.intake import child_main

    result = tmp_path / "result.json"
    child_main._write_result(
        result,
        {
            "protocol": 1,
            "ok": True,
            "result": {"triangles": np.int64(7), "valid": np.bool_(True)},
        },
    )
    assert json.loads(result.read_text(encoding="utf-8"))["result"] == {
        "triangles": 7,
        "valid": True,
    }

    with pytest.raises(ValueError, match="Out of range float"):
        child_main._write_result(
            tmp_path / "nan.json", {"protocol": 1, "value": np.float64("nan")}
        )


@pytest.mark.skipif(os.name != "posix", reason="Windows gets this from KILL_ON_JOB_CLOSE")
def test_a_child_exits_when_its_parent_goes_away() -> None:
    """The child owns a fresh session, so nothing signals it when the parent dies.

    That is the price of having a clean process group to kill, and the watchdog
    is what pays it: an orphaned child still holding a STEP and a gigabyte of
    OCC is exactly the leak this boundary exists to prevent.
    """

    repo_root = Path(__file__).resolve().parents[2]
    # The grandchild's stdout goes to /dev/null, not to the inherited pipe:
    # otherwise this test waits on the very process it is trying to outlive.
    launcher = (
        "import subprocess, sys\n"
        "child = subprocess.Popen(\n"
        "    [sys.executable, '-s', '-B', '-c',\n"
        "     'import server.cadlink.intake.child_main as m; import time;"
        " m._watch_parent(); time.sleep(120)'],\n"
        "    start_new_session=True,\n"
        "    stdout=subprocess.DEVNULL,\n"
        "    stderr=subprocess.DEVNULL,\n"
        ")\n"
        "print(child.pid, flush=True)\n"
        # Outlive the child's first moments: the watchdog notices a *change* of
        # parent, so it has to observe the real one before it disappears. A
        # real server is long-lived, which is why this is a test artefact.
        "import time; time.sleep(3)\n"
    )
    launched = subprocess.run(
        [sys.executable, "-s", "-B", "-c", launcher],
        capture_output=True,
        text=True,
        env={
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(repo_root),
            "WG_ISOLATED_CAD_CHILD": "1",
        },
        check=True,
        timeout=60,
    )
    orphan = int(launched.stdout.strip())

    # The launcher has exited, so the watchdog's next poll sees a new ppid.
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        if not _pid_alive(orphan):
            break
        time.sleep(0.25)
    alive = _pid_alive(orphan)
    if alive:  # pragma: no cover - only on failure
        os.kill(orphan, 9)
    assert not alive, "the child outlived its parent"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
