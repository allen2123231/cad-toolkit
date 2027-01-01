using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Net.Http;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
namespace CadToolkit;
public sealed class ToolkitService
{
    public string Root { get; }
    string root => Root;
    readonly HttpClient http;
    readonly JsonElement release;
    JsonElement? update;
    public string Version => release.GetProperty("version").GetString()!;
    public JsonElement? Update => update;
    public UpdatePolicy Policy {get;}
    public Action<string> Log = _ => {};
    public Action<string> Report = _ => {};
    public Action<double?> Progress = _ => {};
    public Action<JsonElement> Event = _ => {};
    public CancellationToken Token { get; set; }
    public TimeSpan DownloadIdleTimeout {get;set;}=TimeSpan.FromSeconds(45);
    readonly string cancelId = Guid.NewGuid().ToString("N");
    public string CancelFile => Path.Combine(root, "cancel-" + cancelId + ".request");
    public ToolkitService(string root, HttpClient? client = null, UpdatePolicy? policy = null) {
        Root = root;
        Policy=policy??UpdatePolicy.Embedded();Policy.Validate();
        http = client ?? new HttpClient { Timeout = TimeSpan.FromMinutes(20) };
        using var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("CadToolkitSetup.release.json")!;
        release = JsonDocument.Parse(stream).RootElement.Clone();
        http.DefaultRequestHeaders.UserAgent.ParseAdd("McpToolkit/"+Version);
    }
    public void RequestStop() { Directory.CreateDirectory(root); File.WriteAllText(CancelFile, "stop"); }
    public async Task Download(string url, string file, string expected)
    {
        if (!Policy.AllowsAsset(url))
            throw new InvalidDataException("下載網址不是 MCP Toolkit 發布來源。");
        Directory.CreateDirectory(Path.GetDirectoryName(file)!);
        var temp = file + "." + Guid.NewGuid().ToString("N") + ".part";
        try
        {
            Progress(null);Report("正在連線下載…");await Task.Yield();
            using var idle=CancellationTokenSource.CreateLinkedTokenSource(Token);idle.CancelAfter(DownloadIdleTimeout);
            using var response = await http.GetAsync(url, HttpCompletionOption.ResponseHeadersRead, idle.Token); response.EnsureSuccessStatusCode();
            var total = response.Content.Headers.ContentLength;
            var feedback=Stopwatch.StartNew();
            using (var input = await response.Content.ReadAsStreamAsync())
            using (var target = File.Create(temp))
            {
                byte[] buffer = new byte[1024 * 1024]; long count = 0; int n;
                while (true)
                {
                    idle.CancelAfter(DownloadIdleTimeout);n=await input.ReadAsync(buffer,idle.Token);idle.CancelAfter(Timeout.InfiniteTimeSpan);if(n==0)break;
                    await target.WriteAsync(buffer.AsMemory(0, n), Token); count += n;
                    if(feedback.ElapsedMilliseconds>=500){
                        Progress(total.HasValue ? 100.0 * count / total.Value : null);
                        Report($"下載中：{count / 1048576} MB" + (total.HasValue ? $" / {total / 1048576} MB" : ""));feedback.Restart();
                    }
                }
            }
            Progress(null);Report("正在驗證下載檔案…");await Task.Yield();
            var actual = await Hash(temp);
            if (!actual.Equals(expected, StringComparison.OrdinalIgnoreCase)) throw new UpdateIntegrityException("DOWNLOAD_HASH_MISMATCH","下載檔案的 SHA-256 不符，已拒絕檔案。");
            File.Move(temp, file, true);
            Progress(100);Report("下載及驗證完成");
        }
        catch(OperationCanceledException) when(!Token.IsCancellationRequested){throw new IOException("下載長時間未收到資料，請確認網路後重試；原版本與設定仍保留。");}
        finally { if (File.Exists(temp)) File.Delete(temp); }
    }
    static async Task<string> Hash(string file)
    {
        using var stream = new FileStream(file,FileMode.Open,FileAccess.Read,FileShare.Read,1024*1024,FileOptions.Asynchronous|FileOptions.SequentialScan);
        return Convert.ToHexString(await SHA256.HashDataAsync(stream)).ToLowerInvariant();
    }

    static bool RealDirectory(DirectoryInfo directory) =>
        directory.Exists && (directory.Attributes & FileAttributes.ReparsePoint) == 0;

    // The extracted payload is what the installer and desktop consume. Keep
    // it for offline repair and only retire the redundant ZIP beside it.
    public static long TrimExtractedDownloadArchives(string root)
    {
        var downloads = new DirectoryInfo(Path.Combine(root, "downloads"));
        if (!RealDirectory(new DirectoryInfo(root)) || !RealDirectory(downloads)) return 0;
        long bytes = 0;
        foreach (var cache in downloads.EnumerateDirectories())
        {
            try
            {
                if (!RealDirectory(cache)) continue;
                var payload = new DirectoryInfo(Path.Combine(cache.FullName, "payload"));
                if (!RealDirectory(payload)) continue;
                var marker = new FileInfo(Path.Combine(payload.FullName, "extraction.complete"));
                var archive = new FileInfo(Path.Combine(cache.FullName, "payload.zip"));
                if (!marker.Exists || !archive.Exists || (marker.Attributes & FileAttributes.ReparsePoint) != 0
                    || (archive.Attributes & FileAttributes.ReparsePoint) != 0) continue;
                string hash = File.ReadAllText(marker.FullName).Trim();
                if (!Regex.IsMatch(hash, @"\A[0-9a-fA-F]{64}\z")
                    || !Regex.IsMatch(cache.Name, @"\A\d+\.\d+\.\d+(?:-[A-Za-z0-9.]+)?-[0-9a-fA-F]{12}\z")
                    || !cache.Name.EndsWith("-" + hash[..12], StringComparison.OrdinalIgnoreCase)
                    || !File.Exists(Path.Combine(payload.FullName, "bundle.json"))
                    || !File.Exists(Path.Combine(payload.FullName, "runtime", "python.exe"))) continue;
                long length = archive.Length;
                archive.Delete();
                bytes += length;
            }
            catch (IOException) { } // An archive still in use can be checked on the next install.
            catch (UnauthorizedAccessException) { }
        }
        return bytes;
    }

    public async Task<string> Payload()
    {
        string version = release.GetProperty("version").GetString()!;
        var spec = release.GetProperty("payload"); string hash = spec.GetProperty("sha256").GetString()!;
        var baseDir = Path.Combine(root, "downloads", version + "-" + hash[..12]);
        var destination = Path.Combine(baseDir, "payload");
        foreach (string directory in new[] { Path.Combine(root, "downloads"), baseDir, destination })
        {
            var info = new DirectoryInfo(directory);
            if (info.Exists && !RealDirectory(info)) throw new IOException("下載快取資料夾不能是連結。");
        }
        string completion = Path.Combine(destination, "extraction.complete");
        bool ValidExtraction()
        {
            try { return string.Equals(File.ReadAllText(completion).Trim(), hash, StringComparison.OrdinalIgnoreCase); }
            catch (IOException) { return false; }
        }
        if (ValidExtraction())
        {
            TrimDownloadArchives();
            return destination;
        }
        Directory.CreateDirectory(baseDir);
        var archive = Path.Combine(baseDir, "payload.zip");
        var adjacent = Path.Combine(AppContext.BaseDirectory, "cad-toolkit-payload.zip");
        if (!File.Exists(archive) || !string.Equals(await Hash(archive), hash, StringComparison.OrdinalIgnoreCase))
        {
            if (File.Exists(adjacent) && string.Equals(await Hash(adjacent), hash, StringComparison.OrdinalIgnoreCase)) {
                Progress(null);Report("正在複製已驗證的安裝套件…");
                await Task.Run(()=>File.Copy(adjacent,archive,true),Token);
            }
            else { Log("下載固定版本安裝套件（含 Python 與 CAD 元件）…"); await Download(spec.GetProperty("url").GetString()!, archive, hash); }
        }
        Progress(null);Report("正在解壓縮安裝環境…");
        var staging = destination + "." + Guid.NewGuid().ToString("N");
        try { await Task.Run(() =>
        {
            Directory.CreateDirectory(staging);
            using var zip = ZipFile.OpenRead(archive);
            foreach (var entry in zip.Entries)
            {
                string path = Path.GetFullPath(Path.Combine(staging, entry.FullName));
                if (!path.StartsWith(staging + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase)) throw new InvalidDataException("不安全的壓縮路徑");
                if (string.IsNullOrEmpty(entry.Name)) { Directory.CreateDirectory(path); continue; }
                Directory.CreateDirectory(Path.GetDirectoryName(path)!); Token.ThrowIfCancellationRequested(); entry.ExtractToFile(path, true);
            }
            File.WriteAllText(Path.Combine(staging, "extraction.complete"), hash);
            if (ValidExtraction()) return;
            if (Directory.Exists(destination)) Directory.Delete(destination, true);
            Directory.Move(staging, destination);
        }); }
        catch (IOException) when (ValidExtraction()) { } // Another install already published this payload.
        finally { if (Directory.Exists(staging) && Path.GetFullPath(staging).StartsWith(Path.GetFullPath(baseDir) + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase)) Directory.Delete(staging, true); }
        TrimDownloadArchives();
        return destination;
    }

    void TrimDownloadArchives()
    {
        try
        {
            long bytes = TrimExtractedDownloadArchives(root);
            if (bytes > 0) Log($"已清除重複下載封包，回收 {bytes / 1048576.0:F1} MB。");
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
    }

    public async Task<List<JsonElement>> Engine(string action, string[] components, bool active = false, string? rhinoExe = null, string[]? clients = null)
    {
        string selected = string.Join(",", components);
        var events = new List<JsonElement>();
        if (selected.Length == 0) throw new InvalidOperationException("請至少選擇一套 CAD。");
        string payload = action is "uninstall" or "remove_component" or "configure_plugin"?InstalledPayload():await Payload();
        var start = new ProcessStartInfo(Path.Combine(payload, "runtime", "python.exe")) {
            UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true, RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8 };
        if(ExperienceState.Codex() is string codex)start.Environment["MCP_TOOLKIT_CODEX"]=codex;
        start.Environment["MCP_TOOLKIT_SETUP_EXE"]=Environment.ProcessPath!;
        string engine=Path.Combine(payload,"engine","manager.py");
        if(action is "uninstall" or "remove_component" or "configure_plugin"){
            string folder=Path.Combine(root,"desktop",Version,"uninstall-engine");Directory.CreateDirectory(folder);
            var assembly=Assembly.GetExecutingAssembly();
            foreach(string name in assembly.GetManifestResourceNames().Where(n=>n.StartsWith("CadToolkitSetup.engine."))){using var input=assembly.GetManifestResourceStream(name)!;using var output=File.Create(Path.Combine(folder,name[23..]));input.CopyTo(output);}
            engine=Path.Combine(folder,"manager.py");start.Environment["PYTHONPATH"]=Path.Combine(payload,"engine","vendor");
        }
        foreach(var arg in new[] { "-X", "utf8", engine, action,
                                  "--root", root, "--components", selected }) start.ArgumentList.Add(arg);
        if (action is "install" or "setup" or "update")
        {
            start.ArgumentList.Add("--payload"); start.ArgumentList.Add(payload);
            start.ArgumentList.Add("--setup"); start.ArgumentList.Add(Environment.ProcessPath!);
            if(action == "install")start.ArgumentList.Add("--defer-plugin");
        }
        if (clients != null) {
            start.ArgumentList.Add("--clients");
            start.ArgumentList.Add(string.Join(",", clients));
        }
        if (active) start.ArgumentList.Add("--active");
        if (!string.IsNullOrEmpty(rhinoExe)) { start.ArgumentList.Add("--rhino-exe"); start.ArgumentList.Add(rhinoExe); }
        start.ArgumentList.Add("--cancel-file"); start.ArgumentList.Add(CancelFile);
        if (File.Exists(CancelFile)) File.Delete(CancelFile);
        Token.ThrowIfCancellationRequested();
        Progress(null);Report(action=="configure_plugin"?"正在套用 AI 平台設定…":action=="update"?"正在備份設定並更新 MCP 元件…":"正在準備 MCP 元件…");
        Log("開始：" + action);
        using var process = Process.Start(start)!;
        var stderr = process.StandardError.ReadToEndAsync();
        while (await process.StandardOutput.ReadLineAsync() is string line)
        {
            try {
                using var doc = JsonDocument.Parse(line); var item = doc.RootElement;
                events.Add(item.Clone()); Event(item.Clone());
                Log(item.ToString());
                Report(item.TryGetProperty("next_action", out var actionText) && actionText.ValueKind == JsonValueKind.String
                    ? actionText.GetString()! : item.GetProperty("message").GetString() ?? "");
                if(item.TryGetProperty("progress", out var progress) && progress.ValueKind == JsonValueKind.Number)
                    Progress(progress.GetDouble());
            }
            catch (JsonException) { Log(line); }
        }
        await process.WaitForExitAsync(); var error = await stderr;
        if (error.Length > 0) Log(error);
        if (process.ExitCode != 0) {
            if(Token.IsCancellationRequested) throw new OperationCanceledException();
            var failure = events.LastOrDefault(e => e.TryGetProperty("error", out var v) && v.ValueKind == JsonValueKind.True);
            throw new InvalidOperationException(failure.ValueKind == JsonValueKind.Undefined ? "作業未通過，請展開詳細資料。" : failure.GetProperty("message").GetString());
        }
        return events;
    }
    public static int CompareVersions(string left, string right)
    {
        var a = left.TrimStart('v').Split('-', 2); var b = right.TrimStart('v').Split('-', 2);
        int core = System.Version.Parse(a[0]).CompareTo(System.Version.Parse(b[0])); if (core != 0) return core;
        if (a.Length != b.Length) return a.Length == 1 ? 1 : -1;
        if (a.Length == 1) return 0;
        var ap = a[1].Split('.'); var bp = b[1].Split('.');
        for (int i = 0; i < Math.Min(ap.Length, bp.Length); i++)
        {
            bool an = int.TryParse(ap[i], out int av), bn = int.TryParse(bp[i], out int bv);
            int c = an && bn ? av.CompareTo(bv) : an != bn ? (an ? -1 : 1) : string.CompareOrdinal(ap[i], bp[i]);
            if (c != 0) return c;
        }
        return ap.Length.CompareTo(bp.Length);
    }
    string InstalledPayload(){
        var state=ExperienceState.Read(root);var paths=new List<string>();
        if(state.TryGetProperty("active",out var active))paths.AddRange(active.EnumerateObject().Select(p=>p.Value.GetString()!));
        if(state.TryGetProperty("prepared",out var prepared))paths.AddRange(prepared.EnumerateObject().Select(p=>p.Value.GetString()!));
        if(state.TryGetProperty("candidate",out var candidate)&&candidate.ValueKind==JsonValueKind.Object)paths.Add(ExperienceState.Text(candidate,"path"));
        return paths.Select(p=>Path.Combine(p,"payload")).FirstOrDefault(p=>File.Exists(Path.Combine(p,"runtime/python.exe")))??throw new InvalidOperationException("找不到已安裝環境，請使用同版本安裝程式修復後再解除安裝。");
    }
    public Task CheckUpdate(bool? includeBeta=null)=>CheckUpdate((includeBeta??Version.Contains('-'))?"beta":"stable");
    public async Task CheckUpdate(string channel)
    {
        update=null;
        string current = release.GetProperty("version").GetString()!;
        using var data = JsonDocument.Parse(await http.GetStringAsync(Policy.ReleasesUrl, Token));
        var candidates = data.RootElement.EnumerateArray().Where(r => !r.GetProperty("draft").GetBoolean()
            && (channel!="stable" || !r.GetProperty("prerelease").GetBoolean())).ToList();
        candidates = candidates.Where(r => Regex.IsMatch(r.GetProperty("tag_name").GetString()!, @"^v\d+\.\d+\.\d+(-[A-Za-z0-9.]+)?$")).ToList();
        candidates=candidates.Where(r=>UpdatePolicy.Includes(channel,r.GetProperty("tag_name").GetString()![1..])).ToList();
        candidates.Sort((a, b) => CompareVersions(b.GetProperty("tag_name").GetString()!, a.GetProperty("tag_name").GetString()!));
        if (candidates.Count == 0 || CompareVersions(candidates[0].GetProperty("tag_name").GetString()!, current) <= 0)
        { update = null; Log("目前已是此通道最新版本。"); return; }
        var latest = candidates[0];
        var asset = latest.GetProperty("assets").EnumerateArray().FirstOrDefault(a => a.GetProperty("name").GetString() == "release-manifest.json");
        if (asset.ValueKind == JsonValueKind.Undefined) throw new UpdateIntegrityException("MANIFEST_MISSING","公開版本缺少更新清單。可查看發布頁的手動升級說明。");
        string manifestUrl = asset.GetProperty("browser_download_url").GetString()!;
        string selectedVersion=latest.GetProperty("tag_name").GetString()![1..];
        if (!Policy.AllowsAsset(manifestUrl,selectedVersion)) throw new InvalidDataException("發布來源不符");
        var signatureAsset=latest.GetProperty("assets").EnumerateArray().FirstOrDefault(a=>a.GetProperty("name").GetString()=="release-manifest.sig");
        if(signatureAsset.ValueKind==JsonValueKind.Undefined)throw new UpdateIntegrityException("MANIFEST_SIGNATURE_MISSING","公開版本缺少更新清單簽章。可查看發布頁的手動升級說明。");
        string signatureUrl=signatureAsset.GetProperty("browser_download_url").GetString()!;
        if(!Policy.AllowsAsset(signatureUrl,selectedVersion))throw new InvalidDataException("簽章來源不符。");
        byte[] manifestBytes=await http.GetByteArrayAsync(manifestUrl,Token);
        byte[] signatureBytes=await http.GetByteArrayAsync(signatureUrl,Token);
        try{Policy.VerifyManifest(manifestBytes,signatureBytes);}
        catch(InvalidDataException){
            throw new UpdateIntegrityException("MANIFEST_SIGNATURE_INVALID","更新清單的簽章或公鑰不受信任，已停止檢查。");
        }
        using var descriptor = JsonDocument.Parse(manifestBytes);
        if ("v" + descriptor.RootElement.GetProperty("version").GetString() != latest.GetProperty("tag_name").GetString()) throw new InvalidDataException("版本清單不一致");
        if(descriptor.RootElement.GetProperty("channel").GetString()!=UpdatePolicy.ChannelFor(selectedVersion))throw new InvalidDataException("版本頻道不一致。");
        var value=System.Text.Json.Nodes.JsonNode.Parse(descriptor.RootElement.GetRawText())!.AsObject();
        foreach(string kind in new[]{"setup","payload"}){
            var spec=descriptor.RootElement.GetProperty(kind);
            if(!Regex.IsMatch(spec.GetProperty("sha256").GetString()??"","^[a-fA-F0-9]{64}$")||!Policy.AllowsAsset(spec.GetProperty("url").GetString()!,selectedVersion))throw new InvalidDataException("新版安裝清單不完整或來源不符。");
        }
        value["notes"]=latest.TryGetProperty("body",out var notes)?notes.GetString():"";
        value["release_url"]=latest.GetProperty("html_url").GetString();value["beta"]=latest.GetProperty("prerelease").GetBoolean();
        update=JsonSerializer.SerializeToElement(value);
        Log("新版可用：" + update.Value.GetProperty("version").GetString() + "。按「一鍵更新」下載並安裝；現有版本會保留。\n" + latest.GetProperty("html_url").GetString());
    }

}
