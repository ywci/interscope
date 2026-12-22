# tests/unit/test_ablation.py
#
# MC-gating + co-work ablation flags.

from isir.cli.verify import _effective_backend, _setup_arg_parser


class TestAblationFlags:
    def test_flags_parsed(self):
        args = _setup_arg_parser().parse_args(["x.isir", "--mc-lemmas", "--no-cowork"])
        assert args.mc_lemmas is True
        assert args.no_cowork is True
        assert args.no_mc_lemmas is False

    def test_no_mc_lemmas_parsed(self):
        args = _setup_arg_parser().parse_args(["x.isir", "--no-mc-lemmas"])
        assert args.no_mc_lemmas is True
        assert args.mc_lemmas is False

    def test_no_cowork_downgrades_koika_acl2(self):
        assert _effective_backend("koika_acl2", no_cowork=True) == "koika"
        assert _effective_backend("koika_acl2", no_cowork=False) == "koika_acl2"
        # non-co-work backends are unaffected
        assert _effective_backend("koika", True) == "koika"
        assert _effective_backend("acl2", True) == "acl2"
        assert _effective_backend("model_checking", True) == "model_checking"

    def test_property_kind_helper(self):
        from isir.cli.verify import _property_kind
        from isir.dialects import isir
        spec = isir.SpecModule(
            name="t",
            property_ops=[
                isir.SpecPropertyOp(prop_name="p_safety", kind="safety",
                                    expression={"kind": "always", "operand": "x"}),
                isir.SpecPropertyOp(prop_name="p_comb", kind="combinational",
                                    expression={"kind": "combinational", "operand": "y"}),
            ],
)
        assert _property_kind(spec, "p_safety") == "always"   # inductive
        assert _property_kind(spec, "p_comb") == "combinational"
        assert _property_kind(spec, "missing") is None


def test_backend_prover_sets_and_aliases():
    from itertools import permutations
    from isir.cli.verify import _canonical_backend, _backend_provers

    assert _backend_provers("koika") == ["koika"]
    assert _backend_provers("acl2") == ["acl2"]
    assert _backend_provers("model_checking") == ["mc"]
    assert _backend_provers("koika_acl2") == ["koika", "acl2"]
    assert _backend_provers("koika_mc") == ["koika", "mc"]
    assert _backend_provers("acl2_mc") == ["acl2", "mc"]
    assert _backend_provers("koika_acl2_mc") == ["koika", "acl2", "mc"]

    # 3-way: every permutation of {koika, acl2, mc} is the same backend.
    for perm in permutations(["koika", "acl2", "mc"]):
        assert _canonical_backend("_".join(perm)) == "koika_acl2_mc"

    # 2-way: every permutation of each pair is the same backend.
    for pair, canonical in [(("koika", "acl2"), "koika_acl2"),
                            (("acl2", "mc"), "acl2_mc"),
                            (("koika", "mc"), "koika_mc")]:
        assert _canonical_backend("_".join(pair)) == canonical
        assert _canonical_backend("_".join(reversed(pair))) == canonical

    # single + legacy aliases
    assert _canonical_backend("mc") == "model_checking"
    assert _canonical_backend("modelchecking") == "model_checking"
    assert _canonical_backend("cowork") == "koika_acl2"
    assert _canonical_backend("kōika_acl2") == "koika_acl2"
