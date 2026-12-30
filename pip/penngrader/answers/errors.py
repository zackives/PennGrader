"""Explains to students why an answer can't be sent, opened or run."""

import collections
import importlib
import io
import re
import sys

PYTHON = '{}.{}'.format(*sys.version_info[:2])
LONGEST = 1500
UNREADABLE = ('The grader could not read your answer. Submit it again. If that doesn\'t help, upgrade penngrader-client '
              'and restart the notebook.')
SOURCES = {}  # Name given to a piece of the student's code -> its lines


class AnswerProblem(Exception):
    """The message is a full explanation for the student."""


def missing(module, name=None):
    """Explain that the grader lacks a package, or has another version of it."""
    package = module.split('.')[0]
    try:
        found = importlib.import_module(package)
    except Exception as error:
        if isinstance(error, ModuleNotFoundError) and error.name == package:
            return 'Your answer uses the package {}, which the grader (Python {}) doesn\'t have. Use a package from the ' \
                   'assignment, or ask the course staff to add it. If {} is your own file, put its code in the ' \
                   'notebook.'.format(package, PYTHON, package)
        return 'Your answer uses the package {}, which the grader could not import: {}'.format(package, _text(error))
    version = getattr(found, '__version__', None)
    place = 'version of {} ({})'.format(package, version) if isinstance(version, str) else 'Python ' + PYTHON
    return 'Your answer uses {}, which isn\'t in the grader\'s {}. You may have a different version.'.format(
        '.'.join(filter(None, (module, name))), place)


def cannot_send(answer, culprit, reason):
    """Explain why an answer can't be packaged. The culprit is the value inside it that caused this."""
    kind = type(culprit)
    advice = 'Submit plain values instead, such as numbers, text, lists or a DataFrame.'
    what = 'an object of type {}'.format(kind.__name__ if kind.__module__ in ('builtins', '__main__')
                                         else kind.__module__ + '.' + kind.__name__)
    if isinstance(culprit, io.IOBase):
        what, advice = 'an open file', 'Submit what you read from the file instead.'
    elif isinstance(culprit, collections.abc.Generator):
        what, advice = 'a generator', 'Submit its contents instead, for example list(answer).'
    elif isinstance(culprit, collections.abc.Iterator):
        advice = 'Submit its contents instead, for example list(answer).'
    elif re.search('Connection|Cursor|Session$|Client$', kind.__name__):
        advice = 'Submit the result of your query instead, such as a DataFrame.'
    elif reason:
        what += ' ({})'.format(reason)
    return 'Your answer {} {}, which can\'t be sent to the grader. {}'.format(
        'is' if culprit is answer else 'contains', what, advice)


def explain(error):
    """Describe an error in the student's code."""
    if isinstance(error, AnswerProblem):
        return _clean(str(error))
    if isinstance(error, ModuleNotFoundError) and error.name:
        return missing(error.name)
    text = _text(error)
    if isinstance(error, FileNotFoundError):
        text += '. Files on your computer aren\'t available to the grader.'
    return text + _place(error)


def explain_test(error):
    """Describe an error in the test, without the test's code."""
    return _text(error)


def _text(error):
    """The type and message of an error. Some errors have no message, and a KeyError's is only the key."""
    kind, text = type(error).__name__, _clean(str(error))
    if isinstance(error, KeyError) and text:
        text += ' (there is no column or key with this name)'
    return '{}: {}'.format(kind, text) if text else kind


def _clean(text):
    """Remove the grader's folders, and names that come from how it rebuilds a class."""
    text = re.sub(r"(<module '[^']*') from '[^']*'>", r'\1>', text)
    text = re.sub(r'/(?:var/(?:task|lang|runtime)|opt)/(?:[^\s\'":/]+/)*', '', text)
    return text.replace('outer.<locals>.', '')[:LONGEST]


def add_source(source, shift=0):
    """Return a file name for code from the answer, so that errors can show the line. Shift counts lines put before."""
    name = '<answer {}>'.format(len(SOURCES))
    SOURCES[name] = [''] * shift + source.splitlines()
    return name


def _place(error):
    """Name the last line of the student's own code that led to the error."""
    found, step = '', error.__traceback__
    while step:
        code, line = step.tb_frame.f_code, step.tb_lineno
        if code.co_filename in SOURCES or 'ipykernel' in code.co_filename or code.co_filename.startswith('<ipython'):
            lines = SOURCES.get(code.co_filename, [])
            number = line - code.co_firstlineno + 1
            found = ' (line {}{}{})'.format(
                number, '' if code.co_name == '<module>' else ' of ' + code.co_name,
                ': ' + lines[line - 1].strip()[:200] if line <= len(lines) else '')
        step = step.tb_next
    return found
