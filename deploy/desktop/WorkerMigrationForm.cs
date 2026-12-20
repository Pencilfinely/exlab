using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Security.Principal;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace ExperimentManagerDesktop {
    internal sealed class WorkerMigrationForm:Form {
        readonly TextBox source=UiTheme.NewField(590,false),folder=UiTheme.NewField(590,false),dataFolder=UiTheme.NewField(590,false);
        readonly TextBox password=UiTheme.NewField(400,true);
        readonly Label status=UiTheme.NewText("",620,UiRole.Body);
        readonly Label bootStatus=UiTheme.NewText("",620,UiRole.Muted);
        readonly CheckBox dedicated=UiTheme.NewCheck("允许关闭 Ubuntu；改盘时重启空闲 Docker / WSL");
        readonly Button start=UiTheme.NewButton("迁移并开启",UiRole.Primary),recover=UiTheme.NewButton("恢复原节点",UiRole.Danger),cancel=UiTheme.NewButton("取消迁移",UiRole.Danger);
        readonly TextBox details=new TextBox {Multiline=true,ReadOnly=true,ScrollBars=ScrollBars.Vertical,Width=UiTheme.Px(620),Height=UiTheme.Px(130),Visible=false,BorderStyle=BorderStyle.FixedSingle};
        readonly UiProgress progress=UiTheme.NewProgress(6);
        readonly FlowLayoutPanel inputs=UiTheme.NewStack(620),advanced=UiTheme.NewStack(620);
        bool working,observing; readonly bool admin;
        readonly Timer monitor=new Timer {Interval=1000};
        readonly DesktopIcons icons=new DesktopIcons();
        NotifyIcon tray;
        internal WorkerMigrationForm(string ownerSid=null,string selectedSource=null,string selectedFolder=null,bool confirmed=false,string selectedDataFolder=null) {
            if(ownerSid!=null&&ownerSid!=WindowsIdentity.GetCurrent().User.Value)throw new IOException("请使用原 Windows 账户授权。");
            Text="Worker · 开机启动";Size=UiTheme.Sz(720,740);MinimumSize=UiTheme.Sz(700,540);StartPosition=FormStartPosition.CenterParent;
            var panel=new FlowLayoutPanel {Dock=DockStyle.Fill,FlowDirection=FlowDirection.TopDown,WrapContents=false,AutoScroll=true,Padding=UiTheme.Pad(UiTheme.Space6)};Controls.Add(panel);
            panel.Controls.Add(UiTheme.NewHeading("开机运行，无需登录",620));
            panel.Controls.Add(UiTheme.NewCopy("默认原位切换，不复制 Ubuntu 和实验数据。等待当前实验结束后自动迁移；可关闭窗口。",620));
            source.Text=selectedSource??App.Text(App.ReadSettings(),"distribution");
            if(String.IsNullOrWhiteSpace(source.Text)) {
                var choices=Array.FindAll(App.RegisteredDistributions(),n=>!n.StartsWith("docker-desktop",StringComparison.OrdinalIgnoreCase));
                if(choices.Length==1)source.Text=choices[0];
            }
            folder.Text=selectedFolder??Path.Combine(WorkerMigration.SuggestedFolder(),"MigrationBackups");
            dataFolder.Text=selectedDataFolder??WorkerDataMove.Suggested(source.Text);
            panel.Controls.Add(inputs);
            var selection=UiTheme.NewText("环境："+(source.Text.Length>0?source.Text:"待选择"),620,UiRole.Body);inputs.Controls.Add(selection);
            Add(inputs,"Worker 数据位置（默认保留原位置，换盘可选）",dataFolder);
            var diskActions=UiTheme.NewRow(620);
            var chooseData=UiTheme.NewButton("选择数据目录",UiRole.Secondary);var checkSpace=UiTheme.NewButton("检测空间",UiRole.Secondary);
            diskActions.Controls.Add(chooseData);diskActions.Controls.Add(checkSpace);inputs.Controls.Add(diskActions);
            chooseData.Click+=(s,e)=>{using(var dialog=new FolderBrowserDialog {Description="选择空目录或创建新目录，用于 Ubuntu、镜像和实验数据",SelectedPath=dataFolder.Text})if(dialog.ShowDialog(this)==DialogResult.OK)dataFolder.Text=dialog.SelectedPath;};
            checkSpace.Click+=async(s,e)=>await Execute(async()=>{ShowProgress("正在检测数据位置和空间…");ShowProgress(await WorkerMigration.PreviewSpace(source.Text.Trim(),dataFolder.Text.Trim(),folder.Text.Trim()));},false);
            inputs.Controls.Add(UiTheme.NewLink("环境与配置备份位置",()=>advanced.Visible=!advanced.Visible));
            Add(advanced,"原 Ubuntu",source);Add(advanced,"配置备份目录",folder);
            var browse=UiTheme.NewButton("选择目录",UiRole.Secondary);advanced.Controls.Add(browse);
            browse.Click+=(s,e)=>{using(var dialog=new FolderBrowserDialog {SelectedPath=folder.Text})if(dialog.ShowDialog(this)==DialogResult.OK)folder.Text=dialog.SelectedPath;};
            advanced.Visible=String.IsNullOrWhiteSpace(source.Text);inputs.Controls.Add(advanced);
            source.TextChanged+=(s,e)=>selection.Text="环境："+source.Text;
            Add(inputs,"Windows 登录密码（不是 PIN）",password);
            inputs.Controls.Add(UiTheme.NewCopy(WindowsIdentity.GetCurrent().Name+" · 密码由 Windows 保存",620));
            dedicated.Checked=confirmed;inputs.Controls.Add(dedicated);
            var actions=UiTheme.NewRow(620);actions.Margin=UiTheme.Pad(0,UiTheme.Space4,0,UiTheme.Space2);
            panel.Controls.Add(actions);actions.Controls.Add(start);actions.Controls.Add(recover);actions.Controls.Add(cancel);
            cancel.Visible=false;
            progress.Visible=false;progress.Maximum=8;progress.Dock=DockStyle.None;progress.Width=UiTheme.Px(620);
            panel.Controls.Add(progress);panel.Controls.Add(status);panel.Controls.Add(bootStatus);
            panel.Controls.Add(UiTheme.NewLink("查看详情",()=>details.Visible=!details.Visible));panel.Controls.Add(details);
            var secondary=UiTheme.NewRow(620);panel.Controls.Add(secondary);
            secondary.Controls.Add(UiTheme.NewLink("已有独立环境",()=>{if(!working)using(var form=new WorkerBootForm())form.ShowDialog(this);}));
            secondary.Controls.Add(UiTheme.NewLink("帮助",()=>App.OpenFile(Path.Combine(App.Package,"docs","UNATTENDED-WORKER.zh-CN.md"))));
            admin=new WindowsPrincipal(WindowsIdentity.GetCurrent()).IsInRole(WindowsBuiltInRole.Administrator);
            tray=new NotifyIcon {Icon=icons.TrayIcon,Text="Worker · 迁移队列"};
            var menu=new ContextMenuStrip();menu.Items.Add("查看迁移进度",null,(s,e)=>OpenQueue());
            menu.Items.Add("取消迁移",null,(s,e)=>{if(WorkerMigration.Pending&&WorkerMigration.CanRollback(App.Read(WorkerMigration.ActivePath)))WorkerMigration.Cancel();});
            tray.ContextMenuStrip=menu;tray.DoubleClick+=(s,e)=>OpenQueue();
            monitor.Tick+=(s,e)=>{
                UiTheme.SyncIfChanged();
                try {
                    bool active=WorkerMigration.Running;
                    if(active&&WorkerMigration.Pending)ShowProgress(WorkerMigration.Status);
                    if(!working) {
                        if(observing&&!active)ShowProgress(App.Text(App.Read(WorkerMigration.ActivePath),"stage","迁移后台已退出，请检查状态。"));
                        observing=active;RefreshMode();
                    }
                }catch(IOException){}catch(UnauthorizedAccessException){}
            };monitor.Start();
            password.Enabled=admin;RefreshMode();
            UiTheme.Mark(details,UiRole.Mono);UiTheme.Apply(this);UiTheme.Watch(this);
            start.Click+=async(s,e)=>await Execute(async()=>{
                if(WorkerMigration.Pending&&!WorkerMigration.CanRollback(App.Read(WorkerMigration.ActivePath))){if(await Elevate())await WorkerMigration.Finish(new Progress<string>(ShowProgress));return;}
                if(WorkerBoot.Managed&&!WorkerMigration.Pending){WorkerBoot.ResumeAfterUpdate();ShowProgress("开机任务已登记，下方显示后台实时状态。");return;}
                if(!await Elevate())return;
                if(!dedicated.Checked)throw new IOException("请确认允许暂时关闭原 Ubuntu。");
                await WorkerMigration.Migrate(source.Text.Trim(),folder.Text.Trim(),password.Text,new Progress<string>(ShowProgress),dataFolder.Text.Trim());
            },true);
            recover.Click+=async(s,e)=>await Execute(async()=>{if(await Elevate())await WorkerMigration.Recover(new Progress<string>(ShowProgress));},false);
            cancel.Click+=(s,e)=>{WorkerMigration.Cancel();cancel.Enabled=false;ShowProgress("正在取消，当前步骤结束后恢复原节点。");};
            FormClosing+=(s,e)=>{if(KeepInBackground(working,e.CloseReason)){e.Cancel=true;Hide();tray.Visible=true;}};
            FormClosed+=(s,e)=>{password.Clear();monitor.Dispose();tray.Dispose();icons.Dispose();};
        }
        internal static bool KeepInBackground(bool busy,CloseReason reason){return busy&&reason==CloseReason.UserClosing;}
        void OpenQueue(){Show();WindowState=FormWindowState.Normal;Activate();}
        void RefreshMode() {
            bool pending=WorkerMigration.Pending,managed=WorkerBoot.Managed;
            bool showBootStatus=managed&&!pending&&!working;
            bootStatus.Visible=showBootStatus;
            if(showBootStatus)bootStatus.Text=WorkerBoot.DisplayStatus();
            if(!working&&WorkerMigration.Running) {
                observing=true;inputs.Visible=start.Visible=recover.Visible=false;
                cancel.Visible=pending&&WorkerMigration.CanRollback(App.Read(WorkerMigration.ActivePath));cancel.Enabled=true;
                ShowProgress(WorkerMigration.Status);return;
            }
            bool canRecover=pending&&WorkerMigration.CanRollback(App.Read(WorkerMigration.ActivePath));
            recover.Visible=canRecover;start.Visible=!canRecover;inputs.Visible=!pending&&!managed;
            start.Text=pending?"完成交接并启动":managed?"启动后台":admin?"排队迁移并开启":"授权并继续";
            if(status.Text.Length==0)ShowProgress(pending?(canRecover?"上次迁移未完成，请先恢复原节点。":"环境已验证，点击完成交接。") :managed?"已配置开机运行。":admin?"保持电源和网络连接，迁移会等待当前实验结束。":"需要同一 Windows 账户的管理员授权。");
        }
        void ShowProgress(string text) {
            if(details.Text==text.Replace("\r\n","\n").Replace("\n",Environment.NewLine))return;
            details.Text=text.Replace("\r\n","\n").Replace("\n",Environment.NewLine);
            var match=System.Text.RegularExpressions.Regex.Match(text??"","^([1-8])/8\\s*(.*)");
            if(match.Success){progress.Visible=true;progress.Value=Int32.Parse(match.Groups[1].Value);UiTheme.Show(status,match.Groups[2].Value,UiRole.Body);}
            else {UiTheme.Show(status,text.Length>600?text.Substring(0,600)+"…（查看详情）":text,UiRole.Body);}
        }
        static void Add(Control parent,string label,Control field){parent.Controls.Add(UiTheme.NewText(label,620,UiRole.Muted));parent.Controls.Add(field);}
        internal string[] ElevationArguments(){return new[]{"--migration-settings","--owner-sid",WindowsIdentity.GetCurrent().User.Value,"--migration-source",source.Text,"--migration-folder",folder.Text,"--migration-data-folder",dataFolder.Text,"--migration-confirmed",dedicated.Checked?"yes":"no"};}
        Task<bool> Elevate() {
            if(admin)return Task.FromResult(true);
            password.Clear();
            using(var p=Process.Start(new ProcessStartInfo(Path.Combine(App.Package,App.Executable),App.Arguments(ElevationArguments())){UseShellExecute=true,Verb="runas"})){}
            working=false;Close();return Task.FromResult(false);
        }
        async Task Execute(Func<Task> action,bool canCancel) {
            if(working)return;working=true;inputs.Enabled=start.Enabled=recover.Enabled=false;cancel.Visible=canCancel;cancel.Enabled=true;
            try {await action();}catch(Exception ex){ShowProgress(ex.Message);UiTheme.ShowError(status,ex.Message);}finally {password.Clear();working=false;if(!IsDisposed){inputs.Enabled=start.Enabled=recover.Enabled=true;password.Enabled=admin;cancel.Visible=false;RefreshMode();if(!Visible){tray.BalloonTipTitle="Worker 迁移";tray.BalloonTipText="迁移操作已结束，点击托盘图标查看结果。";tray.ShowBalloonTip(5000);}}}
        }
    }
}
