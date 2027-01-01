using System.Diagnostics;
using System.IO;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Threading;
using Microsoft.Win32;
using static CadToolkit.ToolkitVisuals;

namespace CadToolkit;

public sealed class InstallWindow : Window
{
    readonly RuntimeHost host;
    ToolkitService service;
    readonly TextBox destination=new(){FontSize=12,Padding=new Thickness(8),Margin=new Thickness(0,5,8,5)};
    public string? ResumeRoot=>finished||(File.Exists(Path.Combine(service.Root,"McpToolkit.exe"))&&UpdateController.Components(service.Root).Length>0)?service.Root:null;
    readonly StackPanel body=new(),footer=new();
    readonly TextBlock status=Text("",12,color:Muted);
    readonly TextBox log=new(){IsReadOnly=true,TextWrapping=TextWrapping.Wrap,MinHeight=80,MaxHeight=130,VerticalScrollBarVisibility=ScrollBarVisibility.Auto,FontSize=11};
    readonly ProgressBar progress=new(){Height=5,Minimum=0,Maximum=100,Margin=new Thickness(0,18,0,10)};
    readonly HashSet<string> selected=new();
    readonly List<string> needsAction=new();
    CancellationTokenSource? cancellation;
    bool busy,transaction,finished;
    readonly bool updating, clientsOnly, codexInstalled;
    readonly HashSet<string> clients = new();
    readonly Dictionary<string, string> labels = new() {
        ["codex"] = "Codex", ["antigravity"] = "Antigravity",
        ["t3"] = "T3 Code", ["t3-dev"] = "T3 Code 開發版"
    };
    readonly ScrollViewer scroll = new() { VerticalScrollBarVisibility = ScrollBarVisibility.Auto, Padding = new Thickness(28,10,28,10) };
    string ClientNames => string.Join("、", labels.Where(pair => clients.Contains(pair.Key)).Select(pair => pair.Value));
    readonly Stopwatch elapsed=new();
    readonly TextBlock activity=Text("",12,color:Muted);
    readonly DispatcherTimer heartbeat=new(){Interval=TimeSpan.FromSeconds(1)};
    DateTime lastActivity;
    public InstallWindow(RuntimeHost host,string? kind=null,bool updating=false, bool clientsOnly=false) {
        this.clientsOnly = clientsOnly;
        var state = ExperienceState.Read(host.Root);
        codexInstalled = ExperienceState.Flag(state, "plugin_registered");
        if (state.TryGetProperty("ai_clients", out var saved))
            clients.UnionWith(saved.EnumerateArray().Select(item => item.GetString()!));
        if (codexInstalled) clients.Add("codex");
        this.updating=updating;
        this.host=host;service=new ToolkitService(host.Root);destination.Text=host.Root;
        if (kind != null) selected.Add(kind);
        else selected.UnionWith(UpdateController.Components(host.Root));
        if (selected.Count == 0 && !clientsOnly)
            selected.UnionWith(ExperienceState.Names.Keys.Where(id => ExperienceState.Detect(id) != null));
        Title="安裝 MCP Toolkit";Width=730;Height=750;MinWidth=560;MinHeight=530;WindowStartupLocation=WindowStartupLocation.CenterScreen;Background=Brushes.White;Foreground=Ink;FontFamily=new FontFamily("Microsoft JhengHei UI");Resources.Add(typeof(Button),ButtonStyle());
        Icon=AppIcon();
        var shell=new DockPanel{Background=Brushes.White};Content=shell;
        var header=new StackPanel{Orientation=Orientation.Horizontal,Margin=new Thickness(28,24,28,14)};header.Children.Add(Logo(32));var brand=new StackPanel();brand.Children.Add(Text("MCP Toolkit",20,true));brand.Children.Add(Text(host.Version+" · Windows x64",11,color:Muted));header.Children.Add(brand);DockPanel.SetDock(header,Dock.Top);shell.Children.Add(header);
        footer.Margin=new Thickness(28,14,28,20);DockPanel.SetDock(footer,Dock.Bottom);shell.Children.Add(footer);
        scroll.Content = body;
        shell.Children.Add(scroll);
        ConfigureService(host.Root);
        heartbeat.Tick+=(_,_)=>activity.Text="已耗時 "+elapsed.Elapsed.ToString(@"mm\:ss")+((DateTime.UtcNow-lastActivity).TotalSeconds>=20?" · 正在等候元件回報，可展開詳細資料查看":" · 正在執行，請稍候");
        Closed+=(_,_)=>heartbeat.Stop();
        Closing+=(_,e)=>{if(busy){e.Cancel=true;status.Text=transaction?"正在完成設定，請等待完成。":"正在安裝，請使用「停止安裝」安全結束。";}};
        if (clientsOnly) ClientPage(); else SelectPage();
        if(updating)Loaded+=async(_,_)=>{await Install();if(finished)Close();};
    }
    void ConfigureService(string root){
        service=new ToolkitService(root);
        service.Log=value=>{log.AppendText(value+"\n");log.ScrollToEnd();};service.Report=value=>{status.Text=value;lastActivity=DateTime.UtcNow;};
        service.Progress=value=>{progress.IsIndeterminate=!value.HasValue;if(value.HasValue)progress.Value=value.Value;};
        service.Event=value=>{if(value.TryGetProperty("cancellable",out var flag)&&flag.ValueKind==JsonValueKind.False)transaction=true;if(ExperienceState.Text(value,"outcome")=="needs_action")needsAction.Add(ExperienceState.Text(value,"next_action"));};
    }
    void SelectPage(){
        if(updating){
            body.Children.Clear();footer.Children.Clear();body.Children.Add(Text("更新 MCP Toolkit",25,true));body.Children.Add(Text("會沿用原安裝位置與已安裝的 MCP，保留設定、視窗名稱及指令紀錄。",13,color:Muted));body.Children.Add(Text(host.Root,12));body.Children.Add(status);
            footer.Children.Add(Button("取消",Close));footer.Children.Add(Button("重試更新",async()=>{await Install();if(finished)Close();},true));return;
        }
        ResetPage();
        body.Children.Add(Text("選擇要連線的 CAD 軟體", 23, true));
        body.Children.Add(Text("步驟 1 / 2　勾選要安裝或修復的元件。稍後可在「MCP 管理」新增。", 13, true, Blue));
        foreach (string kind in ExperienceState.Names.Keys) {
            string hint = kind switch {
                "rhino" => "安裝 Rhino 外掛，開啟模型後自動連線。",
                "autocad" => "安裝 AutoCAD／LT 圖面連線套件，開啟圖面後檢查連線。",
                _ => "使用 Inventor 內建連線功能，開啟首頁即可檢查。"
            };
            var row = new DockPanel { Background = Brushes.Transparent };
            row.Children.Add(NativeIcon(kind, false, 34));
            var copy = new StackPanel();
            var title = new WrapPanel();
            title.Children.Add(Text(ExperienceState.Names[kind], 15, true));
            bool found = ExperienceState.Detect(kind) != null;
            title.Children.Add(Text(found ? "　已找到" : "　尚未找到，可先安裝連線元件", 12, color:Muted));
            copy.Children.Add(title);
            copy.Children.Add(Text(hint, 12, color:Muted));
            row.Children.Add(copy);
            Choice(row, selected, kind, ExperienceState.Names[kind]);
        }
        body.Children.Add(Text("安裝位置",13,true));
        if(destination.Parent is Panel oldParent)oldParent.Children.Remove(destination);
        var location=new DockPanel();var browse=Button("瀏覽…",()=>{var dialog=new OpenFolderDialog{Title="選擇 MCP Toolkit 安裝資料夾",Multiselect=false};if(Directory.Exists(destination.Text))dialog.InitialDirectory=destination.Text;if(dialog.ShowDialog(this)==true)destination.Text=dialog.FolderName;});DockPanel.SetDock(browse,Dock.Right);location.Children.Add(browse);location.Children.Add(destination);body.Children.Add(location);
        body.Children.Add(Text("需另備 CAD 授權。若已開啟 AutoCAD 或 Rhino，安裝後請儲存文件並重開該軟體。",12,color:Muted));
        if(File.Exists(Path.Combine(host.Root,"state.json"))&&!string.Equals(destination.Text,host.Root,StringComparison.OrdinalIgnoreCase))body.Children.Add(Text("目前安裝在 "+host.Root+"；安裝到其他位置不會刪除原資料。",11,color:Muted));

        if(File.Exists(Path.Combine(host.Root,"state.json"))&&destination.Text==host.Root)body.Children.Add(Text("已找到現有安裝。安裝時會重新啟動 Toolkit，保留既有 CAD 文件。",11,color:Blue));
        footer.Children.Add(status);
        var actions = new WrapPanel { HorizontalAlignment = HorizontalAlignment.Right };
        actions.Children.Add(Button("取消", Close));
        actions.Children.Add(Button("下一步，選擇 AI 平台", () => {
            if (selected.Count == 0) { status.Text = "請至少勾選一套 CAD 軟體。"; return; }
            ClientPage();
        }, true));
        footer.Children.Add(actions);
    }

    void ResetPage() {
        body.Children.Clear();
        footer.Children.Clear();
        status.Text = "";
        scroll.ScrollToTop();
    }

    void Choice(FrameworkElement content, HashSet<string> choices, string id, string label,
                Action? changed = null, bool fixedChoice = false) {
        var check = new CheckBox {
            Content = content, IsChecked = choices.Contains(id), IsEnabled = !fixedChoice,
            VerticalContentAlignment = VerticalAlignment.Center, HorizontalContentAlignment = HorizontalAlignment.Stretch,
            Padding = new Thickness(12,0,0,0), FontSize = 14
        };
        System.Windows.Automation.AutomationProperties.SetName(check, label);
        var card = new Border {
            Child = check, BorderThickness = new Thickness(1), CornerRadius = new CornerRadius(7),
            Padding = new Thickness(14,9,14,9), Margin = new Thickness(0,9,0,0)
        };
        void Highlight() {
            card.BorderBrush = check.IsChecked == true ? Color("#ACC6F6") : Line;
            card.Background = check.IsChecked == true ? Color("#F4F8FF") : Brushes.White;
        }
        Highlight();
        check.Click += (_, _) => {
            if (check.IsChecked == true) choices.Add(id); else choices.Remove(id);
            Highlight();
            changed?.Invoke();
        };
        body.Children.Add(card);
    }

    void ClientPage() {
        ResetPage();
        Title = clientsOnly ? "管理 AI 平台" : "安裝 MCP Toolkit";
        body.Children.Add(Text(clientsOnly ? "管理 AI 平台" : "你會在哪裡使用 CAD 工具？", 23, true));
        body.Children.Add(Text((clientsOnly ? "共用已安裝的元件　" : "步驟 2 / 2　") +
            string.Join("、", selected.Select(id => ExperienceState.Names[id])), 13, true, Blue));
        body.Children.Add(Text("只在 T3 Code 裡切換代理，勾選 T3 Code 即可。也會單獨開啟 Codex 或 Antigravity 時，再勾選對應平台。", 13));
        var home = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
        var t3Home = Environment.GetEnvironmentVariable("T3CODE_HOME");
        if (string.IsNullOrWhiteSpace(t3Home)) t3Home = Path.Combine(home, ".t3");
        var summary = Text("", 12, true, Blue);
        void RefreshSummary() {
            summary.Text = clients.Count == 0 ? "請選擇至少一個 AI 平台" : "套用至　" + ClientNames;
            status.Text = "";
        }
        void AddChoice(string id, string detail, bool fixedChoice = false) {
            var row = new StackPanel { Background = Brushes.Transparent };
            row.Children.Add(Text(labels[id] + (fixedChoice ? "   ·   已安裝" : ""), 15, true));
            row.Children.Add(Text(detail, 12, color:Muted));
            Choice(row, clients, id, labels[id], RefreshSummary, fixedChoice);
        }
        AddChoice("codex", codexInstalled ? "外掛已註冊。可在 Codex 的外掛頁停用。" : "透過 Codex 外掛提供 CAD 工具與操作技能。需要先安裝 Codex。", codexInstalled);
        AddChoice("antigravity", "供獨立開啟的 Antigravity、IDE 和 CLI 使用。");
        AddChoice("t3", "提供給本機所有專案的代理。設定位置　" + Path.Combine(t3Home, "userdata", "settings.json"));
        var dev = Path.Combine(t3Home, "dev", "settings.json");
        if (File.Exists(dev) || clients.Contains("t3-dev"))
            AddChoice("t3-dev", "已找到開發環境。從原始碼啟動 T3 Code 時請選這項。設定位置　" + dev);
        body.Children.Add(Text("每個平台共用同一套 CAD 元件。連線檢查通過後，請在所選平台開新對話。", 12, color:Muted));
        if (clientsOnly || codexInstalled || ExperienceState.Read(host.Root).TryGetProperty("ai_entries", out _)) body.Children.Add(Text("取消勾選會移除該平台中由 Toolkit 加入的設定。",12,color:Muted));
        RefreshSummary();
        footer.Children.Add(summary);
        footer.Children.Add(status);
        var actions = new WrapPanel { HorizontalAlignment = HorizontalAlignment.Right };
        actions.Children.Add(Button("取消", Close));
        if (!clientsOnly) actions.Children.Add(Button("上一步", SelectPage));
        actions.Children.Add(Button(clientsOnly ? "套用設定" : "開始安裝", async () => await Install(), true));
        footer.Children.Add(actions);
    }

    async Task Install(){
        if(busy)return;
        if(updating){
            selected.Clear();
            selected.UnionWith(UpdateController.Components(host.Root));
        }
        if(selected.Count==0){status.Text="請至少選擇一套 MCP。";return;}
        if(updating&&UpdateController.CloseApplications(selected.ToArray()) is string reason){status.Text=reason;return;}
        if (!updating && clients.Count == 0) { status.Text = "請先勾選要使用的平台。"; return; }
        if (!updating && clients.Contains("codex") && !(clientsOnly && codexInstalled) && ExperienceState.Codex() == null) {
            status.Text = codexInstalled ? "找不到已註冊外掛的 Codex。請先修復 Codex，或從「MCP 管理」單獨新增平台。" : "找不到 Codex。請安裝後重試，或取消勾選 Codex。";
            return;
        }
        string installRoot;
        try{installRoot=InstallLocation.Validate(destination.Text);var drive=new DriveInfo(Path.GetPathRoot(installRoot)!);if(!clientsOnly&&drive.IsReady&&drive.AvailableFreeSpace<3L*1024*1024*1024){status.Text="可用空間不足，請至少預留 3 GB。";return;}}
        catch(Exception ex){status.Text=ex.Message;return;}
        ConfigureService(installRoot);
        busy=true;transaction=false;cancellation=new();service.Token=cancellation.Token;needsAction.Clear();ResetPage();
        elapsed.Restart();lastActivity=DateTime.UtcNow;activity.Text="已耗時 00:00 · 正在準備";heartbeat.Start();progress.IsIndeterminate=true;status.Text="正在準備…";
        if(log.Parent is ContentControl oldLog)oldLog.Content=null;
        body.Children.Add(Text(clientsOnly?"正在設定 AI 平台":updating?"正在更新 MCP Toolkit":"正在安裝 MCP",26,true));body.Children.Add(Text(clientsOnly?ClientNames:"準備套件 → 解壓縮 → 更新元件與外掛 → 保留設定並重新啟動",13,color:Muted));body.Children.Add(progress);body.Children.Add(status);body.Children.Add(activity);body.Children.Add(new Expander{Header="安裝詳細資料",Content=log,Margin=new Thickness(0,18,0,0)});
        footer.Children.Add(Button(clientsOnly?"取消設定":"停止安裝",()=>{if(transaction){status.Text="正在完成設定，請等待完成。";return;}cancellation.Cancel();service.RequestStop();status.Text="正在安全停止，已完成的元件會保留。";}));
        string? failure=null;
        try {
            await Dispatcher.Yield(DispatcherPriority.Background);
            if (!clientsOnly)
                await Task.Run(() => InstallLocation.PrepareUpgrade(host.Root, installRoot), cancellation.Token);
            cancellation.Token.ThrowIfCancellationRequested();
            string action = clientsOnly ? "configure_plugin" : updating ? "update" : "setup";
            await service.Engine(action, selected.ToArray(), clients:updating ? null : clients.ToArray());
            finished = true;
        }
        catch(Exception ex){failure=ex.Message;}
        finally{busy=false;transaction=false;heartbeat.Stop();elapsed.Stop();progress.IsIndeterminate=false;cancellation.Dispose();}
        ResetPage();
        body.Children.Add(Text(failure!=null?"設定尚未完成":clientsOnly?"已套用平台設定":needsAction.Count>0?"元件已安裝，部分設定待完成":"安裝完成",26,true));
        body.Children.Add(Text(failure??("已設定　"+ClientNames+"。在「MCP 狀態」看到「可以使用」後，請到所選平台開新對話。"),13,color:Muted));
        if (failure != null || clientsOnly) {
            if (failure != null) {
                if (log.Parent is ContentControl owner) owner.Content = null;
                body.Children.Add(new Expander { Header="詳細資料", Content=log });
                footer.Children.Add(Button("返回並重試", updating ? SelectPage : ClientPage));
            }
            footer.Children.Add(Button(finished ? "完成，查看 MCP 狀態" : "關閉", Close, true));
            return;
        }
        if(selected.Contains("autocad"))
            body.Children.Add(Text("AutoCAD／LT 初次啟用時，請先開啟圖面，再到 MCP 狀態按「重新檢查」。",13,color:Muted));
        foreach(string kind in selected){var row=new StackPanel{Orientation=Orientation.Horizontal,Margin=new Thickness(0,12,0,0)};row.Children.Add(NativeIcon(kind));row.Children.Add(Text(ExperienceState.Names[kind]+" MCP",15,true));body.Children.Add(row);body.Children.Add(Button("開啟 "+ExperienceState.Names[kind],async()=>{
            try{using var installedHost=new RuntimeHost(service.Root,[],false);status.Text=await installedHost.OpenCad(kind);}catch(Exception ex){status.Text=ex.Message;}
        }));}
        foreach(string note in needsAction)body.Children.Add(Text(note,12,color:Color("#B17A24")));
        body.Children.Add(Text("Rhino／AutoCAD：若安裝時已開啟，請自行儲存並重新開啟一次。Inventor 可以停在首頁。",12,color:Muted));body.Children.Add(status);
        footer.Children.Add(Button("完成，查看 MCP 狀態",Close,true));
    }
}
