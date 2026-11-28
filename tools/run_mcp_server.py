#!/usr/bin/env python3
"""《雷霆战机：集结》MCP Server 启动入口（供 Windows 上 DeepSeek dsh 等 Agent 直接接入）。

用法：
    # 1) 本地 Streamable HTTP 模式（推荐，匹配 dsh 的 @deepseek-ai/dsh-mcp-client，默认 8771 避开 m7a 的 8770）：
    .venv\\Scripts\\python.exe tools\\run_mcp_server.py --transport streamable-http --host 127.0.0.1 --port 8771

    # 2) 本地 stdio 模式（适合直接由客户端拉起子进程）：
    .venv\\Scripts\\python.exe tools\\run_mcp_server.py --transport stdio
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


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
    args = parser.parse_args()

    from agent.mcp_server import build_http_app, create_mcp_server

    mcp = create_mcp_server()
    if args.transport == "stdio":
        mcp.run(transport="stdio")
    elif args.transport == "streamable-http":
        import uvicorn

        app = build_http_app(mcp, bearer_token=args.token)
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    else:
        import uvicorn

        uvicorn.run(mcp.sse_app(), host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
