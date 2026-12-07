"""Flask 应用工厂。"""

from __future__ import annotations

import os
from pathlib import Path

from flask import Flask

from .db import connect, init_db, resolve_data_dir


def create_app(data_dir: str | Path | None = None) -> Flask:
    base_dir = Path(__file__).resolve().parent.parent
    if data_dir is None:
        data_dir = os.environ.get("DATA_DIR") or (base_dir / "data")
    data_path = resolve_data_dir(data_dir)

    app = Flask(
        __name__,
        template_folder=str(Path(__file__).resolve().parent / "templates"),
        static_folder=str(Path(__file__).resolve().parent / "static"),
    )
    app.config.update(
        DATA_DIR=str(data_path),
        DATABASE_PATH=str(data_path / "ring.db"),
        SECRET_KEY=os.environ.get("SECRET_KEY", "ring-arranger-dev-secret-key"),
        MAX_FILE_MB=int(os.environ.get("MAX_FILE_MB", "12")),
        # 24 张 * 12MB + 表单余量
        MAX_CONTENT_LENGTH=int(os.environ.get("MAX_CONTENT_LENGTH", str(300 * 1024 * 1024))),
    )
    app.config["MAX_FILE_BYTES"] = app.config["MAX_FILE_MB"] * 1024 * 1024

    # 初始化数据库（启动即建表、补齐 12 角位、旧库迁移）
    conn = connect(app.config["DATABASE_PATH"])
    try:
        init_db(conn)
    finally:
        conn.close()

    from .routes import register_routes
    register_routes(app)

    # 后台缩略图 worker：整批入账后异步生成缩略图，不阻塞任何 HTTP 请求/写事务。
    # 单 Gunicorn worker 进程内只有一个 worker 线程；守护线程随进程退出。
    from .thumbnail_worker import ThumbnailWorker
    app.extensions["thumb_worker"] = ThumbnailWorker(app)

    return app
