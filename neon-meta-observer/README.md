# Meta schedule observer (Neon)

This independent **observation-only** function checks public GitHub Actions
history for the normal Meta slots. It does not dispatch a workflow, contact
Meta, read media, or publish. A logged job attempt is not a publication
receipt. Film is deliberately excluded because its legacy recovery no-ops
cannot be distinguished reliably from normal work by the observer.

- Use a Neon schedule trigger named `meta-shadow` for the Function, POST to
  `/cron` at `27,57 * * * *` (UTC). The native proxy strips public
  `x-neon-*` headers. The Function accepts only the matching provider header
  and version-1 schedule payload and discards stale occurrences.
- `GET /healthz` returns a static readiness response. In Neon function logs,
  look for `meta_shadow_tick` with `github: read_ok` as proof of a scheduled
  observation, or `read_unverified` when outcome is unknown. A quiet window
  still checks GitHub once but reports no route decisions.
- Test offline with Node 24: `node --test neon-meta-observer/index.test.mjs`.
  For packaging, put `index.mjs` at the root of the deployment ZIP; no packages
  or secrets are needed. Test files and this README are not runtime inputs.
