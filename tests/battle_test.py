#!/usr/bin/env python3
"""Viaalink ttyd automated security, compatibility & stress battle-test suite.

Zero external dependencies (Python 3 stdlib only). Runs directly against a
built ttyd binary (default: ./build/ttyd).

Usage:
    python3 tests/battle_test.py [path-to-ttyd]
"""

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import gzip
import json
import os
import re
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time

TTYD = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "./build/ttyd")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def free_port(ipv6=False):
    family = socket.AF_INET6 if ipv6 else socket.AF_INET
    addr = ("::1", 0) if ipv6 else ("127.0.0.1", 0)
    with socket.socket(family, socket.SOCK_STREAM) as s:
        s.bind(addr)
        return s.getsockname()[1]


def has_ipv6_loopback():
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind(("::1", 0))
            return True
    except OSError:
        return False


def get_rss_mb(pid):
    try:
        with open(f"/proc/{pid}/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    kb = int(line.split()[1])
                    return kb / 1024.0
    except OSError:
        pass
    return 0.0


def count_child_pids(ppid):
    children = []
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/stat", "r", encoding="utf-8") as f:
                    stat = f.read()
                rparen = stat.rfind(")")
                fields = stat[rparen + 2:].split()
                state = fields[0]
                parent = int(fields[1])
                if parent == ppid:
                    children.append((int(entry), state))
            except OSError:
                continue
    except OSError:
        pass
    return children


class TtydServer:
    def __init__(self, args, ipv6=False, use_port=True):
        self.ipv6 = ipv6
        self.port = free_port(ipv6=ipv6) if use_port else None
        self.log_file = tempfile.NamedTemporaryFile(prefix="ttyd-battle-", suffix=".log", delete=False)
        self.log_path = self.log_file.name
        if use_port:
            self.cmd = [TTYD, "-p", str(self.port)] + list(args)
        else:
            self.cmd = [TTYD] + list(args)
        self.proc = None

    def __enter__(self):
        self.proc = subprocess.Popen(
            self.cmd,
            stdout=self.log_file,
            stderr=subprocess.STDOUT,
        )
        host = "::1" if self.ipv6 else "127.0.0.1"
        family = socket.AF_INET6 if self.ipv6 else socket.AF_INET
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise AssertionError(f"ttyd exited early (rc={self.proc.returncode}):\n{self.log()}")
            try:
                with socket.socket(family, socket.SOCK_STREAM) as s:
                    s.settimeout(0.2)
                    if s.connect_ex((host, self.port)) == 0:
                        return self
            except OSError:
                pass
            time.sleep(0.05)
        raise AssertionError(f"ttyd did not listen on {host}:{self.port}:\n{self.log()}")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        try:
            self.log_file.close()
        except OSError:
            pass
        try:
            os.unlink(self.log_path)
        except OSError:
            pass

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def log(self):
        try:
            with open(self.log_path, "rb") as f:
                return f.read().decode("utf-8", "replace")
        except OSError:
            return ""


def http_request(port, method="GET", path="/", headers=None, host="127.0.0.1", ipv6=False, use_ssl=False):
    addr = (host, port)
    raw = socket.create_connection(addr, timeout=5)
    if use_ssl:
        ctx = ssl._create_unverified_context()
        s = ctx.wrap_socket(raw, server_hostname=host)
    else:
        s = raw
    host_hdr = f"[{host}]:{port}" if ipv6 else f"{host}:{port}"
    hdrs = f"{method} {path} HTTP/1.1\r\nHost: {host_hdr}\r\nConnection: close\r\n"
    for k, v in (headers or {}).items():
        hdrs += f"{k}: {v}\r\n"
    s.sendall((hdrs + "\r\n").encode("latin1"))

    data = b""
    s.settimeout(3.0)
    while True:
        try:
            chunk = s.recv(65536)
        except socket.timeout:
            break
        if not chunk:
            break
        data += chunk
        if b"\r\n\r\n" in data:
            head, _, body = data.partition(b"\r\n\r\n")
            if method == "HEAD":
                # Wait briefly to verify no unexpected body arrives
                s.settimeout(0.3)
                try:
                    extra = s.recv(4096)
                    if extra:
                        data += extra
                except socket.timeout:
                    pass
                break
            cl = -1
            for line in head.decode("latin1").split("\r\n")[1:]:
                if line.lower().startswith("content-length:"):
                    cl = int(line.split(":", 1)[1].strip())
            if cl >= 0 and len(body) >= cl:
                break
    s.close()

    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode("latin1").split("\r\n")
    status_line = lines[0]
    hmap = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            hmap[k.strip().lower()] = v.strip()
    return status_line, hmap, body


class WSClient:
    def __init__(self, sock, initial_buf=b""):
        self.sock = sock
        self.buf = bytearray(initial_buf)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def send_frame(self, opcode, payload, fin=True):
        b0 = (0x80 if fin else 0) | (opcode & 0x0F)
        mask = os.urandom(4)
        n = len(payload)
        if n < 126:
            hdr = struct.pack("!BB", b0, 0x80 | n)
        elif n < 65536:
            hdr = struct.pack("!BBH", b0, 0x80 | 126, n)
        else:
            hdr = struct.pack("!BBQ", b0, 0x80 | 127, n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(hdr + mask + masked)

    def send_binary(self, payload, fin=True):
        self.send_frame(0x2, payload, fin=fin)

    def spawn(self, columns=80, rows=24, auth_token=None):
        obj = {"columns": columns, "rows": rows}
        if auth_token is not None:
            obj["AuthToken"] = auth_token
        self.send_binary(json.dumps(obj).encode("utf-8"))

    def send_input(self, text):
        data = text.encode("utf-8") if isinstance(text, str) else text
        self.send_binary(b"0" + data)

    def send_resize(self, cols, rows):
        payload = b"1" + json.dumps({"columns": cols, "rows": rows}).encode("utf-8")
        self.send_binary(payload)

    def _recv_exact(self, n, timeout):
        deadline = time.monotonic() + timeout
        while len(self.buf) < n:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise socket.timeout("timed out reading ws bytes")
            self.sock.settimeout(rem)
            chunk = self.sock.recv(max(4096, n - len(self.buf)))
            if not chunk:
                raise EOFError("ws socket closed")
            self.buf.extend(chunk)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def recv_frame(self, timeout=2.0):
        b0, b1 = self._recv_exact(2, timeout)
        opcode = b0 & 0x0F
        masked = (b1 & 0x80) != 0
        length = b1 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", self._recv_exact(2, timeout))
        elif length == 127:
            (length,) = struct.unpack("!Q", self._recv_exact(8, timeout))
        mask_key = self._recv_exact(4, timeout) if masked else None
        payload = self._recv_exact(length, timeout) if length else b""
        if mask_key:
            payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        # Respond to pings automatically
        if opcode == 0x9:
            self.send_frame(0xA, payload)
        return opcode, payload

    def drain_output(self, duration=0.5, until_bytes=None):
        deadline = time.monotonic() + duration
        out = bytearray()
        closed = False
        close_code = None
        while time.monotonic() < deadline:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            try:
                opcode, payload = self.recv_frame(timeout=min(0.25, rem))
            except socket.timeout:
                continue
            except (EOFError, OSError):
                closed = True
                break
            if opcode == 0x8:
                closed = True
                if len(payload) >= 2:
                    (close_code,) = struct.unpack("!H", payload[:2])
                break
            if opcode in (0x1, 0x2) and payload:
                if payload[0:1] == b"0":
                    out.extend(payload[1:])
                else:
                    out.extend(payload)
                if until_bytes is not None and until_bytes in out:
                    break
        return bytes(out), closed, close_code


def ws_connect(port, path="/ws", origin=None, host_header=None, authorization=None,
               subproto="tty", connect_host="127.0.0.1", ipv6=False, use_ssl=False):
    raw = socket.create_connection((connect_host, port), timeout=5)
    if use_ssl:
        ctx = ssl._create_unverified_context()
        s = ctx.wrap_socket(raw, server_hostname=connect_host)
    else:
        s = raw
    default_host = f"[{connect_host}]:{port}" if ipv6 else f"{connect_host}:{port}"
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host_header or default_host}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        + (f"Origin: {origin}\r\n" if origin else "")
        + (f"Authorization: {authorization}\r\n" if authorization else "")
        + f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        + (f"Sec-WebSocket-Protocol: {subproto}\r\n" if subproto else "")
        + "\r\n"
    )
    s.sendall(req.encode("latin1"))
    resp = b""
    s.settimeout(5.0)
    while b"\r\n\r\n" not in resp:
        try:
            chunk = s.recv(4096)
        except OSError:
            break
        if not chunk:
            break
        resp += chunk
    head, _, rest = resp.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode("latin1") if head else ""
    return WSClient(s, rest), status_line


# ---------------------------------------------------------------------------
# Security & Protocol Regression Tests (Wave 1)
# ---------------------------------------------------------------------------

def test_01_credential_not_logged():
    """#1611: --credential user:secret must never log plaintext or base64 secret."""
    secret = "SuperSecretViaalinkPw99!"
    cred = f"admin:{secret}"
    b64 = base64.b64encode(cred.encode()).decode()
    with TtydServer(["-i", "127.0.0.1", "-c", cred, "/bin/sh"]) as srv:
        time.sleep(0.2)
        logs = srv.log()
        assert secret not in logs, f"plaintext secret leaked in logs:\n{logs}"
        assert b64 not in logs, f"base64 credential leaked in logs:\n{logs}"
        assert "basic auth: enabled" in logs, f"expected 'basic auth: enabled' in logs:\n{logs}"
        assert re.search(r"(listening on|server started)", logs, re.I), (
            f"Viaalink CLI readiness regex no longer matches logs:\n{logs}"
        )


def test_02_ws_auth_preauth_leak_and_token_flow():
    """#1599 + #1580: Block pre-auth leaks, support Safari token flow + Basic auth."""
    cred = "viauser:ViaPass42!"
    b64 = base64.b64encode(cred.encode()).decode()
    with TtydServer(["-W", "-i", "127.0.0.1", "-c", cred, "/bin/sh"]) as srv:
        # 1. HTTP without auth -> 401
        st, _, _ = http_request(srv.port, "GET", "/")
        assert "401" in st, f"expected 401 on GET /, got {st}"
        st, _, _ = http_request(srv.port, "GET", "/token")
        assert "401" in st, f"expected 401 on GET /token, got {st}"

        # 2. HTTP /token with valid Basic auth -> 200 with token
        st, _, body = http_request(srv.port, "GET", "/token", headers={"Authorization": f"Basic {b64}"})
        assert "200" in st, f"expected 200 on GET /token, got {st}"
        token = json.loads(body.decode())["token"]
        assert token == b64

        # 3. WS with wrong Basic auth -> rejected at handshake
        wrong_b64 = base64.b64encode(b"viauser:WrongPass").decode()
        ws, st = ws_connect(srv.port, authorization=f"Basic {wrong_b64}")
        assert "101" not in st, f"wrong Basic auth accepted: {st}"
        ws.close()

        # 4. WS with malformed short Authorization header -> rejected at handshake
        ws, st = ws_connect(srv.port, authorization="bad")
        assert "101" not in st, f"short Authorization header accepted: {st}"
        ws.close()

        # 5. WS without Authorization header (Safari/WebKit): ZERO pre-auth leak!
        ws, st = ws_connect(srv.port)
        assert "101" in st, f"Safari token-auth WS upgrade rejected: {st}"
        pre_out, closed, _ = ws.drain_output(duration=0.4)
        assert pre_out == b"", f"PRE-AUTH LEAK! received {pre_out!r} before authentication"
        assert not closed, "unauthenticated socket closed prematurely before JSON_DATA"
        # Sending INPUT without authenticating must fail closed
        ws.send_input("echo SHOULD_NEVER_RUN\n")
        after_out, closed, _ = ws.drain_output(duration=0.8)
        assert b"SHOULD_NEVER_RUN" not in after_out, f"pre-auth command ran! {after_out!r}"
        assert closed, "connection stayed open after unauthenticated INPUT"
        ws.close()

        # 6. WS without Authorization header + wrong AuthToken -> closed 1008 & token NOT logged
        bad_tok = "LEAK_CANARY_TOKEN_XYZ"
        ws, st = ws_connect(srv.port)
        assert "101" in st, st
        ws.spawn(auth_token=bad_tok)
        out, closed, code = ws.drain_output(duration=1.0)
        assert closed, "wrong AuthToken did not close connection"
        assert code in (1008, None), f"unexpected close code {code}"
        assert out == b"", f"unexpected data on bad AuthToken: {out!r}"
        ws.close()
        assert bad_tok not in srv.log(), "failed AuthToken was logged (#1599 regression)!"

        # 7. WS without Authorization header + invalid JSON -> closed cleanly, no crash
        ws, st = ws_connect(srv.port)
        assert "101" in st, st
        ws.send_binary(b"{broken_json")
        _, closed, _ = ws.drain_output(duration=0.8)
        assert closed, "invalid JSON_DATA did not close unauthenticated WS"
        assert srv.alive()
        ws.close()

        # 8. WS without Authorization header + valid AuthToken -> works!
        ws, st = ws_connect(srv.port)
        assert "101" in st, st
        ws.spawn(auth_token=token)
        ws.send_input("printf 'TOKEN_%s_OK\\n' AUTH\n")
        out, _, _ = ws.drain_output(duration=2.0, until_bytes=b"TOKEN_AUTH_OK")
        assert b"TOKEN_AUTH_OK" in out, f"token auth failed to run shell: {out!r}"
        ws.close()

        # 9. WS with valid Basic auth (case-insensitive 'basic ') + empty JSON_DATA -> works!
        ws, st = ws_connect(srv.port, authorization=f"basic {b64}")
        assert "101" in st, f"case-insensitive Basic auth rejected: {st}"
        ws.spawn()  # no AuthToken needed when Basic header was valid
        ws.send_input("printf 'BASIC_%s_OK\\n' AUTH\n")
        out, _, _ = ws.drain_output(duration=2.0, until_bytes=b"BASIC_AUTH_OK")
        assert b"BASIC_AUTH_OK" in out, f"Basic-only WS auth failed: {out!r}"
        ws.close()


def test_03_exact_ws_path_and_url_arg_cleanup():
    """#1585 / #1612: Require exact WebSocket path match and free pss->args."""
    with TtydServer(["-W", "-i", "127.0.0.1", "--base-path", "/asde/terminal", "--url-arg", "/bin/sh"]) as srv:
        bad_paths = [
            "/",
            "/asde/",
            "/asde/terminal",
            "/asde/terminal/",
            "/asde/terminal/w",
            "/asde/terminal/wsx",
            "/asde/terminal/ws/",
        ]
        for p in bad_paths:
            ws, st = ws_connect(srv.port, path=p)
            assert "101" not in st, f"illegal ws path accepted: {p} -> {st}"
            ws.close()

        # Exact path accepted; hammer --url-arg connect/close to exercise pss->args free
        for i in range(25):
            ws, st = ws_connect(srv.port, path=f"/asde/terminal/ws?arg=--target=s{i}&arg=--session=t{i}")
            assert "101" in st, f"exact ws path rejected on iter {i}: {st}"
            ws.close()
        assert srv.alive()


def test_04_ws_zero_len_fragment_and_size_cap():
    """#1593 / #1544 / #1574: Zero-length fragment no crash; >1MiB message closed."""
    with TtydServer(["-W", "-i", "127.0.0.1", "/bin/sh"]) as srv:
        # Zero-length first fragment followed by legal continuation
        ws, st = ws_connect(srv.port)
        assert "101" in st, st
        ws.spawn()
        ws.drain_output(duration=0.4)
        ws.send_frame(0x2, b"", fin=False)
        time.sleep(0.2)
        assert srv.alive(), "server crashed on zero-length first WS fragment!"
        ws.send_frame(0x0, b"0printf 'ZERO_%s_OK\\n' FRAG\n", fin=True)
        out, _, _ = ws.drain_output(duration=2.0, until_bytes=b"ZERO_FRAG_OK")
        assert b"ZERO_FRAG_OK" in out, f"connection broken after zero-length fragment: {out!r}"
        ws.close()

        # Oversized fragmented message (> 1 MiB) must be closed with 1009 / EOF
        ws, st = ws_connect(srv.port)
        assert "101" in st, st
        ws.spawn()
        ws.drain_output(duration=0.3)
        chunk = b"0" + (b"A" * 65535)
        closed = False
        sent = 0
        try:
            ws.send_frame(0x2, chunk, fin=False)
            sent += len(chunk)
            while sent < 8 * 1024 * 1024:
                ws.send_frame(0x0, chunk, fin=False)
                sent += len(chunk)
                ws.sock.settimeout(0.01)
                try:
                    d = ws.sock.recv(4096)
                    if d == b"" or (d and (d[0] & 0x0F) == 0x8):
                        closed = True
                        break
                except socket.timeout:
                    pass
                except OSError:
                    closed = True
                    break
        except OSError:
            closed = True
        ws.close()
        assert closed, f"oversized WS message was never closed after {sent} bytes"
        assert sent <= 4 * 1024 * 1024, f"message cap triggered too late ({sent} bytes)"
        assert srv.alive(), "server crashed during WS flood"
        # Server must still accept new clients
        ws2, st2 = ws_connect(srv.port)
        assert "101" in st2, st2
        ws2.close()


def test_05_malformed_json_resize_and_init():
    """#1545: Malformed JSON in JSON_DATA and RESIZE_TERMINAL must not crash ttyd."""
    with TtydServer(["-W", "-i", "127.0.0.1", "/bin/sh"]) as srv:
        ws, st = ws_connect(srv.port)
        assert "101" in st, st
        ws.send_binary(b"{invalid_init_json")
        time.sleep(0.2)
        assert srv.alive(), "server crashed on invalid JSON_DATA"
        ws.close()

        ws, st = ws_connect(srv.port)
        assert "101" in st, st
        ws.spawn()
        ws.drain_output(duration=0.3)
        for bad in [b"1{bad", b"1", b"1null", b"1[]", b"1{\"columns\":\"x\"}"]:
            ws.send_binary(bad)
        time.sleep(0.2)
        assert srv.alive(), "server crashed on malformed RESIZE_TERMINAL"
        ws.send_input("printf 'RESIZE_%s_OK\\n' TEST\n")
        out, _, _ = ws.drain_output(duration=2.0, until_bytes=b"RESIZE_TEST_OK")
        assert b"RESIZE_TEST_OK" in out, f"shell unusable after malformed resize: {out!r}"
        ws.close()


def test_06_deny_framing_opt_in():
    """#1610: --deny-framing (-F) sends anti-framing headers only when enabled."""
    with TtydServer(["-i", "127.0.0.1", "/bin/sh"]) as srv:
        st, hdrs, _ = http_request(srv.port, "GET", "/")
        assert "200" in st, st
        assert "x-frame-options" not in hdrs, f"unexpected XFO without -F: {hdrs}"
        assert "content-security-policy" not in hdrs, f"unexpected CSP without -F: {hdrs}"

    with TtydServer(["-i", "127.0.0.1", "-F", "-c", "u:p", "/bin/sh"]) as srv:
        # Check 401 response
        st, hdrs, _ = http_request(srv.port, "GET", "/")
        assert "401" in st, st
        assert hdrs.get("x-frame-options") == "DENY", hdrs
        assert hdrs.get("content-security-policy") == "frame-ancestors 'none'", hdrs

        # Check 200 / and /token
        b64 = base64.b64encode(b"u:p").decode()
        for path in ["/", "/token"]:
            st, hdrs, _ = http_request(srv.port, "GET", path, headers={"Authorization": f"Basic {b64}"})
            assert "200" in st, f"{path}: {st}"
            assert hdrs.get("x-frame-options") == "DENY", f"{path}: {hdrs}"
            assert hdrs.get("content-security-policy") == "frame-ancestors 'none'", f"{path}: {hdrs}"


def test_07_head_requests_omit_body():
    """#1613: HEAD / and HEAD /token return Content-Length header with 0-byte body."""
    with TtydServer(["-i", "127.0.0.1", "/bin/sh"]) as srv:
        for path in ["/", "/token"]:
            st, hdrs, body = http_request(srv.port, "HEAD", path)
            assert "200" in st, f"HEAD {path}: {st}"
            assert int(hdrs.get("content-length", "0")) > 0, f"HEAD {path} missing Content-Length: {hdrs}"
            assert len(body) == 0, f"HEAD {path} returned {len(body)} body bytes!"

        st, hdrs, body = http_request(srv.port, "GET", "/")
        assert "200" in st, st
        assert len(body) == int(hdrs["content-length"]), "GET / body length mismatch"


def test_08_origin_check_ipv4_and_ipv6():
    """#1609 / #1592: Origin check enforces same-origin on IPv4 and bracketed IPv6."""
    with TtydServer(["-O", "-i", "127.0.0.1", "/bin/sh"]) as srv:
        ws, st = ws_connect(srv.port, origin=f"http://127.0.0.1:{srv.port}")
        assert "101" in st, f"IPv4 same-origin rejected: {st}"
        ws.close()

        ws, st = ws_connect(srv.port, origin=f"http://evil.example:{srv.port}")
        assert "101" not in st, f"IPv4 cross-origin accepted: {st}"
        ws.close()

        ws, st = ws_connect(srv.port, origin=None)
        assert "101" not in st, f"missing Origin accepted with -O: {st}"
        ws.close()

    if has_ipv6_loopback():
        with TtydServer(["-O", "-6", "-i", "::1", "/bin/sh"], ipv6=True) as srv:
            ws, st = ws_connect(
                srv.port,
                origin=f"http://[::1]:{srv.port}",
                connect_host="::1",
                ipv6=True,
            )
            assert "101" in st, f"IPv6 bracketed same-origin rejected (#1609): {st}"
            ws.close()

            ws, st = ws_connect(
                srv.port,
                origin=f"http://evil.example:{srv.port}",
                connect_host="::1",
                ipv6=True,
            )
            assert "101" not in st, f"IPv6 cross-origin accepted: {st}"
            ws.close()


def test_09_ssl_rejects_plaintext_upgrade():
    """#1550: TLS-enabled ttyd rejects plaintext WS upgrades while allowing WSS."""
    if not shutil.which("openssl"):
        print("  (skipping TLS test: openssl CLI not installed)")
        return
    with tempfile.TemporaryDirectory(prefix="ttyd-tls-") as tmp:
        cert = os.path.join(tmp, "cert.pem")
        key = os.path.join(tmp, "key.pem")
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", key, "-out", cert, "-days", "1", "-subj", "/CN=localhost",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        with TtydServer(["-W", "-i", "127.0.0.1", "-S", "-C", cert, "-K", key, "/bin/sh"]) as srv:
            # Plaintext WS upgrade on SSL port must be refused
            ws, st = ws_connect(srv.port, use_ssl=False)
            assert "101" not in st, f"plaintext WS upgrade accepted on SSL port! {st}"
            ws.close()

            # Encrypted WSS upgrade must succeed
            ws, st = ws_connect(srv.port, use_ssl=True)
            assert "101" in st, f"WSS upgrade failed: {st}"
            ws.spawn()
            ws.send_input("printf 'TLS_%s_OK\\n' WSS\n")
            out, _, _ = ws.drain_output(duration=2.0, until_bytes=b"TLS_WSS_OK")
            assert b"TLS_WSS_OK" in out, f"WSS session failed: {out!r}"
            ws.close()


def test_10_html_blocks_url_security_options():
    """#1605: Embedded frontend includes URL option blocklist and fontFamily guard."""
    with TtydServer(["-i", "127.0.0.1", "/bin/sh"]) as srv:
        st, hdrs, body = http_request(srv.port, "GET", "/", headers={"Accept-Encoding": "identity"})
        assert "200" in st, st
        if hdrs.get("content-encoding") == "gzip":
            body = gzip.decompress(body)
        text = body.decode("utf-8", "replace")
        assert "ignoring client option from URL" in text, "#1605 URL blocklist missing from served HTML"
        assert "ignoring invalid fontFamily from URL" in text, "#1605 fontFamily guard missing from served HTML"


def test_11_option_like_command_args_no_segfault():
    """#1576: Command ending in option-like flag ('/bin/sh -i') must not segfault."""
    # Unpatched static musl ttyd segfaulted (SIGSEGV = -11 / 139) in calc_command_start.
    port = free_port()
    try:
        res = subprocess.run(
            [TTYD, "-p", str(port), "-W", "-i", "127.0.0.1", "/bin/sh", "-i"],
            capture_output=True,
            timeout=1.5,
        )
        assert res.returncode not in (-signal.SIGSEGV, 139, -signal.SIGABRT, 134), (
            f"ttyd crashed with signal on option-like arg (rc={res.returncode}): {res.stderr}"
        )
    except subprocess.TimeoutExpired:
        # On glibc, getopt_long stops before '/bin/sh -i' so ttyd starts cleanly without crashing.
        pass

    # With '--' separator, '/bin/sh -i' starts and runs cleanly.
    with TtydServer(["-W", "-i", "127.0.0.1", "--", "/bin/sh", "-i"]) as srv:
        ws, st = ws_connect(srv.port)
        assert "101" in st, st
        ws.spawn()
        ws.send_input("printf 'OPT_%s_OK\\n' ARG\n")
        out, _, _ = ws.drain_output(duration=2.0, until_bytes=b"OPT_ARG_OK")
        assert b"OPT_ARG_OK" in out, f"shell with -- /bin/sh -i failed: {out!r}"
        ws.close()


def test_12_slow_http_headers_do_not_stall_pool():
    """#1602: 20 partial HTTP header connections must not stall normal requests."""
    with TtydServer(["-i", "127.0.0.1", "/bin/sh"]) as srv:
        slow_socks = []
        try:
            for _ in range(20):
                s = socket.create_connection(("127.0.0.1", srv.port), timeout=2)
                s.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Slow: ")
                slow_socks.append(s)
            t0 = time.monotonic()
            st, _, _ = http_request(srv.port, "GET", "/token")
            elapsed = time.monotonic() - t0
            assert "200" in st, st
            assert elapsed < 1.5, f"GET /token stalled for {elapsed:.2f}s under 20 slow headers"
        finally:
            for s in slow_socks:
                try:
                    s.close()
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# Viaalink CLI Exact Compatibility Test
# ---------------------------------------------------------------------------

def test_13_viaalink_cli_exact_invocation():
    """Verify exact flag layout passed by Viaalink CLI modules/ttyd/scripts/api.ts."""
    with tempfile.TemporaryDirectory(prefix="viaalink-cwd-") as tmp_cwd:
        port = free_port()
        pw = "ViaalinkCliSecret77"
        cred = f"admin:{pw}"
        b64 = base64.b64encode(cred.encode()).decode()
        wrapper = os.path.join(tmp_cwd, "wrapper.sh")
        with open(wrapper, "w", encoding="utf-8") as f:
            f.write(
                "#!/bin/sh\n"
                "echo \"VIA_CWD=$(pwd) VIA_SES=$ASD_TTYD_SESSION VIA_CI=$CI VIA_ARGS=$*\"\n"
                "exec /bin/sh\n"
            )
        os.chmod(wrapper, 0o755)

        args = [
            "-W",
            "--base-path", "/asde/terminal",
            "--url-arg",
            "--cwd", tmp_cwd,
            "--interface", "127.0.0.1",
            "--port", str(port),
            "-c", cred,
            "env",
            "ASD_TTYD_SESSION=1",
            "CI=false",
            "ASD_NON_INTERACTIVE=0",
            "ASD_NO_PROMPT=0",
            wrapper,
        ]
        srv = TtydServer(args, use_port=False)
        srv.port = port
        with srv:
            # Verify no password in logs
            assert pw not in srv.log(), "Viaalink CLI password leaked in logs!"
            # Verify /asde/terminal -> 302 /asde/terminal/
            st, hdrs, _ = http_request(
                port, "GET", "/asde/terminal", headers={"Authorization": f"Basic {b64}"}
            )
            assert "302" in st and hdrs.get("location") == "/asde/terminal/", f"redirect failed: {st} {hdrs}"
            # Verify /asde/terminal/token
            st, _, body = http_request(
                port, "GET", "/asde/terminal/token", headers={"Authorization": f"Basic {b64}"}
            )
            assert "200" in st
            tok = json.loads(body.decode())["token"]
            assert tok == b64
            # Verify WS with Viaalink --target and --session URL args
            ws, st = ws_connect(
                port,
                path="/asde/terminal/ws?arg=--target=svc-api&arg=--session=shell-svc-api",
                authorization=f"Basic {b64}",
            )
            assert "101" in st, st
            ws.spawn(auth_token=tok)
            out, _, _ = ws.drain_output(duration=3.0, until_bytes=b"VIA_ARGS=--target=svc-api --session=shell-svc-api")
            expected = f"VIA_CWD={tmp_cwd} VIA_SES=1 VIA_CI=false VIA_ARGS=--target=svc-api --session=shell-svc-api".encode()
            assert expected in out, f"Viaalink CLI session output mismatch:\nexpected: {expected!r}\ngot: {out!r}"
            ws.close()


# ---------------------------------------------------------------------------
# Concurrency, Throughput & Clean-Shutdown Battle Tests
# ---------------------------------------------------------------------------

def test_14_50_concurrent_sessions_stress():
    """Battle test: 50 concurrent WS terminal sessions echo, seq 1..500, resize, exit."""
    num_sessions = 50

    def run_session(port, idx):
        ws, st = ws_connect(port, path=f"/ws?arg=s{idx}")
        if "101" not in st:
            ws.close()
            raise AssertionError(f"session {idx}: handshake failed: {st}")
        try:
            ws.spawn(columns=80, rows=24)
            ws.send_resize(120, 40)
            start_tag = f"S{idx}_START"
            end_tag = f"S{idx}_DONE"
            ws.send_input(
                f"printf 'S%s_START ARG=%s\\n' {idx} \"$1\" && seq 1 500 && printf 'S%s_DONE\\n' {idx}\n"
            )
            out, _, _ = ws.drain_output(duration=20.0, until_bytes=end_tag.encode())
            norm = out.replace(b"\r\n", b"\n")
            if (
                f"{start_tag} ARG=s{idx}".encode() not in norm
                or b"\n500\n" not in norm
                or end_tag.encode() not in norm
            ):
                raise AssertionError(f"session {idx}: missing expected output (len={len(out)})")
            ws.send_input("exit\n")
            ws.drain_output(duration=2.0)
        finally:
            ws.close()
        return idx

    with TtydServer(["-W", "-i", "127.0.0.1", "--url-arg", "--", "/bin/sh", "-s", "--"]) as srv:
        t0 = time.monotonic()
        total = 0
        # Run 2 back-to-back waves of 50 concurrent sessions (100 total) to exercise
        # PTY fd reuse and verify #1573 (no EAGAIN stalls) and #1585 (no arg leaks).
        for wave in range(2):
            with ThreadPoolExecutor(max_workers=num_sessions) as pool:
                futs = [pool.submit(run_session, srv.port, wave * num_sessions + i) for i in range(num_sessions)]
                for fut in as_completed(futs):
                    fut.result()
                    total += 1
        elapsed = time.monotonic() - t0
        assert total == num_sessions * 2
        assert srv.alive(), "server died during 50-session concurrency stress test"
        time.sleep(0.5)
        rss = get_rss_mb(srv.proc.pid)
        print(f"  ({total}/{total} sessions across 2x{num_sessions} waves passed in {elapsed:.2f}s, server RSS={rss:.1f} MiB)")
        assert rss < 128.0, f"server RSS too high after {total} sessions: {rss:.1f} MiB"


def test_15_high_output_stream_backpressure_and_clean_exit():
    """#1598 + #1573: 50k-line flood with pause/resume, RSS check, SIGTERM & 0 zombies."""
    with TtydServer(["-W", "-i", "127.0.0.1", "/bin/sh"]) as srv:
        ws, st = ws_connect(srv.port)
        assert "101" in st, st
        ws.spawn(columns=120, rows=40)
        ws.drain_output(duration=0.3)

        # Trigger 50,000 lines (~1.4 MiB) of high-speed PTY output + dynamic marker
        ws.send_input('yes "VIAALINK_FLOOD_0123456789" | head -n 50000; printf "STREAM_%s_DONE\\n" 999\n')

        # Exercise PAUSE ('2') / RESUME ('3') backpressure mid-stream (#1598)
        def toggle_flow():
            for _ in range(5):
                time.sleep(0.05)
                try:
                    ws.send_binary(b"2")  # PAUSE
                    time.sleep(0.02)
                    ws.send_binary(b"3")  # RESUME
                    ws.send_binary(b"3")  # duplicate RESUME while chunk may be pending
                except OSError:
                    break

        t = threading.Thread(target=toggle_flow, daemon=True)
        t.start()
        out, _, _ = ws.drain_output(duration=25.0, until_bytes=b"STREAM_999_DONE")
        t.join(timeout=2.0)

        assert b"STREAM_999_DONE" in out, f"PTY stalled during 50k-line flood (received {len(out)} bytes)"
        assert len(out) >= 1_000_000, f"expected >=1MB flood output, only got {len(out)} bytes"
        rss = get_rss_mb(srv.proc.pid)
        print(f"  (50k-line flood received {len(out):,} bytes, server RSS={rss:.1f} MiB)")
        assert rss < 128.0, f"RSS exceeded ceiling during high-output flood: {rss:.1f} MiB"

        ws.close()
        time.sleep(0.4)
        children = count_child_pids(srv.proc.pid)
        assert not children, f"lingering/zombie child processes after WS close: {children}"

        # Verify clean SIGTERM shutdown
        srv.stop()
        assert srv.proc.returncode is not None, "ttyd did not exit on SIGTERM"


def test_16_unknown_uid_fails_closed():
    """#1600: --uid without --gid fails closed on unknown uid instead of running as root."""
    port = free_port()
    res = subprocess.run(
        [TTYD, "-p", str(port), "-i", "127.0.0.1", "--uid", "999999", "/bin/sh"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert res.returncode != 0, "expected non-zero exit for unknown --uid"
    assert "unknown uid" in (res.stderr + res.stdout).lower(), (
        f"expected 'unknown uid' error, got: {res.stderr!r} {res.stdout!r}"
    )


def test_17_wave2_frontend_bundle_features():
    """Wave 2 (#1597, #1531, #1595/#1561/#1530, #1606, #1518/#1549/#1565, #1536): verify embedded frontend."""
    with TtydServer(["-i", "127.0.0.1", "/bin/sh"]) as srv:
        st, hdrs, body = http_request(srv.port, "GET", "/", headers={"Accept-Encoding": "identity"})
        assert "200" in st, st
        if hdrs.get("content-encoding") == "gzip":
            body = gzip.decompress(body)
        text = body.decode("utf-8", "replace")
        for needle, label in [
            ("viewport-fit=cover", "#1597 viewport-fit=cover"),
            ("safe-area-inset-top", "#1597 safe-area inset CSS"),
            ("visualViewport", "#1531 visualViewport mobile resize sync"),
            ("Remote requests a file", "#1606 cancellable ZMODEM modal"),
            ("refusing oversized ZMODEM offer", "#1606 ZMODEM offer size cap"),
            ("Reconnecting in", "#1536 exponential backoff overlay"),
            ("visibilitychange", "#1536 tab-wake reconnect"),
            ("clipboard", "#1518/#1549/#1565 modern clipboard provider"),
        ]:
            assert needle in text, f"{label} missing from served HTML"


def test_18_pixel_window_size_validation():
    """#1560 (hardened): forward valid ws_xpixel/ws_ypixel, reject negative/overflow, clear stale on resize."""
    query_cmd = (
        "python3 -c 'import fcntl,struct,termios;"
        "r,c,x,y=struct.unpack(\"HHHH\",fcntl.ioctl(0,termios.TIOCGWINSZ,b\"\\0\"*8));"
        "print(f\"WINSZ={c}x{r}:{x}x{y}\")'\n"
    )
    with TtydServer(["-i", "127.0.0.1", "-W", "/bin/sh"]) as srv:
        # 1. Valid initial xpixel/ypixel + resize update + resize clearing stale pixel dimensions
        ws, st = ws_connect(srv.port, path="/ws")
        assert "101" in st, st
        ws.send_binary(json.dumps({"columns": 100, "rows": 30, "xpixel": 1200, "ypixel": 720}).encode())
        ws.send_input(query_cmd)
        out, _, _ = ws.drain_output(duration=3.0, until_bytes=b"WINSZ=100x30:1200x720")
        assert b"WINSZ=100x30:1200x720" in out, f"initial pixel size not forwarded: {out!r}"

        # Resize with negative/overflow pixel values must NOT wrap to 65535/4464 (resets to 0x0)
        ws.send_binary(b"1" + json.dumps({"columns": 90, "rows": 25, "xpixel": -1, "ypixel": 70000}).encode())
        time.sleep(0.05)
        ws.send_input(query_cmd)
        out2, _, _ = ws.drain_output(duration=3.0, until_bytes=b"WINSZ=90x25:0x0")
        assert b"WINSZ=90x25:0x0" in out2, f"invalid pixel size wrapped instead of rejecting: {out2!r}"

        # Resize with valid pixel values then resize omitting pixel values must clear stale pixels
        ws.send_binary(b"1" + json.dumps({"columns": 110, "rows": 35, "xpixel": 1600, "ypixel": 900}).encode())
        time.sleep(0.05)
        ws.send_input(query_cmd)
        out3, _, _ = ws.drain_output(duration=3.0, until_bytes=b"WINSZ=110x35:1600x900")
        assert b"WINSZ=110x35:1600x900" in out3, f"resize pixel size failed: {out3!r}"

        ws.send_binary(b"1" + json.dumps({"columns": 80, "rows": 24}).encode())
        time.sleep(0.05)
        ws.send_input(query_cmd)
        out4, _, _ = ws.drain_output(duration=3.0, until_bytes=b"WINSZ=80x24:0x0")
        assert b"WINSZ=80x24:0x0" in out4, f"stale pixel size was not cleared on resize: {out4!r}"
        ws.close()


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def main():
    if not os.path.isfile(TTYD) or not os.access(TTYD, os.X_OK):
        print(f"ERROR: ttyd binary not found or not executable: {TTYD}", file=sys.stderr)
        return 2

    ver = subprocess.run([TTYD, "--version"], capture_output=True, text=True)
    print(f"=== Viaalink ttyd Battle-Test Suite ===")
    print(f"Binary:  {TTYD}")
    print(f"Version: {(ver.stdout or ver.stderr).strip()}")
    print()

    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = 0
    failed = []
    t_all = time.monotonic()
    for fn in tests:
        t0 = time.monotonic()
        try:
            fn()
            dt = time.monotonic() - t0
            print(f"PASS  {fn.__name__} ({dt:.2f}s)")
            passed += 1
        except Exception as exc:  # noqa: BLE001
            dt = time.monotonic() - t0
            print(f"FAIL  {fn.__name__} ({dt:.2f}s): {exc}")
            failed.append((fn.__name__, str(exc)))

    total_dt = time.monotonic() - t_all
    print(f"\n=== Summary: {passed}/{len(tests)} passed in {total_dt:.2f}s ===")
    if failed:
        for name, err in failed:
            print(f"  - {name}: {err}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
