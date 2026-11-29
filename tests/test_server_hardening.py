"""L1/L3 hardening tests: hermetic server on ephemeral port + isolated temp DB.

The live :8161 unit is a standing service and is never touched; these tests
boot the same code with CHRONICLE_VAULT_DB pointed at a temp file.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import server as vault_server


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture()
def live():
    tmp = Path(tempfile.mkdtemp(prefix="vault-harden-"))
    db = tmp / "test_vault.db"
    port = _free_port()
    env = dict(os.environ, CHRONICLE_VAULT_DB=str(db), PYTHONUNBUFFERED="1")
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "server.py"), "--port", str(port), "--host", "127.0.0.1"],
        cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.time() + 15
        while True:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                    assert r.status == 200
                    break
            except Exception:
                assert proc.poll() is None, "server died during startup"
                assert time.time() < deadline, "hermetic server did not come up"
                time.sleep(0.2)
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


def req(port, path, method=None, body=None, origin=None, host=None):
    data = body if isinstance(body, bytes) else (
        json.dumps(body).encode() if body is not None else None)
    if method is None:
        method = "POST" if data is not None else "GET"
    r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
    if data is not None:
        r.add_header("Content-Type", "application/json")
    if origin:
        r.add_header("Origin", origin)
    if host:
        r.add_header("Host", host)
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def raw_request(port, head_lines, body=b""):
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        s.sendall(("\r\n".join(head_lines) + "\r\n\r\n").encode() + body)
        chunks = []
        s.settimeout(3)
        try:
            while True:
                c = s.recv(65536)
                if not c:
                    break
                chunks.append(c)
        except socket.timeout:
            pass
        return b"".join(chunks).decode("latin1")
    finally:
        s.close()


def test_health_and_security_headers(live):
    status, headers, body = req(live, "/health?x=1")
    assert status == 200
    d = json.loads(body)
    assert d["status"] == "ok" and d["service"] == "chronicle-vault"
    assert headers.get("X-Content-Type-Options") == "nosniff"
    assert headers.get("Access-Control-Allow-Origin") != "*"


def test_host_and_origin_allowlist(live):
    status, _, _ = req(live, "/health", host="evil.example")
    assert status == 403
    status, _, _ = req(live, "/api/nope", method="POST", body={}, origin="https://evil.example")
    assert status == 403
    status, _, _ = req(live, "/api/nope", method="POST", body={},
                        origin="http://127.0.0.1:3000")
    assert status == 404  # passes origin gate, then unknown route


def test_unknown_routes_and_head_stock_501(live):
    # SPA catch-all: unknown GET paths serve index.html (frontend router owns them)
    status, _, body = req(live, "/nope-xyz")
    assert status == 200 and body.lstrip().startswith(b"<!DOCTYPE html")
    status, _, _ = req(live, "/api/nope", method="POST", body={})
    assert status == 404
    status, _, _ = req(live, "/health", method="HEAD")
    assert status == 501  # stock BaseHTTPRequestHandler; fleet-accepted


def test_malformed_body_is_400_never_500(live):
    status, _, body = req(live, "/api/continuity/recall", method="POST", body=b"{bad json")
    assert status == 400
    assert b"Traceback" not in body
    status, _, body = req(live, "/api/continuity/recall", method="POST", body=[1, 2])
    assert status == 400, "array JSON must 400 (handlers call .get)"
    raw = raw_request(live, ["POST /api/continuity/recall HTTP/1.1", "Host: 127.0.0.1",
                              "Content-Length: abc", "Content-Type: application/json"], b"{}")
    assert raw.split("\r\n", 1)[0].endswith("400 Bad Request"), raw[:60]
    assert "Traceback" not in raw


def test_oversize_body_is_413(live):
    status, _, body = req(live, "/api/continuity/recall", method="POST", body=b"x" * 2_100_000)
    assert status == 413, f"expected 413, got {status}"


def test_garbage_limit_coerced_not_500(live):
    status, _, body = req(live, "/api/continuity/resolve", method="POST",
                           body={"target": "zzz-no-match", "limit": "abc"})
    assert status in (400, 404), f"expected 400/404, got {status}"
    assert b"Traceback" not in body


def test_to_int_unit():
    from server import _to_int
    assert _to_int("5", 20) == 5
    assert _to_int("abc", 20) == 20
    assert _to_int(None, 20) == 20
    assert _to_int(0, 20) == 0


def test_loopback_bind_helpers():
    assert vault_server._RE_LOOPBACK_HOST.match("127.0.0.1:8161")
    assert vault_server._RE_LOOPBACK_HOST.match("localhost")
    assert not vault_server._RE_LOOPBACK_HOST.match("evil.example")
    assert not vault_server._RE_LOOPBACK_HOST.match("127.0.0.1.evil.example")
    assert vault_server._RE_LOOPBACK_ORIGIN.match("http://127.0.0.1:3000")
    assert not vault_server._RE_LOOPBACK_ORIGIN.match("https://evil.example")
