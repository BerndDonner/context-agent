from __future__ import annotations

import json
import os
import shutil
import tempfile
from dataclasses import replace
from datetime import datetime, UTC
from collections.abc import Callable
from pathlib import Path

from context_agent.bundling import build_job_bundle, direct_model_files
from context_agent.checkpoint import SCHEMA, fingerprint, read_checkpoint, save_checkpoint
from context_agent.diagnostics import record_event
from context_agent.content_audit import (
    InventoryEntry, missing_prompt, output_prompt, parse_inventory,
    parse_missing, parse_output_check, source_prompt,
)
from context_agent.errors import ContextAgentError
from context_agent.job import load_job, prepare_result_directory
from context_agent.include_sync import IncludeTransaction, read_include_snapshot
from context_agent.improvement import (improvement_guard, improvement_diff,
                                       isolate_safe_changes, guarded_source_replacement)
from context_agent.rejected import preserve_rejected
from context_agent.review_salvage import isolate_review_safe_changes
from context_agent.unit_conformance import pdf_page_digests, purely_canonical_source_delta
from context_agent.models import (
    AgentTurn,
    ContentPolicy,
    InputRole,
    ArtifactState,
    CheckerFailure,
    QualityFinding,
    ResolvedJob,
    RunReport,
)
from context_agent.quality_rules import (QualityContext, findings_as_prompt, load_rules, run_checkers,
                                        check_edits, Edit)
from context_agent.quality_preflight import Preflight, llm_preflight
from context_agent.requirements import (prompt as requirements_prompt,
                                        parse_result as parse_requirements,
                                        verified_evidence, verify_regressions,
                                        RequirementsReviewSchemaError)
from context_agent.openai_backend import AgentSession, OpenAIHostedSession
from context_agent.progress import Progress
from context_agent.scan_markers import visible_scan_markers, inherited_scan_uncertainties
from context_agent.prompts import (
    load_prompt,
    render_initial_prompt,
    render_missing_artifacts_prompt,
)
from context_agent.report import append_transcript, write_report
from context_agent.runtime_evidence import reconcile_availability_warnings
from context_agent.reproduction import (
    parse_review, render_pages, repair_prompt, reproduction_scope, review_prompt,
)

SessionFactory = Callable[[ResolvedJob, Path, tuple[Path, ...], str], AgentSession]


def default_session_factory(
    job: ResolvedJob,
    bundle_path: Path,
    direct_files: tuple[Path, ...],
    system_prompt: str,
) -> AgentSession:
    return OpenAIHostedSession(job, bundle_path, direct_files, system_prompt)


def run_job(
    job_directory: Path,
    *,
    session_factory: SessionFactory = default_session_factory,
    prompt_directory: Path | None = None,
    runtime_directory: Path | None = None,
    resume: bool = False,
    preflight_factory: Preflight | None = None,
) -> RunReport:
    """Run generation and independently validated quality-rule refinements.

    The function deliberately keeps the outer workflow small. The hosted model is responsible
    for inspecting files, compiling ConTeXt, and repairing compiler failures inside its sandbox.
    """
    original_job = load_job(job_directory)
    rules = load_rules(original_job)
    # Strict preflight BEFORE deleting or replacing any prior result.
    preflight_events = original_job.root / '.context-agent' / 'preflight-events.jsonl'
    record_event(preflight_events, 'preflight_started', phase='consistency-preflight',
                 selected_rule_count=len(rules))
    try:
        consistency = (preflight_factory or llm_preflight)(original_job, rules)
    except Exception as exc:
        record_event(preflight_events, 'preflight_failed', phase='consistency-preflight',
                     exception_type=type(exc).__name__, reason_code='invalid_response_or_api_failure')
        if isinstance(exc, ContextAgentError):
            raise ContextAgentError(f'{exc} (diagnostics: {preflight_events})') from exc
        raise
    if consistency.get('status') != 'passed':
        record_event(preflight_events, 'preflight_blocked', phase='consistency-preflight',
                     reason_code='blocking_quality_or_requirements_conflict')
        problems = consistency.get('conflicts', [])
        raise ContextAgentError('Quality/requirement preflight blocked execution: ' +
                                json.dumps(problems, ensure_ascii=False))
    selected = tuple(rule.id for rule in rules)
    plan = consistency['plan']
    if consistency.get('plan_fallback_reason'):
        record_event(preflight_events, 'preflight_plan_fallback',
                     phase='consistency-preflight',
                     reason_code=consistency['plan_fallback_reason'],
                     selected_rule_count=len(selected))
    record_event(preflight_events, 'preflight_passed', phase='consistency-preflight',
                 selected_rule_count=len(selected))
    progress = Progress()
    if consistency.get('plan_fallback_reason'):
        progress('Präflight: ungültiger Modell-Plan; sichere Einzelregel-Reihenfolge verwendet')
    stored: dict | None = None
    stage = original_job.root / '.resume-work'
    if resume:
        # No migration from reports/transcripts produced before checkpoints.
        stored = read_checkpoint(original_job)
        if stage.exists():
            if not stage.is_dir():
                raise ContextAgentError('resume staging path is not a directory')
            # A previous interrupted resume can also be continued.
            staged_job = replace(original_job, result_dir=stage)
            staged = read_checkpoint(staged_job)
            stored = staged
        else:
            shutil.copytree(original_job.result_dir, stage)
        job = replace(original_job, result_dir=stage)
        progress('Resume: gespeicherten Arbeitsstand in separater Stage geöffnet')
    else:
        if stage.exists():
            raise ContextAgentError('unfinished resume work exists; complete resume or remove .resume-work explicitly')
        job = original_job
        prepare_result_directory(job.result_dir)
        progress(f'Job gestartet: {job.root.name}')
    include_transaction = IncludeTransaction.capture(job.include_dir)

    resource_root = Path(__file__).resolve().parent / "resources"
    prompt_dir = (prompt_directory or resource_root / "prompts").resolve()
    runtime_dir = (runtime_directory or resource_root / "runtime").resolve()

    report = RunReport(
        status="running",
        model=job.config.model,
        mode=job.config.mode.value,
        started_at=datetime.now(UTC),
        reasoning_effort=job.config.reasoning.effort,
        processing_mode=job.config.processing.mode,
    )
    report.consistency = {key:value for key,value in consistency.items() if key != 'usage'}
    report.quality_plan = plan
    if isinstance(consistency.get('usage'), dict):
        report.agent_turns += 1
        report.add_usage(consistency['usage'], phase='consistency-preflight')
    report_path = job.result_dir / "report.json"
    transcript_path = job.result_dir / "transcript.jsonl"
    session: AgentSession | None = None
    input_fingerprint = fingerprint(original_job)
    source_uncertainties: list[str] = list(stored.get('source_uncertainties', [])) if stored else []
    if original_job.source_path is not None:
        source_uncertainties = list(dict.fromkeys(
            source_uncertainties + inherited_scan_uncertainties(original_job.source_path)))
    phase_state = 'started'
    # Only reports tied to the last independently accepted PDF can be reused.
    accepted_page_reviews: dict[tuple[int, int], tuple[str, ...]] = {}
    requirements_salvage_attempts = 0
    unit_probe_checks: dict[str, bool] | None = None
    baseline_requirement_findings: set[str] | None = (
        set(stored['baseline_requirements']) if stored and
        stored.get('baseline_requirements') is not None else None)
    baseline_uncertainties: set[str] = (set(stored.get('baseline_uncertainties', [])) if stored else set())
    if original_job.source_path is not None:
        baseline_uncertainties.update(source_uncertainties)
    generator_response_id: str | None = None
    if stored:
        report.source_inventory = list(stored.get('source_inventory', []))
        report.review_history = list(stored.get('review_history', []))
        report.quality_journal = list((stored.get('report') or {}).get('quality_journal', []))
        report.requirements_checks = list((stored.get('report') or {}).get('requirements_checks', []))
        # A new attempt gets a new repair budget, but historical totals remain visible.
        old_report = stored.get('report') or {}
        report.quality_repairs = int(old_report.get('quality_repairs', 0))
        report.content_repairs = int(old_report.get('content_repairs', 0))
        report.visual_repairs = int(old_report.get('visual_repairs', 0))
        report.review_repairs = report.content_repairs + report.visual_repairs
        for name in ('findings', 'content_findings', 'review_findings'):
            values = old_report.get(name, [])
            setattr(report, name, [QualityFinding(**value) for value in values])
        report.content_uncertainties = list(old_report.get('content_uncertainties', []))
        report.review_uncertainties = list(old_report.get('review_uncertainties', []))
        report.quality_uncertainties = list(old_report.get('quality_uncertainties', []))

    def checkpoint(phase: str) -> None:
        nonlocal phase_state
        phase_state = phase
        save_checkpoint(job.result_dir / 'checkpoint.json', {
            'schema': SCHEMA,
            'inputs': input_fingerprint,
            'phase': phase,
            'source_inventory': report.source_inventory,
            'source_uncertainties': source_uncertainties,
            'baseline_requirements': (sorted(baseline_requirement_findings)
                                      if baseline_requirement_findings is not None else None),
            'baseline_uncertainties': sorted(baseline_uncertainties),
            'review_history': report.review_history,
            'generator_response_id': generator_response_id,  # reference only, never trusted for fresh container
            'report': report.as_dict(),
            'working_summary': ('Resume the saved ConTeXt artifacts; do not regenerate the '
                                'document unless artifacts are missing. Recheck after repairs.'),
        })

    checkpoint('resuming' if resume else 'started')

    def log_rollback(reason: str, *, reason_code: str,
                     differences: list[str] | None = None,
                     findings: list[str] | None = None,
                     worsened: dict | None = None,
                     exception_type: str | None = None) -> None:
        """Keep user-facing journal detail and privacy-safe structured telemetry.

        Called after a failure is known. Data-bearing messages stay solely in
        quality_journal; the durable events file contains counts and codes.
        """
        entry: dict = {'event': 'rollback', 'reason': reason}
        if differences is not None:
            entry['differences'] = differences
        if findings is not None:
            entry['findings'] = findings
        if worsened is not None:
            entry['worsened'] = worsened
        # Preserve the candidate before any rollback restores the accepted
        # snapshot. These files are diagnostic, never a successful result.
        try:
            rejected_dir = preserve_rejected(
                job.result_dir, reason_code=reason_code,
                accepted_tex=(job.result_dir / '.protected' / 'main.tex'
                              if (job.result_dir / '.protected' / 'main.tex').is_file()
                              else job.result_dir / '.validated' / 'main.tex'))
        except (OSError, ValueError, UnicodeError) as exc:
            rejected_dir = None
            record_event(job.result_dir / 'execution-events.jsonl',
                         'rejected_preservation_failed', phase=phase_state,
                         reason_code=reason_code, exception_type=type(exc).__name__)
        if rejected_dir:
            entry['rejected_candidate'] = rejected_dir
        report.quality_journal.append(entry)
        rejected = _artifact_state(job.result_dir)
        rejected_sha256 = (_source_digest(rejected)
                           if rejected.main_tex is not None and
                              rejected.include_snapshot is not None else None)
        record_event(job.result_dir / 'execution-events.jsonl', 'regression_rollback',
                     phase=phase_state, reason_code=reason_code,
                     source_sha256=rejected_sha256,
                     numeric_difference_count=len(differences) if differences is not None else None,
                     finding_count=len(findings) if findings is not None else None,
                     worsened_rule_count=len(worsened) if worsened is not None else None,
                     exception_type=exception_type,
                     rejected_candidate_saved=bool(rejected_dir))

    def finish(state: ArtifactState) -> RunReport:
        # Rejected-candidate defects belong to history, never to the final
        # accepted document's active findings/uncertainties.
        if job.source_path is not None and state.main_tex is not None and state.include_snapshot is not None:
            final_sha = _source_digest(state)
            if report.requirements_checks and report.requirements_checks[-1].get('source_sha256') != final_sha:
                report.content_findings = []
                report.content_uncertainties = list(source_uncertainties)
                report.quality_journal.append({
                    'event': 'rejected_requirements_not_current',
                    'final_source_sha256': final_sha,
                    'active_findings_reset': True,
                })
        if job.source_path is not None and state.main_tex is not None:
            # Diff is durable diagnostic evidence, not permission to alter content.
            (job.result_dir / 'changes.diff').write_text(
                improvement_diff(job.source_path.read_text(encoding='utf-8'),
                                 state.main_tex.read_text(encoding='utf-8')) + '\n',
                encoding='utf-8')
        outcome = _finish(report, state, report_path)
        checkpoint('finished-' + report.status)
        if resume and report.status == 'success':
            history = original_job.root / '.run-history'
            history.mkdir(exist_ok=True)
            previous = history / (datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ') + '-previous')
            os.replace(original_job.result_dir, previous)
            try:
                os.replace(job.result_dir, original_job.result_dir)
            except OSError:
                os.replace(previous, original_job.result_dir)
                raise
            # Returned paths and the durable report must refer to the installed result.
            report.artifacts = {
                name: str(original_job.result_dir / name)
                for name in report.artifacts
            }
            write_report(report, original_job.result_dir / 'report.json')
            progress(f'Resume erfolgreich; vorheriger Stand gesichert: {previous}')
        elif resume:
            progress('Resume nicht erfolgreich; result/ unverändert, Arbeitsstand unter .resume-work/')
        else:
            progress(f'Job beendet: {report.status}')
        return outcome

    try:
        with tempfile.TemporaryDirectory(prefix="context-agent-") as temporary:
            bundle_path = Path(temporary) / "context-agent-job.tar.gz"
            build_job_bundle(job, bundle_path, runtime_dir,
                             resume_result=(job.result_dir if resume else None), rules=rules)
            direct_files = direct_model_files(job)
            system_prompt = load_prompt(prompt_dir, "system.md")
            rule_instructions = '\n\n'.join(rule.llm_description() for rule in rules)
            if rule_instructions:
                system_prompt += ('\n\nAUSSCHLIESSLICH FÜR DIESEN JOB AUSGEWÄHLTE QUALITÄTSREGELN:\n'
                                  + rule_instructions)
            if job.source_path is not None:
                system_prompt += load_prompt(prompt_dir, "system-improve.md")
            registered_resources = {}
            for rule in rules:
                for resource in rule.resources:
                    if resource.target in registered_resources:
                        continue
                    registered_resources[resource.target] = resource
                    source = job.template_path.read_text(encoding='utf-8')
                    if job.source_path is not None:
                        source += job.source_path.read_text(encoding='utf-8')
                    already_defined = (f'\\def{resource.macro}' in source or
                                       any(f'\\def{resource.macro}' in file.read_text(
                                           encoding='utf-8',errors='replace')
                                           for file in job.include_dir.rglob('*.tex')))
                    if not already_defined:
                        system_prompt += (f'\n\nHilfsmakro {resource.macro} ist als technische '
                            f'Ressource {resource.target} verfügbar. Falls benötigt, '
                            f'binde es genau einmal mit \\input {resource.include} ein. '
                            'Das verbindliche Schul-Template bleibt unverändert.\n')
            initial_quality = ('\n\nAUSGEWÄHLTE QUALITÄTSREGELN UND LLM-PLAN:\n'
                               + rule_instructions + '\nBatches: '
                               + json.dumps(plan, ensure_ascii=False))
            progress('Hosted-Container wird vorbereitet')
            session = session_factory(job, bundle_path, direct_files, system_prompt)
            report.remote_container_id = session.container_id
            progress('Hosted-Container bereit')

            # Capture the sources BEFORE creation, in stateless model requests.
            # Keep rendered source pages alive for subsequent independent visual
            # comparisons, including after a repair cycle.
            scope = reproduction_scope(job) if job.config.review.reproduction else ""
            source_entries: list[InventoryEntry] = []
            source_visuals: list[tuple[str, Path]] = []
            if job.config.review.reproduction:
                if resume and report.source_inventory:
                    source_entries = [InventoryEntry(**entry) for entry in report.source_inventory]
                    source_visuals = _render_source_visuals(
                        job, Path(temporary) / 'source-pages')
                    progress(f'Quelleninventar wiederverwendet: {len(source_entries)} Einträge')
                else:
                    progress('Quelleninventar wird erstellt')
                    source_entries, source_uncertainties, source_visuals = _inventory_sources(
                        session=session, job=job, scope=scope,
                        source_directory=Path(temporary) / "source-pages",
                        report=report, transcript_path=transcript_path,
                        progress=progress,
                    )
                    report.source_inventory = [entry.as_dict() for entry in source_entries]
                    checkpoint('inventory-complete')
                    progress(f'Quelleninventar fertig: {len(source_entries)} Einträge')

            state = _artifact_state(job.result_dir) if resume else ArtifactState(None, None, None)
            if resume and not _missing_artifacts(state):
                progress('Vorhandene PDF und ConTeXt-Quellen übernommen; keine Neugenerierung')
                # New container has no generation conversation. It will be bootstrapped
                # only if a targeted repair is required.
            else:
                if not _may_turn(report, job):
                    raise ContextAgentError('Quelleninventar verbrauchte alle Agentenrunden')
                initial_prompt = render_initial_prompt(job, prompt_dir) + initial_quality
                if job.config.review.reproduction:
                    initial_prompt += ("\n\nVORAB ERSTELLTES QUELLENINVENTAR:\n" +
                                       json.dumps(report.source_inventory, ensure_ascii=False) +
                                       "\nUnsichere Originalstellen NICHT als sicher ausgeben:\n" +
                                       json.dumps(source_uncertainties, ensure_ascii=False))
                    initial_prompt += _uncertainty_generation_instruction()
                progress('Ausgangsfassung wird kompiliert' if job.source_path is not None
                         else 'Dokumenterzeugung gestartet')
                turn = _call_turn(
                    session=session, prompt=initial_prompt,
                    previous_response_id=None, phase='initial',
                    report=report, transcript_path=transcript_path,
                )
                generator_response_id = turn.response_id
                state = _sync_state(session, job.result_dir)
                checkpoint('generated')
                progress(f'Dokumentartefakte synchronisiert: {len(_missing_artifacts(state))} fehlen')

            def repair(text: str, phase: str) -> ArtifactState:
                nonlocal generator_response_id
                if generator_response_id is None:
                    # The previous model response and old container are deliberately
                    # NOT resumed. Bootstrap the fresh container using bundled artifacts.
                    bootstrap = render_resume_prompt(job, prompt_dir,
                                                     source_uncertainties=source_uncertainties)
                    prompt = bootstrap + '\n\nAKTUELLER REPARATURAUFTRAG:\n' + text
                else:
                    prompt = text
                if job.config.review.reproduction:
                    prompt += _uncertainty_generation_instruction()
                progress(f'Reparatur gestartet: {phase}')
                result = _call_turn(session=session, prompt=prompt,
                                    previous_response_id=generator_response_id,
                                    phase=phase, report=report,
                                    transcript_path=transcript_path)
                generator_response_id = result.response_id
                updated = _sync_state(session, job.result_dir)
                checkpoint('repair-complete')
                progress(f'Reparatur beendet: {phase}')
                return updated

            while _missing_artifacts(state) and _may_turn(report, job):
                prompt = render_missing_artifacts_prompt(_missing_artifacts(state), prompt_dir)
                state = repair(prompt, 'repair-artifacts')

            missing = _missing_artifacts(state)
            if missing:
                report.errors.append("Missing or invalid result artifacts: " + ", ".join(missing))
                report.status = "failed"
                return finish(state)

            # In improve mode the compile-only baseline is recoverable even when it
            # contains pre-existing requirements problems or scan uncertainties.
            baseline_snapshot = job.result_dir / '.baseline'
            original_tex = (job.source_path.read_text(encoding='utf-8')
                            if job.source_path is not None else None)
            if original_tex is not None:
                assert state.main_tex is not None
                if resume and not (baseline_snapshot / 'validation.json').is_file():
                    raise ContextAgentError('improve resume requires its original compiled baseline snapshot')
                if not resume and state.main_tex.read_text(encoding='utf-8') != original_tex:
                    report.errors.append('Improve initial compile changed the source before baseline review')
                    report.status = 'failed'
                    return finish(state)
                if not resume or not (baseline_snapshot / 'validation.json').is_file():
                    _save_validated(job.result_dir, baseline_snapshot, report)
                report.quality_journal.append({'event': 'baseline_compiled',
                                               'source_sha256': _source_digest(state)})
            # One real ConTeXt probe in the same Hosted LMTX environment.
            # If a particular spelling is unverified, preserve the previous
            # accepted rendering rather than inferring support from compilation.
            if original_tex is not None and 'number_with_unit' in selected and hasattr(session, 'run_unit_probe'):
                try:
                    if not _may_turn(report, job):
                        raise ContextAgentError('no budget for unit rendering probe')
                    probe, turn = session.run_unit_probe(
                        max_api_calls=job.config.limits.max_agent_turns-report.agent_turns)
                    report.agent_turns += turn.api_calls
                    report.response_ids.extend(turn.raw.get('response_ids', [turn.response_id]))
                    report.add_usage(turn.usage, phase='quality-unit-conformance', raw=turn.raw)
                    append_transcript(transcript_path, turn_number=report.agent_turns,
                                      phase='quality-unit-conformance', turn=turn)
                    if probe.get('status') == 'passed' and isinstance(probe.get('checks'), dict):
                        unit_probe_checks = {key: value is True for key, value in
                                             probe['checks'].items()}
                    else:
                        unit_probe_checks = {}
                    report.quality_journal.append({
                        'event': 'unit_render_probe',
                        'status': probe.get('status', 'unavailable'),
                        'checks': unit_probe_checks,
                    })
                except Exception as exc:
                    unit_probe_checks = {}
                    record_event(job.result_dir / 'execution-events.jsonl',
                                 'unit_probe_unavailable', phase='unit-conformance',
                                 exception_type=type(exc).__name__)
                    report.quality_journal.append({
                        'event': 'unit_render_probe', 'status': 'unavailable'})

            def source_guard(source: str) -> list[str]:
                assert original_tex is not None
                results = improvement_guard(original_tex, source,
                    approved_resolutions=[x.model_dump() for x in
                                          job.config.review.reference_resolutions])
                if unit_probe_checks is not None:
                    # Only NEW uses require proof; unchanged older source is not
                    # altered merely because a unit probe is unavailable.
                    from context_agent.unit_conformance import unverified_probe_units
                    results.extend(unverified_probe_units(original_tex, source,
                                                           unit_probe_checks))
                return results

            quality_repairs = 0
            content_repairs = 0
            visual_repairs = 0
            # A failed/no-op attempt belongs to this source revision AND this rule group.
            # A no-op in one group must never block another selected group.
            quality_seen: set[tuple[str, tuple[str, ...]]] = set()
            # An uncertain original is a protected comparison state, NOT an
            # independently requirements-validated document.
            last_validated = job.result_dir / ('.protected' if original_tex is not None
                                               else '.validated')
            was_quality_repair = False
            pending_quality_batch: list[str] = []
            baseline_quality_counts: dict[str,int] = {}
            while True:
                if _missing_artifacts(state):
                    report.errors.append('Required artifacts were lost after repair')
                    report.status = 'failed'
                    break
                report.review_findings = []
                report.review_uncertainties = []
                report.quality_uncertainties = []
                report.content_findings = []
                report.content_uncertainties = list(source_uncertainties) if original_tex is not None else []
                if original_tex is not None:
                    assert state.main_tex is not None
                    guard = source_guard(state.main_tex.read_text(encoding='utf-8'))
                    if guard:
                        # Keep the complete rejected generator candidate as evidence.
                        # Independently usable lines may still be retained, but are
                        # NOT promoted until the normal compile, requirements and
                        # quality gates have checked the reduced candidate.
                        log_rollback('protected numeric content changed',
                                     reason_code='numeric_or_unit_inventory_changed',
                                     differences=guard)
                        accepted_snapshot = (last_validated if last_validated.joinpath(
                            'validation.json').is_file() else baseline_snapshot)
                        partial = None
                        if (was_quality_repair and session is not None and
                                hasattr(session, 'apply_quality_edits') and
                                accepted_snapshot.joinpath('main.tex').is_file() and
                                accepted_snapshot.joinpath('include-snapshot.tar.gz').is_file() and
                                state.include_snapshot is not None and _may_turn(report, job)):
                            # Never silently incorporate changes to include resources.
                            # Splitting is supported only for standalone main.tex edits.
                            if (read_include_snapshot(state.include_snapshot) ==
                                    read_include_snapshot(accepted_snapshot /
                                                          'include-snapshot.tar.gz')):
                                partial = isolate_safe_changes(
                                    original_tex,
                                    (accepted_snapshot / 'main.tex').read_text(encoding='utf-8'),
                                    state.main_tex.read_text(encoding='utf-8'),
                                    approved_resolutions=[item.model_dump() for item in
                                        job.config.review.reference_resolutions],
                                    validate_source=source_guard)
                        if (partial is not None and partial.included_regions > 0 and
                                partial.excluded_regions > 0):
                            candidate_text = state.main_tex.read_text(encoding='utf-8')
                            record_event(job.result_dir / 'execution-events.jsonl',
                                         'quality_partial_candidate_prepared',
                                         phase='quality-refinement',
                                         accepted_region_count=partial.included_regions,
                                         rejected_region_count=partial.excluded_regions)
                            try:
                                turn = session.apply_quality_edits(
                                    guarded_source_replacement(candidate_text, partial.source),
                                    max_api_calls=job.config.limits.max_agent_turns-report.agent_turns)
                                report.agent_turns += turn.api_calls
                                report.response_ids.extend(turn.raw.get('response_ids',
                                                                      [turn.response_id]))
                                report.add_usage(turn.usage, phase='quality-partial-salvage',
                                                 raw=turn.raw)
                                append_transcript(transcript_path, turn_number=report.agent_turns,
                                                  phase='quality-partial-salvage', turn=turn)
                                state = _sync_state(session, job.result_dir)
                                if (_missing_artifacts(state) or
                                        state.main_tex.read_text(encoding='utf-8') != partial.source or
                                        source_guard(partial.source)):
                                    raise ContextAgentError('partial candidate failed source/compile validation')
                            except Exception as exc:
                                record_event(job.result_dir / 'execution-events.jsonl',
                                             'quality_partial_candidate_failed',
                                             phase='quality-refinement',
                                             exception_type=type(exc).__name__)
                                _restore_validated(job.result_dir, accepted_snapshot)
                                state = _artifact_state(job.result_dir)
                                report.status = 'needs_review'
                                break
                            report.quality_journal.append({
                                'event': 'quality_partial_candidate_compiled',
                                'included_regions': partial.included_regions,
                                'excluded_regions': partial.excluded_regions,
                                'validation': 'pending_independent_requirements_and_quality',
                            })
                            checkpoint('quality-partial-candidate-unvalidated')
                            continue
                        _restore_validated(job.result_dir, accepted_snapshot)
                        state = _artifact_state(job.result_dir)
                        report.status = 'needs_review'
                        break
                # Requirements are always reviewed BEFORE quality and after every
                # refinement. Non-reproduction jobs use an independent audit too.
                if not job.config.review.reproduction and not (
                    original_tex is not None and
                    state.main_tex.read_text(encoding='utf-8') == original_tex):
                    if not _may_turn(report, job):
                        report.review_uncertainties.append('Budget exhausted before requirements validation')
                        report.status = 'needs_review'
                        break
                    with tempfile.TemporaryDirectory(prefix='context-agent-requirements-') as td:
                        try:
                            pages = render_pages(state.main_pdf, Path(td),
                                max_pages=job.config.review.max_pages)
                        except Exception as exc:
                            raise ContextAgentError(f'Unable to render generated PDF for requirements audit: {exc}') from exc
                        all_findings = []
                        all_uncertainties = []
                        new_regressions: list[QualityFinding] = []
                        regression_evidence: list[dict[str, str]] = []
                        current_page_digests = pdf_page_digests(state.main_pdf)
                        candidate_passed_batches: dict[tuple[int, int], tuple[str, ...]] = {}
                        assert state.main_pdf is not None and state.context_log is not None
                        assert state.include_snapshot is not None
                        evidence = verified_evidence(
                            job, main_pdf=state.main_pdf, context_log=state.context_log,
                            include_snapshot=state.include_snapshot,
                            initial_fingerprints=input_fingerprint,
                        )
                        invalid_review = False
                        for offset in range(0, len(pages), job.config.review.pages_per_batch):
                            batch = pages[offset:offset + job.config.review.pages_per_batch]
                            key = (offset + 1, offset + len(batch))
                            fingerprints = current_page_digests[offset:offset+len(batch)]
                            # A raster match alone cannot rule out invisible
                            # TeX changes. Only reuse for an independently
                            # reviewed earlier page AND a provably canonical
                            # source-only transformation.
                            accepted_tex_for_cache = last_validated / 'main.tex'
                            canonical_delta = (accepted_tex_for_cache.is_file() and
                                purely_canonical_source_delta(
                                    accepted_tex_for_cache.read_text(encoding='utf-8'),
                                    state.main_tex.read_text(encoding='utf-8')))
                            if (original_tex is not None and canonical_delta and
                                    accepted_page_reviews.get(key) == fingerprints):
                                report.review_history.append({
                                    'phase': 'requirements-batch', 'batch': list(key),
                                    'status': 'reused_verified_unchanged_pages',
                                    'finding_count': 0, 'regression_count': 0,
                                    'uncertainty_count': 0,
                                })
                                record_event(job.result_dir / 'execution-events.jsonl',
                                             'requirements_batch_reused',
                                             phase='review-requirements',
                                             batch_start_page=key[0], batch_end_page=key[1])
                                candidate_passed_batches[key] = fingerprints
                                continue
                            prompt = requirements_prompt(job, state.main_tex, pages=len(pages),
                                                         evidence=evidence,
                                                         batch_start=offset+1,
                                                         batch_end=offset+len(batch))
                            result = _review_requirements_with_retry(
                                session=session, prompt=prompt, pages=batch,
                                report=report, job=job, transcript_path=transcript_path,
                                start_page=offset+1, end_page=offset+len(batch),
                                events_path=job.result_dir / 'execution-events.jsonl')
                            if result is None:
                                invalid_review = True
                                all_uncertainties.append(
                                    f'Independent requirements review unusable for pages '
                                    f'{offset+1}-{offset+len(batch)}; no regression or approval '
                                    'can be inferred from the malformed response.')
                                break
                            report.review_history.append({
                                'phase': 'requirements-batch',
                                'batch': [offset + 1, offset + len(batch)],
                                'status': result.status,
                                'finding_count': len(result.findings),
                                'regression_count': len(result.regressions),
                                'uncertainty_count': len(result.uncertainties),
                            })
                            if original_tex is not None:
                                regressions, unverified = verify_regressions(
                                    result, original_tex, state.main_tex.read_text(encoding='utf-8'))
                                new_regressions.extend(regressions)
                                all_uncertainties.extend(unverified)
                                # Only exact, independently attributable excerpts
                                # may select edits for rejection. Never trust an
                                # unanchored LLM location.
                                for entry in result.regressions:
                                    single = type(result)(result.status, (), (), (entry,))
                                    verified, _ = verify_regressions(
                                        single, original_tex,
                                        state.main_tex.read_text(encoding='utf-8'))
                                    if verified:
                                        regression_evidence.append(entry)
                                if result.findings and not result.regressions:
                                    all_uncertainties.append(
                                        'Improve-Audit meldet einen Mangel ohne belegte neue '
                                        'Quelländerung: ' + '; '.join(
                                        f.message for f in result.findings))
                                # For improve, unchanged pre-existing problems are
                                # *not* regressions and do not block quality fixes.
                            else:
                                all_findings.extend(result.findings)
                            all_uncertainties.extend(result.uncertainties)
                            if result.status == 'uncertain' and not result.uncertainties:
                                all_uncertainties.append('Requirements not verifiable with available evidence')
                            if result.status == 'passed' and not result.findings and not result.regressions and not result.uncertainties:
                                candidate_passed_batches[key] = fingerprints
                        report.content_findings = list(new_regressions if original_tex is not None
                                                       else all_findings)
                        report.content_uncertainties = list(all_uncertainties)
                        if original_tex is not None:
                            report.content_uncertainties = list(dict.fromkeys(
                                report.content_uncertainties + source_uncertainties))
                    if invalid_review:
                        # Retain the unvalidated candidate for inspection, but
                        # never promote it to an accepted/validated snapshot.
                        report.content_findings = []
                        report.content_uncertainties = list(dict.fromkeys(
                            all_uncertainties + source_uncertainties))
                        report.requirements_checks.append({
                            'phase': 'requirements', 'source_sha256': _source_digest(state),
                            'status': 'uncertain', 'findings': [],
                            'uncertainties': list(report.content_uncertainties),
                        })
                        log_rollback('independent requirements review returned no usable '
                                     'schema-valid result after retry',
                                     reason_code='requirements_review_invalid_schema',
                                     exception_type='RequirementsReviewSchemaError')
                        safe_snapshot = (last_validated if last_validated.joinpath(
                            'validation.json').is_file() else
                            baseline_snapshot if original_tex is not None and
                            baseline_snapshot.joinpath('validation.json').is_file() else None)
                        if safe_snapshot is not None:
                            _restore_validated(job.result_dir, safe_snapshot)
                            state = _artifact_state(job.result_dir)
                        report.status = 'needs_review'
                        checkpoint('requirements-review-incomplete')
                        break
                    report.requirements_checks.append({
                        'phase': 'requirements',
                        'source_sha256': _source_digest(state),
                        'status': ('failed' if report.content_findings else
                                   'uncertain' if report.content_uncertainties else 'passed'),
                        'findings': [f.as_dict() for f in report.content_findings],
                        'uncertainties': list(report.content_uncertainties),
                    })
                    checkpoint('requirements-reviewed')
                    if original_tex is not None:
                        # An independently verified regression may invalidate only
                        # part of a candidate. Keep the full original as evidence,
                        # and submit a smaller candidate to ALL gates again.
                        if report.content_findings:
                            candidate_text = state.main_tex.read_text(encoding='utf-8')
                            log_rollback('verified new requirements regression',
                                         reason_code='requirements_regression',
                                         findings=[f.message for f in report.content_findings])
                            can_salvage = (was_quality_repair and
                                requirements_salvage_attempts < 2 and
                                hasattr(session, 'apply_quality_edits') and
                                last_validated.joinpath('main.tex').is_file() and
                                _may_turn(report, job) and
                                read_include_snapshot(state.include_snapshot) ==
                                read_include_snapshot(last_validated / 'include-snapshot.tar.gz'))
                            partial = (isolate_review_safe_changes(
                                original_tex,
                                (last_validated / 'main.tex').read_text(encoding='utf-8'),
                                candidate_text, regression_evidence,
                                approved_resolutions=[x.model_dump() for x in
                                                      job.config.review.reference_resolutions])
                                if can_salvage else None)
                            if partial is not None and partial.included_regions > 0:
                                requirements_salvage_attempts += 1
                                record_event(job.result_dir / 'execution-events.jsonl',
                                             'requirements_partial_candidate_prepared',
                                             phase='review-requirements',
                                             retained_region_count=partial.included_regions,
                                             removed_region_count=partial.excluded_regions)
                                try:
                                    turn = session.apply_quality_edits(
                                        guarded_source_replacement(candidate_text, partial.source),
                                        max_api_calls=job.config.limits.max_agent_turns - report.agent_turns)
                                    report.agent_turns += turn.api_calls
                                    report.response_ids.extend(turn.raw.get('response_ids', [turn.response_id]))
                                    report.add_usage(turn.usage, phase='requirements-partial-salvage', raw=turn.raw)
                                    append_transcript(transcript_path, turn_number=report.agent_turns,
                                                      phase='requirements-partial-salvage', turn=turn)
                                    state = _sync_state(session, job.result_dir)
                                    if (_missing_artifacts(state) or
                                            state.main_tex.read_text(encoding='utf-8') != partial.source or
                                            source_guard(partial.source)):
                                        raise ContextAgentError('requirements salvage source or compile failed')
                                    report.quality_journal.append({
                                        'event': 'requirements_partial_candidate_compiled',
                                        'included_regions': partial.included_regions,
                                        'excluded_regions': partial.excluded_regions,
                                        'validation': 'pending_independent_requirements_and_quality',
                                    })
                                    checkpoint('requirements-partial-candidate-unvalidated')
                                    continue
                                except Exception as exc:
                                    record_event(job.result_dir / 'execution-events.jsonl',
                                                 'requirements_partial_candidate_failed',
                                                 phase='review-requirements',
                                                 exception_type=type(exc).__name__)
                            _restore_validated(job.result_dir, last_validated)
                            state = _artifact_state(job.result_dir)
                            report.content_findings = []
                            report.content_uncertainties = list(source_uncertainties)
                            report.status = 'needs_review'
                            break
                        # Cache ONLY after the complete candidate passes every
                        # independent requirements batch. Never cache a rejected
                        # candidate's successful fragments.
                        accepted_page_reviews = candidate_passed_batches
                        report.quality_journal.append({'event':'improve_requirements_delta',
                            'new_regressions': [],
                            'uncertainties': list(report.content_uncertainties),
                            'source_sha256': _source_digest(state)})
                    if report.content_findings and original_tex is None:
                        if was_quality_repair:
                            log_rollback('original requirements regressed',
                                         reason_code='requirements_regression')
                            _restore_validated(job.result_dir, last_validated)
                            state = _artifact_state(job.result_dir)
                            report.status = 'needs_review'
                            break
                        if content_repairs >= job.config.review.max_content_repairs or not _may_turn(report, job):
                            report.status = 'failed'
                            break
                        content_repairs += 1
                        report.content_repairs += 1
                        report.review_repairs += 1
                        state = repair(findings_as_prompt(report.content_findings),
                                       f'repair-requirements-{content_repairs}')
                        continue
                    if report.content_uncertainties and was_quality_repair and original_tex is None:
                        log_rollback('requirements verification uncertain',
                                     reason_code='requirements_uncertain')
                        _restore_validated(job.result_dir, last_validated)
                        state = _artifact_state(job.result_dir)
                        report.status = 'needs_review'
                        break
                    # Uncertainty is not a verified baseline for refinement, but
                    # must not suppress read-only checks of the selected rules.
                    if report.content_uncertainties and not rules and original_tex is None:
                        report.status = 'needs_review'
                        break
                elif job.config.review.reproduction:
                    report.content_uncertainties = list(source_uncertainties)
                    progress('Unabhängige Inhaltsprüfung gestartet')

                    assert state.main_pdf is not None
                    with tempfile.TemporaryDirectory(prefix="context-agent-content-") as temporary:
                        output_pages = render_pages(state.main_pdf, Path(temporary),
                                                    max_pages=job.config.review.max_pages)
                        content_findings: list[QualityFinding] = []
                        present: set[str] = set()
                        mismatched_ids: set[str] = set()
                        for offset in range(0, len(output_pages), job.config.review.pages_per_batch):
                            _require_review_turn(report, job)
                            batch = output_pages[offset:offset + job.config.review.pages_per_batch]
                            prompt = output_prompt(source_entries, scope=scope,
                                                   start=offset + 1, end=offset + len(batch),
                                                   total=len(output_pages))
                            progress(f'Inhalt: Ausgabeseiten {offset + 1}-{offset + len(batch)} '
                                     f'von {len(output_pages)}')
                            checked = _call_review(
                                session=session, prompt=prompt, previous_response_id=None,
                                pages=batch, report=report, transcript_path=transcript_path,
                                phase="review-content",
                            )
                            result = parse_output_check(checked.output_text, entries=source_entries,
                                                        start=offset + 1, end=offset + len(batch))
                            present.update(result.present)
                            content_findings.extend(result.findings)
                            mismatched_ids.update(result.affected)
                            report.content_uncertainties.extend(result.uncertainties)
                        pending = [entry for entry in source_entries
                                   if entry.id not in present and entry.id not in mismatched_ids]
                        if pending:
                            _require_review_turn(report, job)
                            missing_review = _call_review(
                                session=session,
                                prompt=missing_prompt(pending, scope=scope),
                                previous_response_id=None,
                                pages=output_pages,  # ALL pages, not earlier model memory
                                phase="review-content-missing",
                                report=report, transcript_path=transcript_path,
                            )
                            missing_findings, uncertainties = parse_missing(
                                missing_review.output_text, pending)
                            content_findings.extend(missing_findings)
                            report.content_uncertainties.extend(uncertainties)
                        if not source_entries:
                            report.content_uncertainties.append(
                                'Kein überprüfbares Quelleninventar erstellt; Vollständigkeit nicht bestätigt.')
                    report.content_findings = content_findings
                    report.review_history.append({
                        "phase": "content", "findings": [f.as_dict() for f in content_findings],
                        "uncertainties": list(report.content_uncertainties),
                    })
                    checkpoint('content-reviewed')
                    if content_findings:
                        progress(f'Inhaltsprüfung: {len(content_findings)} Fehler')
                        if content_repairs >= job.config.review.max_content_repairs or not _may_turn(report, job):
                            break
                        content_repairs += 1
                        report.content_repairs += 1
                        report.review_repairs += 1
                        state = repair(repair_prompt(content_findings, scope=scope),
                                       f'repair-content-{content_repairs}')
                        if _missing_artifacts(state):
                            report.errors.append("A content repair destroyed required artifacts.")
                            break
                        continue
                    progress('Unabhängige Sichtprüfung gestartet')
                    review_findings: list[QualityFinding] = []
                    with tempfile.TemporaryDirectory(prefix="context-agent-review-") as temporary:
                        assert state.main_pdf is not None
                        pages = render_pages(state.main_pdf, Path(temporary),
                                             max_pages=job.config.review.max_pages)
                        batch_size = job.config.review.pages_per_batch
                        for offset in range(0, len(pages), batch_size):
                            _require_review_turn(report, job)
                            batch = pages[offset:offset + batch_size]
                            prompt = review_prompt(len(pages), offset + 1, offset + len(batch),
                                                   last=(offset + len(batch) == len(pages)),
                                                   scope=scope,
                                                   source_labels=[name for name, _ in source_visuals],
                                                   inventory=report.source_inventory)
                            # Originals first, then this output batch. Every visual
                            # reviewer sees the originals but no generator transcript.
                            visual_pages = tuple(path for _, path in source_visuals) + batch
                            progress(f'Sichtprüfung: Ausgabeseiten {offset + 1}-{offset + len(batch)} '
                                     f'von {len(pages)}')
                            checked = _call_review(session=session, prompt=prompt,
                                                   previous_response_id=None,
                                                   pages=visual_pages, report=report,
                                                   transcript_path=transcript_path,
                                                   phase="review-reproduction")
                            review = parse_review(checked.output_text,
                                                  start_page=offset + 1,
                                                  end_page=offset + len(batch))
                            review_findings.extend(review.findings)
                            report.review_uncertainties.extend(review.uncertainties)
                    report.review_findings = review_findings
                    report.review_history.append({
                        "phase": "visual", "findings": [f.as_dict() for f in review_findings],
                        "uncertainties": list(report.review_uncertainties),
                    })
                    checkpoint('visual-reviewed')
                    if review_findings:
                        progress(f'Sichtprüfung: {len(review_findings)} Fehler')
                        if visual_repairs >= job.config.review.max_visual_repairs or not _may_turn(report, job):
                            break
                        visual_repairs += 1
                        report.visual_repairs += 1
                        report.review_repairs += 1
                        state = repair(repair_prompt(review_findings, scope=scope),
                                       f'repair-reproduction-{visual_repairs}')
                        if _missing_artifacts(state):
                            report.errors.append("A reproduction repair destroyed required artifacts.")
                            break
                        continue
                # A successful requirements check is the only accepted rollback baseline.
                requirements_uncertain = bool(report.review_uncertainties or
                                              report.content_uncertainties)
                # Only a verified requirements pass can become a rollback baseline.
                # With uncertainty, selected rule checks remain read-only.
                if (not requirements_uncertain or original_tex is not None) and not was_quality_repair:
                    _save_validated(job.result_dir, last_validated, report)
                # Use one checker pass on the SAME main.tex/include snapshot.
                if rules:
                    assert state.main_tex is not None and state.include_snapshot is not None
                    remote_files = read_include_snapshot(state.include_snapshot)
                    include_transaction.changes(remote_files)
                    with tempfile.TemporaryDirectory(prefix='context-agent-quality-includes-') as stage:
                        include_stage = Path(stage) / 'include'
                        for relative, data in remote_files.items():
                            dst = include_stage / relative
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            dst.write_bytes(data)
                        runtime_dollar_checked = False
                        def remote_lint(name: str) -> list[QualityFinding]:
                            nonlocal runtime_dollar_checked
                            if name != 'dollar_math':
                                raise ContextAgentError(f'unknown dynamic lint: {name}')
                            if not _may_turn(report, job):
                                raise ContextAgentError('Not enough turns for dynamic ConTeXt lint')
                            payload, turn = session.run_dollar_lint(
                                max_api_calls=job.config.limits.max_agent_turns - report.agent_turns)
                            report.agent_turns += turn.api_calls
                            report.response_ids.extend(turn.raw.get('response_ids', [turn.response_id]))
                            report.add_usage(turn.usage, phase='quality-dollar-lint', raw=turn.raw)
                            append_transcript(transcript_path, turn_number=report.agent_turns,
                                              phase='quality-dollar-lint', turn=turn)
                            runtime_dollar_checked = True
                            return [QualityFinding(**dict(item, rule_id='dollar_math'))
                                    for item in payload['findings']]
                        context = QualityContext(job, state.main_tex, state.main_pdf, state.context_log,
                                                 include_stage, remote_lint)
                        findings, failures = run_checkers(rules, context)
                        if failures:
                            report.checker_failures.extend(failures)
                            report.status = 'failed'
                            report.errors.append('Selected quality checker failed')
                            break
                        if job.config.review.reproduction:
                            findings.extend(visible_scan_markers(state.main_tex))
                        # The LLM performs one targeted semantic checker pass to cover
                        # problems a conservative regex checker cannot prove or find.
                        if _may_turn(report, job):
                            review = _call_review_text(session=session,
                                prompt=_quality_semantic_prompt(rules, state.main_tex, findings),
                                previous_response_id=None, report=report,
                                transcript_path=transcript_path, phase='quality-semantic-check')
                            semantic, dismissed, semantic_uncertainties = _quality_semantic_findings(
                                review.output_text, selected, len(findings),
                                state.main_tex.read_text(encoding='utf-8'),
                                dollar_lint_executed=runtime_dollar_checked)
                            findings = [finding for index, finding in enumerate(findings)
                                if index not in dismissed or finding.certainty == 'confirmed']
                            findings.extend(semantic)
                            report.quality_uncertainties = semantic_uncertainties
                            if semantic_uncertainties:
                                report.quality_journal.append({
                                    'event': 'semantic_uncertainties_recorded',
                                    'source_sha256': _source_digest(state),
                                    'uncertainties': semantic_uncertainties,
                                })
                        else:
                            report.review_uncertainties.append('No budget for semantic quality audit')
                        findings, superseded = reconcile_availability_warnings(
                            findings, pdf_compiled=state.valid_pdf,
                            dollar_lint_ok=runtime_dollar_checked, includes=include_stage,
                            references_available=bool(job.references) and
                            all(path.is_file() for path in job.references))
                        report.findings = _deduplicate(findings)
                        if superseded:
                            report.quality_journal.append({
                                'event': 'runtime_warnings_superseded',
                                'reason_codes': superseded,
                                'source_sha256': _source_digest(state),
                            })
                            record_event(job.result_dir / 'execution-events.jsonl',
                                         'runtime_warnings_superseded', phase='quality-validation',
                                         runtime_resolution_count=len(superseded))
                        report.consistency['runtime_evidence'] = {
                            'pdf_compiled': state.valid_pdf,
                            'dollar_lint_executed': runtime_dollar_checked,
                            'include_resources_present': all((include_stage / name).is_file()
                                for name in ('mymacros.mp', 'plotmod.lua')),
                            'reference_files_present': bool(job.references) and
                                all(path.is_file() for path in job.references),
                        }
                        report.quality_journal.append({
                            'event': 'checks_completed',
                            'rules': list(selected),
                            'source_sha256': _source_digest(state),
                            'findings': [finding.as_dict() for finding in report.findings],
                        })
                        current_counts = _quality_counts(report.findings)
                        if was_quality_repair:
                            worsened = {rule: (baseline_quality_counts.get(rule,0), count)
                                for rule, count in current_counts.items()
                                if rule not in pending_quality_batch and
                                   count > baseline_quality_counts.get(rule,0)}
                            if worsened:
                                log_rollback('another selected rule regressed',
                                             reason_code='quality_rule_regression',
                                             worsened=worsened)
                                _restore_validated(job.result_dir, last_validated)
                                state = _artifact_state(job.result_dir)
                                report.status = 'needs_review'
                                break
                            report.quality_journal.append({'event':'regression_gate_passed',
                                                   'source_sha256':_source_digest(state)})
                            record_event(job.result_dir / 'execution-events.jsonl',
                                         'regression_gate_passed', phase='quality-validation',
                                         source_sha256=_source_digest(state))
                            was_quality_repair = False
                            pending_quality_batch = []
                            _save_validated(job.result_dir, last_validated, report)
                        if requirements_uncertain and original_tex is None:
                            report.quality_journal.append({
                                'event': 'read_only_quality_audit',
                                'reason': 'original requirements not fully verified',
                                'source_sha256': _source_digest(state),
                            })
                            report.status = 'needs_review'
                            break
                        if report.review_uncertainties and original_tex is None:
                            report.status = 'needs_review'
                            break
                        # Each plan group is considered separately. An already clean
                        # group (e.g. dynamic dollar_math reports zero violations)
                        # requires NO model repair and consumes no repair budget.
                        digest = _source_digest(state)
                        for batch in plan:
                            if not any(f.rule_id in batch for f in report.findings):
                                report.quality_journal.append({
                                    'event': 'quality_group_satisfied',
                                    'source_sha256': digest, 'batch': list(batch),
                                })
                        pending_batch = next((list(batch) for batch in plan
                            if any(f.rule_id in batch for f in report.findings)
                            and (digest, tuple(batch)) not in quality_seen), None)
                        if report.findings and pending_batch is None:
                            report.status = 'needs_review'
                            report.quality_journal.append({
                                'event': 'quality_groups_exhausted',
                                'source_sha256': digest,
                                'unresolved_rules': sorted({f.rule_id for f in report.findings}),
                            })
                            break
                        if pending_batch is not None:
                            if (quality_repairs >= job.config.limits.max_quality_repairs
                                    or not _may_turn(report, job)):
                                report.status = 'needs_review'
                                break
                            quality_seen.add((digest, tuple(pending_batch)))
                            batch_findings = [f for f in report.findings if f.rule_id in pending_batch]
                            baseline_quality_counts = current_counts
                            pending_quality_batch = pending_batch
                            edits: list[Edit] = []
                            for rule in rules:
                                if rule.id in pending_batch and rule.propose_edits:
                                    edits.extend(rule.propose_edits(context, batch_findings))
                            if edits:
                                try:
                                    check_edits(state.main_tex.read_text(encoding='utf-8'), edits)
                                except ValueError as exc:
                                    report.quality_journal.append({'event':'edit_conflict','reason':str(exc)})
                                    edits = []
                            quality_repairs += 1
                            report.quality_repairs += 1
                            report.quality_journal.append({'event':'attempt',
                                 'source_sha256':digest, 'batch':pending_batch,
                                 'findings':[f.as_dict() for f in batch_findings],
                                 'edits':[e.as_dict() for e in edits]})
                            if edits and hasattr(session, 'apply_quality_edits'):
                                progress(f'{len(edits)} atomare Autofixes: {pending_batch}')
                                try:
                                    turn = session.apply_quality_edits(
                                        [e.as_dict() for e in edits],
                                        max_api_calls=job.config.limits.max_agent_turns-report.agent_turns)
                                    report.agent_turns += turn.api_calls
                                    report.response_ids.extend(turn.raw.get('response_ids', [turn.response_id]))
                                    report.add_usage(turn.usage, phase='quality-autofix', raw=turn.raw)
                                    append_transcript(transcript_path, turn_number=report.agent_turns,
                                                      phase='quality-autofix', turn=turn)
                                    state = _sync_state(session, job.result_dir)
                                except Exception as exc:
                                    log_rollback(str(exc), reason_code='remote_autofix_failed',
                                                 exception_type=type(exc).__name__)
                                    _restore_validated(job.result_dir, last_validated)
                                    state = _artifact_state(job.result_dir)
                                    report.status = 'needs_review'
                                    break
                            else:
                                prompt = findings_as_prompt(batch_findings, rules)
                                prompt += '\nVom LLM geplanter Batch: ' + ', '.join(pending_batch)
                                state = repair(prompt, f'refine-{quality_repairs}')
                            if _missing_artifacts(state):
                                log_rollback('repair did not compile or lost artifacts',
                                             reason_code='artifacts_missing')
                                _restore_validated(job.result_dir, last_validated)
                                state = _artifact_state(job.result_dir)
                                report.status = 'needs_review'
                                break
                            if _source_digest(state) == digest:
                                # A no-op is local to the attempted group. Keep its
                                # unresolved findings but try other plan groups. A
                                # revisited (source digest, group) is never retried.
                                log_rollback('quality repair made no effective source/include change',
                                             reason_code='no_effective_change')
                                report.quality_journal.append({
                                    'event': 'quality_group_no_progress',
                                    'source_sha256': digest, 'batch': pending_batch,
                                })
                                record_event(job.result_dir / 'execution-events.jsonl',
                                             'quality_group_no_progress', phase='quality-refinement',
                                             source_sha256=digest,
                                             rule_count=len(pending_batch))
                                _restore_validated(job.result_dir, last_validated)
                                state = _artifact_state(job.result_dir)
                                pending_quality_batch = []
                                continue
                            was_quality_repair = True
                            checkpoint('quality-repaired-unvalidated')
                            continue
                if not rules:
                    _save_validated(job.result_dir, last_validated, report)
                # No selected-rule violations remain.
                # Uncertainty is NOT proof of fidelity. Do not change Git files.
                if (report.quality_uncertainties or report.review_uncertainties or report.content_uncertainties or
                    (original_tex is not None and baseline_uncertainties) or
                    (original_tex is not None and report.content_findings)):
                    progress('Offene Quellunsicherheiten: manuelle Prüfung erforderlich')
                    report.status = "needs_review"
                    break
                # Do not touch Git working files before all checks succeeded.
                assert state.include_snapshot is not None
                accepted_includes = read_include_snapshot(state.include_snapshot)
                report.include_changes = include_transaction.apply(accepted_includes)
                if original_tex is not None:
                    _save_validated(job.result_dir, job.result_dir / '.validated', report)
                report.status = "success"
                break

            report.compile_success = not _missing_artifacts(state)
            if report.status not in ("success", "needs_review", "failed"):
                report.status = "failed"
            if report.status != 'success':
                if report.findings:
                    report.errors.append(f"{len(report.findings)} quality finding(s) remain.")
                if report.review_findings:
                    report.errors.append(
                        f"{len(report.review_findings)} reproduction finding(s) remain.")
                if report.content_findings:
                    report.errors.append(
                        f"{len(report.content_findings)} content finding(s) remain.")
                if report.checker_failures:
                    report.errors.append("Quality checker failure prevents acceptance.")

            return finish(state)

    except ContextAgentError as exc:
        report.status = "failed"
        report.errors.append(str(exc))
        return finish(_artifact_state(job.result_dir))
    except Exception as exc:
        report.status = "failed"
        report.errors.append(f"Unexpected error: {type(exc).__name__}: {exc}")
        finish(_artifact_state(job.result_dir))
        raise
    finally:
        if session is not None:
            session.close()



def _source_digest(state: ArtifactState) -> str:
    import hashlib
    assert state.main_tex is not None and state.include_snapshot is not None
    sha = hashlib.sha256()
    for file in (state.main_tex, state.include_snapshot):
        sha.update(file.read_bytes())
    return sha.hexdigest()


def _save_validated(result_dir: Path, snapshot: Path, report: RunReport) -> None:
    import hashlib
    snapshot.mkdir(exist_ok=True)
    files = ('main.tex','main.pdf','context.log','include-snapshot.tar.gz')
    hashes = {}
    for name in files:
        data = (result_dir / name).read_bytes()
        hashes[name] = hashlib.sha256(data).hexdigest()
        (snapshot / name).write_bytes(data)
    (snapshot / 'validation.json').write_text(json.dumps({
         'snapshot_kind': snapshot.name.removeprefix('.'),
        'files':hashes, 'requirements': report.requirements_checks[-1:]
         if report.requirements_checks else report.review_history[-2:],
    }, ensure_ascii=False, indent=2), encoding='utf-8')


def _restore_validated(result_dir: Path, snapshot: Path) -> None:
    if not (snapshot / 'validation.json').is_file():
        raise ContextAgentError('no available protected rollback snapshot')
    data=json.loads((snapshot / 'validation.json').read_text(encoding='utf-8'))
    import hashlib
    for name, expected in data['files'].items():
        source=snapshot / name
        if hashlib.sha256(source.read_bytes()).hexdigest() != expected:
            raise ContextAgentError(f'validated snapshot corrupted: {name}')
    for name in data['files']:
        shutil.copy2(snapshot / name, result_dir / name)


def _quality_counts(findings: list[QualityFinding]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for finding in findings:
        counts[finding.rule_id] = counts.get(finding.rule_id, 0) + 1
    return counts


def _quality_semantic_prompt(rules, source: Path,
                             candidates: list[QualityFinding]) -> str:
    return ("Unabhängige QUALITÄTSPRÜFUNG auf dem Satzquelltext. "
            "Nutze ausschließlich die explizit ausgewählten Regeln. "
            "Prüfe Python-Kandidaten im Kontext und dismiss nachweislich harmlose "
            "Kandidaten (0-basierter Index). "
            "Jeder zusätzliche Finding muss einen konkreten VERIFIZIERBAREN "
            "Regelverstoß der angegebenen Regel mit gültiger Quelltextzeile und "
            "wörtlichem evidence-Quellausschnitt belegen. "
            "Ordne Befunde nicht nach Ähnlichkeit zu: Eine unklare Einheit ist "
            "KEIN dollar_math-Verstoß. "
            "Fehlende Quellen, mehrdeutige Scanstellen und nicht belegbare Aussagen "
            "gehören ausschließlich in uncertainties, NICHT in findings. "
            "dollar_math wird durch den ausgeführten dynamischen Linter entschieden; "
            "erfinde keine zusätzlichen Dollar-Verstöße. "
            "Kein Quellcodewechsel, keine Shell, keine neuen Regeln. "
            "JSON ohne Markdown: {\"findings\":[{\"rule_id\":\"id\", "
            "\"message\":\"...\",\"certainty\":\"confirmed|candidate|warning\", "
            "\"severity\":\"error|warning\",\"line\":12,"
            "\"evidence\":\"exakter Text aus Zeile 12\"}], "
            "\"dismissed_candidates\":[0],\"uncertainties\":[]} .\n"
            + '\n'.join(r.llm_description() for r in rules)
            + '\nPYTHON-KANDIDATEN (0-basiert):\n'
            + json.dumps([f.as_dict() for f in candidates], ensure_ascii=False)
            + '\nQUELLTEXT:\n' + source.read_text(encoding='utf-8')[:100000])


def _quality_semantic_findings(
    output: str, selected: tuple[str, ...], candidate_count: int,
    source: str, *, dollar_lint_executed: bool = False,
) -> tuple[list[QualityFinding], set[int], list[str]]:
    """Only evidence-anchored rule findings enter the repair queue.

    Unanchored/misclassified model opinions remain review uncertainties and
    cannot steal the first rule's ID or trigger a pointless repair.
    """
    import re
    value = output.strip()
    if value.startswith('```'):
        value = re.sub(r'^```(?:json)?\s*|\s*```$', '', value)
    try:
        data = json.loads(value)
    except ValueError as exc:
        raise ContextAgentError('semantic quality checker returned invalid JSON') from exc
    if (not isinstance(data, dict) or not isinstance(data.get('findings'), list)
            or not isinstance(data.get('uncertainties'), list)):
        raise ContextAgentError('malformed semantic quality report')
    dismissed = data.get('dismissed_candidates', [])
    if (not isinstance(dismissed, list) or any(type(i) is not int or
            i < 0 or i >= candidate_count for i in dismissed)):
        raise ContextAgentError('quality audit attempted invalid candidate dismissal')
    findings: list[QualityFinding] = []
    uncertainties = [u for u in data['uncertainties'] if isinstance(u, str) and u.strip()]
    lines = source.splitlines()
    for item in data['findings']:
        if not isinstance(item, dict) or item.get('rule_id') not in selected or not isinstance(item.get('message'), str):
            raise ContextAgentError('semantic checker returned an unselected rule')
        if item.get('certainty') not in ('confirmed', 'candidate', 'warning') or item.get('severity') not in ('error', 'warning'):
            raise ContextAgentError('semantic checker returned invalid finding classification')
        rule_id, message = item['rule_id'], item['message']
        line, evidence = item.get('line'), item.get('evidence')
        if (rule_id == 'dollar_math' and dollar_lint_executed):
            # The dynamic ConTeXt linter is authoritative for this rule.
            # A semantic observation about another concern is not a dollar fix.
            uncertainties.append(f'Nicht als dollar_math-Verstoß bestätigt: {message}')
            continue
        if item['certainty'] == 'warning' or item['severity'] == 'warning':
            uncertainties.append(message)
            continue
        if (type(line) is not int or not (1 <= line <= len(lines)) or
            not isinstance(evidence, str) or not evidence.strip() or
            evidence not in lines[line - 1]):
            uncertainties.append(f'Nicht belegter Qualitätsbefund ({rule_id}): {message}')
            continue
        findings.append(QualityFinding(rule_id, message, file='main.tex', line=line,
                                       certainty=item['certainty'], severity=item['severity']))
    return findings, set(dismissed), list(dict.fromkeys(uncertainties))


def _deduplicate(findings: list[QualityFinding]) -> list[QualityFinding]:
    unique={}
    for finding in findings:
        key=(finding.rule_id, finding.file, finding.line, finding.message)
        unique[key]=finding
    return list(unique.values())


def _call_turn(
    *,
    session: AgentSession,
    prompt: str,
    previous_response_id: str | None,
    phase: str,
    report: RunReport,
    transcript_path: Path,
) -> AgentTurn:
    if previous_response_id is None:
        turn = session.run_initial(prompt)
    else:
        turn = session.run_followup(prompt, previous_response_id)

    report.agent_turns += 1
    report.response_ids.append(turn.response_id)
    report.add_usage(turn.usage, phase=phase, raw=turn.raw)
    # The API may report the actual tier (e.g. priority for fast requests).
    actual_tier = turn.raw.get("service_tier")
    if isinstance(actual_tier, str) and actual_tier not in report.observed_service_tiers:
        report.observed_service_tiers.append(actual_tier)
    append_transcript(
        transcript_path,
        turn_number=report.agent_turns,
        phase=phase,
        turn=turn,
    )
    return turn


def _call_review(
    *, session: AgentSession, prompt: str, previous_response_id: str | None,
    pages: tuple[Path, ...], report: RunReport, transcript_path: Path,
    phase: str = "review-reproduction",
) -> AgentTurn:
    turn = session.review_pages(prompt, previous_response_id, pages)
    report.agent_turns += 1
    report.response_ids.append(turn.response_id)
    report.add_usage(turn.usage, phase=phase, raw=turn.raw)
    # The API may report the actual tier (e.g. priority for fast requests).
    actual_tier = turn.raw.get("service_tier")
    if isinstance(actual_tier, str) and actual_tier not in report.observed_service_tiers:
        report.observed_service_tiers.append(actual_tier)
    append_transcript(transcript_path, turn_number=report.agent_turns,
                      phase=phase, turn=turn)
    return turn



def _review_requirements_with_retry(
    *, session: AgentSession, prompt: str, pages: tuple[Path, ...],
    report: RunReport, job: ResolvedJob, transcript_path: Path,
    start_page: int, end_page: int, events_path: Path,
):
    """At most one independent schema repair, with the same page evidence.

    Invalid LLM output is not a proven requirements failure. Each attempt is
    recorded, consumes the normal turn budget, and remains in the transcript.
    """
    for attempt in (1, 2):
        if not _may_turn(report, job):
            record_event(events_path, 'requirements_review_budget_exhausted',
                         phase='review-requirements', batch_start_page=start_page,
                         batch_end_page=end_page, review_attempt=attempt)
            return None
        request = prompt
        if attempt > 1:
            request += ("\nSCHEMA-KORREKTURVERSUCH: Antworte ausschließlich mit gültigem JSON "
                "nach dem vorgegebenen Schema. findings enthält ausschließlich "
                "konkrete Mängel als Objekte mit message, file und line; "
                "positive Prüfaussagen gehören nicht in findings. "
                "status=passed nur ohne findings, uncertainties und regressions. "
                "Bei offenem Prüfbedarf nutze status=uncertain. "
                "Behalte dieselbe unabhängige Beweisgrundlage bei.")
        checked = _call_review(
            session=session, prompt=request, previous_response_id=None,
            pages=pages, report=report, transcript_path=transcript_path,
            phase='review-requirements')
        try:
            if checked.status != 'completed':
                raise RequirementsReviewSchemaError('response_not_completed')
            result = parse_requirements(checked.output_text)
        except RequirementsReviewSchemaError as exc:
            record_event(events_path, 'requirements_review_schema_invalid',
                         phase='review-requirements', batch_start_page=start_page,
                         batch_end_page=end_page, review_attempt=attempt,
                         review_max_attempts=2, review_error_code=exc.code,
                         response_id=checked.response_id,
                         response_status=checked.status)
            report.review_history.append({
                'phase': 'requirements-schema', 'status': 'invalid',
                'batch': [start_page, end_page], 'attempt': attempt,
                'reason_code': exc.code, 'response_id': checked.response_id,
            })
            if attempt == 1:
                record_event(events_path, 'requirements_review_retry',
                             phase='review-requirements', batch_start_page=start_page,
                             batch_end_page=end_page, review_attempt=2)
            continue
        record_event(events_path, 'requirements_review_batch_valid',
                     phase='review-requirements', batch_start_page=start_page,
                     batch_end_page=end_page, review_attempt=attempt,
                     review_batch_status=result.status,
                     response_id=checked.response_id)
        return result
    record_event(events_path, 'requirements_review_unusable',
                 phase='review-requirements', batch_start_page=start_page,
                 batch_end_page=end_page, review_max_attempts=2,
                 review_error_code='schema_retries_exhausted')
    return None


def _call_review_text(
    *, session: AgentSession, prompt: str, previous_response_id: str | None,
    report: RunReport, transcript_path: Path, phase: str,
) -> AgentTurn:
    turn = session.review_text(prompt, previous_response_id)
    report.agent_turns += 1
    report.response_ids.append(turn.response_id)
    report.add_usage(turn.usage, phase=phase, raw=turn.raw)
    tier = turn.raw.get('service_tier')
    if isinstance(tier, str) and tier not in report.observed_service_tiers:
        report.observed_service_tiers.append(tier)
    append_transcript(transcript_path, turn_number=report.agent_turns,
                      phase=phase, turn=turn)
    return turn


def _require_review_turn(report: RunReport, job: ResolvedJob) -> None:
    if not _may_turn(report, job):
        raise ContextAgentError(
            'Not enough max_agent_turns to complete independent content/visual review. '
            'Increase limits.max_agent_turns; the document is not accepted.')


def _inventory_sources(
    *, session: AgentSession, job: ResolvedJob, scope: str,
    source_directory: Path, report: RunReport, transcript_path: Path,
    progress: Progress | None = None,
) -> tuple[list[InventoryEntry], list[str], list[tuple[str, Path]]]:
    """Read original sources before generation; retain images for later review."""
    entries: list[InventoryEntry] = []
    uncertainties: list[str] = []
    source_visuals: list[tuple[str, Path]] = []
    sources = [item for item in job.inputs if
               item.role == InputRole.RECREATE or
               (item.role in (InputRole.CONTENT, InputRole.STATEMENT)
                and item.policy in (ContentPolicy.VERBATIM, ContentPolicy.IMMUTABLE))]
    if not sources:
        return [], ['Kein verbindlicher Reproduktionsinput konfiguriert.'], []
    for number, item in enumerate(sources, 1):
        suffix = item.path.suffix.lower()
        if suffix == '.pdf':
            pages = render_pages(item.path, source_directory / f'source-{number}',
                                 max_pages=job.config.review.max_pages, scale=2.0)
            source_visuals.extend((f'{item.relative_path}, Originalseite {i}', page)
                                  for i, page in enumerate(pages, 1))
            for offset in range(0, len(pages), job.config.review.pages_per_batch):
                if progress:
                    progress(f'Quelleninventar: {item.relative_path}, Seiten {offset + 1}-'
                             f'{min(offset + job.config.review.pages_per_batch, len(pages))} '
                             f'von {len(pages)}')
                _require_review_turn(report, job)
                batch = pages[offset:offset + job.config.review.pages_per_batch]
                checked = _call_review(
                    session=session, previous_response_id=None,
                    pages=batch, report=report, transcript_path=transcript_path,
                    phase='inventory-source',
                    prompt=source_prompt(item, scope=scope, start=offset + 1,
                                         end=offset + len(batch)),
                )
                collected, unresolved = parse_inventory(
                    checked.output_text, source=item.relative_path,
                    start=offset + 1, end=offset + len(batch),
                    id_prefix=f's{number}p{offset + 1}',
                )
                entries.extend(collected)
                uncertainties.extend(unresolved)
        elif suffix in ('.png', '.jpg', '.jpeg', '.webp'):
            _require_review_turn(report, job)
            source_visuals.append((f'{item.relative_path}, Originalbild', item.path))
            checked = _call_review(
                session=session, previous_response_id=None,
                pages=(item.path,), report=report, transcript_path=transcript_path,
                phase='inventory-source',
                prompt=source_prompt(item, scope=scope, start=1, end=1),
            )
            collected, unresolved = parse_inventory(
                checked.output_text, source=item.relative_path, start=1, end=1,
                id_prefix=f's{number}p1',
            )
            entries.extend(collected)
            uncertainties.extend(unresolved)
        else:
            try:
                text = item.path.read_text(encoding='utf-8')
            except (UnicodeError, OSError):
                uncertainties.append(f'Quelle {item.relative_path} nicht lesbar')
                continue
            _require_review_turn(report, job)
            checked = _call_review_text(
                session=session, previous_response_id=None,
                report=report, transcript_path=transcript_path,
                phase='inventory-source',
                prompt=source_prompt(item, scope=scope, start=1, end=1, text=text),
            )
            collected, unresolved = parse_inventory(
                checked.output_text, source=item.relative_path, start=1, end=1,
                id_prefix=f's{number}p1',
            )
            entries.extend(collected)
            uncertainties.extend(unresolved)
    return entries, uncertainties, source_visuals


def _uncertainty_generation_instruction() -> str:
    return ("\nUNSICHERE SCANSTELLEN: Schreibe eine plausible, als unsicher dokumentierte "
            "Transkription in das PDF, statt [Scan unklar: ...] im sichtbaren Text. "
            "Füge unmittelbar an derselben Stelle in main.tex einen Kommentar "
            "`% [Scan unklar: Quelle/Seite/Aufgabe, Beschreibung]` hinzu. "
            "Wenn nicht einmal eine plausible Lesart existiert, gib im Dokument '?' aus. "
            "Keine unbelegten Sicherheitssignale und keine fachlichen Korrekturen. "
            "Die separate uncertainties.md wird vom Orchestrator geschrieben.\n")


def render_resume_prompt(job: ResolvedJob, prompt_dir: Path,
                         *, source_uncertainties: list[str]) -> str:
    """Fresh model/conversation/container, using bundled artifacts as authority."""
    prompt = load_prompt(prompt_dir, 'resume-job.md')
    prompt += ("\nDer neue Container hat keine alte Modellkonversation. "
               "Die unveränderten Originale, task.md und das Quelleninventar "
               "bleiben verbindlich.\nQuellunsicherheiten:\n" +
               json.dumps(source_uncertainties, ensure_ascii=False))
    return prompt


def _render_source_visuals(job: ResolvedJob, directory: Path) -> list[tuple[str, Path]]:
    visuals: list[tuple[str, Path]] = []
    sources = [item for item in job.inputs if
               item.role == InputRole.RECREATE or
               (item.role in (InputRole.CONTENT, InputRole.STATEMENT) and
                item.policy in (ContentPolicy.VERBATIM, ContentPolicy.IMMUTABLE))]
    for number, item in enumerate(sources, 1):
        if item.path.suffix.lower() == '.pdf':
            pages = render_pages(item.path, directory / f'source-{number}',
                                 max_pages=job.config.review.max_pages, scale=2.0)
            visuals.extend((f'{item.relative_path}, Originalseite {i}', page)
                           for i, page in enumerate(pages, 1))
        elif item.path.suffix.lower() in ('.png', '.jpg', '.jpeg', '.webp'):
            visuals.append((f'{item.relative_path}, Originalbild', item.path))
    return visuals


def _sync_state(session: AgentSession, result_dir: Path) -> ArtifactState:
    """Download into staging and preserve the last complete local artifact set."""
    previous = _artifact_state(result_dir)
    with tempfile.TemporaryDirectory(prefix="context-agent-sync-") as temporary:
        staging = Path(temporary)
        session.sync_result(staging)
        candidate = _artifact_state(staging)

        candidate_complete = not _missing_artifacts(candidate)
        previous_complete = not _missing_artifacts(previous)
        if candidate_complete or not previous_complete:
            if not candidate_complete:
                for name in ("main.tex", "main.pdf", "context.log", "include-snapshot.tar.gz"):
                    (result_dir / name).unlink(missing_ok=True)
            for name in ("main.tex", "main.pdf", "context.log", "include-snapshot.tar.gz"):
                source = staging / name
                if source.is_file():
                    shutil.copy2(source, result_dir / name)

    return _artifact_state(result_dir)


def _artifact_state(result_dir: Path) -> ArtifactState:
    def existing(name: str) -> Path | None:
        candidate = result_dir / name
        return candidate if candidate.is_file() else None

    return ArtifactState(
        main_tex=existing("main.tex"),
        main_pdf=existing("main.pdf"),
        context_log=existing("context.log"),
        include_snapshot=existing("include-snapshot.tar.gz"),
    )


def _missing_artifacts(state: ArtifactState) -> list[str]:
    missing: list[str] = []
    if not state.has_source:
        missing.append("main.tex fehlt")
    if not state.valid_pdf:
        missing.append("main.pdf fehlt oder ist kein gültig erkennbares PDF")
    if state.context_log is None or not state.context_log.is_file():
        missing.append("context.log fehlt")
    if state.include_snapshot is None:
        missing.append("include-snapshot.tar.gz fehlt")
    else:
        try:
            read_include_snapshot(state.include_snapshot)
        except ContextAgentError:
            missing.append("include-snapshot.tar.gz ist ungültig")
    return missing


def _may_turn(report: RunReport, job: ResolvedJob) -> bool:
    return report.agent_turns < job.config.limits.max_agent_turns


def _finish(report: RunReport, state: ArtifactState, report_path: Path) -> RunReport:
    report.finished_at = datetime.now(UTC)
    report.compile_success = not _missing_artifacts(state)
    for name, path in (
        ("main.tex", state.main_tex),
        ("main.pdf", state.main_pdf),
        ("context.log", state.context_log),
        ("include-snapshot.tar.gz", state.include_snapshot),
    ):
        if path is not None and path.is_file():
            report.artifacts[name] = str(path)
    diff_path = report_path.parent / 'changes.diff'
    if report.mode == 'improve' and diff_path.is_file():
        report.artifacts['changes.diff'] = str(diff_path)
    rejected_root = report_path.parent / 'rejected'
    if rejected_root.is_dir():
        for directory in sorted(rejected_root.iterdir()):
            if directory.is_dir():
                manifest = directory / 'metadata.json'
                if manifest.is_file():
                    report.artifacts[f'rejected/{directory.name}/metadata.json'] = str(manifest)
    if (report.content_uncertainties or report.review_uncertainties or
            report.quality_uncertainties):
        unique = list(dict.fromkeys(report.content_uncertainties +
                                     report.review_uncertainties +
                                     report.quality_uncertainties))
        lines = ['# Unklare Stellen', '',
                 'Diese Stellen sind nicht als originalgetreu bestätigt. '
                 'Bitte Originalquelle und ConTeXt-Kommentare (`[Scan unklar:`) prüfen.', '']
        lines.extend(f'- {item}' for item in unique)
        (report_path.parent / 'uncertainties.md').write_text(
            '\n'.join(lines) + '\n', encoding='utf-8')
        report.artifacts['uncertainties.md'] = str(report_path.parent / 'uncertainties.md')
    write_report(report, report_path)
    return report
