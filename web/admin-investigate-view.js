'use strict';

const investigationUI = (() => {
function node(tag,text,kind){
  const el=document.createElement(tag);
  if(text!=null)el.textContent=text;
  if(kind)el.className=kind;
  return el;
}
function button(text,fn){
  const b=node('button',text,'adm-btn');b.type='button';b.onclick=fn;return b;
}
function copy(text){
  const b=button('コピー',async()=>{
    try{await navigator.clipboard.writeText(text);b.textContent='コピー済み';}
    catch{b.textContent='選択してコピーしてください';}
  });
  return b;
}
function message(turn){
  const el=node('article',null,'adm-message '+turn.role);
  const top=node('div',null,'adm-row');
  top.append(node('b',turn.by||'運用アシスタント'),node('small',Sherpa.fmtDateTime(turn.at)),copy(turn.text));
  el.append(top);
  if(turn.run_id)el.append(node('small','動作確認 ID '+turn.run_id));
  const names={usage:'利用量',ingest:'取り込み・再利用',embedding:'埋め込み実行',audit:'監査',checks:'動作確認',resources:'資源',answer:'回答'};
  if(turn.references?.length||turn.result){
    const details=node('details');
    details.append(node('summary','参照記録と動作確認の結果'));
    for(const ref of turn.references||[]){
      details.append(node('p',Sherpa.fmtDateTime(ref.at)+'　'+names[ref.source]+(ref.error?'（取得できませんでした）':'')));
    }
    for(const r of turn.result?.results||[]){
      details.append(node('p',r.id+'　'+r.status+'　'+(r.elapsed_ms==null?'時間未計測':r.elapsed_ms+' ms')+(r.failed_stage?'　失敗段階 '+r.failed_stage:'')));
    }
    el.append(details);
  }
  const parts=turn.text.split(/^```[^\n]*$/m);
  parts.forEach((part,i)=>{
    if(!part)return;
    const pre=node('pre',part,i%2?'adm-code':'');
    if(i%2)pre.prepend(copy(part));
    el.append(pre);
  });
  return el;
}
function find({sel,query,head,chat}){
  const controls=sel('.adm-find');
  controls.replaceChildren();
  const text=query.value;
  if(!text)return;
  const marks=[];
  for(const p of [head,...chat.querySelectorAll('pre')]){
    const t=p.lastChild;
    if(!t||t.nodeType!==3)continue;
    const pattern=new RegExp(text.replace(/[.*+?^${}()|[\]\\]/g,'\\$&'),'giu');
    const value=t.nodeValue;
    let start=0;
    for(const match of value.matchAll(pattern)){
      const mark=node('mark',match[0]);
      t.before(value.slice(start,match.index),mark);
      marks.push(mark);start=match.index+match[0].length;
    }
    t.nodeValue=value.slice(start);
  }
  if(!marks.length)return;
  let pos=-1;
  const label=node('span');
  function jump(n){
    pos=(pos+n+marks.length)%marks.length;
    marks[pos].scrollIntoView({block:'center'});label.textContent=(pos+1)+' / '+marks.length;
  }
  controls.append(button('前の一致',()=>jump(-1)),label,button('次の一致',()=>jump(1)));jump(1);
}
function renderThread(view,rename,r,info,submit){
  const {head,status,sel,chat,input}=view;
  head.textContent=r?.title||'新しい調査';
  rename.hidden=!r;
  status.textContent='';
  sel('.adm-find').replaceChildren();
  chat.replaceChildren();sel('.suggest').replaceChildren();
  input.value='';
  if(!r){
    chat.append(node('h3','何を調べますか？'));
    for(const label of ['取り込みが進まない原因を調べて','OCR は動いていますか？','今月の利用量を調べて','今月の埋め込み実行 ID ごとの入力トークンと取り込みごとの再利用件数を調べて']){
      chat.append(button(label,()=>{input.value=label;input.focus();}));
    }
    return;
  }
  for(const turn of r.turns)chat.append(message(turn));
  const ids=r.turns.at(-1)?.checks||[];
  const choices=info.checks.filter(c=>ids.includes(c.id));
  if(choices.length&&r.target===info.destination?.target){
    const field=node('fieldset');field.append(node('legend','追加で確認する項目'));
    for(const c of choices){
      const label=node('label'),check=node('input');
      check.type='checkbox';check.value=c.id;
      label.append(check,c.label+(c.may_charge?'（通信・費用あり）':''));
      field.append(label);
    }
    field.append(button('選択して確認し、調査を続ける',()=>{
      const selected=[...field.querySelectorAll(':checked')].map(x=>x.value);
      if(selected.length)submit(selected);
    }));
    sel('.suggest').append(field);
  }
  chat.scrollTop=chat.scrollHeight;find(view);
}
function investigationView(root,draft){
  root.innerHTML='<div class="adm-research"><aside hidden class="adm-box"><h2>調査履歴</h2>'+
    '<input type="search" aria-label="調査名と本文" placeholder="調査名と本文"><input aria-label="参加者 ID" placeholder="参加者 ID">'+
    '<section></section></aside><section class="adm-box adm-thread"><div class="adm-row"><h2>新しい調査</h2></div>'+
    '<small>全管理者で共有します。個人情報や認証情報は入力しないでください。</small>'+
    '<div class="adm-discussion"></div><div class="adm-row adm-find"></div><div class="suggest"></div>'+
    '<textarea maxlength="4000" rows="3" aria-label="調査内容" placeholder="質問を入力するか、回答の ID を指定してください。"></textarea>'+
    '<div class="adm-row"><small></small><button type="button" class="adm-btn">送信</button></div><div role="status"></div></section></div>';
  const sel=s=>root.querySelector(s);
  const panel=sel('aside'),input=sel('textarea'),list=sel('aside section'),query=sel('input'),who=sel('input:last-of-type');
  const chat=sel('.adm-discussion'),head=sel('.adm-thread h2'),status=sel('[role=status]'),send=sel('button');
  input.value=draft;
  const fail=e=>{status.textContent=e.message||'調査を開けませんでした。';};
  return {root,sel,panel,input,list,query,who,chat,head,status,send,fail};
}
return {node,button,renderThread,investigationView};
})();
