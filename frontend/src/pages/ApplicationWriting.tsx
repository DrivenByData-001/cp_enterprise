import { useEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useParams } from 'react-router-dom'
import { req } from '../lib/api'
import { post, workflowError, type ApplicationWriting as WritingData, type Version } from '../lib/simpleWorkflow'
import RoleBriefPanel from '../components/RoleBriefPanel'

export default function ApplicationWriting() {
  const { id } = useParams<{ id: string }>()
  const location = useLocation(), navigate = useNavigate()
  const [data, setData] = useState<WritingData | null>(null), [selected, setSelected] = useState('')
  const [guidance, setGuidance] = useState(''), [busy, setBusy] = useState(false), [error, setError] = useState('')
  const [name, setName] = useState(''), [contact, setContact] = useState('')
  const started = useRef(false)
  const current = data?.versions.find(v => v.id === selected) || data?.versions[0]
  async function generate(previousId?: string) {
    setBusy(true); setError('')
    try {
      const version = await post<Version>(`/applications/${id}/cv`, { guidance, previous_id: previousId || null })
      const refreshed = await req<WritingData>(`/workflow/applications/${id}`)
      setData(refreshed); setSelected(version.id)
    } catch (e) { setError(workflowError(e)) } finally { setBusy(false) }
  }
  useEffect(() => {
    let active = true
    req<WritingData>(`/workflow/applications/${id}`).then(d => {
      if (!active) return
      setData(d)
      if (location.state?.generate && !started.current) {
        started.current = true; navigate(location.pathname, { replace: true, state: {} })
        if (!d.versions.length) void generate()
      }
    }).catch(e => { if (active) setError(String(e)) })
    return () => { active = false }
    // Each application loads once; generation is an explicit action.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id])
  const download = (format: string) => `/api/workflow/cv/${current?.id}/download?${new URLSearchParams({ format, name, contact })}`
  return <div className="simple-workflow">
    <p><Link to="/applications">Applications</Link> / <Link to={`/applications/${id}`}>Tracking and notes</Link></p>
    <h1>{data?.application.title || 'Your application'}</h1><p>{data?.application.organisation}</p>
    {error && <p role="alert" className="card">{error}</p>}
    <section className="card"><h2>{current ? 'Refine your CV' : 'Write your CV'}</h2>
      <p>We identify what matters to the hiring manager, find relevant stories across your career, then write each employment episode in chronological order.</p>
      <label>Anything to emphasise or change? <span className="muted">Optional</span><textarea rows={3} value={guidance} maxLength={8000} onChange={e => setGuidance(e.target.value)} placeholder="For example: give more space to valuation judgement and stakeholder communication." /></label>
      <button className="primary" disabled={busy || !data} onClick={() => generate(data?.versions.find(v => v.status === 'draft' || v.status === 'active')?.id)}>{busy ? 'Matching career stories and writing your CV…' : current ? 'Revise the latest CV' : 'Draft my CV'}</button>
      {busy && <p role="status">This can take a few minutes. There are no further approvals to complete. Your previous version stays available.</p>}
    </section>
    {current && <>
      <div className="actions"><label>Saved version<select value={current.id} onChange={e => setSelected(e.target.value)}>{data?.versions.map((v, i) => <option key={v.id} value={v.id}>Version {data.versions.length - i} · {new Date(v.created_at).toLocaleString()}</option>)}</select></label></div>
      <article className="card cv-preview"><h2>Profile</h2><p>{current.content.profile_summary.text}</p><h2>Professional experience</h2>{current.content.experience.map(e => <section key={e.episode_id}><h3>{e.title} · {e.organisation}</h3><p className="muted">{e.start_date || 'Date not recorded'} – {e.end_date || 'Present'}</p>{e.bullets.length ? <ul>{e.bullets.map((b, i) => <li key={i}>{b.text}</li>)}</ul> : <p className="muted">No supported bullet selected for this episode.</p>}</section>)}
        {!!current.content.skills.length && <><h2>Core capabilities</h2><ul>{current.content.skills.map((s, i) => <li key={i}>{s.text}</li>)}</ul></>}
        {!!current.content.qualifications.length && <><h2>Qualifications</h2><ul>{current.content.qualifications.map((s, i) => <li key={i}>{s.text}</li>)}</ul></>}
      </article>
      {!![...(current.content.review_warnings || []), ...current.content.omissions_or_cautions].length && <details className="card"><summary>Points to check</summary><ul>{[...(current.content.review_warnings || []), ...current.content.omissions_or_cautions].map((s, i) => <li key={i}>{s}</li>)}</ul></details>}
      <section className="card"><h2>Download this version</h2><p>Review the draft before submitting. Word lets you make final edits directly.</p><label>Name for the header<input value={name} maxLength={200} onChange={e => setName(e.target.value)} /></label><label>Contact line<input value={contact} maxLength={500} onChange={e => setContact(e.target.value)} /></label><div className="actions"><a className="button primary" href={download('docx')}>Download Word</a><a className="button" href={download('pdf')}>Download PDF</a></div></section>
      {current.plan && <details className="card"><summary>How your experience addresses the role</summary><p>{current.plan.emphasis}</p>{current.plan.stories.map((s, i) => <div key={i}><h3>{s.requirement}</h3><p className="muted">{current.content.experience.find(e => e.episode_id === s.employment_episode_id)?.organisation}</p><p>{s.narrative}</p><p>{s.relevance}</p></div>)}{!!current.plan.questions.length && <><h3>Useful details you could add later</h3><ul>{current.plan.questions.map((q, i) => <li key={i}>{q}</li>)}</ul></>}</details>}
    </>}
    {data && <RoleBriefPanel roleId={data.application.role_instance_id} />}
  </div>
}
