# Set up Ava Media Center

The optional `compose.media.yml` stack pairs the official Fireshare Lite image with an Instagram importer and a separate, network-disabled publisher. Both importer commands run on demand. This is a command-line companion, not a Fireshare UI plugin.

## Start a new library

Use Docker with Compose v2 and a non-root host account. From the repository directory:

```sh
mkdir -p ava-media-data/{data,processed,images,videos,private}
chmod 700 ava-media-data/private
mkdir -p ava-media-data/private/{intake,state}
install -m 600 .env.ava.example .env
```

Edit `.env`: set a strong, unique `AVA_ADMIN_PASSWORD` and match `AVA_UID` and `AVA_GID` to the directory owner's IDs (`id -u` and `id -g`). The stack refuses to start without a nonempty password. `.env` and `ava-media-data/` are excluded from Git. Keep them out of source archives as well.

```sh
docker compose -f compose.media.yml --profile import build instagram-importer
docker compose -f compose.media.yml up -d fireshare
```

Open <http://127.0.0.1:8080>. The web service binds to loopback by default. Change `AVA_PORT` in `.env` if needed. No VPN, Instagram login session, or Fireshare API token is required by the importer.

**Already running Fireshare?** Set `AVA_VIDEOS_DIR` in `.env` to the absolute host directory your running instance mounts at `/videos`. Build and run only the importer and publisher; do not start a second Fireshare instance. Point only at a dedicated videos directory, never at the repository, `ava-media-data/`, or any directory containing private staging or Fireshare's database. Ensure your configured user can write to the videos directory.

## Stage, review, then publish

Only import media you own or have permission to copy, and only publish media you have permission to redistribute. Start with a small anonymous fetch, substituting the authorized Instagram handle:

```sh
docker compose -f compose.media.yml run --rm instagram-importer fetch --profile creator --limit 3
```

Anonymous access is best-effort. The importer stops on login requirements, access denials and throttling rather than bypassing them. A nonzero exit can still leave a partial batch; inspect its report. For an authorized creator export, put the MP4, directory of MP4s, or ZIP of MP4s in `ava-media-data/private/intake/` instead:

```sh
docker compose -f compose.media.yml run --rm instagram-importer stage-export --input creator-export.zip
```

Use the batch ID printed by staging. `show` reports coverage, errors, checksums and whether the batch is eligible to publish. The private intake and state paths are not mounted into Fireshare.

```sh
docker compose -f compose.media.yml run --rm instagram-importer status
docker compose -f compose.media.yml run --rm instagram-importer show --batch BATCH_ID
```

After you approve redistribution, replace `BATCH_ID` below. For a fresh install this example publishes under `ava-media-data/videos/creator/`. On an existing installation, create `creator` under the configured `AVA_VIDEOS_DIR` instead.

```sh
mkdir -p ava-media-data/videos/creator
docker compose -f compose.media.yml run --rm instagram-publisher publish --batch BATCH_ID --collection creator
```

Omit `--collection` to target the root of Fireshare's videos directory. Collection names must be a single existing, non-symlink folder. The publisher rejects unpublishable batches, verifies each file against the staged manifest, skips matching content already in the selected destination, and refuses to overwrite a different file. It does not change Fireshare’s visibility settings or make any Cloudflare changes. Check the library after Fireshare scans the folder, or use Fireshare's manual scan.

## Offline importer tests

With Python 3.12 and FFmpeg/FFprobe installed:

```sh
python3 -IB -m unittest discover -s instagram-importer -p 'test_*.py' -v
```

The tests generate disposable videos and mock Instagram requests. They do not download real clips or publish to a live library.
