import gzip
import logging
import os
import tempfile
import time
import zlib

import requests
from tqdm import tqdm

logger = logging.getLogger(__name__)

DOWNLOAD_ATTEMPTS = 5
RETRY_BACKOFF_SECONDS = 30
REQUEST_TIMEOUT_SECONDS = 300
CHUNK_SIZE_BYTES = 1024 * 1024


class IncompleteDownloadError(IOError):
    """The downloaded file is truncated or corrupt, eg. because the connection dropped mid-transfer."""


def download_file(url, to_dir=tempfile.gettempdir(), verbose=True):
    """Download the given file and returns its local path.

    Partial or corrupt downloads are detected (by Content-Length, and for .gz files by a full gzip integrity check)
    and retried, since a connection dropped mid-transfer otherwise leaves a silently truncated file on disk.

     Args:
        url (string): HTTP or FTP url
     Returns:
        string: local file path
    """

    if not (url and url.startswith(("http://", "https://"))):
        raise ValueError("Invalid url: {}".format(url))
    local_file_path = os.path.join(to_dir, os.path.basename(url))
    if os.path.isfile(local_file_path) and os.path.getsize(local_file_path) == _get_remote_file_size(url):
        logger.info("Re-using {} previously downloaded from {}".format(local_file_path, url))
        return local_file_path

    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            _download_and_validate(url, local_file_path, verbose)
            return local_file_path
        except (requests.exceptions.RequestException, IncompleteDownloadError) as e:
            _remove_if_exists(local_file_path)
            if not _is_retryable(e) or attempt == DOWNLOAD_ATTEMPTS:
                raise
            wait_seconds = RETRY_BACKOFF_SECONDS * attempt
            logger.warning("Download of {} failed on attempt {}/{}: {}. Retrying in {}s...".format(
                url, attempt, DOWNLOAD_ATTEMPTS, e, wait_seconds))
            time.sleep(wait_seconds)


def _download_and_validate(url, local_file_path, verbose):
    with requests.get(url, stream=True, timeout=REQUEST_TIMEOUT_SECONDS) as response:
        response.raise_for_status()
        expected_size = _get_expected_size(response)

        if verbose:
            logger.info("Downloading {} to {}".format(url, local_file_path))
        with open(local_file_path, 'wb') as f, \
                tqdm(total=expected_size, unit='B', unit_scale=True, disable=not verbose) as progress:
            for chunk in response.iter_content(chunk_size=CHUNK_SIZE_BYTES):
                f.write(chunk)
                progress.update(len(chunk))

    actual_size = os.path.getsize(local_file_path)
    if expected_size is not None and actual_size != expected_size:
        raise IncompleteDownloadError(
            "Downloaded {} bytes but expected {} bytes".format(actual_size, expected_size))

    if url.endswith('.gz'):
        _validate_gzip(local_file_path)


def _get_expected_size(response):
    # When the server applies a Content-Encoding, requests decodes the body so Content-Length no longer matches
    if response.headers.get('Content-Encoding') or 'Content-Length' not in response.headers:
        return None
    return int(response.headers['Content-Length'])


def _validate_gzip(local_file_path):
    try:
        with gzip.open(local_file_path, 'rb') as f:
            while f.read(CHUNK_SIZE_BYTES):
                pass
    except (EOFError, OSError, zlib.error) as e:
        raise IncompleteDownloadError("Downloaded file {} is not a valid gzip file: {}".format(local_file_path, e))


def _is_retryable(error):
    if isinstance(error, requests.exceptions.HTTPError) and error.response is not None:
        return error.response.status_code >= 500 or error.response.status_code == 429
    return True


def _remove_if_exists(path):
    if os.path.isfile(path):
        os.remove(path)


def _get_remote_file_size(url):
    try:
        response = requests.head(url, timeout=5)
        return int(response.headers.get('Content-Length', '0'))
    except Exception:
        # file size not yet implemented for FTP and other protocols, and HEAD not supported for all http requests
        return 0
