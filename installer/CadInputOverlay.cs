using System.IO;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Threading;

namespace CadToolkit;

sealed class CadInputOverlay : IDisposable
{
    readonly RuntimeHost host;
    readonly string signalDirectory;
    readonly FileSystemWatcher watcher;
    readonly Dispatcher dispatcher=Dispatcher.CurrentDispatcher;
    readonly DispatcherTimer follow;
    sealed record Surface(Window Window,Button? Unlock,TextBlock? Caption){
        public RecoveryTarget? Target;
    }
    readonly Dictionary<nint,Surface> surfaces=new();
    // Acknowledging a banner is independent of permission to write. Keep the
    // decision across missing polls, minimize/restore and local/global fallback.
    readonly HashSet<string> dismissed=new();
    readonly Dictionary<string,long> failureUntil=new();
    JsonElement[] locks=[];
    bool disposed;
    readonly DispatcherTimer settle=new(){Interval=TimeSpan.FromMilliseconds(65)};
    const string LockMarker="toolkit-input-lock.json";
    const int NoActivate=0x08000000, Transparent=0x20;
    [StructLayout(LayoutKind.Sequential)]
    struct Rect { public int Left,Top,Right,Bottom; }
    [StructLayout(LayoutKind.Sequential)]
    struct MonitorInfo { public int Size; public Rect Monitor,Work; public uint Flags; }
    [DllImport("user32.dll")] static extern bool IsWindowEnabled(nint h);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(nint h);
    [DllImport("user32.dll")] static extern bool IsIconic(nint h);
    [DllImport("user32.dll")] static extern bool IsZoomed(nint h);
    [DllImport("user32.dll")] static extern nint MonitorFromWindow(nint h,uint flags);
    [DllImport("user32.dll",EntryPoint="GetMonitorInfoW")] static extern bool GetMonitorInfo(nint monitor,ref MonitorInfo info);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(nint h,out int pid);
    [DllImport("user32.dll")] static extern bool GetWindowRect(nint h,out Rect rect);
    [DllImport("user32.dll")] static extern nint GetWindow(nint h,uint relation);
    [DllImport("user32.dll")] static extern bool SetWindowPos(nint h,nint after,int x,int y,int width,int height,uint flags);
    [DllImport("user32.dll",EntryPoint="GetWindowLongW")] static extern int GetWindowLong(nint h,int index);
    [DllImport("user32.dll",EntryPoint="SetWindowLongW")] static extern int SetWindowLong(nint h,int index,int bits);
    [DllImport("user32.dll")] static extern uint GetDpiForWindow(nint h);
    [DllImport("user32.dll")] static extern nint SetThreadDpiAwarenessContext(nint context);
    [DllImport("dwmapi.dll")] static extern int DwmGetWindowAttribute(nint h,int attribute,out Rect rect,int size);
    static readonly nint PerMonitorV2=new(-4);

    public CadInputOverlay(RuntimeHost host)
    {
        this.host=host;
        signalDirectory=Path.Combine(host.Root,"ipc");
        Directory.CreateDirectory(signalDirectory);
        watcher=new FileSystemWatcher(signalDirectory,LockMarker){IncludeSubdirectories=true,NotifyFilter=NotifyFilters.FileName|NotifyFilters.LastWrite|NotifyFilters.DirectoryName};
        watcher.Created+=OnSignal;watcher.Changed+=OnSignal;watcher.Deleted+=OnSignal;watcher.Renamed+=OnSignal;
        watcher.EnableRaisingEvents=true;
        follow=new DispatcherTimer(DispatcherPriority.Background){Interval=TimeSpan.FromMilliseconds(45)};
        follow.Tick+=(_,_)=>Render();
        settle.Tick+=(_,_)=>{settle.Stop();ReadInputLock();Render();};
        host.WindowsChanged+=Render;host.UnlockChanged+=Render;host.UnlockFinished+=Finished;
        ReadInputLock();Render();
    }

    void OnSignal(object sender,FileSystemEventArgs e){
        dispatcher.BeginInvoke(DispatcherPriority.Normal,()=>{if(!disposed){ReadInputLock();Render();settle.Stop();settle.Start();}});
    }

    void ReadInputLock(){
        try{
            locks=Directory.EnumerateDirectories(signalDirectory,"window-*").Prepend(signalDirectory)
                .Select(directory=>ExperienceState.Read(directory,LockMarker))
                .Where(row=>ExperienceState.Text(row,"mode")=="write"&&Guid.TryParseExact(ExperienceState.Text(row,"request_id"),"N",out _)).ToArray();
        }catch(IOException){locks=[];}catch(UnauthorizedAccessException){locks=[];}
    }

    static bool Number(JsonElement row,string key,out long value)=>long.TryParse(ExperienceState.Text(row,key),out value);
    static bool Frame(JsonElement row,out nint hwnd){
        hwnd=0;
        if(!Number(row,"hwnd",out long handle)||!Number(row,"pid",out long expected)||!row.TryGetProperty("processStart",out var at)||at.ValueKind!=JsonValueKind.Number||!at.TryGetDouble(out double start))
            return false;
        var target=(nint)handle;
        if(GetWindowThreadProcessId(target,out int pid)==0||pid!=expected)return false;
        try{
            using var process=Process.GetProcessById(pid);
            if(Math.Abs((process.StartTime.ToUniversalTime()-DateTime.UnixEpoch).TotalSeconds-start)>.1)return false;
        }catch(ArgumentException){return false;}catch(InvalidOperationException){return false;}catch(System.ComponentModel.Win32Exception){return false;}
        hwnd=target;return true;
    }

    void Dismiss(string request){
        failureUntil.Remove(request);
        if(request.Length>0) dismissed.Add(request);
        Render();
    }
    void Finished(string request,bool success){
        if(request.Length==0)return;
        if(success||!surfaces.Values.Any(s=>s.Target?.Request==request))Dismiss(request);
        else failureUntil[request]=Environment.TickCount64+8000;
    }
    bool ShowReview(nint frame,RecoveryTarget target){
        string id=target.Request;
        if(dismissed.Contains(id))return false;
        bool existing=surfaces.TryGetValue(frame,out var current)&&current.Target?.Request==id;
        if(host.Unlocking(id)){failureUntil.Remove(id);return existing;}
        if(!failureUntil.TryGetValue(id,out long until))return true;
        if(existing&&Environment.TickCount64<until)return true;
        failureUntil.Remove(id);dismissed.Add(id);return false;
    }
    void Render(){
        if(disposed)return;
        var wanted=new Dictionary<nint,RecoveryTarget?>();
        var global=RecoveryTarget.Global(host.WindowPanel);
        var frames=host.Windows.Where(w=>ExperienceState.Text(w,"kind")=="autocad").ToArray();
        foreach(var candidate in frames){
            var pending=RecoveryTarget.ForWindow(candidate,global);
            if(pending==null&&locks.Length==0)continue;
            if(!Frame(candidate,out var frame))continue;
            if(!IsWindowEnabled(frame)&&locks.Any(row=>Frame(row,out var verified)&&verified==frame))wanted[frame]=null;
            else if(pending!=null&&IsWindowEnabled(frame)&&ShowReview(frame,pending))wanted[frame]=pending;
        }
        if(global!=null&&!frames.Any(global.Matched)&&Frame(global.Frame,out var fallback)&&IsWindowEnabled(fallback)&&ShowReview(fallback,global))
            wanted.TryAdd(fallback,global);
        foreach(var key in surfaces.Keys.Where(k=>!wanted.ContainsKey(k)).ToArray())Hide(key);
        if(wanted.Count==0&&locks.Length==0&&
            (global==null||dismissed.Contains(global.Request))&&
            !frames.Any(w=>RecoveryTarget.Local(w) is { } local&&!dismissed.Contains(local.Request))){
            follow.Stop();return;
        }
        var interval=TimeSpan.FromMilliseconds(wanted.ContainsValue(null)?30:150);
        if(follow.Interval!=interval)follow.Interval=interval;
        if(!follow.IsEnabled)follow.Start();
        foreach(var (frame,target) in wanted){
            if(!IsWindowVisible(frame)||IsIconic(frame)){Hide(frame);continue;}
            bool review=target!=null;
            if(!surfaces.TryGetValue(frame,out var surface)||(surface.Unlock!=null)!=review){
                Hide(frame);surfaces[frame]=surface=Create(review);
                // Avoid linking input queues with a blocked CAD thread.
                var handle=new WindowInteropHelper(surface.Window).EnsureHandle();
                SetWindowLong(handle,-20,GetWindowLong(handle,-20)|NoActivate|(review?0:Transparent));
                if(!Position(handle,frame,review,false)){Hide(frame);continue;}
                surface.Window.Show();
            }
            surface.Target=target;
            if(target!=null){
                bool running=host.Unlocking(target.Request);
                surface.Unlock!.IsEnabled=!running&&target.Blocked=="";
                string message=host.UnlockError(target.Request);
                surface.Unlock.Content=running?"解除中…":message!=""?"重試":"一鍵解除暫停";
                string caption=running?"正在檢查，舊指令不重送":message!=""?"仍暫停，可在 Toolkit 重試":
                    target.Blocked!=""?"等待 CAD 完成指令":"寫入已暫停";
                if(message=="")message=target.Blocked;
                surface.Caption!.Text=caption;
                surface.Caption.ToolTip=message==""?target.Summary:message;
            }
            var shown=new WindowInteropHelper(surface.Window).Handle;
            if(!Position(shown,frame,review,!IsWindowVisible(shown)))Hide(frame);
        }
    }

    static bool Position(nint window,nint frame,bool review,bool show){
        // DWM reports physical screen pixels. Use the same coordinate space for
        // SetWindowPos, including monitors whose desktop origin is not zero.
        nint previous=SetThreadDpiAwarenessContext(PerMonitorV2);
        try{
            Rect bounds;
            if(previous==0||DwmGetWindowAttribute(frame,9,out bounds,Marshal.SizeOf<Rect>())!=0)
                if(!GetWindowRect(frame,out bounds))return false;
            if(IsZoomed(frame)){
                // Maximized frames can include outer resize borders beyond the
                // work area. Keep the painted outline on visible desktop pixels.
                var monitor=new MonitorInfo{Size=Marshal.SizeOf<MonitorInfo>()};
                if(GetMonitorInfo(MonitorFromWindow(frame,2),ref monitor)){
                    bounds.Left=Math.Max(bounds.Left,monitor.Work.Left);
                    bounds.Top=Math.Max(bounds.Top,monitor.Work.Top);
                    bounds.Right=Math.Min(bounds.Right,monitor.Work.Right);
                    bounds.Bottom=Math.Min(bounds.Bottom,monitor.Work.Bottom);
                }
            }
            int width=bounds.Right-bounds.Left,height=bounds.Bottom-bounds.Top;
            if(width<150||height<80)return false;
            double scale=Math.Max(96u,GetDpiForWindow(frame))/96.0;
            nint above=GetWindow(frame,3);
            uint flags=0x210u|(show?0x40u:0)|(above==window?0x4u:0);
            if(review){
                int panel=Math.Min(width,(int)(340*scale));
                return SetWindowPos(window,above,bounds.Left+(width-panel)/2,bounds.Top+(int)(38*scale),panel,(int)(44*scale),flags);
            }
            return SetWindowPos(window,above,bounds.Left,bounds.Top,width,height,flags);
        }finally{if(previous!=0)SetThreadDpiAwarenessContext(previous);}
    }

    Surface Create(bool review){
        var window=new Window{AllowsTransparency=true,Background=Brushes.Transparent,WindowStyle=WindowStyle.None,
            ResizeMode=ResizeMode.NoResize,ShowActivated=false,ShowInTaskbar=false,Title=review?"結果待核對":"AI 修改中",
            FontFamily=new FontFamily("Microsoft JhengHei UI")};
        var content=new Grid();
        Button? button=null,close=null;TextBlock? caption=null;
        if(review){
            var row=new StackPanel{Orientation=Orientation.Horizontal,HorizontalAlignment=HorizontalAlignment.Center,VerticalAlignment=VerticalAlignment.Center};
            caption=new TextBlock{Text="寫入已暫停",Foreground=ToolkitVisuals.Color("#76460C"),FontWeight=FontWeights.SemiBold,MaxWidth=155,TextTrimming=TextTrimming.CharacterEllipsis,VerticalAlignment=VerticalAlignment.Center,Margin=new Thickness(0,0,12,0)};
            row.Children.Add(caption);
            button=new Button{Content="一鍵解除暫停",Padding=new Thickness(9,4,9,4),VerticalAlignment=VerticalAlignment.Center};
            System.Windows.Automation.AutomationProperties.SetAutomationId(button,"overlay-unlock-recovery");
            row.Children.Add(button);
            close=new Button{Content="×",FontSize=16,Width=26,Height=26,Margin=new Thickness(6,0,0,0),
                Background=Brushes.Transparent,BorderThickness=new Thickness(0),ToolTip="收起這筆提示，保留寫入暫停。可在 MCP Toolkit 重試。"};
            System.Windows.Automation.AutomationProperties.SetAutomationId(close,"overlay-dismiss-recovery");
            System.Windows.Automation.AutomationProperties.SetName(close,"收起這筆提示");
            row.Children.Add(close);
            content.Children.Add(new Border{Background=ToolkitVisuals.Color("#FFF3D5"),BorderBrush=ToolkitVisuals.Color("#E4A24A"),BorderThickness=new Thickness(1),CornerRadius=new CornerRadius(8),Child=row});
        }else{
            content.IsHitTestVisible=false;
            var red=ToolkitVisuals.Color("#ED334D");
            content.Children.Add(new Border{BorderBrush=red,BorderThickness=new Thickness(3)});
            var row=new StackPanel{Orientation=Orientation.Horizontal,VerticalAlignment=VerticalAlignment.Center};
            var icon=new System.Windows.Shapes.Path{Data=Geometry.Parse("M4,7 L4,5 A4,4 0 0 1 12,5 L12,7 M2,7 L14,7 L14,16 L2,16 Z M8,10 L8,13"),
                Stroke=Brushes.White,StrokeThickness=1.4,Width=16,Height=16,Stretch=Stretch.Uniform,VerticalAlignment=VerticalAlignment.Center};
            row.Children.Add(icon);
            row.Children.Add(new TextBlock{Text="AI 修改中",Foreground=Brushes.White,Margin=new Thickness(7,0,0,0),FontWeight=FontWeights.SemiBold});
            content.Children.Add(new Border{HorizontalAlignment=HorizontalAlignment.Center,VerticalAlignment=VerticalAlignment.Top,
                Margin=new Thickness(0,38,0,0),Background=ToolkitVisuals.Color("#AD1831"),Padding=new Thickness(12,5,12,5),CornerRadius=new CornerRadius(14),Child=row});
        }
        window.Content=content;
        var surface=new Surface(window,button,caption);
        if(close!=null)close.Click+=(_,_)=>{if(surface.Target is { } current)Dismiss(current.Request);};
        if(button!=null)button.Click+=async(_,_)=>{if(surface.Target is { } current&&button.IsEnabled)await current.Unlock(host);};
        return surface;
    }

    void Hide(nint frame){if(surfaces.Remove(frame,out var surface))surface.Window.Close();}
    public void Dispose(){
        disposed=true;follow.Stop();settle.Stop();watcher.Dispose();
        host.WindowsChanged-=Render;host.UnlockChanged-=Render;host.UnlockFinished-=Finished;
        foreach(var key in surfaces.Keys.ToArray())Hide(key);
    }
}
