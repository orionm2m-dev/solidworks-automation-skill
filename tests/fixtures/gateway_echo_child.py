"""Поддельный дочерний сервер для тестов шлюза: показывает своё окружение и имитирует solidworks_connect."""
import json
import os

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("echo-child")


@mcp.tool()
def whoami() -> str:
    return json.dumps({"status": "ok", "client": os.environ.get("SOLIDWORKS_MCP_SHARED_CLIENT"),
                       "workspace": os.environ.get("SOLIDWORKS_MCP_WORKSPACE"), "cwd": os.getcwd(),
                       "pid_env": os.environ.get("SOLIDWORKS_MCP_PROCESS_ID"), "child_pid": os.getpid()})


@mcp.tool()
def solidworks_connect(process_id: int | None = None, launch_new_instance: bool = False,
                       launch_mode: str = "com", startup_receipt_path: str | None = None) -> str:
    pid = process_id if process_id is not None else 4242
    return json.dumps({"status": "ok", "process_id": pid})


@mcp.tool()
def read_file(path: str) -> str:
    return json.dumps({"status": "ok", "path": path})


if __name__ == "__main__":
    mcp.run(transport="stdio")
