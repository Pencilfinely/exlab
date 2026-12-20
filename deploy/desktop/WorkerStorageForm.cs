using System;
using System.Collections;
using System.Collections.Generic;
using System.Drawing;
using System.Text;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace ExperimentManagerDesktop {
    sealed class WorkerStorageForm:IconForm {
        readonly Func<string,string[],Task<Dictionary<string,object>>> command;
        readonly ListView spaces=UiTheme.NewList();
        readonly Label status=UiTheme.NewText("扫描后显示空间明细。",700,UiRole.Body);
        readonly Button scan=UiTheme.NewButton("扫描空间",UiRole.Secondary),clean=UiTheme.NewButton("清理可回收项",UiRole.Primary);
        readonly Button compact=UiTheme.NewButton("回收磁盘空间",UiRole.Secondary),backups=UiTheme.NewButton("清理迁移备份",UiRole.Secondary);
        readonly Button cancel=UiTheme.NewButton("取消",UiRole.Danger);
        readonly CheckBox automatic=UiTheme.NewCheck("自动回收已完成实验的冗余副本");
        readonly TextBox details=new TextBox {Multiline=true,ReadOnly=true,ScrollBars=ScrollBars.Vertical,Dock=DockStyle.Bottom,Height=110,Visible=false};
        readonly UiProgress busyBar=UiTheme.NewProgress(4);
        readonly Timer timer=new Timer {Interval=2000};
        bool busy,loading,pending,polling,operationRunning;
        internal WorkerStorageForm(Func<string,string[],Task<Dictionary<string,object>>> command) {
            this.command=command;Text="Worker · 存储与环境";Size=UiTheme.Sz(800,590);MinimumSize=UiTheme.Sz(720,500);
            StartPosition=FormStartPosition.CenterParent;
            var layout=new TableLayoutPanel {Dock=DockStyle.Fill,Padding=UiTheme.Pad(UiTheme.Space6),ColumnCount=1,RowCount=7};
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent,100));
            layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            layout.RowStyles.Add(new RowStyle(SizeType.Percent,100));for(int i=0;i<4;i++)layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            layout.Controls.Add(UiTheme.NewHeading("存储与环境",700),0,0);
            layout.Controls.Add(UiTheme.NewCopy("结果和权重保留。代码按版本归档，已结束的容器和重复副本可回收。",700),0,1);
            spaces.Columns.Add("内容",UiTheme.Px(430));spaces.Columns.Add("占用",UiTheme.Px(190));layout.Controls.Add(spaces,0,2);
            var actions=UiTheme.NewRow(700);actions.Dock=DockStyle.Fill;actions.Margin=UiTheme.Pad(0,UiTheme.Space3,0,0);
            actions.Controls.Add(scan);actions.Controls.Add(clean);
            compact.Visible=WorkerBoot.Managed;actions.Controls.Add(compact);
            backups.Visible=System.IO.File.Exists(WorkerMigration.ActivePath);actions.Controls.Add(backups);
            cancel.Visible=false;actions.Controls.Add(cancel);
            actions.Controls.Add(UiTheme.NewLink("详情",()=>details.Visible=!details.Visible));layout.Controls.Add(actions,0,3);
            busyBar.Visible=false;busyBar.Marquee=true;layout.Controls.Add(busyBar,0,4);
            layout.Controls.Add(automatic,0,5);layout.Controls.Add(status,0,6);
            Controls.Add(layout);Controls.Add(details);
            UiTheme.Mark(details,UiRole.Mono);UiTheme.Apply(this);UiTheme.Watch(this);
            clean.Enabled=false;
            scan.Click+=async(s,e)=>await Send("storage-scan");clean.Click+=async(s,e)=>await Send("storage-clean");
            compact.Click+=async(s,e)=>await WindowsAction(async()=>{var value=await WorkerDisk.Request();return "Windows 可用空间增加 "+Bytes(Number(value,"windows_reclaimed_bytes"))+"。算力保持停用。";});
            backups.Click+=async(s,e)=>await WindowsAction(async()=>{long freed=await Task.Run(()=>WorkerMigration.CleanBackups());return "迁移备份已检查 · Windows 可用空间增加 "+Bytes(freed);});
            automatic.CheckedChanged+=async(s,e)=>{if(!loading)await Send("storage-status",new[]{"--automatic-cleanup",automatic.Checked?"yes":"no"});};
            cancel.Click+=async(s,e)=>{cancel.Enabled=false;try{await command("storage-cancel",new string[0]);UiTheme.ShowProgress(status,"当前项目处理完后取消…");}catch(Exception ex){UiTheme.ShowError(status,ex.Message);cancel.Enabled=true;}};
            timer.Tick+=async(s,e)=>{
                UiTheme.SyncIfChanged();
                if((pending||operationRunning)&&!polling){polling=true;try{var value=await command("storage-status",new string[0]);if(!IsDisposed){Display(value);if(busy)scan.Enabled=clean.Enabled=automatic.Enabled=false;}}catch(Exception ex){if(!IsDisposed)UiTheme.ShowError(status,ex.Message);}finally{polling=false;}}
            };
            Shown+=async(s,e)=>{timer.Start();if(WorkerBoot.Managed&&App.Text(App.Read(System.IO.Path.Combine(App.SettingsRoot,"boot-request.json")),"mode")=="release")UiTheme.ShowProgress(status,"算力已停用。可回收 Windows 磁盘空间；扫描文件会唤醒 Ubuntu。");else await Send("storage-status");};
            FormClosed+=(s,e)=>timer.Dispose();
            FormClosing+=(s,e)=>{if(busy)e.Cancel=true;};
            ResumeLayout(true);
        }
        internal static string Bytes(long value) {return value>=1073741824?String.Format("{0:0.0} GiB",value/1073741824.0):String.Format("{0:0.0} MiB",value/1048576.0);}
        static long Number(Dictionary<string,object> value,string key){object raw;return value.TryGetValue(key,out raw)?Convert.ToInt64(raw):0;}
        internal void Display(Dictionary<string,object> value) {
            string phase=App.Text(value,"status");pending=phase=="queued"||phase=="running";
            cancel.Visible=pending||operationRunning;cancel.Enabled=true;
            object rows;if(value.TryGetValue("groups",out rows)&&rows is IList){spaces.Items.Clear();foreach(Dictionary<string,object> row in (IList)rows)spaces.Items.Add(new ListViewItem(new[]{App.Text(row,"label"),Bytes(Number(row,"bytes"))}));}
            loading=true;try {if(value.ContainsKey("automatic"))automatic.Checked=App.Flag(value,"automatic");}finally{loading=false;}
            UiTheme.ShowProgress(status,App.Text(value,"detail"));
            if(phase=="ready")UiTheme.ShowProgress(status,"可回收约 "+Bytes(Number(value,"reclaimable_bytes"))+" · 文件系统可用 "+Bytes(Number(value,"free_bytes")));
            if(phase=="completed")UiTheme.Show(status,"已清理 "+Number(value,"completed_items")+" 项 · 文件系统增加 "+Bytes(Number(value,"filesystem_reclaimed_bytes"))+" 可用空间。\nWSL 虚拟磁盘可能仍需压缩，Windows 可用空间以系统显示为准。",UiRole.StatusOk);
            clean.Enabled=!pending&&phase=="ready"&&value.TryGetValue("items",out rows)&&rows is IList&&((IList)rows).Count>0;
            var text=new StringBuilder();foreach(string key in new[]{"warnings","skipped"})if(value.TryGetValue(key,out rows)&&rows is IList)foreach(object row in (IList)rows){var item=row as Dictionary<string,object>;text.AppendLine(item==null?Convert.ToString(row):App.Text(item,"job_id")+" · "+App.Text(item,"detail"));}
            details.Text=text.ToString();scan.Enabled=automatic.Enabled=!pending;
        }
        async Task Send(string action,string[] options=null) {
            if(busy)return;busy=true;scan.Enabled=clean.Enabled=automatic.Enabled=false;UseWaitCursor=true;busyBar.Visible=true;
            operationRunning=action=="storage-scan"||action=="storage-clean";cancel.Visible=operationRunning;
            try {var value=await command(action,options??new string[0]);if(!IsDisposed)Display(value);}
            catch(Exception ex){if(!IsDisposed){UiTheme.ShowError(status,ex.Message);scan.Enabled=automatic.Enabled=true;pending=false;}}
            finally {busy=false;operationRunning=false;if(!IsDisposed){UseWaitCursor=false;busyBar.Visible=false;cancel.Visible=pending;}}
        }
        async Task WindowsAction(Func<Task<string>> action) {
            if(busy||pending)return;busy=true;scan.Enabled=clean.Enabled=automatic.Enabled=compact.Enabled=backups.Enabled=false;
            UiTheme.ShowProgress(status,"正在回收空间…");UseWaitCursor=true;busyBar.Visible=true;
            try {UiTheme.Show(status,await action(),UiRole.StatusOk);}catch(Exception ex){UiTheme.ShowError(status,ex.Message);}
            finally {busy=false;UseWaitCursor=false;busyBar.Visible=false;scan.Enabled=automatic.Enabled=compact.Enabled=backups.Enabled=true;}
        }
    }
}
