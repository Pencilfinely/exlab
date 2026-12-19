using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Security.Principal;
using System.Threading;
using System.Threading.Tasks;
using System.Xml;

namespace ExperimentManagerDesktop {
    internal sealed class WorkerBootConfig {
        public bool Enabled {get;set;}
        public string Distribution {get;set;}
        public string LinuxUser {get;set;}
        public string ServiceRoot {get;set;}
        public string NodeId {get;set;}
        public string EngineId {get;set;}
        public string EngineService {get;set;}
        public string OwnerSid {get;set;}
        public bool DedicatedDistribution {get;set;}
    }
    internal static class WorkerBoot {
        internal const int StartInstalledVersion=42;
        internal static string FilePath {get{return Path.Combine(App.SettingsRoot,"boot-config.json");}}
        internal static string StatusPath {get{return Path.Combine(App.SettingsRoot,"boot-status.json");}}
        internal static string TaskName {get{return "ExLab-Worker-Boot-"+WindowsIdentity.GetCurrent().User.Value;}}
        internal static string SuspendPath {get{return Path.Combine(App.SettingsRoot,"boot-suspend");}}
        internal static string DesktopPresencePath {get{return Path.Combine(App.SettingsRoot,"worker-desktop.lock");}}
        internal static FileStream AcquireUpdateLock() {
            Directory.CreateDirectory(App.SettingsRoot);
            return new FileStream(Path.Combine(App.SettingsRoot,"boot-update.lock"),FileMode.OpenOrCreate,FileAccess.ReadWrite,FileShare.None);
        }
        internal static FileStream OpenDesktopPresence() {
            // Register before the desktop reads settings. The boot updater
            // checks for this owner while holding the same handoff lock.
            using(AcquireUpdateLock())
                return new FileStream(DesktopPresencePath,FileMode.OpenOrCreate,FileAccess.ReadWrite,FileShare.Read);
        }
        internal static bool DesktopPresent(string path) {
            try {using(new FileStream(path,FileMode.OpenOrCreate,FileAccess.ReadWrite,FileShare.None))return false;}
            catch(IOException){return true;}
        }
        static string PowerShell {get{return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System),"WindowsPowerShell","v1.0","powershell.exe");}}
        static string LauncherArguments(string launcher) {
            return App.Arguments("-NoProfile","-NonInteractive","-WindowStyle","Hidden","-ExecutionPolicy","Bypass","-File",launcher);
        }
        internal static WorkerBootConfig Load() {
            return App.Json.ConvertToType<WorkerBootConfig>(App.Read(FilePath));
        }
        internal static bool Managed {get{return App.Worker&&Load().Enabled;}}
        internal static string ServiceName(WorkerBootConfig c) {return String.IsNullOrEmpty(c.EngineService)?"docker.service":c.EngineService;}
        internal static void Validate(WorkerBootConfig c) {
            if(c==null||String.IsNullOrWhiteSpace(c.Distribution)||c.Distribution.StartsWith("-")||c.Distribution.StartsWith("docker-desktop",StringComparison.OrdinalIgnoreCase)||
                !System.Text.RegularExpressions.Regex.IsMatch(c.LinuxUser??"","\\A[a-z_][a-z0-9_-]*\\z")||c.LinuxUser=="root"||
                String.IsNullOrEmpty(c.ServiceRoot)||!c.ServiceRoot.StartsWith("/")||String.IsNullOrEmpty(c.NodeId)||String.IsNullOrEmpty(c.EngineId)||
                c.OwnerSid!=WindowsIdentity.GetCurrent().User.Value||(ServiceName(c)!="docker.service"&&ServiceName(c)!="exlab-docker.service"))
                throw new InvalidDataException("无人值守配置不完整或不属于当前 Windows 账户，请重新检测环境。");
        }
        static string[] Args(WorkerBootConfig c,params string[] tail) {
            var args=new List<string>{"-d",c.Distribution,"-u",c.LinuxUser,"--exec"};args.AddRange(tail);return args.ToArray();
        }
        internal static string[] InstalledCommand(string distribution,string package,params string[] tail) {
            var c=Load();var args=new List<string>{"-d",distribution};
            if(c.Enabled){Validate(c);if(c.Distribution!=distribution)throw new IOException("无人值守发行版与安装目标不一致。");args.Add("-u");args.Add(c.LinuxUser);}
            args.Add("--exec");args.Add("bash");args.Add(package+"/Client-Worker.sh");args.AddRange(tail);
            if(c.Enabled&&Array.IndexOf(tail,"--service-root")<0){args.Add("--service-root");args.Add(c.ServiceRoot);}return args.ToArray();
        }
        internal static string DisplayStatus() {
            var state=App.Read(StatusPath);DateTime timestamp;
            bool fresh=DateTime.TryParse(App.Text(state,"time"),out timestamp)&&(DateTime.UtcNow-timestamp.ToUniversalTime()).TotalSeconds<90;
            string phase=App.Text(state,"status"),label;
            var labels=new Dictionary<string,string>{{"online","已连接"},{"offline","主控离线"},{"released","已停用"},{"waiting","等待主控"},{"stopping","正在停止"},{"failed","启动失败"},{"suspended","等待交接"}};
            if(!labels.TryGetValue(phase,out label))label="正在启动";
            return "后台 · "+(fresh?label:"等待状态更新")+"\n"+App.Text(state,"detail");
        }
        internal static bool CanAutoUpdate(Dictionary<string,object> state) {
            DateTime timestamp;string status=App.Text(state,"status");
            return (status=="online"||status=="offline")&&DateTime.TryParse(App.Text(state,"time"),out timestamp)&&
                (DateTime.UtcNow-timestamp.ToUniversalTime()).TotalSeconds<90;
        }
        internal static Dictionary<string,object> Command(WorkerBootConfig c,string action,params string[] options) {
            string package=App.RunWithTimeout(20000,"wsl.exe",Args(c,"wslpath","-a",App.Package)).Trim();
            var tail=new List<string>{"bash",package+"/Client-Worker.sh",action,"--service-root",c.ServiceRoot};tail.AddRange(options);
            return App.CommandWithTimeout(action=="storage-clean"||action=="storage-scan"?43200000:action=="gpu-enable"?300000:120000,"wsl.exe",Args(c,tail.ToArray()));
        }
        internal static Dictionary<string,object> OriginalStatus(string distribution) {
            string package=App.RunWithTimeout(20000,"wsl.exe","-d",distribution,"--exec","wslpath","-a",App.Package).Trim();
            return App.CommandWithTimeout(60000,"wsl.exe","-d",distribution,"--exec","bash",package+"/Client-Worker.sh","install-status");
        }
        internal static Dictionary<string,object> Inspect(WorkerBootConfig c) {
            string package=App.RunWithTimeout(20000,"wsl.exe",Args(c,"wslpath","-a",App.Package)).Trim();
            return App.CommandWithTimeout(60000,"wsl.exe",Args(c,"bash",package+"/Check-Unattended-Worker.sh",c.ServiceRoot??"",c.EngineId??""));
        }
        internal static string TaskXml(string launcher,string account) {
            // No credentials enter XML, command lines, files or diagnostics.
            var doc=new XmlDocument();doc.LoadXml("<Task version='1.2' xmlns='http://schemas.microsoft.com/windows/2004/02/mit/task'><RegistrationInfo><Description>ExLab unattended Worker</Description></RegistrationInfo><Triggers><BootTrigger><Enabled>true</Enabled><Delay>PT30S</Delay></BootTrigger></Triggers><Principals><Principal id='Owner'><UserId/><LogonType>Password</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals><Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries><StopIfGoingOnBatteries>false</StopIfGoingOnBatteries><StartWhenAvailable>true</StartWhenAvailable><ExecutionTimeLimit>PT0S</ExecutionTimeLimit><RestartOnFailure><Interval>PT1M</Interval><Count>10</Count></RestartOnFailure></Settings><Actions Context='Owner'><Exec><Command/><Arguments/></Exec></Actions></Task>");
            var ns=new XmlNamespaceManager(doc.NameTable);ns.AddNamespace("t",doc.DocumentElement.NamespaceURI);
            doc.SelectSingleNode("//t:UserId",ns).InnerText=account;
            doc.SelectSingleNode("//t:Command",ns).InnerText=PowerShell;
            doc.SelectSingleNode("//t:Arguments",ns).InnerText=LauncherArguments(launcher);
            return doc.OuterXml;
        }
        internal static string LauncherScript() {
            // Settings are UTF-8 without a BOM; Windows PowerShell defaults to ANSI.
            return "$ErrorActionPreference='Stop'\n$root=Split-Path -Parent $PSCommandPath\n$previous=''\nwhile($true){\n"+
                "$s=Get-Content -LiteralPath (Join-Path $root 'settings.json') -Encoding UTF8 -Raw | ConvertFrom-Json\n"+
                "$v=[string]$s.installed_version\nif($v -notmatch '^\\d+\\.\\d+\\.\\d+([-.][A-Za-z0-9.]+)?$' -or $v -eq $previous){throw 'Invalid installed version for boot handoff'}\n"+
                "if($s.install_dir){$exe=Join-Path $s.install_dir 'ExLabWorker.exe'}else{$exe=Join-Path $env:LOCALAPPDATA ('Programs\\ExperimentManager\\Worker\\'+$v+'\\ExLabWorker.exe')}\n"+
                // Waiting for the process tree would also wait for the WSL hold.
                "$p=Start-Process -FilePath $exe -ArgumentList '--boot-run' -WindowStyle Hidden -PassThru\n$p.WaitForExit()\n"+
                "if($p.ExitCode -ne "+StartInstalledVersion+"){exit $p.ExitCode}\n$previous=$v\n}\n";
        }
        internal static string RefreshLauncher() {
            string launcher=Path.Combine(App.SettingsRoot,"boot-launcher.ps1");
            Directory.CreateDirectory(App.SettingsRoot);File.WriteAllText(launcher,LauncherScript(),new System.Text.UTF8Encoding(true));
            return launcher;
        }
        internal static void Register(WorkerBootConfig c,string password) {
            Validate(c);
            string installed=App.Text(App.ReadSettings(),"install_dir",Path.Combine(InstallLayout.Legacy,App.Version));
            if(!String.Equals(Path.GetFullPath(App.Package),Path.GetFullPath(installed),StringComparison.OrdinalIgnoreCase))throw new InvalidOperationException("请先安装此版本，再配置开机任务。");
            if(String.IsNullOrEmpty(password))throw new ArgumentException("请输入 Windows 账户密码（不是 PIN），由任务计划程序保存。");
            if(!new WindowsPrincipal(WindowsIdentity.GetCurrent()).IsInRole(WindowsBuiltInRole.Administrator))throw new UnauthorizedAccessException("创建开机任务需要管理员权限。");
            // Stable launcher follows the installed version after updates.
            string launcher=RefreshLauncher();
            dynamic scheduler=Activator.CreateInstance(Type.GetTypeFromProgID("Schedule.Service"));scheduler.Connect();
            dynamic folder=scheduler.GetFolder("\\");
            string account=WindowsIdentity.GetCurrent().Name;
            folder.RegisterTask(TaskName,TaskXml(launcher,account),6,account,password,1,null);
            c.Enabled=true;App.Write(FilePath,c);
        }
        internal static void CheckCredentials(string password) {
            if(String.IsNullOrEmpty(password))throw new ArgumentException("请输入 Windows 账户密码（不是 PIN）。");
            dynamic scheduler=Activator.CreateInstance(Type.GetTypeFromProgID("Schedule.Service"));scheduler.Connect();
            dynamic folder=scheduler.GetFolder("\\");
            string name=TaskName+"-CredentialCheck-"+Guid.NewGuid().ToString("N"),account=WindowsIdentity.GetCurrent().Name;
            var doc=new XmlDocument();doc.LoadXml(TaskXml(Path.Combine(App.SettingsRoot,"boot-launcher.ps1"),account));
            var ns=new XmlNamespaceManager(doc.NameTable);ns.AddNamespace("t",doc.DocumentElement.NamespaceURI);
            var enabled=doc.CreateElement("Enabled",doc.DocumentElement.NamespaceURI);enabled.InnerText="false";
            doc.SelectSingleNode("//t:Settings",ns).AppendChild(enabled);
            bool created=false;
            try {folder.RegisterTask(name,doc.OuterXml,2,account,password,1,null);created=true;}
            finally {if(created)folder.DeleteTask(name,0);}
        }
        internal static void DisableAutostart() {
            dynamic scheduler=Activator.CreateInstance(Type.GetTypeFromProgID("Schedule.Service"));scheduler.Connect();
            scheduler.GetFolder("\\").GetTask(TaskName).Enabled=false;
        }
        internal static void Request(string mode) {
            if(mode!="available"&&mode!="release")throw new ArgumentException("Unsupported local request");
            App.Write(Path.Combine(App.SettingsRoot,"boot-request.json"),new{mode=mode});
        }
        internal static void EnsureHost() {
            if(!Managed||File.Exists(SuspendPath)||WorkerMigration.Pending)return;
            try {using(new FileStream(Path.Combine(App.SettingsRoot,"boot-owner.lock"),FileMode.OpenOrCreate,FileAccess.ReadWrite,FileShare.None)){} }
            catch(IOException){return;}
            string launcher=Path.Combine(App.SettingsRoot,"boot-launcher.ps1");
            if(!File.Exists(launcher))launcher=RefreshLauncher();
            using(var process=Process.Start(new ProcessStartInfo(PowerShell,LauncherArguments(launcher)){
                UseShellExecute=false,CreateNoWindow=true,WindowStyle=ProcessWindowStyle.Hidden})){}
        }
        internal static async Task SuspendForUpdate() {
            App.Write(SuspendPath,new{time=DateTime.UtcNow.ToString("o")});
            var until=DateTime.UtcNow.AddSeconds(90);
            while(true) {
                try {using(new FileStream(Path.Combine(App.SettingsRoot,"boot-owner.lock"),FileMode.OpenOrCreate,FileAccess.ReadWrite,FileShare.None))return;}
                catch(IOException) {if(DateTime.UtcNow>=until)throw new IOException("无人值守后台仍在操作，请稍后重试更新。");}
                await Task.Delay(500);
            }
        }
        internal static void ResumeAfterUpdate(){if(File.Exists(SuspendPath))File.Delete(SuspendPath);EnsureHost();}
        internal static string Desired(string local,Dictionary<string,object> desired,bool known) {
            if(local=="release")return "release";
            if(!known)return "wait";
            string mode=App.Text(desired,"mode");
            return mode=="release"?"release":"available";
        }
        static Process EnsureHold(WorkerBootConfig c,Process hold) {
            if(hold!=null&&!hold.HasExited)return hold;
            if(hold!=null)hold.Dispose();
            string package=App.RunWithTimeout(20000,"wsl.exe",Args(c,"wslpath","-a",App.Package)).Trim();
            return Process.Start(new ProcessStartInfo("wsl.exe",App.Arguments(Args(c,"bash",package+"/Client-Worker.sh","_hold","--service-root",c.ServiceRoot))){UseShellExecute=false,CreateNoWindow=true});
        }
        internal static int Run() {
            Directory.CreateDirectory(App.SettingsRoot);
            FileStream owner;
            try {owner=new FileStream(Path.Combine(App.SettingsRoot,"boot-owner.lock"),FileMode.OpenOrCreate,FileAccess.ReadWrite,FileShare.None);}
            catch(IOException){return 0;}
            using(owner) {
                var c=Load();Validate(c);if(!c.Enabled)return 0;
                var host=new DesktopHostControl(Path.Combine(App.SettingsRoot,"host-control.json"));
                var retry=new DesktopRetrySchedule();Process hold=null;
                var updates=new WorkerBootUpdater(c);
                Dictionary<string,object> desired=null;bool known=false;
                try {while(Load().Enabled) {
                    try {
                        if(File.Exists(SuspendPath)||WorkerMigration.Pending){WriteStatus("suspended","等待更新或迁移交接。");return 0;}
                        string installed=App.Text(App.ReadSettings(),"installed_version");
                        if(!String.IsNullOrEmpty(installed)&&UpdateService.CompareVersions(installed,App.Version)>0)return StartInstalledVersion;
                        if(host.Linked) {
                            if(host.NodeId!=c.NodeId||host.Distribution!=c.Distribution)throw new IOException("Windows 控制连接与无人值守节点不一致，请重新检测并配置。");
                            try {desired=host.Sync();known=true;}catch(System.Net.WebException){ /* Retain last confirmed policy during an outage. */ }
                        }
                        string local=App.Text(App.Read(Path.Combine(App.SettingsRoot,"boot-request.json")),"mode","available");
                        string mode=Desired(local,desired,known),intent=mode+"/"+(desired==null?"":App.Text(desired,"intent"));
                        if(mode=="wait"){WriteStatus("waiting","等待主控策略确认，尚未启用算力。");Thread.Sleep(5000);continue;}
                        if(!retry.Ready(intent,DateTime.UtcNow)){Thread.Sleep(1000);continue;}
                        if(mode=="release") {
                            {
                                var running=DesktopRuntime.RunningDistributions(App.RunWithTimeout(15000,"wsl.exe","--list","--running","--quiet"));
                                if(Array.Exists(running,n=>n.Equals(c.Distribution,StringComparison.OrdinalIgnoreCase))) {
                                    Command(c,"deactivate");
                                    DesktopLifecycle.WaitForStopped(()=>Task.FromResult(Command(c,"status")),s=>{
                                        WriteStatus("stopping",App.Text(s,"detail"));
                                        if(host.Linked) {try{desired=host.Sync();}catch(System.Net.WebException){}}
                                    },TimeSpan.FromMinutes(10),finalStatus:"stopped").GetAwaiter().GetResult();
                                    if(local!="release"&&desired!=null&&App.Text(desired,"mode")!="release")continue;
                                    var state=Command(c,"runtime-release");
                                    if(!App.Flag(state,"can_stop_docker")||!App.Flag(state,"can_terminate_wsl"))throw new IOException(App.Text(state,"detail","运行环境仍有其他工作，已保留。"));
                                    if(!c.DedicatedDistribution)throw new IOException("算力已停止；此 Ubuntu 未授权作为专用环境关闭，WSL 保留。");
                                    if(hold!=null){if(!hold.HasExited)hold.Kill();hold.Dispose();hold=null;}
                                    if(ServiceName(c)=="docker.service")App.RunWithTimeout(30000,"wsl.exe","-d",c.Distribution,"-u","root","--exec","systemctl","stop","docker.service","docker.socket");
                                    else App.RunWithTimeout(30000,"wsl.exe","-d",c.Distribution,"-u","root","--exec","systemctl","stop",ServiceName(c));
                                    App.RunWithTimeout(30000,"wsl.exe","--terminate",c.Distribution);
                                    var remaining=DesktopRuntime.RunningDistributions(App.RunWithTimeout(15000,"wsl.exe","--list","--running","--quiet"));
                                    if(Array.Exists(remaining,n=>n.Equals(c.Distribution,StringComparison.OrdinalIgnoreCase)))throw new IOException("Ubuntu 仍在运行，尚未确认释放。");
                                }
                            }
                            WriteStatus("released","算力已停用，指定 Ubuntu 已关闭；Windows 控制连接仍在线。");
                            host.ObserveRuntime(local=="release"?"held":"dormant");
                            if(desired!=null&&App.Text(desired,"mode")=="release")host.Observe(App.Text(desired,"intent"),"released","无人值守运行环境已释放。",new Dictionary<string,object>{{"resources_released",true},{"docker_stopped",true},{"wsl_stopped",true},{"agents_stopped",true}});
                        } else {
                            if(desired!=null&&App.Flag(desired,"require_ac")&&System.Windows.Forms.SystemInformation.PowerStatus.PowerLineStatus!=System.Windows.Forms.PowerLineStatus.Online)
                                throw new IOException("主控要求接通电源，尚未确认供电；保持等待。");
                            var current=Command(c,"status");
                            if(App.Flag(current,"running")&&(App.Text(current,"status")=="online"||App.Text(current,"status")=="offline")) {
                                InstallCleanup.AfterVerification(App.Text(current,"version"));
                                hold=EnsureHold(c,hold);
                                host.ObserveRuntime("ready",DesktopHostControl.Activation(desired));
                                if(desired!=null)host.Observe(App.Text(desired,"intent"),"retained","Docker / WSL 已启用，Worker 正在运行。");
                                WriteStatus(App.Text(current,"status"),App.Text(current,"detail"));
                                if(updates.Tick())return StartInstalledVersion;
                                retry.Completed();Thread.Sleep(5000);continue;
                            }
                            WriteStatus("starting","正在检查独立 Docker 与 GPU…");
                            host.ObserveRuntime("starting");
                            if(desired!=null)host.Observe(App.Text(desired,"intent"),"restarting","正在启用 Docker / WSL 并检查 GPU。");
                            App.RunWithTimeout(45000,"wsl.exe","-d",c.Distribution,"-u","root","--exec","systemctl","start",ServiceName(c));
                            var check=Inspect(c);if(!App.Flag(check,"ready")||App.Text(check,"node_id")!=c.NodeId)throw new IOException(App.Text(check,"detail","节点检查未通过。"));
                            var state=Command(c,"start");
                            hold=EnsureHold(c,hold);
                            WriteStatus(App.Text(state,"status"),App.Text(state,"detail"));
                            if(App.Text(state,"status")=="failed"||App.Text(state,"status")=="exit_failed")throw new IOException(App.Text(state,"detail"));
                        }
                        retry.Completed();Thread.Sleep(5000);
                    } catch(Exception ex){WriteStatus("failed",ex.Message);host.ObserveRuntime("unknown");if(host.Linked&&desired!=null){try{host.Observe(App.Text(desired,"intent"),"blocked",ex.Message);}catch(Exception){}}retry.Failed(DateTime.UtcNow);Thread.Sleep(1000);}
                }} finally {if(hold!=null)hold.Dispose();}
            }
            return 0;
        }
        static void WriteStatus(string status,string detail) {App.Write(StatusPath,new{time=DateTime.UtcNow.ToString("o"),status=status,detail=detail,pid=Process.GetCurrentProcess().Id});}
    }

    internal sealed class WorkerBootUpdater {
        readonly WorkerBootConfig config;
        Task<Tuple<UpdateRelease,string>> checking;
        Tuple<UpdateRelease,string> pending;
        DateTime next;

        internal WorkerBootUpdater(WorkerBootConfig config) {this.config=config;}

        static bool Enabled() {
            if(!App.Flag(App.ReadSettings(),"auto_update")||WorkerMigration.Pending||File.Exists(WorkerBoot.SuspendPath)||
                App.Text(App.Read(Path.Combine(App.SettingsRoot,"boot-request.json")),"mode")=="release")return false;
            // A desktop client can share settings from another login session.
            if(WorkerBoot.DesktopPresent(WorkerBoot.DesktopPresencePath))return false;
            Mutex client;
            if(!Mutex.TryOpenExisting(App.InstanceKey,out client))return true;
            client.Dispose();return false;
        }

        internal bool Tick() {
            try {
                if(checking!=null) {
                    if(!checking.IsCompleted)return false;
                    var completed=checking;checking=null;
                    pending=completed.GetAwaiter().GetResult();
                    next=pending==null?DateTime.UtcNow.AddHours(1):DateTime.UtcNow;
                }
                if(!Enabled()||DateTime.UtcNow<next)return false;
                if(pending==null) {
                    checking=Task.Run(()=>{
                        var release=UpdateService.Check(App.Version,true);
                        if(release==null)return null;
                        App.UpdateReport("boot_download","running","正在下载 Worker "+release.Version);
                        return Tuple.Create(release,UpdateService.Download(release,Path.Combine(App.SettingsRoot,"updates"),null,CancellationToken.None));
                    });
                    return false;
                }
                using(WorkerBoot.AcquireUpdateLock()) {
                    if(!Enabled())return false;
                    if(Install(pending.Item1,pending.Item2))return true;
                    next=DateTime.UtcNow.AddSeconds(30);
                }
            } catch(Exception ex) {
                pending=null;next=DateTime.UtcNow.AddMinutes(5);
                App.UpdateReport("boot_update","retry",ex.Message);
            }
            return false;
        }

        bool Install(UpdateRelease release,string installer) {
            var ready=WorkerBoot.Command(config,"update-status");
            if(!App.Flag(ready,"ready_for_update")||!App.Flag(ready,"running")) {
                App.UpdateReport("boot_update","waiting",App.Text(ready,"detail"));
                return false;
            }
            App.VerifyUpdateInstaller(release,installer);
            if(!Enabled())return false;
            App.UpdateReport("boot_update","running","正在交接无人值守 Worker "+release.Version);
            Handoff(action=>WorkerBoot.Command(config,action),()=>{
                UpdateService.ValidateDownloaded(release,installer);
                string result=Path.Combine(App.SettingsRoot,"boot-install-result.json");
                App.RunWithTimeout(240000,installer,"--install","--apply-update","--boot-update","--report",result);
                if(App.Text(App.Read(result),"status")!="installed"||App.Text(App.ReadSettings(),"installed_version")!=release.Version)
                    throw new IOException("无法确认无人值守 Worker 已安装新版。");
                App.UpdateReport("boot_update","completed","已安装 Worker "+release.Version+"，正在恢复管理服务。");
            });
            return true;
        }

        internal static void Handoff(Func<string,Dictionary<string,object>> command,Action install) {
            var stopped=command("stop-for-update");
            if(!App.Flag(stopped,"ready_for_update"))throw new IOException(App.Text(stopped,"detail","暂时无法安全停止管理代理。"));
            DesktopLifecycle.WaitForStopped(()=>Task.FromResult(command("status")),null,TimeSpan.FromSeconds(30)).GetAwaiter().GetResult();
            DesktopLifecycle.RequireInstallReady(command("install-status"),true);
            install();
        }
    }
}
