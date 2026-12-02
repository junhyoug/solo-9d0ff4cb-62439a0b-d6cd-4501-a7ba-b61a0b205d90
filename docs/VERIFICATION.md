# 交付核对与实测记录

日期：2026-12-02　工作区：`/workspace`（本次在既有预读服务上新增**核验进度 API**）

## 1. 交付物清单（本次新增/修改）

| 路径 | 说明 |
| --- | --- |
| `app/verify.py`（新） | `VerificationTracker`：取块凭据（运行内有效）、幂等确认、待补扫区间合并、原子落盘 + fsync、镜像 stat 身份识别与跨重启恢复、演示插桩（落盘延迟/一次性写失败） |
| `app/main.py`（改） | `next` 响应附 `receipt`；新增 `POST /v1/verify/confirm`、`GET /v1/verify/progress`、`POST /v1/verify/reset`、`POST /v1/control/verify-io`；`create_app` 接入 tracker（`VERIFY_STATE_PATH`） |
| `app/schemas.py`（改） | `ConfirmRequest`、`VerifyIORequest` |
| `app/static/index.html`（改） | 控制台新增“核验进度 · 待补扫清单”面板（进度、区间、凭据确认、清空） |
| `Dockerfile`（改） | 新建 `/data/state` 并 chown 给非 root 用户（命名卷初始化属主用） |
| `docker-compose.yml`（改） | `VERIFY_STATE_PATH=/data/state/verify-progress.json` + `verify-state` 命名卷 |
| `tests/test_verify.py`（新） | 12 个核验进度 pytest |
| `scripts/e2e_demo.py`（改） | 新增场景 C（24 项断言）：凭据/乱序/重发/区间/跳读补扫/写失败/落盘期间取块 |
| `scripts/e2e_persistence.py`（新） | 自起自停 3 次服务：重启恢复、旧凭据失效、同路径同大小换镜像从空进度（18 项断言） |
| `docs/e2e-persistence-run.txt`（新） | 持久化 E2E 原始输出 |
| `docs/pytest-run.txt` / `docs/e2e-run.txt`（重生成） | 27 passed / 69 PASS |
| `README.md`（改） | 需求对照、API 一览、实现要点 §7.4、实测 §7.5、余项 §8 |

既有预读能力（`app/engine.py`、`app/blocks.py`、`app/gate.py`）未改动语义。

## 2. 核对命令与结果

| 核对项 | 命令 | 结果 |
| --- | --- | --- |
| 语法编译 | `python -m compileall -q app scripts tests` | `compileall OK` |
| 单元/集成测试 | `python -m pytest -q` | **27 passed**（`docs/pytest-run.txt`） |
| 活体服务 | `IMAGE_PATH=... VERIFY_STATE_PATH=/tmp/verify-state/verify-progress.json uvicorn app.main:app --port 8000` | `/healthz` 200；`/docs` 200；OpenAPI 列出 15 个路径（含 4 个新路由）；日志无异常栈（仅预期 409 与注入的 500） |
| 端到端实测 | `python scripts/e2e_demo.py http://127.0.0.1:8000` | **ALL 69 CHECKS PASSED**（`docs/e2e-run.txt`） |
| 重启/换镜像实测 | `python scripts/e2e_persistence.py` | **ALL 18 CHECKS PASSED**（`docs/e2e-persistence-run.txt`） |
| Compose 配置 | PyYAML 解析 + 挂载源存在性 + 命名卷声明 | `prefetch-api` 服务，端口 `8000:8000`，`./sample-images:/data/images:ro` + `verify-state:/data/state`，`VERIFY_STATE_PATH` 已设置 |
| 依赖锁定解析 | `pip install -r requirements-dev.txt`（干净 venv） | 解析通过（fastapi 0.165.0 / uvicorn 0.55.0 / httpx 0.29.0 / pytest 9.2.0） |

> 说明：本沙箱无 Docker 二进制/daemon 且无 root，未能执行 `docker compose up --build`；
> 已用 Python 3.11.2 + 与 `requirements.txt` 相同版本的依赖运行 Dockerfile 中同款
> uvicorn 命令完成全部实测；重启场景由 `e2e_persistence.py` 以独立进程启停模拟
> （与容器重启等价：新进程、同一镜像路径、同一状态文件）。Docker 路径为交付方在
> 有 Docker 的环境执行 `docker compose up --build` 做最终验收。

## 3. 关键语义的实测证据（核验进度）

1. **取块附凭据**：`next` 响应含 `receipt`（`rcpt-<run>-<seq>-<rand>`）；E2E 场景 A/C
   均断言存在且格式正确。
2. **乱序确认 + 重发幂等**：取块 0..3 后按 3、0、1 顺序确认成功；重发块 0 凭据返回
   `already_confirmed=true`，`confirmed_count` 保持 3（同一块只记一次）。
3. **凭据仅本次运行有效**：伪造凭据 404 `UNKNOWN_RECEIPT`；持久化 E2E 运行 B 中
   run A 的真实凭据同样 404（凭据不持久化）。
4. **未确认块合并为连续区间**：确认 {0,1,3} 后 `pending_ranges=[{2,2},{4,31}]`；
   确认 {0,2} 后 `confirmed_ranges=[{0,0},{2,2}]`；区间随确认实时收缩。
5. **跳读补扫**：块 2“校验失败”留在清单 → 按 `pending_ranges[0].start` seek 回块 2
   → 重取（**新凭据**，旧凭据也仍有效）→ 确认 → 清单变为 `[{4,31}]`。
6. **块只有确认成功才从清单去掉**：武装一次性写失败 → 确认返回 **500
   `VERIFY_PERSIST_FAILED`**，`confirmed_count` 不变、块 4 仍在清单、状态文件未写入；
   同一凭据重试 → 200 且计入。
7. **等确认落盘时仍能取块**：落盘人为延迟 1.2 s，确认在后台线程进行，期间
   `POST /v1/blocks/next` **155 ms** 返回（其中 150 ms 为脚本刻意等待确认进入落盘）；
   慢确认最终 200 落盘。
8. **重启恢复、无需重读镜像**：运行 A 确认 {0,2} 后停服；运行 B 同一镜像同一状态
   文件启动，`restored=true`、`confirmed={0,2}`、待补扫从块 1 继续，且恢复时
   `disk_reads=0`（身份识别只走 `os.stat`，未读镜像内容）。
9. **同路径同大小新镜像 → 空进度**：停服期间用同字节数新文件 `replace` 原镜像，
   运行 C `restored=false`（`image identity changed`）、`confirmed=0`、全镜像待扫；
   新确认正常落盘，状态文件身份更新为新文件 inode。
10. **持久化语义**：状态文件 JSON 含 `confirmed_ranges` 与镜像身份；写文件用
    tmp + `os.replace` + 文件/目录 fsync；`VERIFY_STATE_PATH` 未设置时为纯内存模式
    （`persistence="disabled"`，确认照常可用但不跨重启）。

## 4. 既有能力回归

- 预读引擎 8 个引擎级测试 + 7 个 API 测试全部保持通过（27 = 15 旧 + 12 新）。
- E2E 场景 A/B（顺序复用、暂停/跳读/晚到丢弃）逐字复跑通过，关键数字与上一版一致
  （跳后首块 2.1 ms、每块读计数 `{0:1,1:1,2:1,16:1,17:1,18:1}` 等）。

## 5. 已知余项

- Docker Compose 实机启动未在本沙箱执行（无 Docker/root）；文件与配置已静态核对，
  应用已按容器同款命令实测（含重启/换镜像）。
- 镜像身份基于 stat 元数据：同路径同大小**替换文件**必然识别；原地修改且复原
  mtime 的极端伪装只能由 ctime/inode 兜底（本地可信环境定位，未做内容哈希——
  需求明确要求“无需重读镜像”）。
- 闸门与 `verify-io` 插桩为演示用途，只作用于预读/确认落盘路径。
- 单进程单会话、无鉴权；凭据表驻留内存，随重启清空（进度本身持久化）。
- 控制台页面未做浏览器自动化点击，但其调用的接口全部经 HTTP/E2E 验证。
