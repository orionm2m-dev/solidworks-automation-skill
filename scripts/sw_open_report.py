"""打开文档后的如实报告：OpenDoc6 的错误码与警告码，以及装配体中丢失文件的组件。

SOLIDWORKS 2026 实测：
- 缺少组件文件时（包括子装配体内部）OpenDoc6 仍返回文档，错误码为 2，该组件被压缩：画面与包围盒中都没有它；
- 用户主动压缩的组件不产生错误码，即使其文件不存在；移动装配体后它仍保留旧路径。两种组件的各项属性相同，只能靠错误码 2 区分；
- 有缺失的子装配体已在内存中时，打开其上级装配体不产生错误码：因此要记住本进程中丢失过的文件；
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
CLOSE_AND_REOPEN = ("close every open assembly that contains them with solidworks_close_documents (paths, "
                    "discard_unsaved_changes=true: SOLIDWORKS marks such assemblies as changed by itself) and open it again")

# 进程 -> {文档路径（规范化）: [错误码, 警告码, 丢失文件的规范化路径集合]}，由本服务真正加载文档时写入。
# 文档仍打开时 OpenDoc6 不会重新加载，也不再给出这些代码，只能沿用当时的结果。
_loaded = {}


def _names(items):
    names = [item["name"] for item in items]
    return ", ".join(names[:5]) + (", ..." if len(names) > 5 else "")


def forget_closed(process_id, is_open):
    """@brief 丢弃已关闭文档的记录：它们可能随后被别的操作重新加载，旧结果不再有效。每次打开之前和关闭之后调用。"""
    records = _loaded.get(process_id, {})
    for key in list(records):
        try:
            still_open = is_open(key)
        except Exception:  # noqa: BLE001 - 无法确认时按“未知”处理，不沿用旧结果
            still_open = False
        if not still_open:
            del records[key]


def component_file_report(assembly, files_lost, lost_before=frozenset(), exists=os.path.isfile, clock=time.monotonic):
    """@brief 统计全部层级的组件：总数与已压缩数，以及没有文件的组件。

    @param files_lost 加载时是否返回错误码 2；None 表示不知道（文档不是由本服务加载的）。
        False 时已压缩的组件是用户主动压缩的，除非其文件在 lost_before 中。
    @param lost_before 本进程中加载时丢失过的文件；已补上但组件仍被压缩的列入 not_loaded。
    超过时限时 components_checked 小于 components。
    @return (报告, 仍被压缩的丢失文件, 已重新加载的文件)。"""
    try:
        components = list(get_com_member(assembly, "GetComponents", False) or [])
        folder = ntpath.dirname(str(get_com_member(assembly, "GetPathName") or ""))
    except Exception as exc:  # noqa: BLE001 - 文档已经打开，统计失败只能如实说明
        return {"components": None, "error": f"{type(exc).__name__}: {exc}"}, set(), set()
    deadline, known = clock() + COMPONENT_TIME_BUDGET_S, {}
    checked = suppressed = unread = 0
    missing, unexplained, not_loaded, lost, resolved = [], [], [], set(), set()
    for component in components:
        if checked and clock() > deadline:
            break
        checked += 1
        try:
            is_suppressed = int(get_com_member(component, "GetSuppression")) == SW_COMPONENT_SUPPRESSED
            suppressed += is_suppressed
            if not lost_before and (files_lost is False or not is_suppressed):
                continue
            path = str(get_com_member(component, "GetPathName") or "")
            key = ntpath.normcase(path)
            if not is_suppressed:
                resolved.add(key)
                continue
            if files_lost is False and key not in lost_before:
                continue
            if key not in known:
                # SOLIDWORKS 也会在装配体所在文件夹中查找；那里有同名文件的组件不是丢失的
                known[key] = not path or bool(exists(path)) or bool(exists(ntpath.join(folder, ntpath.basename(path))))
            item = {"name": str(get_com_member(component, "Name2")), "path": path}
            if not known[key] and not files_lost and key not in lost_before:
                unexplained.append(item)
            elif not known[key]:
                missing.append(item)
                lost.add(key)
            elif key in lost_before:
                not_loaded.append(item)
                lost.add(key)
        except Exception:  # noqa: BLE001 - 单个组件读取失败不能中断报告
            unread += 1
    report = {"components": len(components), "suppressed": suppressed,
              "missing_files": None if files_lost is None and not missing else len(missing)}
    for name, items in (("missing", missing), ("not_loaded", not_loaded), ("suppressed_without_file", unexplained)):
        if items:
            report[name] = items[:LISTED]
            report[name + "_count"] = len(items)
    if unread:
        report["unreadable"] = unread
    if checked < len(components):
        report["components_checked"] = checked
    return report, lost, resolved - lost


def _component_notes(report, files_lost, lost_before):
    notes, total = [], report["components"]
    if report.get("error"):
        notes.append(f"the components could not be read, missing files are not checked: {report['error']}")
    if report.get("missing"):
        notes.append(f"{report['missing_count']} of {total} components were not loaded, their files are not on this PC "
                     f"({_names(report['missing'])}): they are not shown and not measured; upload the files next to the assembly, "
                     f"{CLOSE_AND_REOPEN}")
    if report.get("not_loaded"):
        notes.append(f"{report['not_loaded_count']} component(s) whose files were missing are still not loaded although the files "
                     f"are here now ({_names(report['not_loaded'])}): an open document is not reloaded; save your own changes, "
                     f"if any, then {CLOSE_AND_REOPEN}")
    if report.get("suppressed_without_file"):
        notes.append(f"the assembly was loaded by something else, so it is unknown whether files were missing: "
                     f"{report['suppressed_without_file_count']} suppressed component(s) have no file on this PC "
                     f"({_names(report['suppressed_without_file'])}); if they were not suppressed on purpose, upload the files, "
                     f"save your own changes, if any, then {CLOSE_AND_REOPEN}")
    if report.get("unreadable"):
        notes.append(f"{report['unreadable']} component(s) could not be read")
    if "components_checked" in report and (files_lost is not False or lost_before):
        notes.append(f"only {report['components_checked']} of {total} components were checked within "
                     f"{COMPONENT_TIME_BUDGET_S:g} s, more of them may be missing")
    return notes


def report_open(model, path, doc_type, load, process_id=None, exists=os.path.isfile, clock=time.monotonic):
    """@brief 生成 solidworks_open_document 的附加字段与提示；返回 (字段, 提示列表)。提示非空时状态应为 warn。

    只读、需要重建等常见警告以及主动压缩的组件只报告，不改变状态。"""
    fields, notes = {}, []
    records, key = _loaded.setdefault(process_id, {}), ntpath.normcase(str(path or ""))
    if load.get("reused"):
        fields["already_open"] = True
        record = records.get(key)
    else:
        record = [int(load.get("errors") or 0), int(load.get("warnings") or 0), set()]
        if key:
            records[key] = record
    explained = False
    if doc_type == SW_DOC_ASSEMBLY:
        files_lost = None if record is None else bool(record[0] & ERROR_FILE_NOT_FOUND)
        lost_before = frozenset().union(*(other[2] for other in records.values()))
        report, lost, loaded_again = component_file_report(model, files_lost, lost_before, exists, clock)
        fields["components"] = report
        notes += _component_notes(report, files_lost, lost_before)
        if record is not None:
            explained = bool(record[2] or lost)
            record[2] |= lost
        for other in records.values():
            if other[2] & loaded_again:
                other[2] -= loaded_again
                if not other[2]:
                    other[0] &= ~ERROR_FILE_NOT_FOUND  # 丢失的组件都已重新加载
    errors, warnings = (record[0], record[1]) if record is not None else (0, 0)
    if warnings:
        fields["load_warnings"] = {"code": warnings, "names": classify_sw_file_load_warnings(warnings)}
    if errors:
        fields["load_errors"] = {"code": errors, "names": classify_sw_file_load_errors(errors)}
        if errors != ERROR_FILE_NOT_FOUND or not explained:
            notes.insert(0, f"SOLIDWORKS opened the document but reported: {fields['load_errors']['names']}")
    if warnings & WARNING_MISSING_EXTERNAL_REFERENCES:
        notes.append("SOLIDWORKS reports missing external references")
    return fields, notes
