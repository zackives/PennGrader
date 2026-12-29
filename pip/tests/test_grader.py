import json
from urllib.error import HTTPError, URLError

import pytest
import yaml
import penngrader.grader as grader


class MockResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body


def _lower_headers(headers):
    return {k.lower(): v for k, v in headers.items()}


def test_grade_uses_api_keys(monkeypatch, tmp_path, capsys):
    config_file = tmp_path / "config.yaml"
    yaml.safe_dump(
        {
            "grader_api_url": "https://example.com/grader",
            "token_generator_url": "https://example.com/token_generator",
            "grader_api_key": "grader-key",
            "token_generator_api_key": "token-key",
        },
        config_file.open("w", encoding="utf-8"),
    )

    captured_requests = []

    def fake_urlopen(request_obj):
        body = request_obj.data.decode("utf-8") if request_obj.data else ""
        captured_requests.append(
            {
                "url": request_obj.full_url,
                "headers": dict(request_obj.headers),
                "body": body,
            }
        )
        if "token_generator" in request_obj.full_url:
            return MockResponse(json.dumps(
                {"statusCode": 200, "body": '{"token1": "tokA", "token2": "tokB"}'}).encode())
        return MockResponse(b'{"statusCode": 200, "body": "ok"}')

    monkeypatch.setattr(grader.urllib.request, "urlopen", fake_urlopen)

    pg = grader.PennGrader(
        config_filename=str(config_file),
        homework_id="hw1",
        student_id="12345678",
        secret="secret",
        course_name="cis_course",
    )

    pg.grade(test_case_id="test_case_1", answer={"key": "value"})
    out, _ = capsys.readouterr()
    assert "ok" in out

    assert len(captured_requests) == 2

    token_req = captured_requests[0]
    grader_req = captured_requests[1]

    token_headers = _lower_headers(token_req["headers"])
    grader_headers = _lower_headers(grader_req["headers"])

    assert token_headers.get("x-api-key") == "token-key"
    assert grader_headers.get("x-api-key") == "grader-key"

    token_body = json.loads(token_req["body"])
    assert token_body["student_id"] == "12345678"
    assert token_body["course_name"] == "cis_course"
    assert token_body["test_case"] == "test_case_1"


@pytest.fixture
def client(monkeypatch, tmp_path):
    """A client whose grader replies come from client.replies, with a simulated clock."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.safe_dump({
        "grader_api_url": "https://example.com/grader", "grader_api_key": "k",
        "token_generator_url": "https://example.com/token_generator"}))
    pg = grader.PennGrader(str(config_file), 1, "12345678", "pw", "course")
    pg.replies, pg.sent, pg.now = [], [], 0.0

    def fake_urlopen(request):
        if "token_generator" in request.full_url:
            return MockResponse(b'{"statusCode": 200, "body": "{}"}')
        pg.sent.append(json.loads(request.data))
        reply = pg.replies.pop(0) if len(pg.replies) > 1 else pg.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return MockResponse(json.dumps(reply).encode())

    def sleep(seconds):
        pg.now += seconds
    monkeypatch.setattr(grader.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(grader._time, "sleep", sleep)
    monkeypatch.setattr(grader._time, "monotonic", lambda: pg.now)
    return pg


ACCEPTED = {"statusCode": 202, "body": "Submitted."}
RUNNING = {"statusCode": 202, "body": "Running."}
SCORE = {"statusCode": 200, "body": "You earned 5/5"}


def http_error(code):
    return HTTPError("https://example.com", code, "error", {}, None)


def test_default_request_is_unchanged(client, capsys):
    client.replies = [SCORE]
    client.grade("q1", 1)
    assert set(client.sent[0]) == {"homework_id", "student_id", "secret", "test_case_id", "answer",
                                   "token_test", "token_save"}
    assert "You earned 5/5" in capsys.readouterr().out


def test_waits_through_brief_failures(client, capsys):
    client.replies = [ACCEPTED, RUNNING, http_error(504), http_error(429), URLError("down"),
                      {"errorMessage": "timed out"}, SCORE]
    client.grade("q1", 1, max_wait=600)
    assert capsys.readouterr().out.count("You earned 5/5") == 1
    assert client.sent[0]["background"] is True
    assert all(r["check"] is True and "answer" not in r for r in client.sent[1:]) and len(client.sent) == 7


@pytest.mark.parametrize("max_wait, waited", [(600, 600), (900, 930)])
def test_stops_waiting_and_checks_later(client, capsys, max_wait, waited):
    client.replies = [ACCEPTED, RUNNING]
    client.grade("q1", 1, max_wait=max_wait)
    assert client.now == waited and len(client.sent) < 60
    assert "grader.check('q1')" in capsys.readouterr().out
    client.replies = [SCORE]
    client.check("q1")
    assert "You earned 5/5" in capsys.readouterr().out


def test_submit_without_waiting(client, capsys):
    client.replies = [ACCEPTED]
    client.grade("q1", 1, max_wait=0)
    assert len(client.sent) == 1 and client.now == 0
    assert "Submitted." in capsys.readouterr().out


def test_backend_without_background_grading(client, capsys):
    client.replies = [SCORE]
    client.grade("q1", 1, max_wait=600)
    assert len(client.sent) == 1 and "You earned 5/5" in capsys.readouterr().out


def test_grading_error_and_lost_access(client, capsys):
    client.replies = [ACCEPTED, {"statusCode": 400, "body": "Broken answer"}]
    client.grade("q1", 1, max_wait=60)
    assert "error on the backend: Broken answer" in capsys.readouterr().out
    client.replies = [ACCEPTED, http_error(403)]
    with pytest.raises(SystemExit):
        client.grade("q1", 1, max_wait=60)


@pytest.mark.parametrize("max_wait", [-1, 901])
def test_max_wait_is_checked_before_submitting(client, max_wait):
    with pytest.raises(ValueError):
        client.grade("q1", 1, max_wait=max_wait)
    assert not client.sent


def test_star_import_adds_no_new_names():
    names = {name for name in vars(grader) if not name.startswith("_")}
    assert "time" not in names and "PennGrader" in names
