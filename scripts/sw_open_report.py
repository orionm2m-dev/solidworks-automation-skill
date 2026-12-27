"""打开文档后的如实报告：OpenDoc6 的错误码与警告码，以及装配体中丢失文件的组件。

SOLIDWORKS 2026 实测：
- 缺少组件文件时（包括子装配体内部）OpenDoc6 仍返回文档，错误码为 2，该组件被压缩：画面与包围盒中都没有它；
- 用户主动压缩的组件不产生错误码，即使其文件不存在；移动装配体后它仍保留旧路径。因此只有错误码 2 才说明文件丢失；
- 补上文件后，已打开的文档不会重新加载组件，必须先关闭再打开。
"""
import ntpath
import os
import time

try:
    from .sw_connect import get_com_member
    from .sw_file_load import classify_sw_file_load_errors, classify_sw_file_load_warnings
except ImportError:
    from sw_connect import get_com_member
    from sw_file_load import classify_sw_file_load_errors, classify_sw_file_load_warnings

ERROR_FILE_NOT_FOUND = 2  # swFileNotFoundError
WARNING_MISSING_EXTERNAL_REFERENCES = 1048576  # swFileLoadWarning_MissingExternalReferences
SW_DOC_ASSEMBLY = 2
SW_COMPONENT_SUPPRESSED = 0  # 1 与 4 为轻化，5 为内部 ID 不匹配
COMPONENT_TIME_BUDGET_S = 5.0
LISTED = 20
# 缺少文件时打开的装配体会被标记为已修改，不带 discard_unsaved_changes 的关闭会被拒绝
CLOSE_AND_REOPEN = ("close the assembly with solidworks_close_documents (paths, discard_unsaved_changes=true: SOLIDWORKS marks it as "
                    "changed by itself) and open it again")

# 装配体路径 -> 上次真正加载时丢失文件的组件名；文档仍打开时用来说明它没有被重新加载。
_lost_at_load = {}


def _names(names):
    return ", ".join(names[:5]) + (", ..." if len(names) > 5 else "")


def component_file_report(assembly, files_lost=False, lost_before=(), exists=os.path.isfile, clock=time.monotonic):
    """@brief 统计全部层级的组件：总数与已压缩数；files_lost 时列出丢失文件的组件。

    @param files_lost 本次加载返回了错误码 2。
    @param lost_before 文档已打开时：先前加载丢失的组件名；仍被压缩的列入 not_loaded。
    超过时限时 components_checked 小于 components。
    @return (报告, 丢失文件的组件名, 仍未加载的组件名)。"""
    try:
        components = list(get_com_member(assembly, "GetComponents", False) or [])
        folder = ntpath.dirname(str(get_com_member(assembly, "GetPathName") or ""))
    except Exception as exc:  # noqa: BLE001 - 文档已经打开，统计失败只能如实说明
        return {"components": None, "error": f"{type(exc).__name__}: {exc}"}, [], []
    deadline, known = clock() + COMPONENT_TIME_BUDGET_S, {}
    checked = suppressed = unread = 0
    missing, not_loaded = [], []
    for component in components:
        if checked and clock() > deadline:
            break
        checked += 1
        try:
            if int(get_com_member(component, "GetSuppression")) != SW_COMPONENT_SUPPRESSED:
                continue
            suppressed += 1
            if not files_lost and not lost_before:
                continue
            name = str(get_com_member(component, "Name2"))
            if name in lost_before:
                not_loaded.append(name)
            if files_lost:
                path = str(get_com_member(component, "GetPathName") or "")
                key = ntpath.normcase(path)
                if key not in known:
                    # SOLIDWORKS 也会在装配体所在文件夹中查找；那里有同名文件的组件不是丢失的
                    known[key] = not path or bool(exists(path)) or bool(exists(ntpath.join(folder, ntpath.basename(path))))
                if not known[key]:
                    missing.append({"name": name, "path": path})
        except Exception:  # noqa: BLE001 - 单个组件读取失败不能中断报告
            unread += 1
    report = {"components": len(components), "suppressed": suppressed, "missing_files": len(missing)}
    if missing:
        report["missing"] = missing[:LISTED]
    if not_loaded:
        report["not_loaded"] = not_loaded[:LISTED]
    if unread:
        report["unreadable"] = unread
    if checked < len(components):
        report["components_checked"] = checked
    return report, [item["name"] for item in missing], not_loaded


def report_open(model, path, doc_type, load, exists=os.path.isfile, clock=time.monotonic):
    """@brief 生成 solidworks_open_document 的附加字段与提示；返回 (字段, 提示列表)。提示非空时状态应为 warn。

    只读、需要重建等常见警告以及主动压缩的组件只报告，不改变状态。"""
    fields, notes = {}, []
    errors, warnings, reused = int(load.get("errors") or 0), int(load.get("warnings") or 0), bool(load.get("reused"))
    if reused:
        fields["already_open"] = True
    if warnings:
        fields["load_warnings"] = {"code": warnings, "names": classify_sw_file_load_warnings(warnings)}
    if errors:
        fields["load_errors"] = {"code": errors, "names": classify_sw_file_load_errors(errors)}
    key, missing = ntpath.normcase(str(path or "")), []
    if doc_type == SW_DOC_ASSEMBLY:
        files_lost = bool(errors & ERROR_FILE_NOT_FOUND)
        lost_before = frozenset(_lost_at_load.get(key, ())) if reused else frozenset()
        report, missing, not_loaded = component_file_report(model, files_lost, lost_before, exists, clock)
        fields["components"] = report
        if report.get("error"):
            notes.append(f"the components could not be read, missing files are not checked: {report['error']}")
        if missing:
            notes.append(f"{len(missing)} of {report['components']} components were not loaded, their files are not on this PC "
                         f"({_names(missing)}): they are not shown and not measured; upload the files next to the assembly, "
                         f"{CLOSE_AND_REOPEN}")
        if not_loaded:
            notes.append(f"the assembly was already open and was not reloaded: {len(not_loaded)} component(s) whose files were "
                         f"missing when it was opened are still not loaded ({_names(not_loaded)}); save your own changes, if any, then {CLOSE_AND_REOPEN}")
        if report.get("unreadable"):
            notes.append(f"{report['unreadable']} component(s) could not be read")
        if "components_checked" in report and (files_lost or lost_before):
            notes.append(f"only {report['components_checked']} of {report['components']} components were checked within "
                         f"{COMPONENT_TIME_BUDGET_S:g} s, more of them may be missing")
        if not reused:
            _lost_at_load.pop(key, None)
            if missing:
                _lost_at_load[key] = missing
    if errors and not (errors == ERROR_FILE_NOT_FOUND and missing):
        notes.insert(0, f"SOLIDWORKS opened the document but reported: {fields['load_errors']['names']}")
    if warnings & WARNING_MISSING_EXTERNAL_REFERENCES:
        notes.append("SOLIDWORKS reports missing external references")
    return fields, notes
