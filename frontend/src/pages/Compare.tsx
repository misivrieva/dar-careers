import { useState, type ReactNode } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { api, salaryText } from '../api/client'
import { Description, MatchWhy } from '../components/JobCard'
import { Empty, ErrorNote, Page, Spinner } from '../components/ui'
import { usePoll } from '../hooks/usePoll'

const SECTIONS = [
  ['positives', 'What appeals to you'],
  ['concerns', 'Concerns'],
  ['questions', 'Questions to ask'],
  ['possible_preferences', 'Possible preferences'],
  ['observations', 'Other observations'],
] as const

type Section = (typeof SECTIONS)[number][0]
type Organised = Record<Section, string[]> & { method: 'llm' | 'rule_based' | 'edited' }
type Note = { text: string; organised: Organised | null; updated_at: string | null; remembered_preferences: string[] }
type Summary = { id: number; title: string; employer: string }
type Role = Summary & {
  salary?: { min: number | null; max: number | null; currency?: string; period?: string }
  workplace_type: string | null
  location: string | null
  remote_eligibility: string | null
  office_days: number | null
  employment_type: string | null
  seniority: string | null
  on_call: boolean | null
  lifecycle: string
  note: Note
  comparison_eligibility?: { status: string; violations: { detail: string }[]; uncertain: { detail: string }[] }
}

const unknown = 'Not stated'
const facts: [string, (role: Role) => ReactNode][] = [
  ['Your requirements', (role) => {
    const fit = role.comparison_eligibility
    if (!fit) return 'Not assessed'
    const evidence = [...fit.violations, ...fit.uncertain]
    const label = fit.status === 'eligible' ? 'Meets stated requirements' : fit.violations.length ? 'Doesn’t meet all requirements' : 'Needs confirmation'
    return <><span className="font-medium">{label}</span>
      {!!evidence.length && <ul className="mt-1 space-y-1 text-xs">{evidence.map(({ detail }, index) => <li key={index}>{detail}</li>)}</ul>}
    </>
  }],
  ['Salary', (role) => {
    const salary = salaryText(role.salary)
    return salary ? `${salary}${role.salary?.period && role.salary.period !== 'annual' ? ` / ${role.salary.period}` : ''}` : 'Not disclosed'
  }],
  ['Location', (role) => role.location || unknown],
  ['Work style', (role) => {
    const style = { remote: 'Remote', hybrid: 'Hybrid', onsite: 'Office-based' }[role.workplace_type ?? '']
    return [style, role.remote_eligibility].filter(Boolean).join(' · ') || unknown
  }],
  ['Office days per week', (role) => role.office_days ?? unknown],
  ['Employment type', (role) => role.employment_type?.replaceAll('_', ' ') || unknown],
  ['Seniority', (role) => role.seniority || unknown],
  ['On-call', (role) => role.on_call == null ? unknown : role.on_call ? 'Yes' : 'No'],
]

export default function Compare() {
  const [params, setParams] = useSearchParams()
  const left = params.get('left') ?? ''
  const right = params.get('right') ?? ''
  const options = usePoll<Summary[]>(async (signal) => {
    const [saved, shortlist] = await Promise.all([
      api.get<{ jobs: Summary[] }>('/jobs?decision=saved', signal),
      api.get<{ jobs: Summary[] }>('/jobs?decision=yes', signal),
    ])
    return [...new Map([...saved.jobs, ...shortlist.jobs].map((role) => [role.id, role])).values()]
  }, 0, () => false)
  const comparison = usePoll<{ roles: Role[] } | null>((signal) => {
    if (!left) return Promise.resolve(null)
    const query = new URLSearchParams({ left })
    if (right && right !== left) query.set('right', right)
    return api.get(`/jobs/compare?${query}`, signal)
  }, 0, () => false, `${left}:${right}`)

  const roles = comparison.data?.roles ?? []
  const candidates = [...new Map([...(options.data ?? []), ...roles].map((role) => [String(role.id), role])).entries()]

  function select(side: 'left' | 'right', id: string) {
    const nextLeft = side === 'left' ? id : left
    const nextRight = side === 'right' ? id : right
    const next = new URLSearchParams()
    if (nextLeft) {
      next.set('left', nextLeft)
      if (nextRight && nextRight !== nextLeft) next.set('right', nextRight)
    } else if (nextRight) {
      next.set('left', nextRight)
    }
    setParams(next)
  }

  function rolePicker(side: 'left' | 'right', value: string, other: string) {
    return <label className="grid min-w-0 gap-1.5 text-sm font-medium">
      {side === 'left' ? 'First role' : 'Second role'}
      <select value={value} disabled={side === 'right' && !left} onChange={(e) => select(side, e.target.value)}
        className="w-full rounded-xl border border-sage bg-white px-3 py-2 text-sm font-normal">
        <option value="">Choose a role</option>
        {value && !candidates.some(([id]) => id === value) && <option value={value}>Selected role</option>}
        {candidates.filter(([id]) => id !== other).map(([id, role]) => <option key={id} value={id}>{role.title} · {role.employer}</option>)}
      </select>
    </label>
  }

  return <Page title="Is this move worth it?">
    <div className="mb-5 flex flex-wrap gap-2">
      <Link to="/jobs?tab=saved" className="btn-soft">Saved roles</Link>
      <Link to="/search" className="btn-ghost">Search jobs</Link>
    </div>
    <div className="card mb-5 grid gap-3 p-4 sm:grid-cols-2">
      {rolePicker('left', left, right)}
      {rolePicker('right', right, left)}
    </div>
    {options.error && <div className="mb-3"><ErrorNote>{options.error}</ErrorNote><button className="btn-ghost" onClick={() => void options.reload()}>Retry saved roles</button></div>}
    {comparison.error && <div><ErrorNote>{comparison.error}</ErrorNote><button className="btn-ghost" onClick={() => void comparison.reload()}>Retry comparison</button></div>}
    {!left && <Empty title="Choose a role to get started">Roles you save or say yes to appear here. Choose a second role to see how they compare.</Empty>}
    {left && !comparison.data && !comparison.error && <Spinner label="Loading roles…" />}
    {!!roles.length && <>
      <div className="card mb-5 overflow-x-auto">
        <table className="w-full min-w-0 table-fixed text-sm">
          <thead className="bg-sage/35 text-left">
            <tr>
              <th scope="col" className="w-[28%] px-2 py-3 sm:px-4">Details</th>
              {roles.map((role) => <th scope="col" key={role.id} className="break-words px-2 py-3 align-top sm:px-4">
                <Link to={`/jobs?job=${role.id}`} className="block text-forest underline-offset-2 hover:underline">{role.title}</Link>
                <span className="block text-xs font-normal text-ink/65">{role.employer}</span>
                {role.lifecycle !== 'open' && <span className="block text-xs font-normal text-clay">{role.lifecycle.replaceAll('_', ' ')}</span>}
              </th>)}
            </tr>
          </thead>
          <tbody className="divide-y divide-sage/60">
            {facts.map(([label, value]) => <tr key={label} className="align-top">
              <th scope="row" className="break-words px-2 py-2.5 text-left font-medium text-forest sm:px-4">{label}</th>
              {roles.map((role) => <td key={role.id} className="break-words px-2 py-2.5 text-ink/80 sm:px-4">{value(role)}</td>)}
            </tr>)}
          </tbody>
        </table>
      </div>
      <div className={`grid gap-4 ${roles.length > 1 ? 'md:grid-cols-2' : ''}`}>
        {roles.map((role) => <section key={role.id} className="card min-w-0 space-y-3 p-4">
          <h2 className="text-xl">{role.title}</h2>
          <MatchWhy job={role} compact />
          <Description job={role} />
          <RoleNotes role={role} />
        </section>)}
      </div>
    </>}
  </Page>
}

function RoleNotes({ role }: { role: Role }) {
  const [note, setNote] = useState(role.note)
  const [text, setText] = useState(role.note.text)
  const [edit, setEdit] = useState<Record<Section, string> | null>(null)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const path = `/jobs/${role.id}/notes`
  const changed = text !== note.text

  async function run(action: () => Promise<void>, success: string) {
    setBusy(true)
    setMessage('')
    setError('')
    try {
      await action()
      setMessage(success)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not update your notes.')
    } finally {
      setBusy(false)
    }
  }

  async function save() {
    if (!changed) return note
    const saved = await api.put<Note>(path, {
      text, expected_updated_at: note.updated_at ?? undefined,
    })
    setNote(saved)
    setText(saved.text)
    return saved
  }

  async function organise() {
    const saved = await save()
    setNote(await api.post<Note>(`${path}/organise`, { expected_updated_at: saved.updated_at ?? undefined }))
  }

  async function saveInterpretation() {
    if (!edit) return
    const body = Object.fromEntries(SECTIONS.map(([section]) => [
      section, edit[section].split('\n').map((line) => line.trim()).filter(Boolean),
    ]))
    setNote(await api.put<Note>(`${path}/organised`, { ...body, expected_updated_at: note.updated_at ?? undefined }))
    setEdit(null)
  }

  async function remember(preference: string) {
    const remembered = await api.post<{ remembered_preferences: string[] }>(`${path}/remember`, { preference })
    setNote({ ...note, remembered_preferences: remembered.remembered_preferences })
  }

  function editInterpretation() {
    if (!note.organised) return
    setEdit({
      positives: note.organised.positives.join('\n'),
      concerns: note.organised.concerns.join('\n'),
      questions: note.organised.questions.join('\n'),
      possible_preferences: note.organised.possible_preferences.join('\n'),
      observations: note.organised.observations.join('\n'),
    })
  }

  return (
    <div className="space-y-3 border-t border-sage pt-3">
      <label className="block text-sm font-medium text-forest" htmlFor={`notes-${role.id}`}>Private notes</label>
      <p id={`note-help-${role.id}`} className="text-xs text-ink/65">Type here or dictate with Wispr Flow. You can organise these notes when you’re ready.</p>
      <textarea id={`notes-${role.id}`} aria-describedby={`note-help-${role.id}`} value={text} maxLength={12000} rows={4} disabled={busy || !!edit}
        onChange={(e) => setText(e.target.value)} className="w-full rounded-xl border border-sage bg-white px-3 py-2 text-base" />
      <div className="flex flex-wrap gap-2">
        <button type="button" className="btn-soft" disabled={busy || !changed || !!edit} onClick={() => void run(async () => { await save() }, 'Notes saved.')}>Save notes</button>
        <button type="button" className="btn-primary" disabled={busy || !text.trim() || !!edit} onClick={() => void run(organise, 'Notes organised.')}>{changed ? 'Save and organise' : 'Organise my notes'}</button>
      </div>
      {error && <ErrorNote>{error}</ErrorNote>}
      {message && <p role="status" className="text-sm text-forest">{message}</p>}
      {!changed && note.organised && (
        <div className="space-y-3 rounded-xl bg-mist/60 p-3">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <h3 className="text-base">Organised notes</h3>
            {!edit && <button type="button" className="text-sm text-forest underline" disabled={busy} onClick={editInterpretation}>Edit interpretation</button>}
          </div>
          {edit ? <>
            <p className="text-xs text-ink/65">Enter one item per line, up to eight items per section.</p>
            {SECTIONS.map(([section, heading]) => <label className="grid gap-1 text-sm" key={section}>
              {heading}
              <textarea rows={3} disabled={busy} value={edit[section]} onChange={(e) => setEdit({ ...edit, [section]: e.target.value })}
                className="w-full rounded-xl border border-sage bg-white px-3 py-2" />
            </label>)}
            <div className="flex flex-wrap gap-2">
              <button type="button" className="btn-primary" disabled={busy} onClick={() => void run(saveInterpretation, 'Interpretation updated.')}>Save interpretation</button>
              <button type="button" className="btn-ghost" disabled={busy} onClick={() => setEdit(null)}>Cancel</button>
            </div>
          </> : SECTIONS.map(([section, heading]) => {
            const values = note.organised?.[section] ?? []
            if (!values.length) return null
            return <div key={section}>
              <h4 className="text-sm font-medium text-forest">{heading}</h4>
              <ul className="mt-1 space-y-1.5 text-sm text-ink/80">
                {values.map((value, i) => <li key={i} className="break-words">
                  {value}
                  {section === 'possible_preferences' && (note.remembered_preferences.includes(value)
                    ? <span className="ml-2 text-xs text-fern">Remembered</span>
                    : <button type="button" className="ml-2 text-xs text-forest underline" disabled={busy}
                      onClick={() => void run(() => remember(value), 'Preference remembered.')}>Remember preference</button>)}
                </li>)}
              </ul>
            </div>
          })}
        </div>
      )}
    </div>
  )
}
