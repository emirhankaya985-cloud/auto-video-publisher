import test from 'node:test';
import assert from 'node:assert/strict';
import { createHandler } from './index.mjs';

const tick='2026-12-12T18:57:00Z';
const repo='emirhankaya985-cloud/auto-video-publisher';
const workflow='.github/workflows/public_link_schedule.yml';
function delivery({header='abc',change={},path='/cron'}={}) {
  return new Request('https://example.test'+path,{
    method:'POST',
    headers:header?{'x-neon-trigger-invocation-id':header}:{},
    body:JSON.stringify({version:1,invocation_id:'abc',trigger:{type:'schedule',name:'meta-shadow',id:'trigger-1'},
      data:{scheduled_at:tick},...change}),
  });
}
function fixture(caseName='empty', time=tick) {
  const requests=[], logs=[];
  const handle=createHandler({now:()=>Date.parse(time),logger:{info:s=>logs.push(JSON.parse(s))},fetcher:async(url,opt)=>{
    requests.push([url,opt]);
    if(url.includes('/jobs')) return Response.json({total_count:1,jobs:[{name:'meta (gonle)'}]});
    if(caseName==='error') return new Response('',{status:403});
    if(caseName==='partial') return Response.json({total_count:1,workflow_runs:[]});
    if(caseName==='empty') return Response.json({total_count:0,workflow_runs:[]});
    return Response.json({total_count:1,workflow_runs:[{id:42,head_branch:'main',status:caseName,path:workflow,head_repository:{full_name:repo}}]});
  }});
  return {handle,requests,logs};
}
test('health is static and does not contact GitHub',async()=>{
  const {handle,requests}=fixture();
  assert.deepEqual(await(await handle(new Request('https://example.test/healthz'))).json(),{status:'ok',mode:'observe_only'});
  assert.equal(requests.length,0);
});
test('absent or mismatched Neon invocation identity is rejected',async()=>{
  const {handle,requests}=fixture();
  assert.equal((await handle(delivery({header:null}))).status,401);
  assert.equal((await handle(delivery({header:'wrong'}))).status,401);
  assert.equal(requests.length,0);
});
test('other schedule, invalid delivery, or stale occurrence is not observed',async()=>{
  const {handle,requests}=fixture();
  assert.equal((await handle(delivery({change:{trigger:{type:'schedule',id:'trigger-1',name:'wrong'}}}))).status,400);
  assert.equal((await handle(delivery({change:{version:2}}))).status,400);
  assert.equal((await(await handle(delivery({change:{data:{scheduled_at:'2026-12-12T18:39:00Z'}}}))).json()).status,'ignored_stale_tick');
  assert.equal(requests.length,0);
});
test('records missing due attempts without dispatching',async()=>{
  const {handle,requests,logs}=fixture();
  assert.equal((await(await handle(delivery())).json()).status,'observed');
  assert.deepEqual(logs.at(-1).routes,{penguen:'missing_attempt',gonle:'missing_attempt'});
  assert.equal(requests.length,1);
  const [url,opt]=requests[0];
  assert.equal(new URL(url).host,'api.github.com');
  assert.equal(opt.method,'GET');
  assert.ok(!opt.headers.Authorization);
  assert.equal(opt.redirect,'error');
});
test('ignores Film and records an observed job as an attempt, not a publication',async()=>{
  const {handle,requests,logs}=fixture('completed');
  await handle(delivery());
  assert.deepEqual(logs.at(-1).routes,{penguen:'missing_attempt',gonle:'attempt_seen_not_publication'});
  assert.equal(requests.length,2);
  assert.ok(requests.every(([,opt])=>opt.method==='GET'));
});
test('an active run conservatively holds both due decisions',async()=>{
  const {handle,requests,logs}=fixture('queued');
  await handle(delivery());
  assert.deepEqual(logs.at(-1).routes,{penguen:'hold_active_run',gonle:'hold_active_run'});
  assert.equal(requests.length,1);
});
test('HTTP errors or missing history never report absent attempts',async()=>{
  for(const outcome of ['error','partial']) {
    const {handle,logs}=fixture(outcome);
    assert.equal((await(await handle(delivery())).json()).status,'read_unverified');
    assert.equal(logs.at(-1).github,'read_unverified');
    assert.equal('routes' in logs.at(-1),false);
  }
});
test('off-slot performs one read without making route claims',async()=>{
  const {handle,requests,logs}=fixture('empty');
  await handle(delivery({change:{data:{scheduled_at:'2026-12-12T18:58:00Z'}}}));
  assert.equal(logs.at(-1).github,'read_ok');
  assert.deepEqual(logs.at(-1).routes,{});
  assert.equal(requests.length,1);
});
test('Daily Laugh uses New York wall time across daylight saving',async()=>{
  for(const time of ['2026-12-12T20:27:00Z','2026-07-12T19:27:00Z']) {
    const {handle,logs}=fixture('empty',time);
    await handle(delivery({change:{data:{scheduled_at:time}}}));
    assert.deepEqual(logs.at(-1).routes,{daily_laugh:'missing_attempt'});
  }
});
