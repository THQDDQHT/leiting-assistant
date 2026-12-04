from __future__ import annotations

import os
from pathlib import Path

STOP_FLAG_FILE = Path(__file__).resolve().parents[2] / "runtime" / "combat_stop.flag"


def stop_requested() -> bool:
    """Only MCP-managed AgentServer processes consume the MCP stop flag."""
    flag = os.environ.get("LEITING_STOP_FLAG")
    return bool(flag and Path(flag).is_file())
