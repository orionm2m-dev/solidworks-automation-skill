"""
SolidWorks 连接工具
提供连接到 SolidWorks 实例的各种方法
"""
import glob
import math
import os
import re
import tempfile
import time
from pathlib import Path
try:
    from .sw_file_load import SolidWorksDocumentOpenError, classify_sw_file_load_errors, classify_sw_file_load_warnings
except ImportError:
    from sw_file_load import SolidWorksDocumentOpenError, classify_sw_file_load_errors, classify_sw_file_load_warnings

try:
    from .sw_preflight import ensure_solidworks_installed, import_com_dependencies
except ImportError:
    from sw_preflight import ensure_solidworks_installed, import_com_dependencies

pythoncom, win32com_client, VARIANT = import_com_dependencies()
import pywintypes
try:
    from .sw_process import solidworks_processes
except ImportError:
    from sw_process import solidworks_processes


DOC_TYPE_MAP = {
    "part": 1,
    "prt": 1,
    "sldprt": 1,
    "assembly": 2,
    "asm": 2,
    "sldasm": 2,
    "drawing": 3,
    "drw": 3,
    "slddrw": 3,
}

DOC_TYPE_LABELS = {
    "part": "零件",
    "assembly": "装配体",
    "drawing": "工程图",
}

DEFAULT_TEMPLATE_PREFS = {
    "part": 8,       # swUserPreferenceStringValue_e.swDefaultTemplatePart
    "assembly": 9,   # swUserPreferenceStringValue_e.swDefaultTemplateAssembly
    "drawing": 10,   # swUserPreferenceStringValue_e.swDefaultTemplateDrawing
}

SW_ALWAYS_USE_DEFAULT_TEMPLATES = 111


class SolidWorksConnectionError(RuntimeError):
    """带阶段和错误码的 SolidWorks 连接错误。"""

    def __init__(self, code, stage, message):
        self.code = code
        self.stage = stage
        super().__init__(f"[{code}] {stage}: {message}")


class _LaunchGuard:
    """跨进程启动互斥；Windows 使用命名 Mutex，其它平台使用独占锁文件。"""

    def __init__(self, name="CADStudio.SolidWorks.Launch"):
        self.name = name
        self.handle = None
        self.path = Path(tempfile.gettempdir()) / "cad-studio-solidworks-launch.lock"
        self._owns_file = False

    def __enter__(self):
        if os.name == "nt":
            import ctypes

            kernel32 = ctypes.windll.kernel32
            from ctypes import wintypes
            kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            self.handle = kernel32.CreateMutexW(None, False, self.name)
            if not self.handle:
                raise SolidWorksConnectionError("SW_MUTEX", "locking", "无法创建 SolidWorks 启动互斥锁")
            wait_result = kernel32.WaitForSingleObject(self.handle, 15000)
            if wait_result not in (0, 0x80):
                kernel32.CloseHandle(self.handle)
                self.handle = None
                raise SolidWorksConnectionError("SW_MUTEX_TIMEOUT", "locking", "等待其它启动任务超时")
            return self

        try:
            fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode("ascii"))
            os.close(fd)
            self._owns_file = True
        except FileExistsError as exc:
            try:
                stale_pid = int(self.path.read_text(encoding="ascii").strip())
                os.kill(stale_pid, 0)
            except (ProcessLookupError, ValueError):
                self.path.unlink(missing_ok=True)
                return self.__enter__()
            raise SolidWorksConnectionError("SW_MUTEX_BUSY", "locking", "已有 SolidWorks 启动任务") from exc
        return self

    def __exit__(self, *_):
        if os.name == "nt" and self.handle:
            import ctypes

            ctypes.windll.kernel32.ReleaseMutex(self.handle)
            ctypes.windll.kernel32.CloseHandle(self.handle)
            self.handle = None
        elif self._owns_file:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
            self._owns_file = False


_MEMBER_UNSET = object()


def get_com_member(obj, attr_name, *args, default=_MEMBER_UNSET):
    """
    兼容 pywin32 中“同一成员在不同环境下可能是属性也可能是方法”的情况。

    参数:
        obj: COM 对象
        attr_name: 成员名称
        *args: 当成员可调用时传入的参数
        default: 当成员不存在时返回的值；未提供则按旧行为抛出 AttributeError

    返回:
        成员值或调用结果；成员缺失且提供了 default 时返回 default
    """
    try:
        member = getattr(obj, attr_name)
    except AttributeError:
        if default is not _MEMBER_UNSET:
            return default
        raise
    if args:
        return member(*args)
    try:
        return member() if callable(member) else member
    except Exception as exc:
        message = str(exc)
        if "-2147352573" in message or "找不到成员" in message or "Member not found" in message:
            return member
        raise


def safe_get_com_member(obj, attr_name, *args):
    """
    读取 COM 成员，兼容 pywin32 中伪可调用属性。

    保留该别名便于其它模块表达“安全读取”的意图；核心逻辑统一在 get_com_member。
    """
    return get_com_member(obj, attr_name, *args)


def create_empty_dispatch_variant():
    """创建可传给 COM 接口的空 Dispatch 参数。"""
    return VARIANT(pythoncom.VT_DISPATCH, None)


def normalize_doc_type(doc_type):
    """
    规范化文档类型名称。

    参数:
        doc_type: "part"、"assembly"、"drawing" 或常见缩写/扩展名

    返回:
        (name, enum_value) 元组
    """
    key = str(doc_type).strip().lower().lstrip(".")
    enum_value = DOC_TYPE_MAP.get(key)
    if enum_value is None:
        raise ValueError(f"未知文档类型: {doc_type}")

    name_map = {1: "part", 2: "assembly", 3: "drawing"}
    return name_map[enum_value], enum_value


def _expand_path(file_path):
    """展开用户目录和环境变量，并返回绝对路径。"""
    return os.path.abspath(os.path.expandvars(os.path.expanduser(file_path)))


def _ensure_parent_dir(file_path):
    """确保输出文件的父目录存在。"""
    parent = os.path.dirname(_expand_path(file_path))
    if parent:
        os.makedirs(parent, exist_ok=True)


def _prog_id_for_version(version):
    """返回 SolidWorks 年份对应的 ProgID。"""
    if version is None:
        return "SldWorks.Application"
    try:
        year = int(version)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"SolidWorks 版本必须是年份，例如 2024: {version}") from exc
    if year < 2010 or year > 2035:
        raise ValueError(f"不支持的 SolidWorks 版本年份: {year}")
    return f"SldWorks.Application.{(year - 2000) + 8}"


def _read_active_document(sw):
    """读取活动文档，兼容 COM 属性/方法差异。"""
    try:
        return get_com_member(sw, "ActiveDoc", default=None)
    except Exception:
        return None


def _wait_until_ready(sw, timeout_seconds):
    """等待 COM 服务器可读，避免固定 sleep 导致 UI 假死。"""
    deadline = time.monotonic() + max(0.1, float(timeout_seconds))
    last_error = None
    while time.monotonic() < deadline:
        try:
            get_com_member(sw, "RevisionNumber")
            return
        except Exception as exc:
            last_error = exc
            time.sleep(0.1)
    raise SolidWorksConnectionError(
        "SW_START_TIMEOUT", "ready", f"SolidWorks 启动超时（{timeout_seconds:.1f}s）: {last_error or 'COM 未就绪'}"
    )


def close_owned_solidworks(sw, started_by_cad_studio, expected_pid=None):
    """只退出由当前 CAD Studio 会话启动的 SolidWorks 实例。"""
    if not started_by_cad_studio:
        return False
    if expected_pid is not None:
        try:
            if int(get_com_member(sw, "GetProcessID")) != int(expected_pid):
                return False
        except Exception:
            return False
    for member_name in ("ExitApp", "Quit"):
        try:
            member = getattr(sw, member_name)
            member() if callable(member) else None
            return True
        except Exception:
            continue
    return False


SHARED_CLIENT_ENV = "SOLIDWORKS_MCP_SHARED_CLIENT"


def shared_client():
    """@brief 由共享网关启动的子进程：客户端名称；否则 None。"""
    return os.environ.get(SHARED_CLIENT_ENV) or None


def strict_process_target():
    """@brief True 时禁止“连接任意正在运行的 SOLIDWORKS”的回退：已绑定 PID，或运行在共享网关下。"""
    return "SOLIDWORKS_MCP_PROCESS_ID" in os.environ or shared_client() is not None


def _selected_process_id(process_id):
    """验证显式 PID；未传参时继承当前 MCP 进程的绑定。"""
    if process_id is None:
        value = os.environ.get("SOLIDWORKS_MCP_PROCESS_ID")
        if value is None:
            return None
        if re.fullmatch(r"[1-9][0-9]*", value) is None:
            raise ValueError("SOLIDWORKS_MCP_PROCESS_ID must be a positive decimal integer")
        process_id = int(value)
    if isinstance(process_id, bool) or not isinstance(process_id, int) or process_id <= 0:
        raise ValueError("process_id must be a positive integer")
    return process_id


def _read_process_id(sw):
    """回读应用进程号，不能把无法验证的代理视为选定实例。"""
    value = get_com_member(sw, "GetProcessID")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("SOLIDWORKS returned an invalid process ID")
    return value


def _application_class_monikers(version=None):
    """从已注册 ProgID 解析应用类 moniker，不硬编码某个安装版本的 CLSID。"""
    names = set()
    prog_ids = ["SldWorks.Application"]
    if version is not None:
        prog_ids.append(_prog_id_for_version(version))
    for prog_id in prog_ids:
        try:
            clsid = str(pywintypes.IID(prog_id)).casefold()
            names.update((clsid, "!" + clsid))
        except pywintypes.com_error:
            # 未注册的版本可以跳过；API 拼写或其它编程错误必须显式报错。
            continue
    return names


def _rot_application_candidates(process_id=None, version=None):
    """仅枚举 SOLIDWORKS 应用 moniker；不绑定文件或其它应用对象。"""
    try:
        rot = pythoncom.GetRunningObjectTable()
        context = pythoncom.CreateBindCtx(0)
        enumerator = rot.EnumRunning()
        exact, aliases = [], []
        class_monikers = _application_class_monikers(version)
        while True:
            batch = enumerator.Next(1)
            if not batch:
                break
            moniker = batch[0]
            try:
                name = str(moniker.GetDisplayName(context, None))
            except Exception:
                continue
            match = re.fullmatch(r"!?(?:SolidWorks|SldWorks)_PID_([1-9][0-9]*)", name, re.IGNORECASE)
            if match:
                advertised_pid = int(match.group(1))
                if process_id is None or advertised_pid == process_id:
                    exact.append((rot, moniker, name, advertised_pid))
            elif (name.casefold() in class_monikers
                  or re.fullmatch(r"!?SldWorks[.]Application(?:[.][0-9]+)?", name, re.IGNORECASE)):
                aliases.append((rot, moniker, name, None))
        return exact + aliases
    except Exception as exc:
        raise SolidWorksConnectionError("SW_ROT_UNAVAILABLE", "attach", f"无法读取运行对象表: {exc}") from exc


def _dispatch_rot_application(rot, moniker):
    """将 ROT 的 IUnknown 明确转换为 IDispatch 后再创建 Python 代理。"""
    unknown = rot.GetObject(moniker)
    dispatch = unknown.QueryInterface(pythoncom.IID_IDispatch)
    return win32com_client.Dispatch(dispatch)


def _connect_process(process_id, version=None, allow_aliases=True):
    """按 PID 只附着现有应用；失败时禁止回退默认实例或启动新进程。"""
    errors = []
    for rot, moniker, name, advertised_pid in _rot_application_candidates(process_id, version):
        if advertised_pid is None and not allow_aliases:
            continue
        try:
            # Dispatch 接收已有 ROT 对象，不传 ProgID，因此不会激活类工厂。
            sw = _dispatch_rot_application(rot, moniker)
            actual_pid = _read_process_id(sw)
        except Exception as exc:
            if not allow_aliases:
                raise SolidWorksConnectionError(
                    "SW_PROCESS_UNVERIFIED", "attach",
                    f"无法验证 PID {process_id} 的精确 ROT 代理: {exc}",
                ) from exc
            errors.append(f"{name}: {exc}")
            continue
        if actual_pid != process_id:
            if advertised_pid is not None:
                raise SolidWorksConnectionError(
                    "SW_PROCESS_MISMATCH", "attach",
                    f"ROT 标记 PID {process_id}，应用却返回 PID {actual_pid}；未执行操作",
                )
            continue
        if version is not None:
            try:
                actual_version = get_sw_version(sw)["year"]
            except Exception as exc:
                raise SolidWorksConnectionError("SW_VERSION_UNVERIFIED", "attach", str(exc)) from exc
            if actual_version != int(version):
                raise SolidWorksConnectionError(
                    "SW_VERSION_MISMATCH", "attach",
                    f"PID {process_id} 为 SOLIDWORKS {actual_version}，请求版本为 {version}",
                )
        return sw, name
    detail = "; ".join(errors) or "未找到匹配的应用 moniker"
    raise SolidWorksConnectionError(
        "SW_PROCESS_NOT_FOUND", "attach",
        f"不能附着 SOLIDWORKS PID {process_id}；不会启动或选择其它实例: {detail}",
    )


def list_solidworks_instances():
    """
    只读列出 ROT 中可验证的 SOLIDWORKS 实例，不启动或激活窗口。

    返回:
        字典列表，含 process_id、revision、moniker 和 active_document；
        不包含尚未注册 ROT、无法响应或进程号不符的实例。
    """
    instances = {}
    for rot, moniker, name, advertised_pid in _rot_application_candidates():
        try:
            sw = _dispatch_rot_application(rot, moniker)
            process_id = _read_process_id(sw)
            if advertised_pid is not None and process_id != advertised_pid:
                continue
            if process_id in instances:
                continue
            revision = str(get_com_member(sw, "RevisionNumber"))
            model = _read_active_document(sw)
            document = None
            if model is not None:
                document = {
                    "path": str(get_com_member(model, "GetPathName") or ""),
                    "title": str(get_com_member(model, "GetTitle") or ""),
                    "type": int(get_com_member(model, "GetType")),
                }
            instances[process_id] = {
                "process_id": process_id, "revision": revision,
                "moniker": name, "active_document": document,
            }
        except Exception:
            # 枚举期间退出或尚未就绪的实例不应阻止其它实例的诊断。
            continue
    return [instances[pid] for pid in sorted(instances)]


def _snapshot_process_ids():
    """从操作系统取得全部 PID；不能用可能遗漏实例的 ROT 作为新进程证明。"""
    try:
        import win32process

        values = win32process.EnumProcesses()
        if not values or any(type(value) is not int or value < 0 for value in values):
            raise ValueError("invalid process enumeration")
        if os.getpid() not in values:
            raise ValueError("process enumeration does not include this process")
        return frozenset(values)
    except Exception as exc:
        raise SolidWorksConnectionError(
            "SW_PROCESS_SNAPSHOT_FAILED", "launch_preflight", str(exc)
        ) from exc


def _launch_new_solidworks(prog_id, version, wait_seconds):
    """明确激活独立实例；验证新 PID 后才修改属性，任何失败均不退出应用。"""
    new_pid = None
    try:
        with _LaunchGuard():
            known_pids = _snapshot_process_ids()
            sw = win32com_client.DispatchEx(prog_id, clsctx=pythoncom.CLSCTX_LOCAL_SERVER)
            _wait_until_ready(sw, wait_seconds)
            new_pid = _read_process_id(sw)
            if new_pid in known_pids:
                raise SolidWorksConnectionError(
                    "SW_NEW_PROCESS_NOT_PROVEN", "launch_verify",
                    f"COM 返回已有 PID {new_pid}；未修改任何应用属性",
                )
            if new_pid not in _snapshot_process_ids():
                raise SolidWorksConnectionError(
                    "SW_NEW_PROCESS_NOT_PROVEN", "launch_verify",
                    f"新 PID {new_pid} 不在操作系统进程列表中",
                )
            if version is not None and get_sw_version(sw)["year"] != int(version):
                raise SolidWorksConnectionError(
                    "SW_VERSION_MISMATCH", "launch_verify", f"新 PID {new_pid} 的版本不符合请求"
                )
            if _read_process_id(sw) != new_pid:
                raise SolidWorksConnectionError(
                    "SW_PROCESS_MISMATCH", "launch_verify", f"新 PID {new_pid} 的代理身份发生变化"
                )
            # 官方 UserControl 属性保证 COM 客户端结束后实例仍运行，并使其可见。
            sw.UserControl = True
            if get_com_member(sw, "UserControl") is not True:
                raise SolidWorksConnectionError(
                    "SW_USER_CONTROL_UNVERIFIED", "launch_control",
                    f"新 PID {new_pid} 未确认 UserControl=True",
                )
            if _read_process_id(sw) != new_pid:
                raise SolidWorksConnectionError(
                    "SW_PROCESS_MISMATCH", "launch_control", f"新 PID {new_pid} 的代理身份发生变化"
                )
            sw.Visible = True
            deadline = time.monotonic() + min(60.0, max(0.1, float(wait_seconds)))
            while True:
                try:
                    bound, moniker = _connect_process(new_pid, version, allow_aliases=False)
                    if _read_process_id(bound) != new_pid:
                        raise SolidWorksConnectionError(
                            "SW_PROCESS_MISMATCH", "launch_rot", f"新 PID {new_pid} 的 ROT 回读不一致"
                        )
                    if get_com_member(bound, "UserControl") is not True:
                        raise SolidWorksConnectionError(
                            "SW_USER_CONTROL_UNVERIFIED", "launch_rot",
                            f"新 PID {new_pid} 的 ROT 代理未确认 UserControl=True",
                        )
                    return bound, moniker, new_pid
                except SolidWorksConnectionError as exc:
                    if exc.code != "SW_PROCESS_NOT_FOUND":
                        raise
                    if time.monotonic() >= deadline:
                        # 某些版本不公开 PID moniker；仅保留已验证的新建代理，禁止改取通用别名。
                        if _read_process_id(sw) != new_pid:
                            raise SolidWorksConnectionError(
                                "SW_PROCESS_MISMATCH", "launch_rot",
                                f"新 PID {new_pid} 的保留代理身份发生变化",
                            )
                        if get_com_member(sw, "UserControl") is not True:
                            raise SolidWorksConnectionError(
                                "SW_USER_CONTROL_UNVERIFIED", "launch_rot",
                                f"新 PID {new_pid} 的保留代理未确认 UserControl=True",
                            )
                        return sw, None, new_pid
                    time.sleep(0.1)
    except Exception as exc:
        pid_detail = f"；返回 PID {new_pid}" if new_pid is not None else "；尚未验证 PID"
        if isinstance(exc, SolidWorksConnectionError):
            raise SolidWorksConnectionError(
                exc.code, exc.stage, f"{exc}{pid_detail}；未关闭或终止任何实例"
            ) from exc
        raise SolidWorksConnectionError(
            "SW_ISOLATED_LAUNCH_FAILED", "launch_new", f"{exc}{pid_detail}；未关闭或终止任何实例"
        ) from exc


def connect_solidworks(version=None, wait_seconds=5, visible=True, return_metadata=False,
                       process_id=None, launch_new_instance=False, launch_mode="com", startup_receipt_path=None):
    """
    连接到 SolidWorks 实例。

    参数:
        version: SolidWorks 版本年份（如 2024），None 则自动检测
        wait_seconds: 默认模式启动新实例后等待秒数
        visible: 控制默认模式新启动实例的窗口；独立启动模式必须为 True
        return_metadata: True 时另返回连接来源与进程信息
        process_id: 可选正整数 PID；只附着此现有进程，不启动或回退。
            未传参时继承 SOLIDWORKS_MCP_PROCESS_ID，均未设置则走默认连接：
            同版本实例已在运行但 ROT 未注册时只等待附着，不再 Dispatch；
            只有启动前不存在的 PID 才记为本会话启动；请求版本与实际版本不符时报错。
        launch_mode: com 使用独立 COM 激活；executable 使用安装定位器启动主程序。
        startup_receipt_path: executable 模式必需的新绝对 JSON 日志路径。
        launch_new_instance: 明确创建新实例；与 process_id 互斥，忽略旧环境绑定。
            新 PID 验证后设置 UserControl=True 并尝试精确 PID 的 ROT 回读。
            若仅缺少精确 moniker，则返回再次验证的原始代理并明确记录未验证 ROT。

    返回:
        (sw, model) 元组，model 可能为 None（无打开的文档时）；
        return_metadata=True 时返回 (sw, model, metadata)；metadata 含实际版本
        actual_version / actual_revision（PID 绑定与独立启动路径回读失败时为 None）。
    """
    if launch_mode not in ("com", "executable"):
        raise ValueError("launch_mode must be com or executable")
    if launch_mode == "executable":
        if launch_new_instance is not True:
            raise ValueError("executable launch requires launch_new_instance=true")
        from scripts.sw_executable_launch import validate_receipt_path
        validate_receipt_path(startup_receipt_path)
    elif startup_receipt_path is not None:
        raise ValueError("startup_receipt_path is only valid for executable launch")
    if type(launch_new_instance) is not bool:
        raise ValueError("launch_new_instance must be a boolean")
    if launch_new_instance:
        if process_id is not None:
            raise ValueError("launch_new_instance and process_id are mutually exclusive")
        if visible is not True:
            raise ValueError("launch_new_instance requires visible=True")
        if (type(wait_seconds) not in (int, float) or not math.isfinite(wait_seconds)
                or not 0 < wait_seconds <= 60):
            raise ValueError("isolated launch wait_seconds must be finite and in (0, 60]")
    else:
        process_id = _selected_process_id(process_id)
    ensure_solidworks_installed()
    prog_id = _prog_id_for_version(version)
    sw = None
    launched_here = False
    dispatched = False
    moniker = None
    actual = None

    verified_new_pid = None
    startup = None
    if launch_new_instance and launch_mode != "executable" and shared_client() is not None:
        # COM 启动可能返回他人已在运行的实例（2026-11-23 实例）；共享节点只接受带回执的可执行文件启动。
        raise SolidWorksConnectionError("SW_SHARED_LAUNCH_REQUIRES_EXECUTABLE", "launch",
                                        "shared node: launch_mode='executable' with startup_receipt_path is required")
    if launch_new_instance:
        if launch_mode == "executable":
            from scripts.sw_executable_launch import launch_executable
            sw, moniker, verified_new_pid, startup = launch_executable(version, wait_seconds, startup_receipt_path)
        else:
            sw, moniker, verified_new_pid = _launch_new_solidworks(prog_id, version, wait_seconds)
        launched_here = True
        print(f"启动并验证独立 SolidWorks 实例（PID: {verified_new_pid}）")
    elif process_id is not None:
        sw, moniker = _connect_process(process_id, version)
        print(f"已连接到指定 SolidWorks 实例（PID: {process_id}）")
    else:
        if shared_client() is not None:
            raise SolidWorksConnectionError(
                "SW_PROCESS_UNBOUND", "attach",
                "shared node: no SOLIDWORKS process is bound to this client; call solidworks_connect with "
                "process_id, or with launch_new_instance=true, launch_mode='executable' and a startup receipt")
        # 默认连接：启动和附着共享同一把互斥锁，避免多个 worker 同时拉起实例；
        # 只有启动前进程清单中不存在的 PID 才算本会话启动，ROT 未注册时不重复 Dispatch。
        with _LaunchGuard():
            before = solidworks_processes()
            try:
                sw = win32com_client.GetActiveObject(prog_id)
                print(f"已连接到运行中的 SolidWorks 实例（ProgID: {prog_id}）")
            except Exception as attach_error:
                try:
                    if before is None:
                        raise SolidWorksConnectionError("SW_PROCESS_STATE_UNAVAILABLE", "attach", "无法读取 CAD 进程状态，已阻止不确定的启动")
                    if before and (version is None or any(year is None or year == int(version) for year in before.values())):
                        # ROT 尚未注册时等待已有实例，禁止重复 Dispatch 启动同版本。
                        deadline = time.monotonic() + max(.1, float(wait_seconds))
                        while time.monotonic() < deadline:
                            try:
                                sw = win32com_client.GetActiveObject(prog_id)
                                break
                            except Exception:
                                time.sleep(.1)
                        if sw is None:
                            raise SolidWorksConnectionError("SW_INSTANCE_NOT_READY", "attach", "已有实例尚不可连接，已阻止重复启动")
                    if sw is None:
                        sw = win32com_client.Dispatch(prog_id)
                        dispatched = True
                        try:
                            pid = int(get_com_member(sw, "GetProcessID"))
                            launched_here = before is not None and pid > 0 and pid not in before
                        except Exception:
                            launched_here = False
                    try:
                        sw.Visible = visible
                    except Exception:
                        pass
                    print(f"已连接 SolidWorks（ProgID: {prog_id}）")
                    _wait_until_ready(sw, wait_seconds)
                except SolidWorksConnectionError:
                    close_owned_solidworks(sw, launched_here)
                    raise
                except Exception as launch_error:
                    close_owned_solidworks(sw, launched_here)
                    raise SolidWorksConnectionError(
                        "SW_LAUNCH_FAILED", "launch", f"无法启动 {prog_id}: {launch_error}; attach={attach_error}"
                    ) from launch_error

            _wait_until_ready(sw, wait_seconds)
            if dispatched and before is not None:
                pid = int(get_com_member(sw, "GetProcessID"))
                launched_here = pid > 0 and pid not in before
            actual = get_sw_version(sw)
            if version is not None and actual["year"] != int(version):
                close_owned_solidworks(sw, launched_here)
                raise SolidWorksConnectionError("SW_VERSION_MISMATCH", "verify", f"请求 {version}，实际连接 {actual['year']}")

    if sw is None:
        raise SolidWorksConnectionError("SW_NO_INSTANCE", "connect", "未获得 SolidWorks COM 实例")

    if actual is None:
        # PID 绑定与独立启动路径已在附着阶段按请求校验版本；这里回读仅供元数据，
        # 读取失败不改变连接结果，不符时只报错，不关闭或终止任何实例。
        try:
            actual = get_sw_version(sw)
        except Exception:
            actual = {"year": None, "revision": None}
        if version is not None and actual["year"] is not None and actual["year"] != int(version):
            raise SolidWorksConnectionError("SW_VERSION_MISMATCH", "verify", f"请求 {version}，实际连接 {actual['year']}")

    model = _read_active_document(sw)
    if model:
        doc_types = {1: "零件", 2: "装配体", 3: "工程图"}
        doc_type = get_com_member(model, "GetType")
        title = get_com_member(model, "GetTitle")
        print(f"当前文档: {title} (类型: {doc_types.get(doc_type, '未知')})")
    else:
        print("当前没有打开的文档")

    try:
        actual_process_id = _read_process_id(sw)
    except Exception as exc:
        if process_id is not None or verified_new_pid is not None:
            detail = f"PID {verified_new_pid or process_id}: {exc}"
            raise SolidWorksConnectionError("SW_PROCESS_UNVERIFIED", "connect", detail) from exc
        actual_process_id = None
    if process_id is not None and actual_process_id != process_id:
        raise SolidWorksConnectionError("SW_PROCESS_MISMATCH", "connect", "连接进程号在验证后发生变化")
    if verified_new_pid is not None and actual_process_id != verified_new_pid:
        raise SolidWorksConnectionError(
            "SW_PROCESS_MISMATCH", "connect", f"新 PID {verified_new_pid} 在最终验证时发生变化"
        )
    metadata = {
        "prog_id": prog_id,
        "requested_version": int(version) if version is not None else None,
        "started_by_cad_studio": launched_here,
        "actual_version": actual["year"],
        "actual_revision": actual["revision"],
        "process_id": actual_process_id,
        "requested_process_id": process_id,
        "moniker": moniker,
        "moniker_verified": moniker is not None,
        "connection_source": (
            "verified_pid_rot_executable" if startup is not None else
            "exact_pid_rot" if moniker is not None else "held_verified_new_process"
        ) if verified_new_pid is not None else ("verified_pid_rot" if moniker is not None else "legacy_default"),
        "launch_new_instance": launch_new_instance,
        "launch_mode": launch_mode if launch_new_instance else None,
        **({"startup": startup} if startup is not None else {}),
        "new_process_verified": verified_new_pid is not None,
        "user_control": True if verified_new_pid is not None else None,
    }
    return (sw, model, metadata) if return_metadata else (sw, model)


def get_sw_version(sw):
    """获取 SolidWorks 版本信息。"""
    rev = get_com_member(sw, "RevisionNumber")
    major = int(rev.split(".")[0])
    year = major - 8 + 2000
    return {"revision": rev, "year": year, "major": major}


def find_template(sw, doc_type="part"):
    """
    自动查找 SolidWorks 文档模板。

    参数:
        sw: SolidWorks 应用对象
        doc_type: "part" | "assembly" | "drawing"

    返回:
        模板文件路径字符串
    """
    doc_type, _ = normalize_doc_type(doc_type)

    type_map = {
        "part": (sw.GetUserPreferenceStringValue(DEFAULT_TEMPLATE_PREFS["part"]), "*.prtdot"),
        "assembly": (sw.GetUserPreferenceStringValue(DEFAULT_TEMPLATE_PREFS["assembly"]), "*.asmdot"),
        "drawing": (sw.GetUserPreferenceStringValue(DEFAULT_TEMPLATE_PREFS["drawing"]), "*.drwdot"),
    }

    default_path, pattern = type_map.get(doc_type, type_map["part"])
    if default_path:
        for candidate_root in str(default_path).split(";"):
            candidate_root = _expand_path(candidate_root.strip().strip('"'))
            if not candidate_root:
                continue

            if os.path.isfile(candidate_root):
                return candidate_root

            if os.path.isdir(candidate_root):
                matches = glob.glob(os.path.join(candidate_root, pattern))
                if matches:
                    return matches[0]

    search_dirs = [
        r"C:\ProgramData\SolidWorks\SOLIDWORKS *\templates",
        r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\lang\chinese-simplified",
        r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\lang\english",
    ]
    for search_dir in search_dirs:
        matches = glob.glob(os.path.join(os.path.expandvars(search_dir), pattern))
        if matches:
            return matches[0]

    raise FileNotFoundError(f"无法找到 {doc_type} 模板文件，请手动指定路径")


def ensure_default_templates(sw):
    """
    @brief 配置默认模板并关闭新建文件模板选择提示。
    @param sw SolidWorks 应用对象。
    @return 字典，包含已确认的默认模板路径。
    """
    templates = {}
    for doc_type, preference in DEFAULT_TEMPLATE_PREFS.items():
        template_path = find_template(sw, doc_type)
        templates[doc_type] = template_path
        current_path = str(sw.GetUserPreferenceStringValue(preference) or "")
        if _expand_path(current_path) != _expand_path(template_path):
            sw.SetUserPreferenceStringValue(preference, template_path)
    try:
        sw.SetUserPreferenceToggle(SW_ALWAYS_USE_DEFAULT_TEMPLATES, True)
    except Exception as exc:
        print(f"提示: 无法设置始终使用默认模板: {exc}")
    return templates


def snapshot_open_documents(sw, *, strict=False):
    """
    快照当前已打开的文档标题集合。

    ISldWorks.GetDocuments 返回当前会话全部打开文档；部分版本在无文档时返回
    None 而非空数组。标题是判定"新建结果"的稳定标识，因为 NewDocument 成功后
    新文档尚未保存，GetPathName 为空字符串，无法用路径区分。
    """
    titles = set()
    try:
        documents = get_com_member(sw, "GetDocuments")
    except Exception as error:
        if strict:
            raise SolidWorksConnectionError("SW_DOCUMENT_STATE_UNAVAILABLE", "documents", "无法读取打开文档清单，已阻止新建") from error
        return titles
    for document in documents or ():
        try:
            titles.add(str(get_com_member(document, "GetTitle")))
        except Exception as error:
            if strict:
                raise SolidWorksConnectionError("SW_DOCUMENT_STATE_UNAVAILABLE", "documents", "无法确认已有文档身份，已阻止新建") from error
            continue
    return titles


def list_open_document_rows(sw):
    """
    枚举进程中全部打开文档（含隐藏的引用文档）的路径、标题与未保存标记。

    GetDocuments 在无文档时可能返回 None；从未存盘的新文档 GetPathName 为空字符串。
    document 为文档的 COM 对象，仅供本模块使用，不得写入工具的返回结果。
    """
    rows = []
    documents = get_com_member(sw, "GetDocuments")
    for document in documents or ():
        rows.append({
            "path": str(get_com_member(document, "GetPathName") or ""),
            "title": str(get_com_member(document, "GetTitle") or ""),
            "needs_save": bool(get_com_member(document, "GetSaveFlag")),
            "document": document,
        })
    return rows


def _normalized_directory(path):
    """目录绝对路径的规范化形式，末尾带分隔符，便于安全的前缀判断。"""
    return os.path.join(os.path.normcase(os.path.abspath(str(path))), "")


_CLOSE_ORDER = {".slddrw": 0, ".sldasm": 1}


def _close_order(row):
    return _CLOSE_ORDER.get(os.path.splitext(row["path"])[1].casefold(), 2)


def _path_key(path):
    return os.path.normcase(os.path.abspath(path))


def _is_visible(row):
    """有自己的窗口；只作为引用载入内存的文档没有窗口。读不到时按没有窗口处理：宁可多拒绝一次，也不丢失修改。"""
    try:
        return bool(get_com_member(row["document"], "Visible"))
    except Exception:
        return False


def _referenced_keys(rows, traverse=True):
    """这些文档引用的全部文件（traverse=False 时只取直接引用），路径取内存中的实际路径。隐藏的零件可能有几百个，不逐个查询。"""
    keys = set()
    for row in rows:
        if not row["path"].casefold().endswith(".sldprt") or _is_visible(row):
            pairs = list(get_com_member(row["document"], "GetDependencies2", traverse, False, False) or [])
            keys.update(_path_key(str(path)) for path in pairs[1::2])
    return keys


def _held_keys(holders, rows, wanted):
    """
    wanted 中由 holders 留在内存里的文件。压缩的零部件仍列在引用中，但不使文件留在内存（SOLIDWORKS 2026 实测），
    所以装配体按零部件的压缩状态判断；工程图只算直接引用，更深的按它引用的、已载入的装配体判断。
    """
    held = set()
    for row in holders:
        named = _referenced_keys([row]) & wanted
        kind = int(get_com_member(row["document"], "GetType")) if named else 0
        if kind == 2:
            components = get_com_member(row["document"], "GetComponents", False) or ()
            named &= {_path_key(str(get_com_member(item, "GetPathName"))) for item in components
                      if int(get_com_member(item, "GetSuppression2")) != 0}
        elif kind == 3:
            direct = _referenced_keys([row], traverse=False)
            assemblies = [item for item in rows if item["path"].casefold().endswith(".sldasm") and _path_key(item["path"]) in direct]
            named = (named & direct) | _held_keys(assemblies, rows, named)
        held |= named
    return held


def _unloaded_with(rows, targets):
    """
    关闭 targets 时会随之卸载、且有未保存修改的隐藏文档。

    SOLIDWORKS 2026 实测：装配体关闭后，只被它引用的零件与子装配体立即从内存中卸载，其修改丢失，
    没有任何提示；CloseAllDocuments(False) 也是如此。仍被其他有窗口的文档引用的不会卸载。
    """
    closing = {id(row) for row in targets}
    others = [(row, _is_visible(row)) for row in rows if id(row) not in closing]
    changed = [row for row, visible in others if row["needs_save"] and row["path"] and not visible]
    if not changed:
        return []
    leaving = _referenced_keys(targets) & {_path_key(row["path"]) for row in changed}
    if leaving:
        leaving -= _held_keys([row for row, visible in others if visible], rows, leaving)
    return [row["path"] for row in changed if _path_key(row["path"]) in leaving]


def _refuse_unloading(paths, save_changes=False, saved=(), also_dropped=()):
    discard = ("save the documents you need with solidworks_save_document and close with" if save_changes else "pass")
    raise ValueError("Hidden documents with unsaved changes would be unloaded too and their changes lost, nothing was closed: "
                     f"{paths}. Save them with paths=[...] and save_changes=True (a name with ^ is stored in its assembly: "
                     f"save that assembly), or {discard} discard_unsaved_changes=True, which drops the changes of every document it "
                     "closes" + (f", here also {list(also_dropped)}" if also_dropped else "")
                     + (f"; already saved: {list(saved)}" if saved else ""))


def _lost(before, after):
    """关闭前有未保存修改、关闭后不在内存中的文档：以回读为准，不依赖 _unloaded_with 的预测。"""
    remaining = {_path_key(row["path"]) for row in after if row["path"]}
    return [row["path"] for row in before if row["needs_save"] and row["path"] and _path_key(row["path"]) not in remaining]


def _mark_changed(before, after):
    """
    关闭窗口后仍在内存中的文档：恢复被 CloseDoc 清除的“已修改”标记，否则以后保存时会漏掉它。
    返回 (仍带有未保存修改的文档路径, 说明列表)；此时已有文档关闭，所以这里的错误只写入说明，不抛出。
    """
    changed = {_path_key(row["path"]) for row in before if row["needs_save"] and row["path"]}
    kept = [row for row in after if row["path"] and _path_key(row["path"]) in changed]
    notes = []
    for row in kept:
        try:
            if not row["needs_save"]:
                get_com_member(row["document"], "SetSaveFlag")
        except Exception as exc:
            notes.append(f"{row['path']} could not be marked as unsaved again ({exc}): open it and save it, "
                         "a later close will not notice its changes")
    return [row["path"] for row in kept], notes


def _save_changed(sw, targets):
    """
    按零件、装配体、工程图的顺序把 targets 中有修改的文档存回原文件，在关闭之前完成。

    保存一个文档可能使另一个重新变为已修改，因此最多保存三轮；任何一个失败或仍有修改时抛出异常，不关闭任何文档。
    返回已保存文档的路径列表。
    """
    keys = {_path_key(row["path"]) for row in targets if row["path"]}
    saved = []

    def stop(text):
        raise RuntimeError(f"{text}; nothing was closed" + (f"; already saved: {saved}" if saved else ""))

    for attempt in range(4):
        pending = [row for row in list_open_document_rows(sw)
                   if row["needs_save"] and row["path"] and _path_key(row["path"]) in keys]
        if not pending:
            return saved
        if attempt == 3:
            stop(f"Still changed after saving: {[row['path'] for row in pending]}")
        for row in sorted(pending, key=_close_order, reverse=True):
            try:
                reason = None if save_document(row["document"]) else "SOLIDWORKS refused, the file may be read-only"
            except Exception as exc:
                reason = str(exc)
            if reason:
                stop(f"{row['path']} was not saved ({reason})")
            if row["path"] not in saved:
                saved.append(row["path"])


def _stored_in(path, targets):
    """虚拟零部件“名称^装配体”保存在其装配体文件中；该装配体是否在 targets 内（从未存盘的装配体没有路径，用标题）。"""
    name = os.path.splitext(os.path.basename(path))[0].casefold()
    owners = {(os.path.splitext(os.path.basename(row["path"]))[0] or row["title"]).casefold() for row in targets}
    return "^" in name and name.rsplit("^", 1)[1] in owners


def _save_before_closing(sw, rows, targets):
    """
    保存 targets 中的修改；会随之卸载的隐藏文档若有修改，则在关闭之前拒绝。
    保存装配体也会保存其虚拟零部件，还可能使其他文档变为已修改，所以保存后再检查一次。
    返回 (已保存路径, 最新的文档列表)。
    """
    unloaded = [path for path in _unloaded_with(rows, targets) if not _stored_in(path, targets)]
    if unloaded:
        _refuse_unloading(unloaded, save_changes=True)
    keys = {_path_key(row["path"]) for row in targets if row["path"]}
    saved = _save_changed(sw, targets)
    rows = list_open_document_rows(sw)
    unloaded = _unloaded_with(rows, [row for row in rows if row["path"] and _path_key(row["path"]) in keys])
    if unloaded:
        _refuse_unloading(unloaded, save_changes=True, saved=saved)
    return saved, rows


_LOST_NOTE = ("documents without a window that were used only by the closed ones were unloaded with them although they were marked as "
              "unsaved: whatever changed in them since the last save is lost (SOLIDWORKS also sets the mark by itself, for example "
              "after an interference check)")


def close_document(sw, document, save_changes=False):
    """
    关闭一个文档，并如实说明其修改的去向。

    SOLIDWORKS 2026 实测：CloseDoc 从不保存；零件仍被打开的装配体引用时只关闭窗口，修改留在内存中，
    “已修改”标记却被清除（见 _mark_changed）。按完整路径关闭：标题不带扩展名，同名的零件与装配体无法区分。
    """
    title = str(get_com_member(document, "GetTitle") or "")
    path = str(get_com_member(document, "GetPathName") or "")

    def same(row):
        return _path_key(row["path"]) == _path_key(path) if path and row["path"] else not path and not row["path"] and row["title"] == title

    rows = list_open_document_rows(sw)
    changed = bool(get_com_member(document, "GetSaveFlag"))
    if not path and sum(row["title"] == title for row in rows) > 1:
        raise ValueError(f"Another open document is also called {title}, and a never-saved document can only be closed by its title: "
                         "save it with solidworks_save_document and a path first")
    saved = []
    if save_changes:
        if not path:
            raise ValueError(f"{title} has never been saved: save it with solidworks_save_document and a path first")
        saved, rows = _save_before_closing(sw, rows, [row for row in rows if same(row)])
    get_com_member(sw, "CloseDoc", path or title)
    after = list_open_document_rows(sw)
    left = [row for row in after if same(row)]
    if any(_is_visible(row) for row in left):
        raise RuntimeError(f"SOLIDWORKS did not close {path or title}" + (f"; already saved: {saved}" if saved else ""))
    result, notes = {"status": "ok", "closed": title}, []
    if left:
        result["still_loaded"] = True
    if saved:
        result["saved"] = True
    elif changed and left:
        notes.append("only the window is closed: another open document still uses this one and its unsaved changes stay in memory; "
                     "save them with paths=[...] and save_changes=True, they are lost when the other document is closed")
        notes.extend(_mark_changed([row for row in rows if same(row)], left)[1])
    elif changed:
        result["discarded_unsaved_changes"] = True
    lost = _lost([row for row in rows if not same(row)], after)
    if lost:
        result["discarded_paths"] = lost
        notes.append(_LOST_NOTE)
    if notes:
        result.update(status="warn", warnings=notes)
    return result


def _never_saved_text(titles):
    return (f"Never-saved documents must be saved or closed individually first: {titles}. Save each with solidworks_save_document and a "
            "path, or lose the content of those you name in never_saved_titles in a separate call; then repeat this call")


def close_never_saved(sw, titles, discard_unsaved_changes=False):
    """
    按标题关闭从未存盘的文档（不必是活动文档），其余文档不动；点名即同意丢失其内容。

    拒绝条件（任何关闭之前）：标题重复；某标题不是恰好对应一个打开的、从未存盘的文档（标题不带扩展名，可能与已存盘的
    文档相同）；discard_unsaved_changes 为 False 时，会随之卸载的隐藏文档有未保存修改（见 _unloaded_with；只保存在被点名
    装配体内的虚拟零部件除外），或有未点名的、没有窗口的从未存盘文档（其“已修改”标记可能已被 CloseDoc 清除，不可信）。
    关闭顺序：工程图、装配体、零件；关闭后以回读为准。
    """
    if len(set(titles)) != len(titles):
        raise ValueError("never_saved_titles contain duplicates")
    rows = list_open_document_rows(sw)
    targets = []
    for title in titles:
        found = [row for row in rows if row["title"] == title]
        if len(found) != 1 or found[0]["path"]:
            raise ValueError(f"Nothing was closed: {len(found)} open documents are called {title}, with these paths: "
                             f"{[row['path'] for row in found]}; exactly one that was never saved is needed (when two share a title, save "
                             "one under a path first). Never saved now: "
                             f"{[row['title'] for row in rows if not row['path']]}")
        targets += found
    if not discard_unsaved_changes:
        unloaded = [path for path in _unloaded_with(rows, targets) if not _stored_in(path, targets)]
        if unloaded:
            _refuse_unloading(unloaded)
        hidden = [row["title"] for row in rows if not row["path"] and row["title"] not in titles and not _is_visible(row)]
        if hidden:
            raise ValueError(f"Nothing was closed: these never-saved documents have no window and go with the last document that uses "
                             f"them: {hidden}. Name them in never_saved_titles too, or pass discard_unsaved_changes=True")
    errors = []
    for row in sorted(targets, key=lambda row: -int(get_com_member(row["document"], "GetType"))):
        try:
            get_com_member(sw, "CloseDoc", row["title"])
        except Exception as exc:
            errors.append(f"{row['title']}: {exc}")
    try:
        after = list_open_document_rows(sw)
    except Exception as exc:
        raise RuntimeError(f"The documents were sent to close, but the list of open documents could not be read ({exc}); "
                           f"close errors: {errors}") from exc
    remaining = {row["title"]: _is_visible(row) for row in after if not row["path"]}
    still_open = [title for title in titles if title in remaining]
    not_closed = [title for title in still_open if remaining[title]]
    lost = [path for path in _lost(rows, after) if not _stored_in(path, targets)]
    also = [row["title"] for row in rows if not row["path"] and row["title"] not in remaining and row["title"] not in titles]
    notes = [_LOST_NOTE] if lost and not discard_unsaved_changes else []
    if not_closed:
        notes.append(f"SOLIDWORKS did not close {not_closed}: repeat the call")
    if len(not_closed) < len(still_open):
        notes.append(f"another open document uses {[title for title in still_open if title not in not_closed]}: only the windows are "
                     "closed, the changes stay in memory but are no longer marked as unsaved; close that document too")
    if also:
        notes.append(f"never-saved documents without a window that were used only by the closed ones are gone too: {also}")
    return {
        "status": "incomplete" if still_open else "warn" if notes else "ok",
        "closed_never_saved": [title for title in titles if title not in remaining],
        "still_open": still_open,
        "discarded_paths": lost,
        **({"errors": errors} if errors else {}),
        **({"warnings": notes} if notes else {}),
    }


def close_all_documents(sw, discard_unsaved_changes=False):
    """
    关闭进程中的全部文档，不限目录，不保存。

    SOLIDWORKS 2026 实测：CloseAllDocuments 的参数是 IncludeUnsaved。False 时有修改的文档仍然打开，
    方法却返回 True；True 时直接放弃修改，从不保存。默认只关闭没有修改的文档，其余列在 still_open 中，
    status=incomplete。
    """
    rows = list_open_document_rows(sw)
    untitled = [row["title"] for row in rows if not row["path"]]
    dirty = [row for row in rows if row["needs_save"]]
    if discard_unsaved_changes:
        if untitled:
            raise ValueError(_never_saved_text(untitled))
    elif dirty:
        unloaded = _unloaded_with(rows, [row for row in rows if not row["needs_save"]])
        if unloaded:
            _refuse_unloading(unloaded, also_dropped=[row["path"] or row["title"] for row in dirty if row["path"] not in unloaded])
    get_com_member(sw, "CloseAllDocuments", bool(discard_unsaved_changes))
    after = list_open_document_rows(sw)
    still_open, lost = [row["path"] or row["title"] for row in after], _lost(rows, after)
    unasked = bool(lost) and not discard_unsaved_changes
    return {
        "status": "incomplete" if still_open else "warn" if unasked else "ok",
        "closed_paths": [row["path"] for row in rows if row["path"] and row["path"] not in still_open],
        "still_open": still_open,
        "discarded_paths": lost,
        **({"warnings": [_LOST_NOTE]} if unasked else {}),
    }


def close_all_documents_scoped(sw, allowed_document_roots, discard_unsaved_changes=False, save_changes=False):
    """
    在显式目录范围内关闭进程中的全部文档。

    拒绝条件：范围为空或含相对路径；任一文档从未存盘；任一文档位于范围之外；
    有未保存修改的文档且 discard_unsaved_changes 与 save_changes 均为 False。通过后先保存（save_changes），再调用
    CloseAllDocuments(discard_unsaved_changes)，再回读文档列表，必须为空。
    返回被关闭文档的路径列表、数量以及被放弃修改的文档路径。
    """
    roots = [str(root) for root in allowed_document_roots if str(root).strip()]
    if not roots:
        raise ValueError("allowed_document_roots must list at least one absolute directory")
    if any(not os.path.isabs(root) for root in roots):
        raise ValueError("allowed_document_roots must be absolute directories")
    prefixes = [_normalized_directory(root) for root in roots]
    rows = list_open_document_rows(sw)
    untitled = [row["title"] for row in rows if not row["path"]]
    if untitled:
        raise ValueError(_never_saved_text(untitled))
    dirty = [row["path"] for row in rows if row["needs_save"]]
    if dirty and not discard_unsaved_changes and not save_changes:
        raise ValueError("Documents with unsaved changes must be saved or closed individually first, "
                         f"or pass save_changes=True or discard_unsaved_changes=True: {dirty}")
    outside = [row["path"] for row in rows
               if not any(os.path.normcase(os.path.abspath(row["path"])).startswith(prefix) for prefix in prefixes)]
    if outside:
        raise ValueError(f"Open documents outside allowed_document_roots: {outside}")
    saved = _save_changed(sw, rows) if save_changes else []
    get_com_member(sw, "CloseAllDocuments", bool(discard_unsaved_changes))
    remaining = list_open_document_rows(sw)
    if remaining:
        raise RuntimeError("Documents still open after CloseAllDocuments: "
                           f"{[row['path'] or row['title'] for row in remaining]}"
                           + (f"; already saved: {saved}" if saved else ""))
    return {
        "closed_count": len(rows),
        "closed_paths": [row["path"] for row in rows],
        "allowed_document_roots": roots,
        "discarded_paths": [] if save_changes else dirty,
        **({"saved_paths": saved} if save_changes else {}),
    }


def close_documents_by_paths(sw, paths, discard_unsaved_changes=False, save_changes=False):
    """
    只关闭列出的文档，其余打开的文档不动。

    拒绝条件（任何关闭之前）：列表为空、含相对路径或重复；任一列出的文档没有打开；
    列出的文档有未保存修改且 discard_unsaved_changes 与 save_changes 均为 False。关闭顺序：工程图、
    装配体、零件（被打开装配体引用的零件 CloseDoc 后仍会作为隐藏文档留在进程里）。
    会随之卸载的未列出文档若有未保存修改，同样在关闭之前拒绝，见 _unloaded_with。
    关闭后回读：列出的文档仍在进程中则 status=incomplete 并列出；其中被要求放弃修改的列在
    changes_in_memory 中，修改仍在内存里。某个文档关闭时出错不会中断：错误列在 errors 中。
    """
    requested = [str(path) for path in paths or [] if str(path).strip()]
    if not requested:
        raise ValueError("paths must list at least one absolute document path")
    if any(not os.path.isabs(path) for path in requested):
        raise ValueError("paths must be absolute document paths")
    keys = [os.path.normcase(os.path.abspath(path)) for path in requested]
    if len(set(keys)) != len(keys):
        raise ValueError("paths contain duplicates")
    rows = list_open_document_rows(sw)
    by_key = {os.path.normcase(os.path.abspath(row["path"])): row for row in rows if row["path"]}
    missing = [path for path, key in zip(requested, keys) if key not in by_key]
    if missing:
        raise ValueError(f"Documents are not open in this process: {missing}")
    targets = [by_key[key] for key in keys]
    dirty = [row["path"] for row in targets if row["needs_save"]]
    if dirty and not discard_unsaved_changes and not save_changes:
        raise ValueError("Listed documents have unsaved changes; save them first or pass save_changes=True or "
                         f"discard_unsaved_changes=True: {dirty}")
    saved, errors = [], []
    if save_changes:
        saved, rows = _save_before_closing(sw, rows, targets)
    elif not discard_unsaved_changes:
        unloaded = _unloaded_with(rows, targets)
        if unloaded:
            _refuse_unloading(unloaded)
    ordered = sorted(targets, key=_close_order)
    for row in ordered:
        try:
            get_com_member(sw, "CloseDoc", row["path"])
        except Exception as exc:
            errors.append(f"{row['path']}: {exc}")
    try:
        after = list_open_document_rows(sw)
    except Exception as exc:
        raise RuntimeError(f"The documents were sent to close, but the list of open documents could not be read ({exc}); "
                           f"saved: {saved}; close errors: {errors}") from exc
    remaining = {_path_key(row["path"]) for row in after if row["path"]}
    still_open = [row["path"] for row in ordered if _path_key(row["path"]) in remaining]
    lost = _lost(rows, after)
    unasked = bool(lost) and not discard_unsaved_changes
    in_memory, notes = _mark_changed([row for row in rows if row["path"] and _path_key(row["path"]) in keys], after)
    if in_memory:
        notes.insert(0, "changes_in_memory: another open document still uses these, so their changes were not discarded; they are marked "
                        "as unsaved, a later save that includes them writes the changes and closing the other document loses them")
    if unasked:
        notes.append(_LOST_NOTE)
    return {
        "status": "incomplete" if still_open else "warn" if unasked else "ok",
        "closed_paths": [row["path"] for row in ordered if row["path"] not in still_open],
        "still_open": still_open,
        "discarded_paths": lost,
        **({"changes_in_memory": in_memory} if in_memory else {}),
        **({"saved_paths": saved} if save_changes else {}),
        **({"errors": errors} if errors else {}),
        **({"warnings": notes} if notes else {}),
        "untouched_count": sum(not row["path"] or _path_key(row["path"]) not in keys for row in after),
    }


def _find_new_document(sw, preexisting_titles):
    """
    在新建文档后定位真正的新文档。

    只返回标题不在 preexisting_titles 中的文档。绝不回退到裸 ActiveDoc：
    当 NewDocument 失败或返回 None 时，ActiveDoc 可能是用户先前打开的另一个
    文档，把它当作新建结果会让后续所有特征静默画到错误的文档上。
    """
    try:
        documents = get_com_member(sw, "GetDocuments")
    except Exception:
        return None
    for document in documents or ():
        try:
            title = str(get_com_member(document, "GetTitle"))
        except Exception:
            continue
        if title and title not in preexisting_titles:
            return document
    return None


def new_document(sw, doc_type="part", template_path=None, *, max_documents=None):
    """
    创建新文档。

    参数:
        sw: SolidWorks 应用对象
        doc_type: "part" | "assembly" | "drawing"
        template_path: 模板路径，None 则自动查找

    返回:
        新建的 IModelDoc2 对象

    异常:
        RuntimeError: 无法创建文档。此前的实现会在 NewDocument 返回 None 时
            盲取 sw.ActiveDoc，可能把用户已打开的文档误判为新建结果；现在改为
            按文档标题差集定位，定位不到就显式报错。
    """
    doc_type, _ = normalize_doc_type(doc_type)
    if not template_path:
        template_path = find_template(sw, doc_type)
    else:
        template_path = _expand_path(template_path)

    preexisting_titles = snapshot_open_documents(sw, strict=True)
    budget = int(max_documents if max_documents is not None else os.environ.get("SW_MAX_DOCUMENTS", "8"))
    if budget < 1 or len(preexisting_titles) >= budget:
        raise SolidWorksConnectionError("SW_DOCUMENT_BUDGET", "new_document", f"打开文档数已达预算 {budget}；请保存并关闭本轮文档")

    model = sw.NewDocument(template_path, 0, 0, 0)
    if model is not None:
        # 正常路径：NewDocument 直接返回文档。仍需确认它确实是新文档，
        # 避免个别版本返回陈旧引用。
        try:
            if str(get_com_member(model, "GetTitle")) in preexisting_titles:
                model = None
        except Exception:
            pass

    if model is None:
        # 退化路径：NewDocument 返回 None 时，按标题差集轮询新文档。
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            model = _find_new_document(sw, preexisting_titles)
            if model is not None:
                break
            time.sleep(0.25)

    if model is None:
        raise RuntimeError(
            f"创建{DOC_TYPE_LABELS.get(doc_type, doc_type)}文档失败：SolidWorks 未返回新文档。"
            f"请确认模板可用（{template_path}）且未弹出模态对话框阻塞自动化。"
        )

    print(f"已创建新{DOC_TYPE_LABELS.get(doc_type, doc_type)}文档")
    return model


INTERCONNECT_PART_EXTS = (".ipt", ".catpart", ".prt", ".par", ".psm")
INTERCONNECT_ASSEMBLY_EXTS = (".iam", ".catproduct", ".asm")
SW_TOGGLE_ENABLE_3D_INTERCONNECT = 691  # swUserPreferenceToggle_e.swMultiCAD_Enable3DInterconnect


def interconnect_document_type(file_path):
    """@brief 返回 3D Interconnect 文档类型：6 零件、7 装配体，非此类文件返回 None。"""
    ext = os.path.splitext(str(file_path))[1].lower()
    if ext in INTERCONNECT_PART_EXTS:
        return 6
    if ext in INTERCONNECT_ASSEMBLY_EXTS:
        return 7
    return None


def open_document(sw, file_path, read_only=False, silent=False, raise_on_error=False, load_report=None):
    """
    打开已有文档。

    参数:
        sw: SolidWorks 应用对象
        file_path: 文件完整路径
        read_only: 是否以只读模式打开
        silent: 是否静默打开
        raise_on_error: 打开失败时是否抛出异常
        load_report: 可选字典；写入 errors、warnings（OpenDoc6 / LoadFile4 的代码，成功打开时也可能非零）与 reused

    返回:
        IModelDoc2 对象
    """
    file_path = _expand_path(file_path)
    if not os.path.exists(file_path):
        message = f"文件不存在: {file_path}"
        if raise_on_error:
            raise FileNotFoundError(message)
        print(message)
        return None

    # 装配体会把组件文档加载到当前会话；再次 OpenDoc6 可能返回
    # swFileWithSameTitleAlreadyOpen。复用同一路径对象也能保留文档所有权。
    try:
        existing_model = sw.GetOpenDocumentByName(file_path)
    except Exception:
        existing_model = None
    if existing_model is not None:
        print(f"已复用打开文档: {file_path}")
        if load_report is not None:
            load_report.update(errors=0, warnings=0, reused=True)
        return existing_model

    ext = os.path.splitext(file_path)[1].lower()
    foreign_exts = {".step", ".stp", ".igs", ".iges"}
    # 3D Interconnect 原生格式（Inventor、CATIA、Creo、Solid Edge）按 swDocIMPORTED_PART/ASSEMBLY 打开；
    # 按普通零件类型打开 .iam/.ipt 会得到 swFileRequiresRepairError。
    type_map = {".sldprt": 1, ".sldasm": 2, ".slddrw": 3}
    type_map.update(dict.fromkeys(INTERCONNECT_PART_EXTS, 6))
    type_map.update(dict.fromkeys(INTERCONNECT_ASSEMBLY_EXTS, 7))

    errors = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    warnings = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    options = 2 if read_only else 0  # swOpenDocOptions_ReadOnly = 2
    if silent:
        options |= 1  # swOpenDocOptions_Silent = 1

    if ext in foreign_exts:
        if read_only:
            print("提示: LoadFile4 导入外来 CAD 文件时不支持 read_only，已忽略该参数")
        if silent:
            print("提示: LoadFile4 导入外来 CAD 文件时不支持 OpenDoc6 silent 选项，已忽略该参数")
        ensure_default_templates(sw)
        import_data = sw.GetImportFileData(file_path)
        if import_data is None:
            message = f"获取导入数据失败: {file_path}"
            if raise_on_error:
                raise RuntimeError(message)
            print(message)
            return None
        # 非 DXF/DWG、非 Pro/E 外来文件应传 "r"，表示导入为新的 SolidWorks 文档；
        # 空字符串会在部分 SW2024 环境中弹出模板选择对话框并阻塞自动化。
        try:
            model = sw.LoadFile4(file_path, "r", import_data, errors)
        except TypeError:
            # SW2026 的 makepy 强类型代理会对 LoadFile4 的 [out] long
            # 再执行 int(VARIANT)，与 OpenDoc6 的已知问题相同。动态代理
            # 可以正确保留 by-ref 错误码，同时继续复用已取得的导入选项。
            ole_object = getattr(sw, "_oleobj_", None)
            if ole_object is None:
                raise
            dynamic_sw = win32com_client.dynamic.DumbDispatch(ole_object, "SldWorks.Application")
            model = dynamic_sw.LoadFile4(file_path, "r", import_data, errors)
        warnings.value = 0
    else:
        doc_type = type_map.get(ext, 1)
        try:
            model = sw.OpenDoc6(file_path, doc_type, options, "", errors, warnings)
        except TypeError:
            # SW2024 的 makepy 强类型代理可能对 [out] long 再做 int(VARIANT)，
            # 动态代理会把显式 by-ref VARIANT 正确传给原生 OpenDoc6。
            ole_object = getattr(sw, "_oleobj_", None)
            if ole_object is None:
                raise
            dynamic_sw = win32com_client.dynamic.DumbDispatch(ole_object, "SldWorks.Application")
            model = dynamic_sw.OpenDoc6(file_path, doc_type, options, "", errors, warnings)
        if isinstance(model, (tuple, list)):
            values = list(model)
            model = values[0] if values else None
            if len(values) > 1 and values[1] is not None:
                errors.value = int(values[1])
            if len(values) > 2 and values[2] is not None:
                warnings.value = int(values[2])
    if load_report is not None:
        load_report.update(errors=int(errors.value or 0), warnings=int(warnings.value or 0), reused=False)
    if model:
        print(f"已打开: {file_path}")
    else:
        message = f"打开失败, 错误码: {errors.value} ({classify_sw_file_load_errors(errors.value)}), 警告码: {warnings.value} ({classify_sw_file_load_warnings(warnings.value)})"
        if raise_on_error:
            raise SolidWorksDocumentOpenError(message, errors.value, warnings.value)
        print(message)
    return model


SW_SAVE_AS_OPTION_SILENT = 1
SW_SAVE_AS_OPTION_SAVE_REFERENCED = 4


def save_document(model, file_path=None, save_referenced=False):
    """
    保存文档。

    参数:
        model: IModelDoc2 对象
        file_path: 另存为路径，None 则保存到当前位置
        save_referenced: 是否同时保存本会话中被修改的引用文档（swSaveAsOptions_SaveReferenced）。
            默认的静默保存只写活动文档：装配体重组后，子装配体文件若不随之保存，
            移入其中的组件会在重新打开时丢失。

    返回:
        bool 成功/失败
    """
    errors = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    warnings = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    options = SW_SAVE_AS_OPTION_SILENT | (SW_SAVE_AS_OPTION_SAVE_REFERENCED if save_referenced else 0)

    if file_path:
        file_path = _expand_path(file_path)
        _ensure_parent_dir(file_path)
        success = model.Extension.SaveAs(
            file_path, 0, options, create_empty_dispatch_variant(), errors, warnings
        )
    else:
        success = model.Save3(options, errors, warnings)

    if success:
        print(f"保存成功: {file_path or get_com_member(model, 'GetPathName')}")
    else:
        print(f"保存失败, 错误码: {errors.value}, 警告码: {warnings.value}")
    return bool(success)


def mm(value):
    """毫米转米（SolidWorks API 单位）。"""
    return value / 1000.0


def deg(value):
    """角度转弧度。"""
    import math
    return value * math.pi / 180.0
