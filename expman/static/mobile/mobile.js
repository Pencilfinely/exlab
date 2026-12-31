'use strict';
(() => {
  const $=id=>document.getElementById(id), M=MobileModel;
  const el=(tag,text,cls)=>{const n=document.createElement(tag);if(text!==undefined)n.textContent=String(text);if(cls)n.className=cls;return n;};
  const storage=(kind,operation,key,value)=>{try{return window[kind][operation](key,value);}catch{return null;}};
  const key='expman_mobile_token';
  let token=storage('sessionStorage','getItem',key)||storage('localStorage','getItem',key)||'';
  let noticeTimer;
  if(location.hash.startsWith('#pair=')){
    try{token=M.pairing(location.href,location.origin);}catch(error){notice(error.message);}
    // Remove the pairing credential from browser history immediately.
    history.replaceState(null,'',location.pathname+location.search);
  }
  let data={jobs:[],nodes:[]}, session=null, connected=false, sampledAt=0, serverTime=0;
  let generation=0, busy=false, polling=false, timer=null, selected=null, detail=null, view='overview', confirmation=null, connectionError=false;
  let cardTimers=[];
  function notice(message,transient=false){
    clearTimeout(noticeTimer);
    $('notice').textContent=message;$('notice').hidden=!message;
    if(message && transient)noticeTimer=setTimeout(()=>notice(''),6000);
  }
  const notify=message=>notice(message,true);
  function usable(){return M.canControl(session,connected,sampledAt,busy)&&!document.hidden;}
  async function agentAPI(path,body){if(body!==undefined&&!usable())throw new Error('请连接主控，并使用具有控制权限的移动凭证。');return request(path.replace('/api/',''),body);}
  const autonomousUI=rootAutonomy();
  function rootAutonomy(){return globalThis.ExLabAutonomy?.mount({node:el,api:agentAPI,host:$('stats')?.parentElement,mobile:true,canControl:usable});}
  function fresh(){return connected&&Date.now()-sampledAt<15000;}
  function serverClock(){return serverTime+(fresh()?(Date.now()-sampledAt)/1000:0);}
  // Live timer text for a job card; degrades to an empty string when the timing module is absent.
  function timingText(job){
    try{
      const timing=globalThis.ExperimentTiming;
      if(!timing||typeof timing.describe!=='function')return '';
      const online=data.nodes.find(n=>n.id===job.node_id)?.online===true;
      return timing.describe(job,serverClock(),fresh()&&online).text||'';
    }catch{return '';}
  }
  function status(){
    const isFresh=fresh();
    $('connection').textContent=isFresh?'在线':token?'连接中':'未配对';
    $('connection').className='badge '+(isFresh?'online':'offline');
    const line=$('freshness');
    line.textContent=sampledAt?`${isFresh?'最近同步':'数据可能已过时 · 最后同步'} ${new Date(sampledAt).toLocaleTimeString()}`:'连接主控，查看实验进展。';
    line.setAttribute('data-state',sampledAt?(isFresh?'fresh':'stale'):'idle');
    document.querySelectorAll('[data-control]').forEach(b=>b.disabled=!usable());
    $('reconnect-title').textContent=connectionError?'等待主控上线':'正在连接主控';
    for(const item of cardTimers){const text=timingText(item.job);if(item.node.textContent!==text)item.node.textContent=text;}
    if(detail){const workerOnline=data.nodes.find(n=>n.id===detail.node_id)?.online===true;const timing=ExperimentTiming.describe(detail,serverClock(),isFresh&&workerOnline);$('detail-timer').textContent=timing.text;$('detail-timer').title=timing.note;let note=$('detail-timing-note');if(!note){note=el('p',undefined,'muted small');note.id='detail-timing-note';$('detail-timer').after(note);}note.textContent=timing.note+(isFresh?'':' · 主控连接中断');}
  }
  async function request(path,body){
    const abort=new AbortController(), timeout=setTimeout(()=>abort.abort(),10000);
    try{
      const response=await fetch('/api/mobile/'+path,{method:body===undefined?'GET':'POST',headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},body:body===undefined?undefined:JSON.stringify(body),cache:'no-store',redirect:'error',signal:abort.signal});
      const reply=await response.json();
      if(!response.ok){const error=new Error(reply.error||'请求失败：主控未返回原因');error.status=response.status;throw error;}
      return reply;
    }finally{clearTimeout(timeout);}
  }
  function clearCredentials(){storage('sessionStorage','removeItem',key);storage('localStorage','removeItem',key);}
  function disconnect(message=''){
    generation++;token='';session=null;connected=false;sampledAt=0;clearTimeout(timer);clearCredentials();selected=null;detail=null;data={jobs:[],nodes:[]};busy=false;cardTimers=[];
    $('credential').value='';$('login').hidden=false;$('reconnect').hidden=true;$('workspace').hidden=true;$('tabs').hidden=true;$('detail').hidden=true;$('detail-loading').hidden=true;closeConfirm();notice(message);status();
  }
  function failure(error){connected=false;connectionError=true;if(error.status===401)disconnect(error.message);else notice(error.status?error.message:error.name==='AbortError'?'连接失败：请求超时，请检查主控和网络。':'连接失败：无法连接主控，请检查程序是否运行、网络和地址。');status();}
  async function refresh(){
    if(!token||polling||document.hidden)return;
    polling=true;clearTimeout(timer);const epoch=generation;
    try{
      const next=await request('state');if(epoch!==generation)return;
      data=next;session=next.session;connected=true;sampledAt=Date.now();serverTime=next.time;
      if($('remember').checked){storage('localStorage','setItem',key,token);storage('sessionStorage','removeItem',key);}else storage('sessionStorage','setItem',key,token);
      if(connectionError){notice('');connectionError=false;}
      $('login').hidden=true;$('reconnect').hidden=true;$('tabs').hidden=false;$('workspace').hidden=Boolean(selected);render();
      if(selected){const identity=selected;const item=await request('job?id='+encodeURIComponent(identity));if(epoch!==generation||selected!==identity)return;detail=item;renderDetail();}
    }catch(error){if(epoch===generation)failure(error);}
    finally{polling=false;if(token&&!document.hidden)timer=setTimeout(refresh,5000);status();}
  }
  const number=value=>typeof value==='number'?(Number.isInteger(value)?String(value):Number(value.toPrecision(5)).toString()):String(value);
  function empty(box,message){if(!box.children.length)box.append(el('p',message,'empty'));}
  function jobCard(job){
    const button=el('button',undefined,'job'),title=el('div',undefined,'job-title');title.append(el('strong',job.spec.name),el('span',M.names[job.state]||job.state,'badge '+(job.state||'')));
    button.append(title,el('small',`${job.spec.algorithm} · ${job.node_id||'等待分配'}`));
    const meta=el('div',undefined,'job-meta'),clock=el('span',timingText(job),'job-timer');
    cardTimers.push({node:clock,job});meta.append(clock);
    const metrics=Object.entries(job.metrics||{}).filter(([k])=>!['step','time','attempt'].includes(k)).slice(0,2);
    for(const [k,v] of metrics){const chip=el('span',undefined,'job-metric');chip.append(el('span',k),el('strong',number(v)));meta.append(chip);}
    if(clock.textContent||metrics.length)button.append(meta);
    if(job.command_id>job.command_ack)button.append(el('small','操作已提交 · 等待节点确认','job-pending'));
    button.onclick=()=>openJob(job.id);return button;
  }
  function renderJobs(){
    const query=$('search').value.toLowerCase(),filter=$('filter').value;
    const jobs=data.jobs.filter(j=>[j.spec.name,j.spec.algorithm,j.spec.group].join(' ').toLowerCase().includes(query)).filter(j=>filter==='all'||(filter==='active'&&!M.terminal.has(j.state))||j.state===filter||(filter==='attention'&&['failed','paused','interrupted'].includes(j.state)));
    $('jobs').replaceChildren(...jobs.map(jobCard));$('job-count').textContent=String(jobs.length);empty($('jobs'),'没有符合条件的实验。可以清空搜索词或切换筛选状态。');
  }
  function nodeCard(worker){
    const box=el('article',undefined,'card node-card'),heading=el('div',undefined,'heading');
    heading.append(el('h3',worker.id),el('span',worker.online?'在线':'离线','badge '+(worker.online?'online':'offline')));box.append(heading);
    box.append(el('p',`${globalThis.ExLabCompute?ExLabCompute.nodeState(worker).label:worker.mode==='drain'?'已暂停接单':'允许接单'} · ${data.jobs.filter(j=>j.node_id===worker.id&&!M.terminal.has(j.state)).length} 个活跃任务`,'muted small'));
    if(globalThis.ExLabCompute&&session?.permission==='control')ExLabCompute.renderNode(box,worker,{node:el,api:agentAPI,refresh,notify});
    else if(worker.snapshot.availability)box.append(el('p',worker.snapshot.availability.reason||'','muted small'));
    const facts=el('div',undefined,'node-facts');
    for(const [label,n] of [['内存剩余',worker.snapshot.free_ram_mb],['磁盘剩余',worker.snapshot.disk_free_mb]])if(Number.isFinite(n)){const fact=el('div',undefined,'node-fact');fact.append(el('span',label),el('strong',`${(n/1024).toFixed(1)} GiB`));facts.append(fact);}
    if(facts.children.length)box.append(facts);
    for(const gpu of worker.snapshot.gpus||[]){
      const card=el('div',undefined,'gpu'),head=el('div',undefined,'gpu-head');head.append(el('h3',gpu.name||gpu.uuid));
      const known=Number.isFinite(gpu.free_mb)&&Number.isFinite(gpu.total_mb)&&gpu.total_mb>0;
      if(known){
        const used=Math.max(0,gpu.total_mb-gpu.free_mb),pct=Math.min(100,Math.round(used/gpu.total_mb*100));
        head.append(el('span',`${pct}%`,'gpu-pct'));card.append(head);
        const bar=el('div',undefined,'bar'+(pct>=90?' is-danger':pct>=75?' is-warning':''));
        bar.setAttribute('role','progressbar');bar.setAttribute('aria-label','已用显存');bar.setAttribute('aria-valuemin','0');bar.setAttribute('aria-valuemax','100');bar.setAttribute('aria-valuenow',String(pct));
        const fill=el('i');if(fill.style)fill.style.width=pct+'%';bar.append(fill);card.append(bar);
        card.append(el('p',`显存剩余 ${(gpu.free_mb/1024).toFixed(1)} / ${(gpu.total_mb/1024).toFixed(1)} GiB`,'muted small'));
        if(Number.isFinite(gpu.utilization_pct))card.append(el('p',`GPU 利用率 ${gpu.utilization_pct}%`,'muted small'));
      }else card.append(head,el('p','暂无显存数据','muted small'));
      box.append(card);
    }
    return box;
  }
  function render(){
    autonomousUI?.render();
    cardTimers=[];
    const active=data.jobs.filter(j=>!M.terminal.has(j.state));
    const counts=[[data.jobs.filter(j=>j.state==='running').length,'运行中','ok'],[active.filter(j=>j.state!=='running').length,'等待 / 准备','info'],[data.jobs.filter(j=>j.state==='succeeded').length,'已完成',''],[data.nodes.filter(n=>n.online).length,'在线节点','ok']];
    $('stats').replaceChildren(...counts.map(([n,label,tone])=>{const box=el('div',undefined,'stat');if(tone)box.dataset.tone=tone;box.append(el('strong',n),el('span',label));return box;}));
    $('recent').replaceChildren(...active.slice(0,6).map(jobCard));empty($('recent'),'目前没有进行中的实验。实验启动后，这里会显示进度。');renderJobs();
    $('nodes').replaceChildren(...data.nodes.map(nodeCard));empty($('nodes'),'尚未接入算力节点。在主控接入算力机后，这里会显示在线状态。');
    $('account').replaceChildren();for(const [label,value]of [['主控',location.origin],['设备名称',session.name],['权限',session.permission==='control'?'监控与有限操作':'只读监控'],['有效期',session.expires===0?'长期有效 · 可在主控撤销':new Date(session.expires*1000).toLocaleString()],['界面版本',data.version||'未知']])$('account').append(el('dt',label),el('dd',value));
    status();
  }
  function switchView(next){view=next;selected=null;detail=null;$('detail').hidden=true;$('detail-loading').hidden=true;$('workspace').hidden=false;document.querySelectorAll('[data-view]').forEach(n=>n.hidden=n.dataset.view!==next);document.querySelectorAll('[data-tab]').forEach(n=>{if(n.dataset.tab===next)n.setAttribute('aria-current','page');else n.removeAttribute('aria-current');});window.scrollTo(0,0);}
  async function openJob(identity){
    selected=identity;detail=null;$('workspace').hidden=true;$('detail').hidden=true;$('detail-loading').hidden=false;notice('');const epoch=generation;
    try{const item=await request('job?id='+encodeURIComponent(identity));if(epoch!==generation||selected!==identity)return;detail=item;renderDetail();window.scrollTo(0,0);}catch(error){if(epoch!==generation||selected!==identity)return;selected=null;$('detail-loading').hidden=true;$('workspace').hidden=false;failure(error);}
  }
  function renderDetail(){
    $('detail-loading').hidden=true;$('detail').hidden=false;$('detail-title').textContent=detail.spec.name;$('detail-status').textContent=M.names[detail.state]||detail.state;$('detail-status').className='badge '+(detail.state||'');
    const worker=data.nodes.find(n=>n.id===detail.node_id);
    $('detail-node').textContent=`${detail.node_id||'等待分配'}${worker?' · '+(worker.online?'算力端在线':'算力端离线'):''} · 第 ${detail.attempt||0} 次运行`;
    $('detail-message').textContent=typeof detail.detail==='string'?detail.detail:JSON.stringify(detail.detail);
    if(globalThis.ExLabCompute){ExLabCompute.renderExecution(detail,{node:el,$,api:agentAPI,notify,workers:data.nodes,refresh:()=>openJob(detail.id)});if(!usable())$('execution-control-panel').querySelectorAll('input,select,button').forEach(input=>input.disabled=true);}
    if($('lightweight-results'))$('lightweight-results').textContent=JSON.stringify(detail.experiment_results||[],null,2);
    $('detail-pending').hidden=!(detail.command_id>detail.command_ack);$('detail-pending').textContent='请求已记录，等待算力端确认；这不表示操作已经完成。';
    $('detail-actions').replaceChildren();if(session?.permission==='control')for(const action of M.actions(detail)){const b=el('button',action.label,action.value==='cancel'?'danger':'quiet');b.dataset.control='true';b.disabled=!usable();b.onclick=()=>confirmAction(action.label,`实验「${detail.spec.name}」：${action.label}。`,'action',{job_id:detail.id,action:action.value,expected_command_id:detail.command_id});$('detail-actions').append(b);}
    $('metrics').replaceChildren(...Object.entries(detail.metrics||{}).map(([key,value])=>{const item=el('div',undefined,'metric');item.append(el('small',key),el('strong',number(value)));return item;}));empty($('metrics'),'尚无指标回传。实验运行后，这里会显示最近上报的指标。');
    const previous=$('metric-key').value, keys=[...new Set((detail.events||[]).filter(e=>e.kind==='metrics').flatMap(e=>Object.keys(e.data.metrics||{})))].filter(k=>!['step','time','attempt'].includes(k));
    $('metric-key').replaceChildren(...keys.map(k=>{const o=el('option',k);o.value=k;return o;}));if(keys.includes(previous))$('metric-key').value=previous;drawChart();
    const log=$('log'),atEnd=log.scrollHeight-log.scrollTop-log.clientHeight<32;log.textContent=detail.log_tail||'尚无日志回传。算力端上报后，这里会显示最新片段。';if(atEnd)log.scrollTop=log.scrollHeight;
    $('params').textContent=JSON.stringify(detail.spec.params||{},null,2);$('artifacts').replaceChildren(...detail.artifacts.map(a=>el('div',`${a.name} · ${(a.size/1024).toFixed(1)} KiB`,'file')));empty($('artifacts'),'尚无完整回传的文件。实验结束后，结果文件会显示在这里。');status();
  }
  // The stroke follows the active theme; falls back when the CSSOM is unavailable (test stubs).
  function themeColor(name,fallback){
    try{
      const root=document.documentElement,read=globalThis.getComputedStyle;
      if(!root||typeof read!=='function')return fallback;
      return (read(root).getPropertyValue(name)||'').trim()||fallback;
    }catch{return fallback;}
  }
  function drawChart(){
    const points=M.series(detail?.events,$('metric-key').value,detail?.attempt),chart=$('chart');chart.replaceChildren();
    if(points.length){
      const make=tag=>document.createElementNS?document.createElementNS('http://www.w3.org/2000/svg',tag):document.createElement(tag);
      const stroke=themeColor('--brand','#16756a'),path=M.path(points);
      const line=make('polyline');line.setAttribute('points',path);line.setAttribute('fill','none');line.setAttribute('stroke',stroke);line.setAttribute('stroke-width','2.5');line.setAttribute('stroke-linejoin','round');line.setAttribute('stroke-linecap','round');chart.append(line);
      const tail=path.split(' ').pop().split(','),dot=make('circle');dot.setAttribute('cx',tail[0]);dot.setAttribute('cy',tail[1]);dot.setAttribute('r','3.5');dot.setAttribute('fill',stroke);chart.append(dot);
      const last=points[points.length-1];$('chart-note').textContent=`${points.length} 个回传点 · 最近值 ${number(last.y)} · 横轴为训练步数（未上报时使用回传时间），纵轴为指标值`;
    }else $('chart-note').textContent='当前运行尚无可绘制的历史指标';
    chart.hidden=points.length<2;
  }
  function confirmAction(title,message,path,payload){if(!usable())return;confirmation={path,payload,focus:document.activeElement};$('confirm-title').textContent=title;$('confirm-message').textContent=message;$('confirm').hidden=false;$('confirm-no').focus();}
  function closeConfirm(){const focus=confirmation?.focus;confirmation=null;$('confirm').hidden=true;if(focus?.isConnected)focus.focus();}
  async function submitAction(){
    if(!confirmation||!usable()){closeConfirm();notice('连接状态已变化，请刷新后再操作。');return;}
    const action=confirmation,epoch=generation;closeConfirm();busy=true;status();
    try{await request(action.path,action.payload);if(epoch!==generation)return;notify('请求已记录，请等待节点执行并回传结果。');await refresh();}
    catch(error){if(epoch!==generation)return;if(error.status)failure(error);else{connected=false;notice('未能确认提交结果，请恢复连接后查看状态。请勿立即重复提交。');}}
    finally{if(epoch===generation){busy=false;status();}}
  }
  $('login-form').onsubmit=async event=>{event.preventDefault();let next;try{next=M.pairing($('credential').value,location.origin);}catch(error){notice(error.message);return;}generation++;token=next;clearCredentials();storage('localStorage','setItem','expman_mobile_remember',$('remember').checked?'yes':'no');notice('');$('login-button').disabled=true;try{await refresh();}finally{$('login-button').disabled=false;}};
  $('logout').onclick=()=>disconnect('已退出，已清除此设备保存的凭证。');$('refresh').onclick=()=>{notice('');void refresh();};$('back').onclick=()=>switchView(view);
  $('retry-connect').onclick=()=>{notice('');void refresh();};$('repair-pairing').onclick=()=>disconnect('请重新填写配对信息。');
  $('update-web').onclick=()=>location.reload();
  $('search').oninput=renderJobs;$('filter').onchange=renderJobs;$('metric-key').onchange=drawChart;$('confirm-no').onclick=closeConfirm;$('confirm-yes').onclick=submitAction;
  document.querySelectorAll('[data-tab]').forEach(b=>b.onclick=()=>switchView(b.dataset.tab));
  window.ExperimentMobileBack=()=>{if(!$('confirm').hidden){closeConfirm();return true;}if(selected){switchView(view);return true;}if(view!=='overview'&&token){switchView('overview');return true;}return false;};
  document.addEventListener('keydown',event=>{if($('confirm').hidden)return;if(event.key==='Escape')closeConfirm();if(event.key==='Tab'){event.preventDefault();($('confirm-no')===document.activeElement?$('confirm-yes'):$('confirm-no')).focus();}});
  document.addEventListener('visibilitychange',()=>{if(document.hidden){clearTimeout(timer);connected=false;closeConfirm();status();}else void refresh();});window.addEventListener('online',()=>void refresh());window.addEventListener('offline',()=>{connected=false;status();});
  if(typeof MutationObserver==='function'&&document.documentElement)new MutationObserver(()=>{if(detail)drawChart();}).observe(document.documentElement,{attributes:true,attributeFilter:['data-theme']});
  $('login-origin').textContent=location.origin;$('remember').checked=storage('localStorage','getItem','expman_mobile_remember')!=='no';
  if(token){$('login').hidden=true;$('reconnect').hidden=false;}
  setInterval(status,1000);status();if(token)void refresh();
})();
