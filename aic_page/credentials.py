"""Windows Credential Manager; never use a plaintext fallback."""
import ctypes
import sys
from ctypes import wintypes


class Credential(ctypes.Structure):
    _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
                ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
                ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
                ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
                ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
                ("UserName", wintypes.LPWSTR)]


def api():
    if sys.platform != "win32":
        raise RuntimeError("windows_required")
    lib = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    lib.CredWriteW.argtypes = [ctypes.POINTER(Credential), wintypes.DWORD]
    lib.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                             ctypes.POINTER(ctypes.POINTER(Credential))]
    lib.CredFree.argtypes = [ctypes.c_void_p]
    return lib


def save_secret(name: str, value: str):
    if name not in {"gemini", "facebook", "telegram"} or not value.strip():
        raise ValueError("invalid_secret")
    raw = value.strip().encode("utf-16-le")
    buffer = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
    cred = Credential(Type=1, TargetName=f"AutomationFace/{name}",
                      CredentialBlobSize=len(raw), CredentialBlob=buffer,
                      Persist=2, UserName="AutomationFace")
    if not api().CredWriteW(ctypes.byref(cred), 0):
        raise RuntimeError("credential_error")


def get_secret(name: str) -> str:
    lib = api()
    pointer = ctypes.POINTER(Credential)()
    if not lib.CredReadW(f"AutomationFace/{name}", 1, 0, ctypes.byref(pointer)):
        if ctypes.get_last_error() == 1168:
            return ""
        raise RuntimeError("credential_error")
    try:
        return ctypes.string_at(pointer.contents.CredentialBlob,
                                pointer.contents.CredentialBlobSize).decode("utf-16-le")
    finally:
        lib.CredFree(pointer)
