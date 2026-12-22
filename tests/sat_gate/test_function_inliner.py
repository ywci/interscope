# tests/sat_gate/test_function_inliner.py

from isir.verification.sat_gate.function_inliner import (
    inline_functions, uf_functions_of, _type_width,
)


def test_type_width_bool_and_bits():
    assert _type_width("bool") == 1
    assert _type_width("bits<8>") == 8
    assert _type_width("bits<16>") == 16
    assert _type_width("") is None
    assert _type_width("weird") is None


def test_inline_mutual_recursion_terminates():
    # f(x) = g(x); g(x) = f(x) -- both unflagged -> depth cap must terminate
    funcs = {
        "f": {"params": ["x"], "body": "(g x)", "recursive": False},
        "g": {"params": ["x"], "body": "(f x)", "recursive": False},
    }
    # returns the un-inlined form (contains a remaining call), no infinite loop
    out = inline_functions("(f (read a))", funcs)
    assert isinstance(out, list)


class _FnModule:
    functions = [
        {"name": "sigmoid", "params": [{"name": "x", "type": "bits<8>"}],
         "return": "bits<8>", "recursive": False, "body": ""},
        {"name": "pred", "params": [{"name": "x", "type": "bool"}],
         "return": "bool", "recursive": False, "body": ""},
        {"name": "inlined", "params": [{"name": "x", "type": "bits<4>"}],
         "return": "bits<4>", "recursive": False, "body": "(add x 1)"},
    ]


def test_uf_functions_of_handles_bool_and_skips_inlined():
    uf = uf_functions_of(_FnModule())
    assert uf["sigmoid"] == ([8], 8)
    assert uf["pred"] == ([1], 1)
    assert "inlined" not in uf
