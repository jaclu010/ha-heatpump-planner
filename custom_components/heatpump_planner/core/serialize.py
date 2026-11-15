"""Dataclass <-> JSON-safe dict conversion.

- Enums dump to their value; tuples, lists and sets to lists; mapping keys to strings.
- Non-finite floats dump to "nan" / "inf" / "-inf" (HA's JSON encoder would turn them into null).
- numpy arrays dump to {"b64": base64 of little-endian float32, "shape": [...]}.
`load` rebuilds a value from the type hints of the target class; unknown keys are ignored and missing
fields fall back to their dataclass defaults, so additive contract changes stay loadable.
"""

from __future__ import annotations

import base64
import dataclasses
import math
import types
import typing
from collections.abc import Mapping
from enum import Enum
from functools import cache
from typing import Any, Literal

import numpy as np

_FLOAT_WORDS = {"nan": math.nan, "inf": math.inf, "-inf": -math.inf}


def encode_array(a: np.ndarray) -> dict[str, Any]:
    """numpy array -> {"b64", "shape"} (float32, little-endian)."""
    arr = np.ascontiguousarray(a, dtype="<f4")
    return {"b64": base64.b64encode(arr.tobytes()).decode("ascii"), "shape": list(arr.shape)}


def decode_array(data: Mapping[str, Any]) -> np.ndarray:
    """Inverse of `encode_array`; returns a float64 array."""
    raw = np.frombuffer(base64.b64decode(data["b64"]), dtype="<f4")
    return raw.reshape(data["shape"]).astype(float)


def _dump_float(x: float) -> float | str:
    if math.isfinite(x):
        return x
    return "nan" if math.isnan(x) else ("inf" if x > 0 else "-inf")


def _dump_key(k: Any) -> str:
    return str(k.value) if isinstance(k, Enum) else str(k)


def dump(obj: Any) -> Any:
    """Dataclasses, enums, tuples, mappings and numpy arrays -> JSON-safe structures."""
    if isinstance(obj, Enum):
        return obj.value
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        return _dump_float(float(obj))
    if isinstance(obj, np.ndarray):
        return encode_array(obj)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: dump(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, Mapping):
        return {_dump_key(k): dump(v) for k, v in obj.items()}
    if isinstance(obj, (tuple, list, set, frozenset)):
        return [dump(v) for v in obj]
    raise TypeError(f"cannot serialise {type(obj).__name__}")


@cache
def _hints(cls: type) -> dict[str, Any]:
    return typing.get_type_hints(cls)


def load[T](cls: type[T], data: Any) -> T:
    """Rebuild a value of type `cls` (a dataclass or any supported annotation) from `dump` output."""
    return _load(cls, data)


def _load(tp: Any, data: Any) -> Any:
    if tp is Any:
        return data
    if tp is type(None):
        if data is not None:
            raise TypeError(f"expected null, got {data!r}")
        return None
    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if origin in (typing.Union, types.UnionType):
        return _load_union(args, data)
    if origin is Literal:
        if data not in args:
            raise ValueError(f"{data!r} not in {args}")
        return data
    if origin is tuple:
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(_load(args[0], v) for v in _as_list(data))
        items = _as_list(data)
        if len(items) != len(args):
            raise ValueError(f"expected {len(args)} items, got {len(items)}")
        return tuple(_load(a, v) for a, v in zip(args, items, strict=True))
    if origin in (list, set, frozenset):
        return origin(_load(args[0] if args else Any, v) for v in _as_list(data))
    if origin is dict or tp is dict:
        kt, vt = args or (Any, Any)
        if not isinstance(data, Mapping):
            raise TypeError(f"expected object, got {data!r}")
        return {_load_key(kt, k): _load(vt, v) for k, v in data.items()}
    if tp is np.ndarray:
        if not isinstance(data, Mapping):
            raise TypeError(f"expected encoded array, got {data!r}")
        return decode_array(data)
    if isinstance(tp, type) and issubclass(tp, Enum):
        return tp(data)
    if tp is bool:
        if not isinstance(data, bool):
            raise TypeError(f"expected bool, got {data!r}")
        return data
    if tp is int:
        if isinstance(data, bool) or not isinstance(data, int):
            raise TypeError(f"expected int, got {data!r}")
        return data
    if tp is float:
        return _load_float(data)
    if tp is str:
        if not isinstance(data, str):
            raise TypeError(f"expected str, got {data!r}")
        return data
    if dataclasses.is_dataclass(tp):
        return _load_dataclass(tp, data)
    raise TypeError(f"cannot load type {tp!r}")


def _load_union(args: tuple[Any, ...], data: Any) -> Any:
    if data is None and type(None) in args:
        return None
    errors = []
    for arm in args:
        if arm is type(None):
            continue
        try:
            return _load(arm, data)
        except (TypeError, ValueError, KeyError) as err:
            errors.append(str(err))
    raise ValueError(f"no union arm matches {data!r}: {errors}")


def _load_float(data: Any) -> float:
    if isinstance(data, str) and data in _FLOAT_WORDS:
        return _FLOAT_WORDS[data]
    if isinstance(data, bool) or not isinstance(data, (int, float)):
        raise TypeError(f"expected number, got {data!r}")
    return float(data)


def _load_key(kt: Any, key: str) -> Any:
    if kt is int:
        return int(key)
    if kt is float:
        return _load_float(key) if key in _FLOAT_WORDS else float(key)
    if isinstance(kt, type) and issubclass(kt, Enum):
        return kt(int(key)) if issubclass(kt, int) else kt(key)
    return key


def _load_dataclass(cls: type, data: Any) -> Any:
    if not isinstance(data, Mapping):
        raise TypeError(f"expected object for {cls.__name__}, got {data!r}")
    hints = _hints(cls)
    kwargs = {}
    for f in dataclasses.fields(cls):
        if f.name in data:
            kwargs[f.name] = _load(hints[f.name], data[f.name])
        elif f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
            raise KeyError(f"{cls.__name__}.{f.name} missing")
    return cls(**kwargs)


def _as_list(data: Any) -> list[Any]:
    if not isinstance(data, list):
        raise TypeError(f"expected list, got {data!r}")
    return data
