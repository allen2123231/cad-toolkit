using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Net.Http;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Windows.Threading;

namespace CadToolkit;

public sealed class RuntimeHost : IDisposable
{
    public string Root { get; }
    public string Version { get; }
    public JsonElement SourceManifest {get;}
    public IEnumerable<JsonElement> InstalledRows=>Rows.Where(r=>ExperienceState.Flag(r,"installed"));
    public McpCatalogEntry[] Catalog=>McpCatalog.Entries(SourceManifest,Rows);
    public UpdateController Updates {get;}
    public JsonElement Snapshot { get; private set; }=JsonDocument.Parse("{\"rows\":[],\"history\":[]}").RootElement.Clone();
    public string Message { get; private set; }="正在檢查本機連線…";
    sealed class MonitorSlot
    {
        public Task? Running, Manual;
        public DateTime Due, Expires;
        public DateTime? CheckedAt;
        public int Failures, Revision;
        public string? Error;
        public string DocumentToken="";
    }
    readonly Dictionary<string,MonitorSlot> monitors=ExperienceState.Names.Keys.ToDictionary(kind=>kind,_=>new MonitorSlot());
    readonly SemaphoreSlim activationGate=new(1,1);
    readonly TimeProvider clock;
    DateTime Now=>clock.GetUtcNow().UtcDateTime;
    public bool IsManualCheck=>IsManuallyChecking(null);
    public bool IsChecking=>IsManualCheck||monitors.Values.Any(slot=>slot.Running is {IsCompleted:false});
    public bool IsManuallyChecking(string? kind)=>kind==null
        ? monitors.Values.Any(slot=>slot.Manual is {IsCompleted:false})
        : monitors.TryGetValue(kind,out var slot)&&slot.Manual is {IsCompleted:false};
    public string? CheckError(string kind)=>monitors.GetValueOrDefault(kind)?.Error;
    TaskCompletionSource<bool>? windowsFinished;
    public DateTime? LastCheckedAt(string kind)=>monitors.GetValueOrDefault(kind)?.CheckedAt?.ToLocalTime();
    public event Action? Changed;
    public event Action? WindowsChanged;
    public JsonElement WindowPanel { get; private set; }=JsonDocument.Parse("{\"windows\":[],\"requests\":[],\"confirmations\":[]}").RootElement.Clone();
    readonly string helpers,manifest;
    readonly string? runtime;
    readonly Func<string,string[],Task<JsonElement>>? commandRunner;
    readonly bool monitoring;
    readonly StatusWorker windowWorker;
    readonly Dictionary<string,StatusWorker> statusWorkers;
    readonly DispatcherTimer timer;
    readonly DispatcherTimer windowsTimer;
    bool checkingWindows;
    bool windowsChecked;
    DateTime windowCheckAt;
    readonly CancellationTokenSource stop=new();
    readonly Dictionary<string,DateTime> activationAttempts=new();
    public RuntimeHost(string root,string[] args,bool start=true,Func<string,string[],Task<JsonElement>>? commandRunner=null,HttpClient? updateClient=null,TimeProvider? clock=null) {
        this.commandRunner=commandRunner;
        this.clock=clock??TimeProvider.System;
        Root=root;monitoring=start;
        Updates=new UpdateController(root,updateClient);
        using var release=Assembly.GetExecutingAssembly().GetManifestResourceStream("CadToolkitSetup.release.json")!;
        Version=JsonDocument.Parse(release).RootElement.GetProperty("version").GetString()!;
        helpers=Path.Combine(root,"desktop",Version,"engine");Directory.CreateDirectory(helpers);
        var assembly=Assembly.GetExecutingAssembly();
        foreach(var name in assembly.GetManifestResourceNames().Where(n=>n.StartsWith("CadToolkitSetup.engine."))) {
            using var input=assembly.GetManifestResourceStream(name)!;string file=Path.Combine(helpers,name[23..]);
            using var output=File.Create(file);input.CopyTo(output);
        }
        manifest=Path.Combine(helpers,"sources.json");
        using(var input=assembly.GetManifestResourceStream("CadToolkitSetup.sources.json")!)using(var output=File.Create(manifest))input.CopyTo(output);
        SourceManifest=JsonDocument.Parse(File.ReadAllText(manifest)).RootElement.Clone();
        runtime=args.FirstOrDefault(a=>a.StartsWith("--runtime="))?[10..];
        ProcessStartInfo WorkerStart(){
            var info=new ProcessStartInfo(Python()??throw new InvalidOperationException("請先完成 MCP 元件安裝。"));
            foreach(var arg in new[]{"-X","utf8",Path.Combine(helpers,"runtime.py"),"worker","--root",Root,"--manifest",manifest})info.ArgumentList.Add(arg);
            return info;
        }
        statusWorkers=monitors.Keys.ToDictionary(kind=>kind,_=>new StatusWorker(WorkerStart));
        windowWorker=new StatusWorker(WorkerStart);
        timer=new DispatcherTimer{Interval=TimeSpan.FromSeconds(10)};
        timer.Tick+=async(_,_)=>await Task.WhenAll(RefreshDue(),RefreshHistory());if(start)timer.Start();
        windowsTimer=new DispatcherTimer{Interval=TimeSpan.FromSeconds(2)};windowsTimer.Tick+=async(_,_)=>await RefreshWindows();if(start)windowsTimer.Start();
    }
    public IEnumerable<JsonElement> Rows=>Snapshot.TryGetProperty("rows",out var rows)?rows.EnumerateArray().Select(LiveRow):Enumerable.Empty<JsonElement>();
    public IEnumerable<JsonElement> History=>Snapshot.TryGetProperty("history",out var rows)?rows.EnumerateArray():Enumerable.Empty<JsonElement>();
    public bool HasFreshWindows=>windowsChecked&&(Now-windowCheckAt).TotalSeconds<8;
    public IEnumerable<JsonElement> Windows=>HasFreshWindows&&WindowPanel.TryGetProperty("windows",out var rows)?rows.EnumerateArray():Enumerable.Empty<JsonElement>();
    static string FrameKey(JsonElement w)=>string.Join("/",new[]{"pid","hwnd","processStart","instance_id"}.Select(k=>ExperienceState.Text(w,k)));
    JsonElement LiveRow(JsonElement row){
        if(!ExperienceState.Flag(row,"installed"))return row;
        string kind=ExperienceState.Text(row,"id"),code=ExperienceState.Text(row,"code");string? liveCode=null;
        if(kind=="autocad" && (RecoveryTarget.Global(WindowPanel)!=null || Windows.Any(w=>RecoveryTarget.Local(w)!=null))){
            var interrupted=JsonNode.Parse(row.GetRawText())!.AsObject();interrupted["code"]="RECOVERY_REQUIRED";return JsonSerializer.SerializeToElement(interrupted);
        }
        if(!monitors.TryGetValue(kind,out var slot))return row;
        if(IsManuallyChecking(kind))liveCode="CHECKING";
        else if(slot.Error!=null)liveCode="CHECK_FAILED";
        else if(!HasFreshWindows)liveCode="CHECKING";
        else{
            var frames=Windows.Where(w=>ExperienceState.Text(w,"kind")==kind).ToArray();
            if(frames.Length==0){
                liveCode=ExperienceState.Running(kind)?"BACKGROUND_ONLY":"CAD_NOT_RUNNING";
            }
            else if(code is "READY" or "BRIDGE_OBSERVED"){
                var verified=row.TryGetProperty("verified_windows",out var proof)&&proof.ValueKind==JsonValueKind.Array?proof.EnumerateArray().Select(FrameKey).ToHashSet():new HashSet<string>();
                if(Now>=slot.Expires||!frames.Any(w=>verified.Contains(FrameKey(w))))liveCode="CHECKING";
            }
            else if(code is "CAD_NOT_RUNNING" or "BACKGROUND_ONLY")liveCode="CHECKING";
        }
        if(liveCode==null)return row;
        var value=JsonNode.Parse(row.GetRawText())!.AsObject();value["code"]=liveCode;value["document"]=null;return JsonSerializer.SerializeToElement(value);
    }
    static string WindowContext(JsonElement panel,string kind){
        if(!panel.TryGetProperty("windows",out var windows))return "";
        var frames=windows.EnumerateArray().Where(w=>ExperienceState.Text(w,"kind")==kind);
        string signature=string.Join("|",frames.Select(w=>{
            if(kind=="rhino")return FrameKey(w)+"/"+ExperienceState.Text(w,"document_serial")+"/"+ExperienceState.Text(w,"document_epoch");
            if(kind=="autocad")return FrameKey(w)+"/"+RecoveryTarget.Local(w)?.Request;
            string title=ExperienceState.Text(w,"title");
            int end=title.IndexOf("] ",StringComparison.Ordinal);
            if(title.StartsWith("[MCP Toolkit: ",StringComparison.Ordinal)&&end>=0)title=title[(end+2)..];
            return FrameKey(w)+"/"+title;
        }).Order(StringComparer.Ordinal));
        return signature;
    }
    public void ApplyWindowSnapshot(JsonElement next){
        bool wasFresh=HasFreshWindows,changed=next.GetRawText()!=WindowPanel.GetRawText();
        foreach(var (kind,slot) in monitors){
            bool contextChanged=WindowContext(WindowPanel,kind)!=WindowContext(next,kind);
            if(kind=="autocad"){
                var recovery=WorkspaceData.Object(next,"autocad_recovery");
                string token=ExperienceState.Text(recovery,"code")=="DESKTOP_BUSY_OTHER_CLIENT"?slot.DocumentToken:
                    ExperienceState.Text(recovery,"target_token")+"/"+RecoveryTarget.Global(next)?.Request;
                contextChanged|=slot.DocumentToken!=token;
                slot.DocumentToken=token;
            }
            if(!contextChanged)continue;
            slot.Revision++;slot.Due=slot.Expires=DateTime.MinValue;slot.Failures=0;slot.Error=null;
        }
        if(unlockErrors.Count>0){
            var active=WorkspaceData.Items(next,"windows").Select(RecoveryTarget.Local)
                .Append(RecoveryTarget.Global(next)).OfType<RecoveryTarget>().Select(r=>r.Request).ToHashSet();
            foreach(string key in unlockErrors.Keys.Where(k=>!active.Contains(k)).ToArray())unlockErrors.Remove(key);
        }
        WindowPanel=next.Clone();windowsChecked=true;windowCheckAt=Now;
        if(changed||!wasFresh){WindowsChanged?.Invoke();Changed?.Invoke();}
        if(monitoring)_=RefreshDue();
    }
    public async Task RefreshWindows() {
        if(stop.IsCancellationRequested)return;
        if(checkingWindows){if(windowsFinished!=null)await windowsFinished.Task;return;}
        checkingWindows=true;var finished=new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);windowsFinished=finished;
        try{ApplyWindowSnapshot(await Run("windows"));}
        catch(Exception ex){windowsChecked=false;Message="視窗檢查："+ex.Message;Changed?.Invoke();}
        finally{checkingWindows=false;finished.TrySetResult(true);}
    }
    public async Task WindowAction(string action,params string[] arguments){
        var result=await Run(action,arguments);
        if(result.ValueKind==JsonValueKind.Object&&result.TryGetProperty("ok",out var ok)&&ok.ValueKind==JsonValueKind.False)
            throw new InvalidOperationException(ExperienceState.Text(result,"error",ExperienceState.Text(result,"message","操作未完成，請稍後重試。")));
        // A poll started before this mutation cannot verify its result.
        if(checkingWindows&&windowsFinished!=null)await windowsFinished.Task;
        await RefreshWindows();
    }
    readonly HashSet<string> unlocking=new();
    readonly Dictionary<string,string> unlockErrors=new();
    internal event Action? UnlockChanged;
    internal event Action<string,bool>? UnlockFinished;
    internal bool Unlocking(string request)=>unlocking.Contains(request);
    internal string UnlockError(string request)=>unlockErrors.GetValueOrDefault(request,"");
    public async Task UnlockAutoCadRecovery(string? windowId=null,string? requestId=null,string? targetToken=null){
        string key=requestId??"";
        if(!unlocking.Add(key))return;
        var args=new List<string>();
        if(!string.IsNullOrEmpty(windowId))args.AddRange(["--window-id",windowId]);
        if(!string.IsNullOrEmpty(requestId))args.AddRange(["--request-id",requestId]);
        if(!string.IsNullOrEmpty(targetToken))args.AddRange(["--target-token",targetToken]);
        unlockErrors.Remove(key);
        try{
            UnlockChanged?.Invoke();Changed?.Invoke();
            await WindowAction("unlock-autocad-recovery",args.ToArray());
        }catch(Exception ex){unlockErrors[key]=ex.Message;}
        finally{
            unlocking.Remove(key);
            UnlockFinished?.Invoke(key,!unlockErrors.ContainsKey(key));
            UnlockChanged?.Invoke();Changed?.Invoke();
        }
    }
    public async Task ConfigureClients(string[] clients){
        if(clients.Length==0)throw new InvalidOperationException("請至少選擇一個 AI 平台。");
        await activationGate.WaitAsync(stop.Token);
        try{
            var installed=InstalledRows.Select(row=>ExperienceState.Text(row,"id")).ToArray();
            await Task.Run(async()=>{
                string[] components=UpdateController.Components(Root).Concat(installed)
                    .Where(ExperienceState.Names.ContainsKey).Distinct().ToArray();
                if(components.Length==0)throw new InvalidOperationException("請先安裝一個 MCP 元件。");
                await new ToolkitService(Root){Token=stop.Token}.Engine("configure_plugin",components,clients:clients);
            });
        }finally{activationGate.Release();}
    }
    public bool Connected=>Rows.Any(r=>ExperienceState.Text(r,"code")=="READY");
    public async Task<string> OpenCad(string kind,string? product=null) {
        var args=product==null?new[]{"--kind",kind}:new[]{"--kind",kind,"--product",product};
        var value=await Run("open-cad",args);await RefreshWindows();return ExperienceState.Text(value,"message");
    }
    string? Python() {
        if(runtime!=null&&File.Exists(runtime))return runtime;
        var state=ExperienceState.Read(Root);
        var targets=new List<string>();
        if(state.TryGetProperty("active",out var active))targets.AddRange(active.EnumerateObject().Select(p=>p.Value.GetString()!));
        if(state.TryGetProperty("prepared",out var prepared))targets.AddRange(prepared.EnumerateObject().Select(p=>p.Value.GetString()!));
        if(state.TryGetProperty("candidate",out var candidate)&&candidate.ValueKind==JsonValueKind.Object)targets.Add(ExperienceState.Text(candidate,"path"));
        foreach(var target in targets){string file=Path.Combine(target,"payload/runtime/python.exe");if(File.Exists(file))return file;}
        var downloads=Path.Combine(Root,"downloads");
        if(Directory.Exists(downloads))foreach(var dir in Directory.EnumerateDirectories(downloads).OrderByDescending(Directory.GetLastWriteTimeUtc)){string file=Path.Combine(dir,"payload/runtime/python.exe");if(File.Exists(file))return file;}
        return null;
    }
    public async Task<JsonElement> Run(string action,params string[] arguments) {
        if(commandRunner!=null)return await commandRunner(action,arguments);
        if(action is "windows" or "snapshot" or "history" or "status"){
            var worker=action=="status"?statusWorkers[arguments[0]]:windowWorker;
            return await worker.Run(action,arguments,stop.Token);
        }
        string python=Python()??throw new InvalidOperationException("請先完成 MCP 元件安裝，程式會自動準備所需環境。");
        var start=new ProcessStartInfo(python){UseShellExecute=false,CreateNoWindow=true,RedirectStandardOutput=true,RedirectStandardError=true,StandardOutputEncoding=System.Text.Encoding.UTF8,StandardErrorEncoding=System.Text.Encoding.UTF8};
        foreach(var arg in new[]{"-X","utf8",Path.Combine(helpers,"runtime.py"),action,"--root",Root,"--manifest",manifest}.Concat(arguments))start.ArgumentList.Add(arg);
        using var process=Process.Start(start)!;var output=process.StandardOutput.ReadToEndAsync();var errors=process.StandardError.ReadToEndAsync();
        using var timeout=CancellationTokenSource.CreateLinkedTokenSource(stop.Token);timeout.CancelAfter(TimeSpan.FromSeconds(32));
        try{await process.WaitForExitAsync(timeout.Token);}catch(OperationCanceledException){try{process.Kill(true);}catch(InvalidOperationException){}throw new TimeoutException("連線檢查逾時，稍後會自動重試。");}
        string text=await output;string error=await errors;
        if(process.ExitCode!=0){string message="無法完成這次要求，請重新檢查或到「MCP 管理」修復元件。";try{using var failure=JsonDocument.Parse(text);if(failure.RootElement.TryGetProperty("error",out var value)&&value.ValueKind==JsonValueKind.String)message=value.GetString()!;}catch(JsonException){}throw new InvalidOperationException(message);}
        return JsonDocument.Parse(text).RootElement.Clone();
    }
    public Task Recheck(string? kind=null)=>Task.WhenAll(monitors.Keys.Where(id=>kind==null||id==kind).Select(id=>QueueManual(id,monitors[id])));
    Task QueueManual(string kind,MonitorSlot slot){
        if(stop.IsCancellationRequested)return Task.CompletedTask;
        if(slot.Manual is {IsCompleted:false})return slot.Manual;
        var previous=slot.Running;
        var request=slot.Manual=RunManual(kind,slot,previous);
        Message=(previous is {IsCompleted:false}?"已排入重新檢查 ":"正在重新檢查 ")+ExperienceState.Names[kind]+"…";
        Changed?.Invoke();
        return request;
    }
    async Task RunManual(string kind,MonitorSlot slot,Task? previous){
        await Task.Yield();
        try{
            if(previous!=null)await previous;
            if(stop.IsCancellationRequested)return;
            activationAttempts.Remove(kind);
            await RefreshWindows();
            if(!stop.IsCancellationRequested)await Check(kind,slot,true);
        }finally{
            slot.Manual=null;
            if(!stop.IsCancellationRequested)Changed?.Invoke();
        }
    }
    public Task Refresh(){
        var statuses=RefreshStatuses(true);
        if(!statuses.IsCompleted&&!IsManualCheck){
            Message="正在檢查 MCP 連線…";
            Changed?.Invoke();
        }
        return Task.WhenAll(statuses,RefreshHistory());
    }
    public Task RefreshDue(){
        bool expired=false;
        foreach(var slot in monitors.Values){
            if(slot.Expires==DateTime.MinValue||Now<slot.Expires)continue;
            slot.Expires=DateTime.MinValue;expired=true;
        }
        if(expired&&!stop.IsCancellationRequested)Changed?.Invoke();
        return RefreshStatuses(false);
    }
    Task RefreshStatuses(bool force){
        if(stop.IsCancellationRequested)return Task.CompletedTask;
        foreach(var (kind,slot) in monitors){
            if(slot.Manual is {IsCompleted:false}||slot.Running is {IsCompleted:false})continue;
            if(force||Now>=slot.Due)slot.Running=Check(kind,slot,false);
        }
        return Task.WhenAll(monitors.Values.Select(slot=>slot.Running??Task.CompletedTask));
    }
    async Task Check(string kind,MonitorSlot slot,bool manual){
        int revision=slot.Revision;
        string mode=manual?"manual":"background";
        try{
            var row=await Run("status",kind,mode);
            if(stop.IsCancellationRequested||revision!=slot.Revision)return;
            if(ExperienceState.Text(row,"id")!=kind||ExperienceState.Text(row,"code").Length==0)
                throw new InvalidDataException("診斷結果不完整，請重新檢查。");
            if(manual)slot.Failures=0;
            SaveRow(kind,row,slot);
            if(ExperienceState.Flag(row,"pending")&&ExperienceState.Text(row,"code")=="NOT_ENABLED"&&(manual||kind!="autocad")){
                await activationGate.WaitAsync(stop.Token);
                try{
                    if(revision!=slot.Revision)return;
                    if(!activationAttempts.TryGetValue(kind,out var last)||(Now-last).TotalMinutes>=1){
                        activationAttempts[kind]=Now;
                        var service=new ToolkitService(Root){Token=stop.Token};
                        await service.Engine("activate",[kind]);
                        var activated=await Run("status",kind,mode);
                        if(!stop.IsCancellationRequested&&revision==slot.Revision)SaveRow(kind,activated,slot);
                        Message=ExperienceState.Names[kind]+" 已啟用，請在 AI 平台開啟新對話。";
                    }
                }catch(Exception) when(!stop.IsCancellationRequested){
                    Message=ExperienceState.Names[kind]+" 等待完成連線，可從 MCP 管理頁修復。";
                }finally{activationGate.Release();}
            }else if(manual||!IsManualCheck){
                Message=(manual?"已完成重新檢查 "+ExperienceState.Names[kind]:"背景監控中")+" · "+Now.ToLocalTime().ToString("HH:mm:ss");
            }
        }catch(Exception ex) when(!stop.IsCancellationRequested){
            if(revision!=slot.Revision)return;
            slot.Error=ex.Message;slot.CheckedAt=Now;Schedule(slot,"CHECK_FAILED");
            if(manual||!IsManualCheck)Message=ExperienceState.Names[kind]+" 檢查未完成："+ex.Message;
        }catch(OperationCanceledException) when(stop.IsCancellationRequested){
        }finally{
            if(!stop.IsCancellationRequested)Changed?.Invoke();
        }
    }
    void SaveRow(string kind,JsonElement row,MonitorSlot slot){
        var current=Snapshot.GetProperty("rows").EnumerateArray().ToDictionary(r=>ExperienceState.Text(r,"id"));
        current[kind]=row;
        Snapshot=JsonSerializer.SerializeToElement(new{rows=monitors.Keys.Where(current.ContainsKey).Select(id=>current[id]),history=History.ToArray()});
        slot.CheckedAt=Now;slot.Error=null;Schedule(slot,ExperienceState.Text(row,"code"));Changed?.Invoke();
    }
    void Schedule(MonitorSlot slot,string code){
        int seconds;
        switch(code){
            case "READY":
                slot.Failures=0;seconds=30;break;
            case "BRIDGE_OBSERVED":
                slot.Failures=0;seconds=10;break;
            case "NOT_INSTALLED":case "CAD_NOT_RUNNING":case "BACKGROUND_ONLY":
                slot.Failures=0;seconds=60;break;
            default:
                slot.Failures=Math.Min(slot.Failures+1,5);
                seconds=Math.Min(120,10*(1<<(slot.Failures-1)));break;
        }
        slot.Due=Now.AddSeconds(seconds);
        slot.Expires=slot.Due.AddSeconds(12);
    }
    Task? historyRefresh;
    public async Task RefreshHistory(bool afterClear=false){
        if(historyRefresh is {IsCompleted:false}){
            await historyRefresh;
            if(!afterClear)return;
        }
        await (historyRefresh=ReadHistory());
    }
    async Task ReadHistory(){
        if(stop.IsCancellationRequested)return;
        try{
            var history=await Run("history");
            if(stop.IsCancellationRequested||history.ValueKind!=JsonValueKind.Array)return;
            if(Snapshot.TryGetProperty("history",out var old)&&old.GetRawText()==history.GetRawText())return;
            Snapshot=JsonSerializer.SerializeToElement(new{rows=Snapshot.GetProperty("rows"),history});
            Changed?.Invoke();
        }catch(Exception){/* Keep the last readable history independent of health. */}
    }
    public void Dispose(){
        timer.Stop();windowsTimer.Stop();Updates.Dispose();stop.Cancel();
        foreach(var worker in statusWorkers.Values)worker.Dispose();
        windowWorker.Dispose();stop.Dispose();
    }
}
