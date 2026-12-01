"""Capture, interpret, match, write. Human review is optional until the CV exists."""
import difflib
import hashlib
import json
import re
from datetime import date, datetime, timezone
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field

from . import application_artifacts as artifacts, profile360_reader as p360
from .ai import run_json_task
from .application_generation import EvidenceBundle, GenerationContext, assign_source_aliases, build_source_registry, render_prompt_text
from .cv_career import employment_id
from .db import create_document, db_cursor, to_json_param, upsert_role_instance
from .models import JobPostingImport, Skill
from .posting_persistence import posting_role_columns
from .posting_compensation import PostingCompensationProposalItem, PostingCompensationValidationError, PostingCompensationSubjectError, accept_posting_compensation
from .posting_url import canonical_url


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


class Dimension(BaseModel):
    name: str
    requirements: list[str] = Field(min_length=1, max_length=12)
    source_quotes: list[str] = Field(min_length=1)
    test_question: str | None = None


class HiringPriority(BaseModel):
    priority: str
    reasoning: str
    basis: Literal['explicit', 'inferred']
    source_quote: str


class CareerExit(BaseModel):
    role: str
    route: Literal['progression', 'adjacent', 'broader']
    how_this_role_helps: str
    still_needed: str
    basis: Literal['inferred'] = 'inferred'


class RoleBrief(BaseModel):
    purpose: str
    dimensions: list[Dimension] = Field(min_length=1)
    hiring_priorities: list[HiringPriority] = Field(min_length=1, max_length=5)
    career_pathways: list[CareerExit] = Field(default_factory=list, max_length=5)


class WorkflowTerm(Skill):
    category: Literal['knowledge', 'method', 'tool', 'function', 'domain', 'product', 'regulation', 'credential', 'capability']
    importance: int = Field(default=3, ge=1, le=5)
    requirement_type: Literal['required', 'preferred', 'contextual'] = 'contextual'


class WorkflowPosting(JobPostingImport):
    skills: list[WorkflowTerm] = Field(default_factory=list, max_length=80)


class AnalysedPosting(BaseModel):
    is_job_posting: bool
    posting: WorkflowPosting
    brief: RoleBrief
    compensation: list[PostingCompensationProposalItem] = Field(default_factory=list, max_length=10)


class Story(BaseModel):
    requirement_id: str
    narrative: str
    source_refs: list[str] = Field(min_length=1)
    relevance: str


class StoryPlan(BaseModel):
    emphasis: str
    stories: list[Story] = Field(min_length=1, max_length=60)
    questions: list[str] = Field(default_factory=list, max_length=5)


class Capture(BaseModel):
    text: str = Field(min_length=1, max_length=80000)
    source_url: str | None = None
    title: str | None = None
    organisation: str | None = None
    posting_date: date | None = None
    action: Literal['new', 'update', 'replace'] = 'new'
    existing_id: str | None = None
    expected_revision: str | None = None
    selected_changes: list[int] | None = None


def source_role(cur, role_id, lock=False):
    cur.execute('SELECT ri.*, d.content_text AS source_document_text, d.url AS source_url '
                'FROM jobber.role_instance ri LEFT JOIN jobber.document d ON d.id=ri.document_id '
                'WHERE ri.id=%s' + (' FOR UPDATE OF ri' if lock else ''), (role_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(404, 'Role not found')
    return dict(row)


def source_revision(role):
    return fingerprint({k: role.get(k) for k in ('document_id', 'updated_at', 'title', 'organisation', 'posting_date', 'source_document_text')})


def changes(old, new):
    left, right = old.splitlines(), new.splitlines()
    return [{'index': i, 'kind': kind, 'before': '\n'.join(left[a:b]), 'after': '\n'.join(right[c:d])}
            for i, (kind, a, b, c, d) in enumerate(difflib.SequenceMatcher(None, left, right, autojunk=False).get_opcodes()) if kind != 'equal']


def merge_changes(old, new, selected):
    left, right, out = old.splitlines(), new.splitlines(), []
    ops = difflib.SequenceMatcher(None, left, right, autojunk=False).get_opcodes()
    valid = {i for i, op in enumerate(ops) if op[0] != 'equal'}
    if set(selected) - valid:
        raise HTTPException(422, 'The selected differences are no longer valid. Compare again.')
    for i, (kind, a, b, c, d) in enumerate(ops):
        out.extend(right[c:d] if kind != 'equal' and i in selected else left[a:b])
    return '\n'.join(out)


def duplicate_candidates(cur, payload):
    cur.execute("SELECT ri.id,ri.title,ri.organisation,ri.posting_date,ri.updated_at,ri.document_id,"
                "d.content_text AS source_document_text,d.url AS source_url FROM jobber.role_instance ri "
                "JOIN jobber.document d ON d.id=ri.document_id WHERE ri.instance_type='observed_posting'")
    incoming = ' '.join(payload.text.casefold().split())
    url = canonical_url(payload.source_url)
    result = []
    for row in cur.fetchall():
        row = dict(row)
        original = ' '.join((row['source_document_text'] or '').casefold().split())
        exact = original == incoming
        same_url = bool(url and url == canonical_url(row['source_url']))
        identity = bool(payload.title and payload.organisation and
                        payload.title.casefold().strip() == (row['title'] or '').casefold().strip() and
                        payload.organisation.casefold().strip() == (row['organisation'] or '').casefold().strip())
        # Bound expensive fuzzy comparison; matching URLs and identities need no fuzzy work.
        similar = False
        if not (exact or same_url or identity) and original and min(len(original), len(incoming)) / max(len(original), len(incoming)) > .8:
            similar = difflib.SequenceMatcher(None, original[:16000], incoming[:16000]).ratio() >= .9
        if exact or same_url or identity or similar:
            result.append({**row, 'id': str(row['id']), 'revision': source_revision(row),
                           'reason': 'Same text' if exact else 'Same source URL' if same_url else 'Same employer and title' if identity else 'Very similar posting',
                           'changes': changes(row['source_document_text'] or '', payload.text)})
    return sorted(result, key=lambda r: (r['reason'] != 'Same text', str(r['id'])))[:10]


def capture(payload):
    if not payload.text.strip():
        raise HTTPException(422, 'Posting text is required')
    with db_cursor() as cur:
        # Serialise the short write, never network/AI work. Recheck after preview.
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('simple-posting-capture'))")
        old = None
        if payload.action == 'new':
            if duplicate_candidates(cur, payload):
                raise HTTPException(409, 'A matching posting exists. Compare it and choose Update, Replace or Discard new.')
        else:
            if not payload.existing_id:
                raise HTTPException(422, 'Choose the existing posting first')
            old = source_role(cur, payload.existing_id, lock=True)
            if old['instance_type'] != 'observed_posting':
                raise HTTPException(422, 'Only postings can be updated here')
            if source_revision(old) != payload.expected_revision:
                raise HTTPException(409, 'This posting changed since comparison. Compare again before saving.')
        text = payload.text.strip()
        if old and payload.action == 'update':
            if payload.selected_changes is None:
                raise HTTPException(422, 'Select the differences to merge')
            text = merge_changes(old.get('source_document_text') or '', text, payload.selected_changes)
        if not text.strip():
            raise HTTPException(422, 'The resulting posting cannot be empty')
        posting_date = payload.posting_date
        if old and payload.action == 'update' and posting_date is None:
            posting_date = old['posting_date']
        if old:
            cur.execute('SELECT content FROM jobber.role_workflow_brief WHERE role_instance_id=%s', (old['id'],))
            old_brief = cur.fetchone()
            cur.execute('SELECT * FROM jobber.role_skill_observation WHERE role_instance_id=%s', (old['id'],))
            old_terms = cur.fetchall()
            cur.execute('SELECT id,review_status FROM jobber.requirement_claim WHERE role_instance_id=%s', (old['id'],))
            old_reviews = cur.fetchall()
            snapshot = {**old, 'workflow_brief': old_brief['content'] if old_brief else None,
                        'terminology': old_terms, 'requirement_reviews': old_reviews}
            cur.execute('INSERT INTO jobber.role_source_revision(role_instance_id,document_id,snapshot,action) VALUES (%s,%s,%s,%s)',
                        (old['id'], old['document_id'], to_json_param(json.loads(json.dumps(snapshot, default=str))), payload.action))
        document, _ = create_document(cur, kind='job_posting', content_text=text, provenance_quality='original',
                                     url=payload.source_url or ((old or {}).get('source_url') if payload.action == 'update' else None), source='simple_import',
                                     source_date=posting_date, title=payload.title)
        columns = {'instance_type': 'observed_posting', 'document_id': document,
                   'title': payload.title or ((old or {}).get('title') if payload.action == 'update' else None) or text.splitlines()[0][:120],
                   'organisation': payload.organisation or ((old or {}).get('organisation') if payload.action == 'update' else None),
                   'posting_date': posting_date}
        if old:
            # Remove stale derived fields, not application history or immutable documents.
            cur.execute("UPDATE jobber.compensation_observation SET review_status='rejected', "
                        "source_note=COALESCE(source_note,'') || ' Source posting replaced.' "
                        "WHERE role_instance_id=%s AND source_key LIKE 'posting_stated_import:%%' "
                        "AND document_id<>%s AND review_status='accepted'", (old['id'], document))
            for key in ('description', 'requirements', 'responsibilities', 'summary', 'legacy_analysis', 'legacy_scores',
                        'salary_min', 'salary_max', 'salary_estimate_min', 'salary_estimate_max', 'currency', 'archetype_concept_id',
                        'application_closing_date', 'career_track', 'seniority_level', 'remote_type', 'employment_type', 'location', 'country'):
                columns[key] = old.get(key) if payload.action == 'update' and key in ('location', 'country') else None
            # Retain old claims for audit, but exclude them from accepted evidence.
            cur.execute("UPDATE jobber.requirement_claim SET review_status='rejected' WHERE role_instance_id=%s AND basis <> 'user_asserted'", (old['id'],))
            cur.execute('DELETE FROM jobber.role_workflow_brief WHERE role_instance_id=%s', (old['id'],))
            cur.execute("DELETE FROM jobber.d_embedding WHERE owner_kind='role_instance' AND owner_id=%s", (old['id'],))
        role_id = upsert_role_instance(cur, str(old['id']) if old else None, columns, [])
    return {'id': role_id, 'status': 'saved'}


def validate_brief(brief, source):
    normal = ' '.join(source.split()).casefold()
    quotes = [q for d in brief.dimensions for q in d.source_quotes] + [p.source_quote for p in brief.hiring_priorities]
    if any(not q.strip() or ' '.join(q.split()).casefold() not in normal for q in quotes):
        raise HTTPException(422, 'Role analysis included a quotation absent from the posting. Saved posting is unchanged; retry analysis.')


def analyse(role_id, force=False):
    with db_cursor() as cur:
        role = source_role(cur, role_id)
        rev = source_revision(role)
        cur.execute('SELECT * FROM jobber.role_workflow_brief WHERE role_instance_id=%s', (role_id,))
        existing = cur.fetchone()
        if not force and existing and existing['source_fingerprint'] == rev:
            return existing['content']
    source = role.get('source_document_text') or '\n'.join(role.get(k) or '' for k in ('description', 'requirements', 'responsibilities'))
    if not source.strip():
        raise HTTPException(422, 'Add the original specification before analysing this role')
    started_at = datetime.now(timezone.utc)
    result = run_json_task(task='role_brief', prompt_name='simple_role_brief.md',
        user_input=json.dumps({'posting': source, 'known_posting_date': str(role['posting_date']) if role.get('posting_date') else None}),
        output_model=AnalysedPosting, max_tokens=12000)
    if not result.output.is_job_posting or result.output.posting.metadata.extraction_status in ('failed', 'error'):
        raise HTTPException(422, 'No readable job specification was found. Replace the saved source with the actual posting text.')
    validate_brief(result.output.brief, source)
    # Recover a plainly labelled salary range even if the AI omitted pay.
    # The shared compensation validator still checks currency, units and figures.
    if not result.output.compensation:
        for sentence in re.split(r'(?<=[.!?])\s+|[\r\n]+', source):
            if not re.search(r'\b(salary|pay range)\b', sentence, re.I):
                continue
            matches = list(re.finditer(r'([€£])\s*(\d{1,3}(?:,\d{3})+|\d{4,})(?![\d.])', sentence))
            if len(matches) == 2 and matches[0][1] == matches[1][1]:
                if not re.fullmatch(r'\s*(?:and|to|[-–—])\s*', sentence[matches[0].end():matches[1].start()], re.I):
                    continue
                low, high = [float(m[2].replace(',', '')) for m in matches]
                if 0 < low <= high:
                    result.output.compensation.append(PostingCompensationProposalItem(
                        amount_min=low, amount_max=high, currency={'€': 'EUR', '£': 'GBP'}[matches[0][1]],
                        component='base', pay_period='annual', employment_basis='unknown', evidence_span=sentence))
    # Employer identity often appears only in the benefits/footer. Use a narrow,
    # explicit employer statement as a fallback, never an email-domain guess.
    if not result.output.posting.job.organisation:
        result.output.posting.job.organisation = role.get('organisation')
    if not result.output.posting.job.organisation:
        employers = set(re.findall(r'\bthe work you do at ([A-Z][\w& .\'-]{1,80}?) will\b', source, re.I))
        if len(employers) == 1:
            result.output.posting.job.organisation = employers.pop().strip()
    with db_cursor() as cur:
        current = source_role(cur, role_id, lock=True)
        if source_revision(current) != rev:
            raise HTTPException(409, 'The posting changed during analysis. Retry using its current text.')
        if role.get('posting_date'):
            result.output.posting.job.posting_date = str(role['posting_date'])
        result.output.posting.metadata.url = role.get('source_url')
        columns = posting_role_columns(result.output.posting, str(role['document_id']) if role.get('document_id') else None)
        for field in ('salary_min', 'salary_max', 'currency'):
            if columns.get(field) is None:
                columns[field] = role.get(field)
        upsert_role_instance(cur, role_id, columns, [s.model_dump() for s in result.output.posting.skills],
                             preserve_skills=bool(force and existing))
        compensation_warnings = []
        for item in result.output.compensation:
            try:
                saved_pay = accept_posting_compensation(cur, role_id, item.model_dump(), automatic=True)
                if saved_pay['created'] and item.component == 'base' and item.pay_period == 'annual':
                    cur.execute('UPDATE jobber.role_instance SET salary_min=%s,salary_max=%s,currency=%s WHERE id=%s',
                                (item.amount_min, item.amount_max, item.currency, role_id))
            except (PostingCompensationValidationError, PostingCompensationSubjectError) as exc:
                compensation_warnings.append(f'Pay details could not be verified: {exc}')
        # Register the captured document as processed in the shared pipeline too;
        # otherwise the corpus processor could create a second role from it.
        cur.execute('INSERT INTO jobber.extraction_run '
                    '(task,subject_type,document_id,role_instance_id,model,prompt_name,prompt_version,started_at,finished_at,status,'
                    'input_chars,output_chars,output_payload,result_role_instance_id,notes) '
                    "VALUES ('job_posting_extract',%s,%s,%s,%s,%s,%s,%s,now(),%s,%s,%s,%s,%s,%s)",
                    ('document' if role.get('document_id') else 'role_instance', role.get('document_id'), role_id,
                     result.run.model, result.run.prompt_name, result.run.prompt_version, started_at,
                     'partial' if result.output.posting.metadata.extraction_status == 'partial' else 'ok', len(source),
                     len(result.output.posting.model_dump_json()), to_json_param(result.output.posting.model_dump(mode='json')),
                     role_id, 'Simplified workflow: requirement dimensions and hiring priorities retained in role_workflow_brief.'))
        content = result.output.brief.model_dump()
        content['import_warnings'] = compensation_warnings
        rev = source_revision(source_role(cur, role_id))
        cur.execute('INSERT INTO jobber.role_workflow_brief(role_instance_id,source_fingerprint,content,model) VALUES (%s,%s,%s,%s) '
                    'ON CONFLICT(role_instance_id) DO UPDATE SET source_fingerprint=EXCLUDED.source_fingerprint,content=EXCLUDED.content,model=EXCLUDED.model,updated_at=now()',
                    (role_id, rev, to_json_param(content), result.run.model))
    return content


def cv_context(cur, application_id):
    cur.execute('SELECT * FROM jobber.application WHERE id=%s', (application_id,))
    app = cur.fetchone()
    if not app:
        raise HTTPException(404, 'Application not found')
    role = source_role(cur, str(app['role_instance_id']))
    episodes, claims = p360.cv_career_records(cur)
    bundle = EvidenceBundle(application_id=str(application_id), role_instance_id=str(app['role_instance_id']),
        application=dict(app), role=role, comparison={}, accepted_requirements=[], legacy_requirements=[], notes=[],
        profile_snapshot=p360.get_current_snapshot(cur), episodes=episodes, career_episodes=episodes, career_claims=claims)
    sources = build_source_registry(bundle, artifact_type='cv', active_positioning=None)
    episode_by_id = {str(e['id']): e for e in episodes}
    for source in sources:
        if source.kind == 'profile_episode':
            ep = episode_by_id.get(source.episode_id, {})
            if not any(ep.get(k) for k in ('context', 'responsibilities', 'outcomes', 'autonomy', 'accountability', 'stakeholder_scope', 'team_size')):
                source.chronology_only = True
    aliases = assign_source_aliases(sources)
    rev = fingerprint({'role': source_revision(role), 'episodes': episodes, 'claims': claims,
                       'snapshot': bundle.profile_snapshot, 'pipeline': 1})
    return GenerationContext(bundle=bundle, artifact_type='cv', active_positioning=None, sources=sources,
        guidance=None, input_fingerprint=rev, prompt_text=render_prompt_text(bundle, sources, artifact_type='cv', guidance=None, aliases=aliases), alias_to_ref=aliases)


def requirement_index(brief):
    return {f'D{i+1}R{j+1}': requirement for i, dimension in enumerate(brief['dimensions'])
            for j, requirement in enumerate(dimension['requirements'])}


def validate_plan(plan, ctx, brief):
    sources = {s.ref: s for s in ctx.sources}
    known = ctx.known_source_refs()
    resolved = ctx.resolve_aliases(plan.model_dump())
    requirements = requirement_index(brief)
    for story in resolved['stories']:
        if story['requirement_id'] not in requirements:
            raise HTTPException(422, 'A career story refers to a requirement absent from this posting')
        story['requirement'] = requirements[story['requirement_id']]
        refs = story['source_refs']
        if set(refs) - known:
            raise HTTPException(422, 'A proposed career story cites unavailable evidence')
        evidence = [sources[r] for r in refs if sources[r].category in artifacts._PERSON_SIDE_CATEGORIES]
        if not evidence or not any(not s.chronology_only and not s.limitations_only for s in evidence):
            raise HTTPException(422, 'A proposed career story has no substantive career evidence')
        groups = {employment_id(s.episode_id, ctx.bundle.career_episodes) if s.episode_id else None for s in evidence}
        if len(groups) != 1 or None in groups:
            raise HTTPException(422, 'A career story mixes employers or has no employment link')
        story['employment_episode_id'] = next(iter(groups))
    return resolved


def generate_cv(application_id, guidance='', previous_id=None):
    with db_cursor() as cur:
        ctx = cv_context(cur, application_id)
        cur.execute("SELECT id,content FROM jobber.application_artifact WHERE application_id=%s AND artifact_type='cv' "
                    "AND status IN ('draft','active') ORDER BY created_at DESC LIMIT 1", (application_id,))
        previous = cur.fetchone()
        if (str(previous['id']) if previous else None) != previous_id:
            raise HTTPException(409, 'The CV changed. Reload before generating another version.')
    brief = analyse(ctx.bundle.role_instance_id)
    # Analysis may enrich metadata, so take the final source snapshot after it.
    with db_cursor() as cur:
        ctx = cv_context(cur, application_id)
    ctx.prompt_text += '\nROLE BRIEF (analysis, not career facts):\n' + json.dumps(brief)
    ctx.prompt_text += '\nREQUIREMENT INDEX:\n' + json.dumps(requirement_index(brief))
    if not any(s.episode_id and not s.limitations_only and not s.chronology_only for s in ctx.sources):
        raise HTTPException(422, 'No employment-linked career evidence is available. Add career experience to Profile360 first.')
    plan_result = run_json_task(task='cv_story_plan', prompt_name='simple_cv_plan.md',
        user_input=ctx.prompt_text + '\nEDITORIAL GUIDANCE:\n' + guidance,
        output_model=StoryPlan, max_tokens=14000)
    plan = validate_plan(plan_result.output, ctx, brief)
    # Keep the issued handles in the writing prompt; the resolved plan is for display.
    ctx.prompt_text += '\nEDITORIAL PLAN (use original evidence to verify every claim):\n' + plan_result.output.model_dump_json()
    if previous:
        ctx.prompt_text += '\nPREVIOUS CV (editorial context only, not new evidence; preserve passages unaffected by the requested changes):\n' + json.dumps(previous['content'], default=str)
    ctx.prompt_text += '\nUSER EDITORIAL REQUEST:\n' + guidance
    ai, content = artifacts._generate_validated('cv', ctx)
    if not any(e['bullets'] for e in content['experience']):
        raise HTTPException(422, 'The writer returned no substantive employment bullets. Your previous CV is preserved; retry with a more specific emphasis.')
    by_id = {str(e['id']): e for e in ctx.bundle.career_episodes}
    for entry in content['experience']:
        ep = by_id[entry['episode_id']]
        entry.update({k: str(ep[k]) if ep.get(k) is not None else None for k in ('title', 'organisation', 'start_date', 'end_date')})
    # Frozen employment metadata makes downloaded/adopted versions stable.
    content['employment_snapshot'] = True
    with db_cursor() as cur:
        cur.execute('SELECT id FROM jobber.application WHERE id=%s FOR UPDATE', (application_id,))
        if cv_context(cur, application_id).input_fingerprint != ctx.input_fingerprint:
            raise HTTPException(409, 'Career facts or the posting changed during writing. Retry; the existing CV is preserved.')
        cur.execute("SELECT id FROM jobber.application_artifact WHERE application_id=%s AND artifact_type='cv' AND status IN ('draft','active') ORDER BY created_at DESC LIMIT 1", (application_id,))
        latest = cur.fetchone()
        if (str(latest['id']) if latest else None) != previous_id:
            raise HTTPException(409, 'Another CV version was saved during generation. Reload to keep that work.')
        cur.execute("UPDATE jobber.application_artifact SET status='superseded',superseded_at=now() WHERE application_id=%s AND artifact_type='cv' AND status='draft'", (application_id,))
        row = artifacts._insert(cur, application_id=application_id, artifact_type='cv', status='draft', origin='ai',
            model=ai.run.model, prompt_name=ai.run.prompt_name, prompt_version=ai.run.prompt_version, guidance=guidance,
            input_fingerprint=ctx.input_fingerprint, source_manifest=ctx.source_manifest(), content=content,
            raw_output={'workflow': 'simple', 'plan': plan, 'brief': brief}, now=datetime.now(timezone.utc))
    return {'id': str(row['id']), 'content': content, 'plan': plan}
