// Cloudflare Workers Free shadow scheduler. No Meta access, no GitHub writes.
const BASE = 'https://api.github.com/repos/emirhankaya985-cloud/auto-video-publisher';
const WORKFLOW = 393677921;
const ACTIVE = new Set(['queued','in_progress','requested','waiting','pending']);
const SLOTS = [
  {label:'tarladaki_noon', route:'tarladaki', localHour:12, localMinute:7, lag:47},
  {label:'gonle_evening', route:'gonle', localHour:18, localMinute:37, lag:18},
  {label:'daily_laugh_evening', route:'daily_laugh', localHour:23, localMinute:7, lag:48},
];
export function matchedSlot(time) {
  if (!Number.isSafeInteger(time)) return null;
  const d = new Date(time + 3 * 3600000); // Today’s Türkiye schedule: UTC+03.
  const minute = d.getUTCHours()*60 + d.getUTCMinutes();
  for (const s of SLOTS) {
    const due = s.localHour*60+s.localMinute;
    if (minute >= due+s.lag && minute < due+s.lag+5)
      return {...s, from:time-(minute-due+3)*60000, asOf:time};
  }
  return null;
}
const veto = (reason) => ({state:'hold', reason});
async function data(fetcher, p) {
  const response=await fetcher(BASE+p,{headers:{Accept:'application/vnd.github+json','User-Agent':'avp-meta-shadow-v1'},redirect:'error'});
  if (!response.ok) throw new Error('source_unavailable');
  return await response.json();
}
export async function evaluate(slot, fetcher=fetch) {
  try {
    const q=new URLSearchParams({branch:'main',created:'>='+new Date(slot.from).toISOString(),per_page:'20'});
    const runs=await data(fetcher,'/actions/runs?'+q);
    if (!Array.isArray(runs.workflow_runs) || !Number.isSafeInteger(runs.total_count) ||
        runs.total_count!==runs.workflow_runs.length || runs.total_count>=20) return veto('run_history_incomplete');
    for (const run of runs.workflow_runs) {
      if (!Number.isSafeInteger(run.workflow_id)) return veto('workflow_unknown');
      if (run.workflow_id!==WORKFLOW) continue;
      if (!Number.isSafeInteger(run.id)||run.head_branch!=='main') return veto('run_identity_unknown');
      if (ACTIVE.has(run.status)) return veto('publisher_active');
      if (run.status!=='completed') return veto('run_status_unknown');
      const jobs=await data(fetcher,`/actions/runs/${run.id}/jobs?filter=all&per_page=20`);
      if (!Array.isArray(jobs.jobs) || !Number.isSafeInteger(jobs.total_count) ||
          jobs.total_count!==jobs.jobs.length || jobs.total_count>=20 || jobs.total_count===0) return veto('job_history_incomplete');
      let recognized=false;
      for (const j of jobs.jobs) {
        if (typeof j.name!=='string') return veto('job_route_unknown');
        const match=/^meta \(([a-z_]+)\)$/i.exec(j.name);
        if (!match) continue;
        recognized=true;
        if (match[1]===slot.route) return veto('route_already_attempted');
      }
      if (!recognized) return veto('publisher_scope_unknown');
    }
    return {state:'missing_attempt', reason:'shadow_only_no_dispatch'};
  } catch { return veto('github_read_unverified'); }
}
export default {
  async scheduled(event) {
    if (Math.abs(Date.now()-event.scheduledTime)>120000) return;
    const slot=matchedSlot(event.scheduledTime);
    if (!slot) return;
    const result=await evaluate(slot);
    console.log(JSON.stringify({slot:slot.label,...result}));
  },
};
