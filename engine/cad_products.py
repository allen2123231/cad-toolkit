"""Executable identities shared by launch, monitoring, update and MCP routing."""
from pathlib import Path

EXECUTABLES={'rhino':('Rhino.exe',),'autocad':('acad.exe','acadlt.exe'),'inventor':('Inventor.exe',)}

def kind_for_executable(path):
    name=Path(path).name.casefold()
    return next((kind for kind,names in EXECUTABLES.items() if name in {n.casefold() for n in names}),None)

def product_for_executable(path):
    return 'AutoCAD LT' if Path(path).name.casefold()=='acadlt.exe' else 'AutoCAD' if Path(path).name.casefold()=='acad.exe' else None

def default_candidates(program,kind):
    program=Path(program)
    if kind=='rhino':return [program/'Rhino 8/System/Rhino.exe']
    if kind=='inventor':return [program/f'Autodesk/Inventor {year}/Bin/Inventor.exe' for year in range(2029,2021,-1)]
    return [program/f'Autodesk/{product} {year}'/exe for year in range(2029,2021,-1)
            for product,exe in [('AutoCAD','acad.exe'),('AutoCAD LT','acadlt.exe')] if product!='AutoCAD LT' or year>=2024]


def _process_snapshot():
    # Toolhelp reads the live process table without launching tasklist.exe.
    import ctypes
    from ctypes import wintypes as W
    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", W.DWORD), ("cntUsage", W.DWORD), ("th32ProcessID", W.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", W.DWORD),
                    ("cntThreads", W.DWORD), ("th32ParentProcessID", W.DWORD),
                    ("pcPriClassBase", W.LONG), ("dwFlags", W.DWORD), ("szExeFile", W.WCHAR * 260)]
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [W.DWORD, W.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = W.HANDLE
    kernel.Process32FirstW.argtypes = [W.HANDLE, ctypes.POINTER(Entry)]
    kernel.Process32NextW.argtypes = [W.HANDLE, ctypes.POINTER(Entry)]
    kernel.CloseHandle.argtypes = [W.HANDLE]
    handle = kernel.CreateToolhelp32Snapshot(2, 0)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    result = []
    try:
        entry = Entry(); entry.dwSize = ctypes.sizeof(entry)
        found = kernel.Process32FirstW(handle, ctypes.byref(entry))
        while found:
            result.append((entry.szExeFile, int(entry.th32ProcessID), int(entry.cntThreads)))
            found = kernel.Process32NextW(handle, ctypes.byref(entry))
        error = ctypes.get_last_error()
        if error != 18:  # ERROR_NO_MORE_FILES
            raise ctypes.WinError(error)
        return result
    finally:
        kernel.CloseHandle(handle)


def running_executables(names):
    """Ignore persistent threadless AutoCAD snapshots, never a hidden live process."""
    import time
    wanted = {name.casefold() for name in names}
    cad = {name.casefold() for name in EXECUTABLES["autocad"]}
    def scan():
        return [(name, pid, threads) for name, pid, threads in _process_snapshot()
                if name.casefold() in wanted]
    rows = scan()
    # Creation can briefly precede the first thread. Only ignore entries
    # confirmed threadless in both snapshots, never a newly appearing PID.
    empty = {(name.casefold(), pid) for name, pid, threads in rows
             if threads == 0 and name.casefold() in cad}
    if empty:
        time.sleep(.1)
        rows = scan()
    return [(name, pid) for name, pid, threads in rows
            if threads != 0 or (name.casefold(), pid) not in empty]
