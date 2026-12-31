'use strict';
const $ = id => document.getElementById(id);
const put = (id, text) => { $(id).textContent = text; };
const sessionKey = 'gsm.tab';
let session = sessionStorage.getItem(sessionKey);
let challenge, current, pending, timer, busy = false;
const stamp = value => value ? new Date(value).toLocaleString('zh-CN', {
  timeZone:'Asia/Shanghai',hour12:false,year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit'
}) : '—';
function notice(text) {
  clearTimeout(timer);
  put('toast',text);
  $('toast').hidden = false;
  timer = setTimeout(() => $('toast').hidden = true, 7000);
}
function signOut(){
  sessionStorage.removeItem(sessionKey);
  session = null;
  $('dialog').close();
  $('editor').close();
  $('history').close();
  $('launch').close();
  $('tokenDialog').close();
  $('refresh').hidden=true;
  $('editForm').reset();
  $('plan').reset();
  setList(false);
  replies.clear();
  for(const id of ['queueList','savedList','choice','choiceText','selection','taskTarget','details','editSummary']) put(id,'');
  $('dashboard').hidden = true;
  $('logout').hidden = true;
  $('login').hidden = false;
  $('token').value = '';
  $('code').value = '';
  current = pending = challenge = null;
}
async function api(op, data = {}) {
  let response, result;
  try {
    response = await fetch('api/'+op, {method:'POST', mode:'same-origin', referrerPolicy:'same-origin', redirect:'error',
      headers:{'Content-Type':'application/json','X-GSM':'1','X-Session':session || ''},
      body:JSON.stringify(data)});
    result = await response.json();
  } catch {
    throw Error('连接中断，请刷新核对状态，避免重复提交。');
  }
  if(response.status===401) signOut();
  if(!response.ok) throw Error(result.message);
  return result;
}
async function run(button, work, error = notice) {
  if(busy) return;
  const previous = Array.from(button.childNodes);
  busy = button.disabled = true;
  button.textContent = '处理中…';
  try { await work(); }
  catch(e) { error(e.message); }
  finally { busy = button.disabled = false; button.replaceChildren(...previous); }
}
function loginNote(text, failed=true) {
  $('loginNote').classList.toggle('error',failed);
  put('loginNote',text);
}
$('send').onclick = async () => {
  if(!$('email').reportValidity() || busy) return;
  const email = $('email').value;
  challenge = null;
  $('email').readOnly = true;
  await run($('send'), async () => {
    challenge = (await api('code',{email})).challenge;
    loginNote('如邮箱已绑定，验证码将发送至该邮箱。',false);
    $('code').focus();
    let seconds = 60;
    const countdown = setInterval(()=>{
      seconds--;
      $('send').disabled = seconds>0;
      put('send',seconds>0 ? seconds+' 秒后重发' : '重新获取');
      if(!seconds) clearInterval(countdown);
    },1000);
  },loginNote);
  $('email').readOnly = false;
  if(challenge) {
    $('send').disabled = true;
    put('send','60 秒后重发');
  }
};
$('email').oninput = () => { challenge = null; };
$('signin').onsubmit = e => {
  e.preventDefault();
  if(!challenge) return loginNote('请先获取邮箱验证码。');
  run(e.submitter || $('signin').querySelector('.wide'), async () => {
    const result = await api('login',{challenge,code:$('code').value});
    session = result.csrf;
    sessionStorage.setItem(sessionKey,session);
    $('signin').reset();
    await refresh();
  },loginNote);
};
$('logout').onclick = () => run($('logout'),async () => {
  await api('logout');
  signOut();
  location.reload();
});
function badge(id,text,warn) {
  put(id,text);
  $(id).classList.toggle('warn',warn);
}
let editing=null, serial=0;
function node(tag,cls,text){
  const n=document.createElement(tag);
  n.className=cls;
  if(text!==undefined)n.textContent=text;
  return n;
}
function button(text,cls,click){
  const n=node('button',cls,text);
  n.type='button';
  n.onclick=()=>{if(!busy) click(n);};
  return n;
}
function recordById(id){return current?.records.find(r=>r.instance===id);}
function chip(r){return node('span','gpu',r.label+(r.count>1?' × '+r.count:''));}
function makeRecord(r,index){
  const record=node('section','record'+(r.issue?' invalid':''));
  const heading=node('div','spread');
  const name=node('div','row');
  if(r.alias)name.append(node('strong','heading',r.alias));
  name.append(chip(r));
  heading.append(name,node('span','signal',r.valid?'已核验':'核验失败'));
  record.append(heading);
  const ids=node('dl','identifiers');
  for(const [key,label] of [['instance','实例 ID'],['machine','机器 ID']]){
    const value=node('dd','identifier',r[key]||'待识别');
    if(!index)value.id=key;
    ids.append(node('dt','',label),value);
  }
  record.append(ids);
  if(r.issue) record.append(node('p','issue stock-info',r.issue));
  else if(r.queued){
    const line=node('div','stock-info');
    const summary=r.issue?'绑定异常':r.free>0?r.free+' 张空闲':r.stock;
    const historical=current.paused || current.monitor!=='active' || stale(r.checked);
    const stock=(historical && r.checked?'历史结果 · ':'')+summary;
    const stockNode=node('span','stockLine',stock);
    if(!index)stockNode.id='stock';
    line.append(stockNode,node('small','',r.checked?'查询于 '+stamp(r.checked):'尚未查询'));
    record.append(line);
    if(r.errors)record.append(node('small','issue','连续读取异常 '+r.errors+' 次'));
  }else record.append(node('small','stock-info',r.verified?'上次核验 '+stamp(r.verified):'已保存，未监控'));
  const actions=node('div','row actions');
  const reply=node('p','reply',replies.get(r.instance)||'');
  if(!index)reply.id='cloud';
  if(r.valid){
    const query=button('查询实例','query',b=>run(b,async()=>{
      reply.textContent='只读查询中…';
      const res=await api('instance',{instance:r.instance});
      reply.textContent='平台实例'+res.status+' · '+stamp(Date.now());
      replies.set(r.instance,reply.textContent);
    },msg=>{reply.textContent=msg;replies.delete(r.instance);}));
    if(!index)query.id='query';
    actions.append(query);
  }
  if(r.locked)actions.append(node('span','hold','开机任务中 · 已锁定'));
  else{
    actions.append(button('编辑','edit',()=>openEditor(r)),
      button(r.queued?'移出队列':'加入队列','move',()=>openEditor(r,'move')),
      button('删除','remove',()=>openEditor(r,'delete')));
  }
  record.append(actions,reply);
  return record;
}
const replies=new Map();
function resetTerms(){
  $('timing').value='';
  $('cost').value='';
  $('date').value='';
  $('date').required=false;
  $('schedule').hidden=true;
}
function updateReview(){
  $('review').disabled=!$('choice').value || !$('timing').value ||
    !$('cost').value || !$('cost').validity.valid ||
    ($('timing').value==='later' && !$('date').value);
}
function changeSelection(){
  const r=recordById($('choice').value);
  put('choiceText',r ? $('choice').selectedOptions[0].textContent :
    $('choice').disabled?'暂无可选实例':'请选择实例');
  $('choiceText').classList.toggle('placeholder',!r);
  $('selection').replaceChildren();
  if(r){
    if(r.alias) $('selection').append(node('span','id','实例 ID  '+r.instance));
    $('selection').append(node('span','id','机器 ID  '+r.machine));
  }
  const note=r && !r.queued?'确认授权后，该实例将自动加入检测队列。取消授权后仍会继续监控库存。':
    $('choice').disabled?'请先添加并核验单卡实例。':'';
  $('promotion').hidden=!note;
  put('promotion',note);
  updateReview();
}
$('choice').onchange=()=>{resetTerms();changeSelection();};
$('cost').oninput=$('date').oninput=updateReview;
function setList(saved){
  $('queueTab').setAttribute('aria-pressed',String(!saved));
  $('savedTab').setAttribute('aria-pressed',String(saved));
  $('queueList').hidden=$('mail').hidden=saved;
  $('savedList').hidden=$('addSaved').hidden=!saved;
}
$('queueTab').onclick=()=>setList(false);
$('savedTab').onclick=()=>setList(true);
function renderQueues(s,keep){
  const old=keep?$('choice').value:'';
  const list=$('queueList'), saved=$('savedList'), choice=$('choice');
  for(const elem of [list,saved,choice])elem.replaceChildren();
  choice.add(new Option('请选择实例','',true,true));
  const choices=[];
  s.records.forEach((r,i)=>{
    (r.queued?list:saved).append(makeRecord(r,i));
    const option=new Option((r.queued?'[监控中] ':'[未监控] ')+(r.alias||r.instance)+' · '+r.label+
      (r.issue?' · 需修正':r.count!==1?' · 仅支持单卡':''),r.instance);
    option.disabled=!r.valid || r.count!==1;
    if(!option.disabled)choices.push(r.instance);
    choice.add(option);
  });
  choice.disabled=!choices.length;
  choice.value=choices.includes(old)?old:'';
  if(!keep || old!==choice.value)resetTerms();
  changeSelection();
  put('queueCount',list.childElementCount);
  put('savedCount',saved.childElementCount);
  if(!list.children.length)list.append(node('div','empty','队列为空。添加实例，或从「未监控」中加入队列。'));
  if(!saved.children.length)saved.append(node('div','empty','移出检测队列的实例会保留在这里。'));
}
function feedback(type,message){
  $('feedback').className=type;
  put('feedback',message);
}
function changed(){
  feedback('pending','⚠ 未保存 · 保存后将查询账户并核对绑定。');
}
function openEditor(r=null,mode='edit'){
  if(busy)return;
  const del=mode==='delete';
  editing={previous:r?.instance||'',revision:current.revision,mode};
  const queued=mode==='move'?!r.queued:r?r.queued:mode!=='saved';
  put('editorTitle',del?'删除本地记录':mode==='move'?(queued?'加入检测队列':'移出检测队列'):r?'编辑实例':'添加实例');
  $('editFields').hidden=del;
  $('alias').value=r?.alias||'';
  $('instanceInput').value=r?.instance||'';
  $('machineInput').value=r?.machine||'';
  $('inQueue').checked=queued;
  $('inQueue').disabled=mode==='start';
  put('editSummary',del?'实例 ID  '+r.instance+'\n机器 ID  '+(r.machine||'待识别')+'\n仅删除本地记录，不操作云端实例或数据。':
    mode==='start'?'保存后加入检测队列。请回到开机区手动选择实例并确认授权。':'每个实例仅保留一条绑定，同一机器可绑定多个实例。');
  put('saveEdit',del?'保存删除':'保存并核验');
  $('saveEdit').className=del?'danger':'primary';
  changed();
  if(del)feedback('pending','⚠ 尚未删除 · 点击保存删除后生效。');
  else if(!queued && r?.queued)feedback('pending','⚠ 尚未保存 · 保存后停止该实例的库存检测。');
  $('editor').showModal();
  (del?$('discard'):$('instanceInput')).focus();
}
$('editFields').oninput=changed;
$('add').onclick=()=>openEditor();
$('addSaved').onclick=()=>openEditor(null,'saved');
$('addStart').onclick=()=>openEditor(null,'start');
$('discard').onclick=$('closeEdit').onclick=()=>{if(!busy)$('editor').close();};
$('editor').oncancel=e=>{if(busy)e.preventDefault();};
$('editForm').onsubmit=e=>{
  e.preventDefault();
  run($('saveEdit'),async()=>{
    const {mode,...data}=editing, del=mode==='delete';
    if(!del)Object.assign(data,{alias:$('alias').value.trim(),instance:$('instanceInput').value.trim(),
      machine:$('machineInput').value.trim(),queued:$('inQueue').checked?'1':'0'});
    feedback('checking',del?'正在删除本地记录…':'正在只读核验实例与机器…');
    $('editFields').inert=true;
    try{
      const result=await api(del?'delete':'save',data);
      replies.delete(data.previous);

      $('editor').close();
      await refresh();
      const row=recordById(data.instance);
      notice(result.message);
      if(row)setList(!row.queued);
      if(row?.issue){
        $('launch').close();
        $('savedList').scrollIntoView({block:'nearest'});
      }else if(mode==='start'){
        clearPlan();
        put('promotion','已加入检测队列，请选择要开机的实例。');
        $('promotion').hidden=false;
        $('choice').focus();
      }
    }finally{$('editFields').inert=false;}
  },msg=>{
    if($('editor').open)feedback('bad','❗ '+msg);
    else notice(msg);
  });
};
function stale(checked){
  return !checked || Date.now()-Date.parse(checked)>180000;
}
function display(s) {
  const wasLive=current?.active||current?.blocked;
  const previous=recordById($('choice').value);
  const selected=s.records.find(r=>r.instance===previous?.instance);
  const keep=current && !wasLive && s.sequence===current.sequence &&
    (!previous || (selected && selected.machine===previous.machine && selected.model===previous.model));
  $('refresh').hidden=false;
  current=s;
  $('login').hidden = true;
  $('dashboard').hidden = $('logout').hidden = false;
  const alerts = [];
  const queue=s.records.filter(r=>r.queued);
  const count=queue.length;
  const expired=count && s.checked && stale(s.checked);
  if(s.authFailed)alerts.push('GPUShare 认证失败，请点击「更新 Token」。');

  if(s.monitor!=='active') alerts.push('库存监控服务未运行。');
  if(s.paused) alerts.push('监控暂停中，库存为历史结果。恢复后才会继续检查开机条件。');
  if(expired && !s.paused)
    alerts.push('最近一次库存查询已超过 3 分钟，结果可能过期。');
  if(s.active && s.worker!=='active') alerts.push('授权仍有效，但开机服务未运行。');
  if(s.active && s.last && Date.now()-Date.parse(s.last)>180000)
    alerts.push('开机任务超过 3 分钟未更新，可能正在退避重试。');
  if(s.active && !s.matched) alerts.push('任务与当前实例不一致，已禁止网页变更。');
  if(s.blocked) alerts.push('平台结果尚未确认，禁止重复开机或取消。');
  $('warning').hidden=!alerts.length;
  put('warning',alerts.join(' '));
  const live=s.active||s.blocked;
  const waiting=!live && s.worker!=='inactive';
  const state=s.monitor!=='active'?'服务未运行':s.paused?'已暂停':!count?'队列为空':
    s.authFailed?'认证失败':expired?'检测超时':!s.checked?'等待检测':queue.some(r=>r.errors)?'检测异常':'监控中';
  badge('monitor',state,state!=='监控中');
  put('heartbeat',!count?'请添加实例':s.checked?'上次检测 '+stamp(s.checked):'等待首次检测');
  put('instancesTotal',count+' 个');
  const hosts=new Map();
  if(s.monitor==='active' && !s.paused && !expired && !s.authFailed){
    for(const r of queue){
      if(r.valid && !stale(r.checked) && r.free!=null)
        hosts.set(r.machine,Math.max(hosts.get(r.machine)||0,r.free));
    }
  }
  const partial=queue.some(r=>!hosts.has(r.machine));
  const free=[...hosts.values()].reduce((sum,n)=>sum+n,0);
  const unlisted=state==='监控中' && queue.every(r=>r.notListed && !stale(r.checked));
  const total=hosts.size && (!partial || free) ? (partial?'≥ ':'')+free+' 张' : '—';
  put('freeTotal',unlisted?'未列出':total);
  const taskStatus=s.blocked?'等待确认':s.active?'已授权':waiting?'服务未就绪':'暂无任务';
  put('taskState',taskStatus);
  $('liveSummary').hidden=!live;
  put('liveSummary',live?'自动开机 · '+s.phase+'　查看任务详情 →':'');
  $('worker').hidden=!live;
  badge('worker',taskStatus,s.blocked);
  $('liveTask').hidden=!live;
  $('finishing').hidden=!waiting;
  put('finishing',s.worker==='failed'?'开机服务异常，暂时不能创建任务。':'服务正在结束上一项任务，完成后可新建授权。');
  const task=recordById(s.taskId);
  put('taskTarget',!live?'':task?task.label+' · 实例 '+task.instance:'请核对当前实例绑定');
  put('phase',live?s.phase:'');
  for(const k of ['when','last']) put(k,live?stamp(s[k]):'');
  put('price',live?s.price+' 元/小时':'');
  put('attempts',live?s.attempts+' 次':'');
  const info=[];
  if(live && s.bound!=null)info.push('最近估算 '+s.bound+' 元/小时');
  if(live && s.readErrors)info.push('连续 '+s.readErrors+' 次读取失败');
  put('progress',info.join(' · '));
  put('mail',s.paused?'邮件恢复监控':'邮件暂停监控');
  $('plan').hidden=live||waiting;
  $('cancel').hidden=!s.active || s.blocked || !s.matched;
  renderQueues(s,keep && !live && !waiting);
  if(live && !wasLive)setList(false);
}
async function refresh(){
  const key=session, turn=++serial;
  const s=await api('status');
  if(key && key===session && turn===serial) display(s);
}
$('refresh').onclick=()=>run($('refresh'),async()=>{await refresh();notice('已刷新本地监控和任务状态。');});
$('mail').onclick=()=>run($('mail'),async()=>{
  const result=await api('control');
  if(result.url.startsWith('mailto:')) location.href=result.url;
  notice('请用绑定邮箱发送预填邮件，等待监控服务邮件确认。');
});
function clearPlan(){
  $('choice').value='';
  resetTerms();
  changeSelection();
}
$('startBtn').onclick=$('liveSummary').onclick=()=>{
  if(busy || !current)return;
  clearPlan();
  $('launch').showModal();
};
$('closeLaunch').onclick=()=>{if(!busy)$('launch').close();};
$('launch').onclose=clearPlan;
$('tokenBtn').onclick=()=>{
  if(busy || !current)return;
  put('tokenNote','');
  $('token').value='';
  $('tokenDialog').showModal();
  $('token').focus();
};
$('closeToken').onclick=()=>{if(!busy)$('tokenDialog').close();};
$('launch').oncancel=$('tokenDialog').oncancel=e=>{if(busy)e.preventDefault();};
$('tokenDialog').onclose=()=>{$('token').value='';};
$('update').onsubmit=e=>{
  e.preventDefault();
  run($('update').querySelector('button'),async()=>{
    const token=$('token').value;
    $('token').value='';
    put('tokenNote','');
    const result=await api('token',{token});
    $('tokenDialog').close();
    notice(result.message);
    await refresh();
  },msg=>$('tokenDialog').open?put('tokenNote',msg):notice(msg));
};
$('timing').onchange=()=>{
  $('date').required=$('timing').value==='later';
  $('schedule').hidden=!$('date').required;
  if(!$('date').required)$('date').value='';
  updateReview();
};
function confirmAction(action,details,data={}) {
  const arm=action==='arm';
  const r=recordById(arm?$('choice').value:current.taskId);
  if(!r)return notice('请刷新后重新选择实例。');
  pending={action,version:arm?r.version:current.version,...data};
  if(arm){
    Object.assign(pending,{instance:r.instance,revision:current.revision});
    if(!r.queued)details='授权后将自动加入检测队列。\n'+details;
    if(current.paused)details='监控已暂停，恢复后才会检查开机条件。\n'+details;
  }
  put('title',arm?'授权一次开机':'取消本次开机授权');
  put('details',r.label+' × '+r.count+'\n目标机器 ID  '+r.machine+'\n绑定实例 ID  '+r.instance+'\n'+details);
  put('prompt',arm?'输入 START 确认授权':'输入 CANCEL 确认取消');
  put('accept',arm?'授权并监测':'撤销授权');
  $('word').value='';
  put('dialogNote','');
  $('dialog').showModal();
  $('word').focus();
}
$('cancel').onclick=()=>confirmAction('cancel','开始时间 '+stamp(current.when)+'，总价上限 '+current.price+' 元/小时。\n仅撤销尚未提交的任务，不关机，不影响库存监控。');
$('plan').onsubmit=e=>{
  e.preventDefault();
  updateReview();
  if($('review').disabled)return;
  const when=$('timing').value==='later'?$('date').value.replace('T',' '):'now';
  const price=$('cost').value;
  confirmAction('arm',(when==='now'?'立即开始':when+' 北京时间开始')+'，总计不超过 '+price+' 元/小时（含存储）。\n仅在实例关机且有可租 GPU 时开机，可能产生费用。成功一次后授权失效。\n原临时配额不足时，允许随开机缩减到能容纳已用数据的配额。不清理数据，不修改保留期限。',{when,price});
};
$('back').onclick=()=>$('dialog').close();
$('dialog').oncancel=e=>{if(busy)e.preventDefault();};
$('confirm').onsubmit=e=>{
  e.preventDefault();
  run($('accept'),async()=>{
    const {action,...data}=pending;
    $('back').disabled=true;
    put('dialogNote','');
    try {
      const result=await api(action,{...data,confirm:$('word').value});
      $('dialog').close();
      $('launch').close();
      notice(result.message);
    } finally {
      $('back').disabled=false;
      await refresh();
    }
  },msg=>$('dialog').open?put('dialogNote',msg):notice(msg));
};
let past=[],historyPage=0,historyType='all';
const results={success:'自动开机成功',external:'其他方式开机',cancelled:'已取消',ended:'授权已结束'};
function paintHistory(){
  const rows=$('historyRows'),filters=$('historyFilter'),size=6;
  rows.replaceChildren();
  filters.replaceChildren();
  const filtered=past.filter(r=>historyType==='all'||historyType===r.outcome);
  for(const [type,label] of Object.entries({all:'全部',...results})){
    const count=type==='all'?past.length:past.filter(r=>r.outcome===type).length;
    if(!count)continue;
    const tab=button(label+' '+count,'',()=>{historyType=type;historyPage=0;paintHistory();});
    tab.setAttribute('aria-pressed',String(historyType===type));
    filters.append(tab);
  }
  for(const r of filtered.slice(historyPage*size,(historyPage+1)*size)){
    const item=node('details','history-item');
    const head=node('summary','');
    const who=node('div','history-target');
    who.append(node('strong','',r.label),node('code','',r.instance));
    head.append(node('span','result '+r.outcome,results[r.outcome]),who,
      node('span','history-time',(r.confirmed?'确认开机 ':'授权于 ')+stamp(r.confirmed||r.recorded)));
    const more=node('dl','history-detail');
    for(const [key,value] of [['机器 ID',r.machine],['授权时间',stamp(r.recorded)],
      ['计划开始检测',stamp(r.when)],['每小时费用上限',r.price==null?'未记录':r.price+' 元'],
      ['开机请求',r.attempts+' 次']]){
      more.append(node('dt','',key),node('dd','',value));
    }
    item.append(head,more);
    rows.append(item);
  }
  if(!past.length)rows.append(node('p','empty','还没有已结束的开机任务。'));
  $('pages').hidden=filtered.length<=size;
  put('pageNumber',(historyPage+1)+' / '+Math.ceil(filtered.length/size));
  $('prevHistory').disabled=historyPage===0;
  $('nextHistory').disabled=(historyPage+1)*size>=filtered.length;
  $('history').scrollTop=0;
}
$('prevHistory').onclick=()=>{historyPage--;paintHistory();};
$('nextHistory').onclick=()=>{historyPage++;paintHistory();};
$('closeHistory').onclick=()=>$('history').close();
$('history').onclose=()=>{past=[];$('historyRows').replaceChildren();};
$('historyBtn').onclick=()=>run($('historyBtn'),async()=>{
  const data=await api('history');
  past=data.entries;
  historyType='all';
  historyPage=0;
  put('historyNote','按授权时间倒序排列，点击记录查看详情。费用上限仅代表授权条件。'+
    (data.skipped?' 有 '+data.skipped+' 条记录无法读取。':''));
  paintHistory();
  $('history').showModal();
});
if(session) refresh().catch(e=>{if(!current)signOut();loginNote(e.message);});
else signOut();
function autoRefresh(){
  if(session && !busy && !$('dialog').open && !$('editor').open && !$('history').open && !document.hidden)
    refresh().catch(e=>notice(e.message));
}
setInterval(autoRefresh,30000);
document.addEventListener('visibilitychange',autoRefresh);
