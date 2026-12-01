import { useEffect, useState } from 'react'
import { req } from '../lib/api'
import { post, workflowError, type RoleBrief } from '../lib/simpleWorkflow'
import './RoleBriefPanel.css'

export default function RoleBriefPanel({ roleId }: { roleId: string }) {
  const [data, setData] = useState<RoleBrief | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const refresh = () => req<RoleBrief>(`/workflow/roles/${roleId}`).then(setData)
  useEffect(() => { let active = true; req<RoleBrief>(`/workflow/roles/${roleId}`).then(d => { if (active) setData(d) }).catch(e => { if (active) setError(String(e)) }); return () => { active = false } }, [roleId])
  async function run(action: string) {
    setBusy(true); setError('')
    try { await post(`/roles/${roleId}/${action}`); await refresh() } catch (e) { setError(workflowError(e)) } finally { setBusy(false) }
  }
  return <section className="card">
    <h2>Understand this role</h2>
    {error && <p role="alert">{error}</p>}
    {!data?.brief ? <><p>See the main requirements, likely hiring priorities and potential next career moves.</p><button disabled={busy} onClick={() => run('analyse')}>{busy ? 'Reading the role…' : 'Analyse role'}</button></> : <>
      <p>{data.brief.purpose}</p>
      {data.brief.import_warnings?.map((warning, i) => <p role="alert" key={i}>{warning}</p>)}
      <button disabled={busy} onClick={() => run('analyse?force=true')}>{busy ? 'Reading the role…' : 'Refresh role analysis'}</button>
      <details><summary>Likely hiring priorities</summary>{data.brief.hiring_priorities.map((p, i) => <div key={i}><h3>{p.priority} <small>({p.basis})</small></h3><p>{p.reasoning}</p><blockquote>{p.source_quote}</blockquote></div>)}</details>
      <details open><summary>Role kernel · {data.brief.dimensions.length} {data.brief.dimensions.length === 1 ? 'axis' : 'axes'}</summary>
        {data.brief.dimensions.some(d => !d.test_question) && <p className="muted">Refresh role analysis to add test questions to this saved analysis.</p>}
        <div className="role-kernel-scroll" role="region" aria-label="Role kernel" tabIndex={0}>
          <table className="role-kernel-table">
            <caption>Independent requirements of this role</caption>
            <thead><tr><th scope="col">#</th><th scope="col">Axis</th><th scope="col">What it covers</th><th scope="col">Test question</th></tr></thead>
            <tbody>{data.brief.dimensions.map((d, i) => <tr key={i}>
              <td>{i + 1}</td><th scope="row">{d.name}</th>
              <td><ul>{d.requirements.map((r, j) => <li key={j}>{r}</li>)}</ul></td>
              <td>{d.test_question || '—'}</td>
            </tr>)}</tbody>
          </table>
        </div>
      </details>
      <details><summary>Where this role could lead</summary><p className="muted">Possible pathways inferred from the role, rather than promised promotions.</p>{data.brief.career_pathways.map((p, i) => <div key={i}><h3>{p.role} <small>({p.route})</small></h3><p>{p.how_this_role_helps}</p><p><strong>To make the move:</strong> {p.still_needed}</p></div>)}{!data.brief.career_pathways.length && <p>No specific pathway identified.</p>}</details>
      <details><summary>Terminology ({data.terms.length}) · optional</summary><p>These terms help compare language across postings. Reviewing them does not hold up your CV.</p><p>{data.terms.map(t => t.surface_form).join(' · ')}</p><button disabled={busy || data.terms.every(t => t.accepted)} onClick={() => run('accept-terms')}>{data.terms.every(t => t.accepted) ? 'All terms accepted' : 'Accept all terminology'}</button></details>
    </>}
  </section>
}
