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
    readonly Action openReview;
    readonly string signalDirectory;
    readonly FileSystemWatcher watcher;
    readonly Dispatcher dispatcher=Dispatcher.CurrentDispatcher;
    readonly DispatcherTimer follow;
    Window? overlay;
    nint owner;
    bool reviewing, disposed;
    JsonElement inputLock;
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

    public CadInputOverlay(RuntimeHost host,Action openReview)
    {
        this.host=host;this.openReview=openReview;
        signalDirectory=Path.Combine(host.Root,"ipc");
        Directory.CreateDirectory(signalDirectory);
        watcher=new FileSystemWatcher(signalDirectory,LockMarker){NotifyFilter=NotifyFilters.FileName|NotifyFilters.LastWrite};
        watcher.Created+=OnSignal;watcher.Changed+=OnSignal;watcher.Deleted+=OnSignal;watcher.Renamed+=OnSignal;
        watcher.EnableRaisingEvents=true;
        follow=new DispatcherTimer(DispatcherPriority.Background){Interval=TimeSpan.FromMilliseconds(45)};
        follow.Tick+=(_,_)=>Render();
        host.WindowsChanged+=Render;
        ReadInputLock();Render();
    }

    void OnSignal(object sender,FileSystemEventArgs e){
        dispatcher.BeginInvoke(DispatcherPriority.Normal,()=>{if(!disposed){ReadInputLock();Render();}});
    }

    void ReadInputLock()=>inputLock=ExperienceState.Read(signalDirectory,LockMarker);

    static bool Number(JsonElement row,string key,out long value)=>long.TryParse(ExperienceState.Text(row,key),out value);
    static bool Frame(JsonElement row,out nint hwnd){
        hwnd=0;
        if(!Number(row,"hwnd",out long handle)||!Number(row,"pid",out long expected)||!row.TryGetProperty("processStart",out var at)||!at.TryGetDouble(out double start))
            return false;
        var target=(nint)handle;
        if(GetWindowThreadProcessId(target,out int pid)==0||pid!=expected)return false;
        try{
            using var process=Process.GetProcessById(pid);
            if(Math.Abs((process.StartTime.ToUniversalTime()-DateTime.UnixEpoch).TotalSeconds-start)>.1)return false;
        }catch(ArgumentException){return false;}catch(InvalidOperationException){return false;}catch(System.ComponentModel.Win32Exception){return false;}
        hwnd=target;return true;
    }

    public bool HasReviewTarget(){
        var frame=ReviewFrame();return frame!=0&&IsWindowVisible(frame)&&!IsIconic(frame);
    }

    nint ReviewFrame(){
        if(!host.WindowPanel.TryGetProperty("autocad_recovery",out var status)||
            !status.TryGetProperty("recovery",out var pending)||pending.ValueKind!=JsonValueKind.Object||
            !status.TryGetProperty("current_frame",out var frame)||frame.ValueKind!=JsonValueKind.Object||!Frame(frame,out nint target))
            return 0;
        return target;
    }

    void Render(){
        nint frame=0;
        if(ExperienceState.Text(inputLock,"mode")=="write"&&Guid.TryParseExact(ExperienceState.Text(inputLock,"request_id"),"N",out _)
            &&Frame(inputLock,out nint lockedWindow)){
            foreach(var candidate in host.Windows){
                if(ExperienceState.Text(candidate,"kind")=="autocad"&&
                    Frame(candidate,out var verified)&&verified==lockedWindow&&!IsWindowEnabled(verified)){
                    frame=verified;break;
                }
            }
        }
        bool review=frame==0;
        if(review)frame=ReviewFrame();
        if(frame==0){Hide();follow.Stop();return;}
        var interval=TimeSpan.FromMilliseconds(review?150:30);
        if(follow.Interval!=interval)follow.Interval=interval;
        if(!follow.IsEnabled)follow.Start();
        if(!IsWindowVisible(frame)||IsIconic(frame)){Hide();return;}
        if(review&&!IsWindowEnabled(frame)){Hide();return;}
        if(overlay==null||owner!=frame||reviewing!=review){
            Hide();owner=frame;reviewing=review;overlay=Create(review);
            // An owner from another process can attach its input queue and make
            // the overlay wait on the CAD thread that is busy doing the write.
            var helper=new WindowInteropHelper(overlay);
            var overlayHandle=helper.EnsureHandle();
            SetWindowLong(overlayHandle,-20,GetWindowLong(overlayHandle,-20)|NoActivate|(review?0:Transparent));
            if(!Position(overlayHandle,frame,review,false)){Hide();return;}
            overlay.Show();
        }
        var shownHandle=new WindowInteropHelper(overlay).Handle;
        // A tray process started with SW_HIDE can suppress its first window's
        // normal WPF show. Expose the overlay explicitly without activation.
        if(!Position(shownHandle,frame,review,!IsWindowVisible(shownHandle)))Hide();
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
                int panel=Math.Min(width,(int)(290*scale));
                return SetWindowPos(window,above,bounds.Left+(width-panel)/2,bounds.Top+(int)(38*scale),panel,(int)(44*scale),flags);
            }
            return SetWindowPos(window,above,bounds.Left,bounds.Top,width,height,flags);
        }finally{if(previous!=0)SetThreadDpiAwarenessContext(previous);}
    }

    Window Create(bool review){
        var window=new Window{AllowsTransparency=true,Background=Brushes.Transparent,WindowStyle=WindowStyle.None,
            ResizeMode=ResizeMode.NoResize,ShowActivated=false,ShowInTaskbar=false,Title=review?"結果待核對":"AI 修改中",
            FontFamily=new FontFamily("Microsoft JhengHei UI")};
        var content=new Grid();
        if(review){
            var row=new StackPanel{Orientation=Orientation.Horizontal,HorizontalAlignment=HorizontalAlignment.Center,VerticalAlignment=VerticalAlignment.Center};
            row.Children.Add(new TextBlock{Text="結果待核對",Foreground=ToolkitVisuals.Color("#76460C"),FontWeight=FontWeights.SemiBold,VerticalAlignment=VerticalAlignment.Center,Margin=new Thickness(0,0,14,0)});
            var button=new Button{Content="開啟核對",Padding=new Thickness(9,4,9,4),VerticalAlignment=VerticalAlignment.Center};
            button.Click+=(_,_)=>openReview();
            row.Children.Add(button);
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
        window.Content=content;return window;
    }

    void Hide(){overlay?.Close();overlay=null;owner=0;}
    public void Dispose(){disposed=true;follow.Stop();watcher.Dispose();host.WindowsChanged-=Render;Hide();}
}
