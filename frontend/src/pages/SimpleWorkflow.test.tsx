import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { api, req } from '../lib/api'
import SimpleImport from './SimpleImport'
import ApplicationWriting from './ApplicationWriting'
import RoleBriefPanel from '../components/RoleBriefPanel'

vi.mock('../lib/api', () => ({ req: vi.fn(), api: { extractPdfText: vi.fn() } }))
afterEach(() => { cleanup(); vi.resetAllMocks() })

const brief = { purpose: 'Deliver reliable reporting', dimensions: [{ name: 'Technical delivery', requirements: ['Explain results'], source_quotes: ['Explain results'] }], hiring_priorities: [{ priority: 'Clear decisions', reasoning: 'Stakeholders need clear results', basis: 'inferred', source_quote: 'Explain results' }], career_pathways: [{ role: 'Head of valuation', route: 'progression', how_this_role_helps: 'Builds judgement', still_needed: 'Broader leadership' }] }
const version = { id: 'cv', created_at: '2026-11-29T10:00:00Z', origin: 'ai', plan: null, content: { profile_summary: { text: 'Experienced actuary', source_refs: [] }, experience: [{ episode_id: 'episode', title: 'Actuary', organisation: 'Past Employer', start_date: '2020-01-01', end_date: '2024-01-01', bullets: [{ text: 'Explained movements under senior governance.', source_refs: [] }] }], skills: [], qualifications: [], omissions_or_cautions: [] } }
const application = { id: 'app', role_instance_id: 'role', title: 'Valuation Actuary', organisation: 'Insurer' }
function setup() { render(<MemoryRouter initialEntries={['/import']}><Routes><Route path="/import" element={<SimpleImport />} /><Route path="/roles/:id" element={<div>Saved role</div>} /><Route path="/applications/:id/write" element={<ApplicationWriting />} /></Routes></MemoryRouter>) }

describe('direct posting to CV workflow', () => {
  it('shows every kernel axis in a comparison table with test questions', async () => {
    const dimensions = Array.from({ length: 8 }, (_, i) => ({ name: `Axis ${i + 1}`, requirements: [`Requirement ${i + 1}`], source_quotes: [], test_question: `Can you demonstrate skill ${i + 1}?` }))
    vi.mocked(req).mockResolvedValue({ role: { id: 'role' }, brief: { ...brief, dimensions }, terms: [] })
    render(<RoleBriefPanel roleId="role" />)
    const table = await screen.findByRole('table', { name: 'Independent requirements of this role' })
    expect(table.querySelectorAll('tbody tr')).toHaveLength(8)
    expect(screen.getByRole('columnheader', { name: 'Test question' })).toBeTruthy()
    expect(screen.getByText('Can you demonstrate skill 8?')).toBeTruthy()
    expect(screen.queryByText('Refresh role analysis to add test questions to this saved analysis.')).toBeNull()
  })

  it('renders old saved kernels without inventing test questions', async () => {
    vi.mocked(req).mockResolvedValue({ role: { id: 'role' }, brief, terms: [] })
    render(<RoleBriefPanel roleId="role" />)
    expect(await screen.findByRole('table')).toBeTruthy()
    expect(screen.getByText('Refresh role analysis to add test questions to this saved analysis.')).toBeTruthy()
  })
  it('refreshes existing analysis and displays unverified pay warnings', async () => {
    vi.mocked(req).mockResolvedValue({ role: { id: 'role' }, brief: { ...brief, import_warnings: ['Pay details could not be verified'] }, terms: [] })
    render(<RoleBriefPanel roleId="role" />)
    fireEvent.click(await screen.findByText('Refresh role analysis'))
    await waitFor(() => expect(req).toHaveBeenCalledWith('/workflow/roles/role/analyse?force=true', expect.objectContaining({ method: 'POST' })))
    expect((await screen.findByRole('alert')).textContent).toContain('Pay details could not be verified')
  })
  it('fetches a URL, saves and analyses once, then automatically writes a CV without a checklist', async () => {
    let generated = false
    vi.mocked(req).mockImplementation(async (path, opts) => {
      if (path === '/workflow/fetch') return { text: 'Readable job posting' } as never
      if (path === '/workflow/duplicates') return [] as never
      if (path === '/workflow/postings') return { id: 'role' } as never
      if (path === '/workflow/roles/role/analyse') return brief as never
      if (path === '/applications') return { id: 'app' } as never
      if (path === '/workflow/roles/role') return { role: { id: 'role' }, brief, terms: [] } as never
      if (path === '/workflow/applications/app/cv') { generated = true; expect(JSON.parse(String(opts?.body))).toEqual({ guidance: '', previous_id: null }); return version as never }
      if (path === '/workflow/applications/app') return { application, versions: generated ? [version] : [] } as never
      throw new Error(path)
    })
    setup()
    fireEvent.change(screen.getByLabelText('Source URL'), { target: { value: 'https://example.com/job' } })
    fireEvent.click(screen.getByText('Import and draft CV'))
    expect(await screen.findByText('Explained movements under senior governance.')).toBeTruthy()
    expect(screen.getByText('Download Word').getAttribute('href')).toContain('/api/workflow/cv/cv/download')
    expect(vi.mocked(req).mock.calls.filter(([path]) => path === '/workflow/applications/app/cv')).toHaveLength(1)
  })

  it('shows duplicate differences and only sends the selected merge changes', async () => {
    vi.mocked(req).mockImplementation(async path => {
      if (path === '/workflow/duplicates') return [{ id: 'role', title: 'Old role', revision: 'rev', reason: 'Same URL', changes: [{ index: 1, before: 'Old duty', after: 'New duty' }, { index: 3, before: 'Old hours', after: 'New hours' }] }] as never
      if (path === '/workflow/postings') return { id: 'role' } as never
      if (path.endsWith('/analyse')) return brief as never
      throw new Error(path)
    })
    setup()
    fireEvent.change(screen.getByLabelText('Posting text'), { target: { value: 'Changed job posting' } })
    fireEvent.click(screen.getByText('One-step AI import'))
    expect(await screen.findByText('New duty')).toBeTruthy()
    fireEvent.click(screen.getAllByLabelText('Merge this difference')[1])
    fireEvent.click(screen.getByText('Update with selected changes'))
    await screen.findByText('Saved role')
    const call = vi.mocked(req).mock.calls.find(([path]) => path === '/workflow/postings')
    expect(JSON.parse(String(call?.[1]?.body))).toMatchObject({ action: 'update', selected_changes: [1], existing_id: 'role', expected_revision: 'rev' })
  })

  it('keeps a saved posting accessible after AI failure and retries without creating another role', async () => {
    vi.mocked(req).mockImplementation(async path => {
      if (path === '/workflow/duplicates') return [] as never
      if (path === '/workflow/postings') return { id: 'role' } as never
      throw new Error('AI temporarily unavailable')
    })
    setup(); fireEvent.change(screen.getByLabelText('Posting text'), { target: { value: 'Job posting' } }); fireEvent.click(screen.getByText('One-step AI import'))
    expect(await screen.findByText('Open saved role')).toBeTruthy()
    expect(await screen.findByRole('alert')).toBeTruthy()
    fireEvent.click(screen.getByText('Retry analysis and continue'))
    await waitFor(() => expect(vi.mocked(req).mock.calls.filter(([p]) => p.endsWith('/analyse'))).toHaveLength(2))
    expect(vi.mocked(req).mock.calls.filter(([p]) => p === '/workflow/postings')).toHaveLength(1)
  })

  it('reports an unreadable URL and does not save a blank role', async () => {
    vi.mocked(req).mockRejectedValue(new Error('This link could not be read. Paste the posting text.'))
    setup(); fireEvent.change(screen.getByLabelText('Source URL'), { target: { value: 'https://example.com/job' } }); fireEvent.click(screen.getByText('One-step AI import'))
    expect((await screen.findByRole('alert')).textContent).toContain('could not be read')
    expect(vi.mocked(req).mock.calls).toHaveLength(1)
  })

  it('extracts a PDF through the same import path', async () => {
    vi.mocked(api.extractPdfText).mockResolvedValue({ text: 'Extracted posting' })
    setup(); fireEvent.change(screen.getByLabelText('Or upload a PDF'), { target: { files: [new File(['test'], 'job.pdf')] } })
    await waitFor(() => expect((screen.getByLabelText('Posting text') as HTMLTextAreaElement).value).toBe('Extracted posting'))
  })

  it('shows outward career pathways and offers accept-all terminology as optional', async () => {
    vi.mocked(req).mockResolvedValue({ role: { id: 'role' }, brief, terms: [{ id: 'term', surface_form: 'Valuation', accepted: false }] })
    render(<RoleBriefPanel roleId="role" />)
    expect(await screen.findByText('Head of valuation')).toBeTruthy()
    fireEvent.click(screen.getByText('Accept all terminology'))
    await waitFor(() => expect(req).toHaveBeenCalledWith('/workflow/roles/role/accept-terms', expect.objectContaining({ method: 'POST' })))
  })
})
