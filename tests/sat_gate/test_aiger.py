# tests/sat_gate/test_aiger.py

from isir.verification.sat_gate import aiger


def _sample():
    # aig 5 2 2 0 1 ; I=2, L=2, one AND gate (var 5 = 3 & 4)
    # latch_next = [4, 5]; AND lhs=2*(I+L+1)=10, rhs0=6(var3), rhs1=8(var4)
    body = (
        b"aig 5 2 2 0 1\n"
        b"4\n"
        b"5\n"
    ) + aiger._encode(10 - 8) + aiger._encode(8 - 6)
    return aiger.parse(body)


def test_parse_write_roundtrip():
    net = _sample()
    assert net["I"] == 2 and net["L"] == 2 and net["A"] == 1
    assert net["latch_next"] == [4, 5]
    assert net["ands"] == [(10, 8, 6)]
    net2 = aiger.parse(aiger.write(net))
    assert net2["ands"] == net["ands"]
    assert net2["latch_next"] == net["latch_next"]


def test_fold_appends_latch_and_clears_constraints():
    net = _sample()
    net["constraints"] = [7]   # literal 7 = not var 3
    net["bad"] = [8]
    net["C"] = 1
    net["B"] = 1
    f = aiger.fold(net)
    assert f["L"] == net["L"] + 1
    assert f["C"] == 0 and f["constraints"] == []
    assert f["B"] == 1
    # roundtrips
    f2 = aiger.parse(aiger.write(f))
    assert f2["A"] == f["A"] and f2["M"] == f["M"]


def test_fold_preserves_original_latch_order():
    # Build an AIG with named/meaningful latches and constraints, fold, and
    # check the original latch indices map 1:1 (only +2 literal reindex).
    net = _sample()
    net["constraints"] = [7]      # lit 7 = not var3
    net["bad"] = [8]              # lit 8 = var4
    net["C"] = 1
    net["B"] = 1
    net["M"] = max(net["M"], 5)
    orig_ln = list(net["latch_next"])
    f = aiger.fold(net)
    thresh = 2 * (net["I"] + net["L"] + 1)
    def sh(lit):
        return lit + 2 if lit >= thresh else lit
    # original latches keep their positions; values are reindexed only
    assert f["latch_next"][:net["L"]] == [sh(x) for x in orig_ln]
    assert f["L"] == net["L"] + 1
