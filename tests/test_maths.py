"""The `maths` tool.

Two things matter most here. The expression evaluator must not be a way to run code, so the refusals are
tested as carefully as the answers. And a conversion must never be approximated: a wrong number that looks
like a right one is the failure mode, so unknown units are refused and mismatched kinds are refused.
"""

from __future__ import annotations

import math
import re

import pytest

from hexiel import maths
from hexiel.tools import Toolchain, ToolContext


@pytest.fixture
def ctx(tmp_path):
    return ToolContext(cwd=str(tmp_path), chain=Toolchain())


# ---------------------------------------------------------------- arithmetic


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("17/100*240", 40.8),
        ("2**10", 1024),
        ("(1+2)*3", 9),
        ("sqrt(2)", math.sqrt(2)),
        ("round(pi, 4)", 3.1416),
        ("min(3,1,2)", 1),
        ("1e3/4", 250),
        ("-abs(-5)", -5),
        ("max(2, 7) + min(4, 1)", 8),
    ],
)
def test_arithmetic_is_right(ctx, expression, expected):
    result = maths.run({"op": "calc", "expression": expression}, ctx)
    assert not result.is_error, result.text
    assert f"{expected:,.10g}" in result.text or f"{expected}" in result.text


# ---------------------------------------------------------------- the evaluator is not a door


@pytest.mark.parametrize(
    "hostile",
    [
        "__import__('os').system('id')",
        "open('/etc/passwd').read()",
        "os.getcwd()",
        "().__class__.__bases__",
        "exec('x = 1')",
        "eval('1+1')",
        "print(1)",
        "lambda: 1",
        "[x for x in range(3)]",
        "{1: 2}",
        "'a' + 'b'",
        "globals()",
        "getattr(1, 'real')",
    ],
)
def test_the_evaluator_refuses_anything_that_is_not_arithmetic(ctx, hostile):
    """The expression comes from a model, so it is untrusted input. It is parsed and walked, never eval'd,
    and only the listed operations exist - so none of these can reach a name, an import or an attribute."""
    result = maths.run({"op": "calc", "expression": hostile}, ctx)
    assert result.is_error, f"{hostile!r} was accepted: {result.text}"


def test_a_name_that_is_not_a_known_constant_is_refused_with_the_list(ctx):
    result = maths.run({"op": "calc", "expression": "foo + 1"}, ctx)
    assert result.is_error and "unknown name" in result.text and "pi" in result.text


def test_an_over_long_expression_is_refused(ctx):
    assert maths.run({"op": "calc", "expression": "1+" * 400 + "1"}, ctx).is_error


def test_a_non_finite_result_is_refused_not_printed(ctx):
    result = maths.run({"op": "calc", "expression": "1/0"}, ctx)
    assert result.is_error


# ---------------------------------------------------------------- optional engines


def test_exact_and_symbolic_work_says_what_to_install_without_sympy(ctx):
    """sympy is not installed here, so the honest answer is how to get it - not a wrong symbolic result."""
    if maths._sympy() is not None:
        pytest.skip("sympy is installed on this machine")
    result = maths.run({"op": "calc", "expression": "x**2", "kind": "derivative"}, ctx)
    assert result.is_error and "sympy" in result.text


def test_units_says_what_to_install_for_a_unit_it_does_not_know(ctx):
    if maths._pint() is not None:
        pytest.skip("pint is installed on this machine")
    result = maths.run({"op": "units", "value": "5 furlongs", "to": "m"}, ctx)
    assert result.is_error
    assert "pint" in result.text and "known offline" in result.text


# ---------------------------------------------------------------- units


@pytest.mark.parametrize(
    ("value", "to", "expected"),
    [
        ("12 km", "miles", 7.456454307),
        # (100-32)*5/9 = 37.77777..., so 37.78 was only right to 2dp.
        ("100 F", "celsius", 37.777777),
        ("0 celsius", "fahrenheit", 32.0),
        ("3 hours", "seconds", 10800.0),
        ("2 days", "minutes", 2880.0),
        ("1 year", "days", 365.25),  # the Julian year
        ("1.5 GB", "mb", 1500.0),
        ("1 GiB", "MiB", 1024.0),
        ("500 grams", "pounds", 1.102311311),
        ("100 metres", "feet", 328.0839895),
    ],
)
def test_conversions_are_correct(ctx, value, to, expected):
    result = maths.run({"op": "units", "value": value, "to": to}, ctx)
    assert not result.is_error, result.text
    # The tool prints the full-precision conversion; the expected value must
    # round to it at 6 significant figures. (Compare the two rounded forms
    # rather than substring-matching: rounding a number up, e.g. 328.0839895
    # -> "328.084", is not a substring of the full-precision value.)
    shown = float(re.search(r"= (-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", result.text).group(1))
    assert f"{shown:.6g}" == f"{expected:.6g}", result.text


def test_plural_and_full_unit_names_are_understood(ctx):
    """'3 hours' and '12 kilometres' are how people ask; missing the plural turns an answer into a refusal."""
    for value, to in (
        ("3 hours", "seconds"),
        ("12 kilometres", "miles"),
        ("500 grams", "lbs"),
    ):
        assert not maths.run({"op": "units", "value": value, "to": to}, ctx).is_error


def test_converting_between_different_kinds_is_refused(ctx):
    """A length is not a mass. Returning a number here would be answering a different question."""
    result = maths.run({"op": "units", "value": "2 km", "to": "kg"}, ctx)
    assert result.is_error and "different kinds" in result.text


def test_an_unreadable_value_says_the_expected_shape(ctx):
    result = maths.run({"op": "units", "value": "abc", "to": "m"}, ctx)
    assert result.is_error and "<number> <unit>" in result.text


# ---------------------------------------------------------------- stats


def test_statistics_are_right(ctx):
    text = maths.run({"op": "stats", "values": [2, 4, 4, 4, 5, 5, 7, 9]}, ctx).text
    assert "n = 8" in text
    assert "mean = 5" in text
    assert "median = 4.5" in text
    assert "mode = 4" in text
    assert "sum = 40" in text
    # 2.13809 is the sample standard deviation of this classic set
    assert "2.13809" in text


def test_values_may_arrive_as_a_string(ctx):
    assert "mean = 3" in maths.run({"op": "stats", "values": "1, 2, 3, 4, 5"}, ctx).text


def test_a_single_value_has_no_spread_to_report(ctx):
    """A standard deviation of one number is undefined; reporting 0 would be inventing a fact."""
    text = maths.run({"op": "stats", "values": [7]}, ctx).text
    assert "n = 1" in text and "standard deviation" not in text


def test_a_non_number_is_refused_with_its_index(ctx):
    result = maths.run({"op": "stats", "values": [1, "two", 3]}, ctx)
    assert result.is_error and "number" in result.text


def test_no_values_is_refused(ctx):
    assert maths.run({"op": "stats", "values": []}, ctx).is_error


def test_the_engine_is_named_in_the_answer(ctx):
    """An exact result and a floating-point one are not the same thing, so the answer says which it is."""
    assert "(stdlib)" in maths.run({"op": "calc", "expression": "1+1"}, ctx).text
    assert "statistics" in maths.run({"op": "stats", "values": [1, 2]}, ctx).text


# ---------------------------------------------------------------- shape


def test_the_tool_is_read_only(ctx):
    """Nothing in `maths` touches the machine, so it must not ask for approval."""
    tool = maths.tool_def()
    assert tool.name == "maths"
    assert tool.readonly is True


def test_unknown_op_is_refused(ctx):
    assert maths.run({"op": "explode"}, ctx).is_error


def test_maths_tool_is_available_in_its_toolset():
    from hexiel import toolsets
    assert "maths" in toolsets.GROUPS
    assert [t.name for t in toolsets._group_tools("maths")] == ["maths"]
