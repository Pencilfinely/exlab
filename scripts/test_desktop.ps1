param([string]$Python = '', [switch]$KeepArtifacts)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

if (-not $Python) {
    # Ignore Windows Store execution aliases; invoking one can open an installer
    # instead of running tests. setup-python's real executable takes precedence.
    $pythonCommand = Get-Command python -CommandType Application -All -ErrorAction Stop |
        Where-Object { $_.Source -notlike '*\Microsoft\WindowsApps\*' } |
        Select-Object -First 1
    if (-not $pythonCommand) { throw 'No installed Python was found. Supply -Python with its python.exe path.' }
    $Python = $pythonCommand.Source
}
$Python = (Resolve-Path -LiteralPath $Python).Path

# The shipped application targets .NET Framework. Run its reflection checks in
# that same runtime even when GitHub Actions initially invokes this with pwsh.
if ($PSVersionTable.PSEdition -ne 'Desktop') {
    $frameworkShell = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'
    if ($KeepArtifacts) { & $frameworkShell -NoProfile -ExecutionPolicy Bypass -File $PSCommandPath -Python $Python -KeepArtifacts }
    else { & $frameworkShell -NoProfile -ExecutionPolicy Bypass -File $PSCommandPath -Python $Python }
    if ($LASTEXITCODE -ne 0) { throw "Native desktop tests failed ($LASTEXITCODE)." }
    exit 0
}

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$runtimeRoot = [IO.Path]::GetFullPath((Join-Path $repoRoot '.runtime'))
$testRoot = Join-Path $runtimeRoot ('desktop-tests-' + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $testRoot -Force | Out-Null

Add-Type -AssemblyName System.Drawing, System.Windows.Forms
Add-Type -ReferencedAssemblies System.Drawing, System.Windows.Forms, System.Web.Extensions -TypeDefinition @'
using System;
using System.Drawing;
using System.Runtime.InteropServices;
public static class DesktopIconTest {
    [DllImport("shell32.dll", CharSet=CharSet.Unicode)]
    static extern uint ExtractIconEx(string path, int index, IntPtr[] large, IntPtr[] small, uint count);
    [DllImport("user32.dll")]
    static extern bool DestroyIcon(IntPtr icon);
    public static Icon Extract(string path, bool useSmall) {
        var large=new IntPtr[1]; var small=new IntPtr[1];
        try {
            uint count=ExtractIconEx(path,0,large,small,1);
            if(count==0||count==UInt32.MaxValue) throw new Exception("Executable has no native icon: "+path);
            IntPtr selected=useSmall?small[0]:large[0];
            if(selected==IntPtr.Zero) throw new Exception("Executable icon could not be extracted: "+path);
            using(var icon=Icon.FromHandle(selected)) return (Icon)icon.Clone();
        } finally {
            if(large[0]!=IntPtr.Zero) DestroyIcon(large[0]);
            if(small[0]!=IntPtr.Zero) DestroyIcon(small[0]);
        }
    }
}
public static class DesktopBootFormTest {
    public static void Verify(System.Reflection.Assembly assembly,string root) {
        var stat=System.Reflection.BindingFlags.NonPublic|System.Reflection.BindingFlags.Static;
        var inst=System.Reflection.BindingFlags.NonPublic|System.Reflection.BindingFlags.Instance;
        var app=assembly.GetType("ExperimentManagerDesktop.App");var directory=app.GetField("SettingsDirectory",stat);object previous=directory.GetValue(null);
        directory.SetValue(null,System.IO.Path.Combine(root,"boot-form-settings"));
        try {
            var type=assembly.GetType("ExperimentManagerDesktop.WorkerBootForm");
            using(var form=(System.Windows.Forms.Form)Activator.CreateInstance(type,inst,null,new object[]{null},null)) {
                if(((System.Windows.Forms.Button)type.GetField("enable",inst).GetValue(form)).Enabled)throw new Exception("Unvalidated environment can enable a boot task.");
                if(!((System.Windows.Forms.TextBox)type.GetField("password",inst).GetValue(form)).UseSystemPasswordChar)throw new Exception("Windows password is visible.");
                if(((System.Windows.Forms.CheckBox)type.GetField("dedicated",inst).GetValue(form)).Checked)throw new Exception("Unrelated WSL sessions are implicitly authorized for closure.");
                form.Show();System.Windows.Forms.Application.DoEvents();
                using(var bitmap=new System.Drawing.Bitmap(form.Width,form.Height)){form.DrawToBitmap(bitmap,new System.Drawing.Rectangle(0,0,form.Width,form.Height));bitmap.Save(System.IO.Path.Combine(root,"worker-boot-preview.png"));}
                form.Close();
            }
            var migration=assembly.GetType("ExperimentManagerDesktop.WorkerMigrationForm");
            using(var form=(System.Windows.Forms.Form)Activator.CreateInstance(migration,inst,null,new object[]{null,"Ubuntu-test",@"E:\Chosen backup",false,@"E:\Worker data"},null)) {
                form.ShowInTaskbar=false;form.Opacity=0;form.Show();System.Windows.Forms.Application.DoEvents();
                var input=(System.Windows.Forms.TextBox)migration.GetField("password",inst).GetValue(form);input.Text="test-secret-never-save";
                if(!input.UseSystemPasswordChar)throw new Exception("Migration password is visible.");
                if(((System.Windows.Forms.CheckBox)migration.GetField("dedicated",inst).GetValue(form)).Checked)throw new Exception("Migration implicitly authorized WSL shutdown.");
                if(((System.Windows.Forms.Control)migration.GetField("recover",inst).GetValue(form)).Visible||((System.Windows.Forms.Control)migration.GetField("advanced",inst).GetValue(form)).Visible)throw new Exception("Normal migration exposes recovery or advanced fields.");
                var args=(string[])migration.GetMethod("ElevationArguments",inst).Invoke(form,null);
                string joined=String.Join("|",args);
                if(joined.Contains(input.Text)||!joined.Contains(@"E:\Chosen backup")||!joined.Contains(@"E:\Worker data")||!joined.Contains("Ubuntu-test"))throw new Exception("Elevation loses choices or passes the Windows password.");
                migration.GetMethod("ShowProgress",inst).Invoke(form,new object[]{"Please pause notebook: Linux/WSL mount"});
                if(!((System.Windows.Forms.TextBox)migration.GetField("details",inst).GetValue(form)).Text.Contains("notebook"))throw new Exception("Migration lost the specific blocker.");
                using(var bitmap=new System.Drawing.Bitmap(form.Width,form.Height)){form.DrawToBitmap(bitmap,new System.Drawing.Rectangle(0,0,form.Width,form.Height));bitmap.Save(System.IO.Path.Combine(root,"worker-migration-preview.png"));}
                migration.GetField("working",inst).SetValue(form,true);
                form.Close();System.Windows.Forms.Application.DoEvents();
                if(form.IsDisposed||form.Visible||!((System.Windows.Forms.NotifyIcon)migration.GetField("tray",inst).GetValue(form)).Visible||input.Text!="test-secret-never-save")throw new Exception("Closing migration interrupted the background operation or lost its in-memory credential.");
                migration.GetMethod("OpenQueue",inst).Invoke(form,null);
                if(!form.Visible)throw new Exception("Background migration cannot reopen.");
                migration.GetField("working",inst).SetValue(form,false);
                form.Close();
                if(input.Text.Length!=0)throw new Exception("Migration window retained its credential after exit.");
            }
            var storage=assembly.GetType("ExperimentManagerDesktop.WorkerStorageForm");
            var sample=new System.Collections.Generic.Dictionary<string,object>{{"status","ready"},{"automatic",true},{"reclaimable_bytes",5368709120L},{"free_bytes",10737418240L},
                {"groups",new object[]{new System.Collections.Generic.Dictionary<string,object>{{"label","Results and weights"},{"bytes",21474836480L}},new System.Collections.Generic.Dictionary<string,object>{{"label","Code working copies"},{"bytes",5368709120L}}}},
                {"items",new object[]{new System.Collections.Generic.Dictionary<string,object>{{"kind","workspace"}}}}};
            Func<string,string[],System.Threading.Tasks.Task<System.Collections.Generic.Dictionary<string,object>>> command=(action,options)=>System.Threading.Tasks.Task.FromResult(sample);
            using(var form=(System.Windows.Forms.Form)Activator.CreateInstance(storage,inst,null,new object[]{command},null)) {
                form.ShowInTaskbar=false;form.Opacity=0;form.Show();System.Windows.Forms.Application.DoEvents();
                storage.GetMethod("Display",inst).Invoke(form,new object[]{sample});
                if(!((System.Windows.Forms.Button)storage.GetField("clean",inst).GetValue(form)).Enabled)throw new Exception("Ready cleanup cannot be selected.");
                if(((System.Windows.Forms.TextBox)storage.GetField("details",inst).GetValue(form)).Visible)throw new Exception("Storage diagnostics should start collapsed.");
                var spaces=(System.Windows.Forms.ListView)storage.GetField("spaces",inst).GetValue(form);
                var clean=(System.Windows.Forms.Button)storage.GetField("clean",inst).GetValue(form);
                if(spaces.Width<600||spaces.Height<120||spaces.RectangleToScreen(spaces.ClientRectangle).Bottom>clean.RectangleToScreen(clean.ClientRectangle).Top)throw new Exception("Storage layout is suspended, clipped or overlapping.");
                using(var bitmap=new System.Drawing.Bitmap(form.Width,form.Height)){form.DrawToBitmap(bitmap,new System.Drawing.Rectangle(0,0,form.Width,form.Height));bitmap.Save(System.IO.Path.Combine(root,"worker-storage-preview.png"));}
                form.Close();
            }
        } finally {directory.SetValue(null,previous);}
    }
}
public static class DesktopWorkerInstallTest {
    public static void VerifyUnpaired(System.Reflection.MethodInfo method) {
        var stopped=new System.Collections.Generic.Dictionary<string,object>{{"running",false},{"ready_for_install",true}};
        Func<string[],System.Collections.Generic.Dictionary<string,object>> unexpected=arguments=> {
            throw new Exception("Fresh unpaired desktop installation unexpectedly invoked its WSL installer.");
        };
        method.Invoke(null,new object[]{"/tmp/unpaired desktop package","0.4.0",stopped,unexpected});
    }
}
public static class DesktopGpuSettingsTest {
    public static void Verify(System.Type formType, string screenshot) {
        var flags=System.Reflection.BindingFlags.Instance|System.Reflection.BindingFlags.NonPublic;
        const string target="GPU-738c5e76-1914-9b77-77df-7a57a48b996c";
        bool enabled=false;int mutations=0;
        Func<string,string[],System.Threading.Tasks.Task<System.Collections.Generic.Dictionary<string,object>>> command=(action,options)=> {
            if(action=="gpu-enable") {
                if(options.Length!=2||options[0]!="--gpu"||options[1]!=target)throw new Exception("GPU settings selected the wrong UUID");
                mutations++;
                if(mutations==1)return System.Threading.Tasks.Task.FromResult(new System.Collections.Generic.Dictionary<string,object>{{"status","failed"},{"detail","CUDA check failed; original configuration preserved."}});
                enabled=true;
                return System.Threading.Tasks.Task.FromResult(new System.Collections.Generic.Dictionary<string,object>{{"status","succeeded"},{"detail","GPU verified and enabled."}});
            }
            if(action!="gpu-status")throw new Exception("Unexpected GPU settings command: "+action);
            object[] cards={
                new System.Collections.Generic.Dictionary<string,object>{{"uuid","GPU-5647b081-f9d7-1019-0a1d-a026a2a4da30"},{"name","NVIDIA GeForce RTX 2080 Ti"},{"reason","\u5df2\u542f\u7528"},{"local_enabled",true},{"can_enable",true}},
                new System.Collections.Generic.Dictionary<string,object>{{"uuid",target},{"name","NVIDIA GeForce RTX 2080 Ti"},{"reason",enabled?"\u5df2\u542f\u7528":"\u672c\u5730\u672a\u542f\u7528"},{"local_enabled",enabled},{"can_enable",true}}
            };
            return System.Threading.Tasks.Task.FromResult(new System.Collections.Generic.Dictionary<string,object>{{"gpus",cards}});
        };
        using(var form=(System.Windows.Forms.Form)System.Activator.CreateInstance(formType,flags,null,new object[]{command},null)) {
            form.ShowInTaskbar=false;form.StartPosition=System.Windows.Forms.FormStartPosition.Manual;
            form.Location=new System.Drawing.Point(-20000,-20000);form.Show();
            System.Windows.Forms.Application.DoEvents();
            var handle=form.Handle;
            var cards=(System.Windows.Forms.ListView)formType.GetField("cards",flags).GetValue(form);
            var cardHandle=cards.Handle;
            ((System.Threading.Tasks.Task)formType.GetMethod("LoadCards",flags).Invoke(form,null)).GetAwaiter().GetResult();
            if(cards.Items.Count!=2)throw new Exception("GPU settings inventory did not render both cards");
            cards.Items[0].Selected=false;cards.Items[1].Selected=true;
            formType.GetMethod("UpdateSelection",flags).Invoke(form,null);
            var button=(System.Windows.Forms.Button)formType.GetField("enable",flags).GetValue(form);
            if(!button.Enabled)throw new Exception("Disabled GPU cannot be enabled from settings");
            form.PerformLayout();
            if(cards.Width<form.ClientSize.Width*0.8||cards.Height<100)throw new Exception("GPU settings layout is collapsed");
            using(var bitmap=new System.Drawing.Bitmap(form.Width,form.Height)) {
                form.DrawToBitmap(bitmap,new System.Drawing.Rectangle(0,0,form.Width,form.Height));
                bitmap.Save(screenshot,System.Drawing.Imaging.ImageFormat.Png);
            }
            ((System.Threading.Tasks.Task)formType.GetMethod("EnableSelected",flags).Invoke(form,null)).GetAwaiter().GetResult();
            if(mutations!=1||!button.Enabled)throw new Exception("GPU settings cannot retry a failed check");
            ((System.Threading.Tasks.Task)formType.GetMethod("EnableSelected",flags).Invoke(form,null)).GetAwaiter().GetResult();
            if(mutations!=2||button.Enabled||cards.Items[1].SubItems[2].Text!="\u5df2\u542f\u7528")throw new Exception("GPU settings did not refresh after enabling");
            ((System.Threading.Tasks.Task)formType.GetMethod("EnableSelected",flags).Invoke(form,null)).GetAwaiter().GetResult();
            if(mutations!=2)throw new Exception("GPU settings re-enabled an already enabled card");
        }
    }
}
public static class DesktopComputePauseTest {
    public static void Verify(System.Type type,string screenshot) {
        var flags=System.Reflection.BindingFlags.Instance|System.Reflection.BindingFlags.NonPublic|System.Reflection.BindingFlags.Public;
        var calls=new System.Collections.Generic.List<string[]>();
        System.Func<string[],System.Threading.Tasks.Task<System.Collections.Generic.Dictionary<string,object>>> command=args=>{
            calls.Add(args);return System.Threading.Tasks.Task.FromResult(new System.Collections.Generic.Dictionary<string,object>{{"status","succeeded"}});
        };
        var policy=new System.Collections.Generic.Dictionary<string,object>{{"mode","available"},{"require_ac",true}};
        var status=new System.Collections.Generic.Dictionary<string,object>();
        using(var form=(System.Windows.Forms.Form)System.Activator.CreateInstance(type,flags,null,new object[]{policy,status,command},null)) {
            form.ShowInTaskbar=false;form.StartPosition=System.Windows.Forms.FormStartPosition.Manual;form.Location=new System.Drawing.Point(-20000,-20000);form.Show();
            System.Windows.Forms.Application.DoEvents();
            var choices=(System.Windows.Forms.RadioButton[])type.GetField("modes",flags).GetValue(form);
            var duration=(System.Windows.Forms.ComboBox)type.GetField("duration",flags).GetValue(form);
            var until=(System.Windows.Forms.DateTimePicker)type.GetField("until",flags).GetValue(form);
            var save=type.GetMethod("Save",flags);
            if(calls.Count!=0||!choices[0].Checked||duration.SelectedIndex!=0)throw new Exception("Pause dialog must default to admission pause and manual recovery without side effects.");
            ((System.Threading.Tasks.Task)save.Invoke(form,new object[]{false})).GetAwaiter().GetResult();
            if(string.Join(" ",calls[0])!="--compute-mode drain")throw new Exception("Simple pause changed unrelated power settings.");
            choices[1].Checked=true;
            ((System.Threading.Tasks.Task)save.Invoke(form,new object[]{false})).GetAwaiter().GetResult();
            if(string.Join(" ",calls[1])!="--compute-mode stop")throw new Exception("Stop selection was not kept separate.");
            choices[2].Checked=true;duration.SelectedIndex=2;
            ((System.Threading.Tasks.Task)save.Invoke(form,new object[]{false})).GetAwaiter().GetResult();
            if(string.Join(" ",calls[2])!="--compute-mode release --minutes 120")throw new Exception("Timed release did not preserve its intended duration.");
            ((System.Threading.Tasks.Task)save.Invoke(form,new object[]{true})).GetAwaiter().GetResult();
            if(string.Join(" ",calls[3])!="--compute-mode available")throw new Exception("Resume retained a timer or changed the power restriction.");
            duration.SelectedIndex=4;until.Value=System.DateTime.Now.AddMinutes(-2);
            ((System.Threading.Tasks.Task)save.Invoke(form,new object[]{false})).GetAwaiter().GetResult();
            if(calls.Count!=4)throw new Exception("Invalid recovery date reached the worker.");
            duration.SelectedIndex=0;choices[0].Checked=true;
            using(var bitmap=new System.Drawing.Bitmap(form.Width,form.Height)) {form.DrawToBitmap(bitmap,new System.Drawing.Rectangle(0,0,form.Width,form.Height));bitmap.Save(screenshot,System.Drawing.Imaging.ImageFormat.Png);}
        }
    }
}
public static class DesktopClientControlsTest {
    static void Render(System.Windows.Forms.Form source,string path) {
        // Rehost only the layout in a test form. Product Shown handlers start
        // services and must never run during rendering.
        var content=source.Controls[0];source.Controls.Remove(content);
        using(var host=new System.Windows.Forms.Form { Text=source.Text,Size=source.Size,Font=source.Font,
                BackColor=source.BackColor,ShowInTaskbar=false,StartPosition=System.Windows.Forms.FormStartPosition.Manual,
                Location=new System.Drawing.Point(-32000,-32000) }) {
            try {
                host.Controls.Add(content);host.Show();host.PerformLayout();System.Windows.Forms.Application.DoEvents();
                using(var bitmap=new System.Drawing.Bitmap(host.Width,host.Height)) {
                    host.DrawToBitmap(bitmap,new System.Drawing.Rectangle(0,0,host.Width,host.Height));
                    bitmap.Save(path,System.Drawing.Imaging.ImageFormat.Png);
                }
            } finally {host.Controls.Remove(content);source.Controls.Add(content);host.Close();}
        }
    }
    static int Buttons(System.Windows.Forms.Control root,string label) {
        int count=root is System.Windows.Forms.Button&&root.Text==label?1:0;
        foreach(System.Windows.Forms.Control child in root.Controls)count+=Buttons(child,label);
        return count;
    }
    public static void Verify(System.Reflection.Assembly assembly,bool worker,string root) {
        var staticFlags=System.Reflection.BindingFlags.Static|System.Reflection.BindingFlags.NonPublic;
        var instanceFlags=System.Reflection.BindingFlags.Instance|System.Reflection.BindingFlags.NonPublic;
        var role=assembly.GetType("ExperimentManagerDesktop.App",true).GetField("Worker",staticFlags);
        var app=assembly.GetType("ExperimentManagerDesktop.App",true);
        var settingsRoot=app.GetField("SettingsDirectory",staticFlags);
        object originalRoot=settingsRoot.GetValue(null);
        string isolated=System.IO.Path.Combine(root,worker?"worker-settings":"center-settings");
        settingsRoot.SetValue(null,isolated);
        object original=role.GetValue(null);role.SetValue(null,worker);
        try {
            var type=assembly.GetType("ExperimentManagerDesktop.ClientForm",true);
            // Never show the form: Shown starts live controller/WSL actions.
            using(var form=(System.Windows.Forms.Form)System.Activator.CreateInstance(type,instanceFlags,null,new object[]{new string[0]},null)) {
                string stop=worker?"\u505c\u7528\u5e76\u91ca\u653e Docker / WSL":"\u505c\u7528\u4e2d\u63a7",old="\u91ca\u653e WSL \u5185\u5b58";
                if(Buttons(form,worker?"\u505c\u7528\u5e76\u91ca\u653e":stop)!=1||Buttons(form,old)!=0)throw new Exception("Expected one role-specific stop action.");
                if(worker) {
                    var tabs=(System.Windows.Forms.TabControl)type.GetField("workerTabs",instanceFlags).GetValue(form);
                    if(tabs.TabPages.Count!=3||Buttons(tabs.TabPages[0],"\u542f\u7528\u7b97\u529b")!=1||Buttons(tabs.TabPages[0],"\u663e\u5361\u8bbe\u7f6e")!=0)throw new Exception("Worker overview exposes advanced settings or lost activation.");
                    type.GetMethod("Display",instanceFlags).Invoke(form,new object[]{new System.Collections.Generic.Dictionary<string,object>{{"status","online"},{"node_id","fixture-node"},{"detail","verbose diagnostic fixture"},{"installed_version","0.5.29"}}});
                    var headline=(System.Windows.Forms.Label)type.GetField("summary",instanceFlags).GetValue(form);
                    var details=(System.Windows.Forms.TextBox)type.GetField("workerDetails",instanceFlags).GetValue(form);
                    if(headline.Text.Contains("verbose")||!details.Text.Contains("verbose")||!details.Text.Contains("0.5.29"))throw new Exception("Compact status lost diagnostic details.");
                    if(details.Lines.Length<3)throw new Exception("Diagnostic details must keep their line breaks.");
                }
                var tray=(System.Windows.Forms.NotifyIcon)type.GetField("tray",instanceFlags).GetValue(form);
                int stops=0,oldEntries=0;
                foreach(System.Windows.Forms.ToolStripItem item in tray.ContextMenuStrip.Items) {
                    if(item.Text==stop)stops++;if(item.Text==old)oldEntries++;
                }
                if(stops!=1||oldEntries!=0)throw new Exception("Tray duplicated the unified resource-release action.");
                var startup=(System.Windows.Forms.CheckBox)type.GetField("startup",instanceFlags).GetValue(form);
                if(startup.Parent==null)throw new Exception("Login startup control has no settings surface.");
                bool settingsEntry=false;
                foreach(System.Windows.Forms.ToolStripItem item in tray.ContextMenuStrip.Items)
                    if(item.Text==(worker?"\u8bbe\u7f6e":"\u8bbe\u7f6e \u00b7 \u5f00\u673a\u81ea\u542f\u4e0e\u66f4\u65b0"))settingsEntry=true;
                if(!settingsEntry)throw new Exception("Tray has no discoverable startup/settings entry.");
                if(!worker) {
                    type.GetMethod("Display",instanceFlags).Invoke(form,new object[]{new System.Collections.Generic.Dictionary<string,object>{{"status","unresponsive"},{"detail","HTTP 401: wrong workspace"}}});
                    var summary=(System.Windows.Forms.Label)type.GetField("summary",instanceFlags).GetValue(form);
                    if(!summary.Text.Contains("\u4e3b\u63a7\u8fde\u63a5\u5f02\u5e38")||!summary.Text.Contains("HTTP 401"))throw new Exception("Connection failure hid the human-readable status or concrete cause.");
                }
                var preference=(System.Windows.Forms.CheckBox)type.GetField("releaseResources",instanceFlags).GetValue(form);
                if(preference.Text.IndexOf("\u9000\u51fa",StringComparison.Ordinal)<0||preference.Text.Contains("\u505c\u7528"))
                    throw new Exception("Automatic exit preference still appears to control explicit deactivation.");
                var automatic=(System.Windows.Forms.CheckBox)type.GetField("autoUpdate",instanceFlags).GetValue(form);
                var compute=(System.Windows.Forms.CheckBox)type.GetField("autoEnableCompute",instanceFlags).GetValue(form);
                if(automatic.Checked||compute.Checked)throw new Exception("Optional automation was enabled by default.");
                automatic.Checked=true;if(worker)compute.Checked=true;
                var serializer=new System.Web.Script.Serialization.JavaScriptSerializer();
                var saved=serializer.Deserialize<System.Collections.Generic.Dictionary<string,object>>(
                    System.IO.File.ReadAllText(System.IO.Path.Combine(isolated,"settings.json")));
                if(!(bool)saved["auto_update"]||(worker&&!(bool)saved["auto_enable_compute"]))
                    throw new Exception("Optional preferences were not saved.");
                form.PerformLayout();
                var queue=type.GetField("UpdateQueue",instanceFlags).GetValue(form);
                var releaseType=assembly.GetType("ExperimentManagerDesktop.UpdateRelease",true);
                object release=System.Activator.CreateInstance(releaseType,true);
                releaseType.GetField("Version").SetValue(release,"0.99.0");
                releaseType.GetField("Sha256").SetValue(release,new string('a',64));
                releaseType.GetField("Notes").SetValue(release,"Heading\n\nRelease detail");
                queue.GetType().GetMethod("Enqueue",instanceFlags).Invoke(queue,new object[]{release,true,false});
                var updateType=assembly.GetType("ExperimentManagerDesktop.UpdateForm",true);
                using(var update=(System.Windows.Forms.Form)System.Activator.CreateInstance(updateType,instanceFlags,null,new object[]{form},null)) {
                    var cancel=(System.Windows.Forms.Button)updateType.GetField("cancel",instanceFlags).GetValue(update);
                    var install=(System.Windows.Forms.Button)updateType.GetField("install",instanceFlags).GetValue(update);
                    var status=(System.Windows.Forms.Label)updateType.GetField("status",instanceFlags).GetValue(update);
                    var notes=(System.Windows.Forms.TextBox)updateType.GetField("notes",instanceFlags).GetValue(update);
                    if(!cancel.Enabled||install.Enabled||String.IsNullOrWhiteSpace(status.Text))throw new Exception("Queued update controls do not show the pending request.");
                    if(notes.Text!="Heading\r\n\r\nRelease detail")throw new Exception("Update notes lost their paragraph structure.");
                    update.PerformLayout();
                    Render(update,System.IO.Path.Combine(root,(worker?"worker":"controller")+"-update.png"));
                }
                if(!(bool)queue.GetType().GetProperty("Active",instanceFlags).GetValue(queue,null))
                    throw new Exception("Closing the update view canceled its persistent queue.");
                queue.GetType().GetMethod("Cancel",instanceFlags).Invoke(queue,null);
                Render(form,System.IO.Path.Combine(root,(worker?"worker":"controller")+"-preferences.png"));
            }
            using(var restored=(System.Windows.Forms.Form)System.Activator.CreateInstance(type,instanceFlags,null,new object[]{new string[0]},null)) {
                if(!((System.Windows.Forms.CheckBox)type.GetField("autoUpdate",instanceFlags).GetValue(restored)).Checked||
                        (worker&&!((System.Windows.Forms.CheckBox)type.GetField("autoEnableCompute",instanceFlags).GetValue(restored)).Checked))
                    throw new Exception("Preferences did not survive reopening the client.");
            }
        } finally {role.SetValue(null,original);settingsRoot.SetValue(null,originalRoot);}
    }
}
'@

function Invoke-AppMethod($Method, [object[]]$Values) {
    try { return $Method.Invoke($null, $Values) }
    catch {
        if ($_.Exception.InnerException) { throw $_.Exception.InnerException }
        throw
    }
}

try {
    foreach ($role in @('controller', 'worker')) {
        $executableName = if ($role -eq 'controller') { 'ExLabCenter.exe' } else { 'ExLabWorker.exe' }
        $executable = Join-Path $testRoot $executableName
        & $Python (Join-Path $PSScriptRoot 'build_desktop.py') --role $role --output $executable
        if ($LASTEXITCODE -ne 0) { throw "Failed to compile desktop role: $role" }

        # Load bytes rather than locking the compiled executable on disk. The
        # client control check constructs and disposes the form without showing
        # it; no startup handler, installer, WSL session or live service runs.
        # GPU settings use an isolated command fixture.
        $assembly = [Reflection.Assembly]::Load([IO.File]::ReadAllBytes($executable))
        $app = $assembly.GetType('ExperimentManagerDesktop.App', $true)
        [DesktopClientControlsTest]::Verify($assembly, $role -eq 'worker', $testRoot)
        $visualRoot = Join-Path $repoRoot '.test-runs'
        New-Item -ItemType Directory -Path $visualRoot -Force | Out-Null
        foreach ($view in @('update','preferences')) {
            Copy-Item -LiteralPath (Join-Path $testRoot ($role + '-' + $view + '.png')) -Destination (Join-Path $visualRoot ('startup-' + $role + '-' + $view + '.png'))
        }
        Write-Output "PASS $role controls: role-specific stop action, optional automation defaults, persisted preferences, queue survives view closure, rendered controls."
        if ($role -eq 'worker') {
            [DesktopBootFormTest]::Verify($assembly, $visualRoot)
            Write-Output 'PASS unattended Worker: masked password, no implicit shutdown consent, detection required, rendered settings.'
            [DesktopComputePauseTest]::Verify($assembly.GetType('ExperimentManagerDesktop.ComputePauseForm', $true),
                (Join-Path $visualRoot 'worker-pause-preview.png'))
            Write-Output 'PASS worker pause: clear choices, manual/timed recovery, separate resume, preserved power settings, invalid date guard and rendered window.'
            [DesktopGpuSettingsTest]::Verify($assembly.GetType('ExperimentManagerDesktop.WorkerGpuForm', $true),
                (Join-Path $runtimeRoot 'gpu-settings-preview.png'))
            Write-Output 'PASS worker GPU settings: correct UUID action, refreshed local state, duplicate-action prevention, rendered window.'
        }
        $flags = [Reflection.BindingFlags]'NonPublic,Static'
        $installer = $assembly.GetType('ExperimentManagerDesktop.InstallerForm', $true)
        $completeWorker = $installer.GetMethod('CompleteWorkerInstallation', $flags)
        $verifyStopped = $installer.GetMethod('VerifyBackendStopped', $flags)
        if (-not $completeWorker -or -not $verifyStopped -or
            $verifyStopped.ReturnType -ne [Collections.Generic.Dictionary[string,object]] -or
            $completeWorker.GetParameters().Count -ne 4) {
            throw "Worker installation completion/readiness contract is missing from the compiled $role client."
        }
        [DesktopWorkerInstallTest]::VerifyUnpaired($completeWorker)
        $app.GetField('Package', $flags).SetValue($null, $testRoot)
        $quote = $app.GetMethod('Quote', $flags)
        $run = $app.GetMethod('Run', $flags)
        if (-not $quote -or -not $run) { throw 'Desktop command transport methods are missing.' }
        $waitPrevious = $app.GetMethod('WaitForPreviousClient', $flags)
        if (-not $waitPrevious) { throw 'Update handoff method is missing.' }
        $waitInfo = New-Object Diagnostics.ProcessStartInfo
        $waitInfo.FileName = $Python
        $waitInfo.Arguments = '-c "import time; time.sleep(0.8)"'
        $waitInfo.UseShellExecute = $false
        $waitInfo.CreateNoWindow = $true
        $previous = [Diagnostics.Process]::Start($waitInfo)
        try {
            $waitArgs = [string[]]@('--wait-pid', [string]$previous.Id, '--wait-start', [string]$previous.StartTime.ToUniversalTime().Ticks)
            $null = Invoke-AppMethod $waitPrevious ([object[]]@(,$waitArgs))
            if (-not $previous.HasExited) { throw 'Update installer did not wait for the previous client.' }
        }
        finally { $previous.Dispose() }

        $loadIcon = $app.GetMethod('LoadIcon', $flags)
        if (-not $loadIcon) { throw 'Desktop icon loader is missing.' }
        foreach ($small in @($false, $true)) {
            $size = if ($small) { [Windows.Forms.SystemInformation]::SmallIconSize } else { [Windows.Forms.SystemInformation]::IconSize }
            $managedIcon = Invoke-AppMethod $loadIcon ([object[]]@($size))
            $nativeIcon = $null
            $managedBitmap = $null
            $nativeBitmap = $null
            try {
                $nativeIcon = [DesktopIconTest]::Extract($executable, $small)
                $managedBitmap = $managedIcon.ToBitmap()
                $nativeBitmap = $nativeIcon.ToBitmap()
                if ($managedBitmap.Size -ne $nativeBitmap.Size) { throw "$role native/managed icon sizes differ." }
                for ($y = 0; $y -lt $managedBitmap.Height; $y++) {
                    for ($x = 0; $x -lt $managedBitmap.Width; $x++) {
                        if ($managedBitmap.GetPixel($x, $y).ToArgb() -ne $nativeBitmap.GetPixel($x, $y).ToArgb()) {
                            throw "$role executable icon does not match its window/tray icon."
                        }
                    }
                }
            }
            finally {
                if ($nativeBitmap) { $nativeBitmap.Dispose() }
                if ($managedBitmap) { $managedBitmap.Dispose() }
                if ($nativeIcon) { $nativeIcon.Dispose() }
                $managedIcon.Dispose()
            }
        }

        foreach ($option in @('--list', '-d', '--exec', '--')) {
            $quoted = Invoke-AppMethod $quote ([object[]]@($option))
            if ($quoted -cne $option) {
                throw "Simple option was quoted; WSL's option parser rejects this: $option => $quoted"
            }
        }

        $unicode = -join @([char]0x7B97, [char]0x529B, [char]0x8282, [char]0x70B9, [char]0x00E9)
        [string[]]$arguments = @(
            'plain', '--list', '-d', '-c', 'two words', 'quote"inside',
            'C:\directory with spaces\', 'C:\plain\',
            'backslashes\\"before-quote', $unicode, "tab`tvalue", "line`nvalue", ''
        )
        $pythonCode = 'import json, sys; print(json.dumps(sys.argv[1:], ensure_ascii=True))'
        [object[]]$invoke = @($Python, [string[]](@('-c', $pythonCode, '--') + $arguments))
        $output = Invoke-AppMethod $run $invoke
        [object[]]$actual = ConvertFrom-Json -InputObject ([string]$output)
        $expected = @('--') + $arguments
        if ($actual.Count -ne $expected.Count) {
            throw "$role argv count changed: expected $($expected.Count), received $($actual.Count)."
        }
        for ($index = 0; $index -lt $expected.Count; $index++) {
            if ($actual[$index] -cne $expected[$index]) {
                throw "$role argv roundtrip changed argument $index. Expected $($expected[$index] | ConvertTo-Json -Compress); received $($actual[$index] | ConvertTo-Json -Compress)."
            }
        }

        # --self-test exits before any application or installer window is shown.
        # The actual executable reads its embedded Role resource and writes a
        # report. This also checks the flag/space transport used to start it.
        $reportPath = Join-Path $testRoot ($role + ' self-test.json')
        [object[]]$selfTestArgs = @([string]$executable, [string[]]@('--self-test', '--report', $reportPath))
        $null = Invoke-AppMethod $run $selfTestArgs
        if (-not (Test-Path -LiteralPath $reportPath -PathType Leaf)) {
            throw "Desktop self-test produced no report: $role"
        }
        $report = Get-Content -LiteralPath $reportPath -Raw -Encoding UTF8 | ConvertFrom-Json
        $expectedRole = if ($role -eq 'controller') { 'Controller' } else { 'Worker' }
        if ($report.status -ne 'passed' -or $report.role -cne $expectedRole -or
            $report.executable -cne $executableName -or $report.payload_files -ne 0) {
            throw "Invalid portable desktop self-test result for $role."
        }
        if ($report.version -cne (Get-Content -LiteralPath (Join-Path $repoRoot 'VERSION') -Raw).Trim()) {
            throw "Compiled application version does not match VERSION: $role"
        }
        $iconName = if ($role -eq 'controller') { 'center.ico' } else { 'worker.ico' }
        $expectedIconHash = (Get-FileHash -LiteralPath (Join-Path $repoRoot ('assets/' + $iconName)) -Algorithm SHA256).Hash
        if ($report.icon_sha256 -ine $expectedIconHash -or ($report.runtime_icon_sizes -join ',') -ne '16,20,24,28,32,36,40,44,48,56,64,72,80,88,96,112,128') {
            throw "Embedded icon resource or its frames do not match the expected role: $role"
        }
        Write-Output "PASS $role : native compilation, role-specific EXE/window/tray icons, WinForms ICO frames, embedded role, bare options, exact Python argv roundtrip, unpaired worker installation remains inactive."
    }
}
finally {
    # Only this invocation's verified workspace directory is removed. Never pass
    # computed cleanup paths to a second shell or delete a parent runtime folder.
    $resolved = [IO.Path]::GetFullPath($testRoot)
    $parent = [IO.Path]::GetDirectoryName($resolved)
    if ($parent -ne $runtimeRoot -or [IO.Path]::GetFileName($resolved) -notmatch '^desktop-tests-[0-9a-f]{32}$') {
        throw 'Unexpected desktop test cleanup directory.'
    }
    if ($KeepArtifacts) { Write-Output "Rendered fixtures: $resolved" }
    elseif (Test-Path -LiteralPath $resolved) {
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}
