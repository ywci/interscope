# src/isir/utils/expr.py
#
# S-expression parser, evaluator, and type checker for ISIR expressions.
# Supports all operators defined in the specification (add, sub, and, or, not,
# eq, neq, gt, lt, gte, lte, le, ge, mul, div, mod, min, max, concat, slice, ite, read,
# write, mem_read, mem_write, next, prev, rose, fell, stable, implies).
# Also provides functions to convert an expression to a string and type-check it.

import re
from typing import Any, Dict, List, Optional, Union


class ExprError(Exception):
    """Exception raised for expression parsing or evaluation errors."""
    pass


def _parse_int_literal(token: str) -> Optional[int]:
    """Parse a decimal / 0b / 0x / 0o integer literal, or None."""
    try:
        return int(token, 0)
    except ValueError:
        try:
            return int(token)
        except ValueError:
            return None


def parse_sexpr(s: Union[str, List, int, bool]) -> Any:
    """
    Parse a string S-expression into a nested list structure.

    Args:
        s: String like "(add (read head) 1)", an already‑parsed list,
           or an atomic value (int, bool).

    Returns:
        Nested list representation, or the atom itself for non‑string atoms.

    Raises:
        ExprError: On malformed expressions or empty input.
    """
    if isinstance(s, list):
        return s[:]

    if isinstance(s, (int, bool)):
        return s

    if not isinstance(s, str):
        raise ExprError(f"Cannot parse expression of type {type(s)}")

    s = s.strip()
    if not s:
        raise ExprError("Empty expression string")

    if not s.startswith('('):
        iv = _parse_int_literal(s)
        if iv is not None:
            return iv
        if s.lower() == 'true':
            return True
        if s.lower() == 'false':
            return False
        return s

    tokens = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == '(':
            tokens.append('(')
            i += 1
        elif ch == ')':
            tokens.append(')')
            i += 1
        elif ch.isspace():
            i += 1
        else:
            start = i
            while i < n and not s[i].isspace() and s[i] not in '()':
                i += 1
            token = s[start:i]
            iv = _parse_int_literal(token)
            if iv is not None:
                tokens.append(iv)
            elif token.lower() == 'true':
                tokens.append(True)
            elif token.lower() == 'false':
                tokens.append(False)
            else:
                tokens.append(token)

    stack = [[]]
    for tok in tokens:
        if tok == '(':
            stack.append([])
        elif tok == ')':
            if len(stack) == 1:
                raise ExprError("Unbalanced parentheses: unexpected ')'")
            expr = stack.pop()
            stack[-1].append(expr)
        else:
            stack[-1].append(tok)

    if len(stack) != 1:
        raise ExprError("Unbalanced parentheses: missing ')'")

    result = stack[0]
    if not result:
        raise ExprError("Empty expression")

    if isinstance(result, list) and len(result) == 1 and isinstance(result[0], list) and not result[0]:
        raise ExprError("Empty expression")

    # Interop aliases: some spec emitters produce C-style bitwise heads; ISIR's
    # canonical ops are `and`/`or`/`shr`/`shl`.  Normalise them here so every
    # consumer (reference evaluator, Coq/ACL2 lowerings, SMT encoders, the
    # SAT gate) sees one operator surface.  The aliases are unambiguous — no
    # ISIR construct uses `&`, `|`, `>>`, or `<<`.
    _OP_ALIASES = {"&": "and", "|": "or", ">>": "shr", "<<": "shl"}

    def _normalize(e):
        if isinstance(e, list) and e and isinstance(e[0], str):
            e[0] = _OP_ALIASES.get(e[0], e[0])
            for a in e:
                _normalize(a)
        elif isinstance(e, list):
            for a in e:
                _normalize(a)

    _normalize(result)

    def _check_empty(expr):
        if isinstance(expr, list):
            if not expr:
                raise ExprError("Empty expression")
            for e in expr:
                _check_empty(e)
    _check_empty(result)

    return result[0] if len(result) == 1 else result


def eval_expr(expr: Union[str, List],
              state: Dict[str, Any],
              inputs: Optional[Dict[str, Any]] = None,
              memories: Optional[Dict[str, Dict[int, Any]]] = None,
              previous_state: Optional[Dict[str, Any]] = None,
              next_state: Optional[Dict[str, Any]] = None,
              width: Optional[int] = None,
              widths: Optional[Dict[str, int]] = None) -> Any:
    """
    Evaluate a ISIR expression in the context of current state, inputs, and memories.

    Args:
        expr: S-expression (string or nested list) to evaluate.
        state: Mapping from register names to current values (int or bool).
        inputs: Mapping from input signal names to current values.
        memories: Mapping from memory names to dictionaries (address -> value).
        previous_state: Optional previous cycle state (for temporal operators).
        next_state: Optional next cycle state (for temporal operators).

    Returns:
        Evaluated value (int, bool, or None for unknown/unused).

    Raises:
        ExprError on unsupported operator or type mismatch.
    """
    if inputs is None:
        inputs = {}
    if memories is None:
        memories = {}

    parsed = parse_sexpr(expr)
    return _eval_internal(parsed, state, inputs, memories, previous_state, next_state, width, widths)



def _eval_internal(expr: Any,
                   state: Dict[str, Any],
                   inputs: Dict[str, Any],
                   memories: Dict[str, Dict[int, Any]],
                   previous_state: Optional[Dict[str, Any]],
                   next_state: Optional[Dict[str, Any]],
                   width: Optional[int] = None,
              widths: Optional[Dict[str, int]] = None) -> Any:
    """Internal recursive evaluator."""
    if isinstance(expr, bool):
        return expr
    if isinstance(expr, int):
        return expr
    if isinstance(expr, str):
        if expr in state:
            return state[expr]
        if inputs is not None and expr in inputs:
            return inputs[expr]
        raise ExprError(f"Unknown variable '{expr}' — not in state or inputs")

    if not isinstance(expr, list) or len(expr) == 0:
        raise ExprError(f"Invalid expression: {expr}")

    op = expr[0]
    if not isinstance(op, str):
        raise ExprError(f"Operator must be a string, got {type(op)}")

    args = expr[1:]

    # Arithmetic
    if op == 'mul_full':
        # Widening product: no operand-width wrapping.  The result width is the
        # sum of the operand widths (caller truncates to the destination width).
        if len(args) != 2:
            raise ExprError(f"mul_full expects 2 arguments, got {len(args)}")
        a = _eval_internal(args[0], state, inputs, memories, previous_state, next_state, width, widths)
        b = _eval_internal(args[1], state, inputs, memories, previous_state, next_state, width, widths)
        return a * b

    if op in ('add', 'sub', 'mul', 'div', 'mod', 'min', 'max', 'shl', 'shr', 'lshift', 'rshift', 'ashr'):
        if len(args) != 2:
            raise ExprError(f"{op} expects 2 arguments, got {len(args)}")
        a = _eval_internal(args[0], state, inputs, memories, previous_state, next_state, width, widths)
        b = _eval_internal(args[1], state, inputs, memories, previous_state, next_state, width, widths)

        def _expr_width(e):
            w = 1
            def _walk(x):
                nonlocal w
                if isinstance(x, str):
                    w = max(w, (widths or {}).get(x, 1))
                elif isinstance(x, list):
                    for y in x:
                        _walk(y)
            _walk(e)
            return w

        op_w = max(_expr_width(args[0]), _expr_width(args[1])) if widths else width

        def _wrap(v):
            return (int(v) & ((1 << op_w) - 1)) if op_w else v

        if op == 'add':
            return _wrap(a + b)
        elif op == 'sub':
            return _wrap(a - b)
        elif op == 'mul':
            return _wrap(a * b)
        elif op == 'div':
            if b == 0:
                raise ExprError("Division by zero")
            return _wrap(int(a / b) if a >= 0 else -int(-a / b))
        elif op == 'mod':
            if b == 0:
                raise ExprError("Modulo by zero")
            return _wrap(a % b)
        elif op in ('shl', 'lshift'):
            return _wrap(a << b)
        elif op in ('shr', 'rshift'):
            return _wrap(a >> b)
        elif op == 'ashr':
            # Arithmetic shift right: reinterpret `a` as two's complement at the
            # operand width (sign-extend), then wrap back into [0, 2^w).
            if op_w and a >= (1 << (op_w - 1)):
                a = a - (1 << op_w)
            return _wrap(a >> b)
        elif op == 'min':
            return min(a, b)
        elif op == 'max':
            return max(a, b)

    # Logical / bitwise
    elif op in ('and', 'or', 'xor'):
        if len(args) != 2:
            raise ExprError(f"{op} expects 2 arguments, got {len(args)}")
        a = _eval_internal(args[0], state, inputs, memories, previous_state, next_state, width, widths)
        b = _eval_internal(args[1], state, inputs, memories, previous_state, next_state, width, widths)
        if op == 'and':
            return a & b
        elif op == 'or':
            return a | b
        else:
            return a ^ b

    elif op == 'not':
        if len(args) != 1:
            raise ExprError("not expects 1 argument")
        a = _eval_internal(args[0], state, inputs, memories, previous_state, next_state, width, widths)
        return not a

    elif op == 'implies':
        if len(args) != 2:
            raise ExprError("implies expects 2 arguments")
        a = _eval_internal(args[0], state, inputs, memories, previous_state, next_state, width, widths)
        b = _eval_internal(args[1], state, inputs, memories, previous_state, next_state, width, widths)
        # classical implication: (not a) or b
        return (not a) or b

    # Comparisons
    elif op in ('eq', 'neq', 'gt', 'lt', 'gte', 'lte', 'le', 'ge'):
        if len(args) != 2:
            raise ExprError(f"{op} expects 2 arguments, got {len(args)}")
        a = _eval_internal(args[0], state, inputs, memories, previous_state, next_state, width, widths)
        b = _eval_internal(args[1], state, inputs, memories, previous_state, next_state, width, widths)
        if op == 'eq':
            return a == b
        elif op == 'neq':
            return a != b
        elif op == 'gt':
            return a > b
        elif op == 'lt':
            return a < b
        elif op == 'gte':
            return a >= b
        elif op == 'lte':
            return a <= b
        elif op == 'le':
            return a <= b
        elif op == 'ge':
            return a >= b

    # Bit‑vector operations
    elif op == 'concat':
        if len(args) not in (2, 3):
            raise ExprError("concat expects 2 or 3 arguments: high low [low_width]")
        high = _eval_internal(args[0], state, inputs, memories, previous_state, next_state, width, widths)
        low = _eval_internal(args[1], state, inputs, memories, previous_state, next_state, width, widths)
        if len(args) == 3:
            low_width = args[2]
            if not isinstance(low_width, int):
                raise ExprError("concat low_width must be an integer")
            return (high << low_width) | (low & ((1 << low_width) - 1))
        try:
            return (high << 8) | low
        except TypeError:
            raise ExprError("concat requires integer operands")

    elif op == 'slice':
        if len(args) != 3:
            raise ExprError("slice expects 3 arguments: expr high low")
        val = _eval_internal(args[0], state, inputs, memories, previous_state, next_state, width, widths)
        high = _eval_internal(args[1], state, inputs, memories, previous_state, next_state, width, widths)
        low = _eval_internal(args[2], state, inputs, memories, previous_state, next_state, width, widths)
        if not isinstance(high, int) or not isinstance(low, int):
            raise ExprError("slice bounds must be integers")
        if high < low:
            raise ExprError(f"slice: high ({high}) must be >= low ({low})")
        mask = (1 << (high - low + 1)) - 1
        return (val >> low) & mask

    # if‑then‑else
    elif op == 'ite':
        if len(args) != 3:
            raise ExprError("ite expects 3 arguments: cond then else")
        cond = _eval_internal(args[0], state, inputs, memories, previous_state, next_state, width, widths)
        if cond:
            return _eval_internal(args[1], state, inputs, memories, previous_state, next_state, width, widths)
        else:
            return _eval_internal(args[2], state, inputs, memories, previous_state, next_state, width, widths)

    # State / memory access
    elif op == 'read':
        if len(args) != 1:
            raise ExprError("read expects 1 argument (state name)")
        name = args[0]
        if not isinstance(name, str):
            raise ExprError(f"read expects a state name as literal string, got {type(name)}")
        # Look up in state first, then inputs
        if name in state:
            return state[name]
        if inputs is not None and name in inputs:
            return inputs[name]
        raise ExprError(f"read: unknown state or input '{name}'")

    elif op == 'write':
        raise ExprError("write is not an expression, it's an action")

    elif op == 'mem_read':
        if len(args) != 2:
            raise ExprError("mem_read expects 2 arguments: mem_name address")
        mem_name = args[0]
        if not isinstance(mem_name, str):
            raise ExprError(f"mem_read expects memory name as literal string, got {type(mem_name)}")
        addr = _eval_internal(args[1], state, inputs, memories, previous_state, next_state, width, widths)
        if mem_name not in memories:
            raise ExprError(f"Unknown memory '{mem_name}'")
        # Python booleans are a subclass of int; reject them explicitly
        if isinstance(addr, bool) or not isinstance(addr, int):
            raise ExprError(f"Memory address must be integer, got {type(addr)}")
        return memories[mem_name].get(addr, 0)

    elif op == 'mem_write':
        raise ExprError("mem_write is an action, not an expression")

    # Temporal operators – require trace context
    elif op == 'next':
        if len(args) != 1:
            raise ExprError("next expects 1 argument")
        if next_state is None:
            raise ExprError("'next' operator requires next_state context (evaluate within a trace)")
        return _eval_internal(args[0], next_state, inputs, memories, previous_state, next_state)

    elif op == 'prev':
        if len(args) != 1:
            raise ExprError("prev expects 1 argument")
        if previous_state is None:
            raise ExprError("'prev' operator requires previous_state context (evaluate within a trace)")
        return _eval_internal(args[0], previous_state, inputs, memories, previous_state, next_state)

    elif op == 'rose':
        if len(args) != 1:
            raise ExprError("rose expects 1 argument")
        if previous_state is None:
            raise ExprError("'rose' operator requires previous_state context")
        curr = _eval_internal(args[0], state, inputs, memories, previous_state, next_state, width, widths)
        prev = _eval_internal(args[0], previous_state, inputs, memories, previous_state, next_state)
        return bool(curr) and not bool(prev)

    elif op == 'fell':
        if len(args) != 1:
            raise ExprError("fell expects 1 argument")
        if previous_state is None:
            raise ExprError("'fell' operator requires previous_state context")
        curr = _eval_internal(args[0], state, inputs, memories, previous_state, next_state, width, widths)
        prev = _eval_internal(args[0], previous_state, inputs, memories, previous_state, next_state)
        return not bool(curr) and bool(prev)

    elif op == 'stable':
        if len(args) != 1:
            raise ExprError("stable expects 1 argument")
        if previous_state is None:
            raise ExprError("'stable' operator requires previous_state context")
        curr = _eval_internal(args[0], state, inputs, memories, previous_state, next_state, width, widths)
        prev = _eval_internal(args[0], previous_state, inputs, memories, previous_state, next_state)
        return curr == prev

    else:
        raise ExprError(f"Unknown operator: {op}")


def expr_to_string(expr: Union[str, List, int, bool]) -> str:
    """
    Convert an S-expression to a human-readable string (e.g., for debugging).
    Accepts atoms and nested lists.
    """
    parsed = parse_sexpr(expr)
    return _expr_to_str(parsed)


def _expr_to_str(expr: Any) -> str:
    """Recursive string converter."""
    if isinstance(expr, bool):
        return 'true' if expr else 'false'
    if isinstance(expr, (int, str)):
        return str(expr)
    if isinstance(expr, list):
        return "(" + " ".join(_expr_to_str(e) for e in expr) + ")"
    return str(expr)


def type_check_expr(expr: Union[str, List, int, bool], context: Dict[str, str]) -> str:
    """
    Perform simple type checking on an expression given a context mapping
    identifiers to types ('bits<n>', 'bool', 'int').

    Returns a type string or raises ExprError.
    """
    parsed = parse_sexpr(expr)
    return _type_check_internal(parsed, context)


def _type_check_internal(expr: Any, context: Dict[str, str]) -> str:
    if isinstance(expr, bool):
        return "bool"
    if isinstance(expr, int):
        return "int"
    if isinstance(expr, str):
        if expr in context:
            return context[expr]
        raise ExprError(f"Unknown identifier '{expr}' in type context. Available: {list(context.keys())}")
    if not isinstance(expr, list) or len(expr) == 0:
        raise ExprError(f"Invalid expression for type check: {expr}")

    op = expr[0]
    if not isinstance(op, str):
        raise ExprError(f"Operator must be a string, got {type(op)}")
    args = expr[1:]

    if op in ('add', 'sub', 'mul', 'div', 'mod', 'min', 'max', 'shl', 'shr', 'lshift', 'rshift', 'ashr'):
        for arg in args:
            t = _type_check_internal(arg, context)
            if t not in ('int', 'any', 'bits'):
                raise ExprError(f"Arithmetic operator {op} requires int, got {t}")
        return "int"

    elif op in ('and', 'or', 'not', 'implies'):
        for arg in args:
            t = _type_check_internal(arg, context)
            if t != "bool":
                raise ExprError(f"Logical operator {op} requires bool, got {t}")
        return "bool"

    elif op in ('eq', 'neq', 'gt', 'lt', 'gte', 'lte', 'le', 'ge'):
        for arg in args:
            _type_check_internal(arg, context)
        return "bool"

    elif op == 'concat':
        return "bits"
    elif op == 'slice':
        return "bits"

    elif op == 'ite':
        if len(args) != 3:
            raise ExprError("ite expects 3 arguments")
        cond_type = _type_check_internal(args[0], context)
        then_type = _type_check_internal(args[1], context)
        else_type = _type_check_internal(args[2], context)
        if cond_type != "bool":
            raise ExprError("ite condition must be bool")
        if then_type != else_type:
            raise ExprError(f"ite branches must have same type, got {then_type} and {else_type}")
        return then_type

    elif op == 'read':
        if len(args) != 1:
            raise ExprError("read expects 1 argument (state name)")
        name = args[0]
        if not isinstance(name, str):
            raise ExprError("read expects a literal state name")
        if name not in context:
            raise ExprError(f"Unknown state '{name}' in read")
        return context[name]

    elif op == 'mem_read':
        return "bits"

    elif op in ('next', 'prev', 'rose', 'fell', 'stable'):
        if len(args) != 1:
            raise ExprError(f"{op} expects 1 argument")
        return _type_check_internal(args[0], context)

    else:
        raise ExprError(f"Type checking not implemented for operator '{op}'")


def unfold_user_functions(sexpr: Union[str, List, int, bool], functions: List[Dict[str, Any]]) -> str:
    """Beta-reduce user function calls in a sexpr using their declared bodies.

    With ``is_modified(s) = (eq s 3)``, ``(is_modified (read c0_state))`` becomes
    ``(eq (read c0_state) 3)``.  Nested calls are reduced recursively.  Returns
    the unfolded sexpr string (or the input unchanged if no functions match).
    """
    if not functions:
        return sexpr if isinstance(sexpr, str) else expr_to_string(sexpr)
    fn_map = {}
    for fn in functions:
        if isinstance(fn, dict):
            name = fn.get("name")
            body = fn.get("body")
            params = [p.get("name") for p in (fn.get("params") or [])]
        else:
            name = getattr(fn, "name", None)
            body = getattr(fn, "body", None)
            params = [p.name for p in (getattr(fn, "params", None) or [])]
        if name and body is not None:
            fn_map[name] = (params, parse_sexpr(body) if isinstance(body, str) else body)
    if not fn_map:
        return sexpr if isinstance(sexpr, str) else expr_to_string(sexpr)
    try:
        node = parse_sexpr(sexpr) if isinstance(sexpr, str) else sexpr
    except Exception:
        return sexpr if isinstance(sexpr, str) else expr_to_string(sexpr)

    def _subst(n, sub):
        if isinstance(n, str):
            return sub.get(n, n)
        if isinstance(n, list):
            return [_subst(x, sub) for x in n]
        return n

    def _unfold(n, depth=0):
        if depth > 32:
            return n
        if isinstance(n, list) and n and isinstance(n[0], str) and n[0] in fn_map:
            params, body = fn_map[n[0]]
            args = n[1:]
            sub = {params[i]: args[i] for i in range(min(len(params), len(args)))}
            return _unfold(_subst(body, sub), depth + 1)
        if isinstance(n, list):
            return [_unfold(x, depth) for x in n]
        return n

    return expr_to_string(_unfold(node))


def _collect_minmax_values(expr: Any) -> Any:
    """Return (comparator, [values]) if ``expr`` is a selection-sort min/max,
    else None.  ``comparator`` is 'lte' (min) or 'gte' (max)."""
    if not (isinstance(expr, list) and len(expr) == 4 and expr[0] == 'ite'):
        return None
    cond, pivot, rest = expr[1], expr[2], expr[3]
    if not isinstance(cond, list) or not cond:
        return None

    # Base case: (ite (lte a b) a b)  ->  [a, b]
    if cond[0] in ('lte', 'gte'):
        if len(cond) == 3 and cond[1] == pivot:
            return (cond[0], [pivot, cond[2]])
        return None

    # Recursive case: (ite (and (CMP x y1) (CMP x y2) ...) x (rest))
    if cond[0] != 'and':
        return None
    conj = cond[1:]
    if not conj:
        return None
    cmp_op = None
    others: List[Any] = []
    for c in conj:
        if not (isinstance(c, list) and len(c) == 3 and c[0] in ('lte', 'gte')):
            return None
        if cmp_op is None:
            cmp_op = c[0]
        elif c[0] != cmp_op:
            return None
        if c[1] != pivot:
            return None
        others.append(c[2])
    if not others:
        return None
    rest_result = _collect_minmax_values(rest)
    if rest_result is None:
        return None
    rest_cmp, rest_values = rest_result
    if rest_cmp != cmp_op:
        return None
    return (cmp_op, [pivot] + rest_values)


def _build_balanced_minmax(op: str, values: List[Any]) -> Any:
    """Build a balanced min/max tree over ``values`` (depth O(log N))."""
    if len(values) == 1:
        return values[0]
    mid = len(values) // 2
    left = _build_balanced_minmax(op, values[:mid])
    right = _build_balanced_minmax(op, values[mid:])
    return [op, left, right]


def collapse_minmax(expr: Any) -> Any:
    """Rewrite selection-sort min/max expressions to a balanced min/max tree.

    The ``min/max of N values`` idiom produced by the model generator expands to
    O(N^2) ``lte``/``gte`` comparisons inside nested ``ite``s, which bloats the
    RTL and makes model checking time out.  This peephole recognises the pattern
    ``(ite (and (CMP x y1) (CMP x y2) ...) x (rest))`` and folds it to a
    balanced ``(min (min ...) (min ...))`` / ``(max ...)`` tree — O(N)
    comparisons at O(log N) depth.
    """
    if isinstance(expr, list) and expr:
        collected = _collect_minmax_values(expr)
        if collected is not None:
            cmp_op, values = collected
            return _build_balanced_minmax('min' if cmp_op == 'lte' else 'max', values)
        return [collapse_minmax(a) for a in expr]
    return expr


def fold_constants(expr: Any) -> Any:
    """Fold constant arithmetic: ``(add|sub|mul <int> <int>)`` to a single int.

    The model generator emits many literal additions like ``(add 12 64)``; these
    bloat the extracted OCaml that ocamlopt must compile.  Fold them when the
    result fits the operand width (max literal bit length) so no wrapping is
    lost — the fold is then exact regardless of the surrounding register width.
    """
    if isinstance(expr, list) and expr:
        expr = [fold_constants(a) for a in expr]
        if len(expr) == 3 and expr[0] in ('add', 'sub', 'mul'):
            a, b = expr[1], expr[2]
            if isinstance(a, int) and isinstance(b, int) and a >= 0 and b >= 0:
                w = max(a.bit_length(), b.bit_length(), 1)
                r = a + b if expr[0] == 'add' else a - b if expr[0] == 'sub' else a * b
                if 0 <= r < (1 << w):
                    return r
    return expr
