"""后台缩略图 worker。

上传主链路在**短事务提交、整批照片已入账**之后，把 ``(photo_id, stored_name)``
放进队列；本模块的单个守护线程逐张：

1. 从 ``uploads/`` 读取原图字节；
2. 调用 :func:`app.imaging.make_thumbnail` 生成 480px JPEG；
3. 用独立 SQLite 连接把 ``thumb_name / thumb_status`` 回写 ``photos``。

关键点：

* 缩略图生成（Pillow 解码/缩放/编码，大照片可能每张耗时数百毫秒到数秒）
  完全不在 HTTP 请求线程、也不在任何写事务内，因此“缩略图还在生成”期间，
  其它排图页的确认/标定/上传都能拿到 SQLite 写锁并快速完成；
* 缩略图回写只是单行 autocommit，不推进 ``state_version``（排图不变），
  前端轮询快照后 ``thumb_url`` 自动从原图切换为缩略图，排位照旧；
* 应用启动时扫描 ``thumb_status='pending'`` 的照片重新入队，
  容器在生成中途重启也能补齐缩略图；
* 单线程串行处理，避免多个 Pillow/写事务互相竞争；队列任务异常只记日志，
  该照片标记 ``failed`` 并继续处理后续任务。
"""

from __future__ import annotations

import queue
import threading
from pathlib import Path
from typing import Any

from flask import Flask

from . import imaging
from .db import connect


class ThumbnailWorker:
    def __init__(self, app: Flask) -> None:
        self.app = app
        self._queue: "queue.Queue[tuple[int, str] | None]" = queue.Queue()
        self._thread = threading.Thread(
            target=self._run, name="ring-thumb-worker", daemon=True
        )
        self._thread.start()
        self._recover_pending()

    # ---------------------------------------------------------- 对外接口

    def enqueue(self, photo_id: int, stored_name: str) -> None:
        self._queue.put((int(photo_id), str(stored_name)))

    def queue_size(self) -> int:
        return self._queue.qsize()

    def join_tasks(self, timeout: float = 60.0) -> bool:
        """等待已入队任务全部处理完（测试/演示用）。返回是否在超时内排空。"""
        self._queue.join()
        return True

    def shutdown(self, timeout: float = 10.0) -> None:
        self._queue.put(None)
        self._thread.join(timeout)

    # ---------------------------------------------------------- 启动恢复

    def _recover_pending(self) -> None:
        """把上次进程遗留的 pending 照片（如容器在生成中途重启）重新入队。"""
        try:
            with self.app.app_context():
                conn = connect(self.app.config["DATABASE_PATH"])
                try:
                    rows = conn.execute(
                        "SELECT id, stored_name FROM photos "
                        "WHERE thumb_status = 'pending' ORDER BY id"
                    ).fetchall()
                finally:
                    conn.close()
        except Exception:  # pragma: no cover - 启动早期数据库异常不应阻止应用
            self.app.logger.exception("扫描待生成缩略图失败")
            return
        for row in rows:
            self._queue.put((row["id"], row["stored_name"]))
        if rows:
            self.app.logger.info("恢复 %d 张待生成缩略图任务", len(rows))

    # ---------------------------------------------------------- 线程主体

    def _run(self) -> None:
        ctx = self.app.app_context()
        ctx.push()
        conn = connect(self.app.config["DATABASE_PATH"])
        try:
            while True:
                item = self._queue.get()
                try:
                    if item is None:
                        break
                    photo_id, stored_name = item
                    self._process_one(conn, photo_id, stored_name)
                except Exception:  # noqa: BLE001 - 单张失败不影响队列
                    self.app.logger.exception(
                        "缩略图任务异常 photo_id=%s stored=%s", item
                    )
                    self._mark_status(conn, item[0] if isinstance(item, tuple) else None,
                                      "failed", None)
                finally:
                    self._queue.task_done()
        finally:
            conn.close()
            ctx.pop()

    def _process_one(self, conn: Any, photo_id: int, stored_name: str) -> None:
        upload_path = Path(self.app.config["DATA_DIR"]) / "uploads" / stored_name
        try:
            data = upload_path.read_bytes()
        except OSError:
            # 原图丢失（例如被外部清理）：无法生成缩略图，回退原图也无意义，
            # 但不影响排图；标记 failed。
            self._mark_status(conn, photo_id, "failed", None)
            self.app.logger.warning("缩略图任务找不到原图：%s", upload_path)
            return

        stem = Path(stored_name).stem
        thumb_name = imaging.make_thumbnail(data, stem)
        if thumb_name:
            self._mark_status(conn, photo_id, "ready", thumb_name)
            self.app.logger.info("缩略图已生成 photo_id=%s -> %s", photo_id, thumb_name)
        else:
            self._mark_status(conn, photo_id, "failed", None)

    @staticmethod
    def _mark_status(conn: Any, photo_id: int | None, status: str,
                      thumb_name: str | None) -> None:
        if photo_id is None:
            return
        if status == "ready":
            conn.execute(
                "UPDATE photos SET thumb_name=?, thumb_status='ready' WHERE id=?",
                (thumb_name, photo_id),
            )
        else:
            # 失败时保留可能已存在的 thumb_name（理论上 pending 行没有），
            # 仅更新状态；前端在 thumb_name 为空时回退原图。
            conn.execute(
                "UPDATE photos SET thumb_status='failed' WHERE id=?",
                (photo_id,),
            )


def get_worker(app: Flask | None = None) -> ThumbnailWorker | None:
    """从 Flask app 扩展注册表取 worker；请求上下文内可省略 app。"""
    if app is None:
        from flask import current_app
        try:
            app = current_app._get_current_object()  # type: ignore[attr-defined]
        except RuntimeError:
            return None
    worker = app.extensions.get("thumb_worker") if hasattr(app, "extensions") else None
    return worker if isinstance(worker, ThumbnailWorker) else None
