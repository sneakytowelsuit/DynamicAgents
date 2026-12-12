"""RFC 8785 JSON Canonicalization Scheme (JCS) and strict (duplicate-rejecting) JSON parsing.

Tool-call arguments are canonicalized with `canonical` before they are compared or digested, so
"the same call" means the same JSON value regardless of member order, whitespace or the spelling
of a number (`1` vs `1.0`). SEP-2848 requires the call binding to compare arguments as JSON
values and to reject duplicate member names before parsing collapses them (`loads_strict`).

Deviation from a pure JCS implementation: integers beyond 2**53 are kept exact (JCS would round
them to an IEEE double), because rounding an argument the approver reviewed would let two
different calls compare equal.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any


class DuplicateKeyError(ValueError):
    """A JSON object has two members with the same name."""

    def __init__(self, key: str):
        super().__init__(f"duplicate member name {key!r} in a JSON object")
        self.key = key


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise DuplicateKeyError(k)
        out[k] = v
    return out


def loads_strict(text: str | bytes) -> Any:
    """json.loads that raises DuplicateKeyError on duplicate member names and keeps numbers
    exact (decimals that are not integers parse as `Decimal`)."""
    return json.loads(text, object_pairs_hook=_no_duplicates, parse_float=Decimal)


def has_duplicate_keys(text: str | bytes) -> bool:
    try:
        loads_strict(text)
    except DuplicateKeyError:
        return True
    except ValueError:
        return False
    return False


def _number(x: int | float | Decimal) -> str:
    if isinstance(x, bool):  # pragma: no cover (handled by the caller)
        return "true" if x else "false"
    if isinstance(x, int):
        return str(x)
    if isinstance(x, Decimal):
        if not x.is_finite():
            raise ValueError("JSON cannot represent NaN or Infinity")
        if x == x.to_integral_value() and abs(x) < Decimal("1e21"):
            return str(int(x))
        x = float(x)
    if not math.isfinite(x):
        raise ValueError("JSON cannot represent NaN or Infinity")
    if x == 0:
        return "0"
    if x == int(x) and abs(x) < 2**53:
        return str(int(x))
    # ECMAScript Number::toString: shortest round-trip digits, exponent form outside [1e-6, 1e21)
    r = repr(float(x))
    sign = "-" if r.startswith("-") else ""
    r = r.lstrip("-")
    mant, _, exp = r.partition("e")
    digits = mant.replace(".", "")
    point = mant.index(".") if "." in mant else len(mant)
    e10 = int(exp or 0) + point  # value = 0.<digits> * 10**e10
    stripped = digits.lstrip("0")
    e10 -= len(digits) - len(stripped)
    digits = stripped.rstrip("0") or "0"
    n, k = e10, len(digits)
    if k <= n <= 21:
        s = digits + "0" * (n - k)
    elif 0 < n <= 21:
        s = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        s = "0." + "0" * (-n) + digits
    else:
        e = n - 1
        es = f"{'+' if e >= 0 else '-'}{abs(e)}"
        s = digits[0] + ("." + digits[1:] if k > 1 else "") + "e" + es
    return sign + s


def _string(s: str) -> str:
    # JCS string serialization == ECMAScript JSON.stringify: minimal escapes, no ASCII escaping.
    return json.dumps(s, ensure_ascii=False)


def _utf16_key(k: str) -> bytes:
    return k.encode("utf-16-be", "surrogatepass")


def canonical(value: Any) -> str:
    """The JCS serialization of a JSON-like value (dict/list/str/int/float/Decimal/bool/None)."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, int | float | Decimal):
        return _number(value)
    if isinstance(value, Mapping):
        items = sorted(((str(k), v) for k, v in value.items()), key=lambda kv: _utf16_key(kv[0]))
        return "{" + ",".join(f"{_string(k)}:{canonical(v)}" for k, v in items) + "}"
    if isinstance(value, Sequence) and not isinstance(value, bytes | bytearray):
        return "[" + ",".join(canonical(v) for v in value) + "]"
    raise TypeError(f"not a JSON value: {type(value).__name__}")


def same_json(a: Any, b: Any) -> bool:
    """Do two JSON values compare equal under the call-binding rules (member order ignored,
    array order significant, `1` equals `1.0`, absent differs from null)?"""
    return canonical(a) == canonical(b)
