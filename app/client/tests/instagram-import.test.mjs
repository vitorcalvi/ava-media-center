import assert from 'node:assert/strict'
import test from 'node:test'
import { importStatus, importCount, importError } from '../src/common/instagramImport.mjs'

test('only scanner-confirmed imported state is labelled Imported', () => {
  for (const status of ['queued', 'downloading', 'verifying', 'ready_to_publish', 'publishing', 'indexing', 'empty', 'incomplete', 'cancelled', 'failed']) {
    assert.notEqual(importStatus(status).label, 'Imported')
  }
  assert.equal(importStatus('imported').label, 'Imported')
  assert.equal(importStatus('index_failed').label, 'Copied, indexing failed')
  assert.equal(importStatus('index_failed').active, false)
})

test('unknown or unavailable status and counts never imply success or zero', () => {
  assert.equal(importStatus('new-server-status').label, 'Status unavailable')
  for (const value of [undefined, null, -1, NaN, Infinity, '2', 0.5]) assert.equal(importCount(value), '—')
  assert.equal(importCount(0), '0')
  assert.equal(importCount(5), '5')
})

test('authentication errors stay useful and malformed backend errors are not displayed', () => {
  assert.match(importError({ response: { status: 401 } }, 'fallback'), /Sign in again/)
  assert.match(importError({ response: { status: 403 } }, 'fallback'), /Administrator/)
  assert.equal(importError({ response: { data: { error: { debug: '/internal/path' } } } }, 'fallback'), 'fallback')
  assert.equal(importError({ response: { data: { error: 'Choose an existing folder.' } } }, 'fallback'), 'Choose an existing folder.')
  assert.equal(importError({}, 'fallback'), 'fallback')
})
