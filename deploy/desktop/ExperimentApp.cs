using System;
using System.Collections.Generic;
using System.Collections;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.IO.MemoryMappedFiles;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Win32;

namespace ExperimentManagerDesktop {
    // Explicit Unicode Shell APIs preserve Chinese names on every Windows locale.
    static class DesktopShortcuts {
        [ComImport, Guid("000214F9-0000-0000-C000-000000000046"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        interface IShellLinkW {
            void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int capacity, IntPtr data, uint flags);
            void GetIDList(out IntPtr value);
            void SetIDList(IntPtr value);
            void GetDescription([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder value, int capacity);
            void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string value);
            void GetWorkingDirectory([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder value, int capacity);
            void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string value);
            void GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder value, int capacity);
            void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string value);
            void GetHotkey(out ushort value);
            void SetHotkey(ushort value);
            void GetShowCmd(out int value);
            void SetShowCmd(int value);
            void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder value, int capacity, out int index);
            void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string value, int index);
            void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string value, uint reserved);
            void Resolve(IntPtr window, uint flags);
            void SetPath([MarshalAs(UnmanagedType.LPWStr)] string value);
        }
        static object Create() { return Activator.CreateInstance(Type.GetTypeFromCLSID(new Guid("00021401-0000-0000-C000-000000000046"))); }
        internal static void Save(string destination,string target,string arguments,string description) {
            Directory.CreateDirectory(Path.GetDirectoryName(destination));
            object instance=Create();
            try {
                var link=(IShellLinkW)instance;
                link.SetPath(target);link.SetArguments(arguments);link.SetWorkingDirectory(Path.GetDirectoryName(target));
                link.SetDescription(description);link.SetIconLocation(target,0);
                ((IPersistFile)instance).Save(destination,true);
            } finally { Marshal.ReleaseComObject(instance); }
        }
        internal static string Target(string destination) {
            object instance=Create();
            try {
                ((IPersistFile)instance).Load(destination,0);
                var path=new StringBuilder(32768);
                ((IShellLinkW)instance).GetPath(path,path.Capacity,IntPtr.Zero,4); // Raw target; never resolve or execute it.
                return path.ToString();
            } finally { Marshal.ReleaseComObject(instance); }
        }
    }
    static class App {
        internal static JavaScriptSerializer Json = new JavaScriptSerializer { MaxJsonLength = 8 * 1024 * 1024 };
        internal static string Package = AppDomain.CurrentDomain.BaseDirectory.TrimEnd(Path.DirectorySeparatorChar);
        internal static bool Worker;
        internal static string Version {
            get { using(var stream=Assembly.GetExecutingAssembly().GetManifestResourceStream("AppVersion")) {
                if(stream==null) throw new InvalidOperationException("Application version resource is missing");
                using(var reader=new StreamReader(stream))return reader.ReadToEnd().Trim();
            } }
        }
        internal static string Role { get { return Worker ? "Worker" : "Controller"; } }
        internal static string Title { get { return Worker ? "ExLab Worker" : "ExLab Center"; } }
        internal static string ShortcutName { get { return Title+".lnk"; } }
        internal static string LegacyShortcutName { get { return Worker ? "实验算力.lnk" : "实验台.lnk"; } }
        internal static string Executable { get { return Worker ? "ExLabWorker.exe" : "ExLabCenter.exe"; } }
        internal static string SettingsDirectory=null;
        internal static string SettingsRoot { get { return SettingsDirectory??Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "ExperimentManager", "desktop", Role); } }
        internal static string SettingsFile { get { return Path.Combine(SettingsRoot, "settings.json"); } }
        internal static string InstanceKey {get{return "Local\\ExperimentManager-"+Role+"-"+(Environment.UserDomainName+"-"+Environment.UserName).Replace('\\','-');}}
        [DllImport("user32.dll")] static extern bool AllowSetForegroundWindow(int processId);
        internal static string Arg(string[] args, string key) { for (int i=0; i<args.Length-1; i++) if(args[i]==key) return args[i+1]; return null; }
        internal static bool Has(string[] args, string key) { return Array.IndexOf(args, key)>=0; }
        internal static string Text(Dictionary<string,object> obj, string key, string fallback="") { return obj.ContainsKey(key) && obj[key]!=null ? Convert.ToString(obj[key]) : fallback; }
        internal static bool Flag(Dictionary<string,object> obj, string key) { return obj.ContainsKey(key) && obj[key] is bool && (bool)obj[key]; }
        internal static Dictionary<string,object> Read(string path) {
            try {
                using(var stream=new FileStream(path,FileMode.Open,FileAccess.Read,FileShare.ReadWrite|FileShare.Delete))
                using(var reader=new StreamReader(stream,Encoding.UTF8))return Json.Deserialize<Dictionary<string,object>>(reader.ReadToEnd());
            }
            catch(FileNotFoundException) {return new Dictionary<string,object>();}
            catch(DirectoryNotFoundException) {return new Dictionary<string,object>();}
        }
        internal static Dictionary<string,object> ReadSettings(){return DesktopSettings.Load(SettingsFile,Worker);}
        internal static void SaveSettings(Dictionary<string,object> settings){DesktopSettings.Save(SettingsFile,settings,Worker);}
        internal static void Write(string path, object value,Action<string,string> replace=null) {
            Directory.CreateDirectory(Path.GetDirectoryName(path));
            string tmp=path+"."+Guid.NewGuid().ToString("N")+".tmp";
            try {
                byte[] bytes=new UTF8Encoding(false).GetBytes(Json.Serialize(value));
                using(var stream=new FileStream(tmp,FileMode.CreateNew,FileAccess.Write,FileShare.None)){stream.Write(bytes,0,bytes.Length);stream.Flush(true);}
                for(int attempt=0;;attempt++) {
                    try {if(File.Exists(path)){if(replace==null)File.Replace(tmp,path,null);else replace(tmp,path);}else File.Move(tmp,path);break;}
                    // ReplaceFile can report 1175 for a temporarily busy destination.
                    // Both names remain intact in this case; retry the same atomic
                    // replacement. Do not retry 1176/1177, which can move a name.
                    catch(IOException ex) {int code=ex.HResult&0xffff;if(attempt==7||(code!=32&&code!=33&&code!=1175))throw;Thread.Sleep(Math.Min(25*(1<<attempt),200));}
                }
            } finally {if(File.Exists(tmp))File.Delete(tmp);}
        }
        internal static void UpdateReport(string stage,string status,string detail="") {
            // A failure after the old client exits must remain diagnosable.
            // Logging must not prevent installation or hide its original error.
            try { Write(Path.Combine(SettingsRoot,"last-update.json"),new {
                time=DateTime.UtcNow.ToString("o"),role=Role,version=Version,stage=stage,status=status,detail=detail }); }
            catch(IOException) { } catch(UnauthorizedAccessException) { }
        }
        internal static void VerifyUpdateInstaller(UpdateRelease release,string installer) {
            UpdateService.ValidateDownloaded(release,installer);
            string report=Path.Combine(SettingsRoot,"updates","verify-"+Guid.NewGuid().ToString("N")+".json");
            try {
                Run(installer,"--self-test","--report",report);
                var result=Read(report);
                if(Text(result,"status")!="passed"||Text(result,"role")!=Role||Text(result,"version")!=release.Version||
                    !result.ContainsKey("payload_files")||Convert.ToInt32(result["payload_files"])<=0)
                    throw new IOException("安装包版本或角色不匹配，请重新下载。");
            } finally {if(File.Exists(report))File.Delete(report);}
        }
        internal static void ClientTrace(string stage,string detail="") {
            try {
                string path=Path.Combine(SettingsRoot,"client-lifecycle.jsonl");
                var lines=File.Exists(path)&&new FileInfo(path).Length<131072?new List<string>(File.ReadAllLines(path)):new List<string>();
                if(lines.Count>=100)lines.RemoveRange(0,lines.Count-99);
                lines.Add(Json.Serialize(new{time=DateTime.UtcNow.ToString("o"),pid=Process.GetCurrentProcess().Id,
                    role=Role,stage=stage,detail=detail.Length>2000?detail.Substring(0,2000):detail}));
                Directory.CreateDirectory(SettingsRoot);File.WriteAllLines(path,lines,new UTF8Encoding(false));
            } catch(IOException) {}catch(UnauthorizedAccessException) {}
        }
        internal static void ClientError(string stage,Exception error) {
            ClientTrace(stage,error.Message);
            try {Write(Path.Combine(SettingsRoot,"last-error.json"),new{time=DateTime.UtcNow.ToString("o"),stage=stage,detail=error.Message});}
            catch(IOException) {}catch(UnauthorizedAccessException) {}
        }
        internal static bool CleanupInstalledPackage() {
            string receipt=Path.Combine(SettingsRoot,"installer-cleanup.json");
            using(var guard=new Mutex(false,InstanceKey+"-InstallerCleanup")) {
                bool acquired;
                try {acquired=guard.WaitOne(0);}catch(AbandonedMutexException){acquired=true;}
                if(!acquired)return false;
                try {
                    if(!File.Exists(receipt))return true;
                    var request=Json.Deserialize<InstallerCleanupRequest>(File.ReadAllText(receipt,Encoding.UTF8));
                    if(!InstallerCleanup.TryDelete(request,Assembly.GetExecutingAssembly().Location,InstallerCleanup.ProcessAlive))return false;
                    File.Delete(receipt);UpdateReport("installer_cleanup","completed");return true;
                } finally {guard.ReleaseMutex();}
            }
        }
        internal static void ScheduleInstallerCleanup(string destination) {
            try {
                using(var self=Process.GetCurrentProcess()) {
                    var request=InstallerCleanup.Record(Assembly.GetExecutingAssembly().Location,Version,Worker,
                        self.Id,self.StartTime.ToUniversalTime().Ticks);
                    InstallerCleanup.Validate(request,Path.Combine(destination,Executable));
                    Write(Path.Combine(SettingsRoot,"installer-cleanup.json"),request);
                }
                // The installed client can delete the original EXE only after
                // Windows releases the installer's executable mapping.
                var cleanup=Process.Start(new ProcessStartInfo(Path.Combine(destination,Executable),"--cleanup-installer") {
                    WorkingDirectory=destination,UseShellExecute=false,CreateNoWindow=true });
                if(cleanup!=null)cleanup.Dispose();
            } catch(Exception ex) {UpdateReport("installer_cleanup","pending",ex.Message);}
        }
        internal static string Quote(string value) {
            // WSL parses leading options itself: leave simple flags unquoted.
            if(value.Length>0&&value.IndexOfAny(new[]{' ','\t','\r','\n','"'})<0)return value;
            StringBuilder b=new StringBuilder("\""); int slashes=0;
            foreach(char c in value) { if(c=='\\') { slashes++; continue; } if(c=='"') { b.Append('\\',slashes*2+1); b.Append(c); } else { b.Append('\\',slashes); b.Append(c); } slashes=0; }
            b.Append('\\',slashes*2); return b.Append('"').ToString();
        }
        internal static string Arguments(params string[] args) { return string.Join(" ",Array.ConvertAll(args,Quote)); }
        internal static Icon LoadIcon(Size size) {
            using(var resource=Assembly.GetExecutingAssembly().GetManifestResourceStream("AppIcon")) {
                if(resource==null) throw new InvalidOperationException("Application icon resource is missing");
                // Select a frame from the multi-size ICO, then detach it from the
                // resource stream. Each caller owns and disposes its returned icon.
                using(var icon=new Icon(resource,size)) return (Icon)icon.Clone();
            }
        }
        internal static string Run(string executable, params string[] args) {
            return RunWithTimeout(120000,executable,args);
        }
        [DllImport("kernel32.dll",CharSet=CharSet.Unicode)] static extern IntPtr CreateJobObject(IntPtr attributes,string name);
        [DllImport("kernel32.dll")] static extern bool AssignProcessToJobObject(IntPtr job,IntPtr process);
        [DllImport("kernel32.dll")] static extern bool TerminateJobObject(IntPtr job,uint exitCode);
        [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);

        static string WslTimeout(string[] args,int timeoutMs,bool cleaned) {
            int distro=Array.IndexOf(args,"-d"), command=Array.IndexOf(args,"--exec");
            string name=distro>=0&&distro+1<args.Length?" "+args[distro+1]:"";
            string phase=command>=0&&command+1<args.Length&&args[command+1]=="wslpath"?"路径转换 (wslpath)":
                Array.IndexOf(args,"--list")>=0?"查询发行版":Array.IndexOf(args,"runtime-status")>=0?"检查 Docker 集成":"执行命令";
            return "WSL"+name+" "+phase+"超时（"+Math.Ceiling(timeoutMs/1000.0)+" 秒）。"+
                (cleaned?"已终止本次 Windows 调用。":"请检查本次调用是否残留。")+
                "请检查发行版响应和 Docker Desktop 的 WSL 集成，重启前先确认本机没有运行中的实验。";
        }
        internal static string RunWithTimeout(int timeoutMs,string executable, params string[] args) {
            var info=new ProcessStartInfo(executable,Arguments(args)) { WorkingDirectory=Package, UseShellExecute=false, CreateNoWindow=true,
                RedirectStandardOutput=true, RedirectStandardError=true, StandardOutputEncoding=Encoding.UTF8, StandardErrorEncoding=Encoding.UTF8 };
            bool wsl=Path.GetFileName(executable).Equals("wsl.exe",StringComparison.OrdinalIgnoreCase);
            if(wsl&&Array.IndexOf(args,"--list")>=0) info.StandardOutputEncoding=Encoding.Unicode;
            info.EnvironmentVariables["PYTHONUTF8"]="1"; info.EnvironmentVariables["PYTHONIOENCODING"]="utf-8";
            StringBuilder output=new StringBuilder(),error=new StringBuilder();
            using(var p=new Process { StartInfo=info }) {
                var stdout=new TaskCompletionSource<bool>();
                var stderr=new TaskCompletionSource<bool>();
                p.OutputDataReceived += (s,e)=>{ if(e.Data==null) stdout.TrySetResult(true); else output.AppendLine(e.Data); };
                p.ErrorDataReceived += (s,e)=>{ if(e.Data==null) stderr.TrySetResult(true); else error.AppendLine(e.Data); };
                // A Store WSL launcher can leave a second wsl.exe holding the pipes.
                // Only terminate this invocation on timeout. Successful starts may detach.
                IntPtr job=wsl?CreateJobObject(IntPtr.Zero,null):IntPtr.Zero;
                try {
                    p.Start();
                    bool owned=job!=IntPtr.Zero&&AssignProcessToJobObject(job,p.Handle);
                    var clock=Stopwatch.StartNew();
                    p.BeginOutputReadLine(); p.BeginErrorReadLine();
                    bool done=p.WaitForExit(timeoutMs);
                    if(!wsl) {
                        if(!done) throw new TimeoutException("操作仍在执行，请稍后查看状态或日志。后台安装可能需要下载依赖。");
                        p.WaitForExit();
                    } else if(!done||!Task.WaitAll(new Task[]{stdout.Task,stderr.Task},(int)Math.Max(0,timeoutMs-clock.ElapsedMilliseconds))) {
                        bool cleaned=owned&&TerminateJobObject(job,1);
                        if(!cleaned&&!p.HasExited) {
                            try { p.Kill(); } catch(InvalidOperationException) {} catch(System.ComponentModel.Win32Exception) {}
                        }
                        cleaned=p.WaitForExit(2000)&&cleaned;
                        throw new TimeoutException(WslTimeout(args,timeoutMs,cleaned));
                    }
                } finally { if(job!=IntPtr.Zero) CloseHandle(job); }
                string value=output.ToString().Replace("\0", "").Trim();
                if(p.ExitCode!=0 && !value.StartsWith("{")) throw new Exception((value+"\n"+error.ToString()).Trim());
                return value;
            }
        }
        internal static Dictionary<string,object> Command(string executable, params string[] args) {
            return CommandWithTimeout(120000,executable,args);
        }
        internal static Dictionary<string,object> CommandWithTimeout(int timeoutMs,string executable, params string[] args) {
            string text=RunWithTimeout(timeoutMs,executable,args);
            var value=Json.Deserialize<Dictionary<string,object>>(text);
            if(Text(value,"status")=="error") throw new Exception(Text(value,"detail",text));
            return value;
        }
        internal static void OpenFile(string path) { if(File.Exists(path)||Directory.Exists(path)) Process.Start(new ProcessStartInfo(path){UseShellExecute=true}); }
        internal static string[] RegisteredDistributions() {
            // WSL and Windows Terminal enumerate this per-user registration
            // store; it remains readable when wsl.exe has not been installed.
            var names=new List<string>();
            using(var registry=Registry.CurrentUser.OpenSubKey("Software\\Microsoft\\Windows\\CurrentVersion\\Lxss")) {
                if(registry==null)return names.ToArray();
                foreach(string child in registry.GetSubKeyNames())using(var distribution=registry.OpenSubKey(child)) {
                    string name=distribution==null?null:distribution.GetValue("DistributionName") as string;
                    if(String.IsNullOrWhiteSpace(name))throw new IOException("无法确认 WSL 发行版状态，请检查原算力环境后重试退出。");
                    names.Add(name);
                }
            }
            return names.ToArray();
        }
        internal static void Shortcut(string destination, string target, string arguments) {
            DesktopShortcuts.Save(destination,target,arguments,Title);
        }
        internal static bool OwnsShortcutTarget(string target,string installRoot) {
            try {
                string path=Path.GetFullPath(target),root=Path.GetFullPath(installRoot).TrimEnd(Path.DirectorySeparatorChar)+Path.DirectorySeparatorChar;
                string name=Path.GetFileName(path);
                return path.StartsWith(root,StringComparison.OrdinalIgnoreCase)&&
                    (name.Equals(Executable,StringComparison.OrdinalIgnoreCase)||name.Equals("Experiment"+Role+".exe",StringComparison.OrdinalIgnoreCase)||(!Worker&&name.Equals("ExperimentCenter.exe",StringComparison.OrdinalIgnoreCase)));
            } catch { return false; }
        }
        internal static bool OwnedShortcut(string link,string installRoot) {
            if(!File.Exists(link))return false;
            try {
                string target=DesktopShortcuts.Target(link);
                if(OwnsShortcutTarget(target,installRoot)||OwnsShortcutTarget(target,InstallLayout.Legacy))return true;
                string previous=Text(ReadSettings(),"install_dir");
                return previous!=""&&OwnsShortcutTarget(target,previous);
            } catch { return false; }
        }
        internal static void InstallShortcuts(string desktopFolder,string menuFolder,string installRoot,string target,bool makeDesktop,string arguments="") {
            string menu=Path.Combine(menuFolder,"ExLab",ShortcutName),desktop=Path.Combine(desktopFolder,ShortcutName);
            if(File.Exists(menu)&&!OwnedShortcut(menu,installRoot))throw new IOException("同名开始菜单快捷方式不属于 ExLab，请先为其改名。");
            if(makeDesktop&&File.Exists(desktop)&&!OwnedShortcut(desktop,installRoot))throw new IOException("同名桌面快捷方式不属于 ExLab，请先为其改名。");
            Shortcut(menu,target,arguments);if(makeDesktop)Shortcut(desktop,target,arguments);
            else if(OwnedShortcut(desktop,installRoot))File.Delete(desktop);
            foreach(string old in new[]{Path.Combine(desktopFolder,LegacyShortcutName),
                Path.Combine(menuFolder,"ExLab",(Worker?"Worker":"Center")+".lnk"),
                Path.Combine(menuFolder,"Experiment Manager",Role+".lnk")})
                if(OwnedShortcut(old,installRoot))File.Delete(old);
        }
        internal static void WaitForPreviousClient(string[] args) {
            string raw=Arg(args,"--wait-pid");if(raw==null)return;
            int pid;long started;
            if(!int.TryParse(raw,out pid)||pid<=0||pid==Process.GetCurrentProcess().Id||!long.TryParse(Arg(args,"--wait-start"),out started))
                throw new Exception("更新交接参数无效，请重新打开安装程序。");
            try { using(var previous=Process.GetProcessById(pid)) {
                if(previous.StartTime.ToUniversalTime().Ticks==started&&!previous.WaitForExit(60000))
                    throw new Exception("旧客户端尚未退出，请从托盘退出后重新打开安装程序。");
            } } catch(ArgumentException) { /* The old client has already exited. */ }
        }
        [STAThread] static void Main(string[] args) {
            Application.EnableVisualStyles(); Application.SetCompatibleTextRenderingDefault(false);
            try {
                using(Stream role=Assembly.GetExecutingAssembly().GetManifestResourceStream("Role")) {
                    if(role!=null) using(var reader=new StreamReader(role)) Worker=reader.ReadToEnd().Trim()=="worker";
                    else Worker=File.ReadAllText(Path.Combine(Package,"release-role.json")).Contains("worker");
                }
                AppDomain.CurrentDomain.UnhandledException+=(sender,eventArgs)=>{
                    var error=eventArgs.ExceptionObject as Exception;if(error!=null)ClientError("unhandled_exception",error);
                };
                if(Worker&&Has(args,"--resume-installed-boot")) {
                    var until=DateTime.UtcNow.AddMinutes(3);
                    while(DateTime.UtcNow<until) {
                        try {using(WorkerBoot.AcquireUpdateLock())using(new FileStream(Path.Combine(SettingsRoot,"boot-owner.lock"),FileMode.OpenOrCreate,FileAccess.ReadWrite,FileShare.None)){}break;}
                        catch(IOException){Thread.Sleep(500);}
                    }
                    WorkerBoot.EnsureHost();return;
                }
                if(Worker&&Has(args,"--boot-run")) {
                    try {Environment.ExitCode=WorkerBoot.Run();}catch(Exception ex){ClientError("boot_failed",ex);Environment.ExitCode=1;}return;
                }
                if(Worker&&Has(args,"--compact-worker")) {WorkerDisk.RunElevated(Arg(args,"--owner-sid"),Arg(args,"--compact-id")).GetAwaiter().GetResult();return;}
                if(Worker&&Has(args,"--boot-settings")) {using(var form=new WorkerBootForm(Arg(args,"--owner-sid")))Application.Run(form);return;}
                if(Worker&&Has(args,"--migration-settings")) {using(var form=new WorkerMigrationForm(Arg(args,"--owner-sid"),Arg(args,"--migration-source"),Arg(args,"--migration-folder"),Arg(args,"--migration-confirmed")=="yes",Arg(args,"--migration-data-folder")))Application.Run(form);return;}
                if(Has(args,"--cleanup-installer")) {
                    var until=DateTime.UtcNow.AddMinutes(5);
                    while(DateTime.UtcNow<until) {
                        try {if(CleanupInstalledPackage())return;}
                        catch(IOException) { } catch(UnauthorizedAccessException) { }
                        Thread.Sleep(1000);
                    }
                    UpdateReport("installer_cleanup","pending","安装包仍被占用，下次启动客户端后继续清理。 ");return;
                }
                if(Has(args,"--self-test")) {
                    // .NET Framework selects at most 128 px from this multi-size
                    // ICO; the 256 px frame remains available to Windows Explorer.
                    int[] runtimeIconSizes={16,20,24,28,32,36,40,44,48,56,64,72,80,88,96,112,128};
                    foreach(int size in runtimeIconSizes) using(var icon=LoadIcon(new Size(size,size))) using(var bitmap=icon.ToBitmap()) {
                        if(bitmap.Width!=size||bitmap.Height!=size) throw new Exception("Application icon frame is missing: "+size);
                    }
                    string iconHash;
                    using(var resource=Assembly.GetExecutingAssembly().GetManifestResourceStream("AppIcon")) using(var hash=SHA256.Create())
                        iconHash=BitConverter.ToString(hash.ComputeHash(resource)).Replace("-","").ToLowerInvariant();
                    int payloadFiles=0;
                    using(var payload=Assembly.GetExecutingAssembly().GetManifestResourceStream("AppPayload")) if(payload!=null) using(var zip=new ZipArchive(payload,ZipArchiveMode.Read)) {
                        if(zip.GetEntry(Executable)==null||zip.GetEntry("release-role.json")==null) throw new Exception("Incomplete application payload");
                        foreach(var item in zip.Entries) { using(var input=item.Open()) {byte[] buffer=new byte[65536];while(input.Read(buffer,0,buffer.Length)>0){} }payloadFiles++; }
                    }
                    File.WriteAllText(Arg(args,"--report")??Path.Combine(Path.GetTempPath(),"expman-desktop-test.json"), Json.Serialize(new { role=Role, version=Version, executable=Executable, status="passed",payload_files=payloadFiles,icon_sha256=iconHash,runtime_icon_sizes=runtimeIconSizes })); return;
                }
                using(var payload=Assembly.GetExecutingAssembly().GetManifestResourceStream("AppPayload")) if(payload!=null) {
                    if(Has(args,"--apply-update"))UpdateReport("waiting_for_previous_client","running");
                    WaitForPreviousClient(args);
                    if(Has(args,"--install")) {
                        var saved=ReadSettings();
                        string location=Arg(args,"--install-dir")??InstallLayout.Location(saved);
                        string dataRoot=Arg(args,"--data-root")??InstallLayout.Data(saved,location);
                        bool startup=Has(args,"--startup");
                        startup=startup||DesktopRuntime.AutoStart;
                        bool bootUpdate=Worker&&Has(args,"--boot-update")&&WorkerBoot.Managed;
                        bool desktop=bootUpdate?Flag(ReadSettings(),"desktop_shortcut"):Has(args,"--desktop");
                        string installed=InstallerForm.Install(location,dataRoot,Arg(args,"--pairing"),desktop,startup,bootUpdate);
                        Write(Arg(args,"--report")??Path.Combine(SettingsRoot,"install-report.json"),new {status="installed",role=Role,path=installed});
                        ScheduleInstallerCleanup(installed);
                        if(bootUpdate&&!saved.ContainsKey("install_dir")) {
                            // The old in-memory boot launcher only knows version folders.
                            using(Process.Start(new ProcessStartInfo(Path.Combine(installed,Executable),"--resume-installed-boot"){UseShellExecute=false,CreateNoWindow=true})){}
                        }
                    } else using(var form=new InstallerForm(args)) Application.Run(form);
                    return;
                }
                string key=InstanceKey; bool created;
                using(var mutex=new Mutex(true,key,out created)) using(var show=new EventWaitHandle(false,EventResetMode.AutoReset,key+"-Open"))
                using(var preferences=new EventWaitHandle(false,EventResetMode.AutoReset,key+"-Settings"))
                using(var owner=Worker?null:MemoryMappedFile.CreateOrOpen(key+"-WindowOwner",sizeof(int)))
                using(var ownerPid=owner==null?null:owner.CreateViewAccessor()) {
                    if(!created) {
                        if(ownerPid!=null) {
                            int pid=ownerPid.ReadInt32(0);
                            if(pid>0)AllowSetForegroundWindow(pid);
                        }
                        if(Has(args,"--settings"))preferences.Set();else show.Set();
                        return;
                    }
                    if(ownerPid!=null)using(var self=Process.GetCurrentProcess())ownerPid.Write(0,self.Id);
                    using(var desktop=Worker?WorkerBoot.OpenDesktopPresence():null)
                    using(var form=new ClientForm(args)) {
                        ClientTrace("client_started");
                        var handle=form.Handle;
                        var monitor=new Thread(()=> { while(true) { int requested=WaitHandle.WaitAny(new WaitHandle[]{show,preferences});if(form.IsDisposed) break; try { form.BeginInvoke((Action)(()=>{if(requested==1)form.ShowStatus();else form.OpenFromTray();})); } catch(InvalidOperationException) { break; } } });
                        monitor.IsBackground=true; monitor.Start(); Application.Run(form); show.Set();
                    }
                }
            } catch(Exception ex) { ClientError("main_failed",ex); if(Has(args,"--cleanup-installer")){UpdateReport("installer_cleanup","pending",ex.Message);Environment.ExitCode=1;return;} if(Has(args,"--apply-update")||Has(args,"--after-update"))UpdateReport(Has(args,"--after-update")?"client_start":"installer_start","failed",ex.Message); if(Has(args,"--self-test")||Has(args,"--install")) {Write(Arg(args,"--report")??Path.Combine(Path.GetTempPath(),"expman-desktop-error.json"),new{status="failed",detail=ex.Message});Environment.ExitCode=1;}else MessageBox.Show(ex.Message,Title,MessageBoxButtons.OK,MessageBoxIcon.Error); }
        }
    }

    sealed class InstallerForm : IconForm {
        bool installing;
        Button install=UiTheme.NewButton("安装并启动",UiRole.Primary);
        CheckBox desktop=UiTheme.NewCheck("创建桌面快捷方式");
        CheckBox startup=UiTheme.NewCheck("登录 Windows 后后台启动");
        TextBox location=new TextBox { Dock=DockStyle.Fill };
        TextBox data=new TextBox { Dock=DockStyle.Fill };
        TextBox pairing=new TextBox { Dock=DockStyle.Fill,ReadOnly=true };
        Label status=UiTheme.NewText("",530,UiRole.Body);
        readonly UiProgress busyBar=UiTheme.NewProgress(6);
        internal InstallerForm(string[] args) {
            Text="安装 "+App.Title; Size=UiTheme.Sz(650,540); MinimumSize=Size; StartPosition=FormStartPosition.CenterScreen;
            desktop.Checked=true;
            startup.Checked=DesktopRuntime.AutoStart;
            var saved=App.ReadSettings();
            if(App.Has(args,"--apply-update"))desktop.Checked=saved.ContainsKey("desktop_shortcut")?App.Flag(saved,"desktop_shortcut"):
                (File.Exists(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory),App.ShortcutName))||
                 File.Exists(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory),App.LegacyShortcutName)));
            if(App.Worker)pairing.Text=App.Text(saved,"pairing_file");
            var panel=new TableLayoutPanel { Dock=DockStyle.Fill,Padding=UiTheme.Pad(UiTheme.Space6),ColumnCount=1,RowCount=10 };
            panel.ColumnStyles.Add(new ColumnStyle(SizeType.Percent,100));
            for(int index=0;index<10;index++)panel.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            panel.Controls.Add(UiTheme.NewHeading(App.Title,530));
            panel.Controls.Add(UiTheme.NewText("安装目录",530,UiRole.Muted));
            location.Text=App.Arg(args,"--install-dir")??InstallLayout.Location(saved);
            var directoryRow=new TableLayoutPanel {Dock=DockStyle.Top,ColumnCount=2,AutoSize=true};
            directoryRow.ColumnStyles.Add(new ColumnStyle(SizeType.Percent,100));directoryRow.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            var pickDirectory=UiTheme.NewButton("选择…",UiRole.Secondary);
            pickDirectory.Click+=(s,e)=>{using(var picker=new FolderBrowserDialog {Description="选择此客户端的安装目录",SelectedPath=location.Text})
                if(picker.ShowDialog()==DialogResult.OK)location.Text=picker.SelectedPath;};
            directoryRow.Controls.Add(location,0,0);directoryRow.Controls.Add(pickDirectory,1,0);panel.Controls.Add(directoryRow);
            string defaultData=InstallLayout.Data(saved,location.Text);
            bool follow=!App.Worker&&!saved.ContainsKey("data_root")&&App.Arg(args,"--data-root")==null&&defaultData==Path.Combine(location.Text,"Data");
            location.TextChanged+=(s,e)=>{if(follow&&data.Text==defaultData){defaultData=location.Text.TrimEnd('\\')+"\\Data";data.Text=defaultData;}};
            panel.Controls.Add(UiTheme.NewText(App.Worker?"导入主控提供的配对凭证（已有节点可直接复用）":"主控数据目录（升级时可选择原实验台目录）",530,UiRole.Muted));
            var row=new TableLayoutPanel { Dock=DockStyle.Top,ColumnCount=2,AutoSize=true };
            row.ColumnStyles.Add(new ColumnStyle(SizeType.Percent,100)); row.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            var browse=UiTheme.NewButton("选择…",UiRole.Secondary);
            if(App.Worker) { row.Controls.Add(pairing,0,0); browse.Click+=(s,e)=>{ using(var f=new OpenFileDialog { Filter="节点凭证 (*.json)|*.json" }) if(f.ShowDialog()==DialogResult.OK) pairing.Text=f.FileName; }; }
            else { data.Text=App.Arg(args,"--data-root")??defaultData; row.Controls.Add(data,0,0); browse.Click+=(s,e)=>{ using(var f=new FolderBrowserDialog { Description="选择实验台数据目录",SelectedPath=data.Text }) if(f.ShowDialog()==DialogResult.OK) data.Text=f.SelectedPath; }; }
            row.Controls.Add(browse,1,0); panel.Controls.Add(row); panel.Controls.Add(desktop); panel.Controls.Add(startup);
            busyBar.Visible=false;busyBar.Marquee=true;panel.Controls.Add(busyBar);
            panel.Controls.Add(status); panel.Controls.Add(install); Controls.Add(panel);
            UiTheme.Apply(this);UiTheme.Watch(this);
            install.Click+=async (s,e)=> {
                if(installing)return;installing=true;install.Enabled=false;UseWaitCursor=true;busyBar.Visible=true;
                UiTheme.ShowProgress(status,"正在安装…");
                string stage="installing";
                try {
                    App.UpdateReport(stage,"running");
                    string directory=location.Text,dataPath=data.Text,credential=pairing.Text; bool makeDesktop=desktop.Checked,autoStart=startup.Checked;
                    string destination=await Task.Run(()=>Install(directory,dataPath,credential,makeDesktop,autoStart));
                    stage="starting_client";
                    App.UpdateReport(stage,"running",destination);
                    string startArgs="--after-update"+(App.Worker&&App.Has(args,"--resume-service")?" --background --resume-service":"");
                    var launched=Process.Start(new ProcessStartInfo(Path.Combine(destination,App.Executable),startArgs){WorkingDirectory=destination,UseShellExecute=true});
                    if(launched==null)throw new Exception("新客户端未能启动，请从开始菜单打开客户端。");
                    launched.Dispose();
                    await Task.Run(()=>App.ScheduleInstallerCleanup(destination));
                    installing=false;Close();
                } catch(Exception ex) { App.UpdateReport(stage,"failed",ex.Message);UiTheme.ShowError(status,ex.Message);try{if(WorkerBoot.Managed&&File.Exists(WorkerBoot.SuspendPath))WorkerBoot.ResumeAfterUpdate();}catch(Exception recovery){UiTheme.ShowError(status,status.Text+"\n后台恢复失败："+recovery.Message);}installing=false;install.Enabled=true;UseWaitCursor=false;busyBar.Visible=false; }
            };
            FormClosing+=(s,e)=>{if(installing){e.Cancel=true;UiTheme.ShowProgress(status,"正在安装，请等待完成后再关闭。");}};
            if(App.Has(args,"--apply-update"))Shown+=(s,e)=>install.PerformClick();
            ResumeLayout(true);
        }
        internal static string Install(string installDir,string dataPath,string credential,bool makeDesktop,bool autoStart,bool bootUpdate=false) {
            Mutex active;
            if(Mutex.TryOpenExisting(App.InstanceKey,out active)) {active.Dispose();throw new Exception("此客户端已经运行。请通过客户端更新入口交接管理服务，或只退出旧管理代理和同角色客户端后安装；Docker 实验和待回传数据保留。");}
            using(var payload=Assembly.GetExecutingAssembly().GetManifestResourceStream("AppPayload")) using(var zip=new ZipArchive(payload,ZipArchiveMode.Read)) {
                var role=zip.GetEntry("release-role.json"); string version;
                using(var reader=new StreamReader(role.Open())) version=App.Text(App.Json.Deserialize<Dictionary<string,object>>(reader.ReadToEnd()),"version");
                foreach(char c in version) if(!(char.IsLetterOrDigit(c)||c=='.'||c=='-')) throw new Exception("安装包版本无效");
                if(string.IsNullOrEmpty(version)) throw new Exception("安装包版本无效");
                string destination=InstallLayout.CheckDirectory(installDir);
                using(var change=new PackageChange()) {
                var settings=App.ReadSettings();
                if(!App.Worker&&(InstallLayout.Under(destination,dataPath)||
                    (InstallLayout.Under(dataPath,destination)&&!InstallLayout.Under(dataPath,Path.Combine(destination,"Data")))))
                    throw new IOException("安装目录内请使用 Data 子目录保存实验数据。");
                string previous=App.Text(settings,"install_dir");
                if(previous!=""&&Directory.Exists(previous))VerifyBackendStopped(previous,dataPath,settings);
                change.Apply(zip,destination);
                var stopped=VerifyBackendStopped(destination,dataPath,settings);
                if(App.Worker&&stopped!=null) {
                    string distribution=App.Text(settings,"distribution");
                    string package=App.RunWithTimeout(20000,"wsl.exe","-d",distribution,"--exec","wslpath","-a",destination).Trim();
                    CompleteWorkerInstallation(package,version,stopped,arguments=> {
                        var command=new List<string>{"-d",distribution};
                        if(WorkerBoot.Managed){command.Add("-u");command.Add(WorkerBoot.Load().LinuxUser);}
                        command.Add("--exec");command.Add("bash");
                        command.AddRange(arguments);
                        return App.Command("wsl.exe",command.ToArray());
                    });
                    // Bind the Windows control connection during installation,
                    // even when compute intentionally remains deactivated.
                    var host=new DesktopHostControl(Path.Combine(App.SettingsRoot,"host-control.json"));
                    var info=App.Command("wsl.exe",WorkerBoot.InstalledCommand(distribution,package,"host-info","--service-root",App.Text(stopped,"service_root")));
                    if(App.Text(info,"node_id")!=App.Text(stopped,"node_id"))throw new InvalidDataException("Windows 控制连接与原节点不一致，安装交接未完成。");
                    host.Connect(info,distribution);
                }
                if(!App.Worker) DesktopSettings.SelectRoot(settings,dataPath);
                if(App.Worker&&!string.IsNullOrWhiteSpace(credential)) settings["pairing_file"]=Path.GetFullPath(credential);
                settings["installed_version"]=version;settings["desktop_shortcut"]=makeDesktop;settings["install_dir"]=destination;
                if(App.Worker&&WorkerBoot.Managed)WorkerBoot.RefreshLauncher();
                if(App.Worker&&WorkerBoot.Managed&&!bootUpdate&&File.Exists(WorkerBoot.SuspendPath))File.Delete(WorkerBoot.SuspendPath);
                string target=Path.Combine(destination,App.Executable);
                App.InstallShortcuts(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory),
                    Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.StartMenu),"Programs"),
                    destination,target,makeDesktop,App.Worker?"":App.Arguments("--data-root",dataPath));
                DesktopRuntime.SetAutoStart(autoStart,target,dataPath);
                App.SaveSettings(settings);
                change.Commit();
                return destination;
                }
            }
        }
        internal static Dictionary<string,object> VerifyBackendStopped(string destination,string dataPath,Dictionary<string,object> settings) {
            Dictionary<string,object> state;
            if(App.Worker) {
                string distribution=App.Text(settings,"distribution");
                // A fresh worker installation has no selected Linux service yet.
                if(string.IsNullOrEmpty(distribution))return null;
                string package=App.RunWithTimeout(20000,"wsl.exe","-d",distribution,"--exec","wslpath","-a",destination).Trim();
                state=App.Command("wsl.exe",WorkerBoot.InstalledCommand(distribution,package,"install-status"));
            } else state=App.Command(Path.Combine(destination,"runtime","python.exe"),"-m","expman.desktop",
                "controller-install-status","--root",Path.GetFullPath(dataPath));
            DesktopLifecycle.RequireInstallReady(state,App.Worker);
            return state;
        }
        internal static void CompleteWorkerInstallation(string package,string version,Dictionary<string,object> stopped,
                Func<string[],Dictionary<string,object>> invoke) {
            DesktopLifecycle.RequireInstallReady(stopped,true);
            string config=App.Text(stopped,"config");
            if(string.IsNullOrEmpty(config))return; // First pairing remains an explicit setup action.
            string backend=App.Text(stopped,"backend","detached");
            if(backend!="detached"&&backend!="systemd")throw new InvalidOperationException("无法确认原算力后台启动方式，尚未切换代码。");
            var arguments=new List<string>{package+"/Client-Worker.sh","install","--no-start","--backend",backend,"--config",config};
            string serviceRoot=App.Text(stopped,"service_root");
            if(!string.IsNullOrEmpty(serviceRoot)){arguments.Add("--service-root");arguments.Add(serviceRoot);}
            // Deploy WSL code even when the worker was stopped before the update.
            // Starting it is a separate choice carried by --resume-service.
            var result=invoke(arguments.ToArray());
            if(result==null)throw new InvalidOperationException("算力后台安装未返回有效状态，请重试安装。");
            object running;
            string status=App.Text(result,"status");
            if(!result.TryGetValue("running",out running)||!(running is bool)||(bool)running||status!="stopped"||
                    !UpdateService.BackendMatchesRelease(App.Text(result,"installed_version"),version)||
                    App.Text(result,"config")!=config||App.Text(result,"node_id")!=App.Text(stopped,"node_id"))
                throw new InvalidOperationException("算力后台代码更新尚未确认完成："+App.Text(result,"detail",status)+"。原节点配置与实验数据保留，请重试安装。");
        }
    }

    sealed class ClientForm : IconForm {
        readonly DesktopIcons trayIcons=new DesktopIcons();
        NotifyIcon tray; bool exiting,busy,background,timerPumping; Dictionary<string,object> settings; string lastLog=""; Process workerHold; string heldDistribution="";
        DesktopHostControl hostControl;bool hostPumping;DateTime nextHost=DateTime.MinValue;
        readonly DesktopHostLoop hostLoop=new DesktopHostLoop();
        readonly DesktopRetrySchedule hostRestoreRetry=new DesktopRetrySchedule(),hostReleaseRetry=new DesktopRetrySchedule();string lastWorkerStartError="";
        UpdateForm updateDialog;
        BrowserAppWindow browserWindowIcons;
        string browserWindowUrl;
        bool resumeWorkerAfterUpdate;
        bool startingAfterUpdate;
        bool deactivated;
        bool updatingStartup;
        CheckBox startup=UiTheme.NewCheck("开机自启（登录 Windows 后）");
        CheckBox autoEnableCompute=UiTheme.NewCheck("启动客户端后自动启用算力");
        CheckBox autoUpdate=UiTheme.NewCheck("自动检查、下载并排队安装更新");
        CheckBox releaseResources=UiTheme.NewCheck("退出客户端时自动释放空闲的 Docker 与 WSL");
        Label updateStatus=UiTheme.NewText("",810,UiRole.Muted);
        internal DesktopUpdateQueue UpdateQueue;
        internal UpdateRelease AvailableUpdate;
        internal event Action UpdatesChanged;
        bool checkingUpdates,pumpingUpdates;
        DateTime nextAutoCheck=DateTime.MinValue,nextCleanup=DateTime.MinValue;
        internal string UpdateDetail="";
        Label summary=UiTheme.NewText("正在检查状态…",810,UiRole.Body);
        TextBox log=new TextBox { Multiline=true,ReadOnly=true,ScrollBars=ScrollBars.Both,Dock=DockStyle.Fill,WordWrap=false };
        readonly TextBox workerDetails=new TextBox {Multiline=true,ReadOnly=true,Dock=DockStyle.Top,Height=150,ScrollBars=ScrollBars.Vertical,BorderStyle=BorderStyle.None};
        readonly UiProgress busyBar=UiTheme.NewProgress(4);
        readonly TableLayoutPanel statusRows=new TableLayoutPanel {Dock=DockStyle.Top,AutoSize=true,ColumnCount=2,AutoSizeMode=AutoSizeMode.GrowAndShrink};
        readonly Label rowCompute=UiTheme.NewText("",0,UiRole.Body),rowVersion=UiTheme.NewText("",0,UiRole.Body);
        Button storageAction;
        TabControl workerTabs;
        TextBox data=new TextBox { Dock=DockStyle.Fill,ReadOnly=true };
        TextBox pairing=new TextBox { Dock=DockStyle.Fill,ReadOnly=true };
        ComboBox distro=new ComboBox { Dock=DockStyle.Fill,DropDownStyle=ComboBoxStyle.DropDownList };
        ComboBox existing=new ComboBox { Dock=DockStyle.Fill,DropDownStyle=ComboBoxStyle.DropDownList };
        List<string> configs=new List<string>();
        System.Windows.Forms.Timer timer=new System.Windows.Forms.Timer { Interval=5000 };
        internal ClientForm(string[] args) {
            settings=App.ReadSettings(); background=App.Has(args,"--background");
            if(App.Worker)hostControl=new DesktopHostControl(Path.Combine(App.SettingsRoot,"host-control.json"));
            UpdateQueueState restored=null;
            string queueFile=Path.Combine(App.SettingsRoot,"update-queue.json");
            try {if(File.Exists(queueFile))restored=App.Json.Deserialize<UpdateQueueState>(File.ReadAllText(queueFile,Encoding.UTF8));}
            catch(Exception ex) {UpdateDetail="更新队列读取失败："+ex.Message;}
            try {
                UpdateQueue=new DesktopUpdateQueue(restored,App.Version,state=>App.Write(queueFile,state));
                if(restored!=null)App.Write(queueFile,UpdateQueue.State);
            } catch(Exception ex) {UpdateDetail="更新队列读取失败："+ex.Message;UpdateQueue=new DesktopUpdateQueue(null,App.Version,state=>App.Write(queueFile,state));}
            UpdateQueue.Changed+=NotifyUpdates;
            deactivated=App.Flag(settings,"deactivated");
            startingAfterUpdate=App.Has(args,"--after-update");
            string supplied=App.Arg(args,"--data-root"); if(supplied!=null&&!App.Worker) { DesktopSettings.SelectRoot(settings,supplied); App.SaveSettings(settings); }
            Text=App.Title; Size=UiTheme.Sz(900,650); MinimumSize=UiTheme.Sz(700,510); StartPosition=FormStartPosition.CenterScreen;
            // Style before parenting: changing a text box font or border after it
            // was laid out collapses a docked multiline box to one line.
            UiTheme.Mark(log,UiRole.Mono);UiTheme.Style(log);UiTheme.Mark(workerDetails,UiRole.Mono);UiTheme.Style(workerDetails);
            var layout=new TableLayoutPanel { Dock=DockStyle.Fill,Padding=UiTheme.Pad(UiTheme.Space6),ColumnCount=1,RowCount=8 };
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent,100));
            for(int row=0;row<7;row++)layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            layout.RowStyles.Add(new RowStyle(SizeType.Percent,100));
            // Cells are assigned explicitly: a hidden control never consumes a
            // cell, so an implicit add would shift the log out of its row.
            layout.Controls.Add(UiTheme.NewText(App.Title,810,UiRole.Title),0,0);
            layout.Controls.Add(summary,0,1);
            var controls=new TableLayoutPanel { Dock=DockStyle.Top,AutoSize=true,ColumnCount=3 };
            controls.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize)); controls.ColumnStyles.Add(new ColumnStyle(SizeType.Percent,100)); controls.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            if(App.Worker) {
                controls.Controls.Add(UiTheme.NewText("Ubuntu",0,UiRole.Muted),0,0); controls.Controls.Add(distro,1,0);
                controls.Controls.Add(UiTheme.NewText("节点凭证",0,UiRole.Muted),0,1); controls.Controls.Add(pairing,1,1);
                pairing.Text=App.Text(settings,"pairing_file"); var choose=UiTheme.NewButton("选择文件…",UiRole.Secondary);
                choose.Click+=(s,e)=>{ using(var picker=new OpenFileDialog {Filter="主控配对凭证 (*.json)|*.json"}) if(picker.ShowDialog()==DialogResult.OK) { pairing.Text=picker.FileName; settings["pairing_file"]=pairing.Text; App.SaveSettings(settings); } }; controls.Controls.Add(choose,2,1);
                controls.Controls.Add(UiTheme.NewText("已有配置",0,UiRole.Muted),0,2); controls.Controls.Add(existing,1,2);
                configs.Add(""); existing.Items.Add("自动选择 / 新节点使用凭证"); existing.SelectedIndex=0;
                distro.SelectedIndexChanged+=(s,e)=>{settings["distribution"]=Convert.ToString(distro.SelectedItem);App.SaveSettings(settings);};
                var paste=UiTheme.NewButton("粘贴连接凭证",UiRole.Secondary);paste.Click+=(s,e)=>ImportClipboard();controls.Controls.Add(paste,2,2);
            } else {
                data.Text=DesktopSettings.Root(settings);
                DesktopSettings.SelectRoot(settings,data.Text);App.SaveSettings(settings);
                App.ClientTrace("settings_source",DesktopSettings.PhysicalPath(App.SettingsFile));
                App.ClientTrace("workspace_selected",data.Text);
                controls.Controls.Add(UiTheme.NewText("数据目录",0,UiRole.Muted),0,0); controls.Controls.Add(data,1,0);
                var choose=UiTheme.NewButton("切换目录…",UiRole.Secondary); choose.Click+=async(s,e)=>{using(var picker=new FolderBrowserDialog {SelectedPath=data.Text,Description="选择已有或新建的主控数据目录"}) if(picker.ShowDialog()==DialogResult.OK) {
                    string selected=Path.GetFullPath(picker.SelectedPath);if(string.Equals(selected,data.Text,StringComparison.OrdinalIgnoreCase))return;
                    await Execute(async()=>{var previous=await Controller("controller-status");if(App.Flag(previous,"running"))throw new InvalidOperationException("请先停用当前主控，再切换数据目录；节点中的 Docker 实验可继续运行。");DesktopSettings.SelectRoot(settings,selected);App.SaveSettings(settings);data.Text=DesktopSettings.Root(settings);RefreshLaunchers();});RefreshState();
                }};controls.Controls.Add(choose,2,0);
            }
            layout.Controls.Add(controls,0,2);
            var actions=UiTheme.NewRow(810);actions.Dock=DockStyle.Top;
            AddButton(actions,"enable",App.Worker?"启用算力":"打开工作空间",UiRole.Primary,()=> { if(App.Worker) StartWorker(); else OpenController(); });
            AddButton(actions,"stop",App.Worker?"停用并释放 Docker / WSL":"停用中控",UiRole.Danger,()=>Stop());
            AddButton(actions,"move","迁移数据…",UiRole.Secondary,()=>MoveData());
            if(App.Worker) AddButton(actions,"gpu","显卡设置",UiRole.Secondary,()=>OpenGpuSettings());
            if(App.Worker) AddButton(actions,"pause","暂停 / 恢复",UiRole.Secondary,()=>OpenComputeSettings());
            AddButton(actions,"refresh","刷新状态",UiRole.Secondary,()=>RefreshState()); AddButton(actions,"log","打开日志",UiRole.Secondary,()=>App.OpenFile(lastLog));
            if(App.Worker)storageAction=AddButton(actions,"storage","存储与环境…",UiRole.Secondary,()=>{if(busy)return;busy=true;timer.Stop();try{using(var form=new WorkerStorageForm((action,options)=>WorkerCommand(action,options)))form.ShowDialog(this);}finally{busy=false;timer.Start();RefreshState();}});
            AddButton(actions,"update","检查更新 · "+App.Version,UiRole.Secondary,()=>CheckUpdates());
            if(App.Worker)AddButton(actions,"boot","无人值守启动…",UiRole.Secondary,()=>OpenBootSettings());
            AddButton(actions,"background","转入后台",UiRole.Ghost,()=>Hide()); layout.Controls.Add(actions,0,3);
            var preferences=UiTheme.NewRow(810);preferences.Dock=DockStyle.Top;
            startup.Checked=DesktopRuntime.AutoStart;startup.CheckedChanged+=(s,e)=>{
                if(updatingStartup)return;
                try{DesktopRuntime.AutoStart=startup.Checked;summary.Text=startup.Checked?"已开启：登录 Windows 后在后台启动客户端。":"已关闭开机自启。";}
                catch(Exception ex){updatingStartup=true;try{startup.Checked=DesktopRuntime.AutoStart;}finally{updatingStartup=false;}summary.Text="开机自启设置失败："+ex.Message;}
            };
            autoEnableCompute.Checked=App.Flag(settings,"auto_enable_compute");
            autoEnableCompute.CheckedChanged+=(s,e)=>SavePreference("auto_enable_compute",autoEnableCompute.Checked);
            autoUpdate.Checked=App.Flag(settings,"auto_update");
            autoUpdate.CheckedChanged+=(s,e)=>{
                SavePreference("auto_update",autoUpdate.Checked);nextAutoCheck=DateTime.MinValue;
                if(autoUpdate.Checked&&UpdateQueue.Active&&!UpdateQueue.State.InstallRequested)
                    UpdateQueue.Enqueue(UpdateQueue.State.Release,true,true);
                if(!autoUpdate.Checked&&UpdateQueue.State.Automatic&&UpdateQueue.CanCancel)UpdateQueue.Cancel();
            };
            releaseResources.Checked=!settings.ContainsKey("release_resources")||App.Flag(settings,"release_resources");
            releaseResources.CheckedChanged+=(s,e)=>{settings["release_resources"]=releaseResources.Checked;App.SaveSettings(settings);};
            preferences.Controls.Add(startup);if(App.Worker)preferences.Controls.Add(autoEnableCompute);
            preferences.Controls.Add(autoUpdate);if(App.Worker)preferences.Controls.Add(releaseResources);
            layout.Controls.Add(preferences,0,4);
            busyBar.Visible=false;busyBar.Marquee=true;layout.Controls.Add(busyBar,0,5);
            layout.Controls.Add(updateStatus,0,6);layout.Controls.Add(log,0,7);
            if(App.Worker)BuildWorkerLayout(layout,controls,actions,preferences);
            Controls.Add(layout);
            tray=new NotifyIcon { Icon=trayIcons.TrayIcon,Text=App.Title,Visible=true };
            var menu=new ContextMenuStrip(); menu.Items.Add(App.Worker?"打开算力客户端":"打开实验台",null,(s,e)=>OpenFromTray());
            menu.Items.Add(App.Worker?"停用并释放 Docker / WSL":"停用中控",null,(s,e)=>Stop());
            menu.Items.Add("检查更新…",null,(s,e)=>CheckUpdates());
            menu.Items.Add(App.Worker?"设置":"设置 · 开机自启与更新",null,(s,e)=>{ShowStatus();if(workerTabs!=null)workerTabs.SelectedIndex=1;});
            menu.Items.Add(App.Worker?"日志":"状态与日志",null,(s,e)=>{ShowStatus();if(workerTabs!=null)workerTabs.SelectedIndex=2;}); menu.Items.Add("退出",null,(s,e)=>ExitFromTray()); tray.ContextMenuStrip=menu;tray.DoubleClick+=(s,e)=>OpenFromTray();
            ApplyBootControls();
            FormClosing+=(s,e)=>{if(!exiting){e.Cancel=true;Hide();}else{timer.Stop();tray.Visible=false;}};
            timer.Tick+=async(s,e)=>{UiTheme.SyncIfChanged();if(timerPumping)return;timerPumping=true;try{tray.Icon=trayIcons.TrayIcon;await PumpHostControl();await PumpUpdates();if(!exiting&&Visible)RefreshState();}finally{timerPumping=false;}};
            Shown+=async (s,e)=> {
                timer.Start();App.ClientTrace("client_shown");
                if(startingAfterUpdate)App.UpdateReport("client_start","launched");
                if(!App.Worker&&App.Has(args,"--settings")){RefreshState();NotifyUpdates();return;}
                if(App.Worker) {
                    await Execute(async()=>{
                        string inventory=await Task.Run(()=>App.Run("wsl.exe","--list","--quiet"));
                        foreach(string name in inventory.Split(new[]{'\n','\r'},StringSplitOptions.RemoveEmptyEntries)) if(!name.Trim().StartsWith("docker-desktop")) distro.Items.Add(name.Trim());
                        if(distro.Items.Count==0) throw new Exception("请先安装 WSL2 和 Ubuntu，并在 Ubuntu 中创建普通用户。");
                        string chosen=App.Text(settings,"distribution"); distro.SelectedItem=chosen; if(distro.SelectedIndex<0) distro.SelectedIndex=0;
                    });
                    if(WorkerBoot.Managed)WorkerBoot.EnsureHost();
                    if(DesktopLifecycle.ShouldEnableCompute(settings,App.Worker,App.Has(args,"--resume-service")))await StartWorkerAsync(autoEnableCompute.Checked);
                    else RefreshState();
                    if(background)Hide();
                } else if(deactivated)DisplayInactive();else if(background) { await Execute(async()=>{await Controller("controller-start");Hide();}); } else OpenController();
                NotifyUpdates();await PumpHostControl();await PumpUpdates();
            };
            UiTheme.Apply(this);UiTheme.Watch(this);
            ResumeLayout(true);
        }
        protected override void Dispose(bool disposing) {
            if(disposing) {
                timer.Dispose();
                if(browserWindowIcons!=null)browserWindowIcons.Dispose();
                if(tray!=null) { tray.Visible=false; tray.Dispose(); tray=null; }
            }
            base.Dispose(disposing);
            if(disposing) trayIcons.Dispose();
        }
        static Button AddButton(Control parent,string key,string text,UiRole role,Action action) {
            var button=UiTheme.NewButton(text,role,action);
            // Routing uses this stable key, never the caption.
            button.Name="action-"+key;
            parent.Controls.Add(button);
            return button;
        }
        void AddStatusRow(string name,Label value) {
            var key=UiTheme.NewText(name,0,UiRole.Muted);key.Margin=UiTheme.Pad(0,0,UiTheme.Space4,UiTheme.Space1);
            value.Margin=UiTheme.Pad(0,0,0,UiTheme.Space1);
            statusRows.Controls.Add(key);statusRows.Controls.Add(value);
        }
        void BuildWorkerLayout(TableLayoutPanel layout,Control connection,Control actions,FlowLayoutPanel preferences) {
            MinimumSize=UiTheme.Sz(820,570);
            layout.Controls.Clear();layout.RowStyles.Clear();layout.RowCount=2;
            layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));layout.RowStyles.Add(new RowStyle(SizeType.Percent,100));
            layout.Controls.Add(UiTheme.NewText("ExLab Worker",740,UiRole.Title));
            workerTabs=new UiTabs {Dock=DockStyle.Fill,Padding=new Point(UiTheme.Px(18),UiTheme.Px(10))};layout.Controls.Add(workerTabs);
            var overview=new TabPage("概览") {Padding=UiTheme.Pad(UiTheme.Space5)};
            var settingsPage=new TabPage("设置") {Padding=UiTheme.Pad(UiTheme.Space5),AutoScroll=true};
            var logsPage=new TabPage("日志") {Padding=UiTheme.Pad(UiTheme.Space4)};
            UiTheme.Mark(overview,UiRole.Surface);UiTheme.Mark(settingsPage,UiRole.Surface);UiTheme.Mark(logsPage,UiRole.Surface);
            workerTabs.TabPages.AddRange(new[]{overview,settingsPage,logsPage});
            var home=UiTheme.NewStack(740);home.Dock=DockStyle.Fill;home.AutoScroll=true;overview.Controls.Add(home);
            UiTheme.Mark(summary,UiRole.Body).Wrap=710;summary.Margin=UiTheme.Pad(0,UiTheme.Space2,0,UiTheme.Space3);home.Controls.Add(summary);
            statusRows.ColumnCount=2;statusRows.RowCount=2;
            statusRows.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));statusRows.ColumnStyles.Add(new ColumnStyle(SizeType.Percent,100));
            for(int row=0;row<2;row++)statusRows.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            AddStatusRow("本机执行",rowCompute);AddStatusRow("版本",rowVersion);
            rowCompute.MaximumSize=UiTheme.Sz(520,0);rowVersion.MaximumSize=UiTheme.Sz(520,0);
            home.Controls.Add(statusRows);
            home.Controls.Add(busyBar);
            var primary=UiTheme.NewRow(710);home.Controls.Add(primary);
            var options=UiTheme.NewStack(710);options.Dock=DockStyle.Top;settingsPage.Controls.Add(options);
            options.Controls.Add(UiTheme.NewHeading("连接",710));connection.MinimumSize=UiTheme.Sz(690,0);options.Controls.Add(connection);
            options.Controls.Add(UiTheme.NewHeading("启动与更新",710));
            startup.Text="登录 Windows 后启动客户端";autoEnableCompute.Text="客户端启动时启用算力";autoUpdate.Text="自动更新";releaseResources.Text="退出时释放空闲资源";
            preferences.FlowDirection=FlowDirection.TopDown;preferences.WrapContents=false;preferences.Width=UiTheme.Px(690);options.Controls.Add(preferences);
            var settingsActions=UiTheme.NewRow(690);options.Controls.Add(settingsActions);
            var logActions=UiTheme.NewRow(690);logActions.Dock=DockStyle.Bottom;logsPage.Controls.Add(logActions);
            var buttons=new List<Control>();foreach(Control button in actions.Controls)buttons.Add(button);
            foreach(Control control in buttons) {
                var button=control as Button;if(button==null)continue;
                string key=button.Name??String.Empty;
                if(key=="action-enable"||key=="action-stop"||key=="action-pause") {
                    UiTheme.Mark(button,key=="action-enable"?UiRole.Primary:key=="action-stop"?UiRole.Danger:UiRole.Secondary);
                    primary.Controls.Add(button);
                    if(key=="action-stop")button.Text="停用并释放";
                    if(key=="action-pause")button.Text="暂停接单…";
                } else if(key=="action-refresh"||key=="action-log") {UiTheme.Mark(button,UiRole.Secondary);logActions.Controls.Add(button);}
                else if(key!="action-background") {UiTheme.Mark(button,UiRole.Secondary);settingsActions.Controls.Add(button);if(key=="action-boot")button.Text="开机启动…";}
            }
            home.Controls.Add(UiTheme.NewCopy("停用会保存并停止实验；暂停接单可让当前实验继续。",710));
            home.Controls.Add(UiTheme.NewLink("状态详情与日志",()=>workerTabs.SelectedIndex=2));
            home.Controls.Add(UiTheme.NewHeading("开机启动",710));
            home.Controls.Add(UiTheme.NewCopy("无需登录 Windows，即可自动运行。",710));
            home.Controls.Add(UiTheme.NewLink("设置开机启动",()=>OpenBootSettings()));
            home.Controls.Add(UiTheme.NewLink("连接与显卡设置",()=>workerTabs.SelectedIndex=1));
            home.Controls.Add(UiTheme.NewLink("存储与环境",()=>{if(storageAction!=null)storageAction.PerformClick();}));
            options.Controls.Add(updateStatus);
            logsPage.Controls.Add(log);logsPage.Controls.Add(workerDetails);log.BringToFront();
            if(String.IsNullOrEmpty(App.Text(settings,"distribution")))workerTabs.SelectedIndex=1;
            workerTabs.SelectedIndexChanged+=(s,e)=>{if(timer.Enabled&&!busy)RefreshState();};
        }
        void SetWorkerSummary(string full,string concise=null) {
            if(!App.Worker){summary.Text=full;return;}
            workerDetails.Text=full.Replace("\r\n","\n").Replace("\n",Environment.NewLine);UiTheme.Show(summary,concise??full,UiRole.Body);
        }
        async Task Execute(Func<Task> action) { if(busy)return;busy=true;busyBar.Visible=true;UseWaitCursor=true;try {await action();}catch(Exception ex){UiTheme.ShowError(summary,ex.Message);if(startingAfterUpdate)App.UpdateReport("backend_start","failed",ex.Message);try{App.Write(Path.Combine(App.SettingsRoot,"last-error.json"),new{time=DateTime.UtcNow.ToString("o"),detail=ex.Message});}catch(IOException){}catch(UnauthorizedAccessException){}}finally{busy=false;if(!IsDisposed){busyBar.Visible=false;UseWaitCursor=false;}} }
        void ApplyBootControls(){bool editable=!WorkerBoot.Managed;distro.Enabled=editable;existing.Enabled=editable;pairing.Enabled=editable;autoEnableCompute.Enabled=editable;releaseResources.Enabled=editable;}
        void OpenBootSettings() {
            if(WorkerMigration.Running) {
                using(var process=Process.Start(new ProcessStartInfo(Path.Combine(App.Package,App.Executable),"--migration-settings"){UseShellExecute=false,CreateNoWindow=true})){}
                return;
            }
            if(busy||hostLoop.Applying||hostPumping||pumpingUpdates){summary.Text="当前后台操作尚未结束，请稍后打开无人值守设置。";return;}
            busy=true;timer.Stop();
            try {if(WorkerBoot.Managed&&!WorkerMigration.Pending){using(var form=new WorkerBootForm())form.ShowDialog(this);}else {
                using(var process=Process.Start(new ProcessStartInfo(Path.Combine(App.Package,App.Executable),"--migration-settings"){UseShellExecute=false,CreateNoWindow=true})){}
            }}
            finally {settings=App.ReadSettings();deactivated=App.Flag(settings,"deactivated");ApplyBootControls();hostControl=new DesktopHostControl(Path.Combine(App.SettingsRoot,"host-control.json"));busy=false;timer.Start();RefreshState();}
        }
        internal void ShowStatus(){Show();WindowState=FormWindowState.Normal;Activate();RefreshState();}
        async void ExitFromTray() {
            if(WorkerBoot.Managed){exiting=true;Close();return;}
            if(busy||hostLoop.Applying){Show();WindowState=FormWindowState.Normal;Activate();return;}
            busy=true;timer.Stop();Enabled=false;tray.ContextMenuStrip.Enabled=false;
            Show();WindowState=FormWindowState.Normal;
            summary.Text=App.Worker?"正在保存并停止实验，完成后退出算力客户端…":"正在停止管理服务并退出实验台…";
            try {
                if(deactivated){exiting=true;Close();return;}
                if(App.Worker&&distro.SelectedItem==null&&String.IsNullOrWhiteSpace(App.Text(settings,"distribution"))&&
                        DesktopLifecycle.CanExitUnconfiguredWorker(App.Text(settings,"distribution"),App.RegisteredDistributions())) {
                    exiting=true;Close();return;
                }
                var requested=App.Worker?await WorkerCommand("shutdown"):await Controller("controller-stop");
                Display(requested);
                if(App.Text(requested,"status")=="exit_failed")throw new Exception(App.Text(requested,"detail","后台退出失败，请重试。"));
                await DesktopLifecycle.WaitForStopped(
                    ()=>App.Worker?WorkerCommand("status"):Controller("controller-status"),Display,
                    App.Worker?(TimeSpan?)null:TimeSpan.FromSeconds(30),finalStatus:App.Worker?"stopped":null);
                if(!App.Worker&&browserWindowIcons!=null)await Task.Run(()=>browserWindowIcons.CloseOwnedWindows());
                deactivated=true;settings["deactivated"]=true;App.SaveSettings(settings);
                if(App.Worker)await ReleaseWorkerResources();
                exiting=true;Close();
            } catch(Exception ex) {
                summary.Text="退出未完成："+ex.Message+"\n客户端已保留，可从托盘重试退出。";
                try {App.Write(Path.Combine(App.SettingsRoot,"last-error.json"),new{time=DateTime.UtcNow.ToString("o"),detail=ex.Message});}catch(IOException){}catch(UnauthorizedAccessException){}
                Show();WindowState=FormWindowState.Normal;Activate();
            } finally {
                if(!exiting){busy=false;Enabled=true;tray.ContextMenuStrip.Enabled=true;timer.Start();}
            }
        }
        void CheckUpdates(){
            if(updateDialog!=null){updateDialog.Activate();return;}
            try {using(var dialog=new UpdateForm(this)){updateDialog=dialog;dialog.ShowDialog(this);}}
            finally {updateDialog=null;}
        }
        void SavePreference(string name,bool value) {
            try {settings[name]=value;App.SaveSettings(settings);}
            catch(Exception ex) {summary.Text="设置保存失败："+ex.Message;}
        }
        void NotifyUpdates() {
            if(IsDisposed)return;
            if(InvokeRequired){BeginInvoke((Action)NotifyUpdates);return;}
            updateStatus.Text=UpdateQueue.Active||String.IsNullOrEmpty(UpdateDetail)?UpdateQueue.State.Detail:UpdateDetail;
            if(UpdateQueue.State.Stage=="downloading")updateStatus.Text+=string.Format(" {0:0.0} / {1:0.0} MiB",UpdateQueue.State.Bytes/1048576.0,UpdateQueue.State.Total/1048576.0);
            if(UpdateQueue.State.Stage=="retry")updateStatus.Text+=" 下次重试："+UpdateQueue.State.NextAttemptUtc.ToLocalTime().ToString("HH:mm:ss");
            if(UpdatesChanged!=null)UpdatesChanged();
        }
        internal async Task CheckForUpdates(bool automatic=false) {
            if(checkingUpdates)return;checkingUpdates=true;UpdateDetail="正在检查更新…";NotifyUpdates();
            try {
                AvailableUpdate=await Task.Run(()=>UpdateService.Check(App.Version,App.Worker));
                UpdateDetail=AvailableUpdate==null?"已是当前渠道的最新版本。":"发现新版本："+AvailableUpdate.Version;
                if(automatic&&autoUpdate.Checked&&AvailableUpdate!=null&&!UpdateQueue.Active)UpdateQueue.Enqueue(AvailableUpdate,true,true);
                nextAutoCheck=DateTime.UtcNow.AddHours(1);
            } catch(Exception ex) {UpdateDetail="检查更新失败，将稍后重试："+ex.Message;nextAutoCheck=DateTime.UtcNow.AddMinutes(5);}
            finally {checkingUpdates=false;NotifyUpdates();}
        }
        internal void QueueUpdate(bool install) {
            UpdateQueue.Enqueue(UpdateQueue.State.Release??AvailableUpdate,install,false);NotifyUpdates();
        }
        async Task PumpUpdates() {
            if(App.Worker&&(WorkerMigration.Pending||WorkerMigration.Running))return;
            if(WorkerBoot.Managed) {
                string installed=App.Text(App.ReadSettings(),"installed_version");
                if(!String.IsNullOrEmpty(installed)&&UpdateService.CompareVersions(installed,App.Version)>0)return;
            }
            if(App.Worker&&(WorkerBoot.Managed?!WorkerBoot.CanAutoUpdate(App.Read(WorkerBoot.StatusPath)):deactivated)&&(!UpdateQueue.Active||UpdateQueue.State.Automatic))return;
            if(pumpingUpdates||exiting)return;pumpingUpdates=true;
            try {
                if(DateTime.UtcNow>=nextCleanup) {
                    nextCleanup=DateTime.UtcNow.AddSeconds(30);
                    try {await Task.Run(()=>App.CleanupInstalledPackage());}
                    catch(Exception ex) {UpdateDetail="安装包清理待重试："+ex.Message;NotifyUpdates();}
                }
                if(autoUpdate.Checked&&UpdateQueue.Active&&!UpdateQueue.State.InstallRequested)
                    UpdateQueue.Enqueue(UpdateQueue.State.Release,true,true);
                if(autoUpdate.Checked&&!UpdateQueue.Active&&DateTime.UtcNow>=nextAutoCheck)await CheckForUpdates(true);
                await UpdateQueue.Tick(DateTime.UtcNow,busy||hostLoop.Applying,
                    (release,progress,token)=>Task.Run(()=>UpdateService.Download(release,Path.Combine(App.SettingsRoot,"updates"),progress,token)),
                    ()=>App.Worker?WorkerCommand("update-status"):Controller("controller-update-status"),InstallUpdate,
                    (release,path)=>Task.Run(()=>UpdateService.ValidateDownloaded(release,path)));
                if(UpdateQueue.State.Stage=="handoff")FinishUpdateExit();
            } catch(Exception ex) {UpdateDetail="更新队列等待重试："+ex.Message;NotifyUpdates();}
            finally {pumpingUpdates=false;}
        }
        internal async Task InstallUpdate(UpdateRelease release,string installer) {
            if(busy||hostLoop.Applying)throw new Exception("当前操作尚未完成，请稍后安装。");
            busy=true;timer.Stop();
            bool wasRunning=false,stopRequested=false,bootSuspended=false;
            FileStream bootUpdate=null;
            Exception failure=null;
            try {
                await Task.Run(()=>App.VerifyUpdateInstaller(release,installer));
                if(WorkerBoot.Managed) {
                    bootUpdate=WorkerBoot.AcquireUpdateLock();
                    string installed=App.Text(App.ReadSettings(),"installed_version");
                    if(!String.IsNullOrEmpty(installed)&&UpdateService.CompareVersions(installed,release.Version)>=0)
                        throw new InvalidOperationException("后台已安装新版，请重新打开客户端。");
                    bootSuspended=true;
                    await WorkerBoot.SuspendForUpdate();
                }
                var ready=App.Worker?await WorkerCommand("update-status"):await Controller("controller-update-status");
                if(!App.Flag(ready,"ready_for_update"))throw new Exception(App.Text(ready,"detail","管理服务尚未完成当前操作，请稍后交接。"));
                wasRunning=App.Flag(ready,"running");
                resumeWorkerAfterUpdate=resumeWorkerAfterUpdate||(App.Worker&&wasRunning);
                stopRequested=true;
                var stopped=App.Worker?await WorkerCommand("stop-for-update"):await Controller("controller-stop-for-update");
                if(!App.Flag(stopped,"ready_for_update"))throw new Exception(App.Text(stopped,"detail","暂时无法安全停止服务。"));
                await DesktopLifecycle.WaitForStopped(
                    ()=>App.Worker?WorkerCommand("status"):Controller("controller-status"),null,TimeSpan.FromSeconds(30));
                ready=App.Worker?await WorkerCommand("update-status"):await Controller("controller-update-status");
                if(!App.Flag(ready,"ready_for_update"))throw new Exception(App.Text(ready,"detail","停止后检查未通过。"));
                await Task.Run(()=>UpdateService.ValidateDownloaded(release,installer));
                using(var self=Process.GetCurrentProcess()) {
                    var arguments=new List<string>{"--apply-update","--wait-pid",self.Id.ToString(),"--wait-start",self.StartTime.ToUniversalTime().Ticks.ToString()};
                    if(resumeWorkerAfterUpdate)arguments.Add("--resume-service");
                    App.UpdateReport("handoff","running",release.Version);
                    var next=Process.Start(new ProcessStartInfo(installer,App.Arguments(arguments.ToArray())){UseShellExecute=false,CreateNoWindow=true});
                    if(next==null)throw new Exception("无法启动更新安装程序。");
                    next.Dispose();
                }
            } catch(Exception ex) {failure=ex;}
            finally {if(bootUpdate!=null)bootUpdate.Dispose();}
            if(failure!=null) {
                if(bootSuspended)WorkerBoot.ResumeAfterUpdate();
                App.UpdateReport("preparing_install","failed",failure.Message);
                string recovery="";
                if(stopRequested&&wasRunning&&!WorkerBoot.Managed) {
                    try {
                        var current=App.Worker?await WorkerCommand("status"):await Controller("controller-status");
                        if(!App.Flag(current,"running")) {
                            var restored=App.Worker?await WorkerCommand("start"):await Controller("controller-start");
                            if(!App.Flag(restored,"running")&&App.Text(restored,"status")!="starting")
                                throw new Exception(App.Text(restored,"detail","服务未能启动。"));
                            recovery=" 原服务已重新启动。";
                        }
                    } catch(Exception restoreError) {recovery=" 原服务恢复失败，请在客户端重新启动："+restoreError.Message;}
                }
                busy=false;timer.Start();throw new Exception(failure.Message+recovery,failure);
            }
        }
        async Task PumpHostControl() {
            if(App.Worker&&(WorkerMigration.Pending||WorkerMigration.Running))return;
            if(WorkerBoot.Managed)return;
            if(!App.Worker||hostPumping||exiting||DateTime.UtcNow<nextHost)return;
            // The UI timer already sets the cadence. A second five-second gate
            // can discard an entire tick when Windows fires it slightly early.
            hostPumping=true;
            try {
                if(distro.SelectedItem==null) {
                    if(hostControl.Linked)await Task.Run(()=>hostControl.Sync());
                    return;
                }
                if(!busy&&!hostLoop.Applying) {
                    bool running=!deactivated&&await DesktopHostControl.DistributionRunning(SelectedDistribution);
                    if(!hostControl.Linked||hostControl.Distribution!=SelectedDistribution) {
                        if(deactivated||!running)return;
                        hostControl.Connect(await WorkerCommand("host-info"),SelectedDistribution);
                    }
                    if(App.Flag(settings,"host_local_hold"))hostControl.ObserveRuntime("held");
                    else if(deactivated||!running)hostControl.ObserveRuntime("dormant");
                }
                if(!hostControl.Linked||hostControl.Distribution!=SelectedDistribution)return;
                await hostLoop.Tick(()=>Task.Run(()=>hostControl.Sync()),ApplyHostControl,()=>!busy&&!exiting,
                    ex=>App.ClientError("host_operation_failed",ex));
            } catch(Exception ex) {
                nextHost=DateTime.UtcNow.AddSeconds(15);App.ClientError("host_heartbeat_failed",ex);
            } finally {hostPumping=false;}
        }
        async Task ApplyHostControl(Dictionary<string,object> desired) {
            string intent=App.Text(desired,"intent"),mode=App.Text(desired,"mode");
            long activation=DesktopHostControl.Activation(desired);
            try {
                if(mode=="release"&&App.Text(desired,"source")=="center") {
                    // This read-only Windows check cannot start WSL. It also
                    // revalidates a receipt restored after a client restart.
                    bool closed=await DesktopHostControl.RuntimeClosed();
                    if(closed) {
                        // This heartbeat has already sent the verified receipt.
                        // Avoid rewriting both settings files and syncing twice.
                        if(deactivated&&App.Flag(settings,"resources_released")&&hostControl.Report!=null&&
                            App.Text(hostControl.Report,"intent")==intent&&App.Text(hostControl.Report,"phase")=="released")return;
                        deactivated=true;settings["deactivated"]=true;settings["resources_released"]=true;
                        settings["host_managed_release"]=!App.Flag(settings,"host_local_hold");ReleaseWorkerHold();
                        settings["release_detail"]="Docker / WSL 已关闭，内存已释放；Windows 控制连接保持在线，可从中控恢复。";
                        App.SaveSettings(settings);
                        hostControl.ObserveRuntime(App.Flag(settings,"host_local_hold")?"held":"dormant");
                        hostControl.Observe(intent,"released",App.Text(settings,"release_detail"),new Dictionary<string,object>{
                            {"agents_stopped",true},{"docker_stopped",true},{"wsl_stopped",true},{"resources_released",true}});
                        await Task.Run(()=>hostControl.Sync());return;
                    }
                    if(!hostReleaseRetry.Ready(intent,DateTime.UtcNow))return;
                    busy=true;
                    try {
                        hostControl.Observe(intent,"releasing","中控请求释放；Windows 正在保存实验、停用算力并关闭空闲 Docker / WSL。");
                        await Task.Run(()=>hostControl.Sync());
                        var state=await DesktopRuntime.PrepareWorkerRelease(SelectedDistribution,action=>WorkerCommand(action),()=>true,Display,()=>{
                            deactivated=true;settings["deactivated"]=true;settings["host_managed_release"]=!App.Flag(settings,"host_local_hold");
                            settings["resources_released"]=false;ReleaseWorkerHold();App.SaveSettings(settings);
                        });
                        var latest=await Task.Run(()=>hostControl.Sync());
                        if(App.Text(latest,"intent")!=intent||App.Text(latest,"mode")!="release") {
                            hostControl.Observe(intent,"blocked","主控请求已变化，Docker / WSL 保留；正在重新检查最新策略。",state);return;
                        }
                        string detail=await DesktopRuntime.Release(SelectedDistribution,state,false);
                        settings["resources_released"]=App.Flag(state,"resources_released");settings["release_detail"]=detail;
                        if(App.Flag(state,"resources_released"))hostReleaseRetry.Completed();else hostReleaseRetry.Failed(DateTime.UtcNow);
                        App.SaveSettings(settings);
                        hostControl.ObserveRuntime(App.Flag(settings,"host_local_hold")?"held":"dormant");
                        hostControl.Observe(intent,App.Flag(state,"resources_released")?"released":"blocked",detail,state);
                        await Task.Run(()=>hostControl.Sync());DisplayInactive();
                    } finally {busy=false;}
                } else if(DesktopHostControl.ShouldActivate(desired,App.Flag(settings,"host_local_hold"),App.Flag(settings,"host_managed_release"))) {
                    if(!hostRestoreRetry.Ready(intent,DateTime.UtcNow))return;
                    if(App.Flag(desired,"require_ac")&&SystemInformation.PowerStatus.PowerLineStatus!=PowerLineStatus.Online) {
                        hostRestoreRetry.Failed(DateTime.UtcNow);
                        hostControl.Observe(intent,"blocked","仍要求接通电源；Docker / WSL 保持关闭。 ");
                        await Task.Run(()=>hostControl.Sync());return;
                    }
                    hostControl.ObserveRuntime("starting");
                    hostControl.Observe(intent,"restarting","中控已恢复接单，Windows 正在恢复 Docker / WSL 和原节点。");
                    App.ClientTrace("host_restore_started");
                    await Task.Run(()=>hostControl.Sync());bool restarted=await StartWorkerAsync(true,activation);
                    if(restarted) {
                        hostRestoreRetry.Completed();
                        settings["host_managed_release"]=false;App.SaveSettings(settings);
                        hostControl.ObserveRuntime("ready",activation);
                        hostControl.Observe(intent,"retained","运行环境已恢复；实验执行状态由 Worker 继续回报。");
                        await Task.Run(()=>hostControl.Sync());
                        App.ClientTrace("host_restore_completed");
                    } else {
                        hostRestoreRetry.Failed(DateTime.UtcNow);
                        hostControl.ObserveRuntime("dormant");
                        hostControl.Observe(intent,"blocked","恢复接单失败："+lastWorkerStartError+"；稍后自动重试。");
                        await Task.Run(()=>hostControl.Sync());
                        App.ClientTrace("host_restore_failed",lastWorkerStartError);
                    }
                }
            } catch(Exception ex) {
                App.ClientError("host_operation_failed",ex);
                if(mode=="release")hostReleaseRetry.Failed(DateTime.UtcNow);
                nextHost=DateTime.UtcNow.AddSeconds(15);
                // A network failure never starts a dormant WSL or grants a new
                // release action. Existing queued policy can be checked later.
                if(intent.Length>0&&hostControl.Linked) {
                    try {hostControl.Observe(intent,"blocked","Windows 资源交接未完成："+ex.Message);}catch(Exception){}
                }
            }
        }
        internal void FinishUpdateExit(){exiting=true;if(updateDialog!=null)updateDialog.Close();Close();}
        internal void OpenFromTray(){if(App.Worker)ShowStatus();else OpenController();}
        void RefreshLaunchers() {
            if(App.Worker)return;
            string installRoot=App.Text(settings,"install_dir",InstallLayout.Legacy);
            string target=Path.Combine(App.Package,App.Executable);
            if(!App.OwnsShortcutTarget(target,installRoot))return;
            App.InstallShortcuts(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory),
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.StartMenu),"Programs"),installRoot,target,
                App.Flag(settings,"desktop_shortcut"),App.Arguments("--data-root",data.Text));
            if(DesktopRuntime.AutoStart)DesktopRuntime.AutoStart=true;
        }
        async Task<Dictionary<string,object>> Controller(string action) {
            string root=data.Text; var value=await Task.Run(()=>App.Command(Path.Combine(App.Package,"runtime","python.exe"),"-m","expman.desktop",action,"--root",root));
            if((action=="controller-start"||action=="controller-open")&&App.Flag(value,"responsive")) {
                var identity=App.Read(Path.Combine(root,"hub.json"));settings["hub_initialized"]=true;
                settings["workspace_id"]=App.Text(identity,"workspace_id");App.SaveSettings(settings);
            }
            Display(value);return value;
        }
        string SelectedDistribution {get{if(distro.SelectedItem==null)throw new Exception("选择原节点使用的 Ubuntu。");return Convert.ToString(distro.SelectedItem);}}
        async Task<Dictionary<string,object>> WorkerCommand(string action,params string[] options) {
            if(WorkerMigration.Running||WorkerMigration.Pending)throw new IOException("迁移队列正在管理此节点，请在开机启动窗口查看进度或取消。");
            if(WorkerBoot.Managed)return await Task.Run(()=>WorkerBoot.Command(WorkerBoot.Load(),action,options));
            string distribution=SelectedDistribution,credential=pairing.Text;
            string selected=existing.SelectedIndex>0?configs[existing.SelectedIndex]:"";
            return await Task.Run(()=> {
                string package=App.RunWithTimeout(20000,"wsl.exe","-d",distribution,"--exec","wslpath","-a",App.Package).Trim();
                var argv=new List<string>{"-d",distribution,"--exec","bash",package+"/Client-Worker.sh",action};
                argv.AddRange(options);
                if(action=="start"||action=="install") {
                    if(action=="install") {argv.Add("--backend");argv.Add("detached");}
                    if(!string.IsNullOrEmpty(selected)) {argv.Add("--config");argv.Add(selected);}
                    else if((action=="start"||action=="install")&&!string.IsNullOrEmpty(credential)&&File.Exists(credential)) {argv.Add("--pairing");argv.Add(App.RunWithTimeout(20000,"wsl.exe","-d",distribution,"--exec","wslpath","-a",credential).Trim());}
                }
                var result=App.CommandWithTimeout(action=="storage-clean"||action=="storage-scan"?43200000:action=="gpu-enable"?300000:120000,"wsl.exe",argv.ToArray());
                if(action=="update-status"||action.StartsWith("storage-"))return result;
                if(action!="stop"&&action!="stop-for-update"&&(App.Flag(result,"running")||App.Text(result,"status")=="starting"||App.Text(result,"status")=="preparing"||App.Text(result,"status")=="shutting_down")) {
                    if(heldDistribution!=distribution) {
                        if(workerHold!=null)workerHold.Dispose();
                        workerHold=Process.Start(new ProcessStartInfo("wsl.exe",App.Arguments("-d",distribution,"--exec","bash",package+"/Client-Worker.sh","_hold")){UseShellExecute=false,CreateNoWindow=true});
                        heldDistribution=distribution;
                    }
                } else heldDistribution="";
                return result;
            });
        }
        async Task ReadWorkerLogs(){var result=await WorkerCommand("logs");object lines;if(result.TryGetValue("lines",out lines)&&lines is IList){var shown=new List<string>();foreach(var line in (IList)lines)shown.Add(Convert.ToString(line));log.Lines=shown.ToArray();}}
        async void RefreshState(){
            if(App.Worker) {
                ApplyBootControls();
                if(WorkerMigration.Running){SetWorkerSummary(WorkerMigration.Status);return;}
                if(WorkerMigration.Pending){SetWorkerSummary("迁移后台已退出，请在开机启动向导恢复或完成交接。");return;}
            }
            if(WorkerBoot.Managed){
                SetWorkerSummary(WorkerBoot.DisplayStatus());lastLog=Path.Combine(App.SettingsRoot,"client-lifecycle.jsonl");
                if(workerTabs!=null&&workerTabs.SelectedIndex==2&&!busy&&WorkerBoot.CanAutoUpdate(App.Read(WorkerBoot.StatusPath)))await Execute(ReadWorkerLogs);
                return;
            }
            if(busy||hostLoop.Applying)return;if(deactivated){DisplayInactive();return;}
            await Execute(async()=>{
                if(App.Worker&&(distro.SelectedItem==null||!await DesktopHostControl.DistributionRunning(SelectedDistribution))) {
                    hostControl.ObserveRuntime("dormant");
                    SetWorkerSummary("算力未启用。点击“启用算力”或从 Center 启动。");return;
                }
                var result=App.Worker?await WorkerCommand("status"):await Controller("controller-status");
                Display(result);if(App.Worker&&workerTabs!=null&&workerTabs.SelectedIndex==2)await ReadWorkerLogs();
            });
        }
        async void StartWorker(){if(WorkerBoot.Managed){WorkerBoot.Request("available");WorkerBoot.EnsureHost();RefreshState();return;}if(hostLoop.Applying||busy){summary.Text="当前操作尚未完成。若主控仍要求释放资源，请先在主控将此节点恢复为允许接单。\n"+(hostControl.Report==null?"":App.Text(hostControl.Report,"detail"));return;}await StartWorkerAsync(false);}
        async Task<bool> StartWorkerAsync(bool automatic,long activation=0){
            if(WorkerMigration.Running){summary.Text=WorkerMigration.Status;return false;}
            if(WorkerMigration.Pending){summary.Text="迁移后台已退出，请打开开机启动向导恢复或完成交接。";return false;}
            if(WorkerBoot.Managed){WorkerBoot.EnsureHost();RefreshState();return false;}
            bool started=false;lastWorkerStartError="未能启动原节点，请检查客户端状态。";
            await Execute(async()=>{
                try {
                    App.ClientTrace("worker_activation_requested",automatic?"automatic":"manual");
                    if(hostControl.Linked) {
                        Dictionary<string,object> desired=null;
                        try {desired=await Task.Run(()=>hostControl.Sync());}
                        catch(System.Net.WebException ex){if(activation>0)throw;App.ClientTrace("activation_policy_unreachable",ex.Message);}
                        if(activation>0&&DesktopHostControl.Activation(desired)!=activation)
                            throw new IOException("Center 的启用请求已变化，等待最新指令。");
                        if(desired!=null&&App.Text(desired,"mode")=="release"&&App.Text(desired,"source")=="center")
                            throw new IOException("主控仍要求此节点停止实验并释放资源。请先在主控恢复为“允许接单”，再启用算力。");
                    }
                    if(!await EnsureDocker(automatic))return;
                    settings["resources_released"]=false;App.SaveSettings(settings);
                    await DesktopRuntime.WaitForWorkerDocker(()=>WorkerCommand("runtime-status"),message=>summary.Text=message);
                    summary.Text="正在准备算力…";
                    var state=await WorkerCommand("status");
                    if(!App.Flag(state,"running")&&App.Text(state,"status")!="starting"&&App.Text(state,"status")!="preparing")
                        state=await WorkerCommand("install");
                    Display(state);
                    var ready=await DesktopRuntime.WaitForWorkerReady(()=>WorkerCommand("status"),Display);
                    hostControl.Connect(await WorkerCommand("host-info"),SelectedDistribution);
                    hostControl.ObserveRuntime("ready",activation);
                    deactivated=false;settings["deactivated"]=false;settings["resources_released"]=false;
                    settings["release_detail"]="算力已启用，原节点已连接管理端。";lastWorkerStartError="";
                    if(!automatic){settings["host_managed_release"]=false;settings["host_local_hold"]=false;}
                    App.SaveSettings(settings);started=true;App.ClientTrace("worker_activation_ready",App.Text(ready,"node_id")+" "+App.Text(ready,"status"));
                } catch(Exception ex) {
                    App.ClientError("worker_activation_failed",ex);
                    lastWorkerStartError=ex.Message;
                    settings["release_detail"]="恢复接单失败："+ex.Message;
                    App.SaveSettings(settings);throw;
                }
            });
            return started;
        }
        async void OpenGpuSettings(){await Execute(async()=>{
            using(var form=new WorkerGpuForm((action,options)=>WorkerCommand(action,options))) form.ShowDialog(this);
            Display(await WorkerCommand("status"));
        });}
        async void MoveData() {
            if(busy||hostLoop.Applying||pumpingUpdates)return;
            await Execute(async()=>{
                timer.Stop();
                try {
                    string distroName=App.Worker?SelectedDistribution:"";
                    string source=App.Worker?WorkerMigration.DistributionPath(distroName):data.Text;
                    string target;
                    using(var picker=new FolderBrowserDialog {Description="当前目录："+source+"。请选择空的目标文件夹。",SelectedPath=App.Package}) {
                        if(picker.ShowDialog()!=DialogResult.OK)return;
                        target=picker.SelectedPath;
                    }
                    if(WorkerDataMove.Same(source,target))return;
                    if(InstallLayout.Under(target,App.Package)&&!InstallLayout.Under(target,Path.Combine(App.Package,"Data")))
                        throw new IOException("安装目录内请使用 Data 子目录存放数据。");
                    string prompt=App.Worker?"移动整个 "+distroName+" 虚拟磁盘，包括此 Ubuntu 中的其他文件。请先停用算力并关闭 Ubuntu。":
                        "复制并校验工作空间，切换后保留原目录作为备份。请先停用中控，等待实验结束。";
                    if(MessageBox.Show(this,prompt+"\n\n从 "+source+"\n到 "+target,App.Title,MessageBoxButtons.OKCancel,MessageBoxIcon.Question)!=DialogResult.OK)return;
                    summary.Text="正在迁移并校验数据…";
                    if(App.Worker) {
                        if(WorkerMigration.Pending||WorkerMigration.Running||!deactivated&& !WorkerBoot.Managed)
                            throw new IOException("请先停用算力并完成其他迁移。");
                        await Task.Run(()=>WorkerDataMove.MoveOffline(distroName,target));
                        summary.Text="已核实 Ubuntu 磁盘位置："+target;
                    } else {
                        if(App.Flag(await Controller("controller-status"),"running"))throw new IOException("请先停用中控，再迁移数据。");
                        var result=await Task.Run(()=>App.CommandWithTimeout(86400000,Path.Combine(App.Package,"runtime","python.exe"),
                            "-m","expman.desktop","controller-copy-workspace","--root",source,"--destination",target));
                        if(App.Text(result,"status")!="verified"||!WorkerDataMove.Same(target,App.Text(result,"data_root")))throw new IOException("目标未通过校验，继续使用原目录。");
                        var previous=new Dictionary<string,object>(settings);
                        try {
                            DesktopSettings.SelectRoot(settings,target);settings["hub_initialized"]=true;settings["workspace_id"]=App.Text(result,"workspace_id");
                            data.Text=target;App.SaveSettings(settings);RefreshLaunchers();
                        } catch {
                            data.Text=source;settings.Clear();foreach(var pair in previous)settings[pair.Key]=pair.Value;
                            App.SaveSettings(settings);RefreshLaunchers();throw;
                        }
                        summary.Text="数据已迁移到 "+target+"。原目录已保留。";
                    }
                    MessageBox.Show(this,summary.Text,App.Title);
                } catch(Exception error){MessageBox.Show(this,error.Message,App.Title,MessageBoxButtons.OK,MessageBoxIcon.Warning);}
                finally {timer.Start();}
            });
        }
        async void OpenComputeSettings(){await Execute(async()=>{
            var value=await WorkerCommand("compute-policy");
            object raw;var policy=value.TryGetValue("policy",out raw)?raw as Dictionary<string,object>:null;
            if(policy==null)throw new InvalidOperationException(App.Text(value,"error","无法读取本地可用策略"));
            using(var form=new ComputePauseForm(policy,await WorkerCommand("status"),options=>WorkerCommand("compute-policy",options)))form.ShowDialog(this);
            Display(await WorkerCommand("status"));
        });}
        async void Stop(){if(WorkerBoot.Managed){WorkerBoot.Request("release");WorkerBoot.EnsureHost();RefreshState();return;}if(hostLoop.Applying||(!App.Worker&&deactivated))return;await Execute(async()=>{
            timer.Stop();bool workerStopped=false;try {
                if(App.Worker) {
                    var state=await DesktopRuntime.PrepareWorkerRelease(SelectedDistribution,action=>WorkerCommand(action),
                        ()=>MessageBox.Show(this,"停用将请求本机实验保存并停止，关闭 ExLab 自带镜像仓库，再释放 Docker 与 WSL 内存。\n如有其他容器或会话，会列出并询问是否一起关闭。未配置续训的算法会记为中断。Center 保持运行。继续吗？",
                            App.Title,MessageBoxButtons.OKCancel,MessageBoxIcon.Question)==DialogResult.OK,
                        Display,()=>{
                            workerStopped=true;deactivated=true;settings["deactivated"]=true;
                            settings["host_managed_release"]=false;settings["host_local_hold"]=true;
                            settings["resources_released"]=false;
                            settings["release_detail"]="算力已停用；正在检查 Docker 与 WSL 的释放状态。";
                            ReleaseWorkerHold();App.SaveSettings(settings);
                        });
                    if(state==null)return;
                    await ReleaseWorkerResources(true,state);
                } else await StopBackend();
                DisplayInactive();Show();
            }catch(Exception ex){
                if(workerStopped) {
                    settings["release_detail"]="算力已停用；资源释放未完成："+ex.Message+"。可再次点击“停用并释放 Docker / WSL”重试。";
                    App.SaveSettings(settings);DisplayInactive();Show();
                    // Execute's general error display would hide that compute
                    // already stopped and resource release remains retryable.
                    return;
                }
                throw;
            }finally{timer.Start();}
        });}
        async Task StopBackend(){
            Display(App.Worker?await WorkerCommand("deactivate"):await Controller("controller-stop"));
            await DesktopLifecycle.WaitForStopped(()=>App.Worker?WorkerCommand("status"):Controller("controller-status"),Display,App.Worker?(TimeSpan?)null:TimeSpan.FromSeconds(30),finalStatus:App.Worker?"stopped":null);
            deactivated=true;settings["deactivated"]=true;App.SaveSettings(settings);
            if(!App.Worker&&browserWindowIcons!=null)await Task.Run(()=>browserWindowIcons.CloseOwnedWindows());
        }
        async void OpenController(){await Execute(async()=>{deactivated=false;settings["deactivated"]=false;App.SaveSettings(settings);var result=await Controller("controller-open");string url=App.Text(result,"url");if(!string.IsNullOrEmpty(url)){await OpenAppWindow(url);Hide();}});}
        void DisplayInactive(){UiTheme.Show(summary,(App.Worker?(App.Flag(settings,"resources_released")?"已停用 · 资源已释放":"已停用 · 资源释放未完成"):"已停用")+" · 点击“"+(App.Worker?"启用算力":"打开工作空间")+"”恢复\n"+App.Text(settings,"release_detail","实验记录与连接身份已保留。"),UiRole.Body);}
        void ImportClipboard(){
            try {
                string text=Clipboard.GetText().Trim();if(text.Length==0||text.Length>16384)throw new Exception("请先复制主控提供的连接凭证（小于 16 KiB）。");
                if(text.StartsWith("exlab://connect/",StringComparison.Ordinal)) {string raw=text.Substring("exlab://connect/".Length).Replace('-','+').Replace('_','/');text=Encoding.UTF8.GetString(Convert.FromBase64String(raw.PadRight((raw.Length+3)/4*4,'=')));}
                var value=App.Json.Deserialize<Dictionary<string,object>>(text);
                if(App.Text(value,"node_id").Length==0||App.Text(value,"token").Length<20||App.Text(value,"hub_url").Length==0)throw new Exception("这是算力端，请复制 Worker 连接凭证。");
                string path=Path.Combine(App.SettingsRoot,"clipboard.pairing.json");App.Write(path,value);pairing.Text=path;settings["pairing_file"]=path;App.SaveSettings(settings);summary.Text="连接凭证已导入，点击“启用算力”。";
            }catch(Exception ex){summary.Text="粘贴失败："+ex.Message;}
        }
        async Task<bool> EnsureDocker(bool automatic=false){
            DateTime attempt=DateTime.UtcNow;
            return await DesktopRuntime.EnsureDocker(()=>DesktopRuntime.DockerStatus(),
                state=>automatic||MessageBox.Show(this,App.Text(state,"detail")+"\n启动 Docker Desktop 并等待连接吗？",
                    App.Title,MessageBoxButtons.YesNo,MessageBoxIcon.Question)==DialogResult.Yes,
                DesktopRuntime.StartDocker,message=>{
                    settings["resources_released"]=false;settings["release_detail"]=message;App.SaveSettings(settings);summary.Text=message;
                },startupFailure:()=>DesktopDockerRecovery.Failure(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),attempt));
        }
        void ReleaseWorkerHold(){
            if(workerHold!=null){try{if(!workerHold.HasExited)workerHold.Kill();}catch(InvalidOperationException){}workerHold.Dispose();workerHold=null;}heldDistribution="";
        }
        async Task ReleaseWorkerResources(bool explicitRelease=false,Dictionary<string,object> state=null){
            ReleaseWorkerHold();
            settings["resources_released"]=false;
            if(!explicitRelease&&!releaseResources.Checked){settings["release_detail"]="算力已停用；退出时自动释放选项未开启，Docker 与 WSL 保留。";App.SaveSettings(settings);return;}
            if(state==null)state=await WorkerCommand("runtime-release");
            bool closeOtherProcesses=explicitRelease&&App.Flag(state,"can_terminate_wsl");
            var containers=DesktopRuntime.OtherContainers(state);
            bool confirmContainers=explicitRelease&&DesktopRuntime.ContainerIds(state).Count>0;
            bool confirm=explicitRelease&&(DesktopRuntime.NeedsOtherProcessConfirmation(state)||confirmContainers);
            if(confirm) {
                var names=new List<string>();object details;
                if(state.TryGetValue("other_process_details",out details)&&details is IList)foreach(object item in (IList)details) {
                    var process=item as Dictionary<string,object>;if(process!=null)names.Add(App.Text(process,"name")+"（PID "+App.Text(process,"pid")+"）");
                }
                string message="算力已停用，资源尚未全部释放。\n";
                if(confirmContainers) {
                    message+="以下容器仍在运行，继续会停止它们：\n";
                    foreach(var container in containers)message+="• "+App.Text(container,"name")+"（"+App.Text(container,"image")+"，"+App.Text(container,"id").Substring(0,12)+"）\n";
                }
                message+="关闭 "+SelectedDistribution+" 将结束其中的其他会话和程序。\n";
                if(names.Count>0)message+="检测到："+String.Join("、",names)+"\n";
                if(!App.Flag(state,"docker_ready"))message+="Docker 未连接，无法核查其容器；可能仍有其他任务。\n";
                message+="请先保存这些程序中的工作。Center 保持运行，容器、数据卷、实验文件和连接凭证保留。\n确认停止列出的容器、关闭会话并释放 Docker / WSL 内存吗？";
                if(MessageBox.Show(this,message,App.Title,MessageBoxButtons.YesNo,MessageBoxIcon.Warning)!=DialogResult.Yes) {
                    settings["release_detail"]="资源释放未完成：已保留列出的容器或会话。可再次点击“停用并释放 Docker / WSL”确认关闭。";App.SaveSettings(settings);return;
                }
                closeOtherProcesses=true;
            }
            summary.Text="正在释放 WSL 内存…";
            settings["release_detail"]=await DesktopRuntime.Release(SelectedDistribution,state,closeOtherProcesses,confirmContainers?DesktopRuntime.ContainerIds(state):null);
            settings["resources_released"]=App.Flag(state,"resources_released");App.SaveSettings(settings);
        }
        void Display(Dictionary<string,object> value) {
            if(App.Worker&&hostControl!=null&&hostControl.Linked&&App.Text(value,"node_id").Length>0&&App.Text(value,"node_id")!=hostControl.NodeId)
                hostControl.Disconnect();
            string state=App.Text(value,"status");
            if(App.Worker&&hostControl!=null&&!hostLoop.Applying) {
                if(state=="stopped")hostControl.ObserveRuntime(App.Flag(settings,"host_local_hold")?"held":"dormant");
                else if(App.Flag(value,"running")&&(state=="online"||state=="offline"))hostControl.ObserveRuntime("ready");
            }
            string stateLabel=state=="shutting_down"?"正在保存并停止实验":state=="exit_failed"?"退出未完成":state=="online"?"已连接":state=="offline"?"主控离线":state=="unresponsive"?"主控连接异常":state=="port_conflict"?"主控端口冲突":state=="preparing"?"准备中":state=="starting"?"启动中":state=="stopped"?"已停止":state=="running"?"运行中":state=="failed"?"启动失败":state;
            string displayText=App.Text(value,"node_id",App.Worker?"算力客户端":"实验台")+" · "+stateLabel+"\n"+App.Text(value,"detail");
            object agentRaw;var agent=value.TryGetValue("controller_agent",out agentRaw)?agentRaw as Dictionary<string,object>:null;
            if(agent!=null)displayText+="\nAI 托管："+(App.Flag(agent,"enabled")&&App.Flag(agent,"provider_enabled")?"已开启 · 主控按需规划与检查":"未开启")+(string.IsNullOrEmpty(App.Text(agent,"active_run"))?"":" · 正在处理");
            object availabilityRaw;var availability=value.TryGetValue("availability",out availabilityRaw)?availabilityRaw as Dictionary<string,object>:null;
            if(availability!=null)displayText+="\n本机执行状态："+DesktopRuntime.ComputeState(value);
            string backendVersion=App.Text(value,"version");
            if(App.Worker) {
                displayText+="\n客户端版本："+App.Version;
                string installedVersion=App.Text(value,"installed_version");
                if(App.Flag(value,"running"))displayText+=" · 运行中后台版本："+(string.IsNullOrEmpty(backendVersion)?"无法确认":backendVersion);
                else if(!string.IsNullOrEmpty(installedVersion))displayText+=" · 已安装后台版本："+installedVersion+"（当前未运行）";
                string lastVersion=App.Text(value,"last_run_version");
                if(!App.Flag(value,"running")&&!string.IsNullOrEmpty(lastVersion))displayText+="\n上次运行版本："+lastVersion;
                if(state=="stopped")InstallCleanup.AfterVerification(installedVersion);
                if(startingAfterUpdate&&state=="stopped"&&UpdateService.BackendMatchesRelease(installedVersion,App.Version)) {
                    App.UpdateReport("backend_install","completed",installedVersion+"；后台保持停止");startingAfterUpdate=false;
                }
            } else if(!string.IsNullOrEmpty(backendVersion))displayText+="\n客户端版本："+App.Version+" · 后台版本："+backendVersion;
            if(App.Flag(value,"running")&&(App.Worker?(state=="online"||state=="offline"):App.Flag(value,"responsive")))
                InstallCleanup.AfterVerification(backendVersion);
            if(startingAfterUpdate&&App.Flag(value,"running")&&(App.Worker||App.Flag(value,"responsive"))&&UpdateService.BackendMatchesRelease(backendVersion,App.Version)) {
                App.UpdateReport("backend_start","completed",backendVersion);startingAfterUpdate=false;
            }
            string concise=App.Text(value,"node_id","Worker")+" · "+stateLabel;
            if(state!="online"&&state!="running"&&state!="stopped")concise+="\n"+App.Text(value,"detail");
            SetWorkerSummary(displayText,concise);
            if(App.Worker) {
                rowCompute.Text=availability==null?"—":DesktopRuntime.ComputeState(value);
                rowVersion.Text=App.Version+(string.IsNullOrEmpty(backendVersion)?"":" · 后台 "+backendVersion);
            }
            lastLog=App.Text(value,"log_path");
            if(App.Worker) {
                object raw;if(value.TryGetValue("candidates",out raw)&&raw is IList) foreach(object item in (IList)raw) {
                    var candidate=item as Dictionary<string,object>;if(candidate==null)continue;string path=App.Text(candidate,"path");
                    if(!configs.Contains(path)){configs.Add(path);existing.Items.Add(App.Text(candidate,"node_id")+" · "+path);}
                }
                if(lastLog.StartsWith("/"))lastLog="\\\\wsl.localhost\\"+SelectedDistribution+lastLog.Replace('/','\\');
            } else if(File.Exists(lastLog)) { using(var stream=new FileStream(lastLog,FileMode.Open,FileAccess.Read,FileShare.ReadWrite)) {if(stream.Length>48000)stream.Seek(-48000,SeekOrigin.End);using(var reader=new StreamReader(stream)){string text=reader.ReadToEnd();log.Text=text.Length>12000?text.Substring(text.Length-12000):text;}} }
        }
        async Task OpenAppWindow(string url) {
            string edge=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86),"Microsoft","Edge","Application","msedge.exe");
            if(!File.Exists(edge))edge=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),"Microsoft","Edge","Application","msedge.exe");
            if(!File.Exists(edge)){Process.Start(new ProcessStartInfo(url){UseShellExecute=true});return;}
            string profile=Path.Combine(App.SettingsRoot,"web-profile");
            if(browserWindowIcons==null)browserWindowIcons=new BrowserAppWindow(edge,profile);
            if(browserWindowUrl!=null&&browserWindowUrl!=url)await Task.Run(()=>browserWindowIcons.CloseOwnedWindows());
            await Task.Run(()=>browserWindowIcons.Open(()=>Process.Start(new ProcessStartInfo(edge,
                App.Arguments("--app="+url,"--user-data-dir="+profile,"--no-first-run","--no-default-browser-check")){
                    UseShellExecute=false,CreateNoWindow=true})));
            browserWindowUrl=url;
        }
    }
}
