using CadToolkit;
using System.Diagnostics;
using System.Text.Json;

class Program
{
    static int checks;
    static void Assert(bool value,string name){checks++;if(!value)throw new Exception(name);}
    static async Task Main(string[] args){
        if(args.Contains("--worker-fixture")||args is ["-X","utf8",_, "worker", ..]){
            while(Console.ReadLine() is string line){
                using var request=JsonDocument.Parse(line);var item=request.RootElement;
                string action=item.GetProperty("params").GetProperty("action").GetString()!;
                if(action=="die")return;
                if(action=="hang")await Task.Delay(60000);
                if(action=="malformed"){Console.WriteLine("invalid");continue;}
                Console.WriteLine(JsonSerializer.Serialize(new{id=item.GetProperty("id").GetInt64(),result=new{pid=Environment.ProcessId,action}}));
            }
            return;
        }
        ProcessStartInfo Start(){var info=new ProcessStartInfo(Environment.ProcessPath!);info.ArgumentList.Add("--worker-fixture");return info;}
        using var worker=new StatusWorker(Start,TimeSpan.FromSeconds(3));
        var first=await worker.Run("ping",[],CancellationToken.None);int pid=first.GetProperty("pid").GetInt32();
        var concurrent=await Task.WhenAll(Enumerable.Range(0,8).Select(_=>worker.Run("ping",[],CancellationToken.None)));
        Assert(concurrent.All(r=>r.GetProperty("pid").GetInt32()==pid)&&worker.Starts==1,"Concurrent checks reuse one process and match responses");
        try{await worker.Run("die",[],CancellationToken.None);throw new Exception("Lost response accepted");}catch(System.IO.IOException){checks++;}
        var replacement=await worker.Run("ping",[],CancellationToken.None);Assert(replacement.GetProperty("pid").GetInt32()!=pid&&worker.Starts==2,"Next check replaces dead worker without replay");
        try{await worker.Run("malformed",[],CancellationToken.None);throw new Exception("Malformed response accepted");}catch(JsonException){checks++;}
        await worker.Run("ping",[],CancellationToken.None);Assert(worker.Starts==3,"Malformed response invalidates process");
        using(var cancel=new CancellationTokenSource(150)){
            try{await worker.Run("hang",[],cancel.Token);throw new Exception("Cancel ignored");}catch(OperationCanceledException){checks++;}
        }
        await worker.Run("ping",[],CancellationToken.None);Assert(worker.Starts==4,"Cancelled response cannot contaminate next check");
        using var timed=new StatusWorker(Start,TimeSpan.FromMilliseconds(500));
        try{await timed.Run("hang",[],CancellationToken.None);throw new Exception("Timeout ignored");}catch(TimeoutException){checks++;}
        await timed.Run("ping",[],CancellationToken.None);Assert(timed.Starts==2,"Timed-out worker replaced on next check");
        // Use this executable in place of Python to exercise RuntimeHost's actual
        // worker routing and compare process IDs across actions.
        var root=System.IO.Path.Combine(System.IO.Path.GetTempPath(),"toolkit-worker-routing-"+Guid.NewGuid().ToString("N"));
        using(var host=new RuntimeHost(root,["--runtime="+Environment.ProcessPath],false)){
            var probes=await Task.WhenAll(new[]{host.Run("windows"),host.Run("history")}
                .Concat(ExperienceState.Names.Keys.Select(kind=>host.Run("status",kind,"background"))));
            var pids=probes.Select(reply=>reply.GetProperty("pid").GetInt32()).ToArray();
            Assert(pids[0]==pids[1]&&pids.Distinct().Count()==1+ExperienceState.Names.Count,
                "RuntimeHost shares windows and history but isolates every CAD status process");
            Assert((await host.Run("windows")).GetProperty("pid").GetInt32()==pids[0],"Window poll reuses the same worker after history");
        }
        using var cadWorker=new StatusWorker(Start,TimeSpan.FromSeconds(2));
        using var windowWorker=new StatusWorker(Start,TimeSpan.FromSeconds(2));
        var originalStatus=await cadWorker.Run("ping",[],CancellationToken.None);
        var originalWindows=await windowWorker.Run("windows",[],CancellationToken.None);
        var history=await windowWorker.Run("history",[],CancellationToken.None);
        Assert(history.GetProperty("pid").GetInt32()==originalWindows.GetProperty("pid").GetInt32()&&windowWorker.Starts==1,
            "Window snapshots and history share one read-only monitor");
        var blockedStatus=cadWorker.Run("hang",[],CancellationToken.None);
        var freshWindows=await windowWorker.Run("windows",[],CancellationToken.None);
        Assert(!blockedStatus.IsCompleted&&freshWindows.GetProperty("pid").GetInt32()==originalWindows.GetProperty("pid").GetInt32(),
            "A blocked CAD status check does not stop or restart the window monitor");
        try{await blockedStatus;throw new Exception("Status timeout ignored");}catch(TimeoutException){checks++;}
        var recoveredStatus=await cadWorker.Run("ping",[],CancellationToken.None);
        Assert(recoveredStatus.GetProperty("pid").GetInt32()!=originalStatus.GetProperty("pid").GetInt32()&&windowWorker.Starts==1,
            "Recovery replaces only the blocked diagnostics process");
        int last=(await worker.Run("ping",[],CancellationToken.None)).GetProperty("pid").GetInt32();worker.Dispose();
        try{using var process=Process.GetProcessById(last);Assert(process.HasExited,"Disposal closes worker");}catch(ArgumentException){checks++;}
        int pythonArg=Array.IndexOf(args,"--python");
        if(pythonArg>=0){
            string directory=System.IO.Path.Combine(System.IO.Path.GetTempPath(),"toolkit-host-"+Guid.NewGuid().ToString("N"));System.IO.Directory.CreateDirectory(directory);
            string? previous=Environment.GetEnvironmentVariable("CODEX_HOME");
            Environment.SetEnvironmentVariable("CODEX_HOME",System.IO.Path.Combine(directory,"private-codex"));
            try{
                using var host=new RuntimeHost(directory,["--runtime="+args[pythonArg+1]],false);
                for(int i=0;i<2;i++){
                    var statuses=await Task.WhenAll(ExperienceState.Names.Keys.Select(kind=>host.Run("status",kind,"background")));
                    Assert(statuses.Select(row=>ExperienceState.Text(row,"id")).SequenceEqual(ExperienceState.Names.Keys)
                        &&statuses.All(row=>ExperienceState.Text(row,"code")=="NOT_INSTALLED"),
                        "Real per-CAD RuntimeHost workers return matching status for an isolated empty installation");
                }
            }finally{Environment.SetEnvironmentVariable("CODEX_HOME",previous);}
        }
        Console.WriteLine(JsonSerializer.Serialize(new{passed=true,checks,scope="Real stdio processes; no CAD, production state or configuration changed"}));
    }
}
