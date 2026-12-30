"""Sends requests to the backend, and explains failures in words that students and staff can act on."""

import json
import urllib.request
from http.client import HTTPException
from urllib.error import HTTPError

# Longest time to wait for a reply, in seconds. The backend stops sooner than the grading timeout.
TIMEOUT_SECONDS = 60
GRADING_TIMEOUT_SECONDS = 330
# AWS Lambda accepts 6 MB in one request. The rest of a grading request takes less than 2 KB.
MAX_ANSWER_CHARACTERS = 6 * 1024 * 1024 - 2048

EXPLANATIONS = {
    403: 'The backend refused the request. Check that you are using the latest configuration file for this course.',
    413: 'The request is too large for the backend.',
    429: 'The backend is receiving too many requests. Wait a minute, then try again.',
}


class RequestError(Exception):
    """A request that got no usable reply. can_retry is true if the problem may pass by itself."""

    def __init__(self, message, can_retry):
        super().__init__(message)
        self.can_retry = can_retry


def post(request, api_url, api_key=None, timeout=TIMEOUT_SECONDS):
    """Send a request and return the reply as a dictionary with statusCode and body."""
    headers = {'content-type': 'application/json'}
    if api_key:
        headers['x-api-key'] = api_key
    try:
        response = urllib.request.urlopen(urllib.request.Request(
            api_url, data=json.dumps(request).encode('utf-8'), headers=headers), timeout=timeout)
        reply = json.loads(response.read().decode('utf-8'))
    except HTTPError as error:
        message = EXPLANATIONS.get(error.code, 'The backend did not finish the request.' if error.code >= 500 else
                                   'The backend did not accept the request.')
        raise RequestError('{} (HTTP {})'.format(message, error.code), error.code == 429 or error.code >= 500)
    except TimeoutError:
        raise RequestError('The backend did not reply in time.', True)
    except (OSError, HTTPException) as error:
        reason = getattr(error, 'reason', error)
        if isinstance(reason, TimeoutError):
            raise RequestError('The backend did not reply in time.', True)
        raise RequestError('Could not reach the backend. Check your internet connection. ({})'.format(reason), True)
    except ValueError:
        reply = None
    if not isinstance(reply, dict) or 'statusCode' not in reply:
        raise RequestError('The backend did not return a result.', True)
    return reply
