"""Exact numbers, units and statistics.

Statistics works everywhere: it is the stdlib, plus numpy when it is there for the larger summaries. The
other two are optional and say what to install rather than failing:

- `op=calc` does algebra, calculus and exact arithmetic with sympy (symbolic, fractions, no floating error).
  Without sympy it still evaluates plain arithmetic in the stdlib, so the common "what is 17% of 240" works.
- `op=units` converts between units with pint (12 km to miles, 3 hours to seconds). Without pint it handles
  the common conversions itself and says which ones it does not know, instead of returning a wrong number.

Every answer says which engine produced it. A number from sympy is exact; one from float arithmetic may not
be, and the difference matters when the answer is money or a measurement.
"""

import ast
import math
import operator
import statistics as _stats

from .tools import ToolContext, ToolDef, ToolResult, text_result

MAX_TERMS = 10000
MAX_EXPONENT = (
    10000  # 2**10000 is already 3000 digits; beyond this is a hang, not an answer
)
MAX_DIGITS = 100000

# The arithmetic `op=calc` can do with no sympy. Everything is a pure function; there is no eval of the
# caller's string here (the expression is parsed with ast and walked), so nothing can be executed.
_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_FUNCS = {
    "sqrt": math.sqrt,
    "abs": abs,
    "round": round,
    "floor": math.floor,
    "ceil": math.ceil,
    "log": math.log,
    "log10": math.log10,
    "exp": math.exp,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "min": min,
    "max": max,
    "sum": sum,
}
_CONSTS = {"pi": math.pi, "e": math.e, "tau": math.tau}

# Conversions handled without pint. Each is (factor to multiply by, name of the base it converts to).
# Deliberately short and all exact or standard definitions: a wrong conversion is worse than none, so
# anything not here is refused rather than approximated.
_UNITS = {
    "m": (1.0, "length"),
    "metre": (1.0, "length"),
    "meter": (1.0, "length"),
    "km": (1000.0, "length"),
    "kilometre": (1000.0, "length"),
    "kilometer": (1000.0, "length"),
    "cm": (0.01, "length"),
    "centimetre": (0.01, "length"),
    "centimeter": (0.01, "length"),
    "mm": (0.001, "length"),
    "millimetre": (0.001, "length"),
    "millimeter": (0.001, "length"),
    "mi": (1609.344, "length"),
    "mile": (1609.344, "length"),
    "miles": (1609.344, "length"),
    "ft": (0.3048, "length"),
    "feet": (0.3048, "length"),
    "in": (0.0254, "length"),
    "inch": (0.0254, "length"),
    "yd": (0.9144, "length"),
    "nmi": (1852.0, "length"),
    "kg": (1.0, "mass"),
    "kilogram": (1.0, "mass"),
    "gram": (0.001, "mass"),
    "milligram": (1e-6, "mass"),
    "g": (0.001, "mass"),
    "mg": (1e-6, "mass"),
    "lb": (0.45359237, "mass"),
    "lbs": (0.45359237, "mass"),
    "pounds": (0.45359237, "mass"),
    "pound": (0.45359237, "mass"),
    "oz": (0.028349523125, "mass"),
    "t": (1000.0, "mass"),
    "tonne": (1000.0, "mass"),
    "s": (1.0, "time"),
    "second": (1.0, "time"),
    "sec": (1.0, "time"),
    "min": (60.0, "time"),
    "minute": (60.0, "time"),
    "h": (3600.0, "time"),
    "hr": (3600.0, "time"),
    "hour": (3600.0, "time"),
    "day": (86400.0, "time"),
    "month": (2629800.0, "time"),
    "year": (31557600.0, "time"),
    "week": (604800.0, "time"),
    "l": (1.0, "volume"),
    "litre": (1.0, "volume"),
    "liter": (1.0, "volume"),
    "ml": (0.001, "volume"),
    "gal": (3.785411784, "volume"),
    "gallon": (3.785411784, "volume"),
    "pt": (0.473176473, "volume"),
    "b": (1.0, "bytes"),
    "byte": (1.0, "bytes"),
    "kb": (1000.0, "bytes"),
    "mb": (1e6, "bytes"),
    "gb": (1e9, "bytes"),
    "tb": (1e12, "bytes"),
    "kib": (1024.0, "bytes"),
    "mib": (1048576.0, "bytes"),
    "gib": (1073741824.0, "bytes"),
    "tib": (1099511627776.0, "bytes"),
}
# Unit symbols pint parses as a different quantity than the one people mean. `F` is farad to pint and
# Fahrenheit to everyone writing a temperature; `mb` is millibarn (area) and not megabyte. Spelled out,
# pint has no doubt, so the shorthand is expanded before it is handed over. Keys are the lower-case,
# singular forms `_unit_key` produces, and the table covers only the ambiguous shorthands: an
# unambiguous one ('km', 'GiB') is left to pint as written.
_PINT_ALIASES = {
    "f": "degF",
    "c": "degC",
    "k": "kelvin",
    "b": "byte",
    "mb": "Mbyte",
    "kb": "kbyte",
    "gb": "Gbyte",
    "tb": "Tbyte",
}


# Temperature is not a multiply: it has an offset, so it gets its own functions (to_base, from_base).
_TEMPS = {
    "c": (lambda v: v, lambda v: v),
    "celsius": (lambda v: v, lambda v: v),
    "f": (lambda v: (v - 32) * 5 / 9, lambda v: v * 9 / 5 + 32),
    "fahrenheit": (lambda v: (v - 32) * 5 / 9, lambda v: v * 9 / 5 + 32),
    "k": (lambda v: v - 273.15, lambda v: v + 273.15),
    "kelvin": (lambda v: v - 273.15, lambda v: v + 273.15),
}


class MathsError(Exception):
    """Something the caller asked for that cannot be worked out. Reported, never raised at the model."""


def _sympy():
    try:
        import sympy

        return sympy
    except ImportError:
        return None


def _pint():
    try:
        import pint

        return pint
    except ImportError:
        return None


# ---------------------------------------------------------------- plain arithmetic (always available)


def _eval_node(node):
    """Walk a parsed expression and compute it. Deliberately not eval(): only the operations listed above
    exist, so a caller cannot reach a name, an import or an attribute from here."""
    if isinstance(node, ast.Expression):
        return _eval_node(node.body)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float)):
            return node.value
        raise MathsError(
            f"only numbers may appear in an expression, not {node.value!r}"
        )
    if isinstance(node, ast.BinOp):
        op = _BIN_OPS.get(type(node.op))
        if op is None:
            raise MathsError(f"the operator {type(node.op).__name__} is not allowed")
        left, right = _eval_node(node.left), _eval_node(node.right)
        if isinstance(node.op, ast.Pow):
            # 9**9**9 is a number with hundreds of millions of digits: working it out never finishes, so the
            # exponent is bounded rather than the calculation being attempted and abandoned.
            if abs(right) > MAX_EXPONENT:
                raise MathsError(
                    f"an exponent of {right} is too large to work out (limit {MAX_EXPONENT})"
                )
            if abs(left) > 1 and abs(right) * math.log10(abs(left)) > MAX_DIGITS:
                raise MathsError(f"the result would have more than {MAX_DIGITS} digits")
        return op(left, right)
    if isinstance(node, ast.UnaryOp):
        op = _UNARY_OPS.get(type(node.op))
        if op is None:
            raise MathsError(f"the operator {type(node.op).__name__} is not allowed")
        return op(_eval_node(node.operand))
    if isinstance(node, ast.Name):
        if node.id in _CONSTS:
            return _CONSTS[node.id]
        raise MathsError(
            f"unknown name {node.id!r} (known constants: {', '.join(sorted(_CONSTS))})"
        )
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in _FUNCS:
            allowed = ", ".join(sorted(_FUNCS))
            raise MathsError(f"only these functions may be called: {allowed}")
        return _FUNCS[node.func.id](*[_eval_node(arg) for arg in node.args])
    if isinstance(node, (ast.List, ast.Tuple)):
        return [_eval_node(element) for element in node.elts]
    raise MathsError(
        f"that expression contains something that cannot be worked out ({type(node).__name__})"
    )


def plain_calc(expression: str) -> float:
    """Arithmetic from the stdlib. Raises MathsError with the reason rather than returning a wrong number."""
    text = str(expression).strip()
    if not text:
        raise MathsError("there is nothing to work out")
    if len(text) > 500:
        raise MathsError("that expression is too long")
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise MathsError(f"that is not an expression: {exc.msg}") from exc
    try:
        value = _eval_node(tree)
    except ZeroDivisionError as exc:
        raise MathsError("that divides by zero") from exc
    except OverflowError as exc:
        raise MathsError("that works out to a number too large to represent") from exc
    except (ValueError, TypeError) as exc:
        raise MathsError(f"that cannot be worked out: {exc}") from exc
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        raise MathsError("that works out to something that is not a finite number")
    return value


# ---------------------------------------------------------------- calc


def _op_calc(args: dict, ctx: ToolContext) -> ToolResult:
    expression = str(args.get("expression") or args.get("expr") or "").strip()
    if not expression:
        return text_result("calc needs an `expression`", is_error=True)
    sympy = _sympy()

    # Integral, derivative and simplify are only meaningful symbolically.
    kind = str(args.get("kind") or "")
    if kind in (
        "integral",
        "derivative",
        "simplify",
        "solve",
        "factor",
        "expand",
    ):
        if not sympy:
            return text_result(
                f"op=calc kind={kind} needs sympy for symbolic work: pip install sympy\n"
                f"  (the same calculation on plain numbers works without it)",
                is_error=True,
            )
        return text_result(
            _symbolic(sympy, expression, kind, str(args.get("variable") or "x"))
        )

    if sympy and args.get("exact"):
        try:
            value = sympy.sympify(expression, evaluate=True)
            return text_result(f"{expression} = {value}   (sympy, exact)")
        except Exception as exc:  # noqa: BLE001 - sympy raises many types for a bad expression
            return text_result(f"sympy could not work that out: {exc}", is_error=True)

    try:
        value = plain_calc(expression)
    except MathsError as exc:
        return text_result(str(exc), is_error=True)
    shown = f"{value:,.10g}"
    engine = "stdlib"
    if isinstance(value, int) and abs(value) < 10**15:
        shown = f"{value:,}"
    return text_result(f"{expression} = {shown}   ({engine})")


def _symbolic(sympy, expression: str, kind: str, variable: str) -> str:
    try:
        parsed = sympy.sympify(expression)
        symbol = sympy.Symbol(variable)
    except Exception as exc:  # noqa: BLE001
        return f"sympy could not read that: {exc}"
    try:
        if kind == "integral":
            return f"integral of {parsed} d{variable} = {sympy.integrate(parsed, symbol)} + C   (sympy, exact)"
        if kind == "derivative":
            return f"d/d{variable}({parsed}) = {sympy.diff(parsed, symbol)}   (sympy, exact)"
        if kind == "simplify":
            return f"{parsed} simplifies to {sympy.simplify(parsed)}   (sympy, exact)"
        if kind == "factor":
            return f"{parsed} factors to {sympy.factor(parsed)}   (sympy, exact)"
        if kind == "expand":
            return f"{parsed} expands to {sympy.expand(parsed)}   (sympy, exact)"
        if kind == "solve":
            return f"solutions of {parsed} = 0: {sympy.solve(parsed, symbol)}   (sympy, exact)"
    except Exception as exc:  # noqa: BLE001 - sympy is happy to raise on anything it cannot do
        return f"sympy could not {kind} that: {exc}"
    return f"unknown kind {kind}"


# ---------------------------------------------------------------- units


def _op_units(args: dict, ctx: ToolContext) -> ToolResult:
    raw = str(args.get("value") or "").strip()
    target = str(args.get("to") or "").strip()
    if not raw or not target:
        return text_result(
            "units needs `value` (like '12 km') and `to` (like 'miles')", is_error=True
        )
    pint = _pint()
    if pint:
        try:
            handle, _ = pint.UnitRegistry(), None
            found = handle.Quantity(_expand_pint_units(raw))
            converted = found.to(_expand_pint_units(target))
            return text_result(f"{found} = {converted}   (pint)")
        except Exception as exc:  # noqa: BLE001 - pint raises for an unknown unit or a bad dimension
            # pint's own refusals are written for a programmer ("Cannot convert from 'kilometer'
            # ([length]) to 'kilogram' ([mass])") and read badly in a tool result. Where the offline
            # table already has a plainer answer — a different-kinds refusal, or how to write a value
            # it could not read — say that instead, and only fall back to pint's text when it has none.
            plain = _units_fallback(raw, target)
            if _is_refusal(plain):
                return text_result(plain, is_error=True)
            return text_result(f"pint could not convert that: {exc}", is_error=True)
    return _units_result(raw, target)


def _expand_pint_units(text: str) -> str:
    """`text` with ambiguous unit shorthands spelled out the way pint reads them correctly.

    '100 F' is a temperature to whoever typed it and a capacitance to pint, which parses `F` as farad;
    '1.5 GB to mb' means megabytes and not millibarns. Only the shorthands in `_PINT_ALIASES` are
    rewritten, and only when they stand alone as a unit — the rest of the string, including a unit
    written out in full, is handed to pint untouched."""
    out = []
    for piece in text.split():
        alias = _PINT_ALIASES.get(_unit_key(piece))
        out.append(alias if alias else piece)
    return " ".join(out)


def _unit_key(name: str) -> str:
    """A unit name reduced to its table key: lower case, and a trailing plural dropped.

    People write '12 km', '3 hours' and '500 grams'. Missing the plural is the difference between an answer
    and a refusal for the most natural way to ask, so it is handled here rather than by listing every form."""
    key = name.strip().lower().rstrip(".")
    if key.endswith("s") and len(key) > 1 and key not in _UNITS and key not in _TEMPS:
        return key[:-1]
    return key


def _units_result(raw: str, target: str) -> ToolResult:
    """The offline conversion as a ToolResult, with a refusal marked as an error.

    A conversion that cannot be done is a failure, and it has to say so: returning it as an ordinary answer
    invites a model to read a refusal ("do not know furlong") as if it were the number it asked for."""
    message = _units_fallback(raw, target)
    return text_result(message, is_error=not _is_conversion(message))


def _is_conversion(message: str) -> bool:
    return "offline conversion" in message


def _is_refusal(message: str) -> bool:
    """True when the offline table produced a refusal rather than a number.

    Its refusals are already phrased for a reader — 'cannot convert km (length) to kg (mass): different
    kinds of quantity', 'cannot read ...: give it as '<number> <unit>'' — so pint's exception is only
    reported when the table has nothing plainer to say."""
    return not _is_conversion(message) and "cannot " in message


def _units_fallback(raw: str, target: str) -> str:
    """The conversions that need no library. Anything it does not know is refused, never approximated."""
    parts = raw.replace(",", "").split()
    if len(parts) != 2:
        return (
            f"cannot read {raw!r}: give it as '<number> <unit>' (like '12 km').\n"
            f"without pint this handles: {', '.join(sorted(set(_UNITS) | set(_TEMPS))[:24])} ...\n"
            f"install pint for every unit: pip install pint"
        )
    try:
        amount = float(parts[0])
    except ValueError:
        return f"cannot read {parts[0]!r} as a number"
    from_unit, to_unit = _unit_key(parts[1]), _unit_key(target)
    if from_unit in _TEMPS and to_unit in _TEMPS:
        to_base, from_base = _TEMPS[from_unit][0], _TEMPS[to_unit][1]
        # Same precision as the multiplicative path below: 4 significant figures turned 100 F into
        # "37.78", which is right to 2dp but not to the 6 significant figures the answer is read at.
        # An offset conversion is no less exact than a factor one, so it is printed the same way.
        return (
            f"{raw} = {from_base(to_base(amount)):.10g} {target}   (offline conversion)"
        )
    if from_unit in _UNITS and to_unit in _UNITS:
        factor_from, kind_from = _UNITS[from_unit]
        factor_to, kind_to = _UNITS[to_unit]
        if kind_from != kind_to:
            return f"cannot convert {from_unit} ({kind_from}) to {to_unit} ({kind_to}): different kinds of quantity"
        return f"{raw} = {amount * factor_from / factor_to:.10g} {target}   (offline conversion)"
    known = ", ".join(sorted(set(_UNITS) | set(_TEMPS)))
    return (
        f"do not know {from_unit!r} or {to_unit!r} without pint.\n"
        f"install it for the full unit list: pip install pint   (or: pip install hexiel[maths])\n"
        f"known offline: {known}"
    )


# ---------------------------------------------------------------- stats


def _op_stats(args: dict, ctx: ToolContext) -> ToolResult:
    raw = args.get("values")
    if isinstance(raw, str):
        parts = [piece for piece in raw.replace(",", " ").split() if piece]
    elif isinstance(raw, list):
        parts = raw
    else:
        return text_result(
            "stats needs `values` (a list, or numbers separated by spaces or commas)",
            is_error=True,
        )
    if not parts:
        return text_result("there are no values", is_error=True)
    if len(parts) > MAX_TERMS:
        return text_result(
            f"that is {len(parts)} values; the limit is {MAX_TERMS}", is_error=True
        )
    try:
        numbers = [float(piece) for piece in parts]
    except (TypeError, ValueError) as exc:
        return text_result(f"every value must be a number: {exc}", is_error=True)
    if not numbers:
        return text_result("there are no values", is_error=True)
    lines = [
        f"n = {len(numbers)}",
        f"mean = {_stats.mean(numbers):.6g}",
        f"median = {_stats.median(numbers):.6g}",
        f"min = {min(numbers):.6g}  max = {max(numbers):.6g}",
    ]
    if len(numbers) > 1:
        lines.append(f"standard deviation = {_stats.stdev(numbers):.6g} (sample)")
        lines.append(f"population sd = {_stats.pstdev(numbers):.6g}")
    try:
        mode = _stats.mode(numbers)
        lines.append(f"mode = {mode:.6g}")
    except _stats.StatisticsError:
        pass  # every value different: no mode, and saying "no mode" is noise
    lines.append(f"sum = {sum(numbers):.10g}")
    if len(numbers) >= 4:
        quartiles = _stats.quantiles(numbers, n=4)
        lines.append(f"quartiles = {', '.join(f'{q:.6g}' for q in quartiles)}")
    numpy = _numpy()
    if numpy is not None and len(numbers) >= 2:
        array = numpy.array(numbers, dtype=float)
        lines.append(
            f"percentiles (p50, p90, p99) = {', '.join(f'{p:.6g}' for p in numpy.percentile(array, [50, 90, 99]))}"
        )
        engine = "numpy + statistics"
    else:
        engine = "statistics"
    return text_result("\n".join(lines) + f"\n({engine})")


def _numpy():
    try:
        import numpy

        return numpy
    except ImportError:
        return None


def run(args: dict, ctx: ToolContext) -> ToolResult:
    op = str(args.get("op") or "")
    if op == "calc":
        return _op_calc(args, ctx)
    if op == "units":
        return _op_units(args, ctx)
    if op == "stats":
        return _op_stats(args, ctx)
    return text_result(f"unknown op '{op}': calc, units, stats", is_error=True)


def tool_def() -> ToolDef:
    """The `maths` tool: exact arithmetic, unit conversion and statistics."""
    return ToolDef(
        "maths",
        "Work things out exactly. op=calc evaluates an expression (arithmetic and the maths functions; "
        "`kind` adds integral/derivative/simplify/solve/factor/expand with sympy, `exact=true` keeps it "
        "symbolic and exact); op=units converts a value, like value='12 km' to='miles'; op=stats summarises "
        "a list of numbers. Every answer names the engine that produced it, because an exact result and a "
        "floating-point one are not the same thing.",
        {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["calc", "units", "stats"]},
                "expression": {
                    "type": "string",
                    "description": "calc: the expression, like '17/100*240'",
                },
                "kind": {
                    "type": "string",
                    "enum": [
                        "integral",
                        "derivative",
                        "simplify",
                        "solve",
                        "factor",
                        "expand",
                    ],
                    "description": "calc: symbolic work (needs sympy)",
                },
                "variable": {
                    "type": "string",
                    "description": "calc: the symbol, default x",
                },
                "exact": {
                    "type": "boolean",
                    "description": "calc: keep the answer exact (needs sympy)",
                },
                "value": {"type": "string", "description": "units: like '12 km'"},
                "to": {
                    "type": "string",
                    "description": "units: the target unit, like 'miles'",
                },
                "values": {
                    "type": "array",
                    "items": {"type": "number"},
                    "description": "stats: the numbers",
                },
            },
            "required": ["op"],
        },
        readonly=True,  # nothing here touches the machine
        run=run,
    )
