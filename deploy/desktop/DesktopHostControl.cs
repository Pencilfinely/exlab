using System;
using System.Collections.Generic;
using System.IO;
using System.IO.Pipes;
using System.Net;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using System.Web.Script.Serialization;

namespace ExperimentManagerDesktop {
    // This connection runs in Windows and never needs a running WSL distribution.
    internal sealed class DesktopHostControl {
        readonly string path;
        readonly object syncGate=new object();
        readonly object stateGate=new object();
        Dictionary<string,object> link;
        string runtimeState="unknown";
        long activationAck;
        bool runtimeProtocol=true;
        internal Dictionary<string,object> Report { get; private set; }
        internal bool Linked { get { return link!=null; } }
        internal string NodeId { get { return link==null?"":App.Text(link,"node_id"); } }
        internal string Distribution { get { return link==null?"":App.Text(link,"distribution"); } }
        internal DesktopHostControl(string path) {
            this.path=path;
            try {
                var saved=App.Read(path);object raw;
                if(saved.TryGetValue("link",out raw))link=raw as Dictionary<string,object>;
                if(saved.TryGetValue("report",out raw))Report=raw as Dictionary<string,object>;
                if(link!=null)Validate(link);
            } catch(Exception) {link=null;Report=null;}
        }
        static void Validate(Dictionary<string,object> value) {
            Uri uri;
            if(!Uri.TryCreate(App.Text(value,"hub_url"),UriKind.Absolute,out uri)||
                    (uri.Scheme!="http"&&uri.Scheme!="https")||uri.UserInfo.Length>0||uri.Query.Length>0||uri.Fragment.Length>0||
                    App.Text(value,"token").Length<16||App.Text(value,"node_id").Length==0||
                    !Regex.IsMatch(App.Text(value,"host_id"),"\\A[a-f0-9]{32}\\z"))
                throw new InvalidDataException("Windows 控制连接无效，请启用算力后重新连接。");
        }
        void Save(){App.Write(path,new Dictionary<string,object>{{"link",link},{"report",Report}});}
        internal void Disconnect(){lock(stateGate){link=null;Report=null;Save();}}
        internal void Connect(Dictionary<string,object> info,string distribution) {
            var next=new Dictionary<string,object>{{"node_id",App.Text(info,"node_id")},{"hub_url",App.Text(info,"hub_url")},
                {"token",App.Text(info,"token")},{"distribution",distribution},{"host_id",Guid.NewGuid().ToString("N")}};
            Validate(next);lock(stateGate){link=next;Report=null;Save();}
        }
        internal void Observe(string intent,string phase,string detail,Dictionary<string,object> runtime=null) {
            bool released=runtime!=null&&App.Flag(runtime,"resources_released")&&App.Flag(runtime,"docker_stopped")&&App.Flag(runtime,"wsl_stopped");
            if(phase=="released"&&!released)throw new InvalidDataException("尚未确认 Docker / WSL 已释放。");
            lock(stateGate) {
            Report=new Dictionary<string,object>{{"intent",intent},{"phase",phase},{"detail",detail.Length>1000?detail.Substring(0,1000):detail},
                {"experiments_stopped",runtime!=null&&App.Flag(runtime,"agents_stopped")},
                {"docker_stopped",runtime!=null&&App.Flag(runtime,"docker_stopped")},
                {"wsl_stopped",runtime!=null&&App.Flag(runtime,"wsl_stopped")},{"resources_released",released}};
            Save();
            }
        }
        internal void ObserveRuntime(string state,long activation=0) {
            lock(stateGate) {
                runtimeState=state;
                if(activation>0&&state=="ready")activationAck=activation;
            }
        }
        internal static long Activation(Dictionary<string,object> desired) {
            long revision;
            return desired!=null&&Int64.TryParse(App.Text(desired,"activation_revision"),out revision)&&revision>0?revision:0;
        }
        internal static bool ShouldActivate(Dictionary<string,object> desired,bool localHold,bool restoringCenterRelease) {
            return !localHold&&App.Text(desired,"mode")=="available"&&(restoringCenterRelease||Activation(desired)>0);
        }
        internal Dictionary<string,object> Sync() {
            // A runtime operation and the regular heartbeat can both request a
            // sync. Serialize requests and snapshot the immutable link/report so
            // an older response cannot validate a newly connected node.
            lock(syncGate) {
                Dictionary<string,object> currentLink,currentReport;
                Dictionary<string,object> runtime;
                lock(stateGate) {
                    currentLink=link;currentReport=Report;
                    runtime=new Dictionary<string,object>{{"state",runtimeState}};
                    if(activationAck>0)runtime["activation_ack"]=activationAck;
                }
                var report=runtimeProtocol?(currentReport==null?new Dictionary<string,object>():new Dictionary<string,object>(currentReport)):currentReport;
                if(runtimeProtocol)report["runtime"]=runtime;
                Dictionary<string,object> desired;
                try {desired=SyncSnapshot(currentLink,report);}
                catch(WebException ex) {
                    var response=ex.Response as HttpWebResponse;
                    if(!runtimeProtocol||response==null||response.StatusCode!=HttpStatusCode.BadRequest)throw;
                    response.Dispose();
                    desired=SyncSnapshot(currentLink,currentReport);
                }
                runtimeProtocol=App.Text(desired,"runtime_protocol")=="1";
                return desired;
            }
        }
        static Dictionary<string,object> SyncSnapshot(Dictionary<string,object> link,Dictionary<string,object> report) {
            if(link==null)throw new InvalidOperationException("尚未连接 Windows 控制代理。");
            var json=new JavaScriptSerializer {MaxJsonLength=8*1024*1024};
            var request=(HttpWebRequest)WebRequest.Create(App.Text(link,"hub_url").TrimEnd('/')+"/api/host/sync");
            request.Method="POST";request.ContentType="application/json";request.Timeout=10000;request.ReadWriteTimeout=10000;
            request.Proxy=null;request.AllowAutoRedirect=false;
            request.Headers[HttpRequestHeader.Authorization]="Bearer "+App.Text(link,"token");
            byte[] bytes=Encoding.UTF8.GetBytes(json.Serialize(new Dictionary<string,object>{{"node_id",App.Text(link,"node_id")},
                {"host_id",App.Text(link,"host_id")},{"report",report}}));
            request.ContentLength=bytes.Length;using(var output=request.GetRequestStream())output.Write(bytes,0,bytes.Length);
            using(var response=request.GetResponse())using(var input=new StreamReader(response.GetResponseStream(),Encoding.UTF8)) {
                var value=json.Deserialize<Dictionary<string,object>>(input.ReadToEnd());object raw;
                var desired=value.TryGetValue("desired",out raw)?raw as Dictionary<string,object>:null;
                if(App.Text(value,"protocol")!="1"||App.Text(value,"node_id")!=App.Text(link,"node_id")||desired==null||
                        !Regex.IsMatch(App.Text(desired,"intent"),"\\A[a-f0-9]{64}\\z")||
                        Array.IndexOf(new[]{"available","drain","stop","release"},App.Text(desired,"mode"))<0)
                    throw new InvalidDataException("主控未提供有效的 Windows 控制请求。");
                return desired;
            }
        }
        internal static async Task<bool> RuntimeClosed() {
            return await RuntimeClosed(()=>Task.Run(()=>App.RunWithTimeout(15000,"wsl.exe","--list","--running","--quiet")),()=>Task.Run(()=>{
                try {
                    using(var pipe=new NamedPipeClientStream(".","dockerDesktopLinuxEngine",PipeDirection.InOut))pipe.Connect(150);
                    return false;
                } catch(TimeoutException){return true;}catch(UnauthorizedAccessException){return false;}catch(IOException){return true;}
            }));
        }
        internal static async Task<bool> RuntimeClosed(Func<Task<string>> readInventory,Func<Task<bool>> dockerStopped) {
            string inventory=await readInventory();
            return DesktopRuntime.RunningDistributions(inventory).Length==0&&await dockerStopped();
        }
        internal static Task<bool> DistributionRunning(string name) {
            return Task.Run(()=>Array.Exists(DesktopRuntime.RunningDistributions(
                App.RunWithTimeout(15000,"wsl.exe","--list","--running","--quiet")),
                item=>item.Equals(name,StringComparison.OrdinalIgnoreCase)));
        }
    }
    // Keep the Windows connection alive while a single runtime operation waits
    // for Docker or WSL. Tick never waits for that operation to complete.
    internal sealed class DesktopHostLoop {
        bool pulsing;
        internal bool Applying {get;private set;}
        internal Task Operation {get;private set;}
        internal async Task Tick(Func<Task<Dictionary<string,object>>> sync,
                Func<Dictionary<string,object>,Task> apply,Func<bool> canApply,Action<Exception> failed) {
            if(pulsing)return;
            pulsing=true;
            try {
                var desired=await sync();
                if(!Applying&&canApply()) {
                    Applying=true;
                    Operation=Run(desired,apply,failed);
                }
            } finally {pulsing=false;}
        }
        async Task Run(Dictionary<string,object> desired,Func<Dictionary<string,object>,Task> apply,Action<Exception> failed) {
            try {await apply(desired);}
            catch(Exception ex){failed(ex);}
            finally {Applying=false;}
        }
    }
}
