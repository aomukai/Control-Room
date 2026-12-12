import json
import socket
import unittest
from email.message import Message
from unittest.mock import MagicMock, patch

import web_search as web


def addresses(*ips):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, 443)) for ip in ips]


def response(status, body=b'', location=None):
    res = MagicMock(status=status, headers=Message())
    res.__enter__.return_value = res
    res.getheader.return_value = location
    res.read.side_effect = [body, b'']
    return res


class StatusTests(unittest.TestCase):
    @patch.object(web, '_http_get')
    def test_search(self, get):
        self.assertEqual(web.search_with_status(' '), ([], 'empty'))
        get.assert_not_called()
        for ddg, local, expected in [
            (None, None, 'failed'), ('challenge', 'bad json', 'failed'),
            (None, '{"results":[],"unresponsive_engines":["x"]}', 'failed'),
            (None, '{"results":[]}', 'empty'), ('No results found', None, 'empty')]:
            get.side_effect = [(ddg, 'text/html'), (local, 'application/json')]
            self.assertEqual(web.search_with_status('query'), ([], expected))
        data = json.dumps({'results': [{'url': 'https://example.org'}] * 8})
        get.side_effect = [TimeoutError(), (data, 'application/json')] * 2
        hits, status = web.search_with_status('query')
        self.assertEqual((len(hits), status), (6, 'ok'))
        self.assertEqual(len(web.search('query')), 5)
        self.assertTrue(get.call_args.args[0].startswith(web._searxng_url() + '/search?'))

    @patch('http.client.HTTPSConnection')
    @patch('socket.getaddrinfo', return_value=addresses('8.8.8.8'))
    def test_pages(self, dns, https):
        conn = https.return_value
        conn.getresponse.side_effect = [response(302, location='/next'),
                                        response(200, b'<script>x</script><p>Readable</p>'),
                                        response(200, b'<style>x</style>'), response(503), TimeoutError()]
        url = 'https://example.org/'
        self.assertEqual(web.fetch_with_status(url), ('Readable', 'ok'))
        self.assertEqual(conn.request.call_args.args[1], '/next')
        with patch('socket.create_connection') as connect:
            conn._create_connection(('example.org', 443))
            connect.assert_called_once_with(('8.8.8.8', 443), web.FETCH_TIMEOUT)
        self.assertEqual(web.fetch_with_status(url), ('', 'empty'))
        self.assertEqual(web.fetch_with_status(url), ('', 'failed'))
        self.assertEqual(web.fetch(url), '')

    @patch('http.client.HTTPConnection')
    @patch('socket.getaddrinfo')
    def test_rejects_nonpublic(self, dns, http):
        for ip in ('127.0.0.1', '10.1.2.3', '169.254.169.254', '::1', '::ffff:127.0.0.1', 'fd00::1', '224.0.0.1'):
            dns.return_value = addresses('8.8.8.8', ip)
            self.assertEqual(web.fetch_with_status('http://example.org'), ('', 'failed'))
        dns.return_value = addresses('8.8.8.8')
        for host in ('localhost.', 'router.local', 'user@example.org'):
            self.assertEqual(web.fetch_with_status('http://' + host), ('', 'failed'))
        http.assert_not_called()

    @patch('http.client.HTTPConnection')
    @patch('socket.getaddrinfo')
    def test_rechecks_redirect_even_on_same_host(self, dns, http):
        for target in ('http://127.0.0.1/', '//private.example/', '/same-host'):
            dns.side_effect = [addresses('8.8.8.8'), addresses('127.0.0.1')]
            http.return_value.getresponse.return_value = response(307, location=target)
            self.assertEqual(web.fetch_with_status('http://example.org'), ('', 'failed'))
            http.return_value.request.assert_called_once()
            http.reset_mock()
