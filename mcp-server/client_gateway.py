"""@brief Shared HTTP gateway for the SOLIDWORKS MCP server: one endpoint, one isolated server process per client.

Every client is identified by its bearer token. The gateway keeps one child process of the regular stdio server
(server.py, unchanged) per active client, so each client keeps its own SolidWorks process binding, environment,
operation lock and failure domain. The gateway itself never talks to SolidWorks.

On top of the forwarded tools the gateway adds:
- node_status: host, release, clients, children, SolidWorks processes and their owners;
- workspace_upload / workspace_download / workspace_list: file exchange with the client's workspace folder;
and it enforces, before a call reaches the child:
- absolute paths in arguments must lie in the client's workspace or its allowed roots;
- a process_id owned by another client is refused;
- new SolidWorks instances only by launch_mode="executable" with a startup receipt.

A call whose connection was lost runs on (cancelling it or closing its MCP session ends it). A client that sent an Idempotency-Key header with it can send the same call
with the same key again, in the same MCP session, and gets the answer of the first one: a key never runs twice.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import hmac
import itertools
import json
import math
import ntpath
import os
import platform
import re
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import anyio.lowlevel
import anyio.to_thread
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.server.lowlevel import Server

READING_TOOLS = ("node_status", "workspace_list", "workspace_download")  # harmless to run again
GATEWAY_TOOLS = ("node_status", "close_failed_launch", "restart_server", "workspace_upload", "workspace_download", "workspace_list")
CALL_KEY_HEADER = "Idempotency-Key"
KEPT_ANSWERS_SECONDS = 900.0  # so long the whole answer of a finished call can still be asked for by its key
KEPT_ANSWERS_BYTES = 32 * 1024 * 1024  # per client; the newest answer is kept whatever its size
LAST_CALLS = 5  # finished calls per client in node_status, besides the running ones
SESSION_IDLE_SECONDS = 26 * 3600.0  # an MCP session that ends takes its running call along: longer than any tool may run
KEPT_KEYS_SECONDS = SESSION_IDLE_SECONDS + 2 * 3600.0  # outlives the session of its call: a repeat never runs it again
SERVER_START_SECONDS = 180.0  # a client server that has not answered initialize by then is given up
PENDING_LAUNCH_SECONDS = 600.0  # how long a launch cut off from the gateway is still expected to start SOLIDWORKS
STUCK_LAUNCH_MARGIN_SECONDS = 60.0  # past its wait_seconds, after which the client may end the process of a hung launch
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # whole file sent in parts
MAX_UPLOAD_PART_BYTES = 2 * 1024 * 1024  # one call: base64 of it must stay under the SDK request limit (4 MB)
MAX_CHUNK_BYTES = 4 * 1024 * 1024
_WINDOWS_ABSOLUTE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")
_PID_KEYS = {"process_id"}


def log(text: str) -> None:
    """@brief A line for the gateway log. stderr is a file on the node's disk: when that is full the line is lost, not the call."""
    try:
        print(text, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


# ---------------------------------------------------------------- configuration

@dataclass
class ClientConfig:
    name: str
    token_sha256: str
    allowed_roots: list[str] = field(default_factory=list)
    allow_drafts: bool = False  # solidworks_run_draft: arbitrary Python on this PC, so only for trusted clients


@dataclass
class GatewayConfig:
    clients: list[ClientConfig]
    workspace_root: str
    child_command: str
    child_args: list[str]
    child_env: dict[str, str] = field(default_factory=dict)
    idle_seconds: float = 1800.0
    release: str = ""
    clients_file: str = ""
    max_solidworks: int = 0  # 0: no limit on SOLIDWORKS processes started through this node
    solidworks_memory_warn_gb: float = 10.0  # 0: never advise a client to restart its SOLIDWORKS
    inline_clients: list[ClientConfig] | None = None  # clients written in the config itself (loaded configs)

    @staticmethod
    def load(path: str | os.PathLike) -> "GatewayConfig":
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        clients_file = str(data.get("clients_file", ""))
        if clients_file and not os.path.isabs(clients_file):
            clients_file = str(Path(path).resolve().parent / clients_file)
        inline = parse_clients(data.get("clients", []))
        clients = merge_clients(inline, load_clients_file(clients_file) if clients_file else [])
        child = data["child"]
        memory_warn_gb = float(data.get("solidworks_memory_warn_gb", 10))
        if not (math.isfinite(memory_warn_gb) and memory_warn_gb >= 0):
            raise ValueError("solidworks_memory_warn_gb must be 0 (no advice) or a positive number of GiB")
        return GatewayConfig(clients=clients, workspace_root=data["workspace_root"], child_command=child["command"],
                             child_args=list(child.get("args", [])), child_env=dict(child.get("env", {})),
                             idle_seconds=float(data.get("idle_seconds", 1800)), release=str(data.get("release", "")),
                             clients_file=clients_file, max_solidworks=int(data.get("max_solidworks", 0)),
                             solidworks_memory_warn_gb=memory_warn_gb,
                             inline_clients=inline)


def parse_clients(items: list[dict]) -> list[ClientConfig]:
    clients = [ClientConfig(name=str(item["name"]), token_sha256=str(item["token_sha256"]).lower(),
                            allowed_roots=list(item.get("allowed_roots", [])),
                            allow_drafts=item.get("allow_drafts", False)) for item in items]
    for client in clients:
        if not isinstance(client.allow_drafts, bool):
            raise ValueError(f"client {client.name}: allow_drafts must be true or false")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", client.name):
            raise ValueError(f"client name {client.name!r}: letters, digits, . _ : - (max 64)")
        if not re.fullmatch(r"[0-9a-f]{64}", client.token_sha256):
            raise ValueError(f"client {client.name}: token_sha256 must be 64 hex digits")
    return clients


def load_clients_file(path: str) -> list[ClientConfig]:
    """@brief Clients kept in a separate file, so tokens are added and revoked without restarting the gateway."""
    if not os.path.exists(path):
        return []
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    return parse_clients(data.get("clients", []) if isinstance(data, dict) else data)


def merge_clients(*groups: list[ClientConfig]) -> list[ClientConfig]:
    merged = [client for group in groups for client in group]
    names = [c.name for c in merged]
    digests = [c.token_sha256 for c in merged]
    if len(set(names)) != len(names):
        raise ValueError("client names must be unique")
    folders = [n.replace(":", "_").casefold() for n in names]
    if len(set(folders)) != len(folders):
        raise ValueError("client names must differ in more than case and ':' versus '_' (one workspace folder each)")
    if len(set(digests)) != len(digests):
        raise ValueError("every client needs its own token")
    return merged


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def client_for_token(config: GatewayConfig, authorization: str | None) -> ClientConfig | None:
    """@brief Bearer token → client; constant-time comparison of the token digests."""
    if not authorization or not authorization.startswith("Bearer "):
        return None
    supplied = token_digest(authorization[len("Bearer "):].strip())
    found = None
    for client in config.clients:
        if hmac.compare_digest(supplied, client.token_sha256.lower()):
            found = client
    return found


# ---------------------------------------------------------------- guards

def _norm(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(path))


def workspace_of(config: GatewayConfig, client: ClientConfig) -> str:
    return ntpath.join(config.workspace_root, client.name.replace(":", "_"))


def drafts_dir(config: GatewayConfig) -> str:
    """@brief Draft journal of the node: next to the client workspaces, inside none of them."""
    return ntpath.join(config.workspace_root, "_drafts")


def allowed_roots(config: GatewayConfig, client: ClientConfig) -> list[str]:
    return [workspace_of(config, client), *client.allowed_roots]


def path_allowed(path: str, roots: list[str]) -> bool:
    """@brief Absolute Windows path inside one of the roots (no .. escape after normalisation)."""
    target = _norm(path)
    for root in roots:
        base = _norm(root).rstrip("\\")
        if target == base or target.startswith(base + "\\"):
            return True
    return False


def iter_strings(value: Any, key: str = ""):
    if isinstance(value, str):
        yield key, value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from iter_strings(v, str(k))
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from iter_strings(item, key)


def iter_pids(value: Any):
    if isinstance(value, dict):
        for k, v in value.items():
            if k in _PID_KEYS and v is not None and not isinstance(v, (dict, list, tuple)):
                try:
                    yield int(float(str(v).strip()))
                except ValueError:
                    raise GuardError("GATEWAY_BAD_PROCESS_ID", f"{k}={v!r} is not a process number") from None
            else:
                yield from iter_pids(v)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from iter_pids(item)


class GuardError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(f"[{code}] {message}")
        self.code = code


def normalize_arguments(arguments: dict | None) -> dict:
    """@brief Parse JSON-text values the way FastMCP does before validation, so the guards see what the server sees.

    FastMCP turns a top-level string such as '{"process_id": 1}' into an object; without this a client could hide
    paths and process ids from the guards inside a string. The parsed arguments are what gets forwarded."""
    out = {}
    for key, value in (arguments or {}).items():
        if isinstance(value, str) and value.strip()[:1] in ("{", "["):
            try:
                value = json.loads(value)
            except ValueError:
                pass
        out[key] = value
    return out


_PATHLIKE = re.compile(r"[\\/]|^\s*(?:~|%[^%]+%|\$|[A-Za-z]:|\.\.)")
_UNCHECKED_KEYS = {"code", "content_base64", "purpose"}  # draft source and free text are not paths
_EXECUTABLE_KEYS = {"expected_executable_path"}  # compared with the image of the client's own process, never opened
SOLIDWORKS_IMAGE = "sldworks.exe"
# "SOLIDWORKS ... - [Part1 *]" with the document window maximized, "SOLIDWORKS ... - Part1" otherwise.
_DOCUMENT_TITLE = re.compile(r"\[[^\]]+\]|^SOLIDWORKS\b.* - \S", re.IGNORECASE)


def resolve_like_server(text: str, workspace: str) -> str | None:
    """@brief Absolute path the server would use for this argument (it strips, expands ~ and variables, and resolves
    relative paths against its working directory, the workspace). None for drive-relative paths such as C:foo."""
    value = text.strip()
    if re.match(r"^[A-Za-z]:(?![\\/])", value):
        return None
    value = ntpath.expandvars(ntpath.expanduser(value)).replace("/", "\\")
    if re.match(r"^[A-Za-z]:(?![\\])", value):
        return None
    if value.startswith("\\") and not value.startswith("\\\\"):
        value = ntpath.splitdrive(workspace)[0] + value  # rooted: the workspace drive
    if not ntpath.isabs(value):
        value = ntpath.join(workspace, value)
    return ntpath.normpath(value)


def tool_params(arguments: dict) -> dict:
    """@brief Server tools take one Pydantic model argument named params; gateway checks read inside it."""
    inner = arguments.get("params") if isinstance(arguments, dict) else None
    return inner if isinstance(inner, dict) else (arguments or {})


def check_arguments(name: str, arguments: dict, roots: list[str], owner_of, client: str,
                    leased: dict[int, str] | None = None, max_solidworks: int = 0, pending_launches: int = 0,
                    failed_launch: int | None = None) -> None:
    """@brief Refuse paths outside the client's roots, foreign process ids and non-receipt launches.

    roots[0] is the client's workspace, the working directory of its server: relative paths resolve there."""
    for key, text in iter_strings(arguments):
        if key in _UNCHECKED_KEYS or not _PATHLIKE.search(text):
            continue
        if key in _EXECUTABLE_KEYS and ntpath.basename(text.strip()).lower() == SOLIDWORKS_IMAGE:
            continue
        resolved = resolve_like_server(text, roots[0])
        if resolved is None or not path_allowed(resolved, roots):
            raise GuardError("GATEWAY_PATH_OUTSIDE_ROOTS",
                             f"{key or 'argument'}={text!r} is outside this client's workspace and allowed roots; "
                             "upload the file with workspace_upload or ask for the root to be allowed")
    for pid in iter_pids(arguments):
        owner = owner_of(pid)
        if owner is not None and owner != client:
            raise GuardError("GATEWAY_PROCESS_OWNED_BY_OTHER_CLIENT",
                             f"SOLIDWORKS process {pid} belongs to another client of this node")
        if owner is None:
            raise GuardError("GATEWAY_PROCESS_NOT_LEASED",
                             f"SOLIDWORKS process {pid} was not started through this node by this client; start your own "
                             "with solidworks_connect(launch_new_instance=true, launch_mode='executable', startup_receipt_path=...)")
    params = tool_params(arguments)
    if name == "solidworks_connect" and params.get("launch_new_instance"):
        own = [pid for pid, owner in (leased or {}).items() if owner == client]
        if own and own[0] == failed_launch:
            raise GuardError("GATEWAY_FAILED_LAUNCH_STILL_RUNNING",
                             f"your last launch started SOLIDWORKS process {own[0]} but could not attach to it; "
                             + failed_launch_advice(own[0]))
        if own:
            # A second launch would leave the first SOLIDWORKS running without an owner (and outside the node limit).
            raise GuardError("GATEWAY_ALREADY_HAS_SOLIDWORKS",
                             f"you already own SOLIDWORKS process {own[0]} on this node; use it "
                             f"(solidworks_connect process_id={own[0]}) or close it with solidworks_exit_empty_session first")
    if name == "solidworks_connect" and params.get("launch_new_instance") and max_solidworks:
        others = sum(1 for owner in (leased or {}).values() if owner != client) + pending_launches
        if others >= max_solidworks:
            raise GuardError("GATEWAY_NODE_FULL",
                             f"this node already runs {others} SOLIDWORKS processes of other clients (limit {max_solidworks}); "
                             "try later or another node")
    if name == "solidworks_connect" and not params.get("launch_new_instance") and params.get("process_id") is None:
        raise GuardError("GATEWAY_CONNECT_REQUIRES_TARGET",
                         "on a shared node pass process_id of your SOLIDWORKS, or launch_new_instance=true")
    if name == "solidworks_connect" and params.get("launch_new_instance"):
        if params.get("launch_mode") != "executable" or not params.get("startup_receipt_path"):
            raise GuardError("GATEWAY_LAUNCH_REQUIRES_RECEIPT",
                             "on a shared node new SOLIDWORKS instances start only with launch_mode='executable' "
                             "and a startup_receipt_path in the workspace")


def failed_launch_advice(pid: int) -> str:
    return (f"try solidworks_connect(process_id={pid}) once more, or end it with close_failed_launch(process_id={pid}) "
            "and launch again with a new receipt")


# ---------------------------------------------------------------- leases

def process_create_time(pid: int) -> float | None:
    """@brief Creation time of a live process (Windows), None if it is gone or unreadable."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    handle = kernel.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
            return None
        value = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        return value / 1e7 - 11644473600.0
    finally:
        kernel.CloseHandle(handle)


def process_image(pid: int) -> str | None:
    """@brief Full image path of a live process (Windows), None if it is gone or unreadable."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    handle = kernel.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    handle = wintypes.HANDLE(handle)
    try:
        return _image_of(kernel, handle)
    finally:
        kernel.CloseHandle(handle)


def _image_of(kernel, handle) -> str | None:
    import ctypes
    from ctypes import wintypes
    size = wintypes.DWORD(32768)
    text = ctypes.create_unicode_buffer(size.value)
    return text.value if kernel.QueryFullProcessImageNameW(handle, 0, text, ctypes.byref(size)) else None


def process_reserved_gb(pid: int) -> float | None:
    """@brief Memory a process has reserved (private bytes, GiB; Windows), None if it is gone or unreadable.

    Not the working set: Windows moves idle pages to the page file, so a large idle process looks small there while its
    reserved memory still fills the page file and the disk under it."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):  # PROCESS_MEMORY_COUNTERS_EX
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    *((name, ctypes.c_size_t) for name in (
                        "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                        "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage",
                        "PrivateUsage"))]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    handle = kernel.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    handle = wintypes.HANDLE(handle)
    counters = Counters(cb=ctypes.sizeof(Counters))
    try:
        if not kernel.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return None
        return round(counters.PrivateUsage / 1024 ** 3, 1)
    finally:
        kernel.CloseHandle(handle)


def process_children(parent: int) -> list[int]:
    """@brief Processes whose recorded parent is this process number (Windows); the parent may have ended since."""
    if os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):  # PROCESSENTRY32W
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snapshot = kernel.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if snapshot in (None, wintypes.HANDLE(-1).value):
        return []
    snapshot = wintypes.HANDLE(snapshot)
    found, entry = [], Entry(dwSize=ctypes.sizeof(Entry))
    try:
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            if entry.th32ParentProcessID == parent:
                found.append(int(entry.th32ProcessID))
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    return found


def window_titles(pid: int) -> list[str] | None:
    """@brief Titles of the visible top-level windows of a process on the gateway's desktop; None if they cannot be listed."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    user = ctypes.WinDLL("user32", use_last_error=True)
    titles: list[str] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(window, _param):
        owner = wintypes.DWORD()
        user.GetWindowThreadProcessId(wintypes.HWND(window), ctypes.byref(owner))
        if owner.value == pid and user.IsWindowVisible(wintypes.HWND(window)):
            text = ctypes.create_unicode_buffer(1024)
            user.GetWindowTextW(wintypes.HWND(window), text, 1024)
            if text.value:
                titles.append(text.value)
        return True

    return titles if user.EnumWindows(visit, 0) else None


def end_process(pid: int, created: float, wait_seconds: float = 15.0) -> bool:
    """@brief End exactly this SOLIDWORKS process. Creation time and image are checked on the handle that ends it, so a
    reused process number is never hit. True when the process is gone, False while Windows still takes it down (a SOLIDWORKS
    ended during its start took up to a minute)."""
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    # PROCESS_TERMINATE | SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    handle = kernel.OpenProcess(0x0001 | 0x00100000 | 0x1000, False, int(pid))
    if not handle:
        error = ctypes.get_last_error()
        if process_create_time(pid) is None:
            return True
        raise GuardError("GATEWAY_CLOSE_DENIED", f"process {pid} cannot be opened for closing (error {error})")
    handle = wintypes.HANDLE(handle)
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
            raise GuardError("GATEWAY_CLOSE_DENIED", f"the creation time of process {pid} is unreadable")
        live = ((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime) / 1e7 - 11644473600.0
        image = _image_of(kernel, handle) or ""
        if abs(live - created) >= 1.0 or ntpath.basename(image).lower() != SOLIDWORKS_IMAGE:
            raise GuardError("GATEWAY_PROCESS_CHANGED", f"process {pid} is not the SOLIDWORKS process of your launch any more")
        if not kernel.TerminateProcess(handle, 1) and process_create_time(pid) is not None:
            raise GuardError("GATEWAY_CLOSE_DENIED", f"process {pid} refused to end (error {ctypes.get_last_error()})")
        return kernel.WaitForSingleObject(handle, int(wait_seconds * 1000)) == 0  # WAIT_OBJECT_0
    finally:
        kernel.CloseHandle(handle)


def launched_by(server_pid: int | None, server_created: float | None, since: float) -> int | None:
    """@brief The SOLIDWORKS that a client's server process started since the launch began, None if there is none.

    Windows keeps the parent of a process, so this needs neither the launch receipt (a file the client can write) nor
    an answer from the server, and still works after the server or the gateway ended.
    """
    if server_pid is None or server_created is None:
        return None
    found = []
    for pid in process_children(server_pid):
        created = process_create_time(pid)
        if created is None or created < max(server_created, since - 2.0):
            continue  # ended, or started by an earlier process with the server's number, or before this launch
        if ntpath.basename(process_image(pid) or "").lower() == SOLIDWORKS_IMAGE:
            found.append((created, pid))
    return max(found)[1] if found else None


class Leases:
    """@brief SOLIDWORKS process → owning client, learnt from connect results; one owner per process.

    Saved to a JSON file with the process creation time, so a gateway restart keeps the owners and a reused PID
    (another process with the same number) is not handed to the old owner.
    A launch that started SOLIDWORKS but failed to attach is leased too, as a failed launch: the client can attach to it
    later or close it. Launches in flight are saved as well, so one cut off by a gateway restart can still be found.
    Both are saved in rows without "pid", which releases before 2026-12-19 skip.
    """

    def __init__(self, path: str | None = None, create_time=process_create_time):
        import threading

        self._mutex = threading.RLock()
        self._owner: dict[int, str] = {}
        self._created: dict[int, float | None] = {}
        self._failed: set[int] = set()  # leased after a launch that could not attach
        self._launches: dict[str, dict] = {}  # client → {server_pid, server_created, since} of a launch in flight
        self._path = path
        self.save_error: str | None = None
        self._create_time = create_time
        if path and os.path.exists(path):
            try:
                rows = json.loads(Path(path).read_text(encoding="utf-8"))
            except ValueError:
                rows = []
            for row in rows if isinstance(rows, list) else []:
                try:
                    if "launch" in row:
                        launch = row["launch"]
                        self._launches[str(row["client"])] = {
                            "server_pid": None if launch["server_pid"] is None else int(launch["server_pid"]),
                            "server_created": None if launch["server_created"] is None else float(launch["server_created"]),
                            "since": float(launch["since"])}
                        continue
                    failed = "failed_pid" in row
                    pid, client, created = int(row["failed_pid" if failed else "pid"]), str(row["client"]), row.get("create_time")
                except (AttributeError, KeyError, TypeError, ValueError):
                    continue
                now = self._create_time(pid)
                if now is not None and created is not None and abs(now - float(created)) < 1.0:
                    self._owner[pid], self._created[pid] = client, float(created)
                    if failed:
                        self._failed.add(pid)
            self._save()

    def _save(self) -> None:
        if not self._path:
            return
        rows = [{"failed_pid" if p in self._failed else "pid": p, "client": c, "create_time": self._created.get(p)}
                for p, c in self._owner.items()]
        rows += [{"client": c, "launch": launch} for c, launch in self._launches.items()]
        tmp = self._path + ".tmp"
        error = None
        for attempt in range(3):  # an antivirus may hold the file for a moment
            try:
                Path(tmp).write_text(json.dumps(rows), encoding="utf-8")
                os.replace(tmp, self._path)
                self.save_error = None
                return
            except OSError as exc:
                error = exc
                time.sleep(0.05 * attempt)
        # The owners in memory stay right; only a gateway restart would lose the change. A call must not fail for that.
        self.save_error = f"{type(error).__name__}: {error}"
        log(f"leases not saved: {self.save_error}")

    def owner_of(self, pid: int) -> str | None:
        return self._owner.get(pid)

    def prune(self) -> None:
        """@brief Drop processes that ended without solidworks_exit (crash, closed by hand) or whose PID was reused."""
        with self._mutex:
            self._prune()

    def _prune(self) -> None:
        gone = []
        for pid in list(self._owner):
            now, created = self._create_time(pid), self._created.get(pid)
            if now is None or (created is not None and abs(now - created) >= 1.0):
                gone.append(pid)
        for pid in gone:
            self._forget(pid)
        if gone:
            self._save()

    def _forget(self, pid: int) -> None:
        self._owner.pop(pid, None)
        self._created.pop(pid, None)
        self._failed.discard(pid)

    def claim(self, pid: int, client: str, failed_launch: bool = False) -> None:
        with self._mutex:
            self._claim(pid, client, failed_launch)

    def _claim(self, pid: int, client: str, failed_launch: bool) -> None:
        owner = self._owner.get(pid)
        if owner is not None and owner != client:
            raise GuardError("GATEWAY_PROCESS_OWNED_BY_OTHER_CLIENT", f"process {pid} already belongs to another client")
        for other, name in list(self._owner.items()):
            if name == client and other != pid:
                self._forget(other)
        self._owner[pid] = client
        self._created[pid] = self._create_time(pid)
        (self._failed.add if failed_launch else self._failed.discard)(pid)
        self._save()

    def failed_launch_of(self, client: str) -> int | None:
        """@brief SOLIDWORKS process of this client's launch that has never been attached to."""
        with self._mutex:
            pid = self.of_client(client)
            return pid if pid in self._failed else None

    def created(self, pid: int) -> float | None:
        return self._created.get(pid)

    def begin_launch(self, client: str, server: tuple[int, float] | None) -> None:
        with self._mutex:
            pid, created = server or (None, None)
            self._launches[client] = {"server_pid": pid, "server_created": created, "since": time.time()}
            self._save()

    def launch_of(self, client: str) -> dict | None:
        return self._launches.get(client)

    def launching_clients(self) -> set[str]:
        return set(self._launches)

    def end_launch(self, client: str) -> None:
        with self._mutex:
            if self._launches.pop(client, None) is not None:
                self._save()

    def release(self, pid: int) -> None:
        with self._mutex:
            self._forget(pid)
            self._save()

    def of_client(self, client: str) -> int | None:
        with self._mutex:
            self._prune()
            return next((pid for pid, name in self._owner.items() if name == client), None)

    def snapshot(self) -> dict[int, str]:
        with self._mutex:
            self._prune()
            return dict(self._owner)


def bound_pid_from_result(result: types.CallToolResult) -> int | None:
    """@brief process_id from a solidworks_connect JSON result (status ok)."""
    for item in result.content:
        text = getattr(item, "text", None)
        if not text:
            continue
        try:
            data = json.loads(text)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("status") == "ok":
            pid = data.get("process_id") or (data.get("connection") or {}).get("process_id")
            if isinstance(pid, int) and not isinstance(pid, bool):
                return pid
    return None


def exited_pid_from_result(name: str, result: types.CallToolResult) -> int | None:
    if not name.startswith("solidworks_exit"):
        return None
    for item in result.content:
        try:
            data = json.loads(getattr(item, "text", "") or "")
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("process_exit_verified") is True:
            pid = data.get("process_id")
            if isinstance(pid, int):
                return pid
    return None


# ---------------------------------------------------------------- children

def detach_children_from_job_objects() -> None:
    """@brief Start client servers without the SDK's kill-on-close Job Object.

    On Windows the mcp SDK puts every stdio server in a Job Object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE. SOLIDWORKS
    started by a client's server lands in the same job and would be killed whenever that server stops (idle stop,
    revoked token, changed client entry) and whenever the gateway exits (release switch, restart), losing unsaved work.
    Without the job a stopped server ends alone; SOLIDWORKS stays and the next server process rebinds to it.
    """
    if sys.platform != "win32":
        return
    from mcp.os.win32 import utilities

    if not callable(getattr(utilities, "_create_job_object", None)):
        raise RuntimeError("mcp SDK changed: mcp.os.win32.utilities._create_job_object is gone; check how stdio "
                           "servers are started before running the gateway (SOLIDWORKS must not share their job)")
    utilities._create_job_object = lambda: None


def leave_background_priority() -> list[str]:
    """@brief Put the gateway on the priorities of an ordinary application; servers and SOLIDWORKS inherit them.

    Task Scheduler starts a task below normal unless its settings say otherwise (priority 7): processor class "below
    normal", low disk priority, memory priority 2 of 5. Every process started from the task inherits this, so SOLIDWORKS
    of the clients gives way to any other work on the PC. Processes that are already running are not changed.
    @return Names of the settings that could not be changed; the gateway works without them.
    """
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    this = wintypes.HANDLE(-1)  # pseudo handle of the current process
    disk, memory = wintypes.ULONG(2), wintypes.ULONG(5)  # IoPriorityNormal, MEMORY_PRIORITY_NORMAL
    steps = {
        "processor": lambda: kernel.SetPriorityClass(this, 0x20),  # NORMAL_PRIORITY_CLASS
        "disk": lambda: ctypes.WinDLL("ntdll").NtSetInformationProcess(this, 33, ctypes.byref(disk), 4) == 0,
        "memory": lambda: kernel.SetProcessInformation(this, 0, ctypes.byref(memory), 4),
    }
    failed = []
    for name, step in steps.items():
        try:
            if not step():
                failed.append(name)
        except Exception:  # noqa: BLE001 - an older Windows without the call must not stop the gateway
            failed.append(name)
    return failed


class Child:
    """@brief One stdio server process for one client; lives in its own task so its context is entered/exited there."""

    def __init__(self, client: ClientConfig, params: StdioServerParameters):
        self.client = client
        self.params = params
        self.session: ClientSession | None = None
        self.lock = anyio.Lock()
        self.last_used = time.monotonic()
        self.started = time.time()
        self.error: str | None = None
        self.rebind_checked = False
        self.rebind: dict | None = None
        self.bound_pid: int | None = None  # SOLIDWORKS process this server is bound to, as seen by the gateway
        self.server: tuple[int, float] | None = None  # (process number, creation time) of the server itself
        self.retire = False  # client settings changed: replaced by a new server once the call in flight is done
        self._ready = anyio.Event()
        self._stop = anyio.Event()
        self.done = anyio.Event()

    async def run(self) -> None:
        try:
            async with stdio_client(self.params) as (read, write):
                async with ClientSession(read, write) as session:
                    with anyio.fail_after(SERVER_START_SECONDS):
                        await session.initialize()
                    self.session = session
                    self._ready.set()
                    await self._stop.wait()
        except Exception as exc:  # noqa: BLE001 - reported to the next caller
            self.error = f"{type(exc).__name__}: {exc}"
        finally:
            self.session = None
            self._ready.set()
            self.done.set()

    async def ready(self) -> ClientSession:
        await self._ready.wait()
        if self.session is None and self.error is None:
            raise ServerStopped(f"the server process of client {self.client.name} was ended before this call reached it; call again")
        if self.session is None:
            raise RuntimeError(f"server process for client {self.client.name} did not start: {self.error}")
        return self.session

    def stop(self) -> None:
        self._stop.set()

    @property
    def stopping(self) -> bool:
        return self._stop.is_set() or self.done.is_set()

    async def call(self, name: str, arguments: dict) -> types.CallToolResult:
        """@brief Forward one call; ends with ServerStopped when the server is stopped or dies meanwhile."""
        return await self._ask(name, lambda session: session.call_tool(name, arguments))

    async def list_tools(self) -> types.ListToolsResult:
        return await self._ask("tools/list", lambda session: session.list_tools())

    async def _ask(self, name: str, request):
        session = await self.ready()
        outcome: dict = {}

        async def forward(scope: anyio.CancelScope) -> None:
            try:
                outcome["result"] = await request(session)
            except Exception as exc:  # noqa: BLE001 - transport closed: the server process ended
                outcome["error"] = exc
            scope.cancel()

        async def watch(scope: anyio.CancelScope) -> None:
            await self._stop.wait()
            scope.cancel()

        async with anyio.create_task_group() as tg:
            tg.start_soon(forward, tg.cancel_scope)
            tg.start_soon(watch, tg.cancel_scope)
        if "result" in outcome:
            return outcome["result"]
        self.stop()  # a broken transport is never reused
        detail = outcome.get("error")
        raise ServerStopped(f"the server process of this client ended during {name}"
                            + (f" ({type(detail).__name__}: {detail})" if detail else " (stopped by the gateway)")
                            + "; SOLIDWORKS may still have finished it: check the document before you call it again. The next "
                              "call starts a new server bound to your SOLIDWORKS")


class ServerStopped(RuntimeError):
    pass


_ENDED = itertools.count(1)


@dataclass(eq=False)
class CallRecord:
    tool: str
    digest: str
    started: float = field(default_factory=time.time)
    finished: float | None = None
    ended: int = 0  # number of its end: the clock of Windows is too coarse to order quick calls
    outcome: str = "running"
    message: str = ""
    result: types.CallToolResult | None = None
    done: anyio.Event = field(default_factory=anyio.Event)

    def finish(self, outcome: str, result: types.CallToolResult | None = None) -> None:
        if result is not None:
            data = _json_object(result)
            outcome = str(data.get("status") or ("error" if result.isError else "ok"))
            self.message = str(data.get("message") or "")[:300]
        self.outcome, self.result, self.ended = outcome, result, next(_ENDED)
        self.finished = time.time()  # last: node_status reads the record in a thread
        self.done.set()

    def size(self) -> int:
        return sum(len(getattr(item, "text", None) or getattr(item, "data", None) or "") for item in self.result.content)


class Calls:
    """@brief The latest calls of every client: a call runs once per key, and its answer outlives its connection."""

    def __init__(self) -> None:
        self.keyed: dict[tuple[str, str], CallRecord] = {}
        self.recent: dict[str, tuple[CallRecord, ...]] = {}  # replaced as a whole: node_status reads it in a thread

    async def run(self, client: str, key: str | None, tool: str, arguments: dict | None, call) -> types.CallToolResult:
        if tool in READING_TOOLS:
            return await call()
        digest = hashlib.sha256(json.dumps([tool, arguments], sort_keys=True).encode()).hexdigest() if key else ""
        known = self.keyed.get((client, key)) if key else None
        if known is not None:
            return await self._answer_of(known, digest)
        self.forget_old()
        record = CallRecord(tool, digest)
        if key:
            self.keyed[client, key] = record
        self.recent[client] = (*self._latest(client), record)
        try:
            result = await call()
        except Exception as exc:
            record.finish("error", _json_result({"status": "error", "error_code": "GATEWAY_CALL_FAILED",
                                                 "message": f"{type(exc).__name__}: {exc}"}, is_error=True))
            raise
        except BaseException:  # cancelled by the client, or its session was closed
            record.finish("cut off")
            raise
        record.finish("ok", result)
        if not key:
            record.result = None
        return result

    @staticmethod
    async def _answer_of(record: CallRecord, digest: str) -> types.CallToolResult:
        if record.digest != digest:
            raise GuardError("GATEWAY_CALL_KEY_REUSED", "this Idempotency-Key belongs to another call; nothing was run")
        await record.done.wait()
        if record.result is not None:
            return record.result
        if record.outcome == "cut off":
            raise GuardError("GATEWAY_CALL_CUT_OFF",
                             f"{record.tool} was cancelled while it ran and is not run again; its server may have finished "
                             "it: check the document before going on")
        raise GuardError("GATEWAY_ANSWER_NOT_KEPT",
                         f"{record.tool} ran at {_clock(record.started)} (outcome: {record.outcome}) and is not run again; "
                         "its answer is no longer kept: check the document before going on")

    def forget_old(self) -> None:
        """@brief Drop old answers and keys; also called when nobody calls, so that no answer stays in memory for good."""
        now, kept = time.time(), {}
        finished = [(place, record) for place, record in self.keyed.items() if record.finished is not None]
        for place, record in sorted(finished, key=lambda item: item[1].ended, reverse=True):
            if record.result is not None:
                before = kept.get(place[0], 0)
                kept[place[0]] = before + record.size()
                if now - record.finished > KEPT_ANSWERS_SECONDS or (before and kept[place[0]] > KEPT_ANSWERS_BYTES):
                    record.result = None
            if now - record.finished > KEPT_KEYS_SECONDS:
                del self.keyed[place]

    def _latest(self, client: str) -> list[CallRecord]:
        """@brief The running calls and the last finished ones, by their start."""
        records = [(record, record.ended) for record in self.recent.get(client, ())]
        shown = sorted(ended for _record, ended in records if ended)[-LAST_CALLS:]
        return [record for record, ended in records if not ended or ended in shown]

    def last(self, client: str) -> list[dict]:
        return [{"tool": r.tool, "started": _clock(r.started), "outcome": r.outcome,
                 "seconds": round((r.finished or time.time()) - r.started, 1), **({"message": r.message} if r.message else {})}
                for r in self._latest(client)]


class Gateway:
    def __init__(self, config: GatewayConfig):
        detach_children_from_job_objects()
        self.config = config
        os.makedirs(config.workspace_root, exist_ok=True)
        self.leases = Leases(os.path.join(config.workspace_root, "leases.json"))
        self.children: dict[str, Child] = {}
        self.calls = Calls()
        self.tools_cache: list[types.Tool] | None = None
        self.launching: dict[str, dict] = {}  # client → {"started", "wait_seconds"} of a launch call in flight
        self._tg: anyio.abc.TaskGroup | None = None
        self.started = time.time()
        self.clients_error: str | None = None
        if config.inline_clients is None:  # built in code: what it lists now is the inline part, once
            config.inline_clients = list(config.clients)
        self._inline = list(config.inline_clients)
        self._clients_stamp = self._stamp()
        self._clients_checked = time.monotonic()
        if config.clients_file:
            config.clients = merge_clients(self._inline, load_clients_file(config.clients_file))

    # -- clients
    def _stamp(self):
        """@brief Digest of the clients file (small; a content digest also catches edits within one mtime tick)."""
        if not self.config.clients_file:
            return None
        try:
            return hashlib.sha256(Path(self.config.clients_file).read_bytes()).hexdigest()
        except OSError:
            return None

    def refresh_clients(self, now: float | None = None) -> None:
        """@brief Re-read the clients file when it changed (checked at most every 2 s); revoked clients stop at once."""
        now = time.monotonic() if now is None else now
        if not self.config.clients_file or now - self._clients_checked < 2.0:
            return
        self._clients_checked = now
        stamp = self._stamp()
        if stamp == self._clients_stamp:
            return
        try:
            clients = merge_clients(self._inline, load_clients_file(self.config.clients_file))
        except (ValueError, KeyError, TypeError) as exc:
            self.clients_error = f"{self.config.clients_file}: {exc}; previous clients kept"
            log(self.clients_error)
            return
        self._clients_stamp = stamp
        self.clients_error = None
        for old in self.config.clients:
            child = self.children.get(old.name)
            if old in clients or child is None:
                continue
            kept_token = any(c.name == old.name and c.token_sha256 == old.token_sha256 for c in clients)
            if kept_token and child.lock.locked():
                # Settings changed (roots, drafts) during a call: let that call finish, new calls get a new server.
                child.retire = True
            else:  # revoked or re-keyed: at once
                self.children.pop(old.name).stop()
        self.config.clients = clients

    def client_for(self, authorization: str | None) -> ClientConfig | None:
        self.refresh_clients()
        return client_for_token(self.config, authorization)

    # -- children
    def _params(self, client: ClientConfig) -> StdioServerParameters:
        workspace = workspace_of(self.config, client)
        os.makedirs(workspace, exist_ok=True)
        env = dict(os.environ)
        env.pop("SOLIDWORKS_MCP_PROCESS_ID", None)
        env.update(self.config.child_env)
        env.update({"SOLIDWORKS_MCP_SHARED_CLIENT": client.name, "SOLIDWORKS_MCP_WORKSPACE": workspace,
                    "SOLIDWORKS_MCP_REQUIRE_DOCUMENT_TARGET": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
                    "SOLIDWORKS_MCP_DRAFTS_DIR": drafts_dir(self.config)})
        # Drafts are decided per client here, whatever the node environment or child_env say.
        env.pop("SOLIDWORKS_MCP_ALLOW_DRAFTS", None)
        if client.allow_drafts:
            env["SOLIDWORKS_MCP_ALLOW_DRAFTS"] = "1"
        return StdioServerParameters(command=self.config.child_command, args=list(self.config.child_args),
                                     env=env, cwd=workspace)

    def _new_child(self, client: ClientConfig) -> Child:
        """@brief A server that knows the SOLIDWORKS process of its client from its start, before any COM call."""
        child = Child(client, self._params(client))
        child.bound_pid = self.leases.of_client(client.name)
        if child.bound_pid is not None:
            child.params.env["SOLIDWORKS_MCP_PROCESS_ID"] = str(child.bound_pid)
        return child

    async def child(self, client: ClientConfig) -> Child:
        current = self.children.get(client.name)
        if current is not None and current.retire and not current.stopping:
            assert self._tg is not None
            self._tg.start_soon(self._stop_when_idle, current)
            current = None
        if current is None or current.stopping:
            current = self._new_child(client)
            self.children[client.name] = current
            assert self._tg is not None
            self._tg.start_soon(current.run)
        return current

    def restart_server(self, client: str) -> dict:
        """@brief End the server process of a client, whatever it is doing. SOLIDWORKS stays; the next call starts a new server."""
        if self.leases.launch_of(client):  # one that only waits behind another call has not been sent yet
            raise GuardError("GATEWAY_LAUNCH_IN_PROGRESS", "a launch of SOLIDWORKS is in progress; its server is not ended now. "
                             "node_status shows the launch")
        child = self.children.get(client)
        if child is None or child.stopping:
            return {"status": "ok", "server_ended": False, "message": "no server process was running; the next call starts one"}
        child.stop()
        return {"status": "ok", "server_ended": True,
                "message": "the next call starts a new server bound to your SOLIDWORKS. If a call was running, SOLIDWORKS may still be "
                           "busy with it: call solidworks_recover first (dismiss_dialogs=true closes its dialogs), then check the "
                           "document"}

    async def _stop_when_idle(self, child: "Child") -> None:
        async with child.lock:
            child.stop()

    async def reap_idle(self) -> None:
        while True:
            try:
                await anyio.to_thread.run_sync(self._settle_interrupted)
            except Exception as exc:  # noqa: BLE001 - an error here would end the task group every session runs in
                log(f"interrupted launches not settled: {type(exc).__name__}: {exc}")
            await anyio.sleep(60)
            self.calls.forget_old()
            now = time.monotonic()
            for name, child in list(self.children.items()):
                if child.done.is_set():
                    if self.children.get(name) is child:
                        self.children.pop(name, None)
                elif not child.lock.locked() and now - child.last_used > self.config.idle_seconds:
                    child.stop()

    # -- tools
    async def list_tools(self, client: ClientConfig) -> list[types.Tool]:
        if self.tools_cache is None:
            child = await self.child(client)
            async with child.lock:
                listed = await child.list_tools()
            self.tools_cache = [t for t in listed.tools if t.name not in GATEWAY_TOOLS]
        return [*self.tools_cache, *gateway_tool_definitions()]

    async def call_tool(self, client: ClientConfig, name: str, arguments: dict) -> types.CallToolResult:
        arguments = normalize_arguments(arguments)
        if name == "solidworks_connect":
            # The gateway reads the bound process from the answer: always JSON, whatever the client asked for.
            arguments = {**arguments, "params": {**tool_params(arguments), "response_format": "json"}}
        failed: int | None = None
        sent = answered = False
        try:
            if client.name not in self.launching and self.leases.launch_of(client.name):
                await anyio.to_thread.run_sync(self._settle_launch, client.name)
            if name == "restart_server":
                return _json_result(self.restart_server(client.name))
            if name in GATEWAY_TOOLS:  # file and process I/O: off the event loop
                return _json_result(await anyio.to_thread.run_sync(self.gateway_tool, client, name, arguments))
            if name == "solidworks_run_draft" and not client.allow_drafts:
                raise GuardError("GATEWAY_DRAFTS_NOT_ALLOWED",
                                 "draft tools are not enabled for this client on this node; describe the missing tool "
                                 "to the server maintainers instead of scripting SOLIDWORKS yourself")
            launching = name == "solidworks_connect" and bool(tool_params(arguments).get("launch_new_instance"))
            check_arguments(name, arguments, allowed_roots(self.config, client), self.leases.owner_of, client.name,
                            self.leases.snapshot(), self.config.max_solidworks,
                            pending_launches=len((set(self.launching) | self.leases.launching_clients()) - {client.name}),
                            failed_launch=self.leases.failed_launch_of(client.name))
            if launching and client.name in self.launching:
                raise GuardError("GATEWAY_LAUNCH_IN_PROGRESS",
                                 "your previous solidworks_connect launch has not answered yet; do not start another. "
                                 "node_status shows it as launch_in_progress with its process")
            if launching and self.leases.launch_of(client.name):
                raise GuardError("GATEWAY_LAUNCH_IN_PROGRESS",
                                 "your previous launch was cut off from the node's gateway and its server may still start "
                                 "SOLIDWORKS; ask node_status in a minute: it then shows the process or lets you launch")
            if launching:  # same event-loop step as the check: no other launch slips in
                self.launching[client.name] = {"started": time.monotonic(),
                                               "wait_seconds": _number(tool_params(arguments).get("wait_seconds"), 5.0)}
            try:
                # A connect is never cut halfway: a launched SOLIDWORKS must end up leased to its client.
                with anyio.CancelScope(shield=name == "solidworks_connect"):
                    child = await self.child(client)
                    session = await child.ready()
                    async with child.lock:
                        if child.stopping:
                            raise ServerStopped(f"{name} was not sent: the server process of this client was ended while the "
                                                "call waited; call it again")
                        if not child.rebind_checked:
                            await self._rebind(client, child, session, name)
                        if child.bound_pid is not None and self.leases.snapshot().get(child.bound_pid) != client.name:
                            # The process ended (or its number now belongs to someone else): drop the binding.
                            gone = child.bound_pid
                            child.bound_pid = None
                            if name == "solidworks_connect":
                                pass  # the connect itself binds the server anew (launch or own process)
                            else:
                                child.stop()
                                raise GuardError("GATEWAY_PROCESS_GONE",
                                                 f"your SOLIDWORKS process {gone} is no longer running; start a new one "
                                                 "with solidworks_connect(launch_new_instance=true, ...)")
                        if launching:
                            self.leases.begin_launch(client.name, await self._identify(child))
                        child.last_used = time.monotonic()
                        sent = True
                        try:
                            result = await child.call(name, arguments)
                        finally:
                            child.last_used = time.monotonic()  # also when cut off: the server may still be busy with it
                        answered = True
                        self._note_attached(client.name, child, name, result)
                    if name == "solidworks_connect" and not result.isError:
                        pid = bound_pid_from_result(result)
                        if pid is not None:
                            try:
                                self.leases.claim(pid, client.name)
                                child.bound_pid = pid
                            except GuardError:
                                # The child is now bound to another client's process: stop it, the next call starts unbound.
                                child.stop()
                                raise
            finally:
                if launching:
                    try:
                        failed = self._settle_launch(client.name, answered or not sent)
                    finally:
                        self.launching.pop(client.name, None)
        except GuardError as exc:
            return _json_result({"status": "error", "error_code": exc.code, "message": str(exc)}, is_error=True)
        except (ServerStopped, RuntimeError) as exc:
            return _json_result({"status": "error", "error_code": "GATEWAY_SERVER_STOPPED", "message": str(exc),
                                 **_failed_launch_note(failed)}, is_error=True)
        exited = exited_pid_from_result(name, result)
        if exited is not None:
            self.leases.release(exited)
            if child.bound_pid == exited:
                child.bound_pid = None
        return _annotate(result, self.node_name(), client.name, {**_failed_launch_note(failed), **self._memory_note(client.name)})

    def _memory_note(self, client: str) -> dict:
        """@brief Advice to restart the client's own SOLIDWORKS once it has reserved too much memory, else {}."""
        pid, limit = self.leases.of_client(client), self.config.solidworks_memory_warn_gb
        reserved = process_reserved_gb(pid) if pid is not None and limit else None
        if reserved is None or reserved < limit:
            return {}
        return {"solidworks_memory_warning": {
            "process_id": pid, "reserved_gb": reserved, "limit_gb": limit,
            "advice": "SOLIDWORKS keeps this memory until it ends: finish the current model, save and close your documents, end "
                      "SOLIDWORKS with solidworks_exit_empty_session and start a new one. If it answered exit_not_observed, "
                      "SOLIDWORKS is already ending: do not repeat it, wait until node_status no longer shows the process"}}

    async def _identify(self, child: Child) -> tuple[int, float] | None:
        """@brief Process number and creation time of a client's server: the parent of every SOLIDWORKS it starts."""
        if child.server is None:
            pid = _json_object(await child.call("solidworks_runtime_status", {})).get("server_process_id")
            created = process_create_time(pid) if type(pid) is int else None
            if created is not None:
                child.server = (pid, created)
            else:
                log(f"server process of {child.client.name} unknown: a failed launch cannot be kept for it")
        return child.server

    def _note_attached(self, client: str, child: Child, name: str, result: types.CallToolResult) -> None:
        """@brief Answers of tools that worked in a failed launch's process prove that the server attached to it.

        Such answers carry runtime_identity; a tool that only looks at a process from outside repeats its number without it."""
        pid = self.leases.failed_launch_of(client)
        if pid is None or name == "solidworks_connect":
            return
        answer = _json_object(result)
        if answer.get("process_id") == pid and "runtime_identity" in answer:
            self.leases.claim(pid, client)
            child.bound_pid = pid

    def _settle_launch(self, client: str, answered: bool = False) -> int | None:
        """@brief After a launch: a SOLIDWORKS it started but did not attach to stays with the client as a failed launch.

        answered: the server finished the launch call or never got it. Otherwise (server stopped, gateway restarted) the server may still
        be about to start SOLIDWORKS, so the launch stays open until it does, ends, or PENDING_LAUNCH_SECONDS pass.
        Returns the process of a failed launch."""
        launch = self.leases.launch_of(client)
        if launch is None:
            return None
        if self.leases.of_client(client) is None:
            pid = launched_by(**launch)
            if pid is not None and self.leases.owner_of(pid) is None:
                self.leases.claim(pid, client, failed_launch=True)
                self.leases.end_launch(client)
                log(f"failed launch of {client}: SOLIDWORKS process {pid} kept for it")
                return pid
            server, created = launch["server_pid"], launch["server_created"]
            alive = process_create_time(server) if server is not None else None
            if (not answered and alive is not None and abs(alive - created) < 1.0
                    and time.time() - launch["since"] < PENDING_LAUNCH_SECONDS):
                return None
        self.leases.end_launch(client)
        return None

    def _settle_interrupted(self) -> None:
        for client in self.leases.launching_clients() - set(self.launching):
            self._settle_launch(client)

    def _launch_in_progress(self, client: str) -> dict | None:
        call, launch = self.launching.get(client), self.leases.launch_of(client)
        if call is None and launch is None:
            return None
        seconds = time.monotonic() - call["started"] if call else time.time() - launch["since"]
        return {"process_id": launched_by(**launch) if launch else None, "seconds": round(seconds),
                **({} if call else {"cut_off_from_gateway": True})}

    def close_failed_launch(self, client: str, pid: Any) -> dict:
        """@brief End the SOLIDWORKS process of the client's own launch that was never attached to: a failed launch, or
        one whose call hangs (SOLIDWORKS waits in a dialog) well past its wait_seconds."""
        mine, created, call = self.leases.failed_launch_of(client), None, self.launching.get(client)
        if mine is not None:
            created = self.leases.created(mine)
        elif call is not None:
            mine = (self._launch_in_progress(client) or {}).get("process_id")
            left = call["wait_seconds"] + STUCK_LAUNCH_MARGIN_SECONDS - (time.monotonic() - call["started"])
            if mine is not None and pid == mine and left > 0:
                raise GuardError("GATEWAY_LAUNCH_IN_PROGRESS",
                                 f"the launch of process {pid} is still running; if it does not answer, close it in {round(left)} s")
            created = process_create_time(mine) if mine is not None else None
        if type(pid) is not int or mine is None or pid != mine:
            raise GuardError("GATEWAY_NOT_A_FAILED_LAUNCH",
                             f"process {pid!r} is not a failed launch of yours ("
                             + (f"yours is {mine}" if mine else "you have none") + "); a SOLIDWORKS you are attached to is "
                             "closed with solidworks_exit_empty_session")
        titles = window_titles(pid)
        if titles is None or created is None:
            raise GuardError("GATEWAY_STATE_UNKNOWN", f"the windows or the creation time of process {pid} cannot be read; not closed")
        documents = [t for t in titles if _DOCUMENT_TITLE.search(t)]
        if documents:
            raise GuardError("GATEWAY_PROCESS_HAS_DOCUMENT",
                             f"process {pid} shows an open document ({documents[0]}): someone works in it on the node; not closed")
        gone = end_process(pid, created)
        if self.leases.owner_of(pid) == client:
            self.leases.release(pid)
        log(f"failed launch of {client}: SOLIDWORKS process {pid} " + ("ended" if gone else "is being taken down"))
        return {"status": "ok", "process_id": pid, "process_exit_verified": gone, "window_titles": titles,
                **({} if gone else {"message": "the process is ended, Windows is still taking it down (up to a minute); "
                                               "you can launch again now"})}

    async def _rebind(self, client: ClientConfig, child: Child, session: ClientSession, name: str) -> None:
        """@brief A new server process of a client that still owns a SOLIDWORKS process (gateway restart, idle stop)
        attaches to it before the first call, so the client continues where it was. An attempt that failed, for example
        because SOLIDWORKS was busy, is repeated before the next call; solidworks_recover goes first: it needs no COM."""
        if name == "solidworks_recover":
            return
        child.rebind_checked = True
        pid = self.leases.of_client(client.name)
        if pid is None or name == "solidworks_connect":
            return
        try:
            result = await child.call("solidworks_connect", {"params": {"process_id": pid, "response_format": "json"}})
            ok = not result.isError and bound_pid_from_result(result) == pid
            child.rebind = {"process_id": pid, "ok": ok}
            child.rebind_checked = ok
            if ok:
                child.bound_pid = pid
                self.leases.claim(pid, client.name)  # attached: no longer a failed launch
        except Exception as exc:  # noqa: BLE001 - the forwarded call reports the binding state itself
            child.rebind = {"process_id": pid, "ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # -- gateway tools
    def node_name(self) -> str:
        return socket.gethostname()

    def gateway_tool(self, client: ClientConfig, name: str, args: dict) -> dict:
        workspace = workspace_of(self.config, client)
        if name == "node_status":
            processes = solidworks_processes(self.leases.snapshot(), client.name)
            return {"status": "ok", "node": self.node_name(), "platform": platform.platform(), "release": self.config.release,
                    "client": client.name, "workspace": workspace, "uptime_seconds": round(time.time() - self.started),
                    "your_process_id": self.leases.of_client(client.name),
                    **_failed_launch_note(self.leases.failed_launch_of(client.name)),
                    **({"launch_in_progress": flight} if (flight := self._launch_in_progress(client.name)) else {}),
                    **({"your_last_calls": last} if (last := self.calls.last(client.name)) else {}),
                    **({"leases_not_saved": self.leases.save_error} if self.leases.save_error else {}),
                    "your_server_rebound": getattr(self.children.get(client.name), "rebind", None),
                    "solidworks_processes": _private_processes(processes),
                    "solidworks_memory": _process_memory(processes, self.config.solidworks_memory_warn_gb),
                    **self._memory_note(client.name),
                    "active_clients": sum(1 for c in list(self.children.values()) if not c.stopping),
                    "max_solidworks": self.config.max_solidworks or None, "clients_file_ok": self.clients_error is None,
                    "drafts_allowed": client.allow_drafts}
        if name == "close_failed_launch":
            return self.close_failed_launch(client.name, tool_params(args).get("process_id"))
        if name == "workspace_list":
            sub = _safe_relative(args.get("subdir", ""))
            base = Path(workspace, sub)
            if not base.exists():
                return {"status": "ok", "workspace": workspace, "entries": []}
            entries = [{"name": p.name, "path": str(p), "is_dir": p.is_dir(), "bytes": p.stat().st_size if p.is_file() else None}
                       for p in sorted(base.iterdir())][:1000]
            return {"status": "ok", "workspace": workspace, "entries": entries}
        if name == "workspace_upload":
            rel = _safe_relative(args["name"])
            if not rel:
                raise GuardError("GATEWAY_BAD_NAME", "name must be a file path inside the workspace")
            data = base64.b64decode(args["content_base64"], validate=True)
            if len(data) > MAX_UPLOAD_PART_BYTES:
                raise GuardError("GATEWAY_UPLOAD_TOO_LARGE",
                                 f"{len(data)} bytes in one call > {MAX_UPLOAD_PART_BYTES}; send parts with offset/complete")
            target = Path(workspace, rel)
            part = target.with_name(target.name + ".part")
            offset = int(args.get("offset", 0))
            overwrite = bool(args.get("overwrite", False))
            if target.exists() and not overwrite:
                raise GuardError("GATEWAY_FILE_EXISTS", f"{target} exists; pass overwrite=true to replace it")
            target.parent.mkdir(parents=True, exist_ok=True)
            if offset == 0:
                part.write_bytes(data)
            else:
                have = part.stat().st_size if part.exists() else 0
                if have != offset:
                    raise GuardError("GATEWAY_UPLOAD_OFFSET", f"offset {offset} but {have} bytes received so far; "
                                     "continue from that offset or restart at 0")
                if have + len(data) > MAX_UPLOAD_BYTES:
                    part.unlink()
                    raise GuardError("GATEWAY_UPLOAD_TOO_LARGE", f"file over {MAX_UPLOAD_BYTES} bytes")
                with part.open("ab") as handle:
                    handle.write(data)
            size = part.stat().st_size
            if not args.get("complete", True):
                return {"status": "ok", "partial": True, "path": str(target), "received": size}
            digest = _sha256(str(part))
            expected = args.get("sha256")
            if expected and expected.lower() != digest:
                part.unlink()
                raise GuardError("GATEWAY_UPLOAD_CHECKSUM", f"sha256 of the received file {digest} != {expected}; send it again")
            os.replace(part, target)
            return {"status": "ok", "path": str(target), "bytes": size, "sha256": digest}
        if name == "workspace_download":
            path = str(args["path"])
            if not _WINDOWS_ABSOLUTE.match(path):
                path = str(Path(workspace, _safe_relative(path)))
            if not path_allowed(path, allowed_roots(self.config, client)):
                raise GuardError("GATEWAY_PATH_OUTSIDE_ROOTS", f"{path} is outside this client's roots")
            offset = int(args.get("offset", 0))
            length = min(int(args.get("length", MAX_CHUNK_BYTES)), MAX_CHUNK_BYTES)
            size = os.path.getsize(path)
            with open(path, "rb") as handle:
                handle.seek(offset)
                chunk = handle.read(length)
            return {"status": "ok", "path": path, "size": size, "offset": offset, "length": len(chunk),
                    "eof": offset + len(chunk) >= size, "content_base64": base64.b64encode(chunk).decode("ascii"),
                    "sha256_of_file": _sha256(path) if offset == 0 and len(chunk) >= size else None}
        raise GuardError("GATEWAY_UNKNOWN_TOOL", name)


def _safe_relative(text: str) -> str:
    raw = str(text or "")
    rel = raw.replace("/", "\\").strip("\\")
    parts = rel.split("\\") if rel else []
    if (_WINDOWS_ABSOLUTE.match(raw) or ":" in raw or raw.startswith(("\\", "/"))
            or any(part.strip(" .") == "" for part in parts)):
        raise GuardError("GATEWAY_BAD_NAME", f"{text!r} must be a relative path inside the workspace "
                         "(no drive, ':', '..' or empty parts)")
    return rel


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def solidworks_processes(leases: dict[int, str], caller: str) -> list[dict]:
    """@brief SLDWORKS.exe processes on this node with their owner (own / other client / not on this node's gateway)."""
    if os.name != "nt":
        return []
    try:
        raw = subprocess.run(["tasklist", "/FI", "IMAGENAME eq SLDWORKS.exe", "/FO", "CSV", "/NH"],
                             capture_output=True, timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        out = (raw or b"").decode("oem", "replace")  # tasklist writes in the console code page
    except Exception:  # noqa: BLE001
        return []
    rows = []
    for line in out.splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) > 1 and parts[1].isdigit():
            pid = int(parts[1])
            owner = leases.get(pid)
            rows.append({"process_id": pid, "owner": "you" if owner == caller else ("other_client" if owner else "not_leased")})
    return rows


def _private_processes(rows: list[dict]) -> dict:
    """@brief A client sees its own SOLIDWORKS process; of the others only how many there are."""
    return {"yours": [r["process_id"] for r in rows if r["owner"] == "you"],
            "other_clients": sum(r["owner"] == "other_client" for r in rows),
            "not_through_gateway": sum(r["owner"] == "not_leased" for r in rows)}


def _process_memory(rows: list[dict], limit_gb: float) -> list[dict]:
    """@brief Memory reserved by every SOLIDWORKS on the node, largest first; process numbers only of the caller's own."""
    memory = []
    for row in rows:
        reserved = process_reserved_gb(row["process_id"])
        memory.append({"owner": row["owner"], **({"process_id": row["process_id"]} if row["owner"] == "you" else {}),
                       "reserved_gb": reserved,
                       "restart_advised": bool(limit_gb) and reserved is not None and reserved >= limit_gb})
    return sorted(memory, key=lambda r: -(r["reserved_gb"] or 0))


def _json_result(payload: dict, is_error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
                                isError=is_error)


def _clock(moment: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(moment))


def _number(value: Any, default: float) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else default


def _json_object(result: types.CallToolResult) -> dict:
    """@brief The JSON object a tool answered with, {} if it answered something else."""
    for item in result.content:
        try:
            data = json.loads(getattr(item, "text", "") or "")
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return {}


def _failed_launch_note(pid: int | None) -> dict:
    return {} if pid is None else {"your_failed_launch": {"process_id": pid, "advice": failed_launch_advice(pid)}}


def _annotate_structured(structured: Any, node: str, notes: dict) -> Any:
    """@brief The same notes in structuredContent: some clients show the model only that and drop the text blocks.

    Tools that return text have it there as {"result": "<the text>"}; it stays a string, as their output schema demands.
    Anything else passes unchanged, clients validate it against the schema."""
    if not (isinstance(structured, dict) and set(structured) == {"result"} and isinstance(structured["result"], str)):
        return structured
    text = structured["result"]
    try:
        data = json.loads(text)
    except ValueError:
        return {"result": f"{text}\n\n{json.dumps(notes, ensure_ascii=False)}"} if notes else structured
    if not isinstance(data, dict):
        return structured
    data.setdefault("node", node)
    return {"result": json.dumps({**data, **notes}, ensure_ascii=False)}


def _annotate(result: types.CallToolResult, node: str, client: str, extra: dict | None = None) -> types.CallToolResult:
    """@brief Add the node name to JSON results so a caller always sees where a call ran."""
    content, notes = [], dict(extra or {})
    extra = dict(notes)
    for item in result.content:
        text = getattr(item, "text", None)
        if text:
            try:
                data = json.loads(text)
            except ValueError:
                data = None
            if isinstance(data, dict):
                data.setdefault("node", node)
                data.update(extra)
                extra = {}
                item = types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))
        content.append(item)
    if extra:  # no JSON object to put it into
        content.append(types.TextContent(type="text", text=json.dumps(extra, ensure_ascii=False)))
    return types.CallToolResult(content=content, isError=result.isError,
                                structuredContent=_annotate_structured(getattr(result, "structuredContent", None), node, notes),
                                **({"_meta": result.meta} if getattr(result, "meta", None) else {}))


def gateway_tool_definitions() -> list[types.Tool]:
    return [
        types.Tool(name="node_status", description="This SOLIDWORKS node: host, release, your workspace, your process, and the SOLIDWORKS processes on the node with their owners and reserved memory (restart_advised: end it and start a new one after the current model). your_last_calls: how your latest calls ended, e.g. after a lost connection. Read-only.",
                   inputSchema={"type": "object", "properties": {}, "additionalProperties": False}),
        types.Tool(name="close_failed_launch", description="End the SOLIDWORKS process of your own solidworks_connect launch that started but could not be attached to (SW_EXECUTABLE_LAUNCH_UNCERTAIN); node_status shows it as your_failed_launch. Also ends a launch that hangs long past its wait_seconds (launch_in_progress). Refused for any other process and while a document is open in it.",
                   inputSchema={"type": "object", "properties": {"process_id": {"type": "integer", "minimum": 1}},
                                "required": ["process_id"], "additionalProperties": False}),
        types.Tool(name="restart_server", description="End your SOLIDWORKS server process on this node when a call hangs and your other calls wait behind it, also a call left by an earlier session (your_last_calls in node_status: running). The hanging call ends with an error; your SOLIDWORKS and its documents stay open, the next call starts a new server bound to it.",
                   inputSchema={"type": "object", "properties": {}, "additionalProperties": False}),
        types.Tool(name="workspace_upload", description="Write a file (base64) into your workspace on the node; returns its absolute path for other tools. At most 2 MiB per call: send larger files in parts (offset = bytes sent so far, complete=false until the last part, sha256 of the whole file with the last part).",
                   inputSchema={"type": "object", "properties": {"name": {"type": "string", "description": "Relative path inside the workspace."},
                                "content_base64": {"type": "string"}, "overwrite": {"type": "boolean", "default": False},
                                "offset": {"type": "integer", "minimum": 0, "default": 0},
                                "complete": {"type": "boolean", "default": True},
                                "sha256": {"type": "string", "description": "Optional sha256 hex of the whole file, checked on complete."}},
                                "required": ["name", "content_base64"], "additionalProperties": False}),
        types.Tool(name="workspace_download", description="Read a file from your workspace or allowed roots in chunks (base64, max 4 MiB per call).",
                   inputSchema={"type": "object", "properties": {"path": {"type": "string", "description": "Absolute path, or relative to the workspace."},
                                "offset": {"type": "integer", "default": 0, "minimum": 0},
                                "length": {"type": "integer", "default": MAX_CHUNK_BYTES, "minimum": 1}},
                                "required": ["path"], "additionalProperties": False}),
        types.Tool(name="workspace_list", description="List files in your workspace on the node.",
                   inputSchema={"type": "object", "properties": {"subdir": {"type": "string", "default": ""}}, "additionalProperties": False}),
    ]


# ---------------------------------------------------------------- server wiring

class GatewayServer(Server):
    def create_initialization_options(self, notification_options=None, experimental_capabilities=None):
        return super().create_initialization_options(notification_options, {
            **(experimental_capabilities or {}),
            "idempotentCalls": {"header": CALL_KEY_HEADER, "keptSeconds": KEPT_ANSWERS_SECONDS}})


def build_server(gateway: Gateway) -> Server:
    server = GatewayServer("solidworks-gateway")

    def _header(name: str) -> str | None:
        headers = getattr(server.request_context.request, "headers", None)
        return headers.get(name) if headers is not None else None

    def _client() -> ClientConfig:
        client = gateway.client_for(_header("authorization"))
        if client is None:
            raise PermissionError("unknown client token")
        return client

    @server.list_tools()
    async def _list_tools() -> list[types.Tool]:
        return await gateway.list_tools(_client())

    @server.call_tool(validate_input=False)
    async def _call_tool(name: str, arguments: dict) -> types.CallToolResult:
        client = _client()
        try:
            return await gateway.calls.run(client.name, _header(CALL_KEY_HEADER), name, arguments,
                                           lambda: gateway.call_tool(client, name, arguments))
        except GuardError as exc:
            return _json_result({"status": "error", "error_code": exc.code, "message": str(exc)}, is_error=True)
        finally:
            # A call cancelled while it could not be interrupted ends here: its answer would end the whole MCP session.
            await anyio.lowlevel.checkpoint()

    return server


class BearerMiddleware:
    """@brief 401 for requests without a known client token; nothing reaches MCP without one."""

    def __init__(self, app, gateway: "Gateway"):
        self.app, self.gateway = app, gateway

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            header = dict(scope.get("headers", [])).get(b"authorization", b"").decode("latin-1")
            if self.gateway.client_for(header) is None:
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"text/plain"), (b"www-authenticate", b"Bearer realm=solidworks")]})
                await send({"type": "http.response.body", "body": b"Unauthorized"})
                return
        await self.app(scope, receive, send)


def build_app(gateway: Gateway):
    from starlette.applications import Starlette
    from starlette.routing import Mount
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

    manager = StreamableHTTPSessionManager(app=build_server(gateway), stateless=False,
                                           session_idle_timeout=SESSION_IDLE_SECONDS)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async with anyio.create_task_group() as tg:
            gateway._tg = tg
            tg.start_soon(gateway.reap_idle)
            async with manager.run():
                yield
            for child in gateway.children.values():
                child.stop()
            tg.cancel_scope.cancel()

    async def mcp_endpoint(scope, receive, send):
        await manager.handle_request(scope, receive, send)

    app = Starlette(routes=[Mount("/mcp", app=mcp_endpoint)], lifespan=lifespan)
    return BearerMiddleware(app, gateway)


def selftest(server_py: str) -> int:
    """@brief Release check before activation: the release's server starts over stdio and lists its tools."""
    detach_children_from_job_objects()
    root = str(Path(server_py).resolve().parents[1])
    env = dict(os.environ, SOLIDWORKS_MCP_RUNTIME_ROOT=root, PYTHONIOENCODING="utf-8", PYTHONUTF8="1",
               SOLIDWORKS_MCP_SHARED_CLIENT="selftest")
    env.pop("SOLIDWORKS_MCP_PROCESS_ID", None)

    async def run() -> int:
        params = StdioServerParameters(command=sys.executable, args=[server_py], env=env, cwd=root)
        with anyio.fail_after(300):
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = (await session.list_tools()).tools
        print(json.dumps({"status": "ok", "server": server_py, "tools": len(tools)}))
        return 0 if tools else 1

    try:
        return anyio.run(run)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"status": "error", "server": server_py, "message": f"{type(exc).__name__}: {exc}"}))
        return 1


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Shared HTTP gateway for the SOLIDWORKS MCP server")
    parser.add_argument("--config", required="--selftest" not in (sys.argv if argv is None else argv),
                        help="JSON: workspace_root, child, clients and/or clients_file (name, token_sha256, allowed_roots), "
                             "max_solidworks, solidworks_memory_warn_gb, idle_seconds, release")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--selftest", metavar="SERVER_PY",
                        help="start this server.py as a client server would be started, list its tools and exit (0 = ok)")
    if argv is not None and "--selftest" in argv and "--config" not in argv:
        argv = [*argv, "--config", "-"]
    args = parser.parse_args(argv)
    if args.selftest:
        sys.exit(selftest(args.selftest))
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        parser.error("the gateway listens on loopback only; remote clients come through a tunnel")
    import uvicorn
    if failed := leave_background_priority():
        log("priority left as inherited: " + ", ".join(failed))
    gateway = Gateway(GatewayConfig.load(args.config))
    uvicorn.run(build_app(gateway), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main(sys.argv[1:])
