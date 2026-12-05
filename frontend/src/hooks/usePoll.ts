import { useCallback, useEffect, useRef, useState } from 'react'

/** Keep one request and one timer per resource. A reload supersedes any in-flight response. */
export function usePoll<T>(fn: (signal: AbortSignal) => Promise<T>, ms: number,
  active: (d: T | null) => boolean = () => true, key = '') {
  const [data, setValue] = useState<T | null>(null)
  const [error, setError] = useState<string | null>(null)
  const fnRef = useRef(fn)
  const activeRef = useRef(active)
  const request = useRef<AbortController | null>(null)
  const timer = useRef<number | undefined>(undefined)

  useEffect(() => { fnRef.current = fn; activeRef.current = active }, [fn, active])

  const cancel = useCallback(() => {
    window.clearTimeout(timer.current)
    request.current?.abort()
  }, [])

  const reload = useCallback(async function load(): Promise<T | null> {
    cancel()
    const controller = new AbortController()
    request.current = controller
    let result: T | null = null
    try {
      result = await fnRef.current(controller.signal)
      if (controller.signal.aborted) return null
      setValue(result)
      setError(null)
    } catch (e) {
      if (controller.signal.aborted) return null
      setError(e instanceof Error ? e.message : 'Something went wrong')
    }
    if (ms > 0 && (result === null || activeRef.current(result))) {
      timer.current = window.setTimeout(load, ms)
    }
    return result
  }, [cancel, ms])

  const setData: typeof setValue = useCallback((value) => {
    cancel()
    setValue(value)
    setError(null)
  }, [cancel])

  useEffect(() => {
    setValue(null)
    setError(null)
    void reload()
    return cancel
  }, [cancel, key, reload])

  return { data, error, reload, setData }
}
