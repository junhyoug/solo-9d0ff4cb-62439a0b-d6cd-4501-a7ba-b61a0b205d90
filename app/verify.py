"""核验进度跟踪：取块凭据、确认、待补扫清单与跨重启持久化。

语义（对应任务约定）：

* 每次 ``/v1/blocks/next`` 成功都会由路由层调用 :meth:`VerificationTracker.issue`
  生成一个**取块凭据**（receipt）。凭据只在**本次服务运行**内有效：
  保存在内存里，绝不写入状态文件；进程重启后旧凭据一律失效。
* 校验器对块内容校验通过后，凭 receipt 调 ``/v1/verify/confirm`` 确认。
  确认**可乱序、可重发**；同一块只记一次（幂等，重发返回
  ``already_confirmed=true`` 且不再触发落盘）。
* 查询进度时把**未确认**的块合并为连续区间（``pending_ranges``），
  即校验程序要的“待补扫清单”；已确认块也给出合并区间。
* 块只有**确认成功**才从清单里去掉：确认请求先把新状态**落盘**
  （原子写 + fsync），成功后才更新内存进度；落盘失败则抛
  :class:`ConfirmPersistError`，这次确认**不计入**进度。
* 落盘在 ``_persist_lock`` 下串行进行，但**不持有**状态锁 ``_lock``；
  因此一笔确认正在写盘（甚至被人为延迟）时，``issue`` / ``progress``
  以及 ``/v1/blocks/next`` 都不受影响。
* 设置 ``VERIFY_STATE_PATH`` 即启用持久化：容器/进程重启后，若状态文件
  里的镜像身份与当前镜像一致则恢复进度——身份只取 ``os.stat`` 元数据
  （路径、大小、inode、device、mtime/ctime），**无需重读镜像内容**。
  停服期间换成同路径、同大小的新文件时 inode/mtime/ctime 必然变化，
  身份不匹配，下次启动从空进度开始。
* 未设置 ``VERIFY_STATE_PATH`` 时退化为纯内存模式（进度不跨重启），
  进度查询会报告 ``persistence="disabled"``。

演示/测试插桩（与 ``app.gate`` 的闸门同一定位）：``set_demo_io`` 可给
每次落盘加人为延迟，或武装一次性的写入失败，用于在活体服务上确定性
复现“落盘期间仍能取块”和“写入失败不计入进度”。
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

SCHEMA_VERSION = 1


class UnknownReceiptError(KeyError):
    """Receipt token is unknown to this service run."""


class ConfirmPersistError(RuntimeError):
    """Persisting a confirmation (or reset) to the state file failed."""


def merge_ranges(indices: Iterable[int]) -> List[Dict[str, int]]:
    """Merge block indices into contiguous ``{start, end, length}`` ranges."""
    ranges: List[Dict[str, int]] = []
    for idx in sorted(indices):
        if ranges and idx == ranges[-1]["end"] + 1:
            ranges[-1]["end"] = idx
            ranges[-1]["length"] += 1
        else:
            ranges.append({"start": idx, "end": idx, "length": 1})
    return ranges


def _ranges_to_indices(ranges: Iterable[Any]) -> Set[int]:
    out: Set[int] = set()
    for item in ranges:
        start, end = int(item[0]), int(item[1])
        if end < start:
            continue
        out.update(range(start, end + 1))
    return out


def image_identity(backend: Any) -> Dict[str, Any]:
    """Identity of the mounted image, from ``os.stat`` metadata only.

    The image content is never re-read: a same-path, same-size replacement
    file still differs in inode / ctime / mtime, so progress is not
    carried over to a different image.
    """
    identity: Dict[str, Any] = {
        "backend": backend.__class__.__name__,
        "label": getattr(backend, "label", None),
        "block_size": getattr(backend, "block_size", None),
        "block_count": backend.block_count,
    }
    path = getattr(backend, "path", None)
    if path is not None:
        st = os.stat(path)
        identity.update(
            {
                "path": str(path),
                "size_bytes": st.st_size,
                "inode": st.st_ino,
                "device": st.st_dev,
                "mtime_ns": st.st_mtime_ns,
                "ctime_ns": st.st_ctime_ns,
            }
        )
    else:
        identity.update(
            {
                "path": None,
                "size_bytes": backend.block_count * backend.block_size,
            }
        )
    return identity


class VerificationTracker:
    """Tracks confirmed blocks for one image, with optional persistence."""

    def __init__(
        self,
        *,
        block_count: int,
        identity: Dict[str, Any],
        state_path: Optional[str] = None,
    ) -> None:
        if block_count < 1:
            raise ValueError("block_count must be >= 1")
        self.block_count = block_count
        self.identity = identity
        self.state_path = Path(state_path) if state_path else None

        self._lock = threading.Lock()  # guards in-memory state (short holds)
        # Serializes confirm/reset so the persist-then-apply sequence for one
        # confirmation cannot interleave with another.  Never held by issue().
        self._persist_lock = threading.Lock()

        self._run_id = uuid.uuid4().hex
        self._seq = 0
        self._tokens: Dict[str, int] = {}  # receipt -> block_index (this run only)
        self._confirmed: Set[int] = set()

        self.restored = False
        self.restore_note = "persistence disabled"
        self._persist_count = 0
        self._last_persist_error: Optional[str] = None
        self._last_persist_ms: Optional[float] = None

        # Demo/test instrumentation knobs (see set_demo_io).
        self._demo_delay_seconds = 0.0
        self._fail_next_write = False

        if self.state_path is not None:
            self._restore()

    @classmethod
    def for_backend(
        cls, backend: Any, state_path: Optional[str] = None
    ) -> "VerificationTracker":
        return cls(
            block_count=backend.block_count,
            identity=image_identity(backend),
            state_path=state_path,
        )

    # ------------------------------------------------------------------
    # receipts
    # ------------------------------------------------------------------

    def issue(self, block_index: int) -> str:
        """Mint a run-scoped fetch receipt for ``block_index``."""
        if not 0 <= block_index < self.block_count:
            raise ValueError(f"block {block_index} out of range 0..{self.block_count - 1}")
        with self._lock:
            self._seq += 1
            token = f"rcpt-{self._run_id[:8]}-{self._seq:06d}-{secrets.token_hex(4)}"
            self._tokens[token] = block_index
            return token

    # ------------------------------------------------------------------
    # confirm / reset
    # ------------------------------------------------------------------

    def confirm(self, receipt: str) -> Dict[str, Any]:
        """Confirm one fetched block as verified.

        Idempotent and order-free.  The new state is persisted *before* it
        is applied in memory; a persist failure raises
        :class:`ConfirmPersistError` and the confirmation is not counted.
        """
        if not isinstance(receipt, str) or not receipt:
            raise UnknownReceiptError("empty receipt")
        with self._persist_lock:
            with self._lock:
                block = self._tokens.get(receipt)
                if block is None:
                    raise UnknownReceiptError(receipt)
                if block in self._confirmed:
                    already = True
                    new_set: Optional[Set[int]] = None
                else:
                    already = False
                    new_set = set(self._confirmed)
                    new_set.add(block)
            if already:
                # Same block recorded once: a resend needs no disk write.
                return self._confirm_result(receipt, block, already=True)

            started = time.perf_counter()
            try:
                self._persist(new_set)  # slow path: state lock NOT held
            except OSError as exc:
                with self._lock:
                    self._last_persist_error = str(exc)
                raise ConfirmPersistError(
                    f"persisting confirmation of block {block} failed: {exc}"
                ) from exc
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            with self._lock:
                self._confirmed = new_set
                self._persist_count += 1
                self._last_persist_ms = round(elapsed_ms, 3)
                self._last_persist_error = None
            return self._confirm_result(receipt, block, already=False)

    def reset(self) -> Dict[str, Any]:
        """Clear all confirmed blocks (and persist the empty state)."""
        with self._persist_lock:
            try:
                self._persist(set())
            except OSError as exc:
                with self._lock:
                    self._last_persist_error = str(exc)
                raise ConfirmPersistError(
                    f"persisting verify reset failed: {exc}"
                ) from exc
            with self._lock:
                self._confirmed = set()
                self._persist_count += 1
                self._last_persist_error = None
        return self.progress()

    def _confirm_result(self, receipt: str, block: int, *, already: bool) -> Dict[str, Any]:
        progress = self.progress()
        return {
            "confirmed": True,
            "already_confirmed": already,
            "counted": True,
            "block_index": block,
            "receipt": receipt,
            "persisted": self.state_path is not None,
            "confirmed_count": progress["confirmed_count"],
            "pending_count": progress["pending_count"],
            "pending_ranges": progress["pending_ranges"],
        }

    # ------------------------------------------------------------------
    # progress / pending (re-scan) list
    # ------------------------------------------------------------------

    def progress(self) -> Dict[str, Any]:
        with self._lock:
            confirmed = set(self._confirmed)
            receipts_issued = self._seq
            outstanding = len(self._tokens) - len(
                {b for b in self._tokens.values() if b in confirmed}
            )
            demo = {
                "delay_ms": int(self._demo_delay_seconds * 1000),
                "fail_next_armed": self._fail_next_write,
            }
            last_error = self._last_persist_error
            last_ms = self._last_persist_ms
            persist_count = self._persist_count
        pending = set(range(self.block_count)) - confirmed
        percent = (
            round(100.0 * len(confirmed) / self.block_count, 2)
            if self.block_count
            else 100.0
        )
        return {
            "block_count": self.block_count,
            "confirmed_count": len(confirmed),
            "pending_count": len(pending),
            "percent": percent,
            "confirmed_ranges": merge_ranges(confirmed),
            "pending_ranges": merge_ranges(pending),
            "run_id": self._run_id,
            "receipts_issued": receipts_issued,
            "receipts_outstanding": max(0, outstanding),
            "persistence": "enabled" if self.state_path is not None else "disabled",
            "state_path": str(self.state_path) if self.state_path else None,
            "restored": self.restored,
            "restore_note": self.restore_note,
            "persist_writes": persist_count,
            "last_persist_ms": last_ms,
            "last_persist_error": last_error,
            "image_identity": self.identity,
            "demo_io": demo,
        }

    # ------------------------------------------------------------------
    # demo / test instrumentation
    # ------------------------------------------------------------------

    def set_demo_io(
        self,
        *,
        delay_ms: Optional[int] = None,
        fail_next: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Set demo knobs: artificial persist delay / one-shot write failure."""
        with self._lock:
            if delay_ms is not None:
                self._demo_delay_seconds = max(0, delay_ms) / 1000.0
            if fail_next is not None:
                self._fail_next_write = bool(fail_next)
            return {
                "persistence": "enabled" if self.state_path is not None else "disabled",
                "delay_ms": int(self._demo_delay_seconds * 1000),
                "fail_next_armed": self._fail_next_write,
                "note": "fail_next 只影响下一次落盘；delay 作用于每次落盘。"
                "确认落盘期间 /v1/blocks/next 不受影响。",
            }

    # ------------------------------------------------------------------
    # persistence internals
    # ------------------------------------------------------------------

    def _persist(self, confirmed: Set[int]) -> None:
        """Atomically write the state file (tmp file + rename + fsync)."""
        if self.state_path is None:
            return  # in-memory mode: nothing to persist
        with self._lock:
            delay = self._demo_delay_seconds
            fail = self._fail_next_write
            if fail:
                self._fail_next_write = False  # one-shot
        if delay > 0:
            time.sleep(delay)  # demo: slow disk while confirm is in flight
        if fail:
            raise OSError("injected verify persist failure (demo hook)")

        payload = {
            "version": SCHEMA_VERSION,
            "saved_at": round(time.time(), 3),
            "run_id": self._run_id,
            "image": self.identity,
            "block_count": self.block_count,
            "confirmed_ranges": [
                [r["start"], r["end"]] for r in merge_ranges(confirmed)
            ],
        }
        text = json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True)
        path = self.state_path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        # fsync the directory so the rename itself survives a crash.
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def _restore(self) -> None:
        """Load persisted progress if it belongs to the current image."""
        path = self.state_path
        assert path is not None
        if not path.is_file():
            self.restored = False
            self.restore_note = "no state file yet; starting empty"
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self.restored = False
            self.restore_note = f"state file unreadable ({exc}); starting empty"
            return
        if not isinstance(payload, dict) or payload.get("version") != SCHEMA_VERSION:
            self.restored = False
            self.restore_note = "unsupported state schema; starting empty"
            return
        if (
            payload.get("image") != self.identity
            or payload.get("block_count") != self.block_count
        ):
            # Same path (and even same size) is not enough: inode/ctime/mtime
            # changed -> a different image file -> start from empty progress.
            self.restored = False
            self.restore_note = "image identity changed; starting empty"
            return
        confirmed = {
            i
            for i in _ranges_to_indices(payload.get("confirmed_ranges", []))
            if 0 <= i < self.block_count
        }
        with self._lock:
            self._confirmed = confirmed
        self.restored = True
        self.restore_note = (
            f"restored {len(confirmed)} confirmed block(s) from {path}"
        )
