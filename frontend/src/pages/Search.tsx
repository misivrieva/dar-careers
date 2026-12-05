import { useState, type FormEvent } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { api } from '../api/client'
import { JobFacts } from '../components/JobCard'
import { Empty, ErrorNote, Page, Spinner } from '../components/ui'
import { usePoll } from '../hooks/usePoll'

type Listing = { id: number; title: string; employer: string; saved: boolean }
type Results = { jobs: Listing[]; next_offset: number | null }

export default function Search() {
  const [params, setParams] = useSearchParams()
  const query = params.get('q') ?? ''
  const offset = Math.max(0, Number(params.get('offset')) || 0)
  const { data, error, reload } = usePoll<Results>(
    (signal) => api.get(`/jobs/search?${new URLSearchParams({ q: query, limit: '30', offset: String(offset) })}`, signal),
    0, () => false, `${query}:${offset}`,
  )

  function onSearch(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    const value = String(new FormData(e.currentTarget).get('q') ?? '').trim()
    if (value === query && offset === 0) void reload()
    else setParams(value ? { q: value } : {})
  }

  function page(next: number) {
    setParams({ q: query, offset: String(next) })
    window.scrollTo({ top: 0 })
  }

  return (
    <Page title="Search jobs">
      <div className="mb-4 flex flex-wrap gap-2">
        <Link to="/jobs?tab=saved" className="btn-soft">Saved roles</Link>
        <Link to="/compare" className="btn-ghost">Compare roles</Link>
      </div>
      <form onSubmit={onSearch} role="search" className="card mb-6 p-4">
        <label htmlFor="job-search" className="mb-2 block text-sm font-medium text-forest">Role, employer or location</label>
        <div className="flex flex-wrap gap-2">
          <input id="job-search" name="q" type="search" key={query} defaultValue={query} maxLength={100}
            className="min-w-0 flex-1 rounded-2xl border border-sage bg-white px-4 py-2 text-sm" />
          <button type="submit" className="btn-primary">Search</button>
        </div>
      </form>
      {error && <div className="space-y-2"><ErrorNote>{error}</ErrorNote><button className="btn-ghost" onClick={() => void reload()}>Retry</button></div>}
      {!data && !error && <Spinner label="Finding roles…" />}
      {data && !data.jobs.length && <Empty title="No open roles found">Try a different role, employer or location.</Empty>}
      {!!data?.jobs.length && (
        <ul className="space-y-3">
          {data.jobs.map((job) => <SearchResult key={job.id} job={job} />)}
        </ul>
      )}
      {(offset > 0 || data?.next_offset != null) && <nav aria-label="Search pages" className="mt-5 flex justify-between">
        <button className="btn-ghost" disabled={offset === 0} onClick={() => page(Math.max(0, offset - 30))}>Previous</button>
        <button className="btn-ghost" disabled={data?.next_offset == null} onClick={() => data?.next_offset != null && page(data.next_offset)}>Next</button>
      </nav>}
    </Page>
  )
}

function SearchResult({ job }: { job: Listing }) {
  const [saved, setSaved] = useState(job.saved)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function toggleSave() {
    setBusy(true)
    setError(null)
    try {
      if (saved) await api.del(`/jobs/${job.id}/save`)
      else await api.post(`/jobs/${job.id}/save`)
      setSaved(!saved)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not update saved roles.')
    } finally {
      setBusy(false)
    }
  }

  return <li className="card space-y-3 p-4">
    <div>
      <p className="text-sm font-medium text-gold">{job.employer}</p>
      <Link to={`/jobs?job=${job.id}`} className="font-display text-xl text-forest underline-offset-2 hover:underline">{job.title}</Link>
    </div>
    <JobFacts job={job} />
    <button type="button" className="btn-soft" aria-pressed={saved} disabled={busy} onClick={toggleSave}>{saved ? 'Remove from saved' : 'Save role'}</button>
    {error && <ErrorNote>{error}</ErrorNote>}
  </li>
}
