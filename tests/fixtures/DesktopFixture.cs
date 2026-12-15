using System;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Windows.Forms;

// The native smoke test owns this window; it never interacts with user apps.
class DesktopFixture : Form
{
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr CreateWindowEx(
        int style, string cls, string text, int flags, int x, int y, int w, int h,
        IntPtr parent, IntPtr id, IntPtr instance, IntPtr param);
    private Label status;
    protected override bool ShowWithoutActivation { get { return true; } }

    protected override void OnShown(EventArgs e)
    {
        base.OnShown(e);
        CreateWindowEx(0, "Button", "Native fixture", 0x50000000, 190, 65, 140, 30,
                       Handle, new IntPtr(91), IntPtr.Zero, IntPtr.Zero);
    }

    protected override void WndProc(ref Message message)
    {
        if (message.Msg == 0x0111 && (message.WParam.ToInt64() & 0xffff) == 91 && status != null)
            status.Text = "Native saved";
        base.WndProc(ref message);
    }

    [STAThread]
    static void Main()
    {
        Application.EnableVisualStyles();
        var window = new DesktopFixture {
            Text = "Polyme desktop fixture",
            ClientSize = new Size(380, 260),
            StartPosition = FormStartPosition.Manual,
            Location = new Point(30, 30),
            ShowInTaskbar = false,
            BackColor = Color.Coral
        };
        var edit = new TextBox { Name = "Editor", AccessibleName = "Fixture text",
                                 Left = 35, Top = 20, Width = 250, Text = "before" };
        var button = new Button { Name = "Save", Text = "Save fixture", Left = 35, Top = 65, Width = 140 };
        var status = new Label { Left = 35, Top = 105, Width = 300, Text = "Ready" };
        window.status = status;
        var marker = new Panel { Left = 0, Top = 170, Width = 380, Height = 90, BackColor = Color.RoyalBlue };
        button.Click += delegate { status.Text = "Saved " + edit.Text; };
        var check = new CheckBox { AccessibleName = "Fixture switch", Text = "Preview",
                                   Left = 35, Top = 133, Width = 95, Checked = false };
        var slider = new TrackBar { AccessibleName = "Fixture range", Left = 145, Top = 123,
                                    Width = 150, Minimum = 0, Maximum = 100, Value = 30 };
        window.Controls.AddRange(new Control[]{edit, button, status, marker, check, slider});
        Application.Run(window);
    }
}
