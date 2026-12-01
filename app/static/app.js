'use strict';
let csrf='',busy=false,fieldCounter=0;
const $=selector=>document.querySelector(selector);
function setChildren(el,...nodes){el.replaceChildren(...nodes.flat(Infinity).filter(value=>value!==null&&value!==undefined&&value!==false));}
const labels={draft:'草稿',confirmed:'已确认',historical:'旧记录',superseded:'已替代',rejected:'未采用',paused:'暂停',uncertain:'待确认',exploring:'考虑中',coexisting:'同时保留',archived:'已存成笔记',pending:'待确认',approved:'已采用',undecided:'未决定',keep:'保留',cleanup_approved:'标为可以清理',defer:'暂缓',no_archive:'不用另存',knowledge:'知识',idea:'灵感',profile:'个人资料',project:'项目',topic:'主题说明',user:'我',assistant:'助手',system:'系统',tool:'工具',document:'文档',unknown:'未知',chatgpt:'ChatGPT',memo:'备忘录',codex:'Codex',gemini:'Gemini'};
const label=value=>labels[value]||value||'未知';
Object.assign(labels,{partial:'部分已处理',completed:'已处理',withdrawn:'已撤回'});
const suggestionLabel=value=>({archived:'建议存成笔记',no_archive:'建议不用另存',pending:'待确认'}[value]||label(value));
const relationNames={duplicate_of:'重复',extends:'补充',refines:'改进',supersedes:'替代',rejected_in_favor_of:'否决并采用',contradicts:'说法不一致',related_to:'相关'};
const splitIds=value=>value.split(/[,，]/).map(x=>x.trim()).filter(Boolean);
const sourceId=value=>typeof value==='string'?value:value.message_id||value.id;
const chatHash=(cid,mid='')=>'#chat/'+encodeURIComponent(cid)+(mid?'/'+encodeURIComponent(mid):'');
const entryHash=id=>'#entry/'+encodeURIComponent(id);
function h(name,attrs={},...children){const el=document.createElement(name);for(const[k,v]of Object.entries(attrs)){if(k.startsWith('on'))el.addEventListener(k.slice(2).toLowerCase(),v);else if(k==='class')el.className=v;else if(k==='checked')el.checked=v;else if(k==='value')el.value=v;else if(v!==undefined&&v!==null&&v!==false)el.setAttribute(k,v===true?'':v);}for(const child of children.flat(Infinity)){if(child!==undefined&&child!==null&&child!==false)el.append(child instanceof Node?child:document.createTextNode(String(child)));}return el;}
function btn(text,action,primary=false){return h('button',{type:'button',class:primary?'primary':'',onclick:()=>act(action)},text);}
function link(text,href){return h('a',{href},text);}
function input(value='',placeholder=''){return h('input',{type:'text',value,placeholder});}
function select(options,value=''){const el=h('select',{},options.map(x=>h('option',{value:Array.isArray(x)?x[0]:x},Array.isArray(x)?x[1]:label(x))));if(value!=='')el.value=value;return el;}
function field(text,node){node.id||='field-'+(++fieldCounter);return h('div',{class:'compact-field'},h('label',{for:node.id},text),node);}
function check(text,checked=false){const node=h('input',{type:'checkbox',checked});return{node,el:h('label',{class:'check'},node,text)};}
function detail(text,...children){return h('details',{},h('summary',{},text),...children);}
function pretty(value){return h('pre',{class:'snippet technical'},JSON.stringify(value,null,2));}
const displayBody=message=>message?.display_body??message?.body??'';
function webSources(message){
 const sources=message.web_sources||[];
 return sources.length?detail('网页来源 '+sources.length+' 个',...sources.map(source=>
  h('p',{},h('a',{href:source.url,target:'_blank',rel:'noopener noreferrer'},source.title)))):null;
}
function messageBody(message){
 const body=displayBody(message);
 if(message.role==='assistant'&&body.startsWith('[思考记录]\n'))return detail('思考记录',h('pre',{},body));
 const lines=body.split('\n'),plain=[];let structured=false;
 const markers=new Set(['[结构化内容]','[尚未适配的原始内容]','[未知内容块]']);
 for(let i=0;i<lines.length;i++){
  if(markers.has(lines[i])&&i+1<lines.length){try{JSON.parse(lines[i+1]);structured=true;i++;continue;}catch{}}
  plain.push(lines[i]);
 }
 if(structured){const text=plain.join('\n').trim();return h('div',{},text?h('pre',{},text):null,detail('原始格式',h('pre',{},body)));}
 return body?h('pre',{},body):message.web_sources?.length?null:h('pre',{},'空内容');
}

function technical(text,value){const node=detail(text);node.addEventListener('toggle',()=>{if(node.open&&node.childNodes.length===1)node.append(pretty(value));});return node;}
function date(value,time=false){if(!value)return '时间未知';const parsed=new Date(value);if(Number.isNaN(parsed.getTime()))return String(value);return parsed.toLocaleString('zh-CN',{year:'numeric',month:'2-digit',day:'2-digit',...(time?{hour:'2-digit',minute:'2-digit',hour12:false}:{})});}
function stateTag(text,kind=''){return h('span',{class:'tag '+kind},label(text));}
function heading(title,...actions){return h('div',{class:'page-heading row between'},h('h1',{},title),actions.length?h('div',{class:'row'},actions):null);}
function chatLink(chat){return link(chat.title||'未命名聊天',chatHash(chat.id||chat.conversation_id));}
function messageLink(message,text='查看原文'){return link(text,chatHash(message.conversation_id,message.id||message.message_id));}
function recommendation(report){return report.recommendation||report.suggestion||'尚未检查';}
function cleanupStatus(report){
 const decision=report.human_review?.decision;
 const suggestion=recommendation(report);
 if(decision==='keep')return {text:'留着',kind:'keep'};
 if(decision==='defer')return {text:'稍后',kind:''};
 if(decision==='cleanup_approved')return suggestion==='可清理候选'
  ?{text:'已标为可以清理',kind:'good'}:{text:'需重新核对',kind:'warn'};
 if(suggestion==='可清理候选')return {text:'可以清理',kind:'good'};
 if(suggestion==='建议保留')return {text:'建议留着',kind:'keep'};
 if(suggestion==='待人工确认')return {text:'还有问题',kind:'warn'};
 return {text:'待看',kind:''};
}
const readingMessage=message=>message?.reviewable!==false;
function notify(text){if($('#modal').open){let feedback=$('#modal-content .dialog-feedback');if(!feedback){feedback=h('p',{class:'dialog-feedback',role:'alert'});$('#modal-content').append(feedback);}feedback.textContent=text;feedback.scrollIntoView({block:'nearest'});return;}const el=$('#notice');el.textContent=text;el.hidden=false;clearTimeout(notify.timer);notify.timer=setTimeout(()=>el.hidden=true,5000);}
function modal(title,...content){setChildren($('#modal-content'),h('h2',{},title),...content.filter(Boolean));if(!$('#modal').open)$('#modal').showModal();}
function closeModal(){$('#modal').close();}
function readableError(message){
 const rewrites=[
  ['反向遗漏检查不能通过','还有消息没处理好，或原文有变化。请先回看这些消息。'],
  ['尚未满足清理候选门槛','先完成「清理前要做什么」里的检查，再标为可以清理。'],
  ['缺少已核验的 Markdown 归档','找不到保存这条消息的笔记。请先存成笔记，再来确认。'],
  ['批准逐消息归档时没有有效','请先保存有关的草稿，再确认这条消息已经存成笔记。'],
  ['人工覆盖判断存在版本冲突','你后来改过这条消息的处理结果。请根据最新记录重新整理。'],
  ['Markdown 外部修改或版本冲突','这篇笔记已被改过。请重新打开，比较后再保存。'],
  ['Markdown 文件缺失','找不到笔记文件。请先检查文件，再点「更新搜索内容」。'],
  ['Markdown 缺少 YAML','笔记开头的文件信息缺失。请检查原文件。'],
  ['frontmatter','笔记开头的文件信息格式有问题。原文件还在，请检查后再试。'],
  ['关系端点尚未批准','请先保存这两篇笔记，再确认它们的关系。'],
  ['关系端点必须是有效知识条目','请为这项关系选择两篇已有的笔记。'],
  ['语义关系必须有原消息证据','请补充能说明这项关系的聊天原文。'],
 ];
 return rewrites.find(([prefix])=>message.startsWith(prefix))?.[1]||message;
}
async function api(path,body){let response;try{response=await fetch('/api/'+path,{method:body===undefined?'GET':'POST',headers:body===undefined?{}:{'Content-Type':'application/json','X-CSRF-Token':csrf},body:body===undefined?undefined:JSON.stringify(body)});}catch{throw Error('连不上本地应用');}let data;try{data=await response.json();}catch{throw Error('应用没能正常返回结果，请重试');}if(!response.ok)throw Error(readableError(data.error||(typeof data.detail==='string'?data.detail:'操作没有完成')));return data;}
async function act(action){if(busy)return;busy=true;document.querySelectorAll('button').forEach(b=>b.disabled=true);try{await action();}catch(error){notify(error.message||String(error));}finally{busy=false;document.querySelectorAll('button').forEach(b=>b.disabled=false);}}
function resultSummary(title,lines,data){modal(title,...lines.filter(Boolean).map(line=>h('p',{},line)),data?technical('技术详情',data):null);}
function fileResult(title,result){resultSummary(title,[result.path?h('code',{class:'path'},result.path):null],result);}
async function evidence(mid){const m=await api('messages/'+encodeURIComponent(mid)+'/evidence');modal('原文',h('p',{class:'meta'},label(m.role)+' · '+date(m.created_at,true)),messageBody(m),webSources(m),messageLink(m),technical('原始记录',m));}
function sourceReference(source,found){const id=sourceId(source);return h('div',{class:'source-list'},found?.conversation_id?messageLink({...found,id}):btn('查看原文',()=>evidence(id)),source.quote?h('blockquote',{},source.quote):null);}
async function render(){const parts=(location.hash.slice(1)||'search').split('/'),page=parts[0];document.querySelectorAll('nav a').forEach(a=>a.classList.toggle('active',a.dataset.page===page||(page==='chat'&&a.dataset.page==='reviews')||(page==='entry'&&a.dataset.page==='knowledge')||(page==='topic'&&a.dataset.page==='topics')));const names={search:'搜索',imports:'导入',reviews:'整理聊天',chat:'聊天',topics:'主题',topic:'主题',inbox:'待你确认',knowledge:'笔记',entry:'笔记',settings:'设置'};setChildren($('#content'),h('p',{class:'loading'},'加载中…'));try{const pages={search:searchPage,imports:importsPage,reviews:reviewsPage,chat:chatPage,topics:topicsPage,topic:topicPage,inbox:inboxPage,knowledge:knowledgePage,entry:entryPage,settings:settingsPage};await(pages[page]||searchPage)(parts.slice(1).map(decodeURIComponent));}catch(error){setChildren($('#content'),h('div',{class:'connection-error'},h('p',{},error.message),btn('重试',render)));}}
async function searchPage(){
 const query=input('','关键词');query.setAttribute('aria-label','搜索关键词');
 const kind=select([['','类型'],['message','聊天原文'],['knowledge','知识'],['idea','灵感'],['profile','个人资料'],['project','项目'],['topic','主题说明']]);
 const source=select([['','来源'],['chatgpt','ChatGPT'],['codex','Codex'],['memo','备忘录'],['gemini','Gemini']]);
 const status=select([['','笔记状态'],...['confirmed','draft','historical','superseded','paused','uncertain'].map(x=>[x,label(x)])]);
 const topic=select([['','主题'],...(await api('topics')).topics.map(t=>[t.id,t.name])]);
 const from=h('input',{type:'date','aria-label':'开始日期'}),to=h('input',{type:'date','aria-label':'截止日期'}),results=h('div');let searched=false;
 async function run(){searched=true;const data=await api('search?'+new URLSearchParams({q:query.value,type:kind.value,source:source.value,status:status.value,topic:topic.value,from_date:from.value,to_date:to.value}));const messages=(data.messages||[]).filter(readingMessage),entries=data.entries||[];setChildren(results,h('p',{class:'meta result-summary'},`${messages.length} 条消息 · ${entries.length} 篇笔记`),...entries.map(e=>h('div',{class:'list-item'},h('h3',{},link(e.title||e.id,entryHash(e.id))),h('p',{class:'snippet'},(e.body||'').replace(/^---[\s\S]*?---\s*/,'').slice(0,180)))),...messages.map(m=>h('div',{class:'list-item'},h('div',{class:'row between'},chatLink({id:m.conversation_id,title:m.title}),h('span',{class:'meta'},date(m.created_at))),h('p',{class:'snippet'},displayBody(m).slice(0,220)),messageLink(m))));if(!messages.length&&!entries.length)results.append(h('p',{class:'empty'},'无匹配结果'));}
 query.addEventListener('keydown',e=>{if(e.key==='Enter')act(run);});
 setChildren($('#content'),heading('搜索'),h('div',{class:'searchbar'},query,btn('搜索',run,true)),detail('筛选',h('div',{class:'filters'},kind,source,status,topic,from,to)),results);
 const recent=(await api('chats?limit=8')).chats;if(searched)return;setChildren(results,h('h2',{class:'section-title'},'最近聊天'),h('div',{class:'plain-list'},...recent.map(c=>h('div',{class:'list-item row between'},chatLink(c),h('time',{class:'meta'},date(c.updated_at||c.created_at))))));if(!recent.length)results.append(h('p',{class:'empty'},'暂无聊天'));
}
function importReport(result){const c=result.counts||{};return h('div',{},h('p',{},`聊天或文档 ${c.conversations??result.imported_conversations??0} 项 · 内容 ${c.messages??result.new_messages??0} 条`),c.issues?h('p',{class:'status-text'},`${c.issues} 处需要查看`):null,result.skipped_conversations?h('p',{class:'meta'},`${result.skipped_conversations} 项还没导入`):null,technical('查看完整记录',result));}
async function importsPage(){
 const path=input('','文件或文件夹的完整位置'),family=select([['chatgpt','ChatGPT'],['memo','备忘录'],['codex','Codex'],['gemini','Gemini']]),area=h('div');
 async function preview(){setChildren(area,h('p',{class:'loading'},'正在读取并检查文件…'));const data=await api('import-preview',{path:path.value,family:family.value});const selected=[],all=check('全选',true),rows=h('div',{class:'detail-list'});for(const c of data.conversations||[]){const item=check(c.title||'没有标题',true);selected.push({id:c.id,node:item.node});rows.append(h('div',{class:'row between'},item.el,h('span',{class:'meta'},(c.message_count??'?')+' 条内容')));}all.node.addEventListener('change',()=>selected.forEach(x=>x.node.checked=all.node.checked));const issues=data.issues||[];setChildren(area,h('section',{class:'card'},h('h2',{},'可以导入的内容'),importReport(data),detail('选择要导入的内容',all.el,rows),issues.length?detail('有 '+issues.length+' 处需要查看',...issues.slice(0,100).map(x=>h('p',{class:'list-item'},x.detail||x.kind)),issues.length>100?h('p',{class:'meta'},'其余问题可展开“查看完整记录”查看'):null):null,btn('导入选中的内容',async()=>{const selected_ids=selected.filter(x=>x.node.checked).map(x=>x.id);if(!selected_ids.length)throw Error('请至少选一项要导入的内容');const result=await api('import',{path:path.value,family:family.value,source_sha:data.source_sha,selected_ids});await importsPage();modal('导入完成',importReport(result));},true)));}
 const data=await api('status');setChildren($('#content'),heading('导入资料'),h('section',{class:'card'},field('资料来自',family),field('文件或文件夹的位置',path),h('div',{class:'row toolbar'},btn('选择文件',async()=>{const r=await api('pick-source',{});if(r.path)path.value=r.path;}),btn('选择文件夹',async()=>{const r=await api('pick-source',{directory:true});if(r.path)path.value=r.path;}),btn('查看可导入内容',preview,true)),detail('可以读取的文件夹',...data.import_roots.map(x=>h('p',{class:'path'},x)))),area,data.batches.length?h('h2',{class:'section-title'},'导入记录'):null,...data.batches.map(b=>h('section',{class:'list-item'},h('div',{class:'row between'},h('h3',{},label(b.family)),h('span',{class:'meta'},date(b.imported_at,true))),detail('这次导入了什么',h('p',{class:'meta filename'},b.source_name),importReport(JSON.parse(b.report_json)),technical('原始文件的检查记录',{sha256:b.source_sha,path:b.source_path})))));
}
async function reviewsPage(){
 let {reports}=await api('reports');
 let bulk=false;
 const filter=select([['','全部'],['todo','待看'],['keep','留着'],['defer','稍后'],['eligible','可以清理']]);
 const query=input('','搜索聊天');
 filter.setAttribute('aria-label','按处理结果筛选');
 query.setAttribute('aria-label','搜索聊天');
 const selected=new Set();
 const list=h('div',{class:'plain-list'});
 const bulkActions=h('div',{class:'row review-bulk-actions',hidden:true});
 const selectedCount=h('span',{class:'meta','aria-live':'polite'});
 const bulkButton=btn('多选聊天',()=>{
  bulk=!bulk;
  selected.clear();
  bulkButton.textContent=bulk?'退出多选':'多选聊天';
  bulkButton.setAttribute('aria-pressed',String(bulk));
  filter.hidden=bulk;
  draw();
 });
 bulkButton.setAttribute('aria-pressed','false');
 function selectable(report){
  return recommendation(report)==='可清理候选'&&(report.human_review?.decision||'undecided')==='undecided';
 }
 function updateSelection(){
  bulkActions.hidden=!bulk||!selected.size;
  selectedCount.textContent='已选 '+selected.size+' 段';
 }
 bulkActions.append(selectedCount,btn('将所选标为可以清理',async()=>{
  if(!selected.size)return;
  await api('review-batch',{ids:[...selected],decision:'cleanup_approved',reason:'用户确认所选聊天可清理'});
  ({reports}=await api('reports'));
  selected.clear();
  draw();
  notify('所选聊天已标为可以清理');
 },true));
 function matchesFilter(report){
  const decision=report.human_review?.decision||'undecided';
  const eligible=recommendation(report)==='可清理候选';
  if(filter.value==='eligible')return eligible&&(decision==='undecided'||decision==='cleanup_approved');
  if(filter.value==='todo')return !eligible&&(decision==='undecided'||decision==='cleanup_approved');
  return !filter.value||decision===filter.value;
 }
 function draw(){
  const keyword=query.value.trim().toLocaleLowerCase();
  const shown=reports.filter(report=>
   (bulk?selectable(report):matchesFilter(report))&&
   (report.conversation.title||'未命名聊天').toLocaleLowerCase().includes(keyword));
  const rows=shown.map(report=>{
   const chat=report.conversation,title=chat.title||'未命名聊天';
   const {text,kind}=cleanupStatus(report);
   const pick=bulk?h('input',{type:'checkbox',checked:selected.has(chat.id),'aria-label':'选择 '+title}):null;
   if(pick)pick.addEventListener('change',()=>{
    if(pick.checked)selected.add(chat.id);
    else selected.delete(chat.id);
    updateSelection();
   });
   return h('div',{class:'cleanup-row list-item'},pick,
    h('a',{class:'cleanup-row-link',href:chatHash(chat.id)},
     h('div',{},h('span',{class:'cleanup-row-title'},title),
      h('span',{class:'meta'},date(chat.created_at)+' · '+report.message_count+' 条')),
     stateTag(text,kind)));
  });
  setChildren(list,...rows,rows.length?null:h('p',{class:'empty'},bulk?'没有可以一起处理的聊天':'无匹配聊天'));
  updateSelection();
 }
 function filterChanged(){selected.clear();draw();}
 filter.addEventListener('change',filterChanged);
 query.addEventListener('input',filterChanged);
 setChildren($('#content'),heading('整理聊天',link('下载清单','/api/cleanup.csv')),
  h('div',{class:'toolbar row cleanup-toolbar'},query,filter,bulkButton),bulkActions,list);
 draw();
}
function reviewDisclosure(id,title,...children){
 const node=detail(title,...children);
 node.dataset.section=id;
 return node;
}
async function chatPage(args,restore=null){
 const [cid,mid,page]=args;
 const route=location.hash,reviewUrl='review/'+encodeURIComponent(cid);
 const data=await api('chats/'+encodeURIComponent(cid));
 if(location.hash!==route)return;
 const {chat,report}=data;
 const all=data.messages,reading=all.filter(readingMessage),human=report.human_review||{};
 const issues=report.issues||data.issues||[],unresolved=issues.filter(issue=>!issue.resolved);
 const uncovered=(report.uncovered||[]).filter(readingMessage);
 const messageReports=new Map((report.messages||[]).map(message=>[message.id,message]));
 const eligible=recommendation(report)==='可清理候选',chunk=30;
 const found=mid?all.find(message=>message.id===mid):null;
 const auxiliary=found&&!readingMessage(found)?found:null;
 const sourceIndex=auxiliary?all.indexOf(auxiliary):-1;
 const readingIndex=auxiliary?all.slice(0,sourceIndex).filter(readingMessage).length:
  reading.findIndex(message=>message.id===mid);
 const lastPage=Math.max(0,Math.ceil(reading.length/chunk)-1);
 const pageNumber=readingIndex>=0?Math.min(lastPage,Math.floor(readingIndex/chunk)):
  Math.min(lastPage,Math.max(0,Math.floor(Number(page)||0)));
 const start=pageNumber*chunk,messages=reading.slice(start,start+chunk);

 async function change(path,payload,feedback,messageId=null){
  const scroll=window.scrollY;
  const messageNode=messageId?document.getElementById('message-'+messageId):null;
  const top=messageNode?.getBoundingClientRect().top;
  const opened=new Set(Array.from($('#content').querySelectorAll('details[open][data-section]'),node=>node.dataset.section));
  await api(path,payload);
  if(location.hash!==route)return;
  closeModal();
  await chatPage(args,{scroll,messageId,top,opened});
  if(location.hash===route&&feedback)notify(feedback);
 }
 function changeDecision(decision){
  const feedback={keep:'已留着',defer:'已设为稍后',undecided:'已撤销决定',cleanup_approved:'已标为可以清理'};
  const payload=human.reason?{decision}:{decision,reason:'用户在聊天中选择：'+feedback[decision]};
  return change(reviewUrl,payload,feedback[decision]);
 }
 function changeMessage(message,disposition,rationale){
  const feedback={no_archive:'已标记不用另存',pending:'已撤销这条消息的标记',archived:'已确认有笔记'};
  return change(reviewUrl,{action:'message',message_id:message.id,disposition,rationale},feedback[disposition],message.id);
 }
 function changeCheck(key,value,reason){
  return change(reviewUrl,{[key]:value,reason:human.reason||reason},value?'已保存核对结果':'已撤销核对');
 }
 function issueModal(){
  modal('来源问题',...issues.map(issue=>{
   const note=input('','处理结果');
   return h('div',{class:'list-item'},h('p',{},issue.detail),
    issue.message_id?(issue.conversation_id===cid?messageLink({conversation_id:cid,id:issue.message_id}):
     btn('查看原文',()=>evidence(issue.message_id))):null,
    issue.resolved?h('p',{class:'meta'},issue.note):
     h('div',{},field('处理说明',note),
      btn('记录处理',()=>change('issues/'+issue.id,{note:note.value},'已记录处理结果'))));
  }));
 }
 function messageNode(message,originalOnly=false){
  const checked=messageReports.get(message.id);
  const coverage=message.coverage,entries=message.entries||[];
  const covered=checked?.covered??false;
  const oldDecision=coverage?.disposition&&coverage.disposition!=='pending';
  const canVerifyArchive=checked?.entries?.some(entry=>entry.verified);
  const attachments=message.attachments||[];
  const original=reviewDisclosure('raw-'+message.id,'原始记录',h('p',{class:'source-id'},message.id),
   btn('查看原始数据',async()=>modal('原始记录',pretty(await api('messages/'+encodeURIComponent(message.id)+'/evidence')))),
   technical('分支与版本',{branch:message.branch_json,versions:message.versions||[]}));
  let actions,notes;
  if(!originalOnly){
   const createEntry=link('用这条写笔记','#entry/new/'+encodeURIComponent(message.id));
   actions=covered?h('div',{class:'row message-review'},stateTag(coverage.disposition,'good'),
    btn('撤销',()=>changeMessage(message,'pending','用户撤销此条处理判断'))):
    h('div',{class:'row message-review'},
     btn('不用另存',()=>changeMessage(message,'no_archive','用户选择此条无需长期归档')),
     canVerifyArchive?btn('确认已存成笔记',()=>changeMessage(message,'archived','用户确认现有档案已保存此条内容')):null,
     createEntry);
   const note=input(coverage?.rationale||'','可加一句备注');
   notes=h('div',{},field('备注',note),btn('保存备注',()=>change(reviewUrl,
    {action:'message_note',message_id:message.id,note:note.value},'备注已保存',message.id)));
  }
  return h('article',{class:'message '+message.role+(originalOnly?' auxiliary-evidence':''),id:'message-'+message.id},
   h('div',{class:'row between chat-meta'},h('span',{},originalOnly?'原文证据':label(message.role)),
    h('time',{class:'meta'},date(message.created_at,true))),
   originalOnly?h('pre',{},message.body||'空结构节点'):messageBody(message),webSources(message),
   ...(entries.map(entry=>h('p',{class:'source-list'},link(entry.title||entry.id,entryHash(entry.id))))),
   attachments.length?reviewDisclosure('files-'+message.id,'附件 '+attachments.length+' 项',
    ...attachments.map(item=>h('div',{class:'list-item'},h('p',{class:'filename'},item.path),
     h('p',{class:'meta'},item.status==='preserved_unparsed'?'无法读取':label(item.status)),technical('附件来源',item)))):null,
   !originalOnly&&message.parse_status!=='ok'?h('p',{class:'meta'},'内容需检查'):null,
   !originalOnly&&oldDecision&&!covered?h('p',{class:'status-text warn'},'原文或笔记有变化，请再看一遍'):null,
   actions,originalOnly?original:reviewDisclosure('message-options-'+message.id,'更多',notes,original));
 }
 const decision=human.decision||'undecided';
 const {text,kind}=cleanupStatus(report);
 const note=h('textarea',{value:human.reason||'',placeholder:'可以留空'});
 const exemption=h('textarea',{value:human.exemption||'',placeholder:'仍接受哪些风险及原因'});
 const checks=reviewDisclosure('cleanup-checks','清理前要做什么',
  uncovered.length?h('p',{},'在每条消息下选「不用另存」，或把要留下的内容写成笔记。'):null,
  human.semantic_reviewed
   ?h('div',{class:'row cleanup-check'},h('span',{},'已看过哪些内容要留下'),
      btn('撤销',()=>changeCheck('semantic_reviewed',false,'用户撤销内容价值核对')))
   :reading.length?btn('我已看过哪些内容要留',()=>changeCheck('semantic_reviewed',true,'用户确认已核对聊天中哪些内容值得保留')):null,
  unresolved.length?btn('查看 '+unresolved.length+' 项原文或导入问题',issueModal):null,
  report.pending_candidate_batches?.length&&!human.exemption?link('查看还没确认的建议','#inbox'):null,
  human.reverse_reviewed
   ?h('div',{class:'row cleanup-check'},h('span',{},'已回看原文和附件'),
      btn('撤销',()=>changeCheck('reverse_reviewed',false,'用户撤销原文和附件核对')))
   :human.semantic_reviewed&&!uncovered.length&&reading.length
    ?btn('我已回看原文和附件',()=>changeCheck('reverse_reviewed',true,'用户确认已从原文核对遗漏和附件'))
    :null,
  human.semantic_reviewed&&human.reverse_reviewed&&!uncovered.length&&!report.backup?.ok
   ?btn('备份并试着恢复',()=>change('backups',{},'备份已创建')):null,
  reviewDisclosure('cleanup-reasons',eligible?'为什么可以清理':'为什么现在不能清理',
   ...Array.from(new Set([...(report.reasons||[]),...(report.risks||[])]),text=>h('p',{},text)),
   technical('检查记录（技术信息）',{backup:report.backup,semantic_coverage:report.semantic_coverage,data_integrity:report.data_integrity})));
 function nextCleanupStep(){
  if(decision==='keep'||decision==='defer'||eligible)return null;
  if(uncovered.length){
   const nextIndex=auxiliary?readingIndex:readingIndex>=0?readingIndex+1:start;
   const upcoming=new Set(reading.slice(nextIndex).map(message=>message.id));
   const next=uncovered.find(message=>upcoming.has(message.id));
   const previous=uncovered.findLast(message=>message.id!==mid);
   return h('p',{class:'cleanup-blocker'},'还有 '+uncovered.length+' 条待处理 ',
    next?messageLink(next,'看下一条'):previous?messageLink(previous,'看前面待处理'):null);
  }
  if(unresolved.length)return h('p',{class:'cleanup-blocker'},unresolved.length+' 项来源问题待处理');
  if(!reading.length)return h('p',{class:'cleanup-blocker'},'没有可阅读的消息');
  if(report.pending_candidate_batches?.length&&!human.exemption){
   return h('p',{class:'cleanup-blocker'},link('还有建议等你确认','#inbox'));
  }
  if(!human.semantic_reviewed)return h('p',{class:'cleanup-blocker'},'还没确认哪些内容要留');
  if(!human.reverse_reviewed)return h('p',{class:'cleanup-blocker'},'还没回看原文和附件');
  if(!report.backup?.ok)return h('p',{class:'cleanup-blocker'},'还没确认备份能恢复');
  return h('p',{class:'cleanup-blocker'},'还有问题没处理');
 }
 const side=h('section',{class:'card sticky review-summary'},
  h('h2',{},'整段聊天'),stateTag(text,kind),
  h('div',{class:'row cleanup-decisions'},
   decision!=='keep'?btn('留着',()=>changeDecision('keep')):null,
   decision!=='defer'?btn('稍后',()=>changeDecision('defer')):null,
   decision!=='undecided'?btn('撤销决定',()=>changeDecision('undecided')):null,
   eligible&&decision!=='cleanup_approved'?btn('标为可以清理',()=>changeDecision('cleanup_approved'),true):null),
  nextCleanupStep(),
  checks,
  reviewDisclosure('review-note','备注',
   field('备注',note),btn('保存备注',()=>change(reviewUrl,{reason:note.value},'备注已保存')),
   reviewDisclosure('risk-exemption','遇到问题仍想继续',field('还有什么问题，你为什么接受',exemption),
    btn('保存说明',()=>change(reviewUrl,{exemption:exemption.value},'风险说明已保存'))),
   technical('操作记录',report.history||[])),
  reviewDisclosure('chat-tools','更多',
   h('div',{class:'message-actions'},
    btn('比较原文',async()=>{
     const others=(await api('chats?limit=100')).chats.filter(chat=>chat.id!==cid);
     const choice=select(others.map(chat=>[chat.id,chat.title]));
     modal('比较聊天',field('另一段聊天',choice),
      btn('查看差异',async()=>{
       const result=await api('compare?'+new URLSearchParams({left:cid,right:choice.value}));
       modal('原文差异',h('p',{class:'meta'},result.exact_duplicate?'正文完全相同':'正文存在差异'),
        h('pre',{class:'diff'},result.diff||'无差异'),technical('来源记录',result));
      },true));
    }),
    btn('导出给 Codex 整理',async()=>fileResult('已导出',await api('analysis-package',{
     conversation_ids:[cid],questions:'检查未归档信息、旧观念有效性及变化证据；区分暂停与否定、回顾与采纳。',
    }))),
    btn('加入主题',async()=>{
     const choices=(await api('topics')).topics;
     if(!choices.length){modal('加入主题',h('p',{},'暂无主题'),link('创建主题','#topics'));return;}
     const choice=select(choices.map(topic=>[topic.id,topic.name]));
     modal('加入主题',field('主题',choice),
      btn('加入',()=>change('topics/'+choice.value,{action:'assign',conversation_ids:[cid]},'已加入主题'),true));
    }))));
 const pageLink=number=>chatHash(cid)+'//'+number;
 const pagination=()=>reading.length>chunk?h('div',{class:'row between pagination'},
  h('span',{class:'meta'},(start+1)+'–'+(start+messages.length)+' / '+reading.length),
  h('div',{class:'row'},pageNumber>0?link('上一页',pageLink(pageNumber-1)):null,
   pageNumber<lastPage?link('下一页',pageLink(pageNumber+1)):null)):null;
 const nodes=messages.map(message=>messageNode(message));
 if(auxiliary)nodes.splice(readingIndex-start,0,messageNode(auxiliary,true));
 setChildren($('#content'),heading(chat.title||'未命名聊天',link('返回聊天列表','#reviews')),
  data.topics.length?h('div',{class:'row chat-meta'},...data.topics.map(topic=>link(topic.name,'#topic/'+topic.id))):null,
  technical('聊天信息',{original_id:chat.original_id,created_at:chat.created_at,updated_at:chat.updated_at,
   metadata:chat.metadata_json,batches:data.batches.map(batch=>({id:batch.id,source_sha:batch.source_sha,family:batch.family}))}),
  h('div',{class:'split'},side,h('section',{class:'reading-pane'},pagination(),
   ...nodes,nodes.length?null:h('p',{class:'empty'},'没有可阅读的消息'),pagination())));
 if(restore){
  for(const node of $('#content').querySelectorAll('details[data-section]'))node.open=restore.opened.has(node.dataset.section);
  const message=restore.messageId?document.getElementById('message-'+restore.messageId):null;
  if(message&&restore.top!==undefined){
   window.scrollTo(0,window.scrollY+message.getBoundingClientRect().top-restore.top);
   message.querySelector('.message-review button')?.focus({preventScroll:true});
  }else window.scrollTo(0,restore.scroll);
 }else if(mid)document.getElementById('message-'+mid)?.scrollIntoView();
}
async function topicsPage(){
 const data=await api('topics');
 function create(){const name=input('','名称'),aliases=input('','逗号分隔');modal('新建主题',field('名称',name),detail('其他叫法',field('其他叫法',aliases)),btn('创建主题',async()=>{await api('topics',{name:name.value,aliases:splitIds(aliases.value)});closeModal();await render();},true));}
 setChildren($('#content'),heading('主题',btn('新建主题',create,true),data.topics.length?btn('撤销上次主题调整',async()=>{await api('topics/undo',{});await render();}):null),h('div',{class:'plain-list'},...data.topics.map(t=>h('div',{class:'list-item row between'},link(t.name,'#topic/'+t.id),h('span',{class:'meta'},t.conversation_count+' 段聊天')))),!data.topics.length?h('p',{class:'empty'},'暂无主题'):null);
}
async function topicPage([tid]){
 const data=await api('topics/'+tid),topic=data.topic,chats=data.conversations||[],entries=data.entries||[],titleById=new Map(entries.map(e=>[e.id,e.title]));
 async function adjust(){const topics=(await api('topics')).topics.filter(x=>x.id!==tid),target=select(topics.map(x=>[x.id,x.name])),name=input('','新主题名称'),chosen=chats.map(c=>({id:c.id,check:check(c.title)}));modal('调整主题',topics.length?detail('并入另一个主题',field('选一个主题',target),btn('并入所选主题',async()=>{await api('topics/'+tid,{action:'merge',target_id:target.value});closeModal();location.hash='#topic/'+target.value;})):null,detail('把聊天移到新主题',field('新主题名称',name),...chosen.map(x=>x.check.el),btn('移到新主题',async()=>{await api('topics/'+tid,{action:'split',name:name.value,conversation_ids:chosen.filter(x=>x.check.node.checked).map(x=>x.id)});closeModal();location.hash='#topics';})));}
 const from=select(entries.map(e=>[e.id,e.title])),to=select(entries.map(e=>[e.id,e.title])),relation=select(Object.entries(relationNames)),sources=input('','原消息编号，用逗号隔开'),confirmed=check('我看过原文，并确认这两篇的关系'),aliases=JSON.parse(topic.aliases_json||'[]');
 setChildren($('#content'),heading(topic.name,btn('导出给 Codex 整理',async()=>fileResult('已导出',await api('analysis-package',{conversation_ids:chats.map(c=>c.id),questions:'重建演变和当前有效结论，核对旧观念及暂停/采纳的证据。'}))),btn('调整主题',adjust)),aliases.length?h('p',{class:'meta'},aliases.join('、')):null,(data.events||[]).length?h('section',{class:'timeline'},...data.events.map(e=>h('div',{class:'list-item'},h('time',{class:'meta'},e.event_time?date(e.event_time):'时间未知'),h('h3',{},link(e.entry.title,entryHash(e.entry.id))),...e.sources.map(m=>h('p',{},messageLink(m)))))):null,h('section',{},h('h2',{class:'section-title'},'聊天'),...chats.map(c=>h('div',{class:'list-item row between'},chatLink(c),h('time',{class:'meta'},date(c.created_at))))),detail('笔记之间的关系',...(data.relations||[]).map(r=>h('div',{class:'list-item'},h('p',{},(titleById.get(r.from_id)||r.from_id)+' · '+(relationNames[r.relation]||r.relation)+' · '+(titleById.get(r.to_id)||r.to_id)),h('span',{class:'meta'},label(r.status)))),entries.length?detail('添加关系',field('第一篇笔记',from),field('关系',relation),field('第二篇笔记',to),field('原消息编号',sources),confirmed.el,btn('保存关系',async()=>{await api('relations',{relation:{from_id:from.value,to_id:to.value,relation:relation.value,sources:splitIds(sources.value)},confirmed:confirmed.node.checked});await render();},true)):null));
}
async function knowledgePage(){
 const query=input('','搜索笔记');query.setAttribute('aria-label','搜索笔记');const list=h('div',{class:'plain-list'});
 async function run(){const data=await api('entries?'+new URLSearchParams({q:query.value}));setChildren(list,...data.entries.map(e=>h('div',{class:'list-item row between'},link(e.title||e.id,entryHash(e.id)),h('span',{class:'meta'},label(e.status)+' · '+date(e.updated_at)))));if(!data.entries.length)list.append(h('p',{class:'empty'},'暂无笔记'));}
 query.addEventListener('keydown',e=>{if(e.key==='Enter')act(run);});setChildren($('#content'),heading('笔记',link('新建笔记','#entry/new')),h('div',{class:'toolbar row'},query,btn('搜索',run),btn('更新搜索内容',async()=>indexResult(await api('reindex',{})))),list);await run();
}
function indexResult(result){resultSummary('搜索内容已更新',[`已读取 ${result.indexed||0} 篇笔记`,result.errors?.length?`${result.errors.length} 个文件没能读取，请查看记录`:null],result);}
async function entryPage([eid,source]){
 const entry=eid==='new'?{metadata:{id:'',type:'knowledge',status:'draft',sources:source?[source]:[],related_ids:[]},body:''}:await api('entries/'+encodeURIComponent(eid)),metadata=entry.metadata||entry,title=input(metadata.title||entry.title||'','标题'),body=h('textarea',{class:'editor',value:entry.body||''}),stableId=input(metadata.id||entry.id||'','自动生成');if(eid!=='new')stableId.disabled=true;
 const type=select(['knowledge','idea','profile','project','topic'],{ideas:'idea',projects:'project',topics:'topic'}[metadata.type]||metadata.type||'knowledge'),status=select(['draft','confirmed','historical','superseded','rejected','paused','uncertain','exploring','coexisting','archived'],metadata.status||'draft'),sourceIds=input((metadata.sources||[]).map(sourceId).join(', ')),related=input((metadata.related_ids||[]).join(', ')),sources=h('div',{class:'source-list'});
 for(const item of metadata.sources||[]){const found=(entry.sources||[]).find(x=>(x.id||x.message_id)===sourceId(item));sources.append(sourceReference(item,found));}
 async function save(){const next={...metadata,id:stableId.value||undefined,title:title.value,type:type.value,status:status.value,sources:splitIds(sourceIds.value).map(id=>(metadata.sources||[]).find(x=>sourceId(x)===id)||id),related_ids:splitIds(related.value)};const result=await api('entries',{metadata:next,body:body.value,expected_hash:entry.hash||entry.body_hash}),hash=entryHash(result.id||result.metadata.id);if(location.hash===hash)await render();else location.hash=hash;notify('已保存');}
 async function history(){const data=await api('entries/'+encodeURIComponent(eid)+'/history');modal('历史版本',...data.versions.map(v=>h('div',{class:'list-item row between'},h('time',{},date(v.created_at,true)),btn('恢复此版本',async()=>{await api('entries/'+encodeURIComponent(eid)+'/restore',{version_id:v.id,expected_hash:entry.hash||entry.body_hash});closeModal();await render();}))),!data.versions.length?h('p',{class:'empty'},'暂无历史版本'):null);}
 setChildren($('#content'),heading(eid==='new'?'新建笔记':'编辑笔记',btn('保存',save,true),eid!=='new'?btn('历史版本',history):null),field('标题',title),h('div',{class:'row toolbar'},field('类型',type),field('状态',status)),field('笔记内容',body),(metadata.sources||[]).length?detail('来源 '+metadata.sources.length+' 条',sources):null,detail('编号和文件信息',field('笔记编号',stableId),field('原消息编号',sourceIds),field('相关笔记编号',related),entry.path?h('p',{class:'path'},entry.path):null,technical('文件信息（技术）',metadata)));
}
function coverageView(audit){
 const pending=audit.pending||[],counts=audit.suggestion_counts||{};
 return h('section',{},h('p',{class:'meta'},`${audit.proposed} / ${audit.total} 条有处理建议`),counts.pending?h('p',{class:'status-text'},`${counts.pending} 条仍待确认`):null,
  pending.length?detail('待确认 '+pending.length+' 条',...pending.map(m=>h('div',{class:'list-item'},messageLink(m),h('p',{},m.rationale),h('p',{class:'snippet'},m.body)))):null,
  audit.omitted.length?h('div',{},h('h3',{},'没有建议的消息 '+audit.omitted.length+' 条'),...audit.omitted.map(m=>h('div',{class:'list-item'},messageLink(m),h('p',{class:'snippet'},m.body)))):null);
}
async function candidateResult(result){const results=result.results||[result],nodes=[];for(const item of results){nodes.push(h('p',{},item.duplicate?'这组建议已导入':`${item.candidate_count||0} 篇草稿 · ${item.message_review_count||0} 条处理建议`));if(item.coverage_audit)nodes.push(h('p',{class:'status-text'},'没有建议 '+item.coverage_audit.omitted_message_ids.length+' 条'+(item.coverage_audit.suggestion_counts?.pending?' · 待确认 '+item.coverage_audit.suggestion_counts.pending+' 条':'')));if(item.id)nodes.push(btn('看哪些消息没提到',async()=>modal('哪些消息还没处理',coverageView(await api('candidates/'+encodeURIComponent(item.id)+'/coverage')))));nodes.push(technical('文件检查记录',item));}modal('已导入建议',...nodes);}
function reviewCount(count,space=''){
 const withdrawn=count.withdrawn||0,total=count.total-withdrawn;
 return `${total-count.pending}${space}/${space}${total}`+(withdrawn?` · 撤回 ${withdrawn}`:'');
}
function reviewProgress(state){
 const counts=state.visible_counts||state.counts;
 return h('div',{class:'batch-progress'},...Object.entries({candidate:'草稿',message:'消息',relation:'关系'})
  .filter(([kind])=>counts[kind].total).map(([kind,name])=>h('span',{},name+' '+reviewCount(counts[kind],' '))));
}
const waitingCandidateCount=state=>state.visible_remaining_count??state.remaining_count;
async function openCandidateReview(batch){
 const payload=JSON.parse(batch.payload_json),base='candidates/'+encodeURIComponent(batch.id),context=await api(base+'/context');
 let state=await api(base+'/state'),kind='candidate',filter='pending',page=0,feedback='';
 const selected={candidate:new Set(),message:new Set(),relation:new Set()},opened=new Set(),pageSize=20;
 const groups={candidate:payload.candidates||[],
  message:(payload.message_reviews||[]).filter(item=>readingMessage(context.messages[item.message_id])),
  relation:payload.relations||[]};
 const names={candidate:'草稿',message:'消息',relation:'关系'},ids=(item,k)=>k==='message'?item.message_id:item.id;
 const titles={...context.entry_titles,...Object.fromEntries(groups.candidate.map(c=>[c.id,c.title]))};
 if(!groups[kind].length)kind=Object.keys(groups).find(k=>groups[k].length)||'candidate';
 function displayedCount(k){
  if(state.visible_counts)return state.visible_counts[k];
  if(k!=='message')return state.counts[k];
  return {total:groups.message.length,pending:groups.message.filter(item=>state.items.message[item.message_id].status==='pending').length};
 }
 if(!Object.keys(groups).some(k=>displayedCount(k).pending))filter='all';
 function capture(){for(const node of document.querySelectorAll('[data-review-id]'))node.open?opened.add(node.dataset.reviewId):opened.delete(node.dataset.reviewId);return $('#modal').scrollTop;}
 async function peek(mid){const scroll=capture(),m=await api('messages/'+encodeURIComponent(mid)+'/evidence');modal('原文',btn('返回建议',()=>draw(scroll)),h('p',{class:'meta'},label(m.role)+' · '+date(m.created_at,true)),messageBody(m),webSources(m),messageLink(m),technical('原始记录',m));}
 function source(source){
  const mid=sourceId(source),message=context.messages[mid];
  const name=message?.title?[message.family?label(message.family):null,message.title].filter(Boolean).join(' · '):'查看原文';
  return h('div',{class:'source-list'},btn(name,()=>peek(mid)),source.quote?h('blockquote',{},source.quote):null,
   message?.source_changed?h('p',{class:'status-text warn'},'当前原文已更新'):null);
 }
 function chosen(){return Object.fromEntries(Object.entries(selected).map(([k,set])=>[k+'_ids',[...set]]));}
 async function decide(action,selection,reason='',scroll=capture()){
  const result=await api(base+'/items',{action,...selection,reason});
  state=result.review_state;
  for(const k of Object.keys(selected))for(const id of selected[k])if(state.items[k][id]?.status!=='pending')selected[k].delete(id);
  feedback=(action==='approve'&&result.entries?.length===result.processed_count?'笔记已保存':
   (action==='approve'?'已处理 ':'未采用 ')+result.processed_count+' 项')+
   (result.unresolved_references?.length?' · 有关的草稿还没处理':'');
  draw(scroll);await inboxPage();
 }
 function reject(selection,title){const scroll=capture(),reason=h('textarea',{placeholder:'不采用的原因'});modal(title,field('理由',reason),h('div',{class:'row'},btn('返回建议',()=>draw(scroll)),btn('确认不采用',async()=>{if(!reason.value.trim())throw Error('请填写不采用的原因');await decide('reject',selection,reason.value,scroll);},true)));reason.focus();}
 function selectionFor(k,id){return {[k+'_ids']:[id]};}
 function itemNode(item,k,index){
  const id=ids(item,k),record=state.items[k][id],pending=record.status==='pending',message=context.messages[id];
  const title=k==='candidate'?item.title:k==='message'?(message?.body.trim().replace(/\s+/g,' ')||'空内容'):(titles[item.from_id]||item.from_id)+' · '+(relationNames[item.relation]||item.relation)+' · '+(titles[item.to_id]||item.to_id);
  const resultLabel=k==='candidate'&&record.status==='approved'?'已存成笔记':record.status;
  const summary=h('summary',{},h('span',{class:'review-item-title'},title),pending?null:stateTag(resultLabel,record.status==='approved'?'good':''));
  let pick;
  if(pending){
   pick=h('input',{type:'checkbox',class:'item-select','aria-label':'选择 '+title,checked:selected[k].has(id)});
   pick.addEventListener('change',()=>{pick.checked?selected[k].add(id):selected[k].delete(id);updateToolbar();});
  }
  const parts=[];
  if(k==='candidate')parts.push(pending&&item.target_entry_id?h('p',{class:'meta'},link('查看要修改的笔记',entryHash(item.target_entry_id))):null,
   h('pre',{},item.body),item.conflicts?.length?detail('说法不一致的地方',...item.conflicts.map(t=>h('p',{},t))):null,
   item.unresolved_questions?.length?detail('还没解决的问题',...item.unresolved_questions.map(t=>h('p',{},t))):null,
   detail('来源 '+item.sources.length+' 条',...item.sources.map(source)));
  if(k==='message')parts.push(h('p',{class:'meta'},label(message?.role)+' · '+date(message?.created_at,true)),h('p',{class:'status-text'},suggestionLabel(item.disposition)),h('p',{},item.rationale),message?.source_changed?h('p',{class:'status-text'},'原文有变化，请根据新原文重新整理。'):null,btn('查看原文',()=>peek(id)));
  if(k==='relation'){
   parts.push(h('p',{class:item.rationale?'':'meta'},item.rationale||'只给了原文，没解释为什么这两篇有关。'));
   const evidence=detail('来源 '+item.sources.length+' 条',...item.sources.map(source));
   if(item.sources.some(s=>s.quote))evidence.open=true;
   parts.push(evidence);
  }
  if(pending){
   const approveText=k==='candidate'?(item.target_entry_id?'保存修改':'存成笔记'):
    k==='relation'?'确认这项关系':item.disposition==='pending'?'先不决定':'照建议办';
   const rejectText=k==='candidate'?'不采用这篇':k==='message'?'不采用这条建议':'不采用这项关系';
   parts.push(h('div',{class:'item-review-actions row'},
    btn(approveText,()=>decide('approve',selectionFor(k,id)),true),
    btn(rejectText,()=>reject(selectionFor(k,id),rejectText))));
  }
  else {
   if(record.reason)parts.push(h('p',{class:'item-review-status meta'},record.reason));
   if(k==='candidate'&&record.status==='approved'){
    parts.push(link('查看笔记',entryHash(record.result.entry_id||item.target_entry_id||id)));
    const unresolved=record.result.unresolved_related_ids||[];
    if(unresolved.length)parts.push(detail('有关的草稿还有 '+unresolved.length+' 篇',...unresolved.map(ref=>h('p',{},titles[ref]||ref))));
   }
  }
  const visibleRecord=record.withdrawn_related_ids?.length?{...item,related_ids:item.related_ids.filter(ref=>!record.withdrawn_related_ids.includes(ref))}:item;
  parts.push(technical('记录',visibleRecord));
  const key=k+':'+id,node=h('details',{class:'candidate-draft','data-review-id':key},summary,...parts);
  node.open=opened.has(key)||(opened.size===0&&index===0);
  return h('div',{class:'candidate-row list-item'},pick,node);
 }
 let selectionToolbar;
 function updateToolbar(){const total=Object.values(selected).reduce((sum,set)=>sum+set.size,0);selectionToolbar.hidden=!total;setChildren(selectionToolbar,h('span',{class:'meta'},'已选 '+total+' 项'),btn('采用所选',()=>decide('approve',chosen()),true),btn('不采用所选',()=>reject(chosen(),'不采用所选')),btn('取消选择',()=>{for(const set of Object.values(selected))set.clear();draw(capture());}));}
 function draw(scroll=0){
  const tabs=h('div',{class:'review-tabs',role:'group','aria-label':'建议类型'},...Object.keys(groups).filter(k=>groups[k].length).map(k=>{
   const count=displayedCount(k);
   const tab=btn(`${names[k]} ${reviewCount(count)}`,()=>{capture();feedback='';kind=k;page=0;draw();});
   tab.setAttribute('aria-pressed',String(kind===k));return tab;
  }));
  const choices=select([['pending','待处理'],['all','全部'],['approved','已采用'],['rejected','未采用']],filter);choices.setAttribute('aria-label','按处理结果筛选');choices.addEventListener('change',()=>{capture();filter=choices.value;page=0;draw();});
  const shown=groups[kind].filter(item=>filter==='all'||state.items[kind][ids(item,kind)].status===filter);page=Math.min(page,Math.max(0,Math.ceil(shown.length/pageSize)-1));
  selectionToolbar=h('div',{class:'review-item-toolbar row',hidden:true});
  const list=h('div',{class:'candidate-items'},...shown.slice(page*pageSize,(page+1)*pageSize).map((item,index)=>itemNode(item,kind,index)));
  if(!shown.length)list.append(h('p',{class:'empty'},filter==='pending'?'暂无待处理项':'暂无记录'));
  const tools=detail('查看这组建议',h('div',{class:'row toolbar'},btn('看改了什么',async()=>{const saved=capture(),result=await api(base+'/diffs');modal('修改前后',btn('返回建议',()=>draw(saved)),...result.diffs.filter(item=>item.kind!=='message_review'||readingMessage(context.messages[item.message_id])).map(item=>item.kind==='message_review'?h('section',{class:'list-item'},h('p',{},`${label(item.previous?.disposition||'pending')} → ${suggestionLabel(item.proposed.disposition)}`),h('p',{},item.proposed.rationale)):h('section',{class:'list-item'},h('h3',{},titles[item.id]||'草稿'),h('pre',{class:'diff'},item.diff||'正文没有变化'))));}),btn('哪些消息还没处理',async()=>{const saved=capture(),audit=await api(base+'/coverage');modal('哪些消息还没处理',btn('返回建议',()=>draw(saved)),coverageView(audit));})),payload.conflicts?.length?detail('这组建议有不一致的地方',...payload.conflicts.map(t=>h('p',{},t))):null,payload.unresolved_questions?.length?detail('还没解决的问题',...payload.unresolved_questions.map(t=>h('p',{},t))):null,technical('建议文件信息',{id:batch.id,package_id:payload.package_id,digest:batch.digest}));
  const pages=shown.length>pageSize?h('div',{class:'row between pagination'},h('span',{class:'meta'},`${page*pageSize+1}–${Math.min((page+1)*pageSize,shown.length)} / ${shown.length}`),h('div',{class:'row'},page?btn('上一页',()=>{capture();page--;draw();}):null,(page+1)*pageSize<shown.length?btn('下一页',()=>{capture();page++;draw();}):null)):null;
  modal('看看这些建议',h('div',{class:'row between review-controls'},tabs,choices),feedback?h('p',{class:'review-success',role:'status'},feedback):null,selectionToolbar,list,pages,tools);
  updateToolbar();$('#modal').scrollTop=scroll;
 }
 draw();
}
async function inboxPage(){
 const data=await api('candidates'),filename=input('','建议文件名.json'),json=h('textarea',{class:'editor',placeholder:'建议文件内容'});
 const batchNodes=data.batches.map(batch=>{
  const {candidates=[]}=JSON.parse(batch.payload_json);
  const name=candidates.length?candidates[0].title+(candidates.length>1?' 等':''):'一组整理建议';
  const state=batch.review_state,hasPending=waitingCandidateCount(state)>0;
  if(state.visible_counts&&state.total_count&&!Object.values(state.visible_counts).some(count=>count.total))return null;
  const status=!hasPending&&state.remaining_count?'completed':state.status;
  return h('section',{class:'card review-batch'},h('div',{class:'row between'},h('h3',{class:'batch-title'},name),stateTag(status)),reviewProgress(state),h('div',{class:'row between'},h('time',{class:'meta'},date(batch.imported_at,true)),btn(hasPending?'查看建议':'查看',()=>openCandidateReview(batch),hasPending)));
 });
 const pendingNodes=batchNodes.filter((node,i)=>node&&waitingCandidateCount(data.batches[i].review_state)>0);
 const processedNodes=batchNodes.filter((node,i)=>node&&!waitingCandidateCount(data.batches[i].review_state));
 setChildren($('#content'),heading('待你确认'),detail('导入建议文件',field('文件名',filename),btn('检查并导入',async()=>{const r=await api('candidates/read-inbox',{filename:filename.value});await inboxPage();await candidateResult(r);},true),detail('粘贴 JSON 文件内容',field('JSON',json),btn('检查并导入',async()=>{const r=await api('candidates',JSON.parse(json.value));await inboxPage();await candidateResult(r);},true))),...pendingNodes,!pendingNodes.length?h('p',{class:'empty'},'没有等你确认的建议'):null,processedNodes.length?detail('已处理 '+processedNodes.length+' 组',...processedNodes):null);
}
async function settingsPage(){
 const data=await api('status');
 const wordHelp=detail('用词说明',...[
  ['不用另存','给这条消息做个标记，原文还在。'],
  ['用这条写笔记','打开编辑页，并附上回到这条原文的入口。写完后点保存。'],
  ['存成笔记 / 保存修改','前者新增一篇笔记，后者更新已有笔记。选「不采用」只记录你不接受这份建议。'],
  ['整段聊天','这里的选择管完整聊天。标为可以清理只记在这个工具里，原平台的聊天还在。'],
  ['Markdown（.md）','笔记的文字文件，可以用普通文本编辑器打开。'],
  ['JSON / JSONL','程序能读的文字文件，用来导入聊天或整理建议。'],
  ['CSV','表格文件，下载的清单可用 Excel 打开。'],
  ['SQLite 数据库','保存聊天和你做过哪些整理的本地文件。笔记正文放在 .md 文件里。'],
  ['索引','便于查找的记录。用其他编辑器改完笔记，点「更新搜索内容」让网页重新读一遍。'],
  ['哈希（SHA-256）','像文件的指纹，用来检查文件有没有变动。'],
 ].map(([word,meaning])=>h('p',{},h('strong',{},word+'　'),meaning)));
 setChildren($('#content'),heading('设置'),h('section',{class:'card'},h('h2',{},'资料存在哪里'),...Object.entries({'笔记和原始文件':data.vault,'聊天和整理记录':data.database,备份:data.backups_path}).map(([name,value])=>h('div',{class:'path-row'},h('label',{},name),h('code',{class:'path'},value))),detail('这些资料的先后顺序',h('p',{},data.source_context))),h('div',{class:'row toolbar'},btn('检查资料是否完整',async()=>{const r=await api('integrity',{});resultSummary(r.program_integrity_ok?'文件和原文链接检查通过':'发现需要查看的问题',[`${r.message_count} 条消息 · 已检查 ${r.sources.reduce((sum,s)=>sum+(s.files_verified||0),0)} 个原始文件`,r.unresolved_parsing_or_scope_issues?`还有 ${r.unresolved_parsing_or_scope_issues} 处内容或附件需要查看`:null],r);}),btn('保存一份备份',async()=>{const r=await api('backups',{});await settingsPage();resultSummary('备份已保存',[r.restore_drill?'已在另一个文件夹试过恢复，检查通过':'还没确认这份备份能否恢复',h('code',{class:'path'},r.path)],r);},true),btn('更新搜索内容',async()=>indexResult(await api('reindex',{})))),h('h2',{class:'section-title'},'已保存的备份'),...data.backups.map(b=>h('section',{class:'list-item'},h('div',{class:'row between'},h('time',{},date(b.created_at,true)),h('span',{class:'meta'},b.verified_at?'已试过恢复':'还没试过恢复')),detail('检查或恢复这份备份',h('p',{class:'path'},b.path),h('div',{class:'row'},btn('检查这份备份',async()=>{const r=await api('backups/'+b.id+'/verify',{});resultSummary('备份检查完成',[r.restore_drill?'已试过恢复，检查通过':'还没确认这份备份能否恢复'],r);}),btn('恢复到新文件夹',async()=>fileResult('已恢复到新文件夹',await api('backups/'+b.id+'/restore',{}))))))),!data.backups.length?h('p',{class:'empty'},'还没有备份'):null,wordHelp);
}
$('#modal .close').addEventListener('click',closeModal);
window.addEventListener('hashchange',()=>{closeModal();render();});
api('session').then(session=>{csrf=session.csrf;return render();}).catch(error=>{setChildren($('#content'),h('div',{class:'connection-error'},h('p',{},error.message),btn('重试',()=>location.reload())));});
