# YouTube AI Growth (independent QC gate)

An isolated, standard-library-only research and quality-control layer. It does not import, call, patch, or schedule the Auto Video Publisher. It creates a review report and a manual-review handoff manifest **only** for content that passes the hard gates.

## Pipeline

1. **Outlier Research** — ranks supplied public-video observations by views-per-subscriber and views-per-day. Inputs must be collected lawfully and retain source URLs/timestamps. This is a preliminary proxy, not a matched-format or fixed-window baseline.
2. **Idea Validation** — compares an original idea with the observed outlier set; reports evidence coverage and relative topic traction. It does not claim guaranteed views.
3. **Packaging** — checks title, thumbnail concept, and opening hook are present and explicitly marked as aligned.
4. **Quality Control** — scores originality, rights evidence, opening 30 seconds, retention structure, and packaging.
5. **Approval gate** — score >= 80/100 and every hard gate must pass. Otherwise status is HELD.

## Run

```bash
python youtube_ai_growth/engine.py analyze youtube_ai_growth/examples/candidate.json --out report.json
python -m unittest discover -s youtube_ai_growth -p 'test_*.py' -v
```

Input contract: see `examples/candidate.json` (deliberately HELD). All evidence fields are assertions supplied by the content owner/reviewer; the engine does not independently verify copyright ownership, originality, asset identity or YouTube analytics.

- Inputs must be a UTF-8 JSON object, at most 256 KiB, with unique object keys and finite numbers.
- Research: 3–50 distinct valid 11-character YouTube IDs with matching canonical watch URLs, timezone-aware observation timestamps, positive integer views and subscribers, and numeric video age (1–3650 days). Missing or malformed research is not counted.
- Idea: nonempty topic and at least 3 distinct evidence rows referencing an identical video ID/view count from research. These remain owner-supplied assertions; no guaranteed traction.
- Packaging, originality, and rights evidence require bounded nonempty strings and explicit boolean confirmation; at least 3 distinct narrative beats are required.
- Both video and thumbnail require separate opaque asset IDs (10–128 letters, digits, hyphens or underscores), not placeholder text, paths or URLs. They are not resolved or verified by this layer.
- Score >= 80 plus all hard gates yields a local review artifact, not authorization to publish. A HELD result returns exit code 2. Invalid input is HELD; output must be a new file and cannot overwrite the input, another existing file, or use a symlink.

## Safety / integration boundary

- No YouTube OAuth, uploads, publishing API, Google Drive writes, Neon writes, or Auto Video Publisher imports.
- No workflow schedule is added. No publisher workflow, cron, secret, channel, or existing file is changed.
- The handoff manifest is a local JSON artifact. It is **not** automatically sent to the publisher. A separate integration requires a later explicit review and permission.
- CTR, average view duration, audience retention, and first-30-second drop-off remain unknown (null). This pre-publication engine does not ingest analytics, and does not fabricate measured values.
- Use public video data only within platform terms and applicable law. Do not scrape private data or copy scripts, footage, thumbnails, or distinctive creative expression.
