from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime
import json
from pathlib import Path
import threading
from typing import Any

import pytest

from server.jobs.events import CLOSE_TOO_LARGE, CLOSE_UNSUPPORTED_VERSION, JobsProtocol
from server.jobs.runtime import JobRuntime
from server.jobs.store import JobStore


class FakeTransport:
    def __init__(self) -> None:
        self.incoming: asyncio.Queue[str | bytes | Mapping[str, Any] | None] = asyncio.Queue()
        self.json: list[dict[str, Any]] = []
        self.closes: list[int] = []

    async def receive(self) -> str | bytes | Mapping[str, Any] | None:
        return await self.incoming.get()

    async def send_json(self, message: Mapping[str, Any]) -> None:
        self.json.append(dict(message))

    async def close(self, code: int) -> None:
        self.closes.append(code)


def _job(job_id: str) -> dict[str, Any]:
    now = datetime.now().isoformat()
    return {
        "id": job_id,
        "status": "queued",
        "created_at": now,
        "updated_at": now,
        "queued_at": now,
        "progress": 0.0,
        "stage": "queued",
        "config_json": {"design": {"formula": "OSSE"}},
        "config_summary_json": {"formula_type": "OSSE"},
        "task_metadata": {},
    }


async def _wait_until(predicate, timeout: float = 2.0) -> None:
    async def loop() -> None:
        while not predicate():
            await asyncio.sleep(0.002)

    await asyncio.wait_for(loop(), timeout)


def test_protocol_sends_hello_then_snapshot_and_live_persisted_event(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = JobStore(tmp_path / "jobs.db")
        store.initialize()
        record = _job("one")
        record["parent_job_id"] = "parent"
        store.create_job(record, initial_event=("queued", {}))
        runtime = JobRuntime(store)
        runtime._started = True  # isolate protocol behavior from scheduler recovery
        transport = FakeTransport()
        protocol = JobsProtocol(runtime, epoch=17, heartbeat_seconds=1)
        task = asyncio.create_task(protocol.run(transport))
        await _wait_until(lambda: len(transport.json) >= 2)
        assert [message["kind"] for message in transport.json[:2]] == ["hello", "snapshot"]
        assert transport.json[1]["cursor"] == 1
        item = transport.json[1]["jobs"][0]
        assert item["id"] == "one"
        assert item["run_number"] == 1
        assert item["parent_job_id"] == "parent"

        _, event = store.update_job_with_event(
            "one", {"progress": 0.5}, "progress", {"progress": 0.5}
        )
        runtime.events.publish(event)
        await _wait_until(lambda: len(transport.json) >= 3)
        assert transport.json[2]["cursor"] == 2
        assert transport.json[2]["epoch"] == 17
        await transport.incoming.put(None)
        await task

    asyncio.run(scenario())


def test_protocol_sends_ephemeral_partial_snapshot_then_live_delta(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = JobStore(tmp_path / "jobs.db")
        store.initialize()
        store.create_job(_job("live"), initial_event=("queued", {}))
        runtime = JobRuntime(store)
        runtime._started = True
        runtime._partial_results["live"] = {
            "revision": 1,
            "result": {"frequencies": [200.0]},
        }
        transport = FakeTransport()
        protocol = JobsProtocol(runtime, epoch=23, heartbeat_seconds=1)
        task = asyncio.create_task(protocol.run(transport))
        await _wait_until(lambda: len(transport.json) >= 3)

        assert [message["kind"] for message in transport.json[:3]] == [
            "hello", "snapshot", "partialResult"
        ]
        assert transport.json[2] == {
            "v": 1,
            "kind": "partialResult",
            "jobId": "live",
            "revision": 1,
            "snapshot": True,
            "result": {"frequencies": [200.0]},
            "epoch": 23,
        }

        runtime.events.publish(
            {
                "v": 1,
                "kind": "partialResult",
                "jobId": "live",
                "revision": 2,
                "snapshot": False,
                "result": {"frequencies": [400.0]},
            }
        )
        await _wait_until(lambda: len(transport.json) >= 4)
        assert transport.json[3]["kind"] == "partialResult"
        assert transport.json[3]["revision"] == 2
        assert "cursor" not in transport.json[3]
        await transport.incoming.put(None)
        await task

    asyncio.run(scenario())


def test_protocol_builds_snapshot_off_the_event_loop(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = JobStore(tmp_path / "jobs.db")
        store.initialize()
        runtime = JobRuntime(store)
        runtime._started = True
        caller_thread = threading.get_ident()
        observed_threads: list[int] = []
        original = runtime.snapshot

        def observed() -> dict[str, Any]:
            observed_threads.append(threading.get_ident())
            return original()

        runtime.snapshot = observed  # type: ignore[method-assign]
        transport = FakeTransport()
        protocol = JobsProtocol(runtime, epoch=18, heartbeat_seconds=1)
        task = asyncio.create_task(protocol.run(transport))
        await _wait_until(lambda: len(transport.json) >= 2)
        await transport.incoming.put(None)
        await task
        assert observed_threads and observed_threads[0] != caller_thread

    asyncio.run(scenario())


def test_resume_replays_retained_events_or_returns_fresh_snapshot(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = JobStore(tmp_path / "jobs.db", event_retention=2)
        store.initialize()
        store.create_job(_job("resume"), initial_event=("queued", {}))
        for progress in (0.1, 0.2, 0.3):
            store.update_job_with_event(
                "resume", {"progress": progress}, "progress", {"progress": progress}
            )
        runtime = JobRuntime(store)
        runtime._started = True
        protocol = JobsProtocol(runtime, epoch=3)

        def resume(cursor: int) -> dict[str, Any]:
            return {"v": 1, "kind": "resume", "epoch": 3, "cursor": cursor}

        retained = FakeTransport()
        assert await protocol._handle_message(retained, resume(2)) == (True, 4)
        assert [message["kind"] for message in retained.json] == ["event", "event"]
        assert [message["cursor"] for message in retained.json] == [3, 4]
        assert [message["epoch"] for message in retained.json] == [3, 3]

        # Event 2 is no longer retained, so a replay from 1 would have a hole.
        stale = FakeTransport()
        assert await protocol._handle_message(stale, resume(1)) == (True, 4)
        [snapshot] = stale.json
        assert snapshot["kind"] == "snapshot"
        assert snapshot["cursor"] == 4
        assert snapshot["epoch"] == 3
        assert [(job["id"], job["progress"]) for job in snapshot["jobs"]] == [("resume", 0.3)]
        assert retained.closes == stale.closes == []

    asyncio.run(scenario())


def test_an_event_already_replayed_is_not_delivered_again_live(tmp_path: Path) -> None:
    """A resume can overtake the publish of an event that is already stored."""

    async def scenario() -> None:
        store = JobStore(tmp_path / "jobs.db")
        store.initialize()
        store.create_job(_job("one"), initial_event=("queued", {}))
        runtime = JobRuntime(store)
        runtime._started = True
        transport = FakeTransport()
        protocol = JobsProtocol(runtime, epoch=11, heartbeat_seconds=30)
        task = asyncio.create_task(protocol.run(transport))
        try:
            await _wait_until(lambda: len(transport.json) >= 2)
            assert transport.json[1]["cursor"] == 1

            _, replayed = store.update_job_with_event("one", {"progress": 0.5}, "progress", {})
            await transport.incoming.put({"v": 1, "kind": "resume", "epoch": 11, "cursor": 1})
            await _wait_until(lambda: len(transport.json) >= 3)

            notice = {"v": 1, "kind": "cadAddinStatusChanged"}
            _, newer = store.update_job_with_event("one", {"progress": 0.6}, "progress", {})
            for event in (replayed, notice, newer):
                runtime.events.publish(event)
            await _wait_until(lambda: transport.json[-1].get("cursor") == 3)
            assert [(m["kind"], m.get("cursor")) for m in transport.json[2:]] == [
                ("event", 2), ("cadAddinStatusChanged", None), ("event", 3),
            ]
        finally:
            await transport.incoming.put(None)
            await task

    asyncio.run(scenario())


@pytest.mark.parametrize("encode", [str, str.encode], ids=["text", "bytes"])
def test_the_frame_limit_counts_utf8_bytes(encode, tmp_path: Path) -> None:
    """A frame of exactly the limit is served; one byte more closes the socket."""

    def frame(note: str) -> str:
        return json.dumps(
            {"v": 1, "kind": "resume", "epoch": 7, "cursor": 0, "note": note}, ensure_ascii=False
        )

    async def scenario() -> None:
        store = JobStore(tmp_path / "jobs.db")
        store.initialize()
        store.create_job(_job("one"), initial_event=("queued", {}))
        runtime = JobRuntime(store)
        runtime._started = True
        text = frame("höger µ 日本 🎺")
        limit = len(text.encode("utf-8"))
        assert limit > len(text) + 1  # characters and bytes give different answers
        protocol = JobsProtocol(runtime, epoch=7, max_message_bytes=limit)

        served = FakeTransport()
        assert await protocol._handle_message(served, encode(text)) == (True, 1)
        assert [message["cursor"] for message in served.json] == [1]
        assert served.closes == []

        refused = FakeTransport()
        assert await protocol._handle_message(refused, encode(frame("höger µ 日本 🎺x"))) == (False, None)
        assert refused.closes == [CLOSE_TOO_LARGE]
        assert refused.json == []

    asyncio.run(scenario())


def test_invalid_utf8_closes_4400(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = JobStore(tmp_path / "jobs.db")
        store.initialize()
        runtime = JobRuntime(store)
        runtime._started = True
        transport = FakeTransport()
        frame = b'{"v":1,"kind":"resume","epoch":7,"cursor":0,"note":"\xff"}'
        assert await JobsProtocol(runtime, epoch=7)._handle_message(transport, frame) == (False, None)
        assert transport.closes == [CLOSE_UNSUPPORTED_VERSION]
        assert transport.json == []

    asyncio.run(scenario())


def test_unknown_protocol_major_closes_4400(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = JobStore(tmp_path / "jobs.db")
        store.initialize()
        runtime = JobRuntime(store)
        runtime._started = True
        transport = FakeTransport()
        protocol = JobsProtocol(runtime, epoch=9, heartbeat_seconds=1)
        task = asyncio.create_task(protocol.run(transport))
        await _wait_until(lambda: len(transport.json) == 2)
        await transport.incoming.put({"v": 2, "kind": "resume", "epoch": 9, "cursor": 0})
        await task
        assert transport.closes == [CLOSE_UNSUPPORTED_VERSION]

    asyncio.run(scenario())


def test_log_event_chunks_are_bounded(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = JobStore(tmp_path / "jobs.db")
        store.initialize()
        store.create_job(_job("log"))
        runtime = JobRuntime(store)
        runtime._started = True
        await runtime._append_log("log", "x" * 10_000)
        await runtime._flush_runtime_update("log")
        replay = store.replay_events(0)
        assert replay[-1]["type"] == "log"
        assert len(replay[-1]["payload"]["chunk"]) == 2000
        assert replay[-1]["payload"]["lines"] == [replay[-1]["payload"]["chunk"]]
        assert len((store.get_job_row("log")["task_metadata"])["log_tail"][0]) == 2000

    asyncio.run(scenario())


def test_protocol_forwards_every_cursorless_cad_notice_and_keeps_the_connection(
    tmp_path: Path,
) -> None:
    """CAD notices are ephemeral on this channel: none carries a jobs cursor.

    Each is stored before it is published, or has its own HTTP recovery, so the
    jobs cursor is not involved. The last three used to raise ``KeyError: 'cursor'`` in the handler, which closed
    the page's jobs connection and lost whatever was queued behind it.
    """

    notices = [
        {"v": 1, "kind": "cadOperation", "operation": {"operationId": "cmd-1", "stage": "ready"}},
        {"v": 1, "kind": "cadViewportReady", "ingestId": "wgi_1"},
        {"v": 1, "kind": "cadDeliveryStatus", "status": {"consumer": "running"}},
        {"v": 1, "kind": "cadAddinStatusChanged"},
        {"v": 1, "kind": "cadInboxRefusal", "refusal": {"code": "x", "message": "no"}},
    ]

    async def scenario() -> None:
        store = JobStore(tmp_path / "jobs.db")
        store.initialize()
        runtime = JobRuntime(store)
        runtime._started = True
        transport = FakeTransport()
        protocol = JobsProtocol(runtime, epoch=7, heartbeat_seconds=1)
        task = asyncio.create_task(protocol.run(transport))
        await _wait_until(lambda: len(transport.json) >= 2)

        for notice in notices:
            runtime.events.publish(notice)
        event = store.create_job(_job("job-after"), initial_event=("queued", {}))
        assert event is not None
        runtime.events.publish(event)
        await _wait_until(lambda: len(transport.json) >= 8)

        assert not task.done()
        assert transport.json[2:7] == [{**notice, "epoch": 7} for notice in notices]
        assert transport.json[7]["kind"] == "event"
        assert transport.json[7]["jobId"] == "job-after"
        await transport.incoming.put(None)
        await task

    asyncio.run(scenario())
