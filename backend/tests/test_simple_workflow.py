"""Real database coverage for the gate-free path; AI outputs are deterministic fixtures."""
import io
from types import SimpleNamespace

import pytest
from docx import Document
from pypdf import PdfReader
from fastapi import HTTPException

from app import simple_workflow as workflow, application_artifacts as artifacts, db
from app.ai import AIProviderError
from app.models import CVWritingGeneration
from app.posting_url import canonical_url, posting_text, public_address


TEXT = 'Valuation Actuary\nExample Insurance\nLead valuation reporting.\nExplain results to senior stakeholders.'


def result(output, prompt='simple_role_brief.md'):
    return SimpleNamespace(output=output, run=SimpleNamespace(model='test', prompt_name=prompt, prompt_version='test'))


def analysed():
    return workflow.AnalysedPosting.model_validate({
        'is_job_posting': True,
        'posting': {'metadata': {}, 'job': {'title': 'Valuation Actuary', 'organisation': 'Example Insurance'},
                    'skills': [{'name': 'Valuation reporting', 'category': 'function'}]},
        'brief': {'purpose': 'Produce valuation reporting.',
                  'dimensions': [{'name': 'Delivery', 'requirements': ['Lead valuation reporting'], 'source_quotes': ['Lead valuation reporting.']}],
                  'hiring_priorities': [{'priority': 'Reliable reporting', 'reasoning': 'The role leads reporting.', 'basis': 'inferred', 'source_quote': 'Lead valuation reporting.'}],
                  'career_pathways': [{'role': 'Head of valuation', 'route': 'progression', 'how_this_role_helps': 'Develops reporting judgement.', 'still_needed': 'Broader leadership experience.'}]}})


def test_role_kernel_has_no_axis_cap_and_preserves_every_requirement():
    payload = analysed().brief.model_dump()
    payload['dimensions'] = [dict(name=f'Axis {i}', requirements=[f'Requirement {i}'],
                                  test_question=f'Can you demonstrate skill {i}?', source_quotes=['Lead valuation reporting.'])
                             for i in range(1, 21)]
    brief = workflow.RoleBrief.model_validate(payload)
    assert len(brief.dimensions) == 20
    assert workflow.requirement_index(brief.model_dump())['D20R1'] == 'Requirement 20'
    assert brief.dimensions[-1].test_question == 'Can you demonstrate skill 20?'


def save(client, **kwargs):
    response = client.post('/api/workflow/postings', json={'text': TEXT, **kwargs})
    assert response.status_code == 200, response.text
    return response.json()['id']


def test_import_recovers_footer_employer_and_salary_in_economics(client, monkeypatch):
    source = TEXT + '\nThe work you do at Aviva will make a real difference to our customers.\nThe expected pay range for this role will fall between €80,000 and €109,000 and salary offered will commensurate with candidate level of skills and experience.\nGenerous pension matching up to 14% if you contribute 8%.\nAnnual performance related bonus.'
    role = save(client, text=source)
    output = analysed()
    output.posting.job.organisation = None
    monkeypatch.setattr(workflow, 'run_json_task', lambda **kwargs: result(output))
    for suffix in ('', '?force=true'):
        response = client.post(f'/api/workflow/roles/{role}/analyse{suffix}')
        assert response.status_code == 200, response.text
        assert response.json()['import_warnings'] == []
    with db.db_cursor() as cur:
        cur.execute('SELECT organisation,salary_min,salary_max,currency FROM jobber.role_instance WHERE id=%s', (role,))
        saved = cur.fetchone()
        assert saved['organisation'] == 'Aviva'
        assert (saved['salary_min'], saved['salary_max'], saved['currency']) == (80000, 109000, 'EUR')
        cur.execute('SELECT * FROM jobber.compensation_observation WHERE role_instance_id=%s', (role,))
        rows = cur.fetchall()
        assert len(rows) == 1
        assert (rows[0]['amount_min'], rows[0]['amount_max'], rows[0]['currency']) == (80000, 109000, 'EUR')
        assert rows[0]['review_status'] == 'accepted'
        assert rows[0]['reviewed_at'] is None
        assert rows[0]['evidence_span'] in source
        from app.compensation_resolver import resolve_role_compensation
        economics = resolve_role_compensation(cur, role)
        assert (economics['amount_min'], economics['amount_max'], economics['currency']) == (80000, 109000, 'EUR')
        cur.execute("UPDATE jobber.compensation_observation SET review_status='rejected' WHERE id=%s", (rows[0]['id'],))
    assert client.post(f'/api/workflow/roles/{role}/analyse?force=true').status_code == 200
    with db.db_cursor() as cur:
        cur.execute('SELECT review_status FROM jobber.compensation_observation WHERE role_instance_id=%s', (role,))
        assert [r['review_status'] for r in cur.fetchall()] == ['rejected']
        cur.execute("UPDATE jobber.compensation_observation SET review_status='accepted' WHERE role_instance_id=%s", (role,))
    with db.db_cursor() as cur:
        current = workflow.source_role(cur, role)
    workflow.capture(workflow.Capture(text=TEXT, action='replace', existing_id=role,
                                     expected_revision=workflow.source_revision(current)))
    with db.db_cursor() as cur:
        cur.execute('SELECT review_status FROM jobber.compensation_observation WHERE role_instance_id=%s', (role,))
        assert [r['review_status'] for r in cur.fetchall()] == ['rejected']


def test_import_does_not_record_monthly_salary_as_annual(client, monkeypatch):
    role = save(client, text=TEXT + '\nSalary €8,000 to €10,000 per month.')
    monkeypatch.setattr(workflow, 'run_json_task', lambda **kwargs: result(analysed()))
    response = client.post(f'/api/workflow/roles/{role}/analyse')
    assert response.status_code == 200, response.text
    assert response.json()['import_warnings']
    with db.db_cursor() as cur:
        cur.execute('SELECT count(*) AS n FROM jobber.compensation_observation WHERE role_instance_id=%s', (role,))
        assert cur.fetchone()['n'] == 0


def test_import_rejects_pension_mislabelled_as_bonus(client, monkeypatch):
    span = 'Pension contribution matching up to 14%.'
    role = save(client, text=TEXT + '\n' + span)
    output = analysed()
    output.compensation = [workflow.PostingCompensationProposalItem(
        bonus_pct=14, currency='EUR', component='bonus_pct', pay_period='annual', evidence_span=span)]
    monkeypatch.setattr(workflow, 'run_json_task', lambda **kwargs: result(output))
    response = client.post(f'/api/workflow/roles/{role}/analyse')
    assert response.status_code == 200, response.text
    assert response.json()['import_warnings']
    with db.db_cursor() as cur:
        cur.execute('SELECT count(*) AS n FROM jobber.compensation_observation WHERE role_instance_id=%s', (role,))
        assert cur.fetchone()['n'] == 0


def test_url_normalisation_and_public_address(monkeypatch):
    assert canonical_url('https://Example.com/job/12/?utm_source=x&id=7#top') == 'https://example.com/job/12?id=7'
    assert canonical_url('https://example.com/job?id=8') != canonical_url('https://example.com/job?id=7')
    monkeypatch.setattr('socket.getaddrinfo', lambda *a, **kw: [(2, 1, 6, '', ('127.0.0.1', 80))])
    with pytest.raises(ValueError):
        public_address('http://internal.example/')
    assert posting_text('<script type="application/ld+json">{"@type":"JobPosting","title":"Actuary","description":"<p>Reporting</p>"}</script>') == 'Actuary\nPosting date: unknown\nReporting'


def test_duplicate_update_replace_and_concurrency(client):
    role = save(client, source_url='https://jobs.example/123?utm_source=email', posting_date='2026-11-01')
    new = TEXT.replace('Lead valuation reporting.', 'Lead valuation reporting and model review.')
    payload = {'text': new, 'source_url': 'https://jobs.example/123', 'posting_date': '2026-11-29'}
    duplicate = client.post('/api/workflow/duplicates', json=payload).json()[0]
    assert duplicate['id'] == role
    assert client.post('/api/workflow/postings', json=payload).status_code == 409
    with db.db_cursor() as cur:
        cur.execute("INSERT INTO jobber.application(role_instance_id,status) VALUES (%s,'submitted') RETURNING id", (role,))
        app_id = str(cur.fetchone()['id'])
    update = {**payload, 'action': 'update', 'existing_id': role, 'expected_revision': duplicate['revision'], 'selected_changes': [c['index'] for c in duplicate['changes']]}
    assert client.post('/api/workflow/postings', json=update).status_code == 200
    assert client.post('/api/workflow/postings', json=update).status_code == 409
    current = client.get(f'/api/workflow/roles/{role}').json()['role']
    assert current['source_document_text'] == new
    assert current['posting_date'] == '2026-11-29'
    duplicate = client.post('/api/workflow/duplicates', json=payload).json()[0]
    replacement = client.post('/api/workflow/postings', json={**payload, 'text': 'New role\nEntirely replaced content.', 'posting_date': None, 'action': 'replace', 'existing_id': role, 'expected_revision': duplicate['revision']})
    assert replacement.status_code == 200, replacement.text
    with db.db_cursor() as cur:
        cur.execute('SELECT role_instance_id FROM jobber.application WHERE id=%s', (app_id,))
        assert str(cur.fetchone()['role_instance_id']) == role
        cur.execute('SELECT count(*) AS n FROM jobber.role_source_revision WHERE role_instance_id=%s', (role,))
        assert cur.fetchone()['n'] == 2


def test_selected_merge_preserves_unselected_text():
    old, new = 'title\nold one\nunchanged\nold two', 'title\nnew one\nunchanged\nnew two'
    diff = workflow.changes(old, new)
    assert workflow.merge_changes(old, new, [diff[0]['index']]) == 'title\nnew one\nunchanged\nold two'


def test_analysis_failure_keeps_posting_and_accept_all_is_idempotent(client, monkeypatch):
    role = save(client)
    def fail(**kwargs):
        raise AIProviderError('offline')
    monkeypatch.setattr(workflow, 'run_json_task', fail)
    assert client.post(f'/api/workflow/roles/{role}/analyse').status_code == 502
    assert client.get(f'/api/workflow/roles/{role}').json()['role']['source_document_text'] == TEXT
    monkeypatch.setattr(workflow, 'run_json_task', lambda **kwargs: result(analysed()))
    response = client.post(f'/api/workflow/roles/{role}/analyse')
    assert response.status_code == 200, response.text
    with db.db_cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM jobber.extraction_run WHERE task='job_posting_extract' AND result_role_instance_id=%s", (role,))
        assert cur.fetchone()['n'] == 1
    assert client.post(f'/api/workflow/roles/{role}/analyse').status_code == 200
    for _ in range(2):
        response = client.post(f'/api/workflow/roles/{role}/accept-terms')
        assert response.status_code == 200, response.text
    assert all(t['accepted'] for t in client.get(f'/api/workflow/roles/{role}').json()['terms'])
    terms = client.get(f'/api/workflow/roles/{role}').json()['terms']
    assert client.post(f'/api/workflow/roles/{role}/analyse?force=true').status_code == 200
    assert client.get(f'/api/workflow/roles/{role}').json()['terms'] == terms


def test_cv_without_preparation_gates_is_grounded_versioned_and_downloadable(client, monkeypatch):
    role = save(client)
    with db.db_cursor() as cur:
        cur.execute("INSERT INTO profile360.episodes(title,organisation,start_date,end_date,responsibilities,status) VALUES ('Actuary','Previous Co','2020-01-01','2024-01-01','Led reporting under senior governance','active') RETURNING id")
        episode = str(cur.fetchone()['id'])
        cur.execute("INSERT INTO profile360.claims(episode_id,claim_text) VALUES (%s,'Explained valuation movements to senior stakeholders under senior governance')", (episode,))
        cur.execute("INSERT INTO jobber.application(role_instance_id,status) VALUES (%s,'preparing') RETURNING id", (role,))
        app_id = str(cur.fetchone()['id'])
    def task(**kwargs):
        if kwargs['task'] == 'role_brief':
            return result(analysed())
        assert 'ROLE BRIEF' in kwargs['user_input']
        return result(workflow.StoryPlan(emphasis='Explain reporting judgement', stories=[workflow.Story(requirement_id='D1R1', narrative='Explained valuation movements under senior governance.', relevance='Communicates the drivers of results.', source_refs=['C001'])]))
    monkeypatch.setattr(workflow, 'run_json_task', task)
    def write(**kwargs):
        assert 'EDITORIAL PLAN' in kwargs['user_input']
        block = {'text': 'Explained valuation movements to senior stakeholders under senior governance.', 'source_refs': ['C001']}
        return result(CVWritingGeneration(profile_summary=block, experience_bullets=[block], skills=[], qualifications=[]), 'application_cv.md')
    monkeypatch.setattr(artifacts, 'run_json_task', write)
    response = client.post(f'/api/workflow/applications/{app_id}/cv', json={})
    assert response.status_code == 200, response.text
    cv = response.json()
    assert cv['content']['experience'][0]['episode_id'] == episode
    assert cv['content']['experience'][0]['organisation'] == 'Previous Co'
    assert cv['plan']['stories'][0]['employment_episode_id'] == episode
    assert client.post(f'/api/workflow/applications/{app_id}/cv', json={}).status_code == 409
    with db.db_cursor() as cur:
        cur.execute("UPDATE profile360.episodes SET organisation='Changed later' WHERE id=%s", (episode,))
    versions = client.get(f'/api/workflow/applications/{app_id}').json()['versions']
    assert versions[0]['content']['experience'][0]['organisation'] == 'Previous Co'
    for format in ('docx', 'pdf'):
        response = client.get(f"/api/workflow/cv/{cv['id']}/download?format={format}&name=Example%20Applicant")
        assert response.status_code == 200, response.text
        if format == 'docx':
            text = '\n'.join(p.text for p in Document(io.BytesIO(response.content)).paragraphs)
        else:
            text = '\n'.join(p.extract_text() for p in PdfReader(io.BytesIO(response.content)).pages)
        assert 'Previous Co' in text and 'Example Applicant' in text
        assert 'C001' not in text and 'profile_claim:' not in text


def test_invalid_quote_does_not_overwrite_saved_role(client, monkeypatch):
    role = save(client)
    output = analysed()
    output.brief.dimensions[0].source_quotes = ['This was never in the advert']
    monkeypatch.setattr(workflow, 'run_json_task', lambda **kw: result(output))
    assert client.post(f'/api/workflow/roles/{role}/analyse').status_code == 422
    assert client.get(f'/api/workflow/roles/{role}').json()['brief'] is None
    output.is_job_posting = False
    assert client.post(f'/api/workflow/roles/{role}/analyse').status_code == 422


def test_story_plan_rejects_mixed_employers_and_invented_requirements(client):
    role = save(client)
    with db.db_cursor() as cur:
        for organisation in ('First employer', 'Second employer'):
            cur.execute("INSERT INTO profile360.episodes(title,organisation,start_date,responsibilities) VALUES ('Actuary',%s,'2020-01-01','Prepared reporting') RETURNING id", (organisation,))
            episode = cur.fetchone()['id']
            cur.execute("INSERT INTO profile360.claims(episode_id,claim_text) VALUES (%s,'Prepared and explained reporting')", (episode,))
        cur.execute("INSERT INTO jobber.application(role_instance_id,status) VALUES (%s,'preparing') RETURNING id", (role,))
        ctx = workflow.cv_context(cur, str(cur.fetchone()['id']))
    story = workflow.Story(requirement_id='D1R1', narrative='Prepared reporting', relevance='Relevant', source_refs=['C001', 'C002'])
    plan = workflow.StoryPlan(emphasis='Reporting', stories=[story])
    with pytest.raises(HTTPException, match='mixes employers'):
        workflow.validate_plan(plan, ctx, analysed().brief.model_dump())
    story.source_refs = ['C001']
    story.requirement_id = 'D99R99'
    with pytest.raises(HTTPException, match='absent from this posting'):
        workflow.validate_plan(plan, ctx, analysed().brief.model_dump())


def test_public_fetch_revalidates_redirect_address(monkeypatch):
    from app import posting_url
    addresses = iter(['93.184.216.34', '127.0.0.1'])
    monkeypatch.setattr('socket.getaddrinfo', lambda *a, **kw: [(2, 1, 6, '', (next(addresses), 80))])
    connections = []
    def connect(address, **kwargs):
        connections.append(address)
        return SimpleNamespace(close=lambda: None)
    monkeypatch.setattr('socket.create_connection', connect)
    response = SimpleNamespace(status=302, getheader=lambda name: 'http://internal.example/private')
    monkeypatch.setattr(posting_url.http.client, 'HTTPConnection', lambda *a, **kw: SimpleNamespace(sock=None, request=lambda *a, **kw: None, getresponse=lambda: response, close=lambda: None))
    with pytest.raises(ValueError, match='not a public'):
        posting_url.fetch_posting('http://jobs.example/role')
    assert connections == [('93.184.216.34', 80)]
