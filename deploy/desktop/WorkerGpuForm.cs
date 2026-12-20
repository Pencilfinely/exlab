using System;
using System.Collections;
using System.Collections.Generic;
using System.Drawing;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace ExperimentManagerDesktop {
    sealed class WorkerGpuForm : IconForm {
        readonly Func<string,string[],Task<Dictionary<string,object>>> command;
        readonly ListView cards=UiTheme.NewList();
        readonly Label feedback=UiTheme.NewText("正在读取本机显卡…",760,UiRole.Body);
        readonly Button enable=UiTheme.NewButton("验证并启用",UiRole.Primary);
        readonly Button refresh=UiTheme.NewButton("刷新",UiRole.Secondary);
        readonly UiProgress busyBar=UiTheme.NewProgress(4);
        bool busy;

        internal WorkerGpuForm(Func<string,string[],Task<Dictionary<string,object>>> command) {
            this.command=command;
            Text="Worker · 显卡";Size=UiTheme.Sz(860,500);MinimumSize=UiTheme.Sz(720,420);
            StartPosition=FormStartPosition.CenterParent;
            var layout=new TableLayoutPanel {Dock=DockStyle.Fill,Padding=UiTheme.Pad(UiTheme.Space5),ColumnCount=1,RowCount=6};
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent,100));
            layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            layout.RowStyles.Add(new RowStyle(SizeType.Percent,100));
            layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            layout.Controls.Add(UiTheme.NewHeading("显卡",760),0,0);
            cards.ShowItemToolTips=true;
            cards.Columns.Add("显卡",UiTheme.Px(310));cards.Columns.Add("标识",UiTheme.Px(130));cards.Columns.Add("状态",UiTheme.Px(200));
            layout.Controls.Add(cards,0,1);
            var actions=UiTheme.NewRow(760);actions.Dock=DockStyle.Fill;actions.Margin=UiTheme.Pad(0,UiTheme.Space3,0,UiTheme.Space2);
            actions.Controls.Add(enable);actions.Controls.Add(refresh);layout.Controls.Add(actions,0,2);
            busyBar.Visible=false;busyBar.Marquee=true;layout.Controls.Add(busyBar,0,3);
            layout.Controls.Add(feedback,0,4);
            layout.Controls.Add(UiTheme.NewCopy("验证需要显卡空闲；并发与资源限额在主控中设置。",760),0,5);
            Controls.Add(layout);
            enable.Enabled=false;
            UiTheme.Apply(this);UiTheme.Watch(this);
            cards.SelectedIndexChanged+=(s,e)=>UpdateSelection();
            refresh.Click+=async(s,e)=>await LoadCards();
            enable.Click+=async(s,e)=>await EnableSelected();
            Shown+=async(s,e)=>await LoadCards();
            FormClosing+=(s,e)=>{if(busy)e.Cancel=true;};
            ResumeLayout(true);
        }

        static string ShortId(string id){return id.Length>8?id.Substring(id.Length-8):id;}
        internal static bool CanEnable(Dictionary<string,object> gpu) {
            return gpu!=null&&!App.Flag(gpu,"local_enabled")&&App.Flag(gpu,"can_enable")&&!String.IsNullOrWhiteSpace(App.Text(gpu,"uuid"));
        }
        Dictionary<string,object> Selected {get{return cards.SelectedItems.Count==1?cards.SelectedItems[0].Tag as Dictionary<string,object>:null;}}
        void UpdateSelection(){enable.Enabled=!busy&&CanEnable(Selected);}
        void SetBusy(bool value){busy=value;cards.Enabled=!value;refresh.Enabled=!value;busyBar.Visible=value;UpdateSelection();UseWaitCursor=value;}
        async Task ReadCards() {
            var result=await command("gpu-status",new string[0]);
            object rows;
            if(!result.TryGetValue("gpus",out rows)||!(rows is IList))throw new Exception(App.Text(result,"detail","无法读取显卡列表。"));
            string selected=Selected==null?"":App.Text(Selected,"uuid");
            cards.Items.Clear();
            foreach(object raw in (IList)rows) {
                var gpu=raw as Dictionary<string,object>;if(gpu==null)continue;
                var item=new ListViewItem(new[]{App.Text(gpu,"name"),ShortId(App.Text(gpu,"uuid")),App.Text(gpu,"reason")}){Tag=gpu,ToolTipText=App.Text(gpu,"uuid")};
                cards.Items.Add(item);if(App.Text(gpu,"uuid")==selected)item.Selected=true;
            }
            if(cards.SelectedItems.Count==0&&cards.Items.Count>0)cards.Items[0].Selected=true;
        }
        async Task LoadCards() {
            if(busy)return;SetBusy(true);
            try {await ReadCards();UiTheme.Show(feedback,cards.Items.Count==0?"未发现显卡，请检查驱动和运行环境。":"选择未启用的显卡后，点击“验证并启用”。",cards.Items.Count==0?UiRole.StatusWarn:UiRole.Body);}
            catch(Exception ex){UiTheme.ShowError(feedback,ex.Message);}
            finally{SetBusy(false);}
        }
        async Task EnableSelected() {
            var gpu=Selected;if(busy||!CanEnable(gpu))return;
            string identity=App.Text(gpu,"uuid");SetBusy(true);enable.Text="正在验证…";
            UiTheme.ShowProgress(feedback,"正在检查空闲状态、验证 CUDA 并保存设置，请稍候…");
            try {
                var result=await command("gpu-enable",new[]{"--gpu",identity});
                UiTheme.Show(feedback,App.Text(result,"detail"),App.Text(result,"status")=="failed"?UiRole.StatusDanger:UiRole.StatusOk);
                try{await ReadCards();}catch(Exception ex){UiTheme.ShowError(feedback,feedback.Text+" 刷新列表失败："+ex.Message);}
            }catch(Exception ex){UiTheme.ShowError(feedback,ex.Message);}
            finally{SetBusy(false);enable.Text="验证并启用";}
        }
    }
}
