import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import psutil

from tools import verify_frozen_startup


REPO_ROOT = Path(__file__).resolve().parents[2]


class BuildDeployContractTest(unittest.TestCase):
    def test_build_creates_candidate_before_transactional_deploy(self):
        script = (REPO_ROOT / "build.bat").read_text(encoding="utf-8")
        self.assertNotIn("WINDOWS_SUPPORTER_SKIP_POST_BUILD_RUN", script)
        self.assertNotIn('taskkill /f /t /im "%EXE_NAME%"', script)
        self.assertIn('tools\\deploy_runtime.py', script)
        self.assertIn('WINDOWS_SUPPORTER_BUILD_ARTIFACT_ONLY', script)
        deploy_line = next(
            line for line in script.splitlines() if 'tools\\deploy_runtime.py' in line
        )
        self.assertNotIn("2>&1", deploy_line)
        self.assertIn('1> "%DEPLOY_RECEIPT%"', deploy_line)
        self.assertIn('2> "%DEPLOY_DIAGNOSTIC%"', deploy_line)
        self.assertIn("WINDOWS_SUPPORTER_DEPLOY_RECEIPT=", script)
        self.assertLess(
            script.index('dist\\%EXE_NAME%" --google-calendar-resource-smoke'),
            script.index('tools\\deploy_runtime.py'),
        )

    def test_build_stages_tcltk_runtime_and_validates_frozen_init(self):
        script = (REPO_ROOT / "build.bat").read_text(encoding="utf-8")
        # Tcl/Tk script libraries must be staged as real _tcl_data/_tk_data
        # directories before PyInstaller runs, and must be shipped via
        # --add-data so the stock _tkinter run-time hook can export
        # TCL_LIBRARY/TK_LIBRARY inside the frozen process.
        self.assertIn("tools\\stage_tcltk_runtime.py", script)
        self.assertLess(
            script.index("tools\\stage_tcltk_runtime.py"),
            script.index("python -m PyInstaller"),
        )
        self.assertIn('tcltk\\_tcl_data;_tcl_data', script)
        self.assertIn('tcltk\\_tk_data;_tk_data', script)
        # Onefile extraction uses a per-user root expanded by the bootloader at
        # run time. A system temp parent such as C:\\Windows\\Temp can be
        # non-enumerable for an elevated launch, and an executable-relative
        # "." fails in a non-writable working folder (hotfix v0.31.5). The
        # doubled percent signs keep the build account's path out of the exe.
        self.assertIn(
            '--runtime-tmpdir "%%LOCALAPPDATA%%\\windows-supporter\\runtime"',
            script,
        )
        self.assertNotIn('--runtime-tmpdir "."', script)
        self.assertIn('set "TEMP=%SystemRoot%\\Temp"', script)
        self.assertIn('set "TMP=%SystemRoot%\\Temp"', script)
        # The staged entry points must be verified inside the built archive so
        # a missing Tcl/Tk script library fails the build.
        self.assertIn('--entry "_tcl_data\\init.tcl"', script)
        self.assertIn('--entry "_tk_data\\tk.tcl"', script)
        # The frozen candidate must prove Tcl_Init/Tk_Init actually work before
        # the transactional deploy step is reached.
        self.assertLess(
            script.index('dist\\%EXE_NAME%" --tcl-runtime-smoke'),
            script.index('tools\\deploy_runtime.py'),
        )

    def test_build_checks_private_comtypes_cache_before_deploy(self):
        script = (REPO_ROOT / "build.bat").read_text(encoding="utf-8")
        self.assertIn(
            r'--add-data "%CURRENT_DIR%tools\frozen\comtypes\gen\__init__.py;comtypes\gen"',
            script,
        )
        self.assertIn(r'--entry "comtypes\gen\__init__.py"', script)
        smoke = script.index(r'dist\%EXE_NAME%" --comtypes-runtime-smoke')
        self.assertLess(smoke, script.index(r'dist\%EXE_NAME%" --google-calendar-resource-smoke'))
        self.assertLess(smoke, script.index(r'set "TEMP=%SystemRoot%\Temp"'))

    def test_comtypes_check_blocks_only_the_child_cache_fallback(self):
        def inspect_child(command, timeout, env):
            self.assertEqual(command[1], "--comtypes-runtime-smoke")
            self.assertEqual(timeout, 60.0)
            self.assertNotEqual(env["TEMP"], os.environ.get("TEMP"))
            self.assertEqual(env["TEMP"], env["TMP"])
            self.assertEqual(env["TEMP"], env["TMPDIR"])
            self.assertTrue((Path(env["TEMP"]) / "comtypes_cache").is_file())
            return 0

        with patch.object(verify_frozen_startup, "_run", side_effect=inspect_child):
            result = verify_frozen_startup.verify(Path("app.exe"), "--comtypes-runtime-smoke")
            self.assertEqual(result, 0)

    def test_other_startup_checks_keep_the_callers_environment(self):
        for mode in ("--google-calendar-resource-smoke", "--tcl-runtime-smoke"):
            with patch.object(verify_frozen_startup, "_run", return_value=0) as run:
                executable = Path(sys.executable)
                self.assertEqual(verify_frozen_startup.verify(executable, mode), 0)
                run.assert_called_once_with([str(executable.resolve()), mode], 60.0)

    def test_frozen_startup_checks_are_bounded_and_require_zero_exit(self):
        script = (REPO_ROOT / "build.bat").read_text(encoding="utf-8")
        for mode in verify_frozen_startup.SMOKE_MODES:
            command = rf'-m tools.verify_frozen_startup "dist\%EXE_NAME%" {mode}'
            self.assertIn(command, script)
            self.assertLess(script.index('set "ERRORLEVEL="'), script.index(command))
            self.assertLess(script.index(command), script.index(r"tools\deploy_runtime.py"))
        with patch.object(verify_frozen_startup.sys, "stderr"):
            for code in (0, 1, 0xC0000005):
                with self.subTest(code=code):
                    program = f"import ctypes; ctypes.windll.kernel32.ExitProcess(ctypes.c_uint({code}))"
                    result = verify_frozen_startup._run([sys.executable, "-c", program], 10)
                    self.assertEqual(result, 0 if code == 0 else 1)

    def test_frozen_startup_timeout_stops_only_the_launched_tree(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(verify_frozen_startup.sys, "stderr"),
        ):
            child_pid = Path(temp) / "child.pid"
            # The launcher exits immediately, leaving a child like a stuck GUI.
            program = (
                "import subprocess, sys; from pathlib import Path; "
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(15)']); "
                "Path(sys.argv[1]).write_text(str(child.pid))"
            )
            result = verify_frozen_startup._run([sys.executable, "-c", program, str(child_pid)], 3)
            self.assertEqual(result, 1)
            pid = int(child_pid.read_text())
            try:
                psutil.Process(pid).wait(timeout=3)
            except psutil.NoSuchProcess:
                pass
            self.assertFalse(psutil.pid_exists(pid))

    def test_runtime_deploy_cli_is_checked_in(self):
        self.assertTrue((REPO_ROOT / "tools" / "deploy_runtime.py").is_file())
        self.assertTrue((REPO_ROOT / "tools" / "stage_tcltk_runtime.py").is_file())


if __name__ == "__main__":
    unittest.main()
