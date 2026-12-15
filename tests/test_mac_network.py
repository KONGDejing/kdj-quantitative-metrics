from __future__ import annotations

import os
import socket
import ssl
import subprocess
import unittest
from unittest.mock import Mock, patch

from src import mac_network as network
from src.notifier import PUSHPLUS_URL


class MacNetworkTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"KDJ_DIRECT_INTERFACE": "en0"}))
        self.enterContext(patch.object(network.sys, "platform", "darwin"))
        self.index = self.enterContext(patch.object(socket, "if_nametoindex", return_value=13))
        self.open = self.enterContext(patch.object(network.connection, "create_connection"))
        network._wifi_host.cache_clear()
        self.addCleanup(network._wifi_host.cache_clear)
        self.lookup = self.enterContext(patch.object(network.subprocess, "check_output", return_value=""))

    def test_only_domestic_endpoints_use_the_wifi_interface(self):
        self.assertEqual(PUSHPLUS_URL, "https://www.pushplus.plus/send")
        original_options = [(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)]
        with network.domestic_routes():
            for name in sorted(network.DIRECT_HOSTS):
                network.connection.create_connection((name, 443), 10, socket_options=original_options)
                kwargs = self.open.call_args.kwargs
                self.assertEqual(kwargs["source_address"], ("0.0.0.0", 0))
                self.assertEqual(kwargs["socket_options"], [*original_options, (socket.IPPROTO_IP, 25, 13)])
            for target in (("127.0.0.1", 8311), ("api.anthropic.com", 443),
                           ("qt.gtimg.cn.example.com", 443), ("www.pushplus.plus", 8080)):
                network.connection.create_connection(target, 10)
                self.open.assert_called_with(target, 10)
        self.assertEqual(len(original_options), 1)
        self.assertIs(network.connection.create_connection, self.open)

    def test_route_restores_original_connector_on_error(self):
        self.index.side_effect = OSError("no Wi-Fi interface")
        with self.assertRaises(OSError), network.domestic_routes():
            network.connection.create_connection(("qt.gtimg.cn", 443))
        self.open.assert_not_called()
        self.assertIs(network.connection.create_connection, self.open)

    def test_scoped_dns_only_changes_the_tcp_target(self):
        self.lookup.side_effect = ["192.0.2.1", "alias.example.com.\n198.51.100.2\n8.8.8.8\n"]
        with network.domestic_routes():
            for _ in range(2):
                network.connection.create_connection(("qt.gtimg.cn", 443), 10)
                self.assertEqual(self.open.call_args.args[0], ("8.8.8.8", 443))
            network.connection.create_connection(("example.org", 443), 10)
            self.open.assert_called_with(("example.org", 443), 10)
        self.assertEqual(self.lookup.call_count, 2)
        self.assertIn("@192.0.2.1", self.lookup.call_args.args[0])

    def test_dns_timeout_preserves_interface_binding(self):
        self.lookup.side_effect = subprocess.TimeoutExpired("dig", 2)
        with network.domestic_routes():
            network.connection.create_connection(("www.pushplus.plus", 443), 10)
        self.assertEqual(self.open.call_args.args[0], ("www.pushplus.plus", 443))
        self.assertEqual(self.open.call_args.kwargs["socket_options"], [(socket.IPPROTO_IP, 25, 13)])

    def test_unconfigured_and_non_mac_hosts_are_unchanged(self):
        for system, interface in (("darwin", ""), ("linux", "en0")):
            with patch.object(network.sys, "platform", system), \
                    patch.dict(os.environ, {"KDJ_DIRECT_INTERFACE": interface}), \
                    network.domestic_routes():
                self.assertIs(network.connection.create_connection, self.open)
        self.index.assert_not_called()

    def test_direct_smtp_verifies_server_and_closes_on_tls_failure(self):
        self.lookup.side_effect = ["192.0.2.1", "8.8.8.8"]
        context = Mock()
        client = network._DirectSMTP(context=context)
        context.wrap_socket.side_effect = ssl.SSLError("certificate error")
        with self.assertRaises(ssl.SSLError):
            client._get_socket("smtp.example.com", 465, 10)
        self.index.assert_called_once_with("en0")
        self.assertEqual(self.open.call_args.args[0], ("8.8.8.8", 465))
        self.assertEqual(self.open.call_args.kwargs["socket_options"], [(socket.IPPROTO_IP, 25, 13)])
        context.wrap_socket.assert_called_once_with(self.open.return_value, server_hostname="smtp.example.com")
        self.open.return_value.close.assert_called_once()

    def test_mail_uses_normal_transport_when_direct_route_is_disabled(self):
        for interface, client in (("en0", network._DirectSMTP), ("", network.smtplib.SMTP_SSL)):
            with patch.dict(os.environ, {"KDJ_DIRECT_INTERFACE": interface}), \
                    patch.object(client, "__init__", return_value=None) as create:
                network.smtp_client("smtp.example.com", 465)
                context = create.call_args.kwargs["context"]
                self.assertTrue(context.check_hostname)
                self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
