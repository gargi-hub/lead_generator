"""
Keeping long work alive: is it still running, and does it come back after a
reboot?

    pid_alive(pid)                      -> is that process still there?
    enable/disable/enabled(task)        -> resume this command at every logon

Restart work automatically after a Windows restart.

A single `.cmd` file in the user's Startup folder, nothing more. Windows runs it
at logon, it re-issues one command, and exits. No admin rights, no scheduled
task, and you can see and delete the file yourself (Win+R -> shell:startup).

What it CANNOT do: run while the PC is off, or before you log in. Windows has
no way to continue work through a shutdown. What it does do is make sure that
the moment you are back, everything unfinished picks up where it stopped.

    autostart.enable("EmailExtractor_Resume", "email_extract_worker.py",
                     ["--resume-unfinished"])
    autostart.enabled("EmailExtractor_Resume")   -> True
    autostart.disable("EmailExtractor_Resume")
"""

from __future__ import annotations

import os
import subprocess
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(_HERE, "logs")


def pid_alive(pid) -> bool:
    """Is that process still running?

    A background job writes its pid into its status file. Checking the pid is
    what turns "the file says running" into "it really is running" — otherwise
    a job killed by a power cut looks busy forever.

    NOTE for Windows: os.kill(pid, 0) must NOT be used. Unlike POSIX, Python
    maps it to TerminateProcess, so the "harmless liveness probe" would KILL
    the job. We ask the OS for the exit code instead.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False

    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION,
                                      False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return True          # process exists but we cannot read its code
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)          # POSIX: signal 0 really is just a probe
        return True
    except (OSError, ProcessLookupError):
        return False


def _pythonw() -> str:
    """pythonw.exe when we have it (no console window flashes at logon)."""
    exe = sys.executable
    pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return pyw if os.path.isfile(pyw) else exe


def startup_dir() -> str:
    return os.path.join(os.environ.get("APPDATA", _HERE), "Microsoft", "Windows",
                        "Start Menu", "Programs", "Startup")


def path_for(task_name: str) -> str:
    """Where this task's logon shortcut lives (whether or not it exists)."""
    return os.path.join(startup_dir(), f"{task_name}.cmd")


def enabled(task_name: str) -> bool:
    return os.path.isfile(path_for(task_name))


def enable(task_name: str, script: str, args=(), ) -> str:
    """Install the logon shortcut for `script`. Returns its path.

    `script` is a file name in this project folder. Output goes to
    logs/<task_name>.log so a silent logon run still leaves a trace.
    """
    path = path_for(task_name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    os.makedirs(LOG_DIR, exist_ok=True)
    target = os.path.join(_HERE, script)
    log_file = os.path.join(LOG_DIR, f"{task_name}.log")
    argline = " ".join(f'"{a}"' if " " in str(a) else str(a) for a in args)
    with open(path, "w", encoding="utf-8") as f:
        f.write("@echo off\r\n"
                f"rem Auto-installed by the Lead Pipeline ({task_name}).\r\n"
                "rem Delete this file to switch it off.\r\n"
                f'cd /d "{_HERE}"\r\n'
                f'"{_pythonw()}" "{target}" {argline} >> "{log_file}" 2>&1\r\n')
    return path


def disable(task_name: str) -> None:
    try:
        os.remove(path_for(task_name))
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Watchdog — a repeating check, not just a logon one
# --------------------------------------------------------------------------- #
# The Startup folder only fires when you LOG IN. A machine that sleeps over the
# weekend and wakes up never logs in again, so nothing there ever runs — the
# work just sits stopped until someone notices.
#
# A scheduled task fixes that: every N minutes it runs the same resume command,
# which does nothing at all when the work is already running. Belt and braces
# with the logon shortcut, and it costs a fraction of a second per check.

def watchdog_exists(task_name: str) -> bool:
    try:
        r = subprocess.run(["schtasks", "/query", "/tn", task_name],
                           capture_output=True, text=True)
        return r.returncode == 0
    except Exception:
        return False


def watchdog_install(task_name: str, script: str, args=(), minutes: int = 15):
    """Run `script args` every `minutes`, for this user. No admin needed.

    Raises RuntimeError with schtasks' own message if Windows refuses.
    """
    target = os.path.join(_HERE, script)
    log_file = os.path.join(LOG_DIR, f"{task_name}.log")
    os.makedirs(LOG_DIR, exist_ok=True)
    argline = " ".join(f'"{a}"' if " " in str(a) else str(a) for a in args)
    # cmd /c … so the output can be redirected into the log.
    action = (f'cmd /c cd /d "{_HERE}" && "{_pythonw()}" "{target}" '
              f'{argline} >> "{log_file}" 2>&1')
    r = subprocess.run(["schtasks", "/create", "/tn", task_name, "/tr", action,
                        "/sc", "minute", "/mo", str(int(minutes)), "/f"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or "schtasks failed").strip())
    return task_name


def watchdog_remove(task_name: str) -> None:
    try:
        subprocess.run(["schtasks", "/delete", "/tn", task_name, "/f"],
                       capture_output=True, text=True)
    except Exception:
        pass
