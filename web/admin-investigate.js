'use strict';
(() => {
const endpoint='/admin/investigations';
const {api,getJSON}=Sherpa;
let draft='',pending=null;
const notice=document.createElement('small');
function quote(id,text){
  draft='回答 A-'+id+' を調べてください。'+(text?'\n引用\n'+text:'');
}
const {node,button,renderThread,investigationView}=investigationUI;
function showDestination(send,state){
  const d=state.info.destination;
  const label=d?d.kind+' / '+d.host+' / '+d.model:state.info.problem;
  send.previousElementSibling.textContent=label;
  state.modelName.textContent=label;
  send.disabled=!d||state.busy||!!state.savedId;
}
function bindHistory({query,who,list,send,input,fail},state,open){
  let version=0,offset=0;
  async function refresh(){
    const generation=++version;
    const result=await getJSON(endpoint+'?'+new URLSearchParams({q:query.value,participant:who.value,offset}));
    if(version!==generation)return;
    const info=state.info=result;
    if(!input.value.trim())state.draftTarget=info.destination?.target;
    showDestination(send,state);
    list.replaceChildren();
    for(const item of info.items){
      const b=button(item.title,()=>open(item.id));
      b.append(node('small','開始 '+item.creator+' '+Sherpa.fmtDateTime(item.created_at)+' ／ 更新 '+item.editor+' '+Sherpa.fmtDateTime(item.updated_at)));
      if(item.excerpt)b.append(node('span',item.excerpt));
      list.append(b);
    }
    if(!info.items.length)list.append(node('p','該当する調査はありません。'));
    if(offset)list.append(button('前へ',()=>{offset-=50;refresh().catch(fail);}));
    if(info.more)list.append(button('次へ',()=>{offset+=50;refresh().catch(fail);}));
  }
  let timer;
  query.oninput=who.oninput=()=>{version++;clearTimeout(timer);offset=0;timer=setTimeout(()=>refresh().catch(fail),250);};
  return refresh;
}
async function follow(view,state,refresh,open){
  const {root,send,input,status,fail}=view;
  const job=pending;
  state.opening++;
  state.busy=true;
  input.setAttribute('aria-busy','true');
  input.disabled=true;
  if(!state.record)view.chat.inert=true;
  showDestination(send,state);
  const progress=investigationUI.showProgress(status,job.started);
  try{
    const r=await job.request;
    notice.textContent='（調査完了）';
    if(!root.isConnected)return;
    progress.loading();
    state.savedId=r.id;
    await refresh();
    if(root.isConnected)await open(r.id,true);
  }catch(e){
    notice.textContent='（要確認）';
    if(state.savedId){
      status.textContent='調査は完了しましたが、結果を取得できませんでした。';
      status.append(button('結果を再取得',()=>follow(view,state,refresh,open)));
    }else{
      fail(e);
      if(root.isConnected)refresh().catch(fail);
    }
  }finally{
    progress.stop();
    job.running=false;
    if(root.isConnected&&!state.savedId)pending=null;
    if(!pending)notice.remove();
    state.busy=false;
    input.removeAttribute('aria-busy');
    input.disabled=!!state.savedId;
    view.chat.inert=false;
    showDestination(send,state);
  }
}
function bindSubmit(view,state,refresh,open){
  const {send,input,status}=view;
  input.oninput=()=>{if(!input.value.trim())state.draftTarget=state.info?.destination?.target;};
  async function submit(ids=[]){
    const {info,record}=state;
    if(state.busy||state.savedId||!info?.destination)return;
    const d=info.destination;
    const question=ids.length?'選んだ項目を確認し、結果と関連記録をもとに続けてください。':input.value.trim();
    if(!question)return;
    if(record&&record.target!==d.target){status.textContent='送信先が変わりました。新しい調査を開始してください。';return;}
    if(!record&&state.draftTarget!==d.target&&!confirm('入力中に送信先が変わりました。質問や引用を次の送信先に送りますか？\n'+
      d.kind+' / '+d.host+' / '+d.model))return;
    const paid=info.checks.some(c=>ids.includes(c.id)&&c.may_charge);
    if(paid&&!confirm('追加の動作確認で通信と費用が発生する場合があります。\n結果を '+
      d.kind+' / '+d.host+' / '+d.model+' で調査します。続けますか？'))return;
    notice.textContent='（調査中）';
    document.querySelector('#sections a[href="#investigate"]')?.append(notice);
    pending={info,record,draft:input.value,draftTarget:state.draftTarget,running:true,started:performance.now(),
      request:api('POST',endpoint,{question,target:d.target,investigation:record?.id,revision:record?.revision||0,checks:ids,confirm_charge:paid})};
    await follow(view,state,refresh,open);
  }
  send.onclick=()=>submit();
  input.onkeydown=e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();submit();}};
  return submit;
}
// 調査画面は root の先頭の入力やボタンを使うため、モデルの設定はその外に置く。
function modelSettings(changed){
  const settings=node('details',null,'adm-box'),summary=node('summary','使用するモデル　'),body=node('div');
  const modelName=node('b','確認中');
  summary.append(modelName,node('span','　変更'));
  settings.append(summary,body);
  settings.ontoggle=()=>{if(settings.open)AdminAI.openOperations(body,changed);};
  return {settings,modelName};
}
async function investigate(root){
  const {settings,modelName}=modelSettings(()=>refresh().catch(fail));
  const body=node('div');
  root.replaceChildren(settings,body);
  const view=investigationView(body,pending?.draft??draft);
  const {panel,input,query,head,fail}=view;
  const state={record:null,info:undefined,busy:false,opening:0,modelName};
  const refresh=bindHistory(view,state,open);
  async function open(id,force=false){
    if(state.busy&&!force)return;
    const generation=++state.opening;
    try{
      const r=id?await getJSON(endpoint+'/'+id):null;
      if(!root.isConnected||generation!==state.opening)return;
      if(state.savedId){
        state.savedId=null;
        pending=null;
        notice.remove();
        input.disabled=state.busy;
        showDestination(view.send,state);
      }
      state.record=r;
      state.draftTarget=state.info?.destination?.target;
      renderThread(view,rename,r,state.info,submit);
      if(!id&&draft){input.value=draft;draft='';}
    }catch(e){
      if(force)throw e;
      fail(e);
    }
  }
  const rename=button('名前を変更',async()=>{
    const {record,busy}=state;
    if(!record||busy)return;
    const title=prompt('調査名',record.title)?.trim();
    if(!title)return;
    try{
      const id=record.id;
      await api('PATCH',endpoint+'/'+id,{title,revision:record.revision});
      await refresh();await open(id);
    }catch(e){fail(e);}
  });
  rename.hidden=true;
  head.parentNode.append(rename,button('調査履歴',()=>{panel.hidden=!panel.hidden;if(!panel.hidden)query.focus();}),button('＋ 新しい調査',()=>open(null)));
  const submit=bindSubmit(view,state,refresh,open);
  if(pending){
    const {record,info,draftTarget}=pending;
    Object.assign(state,{record,info,draftTarget});
    renderThread(view,rename,record,info,submit);
    input.value=pending.draft;
    await follow(view,state,refresh,open);
    return;
  }
  await refresh();await open(null);
}
window.AdminInvestigation={investigate,quote,isBusy:()=>pending?.running};
})();
