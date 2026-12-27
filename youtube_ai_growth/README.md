# YouTube AI Growth (independent QC gate)

An isolated, standard-library-only research and quality-control layer. It does not import, call, patch, or schedule the Auto Video Publisher. It creates a review report and a publisher-ready handoff manifest **only** for content that passes the hard gates.

## Pipeline

1. **Outlier Research** — ranks supplied public-video observations by views-per-subscriber and views-per-day. Inputs must be collected lawfully and retain source URLs/timestamps.
2. **Idea Validation** — compares an original idea with the observed outlier set; reports evidence coverage and relative topic traction. It does not claim guaranteed views.
3. **Packaging** — checks title, thumbnail concept, and opening hook are present and explicitly marked as aligned.
4. **Quality Control** — scores originality, rights evidence, opening 30 seconds, retention structure, and packaging.
5. **Approval gate** — score >= 80/100 and every hard gate must pass. Otherwise status is HELD.

## Run

```bash
python youtube_ai_growth/engine.py analyze youtube_ai_growth/examples/candidate.json --out report.json
python -m unittest discover -s youtube_ai_growth -p 'test_*.py' -v
```

Input contract: see `examples/candidate.json`. All evidence fields are assertions supplied by the content owner/reviewer; the engine does not independently verify copyright ownership, originality, or YouTube analytics.

## Safety / integration boundary

- No YouTube OAuth, uploads, publishing API, Google Drive writes, Neon writes, or Auto Video Publisher imports.
- No workflow schedule is added. No publisher workflow, cron, secret, channel, or existing file is changed.
- The handoff manifest is a local JSON artifact. It is **not** automatically sent to the publisher. A separate integration requires a later explicit review and permission.
- CTR, watch time, audience retention, and first-30-second drop-off are tracked as post-publication metrics only when valid analytics data is supplied; they are not fabricated during pre-publication scoring.
- Use public video data only within platform terms and applicable law. Do not scrape private data or copy scripts, footage, thumbnails, or distinctive creative expression.
