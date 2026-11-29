import { useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { api, req } from '../lib/api'
import { post, workflowError } from '../lib/simpleWorkflow'

type Difference = { index: number; kind: string; before: string; after: string }
type Duplicate = { id: string; title: string; organisation: string | null; posting_date: string | null; revision: string; reason: string; changes: Difference[] }

export default function SimpleImport() {
  const navigate = useNavigate()
  const [text, setText] = useState(''), [url, setUrl] = useState(''), [date, setDate] = useState('')
  const [busy, setBusy] = useState(''), [error, setError] = useState(''), [saved, setSaved] = useState('')
  const [matches, setMatches] = useState<Duplicate[]>([]), [chosen, setChosen] = useState<Duplicate | null>(null)
  const [selected, setSelected] = useState<number[]>([]), [wantCV, setWantCV] = useState(false)
  const [incoming, setIncoming] = useState('')
  const payload = (body: string) => ({ text: body, source_url: url || null, posting_date: date || null })
  async function finish(roleId: string, cv: boolean) {
    setSaved(roleId); setBusy('Identifying requirements and likely hiring priorities…')
    await post(`/roles/${roleId}/analyse`)
    if (cv) {
      const app = await req<{ id: string }>('/applications', { method: 'POST', body: JSON.stringify({ role_instance_id: roleId }) })
      navigate(`/applications/${app.id}/write`, { state: { generate: true } })
    } else navigate(`/roles/${roleId}`)
  }
  async function start(cv: boolean) {
    setError(''); setWantCV(cv); setBusy('Reading the posting…')
    try {
      let body = text.trim()
      if (!body && url.trim()) { body = (await post<{ text: string }>('/fetch', { url })).text; setText(body) }
      if (!body) throw new Error('Add a posting URL, paste text or upload a PDF.')
      setIncoming(body); setBusy('Checking for duplicates…')
      const found = await post<Duplicate[]>('/duplicates', payload(body))
      setMatches(found)
      if (found.length) { setChosen(found[0]); setSelected(found[0].changes.map(c => c.index)); return }
      const role = await post<{ id: string }>('/postings', payload(body))
      await finish(role.id, cv)
    } catch (e) { setError(workflowError(e)) } finally { setBusy('') }
  }
  async function resolve(action: 'update' | 'replace') {
    if (!chosen) return
    setBusy('Saving posting…'); setError('')
    try {
      const role = await post<{ id: string }>('/postings', { ...payload(incoming), action, existing_id: chosen.id, expected_revision: chosen.revision, selected_changes: selected })
      setMatches([]); setChosen(null); await finish(role.id, wantCV)
    } catch (e) { setError(workflowError(e)) } finally { setBusy('') }
  }
  return <div className="simple-workflow">
    <h1>Add a posting</h1><p>Bring in a role, match it to your experience and get a first CV draft. No preparation checklist.</p>
    {error && <p role="alert" className="card">{error}</p>}
    {busy && <p role="status">{busy}</p>}
    {saved ? <section className="card"><p>Your posting has been saved.</p><Link to={`/roles/${saved}`}>Open saved role</Link> <button disabled={!!busy} onClick={async () => { setError(''); try { await finish(saved, wantCV) } catch (e) { setError(String(e)) } finally { setBusy('') } }}>Retry analysis and continue</button></section> : <>
      <fieldset disabled={!!busy || !!chosen} className="card">
        <label>Source URL<input type="url" value={url} onChange={e => setUrl(e.target.value)} placeholder="https://…" /></label>
        <label>Posting text<textarea rows={10} value={text} onChange={e => setText(e.target.value)} placeholder="Optional when the link can be read" /></label>
        <label>Or upload a PDF<input type="file" accept="application/pdf,.pdf" onChange={async e => { const file = e.target.files?.[0]; if (!file) return; setBusy('Reading PDF…'); setError(''); try { setText((await api.extractPdfText(file)).text) } catch (err) { setError(String(err)) } finally { setBusy('') } }} /></label>
        <label>Posting date, if known<input type="date" value={date} onChange={e => setDate(e.target.value)} /></label>
        <div className="actions"><button className="primary" onClick={() => start(true)}>Import and draft CV</button><button onClick={() => start(false)}>One-step AI import</button></div>
      </fieldset>
      {chosen && <section className="card"><h2>This posting may already exist</h2><p>{chosen.reason}. Compare changes, replace the posting, or discard this new copy.</p>
        {matches.length > 1 && <label>Existing posting<select value={chosen.id} onChange={e => { const d = matches.find(m => m.id === e.target.value)!; setChosen(d); setSelected(d.changes.map(c => c.index)) }}>{matches.map(m => <option key={m.id} value={m.id}>{m.title} · {m.organisation}</option>)}</select></label>}
        <p><Link to={`/roles/${chosen.id}`}>{chosen.title}</Link> · {chosen.organisation}</p>
        <p>Posting date: {chosen.posting_date || 'Not recorded'} → {date || 'Keep existing when updating; clear when replacing'}</p>
        {!chosen.changes.length && <p>No text differences.</p>}
        {chosen.changes.map(c => <div key={c.index} className="posting-diff"><label><input type="checkbox" checked={selected.includes(c.index)} onChange={e => setSelected(e.target.checked ? [...selected, c.index] : selected.filter(i => i !== c.index))} /> Merge this difference</label><div><pre>{c.before || '(No previous text)'}</pre><pre>{c.after || '(Remove this text)'}</pre></div></div>)}
        <div className="actions"><button disabled={!!busy} onClick={() => resolve('update')}>Update with selected changes</button><button disabled={!!busy} onClick={() => resolve('replace')}>Replace entire posting</button><button disabled={!!busy} onClick={() => navigate(`/roles/${chosen.id}`)}>Discard new copy</button></div>
        <button disabled={!!busy} onClick={() => { setChosen(null); setMatches([]) }}>Back to input</button>
      </section>}
    </>}
    <p><Link to="/import/advanced">Advanced and bulk import</Link></p>
  </div>
}
