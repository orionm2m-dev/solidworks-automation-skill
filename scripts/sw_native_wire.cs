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
 // shift 为图片中心相对面中心沿这两个方向的偏移（打印区域），默认居中。
 public class Result { public double[] right,up; public double[] shift=new double[2]; public double width,height,angle_deg; }
 public class Picture { public double[] center,right,up; public double width,height; }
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
 // 0° 时的右、上方向：把已旋转的方向转回去。
 public static double[][] Unturned(Result place){double t=place.angle_deg*Math.PI/180,c=Math.Cos(t),s=Math.Sin(t);return new[]{Tidy(Mix(place.right,c,place.up,-s)),Tidy(Mix(place.right,s,place.up,c))};}
 // 只在给定区域内打印：area 为两个对角点（米），边沿图片的右、上方向。SOLIDWORKS 以面的中心（见 Center）为原点、沿 0° 方向存偏移，旋转与镜像不影响它。
 public static void Fit(Result place,double[] normal,double[] faceCenter,double[] area){
  var n=Unit(normal);var first=area.Take(3).ToArray();var second=area.Skip(3).Take(3).ToArray();
  if(new[]{first,second}.Any(q=>Math.Abs(Dot(Mix(q,1,faceCenter,-1),n))>5e-5))throw new Exception("print_area_mm does not lie on this face: both corners must be in its plane");
  var d=Mix(second,1,first,-1);double w=Math.Abs(Dot(d,place.right)),h=Math.Abs(Dot(d,place.up));
  if(w<1e-4||h<1e-4)throw new Exception("print_area_mm has no width or height along the picture directions: give two opposite corners"+(AlongAxis(place.right)?"":" of a rectangle turned like the picture"));
  var move=Mix(Mix(first,.5,second,.5),1,faceCenter,-1);var axes=Unturned(place);
  place.width=w;place.height=h;place.shift=axes.Select(a=>Dot(move,a)).ToArray();
 }
 // 图片矩形落在面上的面积比例（0..1）：显示网格的三角形逐个裁剪到矩形内；缺口、孔洞和不规则外形都计算在内。
 public static double Covered(double[] points,double[] center,double[] right,double[] up,double width,double height){
  double area=0;
  for(int i=0;i+8<points.Length;i+=9){
   var corners=Enumerable.Range(0,3).Select(k=>new[]{points[i+3*k]-center[0],points[i+3*k+1]-center[1],points[i+3*k+2]-center[2]}).Select(q=>new[]{Dot(q,right),Dot(q,up)}).ToList();
   for(int side=0;side<4&&corners.Count>0;side++){
    int axis=side/2;double sign=side%2==0?1:-1,limit=(axis==0?width:height)/2;var kept=new System.Collections.Generic.List<double[]>();
    for(int k=0;k<corners.Count;k++){
     var from=corners[k];var to=corners[(k+1)%corners.Count];double p=limit-sign*from[axis],q=limit-sign*to[axis];
     if(p>=0)kept.Add(from);
     if(p*q<0){double t=p/(p-q);kept.Add(new[]{from[0]+t*(to[0]-from[0]),from[1]+t*(to[1]-from[1])});}
    }
    corners=kept;
   }
   double twice=0;for(int k=0;k<corners.Count;k++){var from=corners[k];var to=corners[(k+1)%corners.Count];twice+=from[0]*to[1]-to[0]*from[1];}
   area+=Math.Abs(twice)/2;
  }
  return area/(width*height);
 }
 // 贴图坐标的归一化长度：自动铺满时为实体包围盒对角线，否则由存储宽度与回读比例得出。
 public static double Diagonal(bool fitted,double[] body,double scale,double width){return fitted?Math.Sqrt(Enumerable.Range(0,3).Sum(i=>(body[i+3]-body[i])*(body[i+3]-body[i]))):scale*width;}
 // 实际图片与期望的中心、宽高的最大偏差（米）。
 public static double Miss(Picture shown,double[] center,double width,double height){return Math.Max(Math.Max(Math.Abs(shown.width-width),Math.Abs(shown.height-height)),Enumerable.Range(0,3).Max(i=>Math.Abs(shown.center[i]-center[i])));}
 public const double Tolerance=5e-5,Whole=.995,Nothing=1e-3; // Whole：弧边的网格略小于实际面，留出余量
 // 贴图的状态：full 铺满面；beside 完全不在面上（面外或孔洞处）；middle 居中但尺寸与面不同；beyond 部分超出；inside 完全在面内。
 public static string State(double miss,double covered,double shiftX,double shiftY){
  if(miss<=Tolerance)return "full";
  if(covered<Nothing)return "beside";
  if(Math.Max(Math.Abs(shiftX),Math.Abs(shiftY))<Tolerance)return "middle";
  return covered<Whole?"beyond":"inside";
 }
 // 图片是否斜放：相对该面 0° 方向转过的角度不是直角的倍数，或在与模型平面平行的面上不沿坐标轴。
 public static bool Leaning(double angleDeg,double[] normal,double[] right){double q=angleDeg-90*Math.Round(angleDeg/90);return Math.Abs(q)>.01||AlongAxis(normal)&&!AlongAxis(right);}
 public static bool AlongAxis(double[] a){return a.Max(q=>Math.Abs(q))>1-1e-6;}
 // 网格点（x,y,z 依次排列）沿方向 a 的最小、最大坐标。
 public static double[] Range(double[] points,double[] a){
  double low=double.MaxValue,high=double.MinValue;
  for(int i=0;i+2<points.Length;i+=3){double q=points[i]*a[0]+points[i+1]*a[1]+points[i+2]*a[2];low=Math.Min(low,q);high=Math.Max(high,q);}
  return new[]{low,high};
 }
 // SOLIDWORKS 2026 实测：贴图以面的显示网格为准居中，既不是精确包围盒也不是曲面参数范围（弧边、斜边时三者不同）。
 public static double[] Center(double[] u,double[] v,double[] mid,double[] points){
  u=Unit(u);v=Unit(v);var center=mid;
  foreach(var a in new[]{u,v}){var range=Range(points,a);center=Mix(center,1,a,(range[0]+range[1])/2-Dot(a,mid));}
  return center;
 }
 // 面上实际显示的图片，由面的贴图属性反算（SOLIDWORKS 2026 实测，含旋转、镜像、自行翻转、面被切割以及弧边、斜边的面）。
 // right/up：0° 时的方向；u/v、uv：曲面参数方向与范围；mid：参数中点处的模型坐标；diagonal：贴图坐标的归一化长度（实体包围盒对角线）；points：显示网格。
 // 贴图平移量从网格起始边量到图片自身的左下角；曲面参数的起点以米为单位计入平移量，参数起点相对网格的余量也计入。
 public static Picture Read(double[] right,double[] up,double[] u,double[] v,double[] uv,double[] mid,double diagonal,double[] move,double[] scale,double storedAngle,bool storedMirror,double[] points){
  u=Unit(u);v=Unit(v);if(u==null||v==null||diagonal<=0||scale.Any(q=>q<=0))return null;
  var axes=new[]{right,up};var corner=mid;
  for(int i=0;i<2;i++){
   double alongU=Dot(axes[i],u),alongV=Dot(axes[i],v);bool isU=Math.Abs(alongU)>1-1e-6;if(!isU&&Math.Abs(alongV)<=1-1e-6)return null;
   var a=isU?u:v;double low=uv[isU?0:2],high=uv[isU?1:3];var mesh=Range(points,a);
   double spare=mesh[0]-(Dot(a,mid)-(high-low)/2),edge=(isU?alongU:alongV)>0?mesh[0]:-mesh[1];
   corner=Mix(corner,1,axes[i],edge-spare-(move[i]+low)*diagonal-Dot(axes[i],mid));
  }
  double t=storedAngle*Math.PI/180,c=Math.Cos(t),s=Math.Sin(t),m=storedMirror?-1:1,w=diagonal/scale[0],h=diagonal/scale[1];
  var pictureRight=Mix(right,m*c,up,-m*s);var pictureUp=Mix(right,s,up,c);
  return new Picture{center=Mix(corner,1,Mix(pictureRight,w,pictureUp,h),.5),right=Tidy(pictureRight),up=Tidy(pictureUp),width=w,height=h};
 }
 // 图片四角的包围盒（最小点、最大点），格式与面的包围盒相同。
 public static double[] Box(double[] center,double[] right,double[] up,double width,double height){
  var reach=Enumerable.Range(0,3).Select(i=>(Math.Abs(right[i])*width+Math.Abs(up[i])*height)/2).ToArray();
  return center.Select((q,i)=>q-reach[i]).Concat(center.Select((q,i)=>q+reach[i])).ToArray();
 }
}

// 仅由 MCP 的持锁入口调用；没有任意脚本或 COM 方法执行接口。
public static class NativeWireTools {
 public class Sweep { public string name; public double[][] control_points_mm; public double diameter_mm; public double[] color; }
 public class Box { public string name; public double[] bounds_mm,color; }
 public class Spec { public Sweep[] sweeps; public Box[] boxes; }
 public class Request { public int process_id; public string source,action,step_path,output_path,component_name,replacement_path,configuration,feature_name,image_path; public string[] body_names; public bool dry_run,use_alpha,mirror_width,mirror_height; public double rotation_deg; public double[] point_mm,color,picture_up,print_area_mm; public Spec spec; }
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
 // 平面的曲面参数（范围、中点及中点处的参数方向）与显示网格（可能缺失）；非平面返回 null。
 class Plane { public double[] uv,mid,u,v,mesh; }
 static Plane PlaneOf(IFace2 face){
  var surface=(ISurface)face.GetSurface();if(!surface.IsPlane())return null;
  var b=(double[])face.GetUVBounds();var e=surface.Evaluate((b[0]+b[1])/2,(b[2]+b[3])/2,1,1) as double[];if(e==null||e.Length<9)return null;
  var raw=face.GetTessTriangles(true);var mesh=raw is float[]?((float[])raw).Select(q=>(double)q).ToArray():raw as double[];if(mesh!=null&&mesh.Length<9)mesh=null;
  return new Plane{uv=b,mid=e.Take(3).ToArray(),u=e.Skip(3).Take(3).ToArray(),v=e.Skip(6).Take(3).ToArray(),mesh=mesh};
 }
 static double[] Millimetres(double[] a){return a.Select(q=>Math.Round(q*1000,4)+0.0).ToArray();}
 // 平面的贴图方向与尺寸；曲面或方向无法确定的斜面返回 null。
 static DecalPlacement.Result Placement(IFace2 face,double rotationDeg,double[] pictureUp){
  var plane=PlaneOf(face);if(plane==null)return null;
  var b=plane.uv;var u=plane.u;var v=plane.v;Func<double[],double> length=a=>Math.Sqrt(a.Sum(q=>q*q));
  // 非矩形面的 UV 范围可能略大于面；方向与模型轴平行时用面的包围盒收紧，否则用显示网格。
  var box=(double[])face.GetBox();Func<double[],double,double> tight=(a,span)=>{
   double l=length(a);int k=Array.FindIndex(a,q=>Math.Abs(q)>(1-1e-9)*l);if(k>=0)return Math.Min(span,Math.Abs(box[k+3]-box[k]));
   if(plane.mesh==null)return span;var mesh=DecalPlacement.Range(plane.mesh,a.Select(q=>q/l).ToArray());return Math.Min(span,mesh[1]-mesh[0]);
  };
  return DecalPlacement.Resolve((double[])face.Normal,u,v,tight(u,Math.Abs(b[1]-b[0])*length(u)),tight(v,Math.Abs(b[3]-b[2])*length(v)),rotationDeg,pictureUp);
 }
 // 面上第 index 个贴图的实际位置；曲面、方向无法确定或读数不一致时返回 null。
 static DecalPlacement.Picture Shown(IFace2 face,IFaceDecalProperties laid,IRenderMaterial material){
  var plane=PlaneOf(face);var zero=Placement(face,0,null);if(plane==null||plane.mesh==null||zero==null)return null;
  bool fitted=material.FitWidth||material.FitHeight;
  double diagonal=DecalPlacement.Diagonal(fitted,fitted?(double[])((IBody2)face.GetBody()).GetBodyBox():null,laid.TextureUScale,material.Width);
  return DecalPlacement.Read(zero.right,zero.up,plane.u,plane.v,plane.uv,plane.mid,diagonal,new[]{laid.TextureTranslationX,laid.TextureTranslationY},new[]{laid.TextureUScale,laid.TextureVScale},laid.TextureAngle,laid.TextureMirrored,plane.mesh);
 }
 // 建立一个贴图并回读。
 static IRenderMaterial PutDecal(IModelDoc2 d,IFace2 face,Request r,DecalPlacement.Result place,bool flip,out IFaceDecalProperties laid){
  var ext=d.Extension;var decal=(IDecal)ext.CreateDecal();var material=(IRenderMaterial)decal;
  if(!material.AddEntity(face))throw new Exception("Decal face binding failed");
  material.TextureFilename=r.image_path;material.MappingType=0;material.FixedAspectRatio=false;material.FitHeight=place==null;material.FitWidth=place==null;
  if(place!=null){material.Width=place.width;material.Height=place.height;material.XPosition=flip?-place.shift[0]:place.shift[0];material.YPosition=place.shift[1];}
  double angle=place==null?r.rotation_deg:place.angle_deg;
  material.RotationAngle=DecalPlacement.AppliedAngle(angle,flip);material.WidthMirror=DecalPlacement.AppliedMirror(r.mirror_width,flip);material.HeightMirror=r.mirror_height;
  decal.MaskType=r.use_alpha?3:0;
  int id=0;if(!ext.AddDecal((Decal)decal,out id))throw new Exception("Decal creation failed");
  d.GraphicsRedraw2();
  var stored=(ext.GetDecals() as object[]??new object[0]).Cast<IDecal>().FirstOrDefault(x=>x.DecalID==id);if(stored==null)throw new Exception("Decal readback failed");
  laid=(face.GetAllDecalProperties() as object[]??new object[0]).Cast<IFaceDecalProperties>().LastOrDefault();if(laid==null)throw new Exception("Decal placement readback failed");
  return (IRenderMaterial)stored;
 }
 // 贴图铺满面或只占给定区域（Surface 映射）；平面使用显式宽高，其余由 SOLIDWORKS 自动铺满；不保存。
 static object AddFaceDecal(IModelDoc2 d,Request r){
  if(d.GetType()!=1||d.GetActiveSketch2()!=null)throw new Exception("Part outside sketch mode required");
  if(!File.Exists(r.image_path))throw new Exception("Decal image not found");
  var face=PickFace(d,r.feature_name,r.point_mm);var ext=d.Extension;int before=ext.GetDecalsCount(),onFace=face.GetDecalsCount();
  var place=Placement(face,r.rotation_deg,r.picture_up);
  if(place==null&&r.picture_up!=null)throw new Exception("The picture direction on this face cannot be determined (curved, slanted or turned face); omit picture_up and check a rendered view");
  double covered=1;bool leaning=false;double[] target=null;
  if(r.print_area_mm!=null){
   if(place==null)throw new Exception("The picture cannot be put into an area of this face: its directions cannot be determined (curved, slanted or turned face)");
   var plane=PlaneOf(face);if(plane.mesh==null)throw new Exception("SOLIDWORKS has no display mesh of this face: print_area_mm cannot be placed");
   var normal=(double[])face.Normal;var middle=DecalPlacement.Center(plane.u,plane.v,plane.mid,plane.mesh);var area=r.print_area_mm.Select(q=>q/1000).ToArray();
   DecalPlacement.Fit(place,normal,middle,area);
   target=Enumerable.Range(0,3).Select(i=>(area[i]+area[i+3])/2).ToArray();
   covered=DecalPlacement.Covered(plane.mesh,target,place.right,place.up,place.width,place.height);
   if(covered<DecalPlacement.Nothing)throw new Exception("print_area_mm lies beside this face (in a notch, a hole or beyond its edge): nothing would be printed");
   leaning=DecalPlacement.Leaning(place.angle_deg,normal,place.right);
  }
  // 图片随模型保存，文件脱离原始图片仍可显示贴图。
  int store=(int)swUserPreferenceToggle_e.swStoreImagesWithModel;if(!ext.GetUserPreferenceToggle(store,0)&&!ext.SetUserPreferenceToggle(store,0,true))throw new Exception("Image storage option rejected");
  if(!ext.GetUserPreferenceToggle(store,0))throw new Exception("Image storage option readback mismatch");
  try{
  IFaceDecalProperties laid;var stored=PutDecal(d,face,r,place,false,out laid);
  // 实测：曲面参数完全相同的两个平面，SOLIDWORKS 仍可能把其中一个的图片左右翻转；只有回读能发现。
  bool flipped=DecalPlacement.Flipped(laid.TextureMirrored,r.mirror_width,r.mirror_height),turned=place!=null&&flipped;
  if(turned){if(!ext.DeleteDecal(((IDecal)stored).DecalID,false))throw new Exception("Mirrored decal could not be removed");stored=PutDecal(d,face,r,place,true,out laid);}
  int id=((IDecal)stored).DecalID;
  if(ext.GetDecalsCount()!=before+1||face.GetDecalsCount()!=onFace+1)throw new Exception("Decal count readback mismatch");
  if(place!=null&&(Math.Abs(stored.Width-place.width)>1e-6||Math.Abs(stored.Height-place.height)>1e-6))throw new Exception("Decal size readback mismatch");
  if(place!=null&&!DecalPlacement.Laid(laid.TextureAngle,laid.TextureMirrored,place.angle_deg,r.mirror_width,r.mirror_height))throw new Exception("Decal direction readback mismatch: angle "+laid.TextureAngle+", mirrored "+laid.TextureMirrored);
  var shown=Shown(face,laid,stored);
  if(r.print_area_mm!=null){
   var got=shown==null?null:PictureBox(shown);
   // 斜放的区域与其包围盒不同，因此比较中心和宽高。
   if(shown==null||DecalPlacement.Miss(shown,target,place.width,place.height)>DecalPlacement.Tolerance)
    throw new Exception("Decal position readback mismatch"+(got==null?"":": the picture lies at "+string.Join(", ",got)));
  }
  var notes=new List<string>();
  if(covered<DecalPlacement.Whole)notes.Add(Beyond(covered));
  if(leaning)notes.Add("print_area_mm was taken as two corners of a rectangle turned like the picture, which makes "+Math.Round(place.width*1000,3)+" x "+Math.Round(place.height*1000,3)+" mm; for a rectangle that does not lean turn the picture by 0, 90, 180 or 270 degrees, so that picture_right lies along its edge");
  string warning=place!=null?notes.Count>0?string.Join("; ",notes):null:"SOLIDWORKS chose the picture size and direction on this face: check a rendered view"+(r.rotation_deg%360==0?"":"; rotation may distort the picture here")+(flipped?"; SOLIDWORKS mirrored the picture":"");
  return new{decal_id=id,placement=place==null?"solidworks_fit":"explicit",width_mm=Math.Round(stored.Width*1000,4),height_mm=Math.Round(stored.Height*1000,4),picture_right=place==null?null:place.right,picture_up=place==null?null:place.up,picture_box_mm=shown==null?null:PictureBox(shown),mirrored=laid.TextureMirrored,corrected_by_tool=turned,warning=warning,images_stored_in_model=true,document_decals=before+1,face_decals=onFace+1,face_area_mm2=face.GetArea()*1e6,face_box_mm=((double[])face.GetBox()).Select(v=>v*1000).ToArray(),image_path=r.image_path,rotation_deg=r.rotation_deg,mirror_width=r.mirror_width,mirror_height=r.mirror_height,use_alpha=r.use_alpha};
  }catch(Exception e){throw new Exception(e.Message+(DropNew(d,before)?"; the part has the decals it had before":"; the new decal could not be removed and is still in the part"),e);}
 }
 // 放置失败后删除新贴图：最新贴图的序号最大，原有贴图不受影响。
 static bool DropNew(IModelDoc2 d,int before){
  try{
   var ext=d.Extension;
   for(int left=2;left>0&&ext.GetDecalsCount()>before;left--)if(!ext.DeleteDecal(((object[])ext.GetDecals()).Max(q=>((IDecal)q).DecalID),false))break;
   d.GraphicsRedraw2();return ext.GetDecalsCount()==before;
  }catch(Exception){return false;}
 }
 static string Beyond(double covered){return Math.Round((1-covered)*100,1)+" % of the picture lies beyond the face and is cut off";}
 static double[] PictureBox(DecalPlacement.Picture p){return Millimetres(DecalPlacement.Box(p.center,p.right,p.up,p.width,p.height));}
 // 只读：每个贴图现在的位置。面被后续特征改变后，SOLIDWORKS 让图片保持原尺寸并移到新的面中心，不报错。
 static object[] DecalRows(IModelDoc2 d){
  if(d.GetType()!=1)throw new Exception("Part required");
  // DecalID 是从 1 起的序号，删除后重新编号；GetDecals 倒序返回，面上的贴图属性按序号升序。
  var decals=(d.Extension.GetDecals() as object[]??new object[0]).OrderBy(q=>((IDecal)q).DecalID).ToArray();
  var onFaces=decals.Select(q=>(((IRenderMaterial)q).GetEntities() as object[]??new object[0]).OfType<IFace2>().ToArray()).ToArray();
  return decals.SelectMany((q,at)=>{
   var decal=(IDecal)q;var material=(IRenderMaterial)q;
   var row=new Func<Dictionary<string,object>>(()=>new Dictionary<string,object>{{"decal_id",decal.DecalID},{"image_path",material.TextureFilename},{"hidden",decal.Hidden},{"use_alpha",decal.MaskType==3},{"width_mm",Math.Round(material.Width*1000,4)},{"height_mm",Math.Round(material.Height*1000,4)}});
   if(onFaces[at].Length==0){var alone=row();alone["warning"]="this decal is not attached to a face: it belongs to a feature, a body or the part, or its face is gone. Check a rendered view";return new object[]{alone};}
   return onFaces[at].Select(face=>{
    var one=row();
    // 只有 Surface 映射（0）的位置公式经过实测；手工放置的投影、圆柱、球面映射不作推断。
    if(material.MappingType!=0){one["mapping_type"]=material.MappingType;one["warning"]="this decal was not laid with surface mapping: its place cannot be told, check a rendered view";return (object)one;}
    try{return Describe(face,at,decals,onFaces,material,one);}
    catch(Exception e){one["warning"]="this decal could not be read on its face ("+e.Message+"): check a rendered view";return (object)one;}
   }).ToArray();
  }).ToArray();
 }
 static object Describe(IFace2 face,int at,object[] decals,IFace2[][] onFaces,IRenderMaterial material,Dictionary<string,object> one){
  var owner=face.GetFeature() as IFeature;one["feature_name"]=owner==null?null:owner.Name;
  one["face_box_mm"]=Millimetres((double[])face.GetBox());
  // 数量、图片文件或宽高比不符时不作推断。
  var laid=(face.GetAllDecalProperties() as object[]??new object[0]).Cast<IFaceDecalProperties>().ToArray();
  var mates=Enumerable.Range(0,decals.Length).SelectMany(k=>onFaces[k].Where(f=>f.IsSame((Face2)face)).Select(f=>k)).ToArray();int index=Array.IndexOf(mates,at);
  var mine=index>=0&&laid.Length==mates.Length?laid[index]:null;
  if(mine!=null&&(!string.Equals(mine.TextureFilename,material.TextureFilename,StringComparison.OrdinalIgnoreCase)||!material.FitWidth&&!material.FitHeight&&Math.Abs(mine.TextureVScale*material.Height-mine.TextureUScale*material.Width)>1e-3*mine.TextureUScale*material.Width))mine=null;
  if(mine==null){one["warning"]="SOLIDWORKS does not tell which of the pictures on this face belongs to this decal: check a rendered view";return one;}
  var shown=Shown(face,mine,material);
  if(shown==null){one["warning"]="the place of the picture on this face cannot be told (curved, slanted or turned face): check a rendered view";return one;}
  one["width_mm"]=Math.Round(shown.width*1000,4);one["height_mm"]=Math.Round(shown.height*1000,4);
  one["picture_center_mm"]=Millimetres(shown.center);one["picture_right"]=shown.right;one["picture_up"]=shown.up;one["mirrored"]=mine.TextureMirrored;one["picture_box_mm"]=PictureBox(shown);
  // 铺满该面所需的宽高只取决于角度的绝对值，因此贴图存储角度的方向与镜像不影响比较。
  var full=Placement(face,mine.TextureAngle,null);var plane=PlaneOf(face);var middle=DecalPlacement.Center(plane.u,plane.v,plane.mid,plane.mesh);
  double covered=DecalPlacement.Covered(plane.mesh,shown.center,shown.right,shown.up,shown.width,shown.height);
  string state=DecalPlacement.State(DecalPlacement.Miss(shown,middle,full.width,full.height),covered,material.XPosition,material.YPosition);one["fills_face"]=state=="full";
  if(state=="middle")one["warning"]="this picture lies in the middle of the face but is not of its size: one that fills the face would be "+Math.Round(full.width*1000,3)+" x "+Math.Round(full.height*1000,3)+" mm. That is right if print_area_mm was in the middle of the face. If the picture was laid to fill the face, a later feature changed the face: keep this answer, call solidworks_clear_decals (it removes every decal of the part) and add them all again, with print_area_mm where the face is now larger than the area to print"+(covered<DecalPlacement.Whole?". "+Beyond(covered):"");
  else if(state=="beside")one["warning"]="no part of the picture lies on the face (it is beside the face or over a hole or a notch), so it is not visible: a later feature changed the face";
  else if(state=="beyond")one["warning"]=Beyond(covered);
  return one;
 }
 public static string Run(string input){
  // @brief 只有导入请求保存；未执行保存不能用 saved=false 冒充保存失败。
  System.Threading.Thread.CurrentThread.CurrentCulture=System.Globalization.CultureInfo.InvariantCulture; // 提示文字中的小数点不随系统语言变化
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
  }else if(r.action=="decals"){
   var rows=DecalRows(d);result["decals"]=rows;result["document_decals"]=d.Extension.GetDecalsCount();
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
