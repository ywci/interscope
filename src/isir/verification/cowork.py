# src/isir/verification/cowork.py
#
# koika_acl2 co-work backend: run the Koika (Coq) and ACL2 provers on the same
# hard sub-goal concurrently.  First-wins; the proved auxiliary lemmas are
# shared back into the other side; if both fail, their progress (sub-goals,
# tactics, checkpoints) is merged for LLM reflection / retry.

from concurrent.futures import ThreadPoolExecutor, TimeoutError, as_completed
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional
from isir.utils.logger import get_logger
from isir.verification.proof.proof import ProofResult

logger = get_logger(__name__)


@dataclass
class CoWorkResult:
    success: bool
    winner: Optional[str] = None        # "koika" | "acl2" | None (both failed)
    proof_script: str = ""
    auxiliary_lemmas: List[str] = field(default_factory=list)   # shared lemmas
    metadata: Dict[str, Any] = field(default_factory=dict)       # merged progress
    error_message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "success": self.success,
            "winner": self.winner,
            "proof_script": self.proof_script,
            "auxiliary_lemmas": self.auxiliary_lemmas,
            "metadata": self.metadata,
            "error_message": self.error_message,
        }


def merge_cowork_multi(results: Dict[str, ProofResult]) -> CoWorkResult:
    """Merge N prover results: the first success wins; its aux lemmas (and the
    other provers') are shared in for retry.  All-fail merges metadata/errors."""
    shared: List[str] = []
    for r in results.values():
        shared += list(r.auxiliary_lemmas or [])
    for name, r in results.items():
        if r.success:
            return CoWorkResult(
                success=True, winner=name,
                proof_script=r.proof_script or "",
                auxiliary_lemmas=shared,
                metadata={n: rr.metadata for n, rr in results.items()},
)
    md: Dict[str, Any] = {n: rr.metadata for n, rr in results.items()}
    md.update({f"{n}_error": rr.error_message for n, rr in results.items()})
    return CoWorkResult(
        success=False, winner=None,
        metadata=md,
        error_message="; ".join(
            f"{n}: {rr.error_message or 'unknown'}"
            for n, rr in results.items()),
)


def merge_cowork(koika: ProofResult, acl2: ProofResult) -> CoWorkResult:
    """2-way merge (backward-compatible wrapper over ``merge_cowork_multi``)."""
    return merge_cowork_multi({"koika": koika, "acl2": acl2})


def build_reflection_prompt(cw: "CoWorkResult") -> str:
    """Build the cross-backend reflection prompt from a double-failure.

    When both Koika and ACL2 fail on the same sub-goal, the merged failure info
    pinpoints the common sub-goal and its root cause.  The prompt asks the LLM
    for ONE targeted fix (a helper lemma, induction hint, or tactic).
    """
    koika_err = cw.metadata.get("koika_error", "")
    acl2_err = cw.metadata.get("acl2_error", "")
    return (
        "Two proof assistants (Koika/Coq and ACL2) both failed to prove the same "
        "sub-goal.\n\n"
        f"Koika (Coq) failed with:\n{koika_err}\n\n"
        f"ACL2 failed with:\n{acl2_err}\n\n"
        "Analyze BOTH failures to identify the common failing sub-goal and its root "
        "cause (e.g. non-linear arithmetic, recursive induction, bit-level reasoning). "
        "Then output a COMPLETE Coq proof script that proves the goal. If a helper "
        "lemma is needed, declare it first (`Lemma <name> : <stmt>. Proof. ... Qed.`), "
        "then give the main proof (`Proof. ... Qed.`). Output ONLY the Coq code — no "
        "prose, no markdown fences."
)


def reflect_on_failure(cw: "CoWorkResult", llm) -> Optional[str]:
    """Ask the LLM for a targeted repair when both backends failed.

    Returns the LLM's suggested fix, or None if the reflection is unavailable.
    """
    if cw.success:
        return None
    try:
        return llm.generate(build_reflection_prompt(cw))
    except Exception as e:  # noqa: BLE001
        logger.warning("Cross-backend reflection failed: %s", e)
        return None


def cowork_retry(cw: "CoWorkResult", llm,
                retry_fn: Callable[[str], "ProofResult"]) -> Optional["ProofResult"]:
    """Complete the cross-backend loop on a double-failure.

    Reflect (ask the LLM for a targeted Coq proof script), re-dispatch the
    script via `retry_fn` (which should re-prove using it as `initial_script`),
    and return the successful ProofResult, or None.
    """
    if cw.success:
        return None
    script = reflect_on_failure(cw, llm)
    if not script:
        return None
    result = retry_fn(script)
    if result.success:
        result.metadata["cowork_reflection_proved"] = True
        return result
    return None


def run_cowork_multi(prover_fns: Dict[str, Callable[[], ProofResult]],
                      timeout: Optional[float] = None) -> CoWorkResult:
    """Run N provers concurrently; return on the FIRST success.

    A slow (or hanging) loser does not stall the obligation: this returns as
    soon as one side succeeds; still-running losers are cancelled on shutdown
    and not awaited (each backend writes to its own files, so there is no
    shared read-modify-write to protect).
    """
    pool = ThreadPoolExecutor(max_workers=len(prover_fns))
    futures = {pool.submit(fn): name for name, fn in prover_fns.items()}
    results: Dict[str, ProofResult] = {}
    try:
        for fut in as_completed(futures, timeout=timeout):
            name = futures[fut]
            try:
                results[name] = fut.result()
            except Exception as e:  # noqa: BLE001
                results[name] = ProofResult(success=False, error_message=str(e), backend=name)
            if results[name].success:
                break  # first-wins
    except TimeoutError:
        pass  # no one finished in time; treat as all-failed below
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    for fut, name in futures.items():
        if name not in results:
            results[name] = ProofResult(
                success=False,
                error_message="co-work abandoned (other side won / timeout)",
                backend=name,
)
    return merge_cowork_multi(results)


def run_cowork(koika_fn: Callable[[], ProofResult],
               acl2_fn: Callable[[], ProofResult],
               timeout: Optional[float] = None) -> CoWorkResult:
    """2-way co-work (backward-compatible wrapper over ``run_cowork_multi``)."""
    return run_cowork_multi({"koika": koika_fn, "acl2": acl2_fn}, timeout=timeout)
