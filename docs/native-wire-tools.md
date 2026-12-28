# 原生圆截面路径与机械导入（pilot）

这些工具使用本机 SOLIDWORKS PIA，不执行调用方代码。每次操作都要求保存的目标文档完整路径和宿主 MCP 选定的 PID；通过宿主操作锁串行化。不运行新的 SOLIDWORKS 实例。原生子进程优先使用 PID 命名的 ROT 条目；对于只注册标准活动对象的 2026 实例，回退后仍必须核对相同 PID，拒绝连接其他实例。

- `solidworks_inspect_native_geometry`：读取实体名称、体积、包围盒和组件变换。
- `solidworks_build_round_sweeps`：在空的已保存零件中建立圆截面原生扫描。路径是 2 点直线或 3–6 点 Bezier；JSON 数值经验证后转换为方程，不接受任意表达式。可建立独立矩形拉伸。先 `dry_run=true`。要求毫米单位，检查路径实测长度、矩形包围盒和重建。不会自动保存。
- `solidworks_import_step_part`：导入到新的多实体 SLDPRT；恢复全局导入选项，拒绝覆盖，返回每个实体供审查。原始目标文档不保存。
- `solidworks_replace_component_preserving_transform`：只支持唯一的顶层固定实例，零件或子装配体均可，也可用零件替换子装配体；替换前后只比较顶层组件，保持变换和其他顶层组件引用，不保存。
- `solidworks_set_face_appearance`：给指定特征上经过给定点的单个面着色并回读，不保存。
- `solidworks_add_face_decal`：把图片作为贴图铺满指定特征上经过给定点的面（Surface 映射），可旋转、镜像、使用透明通道；平面上显式设置并回读宽高，0/90/180/270° 时正好铺满，其他角度保持比例并放大到盖住整个面（边缘被裁切），返回 `width_mm`、`height_mm` 以及图片右、上方向（模型坐标），`picture_up` 可指定图片上方向；SOLIDWORKS 自行左右翻转的图片会被删除并反向重放（`corrected_by_tool`）；曲面与部分平面（对三个模型轴都倾斜、倾角接近但不等于 45°、或曲面参数方向在面内转过一定角度）无法确定方向，仍由 SOLIDWORKS 自动铺满且不作翻转修正，也不接受 `picture_up`（`placement: "solidworks_fit"`），须按 `warning` 查看渲染图；贴图应最后添加：之后的特征若改变该面，SOLIDWORKS 会不报错地把图片移到新的面中心（显式设置的尺寸不变，自动铺满的会改变），还可能将其翻转；用 `solidworks_inspect_decals` 检查，不符时清除并重新添加；回读文档与面的贴图数量，不保存。
- `solidworks_add_face_decal` 的 `print_area_mm`：只在面的一部分内打印。给出区域的两个对角点 `[x1,y1,z1,x2,y2,z2]`（模型坐标，毫米），两点都必须在面上，区域的边沿图片的右、上方向。面与模型平面平行且图片旋转 0/90/180/270° 时，可直接使用面上任意与坐标轴平行的矩形（例如 `face_box_mm`）；图片斜放时须给出同样倾斜的矩形的对角点，否则按倾斜方向解释并给出 `warning`。图片会拉伸到该区域，区域比例应与图片一致。适用于相邻特征共面合并后变大的面。放置后按面的贴图属性回读位置；任何回读不符都会删除新贴图并报错，错误信息说明零件中是否还留有该贴图；按面的显示网格计算图片落在面上的面积比例（包括缺口和孔洞）：完全不在面上则拒绝，部分超出则裁切并给出 `warning`。返回的 `picture_box_mm` 是图片放置后的包围盒，包含超出面的部分。曲面和方向无法确定的面不接受该参数。
- `solidworks_inspect_decals`：只读，逐个返回贴图现在的实际位置（`picture_box_mm`、`width_mm`、`height_mm`、中心、右和上方向、`mirrored`、`fills_face`、`hidden`、`use_alpha`）以及所在的面。实测（SOLIDWORKS 2026）：面被后续特征改变后，图片保持原尺寸并随面的中心移动，超出部分被裁切，SOLIDWORKS 不报错；位于面中心但尺寸与面不同、部分超出面，或完全不在面上（面外或孔洞处）的贴图带 `warning`；用 `print_area_mm` 放置的贴图以及可能被翻转的贴图，应将 `picture_box_mm` 与 `mirrored` 同添加时的返回值比较，不同则清除后重新添加（`solidworks_clear_decals` 会删除全部贴图，应先保留本次结果，再逐个重新添加）。两个工具的 `picture_right`、`picture_up` 含义不同：添加时为镜像前的方向，检查时为面上实际看到的方向。曲面、部分斜面以及手工以投影、圆柱、球面映射放置的贴图无法确定位置，须查看渲染图。`decal_id` 只是当前序号，删除贴图后会重新编号。
- `solidworks_clear_decals`：删除当前零件的全部贴图并回读数量，不保存。
- `solidworks_exclude_reviewed_bodies`：按已审查的精确实体名称建立 DeleteBody 特征，保留原始导入历史，不保存。

## 规格

```json
{"sweeps":[{"name":"Wire1","control_points_mm":[[0,0,0],[0,3,0],[3,5,0],[5,5,0]],"diameter_mm":0.9,"color":[1,0,0]}],"boxes":[]}
```

失败可能留下未保存的部分特征，必须审查，不能盲目重试。不会覆盖或删除既有特征。模型仅提供几何，不证明线束工艺、压接适配、绝缘性能、拉脱力或原生 SOLIDWORKS Routing 许可证。

结果中的 `save_requested` 表示本次操作是否请求保存。检查、预演、扫描、替换、单面着色、贴图、清除贴图和实体排除不会返回表示保存失败的 `saved=false`；STEP 导入成功保存后返回 `save_requested=true, saved=true`。真正的保存失败仍返回执行错误，人工复核要求保留。

MCP 与原生子进程使用 UTF-8 标准输入传递 JSON，请求上限为 1 MiB；64 条高精度路径和中文路径不会占用 Windows 命令行长度。短请求的 `-InputBase64` 调用保留兼容。

验证：输入拒绝测试不启动 CAD；真实 SOLIDWORKS 版本和操作证据应单独记录。当前能力为 pilot，发布前需几何与视觉复核。
## 实机验证

原作者记录（SOLIDWORKS 2026 SP4.1 / Python 3.10）：已验证 38 个独立实体的扫描和拉伸、STEP 多实体导入、指定实体排除、固定组件替换及保存后重开。路径长度、盒体范围、组件变换已回读；导出实体通过辅助 B-Rep 检查。输入测试 8 项通过；安装集成的目标文档/进程回归 42 项及 23 个子测试通过。未测试其他 SOLIDWORKS 版本。能力仍为 pilot。

维护者复核（2026-10-17，SOLIDWORKS 2026 SP01.1，Revision 34.1.1 / Python 3.12）：通过真实 MCP 注册工具、PowerShell 和本机 PIA 完成直线/Bezier 扫描、矩形拉伸、STEP 多实体导入、实体排除、固定组件替换及保存重开。直线长度 10 mm，Bezier 实测 17.216903638 mm，理论采样 17.216903179 mm；盒体体积 500 mm³。已确认未请求保存的操作没有改写磁盘文件，导入的三个全局选项均恢复。测试仅关闭自身创建的文档和进程。

上述两条记录和下面的实机回归脚本不覆盖单面着色、贴图、清除贴图，也不覆盖用零件替换子装配体；这些操作的实机证据需单独记录。

安装测试依赖并确认没有用户 CAD 实例后，可手动运行实机回归。第二个参数必须是不存在的输出目录；脚本会启动自己的 2026 实例、创建独立测试模型并输出 JSON 报告和 BMP 预览。该脚本不属于自动化 `pytest` 收集，不会在普通 CI 中启动 CAD。

```powershell
python tests/manual_native_wire_2026.py "E:\path\solidworks-automation-skill" "E:\cad-tests\native-wire-new-run"
```

实体 RGB 随审查结果返回；创建后立即回读。AP203 导出不包含颜色，预览可以使用已核验的实体 RGB，但必须记录颜色来源，不能宣称 AP203 包含外观。

实机实体颜色回读存在 8 位量化（例如输入 0.70 回读 178/255），因此颜色验收允许一个 8 位步长；这不放宽几何尺寸检查。
