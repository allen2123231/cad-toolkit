using System.IO;
using System.Security.Cryptography;
using System.Text;
using System.Windows;
using System.Windows.Threading;

namespace CadToolkit;

public sealed class ToolkitApplication : IDisposable
{
    readonly Application app;
    readonly string[] args;
    readonly RuntimeHost host;
    readonly System.Windows.Forms.NotifyIcon tray;
    readonly EventWaitHandle activate;
    readonly RegisteredWaitHandle waiter;
    readonly EventWaitHandle? manageActivate;
    readonly RegisteredWaitHandle? manageWaiter;
    ManagerWindow? manager;
    TrayPanel? popup;
    InstallWindow? wizard;
    readonly CadInputOverlay? inputOverlay;
    string balloonPage="settings";
    readonly HashSet<string> shownRequests=new();
    bool exiting;
    readonly bool installer;
    public ToolkitApplication(Application app,string[] args,string root,string signal,bool installer=false) {
        this.app=app;this.args=args;this.installer=installer;host=new RuntimeHost(root,args,start:!installer);app.ShutdownMode=ShutdownMode.OnExplicitShutdown;
        activate=new EventWaitHandle(false,EventResetMode.AutoReset,signal);
        waiter=ThreadPool.RegisterWaitForSingleObject(activate,(_,_)=>app.Dispatcher.BeginInvoke(()=>{if(installer)ShowSetup(null,null);else ShowManager("overview");}),null,Timeout.Infinite,false);
        if(!installer){manageActivate=new EventWaitHandle(false,EventResetMode.AutoReset,@"Local\McpToolkit.activate.mcps."+Identity(root));
            manageWaiter=ThreadPool.RegisterWaitForSingleObject(manageActivate,(_,_)=>app.Dispatcher.BeginInvoke(()=>ShowManager("mcps")),null,Timeout.Infinite,false);}
        tray=new System.Windows.Forms.NotifyIcon{Text="MCP Toolkit · 正在檢查",Icon=ToolkitVisuals.TrayIcon(false),Visible=!installer};
        var menu=new System.Windows.Forms.ContextMenuStrip();menu.Items.Add("MCP 狀態",null,(_,_)=>TogglePopup());menu.Items.Add("MCP 管理",null,(_,_)=>ShowManager("mcps"));menu.Items.Add("完整管理",null,(_,_)=>ShowManager("overview"));menu.Items.Add("設定與更新",null,(_,_)=>ShowManager("settings"));menu.Items.Add(new System.Windows.Forms.ToolStripSeparator());menu.Items.Add("結束 MCP Toolkit",null,(_,_)=>Exit());tray.ContextMenuStrip=menu;
        tray.MouseClick+=(_,e)=>{if(e.Button==System.Windows.Forms.MouseButtons.Left)TogglePopup();};tray.DoubleClick+=(_,_)=>ShowManager("overview");
        tray.BalloonTipClicked+=(_,_)=>ShowManager(balloonPage);
        host.Updates.Notify+=version=>app.Dispatcher.BeginInvoke(()=>{balloonPage="settings";tray.BalloonTipTitle="MCP Toolkit 有新版本";tray.BalloonTipText=version+" 已推出，點此查看內容並更新。";tray.ShowBalloonTip(8000);});
        bool connected=false;
        host.Changed+=()=>{
            int ready=host.Rows.Count(r=>ExperienceState.Text(r,"code")=="READY");
            if(connected!=(ready>0)){
                connected=ready>0;
                var old=tray.Icon;tray.Icon=ToolkitVisuals.TrayIcon(connected);old?.Dispose();
            }
            tray.Text="MCP Toolkit · "+ready+" 套可以使用";
        };
        if(!installer){
            inputOverlay=new CadInputOverlay(host);
            host.WindowsChanged+=()=>{
                var requests=WorkspaceData.Requests(host);
                bool fresh=false;
                foreach(var request in requests){
                    string id=ExperienceState.Text(request,"id");
                    if(id.Length>0&&shownRequests.Add(id))fresh=true;
                }
                if(!fresh||exiting||popup?.IsVisible==true||manager is {IsVisible:true,WindowState:not WindowState.Minimized})return;
                balloonPage="overview";
                tray.BalloonTipTitle="請選擇 CAD 視窗";
                tray.BalloonTipText="對話正在等待連線，按這裡選擇要操作的視窗。";
                tray.ShowBalloonTip(8000);
            };
        }
        if(args.Contains("--uninstall")){var removal=new UninstallWindow(root);removal.Closed+=(_,_)=>Exit();removal.Show();}
        else if(installer||args.Any(a=>a=="--setup"||a=="--update"||a.StartsWith("--components=")))ShowSetup(null,null);
        else if(!args.Contains("--background")){
            if(File.Exists(Path.Combine(root,"state.json")))ShowManager(args.Contains("--page=mcps")?"mcps":"overview");else ShowSetup(null,0);
        }
        if(!installer){
            _=host.Refresh();_=host.RefreshWindows();
            if(File.Exists(Path.Combine(root,"state.json"))){
                app.Dispatcher.BeginInvoke(()=>host.Updates.Start());
                _=Task.Run(()=>{
                    try{ToolkitService.TrimExtractedDownloadArchives(root);}
                    catch(IOException){}catch(UnauthorizedAccessException){}
                });
            }
        }
    }
    void TogglePopup(){if(popup?.IsVisible==true){popup.Hide();return;}popup??=new TrayPanel(host,ShowManager);popup.ShowNearTray();}
    void ShowManager(string page){
        if(exiting)return;
        if(manager==null){manager=new ManagerWindow(host,ShowSetup);manager.Closing+=HideManager;}
        manager.Navigate(page);manager.Show();if(manager.WindowState==WindowState.Minimized)manager.WindowState=WindowState.Normal;manager.Activate();
    }
    void HideManager(object? sender,System.ComponentModel.CancelEventArgs e){if(!exiting){e.Cancel=true;manager?.Hide();}}
    void ShowSetup(string? kind,int? step){
        if(wizard!=null){wizard.Show();wizard.Activate();return;}
        wizard=new InstallWindow(host,kind,args.Contains("--apply-update"),clientsOnly:step==5);wizard.Closed+=async(_,_)=>{
            string? installed=wizard?.ResumeRoot;wizard=null;
            if(installed!=null&&(installer||!string.Equals(installed,host.Root,StringComparison.OrdinalIgnoreCase))){
                var start=new System.Diagnostics.ProcessStartInfo(Path.Combine(installed,"McpToolkit.exe")){UseShellExecute=true};start.ArgumentList.Add("--root="+installed);System.Diagnostics.Process.Start(start);Exit();return;
            }
            if(installer){Exit();return;}
            if(File.Exists(Path.Combine(host.Root,"state.json"))){await host.Refresh();ShowManager("overview");}else Exit();
        };wizard.Show();wizard.Activate();
    }
    async void Exit(){if(wizard!=null){var closing=wizard;closing.Close();if(closing.IsVisible)return;}if(!installer)try{await host.Run("clear-window-titles");}catch(Exception){}exiting=true;manager?.Close();popup?.Close();app.Shutdown();}
    public void Dispose(){exiting=true;inputOverlay?.Dispose();waiter.Unregister(null);activate.Dispose();manageWaiter?.Unregister(null);manageActivate?.Dispose();tray.Visible=false;var icon=tray.Icon;tray.Dispose();icon?.Dispose();host.Dispose();}
    public static string Root(string[] args)=>InstallLocation.Resolve(args);
    public static string Identity(string root)=>Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(root.ToUpperInvariant())))[..20];
}
