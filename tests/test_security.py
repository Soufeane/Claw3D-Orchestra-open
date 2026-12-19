import json
import os
import socket
import tempfile
import threading
import unittest
from email.message import Message

from backend.claw3d import server
from backend.claw3d.core import Store, utcnow
from backend.claw3d.http_framing import RequestFramingError, parse_content_length
from backend.claw3d.security import LoginRateLimiter, purge_expired_sessions


class FramingUnitTests(unittest.TestCase):
    def headers(self, values):
        headers = Message()
        for name, value in values:
            headers.add_header(name, value)
        return headers

    def test_content_length_absent_or_single_valid(self):
        self.assertEqual(parse_content_length(self.headers([])), 0)
        self.assertEqual(parse_content_length(self.headers([("Content-Length", "12")])), 12)

    def test_rejects_ambiguous_and_invalid_framing(self):
        invalid = [
            [("Content-Length", "1"), ("Content-Length", "1")],
            [("Content-Length", "1, 1")],
            [("Content-Length", "-1")],
            [("Content-Length", "1.0")],
            [("Transfer-Encoding", "chunked")],
            [("Transfer-Encoding", "chunked"), ("Content-Length", "1")],
        ]
        for headers in invalid:
            with self.subTest(headers=headers), self.assertRaises(RequestFramingError):
                parse_content_length(self.headers(headers))

    def test_body_limit_returns_413(self):
        with self.assertRaises(RequestFramingError) as caught:
            parse_content_length(self.headers([("Content-Length", "65537")]))
        self.assertEqual(caught.exception.status_code, 413)


class RateLimiterTests(unittest.TestCase):
    def test_window_expiry_and_bounded_registry(self):
        now = [100.0]
        limiter = LoginRateLimiter(max_attempts=2, window_seconds=10, max_clients=2, clock=lambda: now[0])
        self.assertTrue(limiter.consume("a"))
        self.assertTrue(limiter.consume("a"))
        self.assertFalse(limiter.consume("a"))
        self.assertTrue(limiter.consume("b"))
        self.assertFalse(limiter.consume("c"))
        self.assertEqual(limiter.tracked_clients(), 2)
        now[0] += 10
        self.assertTrue(limiter.consume("c"))
        self.assertLessEqual(limiter.tracked_clients(), 2)

    def test_concurrent_attempts_never_exceed_limit(self):
        limiter = LoginRateLimiter(max_attempts=5, window_seconds=60, max_clients=8)
        barrier = threading.Barrier(24)
        admitted = []
        lock = threading.Lock()

        def attempt():
            barrier.wait()
            result = limiter.consume("same-client")
            with lock:
                admitted.append(result)

        threads = [threading.Thread(target=attempt) for _ in range(24)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=3)
        self.assertEqual(sum(admitted), 5)
        self.assertTrue(all(not thread.is_alive() for thread in threads))


class StoreSecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "store.sqlite3"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_connection_context_always_closes(self):
        with self.store.connection() as connection:
            connection.execute("SELECT 1")
        with self.assertRaises(Exception):
            connection.execute("SELECT 1")

    def test_expired_session_cleanup(self):
        with self.store.connection() as connection:
            connection.execute("INSERT INTO sessions VALUES (?,?)", ("expired", "2000-01-01T00:00:00+00:00"))
            connection.execute("INSERT INTO sessions VALUES (?,?)", ("valid", "2999-01-01T00:00:00+00:00"))
            deleted = purge_expired_sessions(connection, utcnow())
            self.assertEqual(deleted, 1)
            self.assertEqual(connection.execute("SELECT token_hash FROM sessions").fetchall()[0][0], "valid")


class SecurityApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.old_store = server.STORE
        cls.old_password = os.environ.get("CLAW3D_ADMIN_PASSWORD")
        os.environ["CLAW3D_ADMIN_PASSWORD"] = "security-test-password-long"
        server.STORE = Store(os.path.join(cls.tmp.name, "api.sqlite3"))
        server.LOGIN_LIMITER = LoginRateLimiter(max_attempts=20, window_seconds=60, max_clients=64)
        cls.http = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()
        cls.address = ("127.0.0.1", cls.http.server_port)

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()
        cls.thread.join(timeout=2)
        server.STORE = cls.old_store
        server.LOGIN_LIMITER = LoginRateLimiter(max_attempts=5, window_seconds=60, max_clients=4096)
        if cls.old_password is None:
            os.environ.pop("CLAW3D_ADMIN_PASSWORD", None)
        else:
            os.environ["CLAW3D_ADMIN_PASSWORD"] = cls.old_password
        cls.tmp.cleanup()

    def raw_request(self, headers, body=b""):
        request = b"POST /api/auth/logout HTTP/1.1\r\nHost: localhost\r\n" + headers + b"\r\n" + body
        with socket.create_connection(self.address, timeout=3) as sock:
            sock.sendall(request)
            sock.shutdown(socket.SHUT_WR)
            response = bytearray()
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                response.extend(chunk)
        return bytes(response).split(b" ", 2)[1]

    def test_socket_rejects_duplicate_length_transfer_encoding_and_oversize(self):
        self.assertEqual(self.raw_request(b"Content-Length: 0\r\nContent-Length: 0\r\n"), b"400")
        self.assertEqual(self.raw_request(b"Transfer-Encoding: chunked\r\n"), b"400")
        self.assertEqual(self.raw_request(b"Content-Length: 65537\r\n"), b"413")

    def test_logout_requires_csrf_and_revokes_session(self):
        from urllib.request import Request, urlopen
        from urllib.error import HTTPError

        login = Request(
            f"http://127.0.0.1:{self.address[1]}/api/auth/login",
            data=json.dumps({"password": os.environ["CLAW3D_ADMIN_PASSWORD"]}).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urlopen(login, timeout=3) as response:
            cookie = response.headers["Set-Cookie"].split(";", 1)[0]
        endpoint = f"http://127.0.0.1:{self.address[1]}/api/auth/logout"
        bad = Request(endpoint, data=b"{}", headers={"Cookie": cookie}, method="POST")
        with self.assertRaises(HTTPError) as caught:
            urlopen(bad, timeout=3)
        self.assertEqual(caught.exception.code, 403)
        good = Request(endpoint, data=b"{}", headers={"Cookie": cookie, "X-Claw3D-Request": "1"}, method="POST")
        with urlopen(good, timeout=3) as response:
            self.assertEqual(response.status, 200)
        private = Request(f"http://127.0.0.1:{self.address[1]}/api/missions", headers={"Cookie": cookie})
        with self.assertRaises(HTTPError) as caught:
            urlopen(private, timeout=3)
        self.assertEqual(caught.exception.code, 401)

    def test_expired_sessions_are_purged_on_session_check(self):
        with server.STORE.connection() as connection:
            connection.execute("INSERT INTO sessions VALUES (?,?)", ("expired-test", "2000-01-01T00:00:00+00:00"))
        from urllib.request import Request, urlopen
        from urllib.error import HTTPError
        request = Request(f"http://127.0.0.1:{self.address[1]}/api/missions", headers={"Cookie": "claw3d_session=invalid"})
        with self.assertRaises(HTTPError):
            urlopen(request, timeout=3)
        with server.STORE.connection() as connection:
            self.assertIsNone(connection.execute("SELECT 1 FROM sessions WHERE token_hash='expired-test'").fetchone())


if __name__ == "__main__":
    unittest.main()
