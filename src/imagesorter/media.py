"""Image probing, thumbnail/preview generation, and lossless/pixel editing.

Pillow is imported lazily inside functions so the package can be imported and
CLI help / non-image operations can run even if Pillow is missing.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

from .fs import atomic_write, require

SUPPORTED_FORMATS = {"JPEG", "PNG", "WEBP", "GIF"}
EDITABLE_FORMATS = {"JPEG", "PNG", "WEBP"}
IMAGE_EXTS = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif",
    ".bmp", ".tif", ".tiff", ".jfif", ".avif",
}
HEIF_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"}


def has_pillow() -> bool:
    try:
        import PIL  # noqa: F401
        return True
    except ImportError:
        return False


def has_heif_support() -> bool:
    try:
        import pillow_heif  # noqa: F401
        return True
    except ImportError:
        return False


def _ensure_pillow():
    try:
        from PIL import Image, ImageOps
        return Image, ImageOps
    except ImportError as exc:
        raise ValueError("当前 Python 环境缺少 Pillow，请先执行 pip install Pillow") from exc


def is_heif_bytes(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            head = f.read(16)
        return len(head) >= 12 and head[4:8] == b"ftyp" and head[8:12] in HEIF_BRANDS
    except OSError:
        return False


_decode_slots = threading.BoundedSemaphore(2)


class HeifDecodeError(ValueError):
    """An unavailable or unusable HEIF decoder, reported as an unsupported item."""


def _find_ffmpeg() -> str | None:
    configured = os.environ.get("IMAGESORTER_FFMPEG")
    if configured and os.path.isfile(configured) and os.access(configured, os.X_OK):
        if os.name != "nt" or configured.lower().endswith(".exe"):
            return os.path.abspath(configured)
    return shutil.which("ffmpeg")


def _decode_heif(path: Path, Image):
    exe = _find_ffmpeg()
    if not exe:
        raise HeifDecodeError("HEIC/HEIF 需要 pillow-heif 或 FFmpeg，请检查 PATH 或 IMAGESORTER_FFMPEG")
    # Force the ISO media demuxer and local files only, even for a misleading suffix.
    args = [exe, "-nostdin", "-hide_banner", "-loglevel", "error",
            "-protocol_whitelist", "file", "-f", "mov", "-i", str(path.resolve()),
            "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"]
    with _decode_slots:
        try:
            proc = subprocess.run(args, shell=False, capture_output=True, timeout=60,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as exc:
            raise HeifDecodeError("FFmpeg 解码 HEIC 超时（60 秒）") from exc
        except OSError as exc:
            raise HeifDecodeError("无法启动 FFmpeg，请检查程序路径和执行权限") from exc
        if proc.returncode:
            raise HeifDecodeError(f"FFmpeg 无法解码 HEIC（退出码 {proc.returncode}），请检查文件或解码器版本")
        try:
            im = Image.open(io.BytesIO(proc.stdout), formats=["PNG"])
            im.load()
        except Exception as exc:
            raise HeifDecodeError("FFmpeg 未返回有效的 PNG 图像") from exc
        im.format = "HEIC"
        return im


def _open_image(path: Path, Image):
    if path.suffix.lower() in {".heic", ".heif"} or is_heif_bytes(path):
        if not has_heif_support():
            return _decode_heif(path, Image)
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except Exception as exc:
            raise HeifDecodeError(f"HEIC 解码器不可用：{exc}") from exc
    return Image.open(path)


def probe_image(path: Path) -> dict[str, Any]:
    """Read image metadata and EXIF tags without modifying the file."""
    try:
        size = path.stat().st_size
    except OSError as exc:
        return {"status": "error", "reason": f"无法读取文件：{exc}"}
    if size <= 0:
        return {"status": "error", "reason": "零字节文件"}

    Image, _ = _ensure_pillow()
    try:
        with _open_image(path, Image) as im:
            fmt = (im.format or "").upper()
            if fmt == "HEIF":
                fmt = "HEIC"
            if fmt not in SUPPORTED_FORMATS and fmt != "HEIC":
                return {"status": "unsupported", "format": fmt or "UNKNOWN", "reason": f"不支持的格式：{fmt or path.suffix}"}
            im.load()
            w, h = im.size
            exif_tags: dict[str, str] = {}
            try:
                exif = im.getexif()
                if exif:
                    if exif.get(274) in (5, 6, 7, 8):
                        w, h = h, w
                    if 306 in exif:
                        exif_tags["DateTime"] = str(exif[306])
                    try:
                        exif_ifd = exif.get_ifd(0x8769)
                    except Exception:
                        exif_ifd = {}
                    if 0x9003 in exif_ifd:
                        exif_tags["DateTimeOriginal"] = str(exif_ifd[0x9003])
                    if 0x9004 in exif_ifd:
                        exif_tags["DateTimeDigitized"] = str(exif_ifd[0x9004])
            except Exception:
                pass
            return {
                "status": "ok",
                "format": fmt,
                "width": int(w),
                "height": int(h),
                "size_bytes": int(size),
                "exif": exif_tags,
            }
    except HeifDecodeError as exc:
        return {"status": "unsupported", "format": "HEIC", "reason": str(exc)}
    except Exception as exc:
        return {"status": "error", "reason": f"图片损坏或无法解码：{exc}"}


def _to_rgb_white_bg(im, Image):
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg
    if im.mode != "RGB":
        return im.convert("RGB")
    return im


def render_jpeg_variant(src_path: Path, max_side: int | None, quality: int = 85) -> bytes:
    Image, ImageOps = _ensure_pillow()
    with _open_image(src_path, Image) as raw:
        im = ImageOps.exif_transpose(raw)
        if getattr(im, "is_animated", False):
            im.seek(0)
            im = im.copy()
        if max_side is not None:
            im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        rgb = _to_rgb_white_bg(im, Image)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=quality)
        return buf.getvalue()


def generate_thumbnail(src_path: Path, dst_path: Path, max_side: int = 360) -> bytes:
    data = render_jpeg_variant(src_path, max_side=max_side, quality=85)
    atomic_write(dst_path, data)
    return data


def generate_preview(src_path: Path, dst_path: Path, max_side: int = 1600) -> bytes:
    data = render_jpeg_variant(src_path, max_side=max_side, quality=88)
    atomic_write(dst_path, data)
    return data


def apply_edit_ops(src_path: Path, fmt: str, ops: Any) -> tuple[bytes, bytes, int, int, str]:
    """Apply rotate/flip/crop ops to JPEG/PNG/WEBP and return (img_bytes, thumb_bytes, w, h, summary)."""
    require(fmt in EDITABLE_FORMATS, f"暂不支持编辑 {fmt} 格式图片")
    require(isinstance(ops, list) and 1 <= len(ops) <= 20, "编辑操作无效（需为 1–20 步）")
    labels: list[str] = []
    for idx, step in enumerate(ops):
        require(isinstance(step, dict), "编辑步骤格式无效")
        kind = step.get("op")
        if kind == "rotate":
            deg = step.get("deg")
            require(type(deg) is int and deg in (90, -90, 180), "旋转角度无效（仅支持 90 / -90 / 180）")
            labels.append({90: "顺时针90°", -90: "逆时针90°", 180: "旋转180°"}[deg])
        elif kind == "flip":
            axis = step.get("axis")
            require(axis in ("h", "v"), "翻转方向无效（仅支持 h / v）")
            labels.append("水平镜像" if axis == "h" else "垂直翻转")
        elif kind == "crop":
            require(idx == len(ops) - 1, "裁剪必须是最后一步且至多一次")
            x, y, w, h = step.get("x"), step.get("y"), step.get("w"), step.get("h")
            require(
                all(type(v) is int for v in (x, y, w, h)) and x >= 0 and y >= 0 and w >= 1 and h >= 1,
                "裁剪参数无效",
            )
            labels.append(f"裁剪{w}x{h}")
        else:
            require(False, "未知的编辑操作")

    Image, ImageOps = _ensure_pillow()
    with Image.open(src_path) as raw_im:
        exif = raw_im.getexif()
        if exif:
            exif[274] = 1
        exif_bytes = exif.tobytes() if exif else None
        im = ImageOps.exif_transpose(raw_im)
        for step in ops:
            kind = step["op"]
            if kind == "rotate":
                deg = step["deg"]
                t = (
                    Image.Transpose.ROTATE_270 if deg == 90
                    else Image.Transpose.ROTATE_90 if deg == -90
                    else Image.Transpose.ROTATE_180
                )
                im = im.transpose(t)
            elif kind == "flip":
                t = (
                    Image.Transpose.FLIP_LEFT_RIGHT if step["axis"] == "h"
                    else Image.Transpose.FLIP_TOP_BOTTOM
                )
                im = im.transpose(t)
            elif kind == "crop":
                w0, h0 = im.size
                x, y, w, h = step["x"], step["y"], step["w"], step["h"]
                require(x + w <= w0 and y + h <= h0, "裁剪区域超出图片范围")
                im = im.crop((x, y, x + w, y + h))
        new_w, new_h = im.size
        require(new_w >= 1 and new_h >= 1, "编辑后图片尺寸无效")

        out = io.BytesIO()
        kw = {"exif": exif_bytes} if exif_bytes else {}
        if fmt == "JPEG":
            save_im = im.convert("RGB") if im.mode not in ("RGB", "L") else im
            save_im.save(out, format="JPEG", quality=95, subsampling=0, **kw)
        elif fmt == "PNG":
            im.save(out, format="PNG", **kw)
        else:
            im.save(out, format="WEBP", quality=95, **kw)
        img_bytes = out.getvalue()

        t_im = im.copy()
        t_im.thumbnail((360, 360), Image.Resampling.LANCZOS)
        t_rgb = _to_rgb_white_bg(t_im, Image)
        t_out = io.BytesIO()
        t_rgb.save(t_out, format="JPEG", quality=85)
        thumb_bytes = t_out.getvalue()

    return img_bytes, thumb_bytes, int(new_w), int(new_h), "编辑图片(" + "、".join(labels) + ")"
