"""Start and stop WITNESS with the game.

Looks for the game's program name in Windows' list of running programs, the
list Task Manager shows. It never opens the game's process, so there is no
handle on it and nothing of it is read.

Off by default. `auto_start` turns it on, `auto_start_ask` shows a card
to click instead of starting by itself, `open_with_windows` opens WITNESS
minimized when you sign in (it has to be open to notice the game).
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_EXE = "Marathon.exe"
POLL_SECONDS = 5.0
STOP_MINUTES = 5.0           # a crash or a restart must not end the session
BACKGROUND_FLAG = "--background"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "WITNESS"


# --- which programs are running ----------------------------------------------
def _snapshot_names():
    """Lower-case names of every running program (Toolhelp snapshot)."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260)]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k.Process32FirstW.argtypes = k.Process32NextW.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(Entry)]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k.CreateToolhelp32Snapshot(0x2, 0)            # TH32CS_SNAPPROCESS
    if snap in (None, wintypes.HANDLE(-1).value):
        raise OSError("no process snapshot")
    names = set()
    try:
        e = Entry()
        e.dwSize = ctypes.sizeof(Entry)
        ok = k.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            names.add(e.szExeFile.lower())
            ok = k.Process32NextW(snap, ctypes.byref(e))
    finally:
        k.CloseHandle(snap)
    if not names:
        raise OSError("empty process snapshot")
    return names


def game_running(exe):
    """True / False, or None when Windows wouldn't say (never a 'closed')."""
    if sys.platform != "win32" or not exe:
        return None
    try:
        return exe.lower() in _snapshot_names()
    except Exception:
        return None


def game_exe(cfg) -> str:
    """The program to watch for. A taught game has none until game_exe is set."""
    exe = str(cfg.get("game_exe") or "").strip()
    if exe:
        return os.path.basename(exe.replace("\\", "/"))
    game = str(cfg.get("game") or "marathon").strip().lower()
    return DEFAULT_EXE if game == "marathon" else ""


# --- when to start and stop --------------------------------------------------
class Decider:
    """Pure decision: step() returns 'start', 'ask', 'stop' or ''.

    One start per game launch, so STOP pressed mid-game stays stopped. Only a
    session this started is stopped when the game closes."""

    def __init__(self):
        self.handled = False         # this launch of the game was dealt with
        self.ours = False            # the live session was started here
        self._began = False          # ...and has been seen running
        self._gone_at = None

    def step(self, now, up, running, busy, mode, stop_after):
        if self.ours:
            if running:
                self._began = True
            elif self._began:
                self.ours = False               # STOP was pressed, or it crashed
        if up is None:
            return ""
        if up:
            self._gone_at = None
            if self.handled or mode == "off":
                return ""
            if running:
                self.handled = True             # started by hand: leave it be
                return ""
            if busy:
                return ""                       # last recap still building
            self.handled = True
            if mode == "auto":
                self.claim()
                return "start"
            return "ask"
        if self._gone_at is None:
            self._gone_at = now
        if self.ours:                           # still starting: wait for it
            if running and now - self._gone_at >= stop_after:
                self.ours = self.handled = False
                return "stop"
            return ""
        if now - self._gone_at >= POLL_SECONDS:
            self.handled = False                # ready for the next launch
        return ""

    def claim(self):
        self.ours, self._began = True, False


def start_mode(cfg) -> str:
    if not cfg.get("auto_start", False):
        return "off"
    return "ask" if cfg.get("auto_start_ask", False) else "auto"


class Watcher:
    """The thread in the WITNESS window that ties it together. `sess` has
    start()/stop()/thread, `state` is the dashboard's LiveState."""

    def __init__(self, cfg, sess, state, status, ask):
        self.cfg, self.sess, self.state = cfg, sess, state
        self.status, self.ask = status, ask
        self.decider = Decider()
        self._told = True            # the outcome of the last start was shown
        self._stopping = False
        self._login = None

    def run_forever(self):
        while True:
            try:
                self.poll(time.monotonic())
            except Exception as e:
                print(f"  [auto-start] {type(e).__name__}: {e}", file=sys.stderr)
            time.sleep(POLL_SECONDS)

    def start(self):
        threading.Thread(target=self.run_forever, name="game-watch",
                         daemon=True).start()

    def poll(self, now):
        self._sync_login()
        running = bool(getattr(self.state, "running", False))
        th = getattr(self.sess, "thread", None)
        busy = not running and bool(th and th.is_alive())
        self._report(running, busy)
        mode = start_mode(self.cfg)
        if mode == "off" and not self.decider.ours:
            self.decider = Decider()             # switched on mid-game: starts
            return
        minutes = self.cfg.get("auto_stop_minutes", STOP_MINUTES)
        act = self.decider.step(now, game_running(game_exe(self.cfg)), running,
                                busy, mode, max(0.0, float(minutes)) * 60)
        if act == "start":
            self._start()
        elif act == "ask":
            threading.Thread(target=self._ask, daemon=True).start()
        elif act == "stop":
            self.sess.stop()
            self.status("WITNESS stopped|Marathon was closed", "off")

    def _start(self):
        self._told = False
        self.sess.start()

    def _ask(self):
        if self.ask() and not getattr(self.state, "running", False):
            self.decider.claim()
            self._start()

    def _report(self, running, busy):
        """Say once how our own start went: a START that failed while you were
        loading into a match is exactly what must not go unnoticed."""
        if self._told:
            return
        if running:
            self._told = True
            self.status("WITNESS is on|Watching for kills", "ok")
        elif not busy:
            self._told = True
            self.decider.ours = False
            self.status("WITNESS is off|It couldn't start. Open it to see why", "warn")

    def _sync_login(self):
        want = bool(self.cfg.get("open_with_windows", False))
        if want != self._login:
            set_open_with_windows(want)
            self._login = want


# --- opening with Windows ----------------------------------------------------
def login_command() -> str:
    exe = sys.executable
    pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.exists(pyw):
        exe = pyw
    return subprocess.list2cmdline([exe, os.path.join(BASE, "gui.py"), BACKGROUND_FLAG])


def set_open_with_windows(on: bool) -> bool:
    """Add or remove WITNESS in the signed-in user's startup list (the one Task
    Manager > Startup apps shows). No admin rights needed."""
    if sys.platform != "win32":
        return False
    try:
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                winreg.KEY_READ | winreg.KEY_WRITE) as key:
            try:
                have = winreg.QueryValueEx(key, RUN_NAME)[0]
            except FileNotFoundError:
                have = None
            if on and have != login_command():
                winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, login_command())
            elif not on and have is not None and "gui.py" in str(have):
                winreg.DeleteValue(key, RUN_NAME)
        return True
    except OSError as e:
        print(f"  [auto-start] could not change the startup list: {e}", file=sys.stderr)
        return False
