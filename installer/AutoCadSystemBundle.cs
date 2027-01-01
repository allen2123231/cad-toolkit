using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Security.Principal;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Xml;
using System.Xml.Linq;

namespace CadToolkit;

/// <summary>Administrative entry point for the fixed, embedded AutoCAD bridge.</summary>
internal static class AutoCadSystemBundle
{
    const string Product = "{DAF198E8-24CA-49A9-8931-5F292A0A3D31}";
    const string PilotProduct = "{D1023E8C-4E25-554E-A6CA-58A5D1E25D5E}";
    const string ResourcePrefix = "CadToolkitSetup.autocad.";
    const string Native = "McpToolkit.AutoCAD.InputLock.dll";

    public static int Run(string action)
    {
        if (Regex.IsMatch(action, @"\Averify:[0-9a-fA-F]{64}\z"))
        {
            try { return Apply(action[7..], verifyOnly:true); }
            catch (Exception) { return 5; }
        }
        bool installing = action.StartsWith("install:", StringComparison.Ordinal);
        if (action != "remove" && (!installing || !Regex.IsMatch(action[8..], @"\A[0-9a-fA-F]{64}\z"))) return 5;
        using var identity = WindowsIdentity.GetCurrent();
        if (!new WindowsPrincipal(identity).IsInRole(WindowsBuiltInRole.Administrator)) return 5;
        try
        {
            using var mutex = new Mutex(false, @"Global\McpToolkit.AutoCAD.SystemBundle");
            try { if (!mutex.WaitOne(TimeSpan.FromSeconds(15))) return 5; }
            catch (AbandonedMutexException) { }
            try { return Apply(installing ? action[8..] : null); }
            finally { mutex.ReleaseMutex(); }
        }
        catch (InvalidDataException) { return 3; }
        catch (Exception) { return 5; }
    }

    static int Apply(string? expected, bool verifyOnly=false)
    {
        if (CadRunning()) return 2;
        string programFiles = Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles);
        if (!Path.IsPathFullyQualified(programFiles)) return 5;
        RequireReal(programFiles);
        string autodesk = Path.Combine(programFiles, "Autodesk");
        string root = Path.Combine(autodesk, "ApplicationPlugins");
        RequireRealIfPresent(autodesk);
        RequireRealIfPresent(root);
        string bundle = Path.Combine(root, "McpToolkit.bundle");
        string pilot = Path.Combine(root, "McpToolkit.LtLocalValidation.bundle");
        CheckOwned(bundle, Product, true);
        CheckOwned(pilot, PilotProduct, false);

        var assembly = typeof(AutoCadSystemBundle).Assembly;
        string[] resources = assembly.GetManifestResourceNames().Where(n => n.StartsWith(ResourcePrefix, StringComparison.Ordinal)).ToArray();
        if (expected is not null)
        {
            if (!resources.Contains(ResourcePrefix + Native)) return 4;
            using var dispatcher = assembly.GetManifestResourceStream(ResourcePrefix + "mcp_dispatch.lsp");
            if (dispatcher is null || !string.Equals(Convert.ToHexString(SHA256.HashData(dispatcher)), expected, StringComparison.OrdinalIgnoreCase))
                return 4;
        }
        // An identical protected bundle needs only a new per-user receipt.
        // This branch is read-only and must return before any deployment work.
        if (verifyOnly)
        {
            if (expected is null || Directory.Exists(pilot) || !Directory.Exists(bundle)) return 4;
            using var xml = new MemoryStream();
            Manifest(assembly).Save(xml);
            if (!File.ReadAllBytes(Path.Combine(bundle,"PackageContents.xml")).SequenceEqual(xml.ToArray())) return 4;
            foreach (string resource in resources)
            {
                using var input = assembly.GetManifestResourceStream(resource)!;
                using var file = File.OpenRead(Path.Combine(bundle, "Contents", resource[ResourcePrefix.Length..]));
                if (!SHA256.HashData(input).SequenceEqual(SHA256.HashData(file))) return 4;
            }
            return 0;
        }
        Directory.CreateDirectory(root);
        string suffix = Guid.NewGuid().ToString("N");
        string stage = Path.Combine(root, "McpToolkit.stage-" + suffix);
        var parked = new List<(string Original, string Parked)>();
        try
        {
            if (expected is not null)
            {
                string contents = Path.Combine(stage, "Contents");
                Directory.CreateDirectory(contents);
                foreach (string resource in resources)
                {
                    string name = resource[ResourcePrefix.Length..];
                    if (!Regex.IsMatch(name, @"\A[A-Za-z0-9_.-]+\z") || !(name.EndsWith(".lsp", StringComparison.Ordinal) || name == Native))
                        throw new InvalidDataException("Invalid bridge resource name");
                    using var input = assembly.GetManifestResourceStream(resource)!;
                    using var output = File.Create(Path.Combine(contents, name));
                    input.CopyTo(output);
                }
                Manifest(assembly).Save(Path.Combine(stage, "PackageContents.xml"));
                CheckOwned(stage, Product, true);
            }

            if (CadRunning()) return 2;
            foreach (string current in new[] { bundle, pilot })
            {
                if (!Directory.Exists(current)) continue;
                string backup = current + ".retired-" + suffix;
                Directory.Move(current, backup);
                parked.Add((current, backup));
            }
            if (expected is not null) Directory.Move(stage, bundle);
        }
        catch
        {
            foreach (var item in Enumerable.Reverse(parked))
                Directory.Move(item.Parked, item.Original);
            throw;
        }
        finally { DeleteStaging(stage); }
        foreach (var item in parked) DeleteStaging(item.Parked);
        return 0;
    }

    static bool CadRunning() => ExperienceState.Running("autocad");

    static void RequireReal(string path)
    {
        if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
            throw new InvalidDataException("Reparse point in bridge deployment");
    }

    static void RequireRealIfPresent(string path)
    {
        try { RequireReal(path); }
        catch (FileNotFoundException) { }
        catch (DirectoryNotFoundException) { }
    }

    static void CheckOwned(string path, string product, bool allowUpgradeCode)
    {
        RequireRealIfPresent(path);
        if (!Directory.Exists(path))
        {
            if (File.Exists(path)) throw new InvalidDataException("Bundle is not a directory");
            return;
        }
        string xml = Path.Combine(path, "PackageContents.xml");
        if (!File.Exists(xml)) throw new InvalidDataException("Bundle manifest is missing");
        RequireReal(xml);
        var settings = new XmlReaderSettings { DtdProcessing = DtdProcessing.Prohibit, MaxCharactersInDocument = 65_536 };
        using var reader = XmlReader.Create(xml, settings);
        XElement package;
        try { package = XElement.Load(reader); }
        catch (XmlException e) { throw new InvalidDataException("Invalid bundle manifest", e); }
        if (package.Name != "ApplicationPackage" ||
            ((string?)package.Attribute("ProductCode") != product && (!allowUpgradeCode || (string?)package.Attribute("UpgradeCode") != product)))
            throw new InvalidDataException("Bundle ownership mismatch");

        foreach (string entry in Directory.EnumerateFileSystemEntries(path))
        {
            RequireReal(entry);
            if (string.Equals(entry, xml, StringComparison.OrdinalIgnoreCase)) continue;
            if (Path.GetFileName(entry) != "Contents" || !Directory.Exists(entry))
                throw new InvalidDataException("Unknown item in bundle");
            foreach (string content in Directory.EnumerateFileSystemEntries(entry))
            {
                RequireReal(content);
                if (!File.Exists(content) || Path.GetFileName(content) is not
                    ("mcp_dispatch.lsp" or Native or "attribute_tools.lsp" or "revision_tools.lsp"))
                    throw new InvalidDataException("Unknown bridge file");
            }
        }
    }

    static XDocument Manifest(Assembly assembly)
    {
        using var release = assembly.GetManifestResourceStream("CadToolkitSetup.release.json")!;
        using var manifest = JsonDocument.Parse(release);
        string version = manifest.RootElement.GetProperty("version").GetString()!;
        string[] parts = version.Split('-', 2);
        string revision = parts.Length == 2 ? parts[1].Split('.').Last() : "0";
        string bundleVersion = Version.Parse(parts[0] + "." + (int.TryParse(revision, out _) ? revision : "0")).ToString();
        XElement Runtime(string platform, string minimum, string? maximum = null) =>
            new("RuntimeRequirements", new XAttribute("OS", "Win64"), new XAttribute("Platform", platform),
                new XAttribute("SeriesMin", minimum), maximum is null ? null : new XAttribute("SeriesMax", maximum));
        return new XDocument(new XElement("ApplicationPackage",
            new XAttribute("SchemaVersion", "1.0"), new XAttribute("AppVersion", bundleVersion),
            new XAttribute("Name", "MCP Toolkit"), new XAttribute("Description", "MCP Toolkit automatic bridge"),
            new XAttribute("ProductCode", Product), new XAttribute("UpgradeCode", Product),
            new XAttribute("Author", "allen2123231"), Runtime("AutoCAD*|ACADLT", "R24.1"),
            new XElement("Components", Runtime("AutoCAD*|ACADLT", "R24.1"),
                new XElement("ComponentEntry", new XAttribute("AppName", "McpToolkitBridge"),
                    new XAttribute("ModuleName", "./Contents/mcp_dispatch.lsp"), new XAttribute("PerDocument", "True"))),
            new XElement("Components", Runtime("AutoCAD", "R25.1", "R26.0"),
                new XElement("ComponentEntry", new XAttribute("AppName", "McpToolkitInputLock"),
                    new XAttribute("ModuleName", "./Contents/" + Native), new XAttribute("LoadOnAutoCADStartup", "True")))));
    }

    static void DeleteStaging(string path)
    {
        // All trees here were just created or validated and parked in the protected root.
        try { if (Directory.Exists(path)) Directory.Delete(path, true); }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
    }
}
