using System;
using System.Drawing;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace ExperimentManagerDesktop {
    sealed class UpdateForm : IconForm {
        readonly ClientForm client;
        readonly Label versions=UiTheme.NewText("",560,UiRole.Body);
        readonly Label status=UiTheme.NewText("",560,UiRole.Body);
        readonly TextBox notes=new TextBox { Multiline=true,ReadOnly=true,ScrollBars=ScrollBars.Vertical,Dock=DockStyle.Fill };
        readonly UiProgress progress=UiTheme.NewProgress(8);
        readonly Button check=UiTheme.NewButton("检查更新",UiRole.Secondary);
        readonly Button download=UiTheme.NewButton("下载更新",UiRole.Secondary);
        readonly Button install=UiTheme.NewButton("下载并排队安装",UiRole.Primary);
        readonly Button cancel=UiTheme.NewButton("取消队列",UiRole.Danger);
        readonly LinkLabel releaseLink;
        bool checking;

        internal UpdateForm(ClientForm owner) {
            client=owner;Text="软件更新 · "+App.Title;
            Size=UiTheme.Sz(650,520);MinimumSize=UiTheme.Sz(570,440);StartPosition=FormStartPosition.CenterParent;
            var layout=new TableLayoutPanel { Dock=DockStyle.Fill,Padding=UiTheme.Pad(UiTheme.Space6),ColumnCount=1,RowCount=8 };
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent,100));
            layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            layout.RowStyles.Add(new RowStyle(SizeType.Percent,100));
            for(int i=0;i<4;i++)layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            layout.Controls.Add(UiTheme.NewHeading("软件更新",560));
            layout.Controls.Add(versions);
            layout.Controls.Add(UiTheme.NewCopy("排队一次即可：自动下载并交接管理服务，Docker 实验继续运行，队列和回传在重启后接续。关闭此窗口仍会继续；安装成功后自动删除安装包。",560));
            layout.Controls.Add(notes);layout.Controls.Add(progress);layout.Controls.Add(status);
            var buttons=UiTheme.NewRow(560);buttons.Dock=DockStyle.Fill;buttons.Margin=UiTheme.Pad(0,UiTheme.Space3,0,UiTheme.Space2);
            buttons.Controls.Add(check);buttons.Controls.Add(download);buttons.Controls.Add(install);buttons.Controls.Add(cancel);
            layout.Controls.Add(buttons);
            releaseLink=UiTheme.NewLink("查看 GitHub 发布页",()=>{
                var release=client.UpdateQueue.State.Release??client.AvailableUpdate;
                System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo(
                    release==null?UpdateService.Repository+"/releases":release.ReleaseUrl){UseShellExecute=true});
            });
            layout.Controls.Add(releaseLink);Controls.Add(layout);
            UiTheme.Mark(notes,UiRole.Field);
            UiTheme.Apply(this);UiTheme.Watch(this);
            check.Click+=async(s,e)=>await Check();
            download.Click+=(s,e)=>Enqueue(false);
            install.Click+=(s,e)=>Enqueue(true);
            cancel.Click+=(s,e)=>{try{client.UpdateQueue.Cancel();}catch(Exception ex){UiTheme.ShowError(status,ex.Message);}};
            client.UpdatesChanged+=RefreshQueue;
            Shown+=async(s,e)=>{RefreshQueue();if(!client.UpdateQueue.Active)await Check();};
            ActiveControl=check;RefreshQueue();ResumeLayout(true);
        }
        async Task Check() {
            if(checking)return;checking=true;RefreshQueue();
            try {await client.CheckForUpdates();}
            finally {checking=false;RefreshQueue();}
        }
        void Enqueue(bool installing) {
            try {client.QueueUpdate(installing);RefreshQueue();}
            catch(Exception ex) {UiTheme.ShowError(status,ex.Message);}
        }
        void RefreshQueue() {
            if(IsDisposed)return;
            var queue=client.UpdateQueue;var state=queue.State;var release=state.Release??client.AvailableUpdate;
            UiTheme.Show(versions,"当前版本："+App.Version+(release==null?"":" · 新版本："+release.Version),UiRole.Body);
            string text=release==null?"当前渠道暂无可用的新版本。":release.Notes??"";
            text=text.Replace("\r\n","\n").Replace('\r','\n').Replace("\n","\r\n");
            if(notes.Text!=text)notes.Text=text;
            UiTheme.Show(status,queue.Active?state.Detail:client.UpdateDetail,UiRole.Body);
            if(state.Stage=="downloading")UiTheme.Show(status,status.Text+string.Format(" {0:0.0} / {1:0.0} MiB",state.Bytes/1048576.0,state.Total/1048576.0),UiRole.Body);
            if(state.Stage=="retry")UiTheme.Show(status,status.Text+" 下次重试："+state.NextAttemptUtc.ToLocalTime().ToString("HH:mm:ss"),UiRole.StatusWarn);
            progress.Marquee=checking;
            progress.Value=state.Total>0?(int)Math.Min(100,state.Bytes*100/state.Total):0;
            check.Enabled=!checking;
            download.Enabled=release!=null&&!queue.Active;
            install.Enabled=release!=null&&(!queue.Active||(!state.InstallRequested&&queue.CanCancel));
            install.Text=state.Downloaded==null?"下载并排队安装":"排队安装";
            cancel.Enabled=queue.CanCancel;
        }
        protected override void Dispose(bool disposing) {
            if(disposing)client.UpdatesChanged-=RefreshQueue;
            base.Dispose(disposing);
        }
    }
}
