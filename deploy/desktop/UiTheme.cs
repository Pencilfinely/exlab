using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Text;
using System.Runtime.InteropServices;
using System.Windows.Forms;
using Microsoft.Win32;

namespace ExperimentManagerDesktop {
    // One shared visual system for every native window: palette, type scale,
    // spacing scale, control factories and a single entry point that applies a
    // theme to a form and all of its children. Values mirror expman/static/theme.css.
    internal enum UiRole { None, Primary, Secondary, Ghost, Danger, Body, Muted, Small, Heading, Title, Mono, Field, Link, Check, StatusOk, StatusWarn, StatusDanger, StatusInfo, Surface, Canvas }

    internal sealed class UiMark {
        internal UiRole Role;
        internal bool Wired;
        internal int Wrap;
        internal UiMark(UiRole role) { Role=role; }
    }

    // A card: flat surface with a one pixel hairline border.
    internal sealed class UiSurface : Panel {
        internal UiSurface() { SetStyle(ControlStyles.OptimizedDoubleBuffer|ControlStyles.ResizeRedraw,true); }
        protected override void OnPaint(PaintEventArgs e) {
            base.OnPaint(e);
            using(var pen=new Pen(UiTheme.Border)) e.Graphics.DrawRectangle(pen,0,0,Width-1,Height-1);
        }
    }

    // Deterministic progress feedback without a timer: a static track plus a
    // filled portion. "Marquee" renders a calm indeterminate segment instead of
    // animating, so nothing moves for users who asked for reduced motion.
    internal sealed class UiProgress : Control {
        int maximum=100,value; bool marquee;
        internal UiProgress() { SetStyle(ControlStyles.AllPaintingInWmPaint|ControlStyles.OptimizedDoubleBuffer|ControlStyles.ResizeRedraw|ControlStyles.UserPaint,true); }
        internal int Maximum { get { return maximum; } set { maximum=Math.Max(1,value); Invalidate(); } }
        internal int Value { get { return this.value; } set { this.value=Math.Max(0,Math.Min(maximum,value)); Invalidate(); } }
        internal bool Marquee { get { return marquee; } set { marquee=value; Invalidate(); } }
        public override Size GetPreferredSize(Size proposedSize) { return new Size(Math.Max(1,proposedSize.Width),Height); }
        protected override void OnPaint(PaintEventArgs e) {
            e.Graphics.Clear(UiTheme.Surface3);
            int filled=marquee?(int)Math.Round(Width*0.35):(int)Math.Round(Width*(maximum>0?(double)value/maximum:0));
            if(filled>0) using(var brush=new SolidBrush(UiTheme.Brand)) e.Graphics.FillRectangle(brush,0,0,filled,Height);
        }
    }

    // Owner drawn list so rows, selection and column headers follow the theme
    // instead of the light system colours.
    internal sealed class UiList : ListView {
        bool stretching;
        internal UiList() {
            OwnerDraw=true; DoubleBuffered=true; BorderStyle=BorderStyle.FixedSingle;
            DrawColumnHeader+=(s,e)=>{
                e.DrawDefault=false;
                // The last column also paints the empty header strip, which the
                // system header control would otherwise fill with a light colour.
                bool last=e.ColumnIndex==Columns.Count-1;
                int right=last?Math.Max(e.Bounds.Right,ClientSize.Width):e.Bounds.Right;
                using(var back=new SolidBrush(UiTheme.Surface3)) {
                    e.Graphics.FillRectangle(back,e.Bounds);
                    if(last&&right>e.Bounds.Right)e.Graphics.FillRectangle(back,new Rectangle(e.Bounds.Right,e.Bounds.Y,right-e.Bounds.Right,e.Bounds.Height));
                }
                var text=new Rectangle(e.Bounds.X+UiTheme.Px(10),e.Bounds.Y,e.Bounds.Width-UiTheme.Px(12),e.Bounds.Height);
                TextRenderer.DrawText(e.Graphics,e.Header.Text,UiTheme.FontSmall,text,UiTheme.Text2,TextFormatFlags.VerticalCenter|TextFormatFlags.EndEllipsis|TextFormatFlags.NoPrefix);
                using(var pen=new Pen(UiTheme.Border)) e.Graphics.DrawLine(pen,e.Bounds.X,e.Bounds.Bottom-1,right,e.Bounds.Bottom-1);
            };
            DrawItem+=(s,e)=>{
                e.DrawDefault=false;
                var row=new Rectangle(0,e.Bounds.Y,ClientSize.Width,e.Bounds.Height);
                Color fill=e.Item.Selected?(Focused?UiTheme.BrandSoft2:UiTheme.Surface3):(e.ItemIndex%2==1?UiTheme.Surface2:UiTheme.Surface);
                using(var brush=new SolidBrush(fill)) e.Graphics.FillRectangle(brush,row);
            };
            DrawSubItem+=(s,e)=>{
                e.DrawDefault=false;
                var text=new Rectangle(e.Bounds.X+UiTheme.Px(10),e.Bounds.Y,e.Bounds.Width-UiTheme.Px(12),e.Bounds.Height);
                TextRenderer.DrawText(e.Graphics,e.SubItem.Text,Font,text,e.Item.Selected?UiTheme.Text:UiTheme.Text2,TextFormatFlags.VerticalCenter|TextFormatFlags.EndEllipsis|TextFormatFlags.NoPrefix);
            };
        }
        // The system header control paints the strip beyond the last column with
        // a light colour that no owner draw can cover, so the last column grows
        // to the control width instead.
        protected override void OnResize(EventArgs e) { base.OnResize(e); Stretch(); }
        protected override void OnHandleCreated(EventArgs e) { base.OnHandleCreated(e); Stretch(); }
        void Stretch() {
            if(stretching||Columns.Count==0||!IsHandleCreated) return;
            stretching=true;
            try {
                int used=0;
                for(int index=0;index<Columns.Count-1;index++) used+=Columns[index].Width;
                int available=ClientSize.Width-used-2;
                if(available>Columns[Columns.Count-1].Width) Columns[Columns.Count-1].Width=available;
            } finally { stretching=false; }
        }
    }

    // Owner drawn tabs; the selected tab carries a brand underline.
    internal sealed class UiTabs : TabControl {
        internal UiTabs() {
            DrawMode=TabDrawMode.OwnerDrawFixed; SizeMode=TabSizeMode.Fixed; DoubleBuffered=true;
            SetStyle(ControlStyles.UserPaint|ControlStyles.AllPaintingInWmPaint|ControlStyles.OptimizedDoubleBuffer|ControlStyles.ResizeRedraw,true);
            ItemSize=new Size(UiTheme.Px(96),UiTheme.Px(38));
        }
        protected override void OnPaintBackground(PaintEventArgs e) { }
        protected override void OnPaint(PaintEventArgs e) {
            e.Graphics.Clear(UiTheme.Bg);
            for(int index=0;index<TabPages.Count;index++) {
                var bounds=GetTabRect(index);
                bool selected=index==SelectedIndex;
                using(var back=new SolidBrush(selected?UiTheme.Surface:UiTheme.Bg)) e.Graphics.FillRectangle(back,bounds);
                TextRenderer.DrawText(e.Graphics,TabPages[index].Text,UiTheme.FontBody,new Rectangle(bounds.X,bounds.Y,bounds.Width,bounds.Height-(selected?UiTheme.Px(2):0)),
                    selected?UiTheme.Text:UiTheme.Text2,TextFormatFlags.HorizontalCenter|TextFormatFlags.VerticalCenter|TextFormatFlags.NoPrefix);
                if(selected) using(var brush=new SolidBrush(UiTheme.Brand)) e.Graphics.FillRectangle(brush,bounds.X+UiTheme.Px(12),bounds.Bottom-UiTheme.Px(2),bounds.Width-UiTheme.Px(24),UiTheme.Px(2));
            }
            var page=DisplayRectangle;
            using(var pen=new Pen(UiTheme.Border)) e.Graphics.DrawRectangle(pen,page.X-1,page.Y-1,page.Width+1,page.Height+1);
        }
    }

    internal static class UiTheme {
        // Spacing scale: 4 8 12 16 20 24 32 40. Type scale: 11 12 13 14 16 18 22 28 34.
        internal const int Space1=4,Space2=8,Space3=12,Space4=16,Space5=20,Space6=24,Space8=32;
        internal const int SizeSmall=12,SizeBody=13,SizeLarge=14,SizeHeading=16,SizeTitle=22;

        internal static Color Bg,Surface,Surface2,Surface3,Border,BorderStrong,Divider,Text,Text2,Text3;
        internal static Color Brand,BrandHover,BrandActive,BrandSoft,BrandSoft2,BrandBorder,OnBrand,Focus;
        internal static Color Ok,OkSoft,Warn,WarnSoft,Danger,DangerSoft,Info,InfoSoft;
        internal static bool Dark;

        static readonly Dictionary<string,Font> fonts=new Dictionary<string,Font>();
        static readonly List<WeakReference> watched=new List<WeakReference>();
        static string family="Microsoft YaHei UI",mono="Consolas";
        static float factor=1f,fontScale=1f;
        static int simulatedDpi;

        static UiTheme() { ResolveFonts(); Reload(); }

        // ---- metrics -------------------------------------------------------
        // Fixed pixel metrics are multiplied by the device DPI, so text never
        // clips at 125 % or 150 %. Fonts stay in points and scale with the
        // device DPI on their own; AutoScaleMode.None keeps a single scaling path.
        internal static int Px(int value) { return (int)Math.Round(value*factor); }
        internal static Size Sz(int width,int height) { return new Size(Px(width),Px(height)); }
        internal static Padding Pad(int left,int top,int right,int bottom) { return new Padding(Px(left),Px(top),Px(right),Px(bottom)); }
        internal static Padding Pad(int all) { return new Padding(Px(all)); }
        internal static int DeviceDpi {
            get {
                try { using(var screen=Graphics.FromHwnd(IntPtr.Zero)) return (int)Math.Round(screen.DpiX); }
                catch(Exception) { return 96; }
            }
        }
        // Verification only: renders the layout as it would appear at another
        // display scale. Production never sets it.
        internal static int SimulationDpi {
            get { return simulatedDpi; }
            set { simulatedDpi=value; fonts.Clear(); Reload(); RefreshAll(); }
        }

        // ---- palette -------------------------------------------------------
        static Color Hex(int rgb) { return Color.FromArgb((rgb>>16)&255,(rgb>>8)&255,rgb&255); }
        static bool SystemDark() {
            try {
                using(var key=Registry.CurrentUser.OpenSubKey(@"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")) {
                    object value=key==null?null:key.GetValue("AppsUseLightTheme");
                    return value!=null&&Convert.ToInt32(value)==0;
                }
            } catch(Exception) { return false; }
        }
        static string Override() {
            try { return (Environment.GetEnvironmentVariable("EXLAB_THEME")??"").Trim().ToLowerInvariant(); }
            catch(Exception) { return ""; }
        }
        static bool ResolveDark() {
            string forced=Override();
            if(forced=="dark") return true;
            if(forced=="light") return false;
            return SystemDark();
        }
        internal static void Reload() {
            Dark=ResolveDark();
            factor=(simulatedDpi>0?simulatedDpi:DeviceDpi)/96f;
            fontScale=simulatedDpi>0?factor:1f;
            if(Dark) {
                Bg=Hex(0x0b1116);Surface=Hex(0x121a21);Surface2=Hex(0x17212a);Surface3=Hex(0x1e2a34);
                Border=Hex(0x25323d);BorderStrong=Hex(0x354552);Divider=Hex(0x1f2b35);
                Text=Hex(0xe9eff4);Text2=Hex(0xb6c3ce);Text3=Hex(0x8899a6);
                Brand=Hex(0x4cc0ae);BrandHover=Hex(0x6bcdbd);BrandActive=Hex(0x8adacd);
                BrandSoft=Hex(0x102e2b);BrandSoft2=Hex(0x163f3a);BrandBorder=Hex(0x1f5a52);OnBrand=Hex(0x04211d);Focus=Hex(0x4cc0ae);
                Ok=Hex(0x5fd3a2);OkSoft=Hex(0x10291f);Warn=Hex(0xe9b765);WarnSoft=Hex(0x2b2213);
                Danger=Hex(0xf28b82);DangerSoft=Hex(0x2e1715);Info=Hex(0x7fb4f0);InfoSoft=Hex(0x12243a);
            } else {
                Bg=Hex(0xf5f7f9);Surface=Hex(0xffffff);Surface2=Hex(0xfbfcfd);Surface3=Hex(0xedf1f5);
                Border=Hex(0xe1e7ed);BorderStrong=Hex(0xcbd5de);Divider=Hex(0xedf1f5);
                Text=Hex(0x18242d);Text2=Hex(0x43535f);Text3=Hex(0x7f8f9c);
                Brand=Hex(0x16756a);BrandHover=Hex(0x125e56);BrandActive=Hex(0x0f4b45);
                BrandSoft=Hex(0xeef8f6);BrandSoft2=Hex(0xd6efe9);BrandBorder=Hex(0xa9dfd3);OnBrand=Hex(0xffffff);Focus=Hex(0x46ab99);
                Ok=Hex(0x1a7f5a);OkSoft=Hex(0xe7f5ee);Warn=Hex(0x9a6410);WarnSoft=Hex(0xfdf3de);
                Danger=Hex(0xbf3a32);DangerSoft=Hex(0xfdecea);Info=Hex(0x2463a6);InfoSoft=Hex(0xe8f1fb);
            }
        }

        // ---- type ----------------------------------------------------------
        static void ResolveFonts() {
            // The UI family must stay CJK capable; a Latin-only family would
            // render the Chinese copy as boxes.
            string[] installed=new string[0];
            try {
                var families=new InstalledFontCollection().Families;
                installed=new string[families.Length];
                for(int index=0;index<families.Length;index++) installed[index]=families[index].Name;
            } catch(Exception) { }
            foreach(string candidate in new[]{"Microsoft YaHei UI","Microsoft YaHei","Segoe UI"}) {
                if(Contains(installed,candidate)) { family=candidate; break; }
            }
            foreach(string candidate in new[]{"Cascadia Mono","Consolas"}) {
                if(Contains(installed,candidate)) { mono=candidate; break; }
            }
        }
        static bool Contains(string[] names,string candidate) {
            foreach(string name in names) if(String.Equals(name,candidate,StringComparison.OrdinalIgnoreCase)) return true;
            return false;
        }
        internal static Font MakeFont(int pixels,bool bold=false,bool monospace=false) {
            string key=pixels+"-"+bold+"-"+monospace;
            Font font;
            if(!fonts.TryGetValue(key,out font)) {
                font=new Font(monospace?mono:family,pixels*0.75f*fontScale,bold?FontStyle.Bold:FontStyle.Regular,GraphicsUnit.Point);
                fonts.Add(key,font);
            }
            return font;
        }
        internal static Font FontSmall { get { return MakeFont(SizeSmall); } }
        internal static Font FontBody { get { return MakeFont(SizeBody); } }
        internal static Font FontStrong { get { return MakeFont(SizeBody,true); } }
        internal static Font FontHeading { get { return MakeFont(SizeHeading,true); } }
        internal static Font FontTitle { get { return MakeFont(SizeTitle,true); } }

        // ---- marks and the single entry point ------------------------------
        internal static UiMark Mark(Control control,UiRole role) {
            var mark=control.Tag as UiMark;
            if(mark==null) { mark=new UiMark(role); control.Tag=mark; }
            else mark.Role=role;
            return mark;
        }
        static UiMark MarkOf(Control control) { return control.Tag as UiMark; }

        internal static void Apply(Form form) {
            form.AutoScaleMode=AutoScaleMode.None;
            form.Font=FontBody;
            form.BackColor=Bg; form.ForeColor=Text;
            Apply(form.Controls);
            DarkTitleBar(form);
        }
        internal static void Apply(Control.ControlCollection controls) {
            foreach(Control control in controls) { Style(control); Apply(control.Controls); }
        }
        internal static void Watch(Form form) {
            watched.Add(new WeakReference(form));
            form.HandleCreated+=(s,e)=>DarkTitleBar(form);
        }
        // Cheap reaction to a Windows theme switch while a window is open.
        internal static void SyncIfChanged() {
            if(Override().Length>0) return;
            try { if(SystemDark()==Dark) return; } catch(Exception) { return; }
            Reload(); RefreshAll();
        }
        static void RefreshAll() {
            for(int index=watched.Count-1;index>=0;index--) {
                var form=watched[index].Target as Form;
                if(form==null||form.IsDisposed) { watched.RemoveAt(index); continue; }
                try { Apply(form); } catch(Exception) { }
            }
        }

        [DllImport("dwmapi.dll")] static extern int DwmSetWindowAttribute(IntPtr window,int attribute,ref int value,int size);
        static void DarkTitleBar(Form form) {
            // Native message boxes and shell dialogs cannot be themed; only the
            // window frame of our own forms follows the palette.
            try {
                if(!form.IsHandleCreated) return;
                int enabled=Dark?1:0;
                if(DwmSetWindowAttribute(form.Handle,20,ref enabled,4)!=0) DwmSetWindowAttribute(form.Handle,19,ref enabled,4);
            } catch(Exception) { }
        }

        // ---- per control styling -------------------------------------------
        static Color Inherit(Control control) {
            Control parent=control.Parent;
            if(parent!=null&&parent.BackColor!=Color.Transparent&&parent.BackColor.A==255) return parent.BackColor;
            return Bg;
        }
        internal static void Style(Control control) {
            UiMark mark=MarkOf(control);
            UiRole role=mark==null?UiRole.None:mark.Role;
            var button=control as Button;
            if(button!=null) { Wire(button,mark); PaintButton(button); return; }
            var choice=control as ButtonBase;
            if(choice!=null) { choice.FlatStyle=FlatStyle.Flat; choice.BackColor=Color.Transparent; choice.ForeColor=role==UiRole.Muted?Text2:Text; choice.FlatAppearance.BorderSize=0; return; }
            var label=control as Label;
            if(label!=null) { StyleLabel(label,role,mark); return; }
            var box=control as TextBoxBase;
            if(box!=null) { StyleField(box,role); return; }
            var combo=control as ComboBox;
            if(combo!=null) { combo.FlatStyle=FlatStyle.Flat; combo.BackColor=Surface2; combo.ForeColor=Text; return; }
            var list=control as ListView;
            if(list!=null) { list.BackColor=Surface; list.ForeColor=Text; list.BorderStyle=BorderStyle.FixedSingle; return; }
            var picker=control as DateTimePicker;
            if(picker!=null) { picker.CalendarForeColor=Text; picker.CalendarMonthBackground=Surface2; picker.ForeColor=Text; picker.BackColor=Surface2; return; }
            var progress=control as UiProgress;
            if(progress!=null) { progress.Invalidate(); return; }
            if(control is UiSurface) { control.BackColor=Surface; control.Invalidate(); return; }
            if(control is UiTabs) { control.BackColor=Bg; control.Invalidate(); return; }
            control.BackColor=role==UiRole.Surface?Surface:role==UiRole.Canvas?Bg:Inherit(control);
            control.ForeColor=Text;
        }
        static void StyleLabel(Label label,UiRole role,UiMark mark) {
            var link=label as LinkLabel;
            if(link!=null) {
                link.LinkColor=Brand; link.ActiveLinkColor=BrandActive; link.VisitedLinkColor=Brand; link.DisabledLinkColor=Text3;
                link.BackColor=Color.Transparent; link.ForeColor=Text2; link.Font=FontBody;
                return;
            }
            label.BackColor=Color.Transparent;
            label.ForeColor=role==UiRole.Muted?Text2:role==UiRole.Small?Text3:role==UiRole.StatusOk?Ok:role==UiRole.StatusWarn?Warn:
                role==UiRole.StatusDanger?Danger:role==UiRole.StatusInfo?Info:Text;
            if(role==UiRole.Heading) label.Font=FontHeading;
            else if(role==UiRole.Title) label.Font=FontTitle;
            else if(role==UiRole.Small) label.Font=FontSmall;
            else if(role==UiRole.Mono) label.Font=MakeFont(SizeSmall,false,true);
            else if(role!=UiRole.None) label.Font=FontBody;
            if(mark!=null&&mark.Wrap>0) label.MaximumSize=new Size(Px(mark.Wrap),0);
        }
        static void StyleField(TextBoxBase box,UiRole role) {
            bool monospace=role==UiRole.Mono;
            box.BackColor=box.ReadOnly?Surface3:Surface2;
            box.ForeColor=box.ReadOnly?Text2:Text;
            box.BorderStyle=BorderStyle.FixedSingle;
            if(monospace) box.Font=MakeFont(SizeSmall,false,true);
        }

        // ---- buttons -------------------------------------------------------
        static void Wire(Button button,UiMark mark) {
            if(mark==null) mark=Mark(button,UiRole.Secondary);
            if(mark.Wired) return;
            mark.Wired=true;
            button.FlatStyle=FlatStyle.Flat; button.Cursor=Cursors.Hand; button.Font=FontBody;
            button.UseVisualStyleBackColor=false;
            button.MouseEnter+=(s,e)=>PaintButton(button);
            button.MouseLeave+=(s,e)=>PaintButton(button);
            button.MouseDown+=(s,e)=>PaintButton(button);
            button.MouseUp+=(s,e)=>PaintButton(button);
            button.EnabledChanged+=(s,e)=>PaintButton(button);
            button.GotFocus+=(s,e)=>PaintButton(button);
            button.LostFocus+=(s,e)=>PaintButton(button);
            button.Paint+=(s,e)=>{
                // A focus ring for keyboard focus only; never for a mouse press.
                if(!button.Enabled||!button.Focused||(Control.MouseButtons&MouseButtons.Left)!=0) return;
                using(var pen=new Pen(Focus,2)) e.Graphics.DrawRectangle(pen,1,1,button.Width-3,button.Height-3);
            };
        }
        static void PaintButton(Button button) {
            UiMark mark=MarkOf(button);
            if(mark==null) return;
            bool over=button.IsHandleCreated&&button.ClientRectangle.Contains(button.PointToClient(Control.MousePosition));
            bool pressed=over&&(Control.MouseButtons&MouseButtons.Left)!=0;
            Color back,fore,border;
            switch(mark.Role) {
                case UiRole.Primary:
                    back=!button.Enabled?Surface3:pressed?BrandActive:over?BrandHover:Brand;
                    fore=!button.Enabled?Text3:OnBrand; border=back; break;
                case UiRole.Ghost:
                    // A transparent border colour is rejected by ButtonBase, so a
                    // ghost button keeps its parent surface and drops the border.
                    back=!button.Enabled?Surface3:pressed?BrandSoft2:over?BrandSoft:Inherit(button);
                    fore=!button.Enabled?Text3:Brand; border=back; break;
                case UiRole.Danger:
                    back=!button.Enabled?Surface3:pressed?DangerSoft:over?DangerSoft:Surface;
                    fore=!button.Enabled?Text3:Danger; border=!button.Enabled?Border:Danger; break;
                default:
                    back=!button.Enabled?Surface3:pressed?Surface3:over?Surface3:Surface;
                    fore=!button.Enabled?Text3:Text; border=!button.Enabled?Border:BorderStrong; break;
            }
            button.BackColor=back; button.ForeColor=fore;
            button.FlatAppearance.BorderSize=mark.Role==UiRole.Ghost?0:1;
            if(mark.Role!=UiRole.Ghost)button.FlatAppearance.BorderColor=border;
            button.FlatAppearance.MouseOverBackColor=back;
            button.FlatAppearance.MouseDownBackColor=back;
            button.FlatAppearance.CheckedBackColor=back;
        }

        // ---- factories -----------------------------------------------------
        internal static Button NewButton(string text,UiRole role,Action click) {
            var button=new Button {Text=text,AutoSize=true,MinimumSize=Sz(96,36),Padding=Pad(Space3,Space1,Space3,Space1),Margin=Pad(0,0,Space2,Space2)};
            Mark(button,role);
            if(click!=null) button.Click+=(s,e)=>click();
            Wire(button,MarkOf(button)); PaintButton(button);
            return button;
        }
        internal static Button NewButton(string text,UiRole role) { return NewButton(text,role,null); }
        internal static Label NewText(string text,int wrap,UiRole role) {
            var label=new Label {Text=text,AutoSize=true,Margin=Pad(0,0,0,Space2)};
            var mark=Mark(label,role); mark.Wrap=wrap;
            StyleLabel(label,role,mark);
            return label;
        }
        internal static Label NewHeading(string text,int wrap) { return NewText(text,wrap,UiRole.Heading); }
        internal static Label NewCopy(string text,int wrap) { return NewText(text,wrap,UiRole.Muted); }
        internal static LinkLabel NewLink(string text,Action action) {
            var link=new LinkLabel {Text=text,AutoSize=true,Margin=Pad(0,Space1,Space4,Space1)};
            Mark(link,UiRole.Link);
            if(action!=null) link.LinkClicked+=(s,e)=>action();
            StyleLabel(link,UiRole.Link,MarkOf(link));
            return link;
        }
        internal static CheckBox NewCheck(string text) {
            var check=new CheckBox {Text=text,AutoSize=true,Margin=Pad(0,Space1,Space4,Space1)};
            Mark(check,UiRole.Check); Style(check);
            return check;
        }
        internal static ComboBox NewCombo(int width) {
            var combo=new ComboBox {DropDownStyle=ComboBoxStyle.DropDownList,Width=Px(width),Margin=Pad(0,0,0,Space2)};
            Style(combo); return combo;
        }
        internal static TextBox NewField(int width,bool secret) {
            var box=new TextBox {Width=Px(width),Margin=Pad(0,0,0,Space2),UseSystemPasswordChar=secret};
            Mark(box,UiRole.Field); StyleField(box,UiRole.Field); return box;
        }
        internal static UiList NewList() {
            var list=new UiList {Dock=DockStyle.Fill,View=View.Details,FullRowSelect=true,HideSelection=false,Font=FontBody};
            Style(list); return list;
        }
        internal static UiProgress NewProgress(int height) { return new UiProgress {Height=Px(height),Dock=DockStyle.Top,Margin=Pad(0,Space2,0,Space2)}; }
        internal static UiSurface NewCard() { return new UiSurface {BackColor=Surface,Padding=Pad(Space4),Margin=Pad(0,0,0,Space3)}; }
        internal static FlowLayoutPanel NewRow(int wrap) {
            return new FlowLayoutPanel {AutoSize=true,MaximumSize=new Size(Px(wrap),0),Margin=Pad(0,0,0,Space2),FlowDirection=FlowDirection.LeftToRight,WrapContents=true};
        }
        internal static FlowLayoutPanel NewStack(int width) {
            return new FlowLayoutPanel {Width=Px(width),AutoSize=true,AutoSizeMode=AutoSizeMode.GrowAndShrink,FlowDirection=FlowDirection.TopDown,WrapContents=false,Margin=Pad(0,0,0,Space4)};
        }
        // Status feedback: text plus a tone, so a failure never looks like progress.
        internal static void Show(Label label,string text,UiRole role) {
            label.Text=text;
            Mark(label,role);
            StyleLabel(label,role,MarkOf(label));
        }
        internal static void ShowError(Label label,string text) { Show(label,text,UiRole.StatusDanger); }
        internal static void ShowProgress(Label label,string text) { Show(label,text,UiRole.Body); }
    }
}
