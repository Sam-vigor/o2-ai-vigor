"""Unified top-level CLI & Web Workbench entry point for O2 AI Commodity Auditor.

Subcommands:
  python app.py build    ...
  python app.py infer    ...
  python app.py annotate ...
  python app.py evaluate ...
  python app.py iterate  ...
  python app.py serve    [--host 127.0.0.1] [--port 8000] [--state-dir ./state]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _dispatch_cli(cmd: str, rest: list[str]) -> int:
    if cmd == "build":
        from builder.cli_build import main as build_main

        return build_main(["build", *rest])
    if cmd == "infer":
        from runtime.cli_infer import main as infer_main

        return infer_main(["infer", *rest])
    if cmd == "annotate":
        from runtime.annotate.cli_annotate import main as annotate_main

        return annotate_main(["annotate", *rest])
    if cmd == "evaluate":
        from eval_framework.cli_evaluate import main as eval_main

        return eval_main(["evaluate", *rest])
    if cmd == "iterate":
        from iterate.cli_iterate import main as iterate_main

        return iterate_main(["iterate", *rest])
    raise ValueError(f"Unknown command: {cmd}")


def _serve_main(argv: list[str]) -> int:
    import uvicorn

    from ui.api_server import create_app

    parser = argparse.ArgumentParser(
        prog="app.py serve",
        description="Launch the O2 AI Commodity Auditor Web Workbench",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000)")
    parser.add_argument(
        "--state-dir",
        dest="state_dir",
        type=Path,
        default=Path(__file__).resolve().parent / "state",
        help="Persistent SQLite & artifact state directory",
    )
    args = parser.parse_args(argv)

    app = create_app(state_dir=args.state_dir)
    print(f"O2 AI 商品审核官产品化工作台已启动: http://{args.host}:{args.port}", flush=True)
    print(f"持久化状态目录: {Path(args.state_dir).resolve()}", flush=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cli_cmds = ("build", "infer", "annotate", "evaluate", "iterate")

    if not args or args[0] in ("-h", "--help"):
        print(
            "用法: python app.py <subcommand> [options]\n\n"
            "可用子命令:\n"
            "  build     规则编译与产物构建\n"
            "  infer     基于构建产物的多模态推理与证据链输出\n"
            "  annotate  SoM 视觉目标定位标注\n"
            "  evaluate  隔离评测插件执行与版本对比\n"
            "  iterate   教师反馈安全审核、局部补丁与零退化熔断\n"
            "  serve     启动产品化 Web 工作台 (--host 127.0.0.1 --port 8000 --state-dir ./state)\n\n"
            "查看子命令参数: python app.py <subcommand> --help"
        )
        return 0

    cmd = args[0]
    rest = args[1:]
    if cmd in cli_cmds:
        try:
            return _dispatch_cli(cmd, rest)
        except Exception as exc:
            print(f"[{cmd} ERROR] {exc}", file=sys.stderr)
            return 1
    if cmd == "serve":
        return _serve_main(rest)

    print(f"未知子命令: {cmd!r}。运行 `python app.py --help` 查看帮助。", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
