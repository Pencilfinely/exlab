using System;
using System.Collections.Generic;
using System.Drawing;
using System.Globalization;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace ExperimentManagerDesktop {
    internal sealed class ComputePauseForm : Form {
        readonly RadioButton[] modes=new RadioButton[3];
        readonly ComboBox duration;
        readonly DateTimePicker until;
        readonly Label preview,feedback;
        readonly Button apply,restore;
        readonly CheckBox ac;
        readonly UiProgress busyBar=UiTheme.NewProgress(4);
        readonly Func<string[],Task<Dictionary<string,object>>> command;
        bool powerChanged;

        internal ComputePauseForm(Dictionary<string,object> policy,Dictionary<string,object> status,
                                  Func<string[],Task<Dictionary<string,object>>> command) {
            this.command=command;Text="Worker · 暂停接单";Size=UiTheme.Sz(560,640);MinimumSize=UiTheme.Sz(520,560);
            StartPosition=FormStartPosition.CenterParent;
            var panel=new FlowLayoutPanel {Dock=DockStyle.Fill,FlowDirection=FlowDirection.TopDown,WrapContents=false,Padding=UiTheme.Pad(UiTheme.Space5),AutoScroll=true};
            panel.Controls.Add(UiTheme.NewText("当前："+DesktopRuntime.ComputeState(status),470,UiRole.Muted));
            panel.Controls.Add(UiTheme.NewHeading("暂停方式",470));
            string[] titles={"只暂停接单","停止当前实验","释放训练资源"};
            string[] descriptions={"当前实验继续运行。","保存并停止，之后手动续训。","停止并释放训练占用；可续训任务可转移。"};
            for(int i=0;i<modes.Length;i++) {
                modes[i]=new RadioButton {Text=titles[i]+Environment.NewLine+descriptions[i],AutoSize=false,Width=UiTheme.Px(470),Height=UiTheme.Px(58),Margin=UiTheme.Pad(0,UiTheme.Space1,0,UiTheme.Space1),Font=UiTheme.FontBody};
                UiTheme.Mark(modes[i],UiRole.Check);
                modes[i].CheckedChanged+=(s,e)=>UpdatePreview();panel.Controls.Add(modes[i]);
            }
            panel.Controls.Add(UiTheme.NewHeading("恢复接单",470));
            duration=UiTheme.NewCombo(450);
            duration.Items.AddRange(new object[]{"由我手动恢复","1 小时后恢复接单","2 小时后恢复接单","4 小时后恢复接单","指定恢复时间"});duration.SelectedIndex=0;
            until=new DateTimePicker {Format=DateTimePickerFormat.Custom,CustomFormat="yyyy-MM-dd HH:mm",Value=DateTime.Now.AddHours(2),MaxDate=DateTime.Now.AddYears(1),Width=UiTheme.Px(450),Visible=false,Margin=UiTheme.Pad(0,0,0,UiTheme.Space2)};
            duration.SelectedIndexChanged+=(s,e)=>UpdatePreview();panel.Controls.Add(duration);panel.Controls.Add(until);
            preview=UiTheme.NewText("",470,UiRole.Body);panel.Controls.Add(preview);
            var advanced=UiTheme.NewButton("电源条件…",UiRole.Ghost);
            ac=UiTheme.NewCheck("仅接通电源时提供算力");ac.Checked=App.Flag(policy,"require_ac");ac.Visible=false;
            ac.CheckedChanged+=(s,e)=>powerChanged=true;advanced.Click+=(s,e)=>{ac.Visible=!ac.Visible;};panel.Controls.Add(advanced);panel.Controls.Add(ac);
            var actions=UiTheme.NewRow(470);actions.Margin=UiTheme.Pad(0,UiTheme.Space3,0,0);
            apply=UiTheme.NewButton("确认暂停接单",UiRole.Primary);
            restore=UiTheme.NewButton("恢复接单",UiRole.Secondary);
            var close=UiTheme.NewButton("关闭",UiRole.Ghost);close.Click+=(s,e)=>Close();CancelButton=close;
            apply.Click+=async(s,e)=>await Save(false);restore.Click+=async(s,e)=>await Save(true);
            actions.Controls.Add(apply);actions.Controls.Add(restore);actions.Controls.Add(close);panel.Controls.Add(actions);
            busyBar.Visible=false;busyBar.Marquee=true;panel.Controls.Add(busyBar);
            feedback=UiTheme.NewText("恢复接单不等于续训；主控限制仍然有效。",470,UiRole.Muted);panel.Controls.Add(feedback);Controls.Add(panel);
            string mode=App.Text(policy,"mode");object expiry;
            bool expired=policy.TryGetValue("until",out expiry)&&expiry!=null&&Convert.ToDouble(expiry,CultureInfo.InvariantCulture)<=(DateTime.UtcNow-new DateTime(1970,1,1)).TotalSeconds;
            modes[!expired&&mode=="release"?2:!expired&&mode=="stop"?1:0].Checked=true;
            UiTheme.Apply(this);UiTheme.Watch(this);
            UpdatePreview();
        }
        int Selected {get{return modes[2].Checked?2:modes[1].Checked?1:0;}}
        void UpdatePreview() {
            if(duration==null||preview==null||apply==null)return;
            until.Visible=duration.SelectedIndex==4;
            apply.Text=Selected==2?"停止并释放训练资源":Selected==1?"保存并停止实验":"确认暂停接单";
            UiTheme.Show(preview,(Selected==2?"运行环境仍保留；完全释放请用主窗口“停用并释放”。":Selected==1?"实验停止后保留在本机，等待手动续训。":"当前实验继续，新任务暂停。")+
                (duration.SelectedIndex==0?" 直到你手动恢复。":" 到期只恢复接单，已停止的实验仍需手动续训。"),UiRole.Muted);
            if(feedback!=null)UiTheme.Show(feedback,"恢复接单不等于续训；主控限制仍然有效。",UiRole.Muted);
        }
        async Task Save(bool resume) {
            apply.Enabled=restore.Enabled=false;busyBar.Visible=true;UseWaitCursor=true;
            try {
                var options=new List<string>{"--compute-mode",resume?"available":Selected==2?"release":Selected==1?"stop":"drain"};
                if(!resume&&duration.SelectedIndex>0) {
                    double minutes=duration.SelectedIndex==4?(until.Value-DateTime.Now).TotalMinutes:duration.SelectedIndex==3?240:duration.SelectedIndex==2?120:60;
                    if(minutes<=0){UiTheme.ShowError(feedback,"请选择晚于现在的恢复时间。");return;}
                    options.Add("--minutes");options.Add(minutes.ToString(CultureInfo.InvariantCulture));
                }
                if(powerChanged)options.Add(ac.Checked?"--require-ac":"--allow-battery");
                var result=await command(options.ToArray());
                if(App.Text(result,"status")=="failed"||result.ContainsKey("error"))UiTheme.ShowError(feedback,App.Text(result,"error",App.Text(result,"detail","请求未成功，请重试。")));
                else UiTheme.Show(feedback,resume?"已请求恢复接单，等待主控确认。":"请求已发送，可在概览查看执行状态。",UiRole.StatusOk);
            } catch(Exception error){UiTheme.ShowError(feedback,"未确认成功："+error.Message);} finally {apply.Enabled=restore.Enabled=true;busyBar.Visible=false;UseWaitCursor=false;}
        }
    }
}
