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


def _failed_launch(p: dict) -> str:
    """Launches that do not attach, chosen by version: 2010 the process starts; 2011 it does not, and the receipt names
    someone else's process; 2012 the process starts and the call hangs until that process ends."""
    import subprocess
    import sys
    import time
    from pathlib import Path
    receipt = Path(p["startup_receipt_path"])
    if p["version"] == 2011:
        receipt.write_text(json.dumps({"status": "uncertain", "process_id": int(os.environ["ECHO_FOREIGN_PID"])}), encoding="utf-8")
    else:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        receipt.write_text(json.dumps({"status": "pending", "process_id": None}), encoding="utf-8")  # as on a full disk
        if p["version"] == 2012:
            proc.wait()
        time.sleep(float(p.get("wait_seconds") or 0))
    return json.dumps({"status": "error", "error_code": "SW_EXECUTABLE_LAUNCH_UNCERTAIN", "message": "no moniker"})


@mcp.tool()
def solidworks_runtime_status() -> str:
    return json.dumps({"status": "ready", "server_process_id": os.getpid()})


@mcp.tool()
def work_in(process_id: int) -> str:
    """Like every tool that works through COM: the answer names the process the server is attached to."""
    return json.dumps({"status": "ok", "process_id": process_id, "runtime_identity": {"server_process_id": os.getpid()}})


@mcp.tool()
def look_at(process_id: int) -> str:
    """Like a tool that reads a process from outside, without COM."""
    return json.dumps({"status": "inconclusive", "process_id": process_id})


@mcp.tool()
def solidworks_connect(params: dict | None = None) -> str:
    """Like the real server: one argument named params."""
    p = params or {}
    if p.get("launch_new_instance") and p.get("version") in (2010, 2011, 2012):
        return _failed_launch(p)
    pid = p.get("process_id") or 4242
    if os.path.exists("busy.flag"):  # in the workspace: SOLIDWORKS stands in a dialog and refuses COM calls
        return json.dumps({"status": "error", "message": "call was rejected by callee"})
    return json.dumps({"status": "ok", "process_id": pid})


@mcp.tool()
def solidworks_recover() -> str:
    """Like the real one: finds the windows of its process without COM and closes the dialog."""
    if os.path.exists("busy.flag"):
        os.remove("busy.flag")
    return json.dumps({"status": "ok", "process_id": int(os.environ["SOLIDWORKS_MCP_PROCESS_ID"])})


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
def add_line(seconds: float = 0.0) -> str:
    """A call that changes something: running it twice shows."""
    import time
    with open("lines.txt", "a", encoding="utf-8") as handle:
        handle.write("x\n")
    time.sleep(seconds)
    with open("lines.txt", encoding="utf-8") as handle:
        return json.dumps({"status": "ok", "lines": len(handle.readlines())})


@mcp.tool()
def crash() -> str:
    os._exit(3)


if __name__ == "__main__":
    mcp.run(transport="stdio")
