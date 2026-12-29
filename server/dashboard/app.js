'use strict';
const $=s=>document.querySelector(s), pad=n=>String(n).padStart(2,'0');
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const local=t=>new Date((t+28800)*1000).toISOString().slice(5,16).replace('T',' ');
const duration=ms=>{const s=Math.floor(ms/1000);return (s>=3600?pad(Math.floor(s/3600))+':':'')+pad(Math.floor(s/60)%60)+':'+pad(s%60)};
const sum=(a,f)=>a.reduce((n,x)=>n+f(x),0);
const count=(a,f)=>a.filter(f).length;
const hour=3600,day=86400;
let data,span='last',tab='jobs',page=1,slot=null,fetching=false;
const states={gpu_wait:'等待打包',gpu_running:'等待 GPU 结果',gpu_analyze:'待分析',queued:'等待音轨',transcribing:'转录与分析',failed:'失败',ready:'已完成'};
const reasons={media_failed:'音轨获取失败',analysis_failed:'分析未完成',gpu_result_invalid:'GPU 回执无效',gpu_failed:'GPU 作业失败',worker_timeout:'节点超时',no_speech:'未识别到语音',download_failed:'下载失败',no_audio:'无公开音轨'};
function period(){
 const now=data.now,midnight=Math.floor((now+28800)/day)*day-28800;
 if(span==='last')return [midnight-6*hour,Math.min(now,midnight+6*hour)];
 if(span==='today')return [midnight,now];
 return [now-(span==='week'?7:1)*day,now];
}
function within(t,limits){return t>=limits[0] && t<limits[1]}
function coverage(j){return j.duration>0?sum(j.ads,a=>a[1]-a[0])/j.duration:0}
function render(){
 const limits=period(),[start,end]=limits;
 const results=data.jobs.filter(j=>j.status==='ready'&&within(j.updated,limits));
 const hit=results.filter(j=>j.ads.length),ranges=hit.flatMap(j=>j.ads);
 const total=sum(results,j=>j.duration), saved=sum(ranges,a=>a[1]-a[0]);
 const cpu=count(results,j=>j.source==='CPU'),gpu=count(results,j=>j.source==='GPU');
 const scans=data.scans.filter(x=>within(x.at,limits)),errors=data.events.filter(x=>within(x.at,limits));
 const pending=data.jobs.filter(j=>!['ready','failed'].includes(j.status));
 const ok=data.services.api&&data.services.phone;
 const stale=data.now-data.at>150;
 $('#live').textContent=stale?'数据延迟':ok?'服务在线':'服务异常';
 $('#live').className=ok&&!stale?'tag':'tag amber';
 $('#clock').textContent='快照 '+local(data.at).slice(6);
 $('#warning').hidden=!stale&&ok;
 $('#warning').textContent=stale?'采集延迟，最近一次成功采集于 '+local(data.at):'协调器或手机入口未运行，请检查服务。';
 $('#range').textContent=local(start)+' — '+local(end)+'  ·  北京时间';
 const cards=[['完成识别',results.length,'条','处理时长 '+duration(total)],['检出广告',hit.length,'条','检出占比 '+(results.length?(100*hit.length/results.length).toFixed(1)+'%':'—')],['广告片段',ranges.length,'段','合计 '+duration(saved)+' · 过半 '+count(hit,j=>coverage(j)>.5)+' 条'],['关注扫描',scans.length,'次','异常事件 '+errors.length+' 次']];
 $('#kpi').innerHTML=cards.map(([name,n,u,desc])=>'<div class="stat"><span>'+name+'</span><strong>'+n+'<b>'+u+'</b></strong><small>'+desc+'</small></div>').join('');
 draw(results,start,end);
 $('#breakdown').innerHTML='<span>按需 CPU <b>'+cpu+'</b></span><span>Kaggle GPU <b>'+gpu+'</b></span><span>来源未知 <b>'+(results.length-cpu-gpu)+'</b></span><span>社区已标记 <b>'+sum(scans,s=>s.community)+'</b> 次</span>';
 $('#status').textContent=pending.length?'处理中 '+pending.length+' 条':'无排队任务';
 const last=data.scans.at(-1),next=data.cursor+1800;
 const q=[['关注账号',last?last.following+' 位':'—'],['上次扫描开始',data.cursor?local(data.cursor):'—'],['预计下次',!data.cursor?'—':next<=data.now?'等待更新':local(next)],['Kaggle GPU',data.gpu?data.gpu.state+' · '+data.gpu.count+' 条':'空闲'],['等待打包 / 待重查',count(pending,j=>j.status==='gpu_wait')+' / '+data.pending],['CPU 任务 / 待 AI 分析',count(pending,j=>!j.status.startsWith('gpu_'))+' / '+count(pending,j=>j.status==='gpu_analyze')]];
 $('#queue').innerHTML=q.map(([k,v])=>'<div class="line"><span>'+k+'</span><b>'+esc(v)+'</b></div>').join('');
 $('#nodes').innerHTML=Object.entries({alt:'Altare',colo:'ColoCrossing',rack:'RackNerd'}).map(([key,name])=>{
  const claims=data.claims.filter(c=>c[1]===key&&within(c[0],limits)),seen=data.connected.includes(key)&&!stale;
  return '<div class="node"><div class="line"><strong>'+name+'</strong><span class="tag '+(seen?'':'amber')+'">'+(seen?'已连接':'未观测到')+'</span></div><p>领取 <b>'+sum(claims,c=>c[2])+'</b> 片 · 音频 <b>'+duration(sum(claims,c=>c[3]))+'</b></p></div>';
 }).join('');
 const ads=$('#ads').checked,search=$('#filter').value.toLowerCase().trim();
 const filterVideo=j=>(j.video+' '+j.cid+' '+j.title+' '+j.author).toLowerCase().includes(search);
 const rows={jobs:results.filter(j=>(!ads||j.ads.length)&&(!$("#long").checked||coverage(j)>.5)&&filterVideo(j)&&(!slot||within(j.updated,slot))),doing:pending.filter(filterVideo),scan:scans.reverse(),error:errors.concat(data.jobs.filter(j=>j.status==='failed'&&within(j.updated,limits)).map(j=>({at:j.updated,stage:'失败任务',reason:(reasons[j.error]||j.error)+' · '+j.video}))).sort((a,b)=>b.at-a.at)}[tab];
 $('#tools').hidden=tab!=='jobs'&&tab!=='doing';
 $('#ads').parentElement.hidden=tab!=='jobs';$('#long').parentElement.hidden=tab!=='jobs';
 const pages=Math.max(1,Math.ceil(rows.length/10));page=Math.min(page,pages);
 const list=rows.slice((page-1)*10,page*10);
 let html='';
 if(tab==='jobs'||tab==='doing'){
  html='<div class="record recHead"><span>视频 / UP 主</span><span>转录来源</span><span>'+(tab==='jobs'?'完成时间':'提交时间')+'</span><span>识别结果</span></div>';
  html+=list.map(j=>{
   const url='https://www.bilibili.com/video/'+encodeURIComponent(j.video)+'/?cid='+encodeURIComponent(j.cid);
   const open='<a target="_blank" rel="noopener noreferrer" ';
   const alert=coverage(j)>.5?'<span class="tag amber">占 '+Math.round(100*coverage(j))+'%</span>':'';
   const chips=j.ads.map(([a,b])=>open+'href="'+url+'&amp;t='+Math.floor(a/1000)+'" title="定位到广告起点">'+duration(a)+' – '+duration(b)+' ↗</a>').join('');
   const status=tab==='doing'?'<small>'+esc(j.status==='gpu_running'&&data.gpu?data.gpu.state:states[j.status]||j.status)+(j.processed?' · '+Math.floor(j.processed/j.duration*100)+'%':'')+'</small>':chips?'':'<small>未检出广告</small>';
   return '<div class="record"><div class="title">'+open+'class="video" title="'+esc(j.title)+'" href="'+url+'">'+esc(j.title||j.video)+'</a><div class="meta"><span>'+esc(j.author||'公开视频')+'</span>'+esc(j.video)+' · '+duration(j.duration)+'</div></div><small>'+esc(j.source)+'</small><small>'+local(tab==='jobs'?j.updated:j.created)+'</small><div class="chips">'+alert+status+chips+'</div></div>';
  }).join('');
 }else if(tab==='scan')html=list.map(j=>'<div class="entry"><small>'+local(j.at)+'</small><b>动态 '+j.videos+' 条</b><span class="positive">入队 '+j.queued+'</span><span>已有标记 '+j.community+'</span><span>复用 '+j.cached+'</span><span>待重查 '+j.deferred+'</span><span>时长超限 '+j.unsupported+'</span></div>').join('');
 else html=list.map(j=>'<div class="entry"><small>'+local(j.at)+'</small><b class="red">'+esc(j.stage)+'</b><span>'+esc(j.reason)+'</span></div>').join('');
 $('#table').innerHTML=html+(list.length?'':'<div class="empty">'+(tab==='doing'&&!search?'当前没有等待或处理中的任务':'没有匹配的记录')+'</div>');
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
 $('#chart').onclick=e=>{const g=e.target.closest('[data-idx]');if(!g)return;const t=bins[Number(g.dataset.idx)][0];slot=[t,t+step];$('#filter').value='';$('#ads').checked=false;$('#long').checked=false;switchTab('jobs');$('.records').scrollIntoView({behavior:'smooth'});};
}
function switchTab(key){
 tab=key;page=1;if(tab!=='jobs')slot=null;
 document.querySelectorAll('#tabs button').forEach(b=>b.classList.toggle('on',b.dataset.tab===tab));
 if(data)render();
}
document.querySelectorAll('#period button').forEach(b=>b.onclick=()=>{
 span=b.dataset.span;slot=null;page=1;
 document.querySelectorAll('#period button').forEach(a=>a.classList.toggle('on',a===b));if(data)render();
});
document.querySelectorAll('#tabs button').forEach(b=>b.onclick=()=>switchTab(b.dataset.tab));
for(const el of [$('#filter'),$('#ads'),$('#long')])el.oninput=()=>{page=1;if(data)render()};
$('#logout').onclick=async()=>{const r=await fetch('/logout',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});if(r.ok)location.replace('/')};
async function refresh(){
 if(fetching)return;fetching=true;$('#refresh').disabled=true;
 try{
  const r=await fetch('/api/overview',{cache:'no-store'});
  if(r.status===401){location.replace('/');return;}
  if(!r.ok)throw Error();data=await r.json();render();
 }catch{
  $('#warning').hidden=false;$('#warning').textContent='数据刷新失败，当前显示的可能是上次结果，请稍后重试。';
  $('#live').textContent='连接中断';$('#live').className='tag amber';
 }finally{fetching=false;$('#refresh').disabled=false}
}
$('#refresh').onclick=refresh;setInterval(refresh,60000);refresh();
window.matchMedia('(max-width:720px)').addEventListener('change',()=>{if(data)render()});
