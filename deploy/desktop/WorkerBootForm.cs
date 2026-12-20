using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Security.Principal;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace ExperimentManagerDesktop {
    internal sealed class WorkerBootForm:Form {
        readonly TextBox distribution=UiTheme.NewField(340,false),linuxUser=UiTheme.NewField(340,false),serviceRoot=UiTheme.NewField(580,false);
        readonly TextBox password=UiTheme.NewField(340,true);
        readonly Label status=UiTheme.NewText("",640,UiRole.Body);
        readonly Button enable=UiTheme.NewButton("开启开机启动",UiRole.Primary);
        readonly CheckBox dedicated=UiTheme.NewCheck("此 Ubuntu 专供 Worker 使用，释放资源时允许关闭它");
        readonly UiProgress busyBar=UiTheme.NewProgress(4);
        WorkerBootConfig checkedConfig;bool working;
        internal WorkerBootForm(string ownerSid=null) {
            if(ownerSid!=null&&ownerSid!=WindowsIdentity.GetCurrent().User.Value)throw new InvalidOperationException("请使用拥有 WSL 的同一 Windows 账户提升权限，不能切换管理员账户。");
            Text="Worker · 开机启动设置";Size=UiTheme.Sz(740,650);MinimumSize=Size;StartPosition=FormStartPosition.CenterParent;
            // Execute() toggles Controls[0]; the layout panel must stay the first child.
            var layout=new FlowLayoutPanel {Dock=DockStyle.Fill,FlowDirection=FlowDirection.TopDown,WrapContents=false,AutoScroll=true,Padding=UiTheme.Pad(UiTheme.Space5)};Controls.Add(layout);
            layout.Controls.Add(UiTheme.NewHeading("开机启动设置",640));
            layout.Controls.Add(UiTheme.NewCopy("已有独立环境：检测通过后开启。",640));
            Add(layout,"WSL 发行版",distribution);Add(layout,"Linux 普通用户名",linuxUser);Add(layout,"Worker 服务目录（可留空）",serviceRoot);
            Add(layout,"Windows 账户 "+WindowsIdentity.GetCurrent().Name+" 的密码（不是 PIN）",password);
            layout.Controls.Add(dedicated);
            var saved=WorkerBoot.Load();distribution.Text=saved.Distribution??App.Text(App.ReadSettings(),"distribution");linuxUser.Text=saved.LinuxUser??"";serviceRoot.Text=saved.ServiceRoot??"";
            dedicated.Checked=saved.DedicatedDistribution;
            password.Enabled=new WindowsPrincipal(WindowsIdentity.GetCurrent()).IsInRole(WindowsBuiltInRole.Administrator);
            EventHandler changed=(s,e)=>{checkedConfig=null;enable.Enabled=false;};distribution.TextChanged+=changed;linuxUser.TextChanged+=changed;serviceRoot.TextChanged+=changed;
            var actions=UiTheme.NewRow(660);layout.Controls.Add(actions);
            var check=UiTheme.NewButton("检测独立环境",UiRole.Secondary);actions.Controls.Add(check);check.Click+=async(s,e)=>await Execute(async()=>{
                var c=new WorkerBootConfig {Distribution=distribution.Text.Trim(),LinuxUser=linuxUser.Text.Trim(),ServiceRoot=serviceRoot.Text.Trim(),OwnerSid=WindowsIdentity.GetCurrent().User.Value};
                if(String.IsNullOrWhiteSpace(c.Distribution)||c.Distribution.StartsWith("-")||!System.Text.RegularExpressions.Regex.IsMatch(c.LinuxUser,"\\A[a-z_][a-z0-9_-]*\\z")||c.LinuxUser=="root")throw new ArgumentException("请填写发行版和原节点的普通 Linux 用户名。");
                UiTheme.ShowProgress(status,"正在检测 Docker、GPU 和节点身份…");
                var result=await Task.Run(()=>WorkerBoot.Inspect(c));
                if(!App.Flag(result,"ready"))throw new InvalidOperationException(App.Text(result,"detail"));
                c.ServiceRoot=App.Text(result,"service_root");c.NodeId=App.Text(result,"node_id");c.EngineId=App.Text(result,"engine_id");c.EngineService=App.Text(result,"engine_service");WorkerBoot.Validate(c);
                checkedConfig=c;enable.Enabled=true;UiTheme.Show(status,App.Text(result,"detail")+"\n节点："+c.NodeId+"。未登录重启验收尚未完成。",UiRole.StatusOk);
            });
            enable.Enabled=false;actions.Controls.Add(enable);enable.Click+=async(s,e)=>await Execute(async()=>{
                if(checkedConfig==null)throw new InvalidOperationException("请先检测环境。");
                if(!await EnsureElevation())return;
                var settings=App.ReadSettings();string oldDistro=App.Text(settings,"distribution");
                if(oldDistro.Length>0) {
                    // Query the old distro's default user; never guess it from the new environment.
                    var previous=await Task.Run(()=>WorkerBoot.OriginalStatus(oldDistro));
                    if(!App.Flag(previous,"ready_for_install"))throw new InvalidOperationException("原节点仍在运行，请先完成实验并停用原 Worker。");
                    if(App.Text(previous,"node_id").Length>0&&App.Text(previous,"node_id")!=checkedConfig.NodeId)throw new InvalidOperationException("请选择原节点迁移后的配置；不能用其他节点覆盖此客户端。");
                }
                var checkedAgain=await Task.Run(()=>WorkerBoot.Inspect(checkedConfig));
                if(!App.Flag(checkedAgain,"ready"))throw new InvalidOperationException(App.Text(checkedAgain,"detail"));
                var target=await Task.Run(()=>WorkerBoot.Command(checkedConfig,"install-status"));
                if(!App.Flag(target,"ready_for_install"))throw new InvalidOperationException("目标环境的 Worker 尚未停止，请先停止原管理进程再登记。");
                var info=await Task.Run(()=>WorkerBoot.Command(checkedConfig,"host-info"));
                if(App.Text(info,"node_id")!=checkedConfig.NodeId)throw new InvalidOperationException("节点身份已变化。");
                checkedConfig.DedicatedDistribution=dedicated.Checked;
                try {
                    await WorkerBoot.SuspendForUpdate();
                    WorkerBoot.Register(checkedConfig,password.Text);password.Clear();
                    new DesktopHostControl(System.IO.Path.Combine(App.SettingsRoot,"host-control.json")).Connect(info,checkedConfig.Distribution);
                    settings["distribution"]=checkedConfig.Distribution;App.SaveSettings(settings);
                    WorkerBoot.Request("available");
                } finally {WorkerBoot.ResumeAfterUpdate();}
                UiTheme.Show(status,"开机任务已登记，后台正在启动。需重启并保持未登录，从另一设备验收 GPU 任务。",UiRole.StatusOk);
            });
            var disable=UiTheme.NewButton("关闭自启动",UiRole.Danger);disable.Visible=saved.Enabled;actions.Controls.Add(disable);disable.Click+=async(s,e)=>await Execute(async()=>{
                if(!await EnsureElevation())return;
                WorkerBoot.DisableAutostart();UiTheme.Show(status,"已关闭下次开机启动；当前运行和节点数据保留。",UiRole.StatusOk);
            });
            var help=UiTheme.NewButton("帮助",UiRole.Ghost);actions.Controls.Add(help);help.Click+=(s,e)=>App.OpenFile(System.IO.Path.Combine(App.Package,"docs","UNATTENDED-WORKER.zh-CN.md"));
            busyBar.Visible=false;busyBar.Marquee=true;layout.Controls.Add(busyBar);
            layout.Controls.Add(status);UiTheme.ShowProgress(status,saved.Enabled?"已配置无人值守模式；可重新检测、更新账户密码或关闭自启动。":"尚未登记任务。环境检测通过后才能开启。");
            FormClosed+=(s,e)=>password.Clear();
            FormClosing+=(s,e)=>{if(working){e.Cancel=true;UiTheme.ShowProgress(status,"正在完成当前操作，请稍候。");}};
            UiTheme.Apply(this);UiTheme.Watch(this);
        }
        async Task<bool> EnsureElevation() {
            if(new WindowsPrincipal(WindowsIdentity.GetCurrent()).IsInRole(WindowsBuiltInRole.Administrator))return true;
            password.Clear();
            using(var elevated=Process.Start(new ProcessStartInfo(System.IO.Path.Combine(App.Package,App.Executable),App.Arguments("--boot-settings","--owner-sid",WindowsIdentity.GetCurrent().User.Value)){UseShellExecute=true,Verb="runas"}))await Task.Run(()=>elevated.WaitForExit());
            working=false;Close();return false;
        }
        static void Add(Control parent,string text,Control input){
            var label=UiTheme.NewText(text,0,UiRole.Muted);label.Margin=UiTheme.Pad(0,UiTheme.Space2,0,UiTheme.Space1);
            parent.Controls.Add(label);parent.Controls.Add(input);
        }
        async Task Execute(Func<Task> action){
            if(working)return;working=true;SetWorking(true);UseWaitCursor=true;busyBar.Visible=true;
            try{await action();}catch(Exception ex){UiTheme.ShowError(status,ex.Message);password.Clear();}
            finally{working=false;if(!IsDisposed){SetWorking(false);UseWaitCursor=false;busyBar.Visible=false;enable.Enabled=checkedConfig!=null;}}
        }
        // Controls[0] stays the layout panel. Only its interactive children are
        // suspended, so the status line and the progress track keep updating.
        readonly List<KeyValuePair<Control,bool>> restore=new List<KeyValuePair<Control,bool>>();
        void SetWorking(bool value){
            var host=Controls[0];
            if(value) {
                restore.Clear();
                foreach(Control control in host.Controls) if(control!=status&&control!=busyBar) { restore.Add(new KeyValuePair<Control,bool>(control,control.Enabled)); control.Enabled=false; }
            } else {
                foreach(var pair in restore) if(!pair.Key.IsDisposed) pair.Key.Enabled=pair.Value;
                restore.Clear();
            }
        }
    }
}
