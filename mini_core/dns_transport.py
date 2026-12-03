"""Fallback DNS at socket creation, preserving the original HTTPS hostname."""
import socket
import time

import dns.exception
import dns.resolver
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NameResolutionError, NewConnectionError
from urllib3.util.connection import create_connection

_cache = dns.resolver.Cache()


class DNSFallbackHTTPSConnection(HTTPSConnection):
    def _new_conn(self):
        try:
            return super()._new_conn()
        except NameResolutionError as original:
            # No socket was established and no HTTP request has been sent.
            # Query the configured DNS servers directly if the OS resolver fails.
            budget = float(self.timeout) if isinstance(self.timeout, (int, float)) else 10.0
            deadline = time.monotonic() + budget
            try:
                resolver = dns.resolver.Resolver()
                resolver.cache = _cache
                answers = resolver.resolve(self._dns_host, 'A', lifetime=min(5.0, budget), search=False)
            except (dns.exception.DNSException, OSError):
                raise original from None
            last_error = None
            for record in answers:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ConnectTimeoutError(self, f'Connection to {self.host} timed out')
                try:
                    # Keep self.host unchanged: urllib3 still uses the original
                    # hostname for TLS SNI, certificate checks, and Host headers.
                    return create_connection((record.address, self.port), remaining,
                                             source_address=self.source_address,
                                             socket_options=self.socket_options)
                except OSError as exc:
                    last_error = exc
            if isinstance(last_error, socket.timeout):
                raise ConnectTimeoutError(self, f'Connection to {self.host} timed out') from last_error
            if last_error is not None:
                raise NewConnectionError(self, f'Failed to establish a new connection: {last_error}') from last_error
            raise original from None


class DNSFallbackHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = DNSFallbackHTTPSConnection


class DNSFallbackAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        # Per-adapter copy; never alter urllib3's global connection classes.
        self.poolmanager.pool_classes_by_scheme = {
            **self.poolmanager.pool_classes_by_scheme, 'https': DNSFallbackHTTPSPool,
        }
