import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'
import { createServer } from 'node:http'
import { readFile } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'
import { join, resolve, extname } from 'node:path'
import { chromium } from 'playwright'

const root = fileURLToPath(new URL('../build', import.meta.url))
const contentTypes = { '.js': 'application/javascript', '.css': 'text/css', '.png': 'image/png', '.woff': 'font/woff', '.woff2': 'font/woff2' }
let server, browser, baseUrl

before(async () => {
  server = createServer(async (req, res) => {
    const path = resolve(root, `.${new URL(req.url, 'http://localhost').pathname}`)
    if (!path.startsWith(`${root}/`)) { res.writeHead(404).end(); return }
    try {
      const file = extname(path) ? path : join(root, 'index.html')
      res.setHeader('Content-Type', contentTypes[extname(file)] || 'text/html')
      res.end(await readFile(file))
    } catch { res.writeHead(404).end() }
  })
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  baseUrl = process.env.IMPORT_UI_TEST_URL || `http://127.0.0.1:${server.address().port}`
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE || undefined, headless: true })
})

after(async () => {
  await browser?.close()
  await new Promise((resolve) => server?.close(resolve))
})

async function fixture({ admin = true, viewport = { width: 390, height: 844 } } = {}) {
  const context = await browser.newContext({ viewport })
  const page = await context.newPage()
  page.setDefaultTimeout(10000)
  const state = { jobs: [], requests: [], errors: [], pollFails: false }
  page.on('pageerror', (error) => state.errors.push(error.message))
  page.on('console', (message) => { if (message.text().startsWith('The above error occurred')) state.errors.push(message.text()) })
  await page.route('**/api/**', async (route) => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    let response = {}
    let status = 200
    if (path === '/api/loggedin') response = { authenticated: true, admin, username: admin ? 'admin' : 'member', permissions: [], latest_release: null }
    else if (path === '/api/config') response = { allow_public_upload: false, show_videos: true }
    else if (path === '/api/folder-size') response = { size_pretty: '0 MB' }
    else if (path === '/api/admin/stream') { await route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': connected\n\n' }); return }
    else if (path.startsWith('/api/instagram-imports')) {
      state.requests.push({ path, method: request.method(), body: request.postDataJSON(), header: request.headers()['x-requested-with'] })
      if (path.endsWith('/folders')) response = { folders: [{ id: 7, name: 'Creator videos' }] }
      else if (request.method() === 'GET') {
        response = state.pollFails ? { error: 'Temporary status problem.' } : { jobs: state.jobs }
        if (state.pollFails) status = 503
      } else if (path === '/api/instagram-imports') {
        state.jobs = [{ id: '20261205T120000Z-0123456789ab', url: request.postDataJSON().url, source_kind: 'profile', folder_id: 7, folder_name: 'Creator videos', status: 'queued', message: 'Waiting for the worker.', counts: { discovered: 0, downloaded: 0, skipped: 0, failed: 0, imported: 0 }, can_cancel: true, can_resume: false, can_retry_index: false, created_at: '2026-12-05T12:00:00Z' }]
        response = { job: state.jobs[0] }
        status = 202
      } else {
        const job = state.jobs[0]
        if (path.endsWith('/resume')) Object.assign(job, { status: 'queued', can_resume: false, can_cancel: true })
        if (path.endsWith('/cancel')) Object.assign(job, { status: 'cancelled', can_resume: true, can_cancel: false })
        if (path.endsWith('/retry-index')) Object.assign(job, { status: 'indexing', can_retry_index: false })
        response = { job }
      }
    }
    await route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(response) })
  })
  await page.goto(`${baseUrl}/import-instagram`)
  return { context, page, state }
}

test('mobile admin flow confirms permission, persists after reload, and supports cancellation, resume and index-only retry', async () => {
  const { context, page, state } = await fixture()
  try {
    await page.getByRole('heading', { name: 'Import from Instagram', exact: true }).waitFor()
    const submit = page.getByRole('button', { name: 'Download & import', exact: true })
    assert.equal(await submit.isDisabled(), true)
    await page.getByLabel('Instagram profile, Reel, or video-post URL').fill('https://www.instagram.com/creator/')
    await page.getByLabel('Destination folder').click()
    await page.getByRole('option', { name: 'Creator videos' }).click()
    assert.equal(await submit.isDisabled(), true)
    await page.getByRole('checkbox', { name: /I own this media/ }).check()
    await submit.click()
    await page.getByText('Import queued. You can close this page and return to check its progress.').waitFor()
    const created = state.requests.find((item) => item.path === '/api/instagram-imports' && item.method === 'POST')
    assert.deepEqual(created.body, { url: 'https://www.instagram.com/creator/', folder_id: 7, permission_confirmed: true })
    assert.equal(created.header, 'XMLHttpRequest')
    await page.reload()
    await page.getByRole('article').getByText('Queued', { exact: true }).waitFor()
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true)
    await page.getByRole('button', { name: 'Cancel job' }).click()
    await page.getByRole('article').getByText('Cancelled', { exact: true }).waitFor()
    await page.getByRole('button', { name: 'Resume job' }).click()
    await page.getByRole('article').getByText('Queued', { exact: true }).waitFor()

    Object.assign(state.jobs[0], { status: 'index_failed', can_cancel: false, can_retry_index: true, message: 'The scanner could not confirm all records.' })
    await page.getByRole('button', { name: 'Refresh', exact: true }).click()
    await page.getByText('Copied, indexing failed', { exact: true }).waitFor()
    await page.getByRole('button', { name: 'Retry indexing' }).click()
    await page.getByText('Indexing videos', { exact: true }).waitFor()
    assert.equal(state.requests.filter((item) => item.path === '/api/instagram-imports' && item.method === 'POST').length, 1)
    assert.equal(state.requests.filter((item) => item.path.endsWith('/retry-index') && item.method === 'POST').length, 1)
    assert.equal(state.requests.filter((item) => item.method === 'POST').every((item) => item.header === 'XMLHttpRequest'), true)
    assert.deepEqual(state.errors, [])
  } catch (error) {
    throw new Error(`${error.message}\nBrowser errors: ${state.errors.join('; ')}\nPage text: ${(await page.locator('body').innerText()).slice(0, 1000)}`, { cause: error })
  } finally { await context.close() }
})

test('non-admin screen does not request imports or expose its controls', async () => {
  const { context, page, state } = await fixture({ admin: false, viewport: { width: 1280, height: 900 } })
  try {
    await page.getByText('Import from Instagram is available to administrators only.').waitFor()
    assert.equal(await page.getByRole('button', { name: 'Download & import' }).count(), 0)
    assert.equal(state.requests.length, 0)
    assert.deepEqual(state.errors, [])
  } catch (error) {
    throw new Error(`${error.message}\nBrowser errors: ${state.errors.join('; ')}`, { cause: error })
  } finally { await context.close() }
})

test('a polling failure preserves the latest known job and does not claim success', async () => {
  const { context, page, state } = await fixture({ viewport: { width: 1280, height: 900 } })
  try {
    state.jobs = [{ id: '20261205T120000Z-fedcba987654', url: 'https://www.instagram.com/reel/example/', folder_name: 'Creator videos', source_kind: 'reel', status: 'incomplete', message: 'Access unavailable (HTTP 429).', counts: { discovered: 4, downloaded: 2, skipped: 0, failed: 1, imported: 0 }, can_resume: true }]
    await page.getByRole('button', { name: 'Refresh', exact: true }).click()
    await page.getByText('Access unavailable (HTTP 429).', { exact: true }).waitFor()
    state.pollFails = true
    await page.getByRole('button', { name: 'Refresh', exact: true }).click()
    await page.getByText('Temporary status problem.', { exact: true }).waitFor()
    assert.equal(await page.getByText('Access unavailable (HTTP 429).', { exact: true }).count(), 1)
    assert.equal(await page.getByRole('article').getByText('Incomplete', { exact: true }).count(), 1)
    assert.equal(await page.getByRole('article').getByText('Imported', { exact: true }).count(), 0)
    assert.deepEqual(state.errors, [])
  } catch (error) {
    throw new Error(`${error.message}\nBrowser errors: ${state.errors.join('; ')}\nPage text: ${(await page.locator('body').innerText()).slice(0, 1000)}`, { cause: error })
  } finally { await context.close() }
})
