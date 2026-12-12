import test from 'node:test';
import assert from 'node:assert/strict';
import {slotsAt, evaluate, dispatchOnce, safeReadReason} from './index.mjs';
const env = {GITHUB_TOKEN:'fixture-only', FALLBACK_MODE:'enabled'};
const at = value => Date.parse(value);
const slot = slotsAt(at('2026-12-12T09:27:00Z')).find(s => s.route === 'tarladaki');
const json = data => Response.json(data);
function storage() {
  const entries = new Map();
  let queue = Promise.resolve();
  const api = {get:async k => entries.get(k), put:async (k,v) => entries.set(k,v)};
  return {...api, transaction(fn) { const out = queue.then(() => fn(api)); queue = out.catch(()=>{}); return out; }};
}
const run = (extra={}) => ({id:10, head_branch:'main', head_repository:{full_name:'emirhankaya985-cloud/auto-video-publisher'},
  path:'.github/workflows/public_link_schedule.yml', created_at:'2026-12-12T09:07:00Z', status:'completed', ...extra});
test('five normal routes, Istanbul hours and New York DST follow native cron', () => {
  assert.deepEqual(slotsAt(at('2026-12-12T09:27:00Z')).map(s=>s.route), ['tarladaki','film']);
  assert.deepEqual(slotsAt(at('2026-12-12T06:57:00Z')).map(s=>s.route), ['penguen','gonle']);
  assert.ok(slotsAt(at('2026-12-12T14:27:00Z')).some(s=>s.route==='daily_laugh'));
  assert.ok(slotsAt(at('2026-06-12T13:27:00Z')).some(s=>s.route==='daily_laugh'));
  assert.ok(!slotsAt(at('2026-12-12T13:27:00Z')).some(s=>s.route==='daily_laugh'));
  assert.deepEqual(slotsAt(at('2026-12-12T09:28:00Z')), []);
  assert.deepEqual(slotsAt(NaN), []);
});
test('matching attempted route holds even failed; unrelated finished route permits missing tick', async () => {
  for (const [route, expected] of [['tarladaki','hold'], ['film','missing_attempt']]) {
    const fetcher = async url => url.includes('/jobs?') ? json({total_count:1,jobs:[{name:`meta (${route})`}]})
      : json({total_count:1,workflow_runs:[run({conclusion:'failure'})]});
    assert.equal((await evaluate(slot,env,fetcher)).state, expected);
  }
});
test('active publisher and incomplete/foreign evidence fail closed', async () => {
  assert.equal((await evaluate(slot,env,async()=>json({total_count:1,workflow_runs:[run({status:'queued'})]}))).reason,'publisher_active');
  for (const payload of [{total_count:2,workflow_runs:[run()]},
    {total_count:1,workflow_runs:[run({head_branch:'other'})]},
    {total_count:1,workflow_runs:[run({head_repository:{full_name:'foreign/repo'}})]}]) {
    await assert.rejects(evaluate(slot,env,async()=>json(payload)));
  }
});
test('two concurrent deliveries dispatch once with only the exact normal route', async () => {
  let posts=0;
  const fetcher=async(_url, options)=>{
    if(options.method==='POST') {
      posts++;
      assert.deepEqual(JSON.parse(options.body),{ref:'main',inputs:{mode:'external_slot',account_scope:'tarladaki',external_slot_epoch:String(slot.from/1000)}});
      return new Response(null,{status:204});
    }
    return json({total_count:0,workflow_runs:[]});
  };
  const db=storage();
  const results=await Promise.all([dispatchOnce(slot,env,db,fetcher,slot.time),dispatchOnce(slot,env,db,fetcher,slot.time)]);
  assert.equal(posts,1);
  assert.ok(results.some(r=>r.state==='dispatched'));
  assert.ok(results.some(r=>r.reason==='slot_already_reserved'));
});
test('unknown POST outcome remains durably reserved across retries', async () => {
  let posts=0;
  const fetcher=async(_url, options)=>{
    if(options.method==='POST') { posts++; throw new Error('network after send'); }
    return json({total_count:0,workflow_runs:[]});
  };
  const db=storage();
  assert.equal((await dispatchOnce(slot,env,db,fetcher,slot.time)).reason,'dispatch_outcome_unknown_slot_reserved');
  assert.equal((await dispatchOnce(slot,env,db,fetcher,slot.time)).reason,'slot_already_reserved');
  assert.equal(posts,1);
});
test('dry-run, disabled, missing auth, late delivery and forged route cannot POST', async () => {
  const fetcher=async(_url, options)=>{assert.notEqual(options.method,'POST');return json({total_count:0,workflow_runs:[]});};
  const db=storage();
  assert.equal((await dispatchOnce(slot,{...env,FALLBACK_MODE:'dry-run'},db,fetcher,slot.time)).state,'missing_attempt');
  assert.equal((await dispatchOnce(slot,{...env,FALLBACK_MODE:'disabled'},db,fetcher,slot.time)).state,'disabled');
  assert.equal((await dispatchOnce(slot,env,db,fetcher,slot.time+120001)).reason,'stale_or_invalid_tick');
  assert.equal((await dispatchOnce({...slot,route:'toonzone'},env,db,fetcher,slot.time)).reason,'stale_or_invalid_tick');
  await assert.rejects(dispatchOnce(slot,{FALLBACK_MODE:'enabled'},db,fetcher,slot.time));
});

test('Film cannot dispatch without verified normal versus recovery-only provenance', async () => {
  const film=slotsAt(at('2026-12-12T13:27:00Z')).find(s=>s.route==='film');
  const get=async (_url, opts)=>{assert.notEqual(opts.method,'POST');return json({total_count:0,workflow_runs:[]});};
  assert.equal((await dispatchOnce(film,env,storage(),get,film.time)).reason,'film_recovery_proof_unavailable');
});

test('transient read timeout and 503 get one bounded retry; no POST retry', async () => {
  for (const first of ['timeout','503']) {
    let gets=0, posts=0;
    const result=await dispatchOnce(slot,env,storage(),async(_url,options)=>{
      if(options.method==='POST') {
        const payload = JSON.parse(options.body);
        assert.deepEqual(payload.inputs,{mode:'external_slot',account_scope:'tarladaki',external_slot_epoch:String(slot.from / 1000)});
        posts++;throw new DOMException('sensitive detail','TimeoutError');
      }
      if(++gets===1) {
        if(first==='timeout') throw new DOMException('sensitive detail','TimeoutError');
        return new Response(null,{status:503});
      }
      return json({total_count:0,workflow_runs:[]});
    },slot.time);
    assert.equal(gets,2);assert.equal(posts,1);
    assert.equal(result.reason,'dispatch_outcome_unknown_slot_reserved');
  }
});
test('auth failures hold immediately; read retry exhaustion holds without POST', async () => {
  for(const status of [401,403,429,503]) {
    let calls=0;
    await assert.rejects(dispatchOnce(slot,env,storage(),async(_url,options)=>{
      assert.notEqual(options.method,'POST');calls++;
      return new Response(null,{status});
    },slot.time), {message:'github_http_'+status});
    assert.equal(calls,status===503?2:1);
  }
});
test('read error diagnostics are allowlisted and never expose provider messages', () => {
  for(const code of ['github_timeout','github_http_401','history_incomplete'])
    assert.equal(safeReadReason(new Error(code)),code);
  assert.equal(safeReadReason(new Error('Bearer private token')),'unclassified_read_error');
});

test('slow GitHub read cannot extend the original dispatch window', async () => {
  let elapsed = 0, requests = 0;
  const result = await dispatchOnce(slot, env, storage(), async (_url, options) => {
    requests++;
    assert.notEqual(options.method, 'POST');
    elapsed = 2000;
    return json({total_count:0,workflow_runs:[]});
  }, slot.time + 119000, () => elapsed);
  assert.equal(requests,1);
  assert.equal(result.reason,'stale_or_invalid_tick');
});

test('late durable reservation is retained without dispatch', async () => {
  let elapsed = 0, requests = 0;
  const db = storage();
  const transaction = db.transaction.bind(db);
  db.transaction = async callback => {
    const result = await transaction(callback);
    elapsed = 2000;
    return result;
  };
  const result = await dispatchOnce(slot, env, db, async (_url, options) => {
    requests++;
    assert.notEqual(options.method, 'POST');
    return json({total_count:0,workflow_runs:[]});
  }, slot.time + 119000, () => elapsed);
  assert.equal(requests,1);
  assert.equal(result.reason,'stale_after_reservation');
});
