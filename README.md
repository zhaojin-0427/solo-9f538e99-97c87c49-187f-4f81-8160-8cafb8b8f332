# 气密试验记录库换库系统

一轮气密试验进行中，旧记录库需要停机检修。本系统提供一个**换库网页**，
并附带**两台并发上报的模拟仪器**，支持在不丢任何已确认读数的前提下完成
旧库 → 新库切换。

## 需求与实现对照

| 需求 | 实现方式 |
| --- | --- |
| 两个库各用独立容器和数据卷 | `db-old`/`db-new` 两个 Postgres 容器，分别挂载独立命名卷 `sealtest_vol_old`/`sealtest_vol_new`，互不共享存储 |
| 仪器领夹具后凭领用号报读数和归还 | `POST /api/checkouts` 领用 → 凭 `checkout_no` 调 `/api/readings`、`/api/returns` |
| 同一夹具最多一张未归还领用单 | 数据库部分唯一索引 `ux_checkout_open_fixture ... WHERE status='OPEN'`（并发竞争由约束兜底，见并发测试） |
| 领用号全程唯一 | 库内 `meta` 序列生成 `CO-00000001` 形式全局单调号；换库时序列一并迁移到新库 |
| 值班员让新库停收 3 秒 | `POST /api/switch/hold`，新库 3 秒内不收；**旧库照常 durable 确认**，仪器 200ms 确认不中断，恢复后后台任务自动追平 |
| 两台仪器每 200ms 各报一笔，合法读数下次采样前收到确认 | 每台仪器独立容器/进程，严格"一笔在途"：未收到 ACK 不推进 seq，在 200ms 槽内 keep-alive 重试；测试断言零确认超时、ACK 延迟 <200ms |
| 新库恢复接收后可完成换库 | 恢复后 drain 追平，两库读数逐笔一致才允许 `confirm` |
| 确认换库后停掉旧库 | app 经 Docker Engine API 停止 `sealtest-db-old` 容器 |
| 新库仍接受原号续报和归还 | 换库后权威库切换为新库，原 `checkout_no` 在新库继续有效 |
| 按原号查已确认读数一条不缺、一条不重 | `UNIQUE(checkout_no, seq)` 约束 + 幂等插入（重复投递返回"重复确认"且只落一条）；查询接口返回条数、序号连续性、无重复校验 |
| 归还后可领新号，迟到旧号上报拒绝 | 归还后状态 `RETURNED`，该号任何读数/再归还返回 409；夹具释放后可领新号 |
| Docker Compose 启动 | `docker compose up --build` 一条命令拉起全部 5 个容器 + 2 个卷 |

## 架构

```
浏览器 (换库网页 app/web/static)
        │ HTTP
        ▼
┌─────────────────────┐        Docker Engine API（启停库容器）
│  app (FastAPI 风格,  │──────────────────────────────────────┐
│  纯标准库 HTTP 服务)  │                                       │
│  Orchestrator 换库状态机                                      │
└───────┬──────┬──────┘                                       │
        │      │                                              ▼
   NORMAL/SWITCHING 权威库          SWITCHED 后权威库        db-old / db-new
        ▼                              ▼
┌──────────────────┐          ┌──────────────────┐
│ db-old 容器       │  drain   │ db-new 容器       │
│ vol_old 独立数据卷│ ───────▶ │ vol_new 独立数据卷│
└──────────────────┘  幂等合并 └──────────────────┘
        ▲                              ▲
        └──────────────┬───────────────┘
                       │ HTTP，每 200ms 一笔
              ┌────────┴────────┐
              ▼                 ▼
        instrument-a      instrument-b（各自独立容器）
```

换库状态机：`NORMAL`（旧库权威，新库停机待命）→ `SWITCHING`（新库启动、
全量迁移 + 持续幂等同步，可随时停收 3 秒）→ `SWITCHED`（逐笔核对一致后
确认，旧库停机，新库权威）。另有 `abort` 可撤销换库。

### 为什么停收 3 秒不会丢读数、不会超时

停收的语义只是"**新库**不收"，当前权威库（旧库）仍在每笔读数提交成功后
才返回 ACK。仪器的 200ms 确认承诺由权威库满足；停收期间产生的读数留在
旧库，新库恢复接收后由后台 drain 任务幂等追平，确认换库前再做一次
`(领用号, seq, 压力)` 逐笔核对，不一致则拒绝确认。

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

页面可操作：查看两库容器/读数状态、①启动换库 ②新库停收3秒 ③确认换库、
控制两台仪器领用/归还/模拟迟到上报、按领用号查询已确认读数、查看事件日志。

清理：

```bash
docker compose down -v   # -v 同时删除两个独立数据卷
```

## 无 Docker 环境的本地等价验证

存储层抽象了 Postgres/SQLite 两种驱动。本地模式用**两个独立 SQLite 文件**
等价两个独立容器+数据卷，仪器作为**独立子进程**运行：

```bash
./run_local.sh                 # 启动完整拓扑，网页在 :8000
```

自动化测试（无需任何第三方依赖，Python 3.11 标准库即可）：

```bash
python3 -m unittest tests.test_storage tests.test_concurrency -v
python3 tests/e2e_switch.py    # 端到端：40 项断言，覆盖全部换库场景
```

端到端测试验证内容：200ms 采样零确认超时、重复领用 409、全量迁移、
3 秒停收期间确认不中断、恢复追平、确认后旧库停机、原号查询不缺不重、
原号续报/归还、迟到旧号 409、归还后领新号、两库快照逐笔核对。

## 目录结构

```
app/
  db/schema.py            # 两库共用 DDL（PG / SQLite 双方言）
  db/storage.py           # 库存储封装：领用/归还/读数/幂等合并/快照
  core/runtime.py         # 容器管控：Docker SDK 与本地 stub
  core/orchestrator.py    # 换库状态机、3秒停收、drain 追平、一致性核对
  server.py               # HTTP API + 静态页面
  web/static/             # 换库网页（原生 HTML/JS，无构建）
  Dockerfile
instrument/
  simulator.py            # 模拟仪器：200ms 采样、ACK 截止线、keep-alive
  Dockerfile
tests/                    # 单元、并发竞争、端到端测试
docker-compose.yml        # 5 容器 + 2 独立数据卷
run_local.sh              # 本地等价拓扑启动脚本
```

## 关键 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/checkouts` | 领用夹具，返回全局唯一领用号 |
| POST | `/api/readings` | 凭领用号报读数（幂等，重复 seq 返回重复确认） |
| POST | `/api/returns` | 归还领用单 |
| POST | `/api/switch/start` `/hold` `/confirm` `/abort` | 换库四操作 |
| GET | `/api/checkouts/{no}` | 按原号查领用单与全部已确认读数 |
| GET | `/api/status` | 两库状态、停收窗口、同步轮次、事件日志 |
| * | `/api/instruments/{0,1}/...` | 代理到两台模拟仪器的控制接口 |
