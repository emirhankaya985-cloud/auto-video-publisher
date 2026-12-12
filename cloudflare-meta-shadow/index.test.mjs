import test from 'node:test';
import assert from 'node:assert/strict';
import {evaluate,matchedSlot} from './index.mjs';
const run={workflow_id:393677921,id:100,status:'completed',head_branch:'main'};
const mock=(runs=[],jobs=[], runTotal=runs.length,jobTotal=jobs.length)=>async (u,o)=>{
  assert.equal(o.method,undefined);
  assert.ok(u.startsWith('https://api.github.com/repos/emirhankaya985-cloud/auto-video-publisher/'));
  return new Response(JSON.stringify(u.includes('/jobs?')?{total_count:jobTotal,jobs}:{total_count:runTotal,workflow_runs:runs}));
};
const slot=(time)=>matchedSlot(Date.parse('2026-12-12T'+time+':00Z'));
test('exact shadow clock and active route matrix',()=>{
  assert.equal(slot('09:55').route,'tarladaki');assert.equal(slot('15:55').route,'gonle');assert.equal(slot('20:55').route,'daily_laugh');
  assert.equal(slot('09:50'),null);assert.equal(slot('09:00'),null);
});
test('read-only candidate, attempted and unknown scopes',async()=>{
  const s=slot('09:55'); assert.equal((await evaluate(s,mock([]))).state,'missing_attempt');
  assert.equal((await evaluate(s,mock([run],[{name:'meta (tarladaki)'}]))).reason,'route_already_attempted');
  assert.equal((await evaluate(s,mock([run],[{name:'meta (film)'}]))).state,'missing_attempt');
  assert.equal((await evaluate(s,mock([run],[{name:'plan'}]))).reason,'publisher_scope_unknown');
});
test('incomplete, active, and API errors fail closed',async()=>{
  const s=slot('09:55');
  assert.equal((await evaluate(s,mock([run],[{name:'meta (film)'}],1,2))).reason,'job_history_incomplete');
  assert.equal((await evaluate(s,mock([{...run,status:'queued'}]))).reason,'publisher_active');
  assert.equal((await evaluate(s,mock([],[],21))).reason,'run_history_incomplete');
  assert.equal((await evaluate(s,async()=>new Response('',{status:403}))).reason,'github_read_unverified');
});
