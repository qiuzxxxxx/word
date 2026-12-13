using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Windows.Forms;

internal static class SetupLauncher
{
    [STAThread]
    private static int Main(string[] args)
    {
        string workDirectory = null;
        try
        {
            workDirectory = CreateWorkDirectory();
            string setupPath = Path.Combine(workDirectory, "setup.exe");
            using (Stream payload = Assembly.GetExecutingAssembly().GetManifestResourceStream("Lexizx.Setup"))
            using (FileStream output = new FileStream(setupPath, FileMode.CreateNew, FileAccess.Write))
            {
                payload.CopyTo(output);
            }

            var setup = new ProcessStartInfo(setupPath);
            setup.Arguments = string.Join(" ", Array.ConvertAll(args, QuoteArgument));
            setup.WorkingDirectory = AppDomain.CurrentDomain.BaseDirectory;
            setup.UseShellExecute = false;
            setup.EnvironmentVariables["TEMP"] = workDirectory;
            setup.EnvironmentVariables["TMP"] = workDirectory;
            using (Process process = Process.Start(setup))
            {
                process.WaitForExit();
                return process.ExitCode;
            }
        }
        catch (Exception error)
        {
            MessageBox.Show("无法启动安装程序。请检查安装包所在目录的写入权限。\n" + error.Message,
                "驻留集安装程序", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
        finally
        {
            if (workDirectory != null)
            {
                try { Directory.Delete(workDirectory, true); }
                catch (IOException) { }
                catch (UnauthorizedAccessException) { }
            }
        }
    }

    private static string CreateWorkDirectory()
    {
        var security = new DirectorySecurity();
        security.SetAccessRuleProtection(true, false);
        var inheritance = InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit;
        using (WindowsIdentity identity = WindowsIdentity.GetCurrent())
        {
            security.AddAccessRule(new FileSystemAccessRule(identity.User, FileSystemRights.FullControl,
                inheritance, PropagationFlags.None, AccessControlType.Allow));
        }
        security.AddAccessRule(new FileSystemAccessRule(new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null),
            FileSystemRights.FullControl, inheritance, PropagationFlags.None, AccessControlType.Allow));

        string name = ".lexizx-setup-" + Guid.NewGuid().ToString("N");
        string directory = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, name);
        try { return Directory.CreateDirectory(directory, security).FullName; }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }

        string localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        return Directory.CreateDirectory(Path.Combine(localAppData, name), security).FullName;
    }

    private static string QuoteArgument(string argument)
    {
        var result = new StringBuilder().Append('"');
        int backslashes = 0;
        foreach (char character in argument)
        {
            if (character == '\\')
            {
                backslashes++;
                continue;
            }
            if (character == '"')
                result.Append('\\', backslashes * 2 + 1);
            else
                result.Append('\\', backslashes);
            result.Append(character);
            backslashes = 0;
        }
        return result.Append('\\', backslashes * 2).Append('"').ToString();
    }
}
