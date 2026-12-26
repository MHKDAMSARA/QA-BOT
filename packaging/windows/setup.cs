// The Setup program of QA Bot, and (compiled with UNINSTALL) the program that removes it.
//
// It is made with the C# compiler that every Windows has (.NET Framework 4, C# 5), see build.py.
// Everything is for the user who starts it: %LOCALAPPDATA%\Programs\QA Bot, no administrator.
// The projects and results of QA Bot are in another folder (qa.paths) and are never touched.
//
//   /silent    no window (0: done, 1: not done)

using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("QA Bot Setup")]
[assembly: AssemblyProduct("QA Bot")]
[assembly: AssemblyVersion(Setup.Version + ".0")]
[assembly: AssemblyFileVersion(Setup.Version + ".0")]

static partial class Setup
{
    const string AppName = "QA Bot";
    const string UninstallKey = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\QA Bot";
    const string RunKey = @"Software\Microsoft\Windows\CurrentVersion\Run";

    static readonly string Folder = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs", AppName);
    static readonly string Exe = Path.Combine(Folder, "QA Bot.exe");
    static readonly string Remover = Path.Combine(Folder, "Uninstall.exe");
    static readonly string DesktopLink = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), AppName + ".lnk");
    static readonly string MenuLink = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs), AppName + ".lnk");

    // End a QA Bot that runs. It asks by itself when a test is working.
    static void EndRunning()
    {
        if (!File.Exists(Exe)) return;
        using (Process quit = Process.Start(new ProcessStartInfo(Exe, "--quit") { UseShellExecute = false }))
        {
            if (!quit.WaitForExit(90000) || quit.ExitCode != 0)
                throw new InvalidOperationException("QA Bot is still open. Right-click its icon next to the clock, choose \"End QA Bot\", then try again.");
        }
    }

    // A program that has just ended can hold its files for a moment.
    static void Patiently(Action work)
    {
        for (int n = 0; ; n++)
        {
            try { work(); return; }
            catch (Exception err)
            {
                if (n >= 20 || !(err is IOException || err is UnauthorizedAccessException)) throw;
                Thread.Sleep(500);
            }
        }
    }

    static bool Has(string[] args, string name)
    {
        foreach (string arg in args) if (string.Equals(arg, name, StringComparison.OrdinalIgnoreCase)) return true;
        return false;
    }

#if UNINSTALL
    static void Remove()
    {
        EndRunning();
        if (File.Exists(Exe)) Patiently(delegate { Directory.Delete(Folder, true); });
        File.Delete(DesktopLink);
        File.Delete(MenuLink);
        using (RegistryKey run = Registry.CurrentUser.OpenSubKey(RunKey, true)) if (run != null) run.DeleteValue(AppName, false);
        Registry.CurrentUser.DeleteSubKeyTree(UninstallKey, false);
    }

    [STAThread]
    static int Main(string[] args)
    {
        bool silent = Has(args, "/silent");
        Application.EnableVisualStyles();
        string self = Assembly.GetExecutingAssembly().Location;
        if (string.Equals(self, Remover, StringComparison.OrdinalIgnoreCase))
        {
            if (!silent && MessageBox.Show("Remove QA Bot from this computer?\n\nYour projects and results are kept.", AppName,
                                           MessageBoxButtons.YesNo, MessageBoxIcon.Question) != DialogResult.Yes) return 1;
            // A program cannot delete its own folder, so a copy of it does the work.
            string copy = Path.Combine(Path.GetTempPath(), "QA-Bot-Uninstall-" + Guid.NewGuid().ToString("N") + ".exe");
            File.Copy(self, copy);
            Process.Start(new ProcessStartInfo(copy, silent ? "/silent" : "") { UseShellExecute = false, WorkingDirectory = Path.GetTempPath() });
            return 0;
        }
        try { Remove(); }
        catch (Exception err)
        {
            if (!silent) MessageBox.Show("QA Bot could not be removed.\n\n" + err.Message, AppName, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
        if (!silent) MessageBox.Show("QA Bot was removed. Your projects and results are kept.", AppName, MessageBoxButtons.OK, MessageBoxIcon.Information);
        return 0;
    }
#else
    static void Unpack(string target, Action<int> progress)
    {
        string root = Path.GetFullPath(target) + Path.DirectorySeparatorChar;
        using (Stream packed = Assembly.GetExecutingAssembly().GetManifestResourceStream("app.zip"))
        using (ZipArchive zip = new ZipArchive(packed, ZipArchiveMode.Read))
        {
            int done = 0;
            foreach (ZipArchiveEntry entry in zip.Entries)
            {
                string file = Path.GetFullPath(Path.Combine(root, entry.FullName));
                if (!file.StartsWith(root, StringComparison.OrdinalIgnoreCase)) throw new InvalidDataException("The Setup file is damaged.");
                Directory.CreateDirectory(Path.GetDirectoryName(file));
                entry.ExtractToFile(file, true);
                progress(++done * 95 / zip.Entries.Count);
            }
        }
    }

    static void Link(string path)
    {
        Type type = Type.GetTypeFromProgID("WScript.Shell");
        object shell = Activator.CreateInstance(type);
        object link = type.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, shell, new object[] { path });
        foreach (string[] pair in new[] { new[] { "TargetPath", Exe }, new[] { "WorkingDirectory", Folder }, new[] { "Description", "Tests your apps" } })
            link.GetType().InvokeMember(pair[0], BindingFlags.SetProperty, null, link, new object[] { pair[1] });
        link.GetType().InvokeMember("Save", BindingFlags.InvokeMethod, null, link, null);
    }

    static void Install(bool desktop, bool autostart, Action<int> progress)
    {
        EndRunning();
        // The new version is complete before the old one goes, so a full disk never leaves half a program.
        string fresh = Folder + ".new", old = Folder + ".old";
        foreach (string left in new[] { fresh, old }) if (Directory.Exists(left)) Directory.Delete(left, true);
        try
        {
            Unpack(fresh, progress);
            if (Directory.Exists(Folder)) Patiently(delegate { Directory.Move(Folder, old); });
            try { Patiently(delegate { Directory.Move(fresh, Folder); }); }
            catch { if (Directory.Exists(old) && !Directory.Exists(Folder)) Directory.Move(old, Folder); throw; }
        }
        catch { if (Directory.Exists(fresh)) Directory.Delete(fresh, true); throw; }
        try { if (Directory.Exists(old)) Directory.Delete(old, true); }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }

        Link(MenuLink);
        if (desktop) Link(DesktopLink); else File.Delete(DesktopLink);
        using (RegistryKey run = Registry.CurrentUser.CreateSubKey(RunKey))
        {
            if (autostart) run.SetValue(AppName, "\"" + Exe + "\" --hidden"); else run.DeleteValue(AppName, false);
        }
        long size = 0;
        foreach (string file in Directory.GetFiles(Folder, "*", SearchOption.AllDirectories)) size += new FileInfo(file).Length;
        using (RegistryKey key = Registry.CurrentUser.CreateSubKey(UninstallKey))
        {
            key.SetValue("DisplayName", AppName);
            key.SetValue("DisplayVersion", Version);
            key.SetValue("DisplayIcon", Exe);
            key.SetValue("Publisher", AppName);
            key.SetValue("InstallLocation", Folder);
            key.SetValue("UninstallString", "\"" + Remover + "\"");
            key.SetValue("QuietUninstallString", "\"" + Remover + "\" /silent");
            key.SetValue("EstimatedSize", (int)(size / 1024), RegistryValueKind.DWord);
            key.SetValue("NoModify", 1, RegistryValueKind.DWord);
            key.SetValue("NoRepair", 1, RegistryValueKind.DWord);
        }
        progress(100);
    }

    static bool StartsWithWindows()
    {
        using (RegistryKey run = Registry.CurrentUser.OpenSubKey(RunKey)) return run != null && run.GetValue(AppName) != null;
    }

    sealed class Wizard : Form
    {
        readonly Label title = new Label(), text = new Label();
        readonly CheckBox desktop = new CheckBox(), autostart = new CheckBox();
        readonly ProgressBar bar = new ProgressBar();
        readonly Button go = new Button(), close = new Button();
        bool done, working;

        public Wizard(bool update)
        {
            Font = new Font("Segoe UI", 9.75f);
            AutoScaleDimensions = new SizeF(96, 96);
            AutoScaleMode = AutoScaleMode.Dpi;
            Text = AppName + " Setup";
            BackColor = Color.White;
            Icon = Icon.ExtractAssociatedIcon(Assembly.GetExecutingAssembly().Location);
            FormBorderStyle = FormBorderStyle.FixedDialog;
            MaximizeBox = false;
            StartPosition = FormStartPosition.CenterScreen;
            ClientSize = new Size(460, 270);

            title.Font = new Font("Segoe UI Semibold", 16f);
            title.SetBounds(28, 24, 404, 34);
            title.Text = update ? "Update QA Bot" : "Install QA Bot";
            text.SetBounds(30, 64, 400, 62);
            text.Text = (update ? "This puts version " + Version + " in the place of the one you have. " : "Version " + Version + ". No administrator is needed. ")
                + "Your projects and results stay in your user folder.";
            desktop.SetBounds(32, 130, 400, 24);
            desktop.Text = "Put an icon on the &desktop";
            desktop.Checked = !update || File.Exists(DesktopLink);
            autostart.SetBounds(32, 158, 400, 24);
            autostart.Text = "&Start QA Bot with Windows (for the daily runs)";
            autostart.Checked = StartsWithWindows();
            bar.SetBounds(32, 146, 396, 8);
            bar.Visible = false;
            go.SetBounds(238, 218, 98, 32);
            go.Text = update ? "&Update" : "&Install";
            go.Click += delegate { Go(); };
            close.SetBounds(344, 218, 86, 32);
            close.Text = "Cancel";
            close.Click += delegate { Close(); };
            Controls.AddRange(new Control[] { title, text, desktop, autostart, bar, go, close });
            AcceptButton = go;
            CancelButton = close;
            FormClosing += delegate(object sender, FormClosingEventArgs e) { if (working) e.Cancel = true; };
        }

        void Go()
        {
            if (done)
            {
                Process.Start(new ProcessStartInfo(Exe) { WorkingDirectory = Folder });
                Close();
                return;
            }
            bool wantDesktop = desktop.Checked, wantAutostart = autostart.Checked;
            working = true;
            desktop.Visible = autostart.Visible = go.Enabled = close.Enabled = false;
            bar.Value = 0;
            bar.Visible = true;
            title.Text = "Installing…";
            Thread work = new Thread(delegate()
            {
                Exception problem = null;
                try { Install(wantDesktop, wantAutostart, delegate(int part) { BeginInvoke((Action)delegate { bar.Value = part; }); }); }
                catch (Exception err) { problem = err; }
                BeginInvoke((Action)delegate { Finished(problem); });
            });
            work.SetApartmentState(ApartmentState.STA);  // the shortcuts are made by a part of Windows that needs it
            work.IsBackground = true;
            work.Start();
        }

        void Finished(Exception problem)
        {
            working = false;
            bar.Visible = false;
            go.Enabled = close.Enabled = true;
            if (problem != null)
            {
                title.Text = "QA Bot was not installed";
                text.Text = problem.Message;
                desktop.Visible = autostart.Visible = true;
                go.Text = "&Try again";
                return;
            }
            done = true;
            title.Text = "QA Bot is installed";
            text.Text = "You find it in the Start menu" + (desktop.Checked ? " and on the desktop" : "") + ". To remove it, use Settings, Apps.";
            go.Text = "&Open";
            close.Text = "Close";
        }
    }

    [STAThread]
    static int Main(string[] args)
    {
        bool update = File.Exists(Exe);
        if (!Environment.Is64BitOperatingSystem)
        {
            MessageBox.Show("QA Bot needs a 64-bit Windows.", AppName, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
        if (Has(args, "/silent"))
        {
            try { Install(!update || File.Exists(DesktopLink), StartsWithWindows(), delegate { }); return 0; }
            catch (Exception) { return 1; }
        }
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        Application.Run(new Wizard(update));
        return 0;
    }
#endif
}
