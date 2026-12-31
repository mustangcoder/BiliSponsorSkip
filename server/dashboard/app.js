'use strict';
const $=s=>document.querySelector(s), pad=n=>String(n).padStart(2,'0');
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const local=t=>new Date((t+28800)*1000).toISOString().slice(5,16).replace('T',' ');
const duration=ms=>{const s=Math.floor(ms/1000);return (s>=3600?pad(Math.floor(s/3600))+':':'')+pad(Math.floor(s/60)%60)+':'+pad(s%60)};
const sum=(a,f)=>a.reduce((n,x)=>n+f(x),0);
const count=(a,f)=>a.filter(f).length;
const hour=3600,day=86400;
let data,span='today',tab='jobs',page=1,slot=null,fetching=false;
const states={gpu_wait:'等待打包',gpu_running:'等待 GPU 结果',gpu_analyze:'待分析',queued:'等待音轨',transcribing:'转录与分析',failed:'失败',ready:'已完成'};
const reasons={video_unavailable:'稿件暂不可见',media_failed:'音轨获取失败',analysis_failed:'分析未完成',gpu_result_invalid:'GPU 回执无效',gpu_failed:'GPU 作业失败',worker_timeout:'节点超时',no_speech:'未识别到语音',download_failed:'下载失败',no_audio:'无公开音轨'};
function period(){
 const now=data.now,midnight=Math.floor((now+28800)/day)*day-28800;
 if(span==='last')return [midnight-6*hour,Math.min(now,midnight+6*hour)];
 if(span==='today')return [midnight,now];
 return [now-(span==='week'?7:1)*day,now];
}
function within(t,limits){return t>=limits[0] && t<limits[1]}
function coverage(j){return j.duration>0?sum(j.ads,a=>a[1]-a[0])/j.duration:0}
const originOf=j=>j.origin==='realtime'||j.origin==='batch'?j.origin:'unknown';
const labels={realtime:'实时播放',batch:'批量扫描',unknown:'来源未知'};
const taken=j=>j.origin==='batch'&&j.source==='CPU';
const percent=(n,total)=>total?(100*n/total).toFixed(1)+'%':'—';

const devices={phone:'手机',tv:'电视',unknown:'未区分'};
const deviceOf=d=>d==='tv'||d==='phone'?d:'unknown';
const stamp=t=>local(t)+':'+pad(t%60);
const taskLabel=j=>j.origin==='realtime'&&j.creator&&j.creator!=='unknown'?
 devices[deviceOf(j.creator)]+'发起':labels[originOf(j)];
function renderDevices(rows,limits,total,hits){
 const since=data.deviceSince,active=Number.isFinite(since)&&since<limits[1];
 const older=total-rows.length,oldHits=hits-count(rows,r=>r.outcome==='hit');
 $('#devices').innerHTML=Object.entries(devices).map(([key,label])=>{
  const list=rows.filter(r=>deviceOf(r.device)===key);
  if(!list.length&&key==='unknown')return '';
  const n=list.length,h=count(list,r=>r.outcome==='hit');
  const last=n?stamp(list[0].at).replace(' ','\n'):'—';
  const cells=active?[n,h,percent(h,n),count(list,r=>r.outcome==='created'),last]:['—','—','—','—','—'];
  return '<tr><th scope="row"><button data-device="'+key+'" title="查看'+label+'请求">'+label+'</button></th>'+
   cells.map(v=>'<td>'+v+'</td>').join('')+'</tr>';
 }).join('');
 $('#deviceNote').textContent=(Number.isFinite(since)?'设备统计始于 '+stamp(since):'暂无设备统计')+
  (older>0?' · 所选时段另有 '+older+' 次历史请求（命中 '+oldHits+' 次），仅计入总数。':'')+
  ' · 点击设备查看明细，新建任务只计首次入队。';
}

let routeKind='all';
const routeReasons={connect_timeout:'连接超时',read_timeout:'读取超时',connect:'连接失败',tls:'TLS 错误',
 relay:'中转失败',http:'HTTP 错误',task:'任务失败',invalid:'响应异常'};
function renderRoutes(){
 const snapshot=data.routes, rows=snapshot?.[span];
 const available=Array.isArray(rows);
 const attempts=available?rows.filter(r=>routeKind==='all'||r[2]===routeKind):[];
 $('#routeCards').innerHTML=['phone','tv'].map(device=>{
  const last=snapshot?.received?.[device];
  const groups=['Altare','ColoCrossing','RackNerd'].map(line=>{
   const list=attempts.filter(r=>r[0]===device&&r[1]===line);
   const n=sum(list,r=>r[4]), ok=sum(list,r=>r[3]==='ok'?r[4]:0);
   const ms=n?Math.round(sum(list,r=>r[5])/n):0;
   const reasons=list.filter(r=>r[3]!=='ok').map(r=>(routeReasons[r[3]]||'其他')+' '+r[4]);
   const time=ms<1000?ms+' ms':(ms/1000).toFixed(2)+' s';
   const cells=n?[n,percent(ok,n),time,sum(list,r=>r[6])]:[available&&last?0:'—','—','—',available&&last?0:'—'];
   return '<tr><th scope="row">'+line+'</th>'+cells.map((v,i)=>'<td'+(i===1&&n?' class="'+(n===ok?'good':'partial')+'"':'')+'>'+v+'</td>').join('')+'</tr>'+
    (reasons.length?'<tr class="routeErrors"><td colspan="5">'+reasons.map(esc).join(' · ')+'</td></tr>':'');
  });
  const report=Number.isFinite(last)?'最近上报 '+stamp(last):available?'等待首次上报':'采集不可用';
  return '<div class="routeDevice"><div class="line"><strong>'+devices[device]+'</strong><small>'+report+'</small></div>'+
    '<table class="origins"><thead><tr><th>线路</th><th>请求</th><th>成功率</th><th>平均耗时</th><th>切入</th></tr></thead><tbody>'+groups.join('')+'</tbody></table></div>';
 }).join('');
 $('#routeNote').textContent=available?'按客户端发起时间统计，平均耗时含超时和失败。切入指自动切到该线路的次数。离线记录恢复后补报。':'暂无线路快照，请检查采集服务。';
}
$('#routeKind').addEventListener('click',e=>{
 const b=e.target.closest('button[data-kind]');
 if(!b)return;
 routeKind=b.dataset.kind;
 for(const item of $('#routeKind').querySelectorAll('button')){
  item.classList.toggle('on',item===b);item.setAttribute('aria-pressed',String(item===b));
 }
 if(data)renderRoutes();
});

function renderSummary(results,limits){
 const [start,end]=limits;
 const since=data.trackingSince;
 const available=Number.isFinite(since)&&since<end&&Array.isArray(data.playback);
 const tracked=available?data.playback.filter(([at])=>within(at,limits)):[];
 const requests=sum(tracked,x=>x[1]),hits=sum(tracked,x=>x[2]);
 renderDevices((data.requests||[]).filter(r=>within(r.at,limits)),limits,requests,hits);
 $('#requests').textContent=available?requests:'—';
 $('#hits').textContent=available?hits:'—';
 $('#rate').textContent=percent(hits,requests);
 $('#tracking').textContent=!available?'该时段尚未采集请求数据':
  (since>start?'从 '+local(since)+' 起统计 · ':'')+'仅复用已完成的 AI 结果计为命中';
 const unknown=results.some(j=>originOf(j)==='unknown');
 $('#sources').innerHTML=Object.entries(labels).map(([origin,label])=>{
  if(origin==='unknown'&&!unknown)return '';
  const jobs=results.filter(j=>originOf(j)===origin);
  const hit=count(jobs,j=>j.ads.length);
  const values=!jobs.length&&!available&&origin!=='unknown'?['—','—','—','—']:
   [jobs.length,hit,sum(jobs,j=>j.ads.length),percent(hit,jobs.length)];
  return '<tr><th scope="row"><span class="kind '+origin+'">'+label+'</span></th>'+
   values.map(v=>'<td>'+v+'</td>').join('')+'</tr>';
 }).join('');
 const moved=count(results,taken);
 $('#takeover').textContent=(available?'批量中 '+moved+' 条由 CPU 接管。':'')+
  (unknown?'历史任务来源未知，单独统计。':'');
}
const outcomes={unavailable:'稿件暂不可见',queued:'新入队',community:'社区已标记',cached:'复用已有任务',deferred:'待重试',unsupported:'时长超限',pending:'处理中'};
const runKinds={regular:'定时扫描',daily:'24 小时查漏',repair:'指定补录',legacy:'历史摘要'};
const openRuns=new Set();
let archived=null;
const dateKey=t=>new Date((t+28800)*1000).toISOString().slice(0,10);
const titleOf=j=>j.title||(j.unavailable?'稿件不可见 · '+j.video:j.video);
function videoMeta(j){
 const author=j.author||'UP 主待补充';
 const name=j.mid?'<a target="_blank" rel="noopener noreferrer" href="https://space.bilibili.com/'+encodeURIComponent(j.mid)+'" title="UID '+esc(j.mid)+'">'+esc(author)+'</a>':esc(author);
 return '<span>'+name+'</span>'+esc(j.video)+(j.published?' · 发布 '+local(j.published):'');
}
const requestOutcomes={created:'新建任务',hit:'缓存命中',reused:'复用已有任务',community:'社区已标记',failed:'已有任务失败',error:'请求失败'};
const requestReasons={
 community_unavailable:'社区查询失败或标记无效',video_unavailable:'稿件不可见',page_not_found:'未找到分 P',
 page_required:'需要指定分 P',unsupported_duration:'时长不支持',bilibili_error:'B 站接口异常',
 resolve_failed:'视频信息解析失败',queue_full:'实时队列已满'
};
function retryLabel(retry){
 if(!retry)return '';
 const failed=['error','failed'].includes(retry.outcome)||retry.status==='failed';
 const done=retry.status==='ready'||retry.outcome==='community'||retry.outcome==='hit';
 const label=failed?'重试失败':done?'重试成功':'重试已受理';
 const detail=retry.outcome==='error'?'HTTP '+retry.code:retry.outcome==='community'?'社区已标记':states[retry.status]||'';
 return '<small class="'+(failed?'red':done?'positive':'')+'">'+label+' · '+stamp(retry.at)+
  (detail?' · '+esc(detail):'')+'</small>';
}
function requestEntry(r){
 const url='https://www.bilibili.com/video/'+encodeURIComponent(r.video)+'/'+
  (r.page?'?p='+encodeURIComponent(r.page):r.cid?'?cid='+encodeURIComponent(r.cid):'');
 const part=(r.page?' · P'+esc(r.page):'')+(r.cid?' · CID '+esc(r.cid):'');
 const info=r.status?taskLabel(r)+' · '+(states[r.status]||'状态未知'):'';
 const error=r.outcome==='error'?'HTTP '+r.code+' · '+(requestReasons[r.reason]||'请求失败'):
  r.error?' · '+(reasons[r.error]||'任务失败'):'';
 const fallback=r.community==='fallback';
 const route=fallback?'社区不可用 · 转 AI 流程':r.community==='recovered'?'切换社区线路成功':'';
 const note=route?'<small class="'+(fallback?'amber':'positive')+'">'+route+'</small>':'';
 const details=r.communityDetail?'<details><summary>查询线路</summary><small>'+esc(r.communityDetail)+'</small></details>':'';
 return '<div class="record request"><div class="title"><a class="video" href="'+url+'" target="_blank" rel="noopener noreferrer">'+esc(titleOf(r))+'</a>'+
  '<div class="meta">'+videoMeta(r)+part+'</div></div><div class="method">'+devices[deviceOf(r.device)]+
  '<small>'+stamp(r.at)+'</small></div><small class="'+(error?'red':r.outcome==='hit'?'positive':'')+'">'+
  esc(requestOutcomes[r.outcome]||'未知')+'</small><div class="chips"><small>'+esc(info+error)+'</small>'+
  retryLabel(r.retry)+note+details+'</div></div>';
}
function scanEntry(run){
 const items=run.items||[],failed=run.status==='failed',running=run.status==='running';
 const detail=items.map(item=>{
  const url='https://www.bilibili.com/video/'+encodeURIComponent(item.video)+'/'+(item.cid?'?cid='+encodeURIComponent(item.cid):'');
  const label=item.decision==='pending'&&failed?'中断待重查':outcomes[item.decision]||'待核对';
  return '<div class="part"><div class="title"><a class="video" href="'+url+'" target="_blank" rel="noopener noreferrer">'+esc(titleOf(item))+'</a>'+
    '<div class="meta">'+videoMeta(item)+(item.cid?' · CID '+esc(item.cid):'')+'</div></div>'+
    '<div class="decision '+(item.decision==='queued'?'positive':item.decision==='deferred'?'red':'')+'">'+
    (item.retry?'重试 · ':'')+label+(item.reason?'<small>'+esc(item.reason)+'</small>':'')+
    (item.retryAt?'<small>重查 '+local(item.retryAt)+' · '+esc(outcomes[item.retryDecision]||'已处理')+'</small>':'')+'</div></div>';
 }).join('');
 const extra=run.kind==='legacy'?'历史记录只有汇总，未保存逐条明细。':failed?'本轮未完成，已保留错误信息。':running?'正在扫描，明细将随快照更新。':'本轮没有需要处理的视频。';
 const window=run.since?'范围 '+local(run.since)+' 至 '+local(run.at)+' · ':'';
 const status=failed?'<b class="red">失败 · '+esc(run.error)+'</b>':running?'<b>进行中</b>':'';
 return '<details class="scan" data-run="'+esc(run.id)+'" '+(openRuns.has(String(run.id))?'open':'')+'><summary>'+
  '<small>'+local(run.at)+'</small><b>'+esc(runKinds[run.kind]||'定时扫描')+'</b>'+status+
  '<span>动态 '+(run.videos??'—')+'</span><span class="positive">入队 '+(run.queued??0)+'</span>'+
  '<span>已有标记 '+(run.community??0)+'</span><span>复用 '+(run.cached??0)+'</span>'+
  (run.unavailable?'<span>不可见 '+run.unavailable+'</span>':'')+'<span>待重查 '+(run.deferred??0)+'</span><span>时长超限 '+(run.unsupported??0)+'</span></summary>'+
  '<div class="scan-body"><div class="hint">'+window+'关注 '+(run.following??'—')+' 人'+
  (run.retries?' · 含上轮待重查 '+run.retries+' 条':'')+(run.finished?' · 结束 '+local(run.finished):'')+'</div>'+
  (detail||'<p>'+extra+'</p>')+'</div></details>';
}

const operations={datasets_create:'上传数据集',datasets_status:'查询数据集',kernels_push:'提交转录',kernels_status:'查询转录状态',kernels_output:'回收转录结果'};
function groupEvents(events){
 const grouped=[],last=new Map();
 for(const e of events){
  const key=JSON.stringify([e.stage,e.reason,e.group,e.op,e.exit,e.part]);
  const previous=last.get(key);
  const gap=e.stage==='批量音频下载'?7200:150;
  if(previous&&(e.group||e.at-previous.at<=gap)){
   previous.at=e.at;previous.times.push(e.at);previous.retry=e.retry;
  }else{
   const row={...e,times:[e.at]};
   grouped.push(row);last.set(key,row);
  }
 }
 return grouped;
}
function runtimeEntry(j){
 const range=j.times.length>1?stamp(j.times[0])+' 至 '+stamp(j.at):stamp(j.at);
 const op=operations[j.op]||'';
 const stage=j.stage+(op?' · '+op:'');
 const reason=j.reason.replace('CalledProcessError',j.group?'命令执行失败':'命令执行失败（旧日志未保存原因）')+
  (j.exit!=null?' · 退出码 '+j.exit:'');
 const state=j.recoveredAt?'轮询已恢复 · '+stamp(j.recoveredAt):j.retry?'当时计划 '+j.retry+' 秒后重试':'';
 const detail=j.times.length>1?'<details><summary>'+j.times.length+' 次同类记录</summary><small>'+j.times.map(stamp).join(' · ')+'</small></details>':'';
 return '<div class="entry"><small>'+range+'</small><b class="'+(j.recoveredAt?'positive':'red')+'">'+esc(stage)+'</b>'+
  '<span>'+esc(reason)+'</span>'+(j.part?'<span>'+esc(j.part)+'</span>':'')+(state?'<small>'+state+'</small>':'')+detail+'</div>';
}
function failureEntry(j){
 if(j.outcome==='error')return requestEntry(j);
 if(j.times)return runtimeEntry(j);
 if(!j.video&&j.error)return '<div class="entry"><small>'+local(j.at)+'</small><b class="red">历史任务失败</b><span>'+esc(j.error)+'</span><small>旧日志未保存视频关联</small></div>';
 if(!j.video)return '<div class="entry"><small>'+local(j.at)+'</small><b class="red">'+esc(j.stage)+'</b><span>'+esc(j.reason)+'</span></div>';
 const retry=j.error==='video_unavailable'&&!j.retried?'已停止重试':j.retried?'重试于 '+local(j.retried)+' · '+(states[j.retryStatus]||'已重新入队'):'尚未重试';
 return '<div class="entry"><small>'+local(j.at)+'</small><b class="red">'+esc(reasons[j.error]||j.error||'任务失败')+'</b>'+(j.detail?'<small>'+esc(j.detail)+'</small>':'')+
  '<span>'+esc(titleOf(j))+' · CID '+esc(j.cid)+'</span><span>'+labels[originOf(j)]+' · '+esc(j.engine)+'</span><small>'+retry+'</small></div>';
}

async function loadArchive(){
 const value=$('#scanDay').value;
 archived=null;page=1;
 if(!value||Date.parse(value+'T00:00:00+08:00')/1000>=data.scanFrom){render();return}
 try{
  const res=await fetch('/api/scans/'+value,{cache:'no-store'});
  if(res.status===401){location.replace('/');return}
  if(!res.ok)throw Error();
  const scans=await res.json();
  if($('#scanDay').value!==value)return;
  archived={day:value,scans};
 }catch{
  if($('#scanDay').value!==value)return;
  archived={day:value,scans:[],failed:true};
 }
 render();
}
function render(){
 const limits=period(),[start,end]=limits;
 const results=data.jobs.filter(j=>j.status==='ready'&&within(j.updated,limits));
 const hit=results.filter(j=>j.ads.length),ranges=hit.flatMap(j=>j.ads);
 const total=sum(results,j=>j.duration), saved=sum(ranges,a=>a[1]-a[0]);
 const cpu=count(results,j=>j.origin&&j.source==='CPU'),gpu=count(results,j=>j.origin&&j.source==='GPU');
 const scans=data.scans.filter(x=>within(x.at,limits)),errors=data.events.filter(x=>within(x.at,limits));
 const scanFailures=scans.filter(r=>r.status==='failed').map(r=>({at:r.at,stage:'关注扫描失败',reason:r.error}));
 const failures=(data.failures||[]).filter(x=>within(x.at,limits));
 const pending=data.jobs.filter(activeJob);
 const ok=data.services.api&&data.services.phone;
 const stale=data.now-data.at>150,logs=data.logsAvailable!==false;
 $('#live').textContent=stale?'数据延迟':ok?'服务在线':'服务异常';
 $('#live').className=ok&&!stale?'tag':'tag amber';
 $('#clock').textContent='概览 '+local(data.at).slice(6);
 $('#warning').hidden=!stale&&ok&&logs;
 $('#warning').textContent=stale?'采集延迟，最近一次成功采集于 '+local(data.at):!ok?'协调器或配对入口未运行，请检查服务。':'系统日志暂不可用，运行事件和节点领取量不完整。扫描、任务和请求统计正常。';
 $('#range').textContent=local(start)+' — '+local(end)+'  ·  北京时间';
 const cards=[['完成识别',results.length,'条','处理时长 '+duration(total)],['检出广告',hit.length,'条','检出占比 '+(results.length?(100*hit.length/results.length).toFixed(1)+'%':'—')],['广告片段',ranges.length,'段','合计 '+duration(saved)+' · 过半 '+count(hit,j=>coverage(j)>.5)+' 条'],['关注扫描',scans.length,'次','扫描失败 '+scanFailures.length+' 次 · 任务失败 '+failures.length+' 次']];
 $('#kpi').innerHTML=cards.map(([name,n,u,desc])=>'<div class="stat"><span>'+name+'</span><strong>'+n+'<b>'+u+'</b></strong><small>'+desc+'</small></div>').join('');
 renderSummary(results,limits);
 renderRoutes();
 draw(results,start,end);
 $('#breakdown').innerHTML='<span>CPU 转录 <b>'+cpu+'</b></span><span>Kaggle GPU <b>'+gpu+'</b></span><span>转录方式未知 <b>'+(results.length-cpu-gpu)+'</b></span><span>社区已标记 <b>'+(sum(scans,s=>s.community||0))+'</b> 次</span>';
 $('#status').textContent=pending.length?'处理中 '+pending.length+' 条':'无排队任务';
 const last=data.scans.filter(r=>r.following!=null).at(-1),next=data.cursor+1800;
 const q=[['关注账号',last?last.following+' 位':'—'],['上次扫描开始',data.cursor?local(data.cursor):'—'],['预计下次',!data.cursor?'—':next<=data.now?'等待更新':local(next)],['Kaggle GPU',data.gpu?data.gpu.state+' · '+data.gpu.count+' 条':'空闲'],['等待打包 / 待重查',count(pending,j=>j.status==='gpu_wait')+' / '+data.pending],['CPU 任务 / 待 AI 分析',count(pending,j=>!j.status.startsWith('gpu_'))+' / '+count(pending,j=>j.status==='gpu_analyze')]];
 const liveCount=count(pending,j=>originOf(j)==='realtime'),batchCount=count(pending,j=>originOf(j)==='batch');
 const otherCount=pending.length-liveCount-batchCount;
 q.unshift(['当前任务来源','实时 '+liveCount+' · 批量 '+batchCount+(otherCount?' · 未知 '+otherCount:'')]);
 $('#queue').innerHTML=q.map(([k,v])=>'<div class="line"><span>'+k+'</span><b>'+esc(v)+'</b></div>').join('');
 $('#nodes').innerHTML=Object.entries({alt:'Altare',colo:'ColoCrossing',rack:'RackNerd'}).map(([key,name])=>{
  const claims=data.claims.filter(c=>c[1]===key&&within(c[0],limits)),seen=data.connected.includes(key)&&!stale;
  return '<div class="node"><div class="line"><strong>'+name+'</strong><span class="tag '+(seen?'':'amber')+'">'+(seen?'已连接':'未观测到')+'</span></div><p>领取 <b>'+(logs?sum(claims,c=>c[2]):'—')+'</b> 片 · 音频 <b>'+(logs?duration(sum(claims,c=>c[3])):'—')+'</b></p></div>';
 }).join('');
 const ads=$('#ads').checked,search=$('#filter').value.toLowerCase().trim();
 const origin=$('#origin').value;
 const device=$('#device').value;
 const matches=j=>(j.video+' '+j.cid+' '+j.title+' '+j.author).toLowerCase().includes(search);
 const filterVideo=j=>(device==='all'||(j.origin==='realtime'&&deviceOf(j.creator)===device))&&(origin==='all'||originOf(j)===origin||(origin==='taken'&&taken(j)))&&matches(j);
 const date=$('#scanDay').value;
 $('#historyTools').hidden=tab!=='scan'&&tab!=='error';
 $('#scanDay').max=dateKey(data.now);
 $('#dateLabel').textContent=date?'仅下方列表按日期显示':'跟随顶部时间范围';
 const byDay=x=>dateKey(x.at)===date;
 const history=date?(archived?.day===date?archived.scans:data.scans.filter(byDay)):scans;
 const issues=date?[...groupEvents(data.events.filter(byDay)),...(data.failures||[]).filter(byDay),
  ...history.filter(r=>r.status==='failed').map(r=>({at:r.at,stage:'关注扫描失败',reason:r.error}))]:
  [...groupEvents(errors),...failures,...scanFailures];
 if(tab==='error')issues.push(...(data.requests||[]).filter(r=>r.outcome==='error'&&(date?byDay(r):within(r.at,limits))));
 const rows={
  requests:(data.requests||[]).filter(r=>within(r.at,limits)&&(device==='all'||deviceOf(r.device)===device)&&matches(r)),
  jobs:results.filter(j=>(!ads||j.ads.length)&&(!$("#long").checked||coverage(j)>.5)&&filterVideo(j)&&(!slot||within(j.updated,slot))),
  doing:pending.filter(filterVideo),scan:[...history].reverse(),error:issues.sort((a,b)=>b.at-a.at)
 }[tab];
 $('#tools').hidden=!['jobs','doing','requests'].includes(tab);
 $('#origin').hidden=tab==='requests';
 $('#ads').parentElement.hidden=tab!=='jobs';$('#long').parentElement.hidden=tab!=='jobs';
 const pages=Math.max(1,Math.ceil(rows.length/10));page=Math.min(page,pages);
 const list=rows.slice((page-1)*10,page*10);
 let html='';
 if(!list.length){
  const empty=tab==='doing'&&!pending.length?'当前没有等待或处理中的任务':'没有匹配的记录';
  html='<div class="empty">'+empty+'</div>';
 }else if(tab==='jobs'||tab==='doing'){
  html='<div class="record recHead"><span>视频 / UP 主</span><span>任务来源 / 转录</span><span>'+(tab==='jobs'?'完成时间':'提交时间')+'</span><span>识别结果</span></div>';
  html+=list.map(j=>{
   const url='https://www.bilibili.com/video/'+encodeURIComponent(j.video)+'/?cid='+encodeURIComponent(j.cid);
   const open='<a target="_blank" rel="noopener noreferrer" ';
   const alert=coverage(j)>.5?'<span class="tag amber">占 '+Math.round(100*coverage(j))+'%</span>':'';
   const kind=originOf(j);
   const engine=taken(j)?'CPU 接管':j.origin&&['CPU','GPU'].includes(j.source)?j.source:'—';
   const chips=j.ads.map(([a,b])=>open+'href="'+url+'&amp;t='+Math.floor(a/1000)+'" title="定位到广告起点">'+duration(a)+' – '+duration(b)+' ↗</a>').join('');
   const status=tab==='doing'?'<small>'+esc(j.status==='gpu_running'&&data.gpu?data.gpu.state:states[j.status]||j.status)+(j.processed?' · '+Math.floor(j.processed/j.duration*100)+'%':'')+'</small>':chips?'':'<small>未检出广告</small>';
   return '<div class="record"><div class="title">'+open+'class="video" title="'+esc(titleOf(j))+'" href="'+url+'">'+esc(titleOf(j))+'</a><div class="meta">'+videoMeta(j)+' · '+duration(j.duration)+'</div></div><small class="method"><span class="kind '+kind+'">'+taskLabel(j)+'</span> · '+engine+'</small><small>'+local(tab==='jobs'?j.updated:j.created)+'</small><div class="chips">'+alert+status+chips+'</div></div>';
  }).join('');
 }else if(tab==='requests')html=list.map(requestEntry).join('');
 else if(tab==='scan')html=list.map(scanEntry).join('');
 else html=list.map(failureEntry).join('');
 if(date&&archived?.day===date&&archived.failed&&(tab==='scan'||tab==='error')){
  html='<div class="empty">历史扫描读取失败，请重试</div>';
 }
 $('#table').innerHTML=html;
 document.querySelectorAll('details.scan').forEach(el=>el.ontoggle=()=>{
  if(el.open)openRuns.add(el.dataset.run);else openRuns.delete(el.dataset.run);
 });
 $('#pages').innerHTML='<span>共 '+rows.length+' 条 · '+page+' / '+pages+'</span>'+(slot?'<button id="clearSlot">清除 '+local(slot[0])+' 筛选 ×</button>':'')+'<div class="right"><button id="prev" '+(page===1?'disabled':'')+'>上一页</button><button id="next" '+(page===pages?'disabled':'')+'>下一页</button></div>';
 $('#prev').onclick=()=>{page--;render()};$('#next').onclick=()=>{page++;render()};
 if(slot)$('#clearSlot').onclick=()=>{slot=null;page=1;render()};
}
function draw(results,start,end){
 const step=span==='week'?day:hour;
 const first=Math.floor((start+28800)/step)*step-28800;
 const bins=[];
 for(let t=first;t<end;t+=step){
  const group=results.filter(j=>within(j.updated,[t,t+step]));
  bins.push([t,group.length,count(group,j=>j.ads.length)]);
 }
 const narrow=window.innerWidth<=720,w=narrow?348:620,h=narrow?181:210,base=h-28,width=(w-32)/bins.length;
 const unit=span==='week'?'每天':'每小时',max=Math.max(4,...bins.map(b=>b[1])),top=Math.ceil(max/4)*4;
 $('#chart').parentElement.querySelector('h2').textContent=unit+'完成量';
 let svg='<svg role="img" aria-label="按时间统计完整识别和检出广告数量" viewBox="0 0 '+w+' '+h+'">';
 for(let i=0;i<=4;i++){const y=base-i*(base-21)/4;svg+='<line x1="28" x2="'+w+'" y1="'+y+'" y2="'+y+'"/><text x="20" text-anchor="end" y="'+(y+4)+'">'+i*top/4+'</text>';}
 bins.forEach(([t,n,k],i)=>{
  const x=28+(i+.5)*width,bw=Math.min(width*.61,34),sy=(base-21)/top;
  svg+='<g class="bar" data-idx="'+i+'"><title>'+local(t)+' · 完成 '+n+' · 有广告 '+k+'</title><rect x="'+(x-width/2)+'" y="0" width="'+width+'" height="'+base+'" fill="transparent"/>';
  if(n)svg+='<rect x="'+(x-bw/2)+'" y="'+(base-n*sy)+'" width="'+bw+'" height="'+n*sy+'" rx="3" fill="#739afa"/><text x="'+x+'" y="'+(base-n*sy-6)+'" text-anchor="middle">'+n+'</text>';
  if(k)svg+='<rect x="'+(x-bw/2)+'" y="'+(base-k*sy)+'" width="'+bw+'" height="'+k*sy+'" rx="2" fill="#93efbf"/>';
  if(i%Math.ceil(bins.length/(narrow?7:14))===0)svg+='<text x="'+x+'" y="'+(base+20)+'" text-anchor="middle">'+(step===day?local(t).slice(0,5):local(t).slice(6,8)+'时')+'</text>';
  svg+='</g>';
 });
 $('#chart').innerHTML=svg+'</svg>';
 $('#chart').onclick=e=>{const g=e.target.closest('[data-idx]');if(!g)return;const t=bins[Number(g.dataset.idx)][0];slot=[t,t+step];$('#device').value='all';$('#origin').value='all';$('#filter').value='';$('#ads').checked=false;$('#long').checked=false;switchTab('jobs');$('.records').scrollIntoView({behavior:'smooth'});};
}
function switchTab(key){
 tab=key;page=1;if(tab!=='jobs')slot=null;
 document.querySelectorAll('#tabs button').forEach(b=>b.classList.toggle('on',b.dataset.tab===tab));
 if(data)render();
}
document.querySelectorAll('#period button').forEach(b=>b.onclick=()=>{
 span=b.dataset.span;slot=null;page=1;$('#scanDay').value='';archived=null;
 document.querySelectorAll('#period button').forEach(a=>a.classList.toggle('on',a===b));if(data)render();
});
document.querySelectorAll('#tabs button').forEach(b=>b.onclick=()=>switchTab(b.dataset.tab));
function openRequests(device){
 $('#filter').value='';$('#device').value=device;
 switchTab('requests');$('.records').scrollIntoView({behavior:'smooth'});
}
$('#devices').onclick=e=>{if(e.target.dataset.device)openRequests(e.target.dataset.device)};
$('#recent').onclick=()=>{$('[data-span=day]').click();openRequests('all')};
for(const el of [$('#device'),$('#origin'),$('#filter'),$('#ads'),$('#long')])el.oninput=()=>{page=1;if(data)render()};
$('#scanDay').onchange=()=>{if(data)loadArchive()};
$('#resetDay').onclick=()=>{$('#scanDay').value='';archived=null;page=1;if(data)render()};
$('#logout').onclick=async()=>{const r=await fetch('/logout',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});if(r.ok)location.replace('/')};
let progress=null,checking=false,signature='',delayed=false;
const activeJob=j=>!['ready','failed','transcribed'].includes(j.status);
function mergeProgress(){
 if(!data||!progress||progress.taskAt<=(data.taskAt||data.at*1000))return;
 // 进度流含全部在途任务和近五分钟的终态。同一任务只保留最新版本。
 const live=new Map(progress.jobs.map(j=>[j.ref,j]));
 const history=data.jobs.filter(j=>!activeJob(j)&&!live.has(j.ref));
 data.jobs=[...progress.jobs,...history].sort((a,b)=>b.updated-a.updated);
 for(const req of data.requests||[]){
  const job=live.get(req.ref);
  if(job){req.status=job.status;req.error=job.error}
  const retried=live.get(req.retry?.ref);
  if(retried)req.retry.status=retried.status;
 }
 data.now=Math.max(data.now,progress.now);
 if(!data.jobs.some(j=>j.status==='gpu_running'))data.gpu=null;
}
function progressClock(){
 const t=Math.floor(Math.max(data?.taskAt||0,progress?.taskAt||0)/1000);
 $('#taskClock').textContent=delayed?'进度刷新延迟 · 暂用最近数据':
  t?'任务进度更新于 '+stamp(t).slice(6)+' · 每 2 秒检查':'正在获取任务进度';
 $('#taskClock').classList.toggle('amber',delayed);
}
async function checkProgress(){
 if(checking||document.hidden||!data)return;
 checking=true;
 const ctl=new AbortController(),timer=setTimeout(()=>ctl.abort(),5000);
 try{
  const r=await fetch('/api/progress',{cache:'no-store',signal:ctl.signal});
  if(r.status===401){location.replace('/');return}
  if(!r.ok)throw Error();
  const next=await r.json();
  if(!Array.isArray(next.jobs)||!Number.isFinite(next.taskAt)||!Number.isFinite(next.now))throw Error();
  if(progress&&next.taskAt<progress.taskAt)return;
  delayed=false;
  progress=next;
  const mark=JSON.stringify(next.jobs);
  if(next.taskAt>(data.taskAt||data.at*1000)&&signature!==mark){
   mergeProgress();render();signature=mark;
  }
 }catch{delayed=true}
 finally{clearTimeout(timer);checking=false;progressClock()}
}
async function refresh(){
 if(fetching)return;fetching=true;$('#refresh').disabled=true;
 try{
  const r=await fetch('/api/overview',{cache:'no-store'});
  if(r.status===401){location.replace('/');return;}
  if(!r.ok)throw Error();
  data=await r.json();
  signature='';
  mergeProgress();render();progressClock();checkProgress();
 }catch{
  $('#warning').hidden=false;$('#warning').textContent='数据刷新失败，当前显示的可能是上次结果，请稍后重试。';
  $('#live').textContent='连接中断';$('#live').className='tag amber';
 }finally{fetching=false;$('#refresh').disabled=false}
}
$('#refresh').onclick=refresh;
setInterval(()=>{if(!document.hidden)refresh()},60000);
setInterval(checkProgress,2000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden){checkProgress();refresh()}});
refresh();
window.matchMedia('(max-width:720px)').addEventListener('change',()=>{if(data)render()});
