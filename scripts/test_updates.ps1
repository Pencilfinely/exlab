param()

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

# The installer subprocess checks exercise .NET Framework, as shipped. Match
# the desktop test runner when CI invokes this script from PowerShell 7.
if ($PSVersionTable.PSEdition -ne 'Desktop') {
    $frameworkShell = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'
    & $frameworkShell -NoProfile -ExecutionPolicy Bypass -File $PSCommandPath
    if ($LASTEXITCODE -ne 0) { throw "Native update tests failed ($LASTEXITCODE)." }
    exit 0
}

# Compile against the same .NET Framework/C# version as the shipped desktop app.
# The harness exercises deterministic streams; it never contacts GitHub, creates
# UI, starts a worker, or executes an installer.
$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$runtimeRoot = [IO.Path]::GetFullPath((Join-Path $repoRoot '.runtime'))
$testRoot = Join-Path $runtimeRoot ('update-tests-' + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $testRoot -Force | Out-Null
$compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not (Test-Path -LiteralPath $compiler -PathType Leaf)) {
    $compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework\v4.0.30319\csc.exe'
}
$harness = @'
using System;
using System.Collections.Generic;
using System.IO;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using ExperimentManagerDesktop;

static class UpdateTests {
    static int assertions;
    static void Assert(bool condition, string message) {
        assertions++;
        if(!condition) throw new Exception(message);
    }
    static void Fails<T>(Action action, string message) where T : Exception {
        assertions++;
        try { action(); } catch(T) { return; }
        throw new Exception(message);
    }
    static string Hash(byte[] bytes) {
        using(var sha = SHA256.Create()) return BitConverter.ToString(sha.ComputeHash(bytes)).Replace("-", "").ToLowerInvariant();
    }
    static Dictionary<string,object> Asset(string tag, string name, long size) {
        return new Dictionary<string,object> { { "name", name }, { "size", size }, { "state", "uploaded" },
            { "browser_download_url", UpdateService.Repository + "/releases/download/" + tag + "/" + name } };
    }
    static Dictionary<string,object> Release(string version, bool draft, bool preview, string role = "controller") {
        string tag = "v" + version;
        string name = "ExperimentManager-" + version + "-windows-" + role + "-x64-Setup.exe";
        return new Dictionary<string,object> { { "tag_name", tag }, { "draft", draft }, { "prerelease", preview },
            { "body", "Release notes" }, { "assets", new object[] { Asset(tag, name, 1024), Asset(tag, "SHA256SUMS.txt", 100) } } };
    }
    static string Json(params object[] releases) { return new JavaScriptSerializer().Serialize(releases); }
    static UpdateRelease FileRelease(byte[] bytes) {
        string version = "0.3.0-rc.2", tag = "v" + version;
        string name = "ExperimentManager-" + version + "-windows-controller-x64-Setup.exe";
        string download = UpdateService.Repository + "/releases/download/" + tag + "/";
        return new UpdateRelease { Version = version, Tag = tag, AssetName = name,
            AssetUrl = download + name, ChecksumUrl = download + "SHA256SUMS.txt", Size = bytes.Length, Sha256 = Hash(bytes) };
    }
    static void NoPartials(string root) { Assert(Directory.GetFiles(root, "*.part").Length == 0, "A partial download was left behind."); }
    static async Task QueueTests(string root) {
        var settings=new Dictionary<string,object>();
        Assert(!DesktopLifecycle.ShouldEnableCompute(settings,true,false),"Startup enabled compute without opting in.");
        settings["auto_enable_compute"]=true;
        Assert(DesktopLifecycle.ShouldEnableCompute(settings,true,false),"Configured startup did not enable compute.");
        Assert(!DesktopLifecycle.ShouldEnableCompute(settings,false,false),"Center tried to start worker compute.");
        settings["auto_enable_compute"]="true";
        Assert(!DesktopLifecycle.ShouldEnableCompute(settings,true,false),"Malformed startup flag enabled compute.");
        Assert(DesktopLifecycle.ShouldEnableCompute(settings,true,true),"Update handoff lost the running worker's restart choice.");
        settings["auto_enable_compute"]=true;settings["deactivated"]=true;
        Assert(!DesktopLifecycle.ShouldEnableCompute(settings,true,false),"Login startup overrode a released worker.");
        Assert(!DesktopLifecycle.ShouldEnableCompute(settings,true,true),"Stale update restart overrode deactivation.");
        var release=FileRelease(new byte[]{(byte)'M',(byte)'Z',1,2,3});
        var now=new DateTime(2026,10,7,0,0,0,DateTimeKind.Utc);
        string persisted="";
        var json=new JavaScriptSerializer();
        Action<UpdateQueueState> save=state=>persisted=json.Serialize(state);
        var queue=new DesktopUpdateQueue(null,"0.3.0-rc.1",save);
        int downloads=0,probes=0,installs=0,changes=0;
        queue.Changed=()=>changes++;
        Func<UpdateRelease,Action<long,long>,CancellationToken,Task<string>> download=(item,progress,token)=>{
            downloads++;return Task.FromResult(Path.Combine(root,item.AssetName));
        };
        bool ready=false;
        Func<Task<Dictionary<string,object>>> inspect=()=>{
            probes++;return Task.FromResult(new Dictionary<string,object>{{"ready_for_update",ready},{"active_jobs",3},{"pending_uploads",2},{"detail","Management handoff"}});
        };
        Func<UpdateRelease,string,Task> install=(item,path)=>{
            installs++;Assert(!queue.CanCancel,"Installation handoff remained cancelable.");return Task.FromResult(0);
        };
        queue.Enqueue(release,true,true);
        queue.Enqueue(release,true,true);
        await queue.Tick(now,true,download,inspect,install);
        Assert(downloads==1&&probes==0&&installs==0,"Busy client failed to download independently or stopped work.");
        Assert(queue.State.Stage=="waiting"&&queue.Active,"Downloaded installation request was lost while busy.");
        await queue.Tick(now.AddSeconds(6),false,download,inspect,install);
        Assert(probes==1&&installs==0&&downloads==1,"Readiness wait repeated the download or installed while unsafe.");
        await queue.Tick(now.AddSeconds(7),false,download,inspect,install);
        Assert(probes==1,"Wait ignored its scheduled retry time.");
        var restored=json.Deserialize<UpdateQueueState>(persisted);
        queue=new DesktopUpdateQueue(restored,"0.3.0-rc.1",save);
        ready=true;
        await queue.Tick(now.AddSeconds(12),false,download,inspect,install);
        Assert(installs==1&&downloads==1&&queue.State.Stage=="handoff","Restart lost a waiting request or duplicated download.");
        await queue.Tick(now.AddMinutes(1),false,download,inspect,install);
        Assert(installs==1,"Installer was started repeatedly after handoff.");
        var updated=new DesktopUpdateQueue(json.Deserialize<UpdateQueueState>(persisted),release.Version,save);
        Assert(!updated.Active&&updated.State.Stage=="completed","Installed update was queued again on startup.");
        Assert(changes>0,"Queue changes never reached the UI observer.");

        queue=new DesktopUpdateQueue(null,"0.3.0-rc.1",save);
        int failedDownloads=0;
        Func<UpdateRelease,Action<long,long>,CancellationToken,Task<string>> unreliable=(item,progress,token)=>{
            failedDownloads++;if(failedDownloads==1)throw new IOException("Offline");return download(item,progress,token);
        };
        queue.Enqueue(release,false,false);
        await queue.Tick(now,false,unreliable,inspect,install);
        Assert(queue.State.Stage=="retry"&&queue.State.Failures==1,"Download error did not remain queued.");
        await queue.Tick(now.AddSeconds(1),false,unreliable,inspect,install);
        Assert(failedDownloads==1,"Download retry ignored backoff.");
        await queue.Tick(now.AddSeconds(31),false,unreliable,inspect,install);
        Assert(queue.State.Stage=="downloaded"&&installs==1,"Download-only request installed without consent.");
        queue.Enqueue(release,true,false);
        queue.Enqueue(release,true,true);
        Assert(!queue.State.Automatic,"Enabling automatic updates took ownership of a manual request.");
        int beforeDownload=downloads;
        await queue.Tick(now.AddMinutes(2),false,download,inspect,(item,path)=>{throw new IOException("Installer cannot start");});
        Assert(queue.State.Stage=="retry"&&queue.State.Downloaded!=null&&downloads==beforeDownload,"Failed install lost verified download.");

        queue=new DesktopUpdateQueue(null,"0.3.0-rc.1",save);
        var blocked=new TaskCompletionSource<string>();
        int activeDownloads=0;
        Func<UpdateRelease,Action<long,long>,CancellationToken,Task<string>> pending=(item,progress,token)=>{
            activeDownloads++;token.Register(()=>blocked.TrySetCanceled());return blocked.Task;
        };
        queue.Enqueue(release,true,false);
        var running=queue.Tick(now,false,pending,inspect,install);
        await queue.Tick(now,false,pending,inspect,install);
        Assert(activeDownloads==1,"Concurrent polling started duplicate downloads.");
        queue.Cancel();await running;
        Assert(!queue.Active&&!queue.InFlight&&queue.State.Stage=="idle","Cancellation resurrected the request.");
        Assert(json.Deserialize<UpdateQueueState>(persisted).Release==null,"Canceled request persisted as active.");
        var halfDownloaded=new UpdateQueueState{Release=release,Stage="downloading",InstallRequested=true};
        Assert(new DesktopUpdateQueue(halfDownloaded,"0.3.0-rc.1",save).State.Stage=="queued","Interrupted download did not recover.");

        queue=new DesktopUpdateQueue(new UpdateQueueState{Release=release,Stage="waiting",InstallRequested=true,
            Downloaded=Path.Combine(root,release.AssetName)},"0.3.0-rc.1",save);
        beforeDownload=downloads;ready=false;
        await queue.Tick(now,false,download,inspect,install,(item,path)=>{throw new InvalidDataException("Cached download changed");});
        Assert(downloads==beforeDownload+1&&queue.State.Stage=="waiting","Invalid restored cache was not downloaded again.");
        int handoffs=0;
        queue=new DesktopUpdateQueue(null,"0.3.0-rc.1",state=>{
            if(state.Stage=="handoff")throw new IOException("Disk full after installer started");save(state);
        });
        queue.Enqueue(release,true,false);ready=true;
        await queue.Tick(now,false,download,inspect,(item,path)=>{handoffs++;return Task.FromResult(0);});
        Assert(handoffs==1&&queue.State.Stage=="handoff","Receipt write failure stranded a launched installer.");
        await queue.Tick(now.AddMinutes(1),false,download,inspect,install);
        Assert(handoffs==1,"Handoff receipt error launched the installer twice.");

        string installer=Path.Combine(root,release.AssetName),other=Path.Combine(root,"other-setup.exe");
        byte[] bytes=new byte[]{(byte)'M',(byte)'Z',1,2,3};
        File.WriteAllBytes(installer,bytes);File.WriteAllBytes(other,bytes);
        var cleanup=InstallerCleanup.Record(installer,release.Version,false,123,456);
        string app=Path.Combine(root,"ExLabCenter.exe");
        Assert(!InstallerCleanup.TryDelete(cleanup,app,(pid,started)=>true)&&File.Exists(installer),"Running installer was deleted.");
        Assert(InstallerCleanup.TryDelete(cleanup,app,(pid,started)=>false)&&!File.Exists(installer),"Finished installer was not deleted.");
        Assert(File.Exists(other),"Cleanup removed an unrelated package.");
        Assert(InstallerCleanup.TryDelete(cleanup,app,(pid,started)=>false),"Cleanup was not idempotent.");
        File.WriteAllBytes(installer,bytes);cleanup=InstallerCleanup.Record(installer,release.Version,false,123,456);
        File.WriteAllBytes(installer,new byte[]{(byte)'M',(byte)'Z',9,2,3});
        Fails<InvalidDataException>(()=>InstallerCleanup.TryDelete(cleanup,app,(pid,started)=>false),"Changed installer was silently deleted.");
        Assert(File.Exists(installer),"Changed installer did not remain for inspection.");
        Fails<InvalidDataException>(()=>InstallerCleanup.TryDelete(cleanup,installer,(pid,started)=>false),"Cleanup deleted the running application.");
        cleanup.Path=other;
        Fails<InvalidDataException>(()=>InstallerCleanup.TryDelete(cleanup,app,(pid,started)=>false),"Unrelated executable was accepted for cleanup.");
        File.Delete(installer);File.Delete(other);
    }
    static int Main(string[] args) {
        try { Run(args[0]); Console.WriteLine("PASS update service: " + assertions + " assertions; semantic versions, channels, exact role assets, HTTPS origins, checksum, truncation, cache finalization and cancellation."); return 0; }
        catch(Exception ex) { Console.Error.WriteLine(ex); return 1; }
    }
    static void Run(string root) {
        QueueTests(root).GetAwaiter().GetResult();
        Assert(DesktopLifecycle.CanExitUnconfiguredWorker("",new string[0]),"Fresh worker without WSL cannot exit.");
        Assert(DesktopLifecycle.CanExitUnconfiguredWorker("",new[]{"docker-desktop","docker-desktop-data"}),"Docker Desktop alone was mistaken for a configured worker.");
        Assert(!DesktopLifecycle.CanExitUnconfiguredWorker("Ubuntu",new string[0]),"Configured worker skipped backend shutdown.");
        Assert(!DesktopLifecycle.CanExitUnconfiguredWorker("",new[]{"Ubuntu"}),"Existing WSL environment bypassed shutdown checks.");
        Assert(!DesktopLifecycle.CanExitUnconfiguredWorker("",null),"Unknown WSL inventory permitted unchecked exit.");
        Assert(!DesktopLifecycle.CanExitUnconfiguredWorker("",new[]{""}),"Malformed WSL registration permitted unchecked exit.");
        Assert(UpdateService.BackendMatchesRelease("0.3.0rc4","0.3.0-rc.4"),"Python RC version never confirmed new backend startup.");
        Assert(UpdateService.BackendMatchesRelease("0.3.0-rc.4","v0.3.0-rc.4"),"SemVer backend spelling was rejected.");
        Assert(!UpdateService.BackendMatchesRelease("0.3.0rc1","0.3.0-rc.4"),"Old backend was reported as upgraded.");
        Assert(!UpdateService.BackendMatchesRelease("unknown","0.3.0-rc.4"),"Unknown backend was reported as upgraded.");
        Assert(!UpdateService.BackendMatchesRelease(null,"0.3.0-rc.4"),"Missing backend version was reported as upgraded.");
        DesktopLifecycle.RequireInstallReady(new Dictionary<string,object>{{"running",false},{"ready_for_install",true}},false);
        assertions++;
        Fails<InvalidOperationException>(() => DesktopLifecycle.RequireInstallReady(
            new Dictionary<string,object>{{"running",true},{"ready_for_install",true}},false),
            "Manual installer accepted an idle but still running legacy backend.");
        Fails<InvalidOperationException>(() => DesktopLifecycle.RequireInstallReady(
            new Dictionary<string,object>{{"running",false},{"ready_for_install",false}},true),
            "Worker installation ignored an unsafe local execution state.");
        Fails<InvalidOperationException>(() => DesktopLifecycle.RequireInstallReady(
            new Dictionary<string,object>{{"ready_for_install",true}},false),
            "Manual installer inferred that an unknown backend was stopped.");
        var statuses = new Queue<Dictionary<string,object>>(new[] {
            new Dictionary<string,object>{{"running",true},{"status","unresponsive"}},
            new Dictionary<string,object>{{"running",false},{"status","shutting_down"}},
            new Dictionary<string,object>{{"running",false},{"status","stopped"}}
        });
        int observed = 0, delays = 0;
        DesktopLifecycle.WaitForStopped(() => Task.FromResult(statuses.Dequeue()), state => observed++, null,
            () => { delays++; return Task.FromResult(0); }).GetAwaiter().GetResult();
        Assert(observed == 3 && delays == 2, "Exit completed while service was still running or shutting down.");
        Fails<InvalidDataException>(() => DesktopLifecycle.WaitForStopped(
            () => Task.FromResult(new Dictionary<string,object>{{"status","stopped"}}), null, null).GetAwaiter().GetResult(),
            "Missing running flag was treated as a stopped backend.");
        Fails<IOException>(() => DesktopLifecycle.WaitForStopped(
            () => Task.FromResult(new Dictionary<string,object>{{"running",true},{"status","exit_failed"},{"detail","Checkpoint failed"}}),
            null, null).GetAwaiter().GetResult(), "Failed checkpoint exit was ignored.");
        Fails<IOException>(() => DesktopLifecycle.WaitForStopped(
            () => Task.FromResult(new Dictionary<string,object>{{"running",false},{"status","unknown"}}),
            null, TimeSpan.Zero).GetAwaiter().GetResult(), "Unknown status permitted update handoff.");
        Fails<IOException>(() => DesktopLifecycle.WaitForStopped(
            () => Task.FromResult(new Dictionary<string,object>{{"running",true},{"status","stopping"}}),
            null, TimeSpan.Zero).GetAwaiter().GetResult(), "Stop timeout was silently accepted.");
        Fails<IOException>(() => DesktopLifecycle.WaitForStopped(
            () => Task.FromResult(new Dictionary<string,object>{{"running",false},{"status","failed"}}),
            null, null, finalStatus:"stopped").GetAwaiter().GetResult(),
            "Worker crash was treated as completed experiment shutdown.");
        Assert(UpdateService.CompareVersions("0.3.0-rc.10", "0.3.0-rc.2") > 0, "RC versions must compare numerically.");
        Assert(UpdateService.CompareVersions("v0.3.0", "0.3.0-rc.99") > 0, "Stable must follow prerelease.");
        Assert(UpdateService.CompareVersions("1.0.0+build.2", "1.0.0+build.1") == 0, "Build metadata must not change precedence.");
        Assert(UpdateService.CompareVersions("0.10.0", "0.9.99") > 0, "Version components must compare numerically.");
        Assert(UpdateService.CompareVersions("1.0.0-alpha.1", "1.0.0-alpha.beta") < 0, "Numeric prerelease identifiers must come first.");
        Assert(UpdateService.CompareVersions("1.0.0-alpha", "1.0.0-alpha.1") < 0, "Shorter matching prerelease must come first.");
        Assert(UpdateService.CompareVersions("99999999999999999999999999.0.0", "9999999999999999999999999.0.0") > 0, "Large numeric components must not overflow.");
        Fails<FormatException>(() => UpdateService.CompareVersions("1.0.0-rc.01", "1.0.0"), "Numeric leading zero accepted.");
        Fails<FormatException>(() => UpdateService.CompareVersions("01.0.0", "1.0.0"), "Core leading zero accepted.");
        Fails<FormatException>(() => UpdateService.CompareVersions("../1.0.0", "1.0.0"), "Unsafe version accepted.");

        var rc2 = Release("0.3.0-rc.2", false, true);
        var rc10 = Release("0.3.0-rc.10", false, true);
        var stable = Release("0.3.0", false, false);
        var future = Release("2.0.0-rc.1", false, true);
        var draft = Release("9.0.0", true, false);
        var selected = UpdateService.SelectRelease(Json(rc10, draft, rc2), "0.3.0-rc.1", false);
        Assert(selected.Version == "0.3.0-rc.10", "API order or draft affected maximum version.");
        Assert(UpdateService.SelectRelease(Json(rc2, stable), "0.3.0-rc.1", false).Version == "0.3.0", "Preview cannot advance to stable.");
        Assert(UpdateService.SelectRelease(Json(future, stable, draft), "0.2.0", false).Version == "0.3.0", "Stable selected a preview or draft.");
        Assert(UpdateService.SelectRelease(Json(Release("3.0.0", false, true), stable), "0.2.0", false).Version == "0.3.0", "GitHub prerelease flag was ignored.");
        Assert(UpdateService.SelectRelease(Json(Release("3.0.0-rc.1", false, false), stable), "0.2.0", false).Version == "0.3.0", "SemVer prerelease flag was ignored.");
        Assert(UpdateService.SelectRelease(Json(stable, rc10), "0.3.0", false) == null, "Current version offered downgrade/reinstall.");
        Assert(UpdateService.SelectRelease(Json(rc2), "0.3.0-rc.1", true) == null, "Worker selected Controller installer.");
        Assert(UpdateService.SelectRelease(Json(Release("0.3.0-rc.2", false, true, "worker")), "0.3.0-rc.1", true).AssetName.EndsWith("worker-x64-Setup.exe"), "Worker asset missing.");
        var missingChecksum = Release("0.4.0", false, false);
        missingChecksum["assets"] = new object[] { ((object[])missingChecksum["assets"])[0] };
        Assert(UpdateService.SelectRelease(Json(missingChecksum), "0.3.0", false) == null, "Unchecked release offered.");
        Fails<InvalidDataException>(() => UpdateService.SelectRelease("{}", "0.3.0", false), "Invalid release list accepted.");
        var wrongRepo = Release("0.4.0", false, false);
        ((Dictionary<string,object>)((object[])wrongRepo["assets"])[0])["browser_download_url"] = "https://github.com/other/repository/releases/download/v0.4.0/test.exe";
        Fails<InvalidDataException>(() => UpdateService.SelectRelease(Json(wrongRepo), "0.3.0", false), "Other repository accepted.");

        string tag = "v0.3.0-rc.2", name = "ExperimentManager-0.3.0-rc.2-windows-controller-x64-Setup.exe";
        string url = UpdateService.Repository + "/releases/download/" + tag + "/" + name;
        UpdateService.ValidateAssetUri(url, tag, name);
        Assert(UpdateService.AllowedRequestUri(new Uri(url), false, true), "Renamed repository initial download rejected.");
        Assert(UpdateService.AllowedRequestUri(new Uri(UpdateService.LegacyRepository + "/releases/download/" + tag + "/" + name), false, false), "Legacy repository download rejected.");
        Assert(!UpdateService.AllowedRequestUri(new Uri(url + "?redirect=1"), false, true), "Query accepted at repository download origin.");
        var renamed = Release("0.5.0", false, false);
        var renamedAsset = (Dictionary<string,object>)((object[])renamed["assets"])[0];
        renamedAsset["name"] = "ExLab-0.5.0-windows-controller-x64-Setup.exe";
        renamedAsset["browser_download_url"] = UpdateService.Repository + "/releases/download/v0.5.0/" + renamedAsset["name"];
        Assert(UpdateService.SelectRelease(Json(renamed), "0.4.5", false).AssetName == (string)renamedAsset["name"], "Renamed installer not selected.");
        Fails<InvalidDataException>(() => UpdateService.ValidateAssetUri(url.Replace("https:", "http:"), tag, name), "HTTP accepted.");
        Fails<InvalidDataException>(() => UpdateService.ValidateAssetUri(url + "?redirect=1", tag, name), "Query accepted in initial download.");
        Fails<InvalidDataException>(() => UpdateService.ValidateAssetUri(url.Replace("github.com", "github.com.evil.invalid"), tag, name), "Lookalike domain accepted.");
        Fails<InvalidDataException>(() => UpdateService.ValidateAssetUri(url.Replace(tag, "v0.3.0-rc.1"), tag, name), "Different release accepted.");
        Assert(UpdateService.AllowedRequestUri(new Uri("https://release-assets.githubusercontent.com/asset?sig=1"), false, false), "GitHub asset redirect rejected.");
        Assert(!UpdateService.AllowedRequestUri(new Uri("https://release-assets.githubusercontent.com/asset"), false, true), "Direct CDN origin accepted.");
        Assert(!UpdateService.AllowedRequestUri(new Uri("https://evil.githubusercontent.com/asset"), false, false), "Arbitrary GitHub subdomain accepted.");
        Assert(!UpdateService.AllowedRequestUri(new Uri("https://github.com/other/repo/releases/download/v1/a.exe"), false, false), "Cross-repository redirect accepted.");
        Assert(!UpdateService.AllowedRequestUri(new Uri("http://release-assets.githubusercontent.com/asset"), false, false), "HTTP redirect accepted.");
        Assert(!UpdateService.AllowedRequestUri(new Uri("https://user@release-assets.githubusercontent.com/asset"), false, false), "Userinfo accepted.");
        Assert(!UpdateService.AllowedRequestUri(new Uri("https://release-assets.githubusercontent.com:444/asset"), false, false), "Unexpected port accepted.");
        Assert(UpdateService.AllowedRequestUri(new Uri(UpdateService.ReleasesApi), true, true), "Public API rejected.");
        Assert(!UpdateService.AllowedRequestUri(new Uri("https://api.github.com/repos/other/repo/releases?per_page=100"), true, false), "Other API repository accepted.");

        byte[] bytes = new byte[300000]; bytes[0] = (byte)'M'; bytes[1] = (byte)'Z';
        for(int i = 2; i < bytes.Length; i++) bytes[i] = (byte)(i % 251);
        string hash = Hash(bytes);
        Assert(UpdateService.ParseChecksum(hash.ToUpperInvariant() + "  " + name + "\n", name) == hash, "Text checksum not accepted.");
        Assert(UpdateService.ParseChecksum("\uFEFF" + hash + " *" + name + "\r\n", name) == hash, "Binary/BOM checksum not accepted.");
        Fails<InvalidDataException>(() => UpdateService.ParseChecksum(hash + "  other.exe", name), "Different file checksum accepted.");
        Fails<InvalidDataException>(() => UpdateService.ParseChecksum(hash + "  " + name + "\n" + hash + "  " + name, name), "Duplicate checksum accepted.");
        Fails<InvalidDataException>(() => UpdateService.ParseChecksum("garbage  " + name, name), "Invalid checksum accepted.");

        string target = Path.Combine(root, "installer.exe");
        var file = FileRelease(bytes);
        long received = 0, announced = 0;
        using(var input = new MemoryStream(bytes)) {
            Assert(UpdateService.SaveDownload(input, file, target, (done, total) => { received = done; announced = total; }, CancellationToken.None) == target, "Wrong final path.");
        }
        Assert(received == bytes.Length && announced == bytes.Length, "Progress is incorrect.");
        UpdateService.ValidateFile(file, target, CancellationToken.None);
        Assert(Hash(File.ReadAllBytes(target)) == hash, "Final download differs from source.");
        NoPartials(root);
        string cached = Path.Combine(root, file.AssetName);
        File.WriteAllBytes(cached, bytes);
        Assert(UpdateService.Download(file, root, null, CancellationToken.None) == cached, "Valid cache was not reused without network.");
        UpdateService.ValidateDownloaded(file, cached);
        var altered = (byte[])bytes.Clone(); altered[20] ^= 1;
        File.WriteAllBytes(cached, altered);
        Fails<InvalidDataException>(() => UpdateService.ValidateDownloaded(file, cached), "Installer tampering after download was ignored.");
        File.Delete(cached);
        File.WriteAllText(target, "old cache");
        using(var input = new MemoryStream(bytes)) UpdateService.SaveDownload(input, file, target, null, CancellationToken.None);
        UpdateService.ValidateFile(file, target, CancellationToken.None);
        NoPartials(root);

        var badHash = FileRelease(bytes); badHash.Sha256 = new string('0', 64);
        Fails<InvalidDataException>(() => UpdateService.ValidateFile(badHash, target, CancellationToken.None), "Bad hash accepted.");
        using(var input = new MemoryStream(bytes)) Fails<InvalidDataException>(() => UpdateService.SaveDownload(input, badHash, target, null, CancellationToken.None), "Bad hash finalized.");
        Assert(Hash(File.ReadAllBytes(target)) == hash, "Bad download replaced good cache.");
        NoPartials(root);
        using(var input = new MemoryStream(new byte[] { (byte)'M', (byte)'Z' }))
            Fails<InvalidDataException>(() => UpdateService.SaveDownload(input, file, target, null, CancellationToken.None), "Truncated installer accepted.");
        NoPartials(root);
        var undersized = FileRelease(bytes); undersized.Size = bytes.Length - 1;
        using(var input = new MemoryStream(bytes)) Fails<InvalidDataException>(() => UpdateService.SaveDownload(input, undersized, target, null, CancellationToken.None), "Oversized installer accepted.");
        NoPartials(root);
        byte[] invalidExe = Encoding.UTF8.GetBytes("This is an HTML error.");
        using(var input = new MemoryStream(invalidExe)) Fails<InvalidDataException>(() => UpdateService.SaveDownload(input, FileRelease(invalidExe), target, null, CancellationToken.None), "Non-EXE finalized.");
        NoPartials(root);

        using(var cancel = new CancellationTokenSource()) {
            cancel.Cancel();
            Fails<OperationCanceledException>(() => UpdateService.Download(file, root, null, cancel.Token), "Download contacted network after cancellation.");
            using(var input = new MemoryStream(bytes)) Fails<OperationCanceledException>(() => UpdateService.SaveDownload(input, file, target, null, cancel.Token), "Initial cancellation ignored.");
        }
        NoPartials(root);
        using(var cancel = new CancellationTokenSource()) {
            using(var input = new MemoryStream(bytes)) Fails<OperationCanceledException>(() => UpdateService.SaveDownload(input, file, target, (done, total) => cancel.Cancel(), cancel.Token), "Midstream cancellation ignored.");
        }
        NoPartials(root);
        Assert(Hash(File.ReadAllBytes(target)) == hash, "Canceled download replaced good cache.");
        using(var input = new MemoryStream(bytes)) Fails<IOException>(() => UpdateService.SaveDownload(input, file, target, (done, total) => { throw new IOException("Simulated disconnect"); }, CancellationToken.None), "Disconnect unexpectedly succeeded.");
        NoPartials(root);
        Assert(Hash(File.ReadAllBytes(target)) == hash, "Failed download replaced good cache.");
    }
}
'@

try {
    $testSource = Join-Path $testRoot 'UpdateTests.cs'
    $testExe = Join-Path $testRoot 'UpdateTests.exe'
    [IO.File]::WriteAllText($testSource, $harness, (New-Object Text.UTF8Encoding $false))
    & $compiler /nologo /target:exe /optimize+ /langversion:5 /r:System.Web.Extensions.dll ("/out:" + $testExe) (Join-Path $repoRoot 'deploy/desktop/DesktopUpdates.cs') (Join-Path $repoRoot 'deploy/desktop/DesktopUpdateQueue.cs') $testSource
    if ($LASTEXITCODE -ne 0) { throw 'Update service compilation failed.' }
    & $testExe $testRoot
    if ($LASTEXITCODE -ne 0) { throw 'Update service tests failed.' }

    # Exercise the installer's real subprocess boundary with an isolated status
    # executable. No application settings, service, browser or installer runs.
    $probeRuntime = Join-Path $testRoot 'runtime'
    New-Item -ItemType Directory -Path $probeRuntime | Out-Null
    $fakePythonSource = Join-Path $testRoot 'StatusFixture.cs'
    @'
using System;
using System.IO;
using System.Threading;
static class StatusFixture {
    static int Main(string[] args) {
        if(args.Length == 2 && args[0] == "--hold") {
            var limit=DateTime.UtcNow.AddSeconds(10);
            while(!File.Exists(args[1])&&DateTime.UtcNow<limit)Thread.Sleep(20);
            return File.Exists(args[1])?0:3;
        }
        if(args.Length != 5 || args[0] != "-m" || args[1] != "expman.desktop" ||
            args[2] != "controller-install-status" || args[3] != "--root")return 2;
        Console.Write(File.ReadAllText(Path.Combine(args[4],"status.json")));
        return 0;
    }
}
'@ | Set-Content -LiteralPath $fakePythonSource -Encoding UTF8
    & $compiler /nologo /target:exe ("/out:" + (Join-Path $probeRuntime 'python.exe')) $fakePythonSource
    if ($LASTEXITCODE -ne 0) { throw 'Isolated status fixture compilation failed.' }
    $probeSource = Join-Path $testRoot 'InstallProbeTests.cs'
    @'
using System;
using System.IO;
using System.Collections.Generic;
using System.Diagnostics;
using System.Reflection;
using System.Reflection.Emit;
using System.Threading;
using System.Threading.Tasks;
using ExperimentManagerDesktop;
static class InstallProbeTests {
    static void TestWslTimeout(string root) {
        string stub=Path.Combine(root,"wsl.exe");
        File.Copy(Assembly.GetExecutingAssembly().Location,stub);
        Assert(App.RunWithTimeout(5000,stub,"--probe-ok")=="ok","Lost WSL output");
        foreach(string mode in new[]{"hold","exit"}) {
            string pidFile=Path.Combine(root,mode+".wslpid");
            var watch=Stopwatch.StartNew();
            try {
                App.RunWithTimeout(1500,stub,"-d","Ubuntu","--exec","wslpath",mode,pidFile);
                throw new Exception("Expected WSL timeout");
            } catch(TimeoutException ex) {
                Assert(ex.Message.Contains("Ubuntu")&&ex.Message.Contains("wslpath")&&!ex.Message.Contains(pidFile),"Unsafe or vague timeout");
            }
            Assert(watch.ElapsedMilliseconds<6000,"Inherited pipe blocked beyond timeout");
            int pid=Int32.Parse(File.ReadAllText(pidFile));
            try {using(var child=Process.GetProcessById(pid))Assert(child.WaitForExit(1500),"WSL child leaked");}
            catch(ArgumentException) {} // Already reaped.
        }
    }
    static int assertions;
    static void Assert(bool condition,string message) {assertions++;if(!condition)throw new Exception(message);}
    static void Reject(Action action,string message) {
        assertions++;try{action();}catch(InvalidOperationException){return;}catch(ArgumentException){return;}catch(NullReferenceException){return;}
        throw new Exception(message);
    }
    static Dictionary<string,object> Stopped() {
        return new Dictionary<string,object>{{"running",false},{"ready_for_install",true},{"status","stopped"},
            {"config","/home/user/worker data/node \u7b97\u529b.json"},{"node_id","existing-node"},{"backend","detached"},
            {"service_root","/home/user/service state"},{"installed_version","0.3.0rc5"}};
    }
    static Dictionary<string,object> Installed(Dictionary<string,object> stopped,string version="0.4.0") {
        var result=new Dictionary<string,object>(stopped);result["installed_version"]=version;return result;
    }
    static void BootLauncher(string folder) {
        string root=Path.Combine(folder,"boot launcher"),version="1.2.3";
        Directory.CreateDirectory(root);
        File.WriteAllText(Path.Combine(root,"settings.json"),"{\"installed_version\":\"1.2.3\",\"release_detail\":\"已暂停接单，资源保留\"}",new System.Text.UTF8Encoding(false));
        string launcher=Path.Combine(root,"boot-launcher.ps1");
        File.WriteAllText(launcher,WorkerBoot.LauncherScript(),new System.Text.UTF8Encoding(true));
        // Force a non-UTF8 default on every CI locale. The production script
        // must explicitly select UTF8 to read the BOM-less settings file.
        string wrapper=Path.Combine(root,"run.ps1");
        File.WriteAllText(wrapper,"$PSDefaultParameterValues=@{'Get-Content:Encoding'='Unicode'}\n& (Join-Path $PSScriptRoot 'boot-launcher.ps1')\nexit $LASTEXITCODE\n",new System.Text.UTF8Encoding(true));
        string executable=Path.Combine(root,"Programs","ExperimentManager","Worker",version,"ExLabWorker.exe");
        Directory.CreateDirectory(Path.GetDirectoryName(executable));
        File.Copy(Assembly.GetExecutingAssembly().Location,executable);
        var info=new ProcessStartInfo(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System),"WindowsPowerShell","v1.0","powershell.exe"),
            App.Arguments("-NoProfile","-NonInteractive","-ExecutionPolicy","Bypass","-File",wrapper)) {
                UseShellExecute=false,CreateNoWindow=true,RedirectStandardError=true };
        info.EnvironmentVariables["LOCALAPPDATA"]=root;
        using(var child=Process.Start(info)) {
            if(!child.WaitForExit(20000)){child.Kill();throw new Exception("Boot launcher timed out.");}
            Assert(child.ExitCode==37,"UTF8 settings failed to launch the installed backend ("+child.ExitCode+"): "+child.StandardError.ReadToEnd());
        }
        string next=Path.Combine(root,"Programs","ExperimentManager","Worker","1.2.4","ExLabWorker.exe");
        Directory.CreateDirectory(Path.GetDirectoryName(next));File.Copy(executable,next);
        info.EnvironmentVariables["EXLAB_TEST_BOOT_HANDOFF"]="1";
        using(var child=Process.Start(info)) {
            if(!child.WaitForExit(20000)){child.Kill();throw new Exception("Boot update handoff timed out.");}
            Assert(child.ExitCode==38,"Boot task failed to follow the installed version ("+child.ExitCode+"): "+child.StandardError.ReadToEnd());
        }
    }
    static void BootUpdateHandoff(string folder) {
        string presence=Path.Combine(folder,"worker-desktop.lock");
        Assert(!WorkerBoot.DesktopPresent(presence),"An inactive desktop held the boot updater.");
        using(new FileStream(presence,FileMode.Open,FileAccess.ReadWrite,FileShare.Read))
            Assert(WorkerBoot.DesktopPresent(presence),"Boot updater would replace settings owned by a desktop session.");
        Assert(!WorkerBoot.DesktopPresent(presence),"Boot updater did not resume after the desktop closed.");
        var trace=new List<string>();
        WorkerBootUpdater.Handoff(action=>{
            trace.Add(action);
            var state=Stopped();state["ready_for_update"]=true;return state;
        },()=>trace.Add("install"));
        Assert(String.Join(",",trace)=="stop-for-update,status,install-status,install","Boot installed without confirming management handoff.");
        bool installed=false;
        try {WorkerBootUpdater.Handoff(action=>new Dictionary<string,object>(),()=>installed=true);throw new Exception("Boot accepted unsafe handoff.");}
        catch(IOException){}
        Assert(!installed,"Boot launched the installer after the worker refused to stop management.");
    }
    static void ComputeActivation(string folder) {
        var migrationFailure=WorkerMigration.FailureReply("Fetched packages\n{\"ready\": false, \"detail\": \"missing Docker proxy\", \"step\": \"configure\"}\n");
        Assert(migrationFailure!=null&&App.Text(migrationFailure,"detail")=="missing Docker proxy","Package output hid the structured migration error.");
        Assert(WorkerMigration.FailureReply("{not-json}\n{\"ready\":true,\"detail\":\"ok\"}")==null,"Unrelated output was interpreted as a failure.");
        Assert(App.Flag(WorkerMigration.FailureReply("{\"ready\":false,\"detail\":\"waiting\",\"waiting\":true}"),"waiting"),"Migration retry detail lost its waiting flag.");
        int restarts=0;
        WorkerMigration.RestartForSystemd(new Dictionary<string,object>{{"systemd_running",true}},()=>{throw new Exception("Unnecessary Docker restart");},()=>{throw new Exception("Unnecessary Docker resume");});
        WorkerMigration.RestartForSystemd(new Dictionary<string,object>{{"systemd_running",false}},()=>{Assert(restarts==0,"Desktop pause out of order");restarts++;},()=>{Assert(restarts==1,"Desktop resume preceded pause");restarts++;});
        Assert(restarts==2,"Systemd activation did not coordinate Desktop restart");
        string archive=Path.Combine(folder,"verified-backup.tar");File.WriteAllText(archive,"preserve");
        try{WorkerDisk.DeleteVerified(archive,new String('0',64));throw new Exception("Unverified backup was deleted.");}catch(IOException){}
        Assert(File.ReadAllText(archive)=="preserve","Failed verification damaged an archive.");
        string archiveHash;using(var sha=System.Security.Cryptography.SHA256.Create())archiveHash=BitConverter.ToString(sha.ComputeHash(File.ReadAllBytes(archive))).Replace("-","").ToLowerInvariant();
        WorkerDisk.DeleteVerified(archive,archiveHash);Assert(!File.Exists(archive),"Verified backup handle was not deleted.");
        string journal=Path.Combine(folder,Guid.NewGuid().ToString("N"));Directory.CreateDirectory(journal);
        var journalState=new Dictionary<string,object>{{"id",Path.GetFileName(journal)},{"path",journal},{"source","Ubuntu"},{"target","Ubuntu"},{"mode","in_place"},{"owner",System.Security.Principal.WindowsIdentity.GetCurrent().User.Value},{"committed",true},{"finished",true}};
        File.WriteAllText(Path.Combine(journal,"distribution.tar"),"preserve in-place files");
        Assert(WorkerMigration.BackupArchives(journalState).Count==0,"In-place configuration backup was eligible for legacy archive deletion.");
        journalState["committed"]=false;journalState["finished"]=false;
        App.Write(Path.Combine(journal,"committed.json"),new{job_id=Path.GetFileName(journal)});
        Assert(!WorkerMigration.CanRollback(journalState),"Linux commit receipt was ignored after a Windows journal crash.");
        Assert(WorkerBoot.ServiceName(new WorkerBootConfig())=="docker.service","Legacy engine service was changed.");
        Assert(WorkerBoot.ServiceName(new WorkerBootConfig {EngineService="exlab-docker.service"})=="exlab-docker.service","Isolated engine service was lost.");
        Assert(WorkerMigration.CanRollback(new Dictionary<string,object>{{"committed",false},{"finished",false}}),"Incomplete migration cannot recover its original node.");
        Assert(!WorkerMigration.CanRollback(new Dictionary<string,object>{{"committed",true},{"finished",false}}),"Committed migration could restore a stale node database.");
        Assert(!WorkerMigration.CanRollback(new Dictionary<string,object>{{"committed",false},{"finished",true}}),"Already recovered migration could overwrite subsequent user changes.");
        Assert(WorkerMigration.OwnsImportedPath(@"\\?\E:\ExLabWorker\job\distribution",@"E:\ExLabWorker\job\distribution"),"WSL extended base path was not recognized.");
        Assert(!WorkerMigration.OwnsImportedPath(@"E:\ExLabWorker\job\distribution-other",@"E:\ExLabWorker\job\distribution"),"Migration cleanup could unregister another distribution.");
        var bootXml=new System.Xml.XmlDocument();bootXml.LoadXml(WorkerBoot.TaskXml(@"C:\Program Files\ExLab\boot.ps1",@"PC\owner"));
        var bootNs=new System.Xml.XmlNamespaceManager(bootXml.NameTable);bootNs.AddNamespace("t",bootXml.DocumentElement.NamespaceURI);
        Assert(bootXml.SelectSingleNode("//t:BootTrigger",bootNs)!=null&&bootXml.SelectSingleNode("//t:LogonType",bootNs).InnerText=="Password","Boot task incorrectly requires an interactive logon.");
        Assert(bootXml.SelectSingleNode("//t:ExecutionTimeLimit",bootNs).InnerText=="PT0S"&&bootXml.SelectSingleNode("//t:MultipleInstancesPolicy",bootNs).InnerText=="IgnoreNew","Boot task would stop after a time limit or duplicate its owner.");
        Assert(!bootXml.OuterXml.Contains("<Password>")&&bootXml.SelectSingleNode("//t:RunLevel",bootNs).InnerText=="LeastPrivilege","Boot task leaked credentials or runs unnecessarily elevated.");
        Assert(WorkerBoot.Desired("available",null,false)=="wait","Unknown policy enabled compute before the Center was contacted.");
        Assert(WorkerBoot.Desired("release",null,false)=="release","An offline local stop was ignored.");
        Assert(WorkerBoot.Desired("available",new Dictionary<string,object>{{"mode","release"}},true)=="release","A local enable overrode the Center release policy.");
        Assert(WorkerBoot.Desired("available",new Dictionary<string,object>{{"mode","stop"}},true)=="available","Stop-only policy incorrectly shut down the runtime.");
        foreach(string phase in new[]{"released","stopping","failed","waiting","suspended"})
            Assert(!WorkerBoot.CanAutoUpdate(new Dictionary<string,object>{{"status",phase},{"time",DateTime.UtcNow.ToString("o")}}),"Automatic updates would wake an inactive WSL environment: "+phase);
        Assert(WorkerBoot.CanAutoUpdate(new Dictionary<string,object>{{"status","online"},{"time",DateTime.UtcNow.ToString("o")}}),"Online unattended worker could not use the update queue.");
        Assert(!WorkerBoot.CanAutoUpdate(new Dictionary<string,object>{{"status","online"},{"time",DateTime.UtcNow.AddMinutes(-5).ToString("o")}}),"Stale online status could wake WSL for an automatic update.");
        int probes=0,starts=0,confirmations=0,delays=0;
        bool ready=DesktopRuntime.EnsureDocker(
            ()=>Task.FromResult(new Dictionary<string,object>{{"docker_ready",++probes>=3}}),
            state=>{confirmations++;return true;},()=>{starts++;return Task.FromResult(0);},message=>{},
            ()=>{delays++;return Task.FromResult(0);}).GetAwaiter().GetResult();
        Assert(ready&&probes==3&&starts==1&&confirmations==1&&delays==2,
            "Explicit compute activation did not start Docker and wait for WSL readiness.");
        ready=DesktopRuntime.EnsureDocker(
            ()=>Task.FromResult(new Dictionary<string,object>{{"docker_ready",true}}),
            state=>{throw new Exception("Ready Docker requested startup consent.");},
            ()=>{throw new Exception("Ready Docker was started again.");},message=>{}).GetAwaiter().GetResult();
        Assert(ready,"Already-ready Docker prevented compute activation.");
        starts=0;
        ready=DesktopRuntime.EnsureDocker(
            ()=>Task.FromResult(new Dictionary<string,object>{{"docker_ready",false}}),state=>false,
            ()=>{starts++;return Task.FromResult(0);},message=>{}).GetAwaiter().GetResult();
        Assert(!ready&&starts==0,"Canceled Docker startup still enabled compute.");
        bool timedOut=false;
        try {
            DesktopRuntime.EnsureDocker(
                ()=>Task.FromResult(new Dictionary<string,object>{{"docker_ready",false}}),state=>true,
                ()=>{starts++;return Task.FromResult(0);},message=>{},timeout:TimeSpan.Zero).GetAwaiter().GetResult();
        } catch(IOException){timedOut=true;}
        Assert(timedOut&&starts==1,"Unavailable Docker was incorrectly accepted after startup timeout.");
        probes=0;bool reported=false;
        try {
            DesktopRuntime.EnsureDocker(
                ()=>{probes++;return Task.FromResult(new Dictionary<string,object>{{"docker_ready",false}});},state=>true,
                ()=>Task.FromResult(0),message=>{},()=>Task.FromResult(0),startupFailure:()=>"sailor-ingest.sock startup failure").GetAwaiter().GetResult();
        }catch(IOException ex){reported=ex.Message.Contains("sailor-ingest.sock");}
        Assert(reported&&probes==2,"Known Docker startup failure was swallowed or retried until the generic timeout.");
        var dormant=DesktopRuntime.DockerStatus(()=>{throw new Exception("Missing engine invoked a daemon query.");},()=>false).GetAwaiter().GetResult();
        Assert(!App.Flag(dormant,"docker_ready"),"Missing Windows engine was called ready.");
        foreach(string info in new[]{"{}","{\"ID\":\"original\",\"OSType\":\"windows\"}","not json"})
            Assert(!App.Flag(DesktopRuntime.DockerStatus(()=>Task.FromResult(info),()=>true).GetAwaiter().GetResult(),"docker_ready"),"Unusable Windows engine was accepted.");
        Assert(App.Flag(DesktopRuntime.DockerStatus(()=>Task.FromResult("{\"ID\":\"original\",\"OSType\":\"linux\"}"),()=>true).GetAwaiter().GetResult(),"docker_ready"),"Windows-only Linux engine probe rejected a ready Docker.");
        var states=App.Json.Deserialize<Dictionary<string,object>[]>(File.ReadAllText(Path.Combine(folder,"worker-docker-fixture.json")));
        var queue=new Queue<Dictionary<string,object>>(states);int waiting=0;
        var connected=DesktopRuntime.WaitForWorkerDocker(()=>Task.FromResult(queue.Dequeue()),s=>waiting++,
            ()=>Task.FromResult(0)).GetAwaiter().GetResult();
        Assert(waiting==2&&queue.Count==0&&App.Text(connected,"docker_id")=="original-engine",
            "Windows engine readiness bypassed the real Ubuntu context/socket warmup.");
        bool integrationFailure=false;
        try {DesktopRuntime.WaitForWorkerDocker(()=>Task.FromResult(states[0]),s=>{},timeout:TimeSpan.Zero).GetAwaiter().GetResult();}
        catch(IOException ex){integrationFailure=ex.Message.Contains(App.Text(states[0],"detail"));}
        Assert(integrationFailure,"An unavailable Ubuntu integration was accepted or lost its diagnostic.");
    }
    static void DockerRecovery(string folder) {
        string root=Path.Combine(folder,"docker recovery");Directory.CreateDirectory(root);
        string secrets=Path.Combine(root,"docker-secrets-engine"),run=Path.Combine(root,"Docker","run");
        Directory.CreateDirectory(secrets);Directory.CreateDirectory(run);
        string engine=Path.Combine(secrets,"engine.sock"),ingest=Path.Combine(run,"sailor-ingest.sock");
        File.WriteAllText(engine,"socket marker");File.WriteAllText(ingest,"socket marker");
        File.WriteAllText(Path.Combine(secrets,"keep.txt"),"preserve whole directory");
        string persistence=Path.Combine(root,"Docker","wsl","data");Directory.CreateDirectory(persistence);
        File.WriteAllText(Path.Combine(persistence,"disk.vhdx"),"original docker data");
        Assert(!DesktopDockerRecovery.IsUnixSocket(engine),"A normal file was identified as a native AF_UNIX socket.");
        Assert(!DesktopDockerRecovery.IsUnixSocket(Path.Combine(run,"absent.sock")),"Missing socket requested recovery.");
        Assert(DesktopDockerRecovery.Prepare(root,()=>true).Count==0,"Normal files in a Docker runtime directory were moved.");
        Func<string,bool> socket=path=>File.Exists(path)&&File.ReadAllText(path)=="socket marker";
        Assert(DesktopDockerRecovery.Prepare(root,()=>false,socket).Count==0&&File.Exists(engine),"An active Docker runtime was relocated.");
        int checks=0;bool blocked=false;
        try{DesktopDockerRecovery.Prepare(root,()=>++checks==1,socket);}catch(IOException){blocked=true;}
        Assert(blocked&&File.Exists(engine)&&File.Exists(ingest),"Recovery did not recheck for a concurrent Docker start before moving files.");
        var moved=DesktopDockerRecovery.Prepare(root,()=>true,socket);
        Assert(moved.Count==2&&Directory.Exists(secrets)&&Directory.Exists(run),"Both known runtime directories were not recreated.");
        Assert(File.ReadAllText(Path.Combine(moved[0],"engine.sock"))=="socket marker"&&File.Exists(Path.Combine(moved[0],"keep.txt")),"Secrets runtime was not preserved intact.");
        Assert(File.Exists(Path.Combine(moved[1],"sailor-ingest.sock"))&&Directory.GetFileSystemEntries(run).Length==0,"Ingest runtime was not preserved and cleared for startup.");
        Assert(File.ReadAllText(Path.Combine(persistence,"disk.vhdx"))=="original docker data","Docker persistent data was touched.");
        File.WriteAllText(Path.Combine(run,"unrelated.sock"),"socket marker");
        Assert(DesktopDockerRecovery.Prepare(root,()=>true,socket).Count==0,"Unknown endpoints triggered a directory move.");
        File.WriteAllText(engine,"socket marker");var second=DesktopDockerRecovery.Prepare(root,()=>true,socket);
        Assert(second.Count==1&&second[0]!=moved[0]&&Directory.Exists(moved[0]),"A repeated recovery overwrote a previous preserved runtime.");
        string error=Path.Combine(root,"Docker","backend.error.json");
        File.WriteAllText(error,"rename sailor-ingest.sock: The file cannot be accessed by the system.");
        Assert(DesktopDockerRecovery.Failure(root,DateTime.UtcNow.AddMinutes(-1)).Contains("sailor-ingest.sock"),"Ingest startup cause was lost.");
        Assert(DesktopDockerRecovery.Failure(root,DateTime.UtcNow.AddMinutes(1))=="","An earlier failure poisoned a new startup.");
        File.WriteAllText(error,"unrelated startup failure");
        Assert(DesktopDockerRecovery.Failure(root,DateTime.UtcNow.AddMinutes(-1))=="","Unrelated errors triggered socket recovery instructions.");
        var retry=new DesktopRetrySchedule();var now=DateTime.UtcNow;
        Assert(retry.Ready("intent-a",now),"Initial policy could not start.");
        for(int i=0;i<8;i++) {
            retry.Failed(now);double seconds=(retry.Next-now).TotalSeconds;
            Assert(seconds==Math.Min(600,30*Math.Pow(2,Math.Min(i,5)))&&!retry.Ready("intent-a",now.AddSeconds(seconds-1)),"Restore retry did not back off or exceeded the limit.");
            now=retry.Next;Assert(retry.Ready("intent-a",now),"Restore stopped retrying after a failure.");
        }
        Assert(retry.Ready("intent-b",now.AddMinutes(-1)),"A new policy inherited an earlier policy's delay.");
        retry.Failed(now);retry.Completed();Assert(retry.Ready("intent-b",now),"Successful startup did not reset backoff.");
    }
    static void WorkerCompletion() {
        string package="/mnt/c/Package with spaces/\u7b97\u529b";
        foreach(string backend in new[]{"detached","systemd"}) {
            var stopped=Stopped();stopped["backend"]=backend;int calls=0;string[] observed=null;
            InstallerForm.CompleteWorkerInstallation(package,"0.4.0",stopped,argv=>{calls++;observed=argv;return Installed(stopped);});
            Assert(calls==1,"Stopped paired worker did not install its new backend exactly once.");
            string[] expected={package+"/Client-Worker.sh","install","--no-start","--backend",backend,
                "--config",(string)stopped["config"],"--service-root",(string)stopped["service_root"]};
            Assert(observed.Length==expected.Length,"Unexpected worker installation options.");
            for(int i=0;i<expected.Length;i++)Assert(observed[i]==expected[i],"Installer changed argv or split a configuration path: "+i);
            Assert((string)stopped["installed_version"]=="0.3.0rc5"&&!(bool)stopped["running"],"Installer mutated the stopped-state evidence.");
        }
        var defaults=Stopped();defaults.Remove("backend");defaults.Remove("service_root");
        InstallerForm.CompleteWorkerInstallation(package,"0.4.0",defaults,argv=>{
            Assert(argv.Length==7&&argv[4]=="detached","Legacy worker did not default to detached or omitted service root was invented.");return Installed(defaults);
        });
        var pep=Stopped();
        InstallerForm.CompleteWorkerInstallation(package,"0.4.1-rc.2",pep,argv=>Installed(pep,"0.4.1rc2"));assertions++;
        foreach(bool absent in new[]{true,false}) {
            var unpaired=Stopped();if(absent)unpaired.Remove("config");else unpaired["config"]="";int calls=0;
            InstallerForm.CompleteWorkerInstallation(package,"0.4.0",unpaired,argv=>{calls++;throw new Exception("Unpaired worker invoked its installer.");});
            Assert(calls==0,"First-time unpaired installation started worker setup.");
        }
        foreach(var unsafeState in new[] {
            new Dictionary<string,object>(),
            new Dictionary<string,object>{{"running",true},{"ready_for_install",true}},
            new Dictionary<string,object>{{"running",false},{"ready_for_install",false}},
            new Dictionary<string,object>{{"running","false"},{"ready_for_install",true}},
            new Dictionary<string,object>{{"running",false},{"ready_for_install","true"}}
        }) {
            int calls=0;Reject(()=>InstallerForm.CompleteWorkerInstallation(package,"0.4.0",unsafeState,argv=>{calls++;return Installed(Stopped());}),
                "Unverified worker state allowed installation.");Assert(calls==0,"Unsafe worker invoked the install command.");
        }
        var unknownBackend=Stopped();unknownBackend["backend"]="unknown";int unknownCalls=0;
        Reject(()=>InstallerForm.CompleteWorkerInstallation(package,"0.4.0",unknownBackend,argv=>{unknownCalls++;return Installed(unknownBackend);}),
            "Unknown original service backend was replaced.");Assert(unknownCalls==0,"Unknown service backend invoked an installer.");
        foreach(string version in new[]{"0.3.0rc5","unknown","","0.4.1"}) {
            var stopped=Stopped();Reject(()=>InstallerForm.CompleteWorkerInstallation(package,"0.4.0",stopped,argv=>Installed(stopped,version)),
                "Old, absent, unknown or unexpected backend version was reported as updated.");
        }
        foreach(string state in new[]{"failed","error","selection_required","pairing_required","running","unknown",""}) {
            var stopped=Stopped();var result=Installed(stopped);result["status"]=state;
            Reject(()=>InstallerForm.CompleteWorkerInstallation(package,"0.4.0",stopped,argv=>result),"Unconfirmed status was reported as an installed stopped worker: "+state);
        }
        foreach(object running in new object[]{true,"false",null}) {
            var stopped=Stopped();var result=Installed(stopped);if(running==null)result.Remove("running");else result["running"]=running;
            Reject(()=>InstallerForm.CompleteWorkerInstallation(package,"0.4.0",stopped,argv=>result),"Missing, unknown or running process state was accepted.");
        }
        foreach(string identity in new[]{"config","node_id"}) {
            foreach(bool missing in new[]{false,true}) {
                var stopped=Stopped();var result=Installed(stopped);if(missing)result.Remove(identity);else result[identity]="different";
                Reject(()=>InstallerForm.CompleteWorkerInstallation(package,"0.4.0",stopped,argv=>result),"Worker installation changed or forgot the existing "+identity);
            }
        }
        var original=Stopped();bool propagated=false;
        try{InstallerForm.CompleteWorkerInstallation(package,"0.4.0",original,argv=>{throw new IOException("simulated WSL failure");});}
        catch(IOException){propagated=true;}
        Assert(propagated,"WSL installation failure was swallowed.");
        Reject(()=>InstallerForm.CompleteWorkerInstallation(package,"0.4.0",null,argv=>Installed(original)),"Null readiness state was accepted.");
        Reject(()=>InstallerForm.CompleteWorkerInstallation(package,"0.4.0",original,argv=>null),"Null installation result was reported successful.");
    }
    static void InstallerWiring() {
        var method=typeof(InstallerForm).GetMethod("Install",BindingFlags.NonPublic|BindingFlags.Static);
        var opcodes=new Dictionary<short,OpCode>();
        foreach(var field in typeof(OpCodes).GetFields(BindingFlags.Public|BindingFlags.Static)) {
            var opcode=(OpCode)field.GetValue(null);opcodes[opcode.Value]=opcode;
        }
        byte[] code=method.GetMethodBody().GetILAsByteArray();int verify=-1,complete=-1,version=-1,write=-1;
        for(int offset=0;offset<code.Length;) {
            int position=offset;short key=code[offset++];if(key==0xfe)key=unchecked((short)(0xfe00|code[offset++]));
            OpCode opcode=opcodes[key];int size;
            switch(opcode.OperandType) {
                case OperandType.InlineNone:size=0;break;
                case OperandType.ShortInlineBrTarget:case OperandType.ShortInlineI:case OperandType.ShortInlineVar:size=1;break;
                case OperandType.InlineVar:size=2;break;
                case OperandType.InlineI8:case OperandType.InlineR:size=8;break;
                case OperandType.InlineSwitch:size=4+4*BitConverter.ToInt32(code,offset);break;
                default:size=4;break;
            }
            if(opcode.OperandType==OperandType.InlineMethod&&(opcode==OpCodes.Call||opcode==OpCodes.Callvirt)) {
                var called=method.Module.ResolveMethod(BitConverter.ToInt32(code,offset));
                if(called.DeclaringType==typeof(InstallerForm)&&called.Name=="VerifyBackendStopped")verify=position;
                if(called.DeclaringType==typeof(InstallerForm)&&called.Name=="CompleteWorkerInstallation")complete=position;
                if(called.DeclaringType==typeof(App)&&called.Name=="SaveSettings"&&write<0)write=position;
            }
            if(opcode==OpCodes.Ldstr&&method.Module.ResolveString(BitConverter.ToInt32(code,offset))=="installed_version")version=position;
            offset+=size;
        }
        Assert(verify>=0&&complete>verify&&version>complete&&write>version,
            "Real installer must verify stopped state, install the WSL backend, then record installed_version and write settings.");
    }
    sealed class MemoryFixture {
        internal readonly List<string> Calls=new List<string>();
        internal string Inventory="Ubuntu\r\ndocker-desktop\r\n",After="",Identity="owned-daemon",Containers="",DesktopStatus="stopped";
        internal string RegistryName="",RegistryComponent="",InspectedId=null;
        internal bool FailStop,FailInfo,ContainerKeepsRunning;int inventories;
        internal Task<string> Run(int timeout,string executable,string[] argv) {
            string file=Path.GetFileName(executable);Calls.Add(file+" "+String.Join(" ",argv));
            if(file=="wsl.exe") {
                if(argv[0]=="--list")return Task.FromResult(inventories++==0?Inventory:After);
                if(argv[0]=="--shutdown"||argv[0]=="--terminate")return Task.FromResult("");
            } else {
                if(argv[0]=="--context"&&argv[2]=="info") {if(FailInfo)throw new IOException("daemon unavailable");return Task.FromResult(Identity);}
                if(argv[0]=="--context"&&argv[2]=="ps") {
                    if(argv[3]=="-q")return Task.FromResult(Containers);
                    var rows=new List<string>();
                    foreach(string id in Containers.Split(new[]{'\r','\n',' '},StringSplitOptions.RemoveEmptyEntries))
                        rows.Add(App.Json.Serialize(new Dictionary<string,object>{{"ID",id},{"Names",RegistryName.Length>0?RegistryName:"other-project"},{"Image","registry:3"}}));
                    return Task.FromResult(String.Join("\n",rows));
                }
                if(argv[0]=="--context"&&argv[2]=="inspect")return Task.FromResult(App.Json.Serialize(new object[]{
                    new Dictionary<string,object>{{"Id",InspectedId??argv[3]},{"Name","/"+RegistryName},{"Config",new Dictionary<string,object>{
                        {"Labels",new Dictionary<string,object>{{"expman.component",RegistryComponent}}}}}}}));
                if(argv[0]=="--context"&&argv[2]=="stop") {
                    if(!ContainerKeepsRunning)Containers=Containers.Replace(argv[argv.Length-1],"").Trim();
                    return Task.FromResult(argv[argv.Length-1]);
                }
                if(argv[0]=="desktop"&&argv[1]=="status")return Task.FromResult("{\"Status\":\""+DesktopStatus+"\"}");
                if(argv[0]=="desktop"&&argv[1]=="stop") {if(FailStop)throw new IOException("unsupported stop CLI");return Task.FromResult("");}
            }
            throw new Exception("Unexpected memory-release command: "+Calls[Calls.Count-1]);
        }
        internal string Release(Dictionary<string,object> state,bool explicitClose) {
            return DesktopRuntime.Release("Ubuntu",state,explicitClose,Run).GetAwaiter().GetResult();
        }
        internal bool Called(string suffix) {return Calls.Exists(call=>call.EndsWith(suffix,StringComparison.Ordinal));}
    }
    static Dictionary<string,object> IdleRuntime(bool otherProcesses=false) {
        return new Dictionary<string,object>{{"can_stop_docker",true},{"can_terminate_wsl",!otherProcesses},
            {"docker_id","owned-daemon"},{"docker_ready",true},{"agents_stopped",true}};
    }
    sealed class WorkerReleaseFixture {
        internal readonly MemoryFixture Native=new MemoryFixture();
        internal readonly List<string> Commands=new List<string>();
        internal readonly Queue<Dictionary<string,object>> Statuses=new Queue<Dictionary<string,object>>();
        internal bool Consent=true,FailInspection,MissingInspection;
        internal Dictionary<string,object> Inspection;
        internal int Prompts,StoppedCallbacks;
        internal Func<Task> Delay=()=>Task.FromResult(true);
        internal WorkerReleaseFixture() {
            Statuses.Enqueue(new Dictionary<string,object>{{"running",true},{"status","online"}});
            Statuses.Enqueue(new Dictionary<string,object>{{"running",true},{"status","shutting_down"}});
            Statuses.Enqueue(new Dictionary<string,object>{{"running",false},{"status","stopped"}});
        }
        internal Task<Dictionary<string,object>> Command(string action) {
            Commands.Add(action);
            if(action=="status")return Task.FromResult(Statuses.Dequeue());
            if(action=="deactivate")return Task.FromResult(new Dictionary<string,object>{{"running",true},{"status","shutting_down"}});
            if(action=="runtime-release") {
                Assert(StoppedCallbacks==1&&Statuses.Count==0,"Resource inspection preceded confirmed worker shutdown and dormancy.");
                if(FailInspection)throw new IOException("inspection unavailable");
                return Task.FromResult(MissingInspection?null:Inspection??IdleRuntime(true));
            }
            throw new Exception("Unified worker stop invoked an unrelated command: "+action);
        }
        internal Task<Dictionary<string,object>> Prepare() {
            return DesktopRuntime.PrepareWorkerRelease("Ubuntu",Command,()=>{Prompts++;return Consent;},null,
                ()=>{StoppedCallbacks++;Commands.Add("dormant");},Native.Run,Delay);
        }
    }
    static void ComputeControlReceipts() {
        var desired=new Dictionary<string,object>{{"mode","release"},{"revision",3},{"source","local"},{"until",null},{"reason","gaming"}};
        var state=new Dictionary<string,object>{{"running",true},{"availability",desired}};
        Assert(DesktopRuntime.ComputeState(state).Contains("\u5c1a\u672a\u786e\u8ba4"),"Policy intent masqueraded as a completed release.");
        var receipt=new Dictionary<string,object>{{"phase","stopping"},{"policy",new Dictionary<string,object>(desired)},{"resources_released",false},{"experiments_stopped",false},{"detail","saving"}};
        state["compute_control"]=receipt;
        Assert(DesktopRuntime.ComputeState(state).StartsWith("\u6b63\u5728\u4fdd\u5b58"),"Saving state claimed resource release.");
        receipt["phase"]="released";
        Assert(DesktopRuntime.ComputeState(state).StartsWith("\u7b49\u5f85\u6267\u884c\u6838\u9a8c"),"Incomplete release flags were accepted.");
        receipt["resources_released"]=true;receipt["experiments_stopped"]=true;
        Assert(DesktopRuntime.ComputeState(state).StartsWith("\u8d44\u6e90\u5df2\u91ca\u653e"),"Verified training release was not shown.");
        receipt["policy"]=new Dictionary<string,object>(desired){{"extra",true}};
        ((Dictionary<string,object>)receipt["policy"])["reason"]="old request";
        Assert(DesktopRuntime.ComputeState(state).Contains("\u5c1a\u672a\u786e\u8ba4"),"An old receipt verified a different request.");
        receipt["policy"]=new Dictionary<string,object>(desired);state["running"]=false;
        Assert(DesktopRuntime.ComputeState(state).StartsWith("\u4e0a\u6b21\u56de\u62a5"),"Stopped controller claimed current execution proof.");
    }
    static void UnifiedWorkerRelease() {
        var active=new WorkerReleaseFixture();var ready=active.Prepare().GetAwaiter().GetResult();
        Assert(active.Prompts==1&&active.StoppedCallbacks==1,"Active compute did not use one stop confirmation and become dormant.");
        Assert(String.Join(",",active.Commands)=="status,deactivate,status,status,dormant,runtime-release",
            "Unified stop skipped saving, completion verification or resource inspection.");
        Assert(DesktopRuntime.NeedsOtherProcessConfirmation(ready),"Other Ubuntu sessions bypassed release confirmation.");
        var gate=new TaskCompletionSource<bool>();var draining=new WorkerReleaseFixture{Delay=()=>gate.Task};
        var pending=draining.Prepare();
        Assert(!pending.IsCompleted&&draining.StoppedCallbacks==0&&!draining.Commands.Contains("runtime-release"),
            "WSL release began while experiment save/stop was still pending.");
        gate.SetResult(true);pending.GetAwaiter().GetResult();
        Assert(draining.StoppedCallbacks==1,"Completed graceful stop did not proceed to resource release.");
        var canceled=new WorkerReleaseFixture{Consent=false};
        Assert(canceled.Prepare().GetAwaiter().GetResult()==null,"Declining stop did not cancel the unified flow.");
        Assert(canceled.StoppedCallbacks==0&&canceled.Commands.Count==1&&canceled.Native.Calls.Count==1,
            "Canceled deactivation changed the worker or Docker/WSL runtime.");
        var retry=new WorkerReleaseFixture();retry.Statuses.Clear();
        for(int i=0;i<2;i++)retry.Statuses.Enqueue(new Dictionary<string,object>{{"running",false},{"status","stopped"}});
        retry.Prepare().GetAwaiter().GetResult();
        Assert(retry.Prompts==0&&retry.Commands.Contains("runtime-release"),"Already deactivated compute could not retry release without another stop prompt.");
        var closed=new WorkerReleaseFixture();closed.Native.Inventory="docker-desktop\n";
        var closedState=closed.Prepare().GetAwaiter().GetResult();
        Assert(closed.StoppedCallbacks==1&&closed.Commands.Count==1&&closed.Commands[0]=="dormant"&&closed.Prompts==0,
            "Retrying a stopped Ubuntu launched its worker command transport.");
        Assert(App.Flag(closedState,"can_terminate_wsl")&&!DesktopRuntime.NeedsOtherProcessConfirmation(closedState),
            "Stopped Ubuntu unnecessarily asked to close other sessions.");
        Assert(closed.Native.Calls.Count==3&&!closed.Native.Calls.Exists(call=>call.Contains("--exec")),
            "Stopped Ubuntu was awakened during Docker inspection.");
        var offline=new WorkerReleaseFixture();offline.Native.Inventory="";offline.Native.FailInfo=true;
        var offlineState=offline.Prepare().GetAwaiter().GetResult();
        Assert(!DesktopRuntime.NeedsOtherProcessConfirmation(offlineState),"Already stopped Ubuntu asked for unrelated session consent when Docker was disconnected.");
        foreach(var failure in new[] {
            new Dictionary<string,object>{{"running",false},{"status","exit_failed"},{"detail","save failed"}},
            new Dictionary<string,object>{{"running",false},{"status","failed"}},
            new Dictionary<string,object>{{"status","stopped"}}
        }) {
            var rejected=new WorkerReleaseFixture();rejected.Statuses.Clear();
            rejected.Statuses.Enqueue(new Dictionary<string,object>{{"running",true},{"status","online"}});
            rejected.Statuses.Enqueue(failure);bool failed=false;
            try{rejected.Prepare().GetAwaiter().GetResult();}catch(IOException){failed=true;}catch(InvalidDataException){failed=true;}
            Assert(failed&&rejected.StoppedCallbacks==0&&!rejected.Commands.Contains("runtime-release"),
                "Failed or unverified shutdown allowed marking compute stopped and releasing WSL.");
        }
        var inspectionFailure=new WorkerReleaseFixture{FailInspection=true};bool inspectionFailed=false;
        try{inspectionFailure.Prepare().GetAwaiter().GetResult();}catch(IOException){inspectionFailed=true;}
        Assert(inspectionFailed&&inspectionFailure.StoppedCallbacks==1,"Resource inspection failure lost the already stopped worker state.");
        var missingInspection=new WorkerReleaseFixture{MissingInspection=true};bool missingFailed=false;
        try{missingInspection.Prepare().GetAwaiter().GetResult();}catch(InvalidDataException){missingFailed=true;}
        Assert(missingFailed&&missingInspection.StoppedCallbacks==1,"Missing resource inspection was mistaken for canceled or successful release.");
        var blocked=IdleRuntime(true);blocked["can_stop_docker"]=false;
        Assert(!DesktopRuntime.NeedsOtherProcessConfirmation(blocked),"Other live containers offered a force-close confirmation.");
        var supervised=IdleRuntime(true);supervised["agents_stopped"]=false;
        Assert(!DesktopRuntime.NeedsOtherProcessConfirmation(supervised),"Another live agent offered a force-close confirmation.");
        var disconnected=IdleRuntime(true);disconnected["docker_ready"]=false;disconnected["can_stop_docker"]=false;
        Assert(DesktopRuntime.NeedsOtherProcessConfirmation(disconnected),"Disconnected Docker hid other Ubuntu sessions from confirmation.");
    }
    static void MemoryRelease() {
        var inactive=new MemoryFixture();
        var inactiveState=DesktopRuntime.InspectStoppedDistribution(inactive.Run).GetAwaiter().GetResult();
        Assert(App.Flag(inactiveState,"can_stop_docker")&&App.Flag(inactiveState,"agents_stopped"),"Stopped Ubuntu could not release a verified idle Windows Docker.");
        Assert(inactive.Calls.Count==2&&!inactive.Calls.Exists(call=>call.StartsWith("wsl.exe ")),"Inspecting a stopped Ubuntu woke WSL.");
        var inactiveBusy=new MemoryFixture{Containers=new string('a',64)};
        var busyState=DesktopRuntime.InspectStoppedDistribution(inactiveBusy.Run).GetAwaiter().GetResult();
        Assert(App.Flag(busyState,"docker_ready")&&!App.Flag(busyState,"can_stop_docker"),"Stopped Ubuntu inspection ignored another live container.");
        var inactiveOffline=new MemoryFixture{FailInfo=true};
        var offlineState=DesktopRuntime.InspectStoppedDistribution(inactiveOffline.Run).GetAwaiter().GetResult();
        Assert(!App.Flag(offlineState,"docker_ready")&&!App.Flag(offlineState,"can_stop_docker"),"Unavailable Windows Docker was reported as verified idle.");
        var automatic=new MemoryFixture();automatic.Release(IdleRuntime(true),false);
        Assert(automatic.Called("desktop stop"),"Automatic release did not stop a verified idle Docker.");
        Assert(!automatic.Calls.Exists(call=>call.StartsWith("wsl.exe ")),"Automatic release closed Ubuntu despite its other user processes.");
        var full=new MemoryFixture();string fullDetail=full.Release(IdleRuntime(true),true);
        Assert(full.Called("wsl.exe --shutdown")&&!full.Called("wsl.exe --terminate Ubuntu"),"Explicit release did not shut down the otherwise idle WSL VM.");
        Assert(full.Calls[full.Calls.Count-1]=="wsl.exe --list --running --quiet","Release did not verify closure without waking WSL.");
        Assert(fullDetail.Contains("Center"),"Memory release omitted that Center remains available.");
        var other=new MemoryFixture{Inventory="Ubuntu\nDebian\ndocker-desktop\n",After="Debian\n"};other.Release(IdleRuntime(true),true);
        Assert(other.Called("wsl.exe --terminate Ubuntu")&&!other.Called("wsl.exe --shutdown"),"Explicit memory release shut down another WSL distribution.");
        var unknown=new MemoryFixture{DesktopStatus="running",After="docker-desktop\n"};
        var disconnected=new Dictionary<string,object>{{"can_stop_docker",false},{"can_terminate_wsl",false},{"docker_ready",false},{"agents_stopped",true}};
        unknown.Release(disconnected,true);
        Assert(unknown.Called("wsl.exe --terminate Ubuntu")&&!unknown.Called("wsl.exe --shutdown"),"Unverified Docker authorized global WSL shutdown.");
        Assert(!unknown.Called("desktop stop"),"Disconnected Docker was stopped without container verification.");
        var alreadyOff=new MemoryFixture();alreadyOff.Release(disconnected,true);
        Assert(alreadyOff.Called("desktop status --format json")&&alreadyOff.Called("wsl.exe --shutdown"),"Already-stopped Docker prevented reclaiming the WSL VM.");
        Assert(!alreadyOff.Called("desktop stop")&&!alreadyOff.Calls.Exists(call=>call.Contains(" info ")),"Memory release started or reconnected an already-stopped Docker.");
        var noConsent=new MemoryFixture();noConsent.Release(disconnected,false);
        Assert(noConsent.Calls.Count==0,"Disconnected runtime was closed without explicit consent.");
        var live=new MemoryFixture();var busy=IdleRuntime();busy["can_stop_docker"]=false;live.Release(busy,true);
        Assert(live.Calls.Count==0,"Other running containers were ignored by explicit memory release.");
        var agent=new MemoryFixture();var supervised=IdleRuntime(true);supervised["agents_stopped"]=false;agent.Release(supervised,true);
        Assert(agent.Calls.Count==0,"Explicit release ignored another live compute agent.");
        foreach(bool changedIdentity in new[]{true,false}) {
            var race=new MemoryFixture();if(changedIdentity)race.Identity="different-daemon";else race.Containers="new-live-container";
            race.Release(IdleRuntime(),true);
            Assert(!race.Called("desktop stop")&&!race.Calls.Exists(call=>call.StartsWith("wsl.exe ")),"Changed Docker identity or new containers did not block VM shutdown.");
        }
        var unreadable=new MemoryFixture{FailInfo=true};unreadable.Release(IdleRuntime(),true);
        Assert(!unreadable.Calls.Exists(call=>call.StartsWith("wsl.exe ")),"Failed Docker recheck allowed closing Ubuntu.");
        var oldDocker=new MemoryFixture{FailStop=true,After="docker-desktop\n"};oldDocker.Release(IdleRuntime(),true);
        Assert(oldDocker.Called("wsl.exe --terminate Ubuntu")&&!oldDocker.Called("wsl.exe --shutdown"),"Unsupported Docker stop CLI allowed global WSL shutdown.");
        var restarted=new MemoryFixture{After="Ubuntu\n"};string restartedDetail=restarted.Release(IdleRuntime(),true);
        Assert(restartedDetail!=fullDetail,"An immediate restart by another application was reported as successful memory release.");
        foreach(var fixture in new[]{automatic,full,other,unknown,alreadyOff,noConsent,live,agent,unreadable,oldDocker,restarted})
            Assert(!fixture.Calls.Exists(call=>call.Contains("--exec")||call.Contains("--unregister")||call.Contains(" desktop start")||call.Contains(" wsl.exe -d")),"Memory release launched WSL/Docker or removed a distribution.");
    }
    static void RegistryAndContainerRelease() {
        string id=new string('a',64),other=new string('b',64);
        var legacy=new WorkerReleaseFixture{Inspection=IdleRuntime()};legacy.Inspection["can_stop_docker"]=false;
        legacy.Native.Containers=id;legacy.Native.RegistryName="expman-harness-registry";legacy.Native.RegistryComponent="harness-registry";
        var legacyState=legacy.Prepare().GetAwaiter().GetResult();
        Assert(App.Flag(legacyState,"can_stop_docker")&&legacy.Native.Called("stop --time 10 "+id),"Old WSL backend's registry blocker could not be repaired by the Windows release path.");
        var unidentified=new WorkerReleaseFixture{Inspection=IdleRuntime()};unidentified.Inspection["can_stop_docker"]=false;unidentified.Inspection.Remove("docker_id");
        bool refused=false;try{unidentified.Prepare().GetAwaiter().GetResult();}catch(InvalidDataException){refused=true;}
        Assert(refused&&unidentified.Native.Calls.Count==1,"Missing WSL Docker identity authorized native container cleanup.");
        foreach(string name in new[]{"expman-worker-registry","expman-harness-registry"}) {
            var owned=new MemoryFixture{Containers=id,RegistryName=name,RegistryComponent=name=="expman-worker-registry"?"worker-registry":"harness-registry"};
            var state=DesktopRuntime.InspectStoppedDistribution(owned.Run).GetAwaiter().GetResult();
            Assert(App.Flag(state,"can_stop_docker")&&owned.Called("stop --time 10 "+id),"ExLab's own registry blocked release or was stopped without its immutable ID.");
            string detail=owned.Release(state,true);
            Assert(App.Flag(state,"resources_released")&&owned.Called("wsl.exe --shutdown"),"Owned registry cleanup did not proceed to verified Docker/WSL shutdown.");
            Assert(owned.Called("desktop status --format json"),"Docker stop was not verified.");
        }
        foreach(bool replaced in new[]{false,true}) {
            var impostor=new MemoryFixture{Containers=id,RegistryName="expman-harness-registry",RegistryComponent=replaced?"harness-registry":"unrelated",InspectedId=replaced?other:null};
            var state=DesktopRuntime.InspectStoppedDistribution(impostor.Run).GetAwaiter().GetResult();
            Assert(!App.Flag(state,"can_stop_docker")&&!impostor.Calls.Exists(call=>call.Contains(" stop --time ")),"Registry name, wrong labels or changed identity authorized a stop.");
            Assert(App.Text(state,"detail").Contains("expman-harness-registry"),"Remaining blocker omitted its container name.");
        }
        var busy=new MemoryFixture{Containers=id};var busyState=DesktopRuntime.InspectStoppedDistribution(busy.Run).GetAwaiter().GetResult();
        Assert(DesktopRuntime.ContainerIds(busyState).Count==1,"Named external container had no explicit stop choice.");
        busy.Calls.Clear();busy.Release(busyState,false);
        Assert(busy.Calls.Count==0&&!App.Flag(busyState,"resources_released"),"Automatic exit stopped an unrelated container or claimed release.");
        DesktopRuntime.Release("Ubuntu",busyState,true,busy.Run,new[]{id}).GetAwaiter().GetResult();
        Assert(busy.Called("stop --time 20 "+id)&&busy.Called("desktop stop")&&busy.Called("wsl.exe --shutdown")&&App.Flag(busyState,"resources_released"),"Explicitly approved container did not stop and release Docker/WSL.");
        foreach(bool identityChanged in new[]{false,true}) {
            var race=new MemoryFixture{Containers=id};var state=DesktopRuntime.InspectStoppedDistribution(race.Run).GetAwaiter().GetResult();race.Calls.Clear();
            if(identityChanged)race.Identity="new-daemon";else race.Containers=id+"\n"+other;
            DesktopRuntime.Release("Ubuntu",state,true,race.Run,new[]{id}).GetAwaiter().GetResult();
            Assert(!race.Calls.Exists(call=>call.Contains(" stop --time ")||call.Contains("desktop stop")||call.StartsWith("wsl.exe ")),"Stale approval stopped a changed daemon or a newly created container.");
        }
        var unauthorized=new MemoryFixture{Containers=id};var unauthorizedState=DesktopRuntime.InspectStoppedDistribution(unauthorized.Run).GetAwaiter().GetResult();unauthorized.Calls.Clear();
        DesktopRuntime.Release("Ubuntu",unauthorizedState,true,unauthorized.Run,new[]{other}).GetAwaiter().GetResult();
        Assert(unauthorized.Calls.Count==0,"An ID never shown in confirmation was allowed to stop.");
        var lingering=new MemoryFixture{Containers=id,ContainerKeepsRunning=true};var lingeringState=DesktopRuntime.InspectStoppedDistribution(lingering.Run).GetAwaiter().GetResult();lingering.Calls.Clear();
        DesktopRuntime.Release("Ubuntu",lingeringState,true,lingering.Run,new[]{id}).GetAwaiter().GetResult();
        Assert(!App.Flag(lingeringState,"resources_released")&&!lingering.Called("desktop stop"),"Unverified container stop claimed release or shut down Docker.");
        var stillRunning=new MemoryFixture{DesktopStatus="running",After="docker-desktop\n"};var idle=IdleRuntime();
        stillRunning.Release(idle,true);
        Assert(!App.Flag(idle,"resources_released")&&!stillRunning.Called("wsl.exe --shutdown"),"Docker CLI success alone claimed all memory freed.");
    }
    static void HostControl(string folder) {
        string path=Path.Combine(folder,"host-control-test.json");
        var host=new DesktopHostControl(path);
        Assert(!host.Linked,"Unconfigured host was linked.");
        var info=new Dictionary<string,object>{{"node_id","fixture"},{"hub_url","http://127.0.0.1:8765"},{"token",new string('x',32)}};
        host.Connect(info,"Ubuntu");
        Assert(host.Linked&&host.Distribution=="Ubuntu","Host credential binding was not retained.");
        var partial=new Dictionary<string,object>{{"resources_released",true},{"agents_stopped",true},{"docker_stopped",true},{"wsl_stopped",false}};
        bool rejected=false;try{host.Observe(new string('a',64),"released","partial",partial);}catch(InvalidDataException){rejected=true;}
        Assert(rejected,"Training or Docker-only release was accepted as full release.");
        partial["wsl_stopped"]=true;host.Observe(new string('a',64),"released","verified",partial);
        var restored=new DesktopHostControl(path);
        Assert(restored.Linked&&App.Flag(restored.Report,"resources_released"),"Host connection and bound receipt did not survive restart.");
        Assert(DesktopHostControl.RuntimeClosed(()=>Task.FromResult(""),()=>Task.FromResult(true)).GetAwaiter().GetResult(),"Closed VM was not recognized.");
        Assert(!DesktopHostControl.RuntimeClosed(()=>Task.FromResult("Ubuntu\n"),()=>Task.FromResult(true)).GetAwaiter().GetResult(),"Running Ubuntu was called released.");
        Assert(!DesktopHostControl.RuntimeClosed(()=>Task.FromResult("docker-desktop\n"),()=>Task.FromResult(true)).GetAwaiter().GetResult(),"Running Docker was called released.");
        Assert(!DesktopHostControl.RuntimeClosed(()=>Task.FromResult("Debian\n"),()=>Task.FromResult(true)).GetAwaiter().GetResult(),"Another running WSL was called fully released.");
        Assert(!DesktopHostControl.RuntimeClosed(()=>Task.FromResult(""),()=>Task.FromResult(false)).GetAwaiter().GetResult(),"WSL-only closure masqueraded as Docker closure.");
        var activation=new Dictionary<string,object>{{"mode","available"}};
        Assert(!DesktopHostControl.ShouldActivate(activation,false,false),"An available policy powered on a dormant Worker.");
        Assert(DesktopHostControl.ShouldActivate(activation,false,true),"Timed Center release lost automatic restore.");
        activation["activation_revision"]=7;
        Assert(DesktopHostControl.ShouldActivate(activation,false,false)&&DesktopHostControl.Activation(activation)==7,
            "An explicit Center command did not activate a cold Worker.");
        Assert(!DesktopHostControl.ShouldActivate(activation,true,false),"Remote enable bypassed a local Windows hold.");
        activation["mode"]="drain";
        Assert(!DesktopHostControl.ShouldActivate(activation,false,false),"A stale activation bypassed a changed policy.");
        File.Delete(path);
    }
    static void WorkerRestoreReadiness(string folder) {
        // Consume the Python producer's real protocol. Synthetic "running"
        // statuses previously hid the failure for healthy "online" workers.
        var produced=App.Json.Deserialize<Dictionary<string,object>[]>(File.ReadAllText(Path.Combine(folder,"worker-status-protocol.json")));
        Assert(App.Text(produced[1],"status")=="offline"&&App.Text(produced[2],"status")=="online","Worker status fixture does not use the real producer.");
        var states=new Queue<Dictionary<string,object>>(produced);
        int seen=0,delays=0;
        var ready=DesktopRuntime.WaitForWorkerReady(()=>Task.FromResult(states.Dequeue()),s=>seen++,
            ()=>{delays++;return Task.FromResult(0);}).GetAwaiter().GetResult();
        Assert(App.Flag(ready,"online")&&seen==3&&delays==2,"Docker readiness or a preparing process was mistaken for restored compute.");
        var legacy=new Dictionary<string,object>{{"status","running"},{"running",true},{"online",true}};
        Assert(DesktopRuntime.WaitForWorkerReady(()=>Task.FromResult(legacy),s=>{}).GetAwaiter().GetResult()==legacy,"Legacy running status lost compatibility.");
        var stale=new Dictionary<string,object>{{"status","online"},{"running",false},{"online",true},{"detail","Connected to controller"}};
        bool rejected=false;
        try{DesktopRuntime.WaitForWorkerReady(()=>Task.FromResult(stale),s=>{},timeout:TimeSpan.Zero).GetAwaiter().GetResult();}
        catch(IOException){rejected=true;}
        Assert(rejected,"A previous online report without a live owner was accepted.");
        bool failed=false;
        try {DesktopRuntime.WaitForWorkerReady(()=>Task.FromResult(new Dictionary<string,object>{
            {"status","failed"},{"running",false},{"detail","WSL integration failed"}}),s=>{}).GetAwaiter().GetResult();}
        catch(IOException ex){failed=ex.Message=="WSL integration failed";}
        Assert(failed,"Asynchronous Worker startup failure was called a successful restore.");
        failed=false;
        try {DesktopRuntime.WaitForWorkerReady(()=>Task.FromResult(new Dictionary<string,object>{
            {"status","offline"},{"running",true},{"online",false}}),s=>{},timeout:TimeSpan.Zero).GetAwaiter().GetResult();}
        catch(IOException){failed=true;}
        Assert(failed,"An offline Worker was accepted after its readiness timeout.");
    }
    static async Task HostHeartbeatDuringRestore() {
        var loop=new DesktopHostLoop();var pending=new TaskCompletionSource<bool>();
        int beats=0,starts=0,errors=0;bool allowed=true;
        var desired=new Dictionary<string,object>{{"mode","available"}};
        Func<Task<Dictionary<string,object>>> sync=()=>{beats++;return Task.FromResult(desired);};
        Func<Dictionary<string,object>,Task> restore=request=>{starts++;return pending.Task;};
        await loop.Tick(sync,restore,()=>allowed,error=>errors++);
        Assert(loop.Applying&&starts==1&&!loop.Operation.IsCompleted,"Slow restore was not started independently.");
        for(int i=0;i<20;i++)await loop.Tick(sync,restore,()=>allowed,error=>errors++);
        Assert(beats==21&&starts==1,"Docker startup blocked Windows heartbeats or started duplicate restores.");
        allowed=false;pending.SetResult(true);await loop.Operation;
        await loop.Tick(sync,restore,()=>allowed,error=>errors++);
        Assert(!loop.Applying&&beats==22&&starts==1,"Busy runtime prevented heartbeat or allowed a new operation.");
        allowed=true;
        await loop.Tick(sync,request=>{throw new IOException("restore failed");},()=>allowed,error=>errors++);
        await loop.Operation;
        Assert(errors==1&&!loop.Applying,"A failed operation stranded the Windows control loop.");
        await loop.Tick(sync,request=>{starts++;return Task.FromResult(0);},()=>allowed,error=>errors++);
        Assert(beats==24&&starts==2,"Restore failure prevented subsequent heartbeats and operations.");
        var gated=new TaskCompletionSource<Dictionary<string,object>>();
        Task first=loop.Tick(()=>gated.Task,restore,()=>false,error=>errors++);
        await loop.Tick(()=>{throw new Exception("Duplicate heartbeat");},restore,()=>false,error=>errors++);
        gated.SetResult(desired);await first;
    }
    static int Main(string[] args) {
        if(args.Length==1&&args[0]=="--boot-test-hold") {
            string release=Path.Combine(Environment.GetEnvironmentVariable("LOCALAPPDATA"),"release-hold");
            var until=DateTime.UtcNow.AddSeconds(30);
            while(!File.Exists(release)&&DateTime.UtcNow<until)Thread.Sleep(100);
            return 0;
        }
        if(Path.GetFileName(Assembly.GetExecutingAssembly().Location)=="wsl.exe") {
            if(args[0]=="--probe-ok"){Console.WriteLine("ok");return 0;}
            if(args[0]=="--probe-child"){Thread.Sleep(12000);return 0;}
            using(var child=Process.Start(new ProcessStartInfo(Assembly.GetExecutingAssembly().Location,"--probe-child"){
                UseShellExecute=false,CreateNoWindow=true})) {
                File.WriteAllText(args[5],child.Id.ToString());
                if(args[4]=="hold")child.WaitForExit();
            }
            return 0;
        }
        if(args.Length==1&&args[0]=="--boot-run") {
            if(Environment.GetEnvironmentVariable("EXLAB_TEST_BOOT_HANDOFF")!="1")return 37;
            string root=Environment.GetEnvironmentVariable("LOCALAPPDATA");
            string self=Assembly.GetExecutingAssembly().Location;
            string held=Path.Combine(root,"hold.pid");
            if(Path.GetFileName(Path.GetDirectoryName(self))=="1.2.4") {
                try {using(var hold=Process.GetProcessById(Int32.Parse(File.ReadAllText(held))))if(hold.HasExited)return 39;}
                catch(ArgumentException){return 39;}
                finally {File.WriteAllText(Path.Combine(root,"release-hold"),"");}
                return 38;
            }
            using(var hold=Process.Start(new ProcessStartInfo(self,"--boot-test-hold"){
                UseShellExecute=false,CreateNoWindow=true,RedirectStandardOutput=true,RedirectStandardError=true}))
                File.WriteAllText(held,hold.Id.ToString());
            File.WriteAllText(Path.Combine(root,"settings.json"),"{\"installed_version\":\"1.2.4\"}");
            return WorkerBoot.StartInstalledVersion;
        }
        try {
            TestWslTimeout(args[0]);
            BootLauncher(args[0]);BootUpdateHandoff(args[0]);assertions+=WorkerMoveTests.Run(args[0]);WorkerCompletion();InstallerWiring();ComputeActivation(args[0]);DockerRecovery(args[0]);ComputeControlReceipts();UnifiedWorkerRelease();MemoryRelease();RegistryAndContainerRelease();HostControl(args[0]);WorkerRestoreReadiness(args[0]);HostHeartbeatDuringRestore().GetAwaiter().GetResult();
            Assert(DesktopRuntime.CanShutdownAll("Ubuntu",new[]{"Ubuntu","docker-desktop","docker-desktop-data"}),"Idle ExLab runtime should allow full WSL shutdown.");
            Assert(!DesktopRuntime.CanShutdownAll("Ubuntu",new[]{"Ubuntu","Debian"}),"Another WSL distribution must prevent full shutdown.");
            Assert(!DesktopRuntime.CanShutdownAll("Ubuntu",new[]{"Ubuntu","docker-desktop-project"}),"A Docker-like name is not authority to shut down a user distribution.");
            App.Worker=false;
            string data=Path.Combine(args[0],"legacy data");Directory.CreateDirectory(data);
            string status=Path.Combine(data,"status.json");
            var settings=new Dictionary<string,object>();
            File.WriteAllText(status,"{\"running\":false,\"status\":\"stopped\",\"ready_for_install\":true,\"unverified_nodes\":1}");
            var stoppedState=InstallerForm.VerifyBackendStopped(args[0],data,settings);
            Assert(stoppedState!=null&&App.Text(stoppedState,"status")=="stopped"&&stoppedState.ContainsKey("unverified_nodes"),
                "Install readiness probe stopped returning its original status evidence.");
            App.Worker=true;
            Assert(InstallerForm.VerifyBackendStopped(args[0],data,settings)==null,"Fresh unconfigured worker unexpectedly probed WSL.");
            App.Worker=false;
            foreach(string invalid in new[] {
                "{\"running\":true,\"status\":\"running\",\"version\":\"0.3.0rc1\",\"ready_for_install\":false}",
                "{\"running\":true,\"status\":\"unresponsive\",\"ready_for_install\":false}",
                "{\"running\":false,\"status\":\"stopped\",\"ready_for_update\":true}"
            }) {
                File.WriteAllText(status,invalid);bool refused=false;
                try {InstallerForm.VerifyBackendStopped(args[0],data,settings);}
                catch(InvalidOperationException){refused=true;}
                if(!refused)throw new Exception("Installer accepted an unverified or old running backend.");
            }
            string helper=Path.Combine(args[0],"runtime","python.exe");
            string release=Path.Combine(args[0],"release-client");
            using(var child=Process.Start(new ProcessStartInfo(helper,App.Arguments("--hold",release)){UseShellExecute=false,CreateNoWindow=true})) {
                var finish=Task.Run(()=>{Thread.Sleep(100);File.WriteAllText(release,"exit");});
                App.WaitForPreviousClient(new[]{"--wait-pid",child.Id.ToString(),"--wait-start",child.StartTime.ToUniversalTime().Ticks.ToString()});
                if(!child.HasExited)throw new Exception("Installer continued before previous client exited.");
                finish.GetAwaiter().GetResult();
            }
            File.Delete(release);
            using(var child=Process.Start(new ProcessStartInfo(helper,App.Arguments("--hold",release)){UseShellExecute=false,CreateNoWindow=true})) {
                App.WaitForPreviousClient(new[]{"--wait-pid",child.Id.ToString(),"--wait-start",(child.StartTime.ToUniversalTime().Ticks+1).ToString()});
                if(child.HasExited)throw new Exception("Installer waited on a reused process identity.");
                File.WriteAllText(release,"exit");
                child.WaitForExit(5000);
            }
            Console.WriteLine("PASS installer/runtime: "+assertions+" assertions; worker installation, identity, unified deactivation/release, graceful completion, cancellation, dormant retry, other-process consent, distro scope and closure verification.");
            return 0;
        } catch(Exception ex){Console.Error.WriteLine(ex);return 1;}
    }
}
'@ | Set-Content -LiteralPath $probeSource -Encoding UTF8
    $probeExe = Join-Path $testRoot 'InstallProbeTests.exe'
    $pythonCommand = Get-Command python -CommandType Application -All | Where-Object { $_.Source -notlike '*\Microsoft\WindowsApps\*' } | Select-Object -First 1
    if (-not $pythonCommand) { throw 'No installed Python found for the Worker status protocol fixture.' }
    Push-Location -LiteralPath $repoRoot
    try {
        & $pythonCommand.Source -m tests.worker_status_fixture (Join-Path $testRoot 'worker-status-protocol.json')
        if ($LASTEXITCODE -ne 0) { throw 'Worker status protocol fixture failed.' }
    } finally { Pop-Location }
    $references = @('System.Windows.Forms.dll','System.Drawing.dll','System.Web.Extensions.dll','System.IO.Compression.dll','System.IO.Compression.FileSystem.dll','Microsoft.CSharp.dll','System.Management.dll')
    $compileArgs = @('/nologo','/target:exe','/langversion:5','/main:InstallProbeTests',('/out:' + $probeExe))
    $compileArgs += $references | ForEach-Object { '/r:' + $_ }
    $compileArgs += @('ExperimentApp.cs','DesktopUpdates.cs','DesktopUpdateForm.cs','DesktopUpdateQueue.cs','UiTheme.cs','DesktopIcons.cs','BrowserAppWindow.cs','WorkerGpuForm.cs','DesktopRuntime.cs','DesktopHostControl.cs','DesktopDockerRecovery.cs','ComputePauseForm.cs','DesktopSettings.cs','WorkerBoot.cs','WorkerBootForm.cs','WorkerMigration.cs','WorkerMigrationForm.cs','WorkerStorageForm.cs','WorkerDisk.cs','WorkerDataMove.cs','InstallLayout.cs','InstallCleanup.cs') | ForEach-Object { Join-Path $repoRoot ('deploy/desktop/' + $_) }
    $compileArgs += Join-Path $repoRoot 'tests/native_worker_move.cs'
    $compileArgs += $probeSource
    & $compiler @compileArgs
    if ($LASTEXITCODE -ne 0) { throw 'Installer probe tests compilation failed.' }
    & $probeExe $testRoot
    if ($LASTEXITCODE -ne 0) { throw 'Installer subprocess checks failed.' }
}
finally {
    # Only remove this test's freshly created directory beneath the workspace.
    $resolvedTestRoot = [IO.Path]::GetFullPath($testRoot)
    if (-not $resolvedTestRoot.StartsWith($runtimeRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Test cleanup target is outside the workspace runtime directory.'
    }
    if (Test-Path -LiteralPath $resolvedTestRoot) { Remove-Item -LiteralPath $resolvedTestRoot -Recurse -Force }
}
