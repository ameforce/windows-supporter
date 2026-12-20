"""Run a bundled startup check with a deadline even if an import opens a dialog."""

from contextlib import closing
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import win32event
import win32process

from src.apps.codex_usage_process_boundary import WindowsJobBoundary


SMOKE_MODES = (
    "--comtypes-runtime-smoke",
    "--google-calendar-resource-smoke",
    "--tcl-runtime-smoke",
)


def _run(command: list[str], timeout: float, env: dict[str, str] | None = None) -> int:
    # The onefile bootloader creates a second process. Contain it before any
    # code runs, including an import that might display an error dialog.
    with closing(WindowsJobBoundary()) as job:
        process, thread, pid, _ = win32process.CreateProcess(
            command[0],
            subprocess.list2cmdline(command),
            None, None, False,
            win32process.CREATE_SUSPENDED | subprocess.CREATE_NO_WINDOW,
            env, None, win32process.STARTUPINFO(),
        )
        try:
            try:
                job.assign_process(process)
            except BaseException:
                # The suspended process is not owned by the job yet.
                win32process.TerminateProcess(process, 1)
                win32event.WaitForSingleObject(process, 5000)
                raise
            win32process.ResumeThread(thread)
            timed_out = not job.wait_empty(timeout)
            if timed_out:
                print(f"Startup check timed out after {timeout}s (PID {pid})", file=sys.stderr)
                job.terminate()
                if not job.wait_empty(5):
                    raise RuntimeError("Startup check failed to stop")
            # Job accounting can reach zero while Windows is still closing the process.
            if win32event.WaitForSingleObject(process, 5000) != win32event.WAIT_OBJECT_0:
                raise RuntimeError("Startup process did not exit")
            if timed_out:
                return 1
            code = win32process.GetExitCodeProcess(process)
            if code != 0:
                print(f"Startup check exited with code {code}", file=sys.stderr)
                return 1
            return 0
        finally:
            thread.Close()
            process.Close()


def verify(executable: Path, mode: str, timeout: float = 60.0) -> int:
    if mode not in SMOKE_MODES:
        raise ValueError(f"Unknown startup check: {mode}")
    command = [str(executable.resolve()), mode]
    if mode != "--comtypes-runtime-smoke":
        return _run(command, timeout)
    # Force a fallback to fail without creating a shared cache on the build PC.
    with tempfile.TemporaryDirectory(prefix="comtypes-smoke-") as temp:
        (Path(temp) / "comtypes_cache").touch()
        env = dict(os.environ, TMPDIR=temp, TEMP=temp, TMP=temp)
        return _run(command, timeout, env)


if __name__ == "__main__":
    raise SystemExit(verify(Path(sys.argv[1]), sys.argv[2]))
