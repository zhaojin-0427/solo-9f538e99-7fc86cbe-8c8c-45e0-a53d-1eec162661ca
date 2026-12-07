"""上传照片的类型识别、原片落盘与缩略图生成。

不信任客户端扩展名：按魔数识别 JPEG/PNG/GIF/WEBP。

管道分两阶段，避免“缩略图生成慢”阻塞其它页面的写操作：

* :func:`save_original` 只做魔数/大小校验并把**原图**写入 ``uploads/``，
  不碰 Pillow、不碰数据库事务；
* :func:`make_thumbnail` 单独生成 480px JPEG 缩略图到 ``thumbs/``，
  由后台缩略图 worker 在整批入账**提交之后**逐张调用，成功后回写
  ``photos.thumb_name`` 与 ``thumb_status``。缩略图失败不影响原图入库，
  快照的 ``thumb_url`` 会自动回退到原图地址。

:func:`save_photo` 保留为“原图 + 缩略图”的同步组合，供旧调用/测试使用。
"""

from __future__ import annotations

import io
import secrets
from pathlib import Path

from flask import current_app

try:  # Pillow 是 requirements 中的依赖；缺失时仍可运行（无缩略图）
    from PIL import Image, ImageOps, UnidentifiedImageError
    _HAS_PIL = True
except Exception:  # pragma: no cover - 降级路径
    _HAS_PIL = False

# 魔数 -> 规范扩展名 / content type
_MAGIC = (
    (b"\xff\xd8\xff", "jpg", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "png", "image/png"),
    (b"GIF87a", "gif", "image/gif"),
    (b"GIF89a", "gif", "image/gif"),
)


def sniff_image(data: bytes) -> tuple[str, str] | None:
    for magic, ext, ctype in _MAGIC:
        if data.startswith(magic):
            return ext, ctype
    # WEBP: RIFF????WEBP
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    return None


def safe_original_name(name: str) -> str:
    """保留中文等字符的文件名展示用名，去掉路径与控制字符。"""
    name = Path(name or "photo").name
    name = "".join(ch for ch in name if ord(ch) >= 32 and ch not in '\\/')
    return name.strip()[:180] or "photo"


def data_dir() -> Path:
    return Path(current_app.config["DATA_DIR"])


def upload_dir() -> Path:
    path = data_dir() / "uploads"
    path.mkdir(parents=True, exist_ok=True)
    return path


def thumb_dir() -> Path:
    path = data_dir() / "thumbs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _dirs() -> tuple[Path, Path]:
    return upload_dir(), thumb_dir()


def validate_image_bytes(data: bytes) -> tuple[str, str]:
    """空内容/超限/非图片统一抛 ValueError。"""
    if not data:
        raise ValueError("照片内容为空")
    if len(data) > current_app.config["MAX_FILE_BYTES"]:
        raise ValueError(
            f"单张照片超过 {current_app.config['MAX_FILE_MB']}MB 限制"
        )
    detected = sniff_image(data)
    if detected is None:
        raise ValueError("仅支持 JPEG / PNG / GIF / WEBP 图片文件")
    return detected


def save_original(data: bytes, original_name: str) -> dict[str, str | int | None]:
    """校验并保存一张原图（不生成缩略图），返回存储信息。失败抛 ValueError。

    该函数只做文件 IO，调用方应在数据库事务**之外**调用，这样慢磁盘/大文件
    不会长时间持有 SQLite 写锁。
    """
    ext, content_type = validate_image_bytes(data)
    upload_dir_path = upload_dir()
    stem = secrets.token_hex(16)
    stored_name = f"{stem}.{ext}"
    (upload_dir_path / stored_name).write_bytes(data)
    return {
        "stored_name": stored_name,
        "stem": stem,
        "thumb_name": None,
        "original_name": safe_original_name(original_name),
        "content_type": content_type,
        "size": len(data),
    }


def make_thumbnail(data: bytes, stem: str) -> str | None:
    """为已落盘原图的字节生成缩略图，返回缩略图文件名；失败返回 None。

    ``stem`` 与原图 stored_name 去掉扩展名一致，缩略图固定为
    ``<stem>.jpg``，因此同一张原图重复生成也是幂等覆盖。
    """
    if not _HAS_PIL:  # pragma: no cover - 降级路径
        return None
    try:
        with Image.open(io.BytesIO(data)) as im:
            # 手机照片常带 EXIF 方向标记；先按标记旋转，避免缩略图方向错误
            try:
                im = ImageOps.exif_transpose(im)
            except Exception:
                pass
            if im.mode in ("P", "RGBA", "LA"):
                im = im.convert("RGB")
            im.thumbnail((480, 480))
            thumb_name = f"{stem}.jpg"
            im.save(thumb_dir() / thumb_name, "JPEG", quality=82, optimize=True)
            return thumb_name
    except (UnidentifiedImageError, OSError, ValueError):
        # 缩略图失败不影响原图入库；快照回退到原图预览
        return None


def save_photo(data: bytes, original_name: str) -> dict[str, str | int | None]:
    """校验并保存一张照片（原图 + 同步缩略图），返回存储信息。失败抛 ValueError。

    保留给需要“一次性拿到缩略图”的旧调用；上传主链路已改为
    :func:`save_original` + 后台 worker。
    """
    info = save_original(data, original_name)
    stem = str(info["stem"])
    info["thumb_name"] = make_thumbnail(data, stem)
    return info


def delete_photo_files(stored_name: str, thumb_name: str | None) -> None:
    base = data_dir()
    for path in (base / "uploads" / stored_name,
                 base / "thumbs" / (thumb_name or "")):
        try:
            if path and path.exists():
                path.unlink()
        except OSError:
            pass


def delete_upload_only(stored_name: str) -> None:
    """整批入账失败时清理已暂存的原图。"""
    try:
        p = upload_dir() / stored_name
        if p.exists():
            p.unlink()
    except OSError:
        pass
