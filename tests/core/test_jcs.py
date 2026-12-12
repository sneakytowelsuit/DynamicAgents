import pytest

from hollow.core.jcs import DuplicateKeyError, canonical, loads_strict, same_json
from hollow.core.toolgate import args_digest


def test_rfc8785_examples():
    # RFC 8785 section 3.2.2/3.2.4 style cases
    assert canonical({"b": 1, "a": 2}) == '{"a":2,"b":1}'
    assert canonical([1e21, 1e-7, 100.0, 0.1, 4.5, 2**53 * 1.0]) == (
        "[1e+21,1e-7,100,0.1,4.5,9007199254740992]"
    )
    assert canonical(1.2345678901234568e20) == "123456789012345680000"
    assert canonical({"é": "\n\u2028"}) == '{"é":"\\n\u2028"}'
    # UTF-16 code unit order, not code point order: U+FFFF sorts after U+1F600 (surrogates)
    assert canonical({"\uffff": 1, "\U0001f600": 2}) == '{"😀":2,"\uffff":1}'


def test_numbers_compare_by_value_not_spelling():
    assert same_json(loads_strict('{"n": 1}'), loads_strict('{"n": 1.0}'))
    assert same_json(loads_strict('{"n": 100}'), loads_strict('{"n": 1e2}'))
    assert not same_json({"n": 1}, {"n": 2})
    assert not same_json({"a": 1}, {"a": 1, "b": None})  # absent differs from null
    assert not same_json([1, 2], [2, 1])  # array order matters
    assert same_json({"a": 1, "b": 2}, {"b": 2, "a": 1})  # member order does not


def test_large_integers_stay_exact():
    assert not same_json({"n": 9007199254740993}, {"n": 9007199254740992})


def test_duplicate_member_names_are_rejected():
    with pytest.raises(DuplicateKeyError):
        loads_strict('{"a": 1, "a": 2}')
    with pytest.raises(DuplicateKeyError):
        loads_strict('{"x": {"a": 1, "a": 1}}')


def test_args_digest_is_order_and_spelling_insensitive():
    assert args_digest({"a": 1, "b": [1, 2]}) == args_digest({"b": [1, 2], "a": 1.0})
    assert args_digest({"a": 1}) != args_digest({"a": 2})
    assert args_digest(None) == args_digest({})
