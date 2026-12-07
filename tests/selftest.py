#!/usr/bin/env python3
"""环拍排图台自测脚本。

两种运行方式：
  1) 进程内（默认）：用 Flask test_client + 临时 DATA_DIR，覆盖全部断言；
  2) 真实服务器：先 `docker compose up` 或 gunicorn 启动，再
     `python3 tests/selftest.py --live http://127.0.0.1:8000`。

退出码 0 表示全部通过。
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import threading
import time
import urllib.request
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.geometry import (  # noqa: E402
    circular_distance,
    parse_degree_int,
    photo_angle,
)
from app.solver import PhotoView, solve_arrangement  # noqa: E402

try:
    from PIL import Image  # noqa: E402
    _HAS_PIL = True
except Exception:  # pragma: no cover
    _HAS_PIL = False


# ---------------------------------------------------------------- 测试夹具

def png_bytes(color=(40, 90, 200), label: int = 0) -> bytes:
    """生成一张合法 PNG（有 Pillow 用 Pillow，否则手写最小 PNG）。"""
    if _HAS_PIL:
        im = Image.new("RGB", (72, 54), color)
        # 画一个与 label 相关的简单色块，保证字节不同
        from PIL import ImageDraw
        d = ImageDraw.Draw(im)
        d.rectangle([6 + label % 20, 6, 40, 48], fill=(240, 200, 60))
        d.text((8, 20), str(label), fill=(20, 20, 20))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue()
    # 无 Pillow 时的 1x1 PNG（仍能通过魔数校验）
    import zlib, struct
    raw = b"".join(b"\x00" + bytes(color) for _ in range(1))
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(
            ">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def non_image_bytes() -> bytes:
    return b"this is definitely not an image file content"


# ---------------------------------------------------------------- 适配器

class FlaskAdapter:
    def __init__(self, app):
        self.client = app.test_client()
        self.base = ""

    def _resp(self, resp):
        try:
            payload = resp.get_json()
        except Exception:
            payload = None
        return resp.status_code, payload, resp.data

    def get(self, path):
        return self._resp(self.client.get(path))

    def post_json(self, path, obj):
        return self._resp(self.client.post(path, json=obj))

    def delete(self, path):
        return self._resp(self.client.delete(path))

    def upload(self, path, fields, files):
        data = {}
        for k, v in fields.items():
            data[k] = v if isinstance(v, list) else str(v)
        groups = defaultdict(list)
        for field, name, blob in files:
            groups[field].append((io.BytesIO(blob), name))
        for k, lst in groups.items():
            data[k] = lst if len(lst) > 1 else lst[0]
        resp = self.client.post(path, data=data, content_type="multipart/form-data")
        return self._resp(resp)

    def post_form_redirect(self, path, fields, follow=True):
        resp = self.client.post(path, data=fields, follow_redirects=follow)
        return resp.status_code, resp.data.decode("utf-8", "replace")


class LiveAdapter:
    def __init__(self, base):
        import requests
        self.requests = requests
        self.base = base.rstrip("/")

    def _resp(self, r):
        try:
            payload = r.json()
        except Exception:
            payload = None
        return r.status_code, payload, r.content

    def get(self, path):
        return self._resp(self.requests.get(self.base + path, timeout=60))

    def post_json(self, path, obj):
        return self._resp(self.requests.post(self.base + path, json=obj, timeout=60))

    def delete(self, path):
        return self._resp(self.requests.delete(self.base + path, timeout=60))

    def upload(self, path, fields, files):
        data = []
        for k, v in fields.items():
            if isinstance(v, list):
                for x in v:
                    data.append((k, str(x)))
            else:
                data.append((k, str(v)))
        f = [(field, (name, io.BytesIO(blob), "image/png")) for field, name, blob in files]
        r = self.requests.post(self.base + path, data=data, files=f, timeout=120)
        return self._resp(r)


# ---------------------------------------------------------------- 测试框架

class Suite:
    def __init__(self):
        self.passed = 0
        self.failed = 0
        self.failures = []

    def check(self, name, cond, detail=""):
        if cond:
            self.passed += 1
            print(f"  PASS  {name}")
        else:
            self.failed += 1
            self.failures.append((name, detail))
            print(f"  FAIL  {name}  {detail}")

    def section(self, title):
        print(f"\n=== {title} ===")

    def summarize(self):
        print(f"\n==== 结果：{self.passed} 通过，{self.failed} 失败 ====")
        for name, detail in self.failures:
            print(f"  - {name}: {detail}")
        return self.failed == 0


def snap(adapter):
    st, payload, _ = adapter.get("/api/state")
    assert st == 200 and payload and payload.get("ok"), (st, payload)
    return payload["snapshot"]


def slot(snapshot, angle):
    return next(s for s in snapshot["slots"] if s["angle"] == angle)


def photo_at(snapshot, angle):
    s = slot(snapshot, angle)
    return s["photo"]


def make_photo_view(pid, angle, direction="cw", ref=0, reading=None):
    if reading is None:
        reading = angle if direction == "cw" else (-angle) % 360
    return PhotoView(
        id=pid, batch_id=1, batch_name="B", reading=reading,
        ref_reading=ref, direction=direction, original_name=f"p{pid}.png",
        stored_name=f"p{pid}.png", thumb_name=None, content_type="image/png", size=10,
    )


# ---------------------------------------------------------------- 纯逻辑测试

def test_geometry_and_solver(suite: Suite):
    suite.section("T0 几何映射与求解器纯逻辑")

    suite.check("cw 映射：reading=R0 -> 0°", photo_angle(0, 0, "cw") == 0)
    suite.check("cw 映射：R0=12, reading=100 -> 88°", photo_angle(100, 12, "cw") == 88)
    suite.check("ccw 映射：R0=100, reading=110 -> 350°", photo_angle(110, 100, "ccw") == 350)
    suite.check("ccw 映射：R0=0, reading=30 -> 330°", photo_angle(30, 0, "ccw") == 330)
    suite.check("圆周差 350 vs 0 = 10", circular_distance(350, 0) == 10)
    suite.check("圆周差 10 vs 300 = 70", circular_distance(10, 300) == 70)
    suite.check("整度解析接受负数", parse_degree_int("-5") == -5)
    suite.check("整度解析拒绝小数", _raises(ValueError, lambda: parse_degree_int("12.5")))
    suite.check("整度解析拒绝字母", _raises(ValueError, lambda: parse_degree_int("abc")))

    # 并列选法：同一组两张重叠照片，两种基线/选法给出不同最优
    photos = [make_photo_view(1, 10), make_photo_view(2, 20)]
    cross_current = {0: 2, 30: 1, 60: None, 90: None, 120: None, 150: None,
                     180: None, 210: None, 240: None, 270: None, 300: None, 330: None}
    r_stab = solve_arrangement(photos, cross_current, {}, tie_break="stability",
                               slots=(0, 30))
    suite.check("稳定性：保持上一版交叉配对（0<-p2@20, 30<-p1@10）",
               r_stab.assignment[0] == 2 and r_stab.assignment[30] == 1
               and r_stab.changed_slots == 0 and r_stab.total_diff == 40,
               str(r_stab.assignment))
    r_ang = solve_arrangement(photos, cross_current, {}, tie_break="angle",
                             slots=(0, 30))
    suite.check("角差优先：改为总差 20 的配对（0<-p1@10, 30<-p2@20）",
               r_ang.assignment[0] == 1 and r_ang.assignment[30] == 2
               and r_ang.total_diff == 20, str(r_ang.assignment))

    # 最大基数优先：存在竞争时让唯一覆盖 0° 的照片上岗
    photos2 = [make_photo_view(1, 0), make_photo_view(2, 20), make_photo_view(3, 30)]
    empty_cur = {a: None for a in (0, 30, 60)}
    r_max = solve_arrangement(photos2, empty_cur, {}, tie_break="angle",
                              slots=(0, 30, 60))
    suite.check("最大覆盖：填入 2 位且 p1@0 守 0°、p3@30 守 30°",
               r_max.filled == 2 and r_max.assignment[0] == 1
               and r_max.assignment[30] == 3 and r_max.assignment[60] is None,
               str(r_max.assignment))

    # 锁定合规配对；失效确认被检出
    r_lock = solve_arrangement(photos2, empty_cur, {0: 2}, tie_break="angle",
                               slots=(0, 30, 60))
    suite.check("合规确认被锁定在 0°", r_lock.assignment[0] == 2 and r_lock.locks.get(0) == 2)
    r_bad = solve_arrangement(photos2, empty_cur, {60: 1}, tie_break="angle",
                              slots=(0, 30, 60))
    suite.check("超容差确认进入 invalid_locks",
               len(r_bad.invalid_locks) == 1 and r_bad.invalid_locks[0]["slot"] == 60,
               str(r_bad.invalid_locks))

    # 24 张照片 / 12 角位规模下求解正确且每张只用一次
    many = [make_photo_view(i + 1, (i * 17) % 360) for i in range(24)]
    r_many = solve_arrangement(many, {a: None for a in range(0, 360, 30)}, {},
                               tie_break="angle")
    used = [pid for pid in r_many.assignment.values() if pid is not None]
    suite.check("规模求解：分配数<=12 且照片不重复",
               len(used) == len(set(used)) and len(used) <= 12 and r_many.filled == len(used))
    suite.check("规模求解：所有配对角差<=20", all(d <= 20 for d in r_many.diffs.values()))


def _raises(exc_type, fn):
    try:
        fn()
        return False
    except exc_type:
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 端到端流程

def test_end_to_end(suite: Suite, ad: FlaskAdapter | LiveAdapter, data_dir: str | None):
    suite.section("T1 初始状态与首页")
    st, payload, raw = ad.get("/") if isinstance(ad, FlaskAdapter) else (None, None, None)
    if isinstance(ad, FlaskAdapter):
        suite.check("GET / 返回 200 且含标题", st == 200 and "环拍排图台" in raw.decode("utf-8"))
        suite.check("首页内嵌快照 JSON", b"snapshot-data" in raw and b"slot-grid" in raw)
    hz, hp, _ = ad.get("/healthz")
    suite.check("healthz 200", hz == 200 and hp and hp.get("status") == "ok", str(hz))

    s0 = snap(ad)
    suite.check("初始版本=1、选法=stability、12 角位",
                s0["version"] == 1 and s0["tie_break"] == "stability"
                and len(s0["slots"]) == 12 and s0["stats"]["photo_count"] == 0,
                json.dumps(s0["stats"], ensure_ascii=False))

    suite.section("T2 新建批次 + 上传 12 张精确对准照片")
    readings = list(range(0, 360, 30))
    files = [("photos", f"ring-{r}.png", png_bytes((30 + r // 3, 80, 200), r)) for r in readings]
    st, payload, _ = ad.upload(
        "/api/upload",
        {"batch_id": "", "new_batch_name": "第一批-原始转盘",
         "new_ref_reading": "0", "new_direction": "cw",
         "readings": [str(r) for r in readings]},
        files,
    )
    suite.check("上传 12 张 -> 201", st == 201 and payload and payload.get("added") == 12,
                f"{st} {payload}")
    s1 = snap(ad)
    suite.check("12 角位全部有图、总角差 0",
                s1["stats"]["filled"] == 12 and s1["stats"]["total_diff"] == 0
                and s1["stats"]["photo_count"] == 12,
                json.dumps(s1["stats"], ensure_ascii=False))
    perfect = all(photo_at(s1, a) and photo_at(s1, a)["reading"] == a
                  and slot(s1, a)["diff"] == 0 for a in range(0, 360, 30))
    suite.check("每个角位恰由同读数照片精确配对", perfect)
    bid = s1["batches"][0]["id"]
    suite.check("批次标定回显正确",
                s1["batches"][0]["ref_reading"] == 0 and s1["batches"][0]["direction"] == "cw")
    p0_id = photo_at(s1, 0)["id"]
    p30_id = photo_at(s1, 30)["id"]

    suite.section("T3 确认配对 + 旧页提交拦截")
    v_upload = s1["version"]  # 上传后的版本
    st, payload, _ = ad.post_json("/api/slots/0/confirm",
                                  {"base_version": v_upload, "photo_id": p0_id})
    suite.check("确认 0° 配对 -> 200", st == 200 and payload.get("ok"), f"{st} {payload}")
    s2 = snap(ad)
    suite.check("0° 已确认锁定、版本递增",
                slot(s2, 0)["confirmed"] is True and s2["version"] == v_upload + 1
                and s2["stats"]["confirmed_count"] == 1, str(s2["version"]))
    v_confirmed = s2["version"]

    # 旧页（上传后版本）提交 30° 确认 -> 必须 409 且不改状态
    st, payload, _ = ad.post_json("/api/slots/30/confirm",
                                  {"base_version": v_upload, "photo_id": p30_id})
    suite.check("旧版本确认 -> 409 stale",
                st == 409 and payload and payload.get("error") == "stale"
                and payload["snapshot"]["version"] == v_confirmed, f"{st} {str(payload)[:200]}")
    s_after = snap(ad)
    suite.check("被拒后当前排图保持不变（0° 仍锁定，30° 未确认，版本不变）",
                slot(s_after, 0)["confirmed"] is True
                and slot(s_after, 30)["confirmed"] is False
                and s_after["version"] == v_confirmed)

    # 同版本但提交的照片并不是该角位当前排图 -> 配对一致性核对失败 -> 409
    st, payload, _ = ad.post_json("/api/slots/120/confirm",
                                   {"base_version": v_confirmed, "photo_id": p0_id})
    suite.check("同版本但配对与当前排图不符 -> 409 mismatch",
                st == 409 and payload and payload.get("error") == "stale",
                f"{st} {str(payload)[:200]}")
    s_after2 = snap(ad)
    suite.check("核对失败后状态未变", s_after2["version"] == v_confirmed
                and s_after2["stats"]["confirmed_count"] == 1
                and slot(s_after2, 120)["confirmed"] is False)

    suite.section("T4 更正批次标定 -> 解除失效确认并重排")
    st, payload, _ = ad.post_json(f"/api/batches/{bid}/calibration",
                                  {"name": "第一批-原始转盘", "ref_reading": 30,
                                   "direction": "cw"})
    suite.check("标定更正 -> 200", st == 200 and payload and payload.get("ok"), f"{st} {payload}")
    inv = payload.get("invalidated") or []
    suite.check("仅 0° 的已确认配对失效（新角位 330°、角差 30°）",
                len(inv) == 1 and inv[0]["slot"] == 0 and inv[0].get("diff") == 30,
                json.dumps(inv, ensure_ascii=False))
    s3 = snap(ad)
    shifted = all(photo_at(s3, a) is not None
                  and photo_at(s3, a)["reading"] == (a + 30) % 360
                  and slot(s3, a)["diff"] == 0 for a in range(0, 360, 30))
    suite.check("重排后整体平移一位且全部 0 角差", shifted,
                json.dumps([(x["angle"], x["photo"]["reading"] if x["photo"] else None, x["diff"])
                            for x in s3["slots"]], ensure_ascii=False))
    suite.check("失效确认已解除（confirmed_count=0）且版本递增",
                s3["stats"]["confirmed_count"] == 0 and s3["version"] == v_confirmed + 1)
    v_cal = s3["version"]

    suite.section("T5 头条场景：标定后旧页确认被核对拒绝、当前排图保留")
    # 新页面 v_cal 上确认 60°（此时 60° 排的是读数 90 的照片）
    p60_id = photo_at(s3, 60)["id"]
    st, payload, _ = ad.post_json("/api/slots/60/confirm",
                                  {"base_version": v_cal, "photo_id": p60_id})
    suite.check("新页面确认 60° -> 200", st == 200 and payload.get("ok"), f"{st} {payload}")
    s4 = snap(ad)
    v_new = s4["version"]
    suite.check("60° 已锁定", slot(s4, 60)["confirmed"] is True and s4["stats"]["confirmed_count"] == 1)

    # 旧页 v_cal 上 90° 排的是读数 120 的照片
    old_p90 = photo_at(s3, 90)["id"]
    st, payload, _ = ad.post_json("/api/slots/90/confirm",
                                  {"base_version": v_cal, "photo_id": old_p90})
    suite.check("旧页（标定后、他人确认前）提交 -> 409",
                st == 409 and payload and payload.get("error") == "stale", f"{st}")
    s5 = snap(ad)
    suite.check("失败后保留当前排图：版本仍为 v_new、60° 仍锁定、90° 未确认",
                s5["version"] == v_new and slot(s5, 60)["confirmed"] is True
                and slot(s5, 90)["confirmed"] is False
                and photo_at(s5, 90)["id"] == old_p90)

    suite.section("T6 并列选法切换与持久化")
    st, payload, _ = ad.post_json("/api/tie-break", {"mode": "angle"})
    suite.check("切换 angle -> 200 且快照回显", st == 200 and payload["snapshot"]["tie_break"] == "angle")
    s6 = snap(ad)
    suite.check("选法已落库（新请求读到 angle）", s6["tie_break"] == "angle")
    st, _, _ = ad.post_json("/api/tie-break", {"mode": "stability"})
    suite.check("切回 stability -> 200", st == 200)
    st, payload, _ = ad.post_json("/api/tie-break", {"mode": "bogus"})
    suite.check("非法选法 -> 400", st == 400 and payload.get("error") == "validation")

    suite.section("T7 上传上限与输入校验")
    # 当前 12 张；再传 13 张 -> 总数 25 拒绝
    extra13 = [("photos", f"x{i}.png", png_bytes((i * 10 % 255, 100, 100), 100 + i))
               for i in range(13)]
    st, payload, _ = ad.upload("/api/upload",
                               {"batch_id": str(bid), "readings": [str(i) for i in range(13)]},
                               extra13)
    suite.check("总数将达 25 -> 400", st == 400 and payload.get("error") == "validation",
                f"{st} {str(payload)[:160]}")
    # 再传 12 张 -> 达到 24
    extra12 = [("photos", f"y{i}.png", png_bytes((100, i * 8 % 255, 100), 200 + i))
               for i in range(12)]
    st, payload, _ = ad.upload("/api/upload",
                                {"batch_id": str(bid),
                                 "readings": [str(200 + i) for i in range(12)]}, extra12)
    suite.check("补传 12 张达到上限 24 -> 201", st == 201 and payload.get("added") == 12,
                f"{st} {str(payload)[:160]}")
    s7 = snap(ad)
    suite.check("照片总数=24、剩余容量=0",
                s7["stats"]["photo_count"] == 24 and s7["stats"]["remaining_photo_capacity"] == 0)
    one = [("photos", "one.png", png_bytes((1, 2, 3), 9))]
    st, payload, _ = ad.upload("/api/upload", {"batch_id": str(bid), "readings": ["1"]}, one)
    suite.check("第 25 张 -> 400", st == 400)
    # 非图片
    st, payload, _ = ad.upload("/api/upload", {"batch_id": str(bid), "readings": ["1"]},
                               [("photos", "bad.txt", non_image_bytes())])
    suite.check("非图片文件 -> 400", st == 400 and payload.get("error") == "validation", str(payload)[:120])
    # 小数读数
    st, payload, _ = ad.upload("/api/upload", {"batch_id": str(bid), "readings": ["12.5"]},
                               [("photos", "z.png", png_bytes())])
    suite.check("小数读数 -> 400", st == 400 and "整数" in payload.get("message", ""), str(payload)[:120])
    # 数量不一致：2 个文件只给 1 个读数 -> 400
    st, payload, _ = ad.upload("/api/upload", {"batch_id": str(bid), "readings": ["1"]},
                               [("photos", "a.png", png_bytes()), ("photos", "b.png", png_bytes())])
    suite.check("文件数与读数数不一致 -> 400", st == 400, f"{st} {str(payload)[:120]}")
    # 单次 25 张（独立新应用在 T9 用 test client 验证；live 模式跳过该重型用例）

    suite.section("T8 照片读数更正、删除与媒体")
    s8 = snap(ad)
    # 标定 R0=30/cw 后，读数 0 的照片换算角为 330°
    p_reading0 = next(p for p in s8["photos"] if p["reading"] == 0)
    cur_slot = next(s["angle"] for s in s8["slots"]
                    if s["photo"] and s["photo"]["id"] == p_reading0["id"])
    suite.check("读数 0 的照片当前在 330°（标定平移结果）", cur_slot == 330, str(cur_slot))
    # 更正其读数为 180：cw/ref30 下 angle=(180-30)%360=150
    st, payload, _ = ad.post_json(f"/api/photos/{p_reading0['id']}/reading", {"reading": 180})
    suite.check("读数更正 -> 200", st == 200 and payload.get("ok"), f"{st} {payload}")
    s8b = snap(ad)
    moved = next(p for p in s8b["photos"] if p["id"] == p_reading0["id"])
    suite.check("换算角位变为 150°", moved["angle"] == 150, str(moved["angle"]))
    # 删除一张照片并确认媒体可访问
    victim = s8b["photos"][0]
    media_st, _, media_raw = ad.get(victim["url"])
    suite.check("原图媒体路由 200 且有字节", media_st == 200 and len(media_raw) > 100, str(media_st))
    thumb_st, _, thumb_raw = ad.get(victim["thumb_url"])
    suite.check("缩略图路由 200", thumb_st == 200 and len(thumb_raw) > 50, str(thumb_st))
    st, payload, _ = ad.delete(f"/api/photos/{victim['id']}")
    suite.check("删除照片 -> 200", st == 200 and payload.get("ok"), f"{st} {payload}")
    s8c = snap(ad)
    suite.check("删除后照片数=23", s8c["stats"]["photo_count"] == 23)
    if data_dir:
        up_dir = Path(data_dir) / "uploads"
        gone = not (up_dir / Path(victim["url"]).name).exists()
        suite.check("原图文件已从磁盘删除", gone)

    suite.section("T9 欠拍场景与边界容差（独立数据集）")
    if isinstance(ad, FlaskAdapter):
        import shutil
        d2 = tempfile.mkdtemp(prefix="ring-selftest-sparse-")
        from app import create_app
        app2 = create_app(data_dir=d2)
        ad2 = FlaskAdapter(app2)
        st, payload, _ = ad2.upload(
            "/api/upload",
            {"batch_id": "", "new_batch_name": "稀疏批", "new_ref_reading": "0",
             "new_direction": "cw", "readings": ["0", "10"]},
            [("photos", "a.png", png_bytes((10, 20, 30), 1)),
             ("photos", "b.png", png_bytes((40, 50, 60), 2))],
        )
        suite.check("稀疏集上传 2 张 -> 201", st == 201, str(payload)[:200])
        s9 = snap(ad2)
        suite.check("最大覆盖=2（p@0 守 0°，p@10 排 30° 且差 20° 边界合规）",
                    s9["stats"]["filled"] == 2
                    and slot(s9, 0)["photo"]["reading"] == 0
                    and slot(s9, 30)["photo"]["reading"] == 10
                    and slot(s9, 30)["diff"] == 20,
                    json.dumps([(x["angle"], x["photo"]["reading"] if x["photo"] else None, x["diff"])
                                for x in s9["slots"]], ensure_ascii=False))
        suite.check("欠拍角位数=10，且 120° 等在列",
                    s9["stats"]["missing_count"] == 10
                    and any(m["angle"] == 120 for m in s9["missing"]))
        suite.check("欠拍提示含最近照片角差",
                    any(m["angle"] == 60 and m["nearest"] and m["nearest"]["diff"] is not None
                        for m in s9["missing"]))
        # 确认边界配对 30° <- p@10（差20）应被接受
        p10 = photo_at(s9, 30)["id"]
        v = s9["version"]
        st, payload, _ = ad2.post_json("/api/slots/30/confirm",
                                       {"base_version": v, "photo_id": p10})
        suite.check("边界角差 20° 的确认通过", st == 200, f"{st} {payload}")
        s9b = snap(ad2)
        suite.check("30° 已锁定", slot(s9b, 30)["confirmed"] is True)
        # 把该照片读数改成 100 -> angle100，与 30° 差 70，确认应失效并解除
        st, payload, _ = ad2.post_json(f"/api/photos/{p10}/reading", {"reading": 100})
        suite.check("读数改远后更新成功且失效确认被列出",
                    st == 200 and any(x["slot"] == 30 for x in payload.get("invalidated", [])),
                    str(payload)[:200])
        s9c = snap(ad2)
        suite.check("30° 确认已解除并重排",
                    slot(s9c, 30)["confirmed"] is False
                    and s9c["stats"]["confirmed_count"] == 0)
        # 25 张单次上限
        big = [("photos", f"big{i}.png", png_bytes((i % 255, 120, 120), i)) for i in range(25)]
        st, payload, _ = ad2.upload("/api/upload",
                                    {"batch_id": str(s9c["batches"][0]["id"]),
                                     "readings": [str(i) for i in range(25)]}, big)
        suite.check("单次 25 张 -> 400", st == 400 and payload.get("error") == "validation")
        shutil.rmtree(d2, ignore_errors=True)
    else:
        suite.check("（live 模式跳过独立稀疏数据集与 25 张用例）", True)

    suite.section("T10 无 JS 表单回退与持久化")
    if isinstance(ad, FlaskAdapter) and data_dir:
        code, html = ad.post_form_redirect("/ui/tie-break", {"mode": "angle"}, follow=True)
        suite.check("/ui/tie-break 表单 -> 跟随重定向后首页选中 angle",
                    code == 200 and ("value=\"angle\" checked" in html
                                     or 'name="mode" value="angle" checked' in html),
                    html[:200])
        # 旧版本表单确认 -> 重定向 + flash 错误，排图不变
        before = snap(ad)["version"]
        code, html = ad.post_form_redirect(
            "/ui/slots/0/confirm",
            {"base_version": "1", "photo_id": str(snap(ad)["photos"][0]["id"])}, follow=True)
        suite.check("旧版表单确认被拒并回显提示", code == 200 and "旧页面" in html)
        after = snap(ad)
        suite.check("表单拒绝后排图版本未变", after["version"] == before)

        # 持久化：用同一 DATA_DIR 新建应用（模拟容器重启）
        from app import create_app
        app3 = create_app(data_dir=data_dir)
        ad3 = FlaskAdapter(app3)
        s_restart = snap(ad3)
        suite.check("重启后照片数/版本/选法持久化",
                    s_restart["stats"]["photo_count"] == 23
                    and s_restart["tie_break"] == "angle"
                    and s_restart["version"] == after["version"]
                    and len(s_restart["slots"]) == 12,
                    json.dumps(s_restart["stats"], ensure_ascii=False))
        db_file = Path(data_dir) / "ring.db"
        suite.check("SQLite 文件存在", db_file.exists() and db_file.stat().st_size > 0)
    else:
        suite.check("（live 模式跳过表单/重启持久化用例）", True)


def test_confirm_compliance_guard(suite: Suite) -> None:
    """白盒：直接把一个超 20° 的配对写进 placements，服务层确认必须拒绝并回滚。"""
    suite.section("T3b 确认核对：最新标定合规性守卫（白盒）")
    import shutil
    d = tempfile.mkdtemp(prefix="ring-guard-")
    try:
        from app import create_app
        from app.db import connect
        from app import services

        app = create_app(data_dir=d)
        ad = FlaskAdapter(app)
        st, payload, _ = ad.upload(
            "/api/upload",
            {"batch_id": "", "new_batch_name": "守卫批", "new_ref_reading": "0",
             "new_direction": "cw", "readings": ["0"]},
            [("photos", "a.png", png_bytes((10, 20, 30), 1))],
        )
        suite.check("守卫用例：上传 1 张 -> 201", st == 201, str(payload)[:160])
        s = snap(ad)
        pid = s["photos"][0]["id"]
        v = s["version"]
        db_path = Path(d) / "ring.db"

        # 篡改排图：把照片从 0° 摘除（避开 photo_id 唯一冲突），挂到 120°（角差 120）
        c1 = connect(db_path)
        c1.execute("UPDATE placements SET photo_id=NULL WHERE slot_angle=0")
        c1.execute("UPDATE placements SET photo_id=? WHERE slot_angle=120", (pid,))
        c1.close()

        c2 = connect(db_path)
        raised = None
        try:
            with app.app_context():
                services.confirm_pair(c2, v, 120, pid)
        except services.PairNotCompliantError as exc:
            raised = exc
        except Exception as exc:  # noqa: BLE001
            raised = exc
        suite.check("不合规配对确认抛出 PairNotCompliantError",
                    isinstance(raised, services.PairNotCompliantError), repr(raised))

        c3 = connect(db_path)
        row = c3.execute("SELECT confirmed FROM placements WHERE slot_angle=120").fetchone()
        suite.check("拒绝后 120° 未被标记确认（事务回滚）", row["confirmed"] == 0)
        c3.close()
        c2.close()

        with app.app_context():
            services.rearrange_now(connect(db_path))
        s2 = snap(ad)
        suite.check("守卫后重排恢复：照片回到 0° 且仅占用一个角位",
                    s2["stats"]["filled"] == 1 and slot(s2, 0)["photo"]
                    and slot(s2, 0)["photo"]["id"] == pid
                    and slot(s2, 120)["photo"] is None,
                    json.dumps([(x["angle"], x["photo"]["id"] if x["photo"] else None)
                                for x in s2["slots"]], ensure_ascii=False))
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_thumbnail_concurrency(suite: Suite) -> None:
    """T11 头条修复回归：缩略图在后台“卡住”生成时，另一页的确认/标定
    必须秒级成功（不再因 SQLite 写锁被占而挂起 5s 后 500）；
    缩略图完成后预览切换、排位与已办确认保持不变。"""
    suite.section("T11 缩略图生成期间的跨页并发（阻塞式缩略图钩子）")
    import shutil
    from app import create_app
    from app import imaging as imaging_mod

    d = tempfile.mkdtemp(prefix="ring-selftest-thumb-conc-")
    app = create_app(data_dir=d)
    ad = FlaskAdapter(app)
    ad_upload = FlaskAdapter(app)
    worker = app.extensions["thumb_worker"]

    try:
        # 基线：6 张精确照片（0..150），并在 0° 建一个既有锁定
        base_readings = [0, 30, 60, 90, 120, 150]
        base_files = [("photos", f"base-{r}.png", png_bytes((30 + r // 3, 80, 200), r))
                      for r in base_readings]
        st, payload, _ = ad.upload(
            "/api/upload",
            {"new_batch_name": "并行基线批", "new_ref_reading": "0",
             "new_direction": "cw", "readings": [str(r) for r in base_readings]},
            base_files,
        )
        suite.check("T11 基线上传 6 张 -> 201", st == 201, f"{st} {payload}")
        s = snap(ad)
        p0 = photo_at(s, 0)["id"]
        v = s["version"]
        st, payload, _ = ad.post_json("/api/slots/0/confirm",
                                      {"base_version": v, "photo_id": p0})
        suite.check("T11 基线 0° 确认 -> 200", st == 200 and payload.get("ok"), f"{st}")
        s = snap(ad)
        v_lock = s["version"]
        suite.check("T11 基线 0° 已锁定", slot(s, 0)["confirmed"] is True)
        worker.join_tasks(timeout=20)  # 排空基线缩略图，避免干扰钩子计数

        # 给缩略图生成装一个“可阻塞”的钩子：worker 进入后停在事件上，
        # 精确模拟“一批照片还在生成缩略图”的长时间窗口（且不持任何 DB 锁）。
        thumb_started = threading.Event()
        release_thumb = threading.Event()
        real_make_thumbnail = imaging_mod.make_thumbnail

        def blocking_make(data, stem):
            thumb_started.set()
            release_thumb.wait(timeout=60)
            return real_make_thumbnail(data, stem)

        imaging_mod.make_thumbnail = blocking_make
        upload_outcome: dict = {}

        def upload_new_batch():
            files = [("photos", f"slow-{r}.png", png_bytes((r * 3 % 255, 90, 160), 70 + r))
                     for r in (180, 210, 240, 270)]
            t0 = time.time()
            st_u, p_u, _ = ad_upload.upload(
                "/api/upload",
                {"new_batch_name": "慢缩略图批", "new_ref_reading": "0",
                 "new_direction": "cw", "readings": ["180", "210", "240", "270"]},
                files,
            )
            # 注意：嵌套线程内必须 mutate 外层 dict（直接赋值会变成该函数局部变量）
            upload_outcome["status"] = st_u
            upload_outcome["payload"] = p_u
            upload_outcome["elapsed"] = time.time() - t0

        th = threading.Thread(target=upload_new_batch, name="t11-upload")
        th.start()
        suite.check("T11 等待后台缩略图进入阻塞窗口", thumb_started.wait(15),
                    "缩略图 worker 未进入生成钩子")

        # 等整批已入账（原片齐备即提交，不等待缩略图）
        s_now = None
        for _ in range(50):
            s_now = snap(ad)
            if s_now["stats"]["photo_count"] == 10:
                break
            time.sleep(0.1)
        suite.check("T11 新批 4 张已整批入账（清单可见，不等缩略图）",
                    s_now["stats"]["photo_count"] == 10,
                    f"count={s_now['stats']['photo_count']}")
        suite.check("T11 快照显示 4 张缩略图 pending（当前用原图预览）",
                    s_now["thumb_jobs"]["pending"] == 4
                    and all(p["thumb_status"] == "pending"
                            for p in s_now["photos"] if p["batch_name"] == "慢缩略图批"),
                    json.dumps(s_now["thumb_jobs"], ensure_ascii=False))
        # 服务端首屏（无 JS 表单重定向回来时）也要能渲染 pending 角位卡
        html_st, _hp, html_raw = ad.get("/")
        html_text = html_raw.decode("utf-8", "replace")
        suite.check("T11 首页 HTML 含缩略图生成中标记与状态条",
                    html_st == 200 and "thumb-pending-tag" in html_text
                    and "缩略图生成中" in html_text and 'id="thumb-status"' in html_text,
                    f"status={html_st}")
        v_uploaded = s_now["version"]
        p30 = photo_at(s_now, 30)["id"]
        baseline_bid = next(b["id"] for b in s_now["batches"]
                            if b["name"] == "并行基线批")

        # —— 另一页动作 1：按“当时排图”确认 30°，必须秒成功、无 500
        t0 = time.time()
        st_c, p_c, _ = ad.post_json("/api/slots/30/confirm",
                                    {"base_version": v_uploaded, "photo_id": p30})
        dt_confirm = time.time() - t0
        suite.check("T11 缩略图阻塞中确认 30° -> 200 且 <5s（不再卡 5s 后 500）",
                    st_c == 200 and p_c.get("ok") and dt_confirm < 5.0,
                    f"status={st_c} latency={dt_confirm:.2f}s payload={str(p_c)[:160]}")
        s_after_confirm = snap(ad)
        v_after_confirm = s_after_confirm["version"]
        suite.check("T11 30° 确认已锁定、0° 锁定仍在",
                    slot(s_after_confirm, 30)["confirmed"] is True
                    and slot(s_after_confirm, 0)["confirmed"] is True)

        # —— 另一页动作 2：保存批次标定更正 R0 0->10；两个锁定按新标定仍合规
        #    （0° 照片换算 350° 差 10；30° 照片换算 20° 差 10），必须保留。
        t0 = time.time()
        st_k, p_k, _ = ad.post_json(f"/api/batches/{baseline_bid}/calibration",
                                     {"name": "并行基线批", "ref_reading": 10,
                                      "direction": "cw"})
        dt_cal = time.time() - t0
        suite.check("T11 缩略图阻塞中保存标定更正 -> 200 且 <5s",
                    st_k == 200 and p_k.get("ok") and dt_cal < 5.0,
                    f"status={st_k} latency={dt_cal:.2f}s payload={str(p_k)[:160]}")
        suite.check("T11 仍合规的两处确认被保留（无失效解除）",
                    p_k.get("invalidated") == []
                    and slot(p_k["snapshot"], 0)["confirmed"] is True
                    and slot(p_k["snapshot"], 30)["confirmed"] is True,
                    json.dumps(p_k.get("invalidated"), ensure_ascii=False))
        s_cal = snap(ad)
        v_after_cal = s_cal["version"]
        suite.check("T11 标定后 0° 配对角差变为 10°（最新标定生效）",
                    slot(s_cal, 0)["diff"] == 10 and slot(s_cal, 30)["diff"] == 10,
                    json.dumps([(x["angle"], x["diff"], x["confirmed"]) for x in s_cal["slots"]],
                               ensure_ascii=False))

        # —— 旧版本页面在缩略图期间提交：仍走 409 核对，快速返回而非 500
        p60 = photo_at(s_cal, 60)["id"]
        t0 = time.time()
        st_old, p_old, _ = ad.post_json("/api/slots/60/confirm",
                                        {"base_version": v_after_confirm, "photo_id": p60})
        dt_old = time.time() - t0
        suite.check("T11 旧版本确认 -> 409 stale 且快速返回",
                    st_old == 409 and p_old.get("error") == "stale" and dt_old < 5.0,
                    f"status={st_old} latency={dt_old:.2f}s")
        s_oldrej = snap(ad)
        suite.check("T11 旧版被拒后版本/锁定不变",
                    s_oldrej["version"] == v_after_cal
                    and slot(s_oldrej, 60)["confirmed"] is False)

        # —— 释放缩略图钩子，等待后台全部生成并切换预览
        release_thumb.set()
        th.join(timeout=30)
        suite.check("T11 上传线程正常结束 201",
                    upload_outcome.get("status") == 201
                    and upload_outcome.get("payload", {}).get("added") == 4,
                    str(upload_outcome)[:200])
        worker.join_tasks(timeout=30)
        imaging_mod.make_thumbnail = real_make_thumbnail

        s_done = None
        for _ in range(100):
            s_done = snap(ad)
            if s_done["thumb_jobs"]["pending"] == 0:
                break
            time.sleep(0.1)
        suite.check("T11 缩略图全部就绪（ready=4 failed=0）",
                    s_done["thumb_jobs"]["pending"] == 0
                    and s_done["thumb_jobs"]["ready"] >= 10
                    and s_done["thumb_jobs"]["failed"] == 0,
                    json.dumps(s_done["thumb_jobs"], ensure_ascii=False))
        new_photos = [p for p in s_done["photos"] if p["batch_name"] == "慢缩略图批"]
        suite.check("T11 新批照片已切换到 /media/thumbs/ 且状态 ready",
                    all(p["thumb_status"] == "ready" and p["thumb_url"].startswith("/media/thumbs/")
                        for p in new_photos),
                    json.dumps([(p["id"], p["thumb_status"], p["thumb_url"]) for p in new_photos],
                               ensure_ascii=False))
        thumb_files = list((Path(d) / "thumbs").glob("*.jpg"))
        suite.check("T11 磁盘上缩略图文件已生成（>=10 张）", len(thumb_files) >= 10,
                    f"thumbs={len(thumb_files)}")
        suite.check("T11 缩略图回写不推进版本（排位照旧）",
                    s_done["version"] == v_after_cal,
                    f"{s_done['version']} != {v_after_cal}")
        assign_after_cal = {x["angle"]: (x["photo"]["id"] if x["photo"] else None)
                            for x in s_cal["slots"]}
        assign_done = {x["angle"]: (x["photo"]["id"] if x["photo"] else None)
                       for x in s_done["slots"]}
        suite.check("T11 缩略图切换后排位完全不变", assign_after_cal == assign_done)
        suite.check("T11 另一页办成的两处确认在缩略图切换后照留",
                    slot(s_done, 0)["confirmed"] is True
                    and slot(s_done, 30)["confirmed"] is True)
        print(f"  [timing] 阻塞窗口中确认耗时 {dt_confirm*1000:.0f}ms、"
              f"标定耗时 {dt_cal*1000:.0f}ms、旧版拒绝耗时 {dt_old*1000:.0f}ms")
    finally:
        try:
            imaging_mod.make_thumbnail = real_make_thumbnail  # type: ignore[possibly-undefined]
        except Exception:
            pass
        try:
            release_thumb.set()  # type: ignore[possibly-undefined]
        except Exception:
            pass
        try:
            worker.shutdown(timeout=10)
        except Exception:
            pass
        shutil.rmtree(d, ignore_errors=True)


def test_batch_rollback(suite: Suite) -> None:
    """T12 整批退回：原片保存失败 / 入账上限失败（含并发竞争）/ 入账阶段异常，
    都必须做到清单与排图不显示本批照片、新建批次一并撤销、已落盘原图清理；
    其它批次与已办数据不受影响。"""
    suite.section("T12 上传整批退回与新建批次回滚")
    import shutil
    from app import create_app
    from app import services
    from app.db import connect

    # ---- R1：混合批次中第 2 张不是图片 -> 整批 400，无任何入库/建批/残留文件
    d1 = tempfile.mkdtemp(prefix="ring-selftest-rollback-r1-")
    app1 = create_app(data_dir=d1)
    ad1 = FlaskAdapter(app1)
    w1 = app1.extensions["thumb_worker"]
    try:
        files = [("photos", "ok1.png", png_bytes((10, 20, 30), 1)),
                 ("photos", "bad.txt", non_image_bytes()),
                 ("photos", "ok2.png", png_bytes((40, 50, 60), 2))]
        st, payload, _ = ad1.upload(
            "/api/upload",
            {"new_batch_name": "退回-坏片批", "new_ref_reading": "0",
             "new_direction": "cw", "readings": ["0", "30", "60"]},
            files,
        )
        suite.check("R1 含非图片的整批 -> 400",
                    st == 400 and payload.get("error") == "validation", f"{st} {str(payload)[:160]}")
        s1 = snap(ad1)
        suite.check("R1 退回后照片数=0、批次=0（清单/排图不显示）",
                    s1["stats"]["photo_count"] == 0 and s1["stats"]["batch_count"] == 0,
                    json.dumps(s1["stats"], ensure_ascii=False))
        suite.check("R1 不存在名为「退回-坏片批」的批次",
                    all(b["name"] != "退回-坏片批" for b in s1["batches"]))
        up_files = list((Path(d1) / "uploads").iterdir()) if (Path(d1) / "uploads").exists() else []
        th_files = list((Path(d1) / "thumbs").iterdir()) if (Path(d1) / "thumbs").exists() else []
        suite.check("R1 已暂存原图全部清理（uploads 空、thumbs 空）",
                    up_files == [] and th_files == [], f"uploads={up_files} thumbs={th_files}")
        c = connect(Path(d1) / "ring.db")
        nb = c.execute("SELECT COUNT(*) AS c FROM batches").fetchone()["c"]
        np = c.execute("SELECT COUNT(*) AS c FROM photos").fetchone()["c"]
        c.close()
        suite.check("R1 数据库 batches/photos 均为 0", nb == 0 and np == 0, f"batches={nb} photos={np}")
    finally:
        w1.shutdown(timeout=5)
        shutil.rmtree(d1, ignore_errors=True)

    # ---- R2：库内已满 24，新批次再传 2 张 -> 入账时重核上限拒绝，新批撤销+文件清理
    d2 = tempfile.mkdtemp(prefix="ring-selftest-rollback-r2-")
    app2 = create_app(data_dir=d2)
    ad2 = FlaskAdapter(app2)
    w2 = app2.extensions["thumb_worker"]
    try:
        fill = [("photos", f"full-{i}.png", png_bytes((i * 7 % 255, 100, 100), 300 + i))
                for i in range(24)]
        st, payload, _ = ad2.upload(
            "/api/upload",
            {"new_batch_name": "满库批", "new_ref_reading": "0", "new_direction": "cw",
             "readings": [str((i * 15) % 360) for i in range(24)]},
            fill,
        )
        suite.check("R2 先传 24 张达到上限 -> 201", st == 201 and payload.get("added") == 24,
                    f"{st} {str(payload)[:160]}")
        w2.join_tasks(timeout=30)
        st, payload, _ = ad2.upload(
            "/api/upload",
            {"new_batch_name": "超限新批", "new_ref_reading": "0", "new_direction": "cw",
             "readings": ["0", "30"]},
            [("photos", "over1.png", png_bytes((1, 2, 3), 11)),
             ("photos", "over2.png", png_bytes((4, 5, 6), 12))],
        )
        suite.check("R2 满库后新批上传 2 张 -> 400 上限",
                    st == 400 and payload.get("error") == "validation"
                    and "24" in payload.get("message", ""), f"{st} {str(payload)[:200]}")
        s2 = snap(ad2)
        suite.check("R2 退回后仍为 24 张、仅「满库批」一个批次",
                    s2["stats"]["photo_count"] == 24
                    and [b["name"] for b in s2["batches"]] == ["满库批"],
                    json.dumps([b["name"] for b in s2["batches"]], ensure_ascii=False))
        up_count = len(list((Path(d2) / "uploads").glob("*")))
        suite.check("R2 被拒 2 张原图已清理（uploads 恰 24 个文件）", up_count == 24,
                    f"uploads files={up_count}")
        c = connect(Path(d2) / "ring.db")
        names = [r["name"] for r in c.execute("SELECT name FROM batches ORDER BY id").fetchall()]
        pc = c.execute("SELECT COUNT(*) AS c FROM photos").fetchone()["c"]
        c.close()
        suite.check("R2 数据库无「超限新批」、photos=24", names == ["满库批"] and pc == 24,
                    f"names={names} pc={pc}")
    finally:
        w2.shutdown(timeout=5)
        shutil.rmtree(d2, ignore_errors=True)

    # ---- R3：12 张基线 + 两个并发新批各 12 张；入账串行重核，恰一个成功，
    #         失败方整批退回（批次撤销、文件清理），最终全库 24 张。
    d3 = tempfile.mkdtemp(prefix="ring-selftest-rollback-r3-")
    app3 = create_app(data_dir=d3)
    ad3 = FlaskAdapter(app3)
    ad3a = FlaskAdapter(app3)
    ad3b = FlaskAdapter(app3)
    w3 = app3.extensions["thumb_worker"]
    try:
        base12 = [("photos", f"base-{r}.png", png_bytes((30 + r // 3, 80, 200), r))
                  for r in range(0, 360, 30)]
        st, payload, _ = ad3.upload(
            "/api/upload",
            {"new_batch_name": "基线批", "new_ref_reading": "0", "new_direction": "cw",
             "readings": [str(r) for r in range(0, 360, 30)]},
            base12,
        )
        suite.check("R3 基线 12 张 -> 201", st == 201, f"{st} {payload}")
        w3.join_tasks(timeout=20)
        results: dict = {}

        def concurrent_upload(tag, name, adapter):
            files = [("photos", f"{tag}-{r}.png", png_bytes((r * 5 % 255, 90, 160), 80 + r))
                     for r in range(12)]
            st_u, p_u, _ = adapter.upload(
                "/api/upload",
                {"new_batch_name": name, "new_ref_reading": "0", "new_direction": "cw",
                 "readings": [str(r * 30) for r in range(12)]},
                files,
            )
            results[tag] = (st_u, p_u)

        ta = threading.Thread(target=concurrent_upload, args=("A", "并发批A", ad3a))
        tb = threading.Thread(target=concurrent_upload, args=("B", "并发批B", ad3b))
        ta.start(); tb.start(); ta.join(60); tb.join(60)
        statuses = sorted(v[0] for v in results.values())
        suite.check("R3 两个并发批次结果为一个 201、一个 400",
                    statuses == [201, 400], f"results={ {k: v[0] for k, v in results.items()} }")
        winner = [tag for tag, (st_u, _) in results.items() if st_u == 201]
        loser = [tag for tag, (st_u, _) in results.items() if st_u == 400]
        suite.check("R3 失败方错误为 validation/上限",
                    all(results[t][1].get("error") == "validation" for t in loser),
                    str(results.get(loser[0], ("", {}))[1])[:160])
        w3.join_tasks(timeout=30)
        s3 = snap(ad3)
        names = sorted(b["name"] for b in s3["batches"])
        suite.check("R3 最终照片=24、批次=基线批+唯一获胜批",
                    s3["stats"]["photo_count"] == 24 and names == sorted(["基线批", f"并发批{winner[0]}"])
                    and f"并发批{loser[0]}" not in names,
                    json.dumps(names, ensure_ascii=False))
        up_count = len(list((Path(d3) / "uploads").glob("*")))
        suite.check("R3 失败方 12 张原图已清理（uploads 恰 24）", up_count == 24,
                    f"uploads={up_count}")
        used = [x["photo"]["id"] for x in s3["slots"] if x["photo"]]
        suite.check("R3 排图 12 位、照片不重复、角差全合规",
                    len(used) == 12 and len(set(used)) == 12
                    and all(x["diff"] <= 20 for x in s3["slots"] if x["photo"]))
    finally:
        w3.shutdown(timeout=5)
        shutil.rmtree(d3, ignore_errors=True)

    # ---- R4：入账阶段（求解/写库）抛异常 -> 事务回滚、批次撤销、文件清理；
    #         之后服务仍可正常上传（证明连接/状态未被污染）。
    d4 = tempfile.mkdtemp(prefix="ring-selftest-rollback-r4-")
    app4 = create_app(data_dir=d4)
    ad4 = FlaskAdapter(app4)
    w4 = app4.extensions["thumb_worker"]
    real_rearrange = services._rearrange

    def boom(_conn):
        raise RuntimeError("simulated commit-phase failure")

    try:
        services._rearrange = boom
        st, payload, _ = ad4.upload(
            "/api/upload",
            {"new_batch_name": "入账失败批", "new_ref_reading": "0", "new_direction": "cw",
             "readings": ["0", "30"]},
            [("photos", "e1.png", png_bytes((10, 20, 30), 1)),
             ("photos", "e2.png", png_bytes((40, 50, 60), 2))],
        )
        suite.check("R4 入账阶段异常 -> 500（错误处理兜底，不吞异常）",
                    st == 500 and payload and payload.get("error") == "internal",
                    f"{st} {str(payload)[:160]}")
        s4 = snap(ad4)
        suite.check("R4 异常回滚后照片=0、批次=0",
                    s4["stats"]["photo_count"] == 0 and s4["stats"]["batch_count"] == 0,
                    json.dumps(s4["stats"], ensure_ascii=False))
        up_files = list((Path(d4) / "uploads").iterdir()) if (Path(d4) / "uploads").exists() else []
        suite.check("R4 暂存原图已清理", up_files == [], f"uploads={up_files}")
    finally:
        services._rearrange = real_rearrange
        w4.shutdown(timeout=5)
        shutil.rmtree(d4, ignore_errors=True)

    # R4 之后恢复正常服务
    d5 = tempfile.mkdtemp(prefix="ring-selftest-rollback-r5-")
    app5 = create_app(data_dir=d5)
    ad5 = FlaskAdapter(app5)
    w5 = app5.extensions["thumb_worker"]
    try:
        st, payload, _ = ad5.upload(
            "/api/upload",
            {"new_batch_name": "恢复批", "new_ref_reading": "0", "new_direction": "cw",
             "readings": ["0"]},
            [("photos", "ok.png", png_bytes((10, 20, 30), 1))],
        )
        suite.check("R5 回滚路径之后新应用上传仍 201", st == 201 and payload.get("added") == 1,
                    f"{st} {str(payload)[:160]}")
        w5.join_tasks(timeout=10)
        s5 = snap(ad5)
        suite.check("R5 新应用排图正常（0° 有图）",
                    s5["stats"]["photo_count"] == 1 and photo_at(s5, 0) is not None)
    finally:
        w5.shutdown(timeout=5)
        shutil.rmtree(d5, ignore_errors=True)


def main() -> int:
    live_url = None
    if "--live" in sys.argv:
        i = sys.argv.index("--live")
        live_url = sys.argv[i + 1] if i + 1 < len(sys.argv) else "http://127.0.0.1:8000"

    suite = Suite()
    test_geometry_and_solver(suite)

    if live_url:
        print(f"\n# 真实服务器模式：{live_url}")
        # 等待健康检查
        for _ in range(30):
            try:
                with urllib.request.urlopen(live_url.rstrip("/") + "/healthz", timeout=3) as r:
                    if r.status == 200:
                        break
            except Exception:
                import time; time.sleep(1)
        ad = LiveAdapter(live_url)
        test_end_to_end(suite, ad, None)
    else:
        data_dir = tempfile.mkdtemp(prefix="ring-selftest-main-")
        print(f"\n# 进程内模式，DATA_DIR={data_dir}")
        from app import create_app
        app = create_app(data_dir=data_dir)
        ad = FlaskAdapter(app)
        test_end_to_end(suite, ad, data_dir)
        test_confirm_compliance_guard(suite)
        test_thumbnail_concurrency(suite)
        test_batch_rollback(suite)

    ok = suite.summarize()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
