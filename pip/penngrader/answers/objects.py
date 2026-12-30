"""Sends functions, classes and other objects, with everything that they use.

Functions and classes travel as source code, so they don't depend on the Python version. Objects travel as the
arguments that rebuild them, like pickle but as JSON. Pickled data is the last resort. Loading runs the input's
code, so only the student's sandbox may do it.
"""

import ast
import base64
import builtins
import copyreg
import dis
import functools
import importlib
import inspect
import io
import json
import linecache
import os
import pickle
import re
import site
import sys
import sysconfig
import types
import __future__

from . import data, errors

FORMAT = 'penngrader-json:'
_FUTURE = {name: getattr(__future__, name).compiler_flag for name in __future__.all_feature_names}
_CACHED = type(functools.lru_cache(lambda: None))


class NoSource(Exception):
    pass


def dumps(answer):
    """Return the answer as text for the grader. Raises AnswerProblem if it can't be sent."""
    try:
        node = ObjectEncoder().encode(answer)
        try:
            data.Decoder().decode(node)
        except data.NeedsCode:
            try:
                ObjectDecoder().load(node)
            except Exception as reason:
                node = ObjectEncoder().pickled(answer, reason)
    except data.NotData as problem:
        culprit, reason = problem.culprit or (answer, problem)
        raise errors.AnswerProblem(errors.cannot_send(answer, culprit, reason)) from None
    return FORMAT + json.dumps({'version': 1, 'python': list(sys.version_info[:2]), 'answer': node},
                               allow_nan=False, separators=(',', ':'))


def has_pickle(text):
    """Does the answer hold compiled code, which needs the same Python version?"""
    return '"$":"pickle"' in text


def has_source(text):
    """Does the answer hold source code, which an older Python version may not be able to read?"""
    return '"$":"function"' in text or '"$":"class"' in text


def _library_folders():
    folders = {sysconfig.get_path(name) for name in ('stdlib', 'platstdlib', 'purelib', 'platlib')}
    folders.update(site.getsitepackages() if hasattr(site, 'getsitepackages') else [])
    folders.add(site.getusersitepackages())
    return tuple(os.path.realpath(folder) + os.sep for folder in folders if folder)


_LIBRARIES = _library_folders()


def is_local(module):
    """Is this the notebook, or a file of the student's that the grader doesn't have?"""
    if module in (None, '__main__', '__mp_main__'):
        return True
    path = getattr(sys.modules.get(module), '__file__', None)
    return bool(path) and not os.path.realpath(path).startswith(_LIBRARIES)


def global_names(code):
    """Names that the code, or code inside it, looks up outside its own variables."""
    names = {step.argval for step in dis.get_instructions(code) if step.opname in ('LOAD_GLOBAL', 'LOAD_NAME')}
    return names.union(*(global_names(item) for item in code.co_consts if isinstance(item, types.CodeType)))


def _attributes(code):
    return set(code.co_names).union(*(_attributes(c) for c in code.co_consts if isinstance(c, types.CodeType)))


# Finding source code

def _parse(filename):
    lines = linecache.getlines(filename)
    if not lines:
        raise NoSource(filename)
    text = ''.join(lines)
    try:
        return text, ast.parse(text)
    except SyntaxError:  # Notebook commands such as %time and !pip
        text = ''.join('\n' if line.lstrip()[:1] in ('%', '!') else line for line in lines)
        try:
            return text, ast.parse(text)
        except SyntaxError:
            raise NoSource(filename)


def _first_line(node):
    return min([node.lineno] + [item.lineno for item in getattr(node, 'decorator_list', [])])


def _segment(text, node):
    """Return the code of a node. A nested function or class keeps its indentation."""
    if isinstance(node, ast.Lambda):
        return ast.get_source_segment(text, node)
    lines = text.splitlines(keepends=True)[_first_line(node) - 1:node.end_lineno]
    return ''.join(lines).rstrip('\n')


def _future_flags(code):
    return [name for name, flag in _FUTURE.items() if flag and code.co_flags & flag]


def function_source(function):
    code = function.__code__
    text, tree = _parse(code.co_filename)
    if code.co_name == '<lambda>':
        spots = [(a, c) for a, _, c, _ in code.co_positions() if a and c is not None]
        found = [node for node in ast.walk(tree) if isinstance(node, ast.Lambda) and node.lineno == code.co_firstlineno]
        found = [node for node in found if all((node.body.lineno, node.body.col_offset) <= spot <=
                                               (node.body.end_lineno, node.body.end_col_offset)
                                               for spot in spots if spot != (node.lineno, 0))] or found
    else:
        found = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and node.name == code.co_name and _first_line(node) == code.co_firstlineno]
    flags = _future_flags(code)
    for node in found:
        source = _segment(text, node)
        if any(_same(made, code) for made in _compiled(tree, flags, code)):
            return source, flags
    raise NoSource(code.co_name)


def _compiled(tree, flags, code):
    """Compile the whole cell or file again, and yield the functions with the same name and line."""
    def walk(item):
        for inner in item.co_consts:
            if isinstance(inner, types.CodeType):
                if (inner.co_name, inner.co_firstlineno) == (code.co_name, code.co_firstlineno):
                    yield inner
                yield from walk(inner)
    options = _flag_bits(flags) | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
    return walk(compile(tree, code.co_filename, 'exec', options, dont_inherit=True))


def _same(new, old):
    """Check that the source is what the function was made from. The file may have changed since."""
    if (new.co_code, new.co_names, new.co_varnames, new.co_freevars) != \
            (old.co_code, old.co_names, old.co_varnames, old.co_freevars) or len(new.co_consts) != len(old.co_consts):
        return False
    return all(_same(a, b) if isinstance(a, types.CodeType) and isinstance(b, types.CodeType) else
               type(a) is type(b) and repr(a) == repr(b) or isinstance(a, frozenset) and a == b
               for a, b in zip(new.co_consts, old.co_consts))


def compile_function(source, free, flags):
    """Compile one function without running anything, such as its decorators."""
    if source.startswith(('lambda', '(')):
        body = ast.parse('(' + source + '\n)').body
    else:
        body = ast.parse(source if source[:1] not in ' \t' else 'if 1:\n' + source).body
        body = body[0].body if source[:1] in ' \t' else body
    if free:
        outer = ast.parse('def outer({}): pass'.format(', '.join(free)))
        outer.body[0].body = body
        body = outer.body
    filename = errors.add_source(source, shift=source[:1] in ' \t')
    code = compile(ast.Module(body, []), filename, 'exec', _flag_bits(flags), dont_inherit=True)
    name = '<lambda>' if source.startswith(('lambda', '(')) else body[0].body[0].name if free else body[0].name
    if free:
        code = next(item for item in code.co_consts if isinstance(item, types.CodeType) and item.co_name == 'outer')
    return next(item for item in code.co_consts if isinstance(item, types.CodeType) and item.co_name == name)


def _flag_bits(flags):
    return sum(_FUTURE[name] for name in set(flags) if name in _FUTURE)


def _class_functions(kind):
    for item in vars(kind).values():
        item = getattr(item, '__func__', None) or getattr(item, 'fget', None) or item
        item = inspect.unwrap(item) if callable(item) else item
        if isinstance(item, types.FunctionType):
            yield item


def _class_files(kind):
    for function in _class_functions(kind):
        if function.__qualname__.startswith(kind.__qualname__ + '.'):
            yield function.__code__.co_filename
    module = sys.modules.get(kind.__module__)
    if getattr(module, '__file__', None):
        yield module.__file__
    # Notebook cells, newest first
    yield from [name for name in reversed(list(linecache.cache)) if 'ipykernel' in name or name.startswith('<ipython')]


def class_source(kind):
    line = vars(kind).get('__firstlineno__')
    methods = {f.__code__.co_firstlineno: f.__code__ for f in _class_functions(kind)
               if f.__qualname__ == '{}.{}'.format(kind.__qualname__, f.__name__) and linecache.getlines(f.__code__.co_filename)}
    for filename in dict.fromkeys(_class_files(kind)):
        try:
            text, tree = _parse(filename)
        except NoSource:
            continue
        nodes = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef) and node.name == kind.__name__]
        for node in reversed(nodes):
            inside = all(node.lineno <= first <= node.end_lineno for first in methods)
            if inside and (line is None or line in (node.lineno, _first_line(node))) and _same_methods(node, methods):
                flags = {name for code in methods.values() for name in _future_flags(code)}
                flags.update(name for item in tree.body if isinstance(item, ast.ImportFrom) and item.module == '__future__'
                             for name in [alias.name for alias in item.names])
                return _segment(text, node), node, sorted(flags)
    raise NoSource(kind.__name__)


def _same_methods(node, methods):
    """Check that the class still has these methods, by name and arguments."""
    found = {_first_line(item): item for item in ast.walk(node) if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for first, code in methods.items():
        item = found.get(first)
        if item is None:
            if code.co_name == '<lambda>':
                continue
            return False
        names = [arg.arg for arg in item.args.posonlyargs + item.args.args]
        if item.name != code.co_name or names != list(code.co_varnames[:code.co_argcount]):
            return False
    return True


def _names_at_definition(node):
    """Names that a class needs while it is being defined: bases, decorators, defaults and its body."""
    names, inner = set(), []

    def visit(item):
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            inner.append(item)
            args = item.args
            parts = args.defaults + [d for d in args.kw_defaults if d] + getattr(item, 'decorator_list', [])
            parts += [a.annotation for a in args.args + args.posonlyargs + args.kwonlyargs + [args.vararg, args.kwarg]
                      if a and a.annotation]
            parts += [item.returns] if getattr(item, 'returns', None) else []
        else:
            parts = ast.iter_child_nodes(item)
            if isinstance(item, ast.Name):
                names.add(item.id)
        for part in parts:
            visit(part)
    visit(node)
    return names


# Sending

class ObjectEncoder(data.Encoder):

    def __init__(self):
        super().__init__()
        self.sent = {}  # module -> names already sent with an earlier function

    def other(self, value):
        try:
            return self.object(value)
        except (NoSource, data.NotData, pickle.PicklingError, TypeError, AttributeError, RecursionError) as reason:
            self.memo.pop(id(value), None)
            return self.pickled(value, reason)

    def object(self, value):
        if isinstance(value, types.FunctionType):
            return self.function(value) if is_local(value.__module__) or '<locals>' in value.__qualname__ or \
                value.__name__ == '<lambda>' else self.library(value)
        if isinstance(value, type):
            return self.class_(value) if is_local(value.__module__) else self.library(value)
        if isinstance(value, types.ModuleType):
            return self.module(value, set())
        if isinstance(value, _CACHED):
            info = value.cache_parameters()
            return self.remember(value, {'$': 'cached', 'max': info['maxsize'], 'typed': info['typed'],
                                         'v': self.node(value.__wrapped__)})
        if isinstance(value, functools.partial) and type(value) is functools.partial:
            return self.remember(value, {'$': 'partial', 'f': self.node(value.func), 'args': self.items(value.args),
                                         'kwargs': self.pairs(dict(value.keywords), {})['v']})
        if isinstance(value, types.MethodType):
            return self.remember(value, {'$': 'method', 'self': self.node(value.__self__), 'name': value.__func__.__name__})
        if isinstance(value, (property, staticmethod, classmethod)):
            parts = [value.fget, value.fset, value.fdel] if isinstance(value, property) else [value.__func__]
            return {'$': 'descriptor', 'kind': type(value).__name__, 'v': [self.node(part) for part in parts]}
        return self.rebuilt(value)

    def library(self, value, name=None):
        """Refer to something that the grader's libraries have too."""
        name = name or getattr(value, '__qualname__', None) or value.__name__
        module = getattr(value, '__module__', None) or pickle.whichmodule(value, name)
        if is_local(module) or find(module, name) is not value:
            raise data.NotData('{} was not found in a library'.format(name))
        return self.remember(value, {'$': 'global', 'module': module, 'name': name})

    def module(self, value, wanted):
        if not is_local(value.__name__):
            return {'$': 'module', 'name': value.__name__}
        names = {name for name in wanted if name in vars(value)}
        node = self.remember(value, {'$': 'local_module', 'name': value.__name__, 'names': {}})
        for name in sorted(names):
            node['names'][name] = self.node(vars(value)[name])
        return node

    def variables(self, scope, module, names, wanted):
        """Encode the variables with these names. The ones that can't be sent fail only if they are used."""
        sent = self.sent.setdefault(module, set())
        found = {}
        for name in sorted(names):
            if name in sent or name not in scope:
                continue
            sent.add(name)
            value = scope[name]
            if isinstance(value, types.ModuleType) and is_local(value.__name__):
                known = self.memo.get(id(value))
                node = self.module(value, wanted)
                if known:
                    known[1]['names'].update(node['names'])
                    self.memo[id(value)] = known
                    node = self.node(value)
                found[name] = node
                continue
            try:
                found[name] = self.node(value)
            except (data.NotData, ValueError) as reason:
                found[name] = {'$': 'unavailable', 'name': name, 'kind': type(value).__name__, 'why': str(reason)[:200]}
        return found

    def function(self, value):
        source, flags = function_source(value)
        code, module = value.__code__, value.__module__ or '__main__'
        node = self.remember(value, {'$': 'function', 'name': value.__name__, 'qualname': value.__qualname__,
                                     'module': module, 'source': source, 'flags': flags, 'free': list(code.co_freevars)})
        node['cells'] = [self.cell(cell) for cell in value.__closure__ or ()]
        node['defaults'] = self.node(value.__defaults__)
        node['kwdefaults'] = self.node(value.__kwdefaults__)
        if vars(value):
            node['attributes'] = self.pairs(vars(value), {})['v']
        node['globals'] = self.variables(value.__globals__, module, global_names(code), _attributes(code))
        return node

    def cell(self, cell):
        if id(cell) in self.memo:
            return self.node(cell)
        node = self.remember(cell, {'$': 'cell'})
        try:
            node['v'] = self.node(cell.cell_contents)
        except ValueError:
            pass  # Empty
        return node

    def class_(self, value):
        source, tree, flags = class_source(value)
        # Methods that a decorator such as @dataclass made have no source, and are made again
        module, functions = value.__module__, [f for f in _class_functions(value) if linecache.getlines(f.__code__.co_filename)]
        cells = {name: cell for f in functions for name, cell in zip(f.__code__.co_freevars, f.__closure__ or ())
                 if name != '__class__'}
        scope = next((f.__globals__ for f in functions if f.__module__ == module), None)
        scope = scope or vars(sys.modules[module])
        node = self.remember(value, {'$': 'class', 'name': value.__name__, 'qualname': value.__qualname__,
                                     'module': module, 'source': source, 'flags': flags})
        # An annotation can name something that doesn't exist, when it isn't evaluated
        needs = _names_at_definition(tree) - {value.__name__}
        wanted = {item.attr for item in ast.walk(tree) if isinstance(item, ast.Attribute)}
        node['needs'] = self.variables(scope, module, needs - set(cells), wanted)
        node['cells'] = [[name, self.cell(cell)] for name, cell in cells.items()]
        used = {name for item in ast.walk(tree) if isinstance(item, ast.Name) for name in [item.id]}
        node['globals'] = self.variables(scope, module, used - set(cells), wanted)
        node['changes'] = self.changes(value, tree)
        return node

    def changes(self, value, tree):
        """Attributes that were added or replaced after the class was defined."""
        defined = {item.name for item in tree.body if hasattr(item, 'name')}
        defined |= {name.id for item in tree.body for name in ast.walk(item)
                    if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store)}
        changed = {}
        for name, item in vars(value).items():
            inner = getattr(item, '__func__', item)
            if isinstance(inner, types.FunctionType):
                made_here = inner.__qualname__ == '{}.{}'.format(value.__qualname__, inner.__name__)
                if not linecache.getlines(inspect.unwrap(inner).__code__.co_filename) or \
                        made_here and name in defined or name.startswith('__annotate'):
                    continue
            elif name in defined or name.startswith('_') or tree.decorator_list or tree.keywords:
                continue
            changed[name] = self.node(item)
        return changed

    def rebuilt(self, value):
        """Encode what pickle would use to rebuild the object."""
        kind = type(value)
        reduce = copyreg.dispatch_table.get(kind)
        parts = reduce(value) if reduce else value.__reduce_ex__(4)
        if isinstance(parts, str):
            return self.library(value, parts)
        function, args, state, items, pairs = (tuple(parts) + (None,) * 5)[:5]
        if len(parts) > 5 and parts[5] is not None:
            raise data.NotData('{} has its own way to be restored'.format(kind.__name__))
        node = {'$': 'object', 'type': kind.__name__}
        if function is copyreg.__newobj_ex__:
            node.update(new=self.node(args[0]), args=self.items(args[1]), kwargs=self.pairs(dict(args[2]), {})['v'])
        elif function is copyreg.__newobj__:
            node.update(new=self.node(args[0]), args=self.items(args[1:]))
        else:
            node.update(call=self.node(function), args=self.items(args))
        self.remember(value, node)
        if state is not None:
            node['state'] = self.node(state)
        if items is not None:
            node['items'] = [self.node(item) for item in items]
        if pairs is not None:
            node['pairs'] = [[self.node(key), self.node(item)] for key, item in pairs]
        return node

    def pickled(self, value, reason):
        import dill
        try:
            if isinstance(value, io.IOBase):
                raise data.NotData('it is an open file')
            raw = dill.dumps(value, recurse=True)
        except Exception:
            problem = data.NotData('{} can\'t be sent to the grader'.format(_describe(value)))
            problem.culprit = getattr(reason, 'culprit', None) or (value, reason)
            raise problem
        return self.remember(value, {'$': 'pickle', 'v': base64.b64encode(raw).decode('ascii')})


def _describe(value):
    return getattr(value, '__name__', None) or 'an object of type ' + type(value).__name__


# Loading

def find(module, name):
    try:
        value = importlib.import_module(module)
        for part in name.split('.'):
            value = getattr(value, part)
        return value
    except (ImportError, AttributeError, ValueError):
        return None


class Unavailable:
    """Stands for a variable that could not be sent."""

    def __init__(self, name, kind, why):
        self.__dict__['_message'] = "'{}' ({}) can't be sent to the grader. Pass it to your function instead, or " \
                                    'create it inside the function.'.format(name, kind)

    def _fail(self, *args, **kwargs):
        raise RuntimeError(self.__dict__['_message'])

    __getattr__ = __setattr__ = __call__ = __getitem__ = __iter__ = __len__ = __enter__ = __bool__ = _fail


class ObjectDecoder(data.Decoder):

    def __init__(self, modules=None):
        super().__init__()
        self.modules = {} if modules is None else modules  # The variables of the student's notebook and files
        self.later = []

    def load(self, node):
        value = self.decode(node)
        for scope, name, number in self.later:
            scope[name] = self.known[number]
        return value

    def other(self, node):
        read = getattr(self, 'open_' + str(node['$']), None)
        if read is None:
            raise errors.AnswerProblem(errors.UNREADABLE)
        return read(node)

    def scope(self, module):
        if module not in self.modules:
            self.modules[module] = {'__name__': module, '__builtins__': builtins}
        return self.modules[module]

    def fill_scope(self, scope, names):
        for name, node in names.items():
            if isinstance(node, dict) and node.get('$') == 'ref' and node['id'] not in self.known:
                self.later.append((scope, name, node['id']))
            else:
                scope[name] = self.decode(node)

    def open_module(self, node):
        try:
            return importlib.import_module(node['name'])
        except ModuleNotFoundError as error:
            raise errors.AnswerProblem(errors.missing(error.name)) from None

    def open_local_module(self, node):
        module = types.ModuleType(node['name'])
        self.know(node, module)
        # Its functions use the scope with the same name, so share the variables
        scope = self.scope(node['name'])
        self.fill_scope(scope, node['names'])
        module.__class__ = type('Module', (types.ModuleType,), {'__getattr__': lambda self, name: _lookup(scope, name)})
        return module

    def open_global(self, node):
        value = find(node['module'], node['name'])
        if value is None:
            raise errors.AnswerProblem(errors.missing(node['module'], node['name']))
        return self.know(node, value)

    def open_unavailable(self, node):
        return Unavailable(node['name'], node['kind'], node['why'])

    def open_cell(self, node):
        cell = self.know(node, types.CellType())
        if 'v' in node:
            value = node['v']
            if isinstance(value, dict) and value.get('$') == 'ref' and value['id'] not in self.known:
                self.later.append((_CellScope(cell), None, value['id']))
            else:
                cell.cell_contents = self.decode(value)
        return cell

    def open_function(self, node):
        scope = self.scope(node['module'])
        code = compile_function(node['source'], node['free'], node['flags'])
        cells = dict(zip(node['free'], [self.decode(cell) for cell in node['cells']]))
        function = types.FunctionType(code, scope, node['name'], None, tuple(cells[name] for name in code.co_freevars))
        self.know(node, function)
        function.__qualname__, function.__module__ = node['qualname'], node['module']
        function.__defaults__ = self.decode(node['defaults'])
        function.__kwdefaults__ = self.decode(node['kwdefaults'])
        self.fill_scope(scope, node['globals'])
        for key, item in node.get('attributes', []):
            setattr(function, key, self.decode(item))
        return function

    def open_class(self, node):
        scope = self.scope(node['module'])
        self.fill_scope(scope, node['needs'])
        cells = {name: self.decode(cell) for name, cell in node['cells']}
        tree = ast.parse(node['source'] if node['source'][:1] not in ' \t' else 'if 1:\n' + node['source'])
        body = tree.body if node['source'][:1] not in ' \t' else tree.body[0].body
        outer = ast.parse('def outer({}): return {}'.format(', '.join(cells), node['name']))
        outer.body[0].body = body + outer.body[0].body
        names = {}
        filename = errors.add_source(node['source'], shift=node['source'][:1] in ' \t')
        exec(compile(outer, filename, 'exec', _flag_bits(node['flags']), dont_inherit=True), scope, names)
        value = names['outer'](*(cell.cell_contents for cell in cells.values()))
        value.__qualname__ = node['qualname']
        self.know(node, value)
        self.fill_scope(scope, node['globals'])
        for name, item in node['changes'].items():
            setattr(value, name, self.decode(item))
        return value

    def open_cached(self, node):
        return self.know(node, functools.lru_cache(node['max'], node['typed'])(self.decode(node['v'])))

    def open_partial(self, node):
        kwargs = {self.decode(key): self.decode(item) for key, item in node['kwargs']}
        return self.know(node, functools.partial(self.decode(node['f']), *self.decode(node['args']), **kwargs))

    def open_method(self, node):
        return self.know(node, getattr(self.decode(node['self']), node['name']))

    def open_descriptor(self, node):
        return getattr(builtins, node['kind'])(*self.decode(node['v']))

    def open_object(self, node):
        if 'new' in node:
            kind = self.decode(node['new'])
            args = self.decode(node['args'])
            value = kind.__new__(kind, *args, **{self.decode(k): self.decode(v) for k, v in node.get('kwargs', [])})
        else:
            value = self.decode(node['call'])(*self.decode(node['args']))
        self.know(node, value)
        value_items, pairs = node.get('items'), node.get('pairs')
        for item in value_items or []:
            value.append(self.decode(item)) if hasattr(value, 'append') else value.add(self.decode(item))
        for key, item in pairs or []:
            value[self.decode(key)] = self.decode(item)
        if 'state' in node:
            _restore(value, self.decode(node['state']))
        return value

    def open_pickle(self, node):
        return self.know(node, load_pickle(base64.b64decode(node['v'])))


class _CellScope:
    """Lets a cell be filled like a variable, once its value is known."""

    def __init__(self, cell):
        self.cell = cell

    def __setitem__(self, _, value):
        self.cell.cell_contents = value


def _lookup(scope, name):
    if name not in scope:
        raise AttributeError(name)
    return scope[name]


def _restore(value, state):
    """Do what pickle does with an object's state."""
    restore = getattr(value, '__setstate__', None)
    if restore is not None:
        return restore(state)
    slots = None
    if isinstance(state, tuple) and len(state) == 2:
        state, slots = state
    if state:
        value.__dict__.update(state)
    for name, item in (slots or {}).items():
        setattr(value, name, item)


def load_pickle(raw):
    """Open pickled data. Runs the student's code."""
    import dill
    try:
        return dill.loads(raw)
    except ModuleNotFoundError as error:
        problem = errors.missing(error.name)
    except errors.AnswerProblem:
        raise
    except Exception as error:
        found = re.match(r"Can't get attribute '([^']+)' on <module '([^']+)'", str(error))
        if found and found[2] != '__main__':
            problem = errors.missing(found[2], found[1])
        else:
            problem = 'The grader could not open your answer, because it was sent as a pickle, which depends on the ' \
                      'versions of Python and its packages. The grader runs Python {}. Submit plain values such as ' \
                      'numbers, lists or a DataFrame if you can, and upgrade penngrader-client. The error was: {}'.format(errors.PYTHON,
                                                                                         errors.explain(error))
    raise errors.AnswerProblem(problem)


def parse(text):
    """Return the parts of an answer, without opening it."""
    try:
        return json.loads(text[len(FORMAT):])['answer']
    except (ValueError, KeyError, TypeError):
        raise errors.AnswerProblem(errors.UNREADABLE) from None


def loads(text):
    """Open an answer. Runs the student's code."""
    try:
        return ObjectDecoder().load(parse(text))
    except SyntaxError as error:
        raise errors.AnswerProblem('The grader runs Python {}, which can\'t read part of your code: {}'.format(
            errors.PYTHON, error)) from None
