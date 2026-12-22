"""Regression tests for ConTeXt rendering and PDF-review partial salvage."""
from __future__ import annotations

import json
from pathlib import Path

import yaml

from context_agent.improvement import improvement_guard, isolate_safe_changes
from context_agent.review_salvage import isolate_review_safe_changes
from context_agent.unit_conformance import (newly_unsafe_units,
    unverified_probe_units, purely_canonical_source_delta, pdf_page_digests)
from context_agent.quality_rules import Edit, check_edits
from context_agent.workflow import run_job
from test_improve import improve_job, ImproveSession
from test_workflow import configure_bad_word_rule


def test_098_real_unsafe_unit_rendering_is_not_promoted():
    original = r'100\m{\mu}V' + '\n' + 'Arbeitszeit: 90 min\n'
    unsafe = '100\\unit{uV}\nArbeitszeit: 90\\unit{min}\n'
    differences = improvement_guard(original, unsafe)
    assert any('uV' in issue for issue in differences)
    assert any('min' in issue for issue in differences)
    assert not improvement_guard(original, r'\m{100\unit{microvolt}}' + '\n' + r'Arbeitszeit: \m{90\unit{Minute}}' + '\n')
    corrected = isolate_safe_changes(original, original, unsafe)
    assert corrected.included_regions == 0
    assert corrected.source == original


def test_conformance_requires_current_LMTX_proof_for_new_units():
    original = '100\\m{\\mu}V\n'
    candidate = '100\\unit{microvolt}\n'
    assert unverified_probe_units(original, candidate, {})
    passing = {'microvolt_text': True, 'microvolt_math': True}
    assert unverified_probe_units(original, candidate, passing) == []
    assert unverified_probe_units(original, original, {}) == []
    assert newly_unsafe_units(original, '100\\unit{uV}\n')


def test_review_salvage_excludes_verified_bad_edit_but_keeps_independent_edits():
    original = 'BAD 20V\nDruck mit Abstand\n'
    candidate = 'GOOD 20V\nDruckohneAbstand\n'
    evidence = [{'message': 'missing whitespace',
                 'original_excerpt': 'Druck mit Abstand',
                 'updated_excerpt': 'DruckohneAbstand'}]
    partial = isolate_review_safe_changes(original, original, candidate, evidence)
    assert partial is not None
    assert (partial.included_regions, partial.excluded_regions) == (1, 1)
    assert partial.source == 'GOOD 20V\nDruck mit Abstand\n'
    assert isolate_review_safe_changes(original, original, candidate,
        [{'original_excerpt':'absent', 'updated_excerpt':'DruckohneAbstand'}]) is None
    assert isolate_review_safe_changes(original, original, candidate, []) is None
    assert isolate_review_safe_changes(original, original, candidate,
        evidence + [{'original_excerpt':'absent', 'updated_excerpt':'DruckohneAbstand'}]) is None


def test_pdf_page_cache_requires_only_canonical_changes():
    assert purely_canonical_source_delta('a=1{,}5\n', 'a=\\dn{1.5}\n')
    assert purely_canonical_source_delta(r'2\unit{kiloohm}', r'2\unit{kOhm}')
    assert not purely_canonical_source_delta('foo bar', 'foobar')
    assert not purely_canonical_source_delta('value 20V', 'value 200V')


def test_workflow_rechecks_salvage_after_review_regression(tmp_path, job_factory):
    original = '\\starttext\nBAD 20V\nDruck mit Abstand\n\\stoptext\n'
    root = improve_job(tmp_path, job_factory, source=original)
    configure_bad_word_rule(root)
    config = yaml.safe_load((root / 'job.yaml').read_text())
    config['limits']['max_agent_turns'] = 38
    (root / 'job.yaml').write_text(yaml.safe_dump(config))

    class Reviewed(ImproveSession):
        salvages = 0
        audits = 0
        def run_followup(self, prompt, previous_response_id):
            self.followups.append(prompt)
            if 'bad_word' in prompt:
                tex = (self.remote / 'main.tex').read_text()
                tex = tex.replace('BAD 20V', 'GOOD 20V')
                tex = tex.replace('Druck mit Abstand', 'DruckohneAbstand')
                (self.remote / 'main.tex').write_text(tex)
                self._write_pdf_and_log()
            return self._turn('repair', 'changed')

        def review_pages(self, prompt, previous_response_id, pages):
            if 'UNABHÄNGIGE REQUIREMENTS VALIDATION' in prompt:
                self.audits += 1
                tex = (self.remote / 'main.tex').read_text()
                if 'DruckohneAbstand' in tex:
                    return self._turn('regression', json.dumps({
                        'status':'failed', 'findings':[], 'uncertainties':[],
                        'regressions':[{'message':'lost separating whitespace',
                                        'original_excerpt':'Druck mit Abstand',
                                        'updated_excerpt':'DruckohneAbstand'}]}))
            return super().review_pages(prompt, previous_response_id, pages)

        def apply_quality_edits(self, edits, *, max_api_calls):
            self.salvages += 1
            content = (self.remote / 'main.tex').read_text()
            (self.remote / 'main.tex').write_text(check_edits(content,
                [Edit(**item) for item in edits]))
            self._write_pdf_and_log()
            return self._turn('partial', 'compilation done')

    sessions = []
    def factory(job, *_):
        session = Reviewed(job)
        sessions.append(session)
        return session

    report = run_job(root, session_factory=factory)
    assert report.status == 'success', (report.errors, report.quality_journal[-8:])
    assert sessions[0].salvages == 1
    assert sessions[0].audits >= 2
    tex = (root / 'result/main.tex').read_text()
    assert 'GOOD 20V' in tex and 'Druck mit Abstand' in tex
    assert (root / 'result/rejected/0001/main.tex').is_file()
    assert not report.content_findings
    assert any(item['event'] == 'requirements_partial_candidate_compiled'
               for item in report.quality_journal)
    events = [json.loads(line) for line in
              (root / 'result/execution-events.jsonl').read_text().splitlines()]
    assert any(event['event'] == 'requirements_partial_candidate_prepared'
               for event in events)


def test_rollback_does_not_report_rejected_content_as_current(tmp_path, job_factory):
    original = '\\starttext\nBAD 20V\n\\stoptext\n'
    root = improve_job(tmp_path, job_factory, source=original)
    configure_bad_word_rule(root)
    class Bad(ImproveSession):
        def review_pages(self, prompt, previous_response_id, pages):
            if 'UNABHÄNGIGE REQUIREMENTS VALIDATION' in prompt:
                return self._turn('regression', json.dumps({
                    'status':'failed', 'findings':[], 'uncertainties':[],
                    'regressions':[{'message':'content changed',
                                    'original_excerpt':'BAD 20V',
                                    'updated_excerpt':'GOOD 20V'}]}))
            return super().review_pages(prompt, previous_response_id, pages)
    report = run_job(root, session_factory=lambda job,*_: Bad(job))
    assert report.status == 'needs_review'
    assert not report.content_findings
    assert 'content finding(s) remain' not in '\n'.join(report.errors)
    assert 'BAD 20V' in (root / 'result/main.tex').read_text()
