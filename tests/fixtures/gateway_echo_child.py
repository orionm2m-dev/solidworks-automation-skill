"""Fake child server for the gateway tests: reports its environment and imitates solidworks_connect."""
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
def solidworks_connect(params: dict | None = None) -> str:
    """Like the real server: one argument named params."""
    p = params or {}
    pid = p.get("process_id") or 4242
    return json.dumps({"status": "ok", "process_id": pid})


@mcp.tool()
def read_file(path: str) -> str:
    return json.dumps({"status": "ok", "path": path})


@mcp.tool()
def spawn_sleeper() -> str:
    """Start a long-lived grandchild process, like a SOLIDWORKS launched by the real server."""
    import subprocess
    import sys
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return json.dumps({"status": "ok", "process_id": proc.pid})


@mcp.tool()
def slow(seconds: float = 5.0) -> str:
    import time
    time.sleep(seconds)
    return json.dumps({"status": "ok", "slept": seconds})


@mcp.tool()
def crash() -> str:
    os._exit(3)


if __name__ == "__main__":
    mcp.run(transport="stdio")
