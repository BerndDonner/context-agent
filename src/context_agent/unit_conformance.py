"""Conservative ConTeXt unit spelling policy and render-probe verification.

Do not infer rendered semantics from ConTeXt compiling successfully. A spelling
must be verified in the actual bundled LMTX environment before new uses of it
can be treated as a canonical normalization.
"""
from __future__ import annotations

from difflib import SequenceMatcher
from pathlib import Path
import hashlib
import re

import fitz

# The dangerous aliases were observed in the 0.9.8 Hosted-run regression.
# A canonical generator should not emit them; existing source remains intact.
NONCANONICAL_RENDERINGS = {
    'uV': 'microvolt',
    'min': 'Minute',
}
_UNIT = re.compile(r'\\unit\{([^{}]+)\}')


def _in_math_context(source: str, pos: int) -> bool:
    """Conservative lexical check for an inline math wrapper/formula block.

    Nested groups are tracked. An unknown math macro is not guessed to be
    equivalent to \\m{...}; unknown contexts are handled conservatively.
    """
    starts = list(re.finditer(r'\\m\{', source[:pos]))
    for start in reversed(starts):
        depth = 1
        index = start.end()
        while index < pos and depth:
            if source[index] == '{' and (index == 0 or source[index-1] != '\\'):
                depth += 1
            elif source[index] == '}' and (index == 0 or source[index-1] != '\\'):
                depth -= 1
            index += 1
        if depth > 0:
            return True
    return source.rfind(r'\startformula', 0, pos) > source.rfind(r'\stopformula', 0, pos)


def newly_unsafe_units(original: str, updated: str) -> list[str]:
    """Reject only newly introduced renderings proven unsafe in the current LMTX.

    Unlike a general TeX parser, this recognizes only the tested microvolt,
    minute and kiloohm cases. An existing spelling remains untouched.
    """
    issues: list[str] = []
    before, after = original.splitlines(keepends=True), updated.splitlines(keepends=True)
    for tag, i, j, k, l in SequenceMatcher(None, before, after,
                                           autojunk=False).get_opcodes():
        if tag == 'equal':
            continue
        existing = [match.group(1) for line in before[i:j]
                    for match in _UNIT.finditer(line)]
        replacement = ''.join(after[k:l])
        for match in _UNIT.finditer(replacement):
            spelling = match.group(1)
            if spelling in existing:
                existing.remove(spelling)
                continue
            if spelling in NONCANONICAL_RENDERINGS:
                issues.append(f'Noncanonical unverified unit {spelling!r}; '
                              f'prefer {NONCANONICAL_RENDERINGS[spelling]!r}')
                continue
            math_mode = _in_math_context(replacement, match.start())
            # In this LMTX version text-mode \unit{microvolt} loses the micro
            # prefix altogether. Mathematics mode renders it correctly.
            if spelling == 'microvolt' and not math_mode:
                issues.append(r'Text-mode \unit{microvolt} loses its micro prefix; '
                              r'use \m{100\unit{microvolt}}')
            # Without a separator, text-mode units also glue to the number.
            if spelling == 'Minute' and not math_mode:
                prefix = replacement[:match.start()]
                if not prefix.endswith((r'\,', r'\thinspace', '~', ' ')):
                    issues.append(f'Text-mode unit {spelling!r} lacks a proven '
                                  'number/unit separator')
    return issues


def pdf_page_digest(pdf: fitz.Document, number: int) -> str:
    """Exact raster equality, including glyphs and spacing, not text equality."""
    pixmap = pdf[number].get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False)
    return hashlib.sha256(f'{pixmap.width}x{pixmap.height}:'.encode() +
                          pixmap.samples).hexdigest()


def pdf_page_digests(path: Path) -> tuple[str, ...]:
    with fitz.open(path) as doc:
        return tuple(pdf_page_digest(doc, i) for i in range(len(doc)))


_PROBE_REQUIRED = {
    'microvolt': ('microvolt_text', 'microvolt_math'),
    'Minute': ('minute_spacing',),
    'kOhm': ('kiloohm',),
    'Percent': ('percent',),
}


def unverified_probe_units(original: str, updated: str,
                           checks: dict[str, bool]) -> list[str]:
    """Deny newly generated canonical units unless their LMTX probe passed."""
    before, after = original.splitlines(), updated.splitlines()
    problems = []
    for tag, i, j, k, l in SequenceMatcher(None, before, after,
                                           autojunk=False).get_opcodes():
        if tag == 'equal':
            continue
        old = [m.group(1) for line in before[i:j] for m in _UNIT.finditer(line)]
        for line in after[k:l]:
            for match in _UNIT.finditer(line):
                spelling = match.group(1)
                if spelling in old:
                    old.remove(spelling)
                    continue
                requirements = _PROBE_REQUIRED.get(spelling, ())
                if requirements and not all(checks.get(key) is True for key in requirements):
                    problems.append(f'Unit {spelling!r} lacks passing current-LMTX render probe')
    return problems


def purely_canonical_source_delta(accepted: str, candidate: str) -> bool:
    """Strict source-level certificate for safely reusing unchanged PDF pages.

    This is intentionally incomplete. Only transformations whose *complete*
    residual source text is byte-equal after a small proven alias normalization
    are certified. Any prose, macro or unknown syntax edit requires a fresh
    independent page review even when its PDF pixels happen to look identical.
    """
    def normalize(text: str) -> str:
        text = re.sub(r'\\unit\{(?:kiloohm|Kiloohm|KiloOhm)\}',
                      r'\\unit{kOhm}', text)
        # The following replaces only the literal decimal formatting wrapper,
        # not equations or arbitrary macros. Decimal commas in ConTeXt style
        # are converted to the same canonical lexical number.
        text = re.sub(r'\\dn\{([0-9]+(?:\.[0-9]+)?)\}',
                      lambda m: m.group(1), text)
        text = re.sub(r'([0-9]+)\{,\}([0-9]+)', r'\1.\2', text)
        return text
    return normalize(accepted) == normalize(candidate)
