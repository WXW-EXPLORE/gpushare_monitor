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
  $('editForm').reset();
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
  const previous = button.textContent;
  busy = button.disabled = true;
  button.textContent = '处理中…';
  try { await work(); }
  catch(e) { error(e.message); }
  finally { busy = button.disabled = false; button.textContent = previous; }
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
let editing=null, preferred='', serial=0;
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
  for(const [key,label] of [['machine','机器 ID'],['instance','实例 ID']]){
    const value=node('dd','identifier',r[key]||'待识别');
    if(!index)value.id=key;
    ids.append(node('dt','',label),value);
  }
  record.append(ids);
  if(r.issue) record.append(node('p','issue',r.issue));
  else if(r.queued){
    const line=node('div','spread');
    const stock=(current.paused?'暂停前 · ':'')+r.stock+(r.free==null?'':' · '+r.free+' 张空闲');
    const stockNode=node('span','stockLine',stock);
    if(!index)stockNode.id='stock';
    line.append(stockNode,node('small','',r.checked?stamp(r.checked):'尚未轮询'));
    record.append(line);
    if(r.errors)record.append(node('small','issue','连续读取异常 '+r.errors+' 次'));
  }else record.append(node('small','',r.verified?'上次核验 '+stamp(r.verified):'已保存，未监控'));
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
function changeSelection(){
  const r=recordById($('choice').value);
  put('choiceText',r ? $('choice').selectedOptions[0].textContent : '暂无可选实例');
  $('selection').replaceChildren();
  $('review').disabled=!r || !r.valid || r.count!==1;
  if(r){
    $('selection').append(chip(r),node('span','id',r.instance),
      node('span','id','机器 '+r.machine));
  }
  put('promotion',!r?'请先添加并核验实例。':r.count!==1?'当前仅支持单卡实例自动开机。':
    !r.queued?'授权后，此实例将自动加入检测队列。取消开机授权仍会保留库存监控。':'');
}
$('choice').onchange=changeSelection;
function renderQueues(s){
  const old=preferred || $('choice').value;
  preferred='';
  const list=$('queueList'), saved=$('savedList'), choice=$('choice');
  for(const elem of [list,saved,choice])elem.replaceChildren();
  const choices=[];
  s.records.forEach((r,i)=>{
    (r.queued?list:saved).append(makeRecord(r,i));
    const option=new Option((r.queued?'[监控中] ':'[未监控] ')+(r.alias||r.instance)+' · '+r.label+
      (r.issue?' · 需修正':''),r.instance);
    option.disabled=!r.valid || r.count!==1;
    if(!option.disabled)choices.push(r.instance);
    choice.add(option);
  });
  choice.disabled=!choices.length;
  choice.value=choices.includes(old)?old:(choices[0]||'');
  changeSelection();
  put('queueCount',list.childElementCount);
  put('savedCount',saved.childElementCount);
  if(!list.children.length)list.append(node('div','empty','检测队列为空。添加实例或从下方加入队列后开始监控。'));
  if(!saved.children.length)saved.append(node('div','empty','暂无未监控实例。移出队列的实例会保存在这里。'));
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
    mode==='start'?'核验成功后加入队列并选中，仍需单独确认开机。':'每个实例仅保留一条绑定，同一机器可绑定多个实例。');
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
      if(mode==='start')preferred=data.instance;
      $('editor').close();
      await refresh();
      const row=recordById(data.instance);
      notice(result.message);
      if(row?.issue) $('savedList').scrollIntoView({block:'nearest'});
      else if(mode==='start') $('choice').focus();
    }finally{$('editFields').inert=false;}
  },msg=>{
    if($('editor').open)feedback('bad','❗ '+msg);
    else notice(msg);
  });
};
function display(s) {
  if(!current || s.sequence!==current.sequence) $('cost').value=s.price;
  current=s;
  $('login').hidden = true;
  $('dashboard').hidden = $('logout').hidden = false;
  const alerts = [];
  const count=s.records.filter(r=>r.queued).length;
  if(s.authFailed) alerts.push('检测到认证失败，请更新 Token。');
  if(s.monitor!=='active') alerts.push('库存监控服务未运行。');
  if(s.paused) alerts.push('监控暂停中，库存为历史结果。恢复后才会继续检查开机条件。');
  if(count && !s.paused && s.checked && Date.now()-Date.parse(s.checked)>180000)
    alerts.push('最近一次库存查询已超过 3 分钟，结果可能过期。');
  if(s.active && s.worker!=='active') alerts.push('授权仍有效，但开机服务未运行。');
  if(s.active && s.last && Date.now()-Date.parse(s.last)>180000)
    alerts.push('开机任务超过 3 分钟未更新，可能正在退避重试。');
  if(s.active && !s.matched) alerts.push('任务与当前实例不一致，已禁止网页变更。');
  if(s.blocked) alerts.push('平台结果尚未确认，禁止重复开机或取消。');
  $('warning').hidden=!alerts.length;
  put('warning',alerts.join(' '));
  badge('monitor',s.monitor!=='active'?'未运行':s.paused?'已暂停':!count?'待添加':'运行中',s.paused||s.monitor!=='active');
  badge('worker',s.blocked?'待确认':s.active?(s.worker==='active'?'已授权':'服务未运行'):'无有效授权',s.blocked||s.worker==='failed');
  put('heartbeat',count?'最近轮询 '+stamp(s.checked):'邮件控制仍可用');
  put('taskLabel',s.active||s.blocked?'当前任务':'上次任务');
  const task=recordById(s.taskId);
  put('taskTarget',task?task.instance+' · '+task.label:s.when?'原绑定已移除或变更':'');
  put('phase',s.phase);
  for(const k of ['when','last']) put(k,stamp(s[k]));
  put('price',s.when?s.price+' 元/小时':'—');
  put('bound',s.bound==null?'—':s.bound+' 元/小时');
  put('attempts',s.attempts+' 次 / '+s.readErrors+' 次');
  put('mail',s.paused?'邮件恢复监控':'邮件暂停监控');
  $('plan').hidden=s.active || s.blocked || s.worker!=='inactive';
  $('cancel').hidden=!s.active || s.blocked || !s.matched;
  put('taskHint',s.active?'实例已关机、GPU 可租且总费用不超限时，才会尝试开机。成功一次后授权失效。':
    s.worker!=='inactive'?'请等待服务完成收尾。':'一次只授权一个已有实例。总价含 GPU 和存储费用。');
  renderQueues(s);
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
$('update').onsubmit=e=>{
  e.preventDefault();
  run($('update').querySelector('button'),async()=>{
    const token=$('token').value;
    $('token').value='';
    const result=await api('token',{token});
    notice(result.message);
    await refresh();
  });
};
$('timing').onchange=()=>{
  $('date').required=$('timing').value==='later';
  $('schedule').hidden=!$('date').required;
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
      notice(result.message);
    } finally {
      $('back').disabled=false;
      await refresh();
    }
  },msg=>$('dialog').open?put('dialogNote',msg):notice(msg));
};
if(session) refresh().catch(e=>{if(!current)signOut();loginNote(e.message);});
else signOut();
function autoRefresh(){
  if(session && !busy && !$('dialog').open && !$('editor').open && !document.hidden)
    refresh().catch(e=>notice(e.message));
}
setInterval(autoRefresh,30000);
document.addEventListener('visibilitychange',autoRefresh);
