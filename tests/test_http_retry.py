import unittest
from types import SimpleNamespace
from unittest.mock import patch

import requests

from mini_core.http import ApiSession


class HTTPRetryTests(unittest.TestCase):
    def test_get_read_timeout_retries_and_can_recover(self):
        response = SimpleNamespace(status_code=200)
        with ApiSession('https://example.test') as api, patch.object(requests.Session, 'request', side_effect=[requests.exceptions.ReadTimeout('read timed out'), response]) as request, patch('mini_core.http.time.sleep') as sleep:
            self.assertIs(api.get('/read'), response)
            self.assertEqual(request.call_count, 2)
            sleep.assert_called_once()

    def test_get_stops_after_three_attempts_with_clear_reason(self):
        with ApiSession('https://example.test') as api, patch.object(requests.Session, 'request', side_effect=requests.exceptions.ReadTimeout('DNSFallbackHTTPSPool: Read timed out')) as request, patch('mini_core.http.time.sleep'):
            with self.assertRaisesRegex(ConnectionError, '查詢逾時（已嘗試 3 次）'):
                api.get('/read')
            self.assertEqual(request.call_count, 3)

    def test_post_timeout_is_not_retried(self):
        with ApiSession('https://example.test') as api, patch.object(requests.Session, 'request', side_effect=requests.exceptions.ReadTimeout('read timed out')) as request, patch('mini_core.http.time.sleep') as sleep:
            with self.assertRaises(requests.exceptions.ReadTimeout):
                api.post('/write', json={'amount': 123})
            self.assertEqual(request.call_count, 1)
            sleep.assert_not_called()
