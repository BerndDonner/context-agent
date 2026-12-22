"""Conservative recovery from independently verified requirements regressions.

Evidence from the independent PDF reviewer identifies *bad edits*, not good
ones.  A recovery candidate is never accepted without a fresh compile and a
fresh requirements/quality pass.  Ambiguous evidence fails closed.
"""
from __future__ import annotations

from difflib import SequenceMatcher
from collections.abc import Mapping, Sequence

from context_agent.improvement import PartialCandidate, improvement_guard


def isolate_review_safe_changes(
    original: str, accepted: str, candidate: str,
    regressions: Sequence[Mapping[str, str]], *,
    approved_resolutions: Sequence[Mapping[str, object]] | None = None,
) -> PartialCandidate | None:
    """Exclude all independently attributed bad edits, retain disjoint edits.

    A regression pair must identify *exactly one* changed source hunk against
    the original. The mapping to the accepted->candidate edit must also be
    unique. The entire edit is excluded when its individual changes cannot be
    separated safely. Without sufficient evidence, return None (no salvage).
    """
    if not regressions:
        return None
    base_lines = accepted.splitlines(keepends=True)
    candidate_lines = candidate.splitlines(keepends=True)
    original_lines = original.splitlines(keepends=True)

    def changes(before: list[str], after: list[str]):
        result = []
        for tag, i, j, k, l in SequenceMatcher(None, before, after,
                                               autojunk=False).get_opcodes():
            if tag == 'equal':
                continue
            if tag == 'replace' and j - i == l - k:
                result.extend((i+n, i+n+1, k+n, k+n+1)
                              for n in range(j-i))
            else:
                result.append((i, j, k, l))
        return result

    edits = changes(base_lines, candidate_lines)
    original_edits = changes(original_lines, candidate_lines)
    excluded: set[int] = set()
    for evidence in regressions:
        before, after = evidence.get('original_excerpt'), evidence.get('updated_excerpt')
        if (not isinstance(before, str) or not isinstance(after, str) or
                not before or not after or before == after):
            return None
        anchored = [change for change in original_edits
                    if before in ''.join(original_lines[change[0]:change[1]])
                    and after in ''.join(candidate_lines[change[2]:change[3]])]
        if len(anchored) != 1:
            return None
        original_edit = anchored[0]
        overlaps = [n for n, edit in enumerate(edits)
                    if edit[2] < original_edit[3] and original_edit[2] < edit[3]]
        if len(overlaps) != 1:
            return None
        excluded.add(overlaps[0])
    if not excluded:
        return None

    def assemble(indices: list[int]) -> str:
        lines = base_lines.copy()
        for n in reversed(indices):
            i, j, k, l = edits[n]
            lines[i:j] = candidate_lines[k:l]
        return ''.join(lines)

    retained: list[int] = []
    for n in range(len(edits)):
        if n in excluded:
            continue
        attempt = assemble(retained + [n])
        if not improvement_guard(original, attempt,
                                 approved_resolutions=approved_resolutions):
            retained.append(n)
    if not retained:
        return None
    text = assemble(retained)
    if text == accepted or improvement_guard(original, text,
                                            approved_resolutions=approved_resolutions):
        return None
    return PartialCandidate(text, len(retained), len(edits) - len(retained))
