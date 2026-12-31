'use strict';
const $ = id => document.getElementById(id);
let token = sessionStorage.getItem('expman_token') || '', state = {jobs:[],nodes:[]}, selected = null, metricData = [];
const startupToken = new URLSearchParams(location.hash.slice(1)).get('token');
if(startupToken){token=startupToken;sessionStorage.setItem('expman_token',token);history.replaceState(null,'',location.pathname+location.search);}
const names = {queued:'排队中',assigned:'已分配',preparing:'准备资源',staging:'准备资源',ready:'离线就绪',starting:'启动中',running:'运行中',succeeded:'已完成',failed:'失败',interrupted:'已中断',paused:'已保存停止',canceled:'已取消'};
const terminal = ['succeeded','failed','interrupted','paused','canceled'];
const projectSelections = new Map(), projectUploads = new Map();
let projectPresets = [];
let nodeResourceEditor=null,nodeResourceBusy=false;
let currentView='overview', localImportAvailable=null, importJob=null, importDraft=null, importExperimentIndex=0, importJsonDirty=false, importPolling=false;
const viewLabels={overview:['总览','实验、算力和算法项目，都在这里管理。'],experiments:['实验记录','查看进度、指标和结果，管理每一次运行。'],matrices:['实验矩阵','组合数据集与参数，自动分配算力，统一整理结果。'],compute:['算力管理','连接 Windows 与 Ubuntu 算力机，查看资源和接单状态。'],projects:['算法项目','从原始目录导入，检查配置，再分发到算力机。'],settings:['设置','连接你的工作空间与设备。']};
const requestId = () => Array.from({length:32},()=>Math.floor(Math.random()*16).toString(16)).join('');
if(globalThis.ExLabCompute)ExLabCompute.mount({node,$,api,notify,refresh});
globalThis.ExLabAutonomousUI=globalThis.ExLabAutonomy?.mount({node,api,host:$('ai-settings-form')?.parentElement,after:$('ai-settings-form')?.parentElement});
function node(tag, text, cls) { const e=document.createElement(tag); if(text!==undefined)e.textContent=String(text); if(cls)e.className=cls;return e; }
let noticeTimer;
function notifyKind(message){
  if(/失败|错误|无法|异常|拒绝|超时|未确认|不能|不允许/.test(message))return 'error';
  if(/已保存|已复制|成功|已发送|已提交|已记录|已更新|已启动|已暂停|已恢复|已切换|已导入|已导出|已清理|已撤销|已改为|已解除|已下载/.test(message))return 'success';
  return 'info';
}
function notify(message, kind) {
  clearTimeout(noticeTimer);
  const notice=$('notice');
  notice.textContent=message;
  notice.className=message?'is-'+(kind||notifyKind(message)):'';
  notice.hidden=!message;
  if(message)noticeTimer=setTimeout(()=>notify(''),6000);
}
// One dialog for confirmations and single-field prompts; falls back to the native dialogs when <dialog> is unavailable.
function askDialog(options){
  const dialog=$('confirm-dialog');
  if(!dialog||typeof dialog.showModal!=='function'){
    if(options.input!==undefined)return Promise.resolve(globalThis.prompt?globalThis.prompt(options.message,options.input):null);
    return Promise.resolve(globalThis.confirm?globalThis.confirm(options.message):false);
  }
  const label=$('confirm-input-label'),input=$('confirm-input'),accept=$('confirm-accept');
  $('confirm-title').textContent=options.title||'确认操作';
  $('confirm-message').textContent=options.message||'';
  label.hidden=options.input===undefined;
  if(options.input!==undefined){$('confirm-input-text').textContent=options.label||'名称';input.value=options.input;input.maxLength=options.maxLength||200;}
  accept.textContent=options.confirmLabel||'确认';accept.className=options.danger?'danger':'';
  $('confirm-cancel').textContent=options.cancelLabel||'取消';
  return new Promise(resolve=>{
    const onClose=()=>{dialog.removeEventListener('close',onClose);const ok=dialog.returnValue==='confirm';resolve(options.input!==undefined?(ok?input.value:null):ok);};
    dialog.addEventListener('close',onClose);
    $('confirm-cancel').onclick=()=>{dialog.returnValue='cancel';dialog.close();};
    dialog.returnValue='';
    dialog.showModal();
    if(options.input!==undefined){input.focus();input.select();}else accept.focus();
  });
}
// Keeps a button from being pressed twice and shows a spinner while the action runs.
async function withBusy(button, task){
  if(!button||button.dataset.busy==='true')return;
  button.dataset.busy='true';button.setAttribute('aria-busy','true');
  try{return await task();}
  finally{delete button.dataset.busy;button.removeAttribute('aria-busy');}
}
async function writeClipboardText(text) {
  if(navigator.clipboard?.writeText){
    try{await navigator.clipboard.writeText(text);return;}catch{}
  }
  // LAN HTTP pages may not expose the Clipboard API. Keep a user-click fallback.
  const previous=document.activeElement,selection=document.getSelection();
  const ranges=selection?Array.from({length:selection.rangeCount},(_,i)=>selection.getRangeAt(i).cloneRange()):[];
  const input=document.createElement('textarea');input.value=text;input.readOnly=true;
  input.style.cssText='position:fixed;left:-9999px;top:0;';document.body.append(input);
  try{
    input.focus({preventScroll:true});input.select();
    if(!document.execCommand('copy'))throw new Error('Clipboard unavailable');
  }finally{
    input.remove();previous?.focus({preventScroll:true});
    if(selection){selection.removeAllRanges();for(const range of ranges)selection.addRange(range);}
  }
}
async function copyDetailText(button,sourceId,label) {
  const text=$(sourceId).textContent;
  if(!text.trim()){notify('暂无可复制的'+label+'。');return;}
  const original=button.dataset.copyLabel||button.textContent;button.dataset.copyLabel=original;button.disabled=true;
  try{
    await writeClipboardText(text);
    button.textContent='已复制';
    notify(label+'已复制。'+(sourceId==='live-log'?'内容为当前页面显示的最近日志；完整日志请下载结果文件。':''));
    clearTimeout(button.copyFeedbackTimer);
    button.copyFeedbackTimer=setTimeout(()=>{button.textContent=original;},1500);
  }catch{notify('复制失败，请选中文本后按 Ctrl+C，或使用浏览器的复制菜单。');}
  finally{button.disabled=button.dataset.copyAvailable==='false';}
}
$('copy-detail-state').onclick=()=>copyDetailText($('copy-detail-state'),'detail-state','状态与错误信息');
$('copy-live-log').onclick=()=>copyDetailText($('copy-live-log'),'live-log','最近日志');
let timingClock = {server: Date.now()/1000, local: performance.now()};
function setTimingClock(timestamp) {
  if(Number.isFinite(timestamp))timingClock={server:timestamp,local:performance.now()};
}
function timingNow() { return timingClock.server+(performance.now()-timingClock.local)/1000; }
function updateTimer(element) {
  const job=element.experimentJob, worker=(state.nodes||[]).find(item=>item.id===job.node_id);
  const online=!!worker&&timingNow()-worker.last_seen<=45;
  const display=ExperimentTiming.describe(job,timingNow(),online);
  element.querySelector('.timer-value').textContent=display.text;
  element.querySelector('.timer-note').textContent=display.note;
  element.classList.toggle('timer-live',display.live);
  element.title=display.note;
}
function jobTimer(job) {
  const element=node('span',undefined,'experiment-timer');element.experimentJob=job;
  element.append(node('span',undefined,'timer-value'),node('small',undefined,'timer-note'));
  updateTimer(element);return element;
}
function updateTimers() { if(token)document.querySelectorAll('.experiment-timer').forEach(updateTimer); }
function formatTimestamp(value) {
  if(!Number.isFinite(value))return '—';
  return new Date(value*1000).toLocaleString('zh-CN',{year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false});
}
function renderTimingDetail(job) {
  $('detail-elapsed').replaceChildren(jobTimer(job));
  $('detail-created').textContent=formatTimestamp(job.created);
  $('detail-started').textContent=formatTimestamp(job.timing?.started_at);
  $('detail-finished').textContent=formatTimestamp(job.timing?.finished_at);
  $('detail-timing-note').textContent='只累计实验运行时间，不含排队、资源准备和停止期间。运行中时长为估算，停止后以算力端记录为准。'
    +(job.timing?.complete===false?' 此实验的历史计时不完整。':!job.timing?' 旧实验或尚未更新的算力端可能没有计时记录。':'');
}
async function api(path, body) { const response=await fetch(path,{method:body===undefined?'GET':'POST',headers:{'Authorization':'Bearer '+token,'Content-Type':'application/json'},body:body===undefined?undefined:JSON.stringify(body)});if(!response.ok){let msg=await response.text();try{const data=JSON.parse(msg);msg=data.error||data.message||msg;}catch{}throw new Error(msg);}return response.json(); }
function showView(view){
  if(!viewLabels[view])view='overview';currentView=view;
  document.querySelectorAll('[data-page]').forEach(section=>section.hidden=section.dataset.page!==view);
  document.querySelectorAll('[data-view]').forEach(button=>{button.classList.toggle('active',button.dataset.view===view);if(button.dataset.view===view)button.setAttribute('aria-current','page');else button.removeAttribute('aria-current');});
  $('page-title').textContent=viewLabels[view][0];$('page-description').textContent=viewLabels[view][1];
  document.title=viewLabels[view][0]+' · ExLab Center';
  history.replaceState(null,'',location.pathname+location.search+'#'+view);
  if(view==='projects'&&token)void loadImportHistory();
  if(view==='matrices'&&token)void loadMatrices();
  if(view==='settings'&&token){void loadAISettings();void loadDesktopSettings();if(typeof loadCenterSettings==='function')void loadCenterSettings();}
  if(token)render();
  if(view==='experiments')requestAnimationFrame(drawChart);
}
document.querySelectorAll('[data-view]').forEach(button=>{button.onclick=()=>showView(button.dataset.view);button.title=viewLabels[button.dataset.view][0];button.setAttribute('aria-label',button.title);});
let sidebarCollapsed=false;
try{sidebarCollapsed=localStorage.getItem('expman_sidebar_collapsed')==='true';}catch{}
function setSidebarCollapsed(collapsed,persist=true){
  sidebarCollapsed=collapsed;document.body.classList.toggle('sidebar-collapsed',collapsed);
  const label=collapsed?'展开侧栏':'收起侧栏';
  $('sidebar-toggle').setAttribute('aria-expanded',String(!collapsed));$('sidebar-toggle').setAttribute('aria-label',label);$('sidebar-toggle').title=label;
  $('sidebar-toggle-label').textContent=label;
  if(persist)try{localStorage.setItem('expman_sidebar_collapsed',String(collapsed));}catch{}
}
$('sidebar-toggle').onclick=()=>setSidebarCollapsed(!sidebarCollapsed);
setSidebarCollapsed(sidebarCollapsed,false);
document.querySelectorAll('[data-go]').forEach(button=>{
  button.onclick=()=>showView(button.dataset.go);
  if(button.tagName!=='BUTTON')button.onkeydown=event=>{if(event.key==='Enter'||event.key===' '){event.preventDefault();showView(button.dataset.go);}};
});
document.querySelector('.brand').onclick=event=>{event.preventDefault();showView('overview');};
$('settings-address').textContent=location.origin;
async function loadDesktopSettings(){
  const button=$('desktop-settings-open');if(!button)return;
  button.disabled=true;
  try{const value=await api('/api/local/desktop/settings');$('settings-data-root').textContent=value.data_root;button.disabled=!value.available;$('desktop-settings-feedback').textContent=value.detail;}
  catch{$('settings-data-root').textContent='请在 Center 本机查看';$('desktop-settings-feedback').textContent='开机自启与自动更新在 Center 本机的桌面设置中调整，也可从托盘进入“设置 · 开机自启与更新”。';}
}
if($('desktop-settings-open'))$('desktop-settings-open').onclick=async()=>{
  const button=$('desktop-settings-open');button.disabled=true;
  try{const value=await api('/api/local/desktop/settings',{});$('desktop-settings-feedback').textContent=value.detail;}
  catch(error){$('desktop-settings-feedback').textContent=error.message;}
  finally{button.disabled=false;}
};
$('quick-worker').onclick=()=>{showView('compute');$('add-worker').click();};
$('quick-run').onclick=()=>showView('projects');
$('quick-import').onclick=()=>{showView('projects');$('import-local').click();};
function objectFields(container,values,onChange,definitions={},labels={}){
  container.replaceChildren();const inputs={};
  for(const key of Object.keys(values)){
    const value=values[key],definition=definitions[key]||{},label=node('label',labels[key]||key);let input;
    if(Array.isArray(definition.choices)){input=node('select');for(const choice of definition.choices){const option=node('option',choice);option.value=JSON.stringify(choice);option.selected=Object.is(choice,value);input.append(option);}input.onchange=()=>onChange(key,JSON.parse(input.value));}
    else if(typeof value==='boolean'||definition.type==='boolean'){input=node('input');input.type='checkbox';input.checked=value===true;input.onchange=()=>onChange(key,input.checked);}
    else if(typeof value==='number'||['number','integer'].includes(definition.type)){input=node('input');input.type='number';input.step=definition.type==='integer'?'1':'any';input.value=value??'';input.required=!!definition.required;input.oninput=()=>{input.setCustomValidity('');if(input.value===''||!Number.isFinite(Number(input.value))){input.setCustomValidity('请输入有效数字');return;}onChange(key,Number(input.value));};}
    else if(value!==null&&typeof value==='object'){input=node('textarea');input.rows=3;input.value=JSON.stringify(value);input.oninput=()=>{try{onChange(key,JSON.parse(input.value));input.setCustomValidity('');}catch{input.setCustomValidity('请输入有效 JSON');}};}
    else{input=node('input');input.type='text';input.value=value??'';input.required=!!definition.required;input.oninput=()=>onChange(key,input.value);}
    if(definition.min!==undefined)input.min=String(definition.min);if(definition.max!==undefined)input.max=String(definition.max);
    input.setAttribute('aria-label',labels[key]||key);inputs[key]=input;label.append(input);if(definition.description)label.append(node('small',definition.description));container.append(label);
  }
  if(!container.children.length)container.append(node('p','没有需要填写的参数。','muted'));
  return inputs;
}
function taskResources(resources={}){return {gpu_memory_mb:4096,cpu:1,ram_mb:1024,exclusive:false,...resources};}
function renderTaskResources(id,resources,onChange){
  const container=$(id),values=taskResources(resources),fields=node('div',undefined,'form-grid resource-budget-grid');
  container.replaceChildren(node('h3','本次实验资源'),node('p','按实验的峰值需求填写预算。资源充足时可与其他任务共用 GPU；空闲显存不代表空闲算力。','muted'));
  container.resourceInputs=objectFields(fields,{gpu_memory_mb:values.gpu_memory_mb,cpu:values.cpu,ram_mb:values.ram_mb},(key,value)=>onChange(key,value),
    {gpu_memory_mb:{type:'integer',min:0,max:1048576},cpu:{type:'number',min:0.1,max:4096},ram_mb:{type:'integer',min:64,max:16777216}},
    {gpu_memory_mb:'显存预算 (MiB)',cpu:'CPU 核心预算',ram_mb:'内存预算 (MiB)'});
  const label=editField('GPU 使用方式',values.exclusive?'exclusive':'shared',value=>onChange('exclusive',value==='exclusive'),{choices:[['shared','允许共享：满足预算即可运行'],['exclusive','实验台内独占：同卡不运行其他实验台任务']]});
  container.resourceInputs.exclusive=label.children[0];container.append(fields,label,node('p','独占仅约束本实验台提交的任务，不会锁住显卡或阻止其他用户的程序。预算用于接单检查，显存不会被硬隔离。','muted'));
}
function readTaskResources(id,original={}){
  const values=taskResources(original),inputs=$(id).resourceInputs;if(!inputs)throw new Error('请先选择实验配置。');
  for(const [key,low,high,integer] of [['gpu_memory_mb',0,1048576,true],['cpu',0.1,4096,false],['ram_mb',64,16777216,true]]){
    const raw=inputs[key].value,value=Number(raw);if(raw===''||!Number.isFinite(value)||value<low||value>high||(integer&&!Number.isInteger(value)))throw new Error(inputs[key].getAttribute('aria-label')+' 超出有效范围。');values[key]=value;
  }
  if(!['shared','exclusive'].includes(inputs.exclusive.value))throw new Error('请选择 GPU 使用方式。');values.exclusive=inputs.exclusive.value==='exclusive';return values;
}
function renderProjectParameters(){let values;try{values=JSON.parse($('project-params').value);}catch{return;}if(!values||typeof values!=='object'||Array.isArray(values))return;$('project-param-fields').paramInputs=objectFields($('project-param-fields'),values,(key,value)=>{values[key]=value;$('project-params').value=JSON.stringify(values,null,2);});}
$('project-params').onchange=renderProjectParameters;
function demoTemplate(){ $('spec').value=JSON.stringify({name:'第一次演示',algorithm:'demo',group:'学习使用',metric_protocol:'demo-v1',backend:'demo',params:{steps:30,delay:0.3,seed:42},resources:{gpu_memory_mb:0,cpu:1,ram_mb:256,exclusive:false}},null,2); }
$('upload-project').onclick=()=>$('project-file').click();
$('project-file').onchange=async event=>{
  const file=event.target.files[0];if(!file)return;
  const key=JSON.stringify([file.name,file.size,file.lastModified]);
  const upload_id=projectUploads.get(key)||requestId();projectUploads.set(key,upload_id);
  $('upload-project').disabled=true;$('project-progress').hidden=false;
  try{
    if(!file.size||file.size>32*1024**3)throw new Error('项目包必须为 1 byte–32 GiB。');
    let reply=await api('/api/projects/upload',{upload_id,size:file.size,offset:0,data:''});
    while(!reply.complete){
      const offset=reply.offset;
      if(!Number.isSafeInteger(offset)||offset<0||offset>=file.size)throw new Error('主控返回了无效上传进度。');
      $('project-progress').textContent=`正在上传 ${file.name} · ${(100*offset/file.size).toFixed(1)}%`;
      const bytes=new Uint8Array(await file.slice(offset,offset+512*1024).arrayBuffer());
      let binary='';for(let i=0;i<bytes.length;i+=8192)binary+=String.fromCharCode(...bytes.subarray(i,i+8192));
      reply=await api('/api/projects/upload',{upload_id,size:file.size,offset,data:btoa(binary)});
    }
    $('project-progress').textContent=`已上传 ${reply.project.name}。选择算力节点完成部署后即可创建实验。`;
    await refresh();openProjectWorkspace(reply.project,'deploy');
  }catch(error){$('project-progress').textContent='上传失败：'+error.message+' 重新选择同一文件可继续上传。';}
  finally{$('upload-project').disabled=false;event.target.value='';}
};
$('spec').value='';
$('demo-template').onclick=demoTemplate;
$('import-task').onclick=()=>$('task-file').click();
$('task-file').onchange=async event=>{
  const file=event.target.files[0];if(!file)return;
  try{
    if(file.size>2*1024*1024)throw new Error('任务文件不能超过 2 MiB。');
    const spec=JSON.parse((await file.text()).replace(/^\uFEFF/,''));
    if(!spec||typeof spec!=='object'||Array.isArray(spec))throw new Error('任务文件必须是 JSON 对象。');
    if('token' in spec||'admin_token' in spec)throw new Error('这是含凭证的配置文件，请选择 .task.json 实验任务文件。');
    if(!['docker','demo'].includes(spec.backend)||!spec.params||typeof spec.params!=='object'||Array.isArray(spec.params))throw new Error('文件缺少有效的 backend 或 params，请选择完整任务文件。');
    $('spec').value=JSON.stringify(spec,null,2);$('grid').value='{}';
    notify(`已导入 ${file.name}，参数组合设为单次运行。核对后点击“提交到队列”启动。`);
  }catch(error){notify('导入失败：'+error.message);}finally{event.target.value='';}
};
$('login-form').onsubmit=async event=>{event.preventDefault();const button=event.target.querySelector('button');await withBusy(button,async()=>{token=$('token').value.trim();sessionStorage.setItem('expman_token',token);await refresh();});};
$('logout').onclick=()=>{sessionStorage.removeItem('expman_token');token='';$('login').hidden=false;$('workspace').hidden=true;$('sidebar').hidden=true;document.body.classList.remove('authenticated');setConnection('offline','未连接','');};
$('add-worker').onclick=async()=>{
  $('pair-form').hidden=false;$('pair-name').focus();
  try{const info=await api('/api/setup-info');$('pair-addresses').replaceChildren(...info.addresses.map(url=>{const option=node('option');option.value=url;return option;}));if(!$('pair-url').value)$('pair-url').value=info.addresses[0]||location.origin;}
  catch(error){notify('读取配对信息失败：'+error.message);}
};
$('pair-close').onclick=()=>{$('pair-form').hidden=true;};
$('pair-form').onsubmit=async event=>{
  event.preventDefault();
  await withBusy($('pair-copy'),async()=>{
    try{
      const pairing=await api('/api/enroll',{node_id:$('pair-name').value.trim(),hub_url:$('pair-url').value.trim()});
      const url=URL.createObjectURL(new Blob([JSON.stringify(pairing,null,2)+'\n'],{type:'application/json'}));
      const link=node('a');link.href=url;link.download=pairing.node_id+'.pairing.json';link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
      notify('配对文件已下载。把它放到算力端的解压目录，再启动算力端。');
      $('pair-form').hidden=true;await refresh();
    }catch(error){notify('配对失败：'+error.message);}
  });
};
let refreshPending=null;
function setConnection(kind,text,detail){
  const badge=$('connection');badge.className=kind==='online'?'is-online':kind==='error'?'is-error':'';badge.textContent=text;
  $('connection-detail').textContent=detail||'';
}
function refresh(){
  if(!token)return Promise.resolve();
  if(refreshPending)return refreshPending;
  refreshPending=(async()=>{try{state=await api('/api/state');setTimingClock(state.time);$('login').hidden=true;$('workspace').hidden=false;$('sidebar').hidden=false;document.body.classList.add('authenticated');setConnection('online','管理中心在线',state.time?'同步于 '+new Date(state.time*1000).toLocaleTimeString('zh-CN',{hour12:false}):'');refreshTagControls();render();if(localImportAvailable===null)void loadImportHistory();if(selected&&currentView==='experiments')await detail(selected,false);}catch(error){setConnection('error','无法连接',state.time?'显示 '+new Date(state.time*1000).toLocaleTimeString('zh-CN',{hour12:false})+' 的数据 · 自动重试中':'自动重试中');notify('连接失败，请检查主控、网络或令牌。 '+error.message.slice(0,150));}})().finally(()=>{refreshPending=null;});
  return refreshPending;
}
function openNodeResources(id){
  if(nodeResourceBusy)return;const worker=(state.nodes||[]).find(item=>item.id===id);if(!worker)return;
  const snapshot=worker.snapshot||{},desired=worker.resource_policy||{},policy={max_running:2,max_prefetch:4,cpu_budget:4,ram_budget_mb:8192,...snapshot.policy,...desired.policy};
  nodeResourceEditor={id,revision:desired.revision||0,inputs:{},gpus:copy(snapshot.gpus||[])};
  $('node-resource-title').textContent=id+' · 资源设置';
  const limits=snapshot.resource_policy_limits||{};
  nodeResourceEditor.inputs.policy=objectFields($('node-resource-fields'),{max_running:policy.max_running,max_prefetch:policy.max_prefetch,cpu_budget:policy.cpu_budget,ram_budget_mb:policy.ram_budget_mb},()=>{},
    {max_running:{type:'integer',min:0,max:256,description:'整台机器同时运行的实验上限。0 表示暂停启动。'},max_prefetch:{type:'integer',min:0,max:1024,description:'包含正在运行和待执行的实验，建议不小于并发数。'},cpu_budget:{type:'number',min:0,max:limits.cpu_budget??snapshot.cpu_count??4096},ram_budget_mb:{type:'integer',min:0,max:limits.ram_budget_mb??16777216}},
    {max_running:'节点并发上限',max_prefetch:'本机任务总上限',cpu_budget:'CPU 总预算（核心）',ram_budget_mb:'内存总预算 (MiB)'});
  const gpuContainer=$('node-resource-gpus');gpuContainer.replaceChildren();nodeResourceEditor.inputs.gpu_policy={};
  for(const gpu of nodeResourceEditor.gpus){
    const section=node('div',undefined,'resource-gpu'),fields=node('div',undefined,'form-grid'),settings={...gpu,...desired.gpu_policy?.[gpu.uuid]};
    section.append(node('h4',gpu.name),node('p',gpu.uuid,'resource-uuid'));
    if(gpu.local_enabled!==true)section.append(node('p','此卡未在算力端启用或缺少匹配的已验证环境。请在该机器打开 ExLab Worker → 显卡设置 → 检查并启用所选显卡；没有此入口时先更新算力端。','muted'));
    else{nodeResourceEditor.inputs.gpu_policy[gpu.uuid]=objectFields(fields,{max_jobs:settings.max_jobs??1,reserve_mb:settings.reserve_mb??2048},()=>{},
      {max_jobs:{type:'integer',min:0,max:256,description:'允许同卡运行多个实验时填 2 或更高；0 暂停在此卡启动新实验。'},reserve_mb:{type:'integer',min:0,max:gpu.total_mb,description:'从实时空闲显存中额外扣除，给波动留出余量。'}},
      {max_jobs:'此卡并发上限',reserve_mb:'显存预留 (MiB)'});section.append(fields);}
    gpuContainer.append(section);
  }
  if(!nodeResourceEditor.gpus.length)gpuContainer.append(node('p','尚无 GPU 信息；节点环境检查完成后重新载入。','muted'));
  inlineFeedback('node-resource-feedback','');$('node-resource-form').hidden=false;updateNodeResourceStatus();setNodeResourceBusy(false);$('node-resource-form').scrollIntoView({behavior:'smooth',block:'start'});
}
function updateNodeResourceStatus(){
  if(!nodeResourceEditor||$('node-resource-form').hidden)return;
  const worker=(state.nodes||[]).find(item=>item.id===nodeResourceEditor.id),snapshot=worker?.snapshot||{},supported=(snapshot.capabilities||[]).includes('node-resource-policy-v1');
  const saved=worker?.resource_policy?.revision||0,ack=snapshot.resource_policy_revision||0,revision=nodeResourceEditor.revision,online=!!worker&&Date.now()/1000-worker.last_seen<45;
  const expected=Math.max(saved,revision);
  let message=!supported?'该算力端尚不支持远程资源设置，请先升级算力端并等待它连接。':saved>revision?'资源设置已被另一页面修改。当前输入已保留，点击“重新载入设置”后再编辑保存。':expected>ack?'设置已保存，等待算力端连接并确认生效。':expected<ack?'算力端与管理端的资源设置版本不同，请重新载入设置后保存以重新同步。':expected?'算力端已确认上次保存的资源设置。':'当前使用算力端本地资源设置。';
  if(snapshot.resource_policy_error)message+=' 暂未生效：'+snapshot.resource_policy_error;
  if(supported&&!online)message+=' 节点离线，可保存设置，重连后生效。';
  $('node-resource-sync').textContent=message;$('node-resource-save').disabled=nodeResourceBusy||!supported;
}
function setNodeResourceBusy(busy){
  nodeResourceBusy=busy;const worker=(state.nodes||[]).find(item=>item.id===nodeResourceEditor?.id),supported=(worker?.snapshot?.capabilities||[]).includes('node-resource-policy-v1');
  for(const control of $('node-resource-form').querySelectorAll('input,select,button'))control.disabled=busy||(!supported&&control.tagName!=='BUTTON');
  updateNodeResourceStatus();
}
function nodeResourcePayload(){
  if(!nodeResourceEditor)throw new Error('请先选择算力机。');
  const read=inputs=>Object.fromEntries(Object.entries(inputs).map(([key,input])=>{
    const value=Number(input.value),low=Number(input.min||0),high=input.max===''?Infinity:Number(input.max);
    if(input.value===''||!Number.isFinite(value)||value<low||value>high||(input.step==='1'&&!Number.isInteger(value)))throw new Error(input.getAttribute('aria-label')+' 超出有效范围。');return [key,value];
  }));
  return {node_id:nodeResourceEditor.id,revision:nodeResourceEditor.revision,policy:read(nodeResourceEditor.inputs.policy),gpu_policy:Object.fromEntries(Object.entries(nodeResourceEditor.inputs.gpu_policy).map(([uuid,inputs])=>[uuid,read(inputs)]))};
}
async function saveNodeResources(){
  if(nodeResourceBusy||!nodeResourceEditor||!$('node-resource-form').reportValidity())return;
  const worker=(state.nodes||[]).find(item=>item.id===nodeResourceEditor.id);if(!(worker?.snapshot?.capabilities||[]).includes('node-resource-policy-v1'))return;
  setNodeResourceBusy(true);
  try{const result=await api('/api/node-policy',nodeResourcePayload());nodeResourceEditor.revision=result.resource_policy.revision;worker.resource_policy=result.resource_policy;
    inlineFeedback('node-resource-feedback','资源设置已保存。只影响后续启动，不中断正在运行的实验。');await refresh();}
  catch(error){inlineFeedback('node-resource-feedback','保存未确认：'+error.message+'。输入已保留；可以重试，相同设置不会重复应用。',true);}
  finally{setNodeResourceBusy(false);}
}
$('node-resource-form').onsubmit=event=>{event.preventDefault();void saveNodeResources();};
$('node-resource-close').onclick=()=>{$('node-resource-form').hidden=true;nodeResourceEditor=null;};
$('node-resource-reload').onclick=()=>nodeResourceEditor&&openNodeResources(nodeResourceEditor.id);
function render(){if(globalThis.ExLabAutonomousUI)globalThis.ExLabAutonomousUI.render();const jobs=state.jobs||[],nodes=state.nodes||[];const online=n=>n.online??(Date.now()/1000-n.last_seen<45);setCount('count-queue',jobs.filter(j=>['queued','assigned','preparing','ready'].includes(j.state)).length);setCount('count-running',jobs.filter(j=>['starting','running'].includes(j.state)).length);setCount('count-done',jobs.filter(j=>j.state==='succeeded').length);setCount('count-nodes',nodes.filter(online).length);
  if(currentView==='compute'){$('nodes').replaceChildren();for(const n of nodes){const snap=n.snapshot||{},box=node('div',undefined,'node'),heading=node('div',undefined,'node-name'),tools=node('div',undefined,'actions node-tools');heading.append(node('span',n.display_name||n.id),node('span',online(n)?'在线':'离线','badge '+(online(n)?'online':'offline')));box.append(heading,node('p',globalThis.ExLabCompute?ExLabCompute.nodeState(n).label:n.mode==='drain'?'已暂停接单':online(n)?'可以接单':'等待连接','node-state'));
    const rename=node('button','改名','text-button');rename.onclick=async()=>{const name=await askDialog({title:'修改算力机名称',message:'名称只影响显示，不改变节点标识。',label:'显示名称',input:n.display_name||n.id,confirmLabel:'保存'});if(!name?.trim())return;try{await api('/api/node-rename',{node_id:n.id,name:name.trim()});await refresh();}catch(error){notify('改名失败：'+error.message);}};
    if(!(snap.gpus||[]).length)box.append(node('p',snap.allow_demo?'CPU 演示节点':'GPU 尚未就绪或未授权','node-detail'));
    if(online(n)&&Number.isFinite(snap.ram_admission_mb)&&Number.isFinite(snap.free_ram_mb))box.append(node('p',`系统内存 · 新任务可申请 ${snap.ram_admission_mb} MiB · 当前空闲 ${snap.free_ram_mb} MiB`,'node-detail'));
    for(const g of snap.gpus||[]){const total=Number(g.total_mb)||0,free=Number.isFinite(g.free_mb)?Math.max(0,g.free_mb):null,used=free===null?null:Math.max(0,total-free),pct=used===null||!total?0:Math.round(100*used/total);const gpu=node('div',undefined,'gpu'),head=node('div',undefined,'gpu-head');head.append(node('span',g.name),node('span',free===null?`${(total/1024).toFixed(1)} GiB`:`已用 ${(used/1024).toFixed(1)} / ${(total/1024).toFixed(1)} GiB · ${pct}%`));const bar=node('div',undefined,'bar'+(pct>=90?' is-danger':pct>=75?' is-warning':'')),fill=node('i');fill.style.width=pct+'%';bar.append(fill);gpu.append(head,bar);
      if(Number.isFinite(g.utilization_pct))gpu.append(node('div',`GPU ??? ${g.utilization_pct}%`+(free===null?'':` ? ???? ${(free/1024).toFixed(1)} GiB`),'muted small'));
      box.append(gpu);}
    if(online(n)&&!snap.delivery&&snap.pending_uploads>0)box.append(node('p',`待回传文件：${snap.pending_uploads}`,'node-detail'));
    if(globalThis.ExLabDelivery){
      if(online(n)){
        for(const text of ExLabDelivery.nodeSummary(snap.delivery))box.append(node('p',text,'node-detail'));
      }
      const delivery=snap.delivery||{};box.append(node('p',`Agent ${snap.agent_version||delivery.agent_version||'未知'} · Hub ${delivery.hub_version||state.version||'未知'}`,'node-detail'));
    }
    box.append(node('p',`节点并发上限 ${snap.policy?.max_running??'—'} · `+(snap.gpus||[]).map(g=>`${g.name}：每卡 ${g.max_jobs??1} 个任务`).join('；'),'node-detail'));
    const resourceButton=node('button','资源设置','subtle');resourceButton.onclick=()=>openNodeResources(n.id);tools.append(resourceButton);
    if(globalThis.ExLabCompute)ExLabCompute.renderNode(box,n,{node,api,refresh,notify});
    renderNodeTemplates(box,n,tools);tools.append(rename);box.append(tools);$('nodes').append(box);}
  if(!nodes.length)$('nodes').append(node('p','尚无节点。点击“添加算力机”，再启动算力端。','empty-state'));
  updateNodeResourceStatus();}
  if(currentView==='projects')renderProjects();
  if(currentView==='experiments')renderJobs();
  if(currentView==='overview')renderOverview();
}
// Counters bump once when the number changes so a refresh is noticeable without being noisy.
function setCount(id,value){const el=$(id),text=String(value);if(el.textContent===text)return;el.textContent=text;if(typeof el.animate==='function')el.animate([{transform:'scale(1.14)'},{transform:'scale(1)'}],{duration:320,easing:'cubic-bezier(.34,1.56,.64,1)'});}
function renderJobs(){
  const scrollTop=$('jobs-scroll').scrollTop,jobs=filteredJobs();$('jobs').replaceChildren();$('empty').hidden=jobs.length>0;
  $('empty').textContent=(state.jobs||[]).length?'没有匹配的实验，请调整关键词、状态或标签筛选。':'还没有实验。先到“算法项目”导入项目并分发，再选择配置创建实验。';
  for(const j of pageRecords(jobs,'jobs')){
    const row=node('tr'),title=node('td');title.append(node('strong',j.spec.name),node('small',`${j.spec.algorithm} / ${j.spec.group}`),recordTagButtons('job',j));
    const status=node('td'),recovery=jobRecoveryStatus(j);status.append(node('span',recovery||names[j.state]||j.state,'badge '+(recovery?'interrupted':j.state)));
    if(j.delivery)status.append(node('small',`结果已送达 ${j.delivery.results_received} · 独立验收 ${j.delivery.independently_accepted}`));
    const elapsed=node('td');elapsed.append(jobTimer(j));const created=node('td',formatTimestamp(j.created),'record-time'),met=j.metrics||{};
    row.append(title,status,node('td',j.node_id||'等待匹配'),created,completionCell(j),elapsed,node('td',Object.entries(met).filter(([k])=>!['step','time','attempt'].includes(k)).slice(0,2).map(([k,v])=>`${k}: ${typeof v==='number'?v.toPrecision(4):v}`).join(' · ')||'—'));
    row.tabIndex=0;row.onclick=()=>detail(j.id,true);row.onkeydown=event=>{if(event.target===row&&['Enter',' '].includes(event.key)){event.preventDefault();void detail(j.id,true);}};$('jobs').append(row);
  }
  $('jobs-scroll').scrollTop=scrollTop;
}
$('filter').oninput=renderJobs;
$('submit-form').onsubmit=async event=>{event.preventDefault();$('submit-button').disabled=true;try{const spec=JSON.parse($('spec').value),grid=JSON.parse($('grid').value||'{}'),request_id=globalThis.crypto?.randomUUID?crypto.randomUUID():Date.now()+'-'+Math.random();const result=await api('/api/jobs',{spec,grid,request_id});notify(`已提交 ${result.ids.length} 个实验。没有符合环境、数据和节点策略的机器时，实验会保留在队列。`);await refresh();}catch(error){notify('提交失败：'+error.message);}finally{$('submit-button').disabled=false;}};
async function download(path,name){try{const response=await fetch(path,{headers:{Authorization:'Bearer '+token}});if(!response.ok)throw new Error(await response.text());const objectURL=URL.createObjectURL(await response.blob()),a=node('a');a.href=objectURL;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(objectURL),1000);}catch(e){notify(e.message);}}
$('export').onclick=()=>download('/api/results.csv','实验结果.csv');
async function detail(id,scroll){selected=id;try{const data=await api('/api/job?id='+encodeURIComponent(id)),j=data.job||data;setTimingClock(data.time);renderTimingDetail(j);$('detail').hidden=false;$('detail-name').textContent=j.spec.name;$('detail-state').textContent=`${jobRecoveryStatus(j)||names[j.state]||j.state} · 节点 ${j.node_id||'未分配'} · 尝试 ${j.attempt||1} · ${typeof j.detail==='string'?j.detail:JSON.stringify(j.detail||'')}`;$('detail-spec').textContent=JSON.stringify({id:j.id,source:j.spec.source,params:j.spec.params,resources:j.spec.resources,environments:j.spec.environments,metric_protocol:j.spec.metric_protocol},null,2);
  $('detail-tags').replaceChildren(recordTagButtons('job',j));
  if(globalThis.ExLabCompute)ExLabCompute.renderExecution(j,{node,$,api,notify,workers:state.nodes,refresh:()=>detail(id,false)});
  if(globalThis.ExLabDelivery)await ExLabDelivery.render(j,{node,$,api,download,requestId,notify,formatTimestamp,worker:state.nodes.find(worker=>worker.id===j.node_id),refresh:()=>detail(id,false)});
  const events=data.events||j.events||[];$('events').textContent=events.slice(-30).map(e=>JSON.stringify(e)).join('\n');$('actions').replaceChildren();const canResume=j.spec.resume_supported!==false||!!j.recovery?.profile_checkpoint;
  const options=terminal.includes(j.state)?(['paused','interrupted','failed'].includes(j.state)&&canResume?[['resume','从检查点恢复']]:[]):canResume?[['stop','请求保存并停止'],['cancel','取消实验']]:[['cancel','停止实验（无续训）']];
  for(const [action,label] of options){const b=node('button',label,'subtle');b.onclick=async()=>{try{await api('/api/action',{job_id:id,action});notify('请求已记录；节点收到并执行后才会更新状态。离线节点不会立即响应。');await detail(id,false);}catch(e){notify(e.message);}};$('actions').append(b);}
  $('artifacts').replaceChildren();for(const a of data.artifacts||j.artifacts||[]){const b=node('button',`${a.name} · ${(a.size/1024).toFixed(1)} KiB`,'subtle');b.onclick=()=>download('/api/artifact?job_id='+encodeURIComponent(id)+'&sha256='+encodeURIComponent(a.sha256),a.name.split('/').pop());$('artifacts').append(b);}if(!$('artifacts').children.length)$('artifacts').append(node('p','还没有完整回传的文件。运行状态与文件归档分别同步。','muted'));
  $('runtime-status').textContent=ExperimentRuntime.describe(j,timingNow());
  $('runtime-evidence').textContent=j.runtime?JSON.stringify(j.runtime,null,2):'当前算力端未提供运行诊断。';
  document.getElementById("live-log").textContent=j.log_tail||'等待节点回传日志';$('copy-live-log').dataset.copyAvailable=String(Boolean(j.log_tail?.trim()));$('copy-live-log').disabled=!j.log_tail?.trim();metricData=events.map(e=>e.metrics||e.data?.metrics||e.payload?.metrics||{}).filter(m=>Number.isFinite(m.step));if(j.metrics&&Number.isFinite(j.metrics.step))metricData.push(j.metrics);const unique=new Map();for(const sample of metricData)unique.set(sample.step,{...unique.get(sample.step),...sample});metricData=[...unique.values()].sort((a,b)=>a.step-b.step);const old=$('metric-select').value,keys=[...new Set(metricData.flatMap(m=>Object.keys(m)))].filter(k=>!['step','time','attempt'].includes(k));$('metric-select').replaceChildren(...keys.map(k=>{const o=node('option',k);o.value=k;return o;}));if(keys.includes(old))$('metric-select').value=old;drawChart();if(scroll)$('detail').scrollIntoView({behavior:'smooth',block:'start'});
}catch(e){notify('读取详情失败：'+e.message);}}
function drawChart(){
  const canvas=$('chart'),width=canvas.clientWidth,height=canvas.clientHeight;
  if(!width||!height)return;
  const ratio=Math.max(1,window.devicePixelRatio||1),ctx=canvas.getContext('2d');
  const targetWidth=Math.round(width*ratio),targetHeight=Math.round(height*ratio);
  if(canvas.width!==targetWidth||canvas.height!==targetHeight){canvas.width=targetWidth;canvas.height=targetHeight;}
  ctx.setTransform(ratio,0,0,ratio,0,0);ctx.clearRect(0,0,width,height);
  const palette=chartPalette();
  ctx.font='12px "Segoe UI Variable Text", "Segoe UI", "Microsoft YaHei UI", sans-serif';ctx.fillStyle=palette.text;
  const key=$('metric-select').value,points=metricData.filter(m=>Number.isFinite(m[key])&&Number.isFinite(m.step));
  if(!points.length){ctx.textAlign='center';ctx.fillText('等待节点回传指标',width/2,height/2);$('chart-summary').textContent='尚无可绘制的数值指标';return;}
  const values=points.map(p=>p[key]),min=Math.min(...values),max=Math.max(...values),padding=(max-min)*0.08||Math.max(Math.abs(max)*0.05,0.01),low=min-padding,high=max+padding;
  const first=points[0].step,last=points.at(-1).step,left=72,right=22,top=22,bottom=38,plotWidth=Math.max(1,width-left-right),plotHeight=height-top-bottom;
  const px=p=>left+(last===first?0.5:(p.step-first)/(last-first))*plotWidth,py=p=>top+(high-p[key])/(high-low)*plotHeight;
  ctx.lineWidth=1;ctx.textAlign='right';ctx.textBaseline='middle';
  for(let i=0;i<=4;i++){const y=top+i*plotHeight/4,value=high-i*(high-low)/4;ctx.strokeStyle=palette.grid;ctx.beginPath();ctx.moveTo(left,y);ctx.lineTo(width-right,y);ctx.stroke();ctx.fillStyle=palette.text;ctx.fillText(Number(value.toPrecision(4)).toString(),left-12,y);}
  ctx.beginPath();ctx.moveTo(px(points[0]),height-bottom);for(const p of points)ctx.lineTo(px(p),py(p));ctx.lineTo(px(points.at(-1)),height-bottom);ctx.closePath();ctx.globalAlpha=0.14;ctx.fillStyle=palette.line;ctx.fill();ctx.globalAlpha=1;
  ctx.strokeStyle=palette.line;ctx.lineWidth=2;ctx.lineJoin='round';ctx.lineCap='round';ctx.beginPath();points.forEach((p,i)=>i?ctx.lineTo(px(p),py(p)):ctx.moveTo(px(p),py(p)));ctx.stroke();
  for(const p of points.length<35?points:[points.at(-1)]){ctx.beginPath();ctx.arc(px(p),py(p),3,0,Math.PI*2);ctx.fillStyle=palette.line;ctx.fill();ctx.strokeStyle=palette.point;ctx.lineWidth=1.5;ctx.stroke();}
  ctx.fillStyle=palette.text;ctx.textAlign='left';ctx.fillText('step '+first,left,height-15);if(last!==first){ctx.textAlign='right';ctx.fillText(String(last),width-right,height-15);}
  $('chart-summary').textContent=`${key} · ${points.length} 个记录点 · 最新 ${Number(points.at(-1)[key].toPrecision(6))} · 范围 ${Number(min.toPrecision(4))}–${Number(max.toPrecision(4))}`;
}
function chartPalette(){
  try{const style=getComputedStyle(document.documentElement),read=name=>style.getPropertyValue(name).trim();
    return {text:read('--text-3')||'#7f8f9c',grid:read('--border')||'#e1e7ed',line:read('--brand')||'#16756a',point:read('--surface')||'#ffffff'};}
  catch(error){return {text:'#7f8f9c',grid:'#e1e7ed',line:'#16756a',point:'#ffffff'};}
}
if(typeof ResizeObserver!=='undefined')new ResizeObserver(()=>requestAnimationFrame(drawChart)).observe($('chart'));
window.addEventListener('exlab-theme',()=>requestAnimationFrame(drawChart));
window.addEventListener('resize',()=>requestAnimationFrame(drawChart));
$('metric-select').onchange=drawChart;$('close-detail').onclick=()=>{selected=null;$('detail').hidden=true;};

function renderOverview(){
  $('overview-workers').replaceChildren();
  for(const worker of (state.nodes||[]).slice(0,5)){
    const row=node('div',undefined,'list-row'),label=node('div');label.append(node('strong',worker.display_name||worker.id));
    const gpus=worker.snapshot?.gpus||[];label.append(node('small',gpus.length?gpus.map(g=>g.name.replace(/^NVIDIA (GeForce )?/, '')).join(' / '):'等待设备信息'));
    const online=worker.online??(Date.now()/1000-worker.last_seen<45);row.append(label,node('span',globalThis.ExLabCompute?ExLabCompute.nodeState(worker).label:online?(worker.mode==='drain'?'暂停接单':'在线'):'离线','badge '+(online?'succeeded':'')));$('overview-workers').append(row);
  }
  if(!$('overview-workers').children.length)$('overview-workers').append(node('p','还没有算力机。添加一台机器，开始准备实验。','muted'));
  $('recent-jobs').replaceChildren();
  for(const job of (state.jobs||[]).slice(0,5)){
    const row=node('div',undefined,'list-row clickable'),label=node('div');label.append(node('strong',job.spec.name),node('small',`${job.spec.algorithm} · ${job.node_id||'等待分配节点'}`));
    const summary=node('div',undefined,'recent-job-status'),recovery=jobRecoveryStatus(job);summary.append(jobTimer(job),node('span',recovery||names[job.state]||job.state,'badge '+(recovery?'interrupted':job.state)));row.append(label,summary);row.tabIndex=0;row.setAttribute('role','button');row.setAttribute('aria-label','查看实验 '+job.spec.name);row.onclick=()=>{showView('experiments');void detail(job.id,true);};row.onkeydown=event=>{if(event.key==='Enter'||event.key===' '){event.preventDefault();row.click();}};$('recent-jobs').append(row);
  }
  if(!$('recent-jobs').children.length)$('recent-jobs').append(node('p','这里会显示最近的实验。先导入算法，或从项目库创建一次运行。','muted'));
}

const importStatuses={scanning:'正在读取入口和参数',ready:'配置草稿已准备好',saving:'正在保存配置并检查文件',building:'正在打包并加入项目库',published:'已加入项目库',failed:'操作失败',interrupted:'操作已中断，可重新保存或发布',browsing:'请选择算法文件夹',selected:'已选择文件夹',canceled:'已取消选择'};
const importPhases={'Discovering entry and parameters without running source':'静态提取原入口和参数','Counting selected code and dataset files':'统计代码与数据文件','Review parameters, dependencies and selected files':'请检查参数、依赖与分发文件','Checking selected files':'正在检查选中的文件','Configuration saved; review and publish':'配置已保存','Packaging an immutable snapshot; original source remains unchanged':'正在创建项目版本快照','Adding the verified snapshot to the algorithm library':'正在写入算法项目库','Available in the algorithm library; select workers to deploy':'接下来选择算力机并分发','Folder selected':'点击“读取入口和参数”继续','Folder selection canceled':'可重新选择文件夹'};
const busyImports=new Set(['scanning','saving','building','browsing']);
const copy=value=>JSON.parse(JSON.stringify(value));
function importMessage(message){$('import-status').textContent=message;$('import-status').hidden=!message;}
function importBusy(busy){importPolling=busy;for(const form of [$('import-source-form'),$('import-review-form')])for(const input of form.querySelectorAll('input,select,textarea,button'))input.disabled=busy;if(!busy&&importDraft)$('import-delete-experiment').disabled=importDraft.experiments.length<=1;updateProjectImportControls();}
function setImportStep(step){showProjectImportStep(step==='review'?'parameters':step);}
function updateImportJSON(){if(!importDraft||importJsonDirty)return;$('import-project-json').value=JSON.stringify(importDraft.project,null,2);$('import-harness-json').value=JSON.stringify(importDraft.harness,null,2);$('import-experiments-json').value=JSON.stringify(importDraft.experiments,null,2);}
function draftChanged(){aiSuggestion=null;$('import-ai-preview').hidden=true;if(!$('import-reviewed').disabled)$('import-reviewed').checked=false;updateImportJSON();}
async function loadImportHistory(){
  if(!token)return;
  try{
    const result=await api('/api/local/imports');localImportAvailable=result.available===true;
    $('import-local').hidden=!localImportAvailable;$('local-import-unavailable').hidden=localImportAvailable;$('import-browse').hidden=!result.picker_available;
    $('settings-local').textContent=localImportAvailable?'可从此管理端的文件夹导入算法项目':'当前访问方式仅支持上传项目包';
    $('import-history-card').hidden=!localImportAvailable||!result.imports?.length;$('import-history').replaceChildren();
    for(const item of result.imports||[]){const row=node('div',undefined,'list-row'),label=node('div');label.append(node('strong',item.name||item.source||'选择文件夹'),node('small',`${importStatuses[item.status]||item.status}${item.error?' · '+item.error:''}`));const edit=node('button',busyImports.has(item.status)?'查看进度':'打开','subtle');edit.onclick=()=>void openImport(item.id);row.append(label,edit);$('import-history').append(row);}
  }catch(error){localImportAvailable=false;$('import-local').hidden=true;$('local-import-unavailable').hidden=false;$('settings-local').textContent='请在管理端本机打开实验台以使用文件夹导入；也可上传 ZIP 项目包。';}
}
async function openImport(id){
  if(importPolling){notify('当前导入操作仍在进行，完成后可打开另一份草稿。');return;}
  showView('projects');openProjectImport();$('import-review-form').hidden=true;if(importJob?.id!==id){$('import-sample-log').value='';$('import-ai-instructions').value='';$('import-ai-source').checked=false;}importBusy(true);
  try{let job=await api('/api/local/imports/item?id='+encodeURIComponent(id));importJob=job;importDraft=null;job=await waitImportJob(job);if(job.draft)renderImportDraft(job.draft);if(job.status==='selected')$('import-source').value=job.source;}
  catch(error){importMessage('读取导入记录失败：'+error.message);}finally{importBusy(false);}
}
async function waitImportJob(job){
  const id=job.id;importJob=job;
  while(true){
    if(importJob?.id!==id)throw new Error('已切换到另一份导入配置。');
    const status=importStatuses[job.status]||job.status,phase=importPhases[job.phase]||importStatuses[job.phase]||job.phase;importMessage(status+(phase&&phase!==status?' · '+phase:'')+(job.error?'：'+job.error:''));
    if(job.status==='building')setImportStep('publish');
    if(!busyImports.has(job.status))break;
    await new Promise(resolve=>setTimeout(resolve,900));if(!token)throw new Error('管理令牌已清除，请重新连接。');
    job=await api('/api/local/imports/item?id='+encodeURIComponent(id));importJob=job;
  }
  if(job.status==='published'){setImportStep('publish');notify('项目已加入算法库。打开项目即可选择节点分发，再创建实验。');await refresh();}
  await loadImportHistory();return job;
}
function renderImportExperiment(){
  const experiment=importDraft.experiments[importExperimentIndex];if(!experiment)return;
  $('import-experiment').replaceChildren(...importDraft.experiments.map((item,index)=>{const option=node('option',item.name||item.id);option.value=String(index);return option;}));$('import-experiment').value=String(importExperimentIndex);
  $('import-experiment-name').value=experiment.name||experiment.id;$('import-experiment-id').value=experiment.id;
  const definitions=importDraft.harness.parameters||{},values={...experiment.params};
  for(const [key,definition] of Object.entries(definitions)){if(!(key in values)&&definition.required)values[key]=definition.default??'';}
  objectFields($('import-param-fields'),values,(key,value)=>{experiment.params[key]=value;draftChanged();},definitions);
  $('import-delete-experiment').disabled=importDraft.experiments.length<=1;
}
function discoveryNote(note){
  const translations={
    'Entry invokes training at module scope; discovery did not import it or run --help.':'这个入口一加载就会开始训练。本次仅阅读源码来识别参数，还没有启动训练。',
    'Dependency hints are import names, not verified package names or versions; review the runtime environment.':'下方依赖来自源码里的 import。请核对哪些模块需要安装，以及对应的安装包名称和版本；同名模块不一定属于同名安装包。',
    'Evaluation flags (for example --do_eval) are not evidence of training resume support.':'do_eval 这类选项用于测试模型，不能据此认定支持断点续训。当前配置不会自动开启续训。',
    'Multiple entry candidates found; the selected entry is a filename-based suggestion.':'找到了多个可能的入口。当前选择是按文件名推测的，请在“识别到的原入口”中确认实际训练入口。',
    'Resume/checkpoint flags are review candidates only; native training resume remains disabled until explicitly configured.':'发现了可能与检查点有关的参数，请先确认它们确实能继续训练。未配置原生续训命令前，续训保持关闭。',
    'Windows batch entry requires Windows; Linux GPU containers need an equivalent Python/bash entry chosen explicitly.':'当前入口是 Windows 批处理文件。算力端使用 Linux GPU 容器，请选择批处理实际调用的 Python 或 Bash 入口。',
    'Shell entry arguments were not inferred; configure its command and bindings manually.':'已找到脚本入口，但还不能自动提取它的参数。请在高级 Harness 配置中检查调用命令和参数绑定。'
  };
  if(translations[note])return translations[note];
  let match=note.match(/^Entry overwrites CUDA_VISIBLE_DEVICES from argument (.+);/);
  if(match)return `原入口用 ${match[1]} 参数选择显卡。请保留该固定参数中的 {env.CUDA_VISIBLE_DEVICES}，让它使用节点分配的 GPU。`;
  match=note.match(/^Line (\d+): directory is joined by string addition; preserve a trailing separator\.$/);
  if(match)return `源码第 ${match[1]} 行直接把目录和文件名拼在一起，因此对应目录参数末尾需要保留 /。自动生成的数据目录已按这个要求填写。`;
  match=note.match(/^Supply required parameter: (.+)$/);if(match)return `必填参数 ${match[1]} 没有默认值，请在实验配置中填写。`;
  match=note.match(/^Set the dataset path for: (.+)$/);if(match)return `没有找到 ${match[1]} 指向的数据。请检查数据目录并填写实际路径。`;
  match=note.match(/^Configure argument manually: (.+)$/);if(match)return `参数 ${match[1]} 的写法暂时无法自动提取，请在高级 Harness 配置中补充它的定义和绑定。`;
  return note;
}
function renderImportDraft(draft){
  importDraft=copy(draft);importJsonDirty=false;importExperimentIndex=0;
  const {project,harness,discovery,preview}=importDraft;
  $('import-review-form').hidden=false;$('import-source').value=project.source;$('import-name').value=project.name;$('import-project-id').value=project.project_id;$('import-cwd').value=harness.cwd;
  $('import-entry').replaceChildren(...(discovery?.entries||[]).map(entry=>{const option=node('option',`${entry.path} · ${entry.kind}`);option.value=entry.path;option.selected=entry.path===discovery.selected_entry;return option;}));
  $('import-command-preview').textContent=(harness.command||[]).join(' ');
  $('import-warnings').replaceChildren(...(project.review_notes||[]).map(note=>{const item=node('li',discoveryNote(note));item.title=note;return item;}));$('import-warnings-box').hidden=!$('import-warnings').children.length;
  objectFields($('import-fixed-fields'),harness.fixed_params||{},(key,value)=>{harness.fixed_params[key]=value;draftChanged();});
  renderImportExperiment();$('import-assets').replaceChildren();
  for(const [alias,asset] of Object.entries(project.assets||{})){
    const group=node('div',undefined,'asset-group');group.append(node('h4','数据资源 · '+alias));const fields=node('div',undefined,'form-grid'),pathLabel=node('label','本机数据文件夹'),path=node('input');path.value=asset.path;path.required=true;path.oninput=()=>{asset.path=path.value;draftChanged();};pathLabel.append(path);
    const patternsLabel=node('label','包含文件（每行一个文件名或通配符）'),patterns=node('textarea');patterns.rows=2;patterns.value=(asset.include||['**/*']).join('\n');patterns.oninput=()=>{asset.include=patterns.value.split(/\r?\n/).map(v=>v.trim()).filter(Boolean);draftChanged();};patternsLabel.append(patterns);fields.append(pathLabel,patternsLabel);group.append(fields);$('import-assets').append(group);
  }
  if(!$('import-assets').children.length)$('import-assets').append(node('p','未自动识别数据目录。若算法需要外部数据，请在高级项目配置的 assets 中添加路径。','muted'));
  $('import-modules').value=(project.runtime?.imports||[]).join('\n');$('import-requirements').value=(project.runtime?.requirements||[]).join('\n');
  objectFields($('import-resource-fields'),project.resources||{},(key,value)=>{project.resources[key]=value;draftChanged();},{cpu:{type:'number',min:0.1,max:4096},ram_mb:{type:'integer',min:64,max:16777216},gpu_memory_mb:{type:'integer',min:0,max:1048576},exclusive:{description:'不勾选时允许共享；独占只约束本实验台任务，不限制其他用户的程序。'}},{cpu:'CPU 核心预算',ram_mb:'内存预算 (MiB)',gpu_memory_mb:'显存预算 (MiB)',exclusive:'在本实验台内独占 GPU'});
  $('import-resume-status').textContent=harness.resume?.supported?'续训：使用配置中的原生续训命令':'续训：未启用，原算法没有配置原生续训入口';
  $('import-file-summary').textContent=preview?`代码 ${preview.source_files} 个文件 · 数据 ${preview.asset_files} 个文件 · 共 ${((preview.source_bytes+preview.asset_bytes)/1024/1024).toFixed(1)} MiB${preview.truncated?'（下方显示部分文件）':''}`:'保存草稿后检查分发文件。';
  $('import-file-preview').replaceChildren(...(preview?.files||[]).map(file=>{const row=node('div');row.append(node('span',file.path),node('span',(file.bytes/1024).toFixed(1)+' KiB'));return row;}));
  $('import-reviewed').checked=false;setImportStep('review');updateImportJSON();renderImportEditors();
}
async function startImport(entry){
  importDraft=null;importBusy(true);$('import-sample-log').value='';$('import-ai-instructions').value='';$('import-ai-source').checked=false;$('import-review-form').hidden=true;setImportStep('source');importMessage('正在读取项目，不会执行算法源码…');
  try{const body={source:$('import-source').value.trim()};if(entry)body.entry=entry;const job=await waitImportJob(await api('/api/local/imports/start',body));if(job.draft)renderImportDraft(job.draft);}
  catch(error){importMessage('读取失败：'+error.message);}finally{importBusy(false);}
}
$('import-local').onclick=async()=>{showView('projects');if(localImportAvailable===null)await loadImportHistory();if(!localImportAvailable){notify('请在管理端本机打开页面以选择源代码文件夹，当前浏览器可上传已有项目包。');return;}openProjectImport();};
$('import-close').onclick=()=>$('import-dialog').close();
$('import-source-form').onsubmit=event=>{event.preventDefault();void startImport();};
$('import-entry').onchange=()=>void startImport($('import-entry').value);
$('import-browse').onclick=async()=>{importDraft=null;$('import-review-form').hidden=true;importBusy(true);setImportStep('source');try{const job=await waitImportJob(await api('/api/local/imports/browse',{}));if(job.status==='selected')$('import-source').value=job.source;}catch(error){importMessage('选择文件夹失败：'+error.message);}finally{importBusy(false);}};
$('import-history-refresh').onclick=()=>void loadImportHistory();
$('import-name').oninput=()=>{importDraft.project.name=$('import-name').value;importDraft.harness.name=$('import-name').value;draftChanged();};
$('import-project-id').oninput=()=>{importDraft.project.project_id=$('import-project-id').value;draftChanged();};
$('import-cwd').oninput=()=>{importDraft.harness.cwd=$('import-cwd').value;draftChanged();};
$('import-experiment').onchange=()=>{importExperimentIndex=Number($('import-experiment').value);renderImportExperiment();};
$('import-experiment-name').oninput=()=>{importDraft.experiments[importExperimentIndex].name=$('import-experiment-name').value;$('import-experiment').options[importExperimentIndex].textContent=$('import-experiment-name').value;draftChanged();};
$('import-experiment-id').oninput=()=>{importDraft.experiments[importExperimentIndex].id=$('import-experiment-id').value;draftChanged();};
$('import-add-experiment').onclick=()=>{const preset=copy(importDraft.experiments[importExperimentIndex]);let count=2;const stem=(preset.id||'experiment').slice(0,50);while(importDraft.experiments.some(item=>item.id===stem+'-'+count))count++;preset.id=stem+'-'+count;preset.name=(preset.name||stem)+' · 副本';importDraft.experiments.push(preset);importExperimentIndex=importDraft.experiments.length-1;renderImportExperiment();draftChanged();};
$('import-delete-experiment').onclick=()=>{if(importDraft.experiments.length<=1)return;importDraft.experiments.splice(importExperimentIndex,1);importExperimentIndex=0;renderImportExperiment();draftChanged();};
for(const [id,key] of [['import-modules','imports'],['import-requirements','requirements']])$(id).oninput=()=>{importDraft.project.runtime=importDraft.project.runtime||{};importDraft.project.runtime[key]=$(id).value.split(/\r?\n/).map(v=>v.trim()).filter(Boolean);draftChanged();};
for(const id of ['import-project-json','import-harness-json','import-experiments-json'])$(id).oninput=()=>{importJsonDirty=true;$('import-reviewed').checked=false;};
$('import-apply-json').onclick=()=>{
  try{const project=JSON.parse($('import-project-json').value),harness=JSON.parse($('import-harness-json').value),experiments=JSON.parse($('import-experiments-json').value);if(!project||typeof project!=='object'||Array.isArray(project)||!harness||typeof harness!=='object'||Array.isArray(harness)||!Array.isArray(experiments)||!experiments.length||experiments.some(item=>!item||!item.params||typeof item.params!=='object'||Array.isArray(item.params)))throw new Error('项目和 harness 需要对象，实验配置需要非空数组，每项包含 params 对象。');renderImportDraft({...importDraft,project,harness,experiments});inlineFeedback('import-json-feedback','JSON 修改已应用到表单。保存草稿时会完整验证配置。');}
  catch(error){inlineFeedback('import-json-feedback','JSON 修改未应用：'+error.message,true);}
};
async function saveImport(publish){
  if(!importDraft||!importJob)return;
  if($('import-source').value.trim()!==importDraft.project.source){showProjectImportStep('source');importMessage('根目录已改变。请先点击“读取入口和参数”，生成这个目录的配置，再保存。');return;}
  for(const input of $('import-review-form').querySelectorAll('input,select,textarea')){if(input.id!=='import-reviewed'&&!input.checkValidity()){revealProjectImportInput(input);input.reportValidity();return;}}
  if(importJsonDirty){showProjectImportStep('metrics');importMessage('请先点击“应用 JSON 修改”，确认高级配置与表单一致。');return;}
  if(publish&&!$('import-reviewed').checked){showProjectImportStep('publish');importMessage('请核对配置并勾选确认，再加入项目库。');return;}
  const returnStep=projectImportStep;importBusy(true);
  try{
    let job=await waitImportJob(await api('/api/local/imports/save',{id:importJob.id,project:importDraft.project,harness:importDraft.harness,experiments:importDraft.experiments}));
    if(job.status!=='ready')throw new Error(job.error||'配置尚未保存成功，请检查上方信息。');
    if(job.draft){renderImportDraft(job.draft);showProjectImportStep(returnStep);}
    if(publish){job=await waitImportJob(await api('/api/local/imports/publish',{id:job.id,reviewed:true}));if(job.status==='published'){$('import-review-form').hidden=true;setImportStep('publish');finishProjectImport(job);}}
    else importMessage('草稿已保存，文件列表已重新检查。可稍后从“导入草稿与进度”继续。');
  }catch(error){importMessage('保存或发布失败：'+error.message);}finally{importBusy(false);}
}
$('import-save').onclick=()=>void saveImport(false);
$('import-review-form').onsubmit=event=>{event.preventDefault();void saveImport(true);};
function inlineFeedback(id,message,error=false){const target=$(id);target.textContent=message;target.hidden=!message;target.classList.toggle('error',error);}
function lines(value){return value.split(/\r?\n/).map(item=>item.trim()).filter(Boolean);}
function valueText(value){return typeof value==='string'?value:JSON.stringify(value);}
function parseValue(text){try{return JSON.parse(text);}catch{return text;}}
function editField(labelText,value,onChange,options={}){
  const label=node('label',labelText),input=node(options.rows?'textarea':options.choices?'select':'input');
  if(options.choices)for(const [value,text] of options.choices){const option=node('option',text);option.value=value;input.append(option);}
  if(options.rows)input.rows=options.rows;else if(!options.choices)input.type=options.type||'text';
  input.value=value??'';input.setAttribute('aria-label',labelText);if(options.placeholder)input.placeholder=options.placeholder;
  const update=report=>{try{onChange(input.value,input);input.setCustomValidity('');}catch(error){input.setCustomValidity(error.message);if(report)input.reportValidity();}};
  input.onchange=()=>update(true);
  if(!options.choices)input.oninput=()=>update(false);
  label.append(input);return label;
}
function smallButton(text,action,danger=false){const button=node('button',text,'subtle'+(danger?' danger-text':''));button.type='button';button.onclick=action;return button;}
async function deleteProject(project,button){
  if(!await askDialog({title:`删除“${project.name}”`,message:'项目将从管理界面移除，并清理本机及已部署算力机上的导入副本、该项目容器和缓存，释放磁盘空间。\n\n导入前的原始文件、实验历史与结果保留。离线机器会在重新连接后清理。正在运行的关联实验需要先停止。',confirmLabel:'删除项目',danger:true}))return;
  button.disabled=true;
  try{const result=await api('/api/projects/delete',{digest:project.digest});notify(result.cleanup_pending?'项目已移除。部署副本正在清理，可在下方“部署清理进度”查看。':'项目已移除，部署副本已清理。');$('project-run-form').hidden=true;await refresh();$('project-cleanups').open=true;}
  catch(error){notify('删除失败：'+error.message);}finally{button.disabled=false;}
}
function renderProjectCleanups(){
  const items=state.project_deletions||[];$('project-cleanups').hidden=!items.length;$('project-cleanup-list').replaceChildren();
  const labels={delete_pending:'等待节点连接并清理',deleting:'正在清理部署副本',deleted:'已清理',delete_failed:'清理失败'};
  for(const project of items){const row=node('div',undefined,'cleanup-row');row.append(node('strong',project.name));
    if(project.auto_archived){
      row.append(node('p','项目包已自动归档。恢复后可重新部署。','muted'));
      const restore=smallButton('恢复项目',async()=>{restore.disabled=true;try{await api('/api/projects/restore',{digest:project.digest});await refresh();notify('项目已恢复，可以重新部署。');}catch(error){notify(error.message);}finally{restore.disabled=false;}});
      restore.disabled=items.some(item=>item.bundle_id===project.bundle_id&&item.deployments?.some(deployment=>deployment.status!=='deleted'));
      row.append(restore);
    }
    for(const deployment of project.deployments||[])row.append(node('p',`${deployment.node_id} · ${labels[deployment.status]||deployment.status}${deployment.detail?' · '+deployment.detail:''}`,'muted'));
    const cleanupError=project.controller_cleanup_error||project.cleanup_error;
    if(cleanupError)row.append(node('p','管理端清理失败：'+cleanupError,'inline-feedback error'));
    else if(!project.auto_archived&&!(project.deployments||[]).length)row.append(node('p','管理端项目包已清理，无节点部署。','muted'));
    if(cleanupError||project.deployments?.some(item=>item.status==='delete_failed'))row.append(smallButton('重试清理',async()=>{try{await api('/api/projects/delete',{digest:project.digest,retry:true});await refresh();}catch(error){notify(error.message);}}));
    $('project-cleanup-list').append(row);
  }
}
function renderScheduling(id,scheduling={mode:'auto'},priority=0,planning,spec){
  const container=$(id);container.replaceChildren(node('h3','算力分配'));
  const controls=node('div',undefined,'form-grid'),modeLabel=editField('分配方式',scheduling.mode||'auto',()=>updateMode(),{choices:[['auto','自动 · 根据环境、资源与负载分配'],['assisted','半自动 · 限定候选与节点偏好'],['manual','手动 · 指定一台算力机']]}),mode=modeLabel.querySelector('select');mode.dataset.control='mode';
  const priorityLabel=editField('队列优先级（数字越大越优先）',priority,()=>{},{type:'number'}),priorityInput=priorityLabel.querySelector('input');priorityInput.min=-100;priorityInput.max=100;priorityInput.step=1;priorityInput.dataset.control='priority';controls.append(modeLabel,priorityLabel);container.append(controls);
  const manualLabel=editField('指定算力机',scheduling.node_ids?.[0]||'',()=>{},{choices:[['','请选择节点'],...(state.nodes||[]).map(worker=>[worker.id,worker.id+(timingNow()-worker.last_seen<=45?' · 在线':' · 离线')])]}),manual=manualLabel.querySelector('select');manual.dataset.control='manual';
  const choices=node('div',undefined,'node-choices');choices.append(node('p','候选算力机（不勾选表示所有兼容节点）','muted'));
  for(const worker of state.nodes||[]){const label=node('label',undefined,'checkbox-label'),check=node('input');check.type='checkbox';check.value=worker.id;check.checked=(scheduling.node_ids||[]).includes(worker.id);check.dataset.control='candidate';label.append(check,node('span',worker.id+' · '+((worker.snapshot?.gpus||[]).map(g=>g.name).join(' / ')||'CPU')));choices.append(label);}
  const preferredLabel=editField('优先节点顺序（每行一个节点名称）',(scheduling.preferred_node_ids||[]).join('\n'),()=>{},{rows:2}),preferred=preferredLabel.querySelector('textarea');preferred.dataset.control='preferred';
  const gpuDetails=node('details',undefined,'scheduling-gpus');gpuDetails.append(node('summary','可选：限定 GPU'));
  for(const worker of state.nodes||[])for(const gpu of worker.snapshot?.gpus||[]){const label=node('label',undefined,'checkbox-label'),check=node('input');check.type='checkbox';check.value=gpu.uuid;check.checked=(scheduling.gpu_uuids||[]).includes(gpu.uuid);check.dataset.control='gpu';label.append(check,node('span',`${worker.id} · ${gpu.name} · ${gpu.uuid}`));gpuDetails.append(label);}
  if(gpuDetails.children.length===1)gpuDetails.append(node('p','节点暂未报告可用 GPU。','muted'));
  container.append(manualLabel,choices,preferredLabel,gpuDetails,node('p','调度始终检查项目环境、数据、空闲显存和节点策略；暂时没有合适资源时自动排队。优先级不会抢占已运行实验。','muted'));
  function updateMode(){
    manualLabel.hidden=mode.value!=='manual';manual.disabled=manualLabel.hidden;choices.hidden=mode.value!=='assisted';preferredLabel.hidden=mode.value!=='assisted';
    const note=container.querySelector('[data-recovery-note]');
    if(note){
      const fixedNode=mode.value==='manual'||mode.value==='assisted'&&choices.querySelectorAll('[data-control="candidate"]:checked').length===1;
      const gpuLocked=!!gpuDetails.querySelector('[data-control="gpu"]:checked');
      const projectRestart=spec?.project_bundle_id&&spec.resume_supported===false&&spec.result_delivery?.mode==='lightweight';
      note.textContent=projectRestart&&(fixedNode||gpuLocked)?'首次分配按所选设备执行。可安全换卡的项目默认允许失联后换机重跑，请在预览中核对备用节点。':
        fixedNode?'当前只允许一台算力机。选半自动并填写优先节点，可让备用节点接手。':
        gpuLocked?'接管节点也必须有一张列入允许范围的显卡。':'';
    }
  }
  if(globalThis.ExLabCompute)ExLabCompute.renderPlanning(container,planning,node,spec);
  choices.onchange=updateMode;gpuDetails.onchange=updateMode;updateMode();
}
function readScheduling(id){
  const container=$(id),get=name=>container.querySelector('[data-control="'+name+'"]'),mode=get('mode').value,priority=Number(get('priority').value);
  const scheduling={mode,node_ids:mode==='manual'?[get('manual').value]:mode==='assisted'?[...container.querySelectorAll('[data-control="candidate"]:checked')].map(input=>input.value):[],preferred_node_ids:mode==='assisted'?lines(get('preferred').value):[],gpu_uuids:[...container.querySelectorAll('[data-control="gpu"]:checked')].map(input=>input.value)};
  if(mode==='manual'&&!scheduling.node_ids[0])throw new Error('手动分配需要选择一台算力机。');
  if(!Number.isInteger(priority)||priority<-100||priority>100)throw new Error('优先级应为 -100 到 100 的整数。');
  const result={scheduling,priority};if(globalThis.ExLabCompute){const planning=ExLabCompute.readPlanning(container);if(planning!==undefined)result.planning=planning;}return result;
}
function applyScheduling(spec,options){spec.scheduling=options.scheduling;spec.priority=options.priority;if(options.planning!==undefined)spec.planning=options.planning;}

function renderImportEditors(){
  $('import-command').value=(importDraft.harness.command||[]).join('\n');renderParameterDefinitions();renderImportAssets();renderMetricRules();
  aiSuggestion=null;$('import-ai-preview').hidden=true;
}
$('import-command').oninput=()=>{importDraft.harness.command=lines($('import-command').value);$('import-command-preview').textContent=importDraft.harness.command.join(' ');draftChanged();};
function renderImportAssets(){
  const assets=importDraft.project.assets||{};$('import-assets').replaceChildren();
  for(const [alias,asset] of Object.entries(assets)){const box=node('div',undefined,'asset-group'),heading=node('div',undefined,'section-title');heading.append(node('h4','数据资源 · '+alias),smallButton('移除目录',()=>{delete assets[alias];renderImportAssets();draftChanged();},true));box.append(heading);
    const fields=node('div',undefined,'form-grid');fields.append(editField('本机数据目录',asset.path,value=>{asset.path=value;draftChanged();}),editField('包含文件（每行一个文件名或通配符）',(asset.include||['**/*']).join('\n'),value=>{asset.include=lines(value);draftChanged();},{rows:2}));fields.children[0].children[0].required=true;
    box.append(fields,node('p',`参数中可填写 {assets.${alias}}，运行时替换为部署后的数据路径。`,'muted'));$('import-assets').append(box);
  }
  if(!Object.keys(assets).length)$('import-assets').append(node('p','点击“添加数据目录”，填写需要一同分发的数据路径。项目内部已包含的数据可以直接使用。','muted'));
}
$('import-add-asset').onclick=()=>{const assets=importDraft.project.assets||={};let name='dataset',index=2;while(name in assets)name='dataset'+index++;assets[name]={path:'',include:['**/*']};renderImportAssets();draftChanged();};
function renderParameterDefinitions(){
  const harness=importDraft.harness;harness.parameters||={};harness.fixed_params||={};harness.bindings||=[];
  $('import-parameter-definitions').replaceChildren();
  for(const originalKey of new Set([...Object.keys(harness.parameters),...Object.keys(harness.fixed_params)])){
    let key=originalKey;const fixed=Object.hasOwn(harness.fixed_params,key),definition=harness.parameters[key]||{},binding=harness.bindings.find(item=>item.param===key),box=node('div',undefined,'editor-row'),fields=node('div',undefined,'form-grid parameter-definition-grid');
    fields.append(editField('参数名',key,value=>{if(!/^[A-Za-z_][A-Za-z0-9_]*$/.test(value))throw new Error('参数名使用字母、数字与下划线');if(value===key)return;if(value in harness.parameters||value in harness.fixed_params)throw new Error('参数名已经存在');const map=fixed?harness.fixed_params:harness.parameters;map[value]=map[key];delete map[key];for(const item of harness.bindings)if(item.param===key)item.param=value;for(const experiment of importDraft.experiments)if(key in experiment.params){experiment.params[value]=experiment.params[key];delete experiment.params[key];}key=value;renderImportExperiment();renderFixedParameters();draftChanged();}),
      editField('命令行选项',binding?.flag||'',value=>{if(value&&!value.startsWith('-'))throw new Error('命令行选项应以 - 或 -- 开头');const existing=harness.bindings.find(item=>item.param===key);harness.bindings=harness.bindings.filter(item=>item.param!==key);if(value)harness.bindings.push({...existing,param:key,flag:value,mode:existing?.mode||'value'});draftChanged();}),
      editField('参数类型',definition.type||(typeof harness.fixed_params[key]==='number'?'number':'string'),value=>{if(!fixed)harness.parameters[key].type=value;const current=fixed?harness.fixed_params[key]:importDraft.experiments[importExperimentIndex].params[key];let converted=value==='boolean'?(current===true||current==='true'):['integer','number'].includes(value)?Number(current):String(current??'');if(typeof converted==='number'&&!Number.isFinite(converted))converted=0;if(fixed)harness.fixed_params[key]=converted;else{harness.parameters[key].default=converted;for(const experiment of importDraft.experiments)experiment.params[key]=converted;}renderImportExperiment();renderFixedParameters();draftChanged();},{choices:[['string','文本'],['integer','整数'],['number','小数'],['boolean','布尔值']]}),
      editField('传参方式',binding?.mode||'value',value=>{const current=harness.bindings.find(item=>item.param===key);if(current)current.mode=value;draftChanged();},{choices:[['value','选项 + 值'],['store_true','为真时传入开关'],['store_false','为假时传入开关']]}));
    const actions=node('div',undefined,'actions compact');actions.append(node('span',fixed?'固定参数':'每次实验可修改','badge'),smallButton(fixed?'改为实验参数':'设为固定参数',()=>{
      const value=fixed?harness.fixed_params[key]:importDraft.experiments[importExperimentIndex].params[key]??definition.default??'';
      if(fixed){if(typeof value==='string'&&/\{(?:assets|env|output)/.test(value)){inlineFeedback('import-json-feedback','此固定参数包含运行时路径或 GPU 占位符。请保留固定参数；可在路径中使用 {params.dataset}，再添加 dataset 实验参数来切换数据集。',true);$('import-json-feedback').closest('details').open=true;return;}harness.parameters[key]={type:typeof value==='number'?'number':typeof value==='boolean'?'boolean':'string',default:value};delete harness.fixed_params[key];for(const experiment of importDraft.experiments)experiment.params[key]=value;}
      else{harness.fixed_params[key]=value;delete harness.parameters[key];for(const experiment of importDraft.experiments)delete experiment.params[key];}
      renderParameterDefinitions();renderImportExperiment();renderFixedParameters();draftChanged();
    }),smallButton('删除参数',()=>{delete harness.parameters[key];delete harness.fixed_params[key];harness.bindings=harness.bindings.filter(item=>item.param!==key);for(const experiment of importDraft.experiments)delete experiment.params[key];renderParameterDefinitions();renderImportExperiment();renderFixedParameters();draftChanged();},true));
    box.append(fields,actions);$('import-parameter-definitions').append(box);
  }
}
function renderFixedParameters(){const harness=importDraft.harness;objectFields($('import-fixed-fields'),harness.fixed_params,(key,value)=>{harness.fixed_params[key]=value;draftChanged();});}
$('import-add-parameter').onclick=()=>{const harness=importDraft.harness;let key='new_parameter',count=2;while(key in harness.parameters||key in harness.fixed_params)key='new_parameter_'+count++;harness.parameters[key]={type:'string',default:''};harness.bindings.push({param:key,flag:'--'+key,mode:'value'});for(const experiment of importDraft.experiments)experiment.params[key]='';renderParameterDefinitions();renderImportExperiment();draftChanged();};
function metricTemplate(template){
  const expression=/\{([A-Za-z_][A-Za-z0-9_]*)\}/g,groups=[],chunks=[];let start=0,match;
  const escape=text=>text.replace(/[.*+?^${}()|[\]\\]/g,'\\$&').replace(/\s+/g,'\\s*');
  while((match=expression.exec(template))){const key=match[1];if(groups.includes(key))throw new Error('模板中的指标名不能重复：'+key);groups.push(key);chunks.push(escape(template.slice(start,match.index)),key==='step'?'(?P<step>\\d+)':`(?P<${key}>[-+]?(?:\\d*\\.\\d+|\\d+\\.?\\d*)(?:[eE][-+]?\\d+)?)`);start=match.index+match[0].length;}
  chunks.push(escape(template.slice(start)));if(!groups.includes('step')||groups.length<2)throw new Error('模板至少需要 {step} 和一个指标，例如 {loss}。');
  return {pattern:chunks.join(''),step:'step',values:Object.fromEntries(groups.filter(key=>key!=='step').map(key=>[key,key]))};
}
function renderMetricRules(){
  const rules=importDraft.harness.metrics||=[];$('import-metric-rules').replaceChildren();
  rules.forEach((rule,index)=>{const box=node('div',undefined,'editor-row'),header=node('div',undefined,'section-title');header.append(node('strong','规则 '+(index+1)),smallButton('删除规则',()=>{rules.splice(index,1);renderMetricRules();draftChanged();},true));box.append(header);
    const sourceFields=node('div',undefined,'form-grid');sourceFields.append(editField('日志来源',rule.stream||'stdout',value=>{rule.stream=value;if(value==='file')rule.path||='*.log';renderMetricRules();draftChanged();},{choices:[['stdout','标准输出'],['stderr','错误输出'],['file','结果目录中的日志文件']]}));
    if(rule.stream==='file')sourceFields.append(editField('日志相对路径 / 通配符',rule.path||'*.log',value=>{rule.path=value;draftChanged();}));box.append(sourceFields);
    if(rule.template!==undefined)box.append(editField('日志模板',rule.template,value=>{const compiled=metricTemplate(value);Object.assign(rule,compiled,{template:value});draftChanged();},{rows:2}));
    const advanced=node('details',undefined,'metric-regex');advanced.open=rule.template===undefined;advanced.append(node('summary','正则表达式与指标映射'));
    advanced.append(editField('Python 正则表达式',rule.pattern,value=>{rule.pattern=value;delete rule.template;draftChanged();},{rows:3}),editField('轮次捕获组',rule.step||'step',value=>{rule.step=value;draftChanged();}),editField('指标名 = 捕获组（每行一个）',Object.entries(rule.values||{}).map(([key,value])=>key+' = '+value).join('\n'),value=>{const entries=lines(value).map(line=>{const split=line.indexOf('=');if(split<1)throw new Error('格式应为 loss = loss');return [line.slice(0,split).trim(),line.slice(split+1).trim()];});rule.values=Object.fromEntries(entries);draftChanged();},{rows:2}));box.append(advanced);$('import-metric-rules').append(box);
  });
  if(!rules.length)$('import-metric-rules').append(node('p','还没有指标规则。添加与算法输出相符的模板后，即可显示监控曲线。','muted'));
}
function addMetricRule(template){const rule={stream:'stdout',template,...metricTemplate(template)};(importDraft.harness.metrics||=[]).push(rule);renderMetricRules();draftChanged();}
$('import-metric-simple').onclick=()=>addMetricRule('epoch: {step}, loss: {loss}');
$('import-metric-sasrec').onclick=()=>addMetricRule('epoch:{step}, time: {seconds}(s), valid (NDCG: {valid_ndcg}, HR: {valid_hr}), test (NDCG: {test_ndcg}, HR: {test_hr})');
$('import-metric-add').onclick=()=>addMetricRule('step={step} loss={loss}');
$('import-metric-test').onclick=async()=>{const button=$('import-metric-test');button.disabled=true;try{const data=await api('/api/local/imports/test-metrics',{metrics:importDraft.harness.metrics||[],sample_log:$('import-sample-log').value});inlineFeedback('import-metric-feedback',(data.matches||[]).length?'匹配成功：'+data.matches.map(item=>`规则 ${item.rule+1} · step ${item.step} · ${Object.entries(item.values).map(([k,v])=>k+' = '+v).join('，')}`).join('\n'):'没有匹配到指标，请调整模板，使标点和文本与日志一致。');if(data.warnings?.length)$('import-metric-feedback').textContent+='\n'+data.warnings.join('\n');}catch(error){inlineFeedback('import-metric-feedback',error.message,true);}finally{button.disabled=false;}};

let aiSuggestion=null;
async function loadAISettings(){try{const settings=await api('/api/ai/settings');$('ai-enabled').checked=!!settings.enabled;if($('ai-api-mode'))$('ai-api-mode').value=settings.api_mode||'chat_completions';$('ai-base-url').value=settings.base_url;$('ai-model').value=settings.model;$('ai-api-key').value='';$('ai-clear-key').checked=false;$('ai-key-status').textContent=settings.has_api_key?'已有密钥，留空保留。密钥只保存在管理端，不会回显。':'尚未配置密钥。';}catch(error){inlineFeedback('ai-settings-feedback',error.message,true);}}
async function saveAISettings(test=false){if(!$('ai-settings-form').reportValidity())return;$('ai-save').disabled=true;$('ai-test').disabled=true;try{await api('/api/ai/settings',{enabled:$('ai-enabled').checked,api_mode:$('ai-api-mode')?.value||'chat_completions',base_url:$('ai-base-url').value.trim(),model:$('ai-model').value.trim(),api_key:$('ai-api-key').value.trim(),clear_api_key:$('ai-clear-key').checked});await loadAISettings();inlineFeedback('ai-settings-feedback',test?'正在测试连接…':'设置已保存。');if(test){const result=await api('/api/ai/test',{});inlineFeedback('ai-settings-feedback',result.message||'AI 服务连接成功。');}}catch(error){inlineFeedback('ai-settings-feedback',error.message,true);}finally{$('ai-save').disabled=false;$('ai-test').disabled=false;}}
$('ai-settings-form').onsubmit=event=>{event.preventDefault();void saveAISettings();};$('ai-test').onclick=()=>void saveAISettings(true);
$('import-ai-assist').onclick=async()=>{
  if(importJsonDirty){inlineFeedback('import-ai-feedback','请先应用 JSON 修改，让模型使用当前配置。',true);return;}
  importBusy(true);aiSuggestion=null;$('import-ai-preview').hidden=true;inlineFeedback('import-ai-feedback','正在分析入口与配置，通常需要数十秒…');
  try{const result=await api('/api/local/imports/assist',{id:importJob.id,project:importDraft.project,harness:importDraft.harness,experiments:importDraft.experiments,instructions:$('import-ai-instructions').value,sample_log:$('import-sample-log').value,include_source:$('import-ai-source').checked});aiSuggestion=result;$('import-ai-summary').textContent=result.summary||'建议已生成，请检查修改内容。';$('import-ai-warnings').replaceChildren(...(result.warnings||[]).map(text=>node('li',text)));$('import-ai-changes').replaceChildren(...(result.changes||[]).map(change=>{const item=node('details'),summary=node('summary',change.path);item.append(summary,node('pre','修改前\n'+JSON.stringify(change.before,null,2)+'\n\n修改后\n'+JSON.stringify(change.after,null,2)));return item;}));$('import-ai-preview').hidden=false;inlineFeedback('import-ai-feedback','建议已生成，尚未应用。');}
  catch(error){inlineFeedback('import-ai-feedback','分析失败：'+error.message,true);}finally{importBusy(false);}
};
$('import-ai-apply').onclick=()=>{if(!aiSuggestion)return;const suggestion=aiSuggestion;renderImportDraft({...importDraft,...suggestion.draft});inlineFeedback('import-ai-feedback','建议已应用到草稿。请核对参数、数据和指标，保存后再发布。');};

let matrixDraft=null,matrixTemplates=[],matrixAxes=[],matrixResultId=null,matrixLoading=false,matrixEditorBusy=false;
let matrixTemplateDrafts=new Map(),matrixTemplateKey='current';
const matrixStartRequests=new Map(),matrixPendingLaunches=new Map(),matrixStartsInFlight=new Set();
function availableTemplates(){
  const result=[],seen=new Set();for(const worker of state.nodes||[])for(const template of worker.snapshot?.task_templates||[]){
    if(!template.project_id)continue;
    const project=(state.projects||[]).find(item=>item.project_id===template.project_id&&(!template.project_bundle_id||item.bundle_id===template.project_bundle_id));if(!project)continue;
    const key=JSON.stringify([template.project_id,template.project_bundle_id,template.name,template.params]);if(seen.has(key))continue;seen.add(key);result.push({label:project.name+' · '+template.name,spec:copy(template)});
  }return result;
}
async function loadMatrices(){
  if(matrixLoading)return;matrixLoading=true;
  try{const result=await api('/api/matrices');matrixRecords=result.matrices||[];renderMatrices();
  }catch(error){notify('读取矩阵失败：'+error.message);}finally{matrixLoading=false;}
}
function renderMatrices(){
    const scrollTop=$('matrices-scroll').scrollTop,records=filteredMatrices();$('matrix-list').replaceChildren();
    for(const matrix of pageRecords(records,'matrices')){const row=node('div',undefined,'matrix-card'),heading=node('div',undefined,'section-title'),label=node('div');label.append(node('h3',matrix.name),node('p',`${matrix.count} 个组合 · 已提交 ${matrix.job_count} 次实验 · 修订 ${matrix.revision}`,'muted'),node('p','创建于 '+formatTimestamp(matrix.created),'record-time'));heading.append(label);row.append(heading,recordTagButtons('matrix',matrix));
      if(matrix.description)row.append(node('p',matrix.description,'muted'));const badges=node('div',undefined,'actions');for(const [status,count] of Object.entries(matrix.states||{}))badges.append(node('span',`${names[status]||status} ${count}`,'badge '+status));row.append(badges);
      const actions=node('div',undefined,'actions');actions.append(smallButton('编辑',async()=>{try{openMatrix(await api('/api/matrices/item?id='+encodeURIComponent(matrix.id)));}catch(error){notify(error.message);}}),smallButton('一键启动',event=>void startMatrix(matrix,event.currentTarget)),smallButton('查看结果',()=>void showMatrixResults(matrix.id)),smallButton('导出 Markdown',()=>download('/api/matrices/report.md?id='+encodeURIComponent(matrix.id),matrix.name+'.md')),smallButton('删除矩阵',async()=>{if(!await askDialog({title:`删除矩阵“${matrix.name}”`,message:'历史实验与结果会保留。',confirmLabel:'删除矩阵',danger:true}))return;try{await api('/api/matrices/delete',{id:matrix.id});if(matrixDraft?.id===matrix.id){matrixDraft=null;$('matrix-form').hidden=true;}if(matrixResultId===matrix.id)$('matrix-result').hidden=true;await loadMatrices();}catch(error){notify('删除失败：'+error.message);}},true));row.append(actions);$('matrix-list').append(row);
    }
    if(!records.length)$('matrix-list').append(node('p',matrixRecords.length?'没有匹配的矩阵，请调整关键词或标签筛选。':'尚无实验矩阵。导入并部署算法后，新建一个矩阵，添加数据集和参数即可批量运行。','empty-state'));
    $('matrices-scroll').scrollTop=scrollTop;
}
function matrixPayload(){
  if(!matrixDraft?.spec)throw new Error('请选择已部署项目的实验配置，或导入一份矩阵配置文件。');
  const name=$('matrix-name').value.trim();if(!name)throw new Error('请填写矩阵名称。');
  const grid={};for(const axis of matrixAxes){if(!axis.key.trim())throw new Error('请填写每个参数维度的名称。');if(axis.key in grid)throw new Error('参数维度重复：'+axis.key);const values=lines(axis.text);if(!values.length)throw new Error('参数 '+axis.key+' 至少需要一个候选值。');grid[axis.key]=values.map(value=>axis.type==='string'?value:parseValue(value));}
  const payload={name,description:$('matrix-description').value.trim(),spec:copy(matrixDraft.spec),datasets:copy(matrixDraft.datasets||[]),grid,...readScheduling('matrix-scheduling')};
  payload.spec.resources=readTaskResources('matrix-resources',payload.spec.resources);
  if(matrixDraft.tag_ids)payload.tag_ids=[...matrixDraft.tag_ids];
  if(matrixDraft.id){payload.id=matrixDraft.id;payload.revision=matrixDraft.revision;}
  return payload;
}
function openMatrix(definition){
  matrixTemplates=availableTemplates();matrixDraft=definition?copy(definition):{name:'',description:'',spec:matrixTemplates[0]?copy(matrixTemplates[0].spec):null,datasets:[],grid:{}};
  matrixTemplateDrafts=new Map();matrixTemplateKey='current';
  matrixDraft.datasets=(matrixDraft.datasets||[]).map(dataset=>({...dataset,params:dataset.params||{}}));matrixDraft.grid||={};
  matrixDraft.tag_ids||=(matrixDraft.tags||[]).map(tag=>tag.id);renderDraftTags('matrix-tags',()=>matrixDraft.tag_ids,values=>matrixDraft.tag_ids=values);
  if(!definition&&matrixDraft.spec)matrixDraft.spec.scheduling={mode:'auto'};
  $('matrix-editor-title').textContent=matrixDraft.id?'编辑实验矩阵':'新建实验矩阵';$('matrix-name').value=matrixDraft.name||'';$('matrix-description').value=matrixDraft.description||'';$('matrix-name').maxLength=160;
  const select=$('matrix-template');select.replaceChildren();if(matrixDraft.spec){const current=node('option','当前配置 · '+matrixDraft.spec.name);current.value='current';select.append(current);}
  for(const [index,item] of matrixTemplates.entries()){const option=node('option',item.label);option.value=String(index);select.append(option);}
  if(!select.children.length){const option=node('option','先导入并部署算法项目，等待节点报告实验配置');option.value='';select.append(option);}
  matrixAxes=Object.entries(matrixDraft.grid||{}).map(([key,values])=>({key,text:values.map(valueText).join('\n'),type:values.every(value=>typeof value==='string')?'string':'auto'}));
  renderMatrixParameters();renderMatrixDatasets();renderMatrixAxes();renderScheduling('matrix-scheduling',matrixDraft.scheduling||matrixDraft.spec?.scheduling||{mode:'auto'},matrixDraft.priority??matrixDraft.spec?.priority??0,matrixDraft.spec?.planning,matrixDraft.spec);
  $('matrix-preview-result').hidden=true;inlineFeedback('matrix-feedback','');$('matrix-form').hidden=false;showView('matrices');$('matrix-form').scrollIntoView({behavior:'smooth'});
}
function renderMatrixParameters(){
  if(matrixDraft.spec){objectFields($('matrix-base-params'),matrixDraft.spec.params||{},(key,value)=>{matrixDraft.spec.params[key]=value;});matrixDraft.spec.resources=taskResources(matrixDraft.spec.resources);renderTaskResources('matrix-resources',matrixDraft.spec.resources,(key,value)=>{matrixDraft.spec.resources[key]=value;});}
  else{$('matrix-base-params').replaceChildren(node('p','尚未选择基础配置。','muted'));$('matrix-resources').replaceChildren();delete $('matrix-resources').resourceInputs;}
}
function switchMatrixTemplate(){
  const key=$('matrix-template').value;if(key===matrixTemplateKey)return;
  try{
    if(matrixDraft.spec){matrixDraft.spec.resources=readTaskResources('matrix-resources',matrixDraft.spec.resources);matrixTemplateDrafts.set(matrixTemplateKey,copy(matrixDraft.spec));}
    const spec=matrixTemplateDrafts.get(key)||matrixTemplates[Number(key)]?.spec;if(!spec){$('matrix-template').value=matrixTemplateKey;return;}
    matrixDraft.spec=copy(spec);matrixTemplateKey=key;renderMatrixParameters();
  }catch(error){$('matrix-template').value=matrixTemplateKey;inlineFeedback('matrix-feedback',error.message,true);}
}
$('matrix-template').onchange=switchMatrixTemplate;
function renderDatasetParameters(container,dataset){
  container.replaceChildren();for(const [originalKey,value] of Object.entries(dataset.params||{})){let key=originalKey;const row=node('div',undefined,'dataset-parameter-row');row.append(editField('覆盖参数',key,next=>{if(!next.trim())throw new Error('参数名不能为空');if(next===key)return;if(next in dataset.params)throw new Error('参数已经存在');dataset.params[next]=dataset.params[key];delete dataset.params[key];key=next;}),editField('参数值',valueText(value),(next,input)=>{const base=matrixDraft.spec?.params?.[key];dataset.params[key]=typeof base==='string'?next:parseValue(next);}),smallButton('移除',()=>{delete dataset.params[key];renderDatasetParameters(container,dataset);},true));container.append(row);}
}
function renderMatrixDatasets(){
  $('matrix-datasets').replaceChildren();(matrixDraft.datasets||[]).forEach((dataset,index)=>{const box=node('div',undefined,'editor-row'),heading=node('div',undefined,'section-title');heading.append(node('strong','数据集 '+(index+1)),smallButton('删除数据集',()=>{matrixDraft.datasets.splice(index,1);renderMatrixDatasets();},true));box.append(heading,editField('数据集名称',dataset.name,value=>{dataset.name=value;}));const fields=node('div');renderDatasetParameters(fields,dataset);box.append(fields,smallButton('添加覆盖参数',()=>{let key='dataset',count=2;while(key in dataset.params)key='parameter_'+count++;dataset.params[key]='';renderDatasetParameters(fields,dataset);}));
    const advanced=node('details',undefined,'dataset-assets');advanced.append(node('summary','可选：数据资源标识'),editField('覆盖任务的数据资源列表（每行一个标识；留空保留基础配置）',(dataset.assets||[]).join('\n'),value=>{const values=lines(value);if(values.length)dataset.assets=values;else delete dataset.assets;},{rows:2}));box.append(advanced);$('matrix-datasets').append(box);
  });if(!matrixDraft.datasets?.length)$('matrix-datasets').append(node('p','使用基础配置的数据集。添加多份数据集后，将分别运行全部参数组合。','muted'));
}
function renderMatrixAxes(){
  $('matrix-axes').replaceChildren();matrixAxes.forEach((axis,index)=>{const row=node('div',undefined,'editor-row'),fields=node('div',undefined,'form-grid');fields.append(editField('参数名（如 seed、lr）',axis.key,value=>{axis.key=value.trim();}),editField('候选值类型',axis.type||'auto',value=>{axis.type=value;},{choices:[['auto','自动识别数字 / 布尔 / 文本'],['string','全部按文本处理']]}),editField('候选值（每行一个）',axis.text,value=>{axis.text=value;},{rows:3}));row.append(fields,smallButton('删除维度',()=>{matrixAxes.splice(index,1);renderMatrixAxes();},true));$('matrix-axes').append(row);});
  if(!matrixAxes.length)$('matrix-axes').append(node('p','每个数据集运行一遍基础参数。添加维度可比较不同学习率、随机种子等。','muted'));
}
$('matrix-new').onclick=()=>openMatrix();$('matrix-close').onclick=()=>{$('matrix-form').hidden=true;};
$('matrix-add-dataset').onclick=()=>{const params=matrixDraft.spec?.params||{},key=Object.keys(params).find(name=>['dataset','dataset_name','data_name'].includes(name))||'dataset';matrixDraft.datasets.push({name:'数据集 '+(matrixDraft.datasets.length+1),params:{[key]:params[key]??''}});renderMatrixDatasets();};
$('matrix-add-axis').onclick=()=>{matrixAxes.push({key:'',text:'',type:'auto'});renderMatrixAxes();};
function matrixBusy(busy){matrixEditorBusy=busy;for(const button of $('matrix-form').querySelectorAll('button'))button.disabled=busy;}
async function saveMatrix(start=false){
  if(matrixEditorBusy||!$('matrix-form').reportValidity())return;matrixBusy(true);
  try{const payload=matrixPayload(),fingerprint=JSON.stringify({...payload,id:undefined,revision:undefined}),pending=matrixPendingLaunches.get(matrixDraft.id);let saved;
    if(start&&pending?.fingerprint===fingerprint){saved=pending.matrix;inlineFeedback('matrix-feedback','正在确认上一次启动结果，复用原批次标识…');}
    else{saved=await api('/api/matrices/save',payload);matrixDraft={...matrixDraft,id:saved.id,revision:saved.revision,count:saved.count};$('matrix-editor-title').textContent='编辑实验矩阵';inlineFeedback('matrix-feedback',`矩阵已保存 · ${saved.count} 个组合。`);if(start)matrixPendingLaunches.set(saved.id,{fingerprint,matrix:saved});await loadMatrices();}
    if(start)await startMatrix(saved);}
  catch(error){inlineFeedback('matrix-feedback','保存失败：'+error.message,true);}finally{matrixBusy(false);}
}
$('matrix-form').onsubmit=event=>{event.preventDefault();void saveMatrix();};$('matrix-save-start').onclick=()=>void saveMatrix(true);
$('matrix-preview').onclick=async()=>{if(!$('matrix-form').reportValidity())return;matrixBusy(true);try{const data=await api('/api/matrices/preview',matrixPayload()),container=$('matrix-preview-result');container.replaceChildren(node('h3',`预计启动 ${data.count} 次实验`));for(const warning of data.warnings||[])container.append(node('p',warning,'review-notes'));
  const table=node('table'),head=node('thead'),heading=node('tr');for(const text of ['实验 / 数据集','参数','预计算力','故障转移'])heading.append(node('th',text));head.append(heading);table.append(head);const body=node('tbody');(data.specs||[]).forEach((spec,index)=>{const row=node('tr'),allocation=data.allocations?.[index];row.append(node('td',spec.name),node('td',Object.entries(spec.params||{}).map(([key,value])=>key+'='+valueText(value)).join(' · ')),node('td',allocation?.node_id||'等待资源'),node('td',globalThis.ExLabCompute?.recoveryText(allocation?.recovery)||''));row.title=allocation?.reason||'';body.append(row);});table.append(body);const wrap=node('div',undefined,'table-wrap');wrap.append(table);container.append(wrap,node('p','这是当前资源快照下的预估；实际启动时会重新检查节点与资源。','muted'));container.hidden=false;inlineFeedback('matrix-feedback','预览完成，确认组合后即可保存并启动。');}
  catch(error){inlineFeedback('matrix-feedback','预览失败：'+error.message,true);}finally{matrixBusy(false);}};
async function startMatrix(matrix,button){
  if(matrixStartsInFlight.has(matrix.id))return;matrixStartsInFlight.add(matrix.id);
  if(button)button.disabled=true;const key=matrix.id+':'+matrix.revision,request=matrixStartRequests.get(key)||requestId();matrixStartRequests.set(key,request);
  try{let result;
    try{result=await api('/api/matrices/start',{id:matrix.id,revision:matrix.revision,request_id:request});}
    catch(error){inlineFeedback('matrix-feedback','启动未确认：'+error.message,true);notify('矩阵启动结果未确认：'+error.message+' 重试将复用本次提交标识，避免重复创建。');return;}
    matrixStartRequests.delete(key);if(matrixPendingLaunches.get(matrix.id)?.matrix.revision===matrix.revision)matrixPendingLaunches.delete(matrix.id);
    notify(`矩阵“${matrix.name}”已启动，${result.ids.length} 次实验已进入队列。`);inlineFeedback('matrix-feedback',`已启动 ${result.ids.length} 次实验，可在矩阵结果中查看。`);
    try{await refresh();await loadMatrices();await showMatrixResults(matrix.id);}
    catch(error){const message=`矩阵已启动，${result.ids.length} 次实验已进入队列；刷新状态失败：${error.message}。请刷新结果查看进度。`;inlineFeedback('matrix-feedback',message,true);notify(message);}
  }finally{matrixStartsInFlight.delete(matrix.id);if(button)button.disabled=false;}
}
async function showMatrixResults(id,scroll=true){
  try{const matrix=await api('/api/matrices/item?id='+encodeURIComponent(id));
    if(matrixResultId!==id){recordPages['matrix-result'].page=1;$('matrix-result-scroll').scrollTop=0;}
    matrixResultId=id;matrixResultRecords=matrix.jobs||[];$('matrix-result-title').textContent=matrix.name+' · 结果';
    $('matrix-result-summary').textContent=`${matrix.runs?.length||0} 个批次 · ${matrix.job_count} 次实验 · `+Object.entries(matrix.states||{}).map(([status,count])=>`${names[status]||status} ${count}`).join(' · ');
    renderMatrixResultJobs();$('matrix-result-export').onclick=()=>download('/api/matrices/report.md?id='+encodeURIComponent(id),matrix.name+'.md');
    $('matrix-result').hidden=false;if(scroll)$('matrix-result').scrollIntoView({behavior:'smooth'});
  }catch(error){notify('读取矩阵结果失败：'+error.message);}
}
function renderMatrixResultJobs(){
  const scrollTop=$('matrix-result-scroll').scrollTop;
  $('matrix-result-jobs').replaceChildren();
  for(const job of pageRecords(matrixResultRecords,'matrix-result')){
    const row=node('tr'),label=node('td');label.append(node('strong',job.spec.name),node('small',job.spec.dataset_name||''),recordTagButtons('job',job));
    const status=node('td');status.append(node('span',names[job.state]||job.state,'badge '+job.state));
    row.append(label,status,node('td',job.node_id||'等待分配'),node('td',formatTimestamp(job.created),'record-time'),completionCell(job),node('td',Object.entries(job.metrics||{}).filter(([key])=>!['step','time','attempt'].includes(key)).map(([key,value])=>`${key}: ${value}`).join(' · ')||'—'));
    row.onclick=()=>{showView('experiments');void detail(job.id,true);};row.tabIndex=0;
    row.onkeydown=event=>{if(event.target===row&&['Enter',' '].includes(event.key)){event.preventDefault();row.onclick();}};$('matrix-result-jobs').append(row);
  }
  $('matrix-result-scroll').scrollTop=scrollTop;
}
$('matrix-result-refresh').onclick=()=>matrixResultId&&void showMatrixResults(matrixResultId,false);$('matrix-result-close').onclick=()=>{$('matrix-result').hidden=true;matrixResultId=null;};
function downloadContent(text,name,type){const url=URL.createObjectURL(new Blob([text],{type})),link=node('a');link.href=url;link.download=name;link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}
$('matrix-export-config').onclick=()=>{try{const payload=matrixPayload();delete payload.id;delete payload.revision;downloadContent(JSON.stringify(payload,null,2)+'\n',payload.name+'.matrix.json','application/json');inlineFeedback('matrix-feedback','矩阵配置已导出，可再次导入或分享。');}catch(error){inlineFeedback('matrix-feedback',error.message,true);}};
$('matrix-import').onclick=()=>$('matrix-file').click();$('matrix-file').onchange=async event=>{const file=event.target.files[0];if(!file)return;try{if(file.size>2*1024*1024)throw new Error('配置文件不能超过 2 MiB');const value=JSON.parse((await file.text()).replace(/^\uFEFF/,''));if(!value?.spec||!Array.isArray(value.datasets||[])||!value.grid||Array.isArray(value.grid))throw new Error('请选择包含 spec、datasets、grid 的矩阵配置。');delete value.id;delete value.revision;openMatrix(value);inlineFeedback('matrix-feedback','已导入配置，请预览资源与组合，再保存启动。');}catch(error){notify('导入矩阵失败：'+error.message);}finally{event.target.value='';}};
function markdownCell(value){return String(value??'—').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/\|/g,'\\|').replace(/[\r\n]+/g,' ');}
$('export-markdown').onclick=()=>{const jobs=filteredJobs(),keys=[...new Set(jobs.flatMap(job=>Object.keys(job.metrics||{})))].filter(key=>!['step','time','attempt'].includes(key));const headers=['实验','算法','状态','节点',...keys],rows=jobs.map(job=>[job.spec.name,job.spec.algorithm,names[job.state]||job.state,job.node_id||'等待分配',...keys.map(key=>job.metrics?.[key])]);const text=['# 实验结果',`\n导出时间：${new Date().toLocaleString('zh-CN')}；共 ${jobs.length} 次实验。指标为最近一次回传值。\n`,'| '+headers.map(markdownCell).join(' | ')+' |','| '+headers.map(()=>'---').join(' | ')+' |',...rows.map(row=>'| '+row.map(markdownCell).join(' | ')+' |'),'\n## 实验参数\n',...jobs.map(job=>'### '+markdownCell(job.spec.name)+'\n\n```json\n'+JSON.stringify(job.spec.params,null,2).replace(/```/g,'\\u0060\\u0060\\u0060')+'\n```\n')].join('\n');downloadContent(text,'实验结果.md','text/markdown;charset=utf-8');};
initializeRecordTools();initializeNodeTemplateTools();initializeProjectTools();showView(location.hash.slice(1));refresh();
function refreshVisiblePage(){if(document.hidden)return;void refresh();if(token&&currentView==='matrices'){void loadMatrices();if(matrixResultId&&!$('matrix-result').hidden)void showMatrixResults(matrixResultId,false);}}
setInterval(refreshVisiblePage,5000);setInterval(()=>{if(!document.hidden)updateTimers();},1000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden)refreshVisiblePage();});
// Keyboard shortcuts: 1-6 switch views, / focuses the visible search box, ? opens the cheat sheet.
function handleShortcut(event){
  if(event.defaultPrevented||event.ctrlKey||event.metaKey||event.altKey||!token)return;
  const target=event.target,tag=target&&target.tagName;
  if(tag==='INPUT'||tag==='TEXTAREA'||tag==='SELECT'||(target&&target.isContentEditable))return;
  if(document.querySelector('dialog[open]'))return;
  const views=['overview','experiments','matrices','compute','projects','settings'];
  if(event.key>='1'&&event.key<='6'){showView(views[Number(event.key)-1]);return;}
  if(event.key==='/'){const box=document.querySelector('.page-view:not([hidden]) input[type="search"]');if(box){event.preventDefault();box.focus();box.select();}return;}
  if(event.key==='?'){const dialog=$('shortcuts-dialog');if(dialog&&typeof dialog.showModal==='function'){event.preventDefault();dialog.showModal();}}
}
document.addEventListener('keydown',handleShortcut);
if($('shortcuts-open'))$('shortcuts-open').onclick=()=>{const dialog=$('shortcuts-dialog');if(dialog&&typeof dialog.showModal==='function')dialog.showModal();};
if($('shortcuts-close'))$('shortcuts-close').onclick=()=>$('shortcuts-dialog').close();
