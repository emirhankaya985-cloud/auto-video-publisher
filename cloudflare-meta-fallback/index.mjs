// Independent scheduler only: never reads media, calls Meta, or retries a POST.
const REPOSITORY = 'emirhankaya985-cloud/auto-video-publisher';
const WORKFLOW = 'public_link_schedule.yml';
const PATH = '.github/workflows/' + WORKFLOW;
const BASE = 'https://api.github.com/repos/' + REPOSITORY;
const ACTIVE = new Set(['queued', 'in_progress', 'requested', 'waiting', 'pending']);
const ROUTES = [
  ['tarladaki', 'Europe/Istanbul', [9, 12, 15, 18, 21], 7],
  ['penguen', 'Europe/Istanbul', [9, 12, 15, 18, 21], 37],
  ['gonle', 'Europe/Istanbul', [9, 12, 15, 18, 21], 37],
  ['film', 'Europe/Istanbul', [10, 12, 14, 16, 18], 7],
  ['daily_laugh', 'America/New_York', [9, 12, 15, 18, 21], 7],
];

export function slotsAt(time) {
  if (!Number.isSafeInteger(time) || !Number.isFinite(new Date(time).getTime())) return [];
  return ROUTES.flatMap(([route, timeZone, hours, minute]) => {
    const parts = Object.fromEntries(new Intl.DateTimeFormat('en-CA', {
      timeZone, year:'numeric', month:'2-digit', day:'2-digit',
      hour:'2-digit', minute:'2-digit', hourCycle:'h23',
    }).formatToParts(new Date(time)).map(p => [p.type, p.value]));
    // One independent check twenty minutes after the native :07/:37 trigger.
    if (!hours.includes(Number(parts.hour)) || Number(parts.minute) !== minute + 20) return [];
    const from = time - (20 * 60000) - (time % 60000);
    return [{route, from, time, key:`${route}:${parts.year}-${parts.month}-${parts.day}:${parts.hour}:${minute}`}];
  });
}

// Only GETs may be retried; a POST can have reached GitHub even on timeout.
async function github(path, env, fetcher, options = {}) {
  if (!env.GITHUB_TOKEN) throw new Error('credential_missing');
  const read = !options.method || options.method === 'GET';
  for (let attempt = 0; attempt < (read ? 2 : 1); attempt++) {
    let response;
    try {
      response = await fetcher(BASE + path, {
        ...options, redirect:'error', signal:AbortSignal.timeout(read ? 20000 : 15000),
        headers:{Accept:'application/vnd.github+json', 'X-GitHub-Api-Version':'2022-11-28',
          'User-Agent':'avp-durable-fallback', Authorization:'Bearer ' + env.GITHUB_TOKEN,
          ...(options.headers || {})},
      });
    } catch (error) {
      const timeout = error?.name === 'TimeoutError' || error?.name === 'AbortError';
      if (read && attempt === 0) continue;
      throw new Error(timeout ? 'github_timeout' : 'github_transport_error');
    }
    if (response.ok) return response;
    if (read && attempt === 0 && response.status >= 500 && response.status <= 599) continue;
    throw new Error('github_http_' + response.status);
  }
  throw new Error('github_transport_error');
}

export function safeReadReason(error) {
  const code = error?.message;
  if (typeof code === 'string' && (/^github_http_[45][0-9]{2}$/.test(code) ||
    ['credential_missing','github_timeout','github_transport_error','history_incomplete',
     'run_identity_unknown','run_status_unknown','job_history_empty','job_route_unknown',
     'publisher_scope_unknown'].includes(code))) return code;
  return 'unclassified_read_error';
}

function complete(payload, key) {
  if (!payload || !Array.isArray(payload[key]) || !Number.isSafeInteger(payload.total_count)
      || payload.total_count !== payload[key].length || payload.total_count >= 100)
    throw new Error('history_incomplete');
  return payload[key];
}

export async function evaluate(slot, env, fetcher = fetch) {
  const query = new URLSearchParams({branch:'main', created:'>=' + new Date(slot.from - 180000).toISOString(), per_page:'100'});
  const runs = complete(await (await github(`/actions/workflows/${WORKFLOW}/runs?${query}`, env, fetcher)).json(), 'workflow_runs');
  for (const run of runs) {
    if (!Number.isSafeInteger(run.id) || run.id <= 0 || run.head_branch !== 'main'
        || run.path !== PATH || run.head_repository?.full_name !== REPOSITORY)
      throw new Error('run_identity_unknown');
    if (ACTIVE.has(run.status)) return {state:'hold', reason:'publisher_active'};
    if (run.status !== 'completed' || !Number.isFinite(Date.parse(run.created_at)))
      throw new Error('run_status_unknown');
    const jobs = complete(await (await github(`/actions/runs/${run.id}/jobs?filter=all&per_page=100`, env, fetcher)).json(), 'jobs');
    if (!jobs.length) throw new Error('job_history_empty');
    let recognized = false;
    for (const job of jobs) {
      if (typeof job.name !== 'string') throw new Error('job_route_unknown');
      const match = /^meta \(([a-z_]+)\)$/.exec(job.name);
      if (!match) continue;
      recognized = true;
      // A failed/held provider attempt is never blindly retried here.
      if (match[1] === slot.route) return {state:'hold', reason:'route_already_attempted'};
    }
    if (!recognized) throw new Error('publisher_scope_unknown');
  }
  return {state:'missing_attempt', reason:'native_route_tick_absent'};
}

export async function dispatchOnce(slot, env, storage, fetcher = fetch, now = Date.now(), clock = () => performance.now()) {
  if (!slotsAt(slot.time).some(s => s.key === slot.key && s.from === slot.from && s.route === slot.route)
      || Math.abs(now - slot.time) > 120000) return {state:'hold', reason:'stale_or_invalid_tick'};
  if (!['enabled', 'dry-run'].includes(env.FALLBACK_MODE)) return {state:'disabled'};
  const started = clock();
  const expired = () => Math.abs(now + Math.max(0, clock() - started) - slot.time) > 120000;
  const decision = await evaluate(slot, env, fetcher);
  if (expired()) return {state:'hold', reason:'stale_or_invalid_tick'};
  // The Film :15 recovery family has no verified normal/no-op distinction yet.
  if (slot.route === 'film') return {state:'hold', reason:'film_recovery_proof_unavailable'};
  if (decision.state !== 'missing_attempt' || env.FALLBACK_MODE === 'dry-run') return decision;
  // Reserve durably BEFORE POST. Unknown HTTP outcomes retain the reservation;
  // a redelivered Cron event, cold start or transport error cannot re-dispatch.
  const reserved = await storage.transaction(async tx => {
    if (await tx.get('reservation')) return false;
    await tx.put('reservation', {slot:slot.key, time:now, status:'dispatch_reserved'});
    return true;
  });
  if (!reserved) return {state:'hold', reason:'slot_already_reserved'};
  if (expired()) return {state:'hold', reason:'stale_after_reservation'};
  try {
    await github(`/actions/workflows/${WORKFLOW}/dispatches`, env, fetcher, {
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({ref:'main', inputs:{mode:'external_slot', account_scope:slot.route, external_slot_epoch:String(slot.from / 1000)}}),
    });
    await storage.put('reservation', {slot:slot.key, time:now, status:'dispatch_accepted'});
    return {state:'dispatched', route:slot.route, slot:slot.key};
  } catch {
    return {state:'hold', reason:'dispatch_outcome_unknown_slot_reserved'};
  }
}

export class MetaFallbackSlot {
  constructor(state, env) { this.state = state; this.env = env; }
  async fetch(request) {
    try {
      return Response.json(await dispatchOnce(await request.json(), this.env, this.state.storage));
    } catch (error) { return Response.json({state:'hold', reason:'github_read_unverified', detail:safeReadReason(error)}); }
  }
}

export default {
  fetch() { return new Response('Not found', {status:404}); },
  async scheduled(event, env, context) {
    if (Math.abs(Date.now() - event.scheduledTime) > 120000 || !env.META_FALLBACK_SLOTS) return;
    for (const slot of slotsAt(event.scheduledTime)) {
      const stub = env.META_FALLBACK_SLOTS.get(env.META_FALLBACK_SLOTS.idFromName(slot.key));
      context.waitUntil(stub.fetch(new Request('https://scheduler.internal/tick', {
        method:'POST', body:JSON.stringify(slot),
      })).then(async response => console.log(JSON.stringify(await response.json()))));
    }
  },
};
