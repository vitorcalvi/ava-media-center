import React from 'react'
import {
  Alert, AlertTitle, Box, Button, Checkbox, Chip, CircularProgress, Divider,
  FormControlLabel, LinearProgress, Link, MenuItem, Paper, Stack, TextField, Typography,
} from '@mui/material'
import DownloadIcon from '@mui/icons-material/Download'
import InstagramIcon from '@mui/icons-material/Instagram'
import LockOutlinedIcon from '@mui/icons-material/LockOutlined'
import RefreshIcon from '@mui/icons-material/Refresh'
import ArrowDropDownIcon from '@mui/icons-material/ArrowDropDown'
import { Link as RouterLink } from 'react-router-dom'
import InstagramImportService from '../services/InstagramImportService'
import { IMPORT_COUNTS, importCount, importError, importStatus } from '../common/instagramImport.mjs'

const EXPORT_GUIDE = 'https://github.com/vitorcalvi/ava-media-center/blob/main/docs/AvaMediaCenter.md#creator-export-fallback'
const POLL_INTERVAL = 2500

function formattedDate(value) {
  if (!value) return ''
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleString()
}

function JobCard({ job, busy, onAction }) {
  const status = importStatus(job.status)
  const needsFallback = ['incomplete', 'failed', 'cancelled'].includes(job.status)

  return (
    <Paper component="article" variant="outlined" sx={{ p: { xs: 2, sm: 3 }, borderRadius: 2 }}>
      <Stack direction={{ xs: 'column', sm: 'row' }} spacing={1.5} justifyContent="space-between" alignItems={{ sm: 'flex-start' }}>
        <Box sx={{ minWidth: 0 }}>
          <Typography component="h3" variant="subtitle1" sx={{ fontWeight: 700, overflowWrap: 'anywhere' }}>
            {job.folder_name || 'Selected folder'}
          </Typography>
          <Typography variant="body2" color="text.secondary" sx={{ overflowWrap: 'anywhere' }}>
            {job.url}
          </Typography>
          <Typography variant="caption" color="text.secondary" component="p" sx={{ mt: 0.5 }}>
            {job.source_kind === 'profile' ? 'Profile videos' : 'Single Reel or video post'}
            {job.created_at ? ` · Started ${formattedDate(job.created_at)}` : ''}
          </Typography>
        </Box>
        <Chip label={status.label} color={status.color} size="small" sx={{ alignSelf: 'flex-start', flexShrink: 0 }} />
      </Stack>

      {status.active && <LinearProgress aria-label={`${status.label} progress`} sx={{ mt: 2, borderRadius: 1 }} />}

      <Box component="dl" sx={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(90px, 1fr))', gap: 1.5, my: 2.5 }}>
        {IMPORT_COUNTS.map((key) => (
          <Box component="div" key={key}>
            <Typography component="dt" variant="caption" color="text.secondary" sx={{ textTransform: 'capitalize' }}>{key}</Typography>
            <Typography component="dd" sx={{ m: 0, fontSize: 24, fontWeight: 600, fontVariantNumeric: 'tabular-nums' }}>
              {importCount(job.counts?.[key])}
            </Typography>
          </Box>
        ))}
      </Box>

      <Box role="status" aria-live="polite" aria-atomic="true">
        {job.message && <Typography variant="body2" sx={{ overflowWrap: 'anywhere' }}>{job.message}</Typography>}
        {job.status === 'empty' && (
          <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
            Discovery finished without any video media to import. Photos are skipped; no library files were added.
          </Typography>
        )}
        {job.status === 'imported' && (
          <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
            The scanner confirmed these videos in {job.folder_name || 'the selected folder'}. Imported clips are link-only and kept out of the anonymous public feed. You can manage their visibility with Fireshare’s usual controls.
          </Typography>
        )}
        {job.status === 'index_failed' && (
          <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
            Files reached the library, but indexing has not been confirmed. Retry indexing to check the copied videos without downloading them again.
          </Typography>
        )}
        {needsFallback && (
          <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
            Downloads that are incomplete remain in private staging. Review the job message before resuming; a copy failure may leave verified, link-only files in the library. Resume only when the source permits access. If Instagram requires a login, denies access, or keeps throttling, use an{' '}
            <Link href={EXPORT_GUIDE} target="_blank" rel="noopener noreferrer">authorized creator export</Link>.
          </Typography>
        )}
      </Box>

      {(job.can_cancel || job.can_resume || job.can_retry_index) && (
        <Stack direction="row" flexWrap="wrap" gap={1} sx={{ mt: 2 }}>
          {job.can_cancel && <Button variant="outlined" color="inherit" disabled={busy} onClick={() => onAction(job.id, 'cancel')}>Cancel job</Button>}
          {job.can_resume && <Button variant="outlined" disabled={busy} onClick={() => onAction(job.id, 'resume')}>Resume job</Button>}
          {job.can_retry_index && <Button variant="outlined" disabled={busy} onClick={() => onAction(job.id, 'retryIndex')}>Retry indexing</Button>}
          {busy && <CircularProgress size={20} aria-label="Updating job" sx={{ alignSelf: 'center', ml: 1 }} />}
        </Stack>
      )}
      <Typography variant="caption" color="text.secondary" component="p" sx={{ mt: 2, overflowWrap: 'anywhere' }}>
        Job {job.id}{job.updated_at ? ` · Updated ${formattedDate(job.updated_at)}` : ''}
      </Typography>
    </Paper>
  )
}

export default function InstagramImport({ authenticated, isAdmin }) {
  const allowed = authenticated && isAdmin
  const [url, setUrl] = React.useState('')
  const [folderId, setFolderId] = React.useState('')
  const [permission, setPermission] = React.useState(false)
  const [folders, setFolders] = React.useState([])
  const [foldersLoading, setFoldersLoading] = React.useState(true)
  const [folderError, setFolderError] = React.useState('')
  const [jobs, setJobs] = React.useState([])
  const [loading, setLoading] = React.useState(true)
  const [pollError, setPollError] = React.useState('')
  const [lastRefresh, setLastRefresh] = React.useState('')
  const [submitting, setSubmitting] = React.useState(false)
  const [busyJobs, setBusyJobs] = React.useState(new Set())
  const [actionError, setActionError] = React.useState('')
  const [notice, setNotice] = React.useState('')
  const [refresh, setRefresh] = React.useState(0)
  const [folderRefresh, setFolderRefresh] = React.useState(0)
  const mounted = React.useRef(false)

  React.useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  React.useEffect(() => {
    if (!allowed) return undefined
    let active = true
    setFoldersLoading(true)
    InstagramImportService.folders().then((response) => {
      if (!active) return
      setFolders(response.data.folders || [])
      setFolderError('')
    }).catch((error) => {
      if (active) setFolderError(importError(error, 'Could not load the destination folders. Try again.'))
    }).finally(() => { if (active) setFoldersLoading(false) })
    return () => { active = false }
  }, [allowed, folderRefresh])

  React.useEffect(() => {
    if (!allowed) return undefined
    let active = true
    let timer
    // Schedule after each response so a slow server never accumulates polls.
    const poll = async () => {
      try {
        const response = await InstagramImportService.list()
        if (!active) return
        setJobs(response.data.jobs || [])
        setPollError('')
        setLastRefresh(new Date().toLocaleTimeString())
      } catch (error) {
        if (active) setPollError(importError(error, 'Could not refresh job status. The last received status is shown; the worker may still be running.'))
      } finally {
        if (active) {
          setLoading(false)
          timer = setTimeout(poll, POLL_INTERVAL)
        }
      }
    }
    poll()
    return () => { active = false; clearTimeout(timer) }
  }, [allowed, refresh])

  const submit = async (event) => {
    event.preventDefault()
    if (!allowed || submitting || !permission || !url.trim() || !folderId) return
    setSubmitting(true)
    setActionError('')
    setNotice('')
    try {
      const response = await InstagramImportService.create({ url: url.trim(), folder_id: Number(folderId), permission_confirmed: true })
      if (!mounted.current) return
      if (response.data.job) setJobs((current) => [response.data.job, ...current.filter((job) => job.id !== response.data.job.id)])
      setUrl('')
      setPermission(false)
      setNotice('Import queued. You can close this page and return to check its progress.')
      setRefresh((value) => value + 1)
    } catch (error) {
      if (mounted.current) {
        setActionError(importError(error, 'The request could not be confirmed. Refresh the job list before submitting again.'))
        setRefresh((value) => value + 1)
      }
    } finally { if (mounted.current) setSubmitting(false) }
  }

  const act = async (id, action) => {
    if (busyJobs.has(id)) return
    setBusyJobs((current) => new Set(current).add(id))
    setActionError('')
    try {
      await InstagramImportService[action](id)
      if (mounted.current) setRefresh((value) => value + 1)
    } catch (error) {
      if (mounted.current) setActionError(importError(error, 'Could not update this job. Refresh its status and try again.'))
    } finally {
      if (mounted.current) setBusyJobs((current) => { const next = new Set(current); next.delete(id); return next })
    }
  }

  if (!allowed) return (
    <Box sx={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 2, py: 8 }}>
      <LockOutlinedIcon sx={{ fontSize: 48, color: 'text.secondary' }} />
      <Typography component="h1" variant="h6">Import from Instagram is available to administrators only.</Typography>
    </Box>
  )

  return (
    <Box sx={{ maxWidth: 1040, mx: 'auto', pb: 4 }}>
      <Stack direction="row" spacing={1.5} alignItems="center" sx={{ mb: 1 }}>
        <InstagramIcon sx={{ fontSize: 30 }} />
        <Typography component="h1" variant="h4" sx={{ fontSize: { xs: 25, sm: 30 }, fontWeight: 700 }}>Import from Instagram</Typography>
      </Stack>
      <Typography color="text.secondary" sx={{ mb: 3 }}>
        Copy videos you own or have permission to use directly into an existing library folder.
      </Typography>

      <Alert severity="info" sx={{ mb: 3 }}>
        <AlertTitle>What “all videos” means</AlertTitle>
        A profile imports all videos discoverable through the supported anonymous access path. A Reel or video-post URL imports only that item’s video media. Photos are skipped and duplicate listings are deduplicated. Private posts, Stories, and media behind a login wall are not available. Access denials, throttling, and safety limits leave the job incomplete, with an explanation.
      </Alert>

      {actionError && <Alert severity="error" onClose={() => setActionError('')} sx={{ mb: 2 }}>{actionError}</Alert>}
      {notice && <Alert severity="success" onClose={() => setNotice('')} sx={{ mb: 2 }}>{notice}</Alert>}

      <Paper component="form" onSubmit={submit} variant="outlined" sx={{ p: { xs: 2, sm: 3 }, borderRadius: 2 }}>
        <Stack spacing={2.5}>
          <TextField
            label="Instagram profile, Reel, or video-post URL"
            placeholder="https://www.instagram.com/creator/"
            type="url" value={url} onChange={(event) => setUrl(event.target.value)}
            required fullWidth disabled={submitting}
            autoComplete="off" inputProps={{ maxLength: 2048, spellCheck: false }}
            helperText="Use an instagram.com profile, /reel/ or /p/ URL. The server validates the source."
          />
          <Box>
            <TextField
              select label="Destination folder" value={folderId}
              SelectProps={{ IconComponent: ArrowDropDownIcon }}
              onChange={(event) => setFolderId(event.target.value)}
              required fullWidth disabled={submitting || foldersLoading || !!folderError || !folders.length}
              helperText={foldersLoading ? 'Loading existing video folders…' : 'Choose a folder already in your Fireshare library.'}
            >
              {folders.map((folder) => <MenuItem key={folder.id} value={folder.id}>{folder.name}</MenuItem>)}
            </TextField>
            {folderError && <Alert severity="error" sx={{ mt: 1.5 }} action={<Button color="inherit" onClick={() => setFolderRefresh((value) => value + 1)}>Retry</Button>}>{folderError}</Alert>}
            {!foldersLoading && !folderError && !folders.length && (
              <Alert severity="info" sx={{ mt: 1.5 }}>
                No destination folders are available. Create a video folder in{' '}
                <Link component={RouterLink} to="/files">File Manager</Link>, then{' '}
                <Link component="button" type="button" onClick={() => setFolderRefresh((value) => value + 1)}>refresh folders</Link>.
              </Alert>
            )}
          </Box>
          <FormControlLabel
            sx={{ alignItems: 'flex-start', ml: -1 }}
            control={<Checkbox checked={permission} disabled={submitting} onChange={(event) => setPermission(event.target.checked)} required />}
            label={<Typography variant="body2" sx={{ pt: 1 }}>I own this media or have permission to copy it into this library.</Typography>}
          />
          <Typography variant="body2" color="text.secondary">
            Download &amp; import authorizes copying a verified, complete batch into your selected folder. Staging remains private until the batch is eligible. Imported videos use Fireshare’s link-only visibility and do not enter the anonymous public feed. Link-only is not admin-only: anyone who later receives a video link may be able to view it. This importer does not create or display share links.
          </Typography>
          <Button type="submit" variant="contained" size="large" startIcon={submitting ? <CircularProgress size={18} color="inherit" /> : <DownloadIcon />}
            disabled={submitting || !permission || !url.trim() || !folderId || foldersLoading || !!folderError}
            sx={{ alignSelf: { xs: 'stretch', sm: 'flex-start' } }}>
            {submitting ? 'Submitting…' : 'Download & import'}
          </Button>
        </Stack>
      </Paper>

      <Divider sx={{ my: 4 }} />
      <Stack direction="row" justifyContent="space-between" alignItems="center" spacing={2} sx={{ mb: 1 }}>
        <Typography component="h2" variant="h5" sx={{ fontWeight: 600 }}>Import jobs</Typography>
        <Button startIcon={<RefreshIcon />} onClick={() => setRefresh((value) => value + 1)}>Refresh</Button>
      </Stack>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
        Jobs continue after you close this page. Status refreshes automatically.{lastRefresh ? ` Last checked ${lastRefresh}.` : ''}
      </Typography>
      {pollError && <Alert severity="warning" sx={{ mb: 2 }}>{pollError}</Alert>}
      {loading ? (
        <Box sx={{ display: 'flex', justifyContent: 'center', py: 4 }}><CircularProgress aria-label="Loading import jobs" /></Box>
      ) : jobs.length ? (
        <Stack spacing={2}>{jobs.map((job) => <JobCard key={job.id} job={job} busy={busyJobs.has(job.id)} onAction={act} />)}</Stack>
      ) : !pollError && (
        <Paper variant="outlined" sx={{ p: 4, textAlign: 'center', borderRadius: 2 }}>
          <Typography color="text.secondary">Your import jobs will appear here after you submit a URL.</Typography>
        </Paper>
      )}
      <Typography variant="body2" color="text.secondary" sx={{ mt: 3 }}>
        Can’t finish an online import? Follow the{' '}
        <Link href={EXPORT_GUIDE} target="_blank" rel="noopener noreferrer">authorized creator-export workflow</Link>.
      </Typography>
    </Box>
  )
}
