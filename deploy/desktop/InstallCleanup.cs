using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Text.RegularExpressions;
using System.Reflection;
using System.Threading;
using System.Threading.Tasks;

namespace ExperimentManagerDesktop {
    internal static class InstallCleanup {
        static int scheduled;
        static readonly Regex VersionFolder=new Regex(@"^(\d+\.\d+\.\d+(?:-rc\.\d+)?)(?:-before-(?:argv|race)-fix)?$");
        internal static void AfterVerification(string version) {
            if(!UpdateService.BackendMatchesRelease(version,App.Version)||Interlocked.Exchange(ref scheduled,1)!=0)return;
            Task.Run(()=> {
                try {
                    var settings=App.ReadSettings();
                    if(App.Text(settings,"installed_version")!=App.Version||!WorkerDataMove.Same(App.Package,App.Text(settings,"install_dir")))return;
                    var manifest=InstallLayout.Manifest(App.Package);
                    if(!manifest.ContainsKey(App.Executable)||!InstallLayout.Matches(Path.Combine(App.Package,App.Executable),manifest[App.Executable]))return;
                    var retained=new List<string>();
                    long bytes=0;
                    using(var mutex=new Mutex(false,App.InstanceKey+"-Retire")) {
                        try {if(!mutex.WaitOne(0))return;}catch(AbandonedMutexException){}
                        try {
                            string legacy=InstallLayout.Legacy;
                            InstallLayout.Direct(legacy);
                            if(Directory.Exists(legacy))foreach(string folder in Directory.GetDirectories(legacy)) {
                                try {
                                    string root=App.Text(settings,"data_root");
                                    if(root!=""&&InstallLayout.Under(root,folder)||InUse(folder)){retained.Add(folder);continue;}
                                    bytes+=Retire(folder,App.Version);
                                    if(Directory.Exists(folder))retained.Add(folder);
                                } catch(Exception e){retained.Add(folder+" "+e.Message);}
                            }
                            bytes+=Downloads(Path.Combine(App.SettingsRoot,"updates"),App.Version);
                            if(App.Worker)App.Write(Path.Combine(App.Package,"program-cleanup.json"),new {version=App.Version,bytes=bytes,retained=retained.Count});
                            App.Write(Path.Combine(App.SettingsRoot,"program-cleanup.json"),new {version=App.Version,bytes=bytes,retained=retained,time=DateTime.UtcNow.ToString("o")});
                        } finally {mutex.ReleaseMutex();}
                    }
                } catch(Exception ex){App.ClientTrace("program_cleanup_pending",ex.Message);Interlocked.Exchange(ref scheduled,0);}
            });
        }
        static bool InUse(string folder) {
            foreach(string name in new[]{Path.GetFileNameWithoutExtension(App.Executable),"Experiment"+App.Role,"python","pythonw"})
                foreach(var process in Process.GetProcessesByName(name))using(process)try {
                    if(InstallLayout.Under(process.MainModule.FileName,folder))return true;
                }catch(InvalidOperationException){}catch(System.ComponentModel.Win32Exception){}
            return false;
        }
        static void Empty(string path) {
            if(Directory.Exists(path)&&Directory.GetFileSystemEntries(path).Length==0)Directory.Delete(path);
        }
        internal static long Retire(string folder,string version) {
            InstallLayout.Direct(folder);
            Match match=VersionFolder.Match(Path.GetFileName(folder));
            if(!match.Success||UpdateService.CompareVersions(match.Groups[1].Value,version)>=0)return 0;
            if(Directory.GetFileSystemEntries(folder).Length==0){Empty(folder);return 0;}
            var manifest=InstallLayout.Manifest(folder);
            if(!manifest.ContainsKey("expman/__init__.py")||(!manifest.ContainsKey(App.Executable)&&!manifest.ContainsKey(App.Worker?"ExperimentWorker.exe":"ExperimentCenter.exe")))return 0;
            if(App.Text(App.Read(Path.Combine(folder,"release-role.json")),"version")!=match.Groups[1].Value)return 0;
            var paths=new List<string>();
            var directories=new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach(var file in manifest) {
                string path=InstallLayout.FileIn(folder,file.Key);
                if(InstallLayout.Matches(path,file.Value))paths.Add(path);
                string parent=Path.GetDirectoryName(path);
                if(path.EndsWith(".py",StringComparison.OrdinalIgnoreCase)) {
                    string cache=Path.Combine(parent,"__pycache__");
                    InstallLayout.Direct(cache);
                    if(Directory.Exists(cache)) {
                        directories.Add(cache);
                        string stem=Path.GetFileNameWithoutExtension(path);
                        foreach(string candidate in Directory.GetFiles(cache,stem+".*.pyc"))
                            if(Regex.IsMatch(Path.GetFileName(candidate),"^"+Regex.Escape(stem)+@"\.cpython-\d+(?:\.opt-\d+)?\.pyc$")) {
                                InstallLayout.Direct(candidate);paths.Add(candidate);
                            }
                    }
                }
                while(!WorkerDataMove.Same(parent,folder)){directories.Add(parent);parent=Path.GetDirectoryName(parent);}
            }
            paths.Add(Path.Combine(folder,"manifest.json"));
            // A mapped executable or file in use defers the entire directory.
            foreach(string path in paths)using(File.Open(path,FileMode.Open,FileAccess.Read,FileShare.None)){}
            long count=0;
            foreach(string path in paths){long size=new FileInfo(path).Length;File.Delete(path);count+=size;}
            var ordered=new List<string>(directories);ordered.Sort((a,b)=>b.Length.CompareTo(a.Length));
            foreach(string dir in ordered)Empty(dir);
            Empty(folder);
            return count;
        }
        internal static long Downloads(string folder,string version) {
            InstallLayout.Direct(folder);
            long bytes=0;
            if(!Directory.Exists(folder))return 0;
            foreach(string path in Directory.GetFiles(folder,"*-Setup.exe"))try {
                var match=Regex.Match(Path.GetFileName(path),@"^(?:ExperimentManager|ExLab)-(\d+\.\d+\.\d+(?:-rc\.\d+)?)-windows-"+App.Role.ToLowerInvariant()+"-x64-Setup.exe$");
                if(!match.Success||UpdateService.CompareVersions(match.Groups[1].Value,version)>=0)continue;
                InstallLayout.Direct(path);
                var info=FileVersionInfo.GetVersionInfo(path);
                // Both names shipped the same binaries before 0.5.2 introduced version resources.
                string release=match.Groups[1].Value;
                if(release=="0.5.0"||release=="0.5.1") {
                    string digest=release=="0.5.0"
                        ? (App.Worker?"e724f76b6a30c451c56fa941bfcb4745400d839059898dd593a550a19daa6960":"3d2ad02f5aea223a8d9dbc7104c0bfed01bddeb13d5f9beda24be866a0e620b1")
                        : (App.Worker?"13941d505472b54792c47f96900ca18fd2d95d6cf13b6599f5db3ea72ec27695":"4770d04535d937c8e4137486ffe29736a21279a4f3ce7347b85f263b8765769a");
                    if(!InstallLayout.Matches(path,digest))continue;
                } else if(Path.GetFileName(path).StartsWith("ExperimentManager-")) {
                    if(AssemblyName.GetAssemblyName(path).Name!=Path.GetFileNameWithoutExtension(path))continue;
                } else if(info.ProductName!="ExLab"||info.FileVersion!=match.Groups[1].Value+".0"||info.FileDescription!=App.Title)continue;
                long size=new FileInfo(path).Length;
                File.Delete(path);bytes+=size;
            }catch(IOException){}catch(UnauthorizedAccessException){}catch(BadImageFormatException){}
            return bytes;
        }
    }
}
