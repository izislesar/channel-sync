"""Exercise the MAX HTTP boundary without connecting or publishing anything."""

import http.client
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from channel_sync.maxapi import DeliveryError, MaxAPI


class Response:
    def __init__(self, status, data, retry=None):
        self.status = status
        self.data = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.retry = retry

    def getheader(self, name):
        return self.retry if name.lower() == 'retry-after' else None

    def read(self, n):
        return self.data[:n]


class MaxTests(unittest.TestCase):
    def setUp(self):
        # Record the same request arguments as HTTPSConnection would receive.
        self.requests = []
        self.responses = []
        self.mock = self.enterContext(patch.object(http.client, 'HTTPSConnection'))

        def send(method, url, body=None, headers=None):
            chunks = [body] if isinstance(body, bytes) else list(body or ())
            self.requests.append((self.mock.call_args.args[0], method, url, headers, chunks))

        self.mock.return_value.request.side_effect = send
        self.mock.return_value.getresponse.side_effect = self.responses
        self.api = MaxAPI('secret', -123)
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'photo.jpg'
        self.path.write_bytes(b'photo')

    def test_check_channel_requires_exact_active_channel(self):
        channel = {'chat_id': -123, 'type': 'channel', 'status': 'active'}
        self.responses.append(Response(200, channel))
        self.assertIsNone(self.api.check_channel())
        self.assertEqual(self.requests[0][1:4], ('GET', '/chats/-123', {'Authorization': 'secret'}))
        for override in ({'chat_id': -124}, {'chat_id': -123.0}, {'type': 'dialog'},
                         {'type': 'chat'}, {'status': 'removed'}, {'status': None}):
            self.responses.append(Response(200, {**channel, **override}))
            with self.subTest(override=override):
                with self.assertRaises(DeliveryError) as err:
                    self.api.check_channel()
                self.assertEqual(err.exception.kind, 'blocked')

    def test_check_post_only_accepts_same_mid_and_channel_not_comment(self):
        recipient = {'chat_id': -123, 'chat_type': 'channel'}
        post = {'recipient': recipient, 'body': {'mid': 'mid.001'}}
        self.responses.append(Response(200, post))
        self.assertIsNone(self.api.check_post('mid.001'))
        self.assertEqual(self.requests[0][1:4], ('GET', '/messages/mid.001', {'Authorization': 'secret'}))
        for override in ({'recipient': {**recipient, 'chat_id': -124}},
                         {'recipient': {**recipient, 'chat_type': 'chat'}},
                         {'recipient': {**recipient, 'post_id': 'mid.parent'}},
                         {'recipient': None}, {'body': None}, {'body': {'mid': 'mid.002'}}):
            self.responses.append(Response(200, {**post, **override}))
            with self.subTest(override=override):
                with self.assertRaises(DeliveryError) as err:
                    self.api.check_post('mid.001')
                self.assertEqual(err.exception.kind, 'blocked')
        with self.assertRaises(DeliveryError):
            self.api.check_post('../chats/-123')
        self.assertEqual(len(self.requests), 7)

    def test_create_and_edit(self):
        self.responses.extend([Response(200, {'message': {'body': {'mid': 'mid.+/='}}}),
                               Response(200, {'success': True})])
        media = [{'type': 'image', 'payload': {'token': 'photo1'}}]
        mid = self.api.publish('<b>текст</b>', media)
        self.assertEqual(mid, 'mid.+/=')
        self.assertEqual(self.api.edit(mid, 'новый', media), mid)
        host, method, url, headers, body = self.requests[0]
        self.assertEqual((host, method, url), ('platform-api2.max.ru', 'POST', '/messages?chat_id=-123'))
        self.assertEqual(headers['Authorization'], 'secret')
        self.assertEqual(json.loads(body[0]), {'format': 'html', 'text': '<b>текст</b>', 'attachments': media})
        self.assertEqual(self.requests[1][1:3], ('PUT', '/messages?message_id=mid.%2B%2F%3D'))
        self.assertEqual(json.loads(self.requests[1][4][0])['text'], 'новый')

    def test_ambiguous_create_never_retried(self):
        for response in (Response(500, {}), Response(200, b'<bad>secret'), Response(200, {}),
                         Response(200, {'message': {'body': {}}}), TimeoutError('secret')):
            with self.subTest(response=response):
                with self.assertRaises(DeliveryError) as err:
                    self.responses.append(response)
                    self.api.publish('hello', [])
                self.assertEqual(err.exception.kind, 'unknown')
                self.assertNotIn('secret', str(err.exception))
        self.assertEqual(len(self.requests), 5)

    def test_rejections_are_classified_and_sanitized(self):
        for status, code, kind, after in (
                (401, '', 'blocked', None), (403, '', 'blocked', None),
                (400, 'proto.payload', 'failed', None),
                (400, 'attachment.not.ready', 'retry', None),
                (500, 'attachment.not.ready', 'retry', None),
                (429, '', 'retry', 17)):
            self.responses.append(Response(status, {'code': code, 'message': 'secret'},
                                           str(after) if after else None))
            with self.subTest(status=status, code=code):
                with self.assertRaises(DeliveryError) as err:
                    self.api.publish('hello', [])
                self.assertEqual((err.exception.kind, err.exception.retry_after), (kind, after))
                self.assertNotIn('secret', str(err.exception))

    def test_idempotent_edits_differ_from_post(self):
        self.responses.extend([TimeoutError(), Response(502, b'oops'),
                               Response(200, {'success': False, 'code': 'attachment.not.ready'}),
                               Response(200, {'success': False, 'message': 'secret'})])
        for kind in ['retry', 'retry', 'retry', 'failed']:
            with self.assertRaises(DeliveryError) as err:
                self.api.edit('mid.1', 'hello', [])
            self.assertEqual(err.exception.kind, kind)
            self.assertNotIn('secret', str(err.exception))

    def test_upload_token_origin_and_streaming(self):
        self.path.write_bytes(b'x' * 700_000)
        for kind, host, init, result in [
            ('image', 'iu.oneme.ru', {}, {'photos': {'9': {'token': 'media'}}}),
            ('file', 'fu.oneme.ru', {}, {'fileId': 7, 'token': 'media'}),
            ('audio', 'omu.okcdn.ru', {'token': 'media'}, b'<retval>1</retval>'),
            ('video', 'omub.okcdn.ru', {'token': 'media'}, b'<retval>1</retval>'),
        ]:
            with self.subTest(kind=kind):
                url = f'https://{host}/upload.do?sig=a%2Bb&c=2'
                self.responses.extend([Response(200, {'url': url, **init}), Response(200, result)])
                self.assertEqual(self.api.upload(kind, self.path), {'type': kind, 'payload': {'token': 'media'}})
                self.assertEqual(self.requests[-2][1:3], ('POST', '/uploads?type=' + kind))
                self.assertEqual(self.requests[-2][3]['Authorization'], 'secret')
                dst, method, path, headers, chunks = self.requests[-1]
                self.assertEqual((dst, method, path), (host, 'POST', '/upload.do?sig=a%2Bb&c=2'))
                self.assertNotIn('Authorization', headers)
                data = b''.join(chunks)
                self.assertEqual(int(headers['Content-Length']), len(data))
                self.assertLess(max(map(len, chunks)), 700_000)
                self.assertIn(b'name="data"; filename="photo.jpg"', data)
                self.assertIn(b'x' * 700_000, data)
                boundary = headers['Content-Type'].split('boundary=')[1].encode()
                self.assertTrue(data.endswith(b'--' + boundary + b'--\r\n'))

    def test_media_only_post_and_malformed_edit_id(self):
        media = [{'type': 'video', 'payload': {'token': 'media'}}]
        self.responses.append(Response(200, {'message': {'body': {'mid': 'mid.1'}}}))
        self.assertEqual(self.api.publish('', media), 'mid.1')
        self.assertEqual(json.loads(self.requests[0][4][0])['attachments'], media)
        with self.assertRaises(DeliveryError):
            self.api.edit('', 'do not create a new post', media)
        self.assertEqual(len(self.requests), 1)

    def test_rejects_bad_upload_destinations_before_sending(self):
        for url in ('http://iu.oneme.ru/a', 'https://127.0.0.1/a', 'https://iu.oneme.ru.attacker.test',
                    'https://x@iu.oneme.ru/', 'https://iu.oneme.ru:8443/path',
                    'https://iu.oneme.ru@localhost/', 'https://fakeoneme.ru/', 'https://[bad'):
            self.responses.append(Response(200, {'url': url}))
            with self.subTest(url=url), self.assertRaises(DeliveryError):
                self.api.upload('image', self.path)
        self.assertTrue(all(call[0] == 'platform-api2.max.ru' for call in self.requests))

    def test_never_returns_token_before_upload_succeeds(self):
        for response in (Response(200, b'<retval>0</retval>'), Response(302, {}), TimeoutError()):
            self.responses.extend([Response(200, {'url': 'https://omub.okcdn.ru/u', 'token': 'secret'}), response])
            with self.assertRaises(DeliveryError) as err:
                self.api.upload('video', self.path)
            self.assertNotEqual(err.exception.kind, 'unknown')
            self.assertNotIn('secret', str(err.exception))


if __name__ == '__main__':
    unittest.main()
