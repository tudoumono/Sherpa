'use strict';
(() => {
const endpoint='/admin/investigations';
const {api,getJSON}=Sherpa;
let draft='';
function quote(id,text){
  draft='回答 A-'+id+' を調べてください。'+(text?'\n引用\n'+text:'');
}
const {node,button,renderThread,investigationView}=investigationUI;
function bindHistory({query,who,list,send,input,fail},state,open){
  let version=0,offset=0;
  async function refresh(){
    const generation=++version;
    const result=await getJSON(endpoint+'?'+new URLSearchParams({q:query.value,participant:who.value,offset}));
    if(version!==generation)return;
    const info=state.info=result;
    const d=info.destination;
    if(!input.value.trim())state.draftTarget=d?.target;
    send.previousElementSibling.textContent=d?d.kind+' / '+d.host+' / '+d.model:info.problem;
    send.disabled=!d||state.busy;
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
function bindSubmit(view,state,refresh,open){
  const {root,send,input,status,fail}=view;
  input.oninput=()=>{if(!input.value.trim())state.draftTarget=state.info?.destination?.target;};
  async function submit(ids=[]){
    const {info,record}=state;
    if(state.busy||!info?.destination)return;
    const d=info.destination;
    const question=ids.length?'選んだ項目を確認し、結果と関連記録をもとに続けてください。':input.value.trim();
    if(!question)return;
    if(record&&record.target!==d.target){status.textContent='送信先が変わりました。新しい調査を開始してください。';return;}
    if(!record&&state.draftTarget!==d.target&&!confirm('入力中に送信先が変わりました。質問や引用を次の送信先に送りますか？\n'+
      d.kind+' / '+d.host+' / '+d.model))return;
    const paid=info.checks.some(c=>ids.includes(c.id)&&c.may_charge);
    if(paid&&!confirm('追加の動作確認で通信と費用が発生する場合があります。\n結果を '+
      d.kind+' / '+d.host+' / '+d.model+' で調査します。続けますか？'))return;
    state.opening++;state.busy=true;root.querySelector('textarea').setAttribute('aria-busy','true');send.disabled=true;input.disabled=true;status.textContent='調査中…';
    try{
      const r=await api('POST',endpoint,{question,target:d.target,investigation:record?.id,revision:record?.revision||0,checks:ids,confirm_charge:paid});
      await refresh();await open(r.id,true);
    }catch(e){fail(e);}
    finally{state.busy=false;input.removeAttribute('aria-busy');input.disabled=false;send.disabled=!state.info.destination;}
  }
  send.onclick=()=>submit();
  input.onkeydown=e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();submit();}};
  return submit;
}
async function investigate(root){
  const view=investigationView(root,draft);
  draft='';
  const {panel,input,query,head,fail}=view;
  const state={record:null,info:undefined,busy:false,opening:0};
  const refresh=bindHistory(view,state,open);
  async function open(id,force=false){
    if(state.busy&&!force)return;
    const generation=++state.opening;
    try{
      const r=id?await getJSON(endpoint+'/'+id):null;
      if(!root.isConnected||generation!==state.opening)return;
      state.record=r;
      state.draftTarget=state.info?.destination?.target;
      renderThread(view,rename,r,state.info,submit);
    }catch(e){fail(e);}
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
  const saved=input.value;
  await refresh();await open(null);input.value=saved;
}
window.AdminInvestigation={investigate,quote};
})();
