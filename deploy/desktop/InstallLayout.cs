using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Security.Cryptography;
using System.Text.RegularExpressions;
using System.Threading;

namespace ExperimentManagerDesktop {
    internal static class InstallLayout {
        internal static string Legacy {
            get {return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"Programs","ExperimentManager",App.Role);}
        }
        internal static string Location(Dictionary<string,object> settings) {
            string saved=App.Text(settings,"install_dir");
            if(saved.Length>0)return CheckDirectory(saved);
            string requested=App.Text(App.Read(Path.Combine(App.SettingsRoot,"install-location.json")),"install_dir");
            if(requested.Length>0)return CheckDirectory(requested);
            return Path.Combine(settings.ContainsKey("installed_version")?LocalBase:DefaultBase(),App.Role);
        }
        static string LocalBase {get{return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"Programs","ExLab");}}
        static string DefaultBase() {
            try {
                var drive=new DriveInfo(@"D:\");
                if(drive.IsReady&&drive.DriveType==DriveType.Fixed&&drive.AvailableFreeSpace>128*1024*1024) {
                    string folder=@"D:\ExLab";
                    Direct(folder);
                    string parent=Directory.Exists(folder)?folder:drive.Name;
                    using(new FileStream(Path.Combine(parent,".exlab-"+Guid.NewGuid().ToString("N")),FileMode.CreateNew,FileAccess.Write,FileShare.None,1,FileOptions.DeleteOnClose)){}
                    return folder;
                }
            }catch(IOException){}catch(UnauthorizedAccessException){}
            return LocalBase;
        }
        internal static string Data(Dictionary<string,object> settings,string destination) {
            if(settings.ContainsKey("data_root"))return DesktopSettings.Root(settings);
            string old=DesktopSettings.Root(settings);
            return File.Exists(Path.Combine(old,"hub.json"))||File.Exists(Path.Combine(old,"hub.sqlite3"))?old:Path.Combine(destination,"Data");
        }
        internal static void Direct(string path) {
            for(string p=Path.GetFullPath(path);p!=null;p=Path.GetDirectoryName(p)) {
                try {if((File.GetAttributes(p)&FileAttributes.ReparsePoint)!=0)throw new InvalidDataException("路径不能包含链接："+p);}
                catch(FileNotFoundException){}catch(DirectoryNotFoundException){}
            }
        }
        internal static string CheckDirectory(string path) {
            if(String.IsNullOrWhiteSpace(path)||!Regex.IsMatch(path,@"^[A-Za-z]:[\\/]")||path.IndexOf(':',2)>=0)
                throw new IOException("请选择本机磁盘上的完整安装路径。");
            string directory=Path.GetFullPath(path).TrimEnd('\\');
            if(directory.Length<=3||Under(directory,Legacy)||Under(directory,App.SettingsRoot))
                throw new IOException("请选择独立的安装目录，避开旧版和设置目录。");
            Direct(directory);
            return directory;
        }
        internal static bool Under(string path,string directory) {
            return (Path.GetFullPath(path).TrimEnd('\\')+"\\").StartsWith(Path.GetFullPath(directory).TrimEnd('\\')+"\\",StringComparison.OrdinalIgnoreCase);
        }
        internal static string FileIn(string folder,string name) {
            if(String.IsNullOrEmpty(name)||name.Contains(":")||Path.IsPathRooted(name)||name.Contains("\\")||
                Array.Exists(name.Split('/'),p=>p.Length==0||p.EndsWith(".")||p.EndsWith(" ")))
                throw new InvalidDataException("无效的安装文件名。");
            string path=Path.GetFullPath(Path.Combine(folder,name));
            if(!Under(path,folder)||Under(path,Path.Combine(folder,"Data")))throw new InvalidDataException("程序文件越界。");
            Direct(path);
            return path;
        }
        internal static string Digest(Stream stream) {
            using(var hash=SHA256.Create())return BitConverter.ToString(hash.ComputeHash(stream)).Replace("-","").ToLowerInvariant();
        }
        internal static bool Matches(string path,string digest) {
            if(!File.Exists(path))return false;
            using(var input=File.OpenRead(path))return Digest(input)==digest;
        }
        internal static Dictionary<string,string> Manifest(string folder) {
            var result=new Dictionary<string,string>(StringComparer.OrdinalIgnoreCase);
            string path=FileIn(folder,"manifest.json");
            if(!File.Exists(path))return result;
            var marker=App.Read(FileIn(folder,"release-role.json"));
            if(App.Text(marker,"role")!="windows-"+App.Role.ToLowerInvariant()+"-x64")
                throw new IOException("此目录属于其他应用或角色。");
            foreach(var entry in App.Read(path)) {
                var info=entry.Value as Dictionary<string,object>;
                if(info==null)throw new InvalidDataException("安装清单损坏。");
                result.Add(entry.Key,App.Text(info,"sha256"));
            }
            if(!result.ContainsKey("release-role.json")||!Matches(FileIn(folder,"release-role.json"),result["release-role.json"]))
                throw new InvalidDataException("版本标记与安装清单不符。");
            return result;
        }
    }

    // Keep only changed files during the handoff. Roll back on any install error.
    internal sealed class PackageChange : IDisposable {
        readonly List<Action> undo=new List<Action>();
        readonly List<string> backups=new List<string>();
        internal void Apply(ZipArchive zip,string folder) {
            var old=InstallLayout.Manifest(folder);
            if(old.Count==0&&Directory.Exists(folder)&&Directory.GetFileSystemEntries(folder).Length!=0)
                throw new IOException("请选择空目录或此应用已有的安装目录。");
            Directory.CreateDirectory(folder);
            var next=new Dictionary<string,Dictionary<string,object>>(StringComparer.OrdinalIgnoreCase);
            using(var reader=new StreamReader(zip.GetEntry("manifest.json").Open()))
                foreach(var item in App.Json.Deserialize<Dictionary<string,Dictionary<string,object>>>(reader.ReadToEnd()))next.Add(item.Key,item.Value);
            if(!next.ContainsKey(App.Executable)||!next.ContainsKey("release-role.json"))throw new InvalidDataException("安装包不完整。");
            foreach(var entry in zip.Entries) {
                string name=entry.FullName;
                if(String.IsNullOrEmpty(entry.Name))continue;
                string path=InstallLayout.FileIn(folder,name);
                byte[] bytes;
                using(var stream=entry.Open())using(var buffer=new MemoryStream()){stream.CopyTo(buffer);bytes=buffer.ToArray();}
                string digest=InstallLayout.Digest(new MemoryStream(bytes));
                if(name!="manifest.json") {
                    if(!next.ContainsKey(name)||App.Text(next[name],"sha256")!=digest)throw new InvalidDataException("安装包校验失败："+name);
                    next.Remove(name);
                }
                bool exists=File.Exists(path);
                if(exists&&InstallLayout.Matches(path,digest)){old.Remove(name);continue;}
                if(exists&&name!="manifest.json"&&(!old.ContainsKey(name)||!InstallLayout.Matches(path,old[name])))
                    throw new IOException("检测到本地修改，请先备份并移开此文件："+path);
                Directory.CreateDirectory(Path.GetDirectoryName(path));
                string pending=path+".new-"+Guid.NewGuid().ToString("N");
                try {
                    using(var output=new FileStream(pending,FileMode.CreateNew,FileAccess.Write)){output.Write(bytes,0,bytes.Length);output.Flush(true);}
                    if(exists)Backup(path);
                    File.Move(pending,path);
                    undo.Add(()=>File.Delete(path));
                } finally {if(File.Exists(pending))File.Delete(pending);}
                old.Remove(name);
            }
            if(next.Count!=0)throw new InvalidDataException("安装包缺少清单中的文件。");
            foreach(var item in old) {
                string path=InstallLayout.FileIn(folder,item.Key);
                if(InstallLayout.Matches(path,item.Value))Backup(path);
            }
        }
        void Backup(string path) {
            string backup=path+".old-"+Guid.NewGuid().ToString("N");
            File.Move(path,backup);backups.Add(backup);
            undo.Add(()=>File.Move(backup,path));
        }
        internal void Commit() {
            undo.Clear();
            foreach(string path in backups)try{File.Delete(path);}catch(IOException){App.ClientTrace("cleanup_pending",path);}
        }
        public void Dispose() {
            for(int i=undo.Count-1;i>=0;i--)undo[i]();
        }
    }
}
