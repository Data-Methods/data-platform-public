"""Windows job objects: a component's whole process tree, stopped together.

Every process a process in a job starts joins its job, so ending the job ends them all, even
those whose parent has ended, as `uv run` can at a second Ctrl-C, which `taskkill /T` then can't
find.
"""

from __future__ import annotations

import sys

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CloseHandle.restype = wintypes.BOOL
    # The rights a process's handle needs to put it in a job.
    _ASSIGN = 0x0100 | 0x0001  # PROCESS_SET_QUOTA | PROCESS_TERMINATE

    def contain(pid: int) -> int | None:
        """Put the process in a job of its own; the job, or None when it can't be."""
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        process = _kernel32.OpenProcess(_ASSIGN, False, pid)
        assigned = bool(process) and _kernel32.AssignProcessToJobObject(job, process)
        if process:
            _kernel32.CloseHandle(process)
        if not assigned:
            _kernel32.CloseHandle(job)
            return None
        return int(job)

    def end(job: int) -> None:
        """End every process in the job."""
        _kernel32.TerminateJobObject(job, 1)

    def close(job: int) -> None:
        """Let go of the job, leaving its processes as they are."""
        _kernel32.CloseHandle(job)
