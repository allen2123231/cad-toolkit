using System.IO;
using System.Text.Json;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Media;
using static CadToolkit.ToolkitVisuals;
using static CadToolkit.WorkspaceData;

namespace CadToolkit;

static class WorkspaceData
{
    public static string Get(JsonElement row,string key,string fallback="")=>ExperienceState.Text(row,key,fallback);
    public static JsonElement Object(JsonElement row,string key)=>
        row.ValueKind==JsonValueKind.Object&&row.TryGetProperty(key,out var v)&&v.ValueKind==JsonValueKind.Object?v:default;
    public static JsonElement[] Items(JsonElement row,string key)=>
        row.ValueKind==JsonValueKind.Object&&row.TryGetProperty(key,out var v)&&v.ValueKind==JsonValueKind.Array?v.EnumerateArray().ToArray():[];
    public static JsonElement[] Requests(RuntimeHost host)=>host.HasFreshWindows?Items(host.WindowPanel,"requests"):[];
    public static string FileName(JsonElement row,string key="document"){
        string name=Get(Object(row,key),"name",Get(row,key));
        if(string.IsNullOrWhiteSpace(name)&&key=="document")name=Get(row,"documentPath");
        return Path.GetFileName(name);
    }
    public static void Show(UIElement item,bool visible)=>item.Visibility=visible?Visibility.Visible:Visibility.Collapsed;
    public static Button ActionButton(string label,string id,Action action,bool primary=false){
        var button=Button(label,action,primary);
        AutomationProperties.SetAutomationId(button,id);
        return button;
    }
    public static void CheckState(Button button,RuntimeHost host,string? kind){
        bool checking=host.IsManuallyChecking(kind);
        button.Content=checking?"檢查中…":"重新檢查";button.IsEnabled=!checking;
    }
    public static bool Eligible(JsonElement w)=>!ExperienceState.Flag(w,"quarantined")&&!ExperienceState.Flag(w,"document_busy")&&
        (Get(w,"kind") switch{
            "rhino"=>Get(w,"guard_protocol")=="1",
            "autocad"=>Get(w,"guard_protocol") is "3" or "4"&&Get(w,"document_epoch")!="0",
            _=>false
        });
    public static async Task Bind(RuntimeHost host,Window owner,JsonElement request,JsonElement frame){
        if(!Eligible(frame)||Get(request,"kind")!=Get(frame,"kind"))return;
        var binding=Object(frame,"binding");
        var args=new List<string>{"--request-id",Get(request,"id"),"--window-id",Get(frame,"window_id")};
        if(binding.ValueKind==JsonValueKind.Object){
            if(Get(binding,"busy","0")!="0"&&MessageBox.Show(owner,"等待目前指令完成後，將「"+Get(frame,"display_name")+"」轉交給這個連線？","轉交連線",MessageBoxButton.YesNo,MessageBoxImage.Question)!=MessageBoxResult.Yes)return;
            args.AddRange(["--binding-id",Get(binding,"id")]);
        }
        await host.WindowAction("bind-window",args.ToArray());
    }
}

// Newer engines attach the record to the frame. Older replies wrap it with
// frame identity and readiness at the top level. Never guess by product or PID alone.
sealed record RecoveryTarget(JsonElement State,JsonElement Record,string WindowId)
{
    public string Request=>Get(Record,"request_id");
    public string Token=>Get(State,"target_token",Get(Record,"target_token"));
    public JsonElement Frame=>Object(State,"current_frame");
    public bool Matched(JsonElement w)=>Get(w,"kind")=="autocad"&&Get(Frame,"hwnd").Length>0&&Get(Frame,"pid").Length>0&&
        Get(Frame,"hwnd")==Get(w,"hwnd")&&Get(Frame,"pid")==Get(w,"pid")&&
        (Get(Frame,"processStart")==""||Get(w,"processStart")==""||Get(Frame,"processStart")==Get(w,"processStart"));
    public static RecoveryTarget? Global(JsonElement panel){
        var state=Object(panel,"autocad_recovery");
        var record=Object(state,"recovery");
        return record.ValueKind==JsonValueKind.Object?new(state,record,""):null;
    }
    public static RecoveryTarget? Local(JsonElement w){
        var state=Object(w,"recovery");
        if(Get(w,"kind")!="autocad"||state.ValueKind!=JsonValueKind.Object)return null;
        var record=Object(state,"recovery");
        return new(state,record.ValueKind==JsonValueKind.Object?record:state,Get(w,"window_id"));
    }
    public static RecoveryTarget? ForWindow(JsonElement frame,RecoveryTarget? global)=>
        Local(frame)??(global!=null&&global.Matched(frame)?global with{WindowId=Get(frame,"window_id")}:null);
    public string Blocked{
        get{
            if(Request.Length==0)return "缺少中斷紀錄，請重新檢查。";
            if(Get(State,"code") is "CAD_BUSY" or "DESKTOP_BUSY_OTHER_CLIENT")return "請先完成 CAD 指令或關閉對話框。";
            if(WindowId.Length==0&&(Get(State,"code")=="CAD_CLOSED"||Frame.ValueKind!=JsonValueKind.Object&&Get(State,"current_document")=="")&&
                !ExperienceState.Flag(Record,"closed_observed")&&!ExperienceState.Flag(State,"closed_observed"))
                return "尚未確認原視窗已關閉，請稍後重新檢查。";
            return "";
        }
    }
    public string Summary{
        get{
            string command=Get(Record,"command") switch{"execute-lisp"=>"圖面操作","create-circle"=>"建立圓",""=>"修改",var other=>other};
            string doc=FileName(State,"interrupted_document");
            if(doc=="")doc=FileName(Record,"interrupted_document");
            if(doc=="")doc=FileName(Record);
            if(doc=="")doc=FileName(State,"current_document");
            return (doc==""?"":doc+" · ")+command+"中斷，寫入已暫停。";
        }
    }
    public Task Unlock(RuntimeHost host)=>host.UnlockAutoCadRecovery(WindowId,Request,Token);
}

// Each panel owns just its keyed children. Unchanged children stay parented,
// including the focused editor and any expanded or pressed controls.
sealed class ViewList<T>(Panel parent) where T:FrameworkElement
{
    readonly Dictionary<string,T> views=new();
    public void Sync<TItem>(IEnumerable<TItem> source,Func<TItem,string> key,Func<TItem,T> create,Action<T,TItem> update){
        var items=source.ToArray();
        var keys=items.Select(key).ToHashSet();
        foreach(string stale in views.Keys.Where(k=>!keys.Contains(k)).ToArray()){
            parent.Children.Remove(views[stale]);views.Remove(stale);
        }
        int index=0;
        foreach(var item in items){
            string id=key(item);
            if(!views.TryGetValue(id,out var view))views[id]=view=create(item);
            if(index>=parent.Children.Count||parent.Children[index]!=view){
                if(view.Parent==parent)parent.Children.Remove(view);
                parent.Children.Insert(index,view);
            }
            update(view,item);index++;
        }
    }
}

sealed class RecoveryView : Border
{
    readonly RuntimeHost host;
    readonly TextBlock summary=Text("",12,true,Color("#77420B")),error=Text("",12,color:Color("#A12717")),details=Text("",11,color:Muted);
    readonly Button unlock;
    RecoveryTarget target;
    public RecoveryView(RuntimeHost host,RecoveryTarget target,bool tray){
        this.host=host;this.target=target;
        Background=Color("#FFF4DB");Padding=new Thickness(12,9,12,9);CornerRadius=new CornerRadius(6);Margin=new Thickness(0,9,0,0);
        var panel=new StackPanel();Child=panel;panel.Children.Add(summary);
        if(!tray)panel.Children.Add(Text("解除後可繼續寫入，舊指令不會重送。",11,color:Color("#77420B")));
        panel.Children.Add(error);
        string id=target.WindowId.Length==0?"global":target.WindowId;
        unlock=ActionButton("一鍵解除暫停",(tray?"tray-":"")+"unlock-recovery-"+id,async()=>await this.target.Unlock(host),true);
        unlock.HorizontalAlignment=HorizontalAlignment.Left;panel.Children.Add(unlock);
        if(!tray)panel.Children.Add(new Expander{Header="技術詳細資料",Content=details,FontSize=11});
    }
    public void Update(RecoveryTarget next){
        target=next;summary.Text=next.Summary;
        details.Text=string.Join("\n",new[]{next.Request,Get(next.Record,"reason"),Get(next.Record,"error")}.Where(s=>s.Length>0));
        bool running=host.Unlocking(next.Request);
        unlock.Content=running?"解除中…":"一鍵解除暫停";
        unlock.IsEnabled=!running&&next.Blocked=="";
        error.Text=host.UnlockError(next.Request) is {Length:>0} failure?failure:next.Blocked;
        Show(error,error.Text.Length>0);
    }
    public static void Sync(Border slot,RuntimeHost host,RecoveryTarget? target,bool tray){
        if(target==null){slot.Child=null;return;}
        if(slot.Child is not RecoveryView view||view.target.Request!=target.Request)slot.Child=view=new(host,target,tray);
        view.Update(target);
    }
}

sealed class RequestView : Border
{
    readonly ComboBox choices=new(){MinHeight=30,Margin=new Thickness(0,4,6,4)};
    readonly TextBlock label=Text("",13,true,Blue),error=Text("",12,color:Color("#A12717"));
    readonly ViewList<Button> quick;
    readonly RuntimeHost host;
    readonly Window owner;
    readonly bool tray;
    readonly StackPanel panel=new();
    bool syncing;
    public JsonElement Selected {get;private set;}
    public RequestView(RuntimeHost host,Window owner,bool tray,Action change){
        this.host=host;this.owner=owner;this.tray=tray;
        Background=Color("#EAF2FF");CornerRadius=new CornerRadius(7);Padding=new Thickness(14,10,14,10);
        var header=new DockPanel();panel.Children.Add(header);
        var cancel=ActionButton(tray?"取消":"取消這次連線","cancel-binding",async()=>{
            string id=Get(Selected,"id");if(id!="")await Act(()=>host.WindowAction("cancel-binding","--request-id",id));
        });
        DockPanel.SetDock(cancel,Dock.Right);header.Children.Add(cancel);header.Children.Add(label);
        panel.Children.Add(choices);
        choices.SelectionChanged+=(_,_)=>{if(!syncing&&choices.SelectedItem is ComboBoxItem)change();};
        var buttons=new WrapPanel();panel.Children.Add(buttons);quick=new(buttons);
        panel.Children.Add(error);
    }
    async Task Act(Func<Task> action){
        panel.IsEnabled=false;error.Text="";
        try{await action();}catch(Exception ex){error.Text=ex.Message;Show(error,true);}
        finally{panel.IsEnabled=true;}
    }
    public void Update(){
        var requests=Requests(host);
        string? id=(choices.SelectedItem as ComboBoxItem)?.Tag as string;
        var request=requests.FirstOrDefault(r=>Get(r,"id")==id);
        if(request.ValueKind!=JsonValueKind.Object)request=requests.FirstOrDefault();
        if(Get(Selected,"id")!=Get(request,"id"))error.Text="";
        Selected=request;
        Show(this,requests.Length>0);
        if(requests.Length==0){Child=null;return;}
        if(Child==null)Child=panel;
        Show(error,error.Text!="");
        syncing=true;
        while(choices.Items.Count>requests.Length)choices.Items.RemoveAt(choices.Items.Count-1);
        for(int i=0;i<requests.Length;i++){
            var r=requests[i];
            if(i==choices.Items.Count)choices.Items.Add(new ComboBoxItem());
            var option=(ComboBoxItem)choices.Items[i];
            option.Tag=Get(r,"id");option.Content=ExperienceState.Names.GetValueOrDefault(Get(r,"kind"))+" · "+Get(r,"label")+" · "+Get(r,"code");
            if(Get(r,"id")==Get(request,"id"))choices.SelectedIndex=i;
        }
        syncing=false;Show(choices,requests.Length>1);
        label.Text=requests.Length>1?"選擇對話與視窗":Get(request,"label")+" · "+Get(request,"code")+"　請選擇視窗";
        if(!tray)return;
        quick.Sync(host.Windows.Where(w=>Get(w,"kind")==Get(request,"kind")&&Eligible(w)),w=>Get(w,"window_id"),w=>{
            string key=Get(w,"window_id");
            var button=ActionButton("","tray-bind-window-"+key,async()=>{
                var current=host.Windows.FirstOrDefault(item=>Get(item,"window_id")==key);
                await Act(()=>Bind(host,owner,Selected,current));
            },true);
            button.MaxWidth=298;return button;
        },(b,w)=>{
            b.Content=(Object(w,"binding").ValueKind==JsonValueKind.Object?"轉交並連線 ":"連線 ")+Get(w,"display_name");
            b.ToolTip=FileName(w);
        });
    }
}

sealed class WindowItemView : Border
{
    readonly RuntimeHost host;
    readonly bool tray;
    readonly TextBlock name=Text("",14,true),file=Text("",12),connection=Text("",11,true,Blue),
        info=Text("",11,color:Muted),error=Text("",12,color:Color("#A12717"));
    readonly WrapPanel actions=new(),editor=new();
    readonly TextBox edit=new(){MinWidth=185,MaxLength=48,Padding=new Thickness(7),Margin=new Thickness(0,4,8,4)};
    readonly Border recovery=new();
    readonly Button connect,release;
    JsonElement frame,request;
    public WindowItemView(RuntimeHost host,Window owner,bool tray,JsonElement initial){
        this.host=host;this.tray=tray;
        string id=Get(initial,"window_id"),kind=Get(initial,"kind");
        var panel=new StackPanel();Child=panel;Margin=new Thickness(0,9,0,0);
        if(tray){BorderBrush=Line;BorderThickness=new Thickness(0,1,0,0);Padding=new Thickness(0,6,0,0);name.FontSize=12;}
        else{Background=Soft;CornerRadius=new CornerRadius(6);Padding=new Thickness(14,10,14,9);}
        var title=new DockPanel();panel.Children.Add(title);
        var locate=ActionButton(tray?"定位":"定位視窗",(tray?"tray-":"")+"locate-window-"+id,
            async()=>await Act(()=>host.WindowAction("locate-window","--window-id",id)));
        if(tray){
            locate.Padding=new Thickness(10,4,10,4);locate.Margin=new Thickness(0);
            DockPanel.SetDock(locate,Dock.Right);title.Children.Add(locate);
        }
        var badge=new Border{Background=Color("#E8EFFE"),Child=connection,Padding=new Thickness(7,0,7,0),CornerRadius=new CornerRadius(4),VerticalAlignment=VerticalAlignment.Center,Margin=new Thickness(5,0,5,0)};
        DockPanel.SetDock(badge,Dock.Right);title.Children.Add(badge);title.Children.Add(name);
        var document=new DockPanel();document.Children.Add(NativeIcon(kind,true,16));document.Children.Add(file);panel.Children.Add(document);
        panel.Children.Add(error);
        connect=ActionButton("連線","bind-window-"+id,async()=>await Act(()=>Bind(host,owner,request,frame)),true);
        release=Button("解除連線",async()=>{
            var binding=Object(frame,"binding");
            if(MessageBox.Show(owner,"解除「"+Get(binding,"label")+"」與這個視窗的連線？","解除連線",MessageBoxButton.YesNo)==MessageBoxResult.Yes)
                await Act(()=>host.WindowAction("release-binding","--binding-id",Get(binding,"id")));
        });
        if(!tray){
            panel.Children.Add(actions);actions.Children.Add(locate);
            actions.Children.Add(ActionButton("改名","rename-window-"+id,()=>{
                edit.Text=name.Text;Show(editor,true);edit.Focus();edit.SelectAll();
            }));
            actions.Children.Add(connect);actions.Children.Add(release);
            AutomationProperties.SetAutomationId(edit,"window-name-"+id);
            editor.Children.Add(edit);
            editor.Children.Add(ActionButton("儲存","save-window-"+id,async()=>await Act(async()=>{
                await host.WindowAction("rename-window","--window-id",id,"--name",edit.Text.Trim());Show(editor,false);
            }),true));
            editor.Children.Add(Button("取消",()=>Show(editor,false)));Show(editor,false);panel.Children.Add(editor);
        }
        panel.Children.Add(recovery);
        if(!tray)panel.Children.Add(new Expander{Header="詳細資料",Content=info,FontSize=11,Foreground=Muted,Margin=new Thickness(0,5,0,0)});
    }
    async Task Act(Func<Task> action){
        if(!IsEnabled)return;
        IsEnabled=false;error.Text="";
        try{await action();}catch(Exception ex){error.Text=ex.Message;Show(error,true);}
        finally{IsEnabled=true;}
    }
    public void Update(JsonElement w,JsonElement pending,RecoveryTarget? target){
        frame=w;request=pending;name.Text=Get(w,"display_name",Get(w,"product"));
        string kind=Get(w,"kind");
        string filename=FileName(w);
        file.Text=(tray?"":"目前圖面：")+(filename.Length>0?filename:kind=="inventor"?"首頁／無文件":"尚未讀取");
        var binding=Object(w,"binding");bool occupied=binding.ValueKind==JsonValueKind.Object;
        connection.Text=occupied?Get(binding,"label")+(Get(binding,"busy","0")!="0"?" · 執行中":""):"";
        Show((Border)connection.Parent,occupied);
        Show(error,error.Text!="");
        Show(connect,Get(pending,"kind")==kind&&Eligible(w));
        connect.Content=occupied?"轉交並連線":"連線";
        Show(release,occupied);
        RecoveryView.Sync(recovery,host,target,tray);
        if(tray)return;
        string transport=kind=="rhino"?"端口 "+Get(w,"port","尚未連線"):kind=="autocad"?"檔案 IPC":"COM";
        info.Text="文件完整路徑："+Get(w,"documentPath","尚未儲存／尚未讀取")+"\n連線方式："+transport+
            "\n程序 PID："+Get(w,"pid")+" · HWND："+Get(w,"hwnd")+"\n外掛版本："+Get(w,"version","尚未確認");
    }
}

sealed class CadOverviewCardView : Border
{
    readonly RuntimeHost host;
    readonly Window owner;
    readonly bool tray;
    readonly string kind;
    readonly TextBlock title=Text("",16,true),status=Text("",11,true),detail=Text("",11,color:Muted),
        note=Text("",12,color:Muted),error=Text("",12,color:Color("#A12717"));
    readonly Border badge;
    readonly Button check,open,lt;
    readonly ViewList<WindowItemView> windows;
    readonly string? detected;
    readonly string settingsPath;
    DateTime? settingsModified;
    string[] configured=[];
    string? product;
    public CadOverviewCardView(RuntimeHost host,Window owner,bool tray,string kind){
        this.host=host;this.owner=owner;this.tray=tray;this.kind=kind;
        settingsPath=Path.Combine(host.Root,"ui-state.json");
        if(kind=="autocad")detected=ExperienceState.Detect(kind);
        var panel=new StackPanel();Child=panel;
        Background=Brushes.White;BorderThickness=new Thickness(1);BorderBrush=Line;CornerRadius=new CornerRadius(8);
        Padding=new Thickness(tray?12:17);Margin=new Thickness(0,tray?8:14,0,0);
        var header=new DockPanel();panel.Children.Add(header);
        badge=new Border{Child=status,CornerRadius=new CornerRadius(5),Padding=new Thickness(9,1,9,1),VerticalAlignment=VerticalAlignment.Center,Margin=new Thickness(5,0,6,0)};
        check=ActionButton("重新檢查",(tray?"tray-":"")+"recheck-"+kind,async()=>await host.Recheck(kind));
        open=Button("開啟",()=>Launch(tray?product:kind=="autocad"?"AutoCAD":null),true);
        lt=Button("開啟 AutoCAD LT",()=>Launch("AutoCAD LT"),true);
        if(tray){
            title.FontSize=13;
            foreach(var button in new[]{open,check}){
                button.Padding=new Thickness(9,5,9,5);button.Margin=new Thickness(0);DockPanel.SetDock(button,Dock.Right);header.Children.Add(button);
            }
        }else{
            var actions=new WrapPanel{Margin=new Thickness(0,8,0,0)};panel.Children.Add(actions);
            if(ExperienceState.Names.ContainsKey(kind)){
                actions.Children.Add(open);if(kind=="autocad")actions.Children.Add(lt);
                actions.Children.Add(Button("選擇程式",()=>((ManagerWindow)owner).ChooseApplication(kind)));
                actions.Children.Add(check);
            }else actions.Children.Add(Button("查看 MCP 管理",()=>((ManagerWindow)owner).Navigate("mcps")));
        }
        DockPanel.SetDock(badge,Dock.Right);header.Children.Add(badge);
        header.Children.Add(NativeIcon(kind,false,tray?22:28));header.Children.Add(title);
        panel.Children.Add(error);panel.Children.Add(note);
        var list=new StackPanel();windows=new(list);panel.Children.Add(list);
        if(!tray)panel.Children.Add(new Expander{Header="詳細資料",Content=detail,FontSize=11,Foreground=Muted,Margin=new Thickness(0,9,0,0)});
    }
    async void Launch(string? selected){
        open.IsEnabled=lt.IsEnabled=false;error.Text="";
        try{await host.OpenCad(kind,selected);}
        catch(Exception ex){error.Text=ex.Message;Show(error,true);}
        finally{open.IsEnabled=lt.IsEnabled=true;}
    }
    HashSet<string> Products(JsonElement row){
        var products=new HashSet<string>();
        foreach(var app in Items(host.WindowPanel,"autocad_products"))
            if(Get(app,"product") is "AutoCAD" or "AutoCAD LT"&&!string.IsNullOrWhiteSpace(Get(app,"executable")))products.Add(Get(app,"product"));
        var modified=File.GetLastWriteTimeUtc(settingsPath);
        if(settingsModified!=modified){
            settingsModified=modified;
            configured=ExperienceState.Load(host.Root).Paths
                .Where(p=>p.Key is "autocad" or "AutoCAD" or "AutoCAD LT"&&!string.IsNullOrWhiteSpace(p.Value))
                .Select(p=>Path.GetFileName(p.Value).Equals("acadlt.exe",StringComparison.OrdinalIgnoreCase)?"AutoCAD LT":"AutoCAD").ToArray();
        }
        products.UnionWith(configured);
        if(products.Count==0){
            string fallback=Get(row,"product")=="AutoCAD LT"||Path.GetFileName(detected)?.Equals("acadlt.exe",StringComparison.OrdinalIgnoreCase)==true?"AutoCAD LT":"AutoCAD";
            products.Add(fallback);
        }
        return products;
    }
    public void Update(JsonElement row,JsonElement pending,JsonElement[] frames,RecoveryTarget? global){
        string code=Get(row,"code"),name=Get(row,"product",ExperienceState.Names.GetValueOrDefault(kind,kind));
        if(kind=="autocad"){
            var products=Products(row);
            product=products.Contains(name)?name:products.First();
            name=products.Count>1?"AutoCAD":product;
            if(!tray){open.Content="開啟 AutoCAD";Show(open,products.Contains("AutoCAD"));Show(lt,products.Contains("AutoCAD LT"));}
        }else if(!tray)open.Content="開啟 "+name;
        title.Text=name;
        bool busy=frames.Any(w=>Get(Object(w,"binding"),"busy","0")!="0");
        status.Text=code=="RECOVERY_REQUIRED"?"寫入暫停":busy?"指令進行中":ManagerWindow.Label(row);
        status.Foreground=busy?Blue:ManagerWindow.StatusColor(row);
        badge.Background=busy?Soft:code=="READY"?Color("#E7F7EE"):code=="RECOVERY_REQUIRED"?Color("#FFF1D0"):Soft;
        CheckState(check,host,kind);
        if(tray){
            bool launch=code is "CAD_NOT_RUNNING" or "BACKGROUND_ONLY";
            Show(open,launch);Show(check,!launch);
        }
        Show(error,error.Text!="");
        note.Text=kind=="inventor"&&code=="SELECT_TARGET"?"可定位及改名，多視窗對話綁定尚未開放。":
            frames.Length==0&&Object(row,"document").ValueKind==JsonValueKind.Object?ManagerWindow.Document(row):"";
        if(Get(pending,"kind")==kind&&frames.Length>0&&!frames.Any(Eligible))note.Text="請先開啟圖面並等待外掛就緒。";
        Show(note,note.Text.Length>0);
        windows.Sync(frames,w=>Get(w,"window_id"),w=>new(host,owner,tray,w),
            (view,w)=>view.Update(w,pending,RecoveryTarget.ForWindow(w,global)));
        if(tray)return;
        var doc=Object(row,"document");
        detail.Text=string.Join("\n",new[]{
            "MCP "+Get(row,"version","版本待確認")+" · "+ManagerWindow.VersionLabel(row),
            "連線方式："+Get(row,"endpoint","尚未確認")+" · "+(ExperienceState.Flag(row,"managed")?"MCP Toolkit 管理":"既有獨立設定"),
            Get(row,"pids")!=""?"程序 PID："+string.Join(", ",Items(row,"pids")):"",
            Get(doc,"path")!=""?"文件完整路徑："+Get(doc,"path"):"",
            Get(doc,"units")!=""?"單位："+Get(doc,"units"):"",
            Get(row,"plugin_version")!=""?"外掛版本："+Get(row,"plugin_version"):"",
            host.LastCheckedAt(kind) is DateTime at?"上次檢查："+at.ToString("HH:mm:ss"):"",
            host.CheckError(kind),Get(row,"message")
        }.Where(s=>!string.IsNullOrEmpty(s)));
    }
}

sealed class WorkspaceView : StackPanel
{
    readonly RuntimeHost host;
    readonly Window owner;
    readonly bool tray;
    readonly RequestView pending;
    readonly Border recovery=new();
    readonly ViewList<CadOverviewCardView> cards;
    readonly TextBlock summary=Text("",11,color:Muted),emptyTitle=Text("",15,true);
    readonly StackPanel empty=new(){Margin=new Thickness(0,18,0,8)};
    readonly Button check;
    public WorkspaceView(RuntimeHost host,Window owner,bool tray,Action manage){
        this.host=host;this.owner=owner;this.tray=tray;
        Margin=tray?new Thickness(14,3,14,6):new Thickness(0,12,0,0);
        pending=new(host,owner,tray,Update);Children.Add(pending);Children.Add(recovery);
        check=ActionButton("重新檢查","recheck-all",async()=>await host.Recheck());
        if(tray){summary.Margin=new Thickness(3,8,0,0);Children.Add(summary);}
        else{
            var bar=new WrapPanel();bar.Children.Add(check);bar.Children.Add(Button("管理 MCP",manage));Children.Add(bar);
        }
        empty.Children.Add(emptyTitle);empty.Children.Add(Text("到「MCP 管理」選擇要安裝的元件。",12,color:Muted));
        var start=Button("前往 MCP 管理",manage,true);start.HorizontalAlignment=HorizontalAlignment.Left;empty.Children.Add(start);Children.Add(empty);
        var list=new StackPanel();cards=new(list);Children.Add(list);
    }
    public void Update(){
        pending.Update();
        var installed=host.InstalledRows.ToArray();
        var frames=host.Windows.ToArray();
        var global=RecoveryTarget.Global(host.WindowPanel);
        bool matched=global!=null&&frames.Any(w=>global.Matched(w)||RecoveryTarget.Local(w)?.Request==global.Request);
        RecoveryView.Sync(recovery,host,matched?null:global,tray);
        CheckState(check,host,null);
        summary.Text=installed.Count(r=>Get(r,"code")=="READY")+" 套可以使用 · 已安裝 "+installed.Length+" 套";
        Show(empty,installed.Length==0);
        emptyTitle.Text=installed.Length>0?"":host.IsChecking?"正在檢查已安裝的 MCP":"尚未安裝 MCP";
        cards.Sync(installed,row=>Get(row,"id"),row=>new(host,owner,tray,Get(row,"id")),
            (view,row)=>view.Update(row,pending.Selected,frames.Where(w=>Get(w,"kind")==Get(row,"id")).ToArray(),global));
    }
}

sealed class HistoryItemView : Border
{
    readonly TextBlock state=Text("",11),tool=Text("",12,true),caption=Text("",11,color:Muted);
    public HistoryItemView(string kind){
        BorderBrush=Line;BorderThickness=new Thickness(0,0,0,1);Padding=new Thickness(0,12,0,12);
        var row=new DockPanel();Child=row;
        DockPanel.SetDock(state,Dock.Right);row.Children.Add(state);row.Children.Add(NativeIcon(kind,false,20));
        var detail=new StackPanel();detail.Children.Add(tool);detail.Children.Add(caption);row.Children.Add(detail);
    }
    public void Update(JsonElement item){
        string kind=Get(item,"component"),outcome=Get(item,"outcome");
        state.Text=outcome switch{"succeeded"=>"完成","failed"=>"失敗","interrupted"=>"已中斷","blocked"=>"未執行",_=>"執行中"};
        state.Foreground=outcome=="succeeded"?Color("#2F9461"):Muted;
        tool.Text=Get(item,"tool");
        string at=DateTimeOffset.TryParse(Get(item,"at"),out var date)?date.ToLocalTime().ToString("MM/dd HH:mm:ss"):"";
        string source=Get(item,"window_name").Length>0?Get(item,"window_name")+" · "+Get(item,"connection_name"):ExperienceState.Names.GetValueOrDefault(kind,kind);
        caption.Text=source+" · "+at+" · "+Get(item,"duration_ms","—")+" ms";
    }
}

sealed class HistoryView : StackPanel
{
    readonly ViewList<HistoryItemView> rows;
    readonly TextBlock empty=Text("目前沒有指令紀錄。\n請在 AI 平台開啟新對話，使用 Toolkit 管理的 MCP。",12,color:Muted);
    public HistoryView(){
        empty.Margin=new Thickness(0,20,0,20);Children.Add(empty);var list=new StackPanel();Children.Add(list);rows=new(list);
    }
    public void Update(RuntimeHost host,int limit=80){
        var counts=new Dictionary<string,int>();
        var entries=host.History.Take(limit).Select(item=>{
            string key=Get(item,"component")+"/"+Get(item,"id",Get(item,"at")+"/"+Get(item,"tool"));
            int number=counts.GetValueOrDefault(key);counts[key]=number+1;
            return (key:key+"/"+number,item);
        }).ToArray();
        Show(empty,entries.Length==0);
        rows.Sync(entries,e=>e.key,e=>new(Get(e.item,"component")),(view,e)=>view.Update(e.item));
    }
}

sealed class PlatformView : StackPanel
{
    readonly Dictionary<string,CheckBox> options=new();
    readonly TextBlock feedback=Text("",12,color:Muted);
    readonly Button apply;
    readonly RuntimeHost host;
    public PlatformView(RuntimeHost host){
        this.host=host;
        var state=ExperienceState.Read(host.Root);
        var selected=Items(state,"ai_clients").Select(v=>v.ToString()).ToHashSet();
        if(ExperienceState.Flag(state,"plugin_registered"))selected.Add("codex");
        var choices=new WrapPanel{Margin=new Thickness(0,8,0,6)};Children.Add(choices);
        foreach(var (id,name) in new[]{("codex","Codex"),("antigravity","Antigravity"),("t3","T3 Code"),("t3-dev","T3 Code 開發版")}){
            if(id=="t3-dev"&&!selected.Contains(id)&&!File.Exists(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),".t3","dev","settings.json")))continue;
            var option=new CheckBox{Content=name,IsChecked=selected.Contains(id),Margin=new Thickness(0,5,20,5),FontSize=13};
            AutomationProperties.SetAutomationId(option,"ai-client-"+id);
            option.Click+=(_,_)=>feedback.Text="變更尚未套用。";
            choices.Children.Add(option);options.Add(id,option);
        }
        var bar=new DockPanel();Children.Add(bar);
        apply=ActionButton("套用平台設定","apply-ai-clients",Apply,true);bar.Children.Add(apply);bar.Children.Add(feedback);
    }
    async void Apply(){
        if(!IsEnabled)return;
        var clients=options.Where(pair=>pair.Value.IsChecked==true).Select(pair=>pair.Key).ToArray();
        IsEnabled=false;apply.Content="套用中…";feedback.Foreground=Muted;feedback.Text="正在設定 AI 平台…";
        try{await host.ConfigureClients(clients);feedback.Text="已套用平台設定，請開啟新對話。";}
        catch(Exception ex){feedback.Foreground=Color("#A12717");feedback.Text=ex.Message;}
        finally{IsEnabled=true;apply.Content="套用平台設定";}
    }
}

sealed class McpItemView : Border
{
    readonly TextBlock name=Text("",16,true),badge=Text("",11,true),version=Text("",12),state=Text("",12,color:Muted),
        compatibility=Text("",11,color:Muted);
    readonly Button setup,check,remove;
    readonly WrapPanel actions=new();
    readonly RuntimeHost host;
    public McpItemView(RuntimeHost host,Window owner,string id,Action<string?,int?> install){
        this.host=host;
        BorderBrush=Line;BorderThickness=new Thickness(1);CornerRadius=new CornerRadius(7);Padding=new Thickness(16);
        var panel=new StackPanel();Child=panel;
        var header=new DockPanel();panel.Children.Add(header);
        var chip=new Border{Child=badge,CornerRadius=new CornerRadius(4),Padding=new Thickness(8,1,8,1),VerticalAlignment=VerticalAlignment.Center};
        DockPanel.SetDock(chip,Dock.Right);header.Children.Add(chip);header.Children.Add(NativeIcon(id,false,28));header.Children.Add(name);
        panel.Children.Add(version);panel.Children.Add(compatibility);panel.Children.Add(state);
        setup=Button("",()=>install(id,3),true);
        check=ActionButton("重新檢查","recheck-"+id,async()=>await host.Recheck(id));
        remove=Button("解除安裝",()=>new ComponentUninstallWindow(host,id,name.Text){Owner=owner}.ShowDialog());
        actions.Margin=new Thickness(0,6,0,0);panel.Children.Add(actions);
    }
    public void Update(McpCatalogEntry entry){
        name.Text=entry.Name;badge.Text=entry.Installed?"已安裝":"尚未安裝";
        badge.Foreground=entry.Installed?Color("#21724C"):Muted;
        ((Border)badge.Parent).Background=entry.Installed?Color("#E7F7EE"):Soft;
        version.Text=entry.Installed?"目前版本："+Get(entry.Row,"version","待確認"):"可安裝版本："+(entry.ExpectedVersion==""?"尚未提供":entry.ExpectedVersion);
        compatibility.Text=entry.Installed?ManagerWindow.VersionLabel(entry.Row):"";
        Show(compatibility,entry.Installed);
        state.Text=!entry.CanManage?"請透過原提供者管理此元件。":entry.Installed?"連線狀態："+ManagerWindow.Label(entry.Row):"";
        Show(state,state.Text!="");
        setup.Content=entry.Installed?"修復":"安裝 "+entry.Name+" MCP";
        CheckState(check,host,entry.Id);
        if(entry.CanManage&&setup.Parent==null)actions.Children.Add(setup);
        if(entry.Installed&&entry.CanManage){
            if(check.Parent==null){actions.Children.Add(check);actions.Children.Add(remove);}
        }else if(check.Parent!=null){actions.Children.Remove(check);actions.Children.Remove(remove);}
    }
}
