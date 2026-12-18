"""A model's scalar tool arguments are coerced to the type the schema declares.

Models send `"6"` for an integer, `"false"` for a boolean and `"2.5"` for a number. Before this,
each tool did `int(args["k"])`/`bool(...)` itself: a bad value raised inside the tool (filed as a
hexiel incident, when it was the model's mistake) or, for booleans, bool("false") is True — the
opposite of what was asked. One coercion at the call boundary fixes every tool at once, and a value
that cannot be read as its declared type is answered as the model's mistake, never an incident."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel.session import _coerce_args
from hexiel.tools import ToolDef


def _tool(props, run=lambda a, c: None):
    return ToolDef("t", "d", {"type": "object", "properties": props}, run=run)


SPEC = {
    "k": {"type": "integer"},
    "n": {"type": "number"},
    "b": {"type": "boolean"},
    "s": {"type": "string"},
    "arr": {"type": "array", "items": {"type": "string"}},
}


def test_string_scalars_are_read_as_their_declared_type():
    tool = _tool(SPEC)
    assert _coerce_args(tool, {"k": "6", "n": "2.5", "b": "false"}) == ({"k": 6, "n": 2.5, "b": False}, "")
    assert _coerce_args(tool, {"b": "1"})[0]["b"] is True
    assert _coerce_args(tool, {"b": 0})[0]["b"] is False


def test_a_string_field_stays_a_string_and_arrays_are_untouched():
    tool = _tool(SPEC)
    out, err = _coerce_args(tool, {"s": "6", "arr": ["a", "b"]})
    assert err == "" and out == {"s": "6", "arr": ["a", "b"]}


def test_a_bool_is_never_silently_an_integer():
    # True is an int in Python; it must not be coerced to 1 for an integer field.
    assert _coerce_args(_tool(SPEC), {"k": True})[0]["k"] is True


def test_a_value_that_is_not_its_type_is_the_models_mistake_not_an_incident():
    out, err = _coerce_args(_tool(SPEC), {"k": "six"})
    assert err and "k" in err and out == {"k": "six"}
    _, err = _coerce_args(_tool(SPEC), {"b": "maybe"})
    assert err and "b" in err


def test_absent_and_none_values_are_left_for_the_tool_to_default():
    assert _coerce_args(_tool(SPEC), {"s": "x"}) == ({"s": "x"}, "")
    assert _coerce_args(_tool(SPEC), {"k": None})[0] == {"k": None}
