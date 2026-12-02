"""Verification progress API tests: receipts, idempotent confirms,
pending-range merging, persist failure semantics, slow-persist liveness,
restart restore and same-path image replacement."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.blocks import BLOCK_SIZE, FileSource, InstrumentedBackend, block_pattern
from app.engine import PrefetchEngine
from app.main import create_app
from app.verify import VerificationTracker


@pytest.fixture
def client():
    app = create_app()  # in-memory pattern backend, persistence disabled
    with TestClient(app) as c:
        yield c


def _write_image(path: Path, block_count: int = 8, fill_offset: int = 0) -> None:
    """Write a deterministic test image (optionally with different bytes)."""
    with path.open("wb") as fh:
        for index in range(block_count):
            data = bytearray(block_pattern(index, BLOCK_SIZE))
            if fill_offset:
                data[-1] = (data[-1] + fill_offset) % 256
            fh.write(bytes(data))


def _make_file_stack(image: Path, state: Path):
    backend = InstrumentedBackend(FileSource(image))
    engine = PrefetchEngine(backend)
    tracker = VerificationTracker.for_backend(backend, str(state))
    app = create_app(engine=engine, verify_tracker=tracker)
    return app


# ----------------------------------------------------------------------
# receipts + confirm basics
# ----------------------------------------------------------------------


def test_next_attaches_receipt_and_confirm_updates_progress(client):
    assert client.post("/v1/verify/reset").status_code == 200
    client.post("/v1/reset")

    r0 = client.post("/v1/blocks/next").json()
    assert r0["block_index"] == 0
    assert isinstance(r0["receipt"], str) and r0["receipt"].startswith("rcpt-")

    before = client.get("/v1/verify/progress").json()
    assert before["confirmed_count"] == 0
    assert before["pending_ranges"] == [{"start": 0, "end": 31, "length": 32}]

    ok = client.post("/v1/verify/confirm", json={"receipt": r0["receipt"]})
    assert ok.status_code == 200
    body = ok.json()
    assert body["confirmed"] is True
    assert body["already_confirmed"] is False
    assert body["block_index"] == 0

    after = client.get("/v1/verify/progress").json()
    assert after["confirmed_count"] == 1
    assert after["confirmed_ranges"] == [{"start": 0, "end": 0, "length": 1}]
    assert after["pending_ranges"] == [{"start": 1, "end": 31, "length": 31}]


def test_confirm_out_of_order_and_resend_counts_block_once(client):
    client.post("/v1/verify/reset")
    client.post("/v1/reset")
    receipts = []
    for _ in range(3):  # blocks 0, 1, 2
        receipts.append(client.post("/v1/blocks/next").json()["receipt"])

    # Out of order: block 2, then block 0.
    r2 = client.post("/v1/verify/confirm", json={"receipt": receipts[2]}).json()
    assert r2["block_index"] == 2
    r0 = client.post("/v1/verify/confirm", json={"receipt": receipts[0]}).json()
    assert r0["block_index"] == 0

    # Resend of the same receipt: idempotent, still counted once.
    again = client.post("/v1/verify/confirm", json={"receipt": receipts[2]}).json()
    assert again["already_confirmed"] is True
    assert again["block_index"] == 2

    progress = client.get("/v1/verify/progress").json()
    assert progress["confirmed_count"] == 2
    assert progress["confirmed_ranges"] == [
        {"start": 0, "end": 0, "length": 1},
        {"start": 2, "end": 2, "length": 1},
    ]
    # Block 1 (fetched but not confirmed) stays on the re-scan list.
    assert {"start": 1, "end": 1, "length": 1} in progress["pending_ranges"]


def test_unknown_or_foreign_receipt_rejected(client):
    bad = client.post("/v1/verify/confirm", json={"receipt": "rcpt-deadbeef-000001-00"})
    assert bad.status_code == 404
    assert bad.json()["detail"]["code"] == "UNKNOWN_RECEIPT"
    empty = client.post("/v1/verify/confirm", json={"receipt": ""})
    assert empty.status_code == 422


def test_pending_ranges_merge_contiguous_unconfirmed_blocks(client):
    client.post("/v1/verify/reset")
    client.post("/v1/reset")
    receipts = [client.post("/v1/blocks/next").json()["receipt"] for _ in range(6)]
    # Confirm 1, 2 and 4 -> pending starts with [0,0] and [3,3] then [5,31].
    for i in (1, 2, 4):
        client.post("/v1/verify/confirm", json={"receipt": receipts[i]})
    progress = client.get("/v1/verify/progress").json()
    assert progress["confirmed_ranges"] == [
        {"start": 1, "end": 2, "length": 2},
        {"start": 4, "end": 4, "length": 1},
    ]
    assert progress["pending_ranges"] == [
        {"start": 0, "end": 0, "length": 1},
        {"start": 3, "end": 3, "length": 1},
        {"start": 5, "end": 31, "length": 27},
    ]


def test_seek_rescan_of_failed_block_uses_new_receipt(client):
    """跳读补扫：块校验失败 -> seek 回去重取 -> 用新凭据确认后移出清单。"""
    client.post("/v1/verify/reset")
    client.post("/v1/reset")
    receipts = [client.post("/v1/blocks/next").json()["receipt"] for _ in range(3)]
    # Blocks 0 and 2 pass verification; block 1 "fails" (never confirmed).
    client.post("/v1/verify/confirm", json={"receipt": receipts[0]})
    client.post("/v1/verify/confirm", json={"receipt": receipts[2]})
    progress = client.get("/v1/verify/progress").json()
    assert {"start": 1, "end": 1, "length": 1} in progress["pending_ranges"]

    # Re-scan: seek back to block 1 and fetch it again.
    client.post("/v1/seek", json={"block": 1})
    r1 = client.post("/v1/blocks/next").json()
    assert r1["block_index"] == 1
    assert r1["receipt"] != receipts[1]  # fresh receipt for the re-fetched block

    ok = client.post("/v1/verify/confirm", json={"receipt": r1["receipt"]}).json()
    assert ok["block_index"] == 1
    progress = client.get("/v1/verify/progress").json()
    assert progress["confirmed_count"] == 3
    assert {"start": 1, "end": 1, "length": 1} not in progress["pending_ranges"]
    assert progress["pending_ranges"] == [{"start": 3, "end": 31, "length": 29}]


# ----------------------------------------------------------------------
# persist failure semantics
# ----------------------------------------------------------------------


def test_persist_failure_returns_500_and_confirmation_not_counted(tmp_path):
    image = tmp_path / "disk.img"
    state = tmp_path / "state" / "verify.json"
    _write_image(image)
    app = _make_file_stack(image, state)
    with TestClient(app) as c:
        assert c.get("/v1/verify/progress").json()["persistence"] == "enabled"

        receipt = c.post("/v1/blocks/next").json()["receipt"]

        armed = c.post("/v1/control/verify-io", json={"fail_next": True}).json()
        assert armed["fail_next_armed"] is True

        failed = c.post("/v1/verify/confirm", json={"receipt": receipt})
        assert failed.status_code == 500
        detail = failed.json()["detail"]
        assert detail["code"] == "VERIFY_PERSIST_FAILED"
        assert detail["counted"] is False

        # Not counted: block 0 is still on the pending list.
        progress = c.get("/v1/verify/progress").json()
        assert progress["confirmed_count"] == 0
        assert progress["pending_ranges"] == [{"start": 0, "end": 7, "length": 8}]
        assert progress["last_persist_error"]
        # Nothing was written to disk either.
        assert not state.exists()

        # The one-shot failure disarmed itself; the receipt is still valid.
        retry = c.post("/v1/verify/confirm", json={"receipt": receipt})
        assert retry.status_code == 200
        assert retry.json()["confirmed"] is True
        progress = c.get("/v1/verify/progress").json()
        assert progress["confirmed_count"] == 1
        assert state.exists()


def test_slow_persist_does_not_block_next_block(tmp_path):
    """等确认落盘时仍能取块：落盘被延迟时 next 立即返回。"""
    image = tmp_path / "disk.img"
    state = tmp_path / "verify.json"
    _write_image(image)
    app = _make_file_stack(image, state)
    with TestClient(app) as c:
        receipt = c.post("/v1/blocks/next").json()["receipt"]
        c.post("/v1/control/verify-io", json={"delay_ms": 900})

        outcome: dict = {}

        def do_confirm():
            resp = c.post("/v1/verify/confirm", json={"receipt": receipt})
            outcome["status"] = resp.status_code

        worker = threading.Thread(target=do_confirm)
        started = time.monotonic()
        worker.start()
        time.sleep(0.1)  # let the confirm reach its slow persist

        r = c.post("/v1/blocks/next")
        next_elapsed = time.monotonic() - started
        assert r.status_code == 200
        assert r.json()["block_index"] == 1
        assert next_elapsed < 0.8, f"next blocked behind persist: {next_elapsed:.3f}s"

        worker.join(timeout=5)
        assert not worker.is_alive()
        assert outcome["status"] == 200
        # The delayed persist did land eventually.
        assert c.get("/v1/verify/progress").json()["confirmed_count"] == 1
        c.post("/v1/control/verify-io", json={"delay_ms": 0})


# ----------------------------------------------------------------------
# persistence across restarts / image replacement
# ----------------------------------------------------------------------


def test_restart_restores_progress_and_invalidates_old_receipts(tmp_path):
    image = tmp_path / "disk.img"
    state = tmp_path / "verify.json"
    _write_image(image)

    app1 = _make_file_stack(image, state)
    with TestClient(app1) as c1:
        receipts = [c1.post("/v1/blocks/next").json()["receipt"] for _ in range(3)]
        c1.post("/v1/verify/confirm", json={"receipt": receipts[0]})
        c1.post("/v1/verify/confirm", json={"receipt": receipts[2]})
        assert c1.get("/v1/verify/progress").json()["confirmed_count"] == 2

    # "Restart": brand-new engine/backend/tracker on the same image + state.
    app2 = _make_file_stack(image, state)
    with TestClient(app2) as c2:
        progress = c2.get("/v1/verify/progress").json()
        assert progress["restored"] is True
        assert progress["confirmed_count"] == 2
        assert progress["confirmed_ranges"] == [
            {"start": 0, "end": 0, "length": 1},
            {"start": 2, "end": 2, "length": 1},
        ]
        # Receipts are run-scoped: the old ones are gone with the process.
        stale = c2.post("/v1/verify/confirm", json={"receipt": receipts[0]})
        assert stale.status_code == 404
        # New fetches get fresh receipts; confirming a restored block is a
        # no-op (already confirmed, still counted once).
        r = c2.post("/v1/blocks/next").json()
        dup = c2.post("/v1/verify/confirm", json={"receipt": r["receipt"]}).json()
        assert dup["block_index"] == 0
        assert dup["already_confirmed"] is True
        assert c2.get("/v1/verify/progress").json()["confirmed_count"] == 2


def test_same_path_same_size_replacement_image_starts_empty(tmp_path):
    image = tmp_path / "disk.img"
    state = tmp_path / "verify.json"
    _write_image(image, fill_offset=0)

    app1 = _make_file_stack(image, state)
    with TestClient(app1) as c1:
        receipt = c1.post("/v1/blocks/next").json()["receipt"]
        c1.post("/v1/verify/confirm", json={"receipt": receipt})
        assert c1.get("/v1/verify/progress").json()["confirmed_count"] == 1

    # Replace the image while "stopped": same path, same size, new file.
    replacement = tmp_path / "replacement.img"
    _write_image(replacement, fill_offset=7)
    assert replacement.stat().st_size == image.stat().st_size
    replacement.replace(image)

    app2 = _make_file_stack(image, state)
    with TestClient(app2) as c2:
        progress = c2.get("/v1/verify/progress").json()
        assert progress["restored"] is False
        assert "identity" in progress["restore_note"]
        assert progress["confirmed_count"] == 0
        assert progress["pending_ranges"] == [{"start": 0, "end": 7, "length": 8}]


def test_verify_reset_clears_progress_and_persists_empty_state(tmp_path):
    image = tmp_path / "disk.img"
    state = tmp_path / "verify.json"
    _write_image(image)
    app1 = _make_file_stack(image, state)
    with TestClient(app1) as c1:
        receipt = c1.post("/v1/blocks/next").json()["receipt"]
        c1.post("/v1/verify/confirm", json={"receipt": receipt})
        cleared = c1.post("/v1/verify/reset").json()
        assert cleared["confirmed_count"] == 0
        assert cleared["pending_count"] == 8

    app2 = _make_file_stack(image, state)
    with TestClient(app2) as c2:
        progress = c2.get("/v1/verify/progress").json()
        assert progress["restored"] is True
        assert progress["confirmed_count"] == 0


def test_persistence_disabled_without_state_path(client):
    progress = client.get("/v1/verify/progress").json()
    assert progress["persistence"] == "disabled"
    assert progress["state_path"] is None
    receipt = client.post("/v1/blocks/next").json()["receipt"]
    ok = client.post("/v1/verify/confirm", json={"receipt": receipt}).json()
    assert ok["persisted"] is False
    assert client.get("/v1/verify/progress").json()["confirmed_count"] == 1


def test_session_reset_keeps_verify_progress_and_receipts(client):
    client.post("/v1/verify/reset")
    client.post("/v1/reset")
    receipt = client.post("/v1/blocks/next").json()["receipt"]
    client.post("/v1/reset")  # engine session reset is not a service restart
    ok = client.post("/v1/verify/confirm", json={"receipt": receipt})
    assert ok.status_code == 200
    assert client.get("/v1/verify/progress").json()["confirmed_count"] == 1
