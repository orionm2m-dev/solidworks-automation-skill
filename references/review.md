# 结果自审查参考

## 必做检查

生成、修改或导出 SolidWorks 文件后，至少检查：

1. COM 调用返回值不是 `None`，关键特征对象创建成功。
2. `save_document()`、`session.save()`、`session.export()` 返回成功。
3. 输出 `.sldprt` / `.sldasm` / `.slddrw` / `.step` / `.stl` 等文件真实存在且大小合理。
4. 模型已重建：`model.ForceRebuild3(False)`。
5. 模型已缩放到适合窗口：`model.ViewZoomtofit2()`。
6. 至少导出一张等轴测 BMP，复杂模型导出前视、俯视、右视。

## 结构化自审查报告

```python
import sys
sys.path.insert(0, r"SKILL_DIR/scripts")

from sw_review import run_review

model.ForceRebuild3(False)
report, report_path = run_review(
    model,
    r"C:\temp\solidworks_review",
    basename="model",
    views=("isometric", "front", "top", "right"),
    expected_outputs=[r"C:\temp\model.sldprt", r"C:\temp\model.step"],
)
print(report_path)
print(report["checks"])
```

`run_review()` 会输出：

- 多视角 BMP 预览图。
- `*_review_report.json` 结构化报告。
- `*_review_summary.md` 可读摘要，适合贴到交付说明、Issue 或 PR。
- `evaluation.status`：`pass` / `warn` / `fail`。
- `evaluation.score`：规则评分，满分 100。
- `evaluation.issues`：机器可读的问题列表。
- `evaluation.recommendations`：修复建议。
- `checks.previews_created`：预览图是否生成。
- `checks.previews_not_blank`：预览图是否疑似非空白。
- `checks.expected_outputs_exist`：期望输出文件是否真实存在且大小大于 0。
- `checks.feature_summary_available`：是否能读取特征树摘要。

注意：结构化报告只能抓明显失败，不能替代人工或视觉模型对几何意图的判断。

制造级任务还必须单独输出机器可读规格证据，例如：

```json
{
  "cad_spec": {
    "envelope_mm": {"length": 60, "width": 40, "thickness": 12},
    "holes": [
      {"diameter_mm": 10, "count": 1, "positions_xy_mm": [[0, 0]]},
      {"diameter_mm": 4, "count": 4, "positions_xy_mm": [[-24, -14], [24, -14], [-24, 14], [24, 14]]}
    ]
  },
  "measurement_source": "SolidWorks API/B-Rep/参数回读",
  "units": "mm"
}
```

任务中明确给出外形或孔径，但交付物没有独立 JSON 证据时，Reviewer Gate 必须失败；Codex 的文字总结和“执行器自报通过”不能替代证据。孔数量、孔位、边距、中心距、圆角、壁厚和装配自由度也应按任务逐项记录。

复杂孔槽使用 `collect_geometry_measurements()` 时还会输出：

- `hole_groups`：按空间轴线归并的孔段。
- `compound_holes`：同轴但直径不同的沉孔/复合孔候选。
- `slot_arc_candidates`：内部圆柱面具有多条边界边的槽端圆弧，不计入圆孔数量。
- `validate_hole_positions()`：按孔轴线距离和孔径公差逐孔验收。

```python
from sw_review import collect_geometry_measurements, validate_hole_positions

measurements = collect_geometry_measurements(model)
position_checks = validate_hole_positions(
    measurements,
    [{"id": "H1", "diameter_mm": 8, "position_mm": [20, 20, 0]}],
    position_tolerance_mm=0.1,
    diameter_tolerance_mm=0.05,
)
assert position_checks["status"] == "pass"
```

注意：圆柱面 B-Rep 可以证明孔径、轴线和圆柱段长度，但不能单独可靠区分盲孔/通孔。盲孔深度、沉头角度和孔型必须与 `sw_hole_features.py` 返回的创建参数证据或特征定义回读交叉验证。

## 命令行一键审查

```bash
python scripts/sw_review.py ^
  --file C:\temp\model.sldprt ^
  --output-dir C:\temp\solidworks_review ^
  --basename model ^
  --expected C:\temp\model.sldprt ^
  --expected C:\temp\model.step
```

返回码：

- `0`：`pass` 或 `warn`，报告已生成。
- `1`：传入 `--fail-on-warn` 且状态为 `warn`。
- `2`：`fail`，存在必须修复的问题。

## 目视自查清单

- 主体是否出现在画面中，是否为空白或只剩草图。
- 关键部件是否齐全，例如车轮、孔、轴、外壳、支架、BOM 表等。
- 特征树成功的切除/孔/槽是否在预期表面真实可见；`feature is not None` 不等于几何意图正确。
- 比例是否明显错误，例如毫米误当米导致模型巨大。
- 方向是否正确，例如轮子是否在侧面而不是车顶。
- 部件是否明显重叠、悬空、穿模或缺少约束。
- 文件名、输出目录、导出格式是否符合用户要求。

## 发现问题时

1. 不要只报告“文件已保存”。
2. 先定位是草图、选择、拉伸方向、单位、基准面还是导出失败。
3. 修改脚本后重新生成并再次导出预览图。
4. 最终回复中说明已检查的预览图和仍有限制的地方。


## 定向局部预览（原生 API，pilot）

`solidworks_review_active` 可选 `views` 与 `zoom_box_mm`；只要提供其中一个，就必须提供
严格正整数 `process_id`、已保存的 `expected_document_path` 和父目录已存在的全新绝对
`output_dir`。`views` 是不重复的标准视图名列表（如 `isometric/front/right`）；
`zoom_box_mm` 顺序为 `[xmin,ymin,zmin,xmax,ymax,zmax]`，模型坐标、毫米，每轴最小值小于最大值。
新模式只输出 BMP 和 JSON，不执行原有全模型测量或重建。未提供新参数时默认完整审查行为不变。

每个视角先调用 `ShowNamedView2`，再通过 `ActiveView.Orientation3` 与
`MathPoint.MultiplyTransform` 转换包围盒的八个角点；由视向坐标的极值得到
`ViewZoomTo2` 的六个米单位参数。不能在等轴测下直接传入模型包围盒的两个对角点。
依据：[官方 Zoom to Region 示例](https://help.solidworks.com/2021/English/api/sldworksapi/Zoom_to_Region_Example_VB.htm)
及 [ViewZoomTo2](https://help.solidworks.com/2023/english/api/sldworksapi/SolidWorks.Interop.sldworks~SolidWorks.Interop.sldworks.IModelDoc2~ViewZoomTo2.html)。
安装类型库确认该方法是六个 DOUBLE 输入、VOID 返回；导出使用 `SaveBMP` 的 BOOL 返回。

SOLIDWORKS 把缩放区域放在窗口可见部分（特征树右侧）的中央，而 `SaveBMP` 以整个窗口为中心，直接导出会偏移并裁掉一侧。
因此 `scripts/sw_view_frame.py` 在缩放之后再设置 `Scale2` 与 `Translation3`，使区域或整个模型位于图片正中。给出 `zoom_box_mm` 时，
较紧的方向每边留出约 1 %；整个模型保持“适合窗口”的比例，仅当图片比窗口窄时才缩小。

报告记录每张图的视角、实际视向包围盒、调用返回状态，以及前后 `needs_save` 和共享读取的
文件 SHA256。只修改显示方向、缩放与选择状态；不保存、不重建、不自动重试，最终保留最后一个
请求视角。显示变化可能改变 dirty 标志，报告会如实保留。`ViewZoomTo2` 的返回不证明区域
可见或无遮挡，仍须查看实际 BMP；单元测试不代表本机实时资格验证，也不证明几何或 DFM。
