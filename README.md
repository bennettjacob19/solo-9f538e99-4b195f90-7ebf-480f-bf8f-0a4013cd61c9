# 双路恢复 · 定长虚拟盘租约服务

两路恢复程序共用一张**定长虚拟盘**。任一方进度慢时，值班员可以把尾段字节
移交（handoff）给另一方；所有写入都凭**排他字节范围锁**进行，带请求号重试
只返回原结果。服务用 Flask 编写，`docker compose up` 启动，磁盘镜像、锁表、
移交账本全部落在持久卷里，重启后继续可用。

在此之上，操作台提供**字节来源追查（盘面取证）**：填入字节区间即可同时读出
实际盘面与已确认写入账本，按**连续同源区间**列出每段字节的客户端、请求号和
写入方式（普通写入 / 续写），并对写盘中断造成的不符字节标「待核对」。

## 快速开始

```bash
docker compose up --build      # 打开 http://localhost:8000
```

卷 `disk-data` 里保存：

| 文件 | 内容 |
| --- | --- |
| `data/disk.img` | 定长盘面（默认 8192 字节，`DISK_BYTES` 可调） |
| `data/state.db` | SQLite（WAL）：锁、移交账本、暂停写入、各请求的结果缓存，以及**写入来源账本 `write_events`**（每笔确认成功写入的顺序、客户端、请求号、方式、区间与确切字节） |

页面提供申领锁、写盘、读回、暂停写入、继续、移交尾段、移交记录、按序号
回放锁面，以及最上方的**字节区间来源追查**面板。所有动作也可以在命令行用
`curl` 完成，见下文。

想直接看追查效果，先在另一个终端用脚本铺一场「两路交错覆盖」的演示数据
（需要全新卷；脚本只用 Python 标准库）：

```bash
docker compose up -d --build
python3 scripts/demo_forensics.py http://127.0.0.1:8000
# 然后打开操作台，在「字节来源追查 · 盘面取证」里点「示例区间 [0,256)」
```

写盘中断 / 「待核对」的自测不依赖 Docker，可直接跑：

```bash
python3 scripts/simulate_interruption.py --json
```

## 核心语义

**锁（lease）** = `[lo, hi)` 的排他字节范围 + 客户端名。活动锁之间互不重叠。

**写入**必须整笔落在一把**活动锁**内，且这些字节没有被任何其他活动锁占用，
否则整笔拒绝（`status: rejected`），一个字节也不写。

**移交**把原锁在 `split` 处切开：

* 原锁号不变，缩成 `[lo, split)`，原客户端继续用这个锁号写前段；
* 接手方拿到**新锁号**，覆盖 `[split, hi)`；
* 切分与新锁在**同一个 SQLite 事务**里提交，双方范围同时生效；
* 同一个 `request_id` 重试移交只返回原结果，不会再切一次。

**落盘前暂停（hold）**：写入先登记、把内容存进账本，但不碰盘面；此时其他写入、
移交照常进行。继续时按**当前**锁面重新判定：

* 只要范围碰到已移交的字节 → 整笔退回（`status: returned`），不写任何字节；
* 范围完全落在自己当前锁区内 → 写盘；重复继续只返回原结果。

## 字节来源追查（取证）

值班员在操作台最上方的面板填 `lo`/`hi`（或点「示例区间」「全盘」），
`GET /api/forensics?lo=&hi=` 一次返回：

* `hex` / `ascii`：**该小段**的实际盘面（`seek(lo)` 后只读 `hi-lo` 字节，
  不扫整盘）；
* `snapshot.ledger_seq`：本次取到的来源账本确认序号，作为「盘面与来源同一
  时刻」的凭据；
* `segments`：把区间内每个字节按归属做游程合并后的**连续同源区间**，每段含
  `[lo, hi)`、长度、判定与来源；
* `summary`：已溯源 / 未知 / 待核对的字节数。

每段的判定规则：

| 判定 | 含义 | 给出的字段 |
| --- | --- | --- |
| `source`（已溯源） | 盘上字节与**最近一笔覆盖该字节的确认成功写入**记录的值一致 | `source.client_id`、`source.request_id`、`source.method`（`普通写入` / `续写`）、`source.seq`、`source.lease_id` |
| `unknown`（未知） | 没有任何确认写入事件覆盖这些字节（如初始零盘） | — |
| `verify`（待核对） | 盘上字节与最近确认写入所记值**不符**（典型：进程在写盘途中退出，半截字节落盘而该笔事务未提交） | `last_source`（最近确认来源）、`mismatch_count`、`mismatches`（偏移/实际/期望样例） |

来源认定的关键约定：

1. **按确认成功的先后排序**：普通写入（`/api/writes`）与暂停后续写
   （`/api/holds/<id>/continue` 成功）共用一张单调递增的 `write_events`
   账本，`seq` 即确认顺序；查询时后确认的事件覆盖先确认的。
2. **同值也算新写入**： newer 请求即使写出的字节与旧请求完全相同，来源仍记
   新请求号——归属只看确认顺序，不看字节是否变化。
3. **不改来源的动作**：只登记暂停（`/api/holds` 返回 `held`，尚未碰盘）、
   整笔拒绝（`rejected` / 续写时 `returned`）、同一 `request_id` 的重放
   （直接返回缓存结果）都不向 `write_events` 追加记录。
4. **写盘中断**：写入顺序是「盘上写 + `fsync` → 账本插入 → SQLite 提交」，
   且整段在进程内串行锁下完成。进程若在写盘期间退出，未提交的写入不留账本
   事件，盘上可能留下半截新字节；重启后追查时，只有与最近确认写入期望值
   不符的字节被标 `verify`，相符的字节照常归给最近确认来源，无记录的仍为
   `unknown`。
5. **同一时刻**：查询在同一把进程内写锁下读取账本重叠事件与盘段，期间不会
   有确认写入提交，因此一次回答里的盘面与来源线性一致；服务单实例部署。
6. **持久化**：`write_events` 在卷 `disk-data` 的 `state.db` 里，`docker compose
   restart` / 重建容器（不删卷）后来源仍可查。

命令行示例：

```bash
curl -s 'http://localhost:8000/api/forensics?lo=0&hi=256' | python3 -m json.tool
```

中断场景的端到端自测脚本（自动起 worker 子进程在写盘中途 `os._exit(137)`，
再以新 Store 实例模拟重启）：

```bash
python3 scripts/simulate_interruption.py --json
# 关键结果：[8,30) verify 22B；[0,8) 与 [30,64) 仍归 crash-good；[64,128) unknown
```

若要在 Docker 卷上复现「控制台里看到待核对」：

```bash
docker compose down -v                 # 仅演练时清卷；日常重启不要加 -v
docker compose run --rm -v "$PWD/scripts:/srv/scripts:ro" disk \
  python /srv/scripts/simulate_interruption.py --data-dir /data --disk-bytes 8192
docker compose up -d                    # 再开操作台查 [0,128)，可见红色待核对段
```

## HTTP 接口

客户端名走 `X-Client-Id`（或 body 里的 `client_id`），写操作走 `X-Lease-Id`，
所有变更请求带 `X-Request-Id`（或 body 里的 `request_id`）。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/leases` | 申领锁 `{client_id, lo, hi, request_id}` |
| GET | `/api/leases` | 列出全部锁 |
| GET | `/api/leases/<id>` | 单把锁当前区间 |
| DELETE | `/api/leases/<id>` | 释放锁 |
| POST | `/api/leases/<id>/handoff` | 移交尾段 `{to_client, split, request_id}` |
| GET | `/api/handoffs/<request_id>` | 按请求号取移交结果（重启后仍可用） |
| POST | `/api/writes` | 凭锁写盘 `{lo, hi, data_hex \| text, pad_byte, request_id}` |
| POST | `/api/holds` | 同参数，但停在落盘前 |
| GET | `/api/holds` | 列出暂停中的写入 |
| POST | `/api/holds/<request_id>/continue` | 继续（写盘或整笔退回） |
| GET | `/api/leases/<id>/read?lo=&hi=` | 凭锁读回 |
| GET | `/api/disk?lo=&hi=` | 裸读盘面（运维用） |
| GET | `/api/forensics?lo=&hi=` | **字节来源追查**：同一时刻的盘面字节 + 连续同源分段（客户端/请求号/写入方式/未知/待核对） |
| GET | `/api/status` | 锁面、尾段、移交记录、暂停列表 |
| GET | `/api/history?seq=` | 按移交序号回放当时的锁面 |

```bash
# 申领 [0,512)，写入前段
curl -sX POST localhost:8000/api/leases -H 'Content-Type: application/json' \
  -d '{"client_id":"A","lo":0,"hi":512,"request_id":"L1"}'
curl -sX POST localhost:8000/api/writes -H 'Content-Type: application/json' \
  -H 'X-Lease-Id: 1' -d '{"lo":0,"hi":8,"text":"HEADTWO!","request_id":"W1"}'

# 把 [384,512) 交给 B
curl -sX POST localhost:8000/api/leases/1/handoff -H 'Content-Type: application/json' \
  -d '{"to_client":"B","split":384,"request_id":"H1"}'

# B 用新锁号写尾段
curl -sX POST localhost:8000/api/writes -H 'Content-Type: application/json' \
  -H 'X-Lease-Id: 2' -d '{"lo":400,"hi":420,"text":"BTAIL","pad_byte":46,"request_id":"W2"}'

# 同一个移交请求号重试——返回原结果
curl -sX POST localhost:8000/api/leases/1/handoff -H 'Content-Type: application/json' \
  -d '{"to_client":"B","split":384,"request_id":"H1"}'
```

`scripts/demo_handoff.py` 把上面这条链路连同暂停/继续跑一遍：

```bash
docker compose up -d && python3 scripts/demo_handoff.py http://127.0.0.1:8000
```

## 一致性

写入盘面与账本在同一事务里：先 `BEGIN IMMEDIATE` 拿写锁，再写盘 + `fsync`，
最后提交（来源事件 `write_events` 与结果缓存 `write_ops` 在同一事务内插入）。
SQLite 用 WAL + `synchronous=FULL`。进程重启后盘面、锁、移交结果和来源账本
都从卷里恢复，重复请求按 `request_id` 返回缓存的结果。若进程在「写盘之后、
提交之前」退出，盘上可能留下半截写入而账本无该笔事件——`/api/forensics`
正是用盘上字节与最近确认写入载荷的比对把这类字节标成「待核对」。

同一时刻只有一个进程写这份卷——服务是单实例的；多副本需要外部协调锁，
不在本服务承诺范围（见「待补」）。

## 测试

```bash
python3 -m pip install -r requirements.txt pytest
python3 -m pytest -q
```

`tests/test_disk.py` 覆盖原有锁/移交/暂停/幂等/持久化语义；
`tests/test_forensics.py` 覆盖：

* 两路交错覆盖、后确认写入（含字节完全相同）优先定源；
* 暂停登记、拒绝、同号重放、被退回的续写都不产生来源；
* 普通写入与续写按确认序号混合排序、`unknown` 区间与小段查询；
* 重启后 `write_events` 来源仍可查、序号继续递增；
* 写盘中断：`scripts/simulate_interruption.py` 以子进程在真实写盘路径中途
  `os._exit(137)`，重启后只有不符的 22 个字节标 `verify`；
* `/api/forensics` HTTP 形状与参数校验；
* `scripts/demo_forensics.py` 对着真实 HTTP 服务跑完整演示并断言分段；
* 多线程并发写入 + 并发追查时分区始终完整。

两个脚本也可以直接运行：

```bash
python3 scripts/demo_forensics.py http://127.0.0.1:8000   # 需要全新卷上的服务
python3 scripts/simulate_interruption.py [--data-dir DIR] [--json]
```

## 待补 / 已知限制

* **单实例**：SQLite 文件锁只保护一个进程里的多线程；跑多副本要换成
  Postgres 或外部租约服务。
* **盘面回放**：`/api/history` 能回放锁面（谁在哪个序号持有哪些字节），
  不提供整盘按时间点回滚。需要的话得加分块快照或操作日志重放。
* **移交不可撤销**：切分提交后没有"收回尾段"接口，只能由接手方再切回去。
* **无鉴权**：`X-Client-Id` 不受校验，只适合可信内网/演练环境。
* **暂停是服务端状态**：暂停期间进程崩溃，重启后仍可继续（账本在盘上），
  但如果客户端丢了自己的 `request_id` 就没有查询入口，需要值班员从
  `/api/status` 的 `held` 列表里找。
* **容量**：盘面固定 `DISK_BYTES`，不支持热扩容；盘面被改大小时服务启动
  会报错，需显式迁移。
* 前端只做操作台，没有登录与操作审计（交接记录在日志里，但没有操作人字段）。
* **来源账本的起点**：`write_events` 从本版本起记录每笔确认写入的确切字节；
  升级前的历史写入只在 `write_ops`/`holds` 里留有区间与结果、没有逐字节
  载荷，因此不回填来源账本——升级后首次追查时，未被新写入覆盖的旧字节会按
  实际盘面与现有记录呈现为未知/待核对。全新卷（`docker compose down -v`
  后重建）无此问题。
* **「待核对」只做比对**：它表示盘上字节与最近一次确认写入所记值不一致，
  不区分写盘中断、进程被杀、外部改盘或介质损坏；本服务也不提供整盘按时间
  点回滚（需要分块快照或操作日志重放）。
* **崩溃注入钩子**：`Store` 的 `write_fault` 配置（写 N 字节后 `os._exit`）
  仅供 `scripts/simulate_interruption.py` 与测试演练，HTTP 服务从不设置。
* **取证快照的边界**：盘面与来源的同一时刻保证在单进程写锁内成立；若按
  第一条跑多副本，需要把该快照与写入串行化一起放到外部协调层。
