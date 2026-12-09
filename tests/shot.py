"""Capture only the test app's window, never the desktop or a different instance."""
import argparse
import ctypes
from contextlib import ExitStack, contextmanager
from pathlib import Path
import subprocess
import struct
import sys
import time

from PIL import Image
import pywintypes
import win32api
import win32con
import win32event
import win32gui
import win32job
import win32process


@contextmanager
def launch(target, cwd):
    # A PyInstaller one-file EXE creates the UI in a child process. A private
    # job proves ownership for both the parent and child without relying on names.
    job = win32job.CreateJobObject(None, "")
    try:
        cls = win32job.JobObjectExtendedLimitInformation
        limits = win32job.QueryInformationJobObject(job, cls)
        limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, cls, limits)
        args = [str(target)] if target.suffix.lower() == ".exe" else [sys.executable, "-I", str(target)]
        proc, thread, _, _ = win32process.CreateProcess(
            args[0], subprocess.list2cmdline(args), None, None, False,
            win32con.CREATE_SUSPENDED, None, str(cwd), win32process.STARTUPINFO())
        try:
            try:
                win32job.AssignProcessToJobObject(job, proc)
            except pywintypes.error:
                win32api.TerminateProcess(proc, 1)  # Only our still-suspended process.
                raise
            win32process.ResumeThread(thread)
            yield job
        finally:
            thread.Close()
            job.Close()
            if win32event.WaitForSingleObject(proc, 5000) == win32event.WAIT_TIMEOUT:
                proc.Close()
                raise TimeoutError("Test process did not exit after closing its job")
            proc.Close()
    finally:
        if int(job):
            job.Close()


def owns_window(job, hwnd):
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        process = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        try:
            return win32job.IsProcessInJob(process, job)
        finally:
            process.Close()
    except pywintypes.error:
        return False


def find_window(job):
    found = []

    def visit(hwnd, _):
        if (win32gui.IsWindowVisible(hwnd) and owns_window(job, hwnd)
                and win32gui.GetWindowText(hwnd).startswith("Mouse Monitor Pro")):
            found.append(hwnd)
    win32gui.EnumWindows(visit, None)
    return found[0] if found else None


def capture(job, hwnd, out):
    if not owns_window(job, hwnd):
        raise RuntimeError("Test window is no longer owned by this run")
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    w, h = r - l, b - t
    if w <= 0 or h <= 0 or w * h > 32_000_000:
        raise ValueError("Test window has invalid or excessive dimensions")
    with ExitStack() as cleanup:
        src = win32gui.GetWindowDC(hwnd)
        cleanup.callback(win32gui.ReleaseDC, hwnd, src)
        dst = win32gui.CreateCompatibleDC(src)
        cleanup.callback(win32gui.DeleteDC, dst)
        bmp = win32gui.CreateCompatibleBitmap(src, w, h)
        cleanup.callback(win32gui.DeleteObject, bmp)
        prev = win32gui.SelectObject(dst, bmp)
        try:
            print_window = ctypes.windll.user32.PrintWindow
            print_window.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
            if not owns_window(job, hwnd) or not print_window(hwnd, dst, 2):
                raise RuntimeError("Test window could not be captured")
        finally:
            win32gui.SelectObject(dst, prev)
        # A top-down, 32-bit DIB makes the result independent of display depth.
        header = ctypes.create_string_buffer(struct.pack("<IiiHH24x", 40, w, -h, 1, 32))
        pixels = ctypes.create_string_buffer(4 * w * h)
        read = ctypes.windll.gdi32.GetDIBits
        read.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
                         ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
        if read(int(src), int(bmp), 0, h, pixels, header, 0) != h:
            raise RuntimeError("Could not read the test window bitmap")
        image = Image.frombytes("RGB", (w, h), pixels.raw, "raw", "BGRX")
        with out.open("xb") as handle:
            image.save(handle, format="PNG")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path)
    parser.add_argument("out", type=Path, help="New PNG file; never overwritten")
    parser.add_argument("cwd", type=Path, nargs="?")
    args = parser.parse_args()
    target = args.target.resolve(strict=True)
    if args.out.exists():
        parser.error("Output file already exists")
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    with launch(target, args.cwd or target.parent) as job:
        deadline = time.monotonic() + 40
        while not (hwnd := find_window(job)):
            if time.monotonic() >= deadline:
                raise TimeoutError("No window belonging to the test process appeared")
            time.sleep(0.1)
        time.sleep(2.5)
        capture(job, hwnd, args.out)
        if owns_window(job, hwnd):
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            deadline = time.monotonic() + 15
            while owns_window(job, hwnd) and time.monotonic() < deadline:
                time.sleep(0.1)


if __name__ == "__main__":
    main()
