using System.Diagnostics;
using System.IO;
using System.Text.Json;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Threading;
using Microsoft.Win32;
using static CadToolkit.ToolkitVisuals;

namespace CadToolkit;

public sealed class ManagerWindow : Window
{
    readonly RuntimeHost host;
    readonly Action<string?,int?> setup;
    readonly StackPanel nav=new();
    readonly ScrollViewer scroller=new(){VerticalScrollBarVisibility=ScrollBarVisibility.Auto,Padding=new Thickness(30,25,30,25)};
    StackPanel body=new();
    readonly TextBlock footer=Text("",11,color:Muted);
    string page="";
    WorkspaceView? overview;
    HistoryView? history;
    ViewList<McpItemView>? catalog;
    TextBlock? updateMessage,updateActivity,updateWarningText,releaseTitle;
    Border? updateWarning,notes;
    ProgressBar? updateProgress;
    Button? cancel,checkUpdate,applyUpdate;
    StackPanel? download,releasePanel;
    ComboBox? channels;
    string? renderedNotes;
    readonly DispatcherTimer updateClock=new(){Interval=TimeSpan.FromSeconds(1)};
    public ManagerWindow(RuntimeHost host,Action<string?,int?> setup) {
        this.host=host;this.setup=setup;
        System.Windows.Automation.AutomationProperties.SetAutomationId(this,"manager-"+ToolkitApplication.Identity(host.Root));
        Title="MCP Toolkit";Width=1050;Height=790;MinWidth=700;MinHeight=530;WindowStartupLocation=WindowStartupLocation.CenterScreen;
        Icon=AppIcon();
        FontFamily=new FontFamily("Microsoft JhengHei UI");Background=Brushes.White;Foreground=Ink;
        Resources.Add(typeof(Button),ButtonStyle());
        var shell=new Grid{Background=Brushes.White};shell.ColumnDefinitions.Add(new(){Width=new GridLength(196)});shell.ColumnDefinitions.Add(new(){Width=new GridLength(1,GridUnitType.Star)});Content=shell;
        var side=new DockPanel{Margin=new Thickness(17,25,13,18)};
        var brand=new StackPanel{Orientation=Orientation.Horizontal,Margin=new Thickness(4,0,0,30)};brand.Children.Add(Logo(27));brand.Children.Add(Text("MCP Toolkit",16,true));DockPanel.SetDock(brand,Dock.Top);side.Children.Add(brand);
        var bottom=new StackPanel();bottom.Children.Add(Text(host.Version,11,color:Muted));bottom.Children.Add(Text("Windows · 本機執行",11,color:Muted));DockPanel.SetDock(bottom,Dock.Bottom);side.Children.Add(bottom);side.Children.Add(nav);
        shell.Children.Add(new Border{Background=Soft,BorderBrush=Line,BorderThickness=new Thickness(0,0,1,0),Child=side});
        var workspace=new DockPanel();Grid.SetColumn(workspace,1);shell.Children.Add(workspace);
        footer.Margin=new Thickness(30,10,30,14);DockPanel.SetDock(footer,Dock.Bottom);workspace.Children.Add(footer);
        workspace.Children.Add(scroller);
        foreach(var (route,label) in new[]{("overview","MCP 狀態"),("mcps","MCP 管理"),("history","最近指令"),("settings","設定與更新")}){
            var button=Button(label,()=>Navigate(route));button.Tag=route;
            button.HorizontalContentAlignment=HorizontalAlignment.Left;button.Padding=new Thickness(14,11,14,11);
            button.Margin=new Thickness(0,3,0,3);button.BorderThickness=new Thickness(0);nav.Children.Add(button);
        }
        host.Changed+=HostChanged;host.Updates.Changed+=UpdateFeedback;
        updateClock.Tick+=(_,_)=>{if(updateActivity!=null&&host.Updates.Applying)updateActivity.Text=host.Updates.Activity;};updateClock.Start();
        Closed+=(_,_)=>{host.Changed-=HostChanged;host.Updates.Changed-=UpdateFeedback;updateClock.Stop();};Navigate("overview");
    }
    void HostChanged(){
        footer.Text=host.Message;
        switch(page){
            case "overview":overview!.Update();break;
            case "history":history!.Update(host);break;
            case "mcps":catalog!.Sync(host.Catalog,c=>c.Id,c=>new(host,this,c.Id,setup),(view,c)=>view.Update(c));break;
        }
    }
    void UpdateFeedback(){
        if(!Dispatcher.CheckAccess()){Dispatcher.BeginInvoke(UpdateFeedback);return;}
        if(page!="settings")return;
        var updates=host.Updates;
        updateMessage!.Text=updates.Message;
        UpdateWarning();
        channels!.IsEnabled=checkUpdate!.IsEnabled=!updates.Busy;
        WorkspaceData.Show(download!,updates.Applying);
        WorkspaceData.Show(cancel!,updates.CanCancel);
        updateActivity!.Text=updates.Activity;
        updateProgress!.IsIndeterminate=updates.Applying&&!updates.Percent.HasValue;updateProgress.Value=updates.Percent??0;
        WorkspaceData.Show(releasePanel!,updates.Visible);
        if(!updates.Visible)return;
        releaseTitle!.Text="可更新至 "+updates.Version;
        string markdown=Get(updates.Available!.Value,"notes");
        if(markdown!=renderedNotes){notes!.Child=MarkdownNotes.View(markdown);renderedNotes=markdown;}
        applyUpdate!.Content=updates.Busy?"正在下載更新…":"立即更新（保留設定）";
        applyUpdate.IsEnabled=!updates.Busy;
    }
    public void Navigate(string target){
        target=target switch{"install"=>"settings","history" or "settings" or "mcps"=>target,_=>"overview"};
        if(page!=target){
            page=target;body=new();scroller.Content=body;scroller.ScrollToTop();
            foreach(Button button in nav.Children){
                bool active=(string)button.Tag==target;
                button.Background=active?Color("#E3ECFF"):Brushes.Transparent;button.Foreground=active?Blue:Muted;
            }
            switch(page){
                case "overview":
                    Header("MCP 狀態","選擇視窗、查看目前圖面，或重新檢查本機連線。");
                    overview=new(host,this,false,()=>Navigate("mcps"));body.Children.Add(overview);break;
                case "mcps":McpManagement();break;
                case "history":
                    Header("最近指令","紀錄只保存在這台電腦，保留最近 7 天。內容不含指令參數、提示詞或結果。");
                    history=new();body.Children.Add(history);break;
                case "settings":Settings();UpdateFeedback();break;
            }
        }
        HostChanged();
    }
    void Header(string title,string subtitle) {body.Children.Add(Text(title,27,true));body.Children.Add(Text(subtitle,12,color:Muted));}
    StackPanel Card(string title,string? description=null) {
        var panel=new StackPanel();if(title.Length>0)panel.Children.Add(Text(title,16,true));if(description!=null)panel.Children.Add(Text(description,12,color:Muted));
        body.Children.Add(new Border{Child=panel,BorderBrush=Line,BorderThickness=new Thickness(1),CornerRadius=new CornerRadius(7),Padding=new Thickness(18),Margin=new Thickness(0,14,0,0)});return panel;
    }
    static string Get(JsonElement r,string key,string fallback="")=>ExperienceState.Text(r,key,fallback);
    public static string Label(JsonElement row)=>Get(row,"code") switch {
        "CHECK_FAILED"=>"檢查失敗","BRIDGE_OBSERVED"=>"已觀察到橋接",
        "RECOVERY_REQUIRED"=>"寫入暫停",
        "NOT_ENABLED" when Get(row,"id")=="autocad"&&ExperienceState.Flag(row,"pending")=>"等待重新檢查",
        "READY"=>"可以使用","NOT_INSTALLED"=>"需要安裝","CAD_NOT_RUNNING"=>"等待開啟","BACKGROUND_ONLY"=>"等待顯示視窗","CHECKING"=>"檢查中","TARGET_MISMATCH"=>"等待連線視窗","NO_DOCUMENT"=>"等待文件","NOT_ENABLED"=>"正在準備連線","SELECT_TARGET"=>"選擇視窗","VERSION_MISMATCH"=>"版本不符","BUSY"=>"指令進行中","STARTING"=>"啟動中","LICENSING_ERROR"=>"授權元件異常","CHECK_TIMEOUT"=>"等待回應",_=>"需要檢查連線"};
    public static Brush StatusColor(JsonElement row)=>Get(row,"code")=="READY"?Color("#2F9461"):Get(row,"code") is "CAD_NOT_RUNNING" or "NOT_INSTALLED"?Muted:Color("#B17A24");
    public static string Document(JsonElement row) {
        if(row.TryGetProperty("document",out var doc)&&doc.ValueKind==JsonValueKind.Object)return Get(doc,"name","未命名文件") is string name&&name.Length>0?name:"未命名文件";
        return Get(row,"id")=="inventor"&&Get(row,"code")=="READY"?"首頁／無文件":"尚未讀取";
    }
    public static string VersionLabel(JsonElement row)=>Get(row,"update") switch {
        "compatible"=>"符合 Toolkit 相容版本","available"=>"可安裝相容新版 "+Get(row,"expected_version"),"different"=>"與測試組合版本不同",_=>"版本尚未確認"};
    internal void ChooseApplication(string kind){
        var dialog=new OpenFileDialog{Title=kind=="autocad"?"選擇 AutoCAD 或 AutoCAD LT 主程式":"選擇 "+ExperienceState.Names[kind]+" 主程式",Filter="軟體主程式 (*.exe)|*.exe",CheckFileExists=true};
        if(dialog.ShowDialog(this)!=true)return;
        var names=ExperienceState.ExecutableNames(kind);
        if(!names.Contains(Path.GetFileName(dialog.FileName),StringComparer.OrdinalIgnoreCase)){Error(new InvalidOperationException("請選擇 "+string.Join(" 或 ",names)+"。"));return;}
        try{var state=ExperienceState.Load(host.Root);string key=kind=="autocad"?(Path.GetFileName(dialog.FileName).Equals("acadlt.exe",StringComparison.OrdinalIgnoreCase)?"AutoCAD LT":"AutoCAD"):kind;
            state.Paths[key]=dialog.FileName;state.Save(host.Root);overview?.Update();_=host.RefreshWindows();footer.Text="已記住程式位置；按「開啟」即可使用，不需要輸入指令。";}
        catch(Exception ex){Error(ex);}
    }
    void ToolkitUpdates() {
        var updates=Card("MCP Toolkit",host.Version+(host.Version.Contains('-')?" · Beta 測試版":"")+" · Windows x64");updateMessage=Text(host.Updates.Message,12,color:Muted);updates.Children.Add(updateMessage);
        var warningBody=new StackPanel();var warningTitle=Text("請先儲存並關閉軟體，再更新",18,true,color:Color("#783B06"));warningTitle.FontWeight=FontWeights.Bold;warningBody.Children.Add(warningTitle);
        updateWarningText=Text("",15,color:Color("#783B06"));updateWarningText.LineHeight=25;warningBody.Children.Add(updateWarningText);
        var warningLayout=new DockPanel();var warningIcon=Text("\uE7BA",25,color:Color("#985000"));warningIcon.FontFamily=new FontFamily("Segoe MDL2 Assets");warningIcon.Margin=new Thickness(0,2,14,0);DockPanel.SetDock(warningIcon,Dock.Left);warningLayout.Children.Add(warningIcon);warningLayout.Children.Add(warningBody);
        updateWarning=new Border{Child=warningLayout,Background=Color("#FFF4CE"),BorderBrush=Color("#C88C20"),BorderThickness=new Thickness(4,1,1,1),CornerRadius=new CornerRadius(6),Padding=new Thickness(18),Margin=new Thickness(0,14,0,14),Visibility=Visibility.Collapsed};
        System.Windows.Automation.AutomationProperties.SetAutomationId(updateWarning,"update-required-action");
        System.Windows.Automation.AutomationProperties.SetLiveSetting(updateWarning,System.Windows.Automation.AutomationLiveSetting.Assertive);
        updates.Children.Add(updateWarning);UpdateWarning();
        download=new();updates.Children.Add(download);
        updateProgress=new ProgressBar{Height=6,Minimum=0,Maximum=100,Margin=new Thickness(0,12,0,8)};download.Children.Add(updateProgress);
        updateActivity=Text("",12,color:Muted);download.Children.Add(updateActivity);
        download.Children.Add(Text("下載完成後會開啟獨立更新視窗，繼續顯示解壓縮與元件更新進度。",11,color:Muted));
        cancel=Button("取消下載",host.Updates.CancelDownload);download.Children.Add(cancel);
        var toolkitActions=new WrapPanel();checkUpdate=Button("檢查更新",async()=>await host.Updates.Check(true));toolkitActions.Children.Add(checkUpdate);
        toolkitActions.Children.Add(Button("管理 MCP",()=>Navigate("mcps")));toolkitActions.Children.Add(Button("下載與手動升級說明 ↗",()=>Process.Start(new ProcessStartInfo(host.Updates.ReleasePage){UseShellExecute=true})));updates.Children.Add(toolkitActions);
        releasePanel=new();updates.Children.Add(releasePanel);
        releaseTitle=Text("",16,true);releasePanel.Children.Add(releaseTitle);
        notes=new();renderedNotes=null;releasePanel.Children.Add(notes);
        applyUpdate=Button("立即更新（保留設定）",async()=>await host.Updates.Apply(),true);releasePanel.Children.Add(applyUpdate);
        var actions=new WrapPanel();actions.Children.Add(Button("稍後提醒",host.Updates.Later));actions.Children.Add(Button("略過此版本",host.Updates.Skip));releasePanel.Children.Add(actions);
    }
    void UpdateWarning(){
        if(updateWarning==null||updateWarningText==null)return;
        bool visible=!string.IsNullOrEmpty(host.Updates.RequiredAction);
        bool appeared=visible&&updateWarning.Visibility!=Visibility.Visible;
        updateWarningText.Text=host.Updates.RequiredAction??"";
        updateWarning.Visibility=visible?Visibility.Visible:Visibility.Collapsed;
        if(updateMessage!=null)updateMessage.Visibility=visible?Visibility.Collapsed:Visibility.Visible;
        if(appeared)Dispatcher.BeginInvoke(()=>{if(updateWarning?.IsVisible==true)updateWarning.BringIntoView();},DispatcherPriority.Loaded);
    }
    void McpManagement(){
        Header("MCP 管理","管理本機元件與可使用這些工具的 AI 平台。");
        var clients=Card("AI 平台","取消勾選並套用，會移除該平台中由 Toolkit 加入的設定。");
        clients.Children.Add(new PlatformView(host));
        var grid=new McpCardGrid();body.Children.Add(grid);catalog=new(grid);
    }
    void DialogSettings() {
        var state=ExperienceState.Load(host.Root);
        var card=Card("CAD 彈窗輔助","開圖或操作時由背景自動處理低風險 CAD 提醒，不搶滑鼠也不切換視窗；外掛安全警告與未存檔提示一律先在 AI 對話內確認。");
        var auto=new CheckBox{Content=Text("自動背景排除低風險提醒（外來 DWG、缺 SHX 字型、未解析外參、代理物件）"),
            IsChecked=state.AutoDismissLowRiskDialogs,VerticalContentAlignment=VerticalAlignment.Center,Margin=new Thickness(0,8,0,8)};
        AutomationProperties.SetAutomationId(auto,"auto-dismiss-dialogs");
        auto.Click+=(_,_)=>{
            try{
                var current=ExperienceState.Load(host.Root);
                current.AutoDismissLowRiskDialogs=auto.IsChecked==true;
                current.Save(host.Root);
            }catch(Exception ex){auto.IsChecked=ExperienceState.Load(host.Root).AutoDismissLowRiskDialogs;Error(ex);}
        };
        card.Children.Add(auto);
        var row=new WrapPanel();
        var label=Text("缺 SHX 字型預設替換：");
        row.Children.Add(label);
        var font=new TextBox{Text=state.DefaultShxFont,Width=160,Padding=new Thickness(7,5,7,5),VerticalAlignment=VerticalAlignment.Center};
        AutomationProperties.SetLabeledBy(font,label);
        AutomationProperties.SetAutomationId(font,"default-shx-font");
        row.Children.Add(font);
        var save=Button("儲存",()=>{
            try{
                var current=ExperienceState.Load(host.Root);
                current.DefaultShxFont=font.Text.Trim();
                if(current.DefaultShxFont.Length==0){footer.Text="請輸入替換字型檔名。";return;}
                current.Save(host.Root);
                font.Text=current.DefaultShxFont;
                footer.Text="已儲存替換字型。";
            }catch(Exception ex){Error(ex);}
        });
        save.Margin=new Thickness(8,0,0,0);
        AutomationProperties.SetAutomationId(save,"save-shx-font");
        row.Children.Add(save);
        card.Children.Add(row);
    }
    void Settings() {
        Header("設定與更新","管理 Toolkit 主程式更新、通知與啟動偏好。MCP 元件請到「MCP 管理」。");
        ToolkitUpdates();
        DialogSettings();
        var roadmap=Card("Roadmap｜開發進度","查看收集箱、已規劃、進行中與已完成項目，也可以提出新功能或回報使用上的問題。");
        var openRoadmap=Button("開啟 Roadmap",()=>{try{Process.Start(new ProcessStartInfo("https://mcp-toolkit-roadmap.metaltechcompositive.chatgpt.site/"){UseShellExecute=true});}catch(Exception ex){Error(ex);}});
        openRoadmap.ToolTip="在瀏覽器開啟 MCP Toolkit 工作看板；瀏覽與提出任務不需要登入。";
        System.Windows.Automation.AutomationProperties.SetAutomationId(openRoadmap,"open-roadmap");
        roadmap.Children.Add(openRoadmap);
        var updates=Card("更新與通知","啟動時及每天背景檢查；同一版本只通知一次，未更新時面板保留提示。");
        foreach(var item in new[]{("自動檢查更新",host.Updates.Preferences.Automatic,0),("顯示 Windows 更新通知",host.Updates.Preferences.Notifications,1)}){
            var option=new CheckBox{Content=item.Item1,IsChecked=item.Item2,Margin=new Thickness(0,8,0,0)};
            option.Click+=(_,_)=>{bool value=option.IsChecked==true;if(item.Item3==0)host.Updates.Preferences.Automatic=value;else host.Updates.Preferences.Notifications=value;host.Updates.Save();};updates.Children.Add(option);
        }
        updates.Children.Add(Text("更新頻道",12,color:Muted));
        channels=new ComboBox{Margin=new Thickness(0,8,0,8),MinHeight=32,IsEnabled=!host.Updates.Busy};
        foreach(var pair in new[]{("stable","正式版"),("beta","Beta 測試版"),("preview","Preview 開發預覽版")})channels.Items.Add(new ComboBoxItem{Tag=pair.Item1,Content=pair.Item2});
        channels.SelectedIndex=host.Updates.Preferences.Channel switch{"stable"=>0,"preview"=>2,_=>1};
        channels.SelectionChanged+=async(_,_)=>{if(channels.SelectedItem is ComboBoxItem item)await host.Updates.SelectChannel((string)item.Tag);};
        System.Windows.Automation.AutomationProperties.SetAutomationId(channels,"update-channel");updates.Children.Add(channels);
        var startup=Card("啟動與常駐","關閉管理視窗會縮到系統匣。從圖示的右鍵選單可完整結束程式。");
        using var key=Registry.CurrentUser.OpenSubKey(@"Software\Microsoft\Windows\CurrentVersion\Run");bool enabled=key?.GetValue("McpToolkit")!=null;
        var toggle=new CheckBox{Content="登入 Windows 時啟動 MCP Toolkit",IsChecked=enabled,Margin=new Thickness(0,12,0,8)};
        toggle.Click+=(_,_)=>{try{using var run=Registry.CurrentUser.CreateSubKey(@"Software\Microsoft\Windows\CurrentVersion\Run");if(toggle.IsChecked==true)run.SetValue("McpToolkit",$"\"{Environment.ProcessPath}\" --background \"--root={host.Root}\"");else run.DeleteValue("McpToolkit",false);}catch(Exception ex){Error(ex);}};startup.Children.Add(toggle);
        var privacy=Card("本機指令紀錄","只記錄 Toolkit 所管理 MCP 的新對話。保留最近 7 天、最多 2,000 筆；不會記錄參數、完整輸出或提示詞。");privacy.Children.Add(Button("清除最近指令",async()=>{if(MessageBox.Show(this,"清除這台電腦的 Toolkit 指令紀錄？","MCP Toolkit",MessageBoxButton.YesNo,MessageBoxImage.Question)!=MessageBoxResult.Yes)return;try{await host.Run("clear-history");await host.RefreshHistory(afterClear:true);}catch(Exception ex){Error(ex);}}));
        var config=Card("元件與問題處理","Rhino 首次安裝後需重新開啟軟體；AutoCAD 自動載入套件由安裝按鈕設定；Inventor 使用內建 COM 連線。");config.Children.Add(Button("開啟 MCP 管理",()=>Navigate("mcps")));
        config.Children.Add(Button("還原上一組設定",async()=>await Manage("rollback","還原上一組 MCP 設定？目前文件會保留，完成後需在 AI 平台開啟新對話。")));
        config.Children.Add(Button("完整解除安裝 MCP Toolkit",()=>{try{UninstallCleanup.Launch(host.Root);}catch(Exception ex){Error(ex);}}));
    }
    void Error(Exception ex){footer.Text="需要處理："+ex.Message;}
    async Task Manage(string action,string text){
        if(MessageBox.Show(this,text,"MCP Toolkit",MessageBoxButton.YesNo,MessageBoxImage.Question)!=MessageBoxResult.Yes)return;
        try{footer.Text="正在處理…";var service=new ToolkitService(host.Root);await service.Engine(action,ExperienceState.Names.Keys.ToArray());await host.Refresh();footer.Text="已完成。";}catch(Exception ex){Error(ex);}
    }
}
