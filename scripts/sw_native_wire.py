"""带显式目标与证据的原生圆截面路径、STEP 导入和组件替换。"""
from __future__ import annotations
import json, math, os, subprocess
from pathlib import Path
from typing import Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator

# @brief 允许最大合法规格通过标准输入传输，同时限制本机子进程的请求体积。
MAX_NATIVE_REQUEST_BYTES = 1024 * 1024

class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)

class Sweep(Strict):
    name: str = Field(min_length=1, max_length=100, pattern=r'^[A-Za-z][A-Za-z0-9_]*$')
    control_points_mm: list[tuple[float,float,float]] = Field(min_length=2,max_length=6)
    diameter_mm: float = Field(gt=0,le=100)
    color: tuple[float,float,float] = (.8,.8,.8)
    @model_validator(mode='after')
    def check(self):
        if any(not 0<=v<=1 for v in self.color): raise ValueError('RGB must be within 0..1')
        if any(abs(v)>10000 for p in self.control_points_mm for v in p): raise ValueError('Coordinate exceeds 10 m')
        if math.dist(self.control_points_mm[0],self.control_points_mm[-1])<.001: raise ValueError('Open path required')
        return self

class Box(Strict):
    name: str = Field(min_length=1,max_length=100,pattern=r'^[A-Za-z][A-Za-z0-9_]*$')
    bounds_mm: tuple[float,float,float,float,float,float]
    color: tuple[float,float,float] = (.75,.75,.75)
    @model_validator(mode='after')
    def check(self):
        if any(self.bounds_mm[i+3]<=self.bounds_mm[i] for i in range(3)): raise ValueError('Positive box dimensions required')
        if any(abs(v)>10000 for v in self.bounds_mm): raise ValueError('Coordinate exceeds 10 m')
        if any(not 0<=v<=1 for v in self.color): raise ValueError('RGB must be within 0..1')
        return self

class BuildSpec(Strict):
    sweeps: list[Sweep] = Field(default_factory=list,max_length=64)
    boxes: list[Box] = Field(default_factory=list,max_length=64)
    @model_validator(mode='after')
    def check(self):
        names=[x.name for x in self.sweeps+self.boxes]
        if not names or len(set(names))!=len(names): raise ValueError('Unique feature names required')
        return self

class Target(Strict):
    expected_document_path: str = Field(min_length=1)
    response_format: Literal['json','markdown'] = 'json'

class BuildInput(Target):
    spec_path: str = Field(min_length=1)
    dry_run: bool = True
    # 未给出时按元素数估算：每个扫描/拉伸 20 s + 60 s，不少于 240 s（加载了 CAM 等插件时单个扫描可达 10–13 s）。
    timeout_seconds: int | None = Field(default=None, ge=30, le=3600)


def build_timeout_seconds(spec, requested=None):
    """@brief 原生构建子进程的超时：显式值优先，否则 max(240, 60 + 20 × 元素数)，上限 3600 s。"""
    if requested is not None:
        return int(requested)
    count = len(spec.sweeps) + len(spec.boxes)
    return min(3600, max(240, 60 + 20 * count))

class ImportInput(Target):
    step_path: str = Field(min_length=1)
    output_path: str = Field(min_length=1)

class ReplaceInput(Target):
    component_name: str = Field(min_length=1)
    replacement_path: str = Field(min_length=1)
    configuration: str = ''

class DecalInput(Target):
    feature_name: str = Field(min_length=1, max_length=240)
    point_mm: tuple[float,float,float]
    image_path: str = Field(min_length=1)
    rotation_deg: float = Field(default=0, ge=-360, le=360)
    mirror_width: bool = False
    mirror_height: bool = False
    use_alpha: bool = False
    print_area_mm: Optional[tuple[float,float,float,float,float,float]] = Field(default=None,description='Two opposite corners [x1,y1,z1,x2,y2,z2] of the area to print, in model coordinates, both on the face; any box parallel to the model axes, such as face_box_mm, works on a face parallel to a model plane if the picture is turned by 0, 90, 180 or 270 degrees. The sides of the area run along the picture: for a leaning picture give the corners of the leaning rectangle. The picture is stretched to the area: give it the proportions of the image. Flat faces only. Omit to fill the whole face.')
    picture_up: Optional[tuple[float,float,float]] = Field(default=None,description='Model direction the top of the picture points to, for example [0,1,0]; rotation_deg is added to it. Flat faces only. Omit to keep the default direction, returned as picture_up.')
    @model_validator(mode='after')
    def check(self):
        if any(abs(v)>10000 for v in self.point_mm): raise ValueError('Coordinate exceeds 10 m')
        if self.print_area_mm is not None and (any(abs(v)>10000 for v in self.print_area_mm) or math.dist(self.print_area_mm[:3],self.print_area_mm[3:])<.1): raise ValueError('print_area_mm needs two different corners within 10 m')
        if self.picture_up is not None and not 1e-6<math.hypot(*self.picture_up)<1e6: raise ValueError('picture_up must be a non-zero direction')
        return self

class FaceColorInput(Target):
    feature_name: str = Field(min_length=1, max_length=240)
    point_mm: tuple[float,float,float]
    color: tuple[float,float,float]
    @model_validator(mode='after')
    def check(self):
        if any(abs(v)>10000 for v in self.point_mm): raise ValueError('Coordinate exceeds 10 m')
        if any(not 0<=v<=1 for v in self.color): raise ValueError('RGB must be within 0..1')
        return self

class DeleteInput(Target):
    body_names: list[str] = Field(min_length=1,max_length=256)
    feature_name: str = Field(default='ReviewedBodyExclusion',pattern=r'^[A-Za-z][A-Za-z0-9_]*$')


def invoke_native(sw, target, action, timeout_seconds=240, **values):
    """仅由 MCP 在持锁期间调用；不提供任意代码或方法执行。"""
    from scripts.sw_connect import get_com_member as get
    from scripts.cad_installation import discover_installation
    expected=Path(target)
    if not expected.is_absolute(): raise ValueError('Absolute document path required')
    model=get(sw,'ActiveDoc')
    if model is None or os.path.normcase(os.path.abspath(get(model,'GetPathName')))!=os.path.normcase(os.path.abspath(str(expected))):
        raise ValueError('Active document target mismatch')
    install=Path(discover_installation('solidworks')['executable']).parent
    interop=next((p for p in [install/'api/redist',install] if (p/'SolidWorks.Interop.sldworks.dll').is_file()),None)
    if not interop: raise FileNotFoundError('Installed SOLIDWORKS PIA not found')
    payload=dict(process_id=int(get(sw,'GetProcessID')),source=str(expected),action=action,**values)
    request=json.dumps(payload,ensure_ascii=False,allow_nan=False)
    if len(request.encode('utf-8'))>MAX_NATIVE_REQUEST_BYTES: raise ValueError('Native request exceeds 1 MiB')
    from scripts import sw_call_series
    sw_call_series.pause()  # 子进程可能超时，之后不得再等待 SOLIDWORKS
    proc=subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-File',str(Path(__file__).with_suffix('.ps1')),'-InteropRoot',str(interop)],input=request,capture_output=True,encoding='utf-8',errors='replace',timeout=int(timeout_seconds),creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    if proc.returncode: raise RuntimeError(proc.stderr.strip() or proc.stdout.strip())
    return json.loads(proc.stdout.lstrip('\ufeff'))


def register_tools(mcp, connect, run_locked, response_enum):
    """注册固定操作集，沿用宿主进程绑定与操作锁。"""
    def run(params,action,timeout_seconds=240,prepare=None,**values):
        def op():
            sw,_=connect(wait_seconds=1)
            if prepare: prepare(sw)
            return invoke_native(sw,params.expected_document_path,action,timeout_seconds=timeout_seconds,**values)
        return run_locked(op,response_enum(params.response_format))

    @mcp.tool(name='solidworks_inspect_native_geometry',annotations={'readOnlyHint':True,'destructiveHint':False})
    def inspect(params:Target)->str:
        """读取实体名称、包围盒、体积、错误和组件变换，不保存。"""
        return run(params,'inspect')

    @mcp.tool(name='solidworks_build_round_sweeps',annotations={'readOnlyHint':False,'destructiveHint':False})
    def build(params:BuildInput)->str:
        """创建原生方程路径圆截面扫描及矩形拉伸；严格规格，无任意表达式，不保存。"""
        path=Path(params.spec_path)
        if not path.is_absolute(): raise ValueError('Absolute spec path required')
        spec=BuildSpec.model_validate_json(path.read_text(encoding='utf-8-sig'))
        return run(params,'build',timeout_seconds=build_timeout_seconds(spec,params.timeout_seconds),dry_run=params.dry_run,spec=spec.model_dump())

    @mcp.tool(name='solidworks_import_step_part',annotations={'readOnlyHint':False,'destructiveHint':False})
    def import_step(params:ImportInput)->str:
        """导入 STEP 为新多实体零件，保存到新文件并恢复导入选项；不改源文件。"""
        src,dst=Path(params.step_path),Path(params.output_path)
        if not src.is_absolute() or not src.is_file() or src.suffix.lower() not in {'.step','.stp'}: raise ValueError('Existing absolute STEP path required')
        if not dst.is_absolute() or dst.exists() or dst.suffix.lower()!='.sldprt' or not dst.parent.is_dir(): raise ValueError('New absolute SLDPRT path in existing directory required')
        def templates(sw):
            # LoadFile4 makes the new part from the default part template; on a fresh install that preference may be
            # empty or point nowhere, and the import fails with swGenericError (1). Same preparation as open_document.
            from scripts.sw_connect import ensure_default_templates
            ensure_default_templates(sw)
        return run(params,'import',prepare=templates,step_path=str(src),output_path=str(dst))

    @mcp.tool(name='solidworks_replace_component_preserving_transform',annotations={'readOnlyHint':False,'destructiveHint':False})
    def replace(params:ReplaceInput)->str:
        """按精确实例名替换一个顶层固定组件（零件或子装配体均可），保留变换并仅校验其余顶层组件；不保存。"""
        path=Path(params.replacement_path)
        if not path.is_absolute() or not path.is_file() or path.suffix.lower() not in {'.sldprt','.sldasm'}: raise ValueError('Existing absolute native component required')
        return run(params,'replace',component_name=params.component_name,replacement_path=str(path),configuration=params.configuration)

    @mcp.tool(name='solidworks_set_face_appearance',annotations={'readOnlyHint':False,'destructiveHint':False})
    def paint_face(params:FaceColorInput)->str:
        """给指定特征上经过给定点的单个面着色（RGB 0..1）并回读；不保存。"""
        return run(params,'paint_face',feature_name=params.feature_name,point_mm=list(params.point_mm),color=list(params.color))

    @mcp.tool(name='solidworks_add_face_decal',annotations={'readOnlyHint':False,'destructiveHint':False})
    def decal(params:DecalInput)->str:
        """把图片作为贴图铺满指定特征上经过给定点的面（Surface 映射）；可旋转、镜像并使用图片透明通道；不保存。

        On flat faces the size is set explicitly. At 0, 90, 180 and 270 degrees (counter-clockwise, seen from
        outside) the picture is fitted to the face exactly; at other angles it keeps its proportions from 0 degrees
        and is enlarged until it covers the face, so its edges are cut off. The answer gives width_mm, height_mm and the model directions
        picture_right and picture_up (before mirroring). The default direction depends on the face normal: set
        picture_up to choose it. A picture that SOLIDWORKS mirrors by itself is laid again (corrected_by_tool).
        On curved faces and some flat ones (oblique to all model axes, tilted by almost 45 degrees, or with surface
        axes turned within the face) the direction cannot be told: SOLIDWORKS then chooses size and direction
        (placement "solidworks_fit"), picture_up is refused and nothing is corrected. Follow the warning and check a rendered view.
        print_area_mm puts the picture into a part of the face, for example where a coplanar neighbour has merged
        with it; the position is read back, and an area beside the face is refused. picture_box_mm in the answer is the
        box of the picture as SOLIDWORKS laid it, including any part that hangs over the face (see warning).
        Add decals last: when a later feature changes the face, SOLIDWORKS keeps the size of the picture but moves it
        to the middle of the changed face, and may mirror it, without an error. solidworks_inspect_decals shows that:
        compare its picture_box_mm and mirrored with the ones returned here; if either differs, clear the decals and
        add them again. picture_right and picture_up are the directions before mirroring."""
        path=Path(params.image_path)
        if not path.is_absolute() or not path.is_file() or path.suffix.lower() not in {'.png','.jpg','.jpeg','.bmp','.tif','.tiff'}: raise ValueError('Existing absolute image path required')
        return run(params,'decal',feature_name=params.feature_name,point_mm=list(params.point_mm),image_path=str(path),rotation_deg=params.rotation_deg,mirror_width=params.mirror_width,mirror_height=params.mirror_height,use_alpha=params.use_alpha,picture_up=None if params.picture_up is None else list(params.picture_up),print_area_mm=None if params.print_area_mm is None else list(params.print_area_mm))

    @mcp.tool(name='solidworks_inspect_decals',annotations={'readOnlyHint':True,'destructiveHint':False})
    def inspect_decals(params:Target)->str:
        """读取当前零件每个贴图现在的实际位置，不修改、不保存。

        One row per decal and face: decal_id (its present number: SOLIDWORKS numbers decals anew after one is
        removed), hidden, use_alpha, image_path, feature_name and face_box_mm of the face, and where the picture lies
        now: width_mm, height_mm, picture_center_mm, picture_box_mm, picture_right and picture_up as seen on the face
        (after mirroring), mirrored, fills_face. Warnings: a picture in the middle of its face that does not fill it (a
        later feature may have changed the face), a picture that hangs over the face or lies beside it. For a picture laid with
        print_area_mm, and to notice a picture that SOLIDWORKS has mirrored, compare picture_box_mm and mirrored with
        the answer of solidworks_add_face_decal. The place cannot be told on curved faces, on some slanted ones and
        for decals laid by hand with projection, cylindrical or spherical mapping: check a rendered view."""
        return run(params,'decals')

    @mcp.tool(name='solidworks_clear_decals',annotations={'readOnlyHint':False,'destructiveHint':True})
    def clear_decals(params:Target)->str:
        """删除当前零件的全部贴图并回读数量；不保存。"""
        return run(params,'clear_decals')

    @mcp.tool(name='solidworks_exclude_reviewed_bodies',annotations={'readOnlyHint':False,'destructiveHint':False})
    def exclude(params:DeleteInput)->str:
        """通过原生删除实体特征排除明确指定的实体，保留可编辑历史，不保存。"""
        if len(set(params.body_names))!=len(params.body_names): raise ValueError('Duplicate body name')
        return run(params,'exclude',body_names=params.body_names,feature_name=params.feature_name)
