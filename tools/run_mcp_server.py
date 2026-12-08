#!/usr/bin/env python3
"""《雷霆战机：集结》MCP Server 启动入口（供 Windows 上 DeepSeek dsh 等 Agent 直接接入）。

用法：
    # 1) 本地 Streamable HTTP 模式（推荐，匹配 dsh 的 @deepseek-ai/dsh-mcp-client，默认 8771 避开 m7a 的 8770）：
    .venv\Scripts\python.exe tools\run_mcp_server.py --transport streamable-http --host 127.0.0.1 --port 8771

    # 2) 本地 stdio 模式（适合直接由客户端拉起子进程）：
    .venv\Scripts\python.exe tools\run_mcp_server.py --transport stdio
"""

from __future__ import annotations

import argparse
import logging
from logging.handlers import RotatingFileHandler
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _attach_rotating_file_logger(log_file: str) -> None:
    """在 HTTP/SSE 隐藏守护模式下将日志持久化到轮转文件。"""
    target = Path(log_file).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    handler = RotatingFileHandler(
        str(target),
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setLevel(logging.INFO)
    handler.setFormatter(fmt)
    logging.getLogger().addHandler(handler)


def main() -> int:
    # stdio 模式下 stdout 严格保留给 MCP JSON-RPC 帧，所有日志一律输出到 stderr
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    parser = argparse.ArgumentParser(description="启动雷霆战机助手 MCP Server")
    parser.add_argument(
        "--transport",
        choices=("streamable-http", "stdio", "sse"),
        default="streamable-http",
        help="MCP 传输协议（dsh 推荐 streamable-http）",
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP/SSE 监听地址")
    parser.add_argument("--port", type=int, default=8771, help="HTTP/SSE 监听端口（避开 m7a 8770）")
    parser.add_argument(
        "--token",
        default=os.environ.get("LEITING_MCP_TOKEN", ""),
        help="可选 Bearer Token（留空则仅监听本机 127.0.0.1 免鉴权）",
    )
    parser.add_argument(
        "--log-file",
        default=os.environ.get("LEITING_MCP_LOG_FILE", ""),
        help="可选日志文件路径（HTTP/SSE 隐藏守护模式推荐指定）",
    )
    args = parser.parse_args()

    if args.transport != "stdio":
        host_norm = (args.host or "").strip().lower()
        tok = (args.token or "").strip()
        if host_norm not in ("127.0.0.1", "localhost", "::1") and len(tok) < 16:
            parser.error("监听非本机地址时必须提供至少 16 位的 --token / LEITING_MCP_TOKEN")

    use_file_log = args.transport != "stdio" and bool((args.log_file or "").strip())
    if use_file_log:
        _attach_rotating_file_logger(args.log_file)

    from agent.mcp_server import build_http_app, create_mcp_server

    mcp = create_mcp_server(prewarm_yolo=True)
    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        import uvicorn

        app = build_http_app(mcp, bearer_token=args.token, transport=args.transport, host=args.host)
        uvicorn_kwargs = {"host": args.host, "port": args.port, "log_level": "info"}
        if use_file_log:
            uvicorn_kwargs["log_config"] = None
        uvicorn.run(app, **uvicorn_kwargs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
