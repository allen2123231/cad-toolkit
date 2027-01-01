using CadToolkit;
using System.IO;
using System.Reflection;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using System.Windows.Automation;
using System.Net.Http;
using System.Runtime.InteropServices;

sealed class HeldDownload : HttpMessageHandler {
    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,CancellationToken token){await Task.Delay(Timeout.Infinite,token);throw new Exception("Unexpected download completion");}
}

sealed class MonitoringClock : TimeProvider {
    DateTimeOffset current=DateTimeOffset.UtcNow;
    public override DateTimeOffset GetUtcNow()=>current;
    public void Advance(int seconds)=>current=current.AddSeconds(seconds);
}

class DesktopChecks
{
    [System.Runtime.InteropServices.DllImport("user32.dll")] static extern bool EnableWindow(IntPtr hwnd,bool enabled);
    [System.Runtime.InteropServices.DllImport("user32.dll")] static extern bool IsWindowEnabled(IntPtr hwnd);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(nint hwnd);
    [System.Runtime.InteropServices.DllImport("user32.dll")] static extern IntPtr SendMessageW(IntPtr hwnd,int msg,IntPtr w,IntPtr l);
    static (int width,int height,int fill) NativeIconSize(Window window){
        return NativeIconSize(new System.Windows.Interop.WindowInteropHelper(window).Handle,1);
    }
    static (int width,int height,int fill) NativeIconSize(IntPtr window,int kind){
        var handle=SendMessageW(window,0x7F,new IntPtr(kind),IntPtr.Zero);
        if(handle==IntPtr.Zero)return (0,0,0);
        using var icon=System.Drawing.Icon.FromHandle(handle);using var bitmap=icon.ToBitmap();int minX=bitmap.Width,maxX=-1;
        for(int y=0;y<bitmap.Height;y++)for(int x=0;x<bitmap.Width;x++){var c=bitmap.GetPixel(x,y);if(c.A>100&&c.B>c.R+35){minX=Math.Min(minX,x);maxX=Math.Max(maxX,x);}}
        return(bitmap.Width,bitmap.Height,maxX-minX+1);
    }
    static int count;
    static void Assert(bool value,string label){count++;if(!value)throw new Exception(label);}
    static IEnumerable<T> Find<T>(DependencyObject root) where T:DependencyObject {
        for(int i=0;i<VisualTreeHelper.GetChildrenCount(root);i++){var child=VisualTreeHelper.GetChild(root,i);if(child is T value)yield return value;foreach(var nested in Find<T>(child))yield return nested;}
    }
    static T ById<T>(DependencyObject root,string id) where T:DependencyObject =>
        Find<T>(root).Single(item=>AutomationProperties.GetAutomationId(item)==id);
    static void Click(Button button)=>button.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
    static void Capture(Window window,string file,double dpi=96){window.UpdateLayout();var surface=(FrameworkElement)window.Content;var bitmap=new RenderTargetBitmap((int)Math.Ceiling(surface.ActualWidth*dpi/96),(int)Math.Ceiling(surface.ActualHeight*dpi/96),dpi,dpi,PixelFormats.Pbgra32);bitmap.Render(surface);var png=new PngBitmapEncoder();png.Frames.Add(BitmapFrame.Create(bitmap));using var output=File.Create(file);png.Save(output);}
    [System.Runtime.InteropServices.DllImport("user32.dll")] static extern nint GetForegroundWindow();
    [System.Runtime.InteropServices.DllImport("user32.dll")] static extern bool GetCursorPos(out System.Drawing.Point point);

    const string ForeignTitle="開啟 - 外來 DWG 檔案", ContinueDwg="繼續開啟 DWG 檔案", RejectDwg="不要開啟 DWG 檔案";
    delegate int TaskDialogCallback(nint window,uint notification,nint w,nint l,nint data);
    // commctrl.h packs both TASKDIALOGCONFIG and TASKDIALOG_BUTTON on byte boundaries.
    [StructLayout(LayoutKind.Sequential,Pack=1,CharSet=CharSet.Unicode)]
    struct TaskDialogButton { public int Id; public string Text; }
    [StructLayout(LayoutKind.Sequential,Pack=1,CharSet=CharSet.Unicode)]
    struct TaskDialogConfig {
        public uint Size;
        public nint Owner,Instance;
        public uint Flags,CommonButtons;
        public string Title;
        public nint Icon;
        public string Instruction,Content;
        public uint ButtonCount;
        public nint Buttons;
        public int DefaultButton,RadioCount;
        public nint Radios;
        public int DefaultRadio;
        public nint Verification,Expanded,ExpandLabel,CollapseLabel,FooterIcon,Footer;
        public TaskDialogCallback Callback;
        public nint Data;
        public uint Width;
    }
    [DllImport("comctl32.dll",ExactSpelling=true)]
    static extern int TaskDialogIndirect(ref TaskDialogConfig config,out int button,nint radio,nint verification);
    [DllImport("user32.dll")] static extern bool PostMessageW(nint hwnd,uint msg,nint w,nint l);

    static int ShowForeignDwg(nint owner,TaskCompletionSource<nint> created)
    {
        const uint TDF_USE_COMMAND_LINKS=0x0010, TDN_CREATED=0;
        int size=Marshal.SizeOf<TaskDialogButton>();
        nint buttons=Marshal.AllocHGlobal(2*size);
        Marshal.StructureToPtr(new TaskDialogButton{Id=1001,Text=ContinueDwg},buttons,false);
        Marshal.StructureToPtr(new TaskDialogButton{Id=1002,Text=RejectDwg},buttons+size,false);
        try {
            var config=new TaskDialogConfig{
                Size=(uint)Marshal.SizeOf<TaskDialogConfig>(),Owner=owner,Flags=TDF_USE_COMMAND_LINKS,
                Title=ForeignTitle,Instruction="此 DWG 檔案由非 Autodesk 軟體建立。",Content="請選擇是否開啟檔案。",
                Buttons=buttons,ButtonCount=2,DefaultButton=1002,
                Callback=(window,notification,_,_,_)=>{
                    if(notification==TDN_CREATED) created.TrySetResult(window);
                    return 0;
                }};
            Marshal.ThrowExceptionForHR(TaskDialogIndirect(ref config,out int id,0,0));
            return id;
        } finally {
            Marshal.DestroyStructure<TaskDialogButton>(buttons);
            Marshal.DestroyStructure<TaskDialogButton>(buttons+size);
            Marshal.FreeHGlobal(buttons);
        }
    }

    static async Task VerifyCadDialog(string output)
    {
        static nint Handle(Window window)=>new System.Windows.Interop.WindowInteropHelper(window).Handle;
        using var process=System.Diagnostics.Process.GetCurrentProcess();
        double started=(process.StartTime.ToUniversalTime()-DateTime.UnixEpoch).TotalSeconds;
        var owner=new Window{Title="CAD fixture",Width=400,Height=300,ShowActivated=false};
        var editor=new Window{Title="Active editor",Width=300,Height=160,Content=new TextBox{Text="Unrelated editor"}};
        owner.Show();
        var hwnd=Handle(owner);
        var list=new ListBox{ItemsSource=new[]{"simplex.shx","chineset.shx","txt.shx"}};
        var box=new CheckBox{Content="不再顯示"};
        var ok=new Button{Content="確定"};
        var cancel=new Button{Content="取消"};
        AutomationProperties.SetName(cancel,"取消\r\n保留原始字型設定");
        const string title="指定替換字型",message="找不到指定的 SHX 字型檔 stsl.shx";
        var dialog=new Window{Owner=owner,Title=title,Width=360,Height=260,ShowActivated=false,
            Content=new StackPanel{Children={new TextBlock{Text=message},list,box,ok,cancel}}};
        bool accepted=false;
        string? selected=null;
        ok.Click+=(_,_)=>{accepted=true;selected=list.SelectedItem as string;dialog.Close();};
        cancel.Click+=(_,_)=>dialog.Close();
        EnableWindow(hwnd,false);
        dialog.Show();
        dialog.UpdateLayout();
        editor.Show();
        editor.Activate();
        ((TextBox)editor.Content).Focus();
        await System.Windows.Threading.Dispatcher.Yield(System.Windows.Threading.DispatcherPriority.ApplicationIdle);
        nint foreground=Handle(editor);
        Assert(GetForegroundWindow()==foreground && editor.IsKeyboardFocusWithin,"Editor starts in foreground");
        async Task<JsonElement> Call(int pid,double start,string command,params string[] options)
        {
            var cli=new System.Diagnostics.ProcessStartInfo(Path.Combine(AppContext.BaseDirectory,"McpToolkit.exe")){
                UseShellExecute=false,CreateNoWindow=true,RedirectStandardOutput=true,RedirectStandardError=true,
                StandardOutputEncoding=new System.Text.UTF8Encoding(false,true)};
            foreach(string arg in new[]{"--cad-dialog",command,"--pid",pid.ToString(),"--process-start",
                start.ToString("R",System.Globalization.CultureInfo.InvariantCulture),"--owner-hwnd",hwnd.ToString()}.Concat(options))
                cli.ArgumentList.Add(arg);
            using var child=System.Diagnostics.Process.Start(cli)!;
            var stdout=child.StandardOutput.ReadToEndAsync();
            var stderr=child.StandardError.ReadToEndAsync();
            try { await child.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(15)); }
            catch(TimeoutException){child.Kill();throw;}
            string result=await stdout;
            Assert(child.ExitCode==0 && result.Length>0,"CLI failed: "+await stderr);
            using var json=JsonDocument.Parse(result);
            return json.RootElement.Clone();
        }
        static bool Rejected(JsonElement result,string code)=>!result.GetProperty("ok").GetBoolean() && result.GetProperty("code").GetString()==code;
        Assert(Rejected(await Call(process.Id+1,started,"inspect"),"TARGET_PROCESS_MISMATCH"),"Reject wrong PID");
        Assert(Rejected(await Call(process.Id,started+1,"inspect"),"TARGET_PROCESS_MISMATCH"),"Reject stale process");
        var found=await Call(process.Id,started,"inspect");
        Assert(found.GetProperty("ok").GetBoolean() && found.GetProperty("found").GetBoolean(),"Inspect owned dialog: "+found);
        var info=found.GetProperty("dialog");
        string[] Names(string key)=>info.GetProperty(key).EnumerateArray().Select(v=>v.GetString()!).ToArray();
        Assert(info.GetProperty("title").GetString()==title && info.GetProperty("hwnd").GetInt64()==Handle(dialog).ToInt64(),"Exact dialog identity");
        Assert(Names("messages").Contains(message) && !Names("messages").Contains("確定"),"Inspect message without buttons");
        Assert(Names("buttons").Contains("確定") && Names("buttons").Contains("取消"),"Inspect actions");
        Assert(Names("messages").Contains("保留原始字型設定"),"Separate secondary button text from label");
        Assert(Names("list_items").Contains("chineset.shx"),"Inspect SHX items: "+info);
        var check=info.GetProperty("checkboxes").EnumerateArray().Single();
        Assert(check.GetProperty("label").GetString()=="不再顯示" && !check.GetProperty("checked").GetBoolean(),"Inspect checkbox");
        string token=info.GetProperty("dialog_token").GetString()!;
        Assert(System.Text.RegularExpressions.Regex.IsMatch(token,"^[0-9a-f]{16}$"),"Dialog token");
        var stale=await Call(process.Id,started,"respond","--dialog-token","invalid","--button","確定","--selection","chineset.shx");
        Assert(Rejected(stale,"DIALOG_CHANGED") && dialog.IsVisible && list.SelectedIndex==-1,"Stale token has no effect");
        var missing=await Call(process.Id,started,"respond","--dialog-token",token,"--button","確定","--selection","missing.shx");
        Assert(Rejected(missing,"CONTROL_NOT_FOUND") && dialog.IsVisible && list.SelectedIndex==-1,"Missing font cannot confirm");
        Assert(GetForegroundWindow()==foreground && editor.IsKeyboardFocusWithin,"Editor still active before responding");
        Assert(GetCursorPos(out var cursor),"Read cursor before responding");
        var deactivations=new List<string>();
        dialog.PreviewGotKeyboardFocus+=(_,_)=>deactivations.Add("Dialog received keyboard focus");
        dialog.Activated+=(_,_)=>deactivations.Add("Dialog activated");
        owner.Activated+=(_,_)=>deactivations.Add("Owner activated");
        editor.Deactivated+=(_,_)=>deactivations.Add($"foreground={GetForegroundWindow()}, owner={hwnd}, dialog={Handle(dialog)}, selected={list.SelectedIndex}, checked={box.IsChecked}, accepted={accepted}");
        var done=await Call(process.Id,started,"respond","--dialog-token",token,"--button","確定","--selection","chineset.shx","--checkbox","不再顯示=true");
        Assert(done.GetProperty("ok").GetBoolean() && done.GetProperty("method").GetString()=="uia_invoke","Invoke: "+done);
        for(int i=0;i<50 && dialog.IsVisible;i++) await Task.Delay(20);
        Assert(accepted && !dialog.IsVisible && selected=="chineset.shx" && box.IsChecked==true,
            $"Confirmation accepted={accepted}, visible={dialog.IsVisible}, selected={selected}, checked={box.IsChecked}, response={done}");
        Assert(deactivations.Count==0 && GetForegroundWindow()==foreground && editor.IsKeyboardFocusWithin,
            $"Editor lost focus ({foreground} to {GetForegroundWindow()}): "+string.Join(", ",deactivations));
        Assert(GetCursorPos(out var after) && cursor==after,$"Cursor moved from {cursor} to {after}");
        EnableWindow(hwnd,true);
        var empty=await Call(process.Id,started,"inspect");
        Assert(empty.GetProperty("ok").GetBoolean() && !empty.GetProperty("found").GetBoolean() &&
            empty.GetProperty("dialog").ValueKind==JsonValueKind.Null,"No dialog after confirmation");
        owner.Close();
        // Keep the CAD window and its modal dialog on one STA. The unrelated
        // editor must have an independent Win32 input queue.
        var created=new TaskCompletionSource<nint>(TaskCreationOptions.RunContinuationsAsynchronously);
        var result=new TaskCompletionSource<int>(TaskCreationOptions.RunContinuationsAsynchronously);
        var modal=result.Task;
        var cadThread=new Thread(()=>{
            try {
                var cad=new Window{Title="Native CAD fixture",Width=400,Height=300,ShowActivated=false};
                cad.Show();
                hwnd=Handle(cad);
                try {
                    result.SetResult(ShowForeignDwg(hwnd,created));
                    System.Windows.Threading.Dispatcher.Run();
                } finally { cad.Close(); }
            } catch(Exception ex) { result.TrySetException(ex); }
        }){IsBackground=true};
        cadThread.SetApartmentState(ApartmentState.STA);
        cadThread.Start();
        if(await Task.WhenAny(created.Task,modal).WaitAsync(TimeSpan.FromSeconds(10))==modal)
            throw new Exception("TaskDialog exited early: "+await modal);
        var native=await created.Task;
        string? nativeMethod;
        try {
            for(int i=0;i<100 && !IsWindowVisible(native);i++) await Task.Delay(20);
            Assert(IsWindowVisible(native) && !IsWindowEnabled(hwnd),"Visible TaskDialog with disabled owner");
            editor.Activate();
            ((TextBox)editor.Content).Focus();
            await System.Windows.Threading.Dispatcher.Yield(System.Windows.Threading.DispatcherPriority.ApplicationIdle);
            Assert(GetForegroundWindow()==foreground && editor.IsKeyboardFocusWithin,"Editor active over native TaskDialog");
            deactivations.Clear();
            Assert(GetCursorPos(out cursor),"Read cursor before native inspection");
            found=await Call(process.Id,started,"inspect");
            Assert(found.GetProperty("ok").GetBoolean() && found.GetProperty("found").GetBoolean(),"Inspect native dialog: "+found);
            info=found.GetProperty("dialog");
            Assert(info.GetProperty("title").GetString()==ForeignTitle && info.GetProperty("hwnd").GetInt64()==native,"TaskDialog identity: "+info);
            Assert(Names("buttons").Count(n=>n==ContinueDwg)==1 && Names("buttons").Count(n=>n==RejectDwg)==1,"CommandLinks: "+info);
            Assert(Names("messages").Any(text=>text.Contains("非 Autodesk")),"TaskDialog instruction: "+info);
            token=info.GetProperty("dialog_token").GetString()!;
            var response=await Call(process.Id,started,"respond","--dialog-token",token,"--button",ContinueDwg);
            Assert(response.GetProperty("ok").GetBoolean(),"TaskDialog response: "+response);
            nativeMethod=response.GetProperty("method").GetString();
            Assert(await modal.WaitAsync(TimeSpan.FromSeconds(3))==1001,"Wrong CommandLink ID");
            Assert(deactivations.Count==0 && GetForegroundWindow()==foreground && editor.IsKeyboardFocusWithin,
                $"Native dialog took focus ({nativeMethod}, editor={foreground}, native={native}, current={GetForegroundWindow()}): "+string.Join(", ",deactivations));
            Assert(GetCursorPos(out after) && cursor==after,$"Native cursor moved from {cursor} to {after}");
        } finally {
            const uint TDM_CLICK_BUTTON=0x400+102;
            if(!modal.IsCompleted) PostMessageW(native,TDM_CLICK_BUTTON,1002,0);
            System.Windows.Threading.Dispatcher.FromThread(cadThread)?.BeginInvokeShutdown(System.Windows.Threading.DispatcherPriority.Normal);
            cadThread.Join(TimeSpan.FromSeconds(2));
        }
        editor.Close();

        using var host=new RuntimeHost(Path.Combine(output,"dialog-settings-"+Guid.NewGuid().ToString("N")),[],false);
        var manager=new ManagerWindow(host,(_,_)=>{}){ShowActivated=false};
        manager.Show();manager.Navigate("settings");manager.UpdateLayout();
        var auto=ById<CheckBox>(manager,"auto-dismiss-dialogs");
        var font=ById<TextBox>(manager,"default-shx-font");
        Assert(Find<TextBlock>(manager).Any(t=>t.Text=="CAD 彈窗輔助") && auto.IsChecked==true && font.Text=="chineset.shx","Dialog setting defaults");
        auto.IsChecked=false;
        auto.RaiseEvent(new RoutedEventArgs(CheckBox.ClickEvent));
        Assert(!ExperienceState.Load(host.Root).AutoDismissLowRiskDialogs,"Checkbox saved immediately");
        font.Text="  simplex.shx  ";
        Click(ById<Button>(manager,"save-shx-font"));
        var saved=ExperienceState.Load(host.Root);
        Assert(saved.DefaultShxFont=="simplex.shx" && !saved.AutoDismissLowRiskDialogs,"Trim font without overriding checkbox");
        manager.Close();
        var report=new {passed=true,checks=count,selected,method=done.GetProperty("method").GetString(),taskdialog_method=nativeMethod,taskdialog_button=modal.Result,foreground_unchanged=true,cursor_unchanged=true};
        File.WriteAllText(Path.Combine(output,"dialog-uia.json"),JsonSerializer.Serialize(report));
        Console.WriteLine($"CAD dialog UIA checks passed: {count}");
    }
    [STAThread] static void Main(string[] args){
        if(args.Length==2&&args[0]=="--inspect-process-icon"){
            using var process=System.Diagnostics.Process.GetProcessById(int.Parse(args[1]));
            var big=NativeIconSize(process.MainWindowHandle,1);var small=NativeIconSize(process.MainWindowHandle,2);
            bool passed=big.width>0&&big.fill>=big.width*.8&&small.width>0&&small.fill>=small.width*.8;
            Console.WriteLine(JsonSerializer.Serialize(new{passed,pid=process.Id,big=new{big.width,big.height,big.fill},small=new{small.width,small.height,small.fill}}));
            Environment.ExitCode=passed?0:1;return;
        }
        if(args.Length==2&&args[0]=="--write-brand-icon"){File.WriteAllBytes(args[1],ToolkitVisuals.IconBytes());Console.WriteLine("Wrote multiresolution brand icon");return;}
        if(args.Length==2&&args[0]=="--inspect-installer"){
            var setup=AutomationElement.RootElement.FindFirst(TreeScope.Children,new AndCondition(new PropertyCondition(AutomationElement.ProcessIdProperty,int.Parse(args[1])),new PropertyCondition(AutomationElement.NameProperty,"安裝 MCP Toolkit")))??throw new Exception("New installer did not open while old manager was running");
            var edit=setup.FindAll(TreeScope.Descendants,new PropertyCondition(AutomationElement.ControlTypeProperty,ControlType.Edit)).Cast<AutomationElement>().First(e=>e.TryGetCurrentPattern(ValuePattern.Pattern,out var pattern)&&!((ValuePattern)pattern).Current.IsReadOnly);
            var value=(ValuePattern)edit.GetCurrentPattern(ValuePattern.Pattern);string selected=value.Current.Value;
            if(Path.GetFileName(selected)!="McpToolkit")throw new Exception("New installer did not default to McpToolkit");
            var version=setup.FindFirst(TreeScope.Descendants,new PropertyCondition(AutomationElement.NameProperty,new ToolkitService(InstallLocation.DefaultPath).Version+" · Windows x64"))??throw new Exception("Old installer version was activated");
            value.SetValue(@"D:\McpToolkit UI check");if(value.Current.Value!=@"D:\McpToolkit UI check")throw new Exception("Install path cannot be changed");
            var cancel=setup.FindFirst(TreeScope.Descendants,new AndCondition(new PropertyCondition(AutomationElement.ControlTypeProperty,ControlType.Button),new PropertyCondition(AutomationElement.NameProperty,"取消")))!;
            ((InvokePattern)cancel.GetCurrentPattern(InvokePattern.Pattern)).Invoke();
            Console.WriteLine(JsonSerializer.Serialize(new{passed=true,new_installer_opened=true,version="0.4.1-preview.1",default_path=selected,path_editable=true,cancelled_without_installing=true}));return;
        }
        if(args.Length==2&&args[0]=="--read-ready-count"){
            var manager=AutomationElement.RootElement.FindFirst(TreeScope.Children,new AndCondition(new PropertyCondition(AutomationElement.ProcessIdProperty,int.Parse(args[1])),new PropertyCondition(AutomationElement.NameProperty,"MCP Toolkit")))??throw new Exception("Manager window not found");
            Console.WriteLine(manager.FindAll(TreeScope.Descendants,new AndCondition(new PropertyCondition(AutomationElement.ControlTypeProperty,ControlType.Text),new PropertyCondition(AutomationElement.NameProperty,"可以使用"))).Count);return;
        }
        if(args.Length==3&&args[0]=="--select-live-window"){
            int pid=int.Parse(args[1]);string identity=args[2];
            var target=AutomationElement.RootElement.FindFirst(TreeScope.Children,new AndCondition(new PropertyCondition(AutomationElement.ProcessIdProperty,pid),new PropertyCondition(AutomationElement.NameProperty,"MCP Toolkit")))??throw new Exception("Open the Toolkit overview first");
            var button=target.FindFirst(TreeScope.Descendants,new PropertyCondition(AutomationElement.AutomationIdProperty,"bind-window-"+identity))??throw new Exception("Exact window selection action not found");
            ((InvokePattern)button.GetCurrentPattern(InvokePattern.Pattern)).Invoke();Console.WriteLine("Invoked exact window selection in isolated Toolkit process");return;
        }
        string output=Path.GetFullPath(args.Length>0&&!args[0].StartsWith("--")?args[0]:"test-results/desktop/"+(args.FirstOrDefault()?.TrimStart('-')??"default"));Directory.CreateDirectory(output);var app=new Application{ShutdownMode=ShutdownMode.OnExplicitShutdown};
        app.Startup+=async(_,_)=>{try{
            if(args.Contains("--verify-cad-dialog-uia")){
                await VerifyCadDialog(output);
                app.Shutdown(0);return;
            }
            if(args.Contains("--repro-autocad-inplace")||args.Contains("--repro-autocad-recovery")){
                bool local=args.Contains("--repro-autocad-inplace");
                var calls=new List<(string Name,string[] Args)>();
                var completion=new TaskCompletionSource<JsonElement>(TaskCreationOptions.RunContinuationsAsynchronously);
                bool fail=true;
                JsonElement Panel(bool closed=false,bool busy=false,bool cleared=false,int poll=0){
                    var record=new {request_id="interrupted",command="execute-lisp",reason="completion_timeout",error="fixture timeout",
                        closed_observed=closed,document=new{name="original.dwg"},target_token="current-token",can_confirm=false,
                        code=busy?"CAD_BUSY":"RECOVERY_REQUIRED"};
                    var frame=new{kind="autocad",window_id="cad1",display_name="AutoCAD 01",hwnd=42,pid=12,
                        document="current.dwg",recovery=local&&!cleared?record:null};
                    return JsonSerializer.SerializeToElement(new{windows=local?new[]{frame}:[],poll,
                        autocad_recovery=local||cleared?null:new{recovery=record,code=record.code,can_confirm=false,target_token="current-token"}});
                }
                var panel=Panel();
                using var recoveryHost=new RuntimeHost(Path.Combine(output,"root"),[],false,(name,arguments)=>{
                    calls.Add((name,arguments));
                    if(name=="windows")return Task.FromResult(panel);
                    if(name!="unlock-autocad-recovery")throw new Exception("Unexpected action "+name);
                    if(fail)throw new InvalidOperationException("另一份圖面仍有指令");
                    return completion.Task;
                });
                typeof(RuntimeHost).GetProperty("Snapshot")!.SetValue(recoveryHost,JsonSerializer.SerializeToElement(new{rows=new[]{new{id="autocad",installed=true,code="BUSY"}}}));
                recoveryHost.ApplyWindowSnapshot(panel);
                var view=new ManagerWindow(recoveryHost,(_,_)=>{}){ShowActivated=false};view.Show();view.UpdateLayout();
                var tray=new TrayPanel(recoveryHost,_=>{}){ShowActivated=false};tray.Show();tray.UpdateLayout();
                string id="unlock-recovery-"+(local?"cad1":"global");
                var button=ById<Button>(view,id);var quick=ById<Button>(tray,"tray-"+id);
                Assert(button.Content?.ToString()=="一鍵解除暫停"&&!Find<CheckBox>(view).Any(),"Single inline recovery action, no confirmation wizard");
                Assert(button.IsVisible&&quick.IsVisible&&button.IsEnabled==local&&quick.IsEnabled==local,"Closed CAD without closed_observed cannot unlock");
                Assert(Find<TextBlock>(view).Any(t=>t.Text.Contains("original.dwg")),"Interrupted drawing shown");
                if(local)Assert(Find<TextBlock>(view).Any(t=>t.Text=="目前圖面：current.dwg"),"Active drawing visible without expanding");
                var details=Find<Expander>(view).Single(e=>e.Header.ToString()=="技術詳細資料");details.IsExpanded=true;view.UpdateLayout();
                Assert(Find<TextBlock>(view).Any(t=>t.Text.Contains("fixture timeout")),"Original error available in details");
                Capture(view,Path.Combine(output,"interrupted-144.png"),144);
                recoveryHost.ApplyWindowSnapshot(Panel(true,true));view.UpdateLayout();
                Assert(!button.IsEnabled&&!quick.IsEnabled&&calls.Count==0,"Polling busy CAD neither unlocks nor replays");
                recoveryHost.ApplyWindowSnapshot(Panel(true));view.UpdateLayout();
                Assert(button.IsEnabled&&quick.IsEnabled&&details.IsExpanded,"Idle target can fence and unlock directly");
                Click(button);view.UpdateLayout();tray.UpdateLayout();
                Assert(calls.Count==1&&calls[0].Name=="unlock-autocad-recovery","One click sends one unlock");
                var expected=new List<string>();if(local)expected.AddRange(["--window-id","cad1"]);
                expected.AddRange(["--request-id","interrupted","--target-token","current-token"]);
                Assert(calls[0].Args.SequenceEqual(expected),"Unlock carries the correct window, request and token");
                recoveryHost.ApplyWindowSnapshot(Panel(true,poll:2));view.UpdateLayout();tray.UpdateLayout();
                Assert(new Window[]{view,tray}.All(v=>Find<TextBlock>(v).Any(t=>t.IsVisible&&t.Text.Contains("另一份圖面仍有指令"))),"Inline error survives a changed poll on both surfaces");
                Assert(ReferenceEquals(button,ById<Button>(view,id))&&calls.Count==1,"Poll keeps the same button and does not repeat the operation");
                Capture(view,Path.Combine(output,"unlock-failure-144.png"),144);
                fail=false;Click(quick);
                Assert(!button.IsEnabled&&!quick.IsEnabled&&button.Content?.ToString()=="解除中…","Both surfaces disable while unlocking");
                panel=Panel(cleared:true);completion.SetResult(JsonSerializer.SerializeToElement(new{ok=true}));
                for(int i=0;i<60&&calls.Count<3;i++)await Task.Delay(25);
                view.UpdateLayout();tray.UpdateLayout();
                Assert(calls.Select(c=>c.Name).SequenceEqual(["unlock-autocad-recovery","unlock-autocad-recovery","windows"]),"Only explicit retry and status read, no replay");
                Assert(!Find<Button>(view).Contains(button)&&!Find<Button>(tray).Contains(quick),"Unlock removes both inline banners");
                if(local){
                    recoveryHost.ApplyWindowSnapshot(JsonDocument.Parse("""{"windows":[{"kind":"autocad","window_id":"cad1","hwnd":42,"pid":12}],"autocad_recovery":{"current_frame":{"hwnd":42,"pid":12},"recovery":{"request_id":"legacy","command":"execute-lisp"}}}""").RootElement);
                    view.UpdateLayout();Assert(ById<Button>(view,id).IsEnabled&&!Find<Button>(view).Any(b=>AutomationProperties.GetAutomationId(b)=="unlock-recovery-global"),"Top-level recovery attaches to its matching live frame only");
                }
                tray.Close();view.Close();File.WriteAllText(Path.Combine(output,"report.json"),JsonSerializer.Serialize(new{passed=true,checks=count}));
                Console.WriteLine($"AutoCAD inline recovery UI: {count} checks passed");app.Shutdown();return;
            }
            if(args.Contains("--repro-mcp-management")){
                using var catalogHost=new RuntimeHost(Path.Combine(output,"catalog-root"),[],false);
                File.WriteAllText(Path.Combine(catalogHost.Root,"state.json"),"""{"plugin_registered":true,"ai_clients":["t3-dev","antigravity"]}""");
                typeof(RuntimeHost).GetProperty("Snapshot")!.SetValue(catalogHost,JsonDocument.Parse("""{"rows":[{"id":"rhino","installed":true,"managed":true,"version":"0.5.3","code":"CAD_NOT_RUNNING","update":"compatible"},{"id":"autocad","installed":false,"code":"NOT_INSTALLED"},{"id":"inventor","installed":true,"managed":true,"version":"0.1.0","code":"CAD_NOT_RUNNING","update":"compatible"}],"history":[]}""").RootElement.Clone());
                catalogHost.ApplyWindowSnapshot(JsonDocument.Parse("""{"windows":[],"requests":[],"confirmations":[]}""").RootElement);
                typeof(UpdateController).GetProperty("Available")!.SetValue(catalogHost.Updates,JsonDocument.Parse("""{"version":"0.5.0-beta.7","beta":true,"notes":"# MCP Toolkit 更新\n\n## 修正\n\n- **保留設定**，支援 `acadlt.exe`。\n- [發布頁](https://github.com/allen2123231/cad-toolkit/releases)\n\n```text\nC:/Toolkit\n```"}""").RootElement.Clone());
                string? requestedComponent=null;int? requestedStep=null;var view=new ManagerWindow(catalogHost,(kind,step)=>{requestedComponent=kind;requestedStep=step;});view.Show();view.UpdateLayout();var failures=new List<string>();
                if(Find<TextBlock>(view).Any(t=>t.Text=="AutoCAD"))failures.Add("Status includes uninstalled AutoCAD");
                var tray=new TrayPanel(catalogHost,_=>{});tray.Show();tray.UpdateLayout();if(Find<TextBlock>(tray).Any(t=>t.Text=="AutoCAD"))failures.Add("Tray includes uninstalled AutoCAD");tray.Close();
                view.Navigate("install");view.UpdateLayout();if(Find<TextBlock>(view).Any(t=>t.Text=="Rhino"))failures.Add("Update page still includes per-MCP installation cards");
                if(Find<TextBlock>(view).Any(t=>t.Text.Contains("## 修正")||t.Text.Contains("**保留設定**")))failures.Add("Release notes expose raw Markdown");
                var notes=Find<System.Windows.Controls.FlowDocumentScrollViewer>(view).SingleOrDefault();
                if(notes==null)failures.Add("No native Markdown document");else{
                    var text=new System.Windows.Documents.TextRange(notes.Document.ContentStart,notes.Document.ContentEnd).Text;
                    if(text.Contains("##")||text.Contains("**")||text.Contains("`acadlt.exe`"))failures.Add("Markdown punctuation remains visible");
                    if(!notes.Document.Blocks.OfType<System.Windows.Documents.List>().Any())failures.Add("Bullet list not rendered");
                }
                if(!Find<TextBlock>(view).Any(t=>t.Text=="設定與更新"))failures.Add("Settings and updates are not combined");
                Capture(view,Path.Combine(output,"settings-updates-144.png"),144);
                view.Navigate("overview");Capture(view,Path.Combine(output,"installed-status-144.png"),144);
                view.Navigate("mcps");view.UpdateLayout();
                Assert(!Find<Button>(view).Any(b=>b.Content?.ToString()?.StartsWith("加入新 MCP")==true),"Single management grid");
                Assert(Find<TextBlock>(view).Any(t=>t.Text=="AI 平台")&&ById<Button>(view,"apply-ai-clients").IsVisible,"Inline AI client controls");
                foreach(var platform in new[]{"codex","antigravity","t3","t3-dev"}){
                    var box=ById<CheckBox>(view,"ai-client-"+platform);
                    Assert(box.IsEnabled&&box.IsChecked==(platform!="t3"),"Editable client reads persisted state "+platform);
                    box.IsChecked=false;
                }
                Click(ById<Button>(view,"apply-ai-clients"));
                Assert(Find<TextBlock>(view).Any(t=>t.Text.Contains("至少選擇一個 AI 平台")),"Client validation stays inline");
                ById<CheckBox>(view,"ai-client-t3").IsChecked=true;
                Assert(ById<CheckBox>(view,"ai-client-codex").IsChecked==false,"Codex can be toggled off");
                if(Find<Button>(view).Any(b=>b.Content?.ToString()=="連線設定"))failures.Add("Duplicate connection settings action remains");
                if(Find<Button>(view).Count(b=>b.Content?.ToString()=="解除安裝")!=2)failures.Add("Installed cards lack individual uninstall");
                var cards=Find<McpCardGrid>(view).Single();
                if(cards.Children.Count!=3||cards.Children[0].RenderSize.Width>=cards.RenderSize.Width*.9)failures.Add("Installed cards do not use multiple grid columns");
                using(var unused=new RuntimeHost(Path.Combine(output,"removal-root"),[],false)){
                    var componentRemoval=new ComponentUninstallWindow(unused,"rhino","Rhino");componentRemoval.Show();componentRemoval.UpdateLayout();
                    if(!Find<Button>(componentRemoval).Any(b=>b.Content?.ToString()=="確認解除安裝"))failures.Add("Single MCP removal lacks scope confirmation");
                    Capture(componentRemoval,Path.Combine(output,"component-uninstall-144.png"),144);componentRemoval.Close();
                }
                Capture(view,Path.Combine(output,"mcps-installed-144.png"),144);
                view.Width=720;view.UpdateLayout();
                if(cards.Children[0].RenderSize.Width<cards.RenderSize.Width*.9)failures.Add("Narrow grid does not collapse to one column");
                Capture(view,Path.Combine(output,"mcps-installed-narrow-144.png"),144);view.Width=1050;view.UpdateLayout();
                Assert(new[]{"AutoCAD","Rhino","Inventor"}.All(name=>Find<TextBlock>(cards).Any(t=>t.Text==name)),"Installed and available MCPs share the same grid");
                if(!Find<Button>(view).Any(b=>b.Content?.ToString()=="安裝 AutoCAD MCP"))failures.Add("Uninstalled MCP lacks its install action");
                if(Find<McpCardGrid>(view).Count()!=1)failures.Add("New MCP category does not use the shared grid");
                Capture(view,Path.Combine(output,"mcps-uninstalled-144.png"),144);
                Find<Button>(view).Single(b=>b.Content?.ToString()=="安裝 AutoCAD MCP").RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
                if(requestedComponent!="autocad"||requestedStep!=3)failures.Add("Install action targets the wrong MCP");
                var future=JsonDocument.Parse("""{"components":{"rhino":{},"autocad":{},"inventor":{},"sketchup":{"display_name":"SketchUp","package_version":"1.0"}}}""").RootElement;
                if(!McpCatalog.Entries(future,catalogHost.Rows).Any(c=>c.Id=="sketchup"&&c.Name=="SketchUp"&&!c.Installed))failures.Add("Catalog is hardcoded to three MCPs");
                typeof(RuntimeHost).GetField("<SourceManifest>k__BackingField",BindingFlags.Instance|BindingFlags.NonPublic)!.SetValue(catalogHost,future.Clone());
                catalogHost.ApplyWindowSnapshot(JsonDocument.Parse("""{"windows":[],"requests":[],"revision":1}""").RootElement);view.UpdateLayout();
                Assert(cards.Children.Count==4&&Find<TextBlock>(cards).Any(t=>t.Text=="SketchUp"),"Future entries render in the same grid during a poll");
                var unsafeNotes=MarkdownNotes.Document("[unsafe](javascript:alert(1)) ![remote](https://example.invalid/image.png)\n\n| A | B |\n|---|---|\n| 1 | 2 |");
                if(!unsafeNotes.Blocks.OfType<System.Windows.Documents.Table>().Any())failures.Add("Markdown table not rendered");
                foreach(var paragraph in unsafeNotes.Blocks.OfType<System.Windows.Documents.Paragraph>())if(paragraph.Inlines.OfType<System.Windows.Documents.Hyperlink>().Any())failures.Add("Unsafe URL is clickable");
                typeof(RuntimeHost).GetProperty("Snapshot")!.SetValue(catalogHost,JsonDocument.Parse("""{"rows":[{"id":"rhino","installed":false},{"id":"autocad","installed":false},{"id":"inventor","installed":false}],"history":[]}""").RootElement.Clone());
                view.Navigate("overview");view.UpdateLayout();if(!Find<TextBlock>(view).Any(t=>t.Text=="尚未安裝 MCP"))failures.Add("Zero installed MCPs have no empty state");
                if(Find<TextBlock>(view).Any(t=>t.Text=="Rhino"||t.Text=="AutoCAD"||t.Text=="Inventor"))failures.Add("Empty status shows uninstalled MCPs");
                view.Close();if(failures.Count>0)throw new Exception(string.Join("; ",failures));Console.WriteLine("MCP management and Markdown checks passed");app.Shutdown(0);return;
            }
            if(args.Contains("--repro-lt-ui")){
                using var ltHost=new RuntimeHost(Path.Combine(output,"lt-root"),[],false);
                typeof(RuntimeHost).GetProperty("Snapshot")!.SetValue(ltHost,JsonDocument.Parse("""{"rows":[{"id":"autocad","product":"AutoCAD LT","installed":true,"managed":true,"version":"3.2.0","code":"CAD_NOT_RUNNING","update":"compatible"}],"history":[]}""").RootElement.Clone());
                ltHost.ApplyWindowSnapshot(JsonDocument.Parse("""{"windows":[],"requests":[],"confirmations":[]}""").RootElement);
                var ltView=new ManagerWindow(ltHost,(_,_)=>{});ltView.Show();ltView.UpdateLayout();
                Assert(Find<TextBlock>(ltView).Any(t=>t.Text=="AutoCAD LT"),"LT product name is shown");Assert(Find<Button>(ltView).Any(b=>b.Content?.ToString()=="開啟 AutoCAD LT"),"LT launch has the correct product name");Assert(Find<Button>(ltView).Any(b=>b.Content?.ToString()=="選擇程式"),"Nondefault installation has a button-driven path selection");
                Capture(ltView,Path.Combine(output,"autocad-lt-144.png"),144);Assert(!Find<Button>(ltView).Any(b=>b.IsVisible&&b.Content?.ToString()=="開啟 AutoCAD"),"LT alone does not show a second launcher");
                foreach(bool both in new[]{false,true}){
                    ltHost.ApplyWindowSnapshot(JsonSerializer.SerializeToElement(new{windows=Array.Empty<object>(),autocad_products=new[]{
                        new{product="AutoCAD",executable="C:/acad.exe"},new{product="AutoCAD LT",executable=both?"C:/acadlt.exe":""}}}));
                    ltView.UpdateLayout();
                    Assert(Find<Button>(ltView).Any(b=>b.IsVisible&&b.Content?.ToString()=="開啟 AutoCAD")&&Find<Button>(ltView).Any(b=>b.IsVisible&&b.Content?.ToString()=="開啟 AutoCAD LT")==both,"Launchers reflect configured executable inventory");
                }
                ltView.Close();Console.WriteLine("LT interface checks passed: "+count);app.Shutdown(0);return;
            }
            if(args.Contains("--repro-update-responsive")){
                string root=Path.Combine(output,"update-root");Directory.CreateDirectory(root);File.WriteAllText(Path.Combine(root,"state.json"),"""{"active":{"rhino":"fixture"}}""");
                using var client=new HttpClient(new HeldDownload());using var updateHost=new RuntimeHost(root,[],false,updateClient:client);
                var service=(ToolkitService)typeof(UpdateController).GetField("service",BindingFlags.Instance|BindingFlags.NonPublic)!.GetValue(updateHost.Updates)!;
                typeof(UpdateController).GetProperty("Available")!.SetValue(updateHost.Updates,JsonDocument.Parse("""{"version":"99.0.0-beta.1","setup":{"url":"https://github.com/allen2123231/cad-toolkit/releases/download/v99.0.0-beta.1/McpToolkitSetup.exe","sha256":"0000000000000000000000000000000000000000000000000000000000000000"},"payload":{"url":"https://github.com/allen2123231/cad-toolkit/releases/download/v99.0.0-beta.1/cad-toolkit-payload.zip","sha256":"0000000000000000000000000000000000000000000000000000000000000000"}}""").RootElement.Clone());
                updateHost.Updates.ApplicationBlocker=_=>null;bool launched=false;updateHost.Updates.LaunchInstaller+=_=>launched=true;
                var view=new ManagerWindow(updateHost,(_,_)=>{});view.Show();view.Navigate("install");
                updateHost.Updates.ApplicationBlocker=_=>"請先儲存並關閉 AutoCAD，再按更新。CAD 文件不會自動關閉。";
                await updateHost.Updates.Apply();view.UpdateLayout();
                var warning=Find<Border>(view).Single(b=>System.Windows.Automation.AutomationProperties.GetAutomationId(b)=="update-required-action");
                Assert(warning.IsVisible&&warning.Background!=null,"Blocked update displays a prominent notice panel");
                Assert(Find<TextBlock>(warning).Any(t=>t.FontSize>=18&&t.FontWeight==FontWeights.Bold),"Required action has a large bold heading");
                Assert(Find<TextBlock>(warning).Any(t=>t.Text.Contains("AutoCAD")&&t.FontSize>=15),"Notice clearly names the application to close");
                Assert(!launched&&!updateHost.Updates.Busy,"Blocked update never starts installation");
                Capture(view,Path.Combine(output,"update-required-action-144.png"),144);
                view.Width=720;view.UpdateLayout();Capture(view,Path.Combine(output,"update-required-action-narrow-144.png"),144);view.Width=1050;view.UpdateLayout();
                updateHost.Updates.ApplicationBlocker=_=>null;
                var pending=updateHost.Updates.Apply();await Task.Delay(100);
                Assert(!Find<Border>(view).Any(b=>b.IsVisible&&System.Windows.Automation.AutomationProperties.GetAutomationId(b)=="update-required-action"),"Successful retry hides the resolved required action");
                Assert(Find<ProgressBar>(view).Any(p=>p.IsIndeterminate),"Unknown progress is visibly animated");Assert(Find<Button>(view).Any(b=>b.Content?.ToString()=="取消下載"),"Download cancel action is available");
                var title=Find<TextBlock>(view).First(t=>t.Text=="MCP Toolkit");for(int i=0;i<100;i++)service.Report("下載安裝套件 · "+i+" MB");
                Assert(Find<TextBlock>(view).Contains(title),"Download feedback keeps the existing visual tree");
                await Task.Delay(2200);Assert(Find<TextBlock>(view).Any(t=>t.Text.Contains("已耗時")&&!t.Text.Contains("00:00")),"Dispatcher and elapsed feedback remain live during stalled download");
                Capture(view,Path.Combine(output,"update-progress-144.png"),144);updateHost.Updates.CancelDownload();await pending;Assert(!launched&&!updateHost.Updates.Busy,"Cancelling stalled download never starts installation");view.Close();
                Console.WriteLine("Responsive update UI checks passed: "+count);app.Shutdown(0);return;
            }
            if(args.Contains("--verify-cad-input-overlay")){
                string root=Path.Combine(output,"overlay-root");
                string signals=Path.Combine(root,"ipc");Directory.CreateDirectory(signals);
                var unlocks=new List<string[]>();
                JsonElement cleared=default;
                var answer=new TaskCompletionSource<JsonElement>(TaskCreationOptions.RunContinuationsAsynchronously);
                using var overlayHost=new RuntimeHost(root,[],false,(action,arguments)=>{
                    if(action=="windows")return Task.FromResult(cleared);
                    if(action!="unlock-autocad-recovery")throw new Exception("Unexpected overlay action");
                    unlocks.Add(arguments);return answer.Task;
                });
                var cad=new Window{Title="CAD overlay fixture",Width=720,Height=450,ShowActivated=false};
                cad.Show();
                IntPtr hwnd=new System.Windows.Interop.WindowInteropHelper(cad).Handle;
                using var process=System.Diagnostics.Process.GetCurrentProcess();
                var frame=new {kind="autocad",window_id="overlay-window",hwnd=hwnd.ToInt64(),pid=Environment.ProcessId,
                    processStart=(process.StartTime.ToUniversalTime()-DateTime.UnixEpoch).TotalSeconds};
                var type=typeof(RuntimeHost).Assembly.GetType("CadToolkit.CadInputOverlay")!;
                using var overlay=(IDisposable)Activator.CreateInstance(type,overlayHost)!;
                Window? FindOverlay(string title)=>app.Windows.Cast<Window>().SingleOrDefault(window=>window.Title==title);
                async Task Until(Func<bool> condition){
                    for(int i=0;i<60&&!condition();i++)await Task.Delay(25);
                    Assert(condition(),"Expected overlay transition");
                }
                var empty=JsonSerializer.SerializeToElement(new{windows=new[]{frame}});
                cleared=empty;overlayHost.ApplyWindowSnapshot(empty);
                string id=Guid.NewGuid().ToString("N");
                EnableWindow(hwnd,false);
                try{
                    await Task.Delay(100);
                    Assert(FindOverlay("AI 修改中")==null,"An unrelated disabled CAD window does not show a lock");
                    File.WriteAllText(Path.Combine(signals,"toolkit-input-lock.json"),JsonSerializer.Serialize(new{
                        request_id=id,mode="write",hwnd=hwnd.ToInt64(),pid=Environment.ProcessId,processStart=frame.processStart}));
                    await Until(()=>FindOverlay("AI 修改中")?.IsVisible==true);
                    var red=FindOverlay("AI 修改中")!;
                    Assert(((Grid)red.Content).IsHitTestVisible==false&&Find<TextBlock>(red).Any(t=>t.Text=="AI 修改中"),"Lock overlay shows a label without intercepting mouse");
                    Capture(red,Path.Combine(output,"red-frame.png"));
                    cad.WindowState=WindowState.Minimized;
                    await Until(()=>FindOverlay("AI 修改中")==null);
                    Assert(!IsWindowEnabled(hwnd),"Minimizing hides the overlay and preserves the input lock");
                    cad.WindowState=WindowState.Normal;
                    await Until(()=>FindOverlay("AI 修改中")?.IsVisible==true);
                    Assert(!IsWindowEnabled(hwnd),"Restoring while locked restores the overlay without unlocking");
                }finally{EnableWindow(hwnd,true);File.Delete(Path.Combine(signals,"toolkit-input-lock.json"));}
                await Until(()=>FindOverlay("AI 修改中")==null);
                string subdir=Path.Combine(signals,"window-1234");Directory.CreateDirectory(subdir);
                string marker=Path.Combine(subdir,"toolkit-input-lock.json");
                EnableWindow(hwnd,false);
                try{
                    foreach(var mode in new[]{"read","write"}){
                        File.WriteAllText(marker,JsonSerializer.Serialize(new{request_id=id,mode,frame.hwnd,frame.pid,processStart=frame.processStart+(mode=="write"?5:0)}));
                        await Task.Delay(180);Assert(FindOverlay("AI 修改中")==null,"Read or stale per-window marker is ignored");
                    }
                    File.WriteAllText(marker,JsonSerializer.Serialize(new{request_id=id,mode="write",frame.hwnd,frame.pid,frame.processStart}));
                    await Until(()=>FindOverlay("AI 修改中")?.IsVisible==true);
                    File.Delete(marker);await Until(()=>FindOverlay("AI 修改中")==null);
                }finally{EnableWindow(hwnd,true);File.Delete(marker);}
                overlayHost.ApplyWindowSnapshot(JsonSerializer.SerializeToElement(new{windows=new[]{frame},
                    autocad_recovery=new {current_frame=frame,recovery=new {request_id="overlay-fixture"}}}));
                await Until(()=>FindOverlay("結果待核對")?.IsVisible==true);
                JsonElement Interrupted(string key,int poll=0)=>JsonSerializer.SerializeToElement(new{poll,windows=new[]{new{
                    frame.kind,frame.window_id,frame.pid,frame.hwnd,frame.processStart,recovery=new{request_id=key,target_token="token"}}}});
                overlayHost.ApplyWindowSnapshot(Interrupted("local"));
                var amber=FindOverlay("結果待核對")!;amber.UpdateLayout();
                var button=ById<Button>(amber,"overlay-unlock-recovery");
                Assert(!amber.ShowActivated&&button.Content?.ToString()=="一鍵解除暫停","Non-activating overlay offers direct unlock");
                Capture(amber,Path.Combine(output,"amber-pill.png"));
                Click(button);
                Assert(!button.IsEnabled&&button.Content?.ToString()=="解除中…"&&unlocks.Single().SequenceEqual(["--window-id","overlay-window","--request-id","local","--target-token","token"]),"Overlay sends the current frame, request and token exactly once");
                answer.SetResult(JsonSerializer.SerializeToElement(new{ok=true}));
                await Until(()=>FindOverlay("結果待核對")==null);
                for(int i=0;i<3;i++)overlayHost.ApplyWindowSnapshot(Interrupted("local",i));
                overlayHost.ApplyWindowSnapshot(JsonSerializer.SerializeToElement(new{windows=new[]{frame},
                    autocad_recovery=new {current_frame=frame,recovery=new {request_id="local"}}}));
                Assert(FindOverlay("結果待核對")==null&&unlocks.Count==1,"Late local and global polls never reopen a completed request");
                answer=new(TaskCreationOptions.RunContinuationsAsynchronously);
                overlayHost.ApplyWindowSnapshot(Interrupted("failed"));
                var retry=FindOverlay("結果待核對")!;
                Click(ById<Button>(retry,"overlay-unlock-recovery"));
                answer.SetResult(JsonSerializer.SerializeToElement(new{ok=false,error="隔離尚未完成"}));
                await Until(()=>ById<Button>(retry,"overlay-unlock-recovery").Content?.ToString()=="重試");
                overlayHost.ApplyWindowSnapshot(Interrupted("failed",1));
                Assert(ReferenceEquals(retry,FindOverlay("結果待核對")),"A failure keeps one status without reopening");
                Click(ById<Button>(retry,"overlay-dismiss-recovery"));
                overlayHost.ApplyWindowSnapshot(empty);
                overlayHost.ApplyWindowSnapshot(Interrupted("failed",2));
                Assert(FindOverlay("結果待核對")==null&&unlocks.Count==2&&overlayHost.Windows.Single().GetProperty("recovery").GetProperty("request_id").GetString()=="failed","Dismiss hides only the banner, never acknowledges recovery");
                overlayHost.ApplyWindowSnapshot(Interrupted("next"));
                Assert(FindOverlay("結果待核對")!=null,"A new incident on the same frame is still visible");
                Click(ById<Button>(FindOverlay("結果待核對")!,"overlay-unlock-recovery"));
                for(int i=1;i<=9;i++){
                    await Task.Delay(1000);
                    overlayHost.ApplyWindowSnapshot(Interrupted("next",i));
                }
                Assert(FindOverlay("結果待核對")==null&&unlocks.Count==3,"A failed attempt retires its banner despite polling, without automatic retries");
                overlayHost.ApplyWindowSnapshot(empty);
                cad.Close();
                Console.WriteLine($"CAD input overlay checks passed: {count}");app.Shutdown(0);return;
            }
            if(args.Contains("--verify-status-scheduling")){
                var clock=new MonitoringClock();
                var stalledAutoCad=new TaskCompletionSource<JsonElement>(TaskCreationOptions.RunContinuationsAsynchronously);
                var stalledRhino=new TaskCompletionSource<JsonElement>(TaskCreationOptions.RunContinuationsAsynchronously);
                var requests=new List<(string Kind,string Mode)>();
                var frames=ExperienceState.Names.Keys.Select((kind,index)=>new{kind,pid=index+1,hwnd=index+11,processStart=123,document_epoch=1}).ToArray();
                string panelText=JsonSerializer.Serialize(new{windows=frames});
                JsonElement Panel()=>JsonDocument.Parse(panelText).RootElement;
                JsonElement Row(string kind)=>JsonSerializer.SerializeToElement(new{id=kind,installed=true,
                    code=kind=="autocad"?"BRIDGE_OBSERVED":"READY",verified_windows=frames.Where(frame=>frame.kind==kind)});
                bool holdRhino=false;
                Task<JsonElement> Probe(string action,string[] arguments){
                    if(action=="windows")return Task.FromResult(Panel());
                    if(action=="history")return Task.FromResult(JsonDocument.Parse("[]").RootElement);
                    var kind=arguments[0];requests.Add((kind,arguments[1]));
                    if(kind=="autocad"){
                        int attempts=requests.Count(r=>r.Kind==kind);
                        if(attempts==1)return stalledAutoCad.Task;
                        if(attempts==2)return Task.FromException<JsonElement>(new IOException("fixture retry"));
                    }
                    if(kind=="rhino"&&holdRhino)return stalledRhino.Task;
                    return Task.FromResult(Row(kind));
                }
                using var monitor=new RuntimeHost(Path.Combine(output,"schedule-root"),[],false,Probe,clock:clock);
                string Code(string kind)=>ExperienceState.Text(monitor.Rows.Single(row=>ExperienceState.Text(row,"id")==kind),"code");
                monitor.ApplyWindowSnapshot(Panel());
                var initial=monitor.RefreshDue();
                Assert(!initial.IsCompleted&&Code("rhino")=="READY"&&Code("inventor")=="READY","Fast CADs publish before stalled AutoCAD");
                await monitor.Recheck("rhino");
                Assert(requests.Count(r=>r.Mode=="manual")==1&&requests.Contains(("rhino","manual"))&&!initial.IsCompleted,
                    "Manual Rhino check is independent of stalled AutoCAD");
                panelText=panelText.Replace("\"document_epoch\":1","\"document_epoch\":2");
                monitor.ApplyWindowSnapshot(Panel());
                Assert(Code("rhino")=="CHECKING"&&Code("inventor")=="READY","Document switch invalidates only its own row");
                _=monitor.RefreshDue();
                Assert(Code("rhino")=="READY"&&requests.Count(r=>r.Kind=="inventor")==1,"Document switch bypasses only its own cadence");
                stalledAutoCad.SetException(new IOException("fixture timeout"));await initial;
                Assert(monitor.CheckError("autocad")!=null&&monitor.CheckError("rhino")==null&&Code("rhino")=="READY",
                    "An AutoCAD timeout has no effect on ready siblings");
                async Task Advance(int seconds){clock.Advance(seconds);monitor.ApplyWindowSnapshot(Panel());await monitor.RefreshDue();}
                await Advance(9);
                Assert(requests.Count(r=>r.Kind=="autocad")==1&&requests.Count(r=>r.Kind=="inventor")==1,"No probe before its due time");
                await Advance(1);await Advance(19);
                Assert(requests.Count(r=>r.Kind=="autocad")==2&&requests.Count(r=>r.Kind=="inventor")==1,"Failure doubles only AutoCAD retry delay");
                await Advance(1);
                Assert(Code("autocad")=="BRIDGE_OBSERVED"&&requests.Count(r=>r.Kind=="inventor")==2,"Backoff recovery and stable cadence are independent");
                holdRhino=true;clock.Advance(30);monitor.ApplyWindowSnapshot(Panel());var pending=monitor.RefreshDue();
                clock.Advance(12);monitor.ApplyWindowSnapshot(Panel());_=monitor.RefreshDue();
                Assert(!pending.IsCompleted&&Code("rhino")=="CHECKING"&&Code("inventor")=="READY","Expired verification is hidden while only that CAD is stalled");
                stalledRhino.SetResult(Row("rhino"));await pending;
                Assert(Code("rhino")=="READY","Fresh verification restores the row");
                int beforeStableWindow=requests.Count;
                holdRhino=false;
                await monitor.Refresh();
                for(int seconds=0;seconds<600;seconds+=2)await Advance(2);
                var stableWindow=requests.Skip(beforeStableWindow).ToArray();
                Assert(stableWindow.All(r=>r.Mode=="background")&&stableWindow.Count(r=>r.Kind=="autocad")==61
                    &&stableWindow.Count(r=>r.Kind=="rhino")==21&&stableWindow.Count(r=>r.Kind=="inventor")==21,
                    "Ten simulated minutes preserve the passive AutoCAD cadence and reduce stable Rhino and Inventor checks to every 30 seconds");
                Console.WriteLine($"Independent scheduling checks passed: {count}");app.Shutdown(0);return;
            }
            if(args.Contains("--repro-management-refresh")){
                var faults=new List<string>();
                var snapshot=JsonDocument.Parse("""{"rows":[{"id":"autocad","installed":true,"version":"3.2.0","update":"compatible","code":"CAD_NOT_RUNNING"},{"id":"inventor","installed":true,"version":"0.1.0","update":"compatible","code":"CAD_NOT_RUNNING"},{"id":"rhino","installed":true,"version":"0.5.3","update":"compatible","code":"CAD_NOT_RUNNING"}]}""").RootElement.Clone();
                TaskCompletionSource<JsonElement>? response=null;
                var actions=new List<(string Name,string[] Args)>();
                JsonElement livePanel=JsonDocument.Parse("""{"windows":[],"requests":[]}""").RootElement;
                int historyRevision=0;
                async Task<JsonElement> ProbeManagement(string action,string[] arguments){
                    if(action=="status")return (await response!.Task).GetProperty("rows").EnumerateArray().Single(row=>ExperienceState.Text(row,"id")==arguments[0]);
                    if(action=="history")return JsonSerializer.SerializeToElement(Enumerable.Range(1,24).Select(i=>
                        new{id=i,component="autocad",tool="action-"+i,outcome=historyRevision==0?"succeeded":"failed",duration_ms=historyRevision}));
                    if(action=="windows")return livePanel;
                    actions.Add((action,arguments));return JsonSerializer.SerializeToElement(new{ok=true});
                }
                using var quietHost=new RuntimeHost(Path.Combine(output,"management-refresh-root"),[],false,ProbeManagement);
                typeof(RuntimeHost).GetProperty("Snapshot")!.SetValue(quietHost,snapshot);
                quietHost.ApplyWindowSnapshot(JsonDocument.Parse("""{"windows":[],"requests":[],"confirmations":[]}""").RootElement);
                var management=new ManagerWindow(quietHost,(_,_)=>{}){Width=720,Height=530};management.Show();management.Navigate("mcps");management.UpdateLayout();
                var original=Find<Button>(management).Single(b=>System.Windows.Automation.AutomationProperties.GetAutomationId(b)=="recheck-autocad");
                var grid=Find<McpCardGrid>(management).Single();
                var scroller=Find<ScrollViewer>(management).First(v=>v.ScrollableHeight>0);scroller.ScrollToVerticalOffset(90);management.UpdateLayout();double scroll=scroller.VerticalOffset;
                var point=original.TranslatePoint(new Point(),management);
                for(int cycle=0;cycle<3;cycle++){
                    response=new(TaskCreationOptions.RunContinuationsAsynchronously);var background=quietHost.Refresh();management.UpdateLayout();
                    var button=Find<Button>(management).Single(b=>System.Windows.Automation.AutomationProperties.GetAutomationId(b)=="recheck-autocad");
                    if(button.Content?.ToString()!="重新檢查"||!button.IsEnabled)faults.Add("Background refresh changes or disables the manual recheck button");
                    if(!ReferenceEquals(button,original)||!Find<McpCardGrid>(management).Contains(grid))faults.Add("Background refresh rebuilds MCP management cards");
                    if(cycle==0)Capture(management,Path.Combine(output,"background-refresh-144.png"),144);
                    response.SetResult(snapshot);await background;management.UpdateLayout();
                    if(Math.Abs(scroller.VerticalOffset-scroll)>.5||Math.Abs(original.TranslatePoint(new Point(),management).Y-point.Y)>.5)faults.Add("Background refresh changes scroll or button position");
                }
                response=new(TaskCreationOptions.RunContinuationsAsynchronously);var manual=quietHost.Recheck("autocad");await Task.Yield();management.UpdateLayout();
                if(!Find<Button>(management).Any(b=>System.Windows.Automation.AutomationProperties.GetAutomationId(b)=="recheck-autocad"&&b.Content?.ToString()=="檢查中…"&&!b.IsEnabled))faults.Add("Manual recheck has no progress feedback");
                if(Find<Button>(management).Any(b=>System.Windows.Automation.AutomationProperties.GetAutomationId(b)=="recheck-rhino"&&b.Content?.ToString()=="檢查中…"))faults.Add("Manual recheck changes unrelated software labels");
                response.SetResult(snapshot);await manual;management.UpdateLayout();
                Capture(management,Path.Combine(output,"management-stable-144.png"),144);
                response=new(TaskCreationOptions.RunContinuationsAsynchronously);var failing=quietHost.Refresh();response.SetException(new IOException("fixture background failure"));await failing;management.UpdateLayout();
                if(!Find<TextBlock>(management).Any(t=>t.Text=="連線狀態：檢查失敗")||!Find<Button>(management).Contains(original))faults.Add("In-place refresh hides failure or rebuilds cards");
                response=new(TaskCreationOptions.RunContinuationsAsynchronously);var recovered=quietHost.Refresh();response.SetResult(snapshot);await recovered;management.UpdateLayout();
                if(Find<TextBlock>(management).Any(t=>t.Text=="連線狀態：檢查失敗"))faults.Add("Recovered status remains stale");
                response=new(TaskCreationOptions.RunContinuationsAsynchronously);var removed=quietHost.Refresh();
                response.SetResult(JsonDocument.Parse("""{"rows":[{"id":"autocad","installed":true,"version":"3.2.0","code":"CAD_NOT_RUNNING"},{"id":"inventor","installed":true,"version":"0.1.0","code":"CAD_NOT_RUNNING"},{"id":"rhino","installed":false,"code":"NOT_INSTALLED"}]}""").RootElement.Clone());await removed;management.UpdateLayout();
                if(!Find<Button>(management).Any(b=>b.Content?.ToString()=="安裝 Rhino MCP")||Find<Button>(management).Any(b=>AutomationProperties.GetAutomationId(b)=="recheck-rhino"))faults.Add("Installation changes no longer update the catalog");
                Assert(Find<McpCardGrid>(management).Single()==grid&&Find<Button>(management).Contains(original),"Removing a sibling leaves existing MCP controls mounted");
                JsonElement Live(int revision)=>JsonSerializer.SerializeToElement(new{
                    windows=Enumerable.Range(1,7).Select(i=>new{kind="autocad",window_id="w"+i,display_name="AutoCAD 0"+i,document="sample-"+revision+".dwg",pid=i,hwnd=i,guard_protocol=4,binding=i==2?new{id="previous",label="連線 02",busy=0}:null}),
                    requests=new[]{new{id="req",kind="autocad",label="連線 01",code="ABC123"}}});
                quietHost.ApplyWindowSnapshot(Live(0));
                management.Navigate("overview");management.UpdateLayout();
                var tray=new TrayPanel(quietHost,_=>{}){ShowActivated=false};tray.Show();tray.UpdateLayout();
                var locate=ById<Button>(management,"locate-window-w1");
                var mini=ById<Button>(tray,"tray-locate-window-w1");var bind=ById<Button>(tray,"tray-bind-window-w1");
                Click(ById<Button>(management,"rename-window-w1"));management.UpdateLayout();
                var editor=ById<TextBox>(management,"window-name-w1");editor.Text="手動編輯";editor.CaretIndex=2;
                var expander=Find<Expander>(management).First();expander.IsExpanded=true;
                var mainScroll=Find<ScrollViewer>(management).First(v=>v.ScrollableHeight>0);
                var quickScroll=Find<ScrollViewer>(tray).First(v=>v.ScrollableHeight>0);
                mainScroll.ScrollToVerticalOffset(120);quickScroll.ScrollToVerticalOffset(95);management.UpdateLayout();tray.UpdateLayout();
                double mainY=mainScroll.VerticalOffset,quickY=quickScroll.VerticalOffset;
                Assert(mainY>0&&quickY>0,"Both live views have scrolled");
                for(int cycle=1;cycle<=3;cycle++){
                    response=new(TaskCreationOptions.RunContinuationsAsynchronously);
                    var refresh=quietHost.Refresh();
                    quietHost.ApplyWindowSnapshot(Live(cycle));response.SetResult(snapshot);await refresh;
                    management.UpdateLayout();tray.UpdateLayout();
                    Assert(ById<Button>(management,"locate-window-w1")==locate&&ById<Button>(tray,"tray-locate-window-w1")==mini&&ById<Button>(tray,"tray-bind-window-w1")==bind,"Window controls survive both poll types");
                    Assert(ById<TextBox>(management,"window-name-w1")==editor&&editor.Text=="手動編輯"&&editor.CaretIndex==2&&editor.IsVisible&&expander.IsExpanded&&Find<Expander>(management).Contains(expander),"Inline edit and expanded detail survive polls");
                    Assert(Math.Abs(mainY-mainScroll.VerticalOffset)<.5&&Math.Abs(quickY-quickScroll.VerticalOffset)<.5,"Overview and tray preserve scroll position");
                    Assert(Find<TextBlock>(tray).Any(t=>t.Text=="sample-"+cycle+".dwg"),"Tray document changes in place");
                }
                livePanel=Live(3);
                Click(ById<Button>(management,"save-window-w1"));management.UpdateLayout();
                Assert(actions.Single().Name=="rename-window"&&actions.Single().Args.SequenceEqual(["--window-id","w1","--name","手動編輯"])&&!editor.IsVisible,"Inline save uses the edited value and selected window");
                Click(mini);Click(bind);Click(ById<Button>(management,"bind-window-w2"));Click(ById<Button>(tray,"cancel-binding"));
                Assert(actions.Select(a=>a.Name).SequenceEqual(["rename-window","locate-window","bind-window","bind-window","cancel-binding"]),"Tray shortcuts and idle takeover issue exact commands without dialogs");
                Assert(actions[1].Args.SequenceEqual(["--window-id","w1"])&&actions[2].Args.SequenceEqual(["--request-id","req","--window-id","w1"])&&
                    actions[3].Args.SequenceEqual(["--request-id","req","--window-id","w2","--binding-id","previous"])&&actions[4].Args.SequenceEqual(["--request-id","req"]),"Binding targets the exact request, window and prior connection");
                tray.Close();management.Navigate("history");management.UpdateLayout();
                var item=Find<TextBlock>(management).Single(t=>t.Text=="action-1");
                mainScroll.ScrollToVerticalOffset(100);management.UpdateLayout();historyRevision++;
                await quietHost.RefreshHistory();management.UpdateLayout();
                Assert(Find<TextBlock>(management).Contains(item)&&Find<TextBlock>(management).Any(t=>t.Text=="失敗")&&Math.Abs(mainScroll.VerticalOffset-100)<.5,"History updates outcomes in place and retains scroll");
                management.Navigate("settings");management.UpdateLayout();
                var channel=ById<ComboBox>(management,"update-channel");
                quietHost.ApplyWindowSnapshot(Live(8));management.UpdateLayout();
                Assert(channel==ById<ComboBox>(management,"update-channel"),"Settings preserve the channel selector");
                management.Close();
                if(faults.Count>0)throw new Exception(string.Join("; ",faults.Distinct()));
                Console.WriteLine("Quiet management background refresh checks passed");app.Shutdown(0);return;
            }
            if(args.Contains("--repro-refresh-cards")){
                var delayed=new TaskCompletionSource<JsonElement>(TaskCreationOptions.RunContinuationsAsynchronously);var second=new TaskCompletionSource<JsonElement>(TaskCreationOptions.RunContinuationsAsynchronously);var secondStarted=new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);int requests=0;
                Task<JsonElement> Probe(string action,string[] arguments){
                    if(action!="status")return Task.FromResult(JsonDocument.Parse(action=="history"?"[]":"""{"windows":[],"requests":[],"confirmations":[]}""").RootElement.Clone());
                    if(arguments[0]!="rhino")return Task.FromResult(JsonSerializer.SerializeToElement(new{id=arguments[0],code="NOT_INSTALLED"}));
                    requests++;if(requests==1)return delayed.Task;if(requests==2){secondStarted.SetResult(true);return second.Task;}return Task.FromException<JsonElement>(new InvalidOperationException("fixture diagnostic failure"));
                }
                using var checking=new RuntimeHost(Path.Combine(output,"checking-root"),[],false,Probe);
                int changes=0;checking.Changed+=()=>changes++;
                var view=new ManagerWindow(checking,(_,_)=>{});view.ShowActivated=false;view.Show();view.Navigate("install");view.UpdateLayout();
                var faults=new List<string>();if(Find<TextBlock>(view).Any(t=>t.Text=="Toolkit 更新")&&Find<TextBlock>(view).Any(t=>t.Text=="MCP Toolkit"))faults.Add("Toolkit version and update cards are duplicated");
                var refresh=checking.Refresh();if(changes==0||!checking.Message.Contains("檢查"))faults.Add("Refresh has no immediate visible progress event");
                var queued=checking.Recheck("rhino");if(queued.IsCompleted||!checking.Message.Contains("排入"))faults.Add("Busy refresh drops the user's manual request");
                var result=JsonDocument.Parse("""{"id":"rhino","installed":true,"managed":true,"pending":false,"code":"CAD_NOT_RUNNING","document":null}""").RootElement.Clone();
                delayed.SetResult(result);await refresh;await secondStarted.Task;view.Navigate("overview");view.UpdateLayout();
                if(!checking.IsManualCheck||!Find<Button>(view).Any(b=>System.Windows.Automation.AutomationProperties.GetAutomationId(b)=="recheck-rhino"&&!b.IsEnabled&&b.Content?.ToString()=="檢查中…"))faults.Add("Manual MCP check does not show a disabled progress button");
                second.SetResult(result);await queued;
                if(checking.LastCheckedAt("rhino")==null||!checking.Message.Contains("完成"))faults.Add("Refresh completion has no timestamp or result");
                await checking.Recheck("rhino");
                if(!checking.Rows.Any(r=>ExperienceState.Flag(r,"installed")&&ExperienceState.Text(r,"code")=="CHECK_FAILED")||!checking.Message.Contains("fixture diagnostic failure"))faults.Add("A failed check hides installed MCPs or loses the error");
                view.Close();
                if(faults.Count>0)throw new Exception(string.Join("; ",faults));
                Console.WriteLine("Merged card and refresh feedback checks passed");app.Shutdown(0);return;
            }
            using var host=new RuntimeHost(Path.Combine(output,"isolated-root"),[],false);
            if(args.Contains("--repro-desktop-issues")){
                var faults=new List<string>();
                if(Path.GetFileName(ToolkitApplication.Root(["--new-install"]))!="McpToolkit")faults.Add("Default folder is still CadToolkit");
                var setup=new InstallWindow(host);setup.ShowActivated=false;setup.Show();setup.UpdateLayout();
                var actualIcon=NativeIconSize(setup);Console.WriteLine("Native taskbar icon (width,height,blue fill): "+actualIcon);
                if(actualIcon.fill<actualIcon.width*.8)faults.Add("Native taskbar icon has excessive empty space");
                if(!Find<TextBox>(setup).Any(t=>!t.IsReadOnly))faults.Add("Installation path cannot be edited");
                var pathBox=Find<TextBox>(setup).FirstOrDefault(t=>!t.IsReadOnly);
                if(pathBox!=null){string custom=Path.Combine(output,"自訂安裝位置");pathBox.Text=custom;typeof(InstallWindow).GetMethod("SelectPage",BindingFlags.Instance|BindingFlags.NonPublic)!.Invoke(setup,null);if(pathBox.Text!=custom||InstallLocation.Validate(pathBox.Text)!=custom)faults.Add("Custom path is lost on retry");}
                if(setup.Icon is not BitmapFrame)faults.Add("Window icon uses natural-size vector instead of a multiresolution icon");
                setup.Close();
                typeof(RuntimeHost).GetProperty("Snapshot")!.SetValue(host,JsonDocument.Parse("""{"rows":[{"id":"rhino","installed":true,"code":"READY","document":{"name":"closed model"}},{"id":"inventor","installed":true,"code":"READY","document":{"name":"closed part"}}]}""").RootElement.Clone());
                host.ApplyWindowSnapshot(JsonDocument.Parse("""{"windows":[],"requests":[],"confirmations":[]}""").RootElement);
                if(host.Rows.Any(r=>ExperienceState.Text(r,"code")=="READY"||r.GetProperty("document").ValueKind!=JsonValueKind.Null))faults.Add("Cached readiness survives visible-window close");
                if(faults.Count>0)throw new Exception(string.Join("; ",faults));
                Console.WriteLine("Desktop issue reproduction passed");app.Shutdown(0);return;
            }
            var fixture=JsonDocument.Parse("""
            {"at":"2026-11-16T10:00:00Z","rows":[
            {"id":"rhino","code":"READY","installed":true,"managed":true,"version":"0.5.3","update":"compatible","endpoint":"127.0.0.1:1999","verified_windows":[{"pid":501,"hwnd":1501,"processStart":1,"instance_id":"rhino-one"}],"document":{"name":"練習模型.3dm"}},
            {"id":"autocad","code":"CAD_NOT_RUNNING","installed":true,"managed":true,"version":"3.2.0","update":"compatible","endpoint":"檔案 IPC · 無網路端口","document":null},
            {"id":"inventor","code":"READY","installed":true,"managed":true,"version":"0.1.0","update":"compatible","endpoint":"COM · 無網路端口","verified_windows":[{"pid":502,"hwnd":1502,"processStart":1,"instance_id":null}],"document":null}],
            "history":[{"component":"rhino","tool":"create_object","outcome":"succeeded","at":"2026-11-16T10:00:00Z","duration_ms":142}]}
            """);
            typeof(RuntimeHost).GetProperty("Snapshot")!.SetValue(host,fixture.RootElement.Clone());
            host.ApplyWindowSnapshot(JsonDocument.Parse("""{"requests":[],"confirmations":[],"autocad_products":[{"product":"AutoCAD","executable":"C:/acad.exe"}],"windows":[{"kind":"rhino","window_id":"initial-rhino","pid":501,"hwnd":1501,"processStart":1,"instance_id":"rhino-one","display_name":"Rhino 01","document":"練習模型.3dm","binding":null},{"kind":"inventor","window_id":"initial-inventor","pid":502,"hwnd":1502,"processStart":1,"instance_id":null,"display_name":"Inventor 01","binding":null}]}""").RootElement);
            var window=new ManagerWindow(host,(_,_)=>{});window.ShowActivated=false;window.Show();
            foreach(string page in new[]{"overview","mcps","history","settings"}){
                host.ApplyWindowSnapshot(host.WindowPanel);
                window.Navigate(page);window.UpdateLayout();Assert(Find<Button>(window).All(b=>b.Focusable),"Keyboard focus "+page);
                Assert(!Find<TextBlock>(window).Any(t=>t.Text.Contains("最新版本")),"Compatibility is not an online latest assertion");
                if(page=="overview"){
                    foreach(string name in new[]{"Rhino","AutoCAD","Inventor"})Assert(Find<Button>(window).Any(b=>b.IsVisible&&b.Content?.ToString()=="開啟 "+name),"Correct application action "+name);
                    Assert(Find<TextBlock>(window).Any(t=>t.Text=="Inventor 01"),"Inventor home frame remains named without a document");
                    Assert(Find<Image>(window).Count()>=6,"Native application and document icons");
                }
                foreach(int dpi in new[]{96,144,192})Capture(window,Path.Combine(output,page+"-"+dpi+".png"),dpi);
            }
            window.Close();
            typeof(UpdateController).GetProperty("Available")!.SetValue(host.Updates,JsonDocument.Parse("""{"version":"0.5.1-beta.1","beta":true,"notes":"Beta 測試版：更新會保留原安裝位置、視窗名稱與 MCP 啟用設定。"}""").RootElement.Clone());
            var updateView=new ManagerWindow(host,(_,_)=>{});updateView.ShowActivated=false;updateView.Show();updateView.Navigate("install");updateView.UpdateLayout();
            Assert(Find<Button>(updateView).Any(b=>b.Content?.ToString()=="立即更新（保留設定）"),"Available update exposes a single retained-settings action");
            Assert(Find<Button>(updateView).Any(b=>b.Content?.ToString()=="稍後提醒")&&Find<Button>(updateView).Any(b=>b.Content?.ToString()=="略過此版本"),"Update reminder choices remain available");
            Capture(updateView,Path.Combine(output,"beta-update-144.png"),144);updateView.Navigate("settings");updateView.UpdateLayout();
            Assert(Find<Button>(updateView).Any(b=>b.Content?.ToString()=="完整解除安裝 MCP Toolkit"),"Complete uninstaller is accessible in settings");updateView.Close();
            var removal=new UninstallWindow(host.Root);removal.ShowActivated=false;removal.Show();removal.UpdateLayout();
            Assert(Find<Button>(removal).Any(b=>b.Content?.ToString()=="確認完整解除安裝"),"Removal requires explicit scope confirmation");
            Capture(removal,Path.Combine(output,"uninstall-144.png"),144);removal.Close();
            var windowsFixture=JsonDocument.Parse("""
            {"requests":[{"id":"request-a","kind":"rhino","label":"連線 01","code":"ABC123"},{"id":"request-b","kind":"autocad","label":"連線 02","code":"DEF456"}],
             "confirmations":[{"id":"binding-b","label":"連線 03","window_name":"Rhino 02 · 零件測試","context":{"document_serial":22,"document_epoch":3,"document":"新文件.3dm"}}],
             "windows":[
              {"kind":"rhino","window_id":"one","display_name":"Rhino 01 · 造型工作台","guard_protocol":1,"pid":101,"hwnd":1001,"port":1999,"version":"0.5.3","document":"同名文件.3dm","binding":null},
              {"kind":"rhino","window_id":"two","display_name":"Rhino 02 · 零件測試","guard_protocol":1,"pid":102,"hwnd":1002,"port":2000,"version":"0.5.3","document":"同名文件.3dm","binding":{"id":"binding-b","label":"連線 03","busy":0}},
              {"kind":"autocad","window_id":"three","display_name":"AutoCAD 01","document":"B1_QR_R10.dwg","guard_protocol":4,"recovery":{"request_id":"fixture-recovery","command":"create-circle","interrupted_document":{"name":"B1_QR_R10.dwg"}},"pid":103,"hwnd":1003,"binding":null},
              {"kind":"autocad","window_id":"four","display_name":"AutoCAD 02","document":"東側立面.dwg","guard_protocol":4,"pid":104,"hwnd":1004,"binding":null},
              {"kind":"inventor","window_id":"five","display_name":"Inventor 01","pid":105,"hwnd":1005,"binding":null}]}
            """);
            host.ApplyWindowSnapshot(windowsFixture.RootElement);
            var picker=new ManagerWindow(host,(_,_)=>{});picker.ShowActivated=false;picker.Show();picker.UpdateLayout();
            Assert(Find<ComboBox>(picker).Single().Items.Count==2,"Multiple pending conversations are distinguishable");
            Assert(Find<Button>(picker).Any(b=>b.Content?.ToString()=="連線")&&Find<Button>(picker).Any(b=>b.Content?.ToString()=="轉交並連線"),"Free and occupied windows have explicit actions");
            Assert(Find<TextBlock>(picker).Any(t=>t.Text=="Rhino 01 · 造型工作台")&&Find<TextBlock>(picker).Any(t=>t.Text=="Rhino 02 · 零件測試"),"Window identity is independent of same-name files");
            Assert(!Find<Button>(picker).Any(b=>b.Content?.ToString()=="確認使用目前文件"),"Legacy document confirmations ignored");
            Assert(ById<Button>(picker,"bind-window-one").IsVisible&&!ById<Button>(picker,"bind-window-three").IsVisible,"Only matching CAD windows are selectable");
            foreach(int dpi in new[]{96,144,192})Capture(picker,Path.Combine(output,"overview-pending-"+dpi+".png"),dpi);
            Find<ComboBox>(picker).Single().SelectedIndex=1;picker.UpdateLayout();
            Assert(!ById<Button>(picker,"bind-window-one").IsVisible&&ById<Button>(picker,"bind-window-three").IsVisible,"Switching requests updates eligible targets");
            ById<Button>(picker,"unlock-recovery-three").BringIntoView();picker.UpdateLayout();
            foreach(int dpi in new[]{96,144,192})Capture(picker,Path.Combine(output,"overview-recovery-"+dpi+".png"),dpi);
            picker.Close();
            var multiFixture=System.Text.Json.Nodes.JsonNode.Parse(fixture.RootElement.GetRawText())!;
            multiFixture["rows"]!.AsArray().Single(row=>row?["id"]?.GetValue<string>()=="inventor")!["code"]="SELECT_TARGET";
            typeof(RuntimeHost).GetProperty("Snapshot")!.SetValue(host,JsonSerializer.SerializeToElement(multiFixture));
            var multi=new ManagerWindow(host,(_,_)=>{});multi.ShowActivated=false;multi.Show();multi.UpdateLayout();
            foreach(string name in new[]{"AutoCAD 01","AutoCAD 02","Inventor 01"})
                Assert(Find<TextBlock>(multi).Any(t=>t.Text==name),"Named native frames "+name);
            Assert(Find<TextBlock>(multi).Count(t=>t.Text.Contains("對話綁定尚未開放"))==1,"Only Inventor shows the unavailable binding message");
            Capture(multi,Path.Combine(output,"multi-window-overview-144.png"),144);multi.Close();
            var install=new InstallWindow(host,"rhino");install.ShowActivated=false;install.Show();install.UpdateLayout();
            Assert(Find<TextBlock>(install).Any(t=>t.Text=="選擇要連線的 CAD 軟體")&&Find<Button>(install).Any(b=>b.Content?.ToString()=="下一步，選擇 AI 平台"),"CAD selection leads to platform setup");
            Assert(!Find<TextBlock>(install).Any(t=>t.Text.Contains("首次設定 ·")||t.Text.Contains("1 / 8")),"Old wizard is not presented");
            Assert(Find<CheckBox>(install).Count()==3,"Three independently selectable MCPs");
            Assert(ExperienceState.ExecutableNames("autocad").SequenceEqual(new[]{"acad.exe","acadlt.exe"}),"AutoCAD and LT are included in detection and update process guards");
            var installPath=Find<TextBox>(install).First(t=>!t.IsReadOnly);installPath.Text=@"C:\Users\Demo\AppData\Local\McpToolkit";
            Capture(install,Path.Combine(output,"install-selection-144.png"),144);install.Close();
            var popup=new TrayPanel(host,_=>{});popup.ShowActivated=false;popup.Show();popup.UpdateLayout();
            Assert(popup.ShowInTaskbar==false&&popup.Width==410,"Compact notification-area panel");
            Assert(Find<TextBlock>(popup).Any(t=>t.Text=="Rhino 01 · 造型工作台")&&Find<TextBlock>(popup).Any(t=>t.Text=="Rhino 02 · 零件測試"),"Tray names each window independently of the health-probe document");
            Assert(ById<Button>(popup,"tray-bind-window-one").IsVisible&&ById<Button>(popup,"tray-locate-window-three").IsVisible,"Tray has direct actions");
            Assert(Find<TextBlock>(popup).Any(t=>t.Text=="B1_QR_R10.dwg")&&!Find<TextBlock>(popup).Any(t=>t.Text.Contains("無網路端口")),"Tray shows actual file and hides transports");
            foreach(int dpi in new[]{96,144,192})Capture(popup,Path.Combine(output,"tray-"+dpi+".png"),dpi);
            ById<Button>(popup,"tray-unlock-recovery-three").BringIntoView();popup.UpdateLayout();
            foreach(int dpi in new[]{96,144,192})Capture(popup,Path.Combine(output,"tray-recovery-"+dpi+".png"),dpi);
            popup.Close();
            using var plain=ToolkitVisuals.TrayIcon(false);using var connected=ToolkitVisuals.TrayIcon(true);Assert(plain.Width==32&&connected.Width==32,"Native plug tray icons render");
            using(var ico=File.Create(Path.Combine(output,"mcp-toolkit.ico")))plain.Save(ico);
            File.WriteAllText(Path.Combine(output,"report.json"),JsonSerializer.Serialize(new{passed=true,assertions=count,scope="Native WPF render, real assets, keyboard focus, state labels; fixture data, no CAD edits"}));Console.WriteLine("Desktop checks passed: "+count);app.Shutdown(0);
        }catch(Exception ex){Console.Error.WriteLine(ex);app.Shutdown(1);}};Environment.ExitCode=app.Run();
    }
}
