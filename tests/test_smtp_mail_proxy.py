import base64
import os
import socket
import ssl
import threading
import unittest
from email.message import EmailMessage
from unittest.mock import ANY, patch
from urllib.parse import quote

from scripts import jarvis_bus_ack as bus

PROXY_USER = "proxyuser"
PROXY_AUTH = "proxyauth"
PROXY_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")


def owner_message():
    msg = EmailMessage()
    msg["From"] = msg["To"] = bus.OWNER
    msg["Subject"] = "proxy-test"
    msg.set_content("body")
    return msg


def proxy_url(host, port, user=None, secret=None):
    auth = ""
    if user is not None:
        auth = quote(user, safe="") + ":" + quote(secret or "", safe="") + "@"
    return f"http://{auth}{host}:{port}"


def clear_proxy_env(env):
    for key in PROXY_KEYS:
        env.pop(key, None)


class FakeSmtpSocket:
    def __init__(self):
        self.sent = []
        self._responses = [b"220 smtp.gmail.com ESMTP\r\n"]
        self._inbox = b""
        self._data_mode = False
        self._auth_login = 0
        self.closed = False
        self.server_hostname = None

    def settimeout(self, _value):
        return None

    def sendall(self, data):
        self.sent.append(data)
        self._inbox += data
        while True:
            if self._data_mode:
                end = self._inbox.find(b"\r\n.\r\n")
                if end < 0:
                    return
                self._inbox = self._inbox[end + 5:]
                self._data_mode = False
                self._responses.append(b"250 OK\r\n")
                continue
            split = self._inbox.find(b"\r\n")
            if split < 0:
                return
            line = self._inbox[:split]
            self._inbox = self._inbox[split + 2:]
            self._handle(line)

    def _handle(self, line):
        upper = line.upper()
        if upper.startswith((b"EHLO", b"HELO")):
            self._responses.append(b"250-smtp.gmail.com\r\n250-AUTH PLAIN LOGIN\r\n250 OK\r\n")
        elif upper.startswith(b"AUTH PLAIN"):
            self._responses.append(b"235 OK\r\n")
        elif upper == b"AUTH LOGIN":
            self._auth_login = 1
            self._responses.append(b"334 VXNlcm5hbWU6\r\n")
        elif self._auth_login == 1:
            self._auth_login = 2
            self._responses.append(b"334 UGFzc3dvcmQ6\r\n")
        elif self._auth_login == 2:
            self._auth_login = 0
            self._responses.append(b"235 OK\r\n")
        elif upper == b"DATA":
            self._data_mode = True
            self._responses.append(b"354 End data\r\n")
        elif upper.startswith(b"QUIT"):
            self._responses.append(b"221 Bye\r\n")
        else:
            self._responses.append(b"250 OK\r\n")

    def recv(self, size):
        if not self._responses:
            return b""
        chunk = self._responses[0][:size]
        self._responses[0] = self._responses[0][size:]
        if not self._responses[0]:
            self._responses.pop(0)
        return chunk

    def makefile(self, mode="rb", buffering=-1):
        return _SmtpReader(self)

    def close(self):
        self.closed = True


class _SmtpReader:
    def __init__(self, sock):
        self.sock = sock
        self.buf = b""

    def readline(self, limit=-1):
        while b"\n" not in self.buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                break
            self.buf += chunk
        if not self.buf:
            return b""
        split = self.buf.find(b"\n")
        if split < 0:
            line, self.buf = self.buf, b""
            return line
        line, self.buf = self.buf[:split + 1], self.buf[split + 1:]
        return line

    def close(self):
        return None


class LocalConnectProxy:
    def __init__(self, status=200):
        self.status = status
        self.request = b""
        self._ready = threading.Event()
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(1)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        self._ready.set()
        try:
            conn, _addr = self._sock.accept()
        except OSError:
            return
        with conn:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            self.request = data
            reason = "Connection established" if self.status == 200 else "Proxy Authentication Required"
            conn.sendall(f"HTTP/1.1 {self.status} {reason}\r\n\r\n".encode("ascii"))
            if self.status == 200:
                try:
                    conn.settimeout(2)
                    conn.recv(1)
                except OSError:
                    pass

    def close(self):
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)


class SmtpMailProxyTests(unittest.TestCase):
    def setUp(self):
        self.env = self.enterContext(patch.dict(os.environ, {"GMAIL_APP_PASSWORD": "offline"}, clear=False))
        clear_proxy_env(self.env)

    def assert_redacted(self, text):
        self.assertNotIn(PROXY_USER, text)
        self.assertNotIn(PROXY_AUTH, text)
        self.assertNotIn(proxy_url("127.0.0.1", 7890, PROXY_USER, PROXY_AUTH), text)

    def test_direct_connection_without_proxy(self):
        message = owner_message()
        with patch.object(bus.smtplib, "SMTP_SSL") as smtp:
            client = smtp.return_value.__enter__.return_value
            bus.smtp_send(message)
        smtp.assert_called_once_with(
            "smtp.gmail.com", 465, timeout=15, context=ANY)
        self.assertIsInstance(smtp.call_args.kwargs["context"], ssl.SSLContext)
        client.login.assert_called_once_with(bus.OWNER, "offline")
        client.send_message.assert_called_once_with(message)

    def test_authenticated_http_connect_proxy_tunnel(self):
        proxy = LocalConnectProxy(status=200)
        self.addCleanup(proxy.close)
        self.env["HTTPS_PROXY"] = proxy_url("127.0.0.1", proxy.port, PROXY_USER, PROXY_AUTH)
        fake_tls = FakeSmtpSocket()
        seen = {}

        def wrap_socket(raw, server_hostname=None):
            seen["server_hostname"] = server_hostname
            raw.close()
            return fake_tls

        context = ssl.create_default_context()
        context.wrap_socket = wrap_socket
        with patch.object(bus.ssl, "create_default_context", return_value=context):
            bus.smtp_send(owner_message())

        request = proxy.request.decode("iso-8859-1")
        self.assertIn("CONNECT smtp.gmail.com:465 HTTP/1.1", request)
        self.assertIn("Host: smtp.gmail.com:465", request)
        expected = base64.b64encode(f"{PROXY_USER}:{PROXY_AUTH}".encode()).decode("ascii")
        self.assertIn("Proxy-Authorization: Basic " + expected, request)
        self.assertEqual(seen["server_hostname"], "smtp.gmail.com")
        self.assertTrue(any(item.upper().startswith(b"AUTH ") for item in fake_tls.sent))
        self.assertTrue(fake_tls.closed)

    def test_proxy_407_error_is_redacted(self):
        proxy = LocalConnectProxy(status=407)
        self.addCleanup(proxy.close)
        self.env["HTTPS_PROXY"] = proxy_url("127.0.0.1", proxy.port, PROXY_USER, PROXY_AUTH)
        with self.assertRaises(OSError) as raised:
            bus.smtp_send(owner_message())
        text = str(raised.exception)
        self.assertIn("407", text)
        self.assertIn("***:***@", text)
        self.assert_redacted(text)
        self.assertIsNone(raised.exception.__cause__)

    def test_proxy_connection_failure_is_redacted(self):
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        closed.close()
        self.env["HTTP_PROXY"] = proxy_url("127.0.0.1", port, PROXY_USER, PROXY_AUTH)
        with self.assertRaises(OSError) as raised:
            bus.smtp_send(owner_message())
        text = str(raised.exception)
        self.assertIn("mail proxy connection failed", text)
        self.assertIn("***:***@", text)
        self.assert_redacted(text)
        self.assertIsNone(raised.exception.__cause__)
