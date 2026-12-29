import urllib.request
from urllib.error import HTTPError
from http.client import HTTPException as _HTTPException
import json
import dill
import base64
import types
import ast
import time as _time
import yaml
from yaml import Loader, Dumper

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

class PennGrader:
    
    def __init__(self, config_filename, homework_id, student_id, secret, course_name):
        if '_' in str(student_id):
            raise Exception("Student ID cannot contain '_'")

        with open(config_filename) as config_file:
            config = yaml.safe_load(config_file)

            self.grader_api_url = config['grader_api_url']
            self.token_generator_url = config['token_generator_url']
            self.grader_api_key = config['grader_api_key']
            self.token_generator_api_key = config.get('token_generator_api_key')

            if isinstance(homework_id, int):
                self.homework_id = course_name + "_HW" + str(homework_id)
            else:
                self.homework_id = homework_id
            self.student_id = str(student_id)
            self.student_secret = str(secret)
            self.course_name = course_name
            print('PennGrader initialized with Student ID: {}'.format(self.student_id))
            print('\nMake sure this correct or we will not be able to store your grade')

        
    def grade(self, test_case_id, answer, max_wait=None):
        """Submit an answer and print the score.

        For questions that take minutes to grade, set max_wait to the number of seconds to wait for the
        score, up to 900. The answer is then graded in the background, and check() shows the score if it
        isn't ready in time. With max_wait=0, this returns as soon as the answer is submitted.
        """
        self._check_max_wait(max_wait)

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
            'answer' : self._serialize(answer),
            'token_test' : token_test,
            'token_save' : token_save
        }
        if max_wait is not None:
            request['background'] = True
        reply = self._parse_reply(self._send_request(request, self.grader_api_url, self.grader_api_key))
        if reply.get('statusCode') == _IN_PROGRESS:
            print(reply['body'])
            self._wait_for_result(test_case_id, max_wait or 0)
        else:
            self._print_reply(reply)

    def check(self, test_case_id, max_wait=0):
        """Print the score of the last answer that was submitted with max_wait, without submitting it again.

        Waits up to max_wait seconds if it is still being graded.
        """
        self._check_max_wait(max_wait)
        reply = self._parse_reply(self._send_request(
            self._result_request(test_case_id), self.grader_api_url, self.grader_api_key))
        if reply.get('statusCode') == _IN_PROGRESS:
            print(reply['body'])
            self._wait_for_result(test_case_id, max_wait or 0)
        else:
            self._print_reply(reply)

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
                reply = self._parse_reply(self._post(
                    self._result_request(test_case_id), self.grader_api_url, self.grader_api_key))
            except HTTPError as error:
                if error.code != 429 and error.code < 500:
                    raise SystemExit(error)
                continue
            except (OSError, _HTTPException):
                continue  # The connection dropped. The answer is still being graded.
            if reply.get('statusCode') not in (None, _IN_PROGRESS):
                return self._print_reply(reply)
        print('Your answer is still being graded. If grading finishes, your score will be saved, '
              'so you don\'t need to submit it again now.\n'
              'To see the result, run: grader.check({!r})'.format(test_case_id))

    def _result_request(self, test_case_id):
        return {
            'homework_id' : self.homework_id,
            'student_id' : self.student_id,
            'secret': self.student_secret,
            'test_case_id' : test_case_id,
            'check' : True
        }

    def _parse_reply(self, response):
        try:
            reply = json.loads(response)
        except ValueError:
            reply = None
        return reply if isinstance(reply, dict) else {}

    def _print_reply(self, reply):
        if reply.get('statusCode') == 200:
            print(reply.get('body'))
        else:
            print('There was an error on the backend: ' + str(reply.get('body', 'No result was returned.')))

    def _post(self, request, api_url, api_key):
        params = json.dumps(request).encode('utf-8')
        headers = {'content-type': 'application/json', 'x-api-key': api_key}
        response = urllib.request.urlopen(
            urllib.request.Request(api_url, data=params, headers=headers)
        )
        return response.read().decode('utf-8')

    def _send_request(self, request, api_url, api_key):
        try:
            return self._post(request, api_url, api_key)
        except HTTPError as error:
            raise SystemExit(error)
    
    def _get_tokens(self, test_case_id):
        """Request tokens from token_generator for grading this test case."""
        token_request = {
            'student_id': self.student_id,
            'student_secret': self.student_secret,
            'test_case': test_case_id,
            'course_name': self.course_name
        }
        params = json.dumps(token_request).encode('utf-8')
        headers = {'content-type': 'application/json'}
        if self.token_generator_api_key:
            headers['x-api-key'] = self.token_generator_api_key
            
        try:
            response = urllib.request.urlopen(
                urllib.request.Request(self.token_generator_url, data=params, headers=headers)
            )
            tokens = json.loads(response.read().decode('utf-8'))
            
            return json.loads(tokens['body'])
        except HTTPError as error:
            raise SystemExit('Token generation error: {}'.format(error.read().decode('utf-8')))
        
    def _serialize(self, obj):
        byte_serialized = dill.dumps(obj, recurse = True)
        return base64.b64encode(byte_serialized).decode("utf-8")
