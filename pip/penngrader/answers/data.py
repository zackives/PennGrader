"""Converts data to JSON and back. Decoding never runs code from the input."""

import base64
import collections
import datetime
import decimal
import fractions
import io
import math
import pathlib
import sys
import uuid
import zlib

# Tables with more cells than this travel as Parquet, if the library for it is installed
JSON_TABLE_CELLS = 2000
MAX_SPARK_ROWS = 50_000
MAX_DEPTH = 200
# Decompressed size of one array or table, so that a small request can't fill the memory
MAX_BYTES = 1 << 30

_PLAIN = {type(None), bool, str}
_BIG = 2 ** 53


class NotData(Exception):
    """The value can't be sent as data."""

    culprit = None  # The value inside it that caused this, once known, in a tuple


class NeedsCode(Exception):
    """The input holds code or objects, which only the student's sandbox may open."""


def loaded(name):
    """Return a library if it is already in use. A value of its types can't exist otherwise."""
    return sys.modules.get(name)


def _pack(raw):
    return base64.b64encode(zlib.compress(raw, 1)).decode('ascii')


def _unpack(text):
    stream = zlib.decompressobj()
    raw = stream.decompress(base64.b64decode(text), MAX_BYTES)
    if stream.unconsumed_tail:
        raise ValueError('The answer is too large.')
    return raw


class _List(list):
    """A list or plain dictionary in the output, which gets a number if it is used twice."""
    number = None


class _Dict(dict):
    number = None


class Encoder:
    """Subclasses override other() to send values that aren't data."""

    def __init__(self):
        self.memo = {}  # id -> (value, node). Holding the value keeps its id from being reused.
        self.count = 0
        self.depth = 0

    def encode(self, value):
        return _finish(self.node(value))

    def other(self, value):
        raise NotData('{} is not supported'.format(type(value).__name__))

    def node(self, value):
        kind = type(value)
        if kind in _PLAIN:
            return value
        if kind is int:
            return value if -_BIG < value < _BIG else {'$': 'int', 'v': hex(value)}
        if kind is float:
            return value if math.isfinite(value) else {'$': 'float', 'v': repr(value)}
        if id(value) in self.memo:
            node = self.memo[id(value)][1]
            if node is None:
                raise NotData('{} refers to itself'.format(kind.__name__))
            number = node.number if isinstance(node, (_List, _Dict)) else node.get('id')
            if number is None:
                self.count += 1
                number = self.count
                if isinstance(node, (_List, _Dict)):
                    node.number = number
                else:
                    node['id'] = number
            return {'$': 'ref', 'id': number}
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise NotData('The value is nested too deeply')
        try:
            return self.container(value, kind)
        finally:
            self.depth -= 1

    def remember(self, value, node):
        self.memo[id(value)] = (value, node)
        return node

    def container(self, value, kind):
        if kind is list:
            node = self.remember(value, _List())
            node.extend(self.items(value))
            return node
        if kind is dict:
            if all(type(key) is str and key != '$' for key in value):
                node = self.remember(value, _Dict())
                node.update({key: self.node(item) for key, item in value.items()})
                return node
            return self.pairs(value, {'$': 'dict'})
        if kind in (tuple, set, frozenset):
            node = {'$': kind.__name__}
            self.remember(value, None if kind is not set else node)
            node['v'] = self.items(value)
            return self.remember(value, node)
        simple = _SIMPLE.get(kind)
        if simple:
            return {'$': kind.__name__, 'v': simple[0](value)}
        if kind in (collections.Counter, collections.OrderedDict):
            return self.pairs(value, {'$': kind.__name__})
        if kind is collections.deque:
            node = self.remember(value, {'$': 'deque', 'max': value.maxlen})
            node['v'] = self.items(value)
            return node
        if isinstance(value, tuple) and hasattr(kind, '_fields') and kind.__new__ is not tuple.__new__:
            return {'$': 'namedtuple', 'name': kind.__name__, 'fields': list(kind._fields), 'v': self.items(value)}
        for root in [base.__module__.split('.')[0] for base in kind.__mro__]:
            encode = _LIBRARIES.get(root)
            if encode:
                node = encode(self, value)
                if node is not None:
                    return self.remember(value, node)
        return self.other(value)

    def items(self, values):
        kinds = set(map(type, values))
        if kinds <= _PLAIN or kinds == {float} and all(map(math.isfinite, values)):
            return list(values)
        return [self.node(item) for item in values]

    def pairs(self, value, node):
        self.remember(value, node)
        node['v'] = [[self.node(key), self.node(item)] for key, item in value.items()]
        return node


def _finish(node):
    """Give shared lists and dictionaries a place for their number."""
    if isinstance(node, _List):
        items = [_finish(item) for item in node]
        return items if node.number is None else {'$': 'list', 'id': node.number, 'v': items}
    if isinstance(node, _Dict) and node.number is not None:
        return {'$': 'dict', 'id': node.number, 'v': [[key, _finish(item)] for key, item in node.items()]}
    if isinstance(node, dict):
        return {key: _finish(item) for key, item in node.items()}
    if isinstance(node, (list, tuple)):
        return [item if type(item) in _PLAIN or type(item) in (int, float) else _finish(item) for item in node]
    return node


_SIMPLE = {
    complex: (lambda v: [repr(v.real), repr(v.imag)], lambda v: complex(float(v[0]), float(v[1]))),
    bytes: (_pack, _unpack),
    bytearray: (lambda v: _pack(bytes(v)), lambda v: bytearray(_unpack(v))),
    range: (lambda v: [v.start, v.stop, v.step], lambda v: range(*map(int, v))),
    datetime.date: (lambda v: v.isoformat(), datetime.date.fromisoformat),
    datetime.timedelta: (lambda v: [v.days, v.seconds, v.microseconds],
                         lambda v: datetime.timedelta(*map(int, v))),
    decimal.Decimal: (str, decimal.Decimal),
    fractions.Fraction: (str, fractions.Fraction),
    uuid.UUID: (str, uuid.UUID),
    pathlib.PosixPath: (str, pathlib.Path),
    pathlib.WindowsPath: (lambda v: v.as_posix(), pathlib.Path),
}
_SIMPLE_DECODERS = {kind.__name__: decode for kind, (_, decode) in _SIMPLE.items()}


def _zone(value):
    """Return a time zone as text or as an offset in seconds."""
    if value is None:
        return None
    if isinstance(value, datetime.timezone):
        return value.utcoffset(None).total_seconds()
    return str(getattr(value, 'zone', None) or value)


def _read_zone(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.timezone(datetime.timedelta(seconds=value))
    import zoneinfo
    return zoneinfo.ZoneInfo(value)


def _pandas_zone(value):
    return value if isinstance(value, str) else _read_zone(value)  # pandas picks its own class for a name


def _encode_datetime(encoder, value):
    if type(value) in (datetime.datetime, datetime.time):
        return {'$': type(value).__name__, 'v': value.replace(tzinfo=None).isoformat(), 'zone': _zone(value.tzinfo)}


def _describe_dtype(dtype):
    if dtype.names:
        return {'names': list(dtype.names), 'offsets': [dtype.fields[name][1] for name in dtype.names],
                'formats': [_describe_dtype(dtype.fields[name][0]) for name in dtype.names], 'itemsize': dtype.itemsize}
    if dtype.subdtype:
        return [_describe_dtype(dtype.subdtype[0]), list(dtype.subdtype[1])]
    return dtype.str


def _dtype(text):
    import numpy as np
    if isinstance(text, dict):
        return np.dtype({**text, 'formats': [_dtype(item) for item in text['formats']]})
    if isinstance(text, list):
        return np.dtype((_dtype(text[0]), tuple(text[1])))
    dtype = np.dtype(text)
    if dtype.hasobject:
        raise ValueError('Unsupported array type.')
    return dtype


def _encode_numpy(encoder, value):
    import numpy as np
    if isinstance(value, np.generic):
        value, scalar = np.asarray(value), True
    elif isinstance(value, np.ma.MaskedArray):
        return {'$': 'masked', 'v': _encode_numpy(encoder, np.asarray(value.data)),
                'mask': _encode_numpy(encoder, np.ma.getmaskarray(value))}
    elif isinstance(value, np.ndarray):
        value, scalar = np.asarray(value), False
    else:
        return None
    node = {'$': 'scalar' if scalar else 'array', 'shape': list(value.shape)}
    if value.dtype == object:
        return dict(node, dtype='object', v=[encoder.node(item) for item in value.ravel()])
    if value.dtype.hasobject or type(value.dtype).__name__ == 'StringDType':
        return None
    return dict(node, dtype=_describe_dtype(value.dtype), v=_pack(value.tobytes()))


def _encode_pandas(encoder, value):
    import pandas as pd
    if value is pd.NaT or value is pd.NA:
        return {'$': 'NaT' if value is pd.NaT else 'NA'}
    if isinstance(value, pd.Timestamp):
        return {'$': 'Timestamp', 'v': value.tz_localize(None).isoformat(), 'zone': _zone(value.tzinfo), 'unit': value.unit}
    if isinstance(value, pd.Timedelta):
        return {'$': 'Timedelta', 'v': int(value.value)}
    if isinstance(value, pd.Interval):
        return {'$': 'Interval', 'v': [encoder.node(value.left), encoder.node(value.right)], 'closed': value.closed}
    if isinstance(value, pd.Period):
        return {'$': 'Period', 'v': str(value), 'freq': value.freqstr}
    if isinstance(value, pd.Index):
        return _index(encoder, value)
    if isinstance(value, pd.Series):
        return {'$': 'Series', 'name': encoder.node(value.name), 'index': _index(encoder, value.index),
                'v': _column(encoder, value.array)}
    if isinstance(value, pd.DataFrame):
        value = value if type(value) is pd.DataFrame else pd.DataFrame(value)
        if value.size > JSON_TABLE_CELLS:
            raw = _pandas_parquet(value)
            if raw is not None:
                return {'$': 'DataFrame', 'parquet': raw, 'columns': _index(encoder, value.columns)}
        return {'$': 'DataFrame', 'columns': _index(encoder, value.columns), 'index': _index(encoder, value.index),
                'v': [_column(encoder, value.iloc[:, i].array) for i in range(value.shape[1])]}
    if isinstance(value, pd.api.extensions.ExtensionArray):
        return {'$': 'extension', 'v': _column(encoder, value)}


def _pandas_parquet(frame):
    """Return the table as Parquet, or None if Parquet would change it."""
    import pandas as pd
    try:
        import pyarrow  # noqa: F401
        plain = frame.set_axis([str(i) for i in range(frame.shape[1])], axis=1)
        raw = plain.to_parquet(engine='pyarrow')
        pd.testing.assert_frame_equal(pd.read_parquet(io.BytesIO(raw), engine='pyarrow'), plain, check_freq=False)
        # Parquet gives back arrays for lists, which the comparison accepts
        for name in plain:
            if plain[name].dtype == object and not set(map(type, plain[name])) <= {str, bool, bytes, type(None)}:
                return None
        return base64.b64encode(raw).decode('ascii')
    except Exception:
        return None


def _index(encoder, index):
    import pandas as pd
    names = [encoder.node(name) for name in index.names]
    if isinstance(index, pd.RangeIndex):
        return {'$': 'RangeIndex', 'v': [index.start, index.stop, index.step], 'names': names}
    if isinstance(index, pd.MultiIndex):
        return {'$': 'MultiIndex', 'names': names,
                'v': [_column(encoder, index.get_level_values(i).array) for i in range(index.nlevels)]}
    return {'$': 'Index', 'v': _column(encoder, index.array), 'names': names}


def _column(encoder, array):
    import numpy as np
    import pandas as pd
    dtype = array.dtype
    if isinstance(dtype, pd.CategoricalDtype):
        return {'type': 'category', 'codes': encoder.node(np.asarray(array.codes)), 'ordered': bool(array.ordered),
                'categories': _index(encoder, array.categories)}
    if isinstance(dtype, pd.DatetimeTZDtype):
        return {'type': 'datetime', 'zone': _zone(dtype.tz), 'v': encoder.node(np.asarray(array.tz_convert(None)))}
    if isinstance(dtype, np.dtype) or type(dtype).__name__ == 'NumpyEADtype':
        return {'type': 'numpy', 'v': encoder.node(np.asarray(array))}
    if dtype.name in ('str', 'string', 'boolean') or dtype.name.startswith(('Int', 'UInt', 'Float')):
        return {'type': 'nullable', 'dtype': dtype.name,
                'v': [None if pd.isna(item) else encoder.node(item) for item in array]}
    if isinstance(dtype, (pd.IntervalDtype, pd.PeriodDtype, pd.ArrowDtype, pd.SparseDtype)):
        name = str(dtype) if isinstance(dtype, (pd.PeriodDtype, pd.ArrowDtype)) else 'object'
        return {'type': 'items', 'dtype': name, 'v': [encoder.node(item) for item in array]}
    raise NotData('{} columns are not supported'.format(dtype))


def _encode_polars(encoder, value):
    import polars as pl
    if isinstance(value, pl.LazyFrame):
        return {'$': 'LazyFrame', 'v': _polars_table(value.collect())}
    if isinstance(value, pl.DataFrame):
        return {'$': 'PolarsFrame', 'v': _polars_table(value)}
    if isinstance(value, pl.Series):
        return {'$': 'PolarsSeries', 'name': value.name, 'v': _polars_table(value.to_frame('v'))}
    if isinstance(value, pl.DataType):
        return {'$': 'PolarsType', 'v': _polars_table(pl.DataFrame(schema={'v': value}))}
    if isinstance(value, type) and issubclass(value, pl.DataType):
        return {'$': 'PolarsTypeName', 'v': value.__name__}
    if isinstance(value, pl.Schema):
        return {'$': 'PolarsSchema', 'v': _polars_table(pl.DataFrame(schema=value))}


def _polars_table(frame):
    import polars as pl
    for kind, write, read in (('parquet', 'write_parquet', pl.read_parquet), ('arrow', 'write_ipc', pl.read_ipc)):
        try:
            stream = io.BytesIO()
            getattr(frame, write)(stream)
            raw = stream.getvalue()
            copy = read(io.BytesIO(raw))
            if copy.schema == frame.schema and copy.equals(frame):
                return {kind: base64.b64encode(raw).decode('ascii'), 'width': frame.width, 'height': frame.height}
        except Exception:
            pass
    raise NotData('This polars table can\'t be converted')


def _encode_arrow(encoder, value):
    import pyarrow as pa
    if isinstance(value, pa.Table):
        stream = io.BytesIO()
        with pa.ipc.new_file(stream, value.schema) as writer:
            writer.write_table(value)
        return {'$': 'ArrowTable', 'v': base64.b64encode(stream.getvalue()).decode('ascii')}


def _encode_spark(encoder, value):
    kind = type(value).__name__
    if kind == 'DataFrame':
        frame = value.limit(MAX_SPARK_ROWS + 1).toPandas()
        if len(frame) > MAX_SPARK_ROWS:
            raise ValueError('Your Spark DataFrame has more than {:,} rows. Submit fewer, for example with '
                             '.limit().'.format(MAX_SPARK_ROWS))
        return encoder.node(frame)
    if kind == 'Row':
        return {'$': 'namedtuple', 'name': 'Row', 'fields': list(value.asDict()), 'v': encoder.items(tuple(value))}


def _encode_torch(encoder, value):
    import torch
    if isinstance(value, torch.Tensor) and value.layout is torch.strided and not value.is_quantized:
        array = value.detach().cpu().resolve_conj().resolve_neg()
        name = str(value.dtype).split('.')[1]
        if name == 'bfloat16':
            array = array.float()
        return {'$': 'tensor', 'dtype': name, 'v': _encode_numpy(encoder, array.contiguous().numpy()),
                'grad': value.requires_grad, 'parameter': isinstance(value, torch.nn.Parameter)}
    if isinstance(value, torch.Size):
        return {'$': 'Size', 'v': list(value)}
    if isinstance(value, torch.dtype):
        return {'$': 'torch.dtype', 'v': str(value).split('.')[1]}


def _encode_scipy(encoder, value):
    from scipy import sparse
    if sparse.issparse(value):
        table = value.tocoo()
        return {'$': 'sparse', 'format': value.format, 'array': isinstance(value, sparse.sparray),
                'shape': list(table.shape), 'v': [encoder.node(part) for part in (table.data, table.row, table.col)]}


_LIBRARIES = {'datetime': _encode_datetime, 'numpy': _encode_numpy, 'pandas': _encode_pandas,
              'polars': _encode_polars, 'pyarrow': _encode_arrow, 'pyspark': _encode_spark,
              'torch': _encode_torch, 'scipy': _encode_scipy}


class Decoder:
    """Subclasses override other() to read values that aren't data."""

    def __init__(self):
        self.known = {}

    def other(self, node):
        raise NeedsCode(str(node.get('$')))

    def decode(self, node):
        if isinstance(node, list):
            return [self.decode(item) if type(item) in (list, dict) else item for item in node]
        if not isinstance(node, dict):
            return node
        if '$' not in node:
            return {key: self.decode(item) for key, item in node.items()}
        tag = node['$']
        if tag == 'ref':
            return self.known[node['id']]
        read = getattr(self, 'read_' + tag, None) if tag in _TAGS else None
        if read:
            value = read(node)
        elif tag in _SIMPLE_DECODERS:
            value = _SIMPLE_DECODERS[tag](node['v'])
        elif tag in _LIBRARY_DECODERS:
            value = _LIBRARY_DECODERS[tag](self, node)
        else:
            return self.other(node)
        return self.know(node, value)

    def know(self, node, value):
        if 'id' in node:
            self.known[node['id']] = value
        return value

    def read_int(self, node):
        return int(node['v'], 16)

    def read_float(self, node):
        return float(node['v'])

    def read_list(self, node):
        value = self.know(node, [])
        value.extend(self.decode(item) for item in node['v'])
        return value

    def read_dict(self, node):
        return self.fill(self.know(node, {}), node)

    def read_Counter(self, node):
        return self.fill(self.know(node, collections.Counter()), node)

    def read_OrderedDict(self, node):
        return self.fill(self.know(node, collections.OrderedDict()), node)

    def fill(self, value, node):
        for key, item in node['v']:
            value[self.decode(key)] = self.decode(item)
        return value

    def read_tuple(self, node):
        return tuple(self.decode(node['v']))

    def read_set(self, node):
        value = self.know(node, set())
        value.update(self.decode(node['v']))
        return value

    def read_frozenset(self, node):
        return frozenset(self.decode(node['v']))

    def read_deque(self, node):
        value = self.know(node, collections.deque(maxlen=node['max']))
        value.extend(self.decode(node['v']))
        return value

    def read_namedtuple(self, node):
        kind = collections.namedtuple(node['name'], node['fields'], rename=True)
        return kind(*self.decode(node['v']))

    def read_datetime(self, node):
        return datetime.datetime.fromisoformat(node['v']).replace(tzinfo=_read_zone(node['zone']))

    def read_time(self, node):
        return datetime.time.fromisoformat(node['v']).replace(tzinfo=_read_zone(node['zone']))


_TAGS = {name[5:] for name in vars(Decoder) if name.startswith('read_')}


def _array(decoder, node):
    import numpy as np
    shape = tuple(int(size) for size in node['shape'])
    if node['dtype'] == 'object':
        array = np.empty(len(node['v']), dtype=object)
        for i, item in enumerate(node['v']):
            array[i] = decoder.decode(item)
        return array.reshape(shape)
    return np.frombuffer(bytearray(_unpack(node['v'])), dtype=_dtype(node['dtype'])).reshape(shape)


def _read_index(decoder, node):
    import pandas as pd
    names = decoder.decode(node['names'])
    if node['$'] == 'RangeIndex':
        return pd.RangeIndex(*map(int, node['v']), name=names[0])
    if node['$'] == 'MultiIndex':
        return pd.MultiIndex.from_arrays([_read_column(decoder, column) for column in node['v']], names=names)
    return pd.Index(_read_column(decoder, node['v']), name=names[0])


def _read_column(decoder, node):
    import pandas as pd
    if node['type'] == 'numpy':
        array = decoder.decode(node['v'])
        # Without this, pandas 3 turns columns of objects that hold only text into its own text type
        return pd.array(array, dtype=array.dtype) if array.dtype.kind in 'Mm' else array
    if node['type'] == 'category':
        return pd.Categorical.from_codes(decoder.decode(node['codes']), _read_index(decoder, node['categories']),
                                         ordered=node['ordered'])
    if node['type'] == 'datetime':
        return pd.DatetimeIndex(decoder.decode(node['v'])).tz_localize('UTC').tz_convert(_pandas_zone(node['zone'])).array
    values, dtype = decoder.decode(node['v']), node['dtype']
    if dtype == 'str' and int(pd.__version__.split('.')[0]) < 3:
        # The type for text that pandas 3 made the default. Before it, text columns hold objects.
        return pd.Series([float('nan') if value is None else value for value in values], dtype=object).array
    return pd.array(values, dtype=dtype)


def _read_series(decoder, node):
    import pandas as pd
    column = _read_column(decoder, node['v'])
    return pd.Series(column, index=_read_index(decoder, node['index']), name=decoder.decode(node['name']),
                     dtype=getattr(column, 'dtype', None))


def _read_frame(decoder, node):
    import pandas as pd
    if 'parquet' in node:
        frame = pd.read_parquet(io.BytesIO(base64.b64decode(node['parquet'])), engine='pyarrow')
    else:
        index = _read_index(decoder, node['index'])
        columns = [_read_column(decoder, column) for column in node['v']]
        frame = pd.DataFrame({i: pd.Series(column, index=index, dtype=column.dtype)
                              for i, column in enumerate(columns)}, index=index)
    frame.columns = _read_index(decoder, node['columns'])
    return frame


def _read_polars(node):
    import polars as pl
    if 'parquet' in node:
        return pl.read_parquet(io.BytesIO(base64.b64decode(node['parquet'])))
    return pl.read_ipc(io.BytesIO(base64.b64decode(node['arrow'])))


def _polars_type(decoder, node):
    import polars as pl
    kind = getattr(pl, node['v'], None)
    if not (isinstance(kind, type) and issubclass(kind, pl.DataType)):
        raise ValueError('Unknown polars type.')
    return kind


def _pandas(name):
    import pandas
    return getattr(pandas, name)


def _read_timestamp(decoder, node):
    value = _pandas('Timestamp')(node['v']).as_unit(node['unit'])
    return value if node['zone'] is None else value.tz_localize(_pandas_zone(node['zone']))


def _tensor(decoder, node):
    import torch
    value = torch.from_numpy(_array(decoder, node['v'])).to(_torch_type(decoder, {'v': node['dtype']}))
    if node['parameter']:
        return torch.nn.Parameter(value, requires_grad=node['grad'])
    return value.requires_grad_(node['grad'])


def _torch_type(decoder, node):
    import torch
    kind = getattr(torch, node['v'], None)
    if not isinstance(kind, torch.dtype):
        raise ValueError('Unknown tensor type.')
    return kind


def _sparse(decoder, node):
    from scipy import sparse
    data, row, column = decoder.decode(node['v'])
    kind = sparse.coo_array if node['array'] else sparse.coo_matrix
    return kind((data, (row, column)), shape=tuple(node['shape'])).asformat(node['format'])


def _masked(decoder, node):
    import numpy as np
    return np.ma.MaskedArray(_array(decoder, node['v']), mask=_array(decoder, node['mask']))


def _size(decoder, node):
    import torch
    return torch.Size(node['v'])


def _arrow(decoder, node):
    import pyarrow as pa
    return pa.ipc.open_file(io.BytesIO(base64.b64decode(node['v']))).read_all()


_LIBRARY_DECODERS = {
    'array': _array, 'scalar': lambda d, n: _array(d, n)[()], 'masked': _masked,
    'RangeIndex': _read_index, 'MultiIndex': _read_index, 'Index': _read_index,
    'Series': _read_series, 'DataFrame': _read_frame, 'extension': lambda d, n: _read_column(d, n['v']),
    'NaT': lambda d, n: _pandas('NaT'), 'NA': lambda d, n: _pandas('NA'), 'Timestamp': _read_timestamp,
    'Timedelta': lambda d, n: _pandas('Timedelta')(int(n['v'])),
    'Interval': lambda d, n: _pandas('Interval')(*d.decode(n['v']), closed=n['closed']),
    'Period': lambda d, n: _pandas('Period')(n['v'], freq=n['freq']),
    'LazyFrame': lambda d, n: _read_polars(n['v']).lazy(), 'PolarsFrame': lambda d, n: _read_polars(n['v']),
    'PolarsSeries': lambda d, n: _read_polars(n['v'])['v'].rename(n['name']),
    'PolarsType': lambda d, n: _read_polars(n['v']).schema['v'], 'PolarsTypeName': _polars_type,
    'PolarsSchema': lambda d, n: _read_polars(n['v']).schema,
    'ArrowTable': _arrow, 'tensor': _tensor, 'Size': _size, 'torch.dtype': _torch_type, 'sparse': _sparse,
}


def encode(value):
    return Encoder().encode(value)


def decode(node):
    return Decoder().decode(node)
