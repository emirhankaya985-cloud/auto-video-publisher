# Legacy Cloudflare observer and D1 batch API

The legacy Worker cannot trigger publication. The checked-in cron configuration
remains disabled. An old `FALLBACK_MODE=enabled` setting is rejected without
calling GitHub. Optional `dry-run` only observes GitHub workflow history with
GET requests; it does not need a GitHub token with write permission and does not
trigger a workflow, even if stale activity is observed.

For independent publication recovery, use the separate
[slot-specific Meta fallback](../cloudflare-meta-fallback/README.md). It stays
dry-run by default. Its dedicated `external_slot` entry point checks the exact
route and publication window and requires separate opt-in.

The separately configured authenticated D1 batch API remains unchanged. Its
batch creation, target claim, completion, and status operations are independent
of the scheduled observer mode.
