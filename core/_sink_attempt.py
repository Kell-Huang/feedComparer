"""Stage one CSV through Polars' streaming engine under a commit limit.

Run as a script by ``FileReader._stage_csv_sink`` for inputs large enough that
a rejected attempt is expensive. The limit is a Windows Job Object commit cap
applied to this process only, so an attempt that needs more memory dies here
instead of growing the application's heap.

The parent judges the result from the exit status and from whether the Parquet
file appeared -- nothing else. That is deliberate: an exceeded cap usually ends
in Polars' allocator aborting the process (exit 0xC0000409), not in a raised
exception, and the parent treats "abort", "ComputeError" and "could not start"
identically, by falling back to the chunked parser.

Exit codes: 0 staged, 3 the engine refused the file, 4 the cap could not be
applied (the parent then retries inline, which is the pre-cap behaviour).
"""

import ctypes
import ctypes.wintypes as wt
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_EXIT_REFUSED = 3
_EXIT_NO_CAP = 4

_JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wt.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wt.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wt.DWORD),
        ("SchedulingClass", wt.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", ctypes.c_ulonglong * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _cap_commit(limit_bytes: int) -> bool:
    """Put this process in a job whose commit charge cannot exceed the limit.

    Nested jobs are fine; assignment fails only when the parent job forbids
    breakaway, which is reported as a failure rather than swallowed.
    """
    kernel = ctypes.windll.kernel32
    kernel.CreateJobObjectW.restype = wt.HANDLE
    kernel.CreateJobObjectW.argtypes = [wt.LPVOID, wt.LPCWSTR]
    kernel.SetInformationJobObject.argtypes = [
        wt.HANDLE, ctypes.c_int, wt.LPVOID, wt.DWORD
    ]
    kernel.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    kernel.GetCurrentProcess.restype = wt.HANDLE
    kernel.GetCurrentProcess.argtypes = []

    job = kernel.CreateJobObjectW(None, None)
    if not job:
        return False
    info = _ExtendedLimits()
    info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_PROCESS_MEMORY
    info.ProcessMemoryLimit = limit_bytes
    if not kernel.SetInformationJobObject(
        job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(info),
        ctypes.sizeof(info),
    ):
        return False
    return bool(kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess()))


def main() -> int:
    csv_path, part_path, separator, cap = (
        sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
    )
    if cap > 0:
        if not _cap_commit(cap):
            return _EXIT_NO_CAP

    # Imported after the cap so the allocator starts under it.
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    import polars as pl

    from core.reader import _STAGE_ROW_GROUP, FileReader

    try:
        pl.scan_csv(csv_path, **FileReader._csv_options(separator)).sink_parquet(
            part_path, maintain_order=True, row_group_size=_STAGE_ROW_GROUP
        )
    except BaseException:
        return _EXIT_REFUSED
    return 0 if os.path.exists(part_path) else _EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
