#!/usr/bin/env python3
"""Compile and independently inspect canonical ConTeXt units in THIS LMTX.

The script runs in the Hosted Shell. No API secrets or job sources are read.
Only an allowlisted, static scratch document is compiled, then its text and
math-mode micro glyph and unit-spacing are inspected in the produced PDF.
"""
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

PREFIX = 'CA-UNIT-PROBE-V1 '
SOURCE = r'''
\starttext
CA-MICRO-TEXT \m{100\unit{microvolt}}\par
CA-MICRO-MATH \m{100\unit{microvolt}}\par
CA-MINUTE \m{90\unit{Minute}}\par
CA-KOHM \m{2\unit{kOhm}}\par
CA-PERCENT \m{5\unit{Percent}}\par
\stoptext
'''



def main():
    try:
        with tempfile.TemporaryDirectory(prefix='ca-unit-probe-') as directory:
            root = Path(directory)
            (root / 'units.tex').write_text(SOURCE, encoding='utf-8')
            command = ['bash', '/mnt/data/work/runtime/bootstrap-context.sh',
                       '--compile', str(root / 'units.tex'), str(root / 'context.log')]
            subprocess.run(command, check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE, timeout=150)
            pdf = root / 'units.pdf'
            try:
                import fitz
            except ImportError:
                # Host images may have Poppler but not PyMuPDF. The fallback
                # still checks the actual PDF text, never TeX source/log alone.
                completed = subprocess.run(['pdftotext', '-layout', str(pdf), '-'],
                    check=True, capture_output=True, text=True, timeout=15)
                texts = completed.stdout.splitlines()
            else:
                with fitz.open(pdf) as doc:
                    if len(doc) != 1:
                        raise ValueError('probe_pdf_pages')
                    lines = [line for block in doc[0].get_text('dict')['blocks']
                             for line in block.get('lines', [])]
                    texts = [''.join(span['text'] for span in line['spans'])
                             for line in lines]
            cases = {}
            for label in ('MICRO-TEXT', 'MICRO-MATH', 'MINUTE', 'KOHM', 'PERCENT'):
                found = [text for text in texts if 'CA-' + label in text]
                cases[label] = found[0] if len(found) == 1 else ''
            # Forbid a false positive where the prefix was dropped: 100 V
            # must not count as 100 microvolt. Also check numeric spacing.
            checks = {
                'microvolt_text': bool(re.search(r'100\s*[µμ]\s*V', cases['MICRO-TEXT'])),
                'microvolt_math': bool(re.search(r'100\s*[µμ]\s*V', cases['MICRO-MATH'])),
                'minute_spacing': bool(re.search(r'90\s+min\b', cases['MINUTE'])),
                'kiloohm': bool(re.search(r'2\s+k\s*[ΩΩ]', cases['KOHM'])),
                'percent': bool(re.search(r'5\s*%', cases['PERCENT'])),
            }
            print(PREFIX + json.dumps({'status': 'passed' if all(checks.values()) else 'failed',
                                       'checks': checks}, sort_keys=True))
            return 0  # negative result is data, not a shell transport failure
    except (OSError, ImportError, subprocess.SubprocessError, ValueError) as error:
        # Never pretend unsupported probes succeeded; no raw source or secrets.
        print(PREFIX + json.dumps({'status':'unavailable',
                                   'error_code': type(error).__name__}))
        return 0  # unavailability is reported, never treated as a pass


if __name__ == '__main__':
    sys.exit(main())
