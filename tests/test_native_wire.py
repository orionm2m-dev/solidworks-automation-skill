"""原生扫描输入的拒绝边界；不启动 CAD。"""
import re
import unittest
from pathlib import Path
from pydantic import ValidationError
from scripts.sw_native_wire import BuildSpec, Sweep, Box, Target, DecalInput, FaceColorInput, MAX_NATIVE_REQUEST_BYTES
SCRIPTS=Path(__file__).resolve().parents[1].joinpath('scripts')
def source(suffix): return SCRIPTS.joinpath('sw_native_wire'+suffix).read_text(encoding='utf-8')
class NativeWireInputTests(unittest.TestCase):
    def test_line_and_bezier(self):
        s=BuildSpec(sweeps=[dict(name='Wire1',control_points_mm=[[0,0,0],[1,1,0]],diameter_mm=.9)])
        self.assertEqual(s.sweeps[0].diameter_mm,.9)
    def test_code_is_not_a_spec(self):
        with self.assertRaises(ValidationError): BuildSpec(sweeps=[],script='arbitrary')
    def test_duplicate_names(self):
        s=dict(name='Wire1',control_points_mm=[[0,0,0],[1,1,0]],diameter_mm=.9)
        with self.assertRaises(ValidationError): BuildSpec(sweeps=[s,s])
    def test_closed_path(self):
        with self.assertRaises(ValidationError): Sweep(name='Wire1',control_points_mm=[[0,0,0],[0,0,0]],diameter_mm=.9)
    def test_nan(self):
        with self.assertRaises(ValidationError): Sweep(name='Wire1',control_points_mm=[[0,0,0],[float('nan'),1,0]],diameter_mm=.9)
    def test_invalid_color(self):
        with self.assertRaises(ValidationError): Sweep(name='Wire1',control_points_mm=[[0,0,0],[1,1,0]],diameter_mm=.9,color=[1,2,0])
    def test_negative_box(self):
        with self.assertRaises(ValidationError): Box(name='Solid',bounds_mm=[0,0,0,1,-1,1])
    def test_explicit_target_required(self):
        with self.assertRaises(ValidationError): Target()
    def test_decal_requires_face_point_and_finite_values(self):
        base=dict(expected_document_path='C:/part.SLDPRT',feature_name='Label',image_path='C:/label.png')
        self.assertEqual(DecalInput(**base,point_mm=[1,2,3],rotation_deg=90).rotation_deg,90)
        with self.assertRaises(ValidationError): DecalInput(**base)
        with self.assertRaises(ValidationError): DecalInput(**base,point_mm=[1,2])
        with self.assertRaises(ValidationError): DecalInput(**base,point_mm=[1,2,float('inf')])
        with self.assertRaises(ValidationError): DecalInput(**base,point_mm=[1,2,3],rotation_deg=720)
        with self.assertRaises(ValidationError): DecalInput(**base,point_mm=[1,2,3],script='arbitrary')
    def test_decal_picture_up_is_an_optional_non_zero_direction(self):
        base=dict(expected_document_path='C:/part.SLDPRT',feature_name='Label',image_path='C:/label.png',point_mm=[1,2,3])
        self.assertIsNone(DecalInput(**base).picture_up)
        self.assertEqual(DecalInput(**base,picture_up=[0,1,0]).picture_up,(0,1,0))
        for wrong in ([0,0,0],[0,1],[0,float('nan'),1]):
            with self.assertRaises(ValidationError): DecalInput(**base,picture_up=wrong)
    def test_print_area_needs_two_corners(self):
        base=dict(expected_document_path='C:/part.SLDPRT',feature_name='Label',image_path='C:/label.png',point_mm=[1,2,3])
        self.assertIsNone(DecalInput(**base).print_area_mm)
        self.assertEqual(DecalInput(**base,print_area_mm=[0,0,3,10,5,3]).print_area_mm,(0,0,3,10,5,3))
        for wrong in ([0,0,3],[0,0,3,0,0,3],[0,0,3,10,float('inf'),3],[0,0,3,20000,5,3]):
            with self.assertRaises(ValidationError): DecalInput(**base,print_area_mm=wrong)
    def test_print_area_is_checked_before_and_after(self):
        # 区域在修改文档设置之前检查；放置后按面的贴图属性回读位置，不符则删除
        cs=source('.cs')
        block=cs[cs.index('static object AddFaceDecal'):cs.index('static double[] PictureBox')]
        self.assertLess(block.index('DecalPlacement.Fit(place'),block.index('SetUserPreferenceToggle(store'))
        self.assertLess(block.index('covered<DecalPlacement.Nothing'),block.index('SetUserPreferenceToggle(store'))
        # 贴图创建之后的任何失败都删除新贴图，并说明零件中是否还留有它
        for text in ('Decal count readback mismatch','Decal size readback mismatch','Decal direction readback mismatch','Decal position readback mismatch','PutDecal(d,face,r,place,true'):
            self.assertLess(block.index('try{\n  IFaceDecalProperties laid;var stored=PutDecal('),block.index(text)); self.assertLess(block.index(text),block.index('}catch(Exception e){throw new Exception(e.Message+(DropNew(d,before)?'))
        self.assertIn('ext.GetDecalsCount()>before',block);self.assertIn('Max(q=>((IDecal)q).DecalID)',block)
        self.assertIn('if(shown==null||DecalPlacement.Miss(shown,target,place.width,place.height)>DecalPlacement.Tolerance)',block)
        self.assertIn('r.print_area_mm.Select(q=>q/1000).ToArray()',block)
        self.assertIn('material.XPosition=flip?-place.shift[0]:place.shift[0];material.YPosition=place.shift[1];',cs)
    def test_inspecting_decals_changes_nothing(self):
        cs=source('.cs')
        block=cs[cs.index('static object[] DecalRows'):cs.index('public static string Run')]
        for call in ('DeleteDecal','AddDecal','SetUserPreference','ForceRebuild','GraphicsRedraw','CreateDecal'): self.assertNotIn(call,block)
    def test_decals_are_paired_with_face_properties_by_number(self):
        # GetDecals 倒序，面的贴图属性升序：必须先按序号排序，并核对图片文件与宽高比
        cs=source('.cs')
        block=cs[cs.index('static object[] DecalRows'):cs.index('public static string Run')]
        self.assertIn('OrderBy(q=>((IDecal)q).DecalID)',block)
        self.assertIn('index>=0&&laid.Length==mates.Length?laid[index]:null',block)
        self.assertIn('DecalPlacement.State(DecalPlacement.Miss(shown,middle,full.width,full.height),covered,material.XPosition,material.YPosition)',block)
        for state in ('full','middle','beside','beyond'): self.assertIn(f'state=="{state}"',block)
        self.assertIn('mine.TextureFilename,material.TextureFilename',block)
        # 位置公式只对 Surface 映射实测过；一行读取失败不能丢掉其余贴图
        self.assertLess(block.index('material.MappingType!=0'),block.index('try{return Describe('))
    def test_decal_size_is_explicit_and_read_back(self):
        # 自动铺满只用于方向无法确定的面；宽高必须从文档中的贴图回读
        cs=source('.cs')
        block=cs[cs.index('static IRenderMaterial PutDecal'):cs.index('public static string Run')]
        self.assertIn('material.FitHeight=place==null;material.FitWidth=place==null;',block)
        self.assertIn('Decal size readback mismatch',block)
        # 拒绝 picture_up 必须发生在修改文档设置之前
        self.assertLess(block.index('Placement(face,r.rotation_deg,r.picture_up)'),block.index('SetUserPreferenceToggle(store'))
        self.assertIn('FirstOrDefault(x=>x.DecalID==id)',block)
    def test_mirrored_decal_is_laid_again_and_checked(self):
        # SOLIDWORKS 可能自行左右翻转图片：先删除再反向放置，并回读方向
        cs=source('.cs')
        block=cs[cs.index('static object AddFaceDecal'):cs.index('public static string Run')]
        self.assertLess(block.index('ext.DeleteDecal('),block.index('PutDecal(d,face,r,place,true,out laid)'))
        self.assertIn('Decal direction readback mismatch',block)
        self.assertIn('corrected_by_tool=turned',block)
        # 数值由 test_decal_placement.py 检查；这里保证这些函数确实被使用
        self.assertIn('turned=place!=null&&flipped;',block)
        self.assertIn('if(turned){',block)
        self.assertIn('if(place!=null&&!DecalPlacement.Laid(',block)
        self.assertIn('material.RotationAngle=DecalPlacement.AppliedAngle(angle,flip);material.WidthMirror=DecalPlacement.AppliedMirror(r.mirror_width,flip);',cs)
    def test_face_colour_requires_point_and_unit_rgb(self):
        base=dict(expected_document_path='C:/part.SLDPRT',feature_name='Fillet1',point_mm=[0,1,2])
        self.assertEqual(FaceColorInput(**base,color=[0,.5,1]).color,(0,.5,1))
        with self.assertRaises(ValidationError): FaceColorInput(**base,color=[0,128,255])
        with self.assertRaises(ValidationError): FaceColorInput(**base)
        self.assertIn('Face colour readback mismatch',source('.cs'))
    def test_decal_binds_one_face_and_reads_counts_back(self):
        # 贴图只绑定经过给定点的面，并回读文档与面的贴图数量
        cs=source('.cs')
        block=cs[cs.index('static object AddFaceDecal'):cs.index('public static string Run')]
        self.assertIn('PickFace(d,r.feature_name,r.point_mm)',block)
        self.assertIn('Decal count readback mismatch',block)
        self.assertIn('swStoreImagesWithModel',block)
        self.assertIn('No face of the feature passes through the point',cs)
    def test_replace_compares_top_level_components(self):
        # 子装配体替换为零件时嵌套组件数会变化，替换前后只能比较顶层组件
        cs=source('.cs')
        block=cs[cs.index('r.action=="replace"'):cs.index('Unsupported operation')]
        self.assertIn('GetComponents(true)',cs)
        self.assertIn('TopComponents(d)',block)
        self.assertNotIn('Components(d)',block.replace('TopComponents(d)',''))
    def test_every_python_action_is_handled_natively(self):
        # Python 注册的每个操作都必须在 C# 子进程中有对应分支，避免落到 Unsupported operation
        actions=set(re.findall(r"run\(params,'([a-z_]+)'",source('.py')))
        self.assertEqual(actions,{'inspect','build','import','replace','paint_face','decal','decals','clear_decals','exclude'})
        handled=set(re.findall(r'r\.action=="([a-z_]+)"',source('.cs')))
        self.assertLessEqual(actions,handled)
    def test_only_import_requests_save(self):
        # 未请求保存的操作不能返回 saved=false 冒充保存失败；只有导入在真正保存后写 saved=true
        cs=source('.cs')
        self.assertIn('{"save_requested",r.action=="import"}',cs)
        self.assertNotIn('{"saved",false}',cs)
        self.assertEqual(cs.count('result["saved"]=true'),1)
        block=cs[cs.index('r.action=="import"){'):cs.index('r.action=="exclude"')]
        self.assertIn('result["saved"]=true',block)
    def test_active_object_fallback_requires_same_pid(self):
        # 2026 实例可能只注册标准活动对象；回退时仍须核对 PID，拒绝连接其他实例
        cs=source('.cs')
        block=cs[cs.index('static ISldWorks Bind(int pid)'):cs.index('static IModelDoc2 Guard(')]
        self.assertIn('if(pid<=0)throw',block)
        self.assertIn('"!SolidWorks_PID_"+pid',block)
        self.assertIn('if(sw.GetProcessID()!=pid)throw new Exception("PID mismatch")',block)
        self.assertIn('Marshal.GetActiveObject("SldWorks.Application");if(active.GetProcessID()==pid)return active;',block)
    def test_powershell_reads_bounded_utf8_stdin(self):
        # 请求走 UTF-8 标准输入，两端字节上限一致；短 Base64 入口保留兼容
        ps,py=source('.ps1'),source('.py')
        self.assertNotIn('[Parameter(Mandatory=$true)][string]$InputBase64',ps)
        self.assertIn('[Console]::In.ReadToEnd()',ps)
        self.assertIn('[Console]::InputEncoding=New-Object System.Text.UTF8Encoding($false)',ps)
        self.assertIn('-gt %d'%MAX_NATIVE_REQUEST_BYTES,ps)
        self.assertIn('[NativeWireTools]::Run($request)',ps)
        self.assertNotIn("'-InputBase64'",py)
        self.assertIn('input=request',py)
if __name__=='__main__':unittest.main()
