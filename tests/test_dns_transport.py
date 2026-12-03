import socket
from types import SimpleNamespace
import unittest
from unittest.mock import patch, sentinel

import dns.resolver
from urllib3.connection import HTTPSConnection
from urllib3.exceptions import NameResolutionError, NewConnectionError

from mini_core.dns_transport import DNSFallbackAdapter, DNSFallbackHTTPSConnection


class DNSTransportTests(unittest.TestCase):
    def test_normal_resolution_does_not_use_fallback(self):
        conn = DNSFallbackHTTPSConnection('example.test', timeout=3)
        with patch.object(HTTPSConnection, '_new_conn', return_value=sentinel.socket), patch('mini_core.dns_transport.dns.resolver.Resolver') as resolver:
            self.assertIs(conn._new_conn(), sentinel.socket)
            resolver.assert_not_called()

    def test_dns_failure_resolves_before_socket_preserving_tls_hostname(self):
        conn = DNSFallbackHTTPSConnection('example.test', timeout=3)
        error = NameResolutionError('example.test', conn, socket.gaierror(8, 'not known'))
        with patch.object(HTTPSConnection, '_new_conn', side_effect=error), patch('mini_core.dns_transport.dns.resolver.Resolver') as resolver, patch('mini_core.dns_transport.create_connection', return_value=sentinel.socket) as connect:
            resolver.return_value.resolve.return_value = [SimpleNamespace(address='192.0.2.1')]
            self.assertIs(conn._new_conn(), sentinel.socket)
            self.assertEqual(conn.host, 'example.test')
            self.assertEqual(conn._dns_host, 'example.test')
            self.assertEqual(connect.call_args.args[0], ('192.0.2.1', 443))
            self.assertEqual(resolver.return_value.resolve.call_args.args, ('example.test', 'A'))

    def test_non_dns_connection_errors_are_not_retried(self):
        conn = DNSFallbackHTTPSConnection('example.test', timeout=3)
        with patch.object(HTTPSConnection, '_new_conn', side_effect=NewConnectionError(conn, 'refused')), patch('mini_core.dns_transport.dns.resolver.Resolver') as resolver:
            with self.assertRaises(NewConnectionError):
                conn._new_conn()
            resolver.assert_not_called()

    def test_missing_dns_record_preserves_original_resolution_error(self):
        conn = DNSFallbackHTTPSConnection('example.test', timeout=3)
        error = NameResolutionError('example.test', conn, socket.gaierror(8, 'not known'))
        with patch.object(HTTPSConnection, '_new_conn', side_effect=error), patch('mini_core.dns_transport.dns.resolver.Resolver') as resolver:
            resolver.return_value.resolve.side_effect = dns.resolver.NXDOMAIN()
            with self.assertRaises(NameResolutionError):
                conn._new_conn()

    def test_adapter_does_not_change_default_pools_globally(self):
        from urllib3.poolmanager import pool_classes_by_scheme
        original = pool_classes_by_scheme['https']
        adapter = DNSFallbackAdapter(max_retries=0)
        self.assertIs(pool_classes_by_scheme['https'], original)
        self.assertIsNot(adapter.poolmanager.pool_classes_by_scheme['https'], original)
        self.assertEqual(adapter.max_retries.total, 0)
        adapter.close()
