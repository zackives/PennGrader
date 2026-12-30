import base64
import json
import os
import sys
import urllib.request
from urllib.error import HTTPError, URLError

import dill
import pandas as pd
import pytest
import yaml
import penngrader.grader as grader
from penngrader.answers import data, errors, objects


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

    def fake_urlopen(request_obj, timeout):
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

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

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
        "grader_api_url": "https://example.com/Grade", "grader_api_key": "k",
        "token_generator_url": "https://example.com/token_generator"}))
    pg = grader.PennGrader(str(config_file), 1, "12345678", "pw", "course")
    pg.replies, pg.sent, pg.timeouts, pg.now = [], [], [], 0.0

    def fake_urlopen(request, timeout):
        if "token_generator" in request.full_url:
            return MockResponse(b'{"statusCode": 200, "body": "{}"}')
        pg.sent.append(json.loads(request.data))
        pg.timeouts.append(timeout)
        reply = pg.replies.pop(0) if len(pg.replies) > 1 else pg.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return MockResponse(json.dumps(reply).encode())

    def sleep(seconds):
        pg.now += seconds
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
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
                                   "token_test", "token_save", "python"}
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
    assert "not scored. Broken answer\nAny earlier score" in capsys.readouterr().out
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


def test_result_holds_the_score(client):
    for text, score in (("Correct! You earned 5/5 points. You are a star!", (5, 5)),
                        ("You earned 2.5/4 points.\n\nYou earned 9/9 points", (2.5, 4)), ("Saved.", (None, None))):
        client.replies = [{"statusCode": 200, "body": text}]
        result = client.grade("q1", 1)
        assert (result.status, result.score, result.max_score, result.message) == ("graded", *score, text)
    client.replies = [ACCEPTED, {"statusCode": 400, "body": "Broken"}]
    assert client.grade("q1", 1, max_wait=60).status == "error"
    client.replies = [RUNNING]
    assert client.check("q1").status == "pending"


def test_connection_problems_are_explained(client):
    for problem, text in ((http_error(403), "configuration file"), (http_error(504), "may still have been graded"),
                          (URLError("no route"), "internet connection"), (TimeoutError(), "did not reply in time"),
                          (URLError(TimeoutError()), "did not reply in time"), ("odd", "did not return a result")):
        client.replies = [problem]
        with pytest.raises(SystemExit, match=text):
            client.grade("q1", 1)
    assert set(client.timeouts) == {330}


def test_token_problems_are_explained(client, monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout: MockResponse(
        b'{"statusCode": 429, "body": "Rate limit exceeded."}'))
    with pytest.raises(SystemExit, match="not submitted.*Rate limit"):
        client.grade("q1", 1)


def test_large_answer_is_not_sent(client):
    with pytest.raises(SystemExit, match="6.7 MB when packaged, and the limit is 6 MB"):
        client.grade("q1", os.urandom(5 * 2**20))
    assert not client.sent
    client.replies = [SCORE]
    client.grade("q1", os.urandom(4 * 2**20))
    assert len(json.dumps(client.sent[0])) < 6 * 2**20


@pytest.mark.parametrize("version, reply, route, warned", [
    ((3, 13), "3.13", "Grade", ()),
    ((3, 11), "3.12", "Grade", ("pickle",)),
    ((3, 15), "3.14", "Grade", ("source", "pickle")),
    ((3, 15), None, "Grade", ()),
])
def test_python_version_is_sent_and_checked(client, monkeypatch, capsys, version, reply, route, warned):
    monkeypatch.setattr(grader._sys, "version_info", (*version, 0))
    for kind, text in (("data", '{"$":"tuple"}'), ("source", '{"$":"function"}'),
                       ("pickle", '{"$":"function","v":{"$":"pickle"}}')):
        monkeypatch.setattr(client, "_serialize", lambda answer: text)
        client.replies = [dict(SCORE, python=reply) if reply else SCORE]
        client.grade("q1", 1)
        assert client.sent[-1]["python"] == "{}.{}".format(*version)
        output = capsys.readouterr().out
        assert ("Warning: this notebook runs Python {}.{}".format(*version) in output) == (kind in warned)
        assert "You earned" in output


@pytest.mark.parametrize("version, route, warned", [
    ((3, 12), "ColabSandbox", False), ((3, 12), "ColabSandbox313", True), ((3, 13), "TestSandbox", True),
    ((3, 13), "Other", False)])
def test_other_addresses_get_pickles(client, monkeypatch, capsys, version, route, warned):
    monkeypatch.setattr(grader._sys, "version_info", (*version, 0))
    client.grader_api_url = "https://example.com/default/" + route
    client.replies = [SCORE]
    function = eval("lambda x: x + 1", {"__name__": "__main__"})
    for answer, warns in ((42, False), (function, warned)):
        client.grade("q1", answer)
        sent = dill.loads(base64.b64decode(client.sent[-1]["answer"]))
        assert (sent(1) == 2) if warns or answer is function else sent == 42
        assert ("Warning: this notebook" in capsys.readouterr().out) == warns
    with pytest.raises(SystemExit, match="not submitted. Your answer is a generator.*list"):
        client.grade("q1", (i for i in [1]))


@pytest.mark.parametrize("new, route, form", [("/Grade", "Grade", "json"), ("/Other", "Other", "json"),
                                             (None, "TestSandbox", "pickle"), ("", "TestSandbox", "pickle")])
def test_config_can_hold_old_and_new_addresses(client, tmp_path, new, route, form):
    config = yaml.safe_load((tmp_path / "config.yaml").read_text())
    config["grader_api_url"] = "https://example.com/TestSandbox"
    if new is not None:
        config["grader_api_url_v2"] = new and "https://example.com" + new
    (tmp_path / "both.yaml").write_text(yaml.safe_dump(config))
    made = grader.PennGrader(str(tmp_path / "both.yaml"), 1, "12345678", "pw", "course")
    assert made.grader_api_url == "https://example.com/" + route
    assert made._serialize(42).startswith(objects.FORMAT) == (form == "json")


@pytest.mark.parametrize("content, text", [
    (None, "was not found. Run the cell"), ("", "empty or damaged"), ("a: [", "empty or damaged"),
    ("grader_api_url: x\ngrader_api_key: k", "has no token_generator_url")])
def test_config_problems_are_explained(tmp_path, content, text):
    if content is not None:
        (tmp_path / "c.yaml").write_text(content)
    with pytest.raises(SystemExit, match=text):
        grader.PennGrader(str(tmp_path / "c.yaml"), 1, "12345678", "pw", "course")


def test_setup_and_empty_answers_are_checked(client, tmp_path, capsys):
    for student, homework, name, warned in (("12345678", "1", "course_HW1", False), ("99999999", 1, "course_HW1", True),
                                            (123, "course_HW2", "course_HW2", True)):
        made = grader.PennGrader(str(tmp_path / "config.yaml"), homework, student, "pw", "course")
        assert made.homework_id == name and ("Warning" in capsys.readouterr().out) == warned
    client.replies = [SCORE]
    client.grade("q1", None)
    assert "Note: your answer is None" in capsys.readouterr().out and len(client.sent) == 1


def test_staff_lookup_keeps_fractional_scores(monkeypatch, tmp_path, capsys):
    from penngrader.backend import PennGraderBackend
    config = {f"{n}_api_{k}": "https://example.com/" + n for n in ("config", "grades") for k in ("url", "key")}
    config.update(course_id="c", secret_id="s", token_generator_url="https://example.com/tokens")
    (tmp_path / "c.yaml").write_text(yaml.safe_dump(config))
    grades = [{"student_submission_id": "1_q" + str(i), "student_score": score, "timestamp": "2027-01-01 10:00"}
              for i, score in enumerate(("2.5", "3"))]
    replies = {"config": "c_HW1", "tokens": "{}", "grades": json.dumps([grades, "2027-01-02 04:59 AM", 5, 8])}
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout: MockResponse(json.dumps(
        {"statusCode": 200, "body": replies[request.full_url.rsplit("/", 1)[1]]}).encode()))
    backend = PennGraderBackend(str(tmp_path / "c.yaml"), 1)
    assert backend.get_grades("1").iloc[0]["student_score"] == 5.5

    def fail(request, timeout):
        raise http_error(403)
    monkeypatch.setattr(urllib.request, "urlopen", fail)
    backend.update_metadata("2027-01-01 04:59 AM", 5, 5)
    assert "Error updating metadata" in capsys.readouterr().out


CELL = '''import math
K = 3
def helper(x):
    return x * K  # a comment
def area(r):
    return helper(math.pi) * r
class Shape:
    def __init__(self, r): self.r = r
    def size(self): return area(self.r)
'''


def test_functions_and_objects_travel_as_source(client):
    import linecache
    linecache.cache["<ipython-1>"] = (len(CELL), None, CELL.splitlines(True), "<ipython-1>")
    scope = {"__name__": "__main__"}
    exec(compile(CELL, "<ipython-1>", "exec", dont_inherit=True), scope)
    for name, check in (("area", lambda f: f(1)), ("Shape", lambda c: c(1).size())):
        text = client._serialize(scope[name])
        assert "return x * K  # a comment" in text and not objects.has_pickle(text) and objects.has_source(text)
        assert check(objects.loads(text)) == pytest.approx(9.42477796)
    assert objects.loads(client._serialize(scope["Shape"](2))).size() == pytest.approx(18.8495559)


def test_code_that_this_python_cannot_open_is_explained():
    head = objects.FORMAT + '{"answer":'
    with pytest.raises(errors.AnswerProblem, match="package gone, which the grader"):
        objects.loads(head + '{"$":"module","name":"gone"}}')
    node = {"$": "function", "module": "__main__", "source": "def f(: pass", "free": [], "flags": 0, "id": 1}
    with pytest.raises(errors.AnswerProblem, match="runs Python .* can't read"):
        objects.loads(head + json.dumps(node) + "}")


def test_tables_travel_as_json_or_parquet(client):
    for rows, form in ((3, '"columns"'), (3000, '"parquet"')):
        table = pd.DataFrame({"n": range(rows), "s": ["a", None, "c"] * (rows // 3)})
        text = client._serialize(table)
        assert form in text and not objects.has_pickle(text)
        pd.testing.assert_frame_equal(data.decode(json.loads(text[len(objects.FORMAT):])["answer"]), table)


def test_what_can_not_be_sent_is_named(client, tmp_path):
    with pytest.raises(SystemExit, match="not submitted. Your answer is an open file"):
        client._serialize((tmp_path / "f").open("w"))
