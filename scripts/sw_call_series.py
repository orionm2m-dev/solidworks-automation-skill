"""一次工具调用内的连续 API 调用：ISldWorks.CommandInProgress 的置位与撤销。

SOLIDWORKS 2026 实测：进程外调用在不置位时每次约 7–10 ms，置位后约 1.5–2 ms；三个草图加拉伸由 6.0 s 降到 3.5 s。
环境变量 SOLIDWORKS_MCP_CALL_SERIES=0 可关闭。

- 撤销是一次同步 COM 写入：启动可能超时的子进程之前必须先 pause()。子进程被终止后 SOLIDWORKS 仍可能在执行它的最后一次
  调用，此时再写就会一直等待，超时结果无法返回；
- 属性在 SOLIDWORKS 内部是计数器（实测）：写几次 True 就要写几次 False，多写的 False 无影响。因此一直写到读回 False：
  中途被终止的客户端留下的计数也由此清除，不需要恢复旧值；
- 用户打开菜单或对话框时 SOLIDWORKS 会拒绝调用，因此稍后重试；仍被拒绝时由 finish() 报告，下一次工具调用结束时会撤销。
"""
import os
import time

REJECTED = {-2147418111, -2147417846}  # RPC_E_CALL_REJECTED、RPC_E_SERVERCALL_RETRYLATER
RETRIES, RETRY_SECONDS = 10, 0.1
MAX_NESTING = 50

_active = {}  # PID → 已置位的 SldWorks
_left = []  # 未能撤销的 PID；不再重试，由 finish() 报告
_paused = False


def begin(process_id, sw):
    """@brief 置位；同一调用内重复连接同一进程时不再写入，pause() 之后直到 finish() 也不再写入。"""
    if _paused or process_id in _active or os.environ.get("SOLIDWORKS_MCP_CALL_SERIES", "1").strip() == "0":
        return
    _active[process_id] = sw  # 先登记：即使置位途中出错，结束时也会撤销
    try:
        sw.CommandInProgress = True
    except Exception:
        pass  # 仅影响速度


def _clear(sw):
    """@return 仍置位（SOLIDWORKS 拒绝调用）时为 False；进程已退出不算。"""
    for attempt in range(RETRIES):
        try:
            for _ in range(MAX_NESTING):
                sw.CommandInProgress = False
                if not sw.CommandInProgress:
                    return True
            return False
        except Exception as exc:
            if not {getattr(exc, "hresult", None), *exc.args[:1]} & REJECTED:
                return True
            if attempt + 1 < RETRIES:
                time.sleep(RETRY_SECONDS)
    return False


def pause():
    """@brief 撤销，且本次工具调用不再置位：启动子进程、退出 SOLIDWORKS、使用加载项界面之前调用。"""
    global _paused
    _paused = True
    while _active:
        process_id, sw = _active.popitem()
        if not _clear(sw):
            _left.append(process_id)


def finish():
    """@brief 工具调用结束。 @return 仍置位的进程号。"""
    global _paused
    pause()
    left = _left[:]
    _left.clear()
    _paused = False
    return left
