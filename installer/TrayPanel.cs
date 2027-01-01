using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using static CadToolkit.ToolkitVisuals;

namespace CadToolkit;

public sealed class TrayPanel : Window
{
    readonly RuntimeHost host;
    readonly Action<string> manage;
    readonly WorkspaceView workspace;
    readonly HistoryView history=new(){Margin=new Thickness(18,0,18,0)};
    readonly Button update;
    readonly Decorator content=new();
    readonly TextBlock footer=Text("",10,color:Muted);
    string tab="status";
    public TrayPanel(RuntimeHost host,Action<string> manage) {
        this.host=host;this.manage=manage;Width=410;MaxHeight=640;SizeToContent=SizeToContent.Height;WindowStyle=WindowStyle.None;ResizeMode=ResizeMode.NoResize;ShowInTaskbar=false;Topmost=true;AllowsTransparency=true;Background=Brushes.Transparent;FontFamily=new FontFamily("Microsoft JhengHei UI");
        Resources.Add(typeof(Button),ButtonStyle());
        var shell=new DockPanel();Content=new Border{Child=shell,Background=Color("#F4F7FC"),BorderBrush=Line,BorderThickness=new Thickness(1),CornerRadius=new CornerRadius(10),ClipToBounds=true};
        var header=new DockPanel{Margin=new Thickness(18,18,14,10)};DockPanel.SetDock(header,Dock.Top);shell.Children.Add(header);
        var settings=Button("",()=>{Hide();manage("settings");});settings.Content=Gear();settings.ToolTip="設定與更新";System.Windows.Automation.AutomationProperties.SetName(settings,"設定與更新");settings.Background=Brushes.Transparent;settings.BorderThickness=new Thickness(0);DockPanel.SetDock(settings,Dock.Right);header.Children.Add(settings);header.Children.Add(Logo(20));header.Children.Add(Text("MCP Toolkit",14,true));
        var tabs=new WrapPanel{Margin=new Thickness(18,0,18,3)};tabs.Children.Add(Button("MCP 狀態",()=>{tab="status";Render();}));tabs.Children.Add(Button("最近指令",()=>{tab="history";Render();}));DockPanel.SetDock(tabs,Dock.Top);shell.Children.Add(tabs);
        var bottom=new DockPanel{Margin=new Thickness(16,9,10,10)};var full=Button("完整管理 ↗",()=>{Hide();manage("overview");});full.Foreground=Blue;full.Background=Brushes.Transparent;full.BorderThickness=new Thickness(0);DockPanel.SetDock(full,Dock.Right);bottom.Children.Add(full);bottom.Children.Add(footer);DockPanel.SetDock(bottom,Dock.Bottom);shell.Children.Add(bottom);
        workspace=new(host,this,true,()=>{Hide();manage("mcps");});
        update=Button("",()=>{Hide();manage("settings");},true);update.Margin=new Thickness(14,4,14,4);
        var rows=new StackPanel();rows.Children.Add(update);rows.Children.Add(content);
        shell.Children.Add(new ScrollViewer{Content=rows,VerticalScrollBarVisibility=ScrollBarVisibility.Auto,MaxHeight=470,HorizontalScrollBarVisibility=ScrollBarVisibility.Disabled});
        Deactivated+=(_,_)=>Hide();host.Changed+=Render;host.Updates.Changed+=Render;
        Closed+=(_,_)=>{host.Changed-=Render;host.Updates.Changed-=Render;};Render();
    }
    public void ShowNearTray() {
        Render();Show();UpdateLayout();var point=System.Windows.Forms.Cursor.Position;var screen=System.Windows.Forms.Screen.FromPoint(point);var dpi=VisualTreeHelper.GetDpi(this);var area=screen.WorkingArea;
        Left=Math.Max(area.Left/dpi.DpiScaleX,Math.Min(point.X/dpi.DpiScaleX-Width+20,area.Right/dpi.DpiScaleX-Width-10));Top=Math.Max(area.Top/dpi.DpiScaleY,area.Bottom/dpi.DpiScaleY-ActualHeight-10);Activate();
    }
    void Render(){
        if(!Dispatcher.CheckAccess()){Dispatcher.BeginInvoke(Render);return;}
        footer.Text=host.Message;
        WorkspaceData.Show(update,host.Updates.Visible);update.Content="有新版本 "+host.Updates.Version+" · 查看更新";
        StackPanel current=tab=="history"?history:workspace;
        if(content.Child!=current)content.Child=current;
        if(tab=="history")history.Update(host,8);else workspace.Update();
    }
}
