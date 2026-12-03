let csrf='',state=null,cid=null,spaceId=null,uiBusy=false,historyEntity=null,historyCursor=null,refreshSerial=0;
const fingerprints={},drafts=new Map();
const $=id=>document.getElementById(id);
const labels={SUCCEEDED:'已完成',FAILED:'失败',WAITING_SELECTION:'等待用户选择',RECOVERING:'待恢复',QUEUED:'已接纳',RUNNING:'处理中',COMMITTING:'正在提交',CANCELLED:'已取消',WAITING_CAPABILITY:'等待能力',NEEDS_REVALIDATION:'待重新核验',DONE:'完成',INTERRUPTED:'已中断'};
function node(tag,text,cls){const el=document.createElement(tag);if(text!==undefined)el.textContent=text;if(cls)el.className=cls;return el}
function notice(text,good=false){$('notice').hidden=false;$('notice').textContent=text;$('notice').className=good?'success':''}
async function api(path,body){const r=await fetch(path,{method:body===undefined?'GET':'POST',headers:body===undefined?{}:{'Content-Type':'application/json','X-WB-CSRF':csrf},body:body===undefined?undefined:JSON.stringify(body)});const value=await r.json();if(!r.ok||value.ok===false)throw new Error(value.error?.message||value.error?.code||'请求未完成');return body===undefined?value:value.data}
function pending(){const raw=sessionStorage.getItem('wb-pending');$('pending').hidden=!raw;return raw?JSON.parse(raw):null}
async function submit(path,body,persist=true){
  if(uiBusy)return;uiBusy=true;controls();
  if(persist){sessionStorage.setItem('wb-pending',JSON.stringify({path,body}));pending()}
  try{const result=await api(path,body);if(persist){sessionStorage.removeItem('wb-pending');pending()}await refresh();return result}
  catch(e){notice(e.message);throw e}
  finally{uiBusy=false;controls()}
}
function controls(){if(!state){for(const el of document.querySelectorAll('button,input,select,textarea'))el.disabled=true;return}const synthetic=state.spaces.find(x=>x.id===spaceId)?.synthetic;const disabled=uiBusy||state.busy||!!synthetic||!state.publication.business_ready;
  for(const id of ['space','conversation','new-conversation','refresh','retry-pending','clear-pending','close-detail'])$(id).disabled=uiBusy;
  $('history-place').disabled=uiBusy||!!synthetic;$('load-history').disabled=disabled||!state.places.length;
  for(const id of ['send-agent','place-name','review-query','report-text','report-place','chat-text','recordable','allow-navigation'])$(id).disabled=disabled;
  for(const f of ['register-form','review-form','report-form'])$(f).querySelector('button').disabled=disabled;
  $('send-agent').disabled=disabled;$('send-agent').title=state.agent_available?'':'请求进入队列，等待 Agent 客户端领取。';
  for(const b of document.querySelectorAll('#tasks .actions button'))b.disabled=uiBusy||state.busy;
  for(const b of document.querySelectorAll('#reviews button'))b.disabled=uiBusy;
  $('stop-agent').hidden=!state.busy;$('stop-agent').disabled=uiBusy;
  $('workspace-note').textContent=state.simulation?'Gazebo 已知仿真地图；预置地点有仿真坐标，新登记名称未绑定几何。':synthetic?'模拟回执验收区；业务输入停用，对账操作可用。':state.test_mode?'自动化验收工作区；界面输入保留测试标记。':'本机用户输入；所有地点默认为未绑定几何。';
  $('simulation-panel').hidden=!state.simulation;
  $('simulation-target').disabled=disabled||!state.simulation?.ready||!state.simulation?.fresh;
  $('simulation-form').querySelector('button').disabled=$('simulation-target').disabled;
  $('simulation-state').textContent=state.simulation?(state.simulation.ready&&state.simulation.fresh?'仿真导航已就绪':'仿真导航不可用')+' · 仅导航回执，不检查设备状态':'';
  if(state.stack_recovery?.phase==='WAITING_LOCALIZATION')$('simulation-state').textContent='等待新仿真会话的 RTAB 定位确认';
  if(state.stack_recovery?.phase==='WAITING_HUMAN_INITIAL_POSE')$('simulation-state').textContent='定位未确认，暂停导航，等待人工提供初值';
  const catalogue=state.rtab_catalogue;$('rtab-panel').hidden=!catalogue;
  $('rtab-map').disabled=uiBusy||state.busy||!catalogue||!state.publication.business_ready;
  $('publish-map').disabled=$('rtab-map').disabled;
  if(catalogue){options('rtab-map',catalogue.maps.map(name=>({name})),'name','name');if($('rtab-map').dataset.active!==catalogue.active){$('rtab-map').value=catalogue.active;$('rtab-map').dataset.active=catalogue.active}
    const activationLabels={ARMED:'等待原发布事务提交',CANDIDATE:'核验新库定位，暂停导航',ROLLBACK:'核验上一库定位，暂停导航',ACTIVE_CONFIRMED:'新库定位已确认',ROLLED_BACK:'已回退并重新确认定位',BLOCKED:'定位未确认，导航暂停'};
    const activationText=activationLabels[state.activation?.phase];
    const detail=catalogue.scope==='RTAB_CONFIRMED_NAVIGATION'?(activationText||'RTAB 在线定位'):'原生数据库快照，未接入实时导航。';
    $('rtab-state').textContent='当前地图 '+catalogue.active+' · '+detail;
  }
}
function options(id,items,key,label){const el=$(id),old=el.value,signature=JSON.stringify(items.map(x=>[x[key],x[label]]));if(el.dataset.signature===signature)return;
 el.replaceChildren();for(const x of items){const o=node('option',x[label]);o.value=x[key];el.append(o)}el.dataset.signature=signature;if(items.some(x=>x[key]===old))el.value=old;
}
function changed(name,value,render){const fp=JSON.stringify(value);if(fingerprints[name]!==fp){fingerprints[name]=fp;render()}}
function button(text,fn,cls='secondary'){const b=node('button',text,cls);b.onclick=async()=>{try{await fn()}catch(e){notice(e.message)}};return b}
function taskAction(task,action,option){return submit('/api/action',{conversation:cid,action:'task_action',fields:{form:task.form,action,...(option?{option_id:option}:{})},nonce:crypto.randomUUID()})}
function renderTasks(){const box=$('tasks');box.replaceChildren();const tasks=state.tasks||[];$('task-count').textContent=state.task_state_available?tasks.length:'未知';
 if(!state.task_state_available){box.append(node('p','发布期间任务状态暂不可读。','empty'));return}
 if(!tasks.length){box.append(node('p','尚无任务。登记地点或发起一次历史复核后，执行状态会显示在这里。','empty'));return}
 for(const t of tasks){const card=node('article',undefined,'task'),top=node('div',undefined,'task-top');top.append(node('div',t.name||t.template_id,'task-name'),node('span',labels[t.state]||t.state,'badge '+(t.state==='FAILED'?'failed':t.state==='SUCCEEDED'?'':'waiting')));card.append(top,node('div',(t.template_id||'')+' · '+t.task_id.slice(-8),'small'));
  const actions=node('div',undefined,'actions');
  if(t.allowed_actions.includes('select'))for(const choice of t.choices)actions.append(button('选择 '+choice.name,()=>taskAction(t,'select',choice.option_id),'choice'));
  if(t.allowed_actions.includes('resume'))actions.append(button('恢复原任务',()=>taskAction(t,'resume')));
  if(t.allowed_actions.includes('cancel'))actions.append(button('取消任务',()=>taskAction(t,'cancel'),'danger'));
  for(const b of actions.children)b.disabled=state.busy||uiBusy;
  card.append(actions);if(t.error)card.append(node('div',t.error,'small'));
  const detail=node('details'),summary=node('summary','执行回执');detail.append(summary,node('pre',JSON.stringify(t,null,2)));card.append(detail);box.append(card);
 }
}
function formSummary(text){try{const d=JSON.parse(text);if(d.execution)return '任务状态：'+(labels[d.execution.state]||d.execution.state);if(d.data?.reports)return '已读取 '+d.data.report_count+' 条历史报告。';return d.status||'操作已返回'}catch{return text}}
function renderMessages(){const box=$('messages');box.replaceChildren();if(!state.messages.length){box.append(node('p','输入真实请求，或先用下方表单建立地点。','empty'));return}
 for(const m of state.messages){const turnState=m.state==='DONE'?(m.kind==='UI_CHAT'?'本轮已结束':'表单已处理'):(labels[m.state]||m.state);const card=node('div',undefined,'message');card.append(node('div',(m.kind==='UI_CHAT'?'用户原文':m.recordable?'报告原文':'用户表单 / 选择')+' · '+turnState+(m.recordable?' · 允许写入地点报告':' · 未授权写入地点报告'),'meta'),node('pre',m.text));
  if(m.kind==='UI_CHAT'&&m.state==='QUEUED')card.append(button('复制 MCP 回合编号',async()=>{await navigator.clipboard.writeText(m.id);notice('回合编号已复制。',true)}));
  if(m.error){card.append(node('p',m.error,'error'));if(m.kind==='UI_CHAT'&&['FAILED','INTERRUPTED'].includes(m.state))card.append(button('重试原请求',()=>submit('/api/retry',{turn_id:m.id},false)))}
  box.append(card);if(m.response){const answer=node('div',undefined,'message assistant');answer.append(node('div',m.kind==='UI_CHAT'?'Agent 答复':'执行器回执','meta'),node('pre',m.kind==='UI_CHAT'?m.response:formSummary(m.response)));box.append(answer)}
 }box.scrollTop=box.scrollHeight;
}
function renderReviews(){const box=$('reviews');box.replaceChildren();const review=state.reviews;
 for(const item of state.binding_reviews||[]){
  const card=node('div',undefined,'review-card');
  card.append(node('strong',item.name+' · 地点绑定待确认'),node('p','地图版本 '+item.map_revision+'，绑定修订 '+item.binding_revision,'hint'));
  if(!item.candidates.length)card.append(node('p','当前没有可核验的节点对应证据，请补充地图维护证据。','hint'));
  const select=node('select');select.setAttribute('aria-label','确认地点绑定候选');
  const placeholder=node('option','请选择候选位置');placeholder.value='';select.append(placeholder);
  for(const option of item.candidates){
   const xyz=option.location.translation_xyz_m.map(v=>Number(v).toFixed(2)).join(', ');
   const entry=node('option','节点 '+option.reference_node_id+' · 位置 '+xyz);entry.value=option.option_id;select.append(entry);
  }
  const note=node('textarea');note.rows=2;note.setAttribute('aria-label','绑定核对说明');
  if(item.candidates.length)card.append(select,note,button('确认所选绑定',async()=>{
   if(!select.value||!note.value.trim())throw new Error('请选择候选并填写核对说明。');
   await submit('/api/review',{space:spaceId,action:'confirm_binding',fields:{form:item.form,option_id:select.value,request_id:crypto.randomUUID(),note:note.value}});
  }));
  box.append(card);
 }
 for(const item of state.stack_reviews||[]){
  const card=node('div',undefined,'review-card');
  card.append(node('strong',(item.status==='RESOLVED'?'已结案':item.status==='HELD'?'已暂挂':'待人工对账')+' · '+item.task_id.slice(-8)),node('p',item.status==='RESOLVED'?'原目标终态已核对。':'旧 Nav2 目标缺少终态回执。','hint'),node('pre',item.goal_uuid));
  if(item.hold_note)card.append(node('p',item.hold_note));
  if(item.status==='WAITING_REVIEW'){
   const note=node('textarea');note.rows=2;note.setAttribute('aria-label','暂挂理由');
   note.value=drafts.get(item.action_id)||'';note.oninput=()=>drafts.set(item.action_id,note.value);
   card.append(note,button('暂挂待对账',async()=>{if(!note.value.trim())throw new Error('请填写暂挂理由。');
    await submit('/api/review',{space:spaceId,action:'hold_unknown',fields:{action_id:item.action_id,request_id:crypto.randomUUID(),note:note.value}})}));
  }
  if(item.status!=='RESOLVED')card.append(button('核对补充回执并结案',async()=>{
   await submit('/api/review',{space:spaceId,action:'resolve_unknown',fields:{action_id:item.action_id,request_id:crypto.randomUUID(),note:'操作员请求核对原目标的执行器终态回执。'}});
  }));
  box.append(card);
 }
 if(!review){box.append(node('p',state.simulation?'本阶段已接入 Gazebo/Nav2 回执；仿真地图发布与管理对账尚未接入。':'当前离线记忆工作区未配置动作回执适配器；待对账任务不会由模型自行生成或放行。','empty'));return}
 const gazebo=state.rtab_catalogue?.scope==='RTAB_CONFIRMED_NAVIGATION';
 box.append(node('p',gazebo?'完成回执来自 Gazebo/Nav2 仿真。':'当前为模拟回执验收空间。完成回执来自 TEST_FIXTURE，不表示机器人执行过现场动作。','hint'));
 if(!review.items.length)box.append(node('p','当前没有尚未处理的回执候选。已接纳决策的后续步骤见下方。','empty'));
 for(const item of review.items){const card=node('div',undefined,'review-card');card.append(node('strong','待对账 · '+item.task_id.slice(-8)),node('pre',item.receipt?.result?.text||'当前回执不可用。'));
  card.append(node('p','回执状态：'+(item.receipt?.state||'未知')+' · '+(item.validation_error||'回执校验通过'),'hint'));
  if(item.allowed_decisions.length){const label=node('label','对账理由');const input=node('textarea');input.rows=2;input.value=drafts.get(item.form)||'';input.setAttribute('aria-label','对账理由');input.oninput=()=>drafts.set(item.form,input.value);card.append(label,input);
    const actions=node('div',undefined,'actions');const resolve=async disposition=>{if(!input.value.trim())throw new Error('请填写对账理由。');await submit('/api/review',{space:spaceId,action:'resolve',fields:{form:item.form,disposition,note:input.value}},false)};
    if(item.allowed_decisions.includes('accept_completed'))actions.append(button('接纳已完成回执',()=>resolve('accept_completed')));
    actions.append(button('保持等待',()=>resolve('hold')));card.append(actions)
  } else if(item.retry_request_id)card.append(node('p','此决策已接纳，请继续原请求，不要再次审批。','hint'));
  box.append(card)
 }
 for(const d of review.decisions){const row=node('div',undefined,'decision'),info=node('div');info.append(node('div',d.id.slice(-8)+' · '+(d.release_status==='DONE'?(d.release_outcome==='retained_previous'?'已解除，保留旧版本':'已解除'):d.status==='APPLIED'?'报告已提交，待解除':d.status==='PENDING'?'已接纳，待恢复':'已记录继续等待'),'small'));const evidence=node('details');evidence.append(node('summary','查看决策记录'),node('pre','操作者：'+d.principal+'\n决定：'+d.disposition+'\n理由：'+d.note));info.append(evidence);row.append(info);
   if(d.next_action==='retry')row.append(button('继续原决策',()=>submit('/api/review',{space:spaceId,action:'retry',fields:{request_id:d.id}},false)));
   if(d.next_action==='finish')row.append(button('继续发布并解除',()=>submit('/api/review',{space:spaceId,action:'finish',fields:{request_id:d.id}},false)));
   if(d.report_id&&state.publication.business_ready)row.append(button('查看已提交原文',async()=>{const full=await api('/api/report',{space:spaceId,report_id:d.report_id});$('detail-text').textContent=full.text;$('detail-source').textContent=full.evidence_class+' · '+full.source_subject;$('detail').showModal()}));
   box.append(row)
 }
}
async function refresh(){const serial=++refreshSerial;const updated=await api('/api/state'+(cid?'?conversation='+encodeURIComponent(cid):''));if(serial!==refreshSerial)return;state=updated;cid=state.conversation.id;spaceId=state.conversation.space;
 $('subject').textContent=state.subject;$('phase').textContent=state.publication.phase+' · 版本 '+state.publication.revision;
 $('phase').className='badge '+(state.publication.business_ready?'':'waiting');$('data-mode').textContent=state.test_mode?'验收数据':'本机用户数据';
 options('space',state.spaces,'id','label');$('space').value=spaceId;options('conversation',state.conversations.filter(x=>x.space===spaceId),'id','title');$('conversation').value=cid;
 options('report-place',state.places,'entity_uuid','name');options('history-place',state.places,'entity_uuid','name');
 changed('messages',state.messages,renderMessages);changed('tasks',[state.tasks,state.busy,state.task_state_available],renderTasks);changed('reviews',[state.reviews,state.stack_reviews,state.binding_reviews],renderReviews);controls();
}
function showHistory(data){const box=$('history');box.replaceChildren();historyCursor=data.cursor;
 box.append(node('div',data.name+' · '+data.entity_uuid.slice(-8),'small'),node('p','几何：'+data.geometry.status+(data.geometry.reason?' / '+data.geometry.reason:'')+(state.simulation?'；仅用于仿真。':'；导航未就绪。'),'hint'));
 if(!data.reports.length)box.append(node('p','这个地点还没有报告。','empty'));
 for(const r of data.reports){const card=node('div',undefined,'report');card.append(node('pre',r.text),node('div',r.evidence_class+' · '+r.source_subject,'small'));
  card.append(button('查看完整原文',async()=>{const full=await api('/api/report',{space:spaceId,report_id:r.report_id});$('detail-text').textContent=full.text;$('detail-source').textContent=full.evidence_class+' · '+full.source_subject+' · '+full.report_id;$('detail').showModal()}));box.append(card)
 }if(data.cursor)box.append(button('下一页',()=>history(true)));
}
async function history(next=false){historyEntity=next?historyEntity:$('history-place').value;if(!historyEntity)throw new Error('请先登记或选择地点。');const fields={entity_uuid:historyEntity};if(next&&historyCursor)fields.cursor=historyCursor;
 const res=await submit('/api/action',{conversation:cid,action:'history',fields,nonce:crypto.randomUUID()});if(res)showHistory(res.result.data)
}
$('register-form').onsubmit=async e=>{e.preventDefault();try{await submit('/api/action',{conversation:cid,action:'register',fields:{name:$('place-name').value},nonce:crypto.randomUUID()});$('place-name').value=''}catch{}};
$('review-form').onsubmit=async e=>{e.preventDefault();try{await submit('/api/action',{conversation:cid,action:'review',fields:{name:$('review-query').value},nonce:crypto.randomUUID()})}catch{}};
$('simulation-form').onsubmit=async e=>{e.preventDefault();try{await submit('/api/action',{conversation:cid,action:'inspect',fields:{name:$('simulation-target').value},nonce:crypto.randomUUID()})}catch{}};
$('publish-map').onclick=async()=>{try{await submit('/api/map',{space:spaceId,map:$('rtab-map').value,request_id:crypto.randomUUID(),expected_revision:state.publication.revision})}catch{}};
$('report-form').onsubmit=async e=>{e.preventDefault();try{const res=await submit('/api/action',{conversation:cid,action:'report',fields:{entity_uuid:$('report-place').value,text:$('report-text').value},nonce:crypto.randomUUID()});if(res?.result.execution?.state==='SUCCEEDED')$('report-text').value=''}catch{}};
$('send-agent').onclick=async()=>{const text=$('chat-text').value;if(!text.trim())return;try{await submit('/api/chat',{conversation:cid,text,recordable:$('recordable').checked,allow_navigation:$('allow-navigation').checked,nonce:crypto.randomUUID()});$('chat-text').value='';$('recordable').checked=false;$('allow-navigation').checked=false}catch{}};
$('stop-agent').onclick=async()=>{const turn=state.messages.findLast(x=>['QUEUED','RUNNING'].includes(x.state));if(turn)try{await submit('/api/stop',{turn_id:turn.id},false)}catch{}};
$('load-history').onclick=()=>history().catch(e=>notice(e.message));$('close-detail').onclick=()=>$('detail').close();
$('refresh').onclick=()=>refresh().catch(e=>notice(e.message));
$('space').onchange=async()=>{const next=state.conversations.find(x=>x.space===$('space').value);cid=next.id;historyCursor=null;$('history').replaceChildren();await refresh()};
$('conversation').onchange=async()=>{cid=$('conversation').value;await refresh()};
$('new-conversation').onclick=async()=>{try{const res=await submit('/api/conversation',{space:spaceId},false);cid=res.conversation_id;await refresh()}catch{}};
$('retry-pending').onclick=async()=>{const p=pending();if(p)try{await submit(p.path,p.body)}catch{}};
$('clear-pending').onclick=()=>{sessionStorage.removeItem('wb-pending');pending()};
controls();
(async()=>{try{const session=await api('/api/session');csrf=session.csrf;$('navigation-consent').hidden=!session.requires_navigation_consent;pending();await refresh();setInterval(()=>{if(!uiBusy)refresh().catch(e=>notice(e.message+'；工作台重启后请刷新页面。'))},2000)}catch(e){notice(e.message)}})();
