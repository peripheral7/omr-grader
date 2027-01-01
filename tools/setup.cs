// OMR 채점기 설치·삭제 창. tools/build_release.py 가 윈도우에 든 csc 로 만든다.
//   payload.zip 이 들어 있으면 설치, 없으면(uninstall.exe) 삭제로 동작한다.
//   폴더: python\ = Python과 패키지, app\ = 프로그램과 데이터(output, rosters, backup, config\exam_*)
//   설치와 삭제 모두 app\ 안에서 files.txt 에 적힌 프로그램 파일만 건드린다.
// 시험용: /S 창 없이, /dir=폴더, /noreg 바로가기와 삭제 목록을 만들지 않음
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Reflection;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("OMR 채점기 설치")]
[assembly: AssemblyProduct("OMR 채점기")]

static class Setup {
  const string Name = "OMR 채점기", Key = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\OMRGrader";
  static string dir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "OMRGrader");
  static bool silent, noreg;

  static Stream Payload() { return Assembly.GetExecutingAssembly().GetManifestResourceStream("payload.zip"); }
  static string App { get { return Path.Combine(dir, "app"); } }
  static string Py { get { return Path.Combine(dir, "python"); } }
  static string Lnk(Environment.SpecialFolder f) { return Path.Combine(Environment.GetFolderPath(f), Name + ".lnk"); }

  [STAThread]
  static int Main(string[] args) {
    bool remove = Payload() == null;
    if (remove) dir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\');
    foreach (string a in args) {
      if (a == "/S") silent = true;
      else if (a == "/noreg") noreg = true;
      else if (a.StartsWith("/dir=") && !remove) dir = Path.GetFullPath(a.Substring(5));
    }
    if (silent) {
      try { if (remove) Remove(delegate { }); else Install(delegate { }); return 0; }
      catch (Exception e) { Console.Error.WriteLine(e.Message); return 1; }
    }
    Application.EnableVisualStyles();
    Application.Run(new Win(remove));
    return 0;
  }

  static Version Ver(string text) {
    Match m = Regex.Match(text, "__version__ = \"(\\d+\\.\\d+\\.\\d+)\"");
    return m.Success ? new Version(m.Groups[1].Value) : new Version(0, 0, 0);
  }
  static string Read(ZipArchiveEntry e) { using (var r = new StreamReader(e.Open(), Encoding.UTF8)) return r.ReadToEnd(); }

  // 켜져 있는 채점기가 쓰는 파일을 바꾸지 않도록, 이 폴더의 python 이 돌고 있으면 멈춘다
  static void MustBeClosed() {
    string exe = Path.Combine(Py, "python.exe");
    if (!File.Exists(exe)) return;
    try { using (File.Open(exe, FileMode.Open, FileAccess.ReadWrite, FileShare.None)) { } }
    catch (IOException) { throw new Exception("OMR 채점기가 켜져 있습니다. 검은 창을 닫은 뒤 다시 누르세요."); }
  }

  static void Extract(ZipArchiveEntry e, string to) {
    Directory.CreateDirectory(Path.GetDirectoryName(to));
    string tmp = to + ".new";
    using (Stream i = e.Open()) using (Stream o = File.Create(tmp)) i.CopyTo(o);
    if (File.Exists(to)) File.Delete(to);
    File.Move(tmp, to);
  }

  public static void Install(Action<int> step) {
    MustBeClosed();
    string pnew = Py + ".new", pold = Py + ".old";
    if (Directory.Exists(pnew)) Directory.Delete(pnew, true);
    if (Directory.Exists(pold)) Directory.Delete(pold, true);
    Version v;
    using (var z = new ZipArchive(Payload(), ZipArchiveMode.Read)) {
      long total = z.Entries.Sum(e => e.Length), done = 0;
      Directory.CreateDirectory(dir);
      long free = new DriveInfo(Path.GetPathRoot(dir)).AvailableFreeSpace;
      if (free < total + (100L << 20)) throw new Exception("디스크 공간이 모자랍니다. " + ((total >> 20) + 100) + "MB가 필요합니다.");
      foreach (var e in z.Entries.Where(e => e.FullName.StartsWith("python/"))) {
        string to = Path.Combine(pnew, e.FullName.Substring(7).Replace('/', '\\'));
        Directory.CreateDirectory(Path.GetDirectoryName(to));
        using (Stream i = e.Open()) using (Stream o = File.Create(to)) i.CopyTo(o);
        done += e.Length; step((int)(done * 95 / total));
      }
      if (Directory.Exists(Py)) Directory.Move(Py, pold);
      Directory.Move(pnew, Py);
      if (Directory.Exists(pold)) Directory.Delete(pold, true);

      // 업데이트로 이미 더 새 버전이 되어 있으면 프로그램 파일은 그대로 둔다
      string init = Path.Combine(App, "omr\\__init__.py");
      v = Ver(Read(z.GetEntry("app/omr/__init__.py")));
      Version has = File.Exists(init) ? Ver(File.ReadAllText(init)) : new Version(0, 0, 0);
      if (has > v) v = has;
      else {
        foreach (var e in z.Entries.Where(e => e.FullName.StartsWith("app/")))
          Extract(e, Path.Combine(App, e.FullName.Substring(4).Replace('/', '\\')));
        if (Directory.Exists(Path.Combine(App, ".update"))) Directory.Delete(Path.Combine(App, ".update"), true);
      }
      foreach (string n in new[] { "files.txt", "uninstall.exe", "omr.ico" }) Extract(z.GetEntry(n), Path.Combine(dir, n));
      step(98);
    }
    if (!noreg) {
      Shortcut(Lnk(Environment.SpecialFolder.DesktopDirectory));
      Shortcut(Lnk(Environment.SpecialFolder.Programs));
      using (var k = Registry.CurrentUser.CreateSubKey(Key)) {
        k.SetValue("DisplayName", Name);
        k.SetValue("DisplayIcon", Path.Combine(dir, "omr.ico"));
        k.SetValue("InstallLocation", dir);
        k.SetValue("UninstallString", "\"" + Path.Combine(dir, "uninstall.exe") + "\"");
        k.SetValue("NoModify", 1); k.SetValue("NoRepair", 1);
      }
    }
    step(100);
  }

  static void Shortcut(string path) {
    dynamic sh = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell"));
    dynamic s = sh.CreateShortcut(path);
    s.TargetPath = Path.Combine(Py, "python.exe");
    s.Arguments = "\"" + Path.Combine(App, "serve.py") + "\"";
    s.WorkingDirectory = App;
    s.IconLocation = Path.Combine(dir, "omr.ico");
    s.Save();
  }

  public static void Start() {
    Process.Start(new ProcessStartInfo(Path.Combine(Py, "python.exe"), "\"" + Path.Combine(App, "serve.py") + "\"") { WorkingDirectory = App });
  }
  public static void OpenData() { if (Directory.Exists(App)) Process.Start("explorer.exe", "\"" + App + "\""); }

  public static void Remove(Action<int> step) {
    MustBeClosed();
    string list = Path.Combine(dir, "files.txt");
    if (!File.Exists(list)) throw new Exception("설치 기록(files.txt)이 없어 지우지 않았습니다.");
    string root = App + "\\";
    foreach (string line in File.ReadAllLines(list, Encoding.UTF8)) {
      string f = Path.GetFullPath(Path.Combine(App, line.Replace('/', '\\')));
      if (line.Length > 0 && f.StartsWith(root) && File.Exists(f)) File.Delete(f);
    }
    foreach (string d in new[] { "omr\\__pycache__", ".update" })
      if (Directory.Exists(Path.Combine(App, d))) Directory.Delete(Path.Combine(App, d), true);
    step(30);
    if (Directory.Exists(Py)) Directory.Delete(Py, true);
    step(80);
    foreach (string d in new[] { "omr", "web", "tests", "tools", "docs", "config", "" }) {    // 빈 폴더만
      string p = Path.Combine(App, d);
      if (Directory.Exists(p) && !Directory.EnumerateFileSystemEntries(p).Any()) Directory.Delete(p);
    }
    File.Delete(Path.Combine(dir, "omr.ico")); File.Delete(list);
    if (!noreg) {
      File.Delete(Lnk(Environment.SpecialFolder.DesktopDirectory));
      File.Delete(Lnk(Environment.SpecialFolder.Programs));
      Registry.CurrentUser.DeleteSubKey(Key, false);
    }
    // 실행 중인 자기 자신은 끝난 뒤에 지운다. rmdir 은 /s 없이: 데이터가 남아 있으면 폴더도 남는다
    string me = Assembly.GetExecutingAssembly().Location;
    Process.Start(new ProcessStartInfo("cmd.exe", "/c ping -n 3 127.0.0.1 >nul & del \"" + me + "\" & rmdir \"" + dir + "\"")
      { CreateNoWindow = true, UseShellExecute = false, WorkingDirectory = Path.GetTempPath() });
    step(100);
  }
}

class Win : Form {
  readonly Label text = new Label();
  readonly ProgressBar bar = new ProgressBar();
  readonly Button go = new Button();
  bool busy, done;

  public Win(bool remove) {
    Text = remove ? "OMR 채점기 삭제" : "OMR 채점기 설치";
    Font = new Font("Malgun Gothic", 10f);
    AutoScaleMode = AutoScaleMode.None;                     // 글자는 배율만큼 커지므로 칸도 같은 배율로 직접 키운다
    float k; using (Graphics g = CreateGraphics()) k = g.DpiX / 96f;
    Func<int, int> px = n => (int)Math.Round(n * k);
    ClientSize = new Size(px(440), px(170));
    FormBorderStyle = FormBorderStyle.FixedDialog; MaximizeBox = false; StartPosition = FormStartPosition.CenterScreen;
    BackColor = Color.White;
    try { Icon = Icon.ExtractAssociatedIcon(Assembly.GetExecutingAssembly().Location); } catch { }
    text.SetBounds(px(24), px(22), px(392), px(62));
    text.Text = remove ? "프로그램을 삭제합니다.\n명단과 채점 결과는 지우지 않습니다."
                       : "이 컴퓨터에 OMR 채점기를 설치합니다.\n이미 쓰고 있다면 명단과 채점 결과는 그대로 둡니다.";
    bar.SetBounds(px(24), px(88), px(392), px(8)); bar.Visible = false;
    go.SetBounds(px(296), px(116), px(120), px(34)); go.Text = remove ? "삭제" : "설치";
    go.Click += delegate {
      if (done) { if (remove) Setup.OpenData(); else Setup.Start(); Close(); return; }
      busy = true; go.Enabled = false; bar.Visible = true;
      var t = new Thread(delegate() {
        string err = null;
        Action<int> step = n => BeginInvoke((Action)delegate { bar.Value = Math.Min(100, n); });
        try { if (remove) Setup.Remove(step); else Setup.Install(step); } catch (Exception e) { err = e.Message; }
        BeginInvoke((Action)delegate {
          busy = false; go.Enabled = true; bar.Visible = false;
          if (err != null) { text.Text = err; return; }
          done = true;
          text.Text = remove ? "삭제했습니다.\n남겨 둔 명단과 채점 결과는 폴더에서 볼 수 있습니다." : "설치했습니다.\n다음부터는 바탕화면의 [OMR 채점기]로 켜면 됩니다.";
          go.Text = remove ? "폴더 열기" : "켜기";
        });
      });
      t.IsBackground = true; t.Start();
    };
    FormClosing += (s, e) => { if (busy) e.Cancel = true; };
    AcceptButton = go;
    Controls.AddRange(new Control[] { text, bar, go });
  }
}
