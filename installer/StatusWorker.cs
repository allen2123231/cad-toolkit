using System.Diagnostics;
using System.IO;
using System.Text;
using System.Text.Json;

namespace CadToolkit;

// Only read-only monitoring uses this transport. User actions keep their
// existing one-shot channel, so no interrupted action can be replayed.
public sealed class StatusWorker : IDisposable
{
    readonly Func<ProcessStartInfo> start;
    readonly SemaphoreSlim gate=new(1,1);
    readonly CancellationTokenSource lifetime=new();
    readonly TimeSpan timeout;
    Process? process;
    long sequence;
    public int Starts {get;private set;}
    public StatusWorker(Func<ProcessStartInfo> start,TimeSpan? timeout=null){this.start=start;this.timeout=timeout??TimeSpan.FromSeconds(32);}
    public async Task<JsonElement> Run(string action,string[] arguments,CancellationToken token){
        using var deadline=CancellationTokenSource.CreateLinkedTokenSource(token,lifetime.Token);
        deadline.CancelAfter(timeout);
        await gate.WaitAsync(deadline.Token).ConfigureAwait(false);
        try{
            deadline.Token.ThrowIfCancellationRequested();
            if(process==null||process.HasExited){
                Stop();var info=start();info.UseShellExecute=false;info.CreateNoWindow=true;
                info.RedirectStandardInput=true;info.RedirectStandardOutput=true;info.RedirectStandardError=true;
                info.StandardInputEncoding=new UTF8Encoding(false);info.StandardOutputEncoding=Encoding.UTF8;
                process=Process.Start(info)??throw new IOException("無法啟動狀態檢查程序。");Starts++;
                process.ErrorDataReceived+=(_,_)=>{};process.BeginErrorReadLine();
            }
            long id=++sequence;
            await process.StandardInput.WriteLineAsync(JsonSerializer.Serialize(new{id,@params=new{action,arguments}}).AsMemory(),deadline.Token).ConfigureAwait(false);
            await process.StandardInput.FlushAsync(deadline.Token).ConfigureAwait(false);
            string line=await process.StandardOutput.ReadLineAsync(deadline.Token).ConfigureAwait(false)??throw new IOException("狀態檢查程序已中斷。");
            using var reply=JsonDocument.Parse(line);var value=reply.RootElement;
            if(value.GetProperty("id").GetInt64()!=id)throw new InvalidDataException("狀態回應身分不符。");
            if(value.TryGetProperty("error",out var error))throw new IOException(error.GetString());
            return value.GetProperty("result").Clone();
        }catch(OperationCanceledException) when(!token.IsCancellationRequested&&!lifetime.IsCancellationRequested){Stop();throw new TimeoutException("狀態檢查逾時，下次檢查將重建程序。");}
        catch{Stop();throw;}
        finally{gate.Release();}
    }
    void Stop(){var old=process;process=null;if(old==null)return;try{if(!old.HasExited)old.Kill(true);}catch(InvalidOperationException){}finally{old.Dispose();}}
    public void Dispose(){lifetime.Cancel();if(gate.Wait(0)){try{Stop();}finally{gate.Release();}}}
}
