'use client'

import { useEffect, useState } from 'react'
import { api } from '@/lib/api'

type Receipt = {
  event_id: string
  recipient_id: number
  channel: 'telegram' | 'mail'
  updated_at: string
  attempts: number
}

type Page = { items: Receipt[]; total: number }
const pageSize = 25

export default function DeliveryReview({ token, pending, onReview }: {
  token: string
  pending?: number
  onReview: (eventId: string) => void
}) {
  const [offset, setOffset] = useState(0)
  const [revision, setRevision] = useState(0)
  const [page, setPage] = useState<Page | null>(null)
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    const signal = controller.signal
    api<Page>(`/api/v1/admin/deliveries/unknown?offset=${offset}`, { token, signal })
      .then((result) => {
        if (signal.aborted) return
        if (offset > 0 && !result.items.length) setOffset(0)
        setPage(result)
        setError('')
      })
      .catch(() => { if (!signal.aborted) setError('Не удалось получить квитанции. Обновите список.') })
    return () => controller.abort()
  }, [token, offset, pending, revision])

  const review = async ({ event_id, recipient_id, channel }: Receipt) => {
    if (!confirm('Вы сверили результат с провайдером или получателем? Запись уйдёт из списка без повторной отправки.')) return
    setSaving(true)
    try {
      await api('/api/v1/admin/deliveries/review', {
        token, method: 'POST', body: JSON.stringify({ event_id, recipient_id, channel })
      })
      onReview(event_id)
      setPage(null)
      setRevision((n) => n + 1)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Не удалось сохранить результат сверки.')
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="mt-6 border-t border-slate-200 pt-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="font-medium">Доставки для сверки по всем уведомлениям{page && !error ? ` · ${page.total}` : ''}</h3>
        <button className="min-h-11 underline" onClick={() => setRevision((n) => n + 1)}>Обновить список</button>
      </div>
      {error ? <p role="alert" className="text-amber-800">{error}</p> : !page ? <p role="status">Загрузка…</p> : (
        <>
          {page.total > 0 && <p className="text-sm text-slate-600">Исход неизвестен. Сверьте его с провайдером или получателем. Проверка не подтверждает доставку и не отправляет сообщение снова.</p>}
          {page.items.map((row) => (
            <div key={JSON.stringify([row.event_id, row.recipient_id, row.channel])} className="flex flex-wrap items-center justify-between gap-2 border-b py-3 text-sm">
              <div className="min-w-0 break-all">
                <p>{row.channel === 'mail' ? 'Почта' : 'Telegram'} · Получатель №{row.recipient_id} · Попыток {row.attempts}</p>
                <p className="text-slate-600">{new Date(row.updated_at).toLocaleString('ru-RU')} · {row.event_id}</p>
              </div>
              <button className="min-h-11 rounded-lg border px-3" disabled={saving} onClick={() => review(row)}>Сверено</button>
            </div>
          ))}
          <div className="flex gap-4">
            {offset > 0 && <button className="min-h-11 underline" onClick={() => setOffset(offset - pageSize)}>Назад</button>}
            {offset + pageSize < page.total && <button className="min-h-11 underline" onClick={() => setOffset(offset + pageSize)}>Далее</button>}
          </div>
        </>
      )}
    </div>
  )
}
