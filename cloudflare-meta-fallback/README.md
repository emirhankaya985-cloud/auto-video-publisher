# Independent Meta fallback

This replaces the undeployed Hello World Worker on the existing
`auto-video-publisher-fallback` Cloudflare service. It runs independently of
GitHub cron at :27 and :57 UTC and checks each regular account twenty minutes
after that account's native :07/:37 tick. Daily Laugh follows America/New_York
including daylight saving; the other regular Meta targets follow Istanbul. Film is conservatively held in independent fallback pending conclusive recovery-only no-op provenance; its native workflow is unchanged.
ToonZone and Film Second remain outside the fallback because they were paused.

The Worker reads only this repository's publisher workflow history. A queued or
running publisher, an existing same-route attempt (including a failed attempt),
partial history, bad origin, or an API error holds publication. If the route's
tick is completely absent, it dispatches only that normal route. The normal
publisher's rights, identity, daily quota, shared history, quality, serial order,
and uncertain-result protections remain in force. Its dispatch does not run X.

One SQLite Durable Object per account/slot atomically reserves the dispatch
before its POST. Redelivered cron events, cold starts, or an unknown HTTP result
cannot issue another dispatch for that slot. An unknown result stays reserved;
there is no blind POST retry. Public HTTP access is disabled.

## Reviewed deployment

1. Use the existing Workers Free account and an Editor credential limited to
   this exact Worker. Retain its existing `GITHUB_TOKEN` secret, which needs only
   repository Actions read/write; no Meta token is sent to Cloudflare.
2. `npx wrangler deploy --config cloudflare-meta-fallback/wrangler.toml`
   creates the SQLite Durable Object binding and installs the independent cron
   with `FALLBACK_MODE=dry-run`. No dispatch occurs in that mode.
3. Check scheduled dry-run logs first. After reviewing exact Worker authorization,
   set repository variable `META_EXTERNAL_FALLBACK_ENABLED=true` only if intended,
   then enable the Worker. The publication workflow independently requires the
   master stop switch to be true, verifies the requested UTC slot under the
   same route lock, rejects competing attempts and enforces one fresh source.
   No catch-up, other platforms, owner notifications, or existing upload resumes.
4. Observe an actual cron log and, for a genuinely missing native tick, the
   normal exact-route GitHub run plus provider post ID receipt. A dry-run log or
   HTTP 204 dispatch acceptance is not proof of a published video.

Rollback: set `FALLBACK_MODE=disabled` and redeploy. Retain Durable Object state
and all publisher receipts. Do not revert to Hello World or erase reservations.

Tests: `node --test cloudflare-meta-fallback/index.test.mjs` (no real API calls).

SQLite Durable Objects support Workers Free: see the
[Cloudflare storage and migration documentation](https://developers.cloudflare.com/durable-objects/reference/durable-objects-migrations/).
