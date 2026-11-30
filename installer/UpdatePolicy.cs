using System.IO;
using System.Reflection;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace CadToolkit;

// Trust is compiled into the installer, never loaded from writable user state.
public sealed class UpdatePolicy
{
    public string Repository {get;set;}="allen2123231/cad-toolkit";
    public string[] AssetRepositories {get;set;}=["allen2123231/cad-toolkit"];
    public Dictionary<string,string> ManifestKeys {get;set;}=new();
    public bool RequireAuthenticode {get;set;}=true;
    public string ReleasesUrl=>$"https://api.github.com/repos/{Repository}/releases?per_page=30";
    public string ReleasePage=>$"https://github.com/{Repository}/releases";
    public static UpdatePolicy Embedded(){
        using var stream=Assembly.GetExecutingAssembly().GetManifestResourceStream("CadToolkitSetup.update-policy.json")!;
        return JsonSerializer.Deserialize<UpdatePolicy>(stream)??throw new InvalidDataException("缺少更新信任設定。");
    }
    public void Validate(){
        if(!ValidRepository(Repository)||AssetRepositories.Length==0||AssetRepositories.Any(r=>!ValidRepository(r)))throw new InvalidDataException("更新來源設定不符。");
    }
    static bool ValidRepository(string value)=>Regex.IsMatch(value,@"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")&&!value.Split('/').Any(s=>s is "." or "..");
    public bool AllowsAsset(string url,string? version=null){
        if(!Uri.TryCreate(url,UriKind.Absolute,out var uri)||uri.Scheme!="https"||uri.Host!="github.com"||!uri.IsDefaultPort||uri.UserInfo!=""||uri.Query!=""||uri.Fragment!="")return false;
        // Reject escaped separators and traversal before URI normalization.
        if(url.Contains('%')||url.Contains('\\')||url.Contains("/../")||url.Contains("/./"))return false;
        return AssetRepositories.Any(repo=>url.StartsWith($"https://github.com/{repo}/releases/download/"+(version==null?"":"v"+version+"/"),StringComparison.Ordinal));
    }
    public static string ChannelFor(string version){
        if(!version.Contains('-'))return "stable";
        return Regex.IsMatch(version,@"-beta\.\d+$")?"beta":"preview";
    }
    public static bool Includes(string channel,string version)=>channel switch{
        "stable"=>ChannelFor(version)=="stable",
        "beta"=>ChannelFor(version) is "stable" or "beta",
        "preview"=>true,
        _=>throw new InvalidDataException("更新頻道不符。")
    };
    public void VerifyManifest(byte[] manifest,byte[] signature){
        try{
            using var envelope=JsonDocument.Parse(signature);var value=envelope.RootElement;
            if(value.GetProperty("algorithm").GetString()!="ECDSA-P256-SHA256"||!ManifestKeys.TryGetValue(value.GetProperty("key_id").GetString()!,out var pem))throw new InvalidDataException("更新簽章或公鑰不受信任。");
            using var key=ECDsa.Create();key.ImportFromPem(pem);
            if(key.KeySize!=256||!key.VerifyData(manifest,Convert.FromBase64String(value.GetProperty("signature").GetString()!),HashAlgorithmName.SHA256,DSASignatureFormat.IeeeP1363FixedFieldConcatenation))throw new InvalidDataException("更新清單簽章不符。");
        }catch(Exception ex) when(ex is CryptographicException or FormatException or JsonException or KeyNotFoundException or ArgumentException){throw new InvalidDataException("更新清單簽章無效。",ex);}
    }
}
