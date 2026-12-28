"""特征建立之后零件是否真的变了：对比前后实体的名称、总体积与总表面积。

SOLIDWORKS 2026 实测：
- 合并的凸台（拉伸、旋转）若完全落在已有材料之内，仍返回特征，不报错，但它没有任何面，实体的面数与体积不变；
- 没有面并不等于没有变化：切掉整个实体的切除同样没有面，但实体数量减少，因此必须同时比较实体；
- 合并的凸台会把它碰到的所有实体并成一个，新实体以该特征命名，原来的实体名称消失；
- 只碰到一个实体时，该实体同样改用特征的名称，因此名称消失不等于合并；多轮廓草图可以得到几个新实体；
- 实体随特征改名：必须在给特征改名之前读取实体名称；
- 每次建立特征都要执行这些读取，必须便宜：12 个实体逐个读面数与体积约 2 s（节点繁忙时），整个零件的
  GetMassProperties（含隐藏实体）约 0.01 s；为每个实体建立 win32com 包装比直接 Invoke 读名称慢约 5 倍。
"""
try:
    from .sw_connect import get_com_member, pythoncom
except ImportError:
    from sw_connect import get_com_member, pythoncom

SW_SOLID_BODY = 0
SAME_SIZE = 1e-9  # 体积与表面积的相对差；只在特征没有面、实体数相同时才用来判断。宁可漏报“未变”，不可误报


def _names(model):
    """@brief 全部实体的名称；直接 Invoke，不为每个实体建立 win32com 包装。"""
    raw = model._oleobj_
    call = pythoncom.DISPATCH_METHOD | pythoncom.DISPATCH_PROPERTYGET
    bodies = raw.Invoke(raw.GetIDsOfNames("GetBodies2"), 0, call, True, SW_SOLID_BODY, False) or ()
    name = bodies[0].GetIDsOfNames("Name") if bodies else None
    return [str(body.Invoke(name, 0, call, True)) for body in bodies]


def _size(model, names):
    """@brief 整个零件的 (体积 m³, 表面积 m²)；没有实体时为 (0, 0)。有实体却读不到时抛出异常：无从比较。"""
    if not names:
        return 0.0, 0.0
    values = get_com_member(model, "GetMassProperties")
    return float(values[3]), float(values[4])


def solid_state(model):
    """@brief 建立特征之前的实体状态；读不到时返回 None，此后不作任何判断。只读不到体积时 size 为 None：仍报告实体的变化。"""
    try:
        names = _names(model)
    except Exception:
        return None
    try:
        return {"names": names, "size": _size(model, names)}
    except Exception:
        return {"names": names, "size": None}


def feature_effect(model, feature, before, joins=True, separable=False):
    """
    @brief 特征建立之后的结果字段与提示；在给特征改名之前调用。
    @param before 建立特征之前的 solid_state。
    @param joins True 表示会与已有实体合并的凸台；切除与独立实体为 False。
    @param separable 调用的工具此时是否接受 merge=false，决定提示中是否给出这一办法。
    @return (fields, note)：fields 只含有变化的内容——solid_bodies（实体数变化）、merged_bodies（被并成一个的实体）、
        material_changed=False（零件未变）；note 为零件未变时的提示，否则为 None。
    """
    if before is None:
        return {}, None
    fields = {}
    try:
        names = _names(model)
        if len(names) != len(before["names"]):
            fields["solid_bodies"] = {"before": len(before["names"]), "after": len(names)}
        gone = [name for name in before["names"] if name not in names]
        if joins and len(gone) > 1 and len([name for name in names if name not in before["names"]]) == 1:
            fields["merged_bodies"] = gone
        if fields or before["size"] is None or int(get_com_member(feature, "GetFaceCount") or 0):
            return fields, None
        size = _size(model, names)
    except Exception:
        return fields, None
    if any(abs(new - old) > SAME_SIZE * max(new, old) for new, old in zip(size, before["size"])):
        return fields, None
    note = "the feature is in the tree but the part is unchanged"
    if joins:
        note += ": its volume lies entirely inside existing material"
    note += "; check the plane, the profile position and the direction"
    if separable:
        note += ", or use merge=false for a separate body"
    return {"material_changed": False}, note
