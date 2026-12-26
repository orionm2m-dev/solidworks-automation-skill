using System;
using System.IO;
using System.Linq;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Web.Script.Serialization;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swconst;

// 平面贴图的方向与尺寸；不依赖 SOLIDWORKS 类型，测试可单独编译。
// SOLIDWORKS 2026 实测：自动铺满（FitWidth/FitHeight）会在其他特征改变实体后互换宽高，旋转时还会使图片变形；
// 显式宽高则精确。角度为 0 时的方向与建模历史无关：按外法向的最大分量取所在侧的右、上方向，
// 再取曲面 ±U/±V 四个转向中最接近者。
public static class DecalPlacement {
 public class Result { public double[] right,up; public double width,height,angle_deg; }
 // 法向分量接近相等、或四个转向难分高下时不作推断。
 const double SameSide=0.02,Margin=0.05,MinAlignment=0.85;
 static double Dot(double[] a,double[] b){return a[0]*b[0]+a[1]*b[1]+a[2]*b[2];}
 static double[] Cross(double[] a,double[] b){return new[]{a[1]*b[2]-a[2]*b[1],a[2]*b[0]-a[0]*b[2],a[0]*b[1]-a[1]*b[0]};}
 static double[] Mix(double[] a,double p,double[] b,double q){return new[]{a[0]*p+b[0]*q,a[1]*p+b[1]*q,a[2]*p+b[2]*q};}
 static double[] Tidy(double[] a){return a.Select(q=>Math.Round(q,9)+0.0).ToArray();}
 static double[] Unit(double[] a){double l=Math.Sqrt(Dot(a,a));return l<1e-9?null:Mix(a,1/l,a,0);}
 // 分数最高且领先足够的转向；否则 -1。
 static int Best(double[] score){int i=Array.IndexOf(score,score.Max());return score.Where((q,k)=>k!=i).Max()>score[i]-Margin?-1:i;}
 // 所在侧（0=X,1=Y,2=Z）对应的转向：0..3 为 +U,-U,+V,-V。只看右方向与同时看右、上方向必须一致。
 static double[] SideRight(double[] n,int side){double g=Math.Sign(n[side]);return side==2?new double[]{1,0,0}:side==1?new double[]{-g,0,0}:new double[]{0,g,0};}
 static int Turn(double[] n,double[][] turns,int side){
  double g=Math.Sign(n[side]);var right=SideRight(n,side);var up=side==2?new double[]{0,g,0}:new double[]{0,0,1};
  int one=Best(turns.Select(t=>Dot(t,right)).ToArray()),both=Best(turns.Select(t=>Dot(t,right)+Dot(Cross(n,t),up)).ToArray());return one==both?one:-1;
 }
 // 回读的贴图角度（顺时针）与镜像标志是否等于所求的角度（逆时针）与宽、高镜像；两者都相对于 0° 时的右、上方向。
 public static bool Laid(double storedAngle,bool storedMirror,double angleDeg,bool mirrorWidth,bool mirrorHeight){
  double q=storedAngle*Math.PI/180,t=angleDeg*Math.PI/180,m=storedMirror?-1:1,w=mirrorWidth?-1:1,h=mirrorHeight?-1:1;
  return m*w*(Math.Cos(q)*Math.Cos(t)-Math.Sin(q)*Math.Sin(t))>1-1e-6&&h*(Math.Cos(q)*Math.Cos(t)-Math.Sin(q)*Math.Sin(t))>1-1e-6;
 }
 // SOLIDWORKS 是否自行左右翻转了图片。
 public static bool Flipped(bool storedMirror,bool mirrorWidth,bool mirrorHeight){return storedMirror!=(mirrorWidth!=mirrorHeight);}
 // 应写入贴图的角度与左右镜像；flip 用于会被 SOLIDWORKS 翻转的面：左右镜像取反、角度取负即可抵消。
 public static double AppliedAngle(double angleDeg,bool flip){return flip&&angleDeg!=0?360-angleDeg:angleDeg;}
 public static bool AppliedMirror(bool mirrorWidth,bool flip){return mirrorWidth!=flip;}
 // normal 为面的外法向；spanU/spanV 为面沿曲面参数方向的长度；picture_up 可为空。无法确定方向时返回 null。
 public static Result Resolve(double[] normal,double[] u,double[] v,double spanU,double spanV,double rotationDeg,double[] pictureUp){
  var n=Unit(normal);u=Unit(u);v=Unit(v);if(n==null||u==null||v==null||Math.Abs(Dot(u,v))>1e-4||Math.Abs(Dot(u,n))>1e-4||Math.Abs(Dot(v,n))>1e-4)return null;
  var size=n.Select(q=>Math.Abs(q)).ToArray();double most=size.Max();var turns=new[]{u,Mix(u,-1,u,0),v,Mix(v,-1,v,0)};
  // 恰好 45° 时实测取 Z 侧；仅仅接近时，各候选侧必须给出同一转向。
  var sides=Math.Abs(size[2]-Math.Max(size[0],size[1]))<1e-6?new[]{2}:Enumerable.Range(0,3).Where(i=>size[i]>most-SameSide).ToArray();
  var picks=sides.Select(i=>Turn(n,turns,i)).ToArray();
  int pick=picks[0];if(pick<0||picks.Any(q=>q!=pick))return null;var right=turns[pick];int index=pick/2;
  // 三个方向都倾斜的面：转向偏离该侧方向较大时，实测出现过差 90° 的情况，不作推断。面与某模型轴平行且曲面参数沿该轴时始终可靠。
  bool along=Enumerable.Range(0,3).Any(i=>size[i]<1e-6&&(Math.Abs(u[i])>1-1e-6||Math.Abs(v[i])>1-1e-6));
  if(!along&&sides.Any(i=>Dot(right,SideRight(n,i))<MinAlignment))return null;
  var top=Cross(n,right);double angle=rotationDeg;
  if(pictureUp!=null){double a=Dot(pictureUp,right),b=Dot(pictureUp,top);if(Math.Sqrt(a*a+b*b)<1e-3*Math.Sqrt(Dot(pictureUp,pictureUp)))throw new Exception("picture_up is perpendicular to the face");angle+=Math.Atan2(-a,b)*180/Math.PI;}
  angle%=360;if(angle<0)angle+=360;if(angle>360-1e-9)angle=0;
  double t=angle*Math.PI/180,c=Math.Cos(t),s=Math.Sin(t),w=index==0?spanU:spanV,h=index==0?spanV:spanU;
  // 直角：宽高正好等于面；其他角度：保持 0° 时的宽高比，整体放大到盖住整个面。
  double off=angle%180,width=w,height=h;
  if(Math.Abs(off-90)<.01){width=h;height=w;}
  else if(off>.01&&off<179.99){double k=Math.Max((Math.Abs(w*c)+Math.Abs(h*s))/w,(Math.Abs(w*s)+Math.Abs(h*c))/h);width=w*k;height=h*k;}
  return new Result{right=Tidy(Mix(right,c,top,s)),up=Tidy(Mix(top,c,right,-s)),width=width,height=height,angle_deg=angle};
 }
}

// 仅由 MCP 的持锁入口调用；没有任意脚本或 COM 方法执行接口。
public static class NativeWireTools {
 public class Sweep { public string name; public double[][] control_points_mm; public double diameter_mm; public double[] color; }
 public class Box { public string name; public double[] bounds_mm,color; }
 public class Spec { public Sweep[] sweeps; public Box[] boxes; }
 public class Request { public int process_id; public string source,action,step_path,output_path,component_name,replacement_path,configuration,feature_name,image_path; public string[] body_names; public bool dry_run,use_alpha,mirror_width,mirror_height; public double rotation_deg; public double[] point_mm,color,picture_up; public Spec spec; }
 static JavaScriptSerializer json=new JavaScriptSerializer {MaxJsonLength=int.MaxValue};
 [DllImport("ole32.dll")] static extern int GetRunningObjectTable(int reserved,out System.Runtime.InteropServices.ComTypes.IRunningObjectTable table);
 [DllImport("ole32.dll")] static extern int CreateBindCtx(int reserved,out System.Runtime.InteropServices.ComTypes.IBindCtx context);
 static bool Same(string a,string b){return string.Equals(Path.GetFullPath(a),Path.GetFullPath(b),StringComparison.OrdinalIgnoreCase);}
 static ISldWorks Bind(int pid){
  if(pid<=0)throw new Exception("Requested process unavailable");
  System.Runtime.InteropServices.ComTypes.IRunningObjectTable table;System.Runtime.InteropServices.ComTypes.IBindCtx context;
  GetRunningObjectTable(0,out table);CreateBindCtx(0,out context);
  System.Runtime.InteropServices.ComTypes.IEnumMoniker en;table.EnumRunning(out en);var ms=new System.Runtime.InteropServices.ComTypes.IMoniker[1];
  while(en.Next(1,ms,IntPtr.Zero)==0){string name;ms[0].GetDisplayName(context,null,out name);if(name!="SolidWorks_PID_"+pid&&name!="!SolidWorks_PID_"+pid)continue;object obj;table.GetObject(ms[0],out obj);var sw=(ISldWorks)obj;if(sw.GetProcessID()!=pid)throw new Exception("PID mismatch");return sw;}
  // @brief 部分 2026 实例仅注册标准活动对象；只有 PID 与宿主完全一致才允许使用。
  try{var active=(ISldWorks)Marshal.GetActiveObject("SldWorks.Application");if(active.GetProcessID()==pid)return active;}
  catch(COMException){}
  throw new Exception("Requested process unavailable");
 }
 static IModelDoc2 Guard(ISldWorks sw,string path){var d=(IModelDoc2)sw.ActiveDoc;if(d==null||string.IsNullOrEmpty(d.GetPathName())||!Same(d.GetPathName(),path))throw new Exception("Active document target mismatch");return d;}
 static IBody2[] Bodies(IModelDoc2 d){return ((object[])((IPartDoc)d).GetBodies2(-1,false)??new object[0]).Cast<IBody2>().ToArray();}
 static IComponent2[] Components(IModelDoc2 d){return ((object[])((IAssemblyDoc)d).GetComponents(false)??new object[0]).Cast<IComponent2>().ToArray();}
 static IComponent2[] TopComponents(IModelDoc2 d){return ((object[])((IAssemblyDoc)d).GetComponents(true)??new object[0]).Cast<IComponent2>().ToArray();}
 static double[] Bounds(IBody2 b){return ((double[])b.GetBodyBox()).Select(v=>v*1000).ToArray();}
 static double[] BodyColor(IBody2 b){var c=b.MaterialPropertyValues2 as double[];return c!=null&&c.Length>=3&&c.Take(3).All(v=>v>=0&&v<=1)?c.Take(3).ToArray():null;}
 static object BodyRow(IBody2 b){var m=b.GetMassProperties(1) as double[];return new {name=b.Name,type=b.GetType(),color=BodyColor(b),bounds_mm=Bounds(b),volume_mm3=m==null?0:m[3]*1e9,face_count=b.GetFaceCount()};}
 static object ComponentRow(IComponent2 c){return new{name=c.Name2,path=c.GetPathName(),suppression=c.GetSuppression(),fixed_component=c.IsFixed(),transform=(double[])c.Transform2.ArrayData};}
 static object Document(IModelDoc2 d){return new{title=d.GetTitle(),path=d.GetPathName(),type=d.GetType()};}
 static IEnumerable<IFeature> Features(IModelDoc2 d){for(var f=(IFeature)d.FirstFeature();f!=null;f=(IFeature)f.GetNextFeature())yield return f;}
 static void Paint(IFeature f,string name,double[] rgb){f.Name=name;var faces=f.GetFaces() as object[];if(faces==null||faces.Length==0)throw new Exception("Feature has no faces: "+name);var b=(IBody2)((IFace2)faces[0]).GetBody();b.Name=name;b.MaterialPropertyValues2=new[]{rgb[0],rgb[1],rgb[2],.55,.85,.25,.25,0.0,0.0};var actual=BodyColor(b);if(actual==null||actual.Zip(rgb,(a,c)=>Math.Abs(a-c)).Max()>1.0/255+1e-9)throw new Exception("Body colour readback mismatch");}
 static double Choose(int n,int k){double c=1;for(int i=1;i<=k;i++)c=c*(n+1-i)/i;return c;}
 static double[] Point(double[][] p,double t){int n=p.Length-1;var q=new double[3];for(int i=0;i<=n;i++)for(int a=0;a<3;a++)q[a]+=p[i][a]*Choose(n,i)*Math.Pow(1-t,n-i)*Math.Pow(t,i);return q;}
 static double Length(double[][] p){double len=0;var q=p[0];for(int i=1;i<=2000;i++){var r=Point(p,i/2000.0);len+=Math.Sqrt(q.Zip(r,(a,b)=>(a-b)*(a-b)).Sum());q=r;}return len;}
 static string Equation(double[][] p,int axis){int n=p.Length-1;return string.Join("+",Enumerable.Range(0,n+1).Select(i=>"("+(p[i][axis]*Choose(n,i)).ToString("R",System.Globalization.CultureInfo.InvariantCulture)+")*(1-t)^"+(n-i)+"*t^"+i));}
 static object BuildSweep(IModelDoc2 d,Sweep s){
  d.ClearSelection2(true);var sk=d.SketchManager;sk.Insert3DSketch(true);
  ISketchSegment segment;
  if(s.control_points_mm.Length==2){var a=s.control_points_mm[0];var b=s.control_points_mm[1];segment=(ISketchSegment)sk.CreateLine(a[0]/1000,a[1]/1000,a[2]/1000,b[0]/1000,b[1]/1000,b[2]/1000);}
  else segment=(ISketchSegment)sk.CreateEquationSpline2(Equation(s.control_points_mm,0),Equation(s.control_points_mm,1),Equation(s.control_points_mm,2),"0","1",false,0,0,0,true,true);
  if(segment==null)throw new Exception("Path creation failed: "+s.name);
  sk.Insert3DSketch(true);double measured=segment.GetLength()*1000,expected=Length(s.control_points_mm);
  if(Math.Abs(measured-expected)>Math.Max(.002,expected*.00001))throw new Exception("Path length/unit mismatch");
  var path=(IFeature)d.FeatureByPositionReverse(0);path.Name=s.name+"_PATH";
  d.ClearSelection2(true);var select=((ISelectionMgr)d.SelectionManager).CreateSelectData();select.Mark=4;
  if(!segment.Select4(false,select))throw new Exception("Path selection failed");
  var data=(ISweepFeatureData)d.FeatureManager.CreateDefinition((int)swFeatureNameID_e.swFmSweep);
  data.CircularProfile=true;data.CircularProfileDiameter=s.diameter_mm/1000;data.ThinFeature=false;data.Merge=false;data.TangentPropagation=false;data.AlignWithEndFaces=false;data.TwistControlType=0;data.PathAlignmentType=0;data.StartTangencyType=0;data.EndTangencyType=0;data.AdvancedSmoothing=false;data.MergeSmoothFaces=true;
  var f=(IFeature)d.FeatureManager.CreateFeature(data);if(f==null)throw new Exception("Sweep creation failed: "+s.name);Paint(f,s.name,s.color);
  d.ClearSelection2(true);path.Select2(false,0);d.BlankSketch();d.ClearSelection2(true);
  return new{name=s.name,feature_type=f.GetTypeName2(),path_length_mm=measured,expected_length_mm=expected,diameter_mm=s.diameter_mm};
 }
 static object BuildBox(IModelDoc2 d,Box b){
  d.ClearSelection2(true);var plane=Features(d).First(pf=>pf.GetTypeName2()=="RefPlane");if(!plane.Select2(false,0))throw new Exception("Front plane selection failed");
  var v=b.bounds_mm;var sk=d.SketchManager;sk.InsertSketch(true);sk.AddToDB=true;
  try{sk.CreateLine(v[0]/1000,v[1]/1000,0,v[3]/1000,v[1]/1000,0);sk.CreateLine(v[3]/1000,v[1]/1000,0,v[3]/1000,v[4]/1000,0);sk.CreateLine(v[3]/1000,v[4]/1000,0,v[0]/1000,v[4]/1000,0);sk.CreateLine(v[0]/1000,v[4]/1000,0,v[0]/1000,v[1]/1000,0);}finally{sk.AddToDB=false;}
  sk.InsertSketch(true);var profile=(IFeature)d.FeatureByPositionReverse(0);profile.Name=b.name+"_PROFILE";d.ClearSelection2(true);profile.Select2(false,0);
  var f=d.FeatureManager.FeatureExtrusion3(true,false,false,0,0,(v[5]-v[2])/1000,0,false,false,false,false,0,0,false,false,false,false,false,false,true,3,v[2]/1000,false);
  if(f==null)throw new Exception("Box extrusion failed");Paint(f,b.name,b.color);d.ClearSelection2(true);
  var body=(IBody2)((IFace2)((object[])f.GetFaces())[0]).GetBody();if(Bounds(body).Zip(v,(a,c)=>Math.Abs(a-c)).Max()>.002)throw new Exception("Box plane/units mismatch");
  return new{name=b.name,feature_type=f.GetTypeName2(),bounds_mm=Bounds(body)};
 }
 // 在指定特征的面中选取经过给定点的那一个；点不在任何面上则拒绝。
 static IFace2 PickFace(IModelDoc2 d,string feature,double[] p){
  var f=Features(d).FirstOrDefault(x=>x.Name==feature);if(f==null)throw new Exception("Feature not found: "+feature);
  var faces=f.GetFaces() as object[];if(faces==null||faces.Length==0)throw new Exception("Feature has no faces: "+feature);
  IFace2 best=null;double gap=double.MaxValue;
  foreach(IFace2 face in faces){var c=face.GetClosestPointOn(p[0]/1000,p[1]/1000,p[2]/1000) as double[];if(c==null||c.Length<3)continue;double g=Math.Sqrt(Enumerable.Range(0,3).Sum(i=>(c[i]*1000-p[i])*(c[i]*1000-p[i])));if(g<gap){gap=g;best=face;}}
  if(best==null||gap>.05)throw new Exception("No face of the feature passes through the point");
  return best;
 }
 // 平面的贴图方向与尺寸；曲面或方向无法确定的斜面返回 null。
 static DecalPlacement.Result Placement(IFace2 face,Request r){
  var surface=(ISurface)face.GetSurface();if(!surface.IsPlane())return null;
  var b=(double[])face.GetUVBounds();var e=surface.Evaluate((b[0]+b[1])/2,(b[2]+b[3])/2,1,1) as double[];if(e==null||e.Length<9)return null;
  var u=e.Skip(3).Take(3).ToArray();var v=e.Skip(6).Take(3).ToArray();Func<double[],double> length=a=>Math.Sqrt(a.Sum(q=>q*q));
  // 非矩形面的 UV 范围可能略大于面；方向与模型轴平行时用面的包围盒收紧。
  var box=(double[])face.GetBox();Func<double[],double,double> tight=(a,span)=>{int k=Array.FindIndex(a,q=>Math.Abs(q)>(1-1e-9)*length(a));return k<0?span:Math.Min(span,Math.Abs(box[k+3]-box[k]));};
  return DecalPlacement.Resolve((double[])face.Normal,u,v,tight(u,Math.Abs(b[1]-b[0])*length(u)),tight(v,Math.Abs(b[3]-b[2])*length(v)),r.rotation_deg,r.picture_up);
 }
 // 建立一个贴图并回读。
 static IRenderMaterial PutDecal(IModelDoc2 d,IFace2 face,Request r,DecalPlacement.Result place,bool flip,out IFaceDecalProperties laid){
  var ext=d.Extension;var decal=(IDecal)ext.CreateDecal();var material=(IRenderMaterial)decal;
  if(!material.AddEntity(face))throw new Exception("Decal face binding failed");
  material.TextureFilename=r.image_path;material.MappingType=0;material.FixedAspectRatio=false;material.FitHeight=place==null;material.FitWidth=place==null;
  if(place!=null){material.Width=place.width;material.Height=place.height;}
  double angle=place==null?r.rotation_deg:place.angle_deg;
  material.RotationAngle=DecalPlacement.AppliedAngle(angle,flip);material.WidthMirror=DecalPlacement.AppliedMirror(r.mirror_width,flip);material.HeightMirror=r.mirror_height;
  decal.MaskType=r.use_alpha?3:0;
  int id=0;if(!ext.AddDecal((Decal)decal,out id))throw new Exception("Decal creation failed");
  d.GraphicsRedraw2();
  var stored=(ext.GetDecals() as object[]??new object[0]).Cast<IDecal>().FirstOrDefault(x=>x.DecalID==id);if(stored==null)throw new Exception("Decal readback failed");
  laid=(face.GetAllDecalProperties() as object[]??new object[0]).Cast<IFaceDecalProperties>().LastOrDefault();if(laid==null)throw new Exception("Decal placement readback failed");
  return (IRenderMaterial)stored;
 }
 // 贴图铺满面（Surface 映射）；平面使用显式宽高，其余由 SOLIDWORKS 自动铺满；不保存。
 static object AddFaceDecal(IModelDoc2 d,Request r){
  if(d.GetType()!=1||d.GetActiveSketch2()!=null)throw new Exception("Part outside sketch mode required");
  if(!File.Exists(r.image_path))throw new Exception("Decal image not found");
  var face=PickFace(d,r.feature_name,r.point_mm);var ext=d.Extension;int before=ext.GetDecalsCount(),onFace=face.GetDecalsCount();
  var place=Placement(face,r);
  if(place==null&&r.picture_up!=null)throw new Exception("The picture direction on this face cannot be determined (curved, slanted or turned face); omit picture_up and check a rendered view");
  // 图片随模型保存，文件脱离原始图片仍可显示贴图。
  int store=(int)swUserPreferenceToggle_e.swStoreImagesWithModel;if(!ext.GetUserPreferenceToggle(store,0)&&!ext.SetUserPreferenceToggle(store,0,true))throw new Exception("Image storage option rejected");
  if(!ext.GetUserPreferenceToggle(store,0))throw new Exception("Image storage option readback mismatch");
  IFaceDecalProperties laid;var stored=PutDecal(d,face,r,place,false,out laid);
  // 实测：曲面参数完全相同的两个平面，SOLIDWORKS 仍可能把其中一个的图片左右翻转；只有回读能发现。
  bool flipped=DecalPlacement.Flipped(laid.TextureMirrored,r.mirror_width,r.mirror_height),turned=place!=null&&flipped;
  if(turned){if(!ext.DeleteDecal(((IDecal)stored).DecalID,false))throw new Exception("Mirrored decal could not be removed");stored=PutDecal(d,face,r,place,true,out laid);}
  int id=((IDecal)stored).DecalID;
  if(ext.GetDecalsCount()!=before+1||face.GetDecalsCount()!=onFace+1)throw new Exception("Decal count readback mismatch");
  if(place!=null&&(Math.Abs(stored.Width-place.width)>1e-6||Math.Abs(stored.Height-place.height)>1e-6))throw new Exception("Decal size readback mismatch");
  if(place!=null&&!DecalPlacement.Laid(laid.TextureAngle,laid.TextureMirrored,place.angle_deg,r.mirror_width,r.mirror_height))throw new Exception("Decal direction readback mismatch: angle "+laid.TextureAngle+", mirrored "+laid.TextureMirrored);
  string warning=place!=null?null:"SOLIDWORKS chose the picture size and direction on this face: check a rendered view"+(r.rotation_deg%360==0?"":"; rotation may distort the picture here")+(flipped?"; SOLIDWORKS mirrored the picture":"");
  return new{decal_id=id,placement=place==null?"solidworks_fit":"explicit",width_mm=Math.Round(stored.Width*1000,4),height_mm=Math.Round(stored.Height*1000,4),picture_right=place==null?null:place.right,picture_up=place==null?null:place.up,mirrored=laid.TextureMirrored,corrected_by_tool=turned,warning=warning,images_stored_in_model=true,document_decals=before+1,face_decals=onFace+1,face_area_mm2=face.GetArea()*1e6,face_box_mm=((double[])face.GetBox()).Select(v=>v*1000).ToArray(),image_path=r.image_path,rotation_deg=r.rotation_deg,mirror_width=r.mirror_width,mirror_height=r.mirror_height,use_alpha=r.use_alpha};
 }
 public static string Run(string input){
  // @brief 只有导入请求保存；未执行保存不能用 saved=false 冒充保存失败。
  var r=json.Deserialize<Request>(input);var sw=Bind(r.process_id);var d=Guard(sw,r.source);var result=new Dictionary<string,object>{{"status","ok"},{"process_id",r.process_id},{"save_requested",r.action=="import"},{"manual_review_required",true}};
  if(r.action=="inspect"){
   if(d.GetType()==1)result["bodies"]=Bodies(d).Select(BodyRow).ToArray();else if(d.GetType()==2)result["components"]=Components(d).Select(ComponentRow).ToArray();
   result["features"]=Features(d).Select(f=>new{name=f.Name,type=f.GetTypeName2()}).ToArray();
  }else if(r.action=="build"){
   if(d.GetType()!=1||d.GetActiveSketch2()!=null)throw new Exception("Part outside sketch mode required");
   if(d.GetUserPreferenceIntegerValue((int)swUserPreferenceIntegerValue_e.swUnitsLinear)!=0)throw new Exception("Millimetre document units required");
   if(Bodies(d).Length!=0)throw new Exception("Empty saved part required; existing geometry is not overwritten");
   if(r.dry_run){result["status"]="ready";}else{
    var rows=new List<object>();foreach(var s in r.spec.sweeps){Guard(sw,r.source);rows.Add(BuildSweep(d,s));}foreach(var b in r.spec.boxes){Guard(sw,r.source);rows.Add(BuildBox(d,b));}
    if(!d.ForceRebuild3(false))throw new Exception("Rebuild failed");
    result["created"]=rows;result["bodies"]=Bodies(d).Select(BodyRow).ToArray();
   }
  }else if(r.action=="import"){
   if(!File.Exists(r.step_path)||File.Exists(r.output_path))throw new Exception("Invalid import paths");
   bool ic=sw.GetUserPreferenceToggle((int)swUserPreferenceToggle_e.swMultiCAD_Enable3DInterconnect),mb=sw.GetUserPreferenceToggle((int)swUserPreferenceToggle_e.swImportMultBodyAsPartData);int map=sw.GetUserPreferenceIntegerValue((int)swUserPreferenceIntegerValue_e.swImportNeutralAssemblyStructureMapping),error=0;
   try{sw.SetUserPreferenceToggle((int)swUserPreferenceToggle_e.swMultiCAD_Enable3DInterconnect,false);sw.SetUserPreferenceToggle((int)swUserPreferenceToggle_e.swImportMultBodyAsPartData,true);sw.SetUserPreferenceIntegerValue((int)swUserPreferenceIntegerValue_e.swImportNeutralAssemblyStructureMapping,2);var data=(IImportStepData)sw.GetImportFileData(r.step_path);data.MapConfigurationData=false;d=(IModelDoc2)sw.LoadFile4(r.step_path,"r",data,ref error);if(d==null||d.GetType()!=1||error!=0||Bodies(d).Length==0)throw new Exception("STEP import failed: "+error);}
   finally{sw.SetUserPreferenceToggle((int)swUserPreferenceToggle_e.swMultiCAD_Enable3DInterconnect,ic);sw.SetUserPreferenceToggle((int)swUserPreferenceToggle_e.swImportMultBodyAsPartData,mb);sw.SetUserPreferenceIntegerValue((int)swUserPreferenceIntegerValue_e.swImportNeutralAssemblyStructureMapping,map);}
   if((IModelDoc2)sw.ActiveDoc!=d)throw new Exception("Active import changed");
   int warn=0;if(!d.Extension.SaveAs(r.output_path,0,1,null,ref error,ref warn)||error!=0||!Same(d.GetPathName(),r.output_path))throw new Exception("STEP save failed: "+error);
   result["saved"]=true;result["warnings"]=warn;result["bodies"]=Bodies(d).Select(BodyRow).ToArray();
  }else if(r.action=="exclude"){
   if(d.GetType()!=1||Features(d).Any(pf=>pf.Name==r.feature_name))throw new Exception("Invalid exclusion target");var all=Bodies(d);var selected=r.body_names.Select(n=>all.Single(b=>b.Name==n)).ToArray();if(selected.Length>=all.Length)throw new Exception("Cannot exclude every body");
   d.ClearSelection2(true);foreach(var b in selected)if(!b.Select2(true,null))throw new Exception("Body selection failed");
   var f=(IFeature)d.FeatureManager.InsertDeleteBody2(false);if(f==null)throw new Exception("Body exclusion failed");f.Name=r.feature_name;d.ClearSelection2(true);d.ForceRebuild3(false);
   if(Bodies(d).Length!=all.Length-selected.Length)throw new Exception("Body exclusion count mismatch");result["excluded"]=selected.Select(b=>b.Name).ToArray();result["bodies"]=Bodies(d).Select(BodyRow).ToArray();
  }else if(r.action=="paint_face"){
   if(d.GetType()!=1||d.GetActiveSketch2()!=null)throw new Exception("Part outside sketch mode required");
   var face=PickFace(d,r.feature_name,r.point_mm);face.MaterialPropertyValues=new[]{r.color[0],r.color[1],r.color[2],.55,.85,.25,.25,0.0,0.0};
   var back=face.MaterialPropertyValues as double[];if(back==null||back.Length<3||back.Take(3).Zip(r.color,(a,c)=>Math.Abs(a-c)).Max()>1.0/255+1e-9)throw new Exception("Face colour readback mismatch");
   d.GraphicsRedraw2();result["face"]=new{color=back.Take(3).ToArray(),face_area_mm2=face.GetArea()*1e6,face_box_mm=((double[])face.GetBox()).Select(v=>v*1000).ToArray()};
  }else if(r.action=="decal"){
   result["decal"]=AddFaceDecal(d,r);
  }else if(r.action=="clear_decals"){
   int had=d.Extension.GetDecalsCount();if(had>0&&!d.Extension.DeleteAllDecals())throw new Exception("Decal removal failed");
   d.GraphicsRedraw2();if(d.Extension.GetDecalsCount()!=0)throw new Exception("Decals remain after removal");result["removed"]=had;
  }else if(r.action=="replace"){
   if(d.GetType()!=2)throw new Exception("Assembly required");var before=TopComponents(d);var old=before.Single(c=>c.Name2==r.component_name);if(!old.IsFixed())throw new Exception("Only fixed components supported");var matrix=(double[])old.Transform2.ArrayData;string oldPath=old.GetPathName();
   if(before.Count(c=>Same(c.GetPathName(),oldPath))!=1||before.Any(c=>Same(c.GetPathName(),r.replacement_path)))throw new Exception("Unique source and new replacement required");
   var other=before.Where(c=>c.Name2!=r.component_name).ToDictionary(c=>c.Name2,c=>new{path=c.GetPathName(),transform=(double[])c.Transform2.ArrayData});
   d.ClearSelection2(true);if(!old.Select4(false,null,false)||!((IAssemblyDoc)d).ReplaceComponents2(r.replacement_path,r.configuration,false,1,false))throw new Exception("Component replacement failed");d.ClearSelection2(true);
   var after=TopComponents(d);if(after.Length!=before.Length)throw new Exception("Top-level component count changed");var current=after.Single(c=>Same(c.GetPathName(),r.replacement_path));
   current.Transform2=(MathTransform)((IMathUtility)sw.GetMathUtility()).CreateTransform(matrix);
   if(!current.IsFixed()){current.Select4(false,null,false);((IAssemblyDoc)d).FixComponent();d.ClearSelection2(true);}
   if(!d.ForceRebuild3(false))throw new Exception("Rebuild failed");
   if(((double[])current.Transform2.ArrayData).Zip(matrix,(a,b)=>Math.Abs(a-b)).Max()>1e-10)throw new Exception("Replacement transform mismatch");
   foreach(var c in after.Where(c=>c.Name2!=current.Name2)){var b=other[c.Name2];if(!Same(c.GetPathName(),b.path)||((double[])c.Transform2.ArrayData).Zip(b.transform,(a,z)=>Math.Abs(a-z)).Max()>1e-10)throw new Exception("Unrelated component changed");}
   result["components"]=after.Select(ComponentRow).ToArray();result["transform_preserved"]=true;
  }else throw new Exception("Unsupported operation");
  if(r.action!="import")Guard(sw,r.source);result["document"]=Document(d);return json.Serialize(result);
 }
}
