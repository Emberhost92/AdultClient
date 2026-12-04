"""Durable app-owned credentials. Public views never contain their values."""
import base64
import ctypes
import json
import os
from pathlib import Path
import threading
import uuid


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def protect(raw, decrypt=False):
    if os.name != 'nt':
        # Non-Windows test/development profiles have restricted user-file access.
        return raw
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]
    buffer = ctypes.create_string_buffer(raw)
    source = Blob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = Blob()
    library = ctypes.WinDLL('crypt32', use_last_error=True)
    function = library.CryptUnprotectData if decrypt else library.CryptProtectData
    function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                         ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    function.restype = wintypes.BOOL
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise OSError('Gespeicherte Zugangsdaten konnten unter diesem Windows-Konto nicht geöffnet werden.')
    release = ctypes.WinDLL('kernel32').LocalFree
    release.argtypes = [ctypes.c_void_p]
    release.restype = ctypes.c_void_p
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        release(target.data)


def atomic(path, raw):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temp.open('xb') as handle:
            os.chmod(temp, 0o600)
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


class Vault:
    def __init__(self, profile, name='account_credentials.json'):
        self.path = Path(profile) / name
        self.lock = threading.RLock()

    def read(self):
        with self.lock:
            if not self.path.exists():
                return {}
            envelope = json.loads(self.path.read_bytes())
            return json.loads(protect(base64.b64decode(envelope['protected'], validate=True), True))

    def write(self, rows):
        with self.lock:
            atomic(self.path, canonical({'version': 1, 'protection': 'DPAPI-current-user' if os.name == 'nt' else 'user-file',
                                         'protected': base64.b64encode(protect(canonical(rows))).decode('ascii')}))

    def get(self, identity):
        return self.read().get(identity, {})

    def put(self, identity, **values):
        with self.lock:
            rows = self.read()
            rows[identity] = {**rows.get(identity, {}), **values}
            self.write(rows)

    def remove(self, identity):
        with self.lock:
            rows = self.read()
            rows.pop(identity, None)
            self.write(rows)

    def public(self):
        return {key: {'username': str(value.get('username') or ''),
                      'passwordSaved': bool(value.get('password')), 'tokenSaved': bool(value.get('token'))}
                for key, value in self.read().items()}
