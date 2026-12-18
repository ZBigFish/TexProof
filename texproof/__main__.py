from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

from .server import run_server
from . import __version__


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "web":
        raw_argv = raw_argv[1:]
    parser = argparse.ArgumentParser(
        prog="texproof",
        description="TexProof — 本地 LaTeX 论文修订审阅台。运行 `texproof` 或 `texproof web` 启动本地网页界面。",
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8765, help="首选端口（被占用时自动向后尝试）")
    parser.add_argument(
        "--data-dir",
        "--home",
        dest="data_dir",
        default=None,
        help="全局配置与项目登记目录（默认：用户目录下的 .texproof）",
    )
    parser.add_argument("--demo", action="store_true", help="首次启动时载入内置的合成示例（虚构内容，仅用于演示；默认不载入）")
    parser.add_argument("--sample-dir", default=None, help="与 --demo 配合的样例文件夹（默认：安装包内的合成示例）")
    parser.add_argument("--no-sample", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--version", action="version", version=f"TexProof {__version__}")
    args = parser.parse_args(raw_argv)

    cwd = Path.cwd()
    default_home = os.environ.get("TEXPROOF_HOME") or str(Path.home() / ".texproof")
    data_dir = Path(args.data_dir).expanduser().resolve() if args.data_dir else Path(default_home).expanduser().resolve()
    sample = None
    if not args.no_sample:
        if args.demo:
            sample_candidate = (
                Path(args.sample_dir).expanduser().resolve()
                if args.sample_dir
                else Path(__file__).resolve().parent / "demo"
            )
            if sample_candidate.is_dir():
                sample = sample_candidate
        elif args.sample_dir:
            sample_candidate = Path(args.sample_dir).expanduser().resolve()
            if sample_candidate.is_dir():
                sample = sample_candidate
    return run_server(
        project_root=cwd,
        data_dir=data_dir,
        host=args.host,
        port=args.port,
        sample_dir=sample,
        open_browser=not args.no_browser,
    )


if __name__ == "__main__":
    raise SystemExit(main())
