/* Availability, execution control and planning never write final result envelopes. */
(function(root){
  'use strict';
  const clone=value=>JSON.parse(JSON.stringify(value));
  const defaults=()=>({revision:0,kind:'shared',mode:'available',until:null,reason:'',require_ac:false,reliability:1,maintenance:[],risk_windows:[]});
  const modeLabels={available:'允许接单',drain:'暂停接单',drain_release:'队列释放资源',stop:'停止实验并暂停接单',release:'停止实验、暂停接单并释放资源'};
  const phaseLabels={available:'允许接单',admission_paused:'已暂停接单 · 实验继续',stopping:'正在保存并停止实验',stopped:'实验已停止 · 接单已暂停',releasing:'资源释放中 · 尚未完成',released:'资源已释放 · 接单已暂停',blocked:'资源释放未完成 · 需要检查'};
  function nodeState(worker){
    const snap=worker.snapshot||{},availability=snap.availability||{},control=snap.compute_control;
    const mode=availability.mode||'available',pending=worker.compute_policy&&worker.compute_policy.revision!==(snap.compute_policy_revision||0);
    const matching=control&&control.policy&&['mode','revision','source','until','reason'].every(key=>(control.policy[key]??null)===(availability[key]??null));
    const host=snap.host_control,hostConfirmed=host?.online&&host.matches,runtime=host?.online?host.runtime?.state:null;
    if(hostConfirmed&&host.phase==='restarting'&&(!runtime||runtime==='starting'))return {label:'正在恢复运行环境',detail:host.detail};
    if(hostConfirmed&&host.phase==='blocked'&&mode!=='release'){
      const label=/WSL.*超时/.test(host.detail)?'WSL 响应超时':host.activation_pending?'恢复接单失败':'运行环境操作未完成';
      return {label,detail:host.detail};
    }
    if(worker.online===false||!snap.host_control?.online&&worker.last_seen!==undefined&&Date.now()/1000-worker.last_seen>=45)
      return {label:'离线 · 当前执行状态未知',detail:matching?'上次回报：'+phaseLabels[control.phase]+'。'+control.detail:'等待 Worker 连接并核验；离线不能视为已释放。'};
    if(runtime==='held')return {label:'在线 · 本机已停用算力',detail:'请在 Windows Worker 上解除本机停用。'};
    if(runtime==='starting')return {label:'正在恢复运行环境',detail:'等待 Docker / WSL 和 Worker 就绪。'};
    if(host?.online&&host.activation_pending&&mode==='available')
      return {label:'等待 Windows 启用资源',detail:'启动请求已保存，等待 Worker 回执。'};
    if((mode==='available'||mode==='drain')&&host?.online&&worker.worker_online===false)
      return {label:'在线 · 资源未启用',detail:runtime==='dormant'?'Windows 控制代理在线，算力运行环境尚未启用。':'Windows 控制代理在线，等待算力 Worker 上线。'};
    if((mode==='available'||mode==='drain')&&snap.runtime_host==='windows'&&snap.docker_available===false)
      return {label:'资源未启用',detail:'Worker 尚未确认 Docker 可用。'};
    if(worker.compute_policy?.mode==='drain_release'&&mode==='drain'&&availability.source==='center'){
      const count=matching&&Number.isInteger(control.active_jobs)?control.active_jobs:null;
      return {label:'队列释放资源 · 等待首个实验结束',detail:(count===null?'等待节点确认暂停接单。':count===0?'正在核实空闲状态。':`正在运行 ${count} 个实验。`)+'首个实验结束后保存并停止其余实验，再释放资源。'};
    }
    if(pending&&!hostConfirmed)return {label:'策略待 Worker 接收',detail:'已保存的策略尚未被 Worker 接收，不能据此确认实验停止或资源释放。'};
    if(matching){
      if(control.phase==='released'&&control.runtime_retained)return {label:'训练已停止 · 运行环境仍保留',detail:control.detail};
      if(control.phase==='released'&&(!control.resources_released||!control.experiments_stopped)||control.phase==='stopped'&&!control.experiments_stopped)
        return {label:'等待 Worker 核验',detail:'停止或资源释放确认不完整。'};
      return {label:worker.mode==='drain'&&mode==='available'?'已暂停接单':phaseLabels[control.phase]||'等待核验',detail:control.detail};
    }
    if(mode==='stop'||mode==='release')return {label:'等待 Worker 核验',detail:'已请求'+modeLabels[mode]+'；尚未收到匹配的执行结果。'+((snap.capabilities||[]).includes('compute-control-v2')?'':'此 Worker 需要升级后才能回传停止与释放核验。')};
    return {label:mode==='drain'||worker.mode==='drain'?'已暂停接单 · 实验继续':'允许接单',detail:availability.reason||''};
  }
  const localTime=seconds=>{if(!seconds)return '';const d=new Date(seconds*1000);return new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().slice(0,16);};
  const readTime=(input,original)=>input.value===localTime(original)?(original??null):input.value?new Date(input.value).getTime()/1000:null;
  function field(node,parent,label,value,type='text'){
    const box=node('label',label),input=node('input');input.type=type;input.value=value??'';box.append(input);parent.append(box);return input;
  }
  function select(node,parent,label,choices,value){
    const box=node('label',label),input=node('select');
    for(const [id,text] of choices){const option=node('option',text);option.value=id;input.append(option);}
    input.value=value;box.append(input);parent.append(box);return input;
  }
  function restrictions(worker){
    const snap=worker.snapshot||{},policies=[['本机',snap.local_compute_policy],['Center',worker.compute_policy]],notes=[],now=Date.now()/1000;
    if(snap.host_control?.online&&snap.host_control.runtime?.state==='held')notes.push('Worker 已在 Windows 本机手动停用。');
    for(const [source,policy] of policies){
      if(!policy)continue;
      if(source==='本机'&&policy.mode&&policy.mode!=='available'&&(policy.until==null||policy.until>now))notes.push('本机也设置了暂停，需要在该节点的“暂停 / 恢复”中恢复。');
      if(policy.require_ac&&snap.ac_power!==true)notes.push(source+'要求接通电源，当前'+(snap.ac_power===false?'未接电源。':'供电状态未知。'));
      for(const window of policy.maintenance||[])if(window.start<=now&&window.end>now)notes.push(source+'正处于维护时间，结束于 '+new Date(window.end*1000).toLocaleString()+'。');
    }
    return [...new Set(notes)];
  }
  function pauseEditor(worker,ctx,preset='pause'){
    const {node,api,refresh,notify}=ctx,snap=worker.snapshot||{},confirmed=(snap.capabilities||[]).includes('compute-control-v2');
    const original={...defaults(),...clone(worker.compute_policy||{})},resuming=preset==='available',runtime=snap.runtime_host==='windows';
    const activateRuntime=resuming&&runtime&&Boolean(snap.host_control?.runtime||worker.worker_online===false||worker.online===false||snap.docker_available===false);
    const supported=(snap.capabilities||[]).includes('dynamic-compute-v1')||activateRuntime;
    const holds=restrictions(worker),centerPaused=worker.mode==='drain'||original.mode!=='available'&&(original.until==null||original.until>Date.now()/1000);
    const dialog=node('dialog',undefined,'workspace-dialog compute-dialog'),form=node('form'),feedback=node('p','','inline-feedback');
    form.append(node('h2',`${worker.display_name||worker.id} · ${resuming?(runtime?'启用资源并接单':'恢复接单'):'暂停节点'}`),node('p','当前：'+nodeState(worker).label,'compute-current'));
    const options=[['drain','只暂停接单','当前实验继续运行，仍会占用资源。'],['drain_release','队列释放资源','立即暂停接单。首个实验结束后保存并停止其余实验，再释放资源。空闲时直接释放。'],['stop','停止当前实验','保存并停止，保留本机任务和环境，之后手动续训。'],['release','停止并释放资源','保存并停止实验；Windows 同时关闭空闲 Docker / WSL，释放内存。可续训的任务交给其他节点。']];
    let selected=resuming?'available':['release','shutdown'].includes(preset)?'release':original.until!=null&&original.until<=Date.now()/1000?'drain':['drain','drain_release','stop','release'].includes(original.mode)?original.mode:'drain';
    if(!confirmed&&selected!=='available')selected='drain';
    const cards=[];
    if(!resuming){
      form.append(node('h3','1. 怎样暂停？'));
      const choices=node('div',undefined,'compute-choices');
      for(const [mode,title,description] of options){
        const card=node('label',undefined,'compute-choice'),input=node('input'),copy=node('span');input.type='radio';input.name='compute-pause-mode';input.value=mode;input.dataset.pauseMode=mode;input.disabled=mode!=='drain'&&!confirmed;
        copy.append(node('strong',title),node('small',description));card.append(input,copy);choices.append(card);cards.push({mode,card,input});
        input.onchange=()=>{selected=mode;update();};
      }
      form.append(choices,node('h3','2. 暂停多久？'));
    }else form.append(node('p',holds.length?(centerPaused?'这里仅解除管理端的手动暂停；以下条件仍会阻止接单。':'管理端没有手动暂停。请先处理下方限制。'):'恢复后可以分配新任务；已经停止的实验需要在实验详情中手动续训。'));
    const duration=resuming?null:select(node,form,'恢复接单时间',[['manual','由我手动恢复'],['60','1 小时后'],['120','2 小时后'],['240','4 小时后'],['custom','指定时间']],preset==='release'?'120':'manual');
    const custom=resuming?null:field(node,form,'选择恢复时间','','datetime-local');
    if(custom)custom.parentElement.hidden=true;
    if(duration){duration.disabled=!supported;duration.onchange=()=>{custom.parentElement.hidden=duration.value!=='custom';update();};}
    const summary=node('p','','compute-preview');form.append(summary);
    if(holds.length){const callout=node('div',undefined,'compute-holds');callout.append(node('strong','恢复接单还需满足'));for(const note of holds)callout.append(node('p',note));form.append(callout);}
    if(!confirmed&&!resuming)form.append(node('p','此节点需要升级 Worker 才能停止实验或核验资源释放；当前可以暂停接单。','muted'));
    const scope=node('p','Windows 需要新版客户端接管运行环境释放，完成后保留轻量控制连接，可在这里恢复。其他容器或会话会明确显示为阻塞；原生 Linux 释放训练容器并保留系统服务。','muted');form.append(scope);
    const actions=node('div',undefined,'actions compute-dialog-actions'),save=node('button'),close=node('button','取消','subtle');close.type='button';close.onclick=()=>dialog.close();actions.append(save,close);form.append(actions,feedback);
    function update(){
      for(const item of cards){item.input.checked=item.mode===selected;item.input.autofocus=item.input.checked;item.card.className='compute-choice'+(item.input.checked?' is-selected':'')+(item.input.disabled?' is-disabled':'');}
      const option=options.find(item=>item[0]===selected);
      save.textContent=resuming?(holds.length?(centerPaused?'解除管理端暂停':'请先满足上方条件'):runtime?'启用 Docker / WSL 并接单':'确认恢复接单'):{drain:'确认暂停接单',drain_release:'确认队列释放资源',stop:'保存并停止实验',release:'停止并释放资源'}[selected];
      save.disabled=resuming&&holds.length>0&&!centerPaused;
      summary.textContent=resuming?(runtime?'Windows 控制代理将启动 Docker / WSL 和 Worker，环境就绪后接单。':'恢复此节点接收新任务，保留电源与维护限制。'):option[2]+(duration.value==='manual'?' 直到你手动恢复。':duration.value==='custom'?' 在指定时间恢复接单。':` ${Number(duration.value)/60} 小时后恢复接单。`);
      summary.hidden=resuming&&holds.length>0;
      if(selected==='drain_release')summary.textContent='缺少可用断点的实验可能中断。'+(duration.value==='manual'?'释放后手动恢复接单。':'若恢复时间先到，将取消队列释放并恢复接单。');
      scope.hidden=!['release','drain_release'].includes(selected);
    }
    update();
    let pending=null;
    form.onsubmit=async event=>{
      event.preventDefault();if(save.disabled||!form.reportValidity())return;
      if(!confirmed&&['stop','release','drain_release'].includes(selected))return;
      const customTime=custom?.value?new Date(custom.value).getTime()/1000:null;
      if(duration?.value==='custom'&&(!Number.isFinite(customTime)||customTime<=Date.now()/1000)){feedback.textContent='请选择晚于现在的恢复时间。';return;}
      const signature=JSON.stringify([selected,duration?.value,custom?.value]);
      if(!pending||pending.signature!==signature){
        const until=resuming||duration.value==='manual'?null:duration.value==='custom'?customTime:Date.now()/1000+Number(duration.value)*60;
        pending={signature,payload:supported?{node_id:worker.id,expected_node_mode:worker.mode||'run',policy:{...original,mode:selected,until,reason:resuming?'':modeLabels[selected]}}:{node_id:worker.id,mode:resuming?'run':'drain',expected_mode:worker.mode||'run'}};
        if(supported&&activateRuntime&&!holds.length)pending.payload.activate_runtime=true;
      }
      save.disabled=true;
      try{await api(supported?'/api/compute-policy':'/api/node-mode',pending.payload);dialog.close();notify(pending.payload.activate_runtime?'已请求 Windows 启用资源，等待 Worker 回执。':resuming?'接单策略已保存。':'暂停请求已发送。');await refresh();}
      catch(error){feedback.textContent='未确认成功：'+error.message+'。可原样重试。';}
      finally{save.disabled=false;}
    };
    dialog.append(form);dialog.addEventListener('close',()=>dialog.remove());document.body.append(dialog);dialog.showModal();
    return dialog;
  }
  function policyEditor(worker,ctx,preset){
    if(preset)return pauseEditor(worker,ctx,'release');
    const {node,api,refresh,notify}=ctx,original={...defaults(),...clone(worker.compute_policy||{})};
    const dialog=node('dialog',undefined,'workspace-dialog'),form=node('form'),feedback=node('p','','inline-feedback');form.append(node('h2',`${worker.display_name||worker.id} · 节点长期设置`),node('p','平时暂停或恢复请使用节点卡片上的“暂停 / 恢复”；这里设置电源条件、维护时间和运行特征。','muted'));
    const controls=node('div',undefined,'form-grid');form.append(controls);
    const kind=select(node,controls,'节点类型',[['stable','常开节点'],['shared','个人主机'],['portable','便携设备']],original.kind);
    const acLabel=node('label',undefined,'checkbox-label'),ac=node('input');ac.type='checkbox';ac.checked=original.require_ac;acLabel.append(ac,node('span','仅在接通电源时提供算力（供电未知时暂停）'));form.append(acLabel);
    const reliability=field(node,controls,'通常可连续运行的可靠度（0–100%，初始估计）',original.reliability*100,'number');reliability.min=0;reliability.max=100;reliability.step=1;
    const maintenance=node('div'),windows=[];form.append(node('h3','维护时间'),maintenance);
    function addWindow(value={}){
      const row=node('div',undefined,'form-grid'),start=field(node,row,'开始',localTime(value.start),'datetime-local'),end=field(node,row,'结束',localTime(value.end),'datetime-local'),why=field(node,row,'维护说明',value.reason||'维护');
      const remove=node('button','移除','subtle');remove.type='button';const entry={row,start,end,why,original:value};remove.onclick=()=>{row.remove();windows.splice(windows.indexOf(entry),1);};row.append(remove);windows.push(entry);maintenance.append(row);
    }
    for(const window of original.maintenance)addWindow(window);
    const add=node('button','添加维护时间','subtle');add.type='button';add.onclick=()=>addWindow();form.append(add);
    const risks=node('div'),riskRows=[];form.append(node('h3','每日中断风险'),risks);
    function addRisk(value={window:'22:00-08:00',risk:0.5}){
      const row=node('div',undefined,'form-grid'),window=field(node,row,'风险时段（HH:MM-HH:MM）',value.window),risk=field(node,row,'中断风险（%）',value.risk*100,'number');risk.min=0;risk.max=100;
      const remove=node('button','移除','subtle');remove.type='button';const entry={row,window,risk};remove.onclick=()=>{row.remove();riskRows.splice(riskRows.indexOf(entry),1);};row.append(remove);riskRows.push(entry);risks.append(row);
    }
    for(const risk of original.risk_windows)addRisk(risk);
    const addRiskButton=node('button','添加风险时段','subtle');addRiskButton.type='button';addRiskButton.onclick=()=>addRisk();form.append(addRiskButton);
    const save=node('button','保存长期设置'),close=node('button','关闭','subtle'),actions=node('div',undefined,'actions');close.type='button';close.onclick=()=>dialog.close();actions.append(save,close);form.append(actions,feedback);
    let revision=original.revision;
    form.onsubmit=async event=>{
      event.preventDefault();if(save.disabled||!form.reportValidity())return;
      const policy={...original,revision,kind:kind.value,require_ac:ac.checked,reliability:Number(reliability.value)/100,
        maintenance:windows.map(x=>({start:readTime(x.start,x.original.start),end:readTime(x.end,x.original.end),reason:x.why.value})),risk_windows:riskRows.map(x=>({window:x.window.value,risk:Number(x.risk.value)/100}))};
      save.disabled=true;
      try{const result=await api('/api/compute-policy',{node_id:worker.id,policy});revision=result.policy.revision;feedback.textContent='请求已保存，等待 Worker 执行并核验；可关闭窗口后在节点状态中查看。';await refresh();notify('请求已保存，执行进度以 Worker 回传为准。');}
      catch(error){feedback.textContent='保存未确认：'+error.message+'；输入已保留，可原样重试。';}
      finally{save.disabled=false;}
    };
    dialog.append(form);dialog.addEventListener('close',()=>dialog.remove());document.body.append(dialog);dialog.showModal();
  }
  function renderNode(box,worker,ctx){
    const {node}=ctx,snap=worker.snapshot||{},supported=(snap.capabilities||[]).includes('dynamic-compute-v1'),availability=snap.availability;
    const state=nodeState(worker);
    if(availability&&availability.until)box.append(node('p','当前安排 · 截止 '+new Date(availability.until*1000).toLocaleString('zh-CN'),'node-detail'));
    if(state.detail)box.append(node('p',state.detail,'node-detail'));
    const actions=node('div',undefined,'actions compute-node-actions'),pause=node('button','暂停 / 停止…'),resume=node('button',snap.runtime_host==='windows'?'启用资源并接单':'恢复接单','subtle');
    pause.dataset.control='true';resume.dataset.control='true';
    pause.onclick=()=>pauseEditor(worker,ctx);resume.onclick=()=>pauseEditor(worker,ctx,'available');actions.append(pause,resume);
    if((snap.capabilities||[]).includes('compute-control-v2')){
      const release=node('button',snap.runtime_host==='windows'?'停用并释放 Docker / WSL':'停用并释放训练资源','subtle');release.dataset.control='true';release.onclick=()=>pauseEditor(worker,ctx,'shutdown');actions.append(release);
    }
    box.append(actions);
    for(const note of restrictions(worker))box.append(node('p',note,'compute-constraint'));
    const button=node('button','节点长期设置','subtle compute-settings');button.disabled=!supported;button.onclick=()=>policyEditor(worker,ctx,false);actions.append(button);
    const delivery=snap.execution_delivery;
    if(delivery && worker.online!==false){
      if(delivery.pending_checkpoints>0)box.append(node('p',`续训检查点待传 ${delivery.pending_checkpoints}`,'muted'));
      if(delivery.last_error)box.append(node('p','执行资料回传：'+delivery.last_error,'muted'));
    }
  }
  function recoveryText(recovery){
    if(!recovery)return '';
    const effect={checkpoint:'从已校验检查点续训',restart:'由接手节点从头重跑',none:'当前配置不提供自动接管'};
    const action=effect[recovery.mode];
    if(!recovery.lease_seconds&&recovery.fallback_seconds)return action+' · 无租约宽限 '+recovery.fallback_seconds+' 秒 · '+(recovery.backup_node_id?'当前可接手：'+recovery.backup_node_id:'当前无可接手节点');
    if(!recovery.lease_seconds)return action;
    return action+' · 失联宽限 '+recovery.lease_seconds+' 秒 · '+(recovery.backup_node_id?'当前可接手：'+recovery.backup_node_id:'当前无可接手节点');
  }
  function renderRecoveryPreview(container,recovery,node){
    if(!recovery)return;
    container.append(node('p',recoveryText(recovery),'resource-sync'));
    for(const note of recovery.restrictions||[])container.append(node('p',note,'compute-constraint'));
  }
  function recoveryDraft(job,ctx){
    const {node,api,notify,refresh}=ctx,dialog=node('dialog',undefined,'workspace-dialog'),form=node('form');
    const input=node('textarea');input.rows=14;input.required=true;input.value=JSON.stringify(job.spec,null,2);
    const label=node('label','重跑配置');label.append(input);
    const report=node('div'),preview=node('button','检查算力与容灾','subtle'),submit=node('button','从头启动新实验'),close=node('button','关闭','subtle');
    preview.type='button';close.type='button';close.onclick=()=>dialog.close();
    let request,previous;
    function spec(){return JSON.parse(input.value);}
    preview.onclick=async()=>{report.replaceChildren();preview.disabled=true;try{
      const previewResult=await api('/api/scheduling/preview',{spec:spec()});
      renderRecoveryPreview(report,previewResult.allocations?.[0]?.recovery,node);
    }catch(error){report.append(node('p',error.message,'compute-constraint'));}finally{preview.disabled=false;}};
    form.onsubmit=async event=>{event.preventDefault();if(submit.disabled)return;submit.disabled=true;
      try{const payload=spec(),key=JSON.stringify(payload);if(key!==previous){previous=key;request=globalThis.crypto?.randomUUID?.()||Date.now()+'-'+Math.random();}
        await api('/api/jobs',{spec:payload,request_id:request,tag_ids:(job.tags||[]).map(tag=>tag.id)});
        dialog.close();notify('新实验已提交，原执行记录保留。');await refresh();
      }catch(error){report.replaceChildren(node('p',error.message,'compute-constraint'));}finally{submit.disabled=false;}
    };
    form.append(node('h2','从头重跑 '+job.spec.name),node('p','请先检查目标节点、显卡 UUID、项目和数据。','muted'),label,report,preview,submit,close);
    dialog.append(form);document.body.append(dialog);dialog.addEventListener('close',()=>dialog.remove());dialog.showModal();
  }
  function renderExecution(job,ctx){
    const {node,$,api,notify,refresh,workers}=ctx;let root=$('execution-control-panel');
    if(!root){root=node('section');root.id='execution-control-panel';$('detail-state').after(root);}
    // Refresh live observations without detaching the form or stealing keyboard focus.
    if(!root.live){root.live=node('div');root.editor=node('div');root.append(root.live,root.editor);}
    const panel=root.live,editor=root.editor;
    const key=job.recovery?.can_rebind?JSON.stringify([job.id,job.generation,job.recovery.fallback_seconds,job.recovery.project_fallback_seconds]):null;
    const rebuild=key!==editor.savedKey;
    if(rebuild){editor.replaceChildren();editor.savedKey=key;}
    panel.replaceChildren(node('h3','执行状态与续训'));const state=job.execution_state;
    panel.append(node('p',`执行代次 ${job.generation||1} · ${state?.stopped_confirmed?'已确认进程停止':state?.ever_started?'已开始执行':'尚未确认执行状态'}`));
    const checkpoint=state?.checkpoint,backedUp=(job.execution_checkpoints||[]).find(x=>x.manifest.sha256===checkpoint?.sha256&&x.attempt===job.attempt);
    const adapted=job.recovery?.profile_checkpoint;
    const nativeBackup=(job.execution_checkpoints||[]).find(x=>x.manifest.backup_only&&x.attempt===job.attempt);
    if(['succeeded','canceled'].includes(job.state)){
      if(checkpoint||nativeBackup)panel.append(node('p','实验已结束，中控自动清理断点副本。','muted'));
    }else if(adapted){
      const epochs=Object.entries(adapted.epochs).map(([key,value])=>key+' 第 '+value+' 轮').join('、');
      panel.append(node('p','平台可续训 · '+epochs+' · 中控已校验 '+(adapted.size/1048576).toFixed(1)+' MiB','resource-sync'));
      if(job.resume_checkpoint?.adapter)panel.append(node('p','已指定第 '+job.resume_checkpoint.source_attempt+' 次执行的断点，接手节点校验后恢复模型、优化器和随机状态。','muted'));
    }else if(nativeBackup){
      const manifest=nativeBackup.manifest;
      panel.append(node('p',`原生断点已备份至中控 · 第 ${manifest.step} 轮 · ${(manifest.size/1048576).toFixed(1)} MiB · 只作备份，换机时仍可能从头运行`,'resource-sync'));
    }else{
      panel.append(node('p',checkpoint?`检查点 step ${checkpoint.step} · ${(checkpoint.size/1048576).toFixed(1)} MiB · ${backedUp?'已在中心校验备份':'等待独立传输'}`:'尚无可用续训检查点','muted'));
    }
    const status={requested:'等待原节点保存并停止',waiting_checkpoint:'等待完整续训入口和已备份检查点',waiting_capacity:'原进程已停止，等待兼容节点接手',assigned:'已交接至目标节点',finished:'实验已结束',canceled:'交接已取消'};
    if(job.handoff)panel.append(node('p',status[job.handoff.status]||job.handoff.status));
    const recovery=job.recovery,lease=recovery?.lease;
    if(recovery){
      const disconnected=recovery.last_seen&&job.time-recovery.last_seen>45;
      if(disconnected)panel.append(node('p','原节点最后心跳 '+new Date(recovery.last_seen*1000).toLocaleString(),'compute-constraint'));
      if(recovery.restart_after_reboot)panel.append(node('p','节点重启并确认训练中断后，自动从头重跑。','muted'));
      if(recovery.fallback_seconds){
        panel.append(node('p',lease?'已允许故障换机 · 按执行租约接管':'已允许故障换机 · 无租约宽限 '+recovery.fallback_seconds+' 秒','resource-sync'));
        if(disconnected&&!lease&&['assigned','preparing','ready','running','stopping'].includes(job.state)
            &&(!['stop','cancel'].includes(job.action)||job.handoff?.status==='requested')){
          const left=Math.ceil(recovery.last_seen+recovery.fallback_seconds-job.time);
          panel.append(node('p',left>0?'距离换机检查约 '+left+' 秒':'已到换机时间，等待符合条件的备用节点或原机恢复。','muted'));
        }
      }
      if(recovery.can_rebind&&rebuild){
        const enabled=!!recovery.fallback_seconds;
        const form=node('form'),fields=node('div',undefined,'form-grid');
        form.append(node('h4',adapted?'允许换节点、换显卡续训':'允许换节点、换显卡重跑'),fields);
        const seconds=field(node,fields,'无租约时失联多久接管（秒）',recovery.fallback_seconds||1800,'number');
        seconds.min=30;seconds.max=86400;seconds.required=true;
        form.append(node('p','故障或释放资源后交接时允许更换机器和显卡。有租约时等待租约到期。无租约时旧机器可能继续计算到重连，旧代次回报按历史尝试保留。','muted'));
        const project=node('input');project.type='checkbox';
        if(job.spec.project_bundle_id){
          const label=node('label',undefined,'checkbox-label');
          label.append(project,node('span','同时修改此项目版本后续新任务的默认设置'));form.append(label);
          form.append(node('p',recovery.project_fallback_seconds?'新任务默认允许换机 · 无租约宽限 '+recovery.project_fallback_seconds+' 秒':'新任务默认保留设备限制','muted'));
        }
        const save=node('button',enabled?'已开启 · 保存时间':'允许换机并开启','subtle');form.append(save);
        let off;
        const update=async value=>{
          if(save.disabled||editor.savedKey!==key)return;
          save.disabled=true;if(off)off.disabled=true;
          try{
            await api('/api/execution/fallback',{job_id:job.id,generation:job.generation,seconds:value,project:project.checked});
            notify('容灾设置已保存');
            if(editor.savedKey===key){editor.savedKey=undefined;await refresh();}
          }catch(error){notify(error.message);}
          finally{save.disabled=false;if(off)off.disabled=false;}
        };
        form.onsubmit=event=>{event.preventDefault();if(form.reportValidity())return update(Number(seconds.value));};
        if(enabled||recovery.project_fallback_seconds){off=node('button','关闭换机','subtle');off.type='button';off.onclick=()=>update(null);form.append(off);}
        editor.append(form);
      }
      const policy=job.spec.planning||{};
      const mode=adapted?'到期后从平台断点续训':policy.restart_on_loss?'到期后从头重跑':'到期后使用已校验检查点';
      const leaseText=lease?(lease.expired?'执行租约已到期':lease.granted?mode+' · 宽限 '+lease.seconds+' 秒':'已分配租约，等待启动许可'):'当前执行未签发容灾租约';
      panel.append(node('p',leaseText,'resource-sync'));
      if(disconnected&&lease?.remaining_seconds!=null&&!lease.expired)
        panel.append(node('p','距离接管检查约 '+lease.remaining_seconds+' 秒','muted'));
      if(disconnected&&['stop','cancel'].includes(job.action)&&job.command_id>job.command_ack)
        panel.append(node('p','停止指令已登记，等待原节点确认','muted'));
      if(!recovery.fallback_seconds)for(const note of recovery.restrictions||[])panel.append(node('p',note,'compute-constraint'));
      if((state?.stopped_confirmed||lease?.expired)&&['failed','interrupted','paused','canceled'].includes(job.state)
          &&!['requested','waiting_capacity'].includes(job.handoff?.status)){
        const rerun=node('button','准备从头重跑…','subtle');rerun.onclick=()=>recoveryDraft(job,ctx);panel.append(rerun);
      }
    }
    if(job.state==='queued'&&!job.node_id){
      const controls=job.queue_control||{priority:job.spec.priority,hold:false,revision:0},form=node('form'),fields=node('div',undefined,'form-grid');form.append(fields);
      const priority=field(node,fields,'队列优先级',controls.priority,'number');priority.min=-100;priority.max=100;priority.step=1;
      const label=node('label',undefined,'checkbox-label'),hold=node('input');hold.type='checkbox';hold.checked=controls.hold;label.append(hold,node('span','暂缓分配'));form.append(label);
      const save=node('button','更新排队策略','subtle');form.append(save);let revision=controls.revision;
      form.onsubmit=async event=>{event.preventDefault();if(save.disabled||!form.reportValidity())return;save.disabled=true;try{const result=await api('/api/planning/queue',{job_id:job.id,priority:Number(priority.value),hold:hold.checked,revision});revision=result.revision;notify('排队策略已保存。');await refresh();}catch(error){notify(error.message);save.disabled=false;}};panel.append(form);
    }
    const owner=(workers||[]).find(x=>x.id===job.node_id),capable=(owner?.snapshot?.capabilities||[]).includes('execution-state-v1');
    const scheduling=adapted&&recovery.fallback_seconds?{}:job.spec.scheduling||{};
    const choices=(workers||[]).filter(worker=>worker.id!==job.node_id
      &&(!adapted||worker.snapshot?.capabilities?.includes(adapted.adapter))
      &&(!scheduling.node_ids?.length||scheduling.node_ids.includes(worker.id))
      &&(!scheduling.gpu_uuids?.length||(worker.snapshot?.gpus||[]).some(gpu=>scheduling.gpu_uuids.includes(gpu.uuid))));
    if(capable&&choices.length&&job.spec.result_delivery?.mode==='lightweight'&&job.spec.planning?.migrate!==false
        &&(!state?.ever_started||adapted||job.spec.resume_supported===true||job.spec.backend==='demo')&&!['succeeded','canceled'].includes(job.state)){
      const target=select(node,panel,'接手节点',[['','自动选择其他兼容节点'],...choices.map(x=>[x.id,x.display_name||x.id])],'');
      const button=node('button','保存并交接','subtle');button.disabled=['requested','waiting_checkpoint','waiting_capacity'].includes(job.handoff?.status);
      button.onclick=async()=>{button.disabled=true;try{await api('/api/execution/handoff',{job_id:job.id,generation:job.generation||1,target_node_id:target.value||null});notify('交接请求已保存；等待原节点确认停止并完成检查点传输。');await refresh();}catch(error){notify(error.message);button.disabled=false;}};panel.append(button);
    }
  }
  function renderPlanning(container,planning,node,spec){
    const details=node('details');details.open=true;details.append(node('summary','故障转移与运行时间'));const fields=node('div',undefined,'form-grid');details.append(fields);
    const expected=field(node,fields,'预计运行分钟数（可留空）',planning?.expected_seconds!=null?planning.expected_seconds/60:'','number');expected.min=0;expected.step='any';expected.dataset.control='expected';
    const deadline=field(node,fields,'期望完成时间（可留空）',localTime(planning?.deadline),'datetime-local');deadline.dataset.control='deadline';
    const lease=field(node,fields,'失联宽限（秒）',planning?.lease_seconds??'','number');
    lease.min=30;lease.max=3600;lease.step=1;lease.placeholder='1800';lease.dataset.control='lease';
    const label=node('label',undefined,'checkbox-label'),migrate=node('input');migrate.type='checkbox';migrate.checked=planning?.migrate!==false;migrate.dataset.control='migrate';label.append(migrate,node('span','允许备用节点接管'));details.append(label);
    if(spec?.backend==='docker'&&spec.result_delivery?.mode==='lightweight'){
      if(spec.resume_supported===true){
        details.append(node('p','失联后从 Center 已校验的检查点续训。','muted'));
      }else{
        const restart=select(node,details,'无法续训时',[['default','自动 · 符合条件时从头重跑'],['on','从头重跑 · 只分配支持的节点'],['off','等待人工处理']],planning?.restart_on_loss===true?'on':planning?.restart_on_loss===false?'off':'default');
        restart.dataset.control='restart';
      }
    }
    const status=node('p',undefined,'compute-constraint');status.dataset.recoveryNote='true';details.append(status);
    details.planningOriginal=planning?clone(planning):null;details.dataset.planning='true';container.append(details);
  }
  function readPlanning(container){
    const details=container.querySelector('[data-planning]');if(!details)return undefined;
    const get=name=>details.querySelector('[data-control="'+name+'"]'),expected=get('expected').value,deadline=get('deadline').value,migrate=get('migrate').checked;
    const seconds=get('lease').value,restart=get('restart')?.value;
    if(!expected&&!deadline&&!seconds&&migrate&&(!restart||restart==='default')&&!details.planningOriginal)return undefined;
    if(restart==='on'&&!migrate)throw new Error('从头重跑需要启用备用节点接管。');
    if(restart&&restart!=='on'&&seconds)throw new Error('请先选择从头重跑，再设置自定义失联宽限。');
    if(seconds&&(!migrate||!Number.isInteger(Number(seconds))||Number(seconds)<30||Number(seconds)>3600))
      throw new Error('失联接管需允许跨节点接手，宽限期为 30 至 3600 秒的整数。');
    if(expected&&(!Number.isFinite(Number(expected))||Number(expected)<0))throw new Error('预计运行时间应为非负数。');
    const planning={expected_seconds:expected?Number(expected)*60:null,deadline:readTime(get('deadline'),details.planningOriginal?.deadline),migrate};
    if(seconds)planning.lease_seconds=Number(seconds);
    if(restart&&restart!=='default')planning.restart_on_loss=restart==='on';
    return planning;
  }
  function openAssistant(ctx){
    const {node,api,notify,refresh}=ctx,dialog=node('dialog',undefined,'workspace-dialog'),form=node('form'),instructions=node('textarea'),generate=node('button','生成规划建议'),feedback=node('p'),output=node('div'),close=node('button','关闭','subtle');
    instructions.rows=4;instructions.required=true;instructions.maxLength=8000;instructions.placeholder='例如：今晚优先跑完对比实验，ROG 随时可能带走，2080 Ti 夜间可能断电。';
    form.append(node('h2','AI 规划建议'),node('p','点击生成后，将发送你的要求、节点可用策略和未分配任务的资源摘要。建议逐项检查后应用；源码、数据集与训练日志不随请求发送。','muted'),instructions,generate,feedback,output);
    close.type='button';close.onclick=()=>dialog.close();form.append(close);
    form.onsubmit=async event=>{
      event.preventDefault();if(generate.disabled||!form.reportValidity())return;generate.disabled=true;output.replaceChildren();feedback.textContent='正在整理建议…';
      try{
        const result=await api('/api/planning/assist',{instructions:instructions.value});feedback.textContent=result.summary;for(const warning of result.warnings||[])output.append(node('p',warning,'muted'));
        for(const suggestion of result.node_policies||[]){
          const box=node('section'),apply=node('button','应用此节点建议','subtle');apply.type='button';box.append(node('h3',suggestion.node_id),node('pre',JSON.stringify({当前:suggestion.previous,建议:suggestion.policy},null,2)),apply);
          apply.onclick=async()=>{apply.disabled=true;try{await api('/api/compute-policy',{node_id:suggestion.node_id,policy:suggestion.policy});apply.textContent='已应用';await refresh();}catch(error){notify(error.message);apply.disabled=false;}};output.append(box);
        }
        for(const suggestion of result.queue_priorities||[]){
          const box=node('section'),apply=node('button','应用此优先级建议','subtle');apply.type='button';box.append(node('p',`${suggestion.job_id}：优先级 ${suggestion.previous_priority} → ${suggestion.priority}`),apply);
          apply.onclick=async()=>{apply.disabled=true;try{const {previous_priority,...payload}=suggestion;await api('/api/planning/queue',payload);apply.textContent='已应用';await refresh();}catch(error){notify(error.message);apply.disabled=false;}};output.append(box);
        }
      }catch(error){feedback.textContent='未生成建议：'+error.message;}finally{generate.disabled=false;}
    };
    dialog.append(form);dialog.addEventListener('close',()=>dialog.remove());document.body.append(dialog);dialog.showModal();
  }
  function mount(ctx){
    const button=ctx.node('button','AI 规划建议','subtle');button.type='button';button.onclick=()=>openAssistant(ctx);ctx.$('nodes').before(button);
  }
  root.ExLabCompute={renderNode,renderExecution,renderPlanning,readPlanning,renderRecoveryPreview,recoveryText,policyEditor,pauseEditor,restrictions,defaults,mount,nodeState};
})(globalThis);
