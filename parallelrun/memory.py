# free memory of this computer and how much memory a worker used, standard library only
#
# every system tells this in its own way:
#   linux   - the MemAvailable line of /proc/meminfo
#   macOS   - the page counts printed by vm_stat
#   windows - GlobalMemoryStatusEx and GetProcessMemoryInfo from the system dlls
# when a system does not tell us, the functions give None and the plugin does not limit by memory
import os
import subprocess
import sys


def free_memory_bytes():
    """Free memory right now in bytes, or None when this system does not tell us."""
    try:
        if sys.platform.startswith('linux'):
            return _free_linux()
        if sys.platform == 'darwin':
            return _free_mac()
        if os.name == 'nt':
            return _free_windows()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return None


def _free_linux():
    # 'with' closes the file automatically
    with open('/proc/meminfo') as meminfo:
        for line in meminfo:
            if line.startswith('MemAvailable:'):
                return int(line.split()[1]) * 1024  # the file counts in kB
    return None


def _free_mac():
    # fixed command, nothing from the user in it
    output = subprocess.run(['/usr/bin/vm_stat'], capture_output=True, text=True, check=True).stdout  # nosec B603
    lines = output.splitlines()
    # first line says the page size, for example "(page size of 16384 bytes)"
    page_size = 4096
    if 'page size of' in lines[0]:
        page_size = int(lines[0].split('page size of')[1].split()[0])
    # free, inactive, speculative and purgeable pages can all be given to a new program
    usable_names = ('Pages free', 'Pages inactive', 'Pages speculative', 'Pages purgeable')
    pages = 0
    for line in lines[1:]:
        name, separator, count = line.partition(':')
        if name.strip() in usable_names:
            pages = pages + int(count.strip().rstrip('.'))
    return pages * page_size


def _windows_memory_status():
    # the structure GlobalMemoryStatusEx fills in
    import ctypes

    class MemoryStatus(ctypes.Structure):
        _fields_ = [('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong),
                    ('ullTotalPhys', ctypes.c_ulonglong), ('ullAvailPhys', ctypes.c_ulonglong),
                    ('ullTotalPageFile', ctypes.c_ulonglong), ('ullAvailPageFile', ctypes.c_ulonglong),
                    ('ullTotalVirtual', ctypes.c_ulonglong), ('ullAvailVirtual', ctypes.c_ulonglong),
                    ('ullAvailExtendedVirtual', ctypes.c_ulonglong)]

    status = MemoryStatus()
    status.dwLength = ctypes.sizeof(MemoryStatus)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    return status


def _free_windows():
    return _windows_memory_status().ullAvailPhys


def peak_memory_of(process):
    """Most memory the finished process used, in bytes, or None when this system does not tell us.
    call it right after the process ended."""
    try:
        if os.name == 'nt':
            return _peak_windows(process)
        import resource
        # biggest child so far; a little high if an earlier child was bigger, which is the safe side
        peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
        if sys.platform == 'darwin':
            return peak  # macOS counts in bytes
        return peak * 1024  # linux counts in kB
    except (ImportError, OSError, AttributeError, ValueError):
        return None


def _peak_windows(process):
    import ctypes

    class MemoryCounters(ctypes.Structure):
        _fields_ = [('cb', ctypes.c_ulong), ('PageFaultCount', ctypes.c_ulong),
                    ('PeakWorkingSetSize', ctypes.c_size_t), ('WorkingSetSize', ctypes.c_size_t),
                    ('QuotaPeakPagedPoolUsage', ctypes.c_size_t), ('QuotaPagedPoolUsage', ctypes.c_size_t),
                    ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t), ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
                    ('PagefileUsage', ctypes.c_size_t), ('PeakPagefileUsage', ctypes.c_size_t)]

    counters = MemoryCounters()
    counters.cb = ctypes.sizeof(MemoryCounters)
    handle = int(process._handle)  # the handle stays open until the Popen object is gone
    ok = ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)
    if not ok:
        return None
    return counters.PeakWorkingSetSize


def cores_that_fit(cores, worker_bytes, safety):
    """How many workers fit in free memory at once (at least 1, at most cores).
    Arguments: cores - wanted; worker_bytes - memory one worker needs; safety - share of the
    free memory we allow ourselves to use (0.8 = leave 20% for QGIS and the system)."""
    free = free_memory_bytes()
    if free is None or worker_bytes is None or worker_bytes <= 0:
        return cores  # the system does not tell us, so do not limit
    fit = int(free * safety // worker_bytes)
    if fit < 1:
        fit = 1
    if fit > cores:
        fit = cores
    return fit
