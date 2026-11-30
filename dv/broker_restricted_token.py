"""Build a limited primary token from the broker's own token for process launch."""
import ctypes
from ctypes import wintypes as w
from .broker_launcher import MediumToken
from .elevation import _process_token


def restricted_medium_token() -> MediumToken:
    adv=ctypes.WinDLL('advapi32',use_last_error=True)
    k=ctypes.WinDLL('kernel32',use_last_error=True)
    k.CloseHandle.argtypes=(w.HANDLE,)
    k.LocalFree.argtypes=(ctypes.c_void_p,)
    class SIDATTR(ctypes.Structure):
        _fields_=[('Sid',ctypes.c_void_p),('Attributes',w.DWORD)]
    adv.ConvertStringSidToSidW.argtypes=(w.LPCWSTR,ctypes.POINTER(ctypes.c_void_p))
    adv.CreateRestrictedToken.argtypes=(w.HANDLE,w.DWORD,w.DWORD,ctypes.c_void_p,w.DWORD,ctypes.c_void_p,w.DWORD,ctypes.c_void_p,ctypes.POINTER(w.HANDLE))
    adv.SetTokenInformation.argtypes=(w.HANDLE,ctypes.c_int,ctypes.c_void_p,w.DWORD)
    adv.GetLengthSid.argtypes=(ctypes.c_void_p,)
    adv.GetLengthSid.restype=w.DWORD
    adv.GetTokenInformation.argtypes=(w.HANDLE,ctypes.c_int,ctypes.c_void_p,w.DWORD,ctypes.POINTER(w.DWORD))
    # Full-access token is needed to derive a primary restricted token.
    k.GetCurrentProcess.restype=w.HANDLE
    adv.OpenProcessToken.argtypes=(w.HANDLE,w.DWORD,ctypes.POINTER(w.HANDLE))
    source=w.HANDLE(); result=w.HANDLE()
    if not adv.OpenProcessToken(k.GetCurrentProcess(),0xF01FF,ctypes.byref(source)):
        raise ctypes.WinError(ctypes.get_last_error())
    admin=ctypes.c_void_p(); medium=ctypes.c_void_p()
    try:
        if not adv.ConvertStringSidToSidW('S-1-5-32-544',ctypes.byref(admin)):
            raise ctypes.WinError(ctypes.get_last_error())
        disabled=SIDATTR(admin,0)
        # DISABLE_MAX_PRIVILEGE: privileges are removed, except traversal.
        if not adv.CreateRestrictedToken(source,5,1,ctypes.byref(disabled),0,None,0,None,ctypes.byref(result)):
            raise ctypes.WinError(ctypes.get_last_error())
        # Restricted child must be able to access the process/thread objects it
        # creates; the source admin token's default DACL may rely on admin SID.
        from .elevation import current_user_sid
        sd=ctypes.c_void_p()
        adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes=(w.LPCWSTR,w.DWORD,ctypes.POINTER(ctypes.c_void_p),ctypes.c_void_p)
        adv.GetSecurityDescriptorDacl.argtypes=(ctypes.c_void_p,ctypes.POINTER(w.BOOL),ctypes.POINTER(ctypes.c_void_p),ctypes.POINTER(w.BOOL))
        if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW('D:(A;;GA;;;SY)(A;;GA;;;'+current_user_sid()+')',1,ctypes.byref(sd),None):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            acl=ctypes.c_void_p(); present=w.BOOL(); defaulted=w.BOOL()
            if not adv.GetSecurityDescriptorDacl(sd,ctypes.byref(present),ctypes.byref(acl),ctypes.byref(defaulted)):
                raise ctypes.WinError(ctypes.get_last_error())
            if not adv.SetTokenInformation(result,6,ctypes.byref(acl),ctypes.sizeof(acl)):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:k.LocalFree(sd)
        if not adv.ConvertStringSidToSidW('S-1-16-8192',ctypes.byref(medium)):
            raise ctypes.WinError(ctypes.get_last_error())
        label=SIDATTR(medium,0x20)
        if not adv.SetTokenInformation(result,25,ctypes.byref(label),ctypes.sizeof(label)+adv.GetLengthSid(medium)):
            raise ctypes.WinError(ctypes.get_last_error())
        size=w.DWORD(); session=w.DWORD()
        if not adv.GetTokenInformation(result,12,ctypes.byref(session),ctypes.sizeof(session),ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not result.value: raise RuntimeError('null restricted token')
        handle=int(result.value);result=w.HANDLE()
        return MediumToken(handle,int(session.value),False)
    finally:
        if result: k.CloseHandle(result)
        k.CloseHandle(source)
        if admin:k.LocalFree(admin)
        if medium:k.LocalFree(medium)
