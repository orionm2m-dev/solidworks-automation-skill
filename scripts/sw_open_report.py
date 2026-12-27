"""打开文档后的如实报告：OpenDoc6 的错误码与警告码，以及装配体中找不到文件的组件。

OpenDoc6 在静默模式下即使缺少零件文件也会返回文档对象：缺失的组件被压缩，画面为空，包围盒为零。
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

WARNING_MISSING_EXTERNAL_REFERENCES = 1048576  # swFileLoadWarning_MissingExternalReferences
ERROR_FILE_NOT_FOUND = 2  # swFileNotFoundError：SOLIDWORKS 2026 缺少组件文件时仍返回文档并给出此代码
SUPPRESSED_STATES = (0, 4)  # swComponentSuppressed, swComponentInternalIdMismatch
COMPONENT_TIME_BUDGET_S = 5.0
LISTED = 20


def component_file_report(assembly, exists=os.path.isfile, clock=time.monotonic):
    """@brief 统计全部层级的组件：总数、已压缩数、文件不存在的组件。

    虚拟组件保存在装配体内部，刚导入的 STEP 组件只在内存中：两者都没有自己的文件，不算缺失。
    超过时限时 components_checked 小于 components。"""
    try:
        components = list(get_com_member(assembly, "GetComponents", False) or [])
    except Exception as exc:  # noqa: BLE001 - 文档已经打开，统计失败只能如实说明
        return {"components": None, "missing_files": 0, "error": f"{type(exc).__name__}: {exc}"}
    deadline, known = clock() + COMPONENT_TIME_BUDGET_S, {}
    checked = suppressed = 0
    missing, unread = [], 0
    for component in components:
        if checked and clock() > deadline:
            break
        checked += 1
        try:
            path = str(get_com_member(component, "GetPathName") or "")
            if int(get_com_member(component, "GetSuppression")) in SUPPRESSED_STATES:
                suppressed += 1
            key = ntpath.normcase(path)
            if key not in known:
                known[key] = not path or bool(exists(path))
            if (not known[key] and not bool(get_com_member(component, "IsVirtual"))
                    and get_com_member(component, "GetModelDoc2") is None):
                missing.append({"name": str(get_com_member(component, "Name2")), "path": path})
        except Exception:  # noqa: BLE001 - 单个组件读取失败不能中断报告
            unread += 1
    report = {"components": len(components), "suppressed": suppressed, "missing_files": len(missing)}
    if missing:
        report["missing"] = missing[:LISTED]
    if unread:
        report["unreadable"] = unread
    if checked < len(components):
        report["components_checked"] = checked
    return report


def summarize_open(load, components=None):
    """@brief 把加载代码和组件统计转成答案字段；返回 (字段, 提示列表)。提示非空时状态应为 warn。

    只读、需要重建等常见警告只报告名称，不改变状态。"""
    fields, notes = {}, []
    errors, warnings = int(load.get("errors") or 0), int(load.get("warnings") or 0)
    if warnings:
        fields["load_warnings"] = {"code": warnings, "names": classify_sw_file_load_warnings(warnings)}
    if errors:
        fields["load_errors"] = {"code": errors, "names": classify_sw_file_load_errors(errors)}
        if errors != ERROR_FILE_NOT_FOUND or not (components or {}).get("missing_files"):
            notes.append(f"SOLIDWORKS opened the document but reported: {fields['load_errors']['names']}")
    if components and components.get("unreadable"):
        notes.append(f"{components['unreadable']} component(s) could not be read, their files are not checked")
    if warnings & WARNING_MISSING_EXTERNAL_REFERENCES:
        notes.append("SOLIDWORKS reports missing external references")
    if components is not None:
        fields["components"] = components
        if components.get("error"):
            notes.append(f"the components could not be read, missing files are not checked: {components['error']}")
        if components["missing_files"]:
            names = ", ".join(item["name"] for item in components["missing"][:5])
            notes.append(f"{components['missing_files']} of {components['components']} components have no file on this PC "
                         f"({names}): they are not shown and not measured; upload the files next to the assembly and open it again")
    return fields, notes
