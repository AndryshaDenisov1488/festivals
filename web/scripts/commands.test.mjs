import test from 'node:test'
import assert from 'node:assert/strict'
import { beginCommand, CommandStorageError } from '../src/lib/commands.ts'

test('retry after reload has the original key, without saving content', async () => {
  const values = new Map()
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: {
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key)
  } })
  try {
    const content = 'Synthetic tournament 123'
    const first = await beginCommand('create', content)
    const broadcast = await beginCommand('broadcast', content)
    assert.notEqual(first.id, broadcast.id)
    assert.notEqual((await beginCommand('create', content + 'B')).id, first.id)
    const reloaded = await import('../src/lib/commands.ts?reloaded')
    const retry = await reloaded.beginCommand('create', content)
    assert.equal(first.id, retry.id)
    assert.equal((await reloaded.beginCommand('broadcast', content)).id, broadcast.id)
    assert.ok(!JSON.stringify([...values]).includes(content))
    retry.acknowledge()
    const next = await beginCommand('create', content)
    assert.notEqual(next.id, first.id)
    first.acknowledge()
    assert.equal((await beginCommand('create', content)).id, next.id)
    sessionStorage.setItem = () => { throw new Error('disabled') }
    await assert.rejects(beginCommand('broadcast', 'unrelated'), CommandStorageError)
  } finally {
    delete globalThis.sessionStorage
  }
})
