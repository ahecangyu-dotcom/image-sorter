"""Command-line entry point for ImageSorter."""

import argparse
from pathlib import Path
from typing import Sequence

from . import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="image-sorter",
        description="ImageSorter — 本地离线图片时间线整理与人工分类工具",
    )
    parser.add_argument("--version", action="version", version=f"ImageSorter {__version__}")
    parser.add_argument("--port", type=int, default=8765, help="起始监听端口（默认 8765，占用时自动顺延）")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--no-auto-close", action="store_true", help="关闭最后一个页面后保持服务运行")
    parser.add_argument("--workspace", type=Path, default=None, help="启动时直接打开指定工作区目录")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    from .server import run_server

    return run_server(port=args.port, open_browser=not args.no_browser, workspace=args.workspace,
                      auto_close=not args.no_auto_close)
