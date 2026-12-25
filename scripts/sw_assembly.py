"""
SolidWorks 装配体操作工具。

本模块优先封装装配体中最容易踩坑的 COM 流程：组件解析、装配体上下文实体映射、
真实 Mate 创建、运动型装配验证。SolidWorks API 使用米作为长度单位。
"""
import math
import os
import re

try:
    from .sw_preflight import import_com_dependencies
    from .sw_connect import connect_solidworks, open_document, safe_get_com_member, get_com_member
except ImportError:
    from sw_preflight import import_com_dependencies
    from sw_connect import connect_solidworks, open_document, safe_get_com_member, get_com_member

pythoncom, _win32com, VARIANT = import_com_dependencies()


SW_MATE_COINCIDENT = 0
SW_MATE_CONCENTRIC = 1
SW_MATE_PARALLEL = 3
SW_MATE_DISTANCE = 5
SW_MATE_GEAR = 10
SW_ADD_MATE_ERROR_UNKNOWN = 0
SW_ADD_MATE_ERROR_NO_ERROR = 1
SW_COMPONENT_SUPPRESSED = 0
SW_COMPONENT_LIGHTWEIGHT = 1
SW_COMPONENT_FULLY_RESOLVED = 2
SW_COMPONENT_RESOLVED = 3
SW_SOLID_BODY = 0
PLANE_NAME_ALIASES = {
    "Front Plane": ["Front Plane", "前视基准面"],
    "Top Plane": ["Top Plane", "上视基准面"],
    "Right Plane": ["Right Plane", "右视基准面"],
    "前视基准面": ["前视基准面", "Front Plane"],
    "上视基准面": ["上视基准面", "Top Plane"],
    "右视基准面": ["右视基准面", "Right Plane"],
}


def _empty_callout():
    """创建兼容 SelectByID2 的空 Callout 参数。"""
    return VARIANT(pythoncom.VT_DISPATCH, None)


def _select_by_id(extension, entity_name, entity_type, append=False, mark=0):
    """
    统一封装 SelectByID2，避免 None 在部分 SolidWorks 版本中触发类型不匹配。

    参数:
        extension: ModelDocExtension 对象
        entity_name: 实体名称
        entity_type: 实体类型字符串
        append: 是否追加选择
        mark: 选择标记

    返回:
        bool
    """
    return extension.SelectByID2(
        entity_name, entity_type, 0, 0, 0, append, mark, _empty_callout(), 0
    )


def _as_alias_list(aliases):
    """将字符串或序列统一成非空名称列表。"""
    if isinstance(aliases, str):
        return [aliases]
    names = [str(item) for item in aliases if str(item)]
    if not names:
        raise ValueError("aliases 不能为空")
    return names


def _active_solidworks_app():
    """获取当前应用；存在进程绑定时只连接该目标，不回退到默认实例。"""
    if "SOLIDWORKS_MCP_PROCESS_ID" in os.environ or os.environ.get("SOLIDWORKS_MCP_SHARED_CLIENT"):
        # 失败必须传递给调用方，不能让添加组件流程使用另一应用。
        return connect_solidworks(visible=False)[0]
    try:
        return _win32com.GetActiveObject("SldWorks.Application")
    except Exception:
        return None


def _activate_model_document(sw, model):
    """激活给定文档，兼容 ActivateDoc3 的 by-ref error 参数。"""
    if sw is None or model is None:
        return False
    title = safe_get_com_member(model, "GetTitle")
    if not title:
        return False
    errors = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    try:
        return sw.ActivateDoc3(title, False, 0, errors) is not None
    except Exception:
        try:
            sw.ActivateDoc2(title, False, errors)
            return True
        except Exception:
            return False


def _add_component5(asm_model, component_path, config_name, x, y, z):
    """调用 AddComponent5 的 SW2024 兼容签名。"""
    add_component5 = getattr(asm_model, "AddComponent5", None)
    if not add_component5:
        return None
    return add_component5(
        component_path,
        0,              # swAddComponentConfigOptions_e: 使用指定/默认配置
        "",
        False,
        config_name or "",
        float(x),
        float(y),
        float(z),
    )


def _add_component4(asm_model, component_path, config_name, x, y, z):
    """调用 AddComponent4。"""
    return asm_model.AddComponent4(
        component_path,
        config_name or "",
        float(x),
        float(y),
        float(z),
    )


def add_component(asm_model, part_path, x=0, y=0, z=0, config_name="", sw=None, insertion_point="bbox_center"):
    """
    向装配体添加零部件

    参数:
        asm_model: IAssemblyDoc (装配体文档)
        part_path: 零件/子装配体文件路径
        x, y, z: 放置位置（米）
        config_name: 配置名称，空字符串使用默认配置
        sw: 可选 SolidWorks 应用对象；用于 AddComponent 失败后自动打开零件并切回装配体。
        insertion_point: "bbox_center"（AddComponent 原生语义：x/y/z 是组件包围盒中心）或
            "origin"（插入后平移，使组件原点正好落在 x/y/z，姿态不变）。

    返回:
        IComponent2 对象
    """
    component_path = os.path.abspath(os.path.expandvars(os.path.expanduser(str(part_path))))
    if not os.path.exists(component_path):
        raise FileNotFoundError(f"组件文件不存在: {component_path}")

    component = None
    errors = []

    try:
        # SW2024 中文版 + pywin32 下 AddComponent4 可能返回 None；
        # AddComponent5 的 8 参数签名更稳定。
        component = _add_component5(asm_model, component_path, config_name, x, y, z)
    except Exception as exc:
        errors.append(f"AddComponent5: {exc}")

    if component is None:
        try:
            component = _add_component4(asm_model, component_path, config_name, x, y, z)
        except Exception as exc:
            errors.append(f"AddComponent4: {exc}")

    if component is None:
        sw = sw or _active_solidworks_app()
        if sw is not None:
            try:
                opened = open_document(sw, component_path, read_only=False, silent=True)
                if opened is None:
                    errors.append("OpenDoc6: 返回 None")
                elif _activate_model_document(sw, asm_model):
                    component = _add_component5(
                        asm_model,
                        component_path,
                        config_name,
                        x,
                        y,
                        z,
                    )
                    if component is None:
                        errors.append("open_then_AddComponent5: 返回 None")
                else:
                    errors.append("ActivateDoc: 无法重新激活装配体")
            except Exception as exc:
                errors.append(f"open_then_AddComponent5: {exc}")
        else:
            errors.append("GetActiveObject(SldWorks.Application): 返回 None")

    if component and insertion_point == "origin":
        place_component_origin(component, x, y, z, sw=sw)
    elif insertion_point not in ("origin", "bbox_center"):
        raise ValueError(f"insertion_point 无效: {insertion_point}")

    if component:
        print(f"已添加组件: {component_path}")
    else:
        detail = "；".join(errors) if errors else "AddComponent5/AddComponent4 均返回 None"
        print(f"添加组件失败: {component_path} ({detail})")
    return component


def place_component_origin(component, x, y, z, sw=None, tolerance=1e-9):
    """
    @brief 平移组件，使其原点落在装配体坐标 (x, y, z)（米），旋转与比例不变。
    @details AddComponent4/5 的 x/y/z 是组件包围盒中心，不是组件原点。
    @return dict：moved、origin_before_mm、origin_mm、method。
    """
    transform = component.Transform2
    if transform is None:
        raise RuntimeError("组件没有可用 Transform2")
    data = [float(v) for v in transform.ArrayData]
    if len(data) < 13:
        raise RuntimeError(f"Transform2.ArrayData 长度异常: {len(data)}")
    data = (data + [0.0] * 16)[:16]
    target = [float(x), float(y), float(z)]
    before = data[9:12]
    result = {"moved": False, "origin_before_mm": [round(v * 1000.0, 6) for v in before],
              "origin_mm": [round(v * 1000.0, 6) for v in target], "method": None}
    if max(abs(a - b) for a, b in zip(before, target)) <= tolerance:
        return result
    data[9:12] = target
    applied = apply_component_rigid_transform(component, tuple(data), sw=sw)
    result.update(moved=True, method=applied["method"],
                  origin_mm=[round(v * 1000.0, 6) for v in applied["array_data"][9:12]])
    return result


def _same_document(doc, path, title):
    if doc is None:
        return False
    doc_path = str(safe_get_com_member(doc, "GetPathName") or "")
    if path:
        return os.path.normcase(os.path.abspath(doc_path)) == os.path.normcase(os.path.abspath(path)) if doc_path else False
    return str(safe_get_com_member(doc, "GetTitle") or "") == title


def ensure_active_document(sw, model):
    """
    @brief 插入组件、打开零件等操作后，让 model 重新成为活动文档并回读核对。
    @details 按文件名 ActivateDoc3（标题可能带配置/图纸后缀）；早绑定要整数，晚绑定要 by-ref VARIANT。
    @return dict：reactivated 表示是否切换过。
    @raise RuntimeError 切换后活动文档仍不是 model。
    """
    path = str(safe_get_com_member(model, "GetPathName") or "")
    title = str(safe_get_com_member(model, "GetTitle") or "")
    if _same_document(safe_get_com_member(sw, "ActiveDoc"), path, title):
        return {"reactivated": False}
    name = os.path.basename(path) if path else title
    try:
        sw.ActivateDoc3(name, False, 0, VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0))
    except TypeError:
        sw.ActivateDoc3(name, False, 0, 0)
    active = safe_get_com_member(sw, "ActiveDoc")
    if not _same_document(active, path, title):
        other = str(safe_get_com_member(active, "GetPathName") or safe_get_com_member(active, "GetTitle") or "") if active is not None else None
        raise RuntimeError(f"无法把 {name} 重新设为活动文档；当前活动文档: {other}")
    return {"reactivated": True}


def resolve_component(component, state=SW_COMPONENT_FULLY_RESOLVED):
    """
    @brief 将组件解析为 Resolved/FullyResolved 状态。
    @param component IComponent2 对象。
    @param state swComponentSuppressionState_e，默认 2=swComponentFullyResolved。
    @return SetSuppression2 的返回值；若主状态失败会尝试 3=swComponentResolved。
    """
    if component is None:
        raise ValueError("component 不能为空")
    try:
        return component.SetSuppression2(state)
    except Exception:
        if state != SW_COMPONENT_RESOLVED:
            return component.SetSuppression2(SW_COMPONENT_RESOLVED)
        raise


def get_component_model(component, resolve=True, raise_on_error=True):
    """
    @brief 获取组件引用的零件/子装配文档。
    @param component IComponent2 对象。
    @param resolve 是否先解析组件；轻化或压缩组件常导致 GetModelDoc2 返回 None。
    @param raise_on_error 失败时是否抛异常。
    @return IModelDoc2；失败且 raise_on_error=False 时返回 None。
    """
    if component is None:
        if raise_on_error:
            raise ValueError("component 不能为空")
        return None
    if resolve:
        resolve_component(component)
    model = safe_get_com_member(component, "GetModelDoc2")
    if model is None and raise_on_error:
        name = safe_get_com_member(component, "Name2")
        raise RuntimeError(f"组件未解析或未加载，无法读取零件文档: {name}")
    return model


def get_component_feature(component, aliases, resolve=True):
    """
    @brief 按一组候选名称查找组件内部特征。
    @param component IComponent2 对象。
    @param aliases 特征候选名，例如 ["前视基准面", "Front Plane"]。
    @param resolve 是否先解析组件。
    @return IFeature 对象。
    """
    model = get_component_model(component, resolve=resolve)
    names = []
    for alias in _as_alias_list(aliases):
        for candidate in PLANE_NAME_ALIASES.get(alias, [alias]):
            if candidate not in names:
                names.append(candidate)
    for name in names:
        feature = safe_get_com_member(model, "FeatureByName", name)
        if feature:
            return feature
    comp_name = safe_get_com_member(component, "Name2")
    raise RuntimeError(f"组件 {comp_name} 缺少特征: {names}")


def get_assembly_entity(component, feature_or_face):
    """
    @brief 将零件文档内对象映射到当前组件实例的装配体上下文。
    @param component IComponent2 对象。
    @param feature_or_face 零件内的 IFeature、IFace2、ISketchSegment 等对象。
    @return 装配体上下文对象，可用于 Select2 后创建 Mate。
    """
    entity = component.GetCorresponding(feature_or_face)
    if entity is None:
        comp_name = safe_get_com_member(component, "Name2")
        raise RuntimeError(f"无法映射装配体上下文实体: {comp_name}")
    return entity


def get_component_feature_entity(component, aliases, resolve=True):
    """
    @brief 查找组件内部特征并映射为装配体上下文实体。
    @param component IComponent2 对象。
    @param aliases 特征候选名。
    @param resolve 是否先解析组件。
    @return 装配体上下文实体。
    """
    feature = get_component_feature(component, aliases, resolve=resolve)
    return get_assembly_entity(component, feature)


def find_largest_cylinder_face(component, min_radius=0.0, max_radius=None, resolve=True):
    """
    @brief 查找组件中指定半径范围内面积最大的圆柱面。
    @param component IComponent2 对象。
    @param min_radius 最小半径，单位米。
    @param max_radius 最大半径，单位米；None 表示不限制。
    @param resolve 是否先解析组件。
    @return 装配体上下文中的 IFace2 圆柱面。
    """
    part = get_component_model(component, resolve=resolve)
    max_radius = float("inf") if max_radius is None else float(max_radius)
    best_face = None
    best_area = -1.0
    bodies = safe_get_com_member(part, "GetBodies2", SW_SOLID_BODY, False) or []
    for body in bodies:
        faces = safe_get_com_member(body, "GetFaces") or []
        for face in faces:
            surface = safe_get_com_member(face, "GetSurface")
            if not surface:
                continue
            try:
                if not safe_get_com_member(surface, "IsCylinder"):
                    continue
                params = safe_get_com_member(surface, "CylinderParams")
                radius = float(params[6])
                if radius < min_radius or radius > max_radius:
                    continue
                area = float(safe_get_com_member(face, "GetArea"))
                if area > best_area:
                    best_area = area
                    best_face = face
            except Exception:
                continue

    if best_face is None:
        comp_name = safe_get_com_member(component, "Name2")
        raise RuntimeError(
            f"未找到圆柱面: {comp_name}, radius=[{min_radius}, {max_radius}]"
        )
    return get_assembly_entity(component, best_face)


def select_entities_for_mate(model, entity1, entity2, mark=1):
    """
    @brief 选择两个装配体上下文实体并校验选择集数量。
    @param model IModelDoc2/IAssemblyDoc 对象。
    @param entity1 第一个 Mate 实体。
    @param entity2 第二个 Mate 实体。
    @param mark SolidWorks 选择标记，普通 Mate 通常为 1。
    @return True。
    """
    model.ClearSelection2(True)
    if not entity1.Select2(False, mark):
        raise RuntimeError("选择第一个 Mate 实体失败")
    if not entity2.Select2(True, mark):
        raise RuntimeError("选择第二个 Mate 实体失败")
    selected_count = model.SelectionManager.GetSelectedObjectCount2(-1)
    if selected_count != 2:
        model.ClearSelection2(True)
        raise RuntimeError(f"Mate 选择数量错误: selected={selected_count}, expected=2")
    return True


def add_mate5_checked(
    asm_model,
    mate_type,
    align=0,
    flip=False,
    distance=0.0,
    distance_upper=None,
    distance_lower=None,
    gear_num=0.0,
    gear_den=0.0,
    angle=0.0,
    angle_upper=None,
    angle_lower=None,
    for_positioning_only=False,
    lock_rotation=False,
    width_mate_option=0,
    name=None,
    clear_selection=True,
):
    """
    @brief 用 SolidWorks 2015+ 的 15 参数 AddMate5 创建 Mate，并检查错误码。
    @param asm_model IAssemblyDoc/IModelDoc2 装配体对象。
    @param mate_type swMateType_e 枚举值。
    @param gear_num 齿轮比分子，仅 Gear Mate 使用。
    @param gear_den 齿轮比分母，仅 Gear Mate 使用。
    @param lock_rotation 同心 Mate 是否锁定旋转；运动模型默认应为 False。
    @param name 可选 Mate 名称。
    @return Mate2 对象。
    """
    distance_upper = distance if distance_upper is None else distance_upper
    distance_lower = distance if distance_lower is None else distance_lower
    angle_upper = angle if angle_upper is None else angle_upper
    angle_lower = angle if angle_lower is None else angle_lower
    error_status = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    mate = asm_model.AddMate5(
        int(mate_type),
        int(align),
        bool(flip),
        float(distance),
        float(distance_upper),
        float(distance_lower),
        float(gear_num),
        float(gear_den),
        float(angle),
        float(angle_upper),
        float(angle_lower),
        bool(for_positioning_only),
        bool(lock_rotation),
        int(width_mate_option),
        error_status,
    )
    # swAddMateError_e 中 1=swAddMateError_NoError；0=Unknown 在部分版本也会伴随非空 Mate。
    if mate is None or int(error_status.value) not in (
        SW_ADD_MATE_ERROR_UNKNOWN,
        SW_ADD_MATE_ERROR_NO_ERROR,
    ):
        raise RuntimeError(
            f"AddMate5 失败: type={mate_type}, error_status={error_status.value}"
        )
    if name:
        try:
            mate.Name = name
        except Exception:
            pass
    if clear_selection:
        asm_model.ClearSelection2(True)
    return mate


def add_concentric_mate_by_cylinders(
    asm_model,
    component_a,
    component_b,
    radius_a=None,
    radius_b=None,
    name=None,
    lock_rotation=False,
):
    """
    @brief 通过两个圆柱面创建同心 Mate，默认保留旋转自由度。
    @param asm_model IAssemblyDoc/IModelDoc2 装配体对象。
    @param component_a 第一个组件。
    @param component_b 第二个组件。
    @param radius_a 第一个组件圆柱半径范围 (min, max)，单位米；None 表示任意。
    @param radius_b 第二个组件圆柱半径范围 (min, max)，单位米；None 表示任意。
    @param name 可选 Mate 名称。
    @param lock_rotation 是否锁定同心旋转；运动装配应保持 False。
    @return Mate2 对象。
    """
    radius_a = radius_a or (0.0, None)
    radius_b = radius_b or (0.0, None)
    face_a = find_largest_cylinder_face(component_a, radius_a[0], radius_a[1])
    face_b = find_largest_cylinder_face(component_b, radius_b[0], radius_b[1])
    select_entities_for_mate(asm_model, face_a, face_b, mark=1)
    return add_mate5_checked(
        asm_model,
        SW_MATE_CONCENTRIC,
        lock_rotation=lock_rotation,
        name=name,
    )


def add_gear_mate_by_cylinders(
    asm_model,
    component_a,
    component_b,
    teeth_a,
    teeth_b,
    radius_a=None,
    radius_b=None,
    name=None,
):
    """
    @brief 通过两个齿轮轴/孔圆柱面创建真实 Gear Mate。
    @param asm_model IAssemblyDoc/IModelDoc2 装配体对象。
    @param component_a 第一个齿轮组件。
    @param component_b 第二个齿轮组件。
    @param teeth_a 第一个齿轮齿数或等效节圆比。
    @param teeth_b 第二个齿轮齿数或等效节圆比。
    @param radius_a 第一个齿轮轴/孔圆柱半径范围，单位米。
    @param radius_b 第二个齿轮轴/孔圆柱半径范围，单位米。
    @param name 可选 Mate 名称。
    @return Mate2 对象。
    """
    if float(teeth_a) == 0 or float(teeth_b) == 0:
        raise ValueError("Gear Mate 的齿数/传动比不能为 0")
    radius_a = radius_a or (0.0, None)
    radius_b = radius_b or (0.0, None)
    face_a = find_largest_cylinder_face(component_a, radius_a[0], radius_a[1])
    face_b = find_largest_cylinder_face(component_b, radius_b[0], radius_b[1])
    select_entities_for_mate(asm_model, face_a, face_b, mark=1)
    return add_mate5_checked(
        asm_model,
        SW_MATE_GEAR,
        gear_num=float(teeth_a),
        gear_den=float(teeth_b),
        name=name,
    )


def add_revolute_joint_by_cylinders(
    asm_model,
    component_a,
    component_b,
    radius_a=None,
    radius_b=None,
    name=None,
):
    """
    @brief 创建可转动铰接轴的核心同心 Mate。

    官方 Hinge Mate 等效于同心配合加轴向定位配合；自动化时先用本函数保留
    一条旋转自由度，再用平面重合/距离 Mate 约束轴向窜动。
    """
    return add_concentric_mate_by_cylinders(
        asm_model,
        component_a,
        component_b,
        radius_a=radius_a,
        radius_b=radius_b,
        name=name,
        lock_rotation=False,
    )


def build_transform_data_x(tx, ty, tz, angle_rad=0.0):
    """
    @brief 生成绕局部 X 轴旋转并平移的 SolidWorks MathTransform 数组。
    @param tx X 平移，单位米。
    @param ty Y 平移，单位米。
    @param tz Z 平移，单位米。
    @param angle_rad 绕 X 轴旋转角，单位弧度。
    @return 16 元组，可赋给 MathTransform.ArrayData。
    """
    c = math.cos(angle_rad)
    s = math.sin(angle_rad)
    return (
        1.0, 0.0, 0.0,
        0.0, c, -s,
        0.0, s, c,
        tx, ty, tz,
        1.0,
        0.0, 0.0, 0.0,
    )


def apply_component_transform_x(component, tx, ty, tz, angle_rad=0.0):
    """
    @brief 基于组件现有 Transform2 修改位姿并触发装配求解。
    @param component IComponent2 对象。
    @param tx X 平移，单位米。
    @param ty Y 平移，单位米。
    @param tz Z 平移，单位米。
    @param angle_rad 绕 X 轴旋转角，单位弧度。
    @return True 表示 SetTransformAndSolve2 或 Transform2 赋值成功。
    """
    transform = component.Transform2
    if transform is None:
        raise RuntimeError("组件没有可用 Transform2")
    transform.ArrayData = build_transform_data_x(tx, ty, tz, angle_rad)
    try:
        if component.SetTransformAndSolve2(transform):
            return True
    except Exception:
        pass
    try:
        component.Transform2 = transform
        return True
    except Exception:
        return False


def find_component_by_exact_name(asm_model, name):
    """
    @brief 按完整实例名（Name2）查找唯一的顶层组件；含 "/" 的名称按嵌套路径查找子装配体内的组件。
    @param asm_model 装配体 IModelDoc2/IAssemblyDoc。
    @param name 组件实例名，例如 "Board-1"，或嵌套路径 "Board-1/XBT1-1"，区分大小写。
    @return 唯一匹配的 IComponent2 对象。
    @raise RuntimeError 没有匹配或匹配多于一个。
    """
    name = str(name)
    if "/" in name:
        # 嵌套路径（如 "Board-1/XBT1-1"）：遍历所有层级的组件，按 Name2 全路径精确匹配
        # （GetComponentByName 对导入 STEP 的虚拟子装配体不可靠）
        nested = safe_get_com_member(asm_model, "GetComponents", False) or []
        matches = [c for c in nested if str(safe_get_com_member(c, "Name2")) == name]
        if len(matches) != 1:
            raise RuntimeError(f"按路径未找到唯一组件: {name!r}（找到 {len(matches)} 个）")
        return matches[0]
    components = safe_get_com_member(asm_model, "GetComponents", True) or []
    matches = [c for c in components if str(safe_get_com_member(c, "Name2")) == name]
    if len(matches) != 1:
        raise RuntimeError(f"顶层组件 {name!r} 应唯一，实际找到 {len(matches)} 个")
    return matches[0]


SW_SAVE_AS_SILENT = 1
SW_SAVE_AS_COPY = 2
SW_DOC_SUFFIX = {1: ".sldprt", 2: ".sldasm"}


def save_component_model_copy(asm_model, component_name, output_path):
    """
    @brief 把一个组件（含导入装配体中的虚拟组件）的模型另存为独立副本文件。
    @param asm_model 装配体 IModelDoc2/IAssemblyDoc。
    @param component_name 完整实例名（Name2，子装配体层级用 "/" 分隔），区分大小写。
    @param output_path 新文件的绝对路径；扩展名必须与组件文档类型一致。
    @return dict：组件名、输出路径、文档类型。
    @raise RuntimeError 组件不唯一、模型未加载、类型不符或保存失败。

    使用“另存为副本”选项：装配体仍引用原组件，副本不会替换它。
    """
    components = safe_get_com_member(asm_model, "GetComponents", False) or []
    matches = [c for c in components if str(safe_get_com_member(c, "Name2")) == str(component_name)]
    if len(matches) != 1:
        raise RuntimeError(f"组件 {component_name!r} 应唯一，实际找到 {len(matches)} 个")
    model = safe_get_com_member(matches[0], "GetModelDoc2")
    if model is None:
        raise RuntimeError("组件模型未加载（轻化或压缩状态）")
    doc_type = int(safe_get_com_member(model, "GetType"))
    expected_suffix = SW_DOC_SUFFIX.get(doc_type)
    if expected_suffix is None or not str(output_path).lower().endswith(expected_suffix):
        raise RuntimeError(f"输出扩展名与组件文档类型 {doc_type} 不符，应为 {expected_suffix}")
    errors = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    warnings = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    saved = model.Extension.SaveAs(
        str(output_path), 0, SW_SAVE_AS_SILENT | SW_SAVE_AS_COPY,
        VARIANT(pythoncom.VT_DISPATCH, None), errors, warnings,
    )
    if not saved or not os.path.isfile(str(output_path)):
        raise RuntimeError(f"组件副本保存失败, 错误码: {errors.value}, 警告码: {warnings.value}")
    return {"component": str(component_name), "output_path": str(output_path), "doc_type": doc_type}


SW_COMPONENT_HIDDEN = 0
SW_COMPONENT_VISIBLE = 1


def set_component_visibility(component, visible):
    """
    @brief 在当前显示状态中隐藏或显示组件并回读核对（不压缩，不影响质量与干涉计算）。
    @param component IComponent2 对象。
    @param visible True=显示，False=隐藏。
    @return 回读到的可见性（bool）。
    @raise RuntimeError 回读与目标不一致。
    """
    target = SW_COMPONENT_VISIBLE if visible else SW_COMPONENT_HIDDEN
    component.Visible = target
    actual = int(safe_get_com_member(component, "Visible"))
    if actual != target:
        raise RuntimeError(f"组件可见性回读为 {actual}，目标为 {target}")
    return bool(actual)


def list_component_transforms(asm_model, top_level_only=True, name_contains=None, limit=200):
    """
    @brief 只读列出组件的刚体变换（局部坐标轴方向 + 原点）与包围盒。
    @param asm_model 装配体 IModelDoc2/IAssemblyDoc。
    @param top_level_only True=仅顶层组件；False=含子装配体内的全部组件。
    @param name_contains 可选，按实例名子串过滤（不区分大小写）。
    @param limit 最多返回的行数；matched 仍统计全部匹配数。
    @return dict：matched 为匹配总数，rows 为组件行（长度单位毫米）。
    """
    components = safe_get_com_member(asm_model, "GetComponents", bool(top_level_only)) or []
    needle = str(name_contains).lower() if name_contains else None
    rows = []
    matched = 0
    for component in components:
        name = str(safe_get_com_member(component, "Name2"))
        if needle and needle not in name.lower():
            continue
        matched += 1
        if len(rows) >= limit:
            continue
        transform = component.Transform2
        data = [float(v) for v in transform.ArrayData] if transform is not None else None
        box = None
        try:
            raw_box = component.GetBox(False, False)
            if raw_box is not None and len(raw_box) == 6:
                box = [round(float(v) * 1000.0, 6) for v in raw_box]
        except Exception:
            box = None
        rows.append({
            "name": name,
            "path": safe_get_com_member(component, "GetPathName"),
            "fixed": bool(safe_get_com_member(component, "IsFixed")),
            "suppressed": bool(safe_get_com_member(component, "IsSuppressed")),
            "x_axis": data[0:3] if data else None,
            "y_axis": data[3:6] if data else None,
            "z_axis": data[6:9] if data else None,
            "origin_mm": [round(v * 1000.0, 6) for v in data[9:12]] if data else None,
            "scale": data[12] if data and len(data) > 12 else None,
            "box_mm": box,
        })
    return {"matched": matched, "rows": rows}


def _call_com_method(obj, name, *args):
    """
    @brief 先把成员标记为方法再调用，避免 pywin32 动态代理以 PROPERTYGET 提前执行。
    @param obj COM 对象（或测试用假对象）。
    @param name 方法名。
    @return 方法返回值。
    """
    flag = getattr(type(obj), "_FlagAsMethod", None)
    if flag is not None:
        flag(obj, name)
    return getattr(obj, name)(*args)


def apply_component_rigid_transform(component, array_data, sw=None):
    """
    @brief 把刚体变换写入组件并回读核对。
    @param component IComponent2 对象，调用方负责先浮动固定组件。
    @param array_data build_rigid_transform_data 生成的 16 元组。
    @param sw SolidWorks 应用对象；提供时用 MathUtility.CreateTransform 新建变换。
        组件处于单位变换时 Transform2 返回的对象会忽略 ArrayData 赋值，
        因此只有拿不到应用对象时才退回到修改现有变换。
    @return dict：method 为实际生效的写入方式，array_data 为回读值。
    @raise RuntimeError 组件无 Transform2、写入失败或回读与目标不一致。
    """
    try:
        from .sw_rigid_transform import transform_matches
    except ImportError:
        from sw_rigid_transform import transform_matches
    data = tuple(float(v) for v in array_data)
    attempts = []
    transform = None
    if sw is not None:
        math_utility = _call_com_method(sw, "GetMathUtility")
        transform = _call_com_method(
            math_utility, "CreateTransform", VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, data)
        )
        attempts.append("CreateTransform")
    if transform is None:
        transform = component.Transform2
        if transform is None:
            raise RuntimeError("组件没有可用 Transform2")
        transform.ArrayData = data
        attempts.append("ArrayData 赋值")
    method = None
    try:
        solved = component.SetTransformAndSolve2(transform)
        attempts.append(f"SetTransformAndSolve2={solved!r}")
        if solved:
            method = "SetTransformAndSolve2"
    except Exception as error:
        attempts.append(f"SetTransformAndSolve2 异常: {error}")
    if method is None:
        try:
            component.Transform2 = transform
            method = "Transform2"
            attempts.append("Transform2 已赋值")
        except Exception as error:
            raise RuntimeError(f"组件变换写入失败: {error}; {'; '.join(attempts)}") from error
    readback = component.Transform2
    values = tuple(float(v) for v in (readback.ArrayData if readback is not None else ()))
    if not transform_matches(values, array_data):
        staged = tuple(float(v) for v in transform.ArrayData)
        raise RuntimeError(
            "组件变换回读与目标不一致（可能被配合或固定约束覆盖）: "
            f"{'; '.join(attempts)}; staged={[round(v, 6) for v in staged[:12]]}; "
            f"readback={[round(v, 6) for v in values[:12]]}"
        )
    return {"method": method, "array_data": list(values[:16])}


def iter_feature_tree(model, include_subfeatures=True):
    """
    @brief 遍历模型特征树，兼容 FirstFeature/GetNextFeature 伪可调用属性。
    @param model IModelDoc2 对象。
    @param include_subfeatures 是否包含子特征。
    @return 生成器，产出 (feature, depth)。
    """
    def walk_subfeatures(parent, depth):
        sub = safe_get_com_member(parent, "GetFirstSubFeature")
        while sub:
            yield sub, depth
            if include_subfeatures:
                yield from walk_subfeatures(sub, depth + 1)
            sub = safe_get_com_member(sub, "GetNextSubFeature")

    feature = safe_get_com_member(model, "FirstFeature")
    while feature:
        yield feature, 0
        if include_subfeatures:
            yield from walk_subfeatures(feature, 1)
        feature = safe_get_com_member(feature, "GetNextFeature")


def collect_mate_feature_summary(model):
    """
    @brief 收集 MateGroup 及其子 Mate 特征摘要。
    @param model IModelDoc2 装配体对象。
    @return 包含 name、type、depth 的列表，用于验证真实机械配合是否写入特征树。
    """
    result = []
    for feature, depth in iter_feature_tree(model, include_subfeatures=True):
        name = safe_get_com_member(feature, "Name")
        type_name = safe_get_com_member(feature, "GetTypeName2")
        if (
            type_name == "MateGroup"
            or str(type_name).startswith("Mate")
            or "mate" in str(name).lower()
            or "配合" in str(name)
        ):
            result.append({
                "name": name,
                "type": type_name,
                "depth": depth,
            })
    return result


def inspect_component_dofs(component):
    """@brief 回读 SW SDK 的 GetRemainingDOFs；保留原始状态和方向，不猜测未知值。

    @details 签名由 SW2026 原厂 Interop IComponent2 反射核对：12 个 out 参数，
    6 组 status/MathPoint 或 MathVector，返回 Int32。仅保存原始值，不套用枚举或计数语义。
    此接口网页未完整公开，失败保持 blocked；自由度仍需真实 Mate 和六轴求解证据。
    """
    result = {"status": "blocked", "source": "IComponent2.GetRemainingDOFs", "errors": []}
    names = ("rotation_point_1", "rotation_axis_1", "rotation_point_2", "rotation_axis_2",
             "translation_axis_1", "translation_axis_2")
    arguments = []
    for _ in names:
        arguments.extend((VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0),
                          VARIANT(pythoncom.VT_BYREF | pythoncom.VT_DISPATCH, None)))
    try:
        value = component.GetRemainingDOFs(*arguments)
        values = [argument.value for argument in arguments]
        if isinstance(value, (tuple, list)):
            if len(value) != 13:
                raise ValueError("GetRemainingDOFs 返回数组形状未知")
            value, *values = value
        # 本机实测返回值 0/2 并非自由度数；不得按 swDofStatus_e 猜测私有接口语义。
        result["return_code"] = int(value)
        result["semantic_scope"] = "raw_sdk_diagnostics_not_dof_count"
        for index, name in enumerate(names):
            state, vector = values[index * 2:index * 2 + 2]
            result[name] = {"state": int(state), "vector": list(safe_get_com_member(vector, "ArrayData")) if vector is not None else None}
        result["status"] = "pass"
    except Exception as error:
        result["errors"].append(str(error))
    return result


def create_math_transform(sw, values):
    """@brief 用原厂 MathUtility 与 SAFEARRAY(double) 创建变换，并回读所有 16 项。

    @details SW2026 IMathUtility.CreateTransform(Object)->MathTransform；普通 Python
    数组写入 ArrayData 可能不生效，不能只看 setter 或 SetTransformAndSolve2 返回值。
    """
    values = tuple(float(v) for v in values)
    if len(values) != 16 or not all(math.isfinite(v) for v in values):
        raise ValueError("变换必须含 16 个有限值")
    utility = get_com_member(sw, "GetMathUtility")
    # pywin32 可把带参方法缓存成属性；本机最小探针确认需显式标记，禁止默认 DISPID 调用。
    if hasattr(utility, "_FlagAsMethod"):
        utility._FlagAsMethod("CreateTransform")
    transform = get_com_member(utility, "CreateTransform",
                               VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, values))
    if transform is None:
        raise RuntimeError("MathUtility.CreateTransform 返回空")
    actual = list(get_com_member(transform, "ArrayData"))
    if len(actual) != 16 or any(abs(a-b) > 1e-10 for a,b in zip(actual,values)):
        raise RuntimeError("MathTransform 回读与请求不一致")
    return transform


def inspect_native_mates(model):
    """@brief 回读原生 Mate 特征、抑制/健康、关联组件与实体参数；未知保持 blocked。"""
    try:
        from .sw_review import _feature_health
    except ImportError:
        from sw_review import _feature_health
    result = {"status": "blocked", "source": "MateGroup/IMate2/IMateEntity2", "mates": [], "errors": []}
    seen = set()
    try:
        for feature, _ in iter_feature_tree(model):
            kind = str(get_com_member(feature, "GetTypeName2"))
            name = str(get_com_member(feature, "Name"))
            if not kind.startswith("Mate") or kind == "MateGroup" or name in seen:
                continue
            seen.add(name)
            mate = get_com_member(feature, "GetSpecificFeature2")
            if mate is None:
                raise RuntimeError("Mate2 返回空: " + name)
            row = {"name": name, "feature_type": kind, "type": int(get_com_member(mate, "Type")),
                   "suppressed": bool(get_com_member(feature, "IsSuppressed")),
                   "health": _feature_health(feature), "entities": []}
            for index in range(int(get_com_member(mate, "GetMateEntityCount"))):
                entity = mate.MateEntity(index)
                component = entity.ReferenceComponent
                reference = entity.Reference
                if component is None or reference is None:
                    raise RuntimeError("Mate 引用缺失: " + name)
                row["entities"].append({"component_id": int(get_com_member(component, "GetID")),
                    "role": str(get_com_member(component, "ComponentReference")),
                    "reference_type": int(entity.ReferenceType2), "entity_params": list(entity.EntityParams),
                    "reference_present": True})
            if row["type"] == SW_MATE_CONCENTRIC:
                row["lock_rotation"] = bool(get_com_member(get_com_member(feature, "GetDefinition"), "LockRotation"))
            result["mates"].append(row)
        result["status"] = "pass"
    except Exception as error:
        result["errors"].append(str(error))
    return result


def add_mate_coincident(asm_model, entity1_name, entity1_type, entity2_name, entity2_type):
    """
    添加重合配合

    参数:
        entity1_name/entity2_name: 实体名称（面、边、点等）
        entity1_type/entity2_type: 实体类型字符串（"FACE", "PLANE", "EDGE", "VERTEX" 等）
    """
    asm_model.ClearSelection2(True)
    _select_by_id(asm_model.Extension, entity1_name, entity1_type, mark=1)
    _select_by_id(asm_model.Extension, entity2_name, entity2_type, append=True, mark=1)
    return add_mate5_checked(asm_model, SW_MATE_COINCIDENT)


def add_mate_concentric(asm_model, face1_name, face2_name):
    """添加同心配合"""
    asm_model.ClearSelection2(True)
    _select_by_id(asm_model.Extension, face1_name, "FACE", mark=1)
    _select_by_id(asm_model.Extension, face2_name, "FACE", append=True, mark=1)
    return add_mate5_checked(asm_model, SW_MATE_CONCENTRIC, lock_rotation=False)


def add_mate_distance(asm_model, entity1_name, entity1_type, entity2_name, entity2_type, distance):
    """
    添加距离配合

    参数:
        distance: 配合距离（米）
    """
    asm_model.ClearSelection2(True)
    _select_by_id(asm_model.Extension, entity1_name, entity1_type, mark=1)
    _select_by_id(asm_model.Extension, entity2_name, entity2_type, append=True, mark=1)
    return add_mate5_checked(asm_model, SW_MATE_DISTANCE, distance=distance)


def add_mate_parallel(asm_model, face1_name, face2_name):
    """添加平行配合"""
    asm_model.ClearSelection2(True)
    _select_by_id(asm_model.Extension, face1_name, "FACE", mark=1)
    _select_by_id(asm_model.Extension, face2_name, "FACE", append=True, mark=1)
    return add_mate5_checked(asm_model, SW_MATE_PARALLEL)


def get_components(asm_model, top_level_only=True):
    """
    获取装配体中的所有组件

    参数:
        top_level_only: True=仅顶层组件, False=包含子装配体中的组件

    返回:
        组件信息列表
    """
    components = safe_get_com_member(asm_model, "GetComponents", top_level_only)
    result = []
    if components:
        for comp in components:
            result.append({
                "name": safe_get_com_member(comp, "Name2"),
                "path": safe_get_com_member(comp, "GetPathName"),
                "suppressed": safe_get_com_member(comp, "IsSuppressed"),
                "visible": safe_get_com_member(comp, "Visible"),
            })
    return result


def find_component_by_name(asm_model, keyword, top_level_only=True, case_sensitive=False):
    """
    @brief 按组件名关键字查找 IComponent2 对象。
    @param asm_model 装配体 IModelDoc2/IAssemblyDoc。
    @param keyword 组件名关键字，例如 "impeller" 或 "叶轮"。
    @param top_level_only True=仅顶层组件。
    @param case_sensitive 是否区分大小写。
    @return 第一个匹配的 IComponent2 对象。
    """
    if not keyword:
        raise ValueError("keyword 不能为空")
    components = safe_get_com_member(asm_model, "GetComponents", top_level_only) or []
    needle = str(keyword) if case_sensitive else str(keyword).lower()
    for component in components:
        name = str(safe_get_com_member(component, "Name2"))
        haystack = name if case_sensitive else name.lower()
        if needle in haystack:
            return component
    raise RuntimeError(f"未找到组件: {keyword}")


def find_component_at_any_level(asm_model, keyword):
    """
    @brief 在装配体的所有层级中查找唯一的组件；有歧义时报错，不会静默选择第一个。
    @param keyword 组件名（不区分大小写）。依次尝试：完整名称（例如 "sub-1/part-2"）、任意层级的
           组件自身名称、部分名称。含 "/" 时只接受完整名称；子装配体与其内部组件同时部分匹配时取子装配体。
    @return 唯一匹配的 IComponent2 对象。
    """
    if not keyword:
        raise ValueError("keyword 不能为空")
    key = str(keyword).lower()
    components = {str(safe_get_com_member(c, "Name2")): c
                  for c in safe_get_com_member(asm_model, "GetComponents", False) or []}
    own = {name: name.lower().rsplit("/", 1)[-1] for name in components}
    found = [name for name in components if name.lower() == key]
    if not found:  # own names have no "/": a path matches only as a full name
        found = [name for name in components if own[name] == key]
    if not found:
        # "pin-1" is not a part of "pin-10", another instance; "din-91" is a part of "din-912-1"
        part = re.compile(re.escape(key) + (r"(?!\d+$)" if re.search(r"-\d+$", key) else ""))
        matched = {name for name in components if part.search(own[name])}
        found = [name for name in matched
                 if not any(name[:i] in matched for i, char in enumerate(name) if char == "/")]
    if not found:
        raise RuntimeError(f"未找到组件: {keyword}")
    if len(found) > 1:
        more = f" and {len(found) - 20} more" if len(found) > 20 else ""
        raise RuntimeError(f"{len(found)} components match {keyword!r}, give the full name: "
                           + ", ".join(sorted(found)[:20]) + more)
    return components[found[0]]


def suppress_component(asm_model, component_name):
    """压缩（隐藏）组件"""
    _select_by_id(asm_model.Extension, component_name, "COMPONENT")
    asm_model.EditSuppress()


def unsuppress_component(asm_model, component_name):
    """解压缩（显示）组件"""
    _select_by_id(asm_model.Extension, component_name, "COMPONENT")
    asm_model.EditUnsuppress()


def set_component_suppression(asm_model, component, suppressed):
    """
    @brief 压缩或解压一个组件并回读状态（压缩后的组件不参与干涉检查与质量计算）。
    @param asm_model 装配体 IModelDoc2/IAssemblyDoc。
    @param component IComponent2 对象（顶层）。
    @param suppressed True=压缩，False=解压（完全还原）。
    @return 回读到的 IsSuppressed（bool）。
    @raise RuntimeError 回读与目标不一致。
    """
    # swComponentSuppressionState_e: 0 Suppressed, 2 FullyResolved
    target_state = 0 if suppressed else 2
    result = component.SetSuppression2(target_state)
    actual = bool(safe_get_com_member(component, "IsSuppressed"))
    if actual != bool(suppressed):
        raise RuntimeError(f"组件压缩状态回读为 {actual}，目标为 {bool(suppressed)}（SetSuppression2 返回 {result}）")
    return actual


SW_DELETE_CHILDREN = 1
SW_DELETE_ABSORBED = 2


def _component_transform_values(component):
    """
    @brief 读取组件变换的 ArrayData（16 个浮点数）；组件没有变换时返回 None。
    @param component IComponent2 对象。
    """
    transform = component.Transform2
    if transform is None:
        return None
    return [float(v) for v in transform.ArrayData]


def _component_box_mm(component):
    """
    @brief 读取组件在装配体坐标系中的包围盒（毫米）；读取失败返回 None。
    @param component IComponent2 对象。
    """
    try:
        raw_box = component.GetBox(False, False)
    except Exception:
        return None
    if raw_box is None or len(raw_box) != 6:
        return None
    return [round(float(v) * 1000.0, 6) for v in raw_box]


def _component_path_key(component):
    """@brief 组件文档路径的规范化比较键；读取失败返回空串。"""
    try:
        return os.path.normcase(str(safe_get_com_member(component, "GetPathName") or ""))
    except Exception:
        return ""


def _locate_moved_component(after_components, expected_name, target_name, path_key, transform_before,
                            claimed, transform_matches):
    """
    @brief 移动后定位组件：优先按预期名称；若 SolidWorks 已把实例改名为文件名，则在目标内
           按文档路径与移动前变换唯一匹配。
    @return (新名称, IComponent2)。
    @raise RuntimeError 既无预期名称，也没有唯一的同文件同位置候选。
    """
    component = after_components.get(expected_name)
    if component is not None and expected_name not in claimed:
        return expected_name, component

    def parent(name):
        return name.rsplit("/", 1)[0] if "/" in name else None

    candidates = []
    for candidate_name, candidate in after_components.items():
        if candidate_name in claimed or parent(candidate_name) != target_name:
            continue
        if _component_path_key(candidate) != path_key:
            continue
        values = _component_transform_values(candidate)
        if (transform_before is not None and values is not None
                and transform_matches(values, transform_before, 1e-6, 1e-6)):
            candidates.append((candidate_name, candidate))
    if len(candidates) == 1:
        return candidates[0]
    inside = sorted(name for name in after_components if parent(name) == target_name)
    raise RuntimeError(
        f"移动后未找到组件 {expected_name!r}，同文件同位置候选 {len(candidates)} 个；目标内组件: {inside[:30]}"
    )


def _component_names(asm_model, top_level_only):
    """
    @brief 列出组件实例名（Name2）。
    @param top_level_only True=仅顶层；False=全部层级（名称含 "/" 路径）。
    """
    components = safe_get_com_member(asm_model, "GetComponents", bool(top_level_only)) or []
    return [str(safe_get_com_member(component, "Name2")) for component in components]


def _unique_component_names(component_names):
    """
    @brief 校验组件名列表非空且无重复，返回字符串列表。
    @raise ValueError 列表为空或存在重复名称。
    """
    names = [str(name) for name in component_names]
    if not names:
        raise ValueError("component_names 不能为空")
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ValueError(f"组件名重复: {duplicates}")
    return names


def reorganize_components(asm_model, component_names, target_component_name=None):
    """
    @brief 把若干组件移入已插入的子装配体组件（IAssemblyDoc.ReorganizeComponents）或移回顶层，
           移动前后回读各组件的变换与包围盒，位置必须保持不变。
    @param asm_model 顶层装配体 IModelDoc2/IAssemblyDoc。
    @param component_names 要移动的组件实例名列表（Name2，子装配体层级用 "/" 分隔），区分大小写。
    @param target_component_name 接收组件的子装配体实例名；None 表示移到顶层。
    @return dict：target、moved（每项含 from、to、origin_mm_before/after、box_mm_before/after、
            position_preserved）、component_count_before/after（顶层组件数）。
    @raise ValueError 名称为空、重复，目标在移动列表中，或组件已在目标内。
    @raise RuntimeError 目标不是已加载的子装配体、调用返回 False、移动后找不到组件或位置改变。

    ReorganizeComponents 会重建组件对象，因此移动后一律重新查找组件，不复用移动前的
    IComponent2 引用：先按预期名称（目标名/原叶名）查找；SolidWorks 可能把移入子装配体的
    实例改名为其文件名，此时在目标内按文档路径与变换唯一匹配，moved 项的 renamed 为 True。
    """
    try:
        from .sw_rigid_transform import transform_matches
    except ImportError:
        from sw_rigid_transform import transform_matches
    names = _unique_component_names(component_names)
    target = None
    target_name = None
    if target_component_name is not None:
        target_name = str(target_component_name)
        if target_name in names:
            raise ValueError(f"目标组件 {target_name!r} 不能同时是被移动的组件")
        inside = [name for name in names if name.startswith(target_name + "/")]
        if inside:
            raise ValueError(f"组件已在目标子装配体中: {inside}")
        target = find_component_by_exact_name(asm_model, target_name)
        target_model = get_component_model(target)
        if int(safe_get_com_member(target_model, "GetType")) != 2:
            raise RuntimeError(f"目标组件 {target_name!r} 不是子装配体")
    sources = [find_component_by_exact_name(asm_model, name) for name in names]
    before = {
        name: (_component_transform_values(component), _component_box_mm(component),
               _component_path_key(component))
        for name, component in zip(names, sources)
    }
    top_count_before = len(_component_names(asm_model, True))
    asm_model.ClearSelection2(True)
    source_array = VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, sources)
    target_argument = target if target is not None else VARIANT(pythoncom.VT_DISPATCH, None)
    moved_ok = asm_model.ReorganizeComponents(source_array, target_argument)
    if not moved_ok:
        raise RuntimeError(
            "ReorganizeComponents 返回 False（组件与目标须属于同一顶层装配体，目标不能位于被移动组件内部）"
        )
    safe_get_com_member(asm_model, "EditRebuild3")
    after_components = {
        str(safe_get_com_member(component, "Name2")): component
        for component in (safe_get_com_member(asm_model, "GetComponents", False) or [])
    }
    moved = []
    claimed = set()
    for name in names:
        leaf = name.split("/")[-1]
        expected_name = f"{target_name}/{leaf}" if target_name else leaf
        transform_before, box_before, path_before = before[name]
        new_name, component = _locate_moved_component(
            after_components, expected_name, target_name, path_before, transform_before, claimed, transform_matches)
        claimed.add(new_name)
        transform_after = _component_transform_values(component)
        box_after = _component_box_mm(component)
        preserved = (
            transform_before is not None and transform_after is not None
            and transform_matches(transform_after, transform_before, 1e-6, 1e-6)
        )
        if not preserved:
            raise RuntimeError(
                f"组件 {name!r} 移动后位置改变: "
                f"before={[round(v, 6) for v in (transform_before or [])[:12]]} "
                f"after={[round(v, 6) for v in (transform_after or [])[:12]]}; "
                f"box_before={box_before} box_after={box_after}"
            )
        moved.append({
            "from": name,
            "to": new_name,
            "origin_mm_before": [round(v * 1000.0, 6) for v in transform_before[9:12]],
            "origin_mm_after": [round(v * 1000.0, 6) for v in transform_after[9:12]],
            "box_mm_before": box_before,
            "box_mm_after": box_after,
            "position_preserved": True,
            "renamed": new_name != expected_name,
        })
    return {
        "target": target_name,
        "moved": moved,
        "component_count_before": top_count_before,
        "component_count_after": len(_component_names(asm_model, True)),
    }


def delete_components(asm_model, component_names, delete_options=SW_DELETE_CHILDREN | SW_DELETE_ABSORBED):
    """
    @brief 删除若干顶层组件及依赖它们的配合等子项（IModelDocExtension.DeleteSelection2），
           并回读顶层组件列表核对。
    @param asm_model 顶层装配体 IModelDoc2/IAssemblyDoc。
    @param component_names 顶层组件实例名列表（Name2），区分大小写；不接受含 "/" 的嵌套路径，
           子装配体内的组件须打开该子装配体文档后删除。
    @param delete_options swDeleteSelectionOptions_e 位掩码，默认 1|2（子项与吸收特征一并删除）。
    @return dict：deleted、delete_options、component_count_before/after、remaining（顶层组件名）。
    @raise ValueError 名称为空、重复或含嵌套路径。
    @raise RuntimeError 组件不唯一、选择失败、删除调用返回 False 或删除后组件仍在。
    """
    names = _unique_component_names(component_names)
    nested = [name for name in names if "/" in name]
    if nested:
        raise ValueError(f"只能删除顶层组件，嵌套路径请在子装配体文档中操作: {nested}")
    components = [find_component_by_exact_name(asm_model, name) for name in names]
    before = _component_names(asm_model, True)
    asm_model.ClearSelection2(True)
    for index, (name, component) in enumerate(zip(names, components)):
        append = index > 0
        try:
            selected = bool(component.Select4(append, _empty_callout(), False))
        except Exception:
            selected = False
        if not selected:
            selected = bool(_select_by_id(asm_model.Extension, name, "COMPONENT", append=append))
        if not selected:
            raise RuntimeError(f"无法选择组件 {name!r}")
    deleted = bool(asm_model.Extension.DeleteSelection2(int(delete_options)))
    safe_get_com_member(asm_model, "EditRebuild3")
    remaining = _component_names(asm_model, True)
    left = [name for name in names if name in remaining]
    if not deleted or left:
        raise RuntimeError(f"组件删除失败（DeleteSelection2 返回 {deleted}），仍存在: {left}")
    return {
        "deleted": names,
        "delete_options": int(delete_options),
        "component_count_before": len(before),
        "component_count_after": len(remaining),
        "remaining": remaining,
    }


def replace_component(asm_model, old_component_name, new_part_path):
    """
    替换装配体中的组件

    参数:
        old_component_name: 旧组件名称
        new_part_path: 新零件文件路径
    """
    _select_by_id(asm_model.Extension, old_component_name, "COMPONENT")
    return asm_model.ReplaceComponents2(new_part_path, "", False, 0, True)


def get_interference_detection(asm_model):
    """运行干涉检查并返回可审计报告。"""
    try:
        from .sw_measure import inspect_interference
    except ImportError:
        from sw_measure import inspect_interference
    result = inspect_interference(asm_model)
    # 保留旧入口的 SI 体积字段；计算和失败处理共享同一实现。
    for item in result["items"]:
        value = item.get("volume_mm3")
        item["volume"] = value / 1e9 if value is not None else None
    if result["errors"]:
        result["error"] = "; ".join(result["errors"])
    return result
