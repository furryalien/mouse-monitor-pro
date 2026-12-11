"""Exercise the user launcher without starting the GUI or capturing input."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


POWERSHELL = shutil.which("powershell.exe")
LAUNCHER = Path(__file__).resolve().parents[1] / "run_as_user.ps1"


class IsolatedStartupTests(unittest.TestCase):
    def test_console_and_windowless_startup_load_only_the_application_etw_helper(self):
        app = LAUNCHER.with_name("mouse_info_app.py")
        with tempfile.TemporaryDirectory(prefix="mouse isolated startup ") as directory:
            root = Path(directory)
            for name in ("etw_capture.py", "tkinter.py"):
                (root / name).write_text("raise RuntimeError('Untrusted module was imported')\n")
            output = root / "startup.json"
            code = (
                "import json, pathlib, runpy, sys; "
                "app = runpy.run_path(sys.argv[1], run_name='startup_test'); "
                "recorder = app['LightEtwRecorder'](); "
                "pathlib.Path(sys.argv[2]).write_text(json.dumps({"
                "'isolated': sys.flags.isolated, 'status': recorder.status, "
                "'handle': recorder.handle.value, "
                "'helper': app['_etw_module'].__file__}))"
            )
            for name in ("python.exe", "pythonw.exe"):
                with self.subTest(interpreter=name):
                    output.unlink(missing_ok=True)
                    result = subprocess.run(
                        [str(Path(sys.executable).with_name(name)), "-I", "-c", code,
                         str(app), str(output)],
                        cwd=root, env=dict(os.environ, PYTHONPATH=str(root)),
                        capture_output=True, timeout=60)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(output.read_text()), {
                        "isolated": 1, "status": "not_started", "handle": 0,
                        "helper": str(app.with_name("etw_capture.py")),
                    })


@unittest.skipUnless(POWERSHELL, "Windows PowerShell is required")
class UserLauncherTests(unittest.TestCase):
    def run_launcher(self, *, missing=None, desktop=True, stale=False):
        with tempfile.TemporaryDirectory(prefix="mouse launcher ") as directory:
            root = Path(directory)
            launcher = root / LAUNCHER.name
            shutil.copyfile(LAUNCHER, launcher)
            python = root / ".venv" / "Scripts" / "pythonw.exe"
            python.parent.mkdir(parents=True)
            if missing != "python":
                python.touch()
                (python.parent / 'python.exe').touch()
            requirements = root / 'requirements.txt'
            requirements.write_text('# test requirements\n')
            if missing != "stamp":
                (root / '.venv' / 'mouse-monitor-requirements.sha256').write_text(
                    'outdated' if stale else hashlib.sha256(requirements.read_bytes()).hexdigest())
            if missing != "app":
                (root / "mouse_info_app.py").touch()
            harness = r'''
$ErrorActionPreference = 'Stop'
function Get-FileHash { throw 'Launcher must not depend on utility module discovery' }
$application = [pscustomobject]@{}
$application | Add-Member ScriptMethod ShellExecute {
    ConvertTo-Json -Compress -InputObject @($args)
}
$global:desktop = [pscustomobject]@{
    Document = [pscustomobject]@{ Application = $application }
}
if ($env:TEST_DESKTOP -eq 'missing') { $global:desktop = $null }
$windows = [pscustomobject]@{}
$windows | Add-Member ScriptMethod FindWindowSW { $global:desktop }
$global:shell = [pscustomobject]@{ DesktopWindows = $windows }
$global:shell | Add-Member ScriptMethod Windows { $this.DesktopWindows }
function New-Object {
    param([string]$ComObject)
    if ($ComObject -ne 'Shell.Application') { throw 'Unexpected COM object' }
    $global:shell
}
& $env:TEST_LAUNCHER
'''
            env = dict(os.environ, TEST_LAUNCHER=str(launcher),
                       TEST_DESKTOP="present" if desktop else "missing")
            env.pop("PSMODULEPATH", None)
            result = subprocess.run(
                [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", harness],
                cwd=LAUNCHER.parent, env=env, capture_output=True, text=True,
                timeout=20,
            )
            return result, root, python

    def test_launches_isolated_python_through_desktop_with_quoted_path(self):
        result, root, python = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [
            str(python), f'-I "{root / "mouse_info_app.py"}"', str(root), "open", 1,
        ])

    def test_missing_app_fails_without_launching(self):
        result, _, _ = self.run_launcher(missing="app")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Application not found", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_missing_environment_or_changed_requirements_starts_unelevated_setup(self):
        for options in [{"missing": "python"}, {"missing": "stamp"}, {"stale": True}]:
            with self.subTest(options=options):
                result, root, _ = self.run_launcher(**options)
                self.assertEqual(result.returncode, 0, result.stderr)
                invocation = json.loads(result.stdout[result.stdout.index('['):])
                self.assertEqual(Path(invocation[0]), Path(POWERSHELL))
                self.assertEqual(invocation[1],
                                 f'-NoProfile -File "{root / LAUNCHER.name}" '
                                 '-PrepareEnvironment')
                self.assertEqual(invocation[2:], [str(root), 'open', 1])

    def test_missing_desktop_fails_without_elevated_fallback(self):
        result, _, _ = self.run_launcher(desktop=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("desktop shell is unavailable", result.stderr)
        self.assertEqual(result.stdout, "")


@unittest.skipUnless(POWERSHELL, "Windows PowerShell is required")
class AutostartInstallerTests(unittest.TestCase):
    def test_installs_and_updates_current_user_shortcut(self):
        with tempfile.TemporaryDirectory(prefix="mouse autostart ") as directory:
            root = Path(directory)
            installer = root / "enable_autostart.ps1"
            shutil.copyfile(LAUNCHER.parent / installer.name, installer)
            (root / LAUNCHER.name).touch()
            startup = root / "Startup"
            harness = r'''
$ErrorActionPreference = 'Stop'
$folders = [pscustomobject]@{}
$folders | Add-Member ScriptMethod Item {
    param($name)
    if ($name -ne 'Startup') { throw 'Unexpected special folder' }
    $env:TEST_STARTUP
}
$global:shortcutShell = New-Object -ComObject WScript.Shell
$global:shell = [pscustomobject]@{ SpecialFolders = $folders }
$global:shell | Add-Member ScriptMethod CreateShortcut {
    param($path)
    $global:shortcutShell.CreateShortcut($path)
}
function New-Object {
    param([string]$ComObject)
    if ($ComObject -ne 'WScript.Shell') { throw 'Unexpected COM object' }
    $global:shell
}
& $env:TEST_INSTALLER | Out-Null
& $env:TEST_INSTALLER | Out-Null
$shortcut = $global:shortcutShell.CreateShortcut(
    (Join-Path $env:TEST_STARTUP 'Mouse Monitor Pro.lnk'))
[pscustomobject]@{
    TargetPath = $shortcut.TargetPath
    Arguments = $shortcut.Arguments
    WorkingDirectory = $shortcut.WorkingDirectory
} | ConvertTo-Json
'''
            result = subprocess.run(
                [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", harness],
                env=dict(os.environ, TEST_INSTALLER=str(installer),
                         TEST_STARTUP=str(startup)),
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            links = list(startup.iterdir())
            self.assertEqual([link.name for link in links], ["Mouse Monitor Pro.lnk"])
            shortcut = json.loads(result.stdout)
            self.assertEqual(Path(shortcut["TargetPath"]),
                Path(os.environ["SystemRoot"]) / "System32" /
                "WindowsPowerShell" / "v1.0" / "powershell.exe")
            self.assertEqual(shortcut["Arguments"],
                             '-NoProfile -NonInteractive -WindowStyle Hidden '
                             f'-File "{root / LAUNCHER.name}"')
            self.assertEqual(shortcut["WorkingDirectory"], str(root))
