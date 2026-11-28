"""Offline Renderer housekeeping for SOLIDWORKS Visualize renders.

Only one OfflineRenderer.exe can run on a PC. A renderer left over from an earlier render (its SOLIDWORKS process
was closed or killed, or the render was abandoned) makes every later render stop at the modal message "a previous
version of Offline Renderer is running", and the Render() call never returns. Before a render this module:
- closes renderers of the calling SOLIDWORKS process (left over: Render() is synchronous) and orphans (their parent
  SOLIDWORKS is gone or the parent PID was reused) — after re-checking image name and creation time;
- refuses while a renderer belongs to another live SOLIDWORKS process (another client's render);
- serialises renders on the PC through a named mutex, so two clients wait for each other instead of colliding;
and during a render a watchdog closes the calling process's renderer when the time limit runs out.
"""
from __future__ import annotations

import ctypes
import os
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass

RENDERER_IMAGE = "offlinerenderer.exe"
SOLIDWORKS_IMAGE = "sldworks.exe"
RENDER_MUTEX = "Local\\SolidWorksMcpVisualizeRender"


class RendererError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(f"[{code}] {message}")
        self.code = code


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    image: str
    created: float | None


def classify_renderers(procs: list[Proc], my_pid: int) -> dict:
    """Split live renderers into those of my_pid, orphans and those of another live SOLIDWORKS (busy)."""
    by_pid = {p.pid: p for p in procs}
    mine, orphans, busy = [], [], []
    for proc in procs:
        if proc.image.lower() != RENDERER_IMAGE:
            continue
        parent = by_pid.get(proc.ppid)
        parent_ok = (parent is not None and parent.image.lower() == SOLIDWORKS_IMAGE and parent.created is not None
                     and proc.created is not None and parent.created <= proc.created)
        if not parent_ok:
            orphans.append(proc)
        elif proc.ppid == my_pid:
            mine.append(proc)
        else:
            busy.append(proc)
    return {"mine": mine, "orphans": orphans, "busy": busy}


# ---------------------------------------------------------------- Windows process access

class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]


def _kernel():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
    return kernel


def _created(kernel, pid: int) -> float | None:
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
            return None
        return ((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime) / 1e7 - 11644473600.0
    finally:
        kernel.CloseHandle(handle)


def list_processes() -> list[Proc]:
    """SOLIDWORKS and Offline Renderer processes of this PC with parent PID and creation time."""
    if os.name != "nt":
        return []
    kernel = _kernel()
    snapshot = kernel.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == wintypes.HANDLE(-1).value:
        raise RendererError("VISUALIZE_PROCESS_LIST_FAILED", "cannot list processes")
    procs = []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            image = entry.szExeFile
            if image.lower() in (RENDERER_IMAGE, SOLIDWORKS_IMAGE):
                pid = int(entry.th32ProcessID)
                procs.append(Proc(pid, int(entry.th32ParentProcessID), image, _created(kernel, pid)))
            ok = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    return procs


def terminate(proc: Proc, wait_seconds: float = 15.0) -> bool:
    """Close exactly this renderer: same PID, image and creation time as when it was classified."""
    if os.name != "nt":
        return False
    current = next((p for p in list_processes() if p.pid == proc.pid), None)
    if current is None:
        return True  # already gone
    if current.image.lower() != RENDERER_IMAGE or current.created != proc.created:
        return False  # the PID now belongs to something else: never touch it
    kernel = _kernel()
    handle = kernel.OpenProcess(0x0001 | 0x00100000, False, proc.pid)  # PROCESS_TERMINATE | SYNCHRONIZE
    if not handle:
        return False
    try:
        kernel.TerminateProcess(handle, 1)
        return kernel.WaitForSingleObject(handle, int(wait_seconds * 1000)) == 0
    finally:
        kernel.CloseHandle(handle)


def prepare(my_pid: int) -> list[dict]:
    """Before a render: close own leftovers and orphans, refuse when another SOLIDWORKS is rendering."""
    state = classify_renderers(list_processes(), my_pid)
    if state["busy"]:
        other = state["busy"][0]
        raise RendererError("VISUALIZE_RENDERER_BUSY",
                            f"Offline Renderer {other.pid} belongs to SOLIDWORKS process {other.ppid} (another render on "
                            "this PC); only one can run at a time — try again later")
    closed = []
    for proc in state["mine"] + state["orphans"]:
        ok = terminate(proc)
        closed.append({"pid": proc.pid, "parent": proc.ppid, "closed": ok,
                       "reason": "own leftover" if proc in state["mine"] else "orphan"})
        if not ok:
            raise RendererError("VISUALIZE_RENDERER_STUCK",
                                f"leftover Offline Renderer {proc.pid} could not be closed; close it in Task Manager")
    return closed


def close_own(my_pid: int, grace_seconds: float = 10.0) -> list[int]:
    """After a render: give the own renderer a moment to exit, then close it."""
    deadline = time.monotonic() + grace_seconds
    while True:
        mine = classify_renderers(list_processes(), my_pid)["mine"]
        if not mine:
            return []
        if time.monotonic() >= deadline:
            return [p.pid for p in mine if terminate(p)]
        time.sleep(1.0)


class Watchdog:
    """Closes the own renderer when the render time limit runs out, so a stuck Render() returns."""

    def __init__(self, my_pid: int, seconds: float):
        self.fired = False
        self.closed: list[int] = []
        self._timer = threading.Timer(seconds, self._fire, args=(my_pid,))
        self._timer.daemon = True

    def _fire(self, my_pid: int) -> None:
        self.fired = True
        try:
            for proc in classify_renderers(list_processes(), my_pid)["mine"]:
                if terminate(proc):
                    self.closed.append(proc.pid)
        except Exception:  # noqa: BLE001 - the caller reports the timeout either way
            pass

    def __enter__(self):
        self._timer.start()
        return self

    def __exit__(self, *exc):
        self._timer.cancel()
        return False


class RenderLock:
    """One Visualize render at a time on this PC (named mutex shared by all server processes of the user session)."""

    def __init__(self, wait_seconds: float):
        self.wait_seconds = wait_seconds
        self.handle = None

    def __enter__(self):
        if os.name != "nt":
            return self
        kernel = _kernel()
        self.handle = kernel.CreateMutexW(None, False, RENDER_MUTEX)
        if not self.handle:
            raise RendererError("VISUALIZE_LOCK_FAILED", "cannot create the render mutex")
        result = kernel.WaitForSingleObject(self.handle, int(self.wait_seconds * 1000))
        if result not in (0, 0x80):  # WAIT_OBJECT_0, WAIT_ABANDONED (previous holder died: the lock is ours)
            kernel.CloseHandle(self.handle)
            self.handle = None
            raise RendererError("VISUALIZE_RENDERER_BUSY",
                                f"another Visualize render on this PC did not finish within {self.wait_seconds:.0f} s")
        return self

    def __exit__(self, *exc):
        if self.handle:
            kernel = _kernel()
            kernel.ReleaseMutex(self.handle)
            kernel.CloseHandle(self.handle)
            self.handle = None
        return False
