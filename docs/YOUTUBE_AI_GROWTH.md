# YouTube AI Growth: evidence-first research and publication quality gate

This is an upstream **read-only** layer for the four existing YouTube fanout
routes. It does not generate or copy another creator's content, obtain media
from competitors, enable YouTube uploads, alter Meta/Threads routes, change
cron times, renew OAuth, call paid AI APIs, or bypass provider permission gates.

## Actual pipeline

1. Existing daily analytics archive -> preliminary outlier research.
   An independent optional public-competitor read-only adapter uses official
   YouTube Data API channel/playlist/video metadata only, at most four
   explicitly configured public channels and twelve list GETs per daily run.
   Duration buckets are preliminary, not a Shorts classifier or strict evidence.
   No provider calls until the owner configures an already-authorized
   YOUTUBE_GROWTH_PUBLIC_API_KEY and YOUTUBE_GROWTH_COMPETITOR_CHANNELS
   (JSON list of public UC channel IDs); no key or paid service is created by this change.
   The report streams a bounded local JSONL file; no new API calls. A cohort
   must have >=5 distinct videos with actual owner view counts measured around
   day seven, recorded within the last seven days. Since the legacy archive
   lacks a verified format, it is a **mixed-format preliminary** signal only.
   No fresh YouTube data, stale data, or oversized history => unavailable.
2. Owner-reviewed evidence -> candidate validation (idea, audience,
   differentiator; exact source/caption; rights and originality; same-format,
   same-channel, same-niche research; truthful title/thumbnail; first
   30 seconds or entire opening for shorter clips).
3. Score >=80/100 **and** all mandatory checks passed -> exact-source receipt.
   Four mandatory categories (idea, reproducible outlier, packaging, hook)
   are each 20 points. The historical owner-analytics category is another 20
   for actual historical data plus reviewed packaging/retention experiments, not a performance forecast. Missing historical
   metrics stay unknown; no CTR or retention is invented. Shorts uses stayed
   to watch and average percentage viewed, not the long-form CTR/30s model.
4. Existing YouTube bridge requires the same review again before proceeding,
   then verifies the actual downloaded SHA-256 before videos.insert. Every
   other existing identity, archived-intent, deduplication, and media check
   still applies. Saved accepted IDs still reconcile through GET only.
5. The existing schedule emits aggregate quality/research reports without
   publishing, even when YouTube is disabled. Review failures do not stop
   Meta playback or posting. No additional scheduled workflow is created.

The outlier heuristic (max / median >=2, five unique videos, observation age
156–180 hours) is an explicit **research heuristic**, not proof that a new
video will perform similarly. Review evidence is an owner-supplied attestation,
not independent legal verification. Actual thumbnail application, asset
generation, unrestricted competitor scraping and AI content generation are not
part of this change. The current uploader does not change thumbnails.

## Input and local review (no secrets in Git)

Owner-provided, non-public evidence may be supplied locally at
`link-runtime/youtube-growth-evidence.json` (gitignored), or through the
optional `YOUTUBE_GROWTH_EVIDENCE_JSON` secret after owner approval. No secret
is created or changed by this PR. Do not put login tokens, source footage,
private analytics data, personal information, or licensing documents into
the public repository. Evidence references can be local identifiers.

Schema: `{"schema":1,"reviews":{"route:source_id":{...}}}`. Each review:
- `owner_reviewed`, `originality_reviewed`: true only after actual review.
- `media_sha256`, `thumbnail_sha256`, `caption_sha256`: exact approved hashes.
- `rights`: video/audio/thumbnail each owner_created, licensed_verified, or
  public_domain_verified and an evidence_ref; unknown rights always hold.
- `format`: shorts/longform, `niche`, `idea`, `audience`, `differentiator`.
- `research_samples`: 5–50 distinct eleven-character video IDs, single channel_id,
  matching format/niche, integer views, observed_hours 156–180, source set to
  owner_export_or_public_verified only after actual verification.
- `title`, `thumbnail_concept`, `title_thumbnail_truthful`,
  `thumbnail_matches_content`, `opening_hook`, `opening_reviewed`,
  `early_payoff`, `promise_delivered`.
- Optional `historical_metrics`: source owner_youtube_analytics, same format,
  >=5 video_count, long-form impressions_ctr_pct/retention_30s_pct or Shorts
  stayed_to_watch_pct/average_percentage_viewed; add packaging_experiment and retention_experiment.

Run `python youtube_growth.py review --plan link-runtime/plan.json`
or `python youtube_growth.py research --history link-runtime/daily_video_views.jsonl`.
Only aggregate route results, counts and sanitized reason codes are emitted by review.
The optional competitor research report includes public video identifiers and preliminary ratios only.
No real approval examples are committed. No review evidence => HELD, not
a false zero-quality success.

Reference: [YouTube audience retention](https://support.google.com/youtube/answer/9314415)
and [Content performance](https://support.google.com/youtube/answer/12220281).
