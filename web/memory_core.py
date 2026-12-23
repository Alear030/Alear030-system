import sys


# 读本进程此刻占了多少内存，只用标准库。给存活检查接口用：
# 服务器内存小，想随时看一眼「现在占多少、最高到过多少」，不为这个再装一个依赖
#
# 返回 {'rss_mb':常驻内存, 'peak_rss_mb':启动以来的最高值}，读不到时返回空 dict
def process_memory()->dict:
    try:
        if sys.platform == 'win32':
            return _windows_memory()
        return _linux_memory()
    except Exception:
        return {}


def _linux_memory()->dict:
    fields = {}
    with open('/proc/self/status',encoding='utf-8') as status:
        for line in status:
            key,_,value = line.partition(':')
            if key in ('VmRSS','VmHWM'):
                fields[key] = int(value.split()[0])/1024
    return {'rss_mb':round(fields['VmRSS'],1),'peak_rss_mb':round(fields['VmHWM'],1)}


def _windows_memory()->dict:
    import ctypes
    from ctypes import wintypes

    class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
        _fields_ = [
            ('cb',wintypes.DWORD),
            ('PageFaultCount',wintypes.DWORD),
            ('PeakWorkingSetSize',ctypes.c_size_t),
            ('WorkingSetSize',ctypes.c_size_t),
            ('QuotaPeakPagedPoolUsage',ctypes.c_size_t),
            ('QuotaPagedPoolUsage',ctypes.c_size_t),
            ('QuotaPeakNonPagedPoolUsage',ctypes.c_size_t),
            ('QuotaNonPagedPoolUsage',ctypes.c_size_t),
            ('PagefileUsage',ctypes.c_size_t),
            ('PeakPagefileUsage',ctypes.c_size_t),
            ('PrivateUsage',ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL('kernel32',use_last_error=True)
    psapi = ctypes.WinDLL('psapi',use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE,ctypes.c_void_p,wintypes.DWORD]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

    counters = PROCESS_MEMORY_COUNTERS_EX()
    counters.cb = ctypes.sizeof(counters)
    if not psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(),ctypes.byref(counters),counters.cb):
        return {}
    mb = 1024*1024
    return {
        # 工作集对应 Linux 的常驻内存；private 是进程独占的提交量，Windows 上估算「真正属于它的」看这个
        'rss_mb':round(counters.WorkingSetSize/mb,1),
        'peak_rss_mb':round(counters.PeakWorkingSetSize/mb,1),
        'private_mb':round(counters.PrivateUsage/mb,1),
    }
