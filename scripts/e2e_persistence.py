#!/usr/bin/env python3
"""Restart / image-replacement persistence E2E for the verify-progress API.

The script manages its own uvicorn processes against a temporary image and
state file (no Docker required; the compose service behaves identically):

  1. run A: fetch blocks, confirm out of order + one resend -> stop
  2. run B (same image, same state file): progress restored WITHOUT any
     block re-read; receipts from run A are rejected (run-scoped)
  3. while stopped, replace the image with a same-path, same-size new file
  4. run C: identity mismatch -> progress starts empty; new confirms persist

Usage:
    python scripts/e2e_persistence.py [PORT]        # default port 8765
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.blocks import BLOCK_SIZE, block_pattern  # noqa: E402

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
BASE = f"http://127.0.0.1:{PORT}"
BLOCKS = 32

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(condition), detail))
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not condition:
        raise AssertionError(f"check failed: {name} {detail}")


def write_image(path: Path, fill_offset: int = 0) -> None:
    with path.open("wb") as fh:
        for index in range(BLOCKS):
            data = bytearray(block_pattern(index, BLOCK_SIZE))
            if fill_offset:
                data[-1] = (data[-1] + fill_offset) % 256
            fh.write(bytes(data))


class Server:
    """One uvicorn run against the temp image + state file."""

    def __init__(self, image: Path, state: Path, log: Path):
        env = dict(os.environ)
        env["IMAGE_PATH"] = str(image)
        env["VERIFY_STATE_PATH"] = str(state)
        self._logfh = log.open("ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app",
             "--host", "127.0.0.1", "--port", str(PORT)],
            cwd=str(ROOT), env=env,
            stdout=self._logfh, stderr=subprocess.STDOUT,
        )

    def wait_ready(self, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"server exited early rc={self.proc.returncode}")
            try:
                if httpx.get(f"{BASE}/healthz", timeout=1.0).status_code == 200:
                    return
            except httpx.TransportError:
                pass
            time.sleep(0.2)
        raise TimeoutError("server did not become ready")

    def stop(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        self._logfh.close()

    def __enter__(self) -> "Server":
        self.wait_ready()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="verify-persist-"))
    image = tmp / "disk.img"
    state = tmp / "state" / "verify-progress.json"
    write_image(image)
    print(f"=== verify persistence E2E against {BASE} ===")
    print(f"  tmp dir: {tmp}  image: {image.stat().st_size} bytes ({BLOCKS} blocks)")

    # ------------------------------------------------------------ run A
    print("\n--- 运行 A：取块 + 乱序确认 + 重发，然后停服 ---")
    with Server(image, state, tmp / "runA.log"):
        with httpx.Client(base_url=BASE, timeout=10.0) as cli:
            cli.post("/v1/verify/reset")
            receipts = {}
            for _ in range(3):
                r = cli.post("/v1/blocks/next").json()
                receipts[r["block_index"]] = r["receipt"]
            cli.post("/v1/verify/confirm", json={"receipt": receipts[2]})  # 乱序
            cli.post("/v1/verify/confirm", json={"receipt": receipts[0]})
            again = cli.post("/v1/verify/confirm", json={"receipt": receipts[0]}).json()
            check("run A: resend idempotent", again["already_confirmed"] is True)
            prog = cli.get("/v1/verify/progress").json()
            check("run A: confirmed {0,2}", prog["confirmed_count"] == 2,
                  str(prog["confirmed_ranges"]))
            check("run A: persistence enabled", prog["persistence"] == "enabled")
            old_receipt = receipts[0]
    check("state file written", state.is_file())
    saved = json.loads(state.read_text(encoding="utf-8"))
    print(f"  state file: {json.dumps(saved, ensure_ascii=False)[:220]}…")
    check("state file records confirmed ranges",
          saved["confirmed_ranges"] == [[0, 0], [2, 2]], str(saved["confirmed_ranges"]))

    # ------------------------------------------------------------ run B
    print("\n--- 运行 B：同一镜像同一状态文件重启 -> 恢复进度，旧凭据失效 ---")
    with Server(image, state, tmp / "runB.log"):
        with httpx.Client(base_url=BASE, timeout=10.0) as cli:
            prog = cli.get("/v1/verify/progress").json()
            print(f"  restored progress: confirmed={prog['confirmed_count']} "
              f"ranges={prog['confirmed_ranges']} note={prog['restore_note']}")
            check("run B: progress restored", prog["restored"] is True)
            check("run B: confirmed {0,2} restored", prog["confirmed_count"] == 2)
            check("run B: pending list resumes at block 1",
                  prog["pending_ranges"][0] == {"start": 1, "end": 1, "length": 1})
            reads = cli.get("/v1/status").json()["counters"]["disk_reads"]
            check("run B: restore needed NO image re-read (disk_reads=0)", reads == 0,
                  f"disk_reads={reads}")
            stale = cli.post("/v1/verify/confirm", json={"receipt": old_receipt})
            check("run B: receipt from run A rejected (run-scoped)",
                  stale.status_code == 404)

            # 补扫块 1：seek 回去重取 -> 新凭据 -> 确认
            cli.post("/v1/seek", json={"block": 1})
            r1 = cli.post("/v1/blocks/next").json()
            ok = cli.post("/v1/verify/confirm", json={"receipt": r1["receipt"]}).json()
            check("run B: rescan block 1 confirmed", ok["confirmed"] is True)
            prog = cli.get("/v1/verify/progress").json()
            check("run B: blocks 0..2 confirmed",
                  prog["confirmed_ranges"] == [{"start": 0, "end": 2, "length": 3}])

    # --------------------------------------- 停服期间换掉镜像（同路径同大小）
    print("\n--- 停服期间：同路径、同大小的新镜像文件替换旧文件 ---")
    replacement = tmp / "replacement.img"
    write_image(replacement, fill_offset=7)  # 内容不同的新文件
    check("replacement has identical size",
          replacement.stat().st_size == image.stat().st_size)
    replacement.replace(image)  # 同路径替换：新 inode / mtime / ctime

    # ------------------------------------------------------------ run C
    print("\n--- 运行 C：镜像身份已变 -> 从空进度开始 ---")
    with Server(image, state, tmp / "runC.log"):
        with httpx.Client(base_url=BASE, timeout=10.0) as cli:
            prog = cli.get("/v1/verify/progress").json()
            print(f"  fresh progress: confirmed={prog['confirmed_count']} "
              f"restored={prog['restored']} note={prog['restore_note']}")
            check("run C: old progress NOT restored", prog["restored"] is False)
            check("run C: starts from empty progress", prog["confirmed_count"] == 0)
            check("run C: whole image pending again",
                  prog["pending_ranges"] == [{"start": 0, "end": 31, "length": 32}])
            r = cli.post("/v1/blocks/next").json()
            ok = cli.post("/v1/verify/confirm", json={"receipt": r["receipt"]}).json()
            check("run C: new confirmations persist again", ok["confirmed"] is True)
            saved = json.loads(state.read_text(encoding="utf-8"))
            check("run C: state file now tracks the NEW image",
                  saved["image"]["inode"] == image.stat().st_ino)

    print(f"\n=== ALL {len(CHECKS)} CHECKS PASSED ===")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (AssertionError, RuntimeError, TimeoutError) as exc:
        print(f"\nPERSISTENCE E2E FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)
