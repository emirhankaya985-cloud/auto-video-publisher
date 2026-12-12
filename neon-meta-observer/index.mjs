
const repo = 'emirhankaya985-cloud/auto-video-publisher';
const base = 'https://api.github.com/repos/' + repo;
const workflow = 'public_link_schedule.yml';
const active = new Set(['queued','in_progress','requested','waiting','pending']);
const routes = [
 ['tarladaki','Europe/Istanbul',[9,12,15,18,21],27],
 ['penguen','Europe/Istanbul',[9,12,15,18,21],57],
 ['gonle','Europe/Istanbul',[9,12,15,18,21],57],
 ['daily_laugh','America/New_York',[9,12,15,18,21],27],
]; // Film is deliberately excluded: its recovery no-ops are ambiguous.
const utc = /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?Z$/;
const reply = (obj,status=200) => Response.json(obj,{status,headers:{'Cache-Control':'no-store'}});
function due(time) {
 return routes.filter(([,timeZone,hours,minute]) => {
  const parts = Object.fromEntries(new Intl.DateTimeFormat('en-GB',{timeZone,hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).formatToParts(new Date(time)).map(p=>[p.type,Number(p.value)]));
  return hours.includes(parts.hour) && parts.minute === minute;
 }).map(([route])=>route);
}
async function read(path,signal,fetcher,key) {
 const res=await fetcher(base+path,{method:'GET',redirect:'error',signal,
  headers:{Accept:'application/vnd.github+json','X-GitHub-Api-Version':'2022-11-28','User-Agent':'neon-avp-readonly-shadow'}});
 if(!res.ok) throw new Error('github_http');
 const obj=await res.json();
 if(!Array.isArray(obj?.[key]) || !Number.isSafeInteger(obj.total_count) || obj.total_count!==obj[key].length || obj.total_count>=20) throw new Error('history_incomplete');
 return obj[key];
}
export function createHandler({now=Date.now,fetcher=fetch,logger=console}={}) {
 return async function handle(req) {
  const path=new URL(req.url).pathname;
  if(path==='/healthz'&&req.method==='GET') return reply({status:'ok',mode:'observe_only'});
  if(path!=='/cron'||req.method!=='POST') return new Response(null,{status:404});
  // Neon strips public x-neon-* headers, then adds this header to its own trigger deliveries.
  const invocation=req.headers.get('x-neon-trigger-invocation-id');
  if(!invocation||invocation.length>256) return new Response(null,{status:401});
  let body;
  try { body=await req.json(); } catch { return new Response(null,{status:400}); }
  if(body?.invocation_id!==invocation) return new Response(null,{status:401});
  const scheduled=body?.data?.scheduled_at;
  if(body?.version!==1||body?.trigger?.type!=='schedule'||body?.trigger?.name!=='meta-shadow'||
     typeof body?.trigger?.id!=='string'||!body.trigger.id||typeof scheduled!=='string'||!utc.test(scheduled)) return new Response(null,{status:400});
  const time=Date.parse(scheduled);
  if(!Number.isFinite(time)||Math.abs(now()-time)>300000) return reply({status:'ignored_stale_tick'});
  const accounts=due(time), signal=AbortSignal.timeout(6500);
  const query=new URLSearchParams({branch:'main',created:'>='+new Date(time-1380000).toISOString(),per_page:'20'});
  const report={event:'meta_shadow_tick',scheduled_at:new Date(time).toISOString(),mode:'observe_only'};
  try {
   // One GitHub GET even out of slot; quiet-window ticks prove independent connectivity.
   const runs=await read('/actions/workflows/'+workflow+'/runs?'+query,signal,fetcher,'workflow_runs');
   if(runs.length>6) throw new Error('run_budget');
   const states=Object.fromEntries(accounts.map(a=>[a,'missing_attempt']));
   for(const run of runs) {
    if(!Number.isSafeInteger(run?.id)||run.id<1||run.head_branch!=='main'||
       run.path!=='.github/workflows/'+workflow||run.head_repository?.full_name!==repo) throw new Error('run_identity');
    if(active.has(run.status)) {
     for(const a of accounts) states[a]='hold_active_run';
     break;
    }
    if(run.status!=='completed') throw new Error('run_status');
    if(!accounts.length) continue;
    const jobs=await read('/actions/runs/'+run.id+'/jobs?filter=all&per_page=20',signal,fetcher,'jobs');
    const attempted=new Set(jobs.map(j=>/^meta \(([a-z_]+)\)$/.exec(j?.name)?.[1]).filter(Boolean));
    if(!attempted.size) throw new Error('job_scope');
    for(const a of accounts) if(attempted.has(a)) states[a]='attempt_seen_not_publication';
   }
   logger.info(JSON.stringify({...report,github:'read_ok',routes:states}));
   return reply({status:'observed',mode:'observe_only'});
  } catch {
   logger.info(JSON.stringify({...report,github:'read_unverified'}));
   return reply({status:'read_unverified',mode:'observe_only'});
  }
 };
}
export default {fetch:createHandler()};

