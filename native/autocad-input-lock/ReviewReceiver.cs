using System.Text.Json;
using Autodesk.AutoCAD.ApplicationServices;
using Autodesk.AutoCAD.Runtime;
using Application = Autodesk.AutoCAD.ApplicationServices.Application;

[assembly: ExtensionApplication(typeof(CadToolkit.AutoCAD.ReviewReceiver))]
namespace CadToolkit.AutoCAD;

// Loaded per process, including a frame with no drawing and no LISP dispatcher.
public sealed class ReviewReceiver : IExtensionApplication
{
    readonly string ipc = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "McpToolkit", "ipc");
    [System.Runtime.InteropServices.DllImport("user32.dll")] static extern bool IsWindowEnabled(nint hwnd);
    long next;
    bool running;
    public void Initialize() => Application.Idle += Check;
    public void Terminate() => Application.Idle -= Check;

    void Check(object? sender, EventArgs args)
    {
        if (running || Environment.TickCount64 < next) return;
        next = Environment.TickCount64 + 300;
        running = true;
        try
        {
            long hwnd = Application.MainWindow.Handle.ToInt64();
            string inbox = Path.Combine(ipc, $"review-{hwnd}.json");
            if (!File.Exists(inbox)) return;
            using var json = JsonDocument.Parse(File.ReadAllText(inbox));
            var r = json.RootElement;
            string id = r.GetProperty("request_id").GetString()!;
            if (!Guid.TryParseExact(id, "N", out _) || r.GetProperty("pid").GetInt32() != Environment.ProcessId
                || r.GetProperty("hwnd").GetInt64() != hwnd) return;
            string claim = Path.Combine(ipc, $"review-{id}.claimed");
            File.Move(inbox, claim);
            string status = "REFUSED";
            try
            {
                string path = r.GetProperty("path").GetString()!;
                if (r.GetProperty("deadline").GetDouble() <= DateTimeOffset.UtcNow.ToUnixTimeMilliseconds()/1000.0
                    || !Path.IsPathFullyQualified(path) || !path.EndsWith(".dwg", StringComparison.OrdinalIgnoreCase)
                    || !File.Exists(path) || File.Exists(Path.Combine(ipc,"toolkit-recovery.json"))
                    || File.Exists(Path.Combine(ipc,"pcad-pending.json"))) return;
                var docs = Application.DocumentManager;
                if (!docs.IsApplicationContext || !IsWindowEnabled(Application.MainWindow.Handle)
                    || !string.IsNullOrEmpty(docs.MdiActiveDocument?.CommandInProgress)) return;
                bool Same(Document doc) => Path.IsPathFullyQualified(doc.Name)
                    && string.Equals(Path.GetFullPath(doc.Name), Path.GetFullPath(path), StringComparison.OrdinalIgnoreCase);
                Document? target = null;
                foreach (Document doc in docs)
                    if (Same(doc)) { target = doc; break; }
                if (target != null)
                {
                    // A previous review tab may predate the latest save. Never report it as fresh.
                    if (string.IsNullOrEmpty(target.CommandInProgress)) docs.MdiActiveDocument = target;
                    status = "ALREADY_OPEN_CHECK_FRESHNESS";
                    return;
                }
                status = "UNVERIFIED";
                target = docs.Open(path, true);
                if (target == null || !target.IsReadOnly || !Same(target)) return;
                docs.MdiActiveDocument = target;
                if (docs.MdiActiveDocument == target && Same(target)) status = "OPENED";
            }
            finally
            {
                File.WriteAllText(claim, JsonSerializer.Serialize(new {request_id=id, hwnd, status}));
                File.Move(claim, Path.Combine(ipc, $"review-{id}.result"));
            }
        }
        catch (System.Exception) { /* Missing acknowledgement never authorizes a retry. */ }
        finally { running = false; }
    }
}
