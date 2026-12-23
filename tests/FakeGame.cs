// Stand-in for RetroBat's emulatorLauncher.exe: starts itself again as a child "emulator" window.
using System; using System.Diagnostics; using System.Drawing; using System.Windows.Forms;
class FakeGame {
    [STAThread] static void Main(string[] a) {
        if (a.Length > 0 && a[0] == "child") {
            var f = new Form { Text = "Fake game", WindowState = FormWindowState.Maximized, BackColor = Color.SteelBlue };
            Application.Run(f); return;
        }
        var p = Process.Start(new ProcessStartInfo(Application.ExecutablePath, "child") { UseShellExecute = false });
        p.WaitForExit();
    }
}
