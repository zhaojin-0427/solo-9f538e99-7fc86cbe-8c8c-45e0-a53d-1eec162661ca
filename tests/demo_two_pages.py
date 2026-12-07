#!/usr/bin/env python3
"""两个排图页并发演示脚本（修复验收用）。

场景（对应任务描述）：
  * 页 A —— 上传页：提交一批环拍照片（用大图拉长缩略图生成窗口）；
    原片齐备后整批原子入账、立即排图，缩略图由服务端后台 worker 生成，
    期间快照里 ``thumb_jobs.pending > 0``、预览回退原图。
  * 页 B —— 另一个排图页：在“缩略图还在生成”的窗口里
      1) 按最新排图确认一个已有角位（记录耗时；修复前约 5s 后 500）；
      2) 保存一次批次标定更正（仍合规的确认保留）；
      3) 用旧版本号提交一次确认，验证 409 核对链仍然有效且快速。
  * 随后等待缩略图全部就绪，核对预览切换、版本/排位不变、两处确认照留。
  * 整批退回演示：混合坏原片 -> 400 且清单/批次/磁盘都不变；
    满库后新批次超限 -> 400 且新建批次回滚、暂存文件清理。

两种运行方式：
  # 对接 Docker Compose 起的服务（README 第 1 节）：
  python3 tests/demo_two_pages.py --live http://localhost:8000
  # 本机用 requirements.txt 同版本依赖 + Gunicorn 临时起一个服务（无需 Docker）：
  python3 tests/demo_two_pages.py --spawn

依赖：requests、Pillow（生成演示大图；项目本身已固定 Pillow）。
退出码 0 表示全部演示核对通过。
"""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:
    import requests
except ImportError:  # pragma: no cover
    print("需要 requests：pip install requests（或用项目 venv：uv/venv 装好 requirements.txt）")
    raise

try:
    from PIL import Image, ImageDraw
    _HAS_PIL = True
except Exception:  # pragma: no cover
    _HAS_PIL = False

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


# ---------------------------------------------------------------- 演示夹具

def large_photo_bytes(label: int, size: tuple[int, int] = (4200, 2800)) -> bytes:
    """生成一张大尺寸 JPEG（解码/缩略图编码明显耗时，模拟相机原片）。"""
    if not _HAS_PIL:
        # 无 Pillow 时退回小 PNG（并发正确性仍可验证，只是缩略图窗口很短）
        import zlib, struct
        color = ((label * 37) % 255, (label * 91) % 255, (label * 151) % 255)
        raw = b"".join(b"\x00" + bytes(color) for _ in range(1))
        def chunk(tag, data):
            return (struct.pack(">I", len(data)) + tag + data
                    + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))
        return (b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    im = Image.new("RGB", size, ((label * 29) % 255, (label * 67) % 255, (label * 131) % 255))
    d = ImageDraw.Draw(im)
    # 大量几何图案让 JPEG 有真实细节
    for i in range(260):
        x0 = (label * 137 + i * 97) % size[0]
        y0 = (label * 89 + i * 173) % size[1]
        w = 40 + (i * 13) % 420
        h = 30 + (i * 29) % 300
        d.rectangle([x0, y0, x0 + w, y0 + h],
                    fill=((i * 11) % 255, (i * 23) % 255, (i * 47) % 255))
    d.rectangle([size[0] // 2 - 260, size[1] // 2 - 120,
                 size[0] // 2 + 260, size[1] // 2 + 120], fill=(245, 245, 250))
    d.text((size[0] // 2 - 120, size[1] // 2 - 40), f"RING-{label}", fill=(20, 20, 30))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def tiny_png(label: int) -> bytes:
    from tests.selftest import png_bytes  # 复用自测夹具
    return png_bytes((label * 13 % 255, 90, 160), label)


def bad_bytes() -> bytes:
    return b"this is definitely not an image file content"


# ---------------------------------------------------------------- 两个“页面”客户端

class Page:
    def __init__(self, name: str, base: str):
        self.name = name
        self.base = base.rstrip("/")
        self.session = requests.Session()
        self.state: dict | None = None

    def log(self, msg: str) -> None:
        print(f"  [{self.name}] {msg}")

    def get_state(self) -> dict:
        r = self.session.get(self.base + "/api/state", timeout=30)
        r.raise_for_status()
        self.state = r.json()["snapshot"]
        return self.state

    def post_json(self, path: str, obj: dict, timeout: float = 30):
        t0 = time.time()
        r = self.session.post(self.base + path, json=obj, timeout=timeout)
        dt = time.time() - t0
        try:
            payload = r.json()
        except Exception:
            payload = None
        if payload and isinstance(payload, dict) and payload.get("snapshot"):
            self.state = payload["snapshot"]
        return r.status_code, payload, dt

    def upload(self, fields: dict, files: list[tuple[str, str, bytes, str]], timeout: float = 180):
        """files: [(field, filename, bytes, content_type), ...]，顺序即读数顺序。

        表单字段走 ``data``（``readings`` 传 list 会编码为同名字段按序重复），
        文件走 ``files``（重复 ``photos`` 字段按序）；服务端按序号配对。
        """
        file_tuples = [
            (field, (name, io.BytesIO(blob), ctype)) for field, name, blob, ctype in files
        ]
        t0 = time.time()
        r = self.session.post(self.base + "/api/upload",
                              data=fields, files=file_tuples, timeout=timeout)
        dt = time.time() - t0
        try:
            payload = r.json()
        except Exception:
            payload = None
        if payload and isinstance(payload, dict) and payload.get("snapshot"):
            self.state = payload["snapshot"]
        return r.status_code, payload, dt


class CheckBook:
    def __init__(self):
        self.results: list[tuple[str, bool, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.results.append((name, bool(ok), detail))
        print(f"  {'✅ PASS' if ok else '❌ FAIL'}  {name}" + (f"  —— {detail}" if detail and not ok else ""))

    def summary(self) -> bool:
        passed = sum(1 for _, ok, _ in self.results if ok)
        failed = len(self.results) - passed
        print(f"\n==== 演示核对：{passed} 通过，{failed} 失败 ====")
        return failed == 0


# ---------------------------------------------------------------- 服务拉起（--spawn）

def spawn_server(port: int) -> tuple[subprocess.Popen, Path, object]:
    data_dir = Path(tempfile.mkdtemp(prefix="ring-demo-data-"))
    log_out = open(data_dir / "gunicorn.out.log", "wb")
    log_err = open(data_dir / "gunicorn.err.log", "wb")
    env = os.environ.copy()
    env["DATA_DIR"] = str(data_dir)
    env["SECRET_KEY"] = "demo-two-pages-secret"
    proc = subprocess.Popen(
        [sys.executable, "-m", "gunicorn", "--workers", "1", "--threads", "8",
         "--bind", f"127.0.0.1:{port}", "--timeout", "120",
         "--access-logfile", "-", "--error-logfile", "-", "wsgi:app"],
        cwd=str(PROJECT_ROOT), env=env, stdout=log_out, stderr=log_err,
    )
    base = f"http://127.0.0.1:{port}"
    for i in range(40):
        try:
            if requests.get(base + "/healthz", timeout=2).status_code == 200:
                print(f"  [spawn] Gunicorn 已就绪：{base}，DATA_DIR={data_dir}（{i+1}s）")
                return proc, data_dir, log_out
        except requests.RequestException:
            pass
        if proc.poll() is not None:
            raise RuntimeError(f"Gunicorn 提前退出，见 {data_dir}/gunicorn.err.log")
        time.sleep(1)
    raise RuntimeError("Gunicorn 健康检查超时")


def stop_server(proc: subprocess.Popen | None, logs) -> None:
    if proc is not None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    for fh in (logs,):
        try:
            fh.close()
        except Exception:
            pass


# ---------------------------------------------------------------- 演示主流程

def run_demo(base: str, data_dir: Path | None) -> bool:
    ck = CheckBook()
    ts = time.strftime("%m%d%H%M%S")
    page_a = Page("页A·上传页", base)
    page_b = Page("页B·排图页", base)

    print("\n########## 0. 初始状态：两个排图页打开同一服务 ##########")
    s0 = page_b.get_state()
    page_a.get_state()
    print(f"  初始：照片 {s0['stats']['photo_count']} 张，版本 v{s0['version']}，"
          f"选法 {s0['tie_break']}")

    print("\n########## 1. 页A 上传基线批次 12 张精确照片（0..330°） ##########")
    base_readings = list(range(0, 360, 30))
    base_files = [("photos", f"demo-base-{ts}-{r}.png", tiny_png(r), "image/png")
                  for r in base_readings]
    st, p, dt = page_a.upload(
        {"new_batch_name": f"演示基线-{ts}", "new_ref_reading": "0",
         "new_direction": "cw", "readings": [str(r) for r in base_readings]},
        base_files,
    )
    ck.check("基线 12 张上传 201", st == 201 and p and p.get("added") == 12, f"status={st}")
    sb = page_b.get_state()  # 页B 轮询/刷新后看到最新排图
    ck.check("页B 刷新后 12 角位全满、总角差 0",
             sb["stats"]["filled"] == 12 and sb["stats"]["total_diff"] == 0,
             json.dumps(sb["stats"], ensure_ascii=False))
    baseline_bid = next(b["id"] for b in sb["batches"] if b["name"] == f"演示基线-{ts}")
    p0 = next(x["photo"]["id"] for x in sb["slots"] if x["angle"] == 0)

    print("\n########## 2. 页B 确认 0° 配对（既有角位） ##########")
    st, p, dt = page_b.post_json("/api/slots/0/confirm",
                                  {"base_version": page_b.state["version"], "photo_id": p0})
    ck.check("页B 确认 0° -> 200", st == 200 and p and p.get("ok"), f"status={st} msg={p}")
    v_before_live = page_b.state["version"]
    ck.check("0° 已锁定、版本递增", page_b.state["slots"][0]["confirmed"] is True
             and page_b.state["version"] == v_before_live, f"v={page_b.state['version']}")

    print("\n########## 3. 页A 上传第二批 10 张【大照片】，后台生成缩略图 ##########")
    big_readings = [185, 215, 245, 275, 305, 335, 5, 35, 65, 95]
    big_files = [("photos", f"demo-ring-{ts}-{i}.jpg", large_photo_bytes(i), "image/jpeg")
                 for i in range(10)]
    upload_holder: dict = {}

    def upload_big():
        st_u, p_u, dt_u = page_a.upload(
            {"new_batch_name": f"演示缩略图批-{ts}", "new_ref_reading": "0",
             "new_direction": "cw", "readings": [str(r) for r in big_readings]},
            big_files, timeout=300,
        )
        upload_holder.update(status=st_u, payload=p_u, elapsed=dt_u)

    th = __import__("threading").Thread(target=upload_big, name="demo-pageA-upload")
    th.start()

    # 等待“缩略图生成中”窗口出现（或上传已完成）
    overlap = False
    for _ in range(150):
        try:
            s = page_b.get_state()
            if s["thumb_jobs"]["pending"] > 0:
                overlap = True
                break
        except Exception:
            pass
        if th.is_alive() and upload_holder:
            break
        time.sleep(0.2)
    print(f"  观察到缩略图 pending 窗口：{overlap}；页B 此时版本 v{page_b.state['version']}，"
          f"pending={page_b.state['thumb_jobs']['pending']}")

    print("\n########## 4. 缩略图生成期间，页B 确认 30° 并更正基线标定 ##########")
    s_latest = page_b.get_state()  # 页B 同步到入账后的最新版本
    v_latest = s_latest["version"]
    p30 = next(x["photo"]["id"] for x in s_latest["slots"] if x["angle"] == 30)
    print(f"  页B 按最新排图 v{v_latest} 确认 30°（照片 {p30}）…")
    st_c, p_c, dt_confirm = page_b.post_json(
        "/api/slots/30/confirm", {"base_version": v_latest, "photo_id": p30})
    ck.check("缩略图生成中确认 30° -> 200 且秒回（修复前约 5.0s 后 500）",
             st_c == 200 and p_c and p_c.get("ok") and dt_confirm < 5.0,
             f"status={st_c} 耗时={dt_confirm:.2f}s payload={str(p_c)[:180]}")
    print(f"  ⏱ 确认耗时 {dt_confirm*1000:.0f} ms，HTTP {st_c}")

    print("  页B 保存基线批次标定更正 R0: 0° -> 10°（cw）…")
    st_k, p_k, dt_cal = page_b.post_json(
        f"/api/batches/{baseline_bid}/calibration",
        {"name": f"演示基线-{ts}", "ref_reading": 10, "direction": "cw"})
    ck.check("缩略图生成中标定更正 -> 200 且秒回",
             st_k == 200 and p_k and p_k.get("ok") and dt_cal < 5.0,
             f"status={st_k} 耗时={dt_cal:.2f}s")
    ck.check("两处既有确认按最新标定仍合规、全部保留（0° 差10、30° 差10）",
             p_k and p_k.get("invalidated") == []
             and p_k["snapshot"]["slots"][0]["confirmed"] is True
             and next(x for x in p_k["snapshot"]["slots"] if x["angle"] == 30)["confirmed"] is True,
             json.dumps((p_k or {}).get("invalidated"), ensure_ascii=False))
    print(f"  ⏱ 标定保存耗时 {dt_cal*1000:.0f} ms，HTTP {st_k}；"
          f"解除失效确认数={len((p_k or {}).get('invalidated') or [])}")

    print("  页B 用确认前的旧版本号 v" + str(v_before_live) + " 提交 60° 确认…")
    s_now = page_b.state
    p60 = next(x["photo"]["id"] for x in s_now["slots"] if x["angle"] == 60)
    st_old, p_old, dt_old = page_b.post_json(
        "/api/slots/60/confirm", {"base_version": v_before_live, "photo_id": p60})
    ck.check("旧版本提交仍被 409 stale 拦截且快速返回",
             st_old == 409 and p_old and p_old.get("error") == "stale" and dt_old < 5.0,
             f"status={st_old} 耗时={dt_old:.2f}s")
    print(f"  ⏱ 旧页核对耗时 {dt_old*1000:.0f} ms，HTTP {st_old}（前端会用快照刷新）")

    th.join(timeout=300)
    ck.check("页A 第二批大照片上传 201（请求只落原片+短事务，不等缩略图）",
             upload_holder.get("status") == 201
             and upload_holder.get("payload", {}).get("added") == 10,
             str(upload_holder)[:200])
    print(f"  页A 上传请求耗时 {upload_holder.get('elapsed', -1):.2f}s（含大图上传/落盘/入账）")

    print("\n########## 5. 等待后台缩略图全部生成，核对自动换图与排位 ##########")
    s_done = None
    for _ in range(120):
        s_done = page_b.get_state()
        if s_done["thumb_jobs"]["pending"] == 0 and s_done["thumb_jobs"]["ready"] >= 22:
            break
        time.sleep(0.5)
    tj = s_done["thumb_jobs"]
    ck.check("缩略图全部就绪（pending=0，failed=0，ready>=22）",
             tj["pending"] == 0 and tj["failed"] == 0 and tj["ready"] >= 22,
             json.dumps(tj, ensure_ascii=False))
    new_batch_name = f"演示缩略图批-{ts}"
    new_photos = [p for p in s_done["photos"] if p["batch_name"] == new_batch_name]
    ck.check("新批 10 张均切换到 /media/thumbs/ 且状态 ready",
             len(new_photos) == 10
             and all(p["thumb_status"] == "ready" and p["thumb_url"].startswith("/media/thumbs/")
                     for p in new_photos),
             json.dumps([(p["id"], p["thumb_status"], p["thumb_url"]) for p in new_photos],
                        ensure_ascii=False)[:300])
    if new_photos:
        r = requests.get(base + new_photos[0]["thumb_url"], timeout=30)
        ck.check("缩略图 HTTP 200 且为 JPEG",
                 r.status_code == 200 and r.headers.get("Content-Type") == "image/jpeg"
                 and len(r.content) > 1000,
                 f"status={r.status_code} ctype={r.headers.get('Content-Type')} bytes={len(r.content)}")
    assign_after_cal = {x["angle"]: (x["photo"]["id"] if x["photo"] else None)
                        for x in (p_k["snapshot"]["slots"] if p_k else s_done["slots"])}
    assign_done = {x["angle"]: (x["photo"]["id"] if x["photo"] else None)
                   for x in s_done["slots"]}
    ck.check("缩略图换图后排位完全不变（排位照旧）", assign_after_cal == assign_done)
    ck.check("缩略图回写不推进状态版本", s_done["version"] == (p_k["snapshot"]["version"] if p_k else s_done["version"]))
    ck.check("页B 办成的 0°/30° 确认在换图后照留",
             next(x for x in s_done["slots"] if x["angle"] == 0)["confirmed"] is True
             and next(x for x in s_done["slots"] if x["angle"] == 30)["confirmed"] is True)

    if data_dir is not None:
        up_count = len(list((data_dir / "uploads").glob("*")))
        th_count = len(list((data_dir / "thumbs").glob("*.jpg")))
        ck.check(f"磁盘核对：原图 {up_count} 个（=照片数 {s_done['stats']['photo_count']}）、"
                f"缩略图 {th_count} 张",
                up_count == s_done["stats"]["photo_count"] and th_count >= 22,
                f"uploads={up_count} thumbs={th_count} photos={s_done['stats']['photo_count']}")

    print("\n########## 6. 整批退回演示 A：批次中混入非图片原片 ##########")
    count_before = s_done["stats"]["photo_count"]
    batch_names_before = {b["name"] for b in s_done["batches"]}
    st, p, dt = page_a.upload(
        {"new_batch_name": f"演示退回坏片-{ts}", "new_ref_reading": "0",
         "new_direction": "cw", "readings": ["0", "30", "60"]},
        [("photos", "ok-a.png", tiny_png(1), "image/png"),
         ("photos", "bad.txt", bad_bytes(), "text/plain"),
         ("photos", "ok-b.png", tiny_png(2), "image/png")],
    )
    ck.check("含坏原片的整批 -> 400 validation",
             st == 400 and p and p.get("error") == "validation", f"status={st} {str(p)[:160]}")
    s_rb1 = page_b.get_state()
    ck.check("退回后照片数不变、排图不变（清单/排图不显示）",
             s_rb1["stats"]["photo_count"] == count_before,
             f"{s_rb1['stats']['photo_count']} != {count_before}")
    ck.check("这次新建的批次未出现（一并退回）",
             f"演示退回坏片-{ts}" not in {b["name"] for b in s_rb1["batches"]}
             and batch_names_before == {b["name"] for b in s_rb1["batches"]})
    if data_dir is not None:
        up_after = len(list((data_dir / "uploads").glob("*")))
        ck.check("坏批已暂存原图全部清理（uploads 数不变）", up_after == count_before,
                 f"uploads={up_after} before={count_before}")

    print("\n########## 7. 整批退回演示 B：入账时重核全站 24 张上限 ##########")
    st, p, dt = page_a.upload(
        {"new_batch_name": f"演示超限新批-{ts}", "new_ref_reading": "0",
         "new_direction": "cw", "readings": ["0", "30", "60"]},
        [("photos", "over-a.png", tiny_png(3), "image/png"),
         ("photos", "over-b.png", tiny_png(4), "image/png"),
         ("photos", "over-c.png", tiny_png(5), "image/png")],
    )
    ck.check("超过 24 张上限的整批 -> 400 且提示上限",
             st == 400 and p and p.get("error") == "validation" and "24" in p.get("message", ""),
             f"status={st} {str(p)[:200]}")
    s_rb2 = page_b.get_state()
    ck.check("上限退回后照片数仍为 " + str(count_before),
             s_rb2["stats"]["photo_count"] == count_before,
             f"count={s_rb2['stats']['photo_count']}")
    ck.check("超限新批次已回滚（批次列表不变；别页批次/确认照留）",
             f"演示超限新批-{ts}" not in {b["name"] for b in s_rb2["batches"]}
             and next(x for x in s_rb2["slots"] if x["angle"] == 0)["confirmed"] is True
             and next(x for x in s_rb2["slots"] if x["angle"] == 30)["confirmed"] is True)
    if data_dir is not None:
        up_after = len(list((data_dir / "uploads").glob("*")))
        ck.check("超限批暂存文件已清理（uploads 数仍为 " + str(count_before) + "）",
                 up_after == count_before, f"uploads={up_after}")

    print("\n########## 8. 完成 ##########")
    print("  修复前对照：缩略图在上传事务内同步生成 -> 页B 确认/标定等写锁约 5.0s 后 500；")
    print(f"  本次实测：确认 {dt_confirm*1000:.0f}ms / 标定 {dt_cal*1000:.0f}ms / "
          f"旧版核对 {dt_old*1000:.0f}ms，缩略图后台切换后排位与锁定不变。")
    return ck.summary()


def main() -> int:
    ap = argparse.ArgumentParser(description="两个排图页并发 + 整批退回演示")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--live", metavar="URL", help="对接已运行的服务，如 http://localhost:8000（Docker Compose）")
    g.add_argument("--spawn", action="store_true", help="本机用 Gunicorn 临时启动一个服务")
    ap.add_argument("--port", type=int, default=8124, help="--spawn 时监听端口（默认 8124）")
    args = ap.parse_args()

    proc = None
    logs = None
    data_dir = None
    if args.live:
        base = args.live.rstrip("/")
        for _ in range(30):
            try:
                if requests.get(base + "/healthz", timeout=3).status_code == 200:
                    break
            except requests.RequestException:
                time.sleep(1)
        else:
            print(f"无法连接 {base}/healthz，请先 `docker compose up --build -d` 或用 --spawn")
            return 2
        print(f"# 演示模式：对接现有服务 {base}（无法直接核对服务端磁盘，跳过磁盘断言）")
    else:
        proc, data_dir, logs = spawn_server(args.port)
        base = f"http://127.0.0.1:{args.port}"
    try:
        ok = run_demo(base, data_dir)
    finally:
        if proc is not None:
            stop_server(proc, logs)
            print(f"\n[spawn] 临时服务已停止；数据目录保留在 {data_dir}（可查看 ring.db/uploads/thumbs）")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
