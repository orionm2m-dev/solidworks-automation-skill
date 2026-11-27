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
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import hmac
import json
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
import anyio.to_thread
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.server.lowlevel import Server

GATEWAY_TOOLS = ("node_status", "workspace_upload", "workspace_download", "workspace_list")
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # whole file sent in parts
MAX_UPLOAD_PART_BYTES = 2 * 1024 * 1024  # one call: base64 of it must stay under the SDK request limit (4 MB)
MAX_CHUNK_BYTES = 4 * 1024 * 1024
_WINDOWS_ABSOLUTE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")
_PID_KEYS = {"process_id"}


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
        return GatewayConfig(clients=clients, workspace_root=data["workspace_root"], child_command=child["command"],
                             child_args=list(child.get("args", [])), child_env=dict(child.get("env", {})),
                             idle_seconds=float(data.get("idle_seconds", 1800)), release=str(data.get("release", "")),
                             clients_file=clients_file, max_solidworks=int(data.get("max_solidworks", 0)),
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
                    leased: dict[int, str] | None = None, max_solidworks: int = 0, pending_launches: int = 0) -> None:
    """@brief Refuse paths outside the client's roots, foreign process ids and non-receipt launches.

    roots[0] is the client's workspace, the working directory of its server: relative paths resolve there."""
    for key, text in iter_strings(arguments):
        if key in _UNCHECKED_KEYS or not _PATHLIKE.search(text):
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


class Leases:
    """@brief SOLIDWORKS process → owning client, learnt from connect results; one owner per process.

    Saved to a JSON file with the process creation time, so a gateway restart keeps the owners and a reused PID
    (another process with the same number) is not handed to the old owner.
    """

    def __init__(self, path: str | None = None, create_time=process_create_time):
        import threading

        self._mutex = threading.RLock()
        self._owner: dict[int, str] = {}
        self._created: dict[int, float | None] = {}
        self._path = path
        self._create_time = create_time
        if path and os.path.exists(path):
            try:
                rows = json.loads(Path(path).read_text(encoding="utf-8"))
            except ValueError:
                rows = []
            for row in rows if isinstance(rows, list) else []:
                try:
                    pid, client, created = int(row["pid"]), str(row["client"]), row.get("create_time")
                except (KeyError, TypeError, ValueError):
                    continue
                now = self._create_time(pid)
                if now is not None and created is not None and abs(now - float(created)) < 1.0:
                    self._owner[pid], self._created[pid] = client, float(created)
            self._save()

    def _save(self) -> None:
        if not self._path:
            return
        rows = [{"pid": p, "client": c, "create_time": self._created.get(p)} for p, c in self._owner.items()]
        tmp = self._path + ".tmp"
        Path(tmp).write_text(json.dumps(rows), encoding="utf-8")
        os.replace(tmp, self._path)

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
            self._owner.pop(pid, None)
            self._created.pop(pid, None)
        if gone:
            self._save()

    def claim(self, pid: int, client: str) -> None:
        with self._mutex:
            self._claim(pid, client)

    def _claim(self, pid: int, client: str) -> None:
        owner = self._owner.get(pid)
        if owner is not None and owner != client:
            raise GuardError("GATEWAY_PROCESS_OWNED_BY_OTHER_CLIENT", f"process {pid} already belongs to another client")
        for other, name in list(self._owner.items()):
            if name == client and other != pid:
                del self._owner[other]
                self._created.pop(other, None)
        self._owner[pid] = client
        self._created[pid] = self._create_time(pid)
        self._save()

    def release(self, pid: int) -> None:
        with self._mutex:
            self._owner.pop(pid, None)
            self._created.pop(pid, None)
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
        self.retire = False  # client settings changed: replaced by a new server once the call in flight is done
        self._ready = anyio.Event()
        self._stop = anyio.Event()
        self.done = anyio.Event()

    async def run(self) -> None:
        try:
            async with stdio_client(self.params) as (read, write):
                async with ClientSession(read, write) as session:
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
        session = await self.ready()
        outcome: dict = {}

        async def forward(scope: anyio.CancelScope) -> None:
            try:
                outcome["result"] = await session.call_tool(name, arguments)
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
                            + "; call again: a new one starts and rebinds to your SOLIDWORKS")


class ServerStopped(RuntimeError):
    pass


class Gateway:
    def __init__(self, config: GatewayConfig):
        detach_children_from_job_objects()
        self.config = config
        os.makedirs(config.workspace_root, exist_ok=True)
        self.leases = Leases(os.path.join(config.workspace_root, "leases.json"))
        self.children: dict[str, Child] = {}
        self.tools_cache: list[types.Tool] | None = None
        self.launching: set[str] = set()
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
            print(self.clients_error, file=sys.stderr, flush=True)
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

    async def child(self, client: ClientConfig) -> Child:
        current = self.children.get(client.name)
        if current is not None and current.retire and not current.stopping:
            assert self._tg is not None
            self._tg.start_soon(self._stop_when_idle, current)
            current = None
        if current is None or current.stopping:
            current = Child(client, self._params(client))
            self.children[client.name] = current
            assert self._tg is not None
            self._tg.start_soon(current.run)
        return current

    async def _stop_when_idle(self, child: "Child") -> None:
        async with child.lock:
            child.stop()

    async def reap_idle(self) -> None:
        while True:
            await anyio.sleep(60)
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
            session = await child.ready()
            async with child.lock:
                listed = await session.list_tools()
            self.tools_cache = [t for t in listed.tools if t.name not in GATEWAY_TOOLS]
        return [*self.tools_cache, *gateway_tool_definitions()]

    async def call_tool(self, client: ClientConfig, name: str, arguments: dict) -> types.CallToolResult:
        arguments = normalize_arguments(arguments)
        if name == "solidworks_connect":
            # The gateway reads the bound process from the answer: always JSON, whatever the client asked for.
            arguments = {**arguments, "params": {**tool_params(arguments), "response_format": "json"}}
        try:
            if name in GATEWAY_TOOLS:  # file and process I/O: off the event loop
                return _json_result(await anyio.to_thread.run_sync(self.gateway_tool, client, name, arguments))
            if name == "solidworks_run_draft" and not client.allow_drafts:
                raise GuardError("GATEWAY_DRAFTS_NOT_ALLOWED",
                                 "draft tools are not enabled for this client on this node; describe the missing tool "
                                 "to the server maintainers instead of scripting SOLIDWORKS yourself")
            launching = name == "solidworks_connect" and bool(tool_params(arguments).get("launch_new_instance"))
            check_arguments(name, arguments, allowed_roots(self.config, client), self.leases.owner_of, client.name,
                            self.leases.snapshot(), self.config.max_solidworks,
                            pending_launches=len(self.launching - {client.name}))
            if launching:
                self.launching.add(client.name)  # same event-loop step as the check: no other launch slips in
            try:
                # A connect is never cut halfway: a launched SOLIDWORKS must end up leased to its client.
                with anyio.CancelScope(shield=name == "solidworks_connect"):
                    child = await self.child(client)
                    session = await child.ready()
                    async with child.lock:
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
                        child.last_used = time.monotonic()
                        result = await child.call(name, arguments)
                        child.last_used = time.monotonic()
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
                self.launching.discard(client.name)
        except GuardError as exc:
            return _json_result({"status": "error", "error_code": exc.code, "message": str(exc)}, is_error=True)
        except (ServerStopped, RuntimeError) as exc:
            return _json_result({"status": "error", "error_code": "GATEWAY_SERVER_STOPPED", "message": str(exc)},
                                is_error=True)
        exited = exited_pid_from_result(name, result)
        if exited is not None:
            self.leases.release(exited)
            if child.bound_pid == exited:
                child.bound_pid = None
        return _annotate(result, self.node_name(), client.name)

    async def _rebind(self, client: ClientConfig, child: Child, session: ClientSession, name: str) -> None:
        """@brief A new server process of a client that still owns a SOLIDWORKS process (gateway restart, idle stop)
        attaches to it before the first call, so the client continues where it was."""
        child.rebind_checked = True
        pid = self.leases.of_client(client.name)
        if pid is None or name == "solidworks_connect":
            return
        try:
            result = await child.call("solidworks_connect", {"params": {"process_id": pid, "response_format": "json"}})
            ok = not result.isError and bound_pid_from_result(result) == pid
            child.rebind = {"process_id": pid, "ok": ok}
            if ok:
                child.bound_pid = pid
        except Exception as exc:  # noqa: BLE001 - the forwarded call reports the binding state itself
            child.rebind = {"process_id": pid, "ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # -- gateway tools
    def node_name(self) -> str:
        return socket.gethostname()

    def gateway_tool(self, client: ClientConfig, name: str, args: dict) -> dict:
        workspace = workspace_of(self.config, client)
        if name == "node_status":
            return {"status": "ok", "node": self.node_name(), "platform": platform.platform(), "release": self.config.release,
                    "client": client.name, "workspace": workspace, "uptime_seconds": round(time.time() - self.started),
                    "your_process_id": self.leases.of_client(client.name),
                    "your_server_rebound": getattr(self.children.get(client.name), "rebind", None),
                    "solidworks_processes": _private_processes(solidworks_processes(self.leases.snapshot(), client.name)),
                    "active_clients": sum(1 for c in list(self.children.values()) if not c.stopping),
                    "max_solidworks": self.config.max_solidworks or None, "clients_file_ok": self.clients_error is None,
                    "drafts_allowed": client.allow_drafts}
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


def _json_result(payload: dict, is_error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
                                isError=is_error)


def _annotate(result: types.CallToolResult, node: str, client: str) -> types.CallToolResult:
    """@brief Add the node name to JSON results so a caller always sees where a call ran."""
    content = []
    for item in result.content:
        text = getattr(item, "text", None)
        if text:
            try:
                data = json.loads(text)
            except ValueError:
                data = None
            if isinstance(data, dict):
                data.setdefault("node", node)
                item = types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))
        content.append(item)
    # Clients validate structuredContent of tools with an output schema: pass it through unchanged.
    return types.CallToolResult(content=content, isError=result.isError,
                                structuredContent=getattr(result, "structuredContent", None),
                                **({"_meta": result.meta} if getattr(result, "meta", None) else {}))


def gateway_tool_definitions() -> list[types.Tool]:
    return [
        types.Tool(name="node_status", description="This SOLIDWORKS node: host, release, your workspace, your process and the SOLIDWORKS processes on the node with their owners. Read-only.",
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

def build_server(gateway: Gateway) -> Server:
    server = Server("solidworks-gateway")

    def _client() -> ClientConfig:
        request = server.request_context.request
        headers = getattr(request, "headers", None)
        client = gateway.client_for(headers.get("authorization") if headers is not None else None)
        if client is None:
            raise PermissionError("unknown client token")
        return client

    @server.list_tools()
    async def _list_tools() -> list[types.Tool]:
        return await gateway.list_tools(_client())

    @server.call_tool(validate_input=False)
    async def _call_tool(name: str, arguments: dict) -> types.CallToolResult:
        return await gateway.call_tool(_client(), name, arguments)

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

    manager = StreamableHTTPSessionManager(app=build_server(gateway), stateless=False)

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
                             "max_solidworks, idle_seconds, release")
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
    gateway = Gateway(GatewayConfig.load(args.config))
    uvicorn.run(build_app(gateway), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main(sys.argv[1:])
