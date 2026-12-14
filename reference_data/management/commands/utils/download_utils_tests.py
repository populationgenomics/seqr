import gzip
import io
import os
import mock
import requests
import responses

import tempfile
import shutil

from reference_data.management.commands.utils.download_utils import download_file, DOWNLOAD_ATTEMPTS, \
    IncompleteDownloadError

from django.test import TestCase


class DownloadUtilsTest(TestCase):

    def setUp(self):
        # Create a temporary directory
        self.test_dir = tempfile.mkdtemp()

    def tearDown(self):
        # Close the file, the directory will be removed after the test
        shutil.rmtree(self.test_dir)

    @responses.activate
    @mock.patch('reference_data.management.commands.utils.download_utils.logger')
    @mock.patch('reference_data.management.commands.utils.download_utils.os.path.isfile')
    @mock.patch('reference_data.management.commands.utils.download_utils.os.path.getsize')
    def test_download_file(self, mock_getsize, mock_isfile, mock_logger):
        responses.add(responses.HEAD, 'https://mock_url/test_file.gz',
                      headers={"Content-Length": "1024"}, status=200)
        responses.add(responses.HEAD, 'https://mock_url/test_file.txt',
                      headers={"Content-Length": "1024"}, status=200)
        responses.add(responses.GET, 'https://mock_url/test_file.txt', body='test data\nanother line\n')

        # Test bad url
        with self.assertRaises(ValueError) as ve:
            download_file("bad_url")
        self.assertEqual(str(ve.exception), "Invalid url: bad_url")

        # Test already downloaded
        mock_isfile.return_value = True
        mock_getsize.return_value = 1024
        result = download_file('https://mock_url/test_file.gz')
        mock_logger.info.assert_called_with('Re-using {} previously downloaded from https://mock_url/test_file.gz'.format(result))

        mock_isfile.return_value = False
        mock_getsize.return_value = 0
        mock_logger.reset_mock()
        result = download_file('https://mock_url/test_file.txt', self.test_dir)
        mock_logger.info.assert_called_with("Downloading https://mock_url/test_file.txt to {}/test_file.txt".format(self.test_dir))
        self.assertEqual(result, "{}/test_file.txt".format(self.test_dir))

        with open("{}/test_file.txt".format(self.test_dir), 'r') as f:
            line1 = f.readline()
            line2 = f.readline()
        self.assertEqual(line1, "test data\n")
        self.assertEqual(line2, "another line\n")


GZ_URL = 'https://mock_url/test_file.gz'
GZ_CONTENT = b'line 1\nline 2\n' * 100


def _gzip_bytes(content=GZ_CONTENT):
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode='wb') as f:
        f.write(content)
    return buf.getvalue()


@mock.patch('reference_data.management.commands.utils.download_utils.time.sleep')
@mock.patch('reference_data.management.commands.utils.download_utils.logger')
class DownloadRetryTest(TestCase):

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.local_path = os.path.join(self.test_dir, 'test_file.gz')
        self.gz_body = _gzip_bytes()
        # HEAD is only used for the "re-use previous download" check; no local file exists so it never matches
        responses.add(responses.HEAD, GZ_URL, headers={'Content-Length': str(len(self.gz_body))})

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def _assert_valid_download(self, result):
        self.assertEqual(result, self.local_path)
        with gzip.open(result, 'rb') as f:
            self.assertEqual(f.read(), GZ_CONTENT)

    @responses.activate
    def test_truncated_gzip_is_retried(self, mock_logger, mock_sleep):
        # Simulates a dropped connection that urllib3 1.x does not report: a cleanly-ended but partial gzip stream
        responses.add(responses.GET, GZ_URL, body=self.gz_body[:len(self.gz_body) // 2])
        responses.add(responses.GET, GZ_URL, body=self.gz_body)

        result = download_file(GZ_URL, self.test_dir)

        self._assert_valid_download(result)
        self.assertEqual(len([c for c in responses.calls if c.request.method == 'GET']), 2)
        mock_logger.warning.assert_called_once()
        self.assertIn('attempt 1/', mock_logger.warning.call_args.args[0])
        mock_sleep.assert_called_once()

    @responses.activate
    def test_content_length_mismatch_is_retried(self, mock_logger, mock_sleep):
        truncated = b'some partial text'
        responses.add(responses.GET, 'https://mock_url/test_file.txt', body=truncated,
                      headers={'Content-Length': str(len(truncated) + 100)}, auto_calculate_content_length=False)
        responses.add(responses.GET, 'https://mock_url/test_file.txt', body=b'full text\n')

        result = download_file('https://mock_url/test_file.txt', self.test_dir)

        with open(result, 'rb') as f:
            self.assertEqual(f.read(), b'full text\n')
        mock_logger.warning.assert_called_once()
        self.assertIn('expected', mock_logger.warning.call_args.args[0])

    @responses.activate
    def test_connection_error_mid_stream_is_retried(self, mock_logger, mock_sleep):
        responses.add(responses.GET, GZ_URL, body=requests.exceptions.ChunkedEncodingError('connection reset'))
        responses.add(responses.GET, GZ_URL, body=self.gz_body)

        result = download_file(GZ_URL, self.test_dir)

        self._assert_valid_download(result)
        mock_logger.warning.assert_called_once()

    @responses.activate
    def test_server_error_is_retried(self, mock_logger, mock_sleep):
        responses.add(responses.GET, GZ_URL, status=503)
        responses.add(responses.GET, GZ_URL, body=self.gz_body)

        result = download_file(GZ_URL, self.test_dir)

        self._assert_valid_download(result)

    @responses.activate
    def test_client_error_is_not_retried(self, mock_logger, mock_sleep):
        responses.add(responses.GET, GZ_URL, status=404)

        with self.assertRaises(requests.exceptions.HTTPError):
            download_file(GZ_URL, self.test_dir)

        self.assertEqual(len([c for c in responses.calls if c.request.method == 'GET']), 1)
        mock_sleep.assert_not_called()
        self.assertFalse(os.path.exists(self.local_path))

    @responses.activate
    def test_gives_up_after_max_attempts_and_removes_partial_file(self, mock_logger, mock_sleep):
        responses.add(responses.GET, GZ_URL, body=self.gz_body[:20])

        with self.assertRaises(IncompleteDownloadError):
            download_file(GZ_URL, self.test_dir)

        get_calls = [c for c in responses.calls if c.request.method == 'GET']
        self.assertEqual(len(get_calls), DOWNLOAD_ATTEMPTS)
        self.assertEqual(mock_sleep.call_count, DOWNLOAD_ATTEMPTS - 1)
        self.assertFalse(os.path.exists(self.local_path))
