import os
import unittest
from unittest import mock

import libgrabsite


class ParsePortsTests(unittest.TestCase):
    def test_default(self):
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop("GRAB_SITE_PORT", None)
            self.assertEqual(libgrabsite.parse_ports(), [29000])

    def test_single(self):
        self.assertEqual(libgrabsite.parse_ports("1234"), [1234])

    def test_list_with_spaces_and_trailing_comma(self):
        self.assertEqual(libgrabsite.parse_ports("29000, 29001,"), [29000, 29001])

    def test_reads_environment(self):
        with mock.patch.dict(os.environ, {"GRAB_SITE_PORT": "29000,29001"}):
            self.assertEqual(libgrabsite.parse_ports(), [29000, 29001])

    def test_empty_is_error(self):
        with self.assertRaises(ValueError):
            libgrabsite.parse_ports(",")

    def test_garbage_is_error(self):
        with self.assertRaises(ValueError):
            libgrabsite.parse_ports("abc")


class InitWsPortTests(unittest.TestCase):
    def test_client_uses_first_port_of_list(self):
        from libgrabsite import wpull_hooks as wh

        p = wh.GrabSitePlugin.__new__(wh.GrabSitePlugin)
        p.loop = mock.Mock()
        env = {"GRAB_SITE_PORT": "29000,29001", "GRAB_SITE_HOST": "h"}
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(wh.dashboard_client, "sender") as sender,
        ):
            p.init_ws()
        self.assertEqual(sender.call_args.args[1], "ws://h:29000")


class ParsePortsRangeTests(unittest.TestCase):
    def test_out_of_range_is_error(self):
        for value in ("0", "65536", "99999", "-5"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    libgrabsite.parse_ports(value)

    def test_limits_are_accepted(self):
        self.assertEqual(libgrabsite.parse_ports("1,65535"), [1, 65535])


class InitWsIPv6HostTests(unittest.TestCase):
    """An IPv6 literal must be bracketed in the WebSocket URL, or the port is unparseable."""

    def ws_url_for(self, host):
        from libgrabsite import wpull_hooks as wh

        p = wh.GrabSitePlugin.__new__(wh.GrabSitePlugin)
        p.loop = mock.Mock()
        env = {"GRAB_SITE_PORT": "29000", "GRAB_SITE_HOST": host}
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(wh.dashboard_client, "sender") as sender,
        ):
            p.init_ws()
        return sender.call_args.args[1]

    def test_bare_ipv6_host_is_bracketed(self):
        self.assertEqual(self.ws_url_for("::1"), "ws://[::1]:29000")

    def test_bracketed_ipv6_host_is_unchanged(self):
        self.assertEqual(self.ws_url_for("[::1]"), "ws://[::1]:29000")

    def test_ipv4_and_names_are_unchanged(self):
        self.assertEqual(self.ws_url_for("127.0.0.1"), "ws://127.0.0.1:29000")
        self.assertEqual(self.ws_url_for("grab-host"), "ws://grab-host:29000")
