# 阻塞修复交付说明：缩略图生成期间其它排图页可正常确认/标定与整批退回

日期：2026-12-07
范围：环拍排图台上传链路（`app/`）、前端（`app/static/app.js`、模板、样式）、
自测与演示脚本（`tests/`）、文档（`README.md`、本文件）。

---

## 1. 问题现象与复现

现场描述：一批环拍照片正在生成缩略图时，另一个排图页点击**已有角位的
「确认此配对」**会卡住，约 5 秒后报 **500**；在同一窗口保存批次标定更正
同样会 500。

在修复前代码上用确定性慢缩略图钩子（把 `PIL.Image.open` 包成每张 sleep 3s，
模拟相机大照片解码/缩略图耗时）复现，结果与现场一致：

```
baseline ready: version=3, confirmed=[30]
CONCURRENT CONFIRM 60: status=500 latency=5.0s
  payload={'error': 'internal', 'message': '服务器内部错误，详情见服务日志'}
CONCURRENT CALIBRATION: status=500 latency=5.0s
UPLOAD result: status=201 elapsed=12.0s
```

### 根因（两处叠加）

1. **慢 IO 落在 SQLite 写事务内**：旧 `services.add_photos` 在
   `with write_tx(conn)`（一进入就 `BEGIN IMMEDIATE`，持有写锁）里依次做
   魔数校验、写原图、**Pillow 同步生成缩略图**（`imaging.save_photo`）、
   插照片、求解重排、提交。一批大照片的缩略图可能让写事务持续十几秒。
2. **写锁等待超时只有 5s，且未被业务层转换**：`db.connect` 里
   `PRAGMA busy_timeout=5000`。另一页的确认/标定也是 `BEGIN IMMEDIATE`
   写事务，排队 5s 后抛 `sqlite3.OperationalError: database is locked`；
   它不是 `ServiceError`，路由只捕获业务异常，于是走到 Flask 500 处理器。
   前端表现就是按钮「处理中…」卡住，随后收到 500。

读请求（`GET /api/state`、页面）在 WAL 下不被阻塞，所以页面能打开、
能看到旧排图，唯独写操作卡死。

---

## 2. 修复方案：原片暂存 → 短事务整批入账 → 后台缩略图换图

采用需求允许的第二种时序（“原片齐备后先整批入账，用原片预览，之后换成
缩略图，排位照旧”），并把失败原子性做完整：

```
上传请求 /api/upload（或 /ui/upload，表单字段与接口不变）
  │
  ├─ 1. 全部读数/内容纯解析校验（不碰 DB/磁盘）
  ├─ 2. 事务外逐张 save_original()：魔数/大小校验 + 写 uploads/<stem>.<ext>
  │      任一失败 → 删除已写原图 → 400（此时未开事务、未建批次）
  │
  └─ 3. 短写事务 BEGIN IMMEDIATE（关键路径只有 DB + 纯 Python 求解，毫秒级）
         ├─ 按【当前库内 COUNT】重核全站 24 张上限（并发上传在此串行判定）
         ├─ 定位已有批次；或插入新批次（重名/非法/任何后续失败 → 回滚，
         │   新建批次随事务撤销）
         ├─ 插入 photos，thumb_name=NULL、thumb_status='pending'
         ├─ _rearrange()：按最新标定重排；已确认且仍合规的配对硬锁定保留
         └─ COMMIT
         任何异常 → ROLLBACK + 删除本批全部已暂存原图 → 错误响应
  │
  └─ 4. 提交后把 (photo_id, stored_name) 投入 ThumbnailWorker 队列
         单守护线程串行：读原图 → imaging.make_thumbnail()（Pillow，
         含 EXIF 方向/480px/JPEG q82）→ 独立连接单行回写
         thumb_name + thumb_status='ready'/'failed'
         回写不推进 state_version、不重排；快照 thumb_url 在有 thumb_name
         时指向 /media/thumbs/，否则回退 /media/uploads/ 原图
```

前端配合：

- 上传成功后不再 `reload()`，而是用响应快照立即重渲染、清空重建上传行；
  提示“已整批入账 N 张，缩略图后台生成中，当前原图预览”。
- `app.js` 每 3s 轻量轮询 `/api/state`：**版本号或缩略图状态变化**才
  重渲染（另一排图页的上传/更正/确认会在数秒内同步到本页，确认表单里的
  `base_version` 始终最新；旧页 409 核对链原样保留）。
- 角位卡/照片表对 `thumb_status='pending'` 显示旋转标记与
  「缩略图生成中 · 原图预览」角标；状态条显示 `已完成 x/y`；
  pending→0 时提示“已切换缩略图，排位与锁定不变”。
- 批次标定表单增加 `js-calib-form` AJAX 处理（原 `action="/ui/..."`
  原生表单与无 JS 回退保留），保存后无刷新重渲染并提示被解除的确认。

### 为什么这能消除阻塞

- 缩略图（最慢的 Pillow 调用）移出 HTTP 请求线程与所有写事务；上传请求
  现在只写原片（实测 10 张 4200×2800 大图 multipart 入账请求 0.07s）。
- 缩略图回写是 autocommit 单行 UPDATE，持锁毫秒级；`busy_timeout` 提到
  15s；`write_tx` 把锁超时统一转成 `DatabaseBusyError`（HTTP 503，
  `error=database_busy`，事务已回滚），不再裸奔成 500。
- 修复后用第 1 节同一钩子复测：

```
CONCURRENT CONFIRM 60:     status=200 latency=0.0s   （修复前 500 / 5.0s）
CONCURRENT CALIBRATION:    status=200 latency=0.0s   （修复前 500 / 5.0s）
UPLOAD result:             status=201 elapsed=0.0s  （修复前 12.0s）
```

确定性自测里把缩略图钩子阻塞在事件上（worker 停在生成中、不持任何 DB 锁），
实测另一页确认 6ms、标定 6ms、旧版核对 3ms。

---

## 3. 需求逐条对照

| 需求 | 实现与验证 |
| --- | --- |
| 修掉缩略图期间另一页确认卡住/500 | 慢 IO 全部移出写事务 + 后台 worker + busy_timeout 15s + 锁错误转 503；T11 与演示实测确认/标定均毫秒级 200 |
| 做缩略图时另一页可保存标定更正 | T11 在阻塞窗口内 `POST /api/batches/<id>/calibration` → 200，且 R0 0→10 后两处锁定（角差变 10°）全部保留、`invalidated=[]`；jsdom 驱动标定 AJAX 通过 |
| 可按当时排图确认配对 | 入账即排图（原图预览）；页 B 同步最新版本后确认当前角位 → 200 锁定；旧版本提交仍 409 stale 且快速返回（T11、演示第 4 步） |
| 可等缩略图做好再入账，或原片齐备先入账、原图预览后换缩略图、排位照旧 | 实现的是第二种（需求明确允许）：`thumb_status=pending` 时 `thumb_url` 回退原图；worker 完成后回写；轮询自动换图。T11/演示核对换图前后 12 角位 `photo_id` 映射完全相同、`state_version` 不变 |
| 入账时重核全库 24 张上限 | 上限检查在提交事务内对**当前** `COUNT(*)` 执行；T12-R2 满 24 后新批 3/2 张 → 400；T12-R3 两个并发各 12 张（库内已有 12）→ `{201,400}`，恰一个获胜，最终 24 张 |
| 按最新标定重排、保留仍合规确认 | 复用 `_rearrange`/求解器硬锁定逻辑；T11 标定后 0°/30° 锁定按新标定重算仍 ≤20° 而保留；既有 75 项断言全绿（含标定平移解除失效锁定等） |
| 任一原片保存失败 → 清单/排图不显示、新批次一并退回 | 原片保存全在事务前；混合批次第 2 张非图片 → 400，照片/批次计数为 0、`uploads/`、`thumbs/` 为空、DB 无行（T12-R1，演示第 6 步磁盘核对） |
| 整批无法入账 → 同上回滚 | 事务内上限/重名/批次不存在/求解异常任一失败即 ROLLBACK（新批次插入撤销）+ 清理暂存文件；T12-R2（上限）、R4（白盒让 `_rearrange` 抛 RuntimeError → 500 且库与磁盘全空、随后新应用上传正常） |
| 别页已办成的更正和确认照留 | 回滚只清理本批暂存文件与本事务写入；其它批次/确认由 `_rearrange` 锁定保留；T11/T12-R2/R3 与演示第 7 步均核对 0°/30° 锁定在退回后仍在 |
| 沿用上传表单和接口 | `POST /api/upload`（`photos`+`readings` 或逐行 `photo_N`+`reading_N`）与 `POST /ui/upload` 字段、`{ok,added,snapshot}` 响应保持兼容（仅新增 `batch_id/thumb_pending/thumb_jobs`）；`IngestOutcome` 仍支持旧的 `result, added = add_photos(...)` 二元解包；无 JS 原生表单路径保留 |
| Docker Compose 启动、两个排图页演示 | Compose 文件经 Compose v2.32.4 `config` 校验（默认 8000、`HOST_PORT=18080` 渲染正确）；因本沙箱无 Docker 守护进程，改用**与 Dockerfile CMD 完全一致**的 Gunicorn 1 worker/8 threads + requirements 固定版本依赖起服务，运行 `tests/demo_two_pages.py` 两个页面客户端全流程（24 项核对全过）与 jsdom 双页交互（16 项全过）。目标机器上的 Compose 复现命令见第 5 节 |
| 交付前核对改动 + 自测 + 写明结果/待补 | 见第 4、6 节与本报告；全套 117 项进程内断言、56 项 live HTTP 断言均通过 |

---

## 4. 改动清单

### 新增

- `app/thumbnail_worker.py`：`ThumbnailWorker` 单守护线程队列；
  启动扫描 `thumb_status='pending'` 恢复任务（容器中途重启可补缩略图）；
  独立 SQLite 连接逐张生成/回写；`get_worker()` 供服务层入队。
- `tests/demo_two_pages.py`：两个排图页并发 + 整批退回的端到端演示/核对脚本，
  支持 `--live http://localhost:8000`（对接 Compose）与 `--spawn`（本机 Gunicorn）。
- `FIX_REPORT.md`：本文件。

### 修改

- `app/imaging.py`：拆出 `save_original()`（只校验+写原图）与
  `make_thumbnail(data, stem)`（单独生成缩略图，失败返回 None）；
  新增 `upload_dir()/thumb_dir()/delete_upload_only()`；`save_photo()`
  保留为同步组合供兼容。
- `app/db.py`：`photos` 增加 `thumb_status TEXT CHECK in
  ('pending','ready','failed')` 与索引；`init_db()` 增加旧库
  `ALTER TABLE ADD COLUMN` 轻量迁移（已实测带 CHECK 的 ALTER 可用）；
  `busy_timeout` 5000→15000。
- `app/__init__.py`：应用工厂启动并挂载 `ThumbnailWorker`
  （`app.extensions["thumb_worker"]`，守护线程随进程退出）。
- `app/services.py`：
  - 新增 `DatabaseBusyError`（503/`database_busy`）；`write_tx` 统一把
    锁等待超时转为该异常并保证 ROLLBACK；
  - 重写 `add_photos()` 为「纯校验 → 事务外暂存原图 → 短事务重核上限/
    建批/插照片/重排/提交 → 入队缩略图」，失败路径统一回滚 + 清理；
    返回 `IngestOutcome`（兼容旧二元解包）；
  - `photo_public()` 增加 `thumb_status`；`build_snapshot()` 增加
    `thumb_jobs={pending,ready,failed,total}` 与 `stats.thumb_pending/thumb_failed`。
- `app/routes.py`：`/api/upload` 返回新增 `batch_id/thumb_pending/thumb_jobs`；
  `/ui/upload` 成功/失败 flash 明确“整批入账/整批退回”语义；
  其余路由不变（503 经既有 `_api_error` 输出 JSON）。
- `app/templates/index.html`：上传面板说明新时序；表单底部新增
  `#thumb-status` 状态条；批次标定表单加 `js-calib-form`。
- `app/templates/_slot_card.html`：pending 照片角位卡显示 spinner 角标
  与 `data-thumb-status`。
- `app/static/app.js`：缩略图状态渲染、3s 跨页同步轮询（版本/缩略图签名
  变化才重渲染、完成提示一次）、上传成功后重置行且不整页 reload、
  `handleCalibration()` AJAX 标定、委托接线、首屏状态条初始化。
- `app/static/app.css`：`.thumb-job-status`、`.thumb-spinner` 旋转动画、
  `.thumb-pending-tag` 等样式（尊重 `prefers-reduced-motion`）。
- `tests/selftest.py`：新增 T11（阻塞式缩略图钩子下的跨页确认/标定/旧版
  拦截/换图排位保持，21 项）与 T12（R1 坏原片退回、R2 上限退回、
  R3 并发上限竞争、R4 入账异常回滚、R5 恢复后可用，共 21 项）；
  全套由 75 项增至 **117 项**。

### 未改但已核对

`Dockerfile`、`docker-compose.yml`、`requirements.txt`（无新增依赖：
后台线程/队列均为标准库）、`geometry.py`、`solver.py`、`wsgi.py`、
`base.html`、`tests/run_selftest.sh`、`.env.example`。

---

## 5. 在 Docker Compose 上复现“两个排图页”演示（目标机器）

```bash
# 1) 启动（本仓库根目录；需要 Docker 守护进程）
docker compose up --build -d
curl -s http://localhost:8000/healthz          # {"status":"ok"}

# 2) 跑既有全套 live HTTP 自测（56 项，含 multipart/缩略图/WAL）
./tests/run_selftest.sh --live http://localhost:8000
# 或：python3 tests/selftest.py --live http://localhost:8000

# 3) 两个排图页并发 + 整批退回演示（在宿主机用装有 requests、Pillow 的
#    Python 运行；Pillow 已是 requirements 固定依赖）
python3 -m pip install -r requirements.txt requests
python3 tests/demo_two_pages.py --live http://localhost:8000
# 脚本会：页A 传 12 张基线 + 10 张大照片；页B 在缩略图生成窗口确认 30°、
# 更正标定 R0=0→10、旧版本提交被 409 拦截；等待缩略图换图并核对排位；
# 再演示坏原片整批退回与 24 上限整批退回（对接 Compose 时跳过服务端磁盘断言）。

# 4) 浏览器人工演示：开两个标签页都访问 http://localhost:8000
#    标签页 A 上传一批环拍照片（可多选大照片并逐行填读数）；
#    标签页 B 观察状态条“缩略图后台生成中”，同时点「确认此配对」、
#    在批次卡片改 R0/转向并保存——均应即时成功；A 页状态条随后变为
#    “缩略图已全部就绪”，卡片图片自动换成缩略图，角位与锁定不变。
```

端口改映射：`HOST_PORT=18080 docker compose up --build -d`，
演示 URL 相应改为 `http://localhost:18080`。

---

## 6. 本环境实测结果（2026-12-07，沙箱内执行）

> 沙箱**没有 Docker 命令/守护进程/socket，也没有 sudo**；系统 Python 3.11.2
> 无 pip/Flask。我用独立 `uv` 拉取的 venv 安装了 `requirements.txt`
> 中**完全相同的固定版本**（Flask 3.1.1、gunicorn 23.0.0、Pillow 11.3.0）
> 外加 `requests`（仅 live 驱动/演示脚本使用），以与 Docker CMD 相同的
> Gunicorn 参数（`--workers 1 --threads 8 --bind 127.0.0.1`、timeout 120）
> 做真实网络栈验证。

1. **修复前复现**（`/tmp/ring-repro/repro_block.py`，慢缩略图钩子）：
   并发确认 60° → `500`，耗时 **5.0s**；并发标定 → `500`，**5.0s**；
   上传耗时 12.0s。
2. **修复后同一复现脚本**：确认 → `200`（约 0.0s）、标定 → `200`（约 0.0s）、
   上传 → `201` 0.0s；最终 `confirmed=[30,60]`。
3. **进程内全套自测**：`python3 tests/selftest.py`
   → `==== 结果：117 通过，0 失败 ====`（原 75 项全部保持通过，新增 42 项）。
   `PATH=/tmp/ring-venv/bin:$PATH bash tests/run_selftest.sh` 同样 117/0。
4. **真实 Gunicorn + HTTP live 自测**：独立 `DATA_DIR`、端口 8123，
   `python3 tests/selftest.py --live http://127.0.0.1:8123`
   → `==== 结果：56 通过，0 失败 ====`；Gunicorn 访问日志无 5xx，
   错误日志无 traceback/`database is locked`；日志可见后台 worker 生成的
   `/media/thumbs/<stem>.jpg` 200。
5. **两个排图页演示脚本**：`python3 tests/demo_two_pages.py --spawn --port 8124`
   （脚本自行拉起同参数 Gunicorn + 临时 DATA_DIR）→
   `==== 演示核对：24 通过，0 失败 ====`。关键实测：
   - 观察到 `thumb_jobs.pending>0` 的后台生成窗口（采样时 pending=9）；
   - 窗口内页 B 确认 30°：**HTTP 200，6 ms**；标定更正 R0=0→10：
     **HTTP 200，8 ms**，`invalidated=[]`，0°/30° 锁定保留（角差均 10°）；
   - 旧版本 v3 提交 60°：**HTTP 409 stale，4 ms**；
   - 10 张 4200×2800 JPEG 的上传请求 0.07s 返回 201；
   - 缩略图就绪后 10 张新照片 `thumb_url` 均为 `/media/thumbs/`、
     缩略图 HTTP 200 `image/jpeg`；换图前后 12 角位映射一致、版本停在 v6；
   - 磁盘核对 `uploads/` 22 个原图 = 照片数 22、`thumbs/` 22 张；
   - 坏原片整批 → 400，照片数/批次列表/uploads 文件数均不变，
     新批次未出现；22+3 超过 24 → 400 且提示上限，超限新批回滚、
     3 个暂存文件清理，0°/30° 确认仍在。
   - 另外按文档中的 Compose 复现方式，在 **127.0.0.1:8000**（Compose
     默认映射端口）以相同 Gunicorn 参数起服务并执行
     `demo_two_pages.py --live http://127.0.0.1:8000`：
     **21 项 live 模式核对全部通过（DEMO_EXIT=0）**（`--live` 跳过 3 项
     服务端磁盘断言），Gunicorn 访问日志 **5xx 计数为 0**。
6. **前端 jsdom 运行时**（jsdom 24 + Node v22，加载真实 Gunicorn 页面与
   真实 `app.js`，注入 fetch）：状态驱动脚本 16 项核对全过
   （`JSDOM_RUNTIME_OK`）：首屏 12 卡片/版本一致/状态条；添加行 3→4；
   提交确认后卡片 `is-confirmed`、版本 +1、成功提示；标定 AJAX 成功、
   版本再 +1；3s 轮询后卡片仍 12、锁定数正确；**无任何窗口脚本错误**。
   `node --check app/static/app.js` 通过；`python3 -m py_compile app/*.py
   wsgi.py tests/selftest.py tests/demo_two_pages.py` 全部通过。
7. **Compose 校验**：下载官方独立二进制 `docker-compose` v2.32.4 执行
   `docker-compose -f docker-compose.yml config` 通过，服务/卷/健康检查/
   环境变量正确；`HOST_PORT=18080` 时端口渲染为 `published: "18080" → 8000`。

---

## 7. 待补事项 / 如实说明

1. **未在本沙箱实际执行 `docker compose up --build`**：环境中没有 docker/
   docker-compose 命令、没有 `/var/run/docker.sock`、无 sudo，也没有
   可用的容器守护进程；因此 Docker 镜像构建与 Compose 网络下的浏览器
   人工走查未在本机发生。已做的等价验证：Compose 文件经官方 v2.32.4
   `config` 校验；应用以 Dockerfile 内固定的同版本依赖、同一条 Gunicorn
   命令完成 live 自测与两页演示。**建议在有 Docker 的机器按第 5 节跑一遍
   `docker compose up --build -d` + `run_selftest.sh --live` +
   `demo_two_pages.py --live http://localhost:8000`**（新代码无新依赖，
   镜像构建不受影响；`app/thumbnail_worker.py` 位于 `COPY app ./app` 内）。
2. 演示脚本 `tests/demo_two_pages.py` 依赖 `requests` 与 `Pillow`
   （生成大尺寸夹具图；Pillow 本就是项目依赖，`requests` 仅演示/驱动用）。
   对接已运行的 Compose 服务时在宿主机运行即可；也可直接用两个真实浏览器
   标签页按第 5 节第 4 步人工演示。
3. 前端跨页同步为 3s 轮询（小工具、单 worker SQLite，足够）；未引入
   WebSocket/SSE。若未来多实例部署，后台缩略图 worker 与轮询需改为
   队列/共享任务表（当前单 Compose 服务单 worker 内只有一个 worker 线程，
   且启动恢复逻辑保证重启不丢任务）。
4. 缩略图生成失败只标记 `thumb_status='failed'` 并回退原图预览，不阻断
   入账（沿用原“缩略图失败不影响原图入库”的设计）；目前没有手动
   “重试生成缩略图”按钮，必要时可删行重传或后续加管理动作。
5. 沿用既有边界：读数仍只接受整度；单展品 ≤24 张/12 角位、无登录鉴权
   （公网部署需设置强 `SECRET_KEY` 并置于反向代理/访问认证之后）。
6. 未用真实相机原片与真实桌面浏览器做人工视觉走查；大图夹具由 Pillow
   生成，jsdom 验证了事件与渲染逻辑，视觉细节建议在目标 Docker 环境
   用真实环拍照片过目。
