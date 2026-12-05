export const IMPORT_STATUSES = {
  queued: { label: 'Queued', color: 'default', active: true },
  downloading: { label: 'Discovering & downloading', color: 'info', active: true },
  verifying: { label: 'Verifying batch', color: 'info', active: true },
  ready_to_publish: { label: 'Waiting to import', color: 'info', active: true },
  publishing: { label: 'Copying to library', color: 'info', active: true },
  indexing: { label: 'Indexing videos', color: 'info', active: true },
  imported: { label: 'Imported', color: 'success', active: false },
  empty: { label: 'No videos found', color: 'default', active: false },
  incomplete: { label: 'Incomplete', color: 'warning', active: false },
  cancelled: { label: 'Cancelled', color: 'default', active: false },
  index_failed: { label: 'Copied, indexing failed', color: 'warning', active: false },
  failed: { label: 'Failed', color: 'error', active: false },
}

export const IMPORT_COUNTS = ['discovered', 'downloaded', 'skipped', 'failed', 'imported']

export function importStatus(status) {
  return IMPORT_STATUSES[status] || { label: 'Status unavailable', color: 'default', active: false }
}

export function importCount(value) {
  // An unavailable count is different from zero; never invent a completed total.
  return Number.isSafeInteger(value) && value >= 0 ? value.toLocaleString() : '—'
}

export function importError(error, fallback) {
  if (error?.response?.status === 401) return 'Your session has expired. Sign in again to manage imports.'
  if (error?.response?.status === 403) return 'Administrator access is required, or this request was blocked by the session security checks.'
  const message = error?.response?.data?.error
  return typeof message === 'string' && message ? message : fallback
}
