// A failed response may follow a committed operation. Keep its ID until the API acknowledges it.
export async function beginCommand(kind: 'create' | 'broadcast', payload: string) {
  try {
    const bytes = new TextEncoder().encode(JSON.stringify([kind, payload]))
    const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', bytes))
    const key = 'judges.command.v1.' + Array.from(digest, b => b.toString(16).padStart(2, '0')).join('')
    const saved = sessionStorage.getItem(key)
    const id = saved || crypto.randomUUID()
    if (!saved) sessionStorage.setItem(key, id)
    return {
      id,
      acknowledge() {
        // A late second response must not erase the next command's key.
        if (sessionStorage.getItem(key) === id) sessionStorage.removeItem(key)
      }
    }
  } catch {
    throw new CommandStorageError('Не удалось сохранить идентификатор. Разрешите хранилище вкладки и повторите отправку.')
  }
}

export class CommandStorageError extends Error {}
