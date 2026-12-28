"""Draft tools: run a short Python function against the bound SOLIDWORKS when no MCP tool fits yet.

A draft is Python source that defines ``run(ctx)`` and returns a JSON-serialisable dict. The server runs it in a
separate Python process (killable on timeout, no access to the server's own state) which attaches only to the bound
process through its exact ROT moniker ``SolidWorks_PID_<pid>``. Every run is journalled with its source; the journal
doubles as the queue of tool requests, so drafts that work become regular tools.

ctx fields: sw (SldWorks application), model (active document or None), params (dict), mm(x) / deg(x) (mm and
degrees to SOLIDWORKS units), get(obj, name, *args) (COM property or method), log(*parts) (collected into the
result), workspace (client folder on a shared node or None), process_id.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import importlib.util
import io
import json
import math
import os
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ALLOW_ENV = "SOLIDWORKS_MCP_ALLOW_DRAFTS"
DIR_ENV = "SOLIDWORKS_MCP_DRAFTS_DIR"
MAX_CODE_BYTES = 64 * 1024
MAX_JOURNAL_TEXT = 4000
ROOT = Path(__file__).resolve().parents[1]


class DraftError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def drafts_enabled() -> bool:
    return os.environ.get(ALLOW_ENV) == "1"


def drafts_dir() -> Path:
    value = os.environ.get(DIR_ENV)
    if value:
        return Path(value)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".cache")
    return Path(base) / "solidworks-mcp" / "drafts"


def load_source(code: str | None, draft_path: str | None) -> str:
    if bool(code) == bool(draft_path):
        raise DraftError("DRAFT_SOURCE_REQUIRED", "pass exactly one of code or draft_path")
    if draft_path:
        path = Path(draft_path)
        if path.suffix.lower() != ".py" or not path.is_file():
            raise DraftError("DRAFT_SOURCE_REQUIRED", f"{draft_path} is not an existing .py file")
        code = path.read_text(encoding="utf-8-sig")
    assert code is not None
    code = code.lstrip("\ufeff")
    if len(code.encode("utf-8")) > MAX_CODE_BYTES:
        raise DraftError("DRAFT_TOO_LARGE", f"draft source over {MAX_CODE_BYTES} bytes; split it or ask for a tool")
    try:
        compile(code, "<draft>", "exec")
    except SyntaxError as exc:
        raise DraftError("DRAFT_SYNTAX_ERROR", f"line {exc.lineno}: {exc.msg}") from exc
    except ValueError as exc:  # NUL bytes before Python 3.12
        raise DraftError("DRAFT_SYNTAX_ERROR", str(exc)) from exc
    if "def run(" not in code:
        raise DraftError("DRAFT_NO_RUN", "the draft must define run(ctx) and return a dict")
    return code


def _clip(value: Any, limit: int = MAX_JOURNAL_TEXT) -> Any:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return value if len(text) <= limit else text[:limit] + "…"


def journal(row: dict, code: str, base: Path | None = None) -> str:
    """Append one run to runs.jsonl and keep the source under code/<sha>.py; returns the draft id (sha prefix)."""
    base = base or drafts_dir()
    sha = hashlib.sha256(code.encode("utf-8")).hexdigest()
    (base / "code").mkdir(parents=True, exist_ok=True)
    source = base / "code" / f"{sha[:16]}.py"
    if not source.exists():
        source.write_text(code, encoding="utf-8")
    row = {"time": dt.datetime.now().astimezone().isoformat(timespec="seconds"), "draft_id": sha[:16], **row}
    row = {k: _clip(v) if k in ("params", "result", "log") else v for k, v in row.items()}
    with (base / "runs.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    return sha[:16]


def _wait_job_empty(job, seconds: float = 5.0) -> None:
    """The python.exe of a venv only starts the real interpreter: waiting for it says nothing about the runner itself."""
    import win32job

    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not win32job.QueryInformationJobObject(job, win32job.JobObjectBasicAccountingInformation)["ActiveProcesses"]:
            return
        time.sleep(0.05)


def _kill_on_close_job(proc: subprocess.Popen):
    """Job Object owned by this server: the draft (and anything it starts) ends when the server ends or is killed."""
    if os.name != "nt":
        return None
    try:
        import win32api
        import win32con
        import win32job

        job = win32job.CreateJobObject(None, "")
        info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
        handle = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, proc.pid)
        win32job.AssignProcessToJobObject(job, handle)
        win32api.CloseHandle(handle)
        return job
    except Exception:  # noqa: BLE001 - the timeout below still stops the runner itself
        return None


def _read_log(path: Path) -> list[str]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return [line for line in lines if line.strip()][-200:]


def run_draft(code: str, *, process_id: int, params: dict, timeout_seconds: float, document: dict | None,
              python: str | None = None, base: Path | None = None) -> dict:
    """Server side: run the draft in a child process attached to process_id; returns the runner result.

    The runner has no stdin (the server's stdin is the MCP pipe), lives in a kill-on-close Job Object of this server,
    writes its output and ctx.log to a file that is read back whatever the outcome (ok, error, timeout, crash)."""
    base = base or drafts_dir()
    (base / "tmp").mkdir(parents=True, exist_ok=True)
    # a stopped runner may hold its log for a moment longer: a leftover folder must not replace the answer
    with tempfile.TemporaryDirectory(dir=base / "tmp", ignore_cleanup_errors=True) as tmp:
        folder = Path(tmp)
        request, result_path, log_path = folder / "request.json", folder / "result.json", folder / "log.txt"
        (folder / "draft.py").write_text(code, encoding="utf-8")
        request.write_text(json.dumps({"process_id": process_id, "params": params, "document": document,
                                       "draft": str(folder / "draft.py"), "result": str(result_path),
                                       "log": str(log_path)}, ensure_ascii=False), encoding="utf-8")
        env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        from scripts import sw_call_series

        sw_call_series.pause()  # the runner may be stopped while SOLIDWORKS is busy: nothing may wait for it afterwards
        started = time.monotonic()
        with open(folder / "runner.out", "wb") as out:
            proc = subprocess.Popen([python or sys.executable, "-m", "scripts.sw_drafts", "--runner", str(request)],
                                    cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            job = _kill_on_close_job(proc)
            timed_out = False
            try:
                proc.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                timed_out = True
                if job is not None:
                    import win32job

                    win32job.TerminateJobObject(job, 1)
                    _wait_job_empty(job)
                proc.kill()
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    pass
            finally:
                if job is not None:
                    import win32api

                    win32api.CloseHandle(job)
        elapsed = round(time.monotonic() - started, 2)
        if timed_out:
            result = {"status": "error", "error_code": "DRAFT_TIMEOUT",
                      "message": f"draft did not finish in {timeout_seconds:.0f} s and was stopped; SOLIDWORKS may "
                                 "still be busy with the last API call — check it with solidworks_recover before going on "
                                 "(it also ends the series of API calls the draft had begun)"}
        elif result_path.exists():
            result = json.loads(result_path.read_text(encoding="utf-8"))
        else:
            result = {"status": "error", "error_code": "DRAFT_RUNNER_FAILED",
                      "message": f"runner exited with code {proc.returncode} without a result"}
        logs = _read_log(log_path)
        if logs:
            result["log"] = logs
        result["elapsed_seconds"] = elapsed
        tail = (folder / "runner.out").read_bytes().decode("utf-8", "replace").strip()
        if tail:
            result["runner_output"] = tail[-2000:]
        return result


# ---------------------------------------------------------------- runner (child process)

class _LineLog(io.TextIOBase):
    """ctx.log and print() of the draft, written through to the log file so nothing is lost on errors or timeouts."""

    def __init__(self, handle):
        self.handle = handle

    def write(self, text: str) -> int:
        self.handle.write(text)
        self.handle.flush()
        return len(text)


def _make_ctx(sw, model, request: dict, log_line):
    from scripts.sw_connect import get_com_member

    def log(*parts):
        log_line(" ".join(str(p) for p in parts))

    return SimpleNamespace(sw=sw, model=model, params=dict(request.get("params") or {}),
                           mm=lambda v: float(v) / 1000.0, deg=lambda v: math.radians(float(v)),
                           get=get_com_member, log=log, workspace=os.environ.get("SOLIDWORKS_MCP_WORKSPACE"),
                           process_id=int(request["process_id"]))


def execute(request: dict, connect, log_line=None) -> dict:
    """Attach, check the document, import the draft and call run(ctx). connect(pid) -> sw (injected for tests);
    log_line(text) receives ctx.log lines and the draft's printed output."""
    from scripts.sw_connect import get_com_member

    lines: list[str] = []
    log_line = log_line or lines.append
    sw = connect(int(request["process_id"]))
    model = get_com_member(sw, "ActiveDoc")
    expected = request.get("document")
    if expected:
        if model is None:
            return {"status": "error", "error_code": "DRAFT_DOCUMENT_CHANGED", "message": "no active document any more"}
        title, path = get_com_member(model, "GetTitle"), get_com_member(model, "GetPathName") or ""
        if title != expected.get("title") or (path or "") != (expected.get("path") or ""):
            return {"status": "error", "error_code": "DRAFT_DOCUMENT_CHANGED",
                    "message": f"active document is {title!r}, the call checked {expected.get('title')!r}"}
    spec = importlib.util.spec_from_file_location("solidworks_draft", request["draft"])
    module = importlib.util.module_from_spec(spec)
    sys.modules["solidworks_draft"] = module  # dataclasses and typing resolve names through sys.modules

    class _Printed(io.TextIOBase):
        def __init__(self):
            self.pending = ""

        def write(self, text):
            self.pending += text
            while "\n" in self.pending:
                line, self.pending = self.pending.split("\n", 1)
                log_line(line)
            return len(text)

    printed = _Printed()
    try:
        with contextlib.redirect_stdout(printed):
            spec.loader.exec_module(module)
            run = getattr(module, "run", None)
            if not callable(run):
                return {"status": "error", "error_code": "DRAFT_NO_RUN", "message": "run(ctx) not defined"}
            value = run(_make_ctx(sw, model, request, log_line))
    finally:
        if printed.pending.strip():
            log_line(printed.pending)
        sys.modules.pop("solidworks_draft", None)
    if value is None:
        value = {}
    if not isinstance(value, dict):
        value = {"value": value}
    result = {"status": "ok", "result": json.loads(json.dumps(value, ensure_ascii=False, default=str))}
    if lines:
        result["log"] = lines[-200:]
    return result


def _runner_main(request_path: str) -> int:
    request = json.loads(Path(request_path).read_text(encoding="utf-8"))
    sys.stdin = io.StringIO("")  # never the server's MCP pipe
    with open(request["log"], "a", encoding="utf-8") as log_file:
        def log_line(text: str) -> None:
            log_file.write(str(text).rstrip("\n") + "\n")
            log_file.flush()

        try:
            import pythoncom

            pythoncom.CoInitialize()
            from scripts import sw_call_series
            from scripts.sw_connect import _connect_process

            def connect(pid):
                sw = _connect_process(pid, allow_aliases=False)[0]
                sw_call_series.begin(pid, sw)
                return sw

            try:
                result = execute(request, connect, log_line)
            finally:
                sw_call_series.finish()
        except Exception as exc:  # noqa: BLE001 - the draft's own error goes back to the caller
            result = {"status": "error", "error_code": "DRAFT_FAILED", "message": f"{type(exc).__name__}: {exc}",
                      "traceback": traceback.format_exc()[-4000:]}
    Path(request["result"]).write_text(json.dumps(result, ensure_ascii=False, default=str), encoding="utf-8")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--runner", required=True, help="request JSON written by run_draft")
    sys.exit(_runner_main(parser.parse_args().runner))
