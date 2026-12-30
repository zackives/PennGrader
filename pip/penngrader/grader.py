import urllib.request
from urllib.error import HTTPError
import json
import dill
import base64
import types
import ast
import re as _re
import sys as _sys
import time as _time
import yaml
from yaml import Loader, Dumper
from penngrader import _http
from penngrader.answers import errors as _errors, objects as _objects

# Request types
STUDENT_GRADE_REQUEST = 'STUDENT_GRADE'

# Names that start with _ stay out of notebooks that run `from penngrader.grader import *`

# Longest time to wait for a result, in seconds
_MAX_WAIT_LIMIT = 900
# Extra time at that limit, because the grader also stops at 15 minutes and then reports why
_LAST_CHECK_SECONDS = 30
# The time between checks grows from the first value to the second
_FIRST_CHECK_SECONDS, _LONGEST_CHECK_SECONDS = 2, 20
# The backend's status code for an answer that is still being graded
_IN_PROGRESS = 202
# Its status code when check() finds no recent answer
_NO_RESULT = 404
# The grading addresses that read JSON and source code. The others only read pickles.
_READS_SOURCE = ('Grade',)
# The Python version behind the grading addresses that don't choose one or report it
_GRADER_PYTHON = {'ColabSandbox': '3.12', 'ColabSandbox313': '3.13', 'TestSandbox': '3.14'}
_SCORE_PATTERN = _re.compile(r'(?:Correct! )?You earned (\S+)/(\S+) points')


class GradeResult:
    """What grade() and check() return.

    status is 'graded', 'pending' if the answer is still being graded, or 'error'.
    score and max_score are numbers, or None without a score. message is the text that was printed.
    """

    def __init__(self, status, message, score=None, max_score=None):
        self.status = status
        self.message = message
        self.score = score
        self.max_score = max_score

    def __repr__(self):
        return 'GradeResult(status={!r}, score={!r}, max_score={!r})'.format(self.status, self.score, self.max_score)

    def _ipython_display_(self):
        """Show nothing when a cell ends with grade(), because the message was already printed."""


def _python_version():
    return '{}.{}'.format(*_sys.version_info[:2])


def _read_config(filename):
    try:
        with open(filename) as config_file:
            config = yaml.safe_load(config_file)
    except FileNotFoundError:
        raise SystemExit('{} was not found. Run the cell that creates it first.'.format(filename))
    except yaml.YAMLError:
        config = None
    if not isinstance(config, dict):
        raise SystemExit('{} is empty or damaged. Create it again from the course\'s copy.'.format(filename))
    for name in ('grader_api_url', 'grader_api_key', 'token_generator_url'):
        if name not in config:
            raise SystemExit('{} has no {}, so it may be out of date. Get the current one from the course staff.'.format(
                filename, name))
    return config


def _minor(version):
    return int(version.split('.')[1])


class PennGrader:
    
    def __init__(self, config_filename, homework_id, student_id, secret, course_name):
        if '_' in str(student_id):
            raise Exception("Student ID cannot contain '_'")

        config = _read_config(config_filename)
        # Earlier clients only know grader_api_url, so a file can hold both addresses
        self._sends_source = bool(config.get('grader_api_url_v2'))
        self.grader_api_url = config.get('grader_api_url_v2') or config['grader_api_url']
        self.token_generator_url = config['token_generator_url']
        self.grader_api_key = config['grader_api_key']
        self.token_generator_api_key = config.get('token_generator_api_key')

        if isinstance(homework_id, int) or str(homework_id).isdigit():
            self.homework_id = course_name + "_HW" + str(homework_id)
        else:
            self.homework_id = homework_id
        self.student_id = str(student_id)
        self.student_secret = str(secret)
        self.course_name = course_name
        print('PennGrader initialized with Student ID: {}'.format(self.student_id))
        print('\nMake sure this correct or we will not be able to store your grade')
        if not _re.fullmatch('[0-9]{8}', self.student_id) or self.student_id == '99999999':
            print('\nWarning: this does not look like a PennID, which has 8 digits. Set STUDENT_ID to your own.')

    def grade(self, test_case_id, answer, max_wait=None):
        """Submit an answer, print the score and return a GradeResult.

        For questions that take minutes to grade, set max_wait to the number of seconds to wait for the
        score, up to 900. The answer is then graded in the background, and check() shows the score if it
        isn't ready in time. With max_wait=0, this returns as soon as the answer is submitted.
        """
        self._check_max_wait(max_wait)
        if answer is None or answer is ...:
            print('Note: your answer is {}. Did you run the cell that sets it, or forget to return a value?'.format(answer))
        serialized = self._serialize(answer)
        self._check_size(serialized)

        # Step 1: Get tokens from token_generator
        tokens = self._get_tokens(test_case_id)
        token_test = tokens.get('token1')
        token_save = tokens.get('token2')
        
        # Step 2: Build grading request with tokens
        request = { 
            'homework_id' : self.homework_id, 
            'student_id' : self.student_id, 
            'secret': self.student_secret,
            'test_case_id' : test_case_id,
            'answer' : serialized,
            'python' : _python_version(),
            'token_test' : token_test,
            'token_save' : token_save
        }
        timeout = _http.GRADING_TIMEOUT_SECONDS
        if max_wait is not None:
            request['background'] = True
            timeout = _http.TIMEOUT_SECONDS
        reply = self._send_request(request, timeout)
        self._warn_about_python(serialized, reply)
        return self._show(reply, test_case_id, max_wait)

    def check(self, test_case_id, max_wait=0):
        """Print and return the score of the last answer submitted with max_wait, without submitting it again.

        Waits up to max_wait seconds if it is still being graded.
        """
        self._check_max_wait(max_wait)
        return self._show(self._send_request(self._result_request(test_case_id)), test_case_id, max_wait)

    def _show(self, reply, test_case_id, max_wait):
        if reply['statusCode'] != _IN_PROGRESS:
            return self._print_reply(reply)
        print(reply.get('body'))
        return self._wait_for_result(test_case_id, max_wait or 0)

    def _check_size(self, serialized):
        if len(serialized) > _http.MAX_ANSWER_CHARACTERS:
            raise SystemExit(
                'Your answer was not submitted because it is too large: {:.1f} MB when packaged, and the limit is '
                '{:.0f} MB. Submit only the part that the question asks for, such as fewer rows or columns. If your '
                'answer is a function, pass large data to it as a parameter, because global variables that it uses '
                'are sent with it.'.format(len(serialized) / 2**20, _http.MAX_ANSWER_CHARACTERS / 2**20))

    def _check_max_wait(self, max_wait):
        if max_wait is not None and not 0 <= max_wait <= _MAX_WAIT_LIMIT:
            raise ValueError('max_wait must be between 0 and {} seconds'.format(_MAX_WAIT_LIMIT))

    def _wait_for_result(self, test_case_id, max_wait):
        deadline = _time.monotonic() + max_wait
        if max_wait == _MAX_WAIT_LIMIT:
            deadline += _LAST_CHECK_SECONDS
        delay = _FIRST_CHECK_SECONDS
        if max_wait:
            print('Waiting up to {:g} minutes for the result...'.format(round(max_wait / 60, 1)))
        while _time.monotonic() < deadline:
            _time.sleep(max(0, min(delay, deadline - _time.monotonic())))
            delay = min(delay * 1.5, _LONGEST_CHECK_SECONDS)
            try:
                reply = _http.post(self._result_request(test_case_id), self.grader_api_url, self.grader_api_key)
            except _http.RequestError as error:
                if not error.can_retry:
                    raise SystemExit(str(error))
                continue
            if reply['statusCode'] != _IN_PROGRESS:
                return self._print_reply(reply)
        message = ('Your answer is still being graded. If grading finishes, your score will be saved, '
                   'so you don\'t need to submit it again now.\n'
                   'To see the result, run: grader.check({!r})'.format(test_case_id))
        print(message)
        return GradeResult('pending', message)

    def _result_request(self, test_case_id):
        return {
            'homework_id' : self.homework_id,
            'student_id' : self.student_id,
            'secret': self.student_secret,
            'test_case_id' : test_case_id,
            'check' : True
        }

    def _print_reply(self, reply):
        body = str(reply.get('body', 'No result was returned.'))
        if reply['statusCode'] != 200:
            if reply['statusCode'] == _NO_RESULT:
                print(body)
            else:
                print('Your answer was not scored. {}\nAny earlier score for this question is unchanged.'.format(body))
            return GradeResult('error', body)
        print(body)
        return GradeResult('graded', body, *self._read_score(body))

    def _read_score(self, body):
        found = _SCORE_PATTERN.match(body)
        try:
            return tuple(float(value) if set(value) & set('.eE') else int(value) for value in found.groups())
        except (AttributeError, ValueError):
            return None, None

    def _send_request(self, request, timeout=_http.TIMEOUT_SECONDS):
        try:
            return _http.post(request, self.grader_api_url, self.grader_api_key, timeout)
        except _http.RequestError as error:
            message = str(error)
            if error.can_retry and 'answer' in request:
                message += ' Your answer may still have been graded. If you are not sure, submit it again.'
            raise SystemExit(message)
    
    def _get_tokens(self, test_case_id):
        """Request tokens from token_generator for grading this test case."""
        token_request = {
            'student_id': self.student_id,
            'student_secret': self.student_secret,
            'test_case': test_case_id,
            'course_name': self.course_name
        }
        try:
            reply = _http.post(token_request, self.token_generator_url, self.token_generator_api_key)
        except _http.RequestError as error:
            raise SystemExit('Your answer was not submitted. {}'.format(error))
        if reply['statusCode'] != 200:
            raise SystemExit('Your answer was not submitted. Token generation error: {}'.format(reply.get('body')))
        return json.loads(reply['body'])

    def _warn_about_python(self, serialized, reply):
        """Warn if the grader's Python version can affect this answer. Data and older source code work in any version."""
        ours, graders = _python_version(), reply.get('python') or _GRADER_PYTHON.get(self._route())
        if graders is None or graders == ours:
            return
        if _objects.has_pickle(serialized) or \
                not self._reads_source() and self._has_code(serialized):
            print('Warning: this notebook runs Python {}, and your answer was graded with Python {}. Part of it could '
                  'not be sent as source code, so it may fail or behave differently.'.format(ours, graders))
        elif _objects.has_source(serialized) and _minor(ours) > _minor(graders):
            print('Warning: this notebook runs Python {}, and your answer was graded with Python {}. It may fail if it '
                  'uses features that are new in Python {}.'.format(ours, graders, ours))

    def _route(self):
        return self.grader_api_url.rstrip('/').rsplit('/', 1)[-1]

    def _reads_source(self):
        return self._sends_source or self._route() in _READS_SOURCE

    def _has_code(self, pickled):
        """Does pickled data hold functions or classes?"""
        raw = base64.b64decode(pickled)
        return b'_create_function' in raw or b'_create_type' in raw

    def _serialize(self, obj):
        try:
            if self._reads_source():
                return _objects.dumps(obj)
            return base64.b64encode(dill.dumps(obj, recurse=True)).decode('utf-8')
        except _errors.AnswerProblem as problem:
            message = str(problem)
        except Exception as error:
            message = _errors.cannot_send(obj, obj, '{}: {}'.format(type(error).__name__, error))
        raise SystemExit('Your answer was not submitted. ' + message)
