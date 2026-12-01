import { req } from './api'
export function workflowError(error: unknown): string {
  const message = error instanceof Error ? error.message : String(error)
  const start = message.indexOf('{')
  if (start >= 0) {
    try { const body = JSON.parse(message.slice(start)); if (typeof body.detail === 'string') return body.detail } catch { /* use the readable original below */ }
  }
  return message
}
export const post = <T,>(path: string, data: unknown = {}) => req<T>(`/workflow${path}`, { method: 'POST', body: JSON.stringify(data) })
export type Brief = {
  purpose: string
  import_warnings?: string[]
  dimensions: { name: string; requirements: string[]; source_quotes: string[]; test_question?: string | null }[]
  hiring_priorities: { priority: string; reasoning: string; basis: string; source_quote: string }[]
  career_pathways: { role: string; route: string; how_this_role_helps: string; still_needed: string }[]
}
export type RoleBrief = { role: { id: string; title: string; organisation: string | null }; brief: Brief | null; terms: { id: string; surface_form: string; accepted: boolean }[] }
export type Block = { text: string; source_refs: string[] }
export type CV = {
  profile_summary: Block
  experience: { episode_id: string; title: string; organisation: string; start_date: string | null; end_date: string | null; bullets: Block[] }[]
  skills: Block[]; qualifications: Block[]; review_warnings?: string[]; omissions_or_cautions: string[]
}
export type Plan = { emphasis: string; stories: { requirement: string; narrative: string; relevance: string; employment_episode_id: string }[]; questions: string[] }
export type Version = { id: string; content: CV; plan: Plan | null; created_at: string; origin: string; status: string }
export type ApplicationWriting = { application: { id: string; role_instance_id: string; title: string; organisation: string }; versions: Version[] }
