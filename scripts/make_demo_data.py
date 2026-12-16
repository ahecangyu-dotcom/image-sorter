"""Generate synthetic demo images for testing and screenshots (zero real photos)."""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

from PIL import Image, ImageDraw


def _make_img(path: Path, size: tuple[int, int], color: tuple[int, int, int], label: str, fmt: str = "JPEG", exif_dt: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(im)
    draw.rectangle([8, 8, size[0] - 9, size[1] - 9], outline=(255, 255, 255), width=3)
    draw.text((20, 20), label, fill=(255, 255, 255))
    kw = {}
    if exif_dt and fmt == "JPEG":
        exif = Image.Exif()
        exif[0x9003] = exif_dt
        kw["exif"] = exif.tobytes()
    im.save(path, format=fmt, **kw)


def build_demo_dataset(out_dir: Path) -> None:
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)

    # Root unsorted images
    _make_img(out_dir / "IMG_20250110_083000.jpg", (480, 320), (42, 108, 92), "Mountain 2025", exif_dt="2025:01:10 08:30:00")
    _make_img(out_dir / "Screenshot_2025-02-14-12-00-00.png", (400, 400), (65, 92, 145), "Note PNG", fmt="PNG")
    _make_img(out_dir / "photo_webp.webp", (360, 240), (150, 88, 52), "Sunset WEBP", fmt="WEBP")
    _make_img(out_dir / "anim.gif", (200, 200), (110, 60, 120), "GIF Sample", fmt="GIF")

    # Duplicate copy of IMG_20250110_083000.jpg
    shutil.copy2(out_dir / "IMG_20250110_083000.jpg", out_dir / "IMG_20250110_083000_copy.jpg")

    # Existing first-level category folders
    _make_img(out_dir / "风景" / "lake_20240501_170000.jpg", (500, 300), (30, 110, 130), "Lake", exif_dt="2024:05:01 17:00:00")
    _make_img(out_dir / "风景" / "forest_20240602_091500.jpg", (500, 300), (35, 115, 65), "Forest", exif_dt="2024:06:02 09:15:00")
    _make_img(out_dir / "宠物" / "cat_20240808_142000.jpg", (420, 420), (165, 120, 70), "Cat", exif_dt="2024:08:08 14:20:00")

    # Cache folder & non-image file (should be ignored)
    _make_img(out_dir / ".thumbnails" / "thumb_cache.jpg", (100, 100), (80, 80, 80), "Cache")
    (out_dir / "readme.txt").write_text("non-image file", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate synthetic demo dataset for ImageSorter")
    parser.add_argument("output", type=Path, help="Target directory for synthetic demo photos")
    args = parser.parse_args()
    build_demo_dataset(args.output)
    print(f"Synthetic demo dataset created at: {args.output.resolve()}")


if __name__ == "__main__":
    main()
