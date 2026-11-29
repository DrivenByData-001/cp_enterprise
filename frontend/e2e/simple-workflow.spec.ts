import { expect, test } from '@playwright/test'

test('a posting URL reaches a readable CV without preparation gates', async ({ page }) => {
  let generated = false
  const brief = { purpose: 'Lead valuation reporting and explain results to decision makers.', dimensions: [{ name: 'Reporting and judgement', requirements: ['Explain valuation movements'], source_quotes: ['Explain valuation movements'] }], hiring_priorities: [{ priority: 'Reliable decisions', reasoning: 'The role connects technical results to senior decisions.', basis: 'inferred', source_quote: 'Explain valuation movements' }], career_pathways: [{ role: 'Head of valuation', route: 'progression', how_this_role_helps: 'Develops reporting judgement and stakeholder trust.', still_needed: 'Broader people leadership and responsibility.' }] }
  const version = { id: 'cv', status: 'draft', created_at: '2026-11-29T10:00:00Z', origin: 'ai', plan: { emphasis: 'Lead with reporting judgement and communication.', questions: [], stories: [{ requirement: 'Explain valuation movements', narrative: 'Explained valuation movements under senior governance.', relevance: 'Supports informed decisions.', employment_episode_id: 'episode' }] }, content: { profile_summary: { text: 'Actuary experienced in valuation reporting and communicating the drivers of results.', source_refs: [] }, experience: [{ episode_id: 'episode', title: 'Valuation Actuary', organisation: 'Example Assurance', start_date: '2020-01-01', end_date: '2024-01-01', bullets: [{ text: 'Investigated valuation movements, connected technical drivers to business context and explained the findings to senior stakeholders under senior governance.', source_refs: [] }] }], skills: [{ text: 'Valuation reporting and stakeholder communication', source_refs: [] }], qualifications: [], omissions_or_cautions: [] } }
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname
    let json: unknown
    if (path === '/api/auth/status') json = { authenticated: true }
    else if (path === '/api/workflow/fetch') json = { text: 'Valuation Actuary. Explain valuation movements.' }
    else if (path === '/api/workflow/duplicates') json = []
    else if (path === '/api/workflow/postings') json = { id: 'role' }
    else if (path === '/api/workflow/roles/role/analyse') json = brief
    else if (path === '/api/applications') json = { id: 'app' }
    else if (path === '/api/workflow/applications/app') json = { application: { id: 'app', role_instance_id: 'role', title: 'Senior Valuation Actuary', organisation: 'Example Insurance' }, versions: generated ? [version] : [] }
    else if (path === '/api/workflow/applications/app/cv') { generated = true; json = version }
    else if (path === '/api/workflow/roles/role') json = { role: { id: 'role' }, brief, terms: [{ id: 'term', surface_form: 'Valuation', accepted: false }] }
    else throw new Error(`Unexpected request: ${path}`)
    await route.fulfill({ json })
  })
  await page.goto('/import')
  await page.getByLabel('Source URL').fill('https://example.com/actuary')
  await page.screenshot({ path: 'test-results/simple-import.png', fullPage: true })
  await page.getByRole('button', { name: 'Import and draft CV' }).click()
  await expect(page.getByRole('link', { name: 'Download Word' })).toBeVisible()
  await expect(page).toHaveURL(/\/applications\/app\/write/)
  await expect(page.getByText('Valuation Actuary · Example Assurance')).toBeVisible()
  await page.getByText('Where this role could lead', { exact: true }).click()
  await expect(page.getByRole('heading', { name: 'Head of valuation (progression)' })).toBeVisible()
  await page.screenshot({ path: 'test-results/simple-writing.png', fullPage: true })
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(page.getByRole('link', { name: 'Download Word' })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  await page.screenshot({ path: 'test-results/simple-writing-mobile.png', fullPage: true })
})
