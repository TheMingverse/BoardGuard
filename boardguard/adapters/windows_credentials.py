"""Store the desktop user's model credential in Windows Credential Manager."""

import ctypes
from ctypes import wintypes
import sys


_GENERIC = 1
_PERSIST_LOCAL_MACHINE = 2
_NOT_FOUND = 1168


class _Credential(ctypes.Structure):
    _fields_ = [
        ("flags", wintypes.DWORD),
        ("type", wintypes.DWORD),
        ("target_name", wintypes.LPWSTR),
        ("comment", wintypes.LPWSTR),
        ("last_written", wintypes.FILETIME),
        ("blob_size", wintypes.DWORD),
        ("blob", ctypes.POINTER(ctypes.c_ubyte)),
        ("persist", wintypes.DWORD),
        ("attribute_count", wintypes.DWORD),
        ("attributes", ctypes.c_void_p),
        ("target_alias", wintypes.LPWSTR),
        ("user_name", wintypes.LPWSTR),
    ]


class WindowsCredentialStore:
    def __init__(self, target="BoardGuard/DeepSeek"):
        self.target = target
        self._api = None

    def _windows_api(self):
        if self._api is None:
            if sys.platform != "win32":
                raise OSError("Windows Credential Manager is unavailable")
            api = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
            pointer = ctypes.POINTER(_Credential)
            api.CredReadW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(pointer))
            api.CredReadW.restype = wintypes.BOOL
            api.CredWriteW.argtypes = (pointer, wintypes.DWORD)
            api.CredWriteW.restype = wintypes.BOOL
            api.CredDeleteW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD)
            api.CredDeleteW.restype = wintypes.BOOL
            api.CredFree.argtypes = (ctypes.c_void_p,)
            api.CredFree.restype = None
            self._api = api
        return self._api

    def load(self):
        if sys.platform != "win32":
            return None
        api = self._windows_api()
        result = ctypes.POINTER(_Credential)()
        if not api.CredReadW(self.target, _GENERIC, 0, ctypes.byref(result)):
            error = ctypes.get_last_error()
            if error == _NOT_FOUND:
                return None
            raise ctypes.WinError(error)
        try:
            credential = result.contents
            return ctypes.string_at(credential.blob, credential.blob_size).decode("utf-8") or None
        finally:
            api.CredFree(result)

    def save(self, secret):
        encoded = secret.encode("utf-8")
        if not encoded or len(encoded) > 2560:
            raise ValueError("Invalid credential size")
        api = self._windows_api()
        blob = (ctypes.c_ubyte * len(encoded)).from_buffer_copy(encoded)
        credential = _Credential()
        credential.type = _GENERIC
        credential.target_name = self.target
        credential.blob_size = len(encoded)
        credential.blob = ctypes.cast(blob, ctypes.POINTER(ctypes.c_ubyte))
        credential.persist = _PERSIST_LOCAL_MACHINE
        credential.user_name = "BoardGuard"
        try:
            if not api.CredWriteW(ctypes.byref(credential), 0):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            ctypes.memset(blob, 0, len(encoded))

    def clear(self):
        api = self._windows_api()
        if not api.CredDeleteW(self.target, _GENERIC, 0):
            error = ctypes.get_last_error()
            if error != _NOT_FOUND:
                raise ctypes.WinError(error)
