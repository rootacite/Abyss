#!/usr/bin/env python3
"""
Abyss Task upload client.

Supports direct http(s):// and abyss:// (encrypted tunnel on port 4096) endpoints.
Commands:
  login
  video <dir> --klass <klass>
  comic <dir>
  resume <task_id>
  status [task_id]
  cancel <task_id>
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import hashlib
import hmac
import json
import lzma
import os
import re
import socket
import struct
import sys
import tarfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Optional

import requests
from nacl.bindings import (
    crypto_aead_chacha20poly1305_ietf_decrypt,
    crypto_aead_chacha20poly1305_ietf_encrypt,
    crypto_scalarmult,
    crypto_scalarmult_base,
)
from nacl.signing import SigningKey

try:
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except Exception:
    pass

# Protocol constants
TASK_VIDEO = 1
TASK_COMIC = 2

STATUS_CREATED = 0
STATUS_UPLOADING = 1
STATUS_FINALIZING = 2
STATUS_COMPLETED = 3
STATUS_FAILED = 4
STATUS_CANCELED = 5
STATUS_EXPIRED = 6

STATUS_NAMES = {
    STATUS_CREATED: "Created",
    STATUS_UPLOADING: "Uploading",
    STATUS_FINALIZING: "Finalizing",
    STATUS_COMPLETED: "Completed",
    STATUS_FAILED: "Failed",
    STATUS_CANCELED: "Canceled",
    STATUS_EXPIRED: "Expired",
}

VIDEO_EXTENSIONS = [".mp4", ".mkv", ".webm", ".mov", ".ogg", ".ts", ".m2ts"]
IMAGE_EXTENSIONS = [".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff"]
DEFAULT_CHUNK_SIZE = 20 * 1024 * 1024

# AbyssStream constants (must match AbyssStream.cs / AbyssStream.kt)
MAX_PLAINTEXT_FRAME = 64 * 1024
AEAD_KEY_LEN = 32
AEAD_TAG_LEN = 16
NONCE_SALT_LEN = 4
NONCE_LEN = 12


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message

    def __str__(self) -> str:
        return f"HTTP {self.status}: {self.message}"


def jget(obj: Any, key: str, default: Any = None) -> Any:
    if not isinstance(obj, dict):
        return default
    if key in obj:
        return obj[key]
    lowered = key.lower()
    for k, v in obj.items():
        if str(k).lower() == lowered:
            return v
    return default


def parse_json_maybe_double_encoded(text: str) -> Any:
    stripped = (text or "").strip()
    if not stripped:
        return None
    try:
        data = json.loads(stripped)
    except Exception:
        return None
    if isinstance(data, str):
        try:
            return json.loads(data)
        except Exception:
            return data
    return data


def normalize_video_key(group: Any, author: Any, name: Any) -> tuple[str, str, str]:
    return (
        str(group if group is not None else "").strip(),
        str(author if author is not None else "").strip(),
        str(name if name is not None else "").strip(),
    )


def fetch_existing_video_keys(
    client: "ApiClient",
    klass: str,
    *,
    batch_size: int = 200,
) -> dict[tuple[str, str, str], tuple[str, str]]:
    """Return {(group, author, name): (klass, video_id)} for existing videos in klass."""
    target_klass = str(klass or "").strip()
    if not target_klass:
        return {}

    classes_resp = client.request("GET", "/api/Video", timeout=30)
    classes_data = parse_json_maybe_double_encoded(classes_resp.text)
    classes = (
        [str(c).strip() for c in classes_data if str(c).strip()]
        if isinstance(classes_data, list)
        else []
    )
    if target_klass not in classes:
        return {}

    enc_klass = urllib.parse.quote(target_klass, safe="")
    ids_resp = client.request("GET", f"/api/Video/{enc_klass}", timeout=30)
    ids_data = parse_json_maybe_double_encoded(ids_resp.text)
    ids = (
        [str(x) for x in ids_data if isinstance(x, (str, int))]
        if isinstance(ids_data, list)
        else []
    )
    if not ids:
        return {}

    existing: dict[tuple[str, str, str], tuple[str, str]] = {}
    step = max(1, int(batch_size))
    for i in range(0, len(ids), step):
        batch = ids[i:i + step]
        bulk_resp = client.request("POST", f"/api/Video/{enc_klass}/bulkquery", json=batch, timeout=60)
        videos = parse_json_maybe_double_encoded(bulk_resp.text)
        if not isinstance(videos, list):
            continue
        aligned = len(videos) == len(batch)
        for idx, video in enumerate(videos):
            if not isinstance(video, dict):
                continue
            key = normalize_video_key(
                jget(video, "group", ""),
                jget(video, "author", ""),
                jget(video, "name", ""),
            )
            if key not in existing:
                vid = batch[idx] if aligned else "?"
                existing[key] = (target_klass, vid)
    return existing


def recv_exact_socket(sock: socket.socket, count: int) -> bytes:
    out = bytearray()
    while len(out) < count:
        chunk = sock.recv(count - len(out))
        if not chunk:
            raise EOFError("Remote closed connection while reading")
        out.extend(chunk)
    return bytes(out)


def hkdf_sha256(ikm: bytes, info: bytes, length: int) -> bytes:
    # RFC 5869 HKDF-SHA256, salt = 32 zero bytes (NSec/BC null salt)
    salt = b"\x00" * 32
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    okm = bytearray()
    t = b""
    counter = 1
    while len(okm) < length:
        t = hmac.new(prk, t + info + bytes([counter]), hashlib.sha256).digest()
        okm.extend(t)
        counter += 1
    return bytes(okm[:length])


class AbyssStream:
    """Python implementation of AbyssStream (X25519 + Ed25519 + ChaCha20-Poly1305)."""

    def __init__(self, sock: socket.socket, key: bytes, send_salt: bytes, recv_salt: bytes):
        self.sock = sock
        self._key = key
        self._send_salt = send_salt
        self._recv_salt = recv_salt
        self._send_counter = 0
        self._recv_counter = 0
        self._send_lock = threading.Lock()
        self._recv_lock = threading.Lock()
        self._buffer = bytearray()
        self._closed = False

    @classmethod
    def perform_handshake(cls, sock: socket.socket, private_seed: bytes) -> "AbyssStream":
        if len(private_seed) != 32:
            raise ValueError("AbyssStream requires a 32-byte Ed25519 seed")
        local_priv = private_seed
        local_pub = crypto_scalarmult_base(local_priv)

        sock.sendall(local_pub)
        remote_pub = recv_exact_socket(sock, 32)

        challenge = recv_exact_socket(sock, 32)
        signing_key = SigningKey(local_priv)
        signature = signing_key.sign(challenge).signature
        if len(signature) != 64:
            raise RuntimeError("Unexpected Ed25519 signature length")
        sock.sendall(signature)
        _ack = recv_exact_socket(sock, 16)

        shared = crypto_scalarmult(local_priv, remote_pub)
        key = hkdf_sha256(shared, b"Abyss-AEAD-Key", AEAD_KEY_LEN)
        salt_a = hkdf_sha256(shared, b"Abyss-Nonce-Salt-A", NONCE_SALT_LEN)
        salt_b = hkdf_sha256(shared, b"Abyss-Nonce-Salt-B", NONCE_SALT_LEN)

        if local_pub < remote_pub:
            send_salt, recv_salt = salt_a, salt_b
        elif local_pub > remote_pub:
            send_salt, recv_salt = salt_b, salt_a
        else:
            send_salt, recv_salt = salt_a, salt_b

        return cls(sock, key, send_salt, recv_salt)

    def send_bytes(self, data: bytes) -> None:
        if not data:
            return
        with self._send_lock:
            if self._closed:
                raise OSError("AbyssStream is closed")
            view = memoryview(data)
            for offset in range(0, len(view), MAX_PLAINTEXT_FRAME):
                chunk = bytes(view[offset:offset + MAX_PLAINTEXT_FRAME])
                counter = self._send_counter
                self._send_counter += 1
                nonce = self._send_salt + struct.pack(">Q", counter)
                payload = crypto_aead_chacha20poly1305_ietf_encrypt(chunk, None, nonce, self._key)
                packet = struct.pack(">I", len(payload)) + payload
                self.sock.sendall(packet)

    def _read_frame_locked(self) -> bytes:
        header = recv_exact_socket(self.sock, 4)
        payload_len = struct.unpack(">I", header)[0]
        if payload_len > MAX_PLAINTEXT_FRAME + AEAD_TAG_LEN:
            raise RuntimeError("AbyssStream frame too large")
        if payload_len < AEAD_TAG_LEN:
            raise RuntimeError("AbyssStream frame too small")
        payload = recv_exact_socket(self.sock, payload_len)
        counter = self._recv_counter
        self._recv_counter += 1
        nonce = self._recv_salt + struct.pack(">Q", counter)
        return crypto_aead_chacha20poly1305_ietf_decrypt(payload, None, nonce, self._key)

    def recv_bytes(self, max_bytes: int) -> bytes:
        if max_bytes <= 0:
            return b""
        with self._recv_lock:
            while not self._buffer:
                try:
                    frame = self._read_frame_locked()
                except EOFError:
                    return b""
                if not frame:
                    continue
                self._buffer.extend(frame)
            out = bytes(self._buffer[:max_bytes])
            del self._buffer[:max_bytes]
            return out

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class AbyssTunnelProxy:
    """Local HTTP proxy that tunnels connections through an abyss:// server."""

    def __init__(self, server_host: str, private_seed: bytes, tunnel_port: int = 4096,
                 connect_timeout: float = 15.0):
        self.server_host = server_host
        self.server_port = tunnel_port
        self.private_seed = private_seed
        self.connect_timeout = connect_timeout

        self._listen_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listen_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listen_sock.bind(("127.0.0.1", 0))
        self._listen_sock.listen(64)
        self.port = self._listen_sock.getsockname()[1]
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._threads_lock = threading.Lock()
        self._accept_thread = threading.Thread(target=self._accept_loop, name="abyss-proxy-accept", daemon=True)
        self._accept_thread.start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                local_sock, _ = self._listen_sock.accept()
            except OSError:
                break
            t = threading.Thread(target=self._handle_connection, args=(local_sock,), daemon=True)
            with self._threads_lock:
                self._threads = [x for x in self._threads if x.is_alive()]
                self._threads.append(t)
            t.start()

    def _handle_connection(self, local_sock: socket.socket) -> None:
        remote_sock: Optional[socket.socket] = None
        stream: Optional[AbyssStream] = None
        try:
            local_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            remote_sock = socket.create_connection(
                (self.server_host, self.server_port), timeout=self.connect_timeout
            )
            remote_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            remote_sock.settimeout(self.connect_timeout)
            stream = AbyssStream.perform_handshake(remote_sock, self.private_seed)
            remote_sock.settimeout(None)

            def local_to_tunnel() -> None:
                try:
                    while True:
                        data = local_sock.recv(65536)
                        if not data:
                            break
                        stream.send_bytes(data)
                except Exception:
                    pass
                finally:
                    try:
                        local_sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

            writer = threading.Thread(target=local_to_tunnel, daemon=True)
            writer.start()

            while True:
                data = stream.recv_bytes(65536)
                if not data:
                    break
                local_sock.sendall(data)
        except Exception:
            pass
        finally:
            try:
                local_sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                local_sock.close()
            except OSError:
                pass
            if stream is not None:
                stream.close()
            elif remote_sock is not None:
                try:
                    remote_sock.close()
                except OSError:
                    pass

    def close(self) -> None:
        self._stop.set()
        try:
            self._listen_sock.close()
        except OSError:
            pass


class Endpoint:
    def __init__(self, raw_url: str, scheme: str, host: str, port: int, base_url: str,
                 tunnel_port: int, proxy: Optional[AbyssTunnelProxy]):
        self.raw_url = raw_url.rstrip("/")
        self.scheme = scheme
        self.host = host
        self.port = port
        self.base_url = base_url.rstrip("/")
        self.tunnel_port = tunnel_port
        self.proxy = proxy


def parse_endpoint(url: str, private_seed: Optional[bytes], tunnel_port: int = 4096) -> Endpoint:
    raw = url.strip().rstrip("/")
    parsed = urllib.parse.urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https", "abyss"):
        raise ValueError(f"Unsupported URL scheme: {scheme}")
    if not parsed.hostname:
        raise ValueError(f"Invalid URL (missing host): {url}")

    host = parsed.hostname
    path = parsed.path.rstrip("/") if parsed.path and parsed.path != "/" else ""

    if scheme == "abyss":
        if private_seed is None:
            raise ValueError("abyss:// requires a private key for tunnel handshake")
        inner_port = parsed.port or 80
        host_for_url = f"[{host}]" if ":" in host and not host.startswith("[") else host
        base_url = f"http://{host_for_url}:{inner_port}{path}"
        proxy = AbyssTunnelProxy(host, private_seed, tunnel_port=tunnel_port)
        return Endpoint(raw, scheme, host, inner_port, base_url, tunnel_port, proxy)

    port = parsed.port or (443 if scheme == "https" else 80)
    host_for_url = f"[{host}]" if ":" in host and not host.startswith("[") else host
    base_url = f"{scheme}://{host_for_url}:{port}{path}"
    return Endpoint(raw, scheme, host, port, base_url, tunnel_port, None)


def make_http_session(endpoint: Endpoint, token: Optional[str], insecure: bool = False,
                      crt: Optional[str] = None) -> requests.Session:
    session = requests.Session()
    session.trust_env = False
    session.headers.update({"User-Agent": "AbyssUpload-Python/1.0"})
    if token:
        session.headers["Cookie"] = f"token={token}"
    if endpoint.proxy is not None:
        proxy_url = f"http://127.0.0.1:{endpoint.proxy.port}"
        session.proxies.update({"http": proxy_url, "https": proxy_url})
    if endpoint.scheme == "https":
        session.verify = crt if crt else (not insecure)
    return session


def extract_response_token(resp: requests.Response) -> str:
    set_cookie = resp.headers.get("set-cookie") or resp.headers.get("Set-Cookie") or ""
    if set_cookie:
        m = re.search(r"(?:^|[;,]\s*)token=([^;,\s]+)", set_cookie)
        if m:
            return m.group(1)
    text = (resp.text or "").strip()
    if text:
        try:
            val = json.loads(text)
            if isinstance(val, str) and val:
                return val
        except Exception:
            pass
        if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
            return text[1:-1]
        return text
    raise ApiError(resp.status_code, "Login succeeded but token was not returned")


def parse_possibly_json_string(text: str) -> str:
    text = (text or "").strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
        if isinstance(parsed, str):
            return parsed
        return str(parsed)
    except Exception:
        if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
            return text[1:-1]
        return text


class ApiClient:
    def __init__(self, endpoint: Endpoint, token: Optional[str], user: str,
                 private_seed: Optional[bytes] = None, insecure: bool = False,
                 crt: Optional[str] = None):
        self.endpoint = endpoint
        self.token = token
        self.user = user
        self.private_seed = private_seed
        self.insecure = insecure
        self.crt = crt
        self._local = threading.local()
        self._auth_lock = threading.Lock()
        self.on_token_updated: Optional[Any] = None

    def _session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = make_http_session(self.endpoint, self.token, self.insecure, self.crt)
            self._local.session = sess
        return sess

    def _update_cookie(self) -> None:
        sess = self._session()
        sess.headers["Cookie"] = f"token={self.token}" if self.token else ""

    def _login_locked(self) -> str:
        if self.private_seed is None:
            raise ApiError(403, "No private key available to login")
        sess = make_http_session(self.endpoint, None, self.insecure, self.crt)
        user_q = urllib.parse.quote(self.user, safe="")
        r = sess.get(f"{self.endpoint.base_url}/api/User/{user_q}", timeout=30)
        if not r.ok:
            raise ApiError(r.status_code, r.text.strip() or "Failed to get challenge")
        challenge_b64 = parse_possibly_json_string(r.text)
        try:
            challenge_bytes = base64.b64decode(challenge_b64)
        except Exception as e:
            raise ApiError(500, f"Invalid challenge encoding: {e}") from e
        signature = SigningKey(self.private_seed).sign(challenge_bytes).signature
        sig_b64 = base64.b64encode(signature).decode("ascii")
        r2 = sess.post(
            f"{self.endpoint.base_url}/api/User/{user_q}",
            json={"Response": sig_b64},
            timeout=30,
        )
        if not r2.ok:
            raise ApiError(r2.status_code, r2.text.strip() or "Login failed")
        self.token = extract_response_token(r2)
        self._local.session = sess
        self._update_cookie()
        if self.on_token_updated is not None:
            try:
                self.on_token_updated(self.token)
            except Exception:
                pass
        return self.token

    def login(self) -> str:
        with self._auth_lock:
            return self._login_locked()

    def _relogin_if_stale(self, stale_token: Optional[str]) -> str:
        with self._auth_lock:
            if self.token and self.token != stale_token:
                return self.token
            return self._login_locked()

    def request(self, method: str, path: str, *, allow_relogin: bool = True,
                timeout: Any = 30, headers: Optional[dict] = None, **kwargs) -> requests.Response:
        if not path.startswith("/"):
            path = "/" + path
        url = self.endpoint.base_url + path
        if self.token:
            self._update_cookie()
        token_used = self.token
        resp = self._session().request(method, url, timeout=timeout, headers=headers, **kwargs)
        if resp.status_code == 403 and allow_relogin and self.private_seed is not None and token_used:
            try:
                self._relogin_if_stale(token_used)
                self._update_cookie()
                resp.close()
                resp = self._session().request(method, url, timeout=timeout, headers=headers, **kwargs)
            except ApiError as login_err:
                if login_err.status == 429:
                    raise login_err from None
        if 200 <= resp.status_code < 300:
            return resp
        try:
            payload = resp.json()
            msg = jget(payload, "message") if isinstance(payload, dict) else payload
            msg = str(msg) if msg is not None else resp.text
        except Exception:
            msg = resp.text
        raise ApiError(resp.status_code, (msg or "").strip())


def load_session_store(path: Path) -> dict:
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("sessions", {})
                return data
    except Exception:
        pass
    return {"sessions": {}, "last": None}


def save_session_store(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception as e:
        print(f"Warning: could not save session file {path}: {e}", file=sys.stderr)


def default_session_file() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    return base / "abyss" / "session.json"


def default_cache_dir() -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache")))
    d = base / "abyss-upload"
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_private_seed(args: argparse.Namespace) -> Optional[bytes]:
    raw_b64 = getattr(args, "key", None)
    key_file = getattr(args, "key_file", None)
    if key_file:
        raw_b64 = Path(key_file).read_text(encoding="utf-8").strip()
    if not raw_b64:
        return None
    try:
        raw = base64.b64decode(raw_b64.strip())
    except Exception as e:
        raise ValueError(f"Invalid base64 private key: {e}") from e
    if len(raw) == 64:
        raw = raw[:32]
    if len(raw) != 32:
        raise ValueError(f"Private key must be 32 or 64 bytes, got {len(raw)}")
    return raw


def build_client(args: argparse.Namespace, *, url: Optional[str] = None,
                 user: Optional[str] = None, need_key: bool = False
                 ) -> tuple[ApiClient, dict, Path]:
    session_file = Path(args.session_file) if args.session_file else default_session_file()
    store = load_session_store(session_file)
    last = store.get("last") or {}
    url = url or getattr(args, "url", None) or last.get("url")
    user = user or getattr(args, "user", None) or last.get("user")
    if not url or not user:
        raise ValueError("Missing --url/--user (run login first or pass them explicitly)")

    seed = load_private_seed(args)
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    if scheme == "abyss" and seed is None:
        raise ValueError("abyss:// endpoints require --key or --key-file for tunnel handshake")
    if need_key and seed is None:
        raise ValueError("A private key is required for login")

    endpoint = parse_endpoint(url, seed, tunnel_port=getattr(args, "tunnel_port", 4096))
    key = f"{url.rstrip('/')}|{user}"
    token = store.get("sessions", {}).get(key)
    client = ApiClient(
        endpoint,
        token=token,
        user=user,
        private_seed=seed,
        insecure=getattr(args, "insecure", False),
        crt=getattr(args, "crt", None),
    )
    store_lock = threading.Lock()

    def persist_token(new_token: str) -> None:
        with store_lock:
            store.setdefault("sessions", {})[key] = new_token
            store["last"] = {"url": url, "user": user}
            save_session_store(session_file, store)

    client.on_token_updated = persist_token
    if not client.token:
        if seed is None:
            raise ValueError("No cached session token found; pass --key/--key-file to login")
        client.login()
    store.setdefault("sessions", {})[key] = client.token
    store["last"] = {"url": url, "user": user}
    save_session_store(session_file, store)
    return client, store, session_file


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def is_safe_filename(name: str) -> bool:
    if not name or name in (".", ".."):
        return False
    if any(c in name for c in ("/", "\\", "\x00", ":")):
        return False
    return name == Path(name).name


def find_video_in_dir(base: Path) -> Optional[Path]:
    for ext in VIDEO_EXTENSIONS:
        candidate = base / ("video" + ext)
        if candidate.is_file():
            return candidate
        for f in sorted(base.iterdir(), key=lambda p: p.name):
            if f.is_file() and f.name.lower() == ("video" + ext):
                return f
    for f in sorted(base.iterdir(), key=lambda p: p.name):
        if f.is_file() and f.suffix.lower() in VIDEO_EXTENSIONS:
            return f
    return None


def build_video_manifest(src_dir: Path, args: argparse.Namespace) -> tuple[dict, dict[str, Path], dict]:
    if not src_dir.is_dir():
        raise ValueError(f"Not a directory: {src_dir}")
    video_path = find_video_in_dir(src_dir)
    if video_path is None:
        raise ValueError(f"No supported video file found in {src_dir}")

    summary_path = src_dir / "summary.json"
    if not summary_path.is_file():
        raise ValueError(f"summary.json is required: {summary_path}")
    cover_path = src_dir / "cover.jpg"
    if not cover_path.is_file() or cover_path.stat().st_size <= 0:
        raise ValueError(f"cover.jpg is required and must not be empty: {cover_path}")

    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except Exception as e:
        raise ValueError(f"Invalid summary.json: {e}") from e

    files: list[tuple[str, Path]] = []
    video_target_name = "video" + video_path.suffix.lower()
    files.append((video_target_name, video_path))
    files.append(("summary.json", summary_path))
    files.append(("cover.jpg", cover_path))

    gallery_dir = src_dir / "gallery"
    if gallery_dir.is_dir():
        for f in sorted(gallery_dir.iterdir(), key=lambda p: p.name):
            if f.is_file() and f.suffix.lower() in IMAGE_EXTENSIONS and is_safe_filename(f.name):
                files.append((f"gallery/{f.name}", f))

    for f in sorted(src_dir.iterdir(), key=lambda p: p.name):
        if f.is_file() and f.suffix.lower() in (".vtt", ".ass") and is_safe_filename(f.name):
            files.append((f.name, f))

    seen = set()
    file_paths: dict[str, Path] = {}
    specs = []
    for manifest_path, local_path in files:
        if manifest_path in seen:
            raise ValueError(f"Duplicate file path in manifest: {manifest_path}")
        seen.add(manifest_path)
        file_paths[manifest_path] = local_path
        specs.append({
            "path": manifest_path,
            "size": local_path.stat().st_size,
            "sha256": sha256_file(local_path),
        })

    name = args.name if getattr(args, "name", None) is not None else (summary.get("name") or src_dir.name)
    author = args.author if getattr(args, "author", None) is not None else (summary.get("author") or "")
    group = args.group if getattr(args, "group", None) is not None else (summary.get("group") or "")

    payload = {
        "type": TASK_VIDEO,
        "klass": args.klass,
        "name": name,
        "author": author,
        "group": group,
        "files": specs,
    }
    if getattr(args, "permission", None):
        payload["permission"] = args.permission
    meta = {"name": name, "author": author, "group": group}
    return payload, file_paths, meta


def pack_comic_dir(src_dir: Path, archive_path: Path, preset: int = 6) -> None:
    if not src_dir.is_dir():
        raise ValueError(f"Not a directory: {src_dir}")
    summary_path = src_dir / "summary.json"
    if not summary_path.is_file():
        raise ValueError(f"summary.json is required: {summary_path}")
    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except Exception as e:
        raise ValueError(f"Invalid summary.json: {e}") from e

    page_list = summary.get("list") or []
    if not isinstance(page_list, list) or not page_list:
        raise ValueError("summary.json 'list' is empty; run image-sum.py or image-creator.py first")

    names = ["summary.json"]
    for name in page_list:
        if not isinstance(name, str) or not is_safe_filename(name) or name == "summary.json":
            raise ValueError(f"Invalid page name in summary.json list: {name}")
        names.append(name)

    for name in names:
        p = src_dir / name
        if not p.is_file():
            raise ValueError(f"Comic file listed but missing: {p}")

    names = sorted(set(names))
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = archive_path.with_name(archive_path.name + f".{os.getpid()}.tmp")
    try:
        with lzma.LZMAFile(tmp_path, "wb", preset=preset) as xz_file:
            with tarfile.open(fileobj=xz_file, mode="w", format=tarfile.PAX_FORMAT) as tar:
                for name in names:
                    path = src_dir / name
                    info = tarfile.TarInfo(name=name)
                    info.size = path.stat().st_size
                    info.mode = 0o644
                    info.mtime = 0
                    info.uid = 0
                    info.gid = 0
                    info.uname = ""
                    info.gname = ""
                    with open(path, "rb") as f:
                        tar.addfile(info, f)
        os.replace(tmp_path, archive_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def find_archive_or_pack(args: argparse.Namespace) -> tuple[Path, bool, dict[str, Path], dict]:
    src_dir = Path(args.dir).resolve()
    summary_path = src_dir / "summary.json"
    if not summary_path.is_file():
        raise ValueError(f"summary.json is required: {summary_path}")
    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except Exception as e:
        raise ValueError(f"Invalid summary.json: {e}") from e

    auto_archive = False
    if getattr(args, "archive", None):
        archive_path = Path(args.archive).resolve()
        if not archive_path.exists():
            pack_comic_dir(src_dir, archive_path, preset=getattr(args, "preset", 6))
        elif archive_path.is_file() and archive_path.stat().st_size == 0:
            pack_comic_dir(src_dir, archive_path, preset=getattr(args, "preset", 6))
    else:
        auto_archive = True
        digest = hashlib.sha256(str(src_dir).encode("utf-8")).hexdigest()[:16]
        archive_path = default_cache_dir() / f"comic-{digest}.tar.xz"
        pack_comic_dir(src_dir, archive_path, preset=getattr(args, "preset", 6))

    name = args.name if getattr(args, "name", None) is not None else (summary.get("comic_name") or src_dir.name)
    author = args.author if getattr(args, "author", None) is not None else (summary.get("author") or "")
    payload = {
        "type": TASK_COMIC,
        "name": name,
        "author": author,
        "files": [{
            "path": "comic.tar.xz",
            "size": archive_path.stat().st_size,
            "sha256": sha256_file(archive_path),
        }],
    }
    if getattr(args, "permission", None):
        payload["permission"] = args.permission
    return archive_path, auto_archive, {"comic.tar.xz": archive_path}, {"name": name, "author": author}


def task_state_path(task_id: int) -> Path:
    return default_cache_dir() / f"task-{task_id}.json"


def save_task_state(state: dict) -> None:
    p = task_state_path(int(state["task_id"]))
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def load_task_state(task_id: int) -> dict:
    p = task_state_path(task_id)
    if not p.exists():
        raise ValueError(f"No local state file for task {task_id}: {p}")
    return json.loads(p.read_text(encoding="utf-8"))


def create_remote_task(client: ApiClient, payload: dict) -> dict:
    r = client.request("POST", "/api/Task", json=payload, timeout=30)
    return r.json()


def print_progress(done_bytes: int, total_bytes: int, done_chunks: int, total_chunks: int) -> None:
    if total_bytes <= 0:
        pct = 100.0
    else:
        pct = min(100.0, done_bytes * 100.0 / total_bytes)
    sys.stdout.write(
        f"\rUploading chunks {done_chunks}/{total_chunks}  {pct:6.2f}%  "
        f"{done_bytes / (1024 * 1024):.2f}/{total_bytes / (1024 * 1024):.2f} MiB"
    )
    sys.stdout.flush()


def upload_task_and_finalize(client: ApiClient, task_id: int, files_state: list[dict],
                             workers: int, auto_archive_path: Optional[Path] = None,
                             poll: bool = True) -> dict:
    detail = client.request("GET", f"/api/Task/{task_id}", timeout=30).json()
    status = int(jget(detail, "status", STATUS_CREATED))
    chunk_size = int(jget(detail, "chunkSize", DEFAULT_CHUNK_SIZE) or DEFAULT_CHUNK_SIZE)

    if status in (STATUS_CREATED, STATUS_UPLOADING):
        local_by_path = {f["path"]: Path(f["local_path"]) for f in files_state}
        file_descs = jget(detail, "files", []) or []
        work_items: list[tuple[int, str, int, int, int]] = []
        total_chunks = 0
        total_bytes = 0
        verified_chunks = 0
        verified_bytes = 0

        for fdesc in file_descs:
            file_id = int(jget(fdesc, "fileId"))
            fpath = str(jget(fdesc, "path"))
            fsize = int(jget(fdesc, "size", 0))
            verified = set(int(x) for x in (jget(fdesc, "verifiedChipIds", []) or []))
            if fpath not in local_by_path:
                raise ValueError(f"Local file mapping missing for {fpath}")
            local = local_by_path[fpath]
            if not local.is_file():
                raise ValueError(f"Local source file no longer exists: {local}")
            if local.stat().st_size != fsize:
                raise ValueError(
                    f"Local file size changed for {fpath} (expected {fsize}, got {local.stat().st_size})"
                )

            num_chunks = 0 if fsize <= 0 else (fsize + chunk_size - 1) // chunk_size
            total_chunks += num_chunks
            total_bytes += fsize
            for cid in range(num_chunks):
                addr = cid * chunk_size
                length = min(chunk_size, fsize - addr)
                if cid in verified:
                    verified_chunks += 1
                    verified_bytes += length
                    continue
                work_items.append((file_id, str(local), cid, addr, length))

        if work_items:
            print(f"Task {task_id}: uploading {len(work_items)} missing chunk(s), "
                  f"{total_bytes / (1024 * 1024):.2f} MiB total")
            lock = threading.Lock()
            done = {"bytes": verified_bytes, "chunks": verified_chunks}
            error_holder: list[BaseException] = []

            def upload_one(item: tuple[int, str, int, int, int]) -> None:
                file_id, local_path, cid, addr, length = item
                last_exc: Optional[Exception] = None
                for attempt in range(5):
                    try:
                        with open(local_path, "rb") as f:
                            f.seek(addr)
                            data = f.read(length)
                        if len(data) != length:
                            raise ValueError(f"Short read from {local_path} at offset {addr}")
                        digest = hashlib.sha256(data).hexdigest()
                        client.request(
                            "PUT",
                            f"/api/Task/{task_id}/files/{file_id}/chunks/{cid}",
                            data=data,
                            headers={
                                "Content-Type": "application/octet-stream",
                                "X-Chunk-Sha256": digest,
                            },
                            timeout=300,
                        )
                        with lock:
                            done["bytes"] += length
                            done["chunks"] += 1
                            print_progress(done["bytes"], total_bytes, done["chunks"], total_chunks)
                        return
                    except ApiError as e:
                        if 400 <= e.status < 500:
                            raise
                        last_exc = e
                    except requests.RequestException as e:
                        last_exc = e
                    except Exception as e:
                        last_exc = e
                    time.sleep(min(5.0, 0.5 * (2 ** attempt)))
                raise RuntimeError(f"Failed to upload chunk {cid}: {last_exc}")

            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                futures = [pool.submit(upload_one, item) for item in work_items]
                try:
                    for fut in concurrent.futures.as_completed(futures):
                        fut.result()
                except BaseException as e:
                    error_holder.append(e)
                    for f in futures:
                        f.cancel()
                    raise
            sys.stdout.write("\n")
            sys.stdout.flush()

        # Trigger completion after all chunks are verified
        detail = client.request("GET", f"/api/Task/{task_id}", timeout=30).json()
        status = int(jget(detail, "status", STATUS_UPLOADING))
        if status in (STATUS_CREATED, STATUS_UPLOADING):
            try:
                client.request("POST", f"/api/Task/{task_id}/complete", timeout=60)
            except ApiError as e:
                if e.status != 409:
                    raise

    if not poll:
        return detail

    print(f"Task {task_id}: finalizing...")
    while True:
        detail = client.request("GET", f"/api/Task/{task_id}", timeout=30).json()
        status = int(jget(detail, "status", STATUS_FINALIZING))
        if status == STATUS_COMPLETED:
            target_id = jget(detail, "targetId")
            print(f"Task {task_id}: Completed (targetId={target_id})")
            try:
                task_state_path(task_id).unlink(missing_ok=True)
            except OSError:
                pass
            if auto_archive_path is not None:
                try:
                    auto_archive_path.unlink(missing_ok=True)
                except OSError:
                    pass
            return detail
        if status == STATUS_FAILED:
            err = jget(detail, "error") or "Finalization failed"
            raise RuntimeError(f"Task {task_id} failed: {err}")
        if status in (STATUS_CANCELED, STATUS_EXPIRED):
            raise RuntimeError(f"Task {task_id} ended with status {STATUS_NAMES.get(status, status)}")
        time.sleep(1.0)


def create_and_upload(client: ApiClient, payload: dict, file_paths: dict[str, Path],
                      meta: dict, workers: int, source: str,
                      auto_archive_path: Optional[Path] = None) -> dict:
    created = create_remote_task(client, payload)
    task_id = int(jget(created, "id"))
    chunk_size = int(jget(created, "chunkSize", DEFAULT_CHUNK_SIZE) or DEFAULT_CHUNK_SIZE)
    print(f"Task {task_id} created ({STATUS_NAMES.get(int(jget(created, 'status', 0)), 'Created')})")

    response_files = jget(created, "files", []) or []
    files_state = []
    for rf in response_files:
        path = str(jget(rf, "path"))
        if path not in file_paths:
            raise RuntimeError(f"Server returned unknown manifest path: {path}")
        files_state.append({
            "file_id": int(jget(rf, "fileId")),
            "path": path,
            "size": int(jget(rf, "size", 0)),
            "local_path": str(file_paths[path]),
            "sha256": jget(rf, "sha256", ""),
        })

    state = {
        "task_id": task_id,
        "url": client.endpoint.raw_url,
        "user": client.user,
        "type": payload["type"],
        "source": source,
        "chunk_size": chunk_size,
        "files": files_state,
        "meta": meta,
        "auto_archive": str(auto_archive_path) if auto_archive_path else None,
    }
    save_task_state(state)
    return upload_task_and_finalize(client, task_id, files_state, workers,
                                    auto_archive_path=auto_archive_path)


def cmd_login(args: argparse.Namespace) -> int:
    if not args.url or not args.user:
        raise ValueError("login requires --url and --user")
    seed = load_private_seed(args)
    if seed is None:
        raise ValueError("login requires --key or --key-file")
    session_file = Path(args.session_file) if args.session_file else default_session_file()
    store = load_session_store(session_file)

    endpoint = parse_endpoint(args.url, seed, tunnel_port=args.tunnel_port)
    try:
        client = ApiClient(endpoint, token=None, user=args.user, private_seed=seed,
                           insecure=args.insecure, crt=args.crt)
        token = client.login()
        store.setdefault("sessions", {})[f"{args.url.rstrip('/')}|{args.user}"] = token
        store["last"] = {"url": args.url.rstrip("/"), "user": args.user}
        save_session_store(session_file, store)
        print(f"Logged in as {args.user} -> {args.url}")
        # Basic authenticated probe
        client.request("GET", "/api/Task", timeout=30)
        print("Session verified.")
        return 0
    finally:
        if endpoint.proxy is not None:
            endpoint.proxy.close()


def resolve_video_meta(src_dir: Path, args: argparse.Namespace) -> dict[str, str]:
    summary_path = src_dir / "summary.json"
    if not summary_path.is_file():
        raise ValueError(f"summary.json is required: {summary_path}")
    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except Exception as e:
        raise ValueError(f"Invalid summary.json: {e}") from e
    if not isinstance(summary, dict):
        raise ValueError("Invalid summary.json: root must be an object")
    name = args.name if getattr(args, "name", None) is not None else (summary.get("name") or src_dir.name)
    author = args.author if getattr(args, "author", None) is not None else (summary.get("author") or "")
    group = args.group if getattr(args, "group", None) is not None else (summary.get("group") or "")
    return {
        "name": str(name),
        "author": str(author),
        "group": str(group),
    }


def cmd_video(args: argparse.Namespace) -> int:
    src_dir = Path(args.dir).resolve()
    if not src_dir.is_dir():
        raise ValueError(f"Not a directory: {src_dir}")
    meta = resolve_video_meta(src_dir, args)
    client, _, _ = build_client(args)
    try:
        if not getattr(args, "force", False):
            existing = fetch_existing_video_keys(client, args.klass)
            key = normalize_video_key(meta["group"], meta["author"], meta["name"])
            if key in existing:
                existing_klass, existing_id = existing[key]
                print(
                    f"Skipped duplicate video: klass={existing_klass} "
                    f"group={key[0]!r} author={key[1]!r} name={key[2]!r} "
                    f"(existing id={existing_id})"
                )
                return 0
        payload, file_paths, meta = build_video_manifest(src_dir, args)
        create_and_upload(client, payload, file_paths, meta, args.workers, str(src_dir))
        return 0
    finally:
        if client.endpoint.proxy is not None:
            client.endpoint.proxy.close()


def cmd_comic(args: argparse.Namespace) -> int:
    archive_path, auto_archive, file_paths, meta = find_archive_or_pack(args)
    client, _, _ = build_client(args)
    try:
        src_dir = Path(args.dir).resolve()
        payload = {
            "type": TASK_COMIC,
            "name": meta.get("name", ""),
            "author": meta.get("author", ""),
            "files": [{
                "path": "comic.tar.xz",
                "size": archive_path.stat().st_size,
                "sha256": sha256_file(archive_path),
            }],
        }
        if getattr(args, "permission", None):
            payload["permission"] = args.permission
        create_and_upload(
            client,
            payload,
            file_paths,
            meta,
            args.workers,
            str(src_dir),
            auto_archive_path=archive_path if auto_archive else None,
        )
        return 0
    finally:
        if client.endpoint.proxy is not None:
            client.endpoint.proxy.close()


def cmd_resume(args: argparse.Namespace) -> int:
    state = load_task_state(args.task_id)
    url = state.get("url")
    user = state.get("user")
    client, _, _ = build_client(args, url=url, user=user)
    try:
        task_id = int(state["task_id"])
        auto_path = Path(state["auto_archive"]) if state.get("auto_archive") else None
        files_state = state.get("files", [])
        upload_task_and_finalize(client, task_id, files_state, args.workers,
                                 auto_archive_path=auto_path)
        return 0
    finally:
        if client.endpoint.proxy is not None:
            client.endpoint.proxy.close()


def cmd_status(args: argparse.Namespace) -> int:
    client, _, _ = build_client(args)
    try:
        if args.task_id is None:
            r = client.request("GET", "/api/Task", timeout=30)
            tasks = r.json()
            if not tasks:
                print("No tasks.")
                return 0
            for t in tasks:
                status = int(jget(t, "status", 0))
                print(
                    f"{jget(t, 'id')}\t{STATUS_NAMES.get(status, status)}\t"
                    f"type={jget(t, 'type')}\t{jget(t, 'name', '')}\t"
                    f"{jget(t, 'uploadedSize', 0)}/{jget(t, 'totalSize', 0)}\t"
                    f"target={jget(t, 'targetId')}"
                )
            return 0

        r = client.request("GET", f"/api/Task/{args.task_id}", timeout=30)
        detail = r.json()
        status = int(jget(detail, "status", 0))
        print(f"Task {jget(detail, 'id')}: {STATUS_NAMES.get(status, status)}")
        print(f"  type={jget(detail, 'type')} klass={jget(detail, 'klass', '')} name={jget(detail, 'name', '')}")
        print(f"  size={jget(detail, 'uploadedSize', 0)}/{jget(detail, 'totalSize', 0)}")
        print(f"  targetId={jget(detail, 'targetId')} error={jget(detail, 'error')}")
        for f in jget(detail, "files", []) or []:
            size = int(jget(f, "size", 0))
            chunk_size = int(jget(detail, "chunkSize", DEFAULT_CHUNK_SIZE) or DEFAULT_CHUNK_SIZE)
            total_chunks = 0 if size <= 0 else (size + chunk_size - 1) // chunk_size
            verified = len(jget(f, "verifiedChipIds", []) or [])
            print(f"  - file {jget(f, 'fileId')}: {jget(f, 'path')} "
                  f"({verified}/{total_chunks} chunks, {size} bytes)")
        return 0
    finally:
        if client.endpoint.proxy is not None:
            client.endpoint.proxy.close()


def cmd_cancel(args: argparse.Namespace) -> int:
    client, _, _ = build_client(args)
    try:
        client.request("DELETE", f"/api/Task/{args.task_id}", timeout=30)
        print(f"Task {args.task_id} canceled.")
        return 0
    finally:
        if client.endpoint.proxy is not None:
            client.endpoint.proxy.close()


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", help="Server base URL: http(s)://... or abyss://host:80")
    common.add_argument("--user", help="Username")
    common.add_argument("--key", help="Base64 Ed25519 private key")
    common.add_argument("--key-file", help="File containing base64 Ed25519 private key")
    common.add_argument("--insecure", action="store_true", help="Disable TLS verification for https://")
    common.add_argument("--crt", help="CA certificate file for https://")
    common.add_argument("--session-file", help="Custom session cache file")
    common.add_argument("--tunnel-port", type=int, default=4096, help="abyss:// tunnel TCP port (default 4096)")

    parser = argparse.ArgumentParser(prog="abyss-upload.py", description="Abyss Task upload client")
    sub = parser.add_subparsers(dest="command", required=True)

    p_login = sub.add_parser("login", parents=[common], help="Login and cache session token")
    p_login.set_defaults(func=cmd_login)

    p_video = sub.add_parser("video", parents=[common], help="Upload a prepared video directory")
    p_video.add_argument("dir", help="Prepared video project directory")
    p_video.add_argument("--klass", required=True, help="Video class (directory under Videos/)")
    p_video.add_argument("--name", help="Video name override")
    p_video.add_argument("--author", help="Video author override")
    p_video.add_argument("--group", help="Video group override")
    p_video.add_argument("--permission", help="Resource permission mask (default rw,--,--)")
    p_video.add_argument("--workers", type=int, default=4, help="Concurrent chunk uploads")
    p_video.add_argument(
        "--force",
        action="store_true",
        help="Upload even if a video with the same group, author, and name already exists in the class",
    )
    p_video.set_defaults(func=cmd_video)

    p_comic = sub.add_parser("comic", parents=[common], help="Pack and upload a comic directory as tar.xz")
    p_comic.add_argument("dir", help="Prepared comic directory")
    p_comic.add_argument("--archive", help="Use/create a specific tar.xz path")
    p_comic.add_argument("--name", help="Comic name override")
    p_comic.add_argument("--author", help="Comic author override")
    p_comic.add_argument("--permission", help="Resource permission mask (default rw,--,--)")
    p_comic.add_argument("--preset", type=int, default=6, help="XZ compression preset (0-9)")
    p_comic.add_argument("--workers", type=int, default=4, help="Concurrent chunk uploads")
    p_comic.set_defaults(func=cmd_comic)

    p_resume = sub.add_parser("resume", parents=[common], help="Resume an interrupted task")
    p_resume.add_argument("task_id", type=int)
    p_resume.add_argument("--workers", type=int, default=4)
    p_resume.set_defaults(func=cmd_resume)

    p_status = sub.add_parser("status", parents=[common], help="Show task list or task detail")
    p_status.add_argument("task_id", type=int, nargs="?")
    p_status.set_defaults(func=cmd_status)

    p_cancel = sub.add_parser("cancel", parents=[common], help="Cancel an upload task")
    p_cancel.add_argument("task_id", type=int)
    p_cancel.set_defaults(func=cmd_cancel)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("\nInterrupted. Use 'resume <task_id>' to continue.", file=sys.stderr)
        return 130
    except ApiError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
