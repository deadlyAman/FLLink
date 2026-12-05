
"""FLLink launcher: starts FL Studio and loads fllink_core.dll into it."""
import ctypes, os, subprocess, sys, time, glob
from ctypes import wintypes as W
k = ctypes.WinDLL("kernel32", use_last_error=True)
k.OpenProcess.restype = W.HANDLE
k.VirtualAllocEx.restype = ctypes.c_void_p
k.VirtualAllocEx.argtypes = [W.HANDLE, ctypes.c_void_p, ctypes.c_size_t, W.DWORD, W.DWORD]
k.WriteProcessMemory.argtypes = [W.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
k.GetProcAddress.restype = ctypes.c_void_p
k.GetProcAddress.argtypes = [W.HMODULE, ctypes.c_char_p]
k.GetModuleHandleW.restype = W.HMODULE
k.CreateRemoteThread.restype = W.HANDLE
k.CreateRemoteThread.argtypes = [W.HANDLE, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p, W.DWORD, ctypes.c_void_p]

def inject(pid, dll):
    h = k.OpenProcess(0x1F0FFF, False, pid)
    if not h:
        raise OSError("OpenProcess failed %d" % ctypes.get_last_error())
    data = (dll + "\0").encode("utf-16-le")
    mem = k.VirtualAllocEx(h, None, len(data), 0x3000, 0x04)
    k.WriteProcessMemory(h, mem, data, len(data), None)
    lla = k.GetProcAddress(k.GetModuleHandleW("kernel32.dll"), b"LoadLibraryW")
    t = k.CreateRemoteThread(h, None, 0, lla, mem, 0, None)
    k.WaitForSingleObject(t, 15000)
    k.CloseHandle(t); k.CloseHandle(h)

here = os.path.dirname(os.path.abspath(sys.argv[0]))
dll = max(glob.glob(os.path.join(here, "fllink_core*.dll")), key=os.path.getmtime)
exe = sorted(glob.glob(r"C:\Program Files\Image-Line\FL Studio*\FL64.exe"))[-1]
p = subprocess.Popen([exe] + sys.argv[1:])
time.sleep(2)
inject(p.pid, dll)
