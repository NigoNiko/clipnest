"""Two transports for the same encrypted records. Neither receives a database or local key."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

PREFIX = 'cn1-'
HEADER = 'cn1-vault'
SCOPE = 'https://www.googleapis.com/auth/drive.appdata'
API = 'https://www.googleapis.com/drive/v3/'
MAX_BYTES = 100 * 1024 * 1024


class VaultError(Exception):
    pass


def encode(data):
    return json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode()


def encrypt(key, data, label):
    """Use a fresh nonce for every write and authenticate the opaque file name."""
    nonce = secrets.token_bytes(12)
    return nonce + AESGCM(key).encrypt(nonce, data, label.encode())


def decrypt(key, data, label):
    return AESGCM(key).decrypt(data[:12], data[12:], label.encode())


def unlock(remote, password=None, key=None, create=False):
    """Never initialize a missing vault on reconnect or silently overwrite an existing vault."""
    headers = list(remote.list_files(header=True))
    if len(headers) > 1 or (headers and create):
        raise VaultError('conflict')
    if not headers and (not create or next(remote.list_files(), None) is not None):
        raise VaultError('missing')
    header = remote.read(headers[0]['id']) if headers else secrets.token_bytes(16)
    salt = header[:16]
    if key is None:
        key = Scrypt(salt=salt, length=32, n=2**16, r=8, p=1).derive(password.encode())
    if not headers:
        header += encrypt(key, b'ClipNest v1', HEADER)
        remote.write(HEADER, header, None)
        headers = list(remote.list_files(header=True))
        if len(headers) != 1 or remote.read(headers[0]['id']) != header:
            raise VaultError('conflict')
    if decrypt(key, header[16:], HEADER) != b'ClipNest v1':
        raise VaultError('conflict')
    return key, hashlib.sha256(header).hexdigest()


class Folder:
    """Drive for desktop handles transport. Every replica owns its own opaque files."""
    def __init__(self, path):
        self.path = Path(path)
        if not self.path.is_dir():
            raise VaultError('missing')

    def list_files(self, header=False):
        for path in self.path.glob(PREFIX + '*'):
            if not path.is_file() or path.is_symlink():
                continue
            if header != path.name.startswith(HEADER):
                continue
            if not header and not re.fullmatch(r'cn1-[0-9a-f]{32}-[0-9a-f]{32}', path.name):
                continue
            info = path.stat()
            yield dict(name=path.name, id=path.name, version=f'{info.st_mtime_ns}-{info.st_size}')

    def read(self, ident):
        if Path(ident).name != ident:
            raise VaultError('invalid')
        with (self.path / ident).open('rb') as f:
            data = f.read(MAX_BYTES+1)
        if len(data) > MAX_BYTES:
            raise VaultError('large')
        return data

    def write(self, name, data, ident):
        dest = self.path / name
        temp = self.path / ('.' + secrets.token_hex(16) + '.part')
        try:
            with temp.open('xb') as f:
                f.write(data)
            if name == HEADER:
                # On Windows rename fails if another device initialized the folder first.
                temp.rename(dest)
            else:
                os.replace(temp, dest)
        finally:
            temp.unlink(missing_ok=True)
        return name


def authorize(path):
    """Accept only a desktop client. Pin Google's endpoints even for imported configuration."""
    from google_auth_oauthlib.flow import InstalledAppFlow
    client = json.loads(Path(path).read_text(encoding='utf-8-sig'))['installed']
    config = dict(client_id=client['client_id'], client_secret=client['client_secret'],
                  auth_uri='https://accounts.google.com/o/oauth2/auth',
                  token_uri='https://oauth2.googleapis.com/token')
    flow = InstalledAppFlow.from_client_config({'installed': config}, [SCOPE],
                                               autogenerate_code_verifier=True)
    creds = flow.run_local_server(host='127.0.0.1', port=0, timeout_seconds=180,
                                  prompt='consent', access_type='offline',
                                  authorization_prompt_message=None,
                                  success_message='Return to ClipNest to finish setup.')
    if not creds.refresh_token:
        raise VaultError('auth')
    return json.loads(creds.to_json())


class Drive:
    """Private appDataFolder with paged changes. Only the local device's file IDs are writable."""
    def __init__(self, auth):
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import AuthorizedSession
        self.session = AuthorizedSession(Credentials.from_authorized_user_info(auth, [SCOPE]))

    def request(self, method, route, **kwargs):
        url = API + route if not route.startswith('https://') else route
        resp = self.session.request(method, url, timeout=(8, 45), allow_redirects=False, **kwargs)
        if resp.status_code == 401:
            raise VaultError('auth')
        if not 200 <= resp.status_code < 300:
            raise VaultError('network')
        return resp

    def list_files(self, header=False):
        q = "trashed=false and " + ("name='cn1-vault'" if header else "name contains 'cn1-'")
        token = None
        while True:
            result = self.request('GET', 'files', params=dict(spaces='appDataFolder', q=q,
                pageToken=token, pageSize=500, fields='nextPageToken,files(id,name,version)')).json()
            for item in result.get('files', []):
                if header or item['name'] != HEADER:
                    yield item
            token = result.get('nextPageToken')
            if not token:
                return

    def updates(self, token):
        """Take the initial cursor before enumeration to avoid dropping concurrent uploads."""
        if not token:
            start = self.request('GET', 'changes/startPageToken').json()['startPageToken']
            yield self.list_files(), start
            return
        while True:
            result = self.request('GET', 'changes', params=dict(pageToken=token, spaces='appDataFolder',
                fields='nextPageToken,newStartPageToken,changes(file(id,name,version,trashed))')).json()
            token = result.get('nextPageToken')
            yield [c['file'] for c in result.get('changes', []) if c.get('file')
                   and not c['file'].get('trashed')], token or result['newStartPageToken']
            if not token:
                return

    def read(self, ident):
        with self.request('GET', 'files/'+ident, params={'alt':'media'}, stream=True) as resp:
            result = bytearray()
            for chunk in resp.iter_content(262144):
                result.extend(chunk)
                if len(result) > MAX_BYTES:
                    raise VaultError('large')
            return bytes(result)

    def write(self, name, data, ident):
        url = 'https://www.googleapis.com/upload/drive/v3/files'
        if ident:
            result = self.request('PATCH', url+'/'+ident, params={'uploadType':'media'},
                                  headers={'Content-Type':'application/octet-stream'}, data=data)
        else:
            boundary = secrets.token_hex(24)
            meta = encode(dict(name=name, parents=['appDataFolder']))
            marker = ('--'+boundary).encode()
            body = (marker + b'\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n' + meta
                    + b'\r\n' + marker + b'\r\nContent-Type: application/octet-stream\r\n\r\n'
                    + data + b'\r\n' + marker + b'--\r\n')
            result = self.request('POST', url, params={'uploadType':'multipart'}, data=body,
                                  headers={'Content-Type':'multipart/related; boundary='+boundary})
        return result.json()['id']
