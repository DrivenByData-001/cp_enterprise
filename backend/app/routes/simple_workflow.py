"""Direct application workflow, sharing the existing application/artifact records."""
from datetime import datetime, timezone
from http.client import HTTPException as HTTPReadError
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from .. import application_artifacts as artifacts, simple_workflow as workflow
from ..ai import AITaskError
from ..application_generation import SourceAliasError
from ..db import db_cursor
from ..posting_url import fetch_posting
from ..cv_export import export_cv
from ..concept_linking import exact_match_concept_id, normalize_name, get_or_create_current_vocabulary_version
from ..vocabulary_curation import resolve_surface_form_group

router = APIRouter(prefix='/api/workflow', tags=['workflow'])


class URLInput(BaseModel):
    url: str = Field(min_length=1, max_length=4096)


class GenerateInput(BaseModel):
    guidance: str = Field(default='', max_length=8000)
    previous_id: UUID | None = None


def ai_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except (AITaskError, artifacts.ApplicationArtifactGenerationError) as exc:
        raise HTTPException(502, 'AI processing could not finish. Your saved work is safe. Please retry.') from exc
    except (artifacts.ApplicationArtifactValidationError, SourceAliasError) as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post('/fetch')
def fetch_url(payload: URLInput):
    try:
        return {'text': fetch_posting(payload.url)}
    except (ValueError, OSError, TimeoutError, HTTPReadError) as exc:
        raise HTTPException(422, 'This link could not be read. Paste the posting text or upload its PDF instead.') from exc


@router.post('/duplicates')
def duplicates(payload: workflow.Capture):
    with db_cursor() as cur:
        return workflow.duplicate_candidates(cur, payload)


@router.post('/postings')
def capture(payload: workflow.Capture):
    if payload.existing_id:
        try:
            UUID(payload.existing_id)
        except ValueError:
            raise HTTPException(422, 'Invalid existing posting identifier') from None
    return workflow.capture(payload)


@router.post('/roles/{role_id}/analyse')
def analyse(role_id: UUID, force: bool = False):
    return ai_call(workflow.analyse, str(role_id), force=force)


@router.get('/roles/{role_id}')
def role_brief(role_id: UUID):
    with db_cursor() as cur:
        role = workflow.source_role(cur, role_id)
        cur.execute('SELECT content, source_fingerprint FROM jobber.role_workflow_brief WHERE role_instance_id=%s', (role_id,))
        brief = cur.fetchone()
        cur.execute('SELECT s.id, s.surface_form, s.category, EXISTS (SELECT 1 FROM jobber.role_skill_observation_concept m '
                    'WHERE m.role_skill_observation_id=s.id) AS accepted FROM jobber.role_skill_observation s WHERE role_instance_id=%s ORDER BY surface_form', (role_id,))
        return {'role': role, 'brief': brief['content'] if brief and brief['source_fingerprint'] == workflow.source_revision(role) else None,
                'terms': cur.fetchall()}


@router.post('/roles/{role_id}/accept-terms')
def accept_terms(role_id: UUID):
    with db_cursor() as cur:
        workflow.source_role(cur, role_id, lock=True)
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('workflow-accept-terms'))")
        cur.execute('SELECT s.* FROM jobber.role_skill_observation s WHERE role_instance_id=%s '
                    'AND NOT EXISTS (SELECT 1 FROM jobber.role_skill_observation_concept m WHERE m.role_skill_observation_id=s.id)', (role_id,))
        rows = cur.fetchall()
        cur.execute('SELECT code FROM jobber.concept_type')
        types = {r['code'] for r in cur.fetchall()}
        for row in rows:
            name = normalize_name(row['surface_form'])
            concept = exact_match_concept_id(cur, name)
            cur.execute("SELECT 1 FROM jobber.concept_proposal WHERE surface_form=%s AND status='pending'", (name,))
            if not cur.fetchone():
                cur.execute("INSERT INTO jobber.concept_proposal(surface_form,status,occurrence_count) VALUES (%s,'pending',1)", (name,))
            _, concept = resolve_surface_form_group(cur, [name], action='accept_alias' if concept else 'accept_new',
                concept_id=concept, canonical_name=row['surface_form'], type_code=row['category'] if row['category'] in types else 'knowledge',
                now=datetime.now(timezone.utc))
        get_or_create_current_vocabulary_version(cur, 'Accepted posting terminology together')
    return {'accepted': len(rows)}


@router.get('/applications/{application_id}')
def application(application_id: UUID):
    with db_cursor() as cur:
        cur.execute('SELECT a.*, r.title, r.organisation FROM jobber.application a JOIN jobber.role_instance r ON r.id=a.role_instance_id WHERE a.id=%s', (application_id,))
        app = cur.fetchone()
        if not app:
            raise HTTPException(404, 'Application not found')
        cur.execute("SELECT * FROM jobber.application_artifact WHERE application_id=%s AND artifact_type='cv' ORDER BY created_at DESC", (application_id,))
        rows = cur.fetchall()
        versions = [{**artifacts._serialize(cur, r), 'plan': (r.get('raw_output') or {}).get('plan')} for r in rows]
        return {'application': app, 'versions': versions}


@router.post('/applications/{application_id}/cv')
def generate(application_id: UUID, payload: GenerateInput):
    return ai_call(workflow.generate_cv, str(application_id), payload.guidance, str(payload.previous_id) if payload.previous_id else None)


@router.get('/cv/{artifact_id}/download')
def download(artifact_id: UUID, format: Literal['docx', 'pdf'] = 'docx', name: str = '', contact: str = ''):
    if len(name) > 200 or len(contact) > 500:
        raise HTTPException(422, 'Name or contact line is too long')
    with db_cursor() as cur:
        cur.execute("SELECT * FROM jobber.application_artifact WHERE id=%s AND artifact_type='cv'", (artifact_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, 'CV not found')
        content = artifacts._serialize(cur, row)['content']
    data, mime = export_cv(content, format, name, contact)
    return Response(data, media_type=mime, headers={'Content-Disposition': f'attachment; filename="CV.{format}"'})
