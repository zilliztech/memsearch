"""Append one complete journal entry, including with native Windows file handles."""

import os
import sys


def append_entry_bytes(fd: int, entry: bytes) -> None:
    if os.name == "nt":
        import ctypes
        import msvcrt
        from ctypes import wintypes

        class Overlapped(ctypes.Structure):
            _fields_ = [
                ("internal", ctypes.c_size_t),
                ("internal_high", ctypes.c_size_t),
                ("offset", wintypes.DWORD),
                ("offset_high", wintypes.DWORD),
                ("event", wintypes.HANDLE),
            ]

        # Native children inherit a position, not the MSYS append flag. Request
        # EOF in the write itself so concurrent processes cannot overwrite entries.
        position = Overlapped(0, 0, 0xFFFFFFFF, 0xFFFFFFFF, None)
        count = wintypes.DWORD()
        write = ctypes.WinDLL("kernel32", use_last_error=True).WriteFile
        write.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(Overlapped),
        ]
        write.restype = wintypes.BOOL
        if not write(msvcrt.get_osfhandle(fd), entry, len(entry), ctypes.byref(count), ctypes.byref(position)):
            raise ctypes.WinError(ctypes.get_last_error())
        written = count.value
    else:
        written = os.write(fd, entry)
    if written != len(entry):
        raise OSError("Incomplete memory entry append")


if __name__ == "__main__":
    if os.name == "nt":
        import msvcrt

        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
    append_entry_bytes(sys.stdout.fileno(), sys.stdin.buffer.read())
