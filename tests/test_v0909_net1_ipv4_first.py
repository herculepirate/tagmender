"""NET-1 (user, 2026-12-02): new connections try a site's IPv4 addresses first - where IPv6 is
routed but refused, each IPv6 attempt cost a second or two before the fall-back. Code only: no
setting of the machine is changed. Synthetic sockets only."""
import socket
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import match_albums as ma  # noqa: E402

V6 = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", 443, 0, 0))
V4 = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443))


class _Sock:
    tried = []

    def __init__(self, family, kind, proto):
        self.family = family

    def settimeout(self, t):
        pass

    def bind(self, a):
        pass

    def connect(self, addr):
        _Sock.tried.append(self.family)
        if self.family == socket.AF_INET6:
            raise ConnectionRefusedError(111, "refused")

    def close(self):
        pass


class NET1_IPv4First(unittest.TestCase):
    def setUp(self):
        _Sock.tried = []

    def test_NET1_ipv4_tried_before_ipv6(self):
        with mock.patch.object(socket, "getaddrinfo", return_value=[V6, V4]), \
                mock.patch.object(socket, "socket", _Sock):
            s = ma.ipv4_first(("example.org", 443), timeout=5)
        self.assertEqual(s.family, socket.AF_INET)
        self.assertEqual(_Sock.tried, [socket.AF_INET])          # (IPv6 never waited for)

    def test_NET1_ipv6_still_used_when_there_is_no_ipv4(self):
        class Ok(_Sock):
            def connect(self, addr):
                _Sock.tried.append(self.family)
        with mock.patch.object(socket, "getaddrinfo", return_value=[V6]), mock.patch.object(socket, "socket", Ok):
            self.assertEqual(ma.ipv4_first(("example.org", 443)).family, socket.AF_INET6)

    def test_NET1_the_last_error_when_nothing_answers(self):
        with mock.patch.object(socket, "getaddrinfo", return_value=[V6]), mock.patch.object(socket, "socket", _Sock):
            with self.assertRaises(ConnectionRefusedError):
                ma.ipv4_first(("example.org", 443))

    def test_NET1_kept_connections_use_it(self):
        import http.client
        made = []

        class Conn:                                     # (the offline runner stubs http.client's own)
            def __init__(self, netloc, timeout=None):
                made.append(self)

            def request(self, *a, **k):
                raise OSError("stop here")

            def close(self):
                pass
        import urllib.request
        with mock.patch.object(http.client, "HTTPSConnection", Conn), \
                mock.patch.object(ma, "_REAL_URLOPEN", urllib.request.urlopen):   # (the offline runner's stand-in)
            with self.assertRaises(Exception):
                ma.open_kept(urllib.request.Request("https://example.org/x"), 5)
        self.assertIs(made[0]._create_connection, ma.ipv4_first)


if __name__ == "__main__":
    unittest.main()
