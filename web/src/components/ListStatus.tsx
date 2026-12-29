import type { MonthFilterValue } from './MonthFilter'

export function listParams(month: MonthFilterValue, search: string, status = '') {
  const params = new URLSearchParams()
  if (month === 'future') params.set('future_only', 'true')
  else if (month === 'all') params.set('future_only', 'false')
  else params.set('month', month)
  if (status) params.set('status', status)
  if (search.trim()) params.set('search', search.trim())
  return params
}

export function ListStatus({ loading, error, retry }: { loading: boolean; error: string; retry: () => void }) {
  if (error && !loading) {
    return (
      <div role="alert" className="rounded-xl bg-amber-50 p-4 text-amber-900">
        {error} <button type="button" className="min-h-[44px] underline" onClick={retry}>Повторить</button>
      </div>
    )
  }

  if (loading) {
    return (
      <div className="flex justify-center py-12">
        <div className="h-8 w-8 animate-spin rounded-full border-2 border-slate-300 border-t-slate-600" />
      </div>
    )
  }
  return null
}
