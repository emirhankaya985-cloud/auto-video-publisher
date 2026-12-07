# Buffer X video integration

## API and plan constraints

- GraphQL endpoint: `POST https://api.buffer.com` with `Authorization: Bearer $BUFFER_API_KEY`.
- Video posts use `createPost(input:)` and `assets: [{video: {url}}]`. Queue mode follows the X posting schedule configured in Buffer; custom times use `customScheduled` and UTC `dueAt`.
- Buffer must be able to fetch the HTTPS media URL without authentication. `webViewLink` is not a media URL. The worker makes a bounded public `Range` request to validate individual Google Drive MP4s and never changes folder sharing.
- Buffer Free allows three channels and ten queued/scheduled posts per channel. API use is rate-limited; the worker records structured rate-limit responses and pauses at 90% use. A `429` is held for a later workflow run. An ambiguous create result is marked `uncertain` and is never blindly retried.

Official references: [Quick Start](https://developers.buffer.com/guides/getting-started.html), [video post](https://developers.buffer.com/examples/create-video-post.html), [media hosting](https://developers.buffer.com/guides/hosting-media.html), [API limits](https://developers.buffer.com/guides/api-limits.html), [Free plan](https://buffer.com/pricing).

## What the integration does

`buffer_x.py` provides the GraphQL client, X-channel allowlist, media preflight, idempotent job store, queue-cap guard and status reconciliation. `buffer_x_worker.py` reads the existing per-account `plan.json` artifacts in a separate sidecar job after the Meta workflow. It stores X queue state in additive Neon tables from `migrations/20261126_buffer_x.sql`; it does not modify Meta publication records. X video descriptions are empty by owner request. It uses existing ntfy/Telegram notification settings when available.

The `film_sahneleri` route is separate from Film Mağarası. It can stage at most one exact same-stem MP4/TXT pair from `FILM_SAHNELERI_DRIVE_FOLDER_ID` per run. Other routes reuse only the existing plan's single Drive file ID and caption.

## GitHub configuration

The sidecar is skipped unless `BUFFER_X_CONNECTION_CHECK` or `BUFFER_X_ENABLED` is the repository variable `true`.

1. Reuse the existing `BUFFER_API_KEY_1` GitHub Actions secret. `DASHBOARD_DATABASE_URL` is the existing Neon secret used to store the durable queue.
2. In Buffer, connect the X account(s) you intend to use. The Free plan supports up to three channels.
3. Add `BUFFER_X_CHANNEL_ID_<ROUTE>` repository variables for the exact X channel IDs. Supported suffixes: `TARLADAKI`, `GONLE`, `PENGUEN`, `DAILY_LAUGH`, `FILM`, `TOONZONE`, `FILM_SAHNELERI`. Map no more than three, and never map one Buffer channel ID to two routes.
4. For a connection-only check, set `BUFFER_X_CONNECTION_CHECK=true`. This discovers channels but does not queue posts. The API key and channel IDs are still required for route mapping.
5. Keep each `BUFFER_X_RIGHTS_<ROUTE>` variable unset/false until the owner has approved the rights for that route. Exact supported suffixes are listed above.
6. `BUFFER_X_ENABLED=true` enables queue processing, but dry-run remains on by default. For live queueing, explicitly set `BUFFER_X_DRY_RUN=false`; channel mapping and the corresponding rights variable must also be set. Buffer's own X posting schedule controls when queued posts go out. Existing Tarladaki Fasulye and Gönle Düşen video posts use an empty X description as requested by the owner.
7. For Film Sahneleri only, set `FILM_SAHNELERI_DRIVE_FOLDER_ID` as a secret to its distinct approved folder. Do not point it at Film Mağarası's folder.

No X post is created while disabled or in dry-run. The worker does not publish X videos during setup. The initial Drive validation performed for this change was a single 64-byte range read of one shared MP4: the server returned HTTP 206, `video/mp4`, and an MP4 `ftyp` signature. This does not certify the video's full codec compatibility or validate other files. A direct Drive download must remain publicly reachable until Buffer sends the queued post.

## Tests

`python -m unittest -v test_buffer_x.py test_buffer_x_worker.py test_buffer_x_reconcile_readonly.py test_buffer_x_apply_reconciliation.py` uses offline mocks and temporary files; it does not call Buffer, write Neon, or publish. The dedicated PR workflow runs these focused tests under Python 3.12.

## Read-only reconciliation of ambiguous jobs

## Five-minute publication watch and guarded retry

`buffer_x_watch.yml` checks the two configured X channels every five minutes using one
read-only Buffer API request per tick. It records recent failed posts and empty
24-hour queues in a redacted artifact and fails the check when attention is needed.
GitHub scheduled workflows can start late; five minutes is the requested interval,
not a real-time delivery guarantee. The audit cannot manufacture new videos for an
empty queue.

If the existing `BUFFER_X_ENABLED=true` and `BUFFER_X_DRY_RUN=false` production
switches are both set, the follow-up step may retry a failed post **by its existing
Buffer post ID** using `publishPostNow`. Only Gönle Düşen and Tarladaki Fasulye
jobs with an exact Drive source match, current channel mapping, and no other
scheduled/sending/sent copy qualify. It reserves each attempt before the network
call, waits at least 30 minutes between attempts, and caps at three. An ambiguous
API result locks the post for manual reconciliation. Recovery runs at most once
per fifteen minutes to preserve API quota. A later check records `sent`
only when Buffer supplies an external X link and the source/channel match.
Posts with no durable matching job, including manually added Buffer posts, are
reported but never automatically retried. ToonZone is excluded.

The API permits retrying an error post via the experimental `publishPostNow`
mutation; this is subject to Buffer API changes and X network failures. The
watch uses roughly 288 reads per day before retries. Persistent failures can
add up to 96 more reads for each affected route;
rate-limit or incomplete history must stop retries rather than weaken checks.

The manual `Buffer X read-only reconciliation with optional guarded apply` workflow is limited to the `gonle` and `tarladaki` routes and queue statuses `submitting`/`uncertain`. It defaults to read-only: the `apply_exact_sent_matches` input is `false`. The read phase starts a Neon `READ ONLY` transaction and issues only the documented Buffer GraphQL `posts` query. It never calls `createPost` or prints a Buffer asset source URL. A Drive file ID is an exact media match only if the Buffer asset source contains that same ID; time-only candidates remain held.

If an operator explicitly dispatches this workflow from `main` with `apply_exact_sent_matches=true`, the second phase rechecks the same-run report and runs a separate serializable Neon transaction. It updates only unique exact-source matches on the mapped channel: Buffer `sent` plus a post ID and external link becomes queue `sent`; Buffer `error` with an exact source match and post ID becomes queue `failed` with stable `buffer_post_failed` and no retry. Each row update and its event record are committed atomically. Stale states, channel/file mismatches, duplicate IDs, incomplete Buffer history, missing links for sent posts, and time-only matches abort or remain held. The failed Buffer post itself is never modified; the queue error row cannot become pending or be retried by the worker. This opt-in path was tested only with offline mocks; no live database write or workflow dispatch has been performed.

The report contains only file IDs, Buffer post IDs/statuses/times, and public external links. See [Buffer Get Posts With Assets](https://developers.buffer.com/examples/get-posts-with-assets.html) and [Posts & Scheduling](https://developers.buffer.com/guides/posts-and-scheduling.html).
