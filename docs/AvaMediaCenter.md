# Set up Ava Media Center

Ava Media Center builds this repository's Fireshare frontend and backend, including an admin **Import from Instagram** screen. Its two persistent background workers reuse the existing importer: the downloader can access Instagram but cannot access the library; the publisher can verify, copy, and index library files but has **no network**. Neither worker mounts the Docker socket. Private staging is never mounted into the web application.

## Start a new library

Use Docker with Compose v2 and a non-root host account. Clone Ava's repository and prepare the bind mounts:

```sh
git clone https://github.com/vitorcalvi/ava-media-center.git
cd ava-media-center
git switch feature/instagram-web-import
mkdir -p ava-media-data/{data,processed,images,videos,private}
chmod 700 ava-media-data/private
mkdir -p ava-media-data/private/{intake,state,jobs/control,jobs/progress,jobs/results}
install -m 600 .env.ava.example .env
```

Edit `.env`: set a strong, unique `AVA_ADMIN_PASSWORD` and match `AVA_UID` and `AVA_GID` to the directory owner's IDs (`id -u` and `id -g`). The stack refuses to start without a nonempty password. Keep `.env`, private state, and library data out of source archives. They are excluded from Git.

```sh
docker compose -f compose.media.yml build
docker compose -f compose.media.yml up -d --wait
```

Open <http://127.0.0.1:8080> and sign in. The web service binds to loopback by default. Change `AVA_PORT` in `.env` if needed. The default application image is `ava-media-center:local`, built from `Dockerfile.lite`; the stock `shaneisrael/fireshare:latest-lite` image does **not** contain the screen or API and cannot serve this feature.

The default stack starts `fireshare`, `instagram-download-worker`, and `instagram-publish-worker`. Worker limits bound concurrency, memory, CPU, and process count. The publisher waits for Fireshare's database migrations and health check before it starts. The CLI services start only when explicitly selected with the `import` profile or `docker compose run`.

## Import from the browser

1. Sign in as an administrator. Create a destination in Fireshare's **File Manager** if necessary; existing video folders appear in the import screen.
2. Open **Import from Instagram** in the navigation.
3. Paste a profile, Reel, or video-post URL. Examples: `https://www.instagram.com/creator/`, `https://www.instagram.com/reel/SHORTCODE/`, or `https://www.instagram.com/p/SHORTCODE/`.
4. Choose an existing folder and confirm you own the media or have permission to copy it.
5. Click **Download & import**. This authorizes copying a verified, complete batch into that folder. It does not authorize public sharing.

The job runs outside the HTTP request. Its progress and history persist on disk, so closing the page or restarting services does not erase the job. The screen reports discovered, downloaded, skipped, failed, and imported counts when available. Photos are skipped; videos listed under both posts and Reels are deduplicated. A Reel/post URL fetches only that item's video media, including video members of a carousel.

“All” means **all videos discoverable through the supported anonymous access path**. It excludes private accounts, Stories, login-only media, and anything Instagram does not return through that path. Instagram may deny anonymous requests even for a public profile. The importer does not accept session cookies, bypass login requirements, rotate identities to evade limits, or silently retry throttled access.

There is no default clip sample limit on web jobs. Explicit resource safety limits still apply: at most 5,000 video candidates, 10,000 enumerated posts, 2 GiB per clip, 8 GiB staged per batch, and one hour per discovery run. At least 10 GiB of disk space must remain free. Reaching a limit is an **incomplete job**, never a successful truncated import.

### Completion, failures, and retry

| Status | Meaning and next action |
| --- | --- |
| Queued / downloading / verifying | The worker is discovering videos and privately validating them. You can leave the page. |
| Incomplete | A limit, denied/throttled source, failed clip, or verification issue prevented complete coverage. Successfully fetched media stays in private staging. Wait for access to be allowed and choose Resume, or use a creator export. |
| Cancelled | The request stopped before publishing; private verified downloads are retained for a later resume. |
| Publishing / indexing | The verified batch is being copied and Fireshare's scanner is indexing it. Once copying starts, the job finishes that durable phase rather than accepting a cancellation that could leave misleading status. |
| Copied, indexing failed | Copies exist, but the scanner has not confirmed the expected records in the chosen folder. Use **Retry indexing** after correcting the underlying issue; it does not download the media again. |
| Imported | The scanner confirmed the actual available records in the selected folder. |

Resuming re-enumerates the source as necessary and reuses verified saved files. A restart cannot overwrite a different destination file. Repeating an import skips content already present in the selected folder. An existing item in another folder can require a separate decision because Fireshare identifies media by content; the importer does not move existing videos or change their visibility to satisfy the new job.

Incomplete batches never become eligible merely because they contain a few valid videos. Hashes, file sizes, source coverage, and media validation remain required. If no videos are discoverable, the job explains that result rather than claiming that files were imported.

### Privacy and sharing

Before publishing, media lives in the private state directory, outside `/videos` and outside all web-server mounts. Browser job responses contain status and counts, not internal filesystem paths or download credentials.

The importer creates new library videos using Fireshare's **link-only** visibility, including when the instance's default visibility is public. They do not appear in the anonymous public feed, and the importer does not return or distribute share links. Link-only is **not admin-only**: Fireshare's existing sharing and visibility controls still govern library videos, and someone with an existing valid viewing link can view link-only media. Change visibility or share a video explicitly in Fireshare when appropriate. Existing clips and instance defaults are not changed by an import.

The destination is selected by a server-resolved existing folder ID. The API does not accept a filesystem destination, and symlinks, traversal, missing folders, and inappropriate folder types are rejected.

## Creator-export fallback

When Instagram will not permit online access, obtain an authorized creator export. The existing offline workflow is preserved. Put an MP4, a directory of MP4s, or a ZIP of MP4s in `ava-media-data/private/intake/` (or your configured private directory):

```sh
docker compose -f compose.media.yml --profile import build instagram-importer
docker compose -f compose.media.yml run --rm instagram-importer stage-export --input creator-export.zip
docker compose -f compose.media.yml run --rm instagram-importer status
docker compose -f compose.media.yml run --rm instagram-importer show --batch BATCH_ID
```

The CLI also supports anonymous profile staging, retaining its explicit optional limit:

```sh
docker compose -f compose.media.yml run --rm instagram-importer fetch --profile creator
```

`--limit 3` is useful for a diagnostic fetch, but an intentionally truncated batch is incomplete and is not eligible to publish. Do not treat it as a complete profile import.

The offline CLI remains an explicit operator workflow. After reviewing a **complete, eligible** batch and deciding that the media may be redistributed, publish it with the original network-disabled publisher:

```sh
mkdir -p ava-media-data/videos/creator
docker compose -f compose.media.yml run --rm instagram-publisher publish --batch BATCH_ID --collection creator
```

For an existing installation, create the folder under `AVA_VIDEOS_DIR` instead. Omitting `--collection` targets the video root. CLI collections must be a single existing, non-symlink folder. The CLI publisher verifies staged content, skips matching content, and refuses to replace a different file. It retains its original visibility behavior: files discovered through this manual CLI route use the instance's scanner defaults. Configure the relevant Fireshare visibility before manually publishing if those defaults are public. The browser importer supplies the stronger automatic link-only guarantee described above.

## Upgrade an existing Ava installation

Back up the existing database/configuration directory, private state, and Compose/`.env` configuration while the application is stopped. Keep the existing video, processed, and image directories. Do not start a second Fireshare application against a live database.

1. Record the current image ID or tag and keep the prior checkout/Compose file so rollback does not depend on a mutable `latest` tag. Stop the old application and any importer workers before taking the database backup.
2. Check out the Ava feature version you intend to run. Merge your existing `.env` values into the updated example, preserving credentials and UID/GID.
3. Point `AVA_DATA_DIR`, `AVA_PROCESSED_DIR`, `AVA_IMAGES_DIR`, and `AVA_VIDEOS_DIR` at the **same existing host directories** used by the old instance. Point `AVA_PRIVATE_DIR` at private state outside the video/image trees. The defaults remain the original `ava-media-data` layout.
4. Create `jobs/control`, `jobs/progress`, and `jobs/results` inside the configured private directory, owned by `AVA_UID:AVA_GID`. Keep existing `state/batches` and `intake` content intact.
5. Build and start the three services:

```sh
docker compose -f compose.media.yml build
docker compose -f compose.media.yml up -d --wait
```

The normal Fireshare startup runs database migrations. The import queue is stored separately from Fireshare's scheduler database, which its original startup script recreates. Preserve the private job directories to keep progress across upgrades. Do not mount the entire private directory, a repository, or a parent directory containing state into `/videos`.

Check that the admin screen loads, that existing clips are still present, and that your existing visibility settings remain correct. No change to a live instance, a reverse proxy, or Cloudflare is needed to review or build the feature.

## Roll back without losing library data

First allow jobs in publishing/indexing to finish, or use Retry indexing to resolve every copied batch, and cancel queued/downloading work. Ava writes private import reservations under `/data/instagram-import-reservations` before copies become visible to its scanner; an older stock image does not understand these reservations. Do not start it over unindexed imported files. Then stop both web workers and Fireshare:

```sh
docker compose -f compose.media.yml stop instagram-download-worker instagram-publish-worker fireshare
```

Restore the prior application image/checkout and its saved Compose configuration, keeping the **same** video, processed, image, and data mounts. Retain the private staging/job directories even if the older image cannot read them; they are outside the public library and can be resumed after returning to this version.

If the older application is compatible with the database, use the existing database so already imported records retain their link-only visibility. If a database downgrade is necessary, restore the matching pre-upgrade database backup **and reconcile any media imported since that backup before enabling automatic scans**; an older stock scanner would apply its configured default visibility to newly discovered files. Keep those later files out of the scan directory until that reconciliation is complete. Never delete or recreate library volumes as a rollback step, and do not use `docker compose down -v` on the real stack.

## Tests and local development

The tests generate synthetic MP4s and mock metadata/download responses. They require no live Instagram access, account, or credential.

With Python 3.12+, Node.js 24, and FFmpeg/FFprobe installed:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e app/server -r instagram-importer/requirements.txt
mkdir -p .test-tmp
export TMPDIR="$PWD/.test-tmp"
python -IB -m unittest discover -s instagram-importer -p 'test_*.py' -v
python -m unittest discover -s tests -p 'test_*.py' -v
npm --prefix app/client ci
npm --prefix app/client run build
(cd app/client && npx playwright install chromium && npm run test:instagram-import:browser)
python tests/docker/run.py
```

The Docker integration test creates a unique disposable Compose project and temporary bind directories. It builds the actual frontend/backend and worker images, serves paginated fixture metadata and synthetic videos on an isolated network, submits URLs through an authenticated HTTP session, then verifies both authenticated Fireshare API results and actual scanner-created database rows in the selected folder. It separately checks the anonymous feed while instance defaults are public, and verifies the containers' staging and network boundaries. It never uses an existing `.env` or library mount. `--no-build` reuses already built test images.

If Docker or its daemon is unavailable, the integration runner exits with a clear **NOT RUN** error; a skipped Docker test is not a successful end-to-end verification. The `Instagram import` GitHub Actions workflow runs the importer tests, application tests, frontend build, and the Docker integration test on disposable CI infrastructure. It does not push an image or deploy an application.
