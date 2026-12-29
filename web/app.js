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
  for (const id of ['instance','machine','details']) put(id,'');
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
function display(s) {
  if(!current || s.version!==current.version) $('cost').value=s.price;
  current=s;
  $('login').hidden = true;
  $('dashboard').hidden = $('logout').hidden = false;
  const alerts = [];
  if(s.authFailed) alerts.push('检测到认证失败，请更新 Token。');
  if(s.monitor!=='active') alerts.push('库存监控服务未运行。');
  if(s.paused) alerts.push('监控暂停中，库存为历史结果。恢复后才会继续检查开机条件。');
  if(!s.paused && s.checked && Date.now()-Date.parse(s.checked)>180000)
    alerts.push('最近一次库存查询已超过 3 分钟，结果可能过期。');
  if(s.active && s.worker!=='active') alerts.push('授权仍有效，但开机服务未运行。');
  if(s.active && s.last && Date.now()-Date.parse(s.last)>180000)
    alerts.push('开机任务超过 3 分钟未更新，可能正在退避重试。');
  if(s.active && !s.matched) alerts.push('任务与当前实例不一致，已禁止网页变更。');
  if(s.blocked) alerts.push('平台结果尚未确认，禁止重复开机或取消。');
  $('warning').hidden=!alerts.length;
  put('warning',alerts.join(' '));
  badge('monitor',s.monitor!=='active'?'未运行':s.paused?'已暂停':'运行中',s.paused||s.monitor!=='active');
  badge('worker',s.blocked?'待确认':s.active?(s.worker==='active'?'已授权':'服务未运行'):'无有效授权',s.blocked||!s.active||s.worker!=='active');
  put('model',s.model+' × '+s.count);
  put('stock',(s.paused?'上次查询 · ':'')+s.stock+(s.free===null?'':' · '+s.free+' 张空闲'));
  for(const k of ['machine','instance','phase','errors']) put(k,s[k]);
  for(const k of ['when','checked','last']) put(k,stamp(s[k]));
  put('price',s.when?s.price+' 元/小时':'—');
  put('bound',s.bound==null?'—':s.bound+' 元/小时');
  put('attempts',s.attempts+' 次 / '+s.readErrors+' 次');
  put('mail',s.paused?'邮件恢复监控':'邮件暂停监控');
  $('plan').hidden=s.active || s.blocked || s.worker!=='inactive';
  $('cancel').hidden=!s.active || s.blocked || !s.matched;
  put('taskHint',s.active?'实例已关机、GPU 可租且总费用不超限时，才会尝试开机。成功一次后授权失效。':
    s.worker!=='inactive'?'请等待服务完成收尾。':'仅启动绑定的已有实例。总价含 GPU 和存储费用。');
}
async function refresh(){
  const key=session;
  const s=await api('status');
  if(key && key===session) display(s);
}
$('refresh').onclick=()=>run($('refresh'),async()=>{await refresh();notice('已刷新本地监控和任务状态。');});
$('query').onclick=()=>run($('query'),async()=>{
  put('cloud','正在只读查询…');
  put('cloud','平台实例'+(await api('instance')).status+' · '+stamp(Date.now()));
},msg=>put('cloud',msg));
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
  pending={action,version:current.version,...data};
  put('title',arm?'授权一次开机':'取消本次开机授权');
  put('details',current.model+' × '+current.count+'\n目标机器 ID  '+current.machine+'\n绑定实例 ID  '+current.instance+'\n'+details);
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
setInterval(()=>{if(session && !busy && !$('dialog').open && !document.hidden)
  refresh().catch(e=>notice(e.message));},30000);
