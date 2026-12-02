# 盘镜像顺序校验 · 4 KiB 块预读 + 核验进度 API（FastAPI + Docker Compose）

为“本地只读盘镜像的顺序校验器”提供预读服务。校验器每次取 **4 KiB** 并推进读点，
也可以把读点移到任意块（跳读）。服务维护**从读点起的两块**预读窗口：

- 有空位就预读读点起的两块；
- 已预读好 / 正在预读的块按块号合并，**绝不重复读盘**；
- 在途 + 已读好的预读合计**最多 2 块**；
- 跳读后保留仍落在新窗口 `[block, block+1]` 内的预读；范围外的结果晚到即丢弃；
- 跳到旧范围外时，新读点的首块由独立读路径/新窗口提供，**不必等旧预读结束**；
- 内置可暂停/放行**一笔预读**的样例闸门，并提供精确的**实际读盘次数**与读盘日志。

块读出来后可能没通过校验，因此服务同时提供**核验进度 API（待补扫清单）**：

- 每次 `POST /v1/blocks/next` 成功都附一个**取块凭据** `receipt`（仅本次服务运行内有效）；
- 校验通过后凭 receipt 调 `POST /v1/verify/confirm` 确认；**可乱序、可重发，同一块只记一次**；
- `GET /v1/verify/progress` 把**未确认的块合并为连续区间**返回，即待补扫清单；
  块只有**确认成功（状态落盘）后**才从清单里去掉；
- 确认落盘期间**仍能取块**；落盘失败则确认报错且**不计入进度**；
- 设置 `VERIFY_STATE_PATH`（Compose 已配）后进度**跨容器重启恢复**，按镜像
  stat 身份识别、**无需重读镜像**；停服期间换成同路径同大小的新镜像文件时，
  下次启动**从空进度开始**。

启动后在 <http://localhost:8000/docs> 用 Swagger 试用；另有一个中文控制台
<http://localhost:8000/> 可点按钮完成全部演示。

---

## 1. 需求 → 实现对照

| 需求 | 实现 | 实测证据 |
| --- | --- | --- |
| 每次取 4 KiB 并推进读点 | `POST /v1/blocks/next` → `PrefetchEngine.next_block()`，固定 `BLOCK_SIZE=4096`，返回 `pointer` 处块并 `pointer += 1` | `tests/test_engine.py::test_sequential_reads_reuse...`；E2E 场景 A |
| 读点可移到指定块 | `POST /v1/seek {"block": n}` → `PrefetchEngine.seek()` | E2E 场景 B（seek→16/20）；API 校验越界 400、负数 422 |
| 有空位预读从读点起两块 | `_schedule_locked()` 覆盖 `[p, p+1]`，按容量补位 | 状态 `prefetch.active_blocks` 始终为窗口块 |
| 已预读/在途块不再读盘 | 每块一个 `Entry`+`Future`，按块号合并；后端每块只被调用一次 | E2E 每块读计数 `{0:1,1:1,2:1,16:1,17:1,18:1}`；引擎测试全镜像 16 块各读 1 次 |
| 在途+已读好 ≤ 2 块 | 调度前检查 `_prefetch_occupancy_locked() >= window(=2)` 即停；峰值占用指标 | 慢盘采样测试 `max_observed <= 2`，`max_occupancy_observed == 2` |
| 跳读保留新范围内预读 | seek 时 `new_targets={b,b+1}`，命中条目保留 | `test_seek_partial_overlap...`（seek 2 保留块 2 并复用） |
| 范围外晚到结果丢掉 | 弃置条目转 orphan，完成回调计数 `late_discarded_results`；已就绪的计 `dropped_ready_blocks` | E2E：暂停块 1 跳走后放行 → `late_discarded=1`、块 2 `dropped_ready=1` |
| 跳到旧范围外首块先于旧预读结束可取 | seek 立即放弃旧条目并启动新窗口；`next` 对未覆盖块走独立 demand/新预读 future，锁不跨 I/O 等待 | 引擎受控慢盘测试：旧两块被事件按住时 `next(16)` 秒回；E2E 实测 2 ms 返回时旧块 1 仍 `paused=true` |
| 内置样例可暂停/放行一笔预读、查看读盘次数 | `app/gate.py` 一次性闸门 + `POST /v1/control/pause|release|status`；`InstrumentedBackend` 计数与日志 | E2E 45 项断言；`docs/e2e-run.txt` |
| 每次取块成功附取块凭据 | `next` 响应新增 `receipt`；`VerificationTracker.issue()` 生成 `rcpt-<run>-<seq>-<rand>`，仅存内存 | E2E 场景 C；`test_next_attaches_receipt...` |
| 凭据本次运行内有效 | 凭据表在内存、不写入状态文件；重启后旧凭据 404 `UNKNOWN_RECEIPT` | 持久化 E2E 运行 B：run A 凭据被拒 |
| 可乱序确认/重发，同一块只记一次 | 确认集合为 set；重发返回 `already_confirmed=true` 且不再落盘 | E2E：乱序确认 3/0/1、重发块 0 计数不变 |
| 未确认块合并为连续区间 | `GET /v1/verify/progress` 的 `pending_ranges`（另附 `confirmed_ranges`） | E2E：`[{2,2},{4,31}]`；区间合并单测 |
| 块只有确认成功才从清单去掉 | 确认先落盘再更新内存；失败抛错回滚（未应用） | E2E：注入写失败后块 4 仍在清单 |
| 等确认落盘时仍能取块 | 落盘在 `_persist_lock` 下进行但不持状态锁；`issue`/`next` 不被阻塞 | E2E：1.2 s 落盘期间 `next` 155 ms 返回 |
| 确认写入失败报错且不计入 | 落盘失败 → 500 `VERIFY_PERSIST_FAILED`，内存进度不变，凭据可重试 | E2E 场景 C；`test_persist_failure...` |
| 重启恢复进度、无需重读镜像 | 状态文件记镜像 stat 身份（path/size/inode/device/mtime/ctime），启动仅 `os.stat` 比对 | 持久化 E2E 运行 B：恢复且 `disk_reads=0` |
| 同路径同大小新镜像 → 空进度 | 新文件 inode/mtime/ctime 必变，身份不匹配即弃用旧进度 | 持久化 E2E 运行 C |
| Docker Compose 启动、/docs 试用 | `Dockerfile` + `docker-compose.yml`（镜像 `:ro` 挂载 + `verify-state` 命名卷） | 见 §7 实测与 §8 余项 |

## 2. 目录结构

```
/workspace
├── app/
│   ├── main.py              # FastAPI 路由、异常处理、静态控制台、lifespan
│   ├── engine.py            # PrefetchEngine：读点、两块窗口、合并、跳读调和、计数
│   ├── verify.py            # VerificationTracker：取块凭据、确认、待补扫区间、
│   │                        # 落盘（原子写+fsync）、镜像身份识别与跨重启恢复
│   ├── blocks.py            # FileSource(O_RDONLY+pread) / PatternSource /
│   │                        # InstrumentedBackend（读盘计数、日志、闸门挂钩）
│   ├── gate.py              # PrefetchGate：一次性暂停/放行一笔预读
│   ├── schemas.py           # 请求模型
│   └── static/index.html    # 中文单页控制台（含核验进度面板，无外部依赖）
├── sample-images/
│   └── sample-disk.img      # 内置确定性样例镜像：32 × 4096 = 128 KiB（可由脚本再生成）
├── scripts/
│   ├── make_sample_image.py # 用同一 block_pattern 重新生成样例镜像
│   ├── e2e_demo.py          # 对活体服务跑 69 项断言的端到端实测脚本
│   └── e2e_persistence.py   # 重启恢复 / 同路径同大小换镜像的持久化实测（18 项断言）
├── tests/                   # 27 个 pytest（引擎语义 + HTTP API + 核验进度）
├── docs/
│   ├── e2e-run.txt          # 最近一次 E2E 完整实测输出（69 PASS）
│   ├── e2e-persistence-run.txt # 重启/换镜像持久化实测输出（18 PASS）
│   ├── pytest-run.txt       # 最近一次 pytest 输出（27 passed）
│   └── VERIFICATION.md     # 交付核对单与实测记录
├── Dockerfile
├── docker-compose.yml
├── requirements.txt         # 运行时锁定版本（fastapi 0.165.0 / uvicorn 0.55.0）
├── requirements-dev.txt     # + httpx / pytest（测试与 e2e 脚本）
├── pyproject.toml
└── README.md
```

## 3. 用 Docker Compose 启动（交付方式）

```bash
cd /workspace
docker compose up --build
# 首次构建约 1–3 分钟；健康检查通过后：
#   Swagger 文档 : http://localhost:8000/docs
#   中文控制台   : http://localhost:8000/
#   健康检查     : http://localhost:8000/healthz
docker compose logs -f      # 看访问日志
docker compose down         # 停止
```

Compose 把仓库内 `sample-images/` **只读**挂载到容器 `/data/images`，并设置
`IMAGE_PATH=/data/images/sample-disk.img`，因此服务直接对真实文件做 `pread` 读盘
（计数就是实际的 4 KiB 块读操作次数）。容器以非 root 用户（uid 10001）运行，
带 `healthcheck`。

核验进度通过命名卷 `verify-state`（挂载到 `/data/state`）持久化：
`docker compose restart` 或 `down` + `up` 后进度仍在；`docker compose down -v`
会连进度一起删掉。镜像目录只读，状态文件不会写进镜像目录。

想换成自己的只读镜像：把镜像放到 `sample-images/`（或改 compose 挂载），
修改 `IMAGE_PATH` 即可；镜像大小非 4096 整数倍时，最后一个不足块会零填充到 4 KiB，
`block_count = ceil(size/4096)`。

环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `IMAGE_PATH` | 空（用内置内存样例） | 本地只读镜像文件路径；不存在则启动失败（fail fast） |
| `SAMPLE_BLOCKS` | `32` | 无 `IMAGE_PATH` 时内置 PatternSource 的块数 |
| `SAMPLE_DELAY_MS` | `0` | 给每次后端读加固定延迟（压测/观察用） |
| `GATE_HOLD_TIMEOUT_SECONDS` | `60` | 闸门暂停的安全超时；忘记放行时自动继续，避免线程永久挂起 |
| `VERIFY_STATE_PATH` | 空（仅内存，不持久化） | 核验进度状态文件路径；Compose 设为 `/data/state/verify-progress.json`（命名卷持久化） |

## 4. 不用 Docker 时本地运行（本仓库实测方式）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt          # 测试另需：pip install -r requirements-dev.txt
python scripts/make_sample_image.py      # 已随仓库提供 sample-images/sample-disk.img
IMAGE_PATH=$PWD/sample-images/sample-disk.img \
VERIFY_STATE_PATH=$PWD/verify-state/verify-progress.json \
  uvicorn app.main:app --host 0.0.0.0 --port 8000
```

（`VERIFY_STATE_PATH` 不设置也能跑，核验进度仅保留在内存、重启即清空。）

测试与实测：

```bash
pytest -q                                # 27 passed
# 另开一个终端（服务在 8000）：
python scripts/e2e_demo.py http://127.0.0.1:8000    # 69 checks
python scripts/e2e_persistence.py                   # 18 checks（自起自停服务，测重启/换镜像）
```

## 5. 在 /docs 的推荐试用脚本

Swagger 里每个接口都有中文摘要；也可以直接用 curl：

```bash
B=http://localhost:8000
curl -s -X POST $B/v1/reset
curl -s $B/v1/image                     # 镜像信息
curl -s -X POST $B/v1/blocks/next        # 取块 0（demand），读点→1，后台预读 1、2
curl -s -X POST $B/v1/blocks/next       # 取块 1：served_from=prefetch-ready，不增加重复读
curl -s $B/v1/status                     # 读点/窗口/计数/闸门/读盘日志

# —— 暂停一笔预读，演示跳读与晚到丢弃 ——
curl -s -X POST $B/v1/control/pause -H 'Content-Type: application/json' -d '{"block":1}'
curl -s -X POST $B/v1/blocks/next       # 取块 0；块 1 的预读被闸门按住，块 2 正常读好
curl -s $B/v1/control/status             # paused=true, paused_block=1
curl -s -X POST $B/v1/seek -H 'Content-Type: application/json' -d '{"block":16}'
#   → discarded_blocks=[1,2]，started_prefetch=[16,17]，retained=[]
curl -s -X POST $B/v1/blocks/next        # 块 16：旧预读仍暂停时约 2 ms 返回
curl -s $B/v1/control/status             # 旧块 1 仍 paused=true
curl -s -X POST $B/v1/control/release    # 放行块 1
curl -s $B/v1/status                     # late_discarded_results=1, dropped_ready_blocks=1

# —— 核验进度：凭据确认与待补扫清单 ——
curl -s -X POST $B/v1/verify/reset       # 清空进度（可复跑）
curl -s -X POST $B/v1/reset
R0=$(curl -s -X POST $B/v1/blocks/next | python3 -c 'import json,sys;print(json.load(sys.stdin)["receipt"])')
R1=$(curl -s -X POST $B/v1/blocks/next | python3 -c 'import json,sys;print(json.load(sys.stdin)["receipt"])')
curl -s -X POST $B/v1/verify/confirm -H 'Content-Type: application/json' -d "{\"receipt\":\"$R1\"}"   # 乱序确认块 1
curl -s -X POST $B/v1/verify/confirm -H 'Content-Type: application/json' -d "{\"receipt\":\"$R1\"}"   # 重发：already_confirmed=true
curl -s $B/v1/verify/progress            # confirmed=1，pending_ranges 从块 0 与块 2 起两段
curl -s -X POST $B/v1/verify/confirm -H 'Content-Type: application/json' -d "{\"receipt\":\"$R0\"}"
curl -s $B/v1/verify/progress            # confirmed_ranges=[0-1]，pending=[2-31]

# 跳读补扫：块校验失败留在清单里，seek 回去重取 -> 新凭据 -> 确认后移出清单
curl -s -X POST $B/v1/seek -H 'Content-Type: application/json' -d '{"block":2}'
R2=$(curl -s -X POST $B/v1/blocks/next | python3 -c 'import json,sys;print(json.load(sys.stdin)["receipt"])')
curl -s -X POST $B/v1/verify/confirm -H 'Content-Type: application/json' -d "{\"receipt\":\"$R2\"}"

# 演示插桩：下一次确认落盘失败（500 且不计入）；确认落盘延迟（期间仍可取块）
curl -s -X POST $B/v1/control/verify-io -H 'Content-Type: application/json' -d '{"fail_next":true}'
curl -s -X POST $B/v1/control/verify-io -H 'Content-Type: application/json' -d '{"delay_ms":1200}'
curl -s -X POST $B/v1/control/verify-io -H 'Content-Type: application/json' -d '{"delay_ms":0}'
```

每个 `next` 响应包含：`block_index`、`sha256`、`data_b64`（4 KiB）、
`served_from`（`demand` / `prefetch-ready` / `prefetch-inflight`）、
`reused_prefetch`、`pointer_before/after`、`disk_reads`、最新 `status`
以及**取块凭据 `receipt`**。

## 6. API 一览

| 方法与路径 | 作用 |
| --- | --- |
| `GET /healthz` | 健康检查 |
| `GET /` | 中文控制台（原生 JS，每秒自动刷新状态/日志/核验进度） |
| `GET /docs` / `/redoc` / `/openapi.json` | Swagger / ReDoc / OpenAPI |
| `GET /v1/image` | 镜像来源、只读标志、块大小、块数、字节数、当前读盘次数 |
| `GET /v1/status?log_limit=20` | 读点、EOF、预读窗口（ready/in-flight/active/峰值）、计数、闸门、读盘日志 |
| `GET /v1/read-log?limit=50` | 最近实际读盘记录（seq/块/类型/状态/是否被闸门暂停/耗时 ms） |
| `POST /v1/blocks/next` | 取读点处 4 KiB 并推进 1 块，附取块凭据 `receipt`；EOF 返回 409 `END_OF_IMAGE` |
| `POST /v1/seek` | `{"block": n}` 移动读点并调和预读；越界 400，负数 422 |
| `POST /v1/verify/confirm` | `{"receipt": "rcpt-…"}` 确认一块校验通过；未知凭据 404 `UNKNOWN_RECEIPT`，落盘失败 500 `VERIFY_PERSIST_FAILED`（不计入） |
| `GET /v1/verify/progress` | 已确认计数/区间、**未确认块的连续区间（待补扫清单）**、持久化与恢复状态 |
| `POST /v1/verify/reset` | 清空核验进度并写回状态文件（已签发凭据仍有效） |
| `POST /v1/control/verify-io` | 演示插桩：`{"delay_ms": n}` 给确认落盘加延迟、`{"fail_next": true}` 武装一次写失败 |
| `POST /v1/control/pause` | `{"block": n?}` 武装一次性闸门：暂停下一笔（或指定块的）预读；已有暂停时 409 |
| `POST /v1/control/release` | 放行被暂停的预读并取消未触发的武装 |
| `GET /v1/control/status` | 闸门状态（armed/target/paused/paused_block/年龄） |
| `POST /v1/control/wait-idle` | `{"timeout":5,"include_orphans":false}` 等在途读结束（测试/脚本同步用） |
| `POST /v1/reset` | 读点归 0、清空窗口/孤儿/计数/日志并放行闸门（**不影响**核验进度） |

## 7. 实现要点

### 7.1 并发模型与不变量

- 路由为同步 `def`，由 FastAPI/Starlette 的线程池执行；阻塞读在引擎自己的
  `ThreadPoolExecutor`（8 worker）里跑，请求线程在 `Future.result()` 上等待，
  不阻塞事件循环。
- `_op_lock` 串行化 `next / seek / reset`（校验器本身顺序执行，也保证并发 HTTP
  请求不会让读点跳号）；`_lock`（RLock）只保护条目表与计数器，**等待 I/O 时不持有**，
  因此旧预读卡在闸门/磁盘上不会挡住 seek 后的新读。
- 每个块号在 `_entries` 中至多有一个 `Entry`（含 `Future`），任何后端读都经
  `_start_locked()` 创建，天然完成“已预读/在途不重复读盘”的合并。
- 调度伪代码：

  ```text
  schedule():
      for i in (pointer, pointer+1) 且 i < block_count:
          if i 已在 _entries: continue
          if 预读条目数 >= 2: break
          启动 kind="prefetch" 的后端读，登记 Entry
  ```

  占用计数只统计 `kind=="prefetch"` 的活跃条目（在途 + 已就绪）；`next` 为未覆盖块
  创建的 `demand` 条目是瞬时的、不占预读槽。消费后条目移出表并再次调度，窗口滑动。

### 7.2 跳读调和与“晚到丢弃”

`seek(b)` 在同一把状态锁内：

1. 新窗口目标集合 `T = {b, b+1} ∩ [0, n)`；
2. 遍历现有预读条目：索引 ∈ T → 保留；否则标记 `stale`、移出活跃表：
   - future 已完成 → 立即计入 `dropped_ready_blocks`（结果不用）；
   - 仍在途 → 放入 `_orphans`，完成回调里确认成功后计入 `late_discarded_results`
     （结果丢弃，绝不进入缓存/返回）；
3. `pointer=b`，重新调度新窗口（此时旧条目已不计入容量，新两块可立即启动）。

`reset()` 递增 `generation` 并清空表；旧 epoch 的完成回调直接忽略，避免复位后的
在途读污染新计数。

### 7.3 后端、计数与闸门语义

- `FileSource`：`os.open(O_RDONLY)` + 每块 `os.pread(fd, 4096, offset)`，
  位置读无共享偏移、线程安全；Compose 再以 `:ro` 挂载。
- `PatternSource` / `block_pattern()`：每块前 32 字节写入 magic、uint64 块号、
  uint64 块大小，其余为确定性填充，因此“返回的是不是正确块/是不是复用块”可直接校验
  （E2E 用 base64 解码后读回块号断言）。`scripts/make_sample_image.py` 用同一函数
  生成随仓库的 `sample-disk.img`，两种来源内容一致。
- `InstrumentedBackend`：每次进入 `read_block` 原子自增 `disk_reads` 并写一条
  环形日志（最多 200 条）；这是“实际发出的 4 KiB 块读次数”，引擎保证同块合并，
  所以它等于真正到达后端的块读操作数。被闸门暂停的读在**发出时**即计数（读请求已
  到达模拟设备、处于在途），日志记录 `held=true` 与含等待时间的 `duration_ms`。
- `PrefetchGate` 是演示/可观测性插桩：一次性、可指定块号，**只拦截 `kind="prefetch"`
  的读**；校验器的 demand 读和新窗口预读不受旧闸门影响。真实文件模式下没有人为延迟，
  闸门用于把毫秒级竞态变成可手动暂停/放行的确定性场景。

### 7.4 核验进度：凭据、确认、待补扫清单与持久化

- **凭据（receipt）**：`next` 成功后由 `VerificationTracker.issue()` 生成
  `rcpt-<run>-<seq>-<随机>` 并记入内存表 `receipt -> block`。凭据**只存内存**，
  不写入状态文件——所以“本次服务运行内有效”是结构性保证：进程重启后旧凭据
  必然 404。同一块多次取（如补扫）会得到多个凭据，都有效。
- **确认（confirm）**：`_persist_lock` 串行化确认流程：查凭据 → 若块已确认直接
  幂等返回（不再落盘）→ 否则**先把新状态落盘，成功后才更新内存**。落盘失败抛
  `ConfirmPersistError` → 路由转 500 `VERIFY_PERSIST_FAILED`，内存进度未变
  （这次确认不计入），凭据仍可重试。乱序/重发天然安全（确认集合是 set）。
- **不阻塞取块**：落盘（含 fsync、演示延迟）只持 `_persist_lock`，不持状态锁
  `_lock`；`issue()` 与 `progress()` 只需短暂的 `_lock`，引擎的 `_op_lock` 完全
  独立——因此一笔确认正在写盘时 `next` 照常返回（E2E 实测 1.2 s 落盘期间
  `next` 155 ms 返回，其中 150 ms 是脚本刻意等待）。
- **待补扫清单**：`pending_ranges = [0, block_count) − confirmed` 按块号合并为
  连续区间；已确认块同样合并返回。块只有确认成功才从清单去掉。
- **持久化与镜像身份**：状态文件为 JSON（`confirmed_ranges` 紧凑存储），写入用
  临时文件 + `os.replace` + 文件/目录 fsync。镜像身份 = `os.stat` 元数据
  （路径、大小、inode、device、mtime_ns、ctime_ns）——**不读镜像内容**，启动
  恢复时 `disk_reads` 仍为 0。同路径同大小的新文件 inode/mtime/ctime 必然变化，
  身份不匹配 → 从空进度开始（旧状态文件保留到下一次成功确认才覆盖）。
- **演示插桩**：`POST /v1/control/verify-io` 可武装一次性写失败或给落盘加延迟，
  与预读闸门同一定位（只用于确定性复现，生产路径不经过）。

### 7.5 实测结果（本机 Python 3.11.2 + 锁定依赖，uvicorn 实跑）

- **自动化测试：`27 passed`**（输出存 `docs/pytest-run.txt`）。覆盖：
  顺序复用与全镜像每块只读一次、慢盘下占用恒 ≤ 2、部分重叠跳读保留、同窗口 seek
  幂等、**旧预读被事件按住时跳走后首块秒回且旧读仍未完成**、并发 next 不跳块、
  复位世代清理、真实文件镜像、HTTP 复用计数、HTTP 暂停/跳读/晚到丢弃全链路、
  无目标暂停、EOF 409 与参数校验、/docs 与控制台可达；
  核验进度：凭据签发/确认/乱序/重发幂等、未知凭据 404、区间合并、
  **落盘失败 500 且不计入（可重试）**、**慢落盘不阻塞取块**、重启恢复、
  同路径同大小换镜像从空进度、reset 语义、纯内存模式。
- **活体 E2E：`69 CHECKS PASSED`**（完整输出 `docs/e2e-run.txt`，服务以
  `IMAGE_PATH=.../sample-disk.img` + `VERIFY_STATE_PATH=...` 启动，即真实
  `pread` 文件后端 + 真实状态文件）。关键数字：
  - 复用：`next#0=demand`；settle 后 `reads=3, ready=[1,2]`；`next#1=prefetch-ready`
    后 `reads=4`（仅新增块 3）；`next#2=prefetch-ready` 后 `reads=5`；`next#3` 后
    读盘日志块序列恰为 `[0,1,2,3,4,5]`，每块一次。
  - 暂停/跳读：武装 `block=1` → 取块 0 → `paused_block=1, inflight=[1], ready=[2]`；
    重复武装返回 409；`seek 16` 返回 `discarded=[1,2], started=[16,17]`；
    跳后 `next` 块 16 在 **2.1 ms** 内返回且 `served_from=prefetch-ready`，此时
    闸门仍 `paused_block=1`；放行后 `late_discarded=1, dropped_ready=1`；
    最终 `pointer=17, window=[17,18]`，每块读计数
    `{0:1,1:1,2:1,16:1,17:1,18:1}`。
  - 核验进度：乱序确认 3/0/1 后 `pending_ranges=[{2,2},{4,31}]`；重发凭据
    `already_confirmed=true` 计数不变；未知凭据 404；**跳读补扫** seek 回块 2
    重取→新凭据→确认后清单变为 `[{4,31}]`；武装写失败后确认 **500
    `VERIFY_PERSIST_FAILED`**、计数不变、块 4 仍在清单、重试成功计入；
    落盘延迟 1.2 s 期间 `next` **155 ms** 返回（含脚本 150 ms 刻意等待）。
- **持久化 E2E：`18 CHECKS PASSED`**（`docs/e2e-persistence-run.txt`，脚本自起
  自停 3 次 uvicorn）：运行 A 确认 {0,2} → 停服；运行 B 同镜像同状态文件
  **恢复进度且 `disk_reads=0`（未重读镜像）**、run A 旧凭据 404、补扫块 1 后
  `confirmed=[0-2]`；停服期间用**同路径同大小**新文件替换镜像；运行 C
  `restored=false`、从空进度开始、新确认正常落盘且状态文件身份已指向新文件。
- Compose 文件已用 YAML 解析校验、确认挂载源文件存在、`requirements.txt` 依赖解析
  通过；容器启动命令与本机实测的 uvicorn 命令一致。

复现实验：

```bash
pytest -q                                   # 27 passed
IMAGE_PATH=$PWD/sample-images/sample-disk.img \
VERIFY_STATE_PATH=/tmp/verify-state/verify-progress.json \
  /tmp/venv/bin/python -m uvicorn app.main:app --port 8000 &   # 或任意 python 环境
python scripts/e2e_demo.py                  # 69 checks passed
python scripts/e2e_persistence.py           # 18 checks passed（自起自停服务）
```

## 8. 交付核对与余项

**改动核对**：本次在既有预读服务上新增核验进度功能：新文件 `app/verify.py`、
`tests/test_verify.py`、`scripts/e2e_persistence.py`、`docs/e2e-persistence-run.txt`；
修改 `app/main.py`（4 个新路由 + `next` 附凭据）、`app/schemas.py`、`app/static/index.html`
（核验进度面板）、`Dockerfile`（`/data/state` 目录属主）、`docker-compose.yml`
（`VERIFY_STATE_PATH` + `verify-state` 命名卷）、`README.md`、`docs/VERIFICATION.md`，
并重生成 `docs/pytest-run.txt` / `docs/e2e-run.txt`。按约定未自动提交。
交付前已执行：`compileall` 通过、`pytest` 27 passed、活体 E2E 69 passed、
持久化 E2E 18 passed、OpenAPI 列出 15 个路径、服务日志无异常栈（仅预期的
409 与注入的 500）。

**余项 / 限制（如实说明）**：

1. **本沙箱没有 Docker 二进制与 daemon、当前用户无 root**，因此未能在本机真正执行
   `docker compose up --build`；已用相同 Python 3.11 与锁定依赖直接运行容器同款
   uvicorn 命令完成全部实测（含重启/换镜像场景，由 `scripts/e2e_persistence.py`
   以独立进程模拟容器重启），并校验了 Compose/Dockerfile。请在有 Docker 的环境执行
   `docker compose up --build` 做最终确认（预期 `/docs` 与控制台立即可用；
   进度持久化在命名卷 `verify-state` 中，`down -v` 会清除）。
2. 镜像身份基于 `stat` 元数据（path/size/inode/device/mtime/ctime），满足
   “同路径同大小新文件 → 空进度”；但**原地修改且用 `touch -d` 复原 mtime** 的
   极端情况只能靠 ctime/inode 兜底，若攻击者同时控制 inode 复用则无法识别——
   本工具定位本地可信环境，未做内容哈希（那会违反“无需重读镜像”）。
3. 闸门与 `verify-io` 延迟/写失败是**演示插桩**，用于确定性复现竞态与故障；
   只作用于预读路径与确认落盘路径，不模拟真实介质错误。
4. `disk_reads` 统计的是引擎发出的 **4 KiB 块读次数**（合并后每块至多一次），不是
   底层 syscall/字节数；暂停中的读在发出时即计数。
5. 服务为**单进程单会话**内存状态（一个镜像、一个读点、一份核验进度），
   `/v1/reset` 复位会话（不影响核验进度），`/v1/verify/reset` 清空进度；
   未加鉴权与多租户，定位是本地只读镜像的校验辅助 API。
6. 浏览器控制台只做了“页面与所调接口均 200”的验证，未在无头浏览器中做点击自动化；
   其逻辑与已通过的 HTTP/E2E 用例调用的是同一组接口。
7. 非 4096 整数倍镜像的末块按零填充处理；随仓库样例镜像为精确 128 KiB。
8. 凭据数量随取块次数增长且只存内存（每块每次取一条，约几十字节）；对
   “顺序校验 + 少量补扫”的用法可忽略，长时间会话可用 `/v1/reset` 重新开始
   （会同时清空引擎会话；凭据表随进程重启自然清空）。
