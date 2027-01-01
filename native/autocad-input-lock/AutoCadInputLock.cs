using System.Diagnostics;
using System.Globalization;
using System.Runtime.InteropServices;
using System.Text.Json;
using Autodesk.AutoCAD.ApplicationServices;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Autodesk.AutoCAD.Runtime;
using Application = Autodesk.AutoCAD.ApplicationServices.Application;

[assembly: CommandClass(typeof(CadToolkit.AutoCAD.AutoCadInputLock))]

namespace CadToolkit.AutoCAD;

public sealed class AutoCadInputLock
{
    sealed record WriteLock(Document Document, string Id, nint Window, string Marker);
    static WriteLock? current;

    [DllImport("user32.dll")] static extern bool EnableWindow(nint hwnd, bool enabled);
    [DllImport("user32.dll")] static extern bool IsWindowEnabled(nint hwnd);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(nint hwnd, out int pid);

    [LispFunction("mcp-toolkit-schedule-drawing-activation")]
    public static object ScheduleDrawingActivation(ResultBuffer arguments)
    {
        if (!ReadArguments(arguments, out string directory, out string id)) return 0;
        try
        {
            var documents = Application.DocumentManager;
            if (documents.MdiActiveDocument is not Document original
                || LiveOpenRequest(directory, id) is not JsonElement request
                || request.GetProperty("params").GetProperty("path").GetString() is not string path
                || !Path.IsPathFullyQualified(path)) return 0;

            string expected = Path.GetFullPath(path);
            Application.Idle += Activate;
            return 1;

            void Activate(object? sender, EventArgs args)
            {
                try
                {
                    if (LiveOpenRequest(directory, id) is null || documents.MdiActiveDocument != original)
                    {
                        Application.Idle -= Activate;
                        return;
                    }
                    if (!documents.IsApplicationContext || !string.IsNullOrEmpty(original.CommandInProgress)
                        || !IsWindowEnabled(Application.MainWindow.Handle)) return;

                    // The Lisp open can return focus to its originating tab.
                    // Wait until the native open has identified the requested file.
                    var receipt = Path.Combine(directory, $"toolkit-opened-{id}.json");
                    if (!File.Exists(receipt)) return;
                    using var evidence = JsonDocument.Parse(File.ReadAllText(receipt));
                    var proof = evidence.RootElement;
                    if (proof.GetProperty("request_id").GetString() != id) return;
                    foreach (Document open in documents)
                    {
                        if (!Path.IsPathFullyQualified(open.Name)
                            || !string.Equals(Path.GetFullPath(open.Name), expected, StringComparison.OrdinalIgnoreCase)
                            || !string.IsNullOrEmpty(open.CommandInProgress)) continue;
                        Application.Idle -= Activate;
                        documents.MdiActiveDocument = open;
                        return;
                    }
                }
                catch (IOException) { } // A concurrent acknowledgement can be temporarily unavailable.
                catch (System.Exception) { Application.Idle -= Activate; }
            }
        }
        catch (System.Exception) { return 0; }
    }

    static JsonElement? LiveOpenRequest(string directory, string id)
    {
        if (File.Exists(Path.Combine(directory, "toolkit-recovery.json"))
            || File.Exists(Path.Combine(directory, $"toolkit-revoked-{id}.json"))
            || ReadPending(directory, id) is not JsonElement request
            || request.GetProperty("command").GetString() != "drawing-open"
            || !request.TryGetProperty("toolkit_open_deadline", out var deadline)
            || DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() / 1000.0 >= deadline.GetDouble())
            return null;
        return request;
    }

    [LispFunction("mcp-toolkit-input-lock-begin")]
    public static object Begin(ResultBuffer arguments)
    {
        if (!ReadArguments(arguments, out string directory, out string id)) return 0;
        try
        {
            if (Application.DocumentManager.MdiActiveDocument is Document document
                && ReadPending(directory, id) is JsonElement request
                && request.GetProperty("command").GetString() is "create-arc" or "entity-erase"
                    or "create-line" or "create-circle" or "create-rectangle")
                return Acquire(document, directory, id) ? 1 : 0;
        }
        catch (System.Exception) { }
        return 0;
    }

    [LispFunction("mcp-toolkit-write-polyline")]
    public static object WritePolyline(ResultBuffer arguments)
    {
        if (!ReadArguments(arguments, out string directory, out string id)) return "";
        try
        {
            if (Application.DocumentManager.MdiActiveDocument is not Document document
                || ReadPending(directory, id) is not JsonElement request
                || request.GetProperty("command").GetString() != "create-polyline") return "";

            var options = request.GetProperty("params");
            string? coordinates = options.GetProperty("points_str").GetString();
            if (string.IsNullOrEmpty(coordinates)) return "";
            var vertices = new List<Point2d>();
            foreach (string pair in coordinates.Split(';', StringSplitOptions.RemoveEmptyEntries))
            {
                int separator = pair.IndexOf(',');
                if (separator < 0
                    || !double.TryParse(pair.AsSpan(0, separator), NumberStyles.Float, CultureInfo.InvariantCulture, out double x)
                    || !double.TryParse(pair.AsSpan(separator + 1), NumberStyles.Float, CultureInfo.InvariantCulture, out double y)
                    || !double.IsFinite(x) || !double.IsFinite(y)) return "";
                vertices.Add(new Point2d(x, y));
            }
            if (vertices.Count < 2) return "";

            var database = document.Database;
            var layer = database.Clayer;
            if (options.TryGetProperty("layer", out var layerValue) && layerValue.GetString() is string name)
            {
                using var lookup = database.TransactionManager.StartOpenCloseTransaction();
                var layers = (LayerTable)lookup.GetObject(database.LayerTableId, OpenMode.ForRead);
                if (!layers.Has(name)) return "";
                layer = layers[name];
            }
            using var polyline = new Polyline(vertices.Count);
            if (options.TryGetProperty("closed", out var flag))
                polyline.Closed = flag.ValueKind == JsonValueKind.True || flag.ToString() == "1";
            for (int index = 0; index < vertices.Count; index++)
                polyline.AddVertexAt(index, vertices[index], 0, 0, 0);

            if (!Acquire(document, directory, id)) return "";
            try
            {
                using var transaction = database.TransactionManager.StartTransaction();
                var space = (BlockTableRecord)transaction.GetObject(database.CurrentSpaceId, OpenMode.ForWrite);
                space.AppendEntity(polyline);
                transaction.AddNewlyCreatedDBObject(polyline, true);
                polyline.LayerId = layer;
                var result = JsonSerializer.Serialize(new { entity_type = "LWPOLYLINE", handle = polyline.Handle.ToString(), vertices = vertices.Count });
                transaction.Commit();
                return result;
            }
            finally { Release(); }
        }
        catch (System.Exception) { return ""; }
    }

    static bool ReadArguments(ResultBuffer arguments, out string directory, out string id)
    {
        var args = arguments?.AsArray();
        directory = args is { Length: 2 } ? args[0].Value as string ?? "" : "";
        id = args is { Length: 2 } ? args[1].Value as string ?? "" : "";
        return Path.IsPathFullyQualified(directory) && Guid.TryParseExact(id, "N", out _);
    }

    static JsonElement? ReadPending(string directory, string id)
    {
        using var pending = JsonDocument.Parse(File.ReadAllText(Path.Combine(directory, "pcad-pending.json")));
        var request = pending.RootElement;
        return request.GetProperty("request_id").GetString() == id
            && request.GetProperty("toolkit_hwnd").GetInt64() == Application.MainWindow.Handle.ToInt64()
            ? request.Clone() : null;
    }

    static bool Acquire(Document document, string directory, string id)
    {
        nint window = Application.MainWindow.Handle;
        if (current is not null || !Owns(window) || !IsWindowEnabled(window)
            || Application.DocumentManager.MdiActiveDocument != document) return false;
        try
        {
            string marker = Path.Combine(directory, "toolkit-input-lock.json");
            current = new(document, id, window, marker);
            document.LispCancelled += LispFinished;
            document.LispEnded += LispFinished;
            Application.DocumentManager.DocumentToBeDeactivated += DocumentDeactivating;
            EnableWindow(window, false);
            if (IsWindowEnabled(window)) { Release(); return false; }

            using var process = Process.GetCurrentProcess();
            string temp = marker + "." + id + ".tmp";
            try
            {
                File.WriteAllText(temp, JsonSerializer.Serialize(new
                {
                    request_id = id, mode = "write", hwnd = window.ToInt64(), pid = Environment.ProcessId,
                    processStart = (process.StartTime.ToUniversalTime() - DateTime.UnixEpoch).TotalSeconds,
                    acquired_at = DateTimeOffset.UtcNow,
                }));
                File.Move(temp, marker, true);
            }
            finally { File.Delete(temp); }
            return true;
        }
        catch (System.Exception)
        {
            Release();
            return false;
        }
    }

    [LispFunction("mcp-toolkit-input-lock-end")]
    public static object End(ResultBuffer arguments)
    {
        var args = arguments?.AsArray();
        if (args is { Length: 1 } && args[0].Value is string id && current?.Id == id) Release();
        return 1;
    }

    static bool Owns(nint window) =>
        GetWindowThreadProcessId(window, out int pid) != 0 && pid == Environment.ProcessId;

    static void LispFinished(object? sender, EventArgs args) => Release();

    static void DocumentDeactivating(object sender, DocumentCollectionEventArgs args)
    {
        if (args.Document == current?.Document) Release();
    }

    static void Release()
    {
        if (current is not WriteLock held) return;
        current = null;
        if (Owns(held.Window) && !IsWindowEnabled(held.Window)) EnableWindow(held.Window, true);
        held.Document.LispCancelled -= LispFinished;
        held.Document.LispEnded -= LispFinished;
        Application.DocumentManager.DocumentToBeDeactivated -= DocumentDeactivating;
        try { File.Delete(held.Marker); }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
    }
}
