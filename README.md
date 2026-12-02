# 单场考试统分接口（FastAPI + SQLite）

纸质答卷按题扫描后的统分服务：录入扫描页、凭页号交分、带原考号核对的同题对调，
以及按考号分批、快照一致的总分/待阅题查询。

## 1. 已实现功能与业务规则

| 规则 | 实现方式 |
| --- | --- |
| 录入扫描页（页号、题号、考号） | `POST /pages`；页号全局唯一；`UNIQUE(student_no, question_no)` 保证同一考号每题只录一页，冲突返回 409 |
| 阅卷员凭页号交分 | `POST /scores`；页不存在 404，每页至多一次分（重复 409），分值不可为负 |
| 分记在页上，已交/晚交都算给当前所属考生 | 分数挂在 `scores.page_no` 上，对调只改 `pages.student_no`，历史分随页走、对调后新交的分按新归属统计 |
| 对调同题两页须带核对过的原考号 | `POST /swaps`；页不存在、两页不同题、任一原考号与当前归属不符，一律 422 **整笔拒绝**（单事务回滚，两页归属都不变） |
| 按考号分批查总分和待阅题 | `POST /query-sessions` 创建会话并首批取数；`GET /query-sessions/{id}?offset=&limit=` 翻页 |
| 整次查分以首批取数时为准 | 会话创建时打开 SQLite 只读快照事务（WAL），后续批次始终读同一快照，返回固定 `snapshot_at` |
| 翻页期间可继续交分和对调 | WAL 读不阻塞写；写操作经进程锁 + `BEGIN IMMEDIATE` 串行化，与快照读完全并发 |
| 另开查询取当前结果 | 新建会话即取最新快照；旧会话不受影响 |
| 教务核对纸卷后确认缺答 | `POST /missing-answers`；已有扫描页 409；同一考号同题重复确认返回原确认号（200） |
| 查分单列缺答、计零分 | 缺答进入 `missing_answers`，不进 `pending_questions`、不计总分；已开的快照会话继续按首批状态翻页 |
| 凭确认号补录漏扫页 | `POST /pages` 带 `confirmation_no`；考号与题号须与确认一致、确认仍为缺答，转入后该题变待阅 |
| 普通录页不得绕过已确认缺答 | 不带确认号录入已确认缺答的考号+题号返回 409 |
| 补录失败保持原状 | 校验与写入同一写事务，任一失败整笔回滚：原缺答与已录页均不变 |
| 补录回执幂等且跨重启有效 | 首次成功补录落 `supplement_receipts`；交分、对调、重启后原请求重发仍返回首次回执（200） |
| 同一确认号换身份重发须拒绝 | 已用确认号若页号/考号/题号任一不同，返回 409 |
| Docker Compose 启动、`/docs` 演示 | 见下文 |

### 关键设计

- **WAL 快照**：`PRAGMA journal_mode=WAL`，查分会话持有长事务连接，快照固定在建会话时刻；写者不会被读者阻塞。
- **写串行化**：进程内 `write_lock` + `BEGIN IMMEDIATE`，所有录入/交分/对调在单写事务内完成，杜绝写竞争和半成功状态。
- **三步对调**：SQLite 的 `UNIQUE(student_no, question_no)` 不支持延迟约束，直接互换会瞬时撞唯一键，
  因此先用唯一哨兵值挪开 A 页，再依次更新 B、A，整个过程仍在同一事务内。
- **会话表**：查分会话存内存（含快照连接），支持 `DELETE` 主动释放；上限 100 个，超出淘汰最旧会话。
- **缺答与补录共存于原卷**：`missing_answers` 存确认号与状态，`pages.supplement_of` 标出补录页，
  `supplement_receipts` 存首次回执；都在同一 SQLite 卷内，启动时 `init_db()` 幂等建表并对
  旧卷做列级迁移（`ALTER TABLE pages ADD COLUMN supplement_of`），不删旧数据。
- **补录与回执**：补录校验（确认号存在、身份一致、仍缺答、页号与同考号同题不冲突）与写入、
  状态翻转、回执落库全在同一写事务内，失败整笔回滚；回执一旦写入即优先返回，故交分、对调、
  重启都不影响原请求重发的回执。

## 2. 启动方式

### Docker Compose（推荐）

```bash
docker compose up --build
# 服务: http://localhost:8000  文档: http://localhost:8000/docs
# SQLite 数据持久化在命名卷 exam-data（容器内 /data/exam.db）
```

### 本地直接运行

```bash
python3 -m venv .venv && . .venv/bin/activate
# 无 pip 的环境可先: curl -sS https://bootstrap.pypa.io/get-pip.py | .venv/bin/python
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 3. API 一览

| 方法/路径 | 说明 |
| --- | --- |
| `POST /pages` | 录入扫描页 `{page_no, question_no, student_no}`；带 `confirmation_no` 即凭确认号补录 |
| `POST /missing-answers` | 确认缺答 `{student_no, question_no}`，返回 `confirmation_no` |
| `POST /scores` | 凭页号交分 `{page_no, score}` |
| `POST /swaps` | 对调同题两页 `{page_a, page_b, student_a, student_b}`，原考号核对 |
| `POST /query-sessions` | 创建查分会话（首批取数即固定快照），返回 `session_id`、`snapshot_at`、首批结果 |
| `GET /query-sessions/{session_id}?offset=0&limit=50` | 按批翻页，读同一份快照 |
| `DELETE /query-sessions/{session_id}` | 关闭会话、释放快照连接 |
| `GET /overview` | 演示辅助：全部页的当前归属与交分现状 |
| `GET /health` | 健康检查 |

查分结果中：`total_score` 为该考生当前名下所有已交页分值之和；`pending_questions`
为已录入但还没有任何一页交分的题号；`missing_answers` 为教务已确认、尚未补录的缺答
（计零分，不混入待阅）；未录入过的考号返回 `registered=false`、总分 0。

## 4. 在 /docs 演示的完整流程

打开 `http://localhost:8000/docs`，按顺序调用：

1. **录入 4 页**（`POST /pages`，点 Try it out）：
   - `{"page_no":"p-1","question_no":"Q1","student_no":"S1"}`
   - `{"page_no":"p-2","question_no":"Q1","student_no":"S2"}`
   - `{"page_no":"p-3","question_no":"Q2","student_no":"S1"}`
   - `{"page_no":"p-4","question_no":"Q2","student_no":"S2"}`
2. **交分**：`POST /scores` → `{"page_no":"p-1","score":10}`
3. **对调被拒**：`POST /swaps` 故意带错原考号
   `{"page_a":"p-1","page_b":"p-2","student_a":"S9","student_b":"S2"}`
   → 422「原考号核对失败……整笔拒绝」；再调 `GET /overview` 可见 p-1/p-2 归属未变。
4. **正确对调**：`{"page_a":"p-1","page_b":"p-2","student_a":"S1","student_b":"S2"}`
   → 200，p-1 归 S2、p-2 归 S1，已交的 10 分随 p-1 归 S2。
5. **晚交分**：`POST /scores` → `{"page_no":"p-2","score":7}`，该分记给当前所属 S1。
6. **创建查分会话**：`POST /query-sessions` → `{"student_nos":["S1","S2"]}`，
   记下返回的 `session_id` 与 `snapshot_at`，首批可见 S1=7、S2=10。
7. **查分途中交分**：再调 `POST /scores` → `{"page_no":"p-3","score":5}`。
   然后 `GET /query-sessions/{session_id}?offset=0&limit=1` 翻旧会话——
   S1 仍是 7、`snapshot_at` 不变；另调 `POST /query-sessions` 开新会话——
   S1 变为 12（7+5），即取当前结果。

### 缺答确认与补录（新增）

8. **确认缺答**：`POST /missing-answers` → `{"student_no":"S3","question_no":"Q1"}`，
   返回 `confirmation_no`（如 `e405f6…`）。再调一次同样的请求 → 200 返回**同一个**确认号。
   若该考号该题已有扫描页 → 409。此时 `POST /pages` 不带确认号录入 S3/Q1 → 409。
9. **查分单列缺答**：`POST /query-sessions` → `{"student_nos":["S3"]}`，
   `missing_answers` 含 Q1，`total_score` 为 0，`pending_questions` 不含 Q1。
10. **补录冲突**：`POST /pages` 带伪造确认号，或带 `confirmation_no` 但考号/题号对不上
    → 422；原缺答仍在、已录页不变。普通页号冲突 → 409 同样不产生补录页。
11. **成功补录**：`POST /pages`
    `{"page_no":"p-31","question_no":"Q1","student_no":"S3","confirmation_no":"<确认号>"}`
    → 201 回执；再查分，S3 的 `missing_answers` 清空、`pending_questions=["Q1"]`。
12. **补录后交分并与其他页对调**，然后原样重发第 11 步请求 → 200 返回首次回执，
    页归属保持对调后的结果、不会被再次改写；同一确认号换页号重发 → 409。
    重启服务后再重发，仍返回同一回执（回执落 `supplement_receipts` 表）。

## 5. 测试与实测结果

- 单元/接口测试：`pytest tests/ -q` → **29 passed**
  （原 17 项之外新增：缺答确认/已有页拒绝/重复确认原号、查分单列缺答计零分、
  补录转待阅、身份不符拒绝、补录失败保持原状、普通录页拒绝、对调后重发原回执、
  换身份重发拒绝、重启后回执仍有效、快照会话跨补录保持首批状态等）。
- 端到端实测：本机以真实 uvicorn 进程启动，运行 `python scripts/smoke_test.py`
  → **56 项检查全部通过**，其中包含题目要求的两个重点：
  - **补录冲突**：伪造确认号 422、身份对不上 422，均不生成补录页、原缺答仍在；
    补录页号冲突 409，已录页不受影响；
  - **对调后重发**：补录页交 8 分并与其他页对调后，原请求重发返回 200 与首次回执，
    对调结果不被覆盖。
- **重启验证**：停掉 uvicorn、用同一 SQLite 卷重启，`python scripts/smoke_test.py --replay`
  → **3 项全部通过**（同一确认号重发仍返回原回执与 `registered_at`）。
- **旧卷兼容**：用改动前版本建库并写入一页一分，再用新版本 `init_db()` 打开并启动服务，
  列级迁移成功、原数据可正常查分。

## 6. 未完成项 / 已知边界

- **未在真实 Docker 中验证**：当前环境未安装 Docker/Compose，`Dockerfile` 与
  `docker-compose.yml` 已按标准编写但未实际构建运行；功能已用本地 uvicorn 等价验证
  （含旧数据卷迁移、重启后回执复现）。本机以 `python3 -m pip --user` 安装依赖后运行。
- **补录页尚无独立撤分/改归属回执**：补录后若再走普通对调，仍按现有对调规则处理；
  回执只保证“原请求重发返回首次结果”，不追溯后续人工改动。
- 无鉴权/多用户角色控制（接口未区分阅卷员、教务身份），适合受信内网单场考试场景；
  确认号是补录唯一凭据，泄露即可被用于补录，需在内网/网关层限制。
- 查分会话保存在进程内存，服务重启会丢失（数据本身在 SQLite 卷中不受影响）；
  多副本部署需改用集中式会话存储或把快照标识落到数据库。
- 不支持改分/撤分：每页只记一次分，录错需人工处理数据库。
- 时间戳采用 UTC ISO 字符串；前端展示需自行转时区。
