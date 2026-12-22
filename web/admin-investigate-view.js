'use strict';

const investigationUI = (() => {
function node(tag,text,kind){
  const el=document.createElement(tag);
  if(text!=null)el.textContent=text;
  if(kind)el.className=kind;
  return el;
}
function button(text,fn){
  const b=node('button',text,'btn-secondary mini');b.type='button';b.onclick=fn;return b;
}
function copy(text){
  const b=button('コピー',async()=>{
    try{await navigator.clipboard.writeText(text);b.textContent='コピー済み';}
    catch{b.textContent='選択してコピーしてください';}
  });
  return b;
}
function showRoute(ref){
  const details=node('details'),v=ref.view;
  details.append(node('summary','回答 A-'+ref.id+' の検索・読み取り経路'));
  if(!v||v.error){
    details.append(node('p',v?.error||'対応表は直近の調査に表示します。回答 ID を指定して再確認できます。'));
    return details;
  }
  const count=key=>v.documents.filter(d=>d[key]===true).length;
  const ledger=v.ledger_available===false?'台帳の記録なし':'台帳に記載 '+count('ledger')+' 件';
  const summary=v.documents.length?
    '候補 '+count('found')+' 件 ／ 開いた資料 '+count('opened')+' 件 ／ '+ledger+' ／ 回答の根拠 '+count('referenced')+' 件':
    '資料別の記録なし';
  details.querySelector('summary').append(node('br'),node('small',summary+
    (!v.available?'（経路の記録なし）':v.partial?'（一部のみ）':'')));
  if(!v.available)details.append(node('p','検索経路の記録がありません。残っている記録のみ表示します。'));
  else if(v.partial)details.append(node('p','一部の記録が不足、または省略されています。'));
  if(v.unmatched_ledger)details.append(node('p','資料番号に対応しない台帳の記載は集計に含めていません。'));
  details.append(node('p','表示した資料の記録を集計しています。資料番号はこの回答内だけで有効です。記録がない操作の有無は判断できません。'));
  for(const d of v.documents){
    const line=node('p');
    line.append(node('strong',d.doc+'　'+(d.path||'資料名は表示できません')));
    const status=[d.found?'候補'+(d.ranks.length?'（'+d.ranks.join('・')+'位）':''):'候補の記録なし',
      d.opened===true?'開いた記録あり':d.failed?'読み取れなかった':d.opened==null||v.partial?'読み取り未確認':'読み取り記録なし'];
    if(d.failed&&d.opened)status.push('読み取り失敗の記録もあり');
    if(d.image)status.push('ページ画像を取得（画像入力は未確認）');
    if(d.snippet)status.push('検索結果に本文の一部');
    if(d.ranges.length)status.push(d.ranges.map(([a,b])=>a===b?a+'行':a+'〜'+b+'行').join('、'));
    if(d.pages?.length)status.push(d.pages.join('・')+'ページ');
    status.push(d.ledger?'台帳に記載':'台帳に記載なし',
      d.referenced?'回答の根拠':d.mentioned_only?'本文で言及':'回答の根拠としての記録なし');
    if(d.group==='記録不足')status.push('出典の記録不足');
    if(d.group==='読み取れなかった資料'&&!d.failed)status.push('出典の確認に失敗');
    line.append(node('br'),node('small',status.join(' ／ ')));
    details.append(line);
  }
  if(v.route.length){
    const steps=node('details'),list=node('ol');
    steps.append(node('summary','道具の実行順'));
    for(const step of v.route){
      const state={ok:'成功',error:'失敗',truncated:'打ち切り',unknown:'不明'}[step.status];
      list.append(node('li',[step.tool,step.mode,state,step.deadline?"期限到達":"",step.outer_clipped?"結果の一部を省略":"",step.count==null?'':step.count+'件',
        step.docs.map(d=>d.doc+(d.rank?'（'+d.rank+'位）':'')+(d.range?' '+d.range.join('〜')+'行':'')).join('、')].filter(Boolean).join(' ／ ')));
    }
    steps.append(list);details.append(steps);
  }
  return details;
}
function message(turn){
  const el=node('article',null,'adm-message '+turn.role);
  const top=node('div',null,'adm-row');
  top.append(node('b',turn.by||'運用アシスタント'),node('small',Sherpa.fmtDateTime(turn.at)),copy(turn.text));
  el.append(top);
  if(turn.run_id)el.append(node('small','動作確認 ID '+turn.run_id));
  const names={server:'サーバー実行環境',processes:'プロセス別の負荷',database:'データベースの接続・待ち',
    errors:'エラーログの集計',tools:'道具の導入・設定',tool_probe:'道具の実測',mcp_probe:'MCP の実測',route:'検索・読み取り経路',usage:'利用量',ingest:'取り込み・再利用',embedding:'埋め込み実行',audit:'監査',checks:'動作確認',resources:'資源',answer:'回答'};
  if(turn.references?.length||turn.result){
    const details=node('details');
    const result = AdminOps.background.summary(turn.result?.results || []);
    const summary = node('summary','参照記録と動作確認の結果');
    if (result.text) {
      const badge = node('strong',result.text);
      badge.dataset.outcome = result.tone;
      summary.append('　',badge);
    }
    details.append(summary);
    for(const ref of turn.references||[]){
      if(ref.source==='route'&&!ref.error)el.append(showRoute(ref));
      const result=ref.tool?'　'+ref.tool+'　'+AdminOps.background.resultLabel(ref.status)+'　'+ref.elapsed_ms+' ms':'';
      details.append(node('p',Sherpa.fmtDateTime(ref.at)+'　'+names[ref.source]+result+(ref.error?'（取得できませんでした）':'')));
    }
    for(const r of turn.result?.results||[]){
      details.append(node('p',r.id+'　'+AdminOps.background.resultLabel(r.status)+'　'+(r.elapsed_ms==null?'時間未計測':r.elapsed_ms+' ms')+(r.failed_stage?'　失敗段階 '+r.failed_stage:'')));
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
function showProgress(status,started){
  const row=node('div',null,'adm-investigation-progress');
  const detail='別の管理画面に移っても調査は続きます。5分を過ぎると次の確認やAIへの依頼を止めます。実行中の動作確認は完了を待ちます。';
  let elapsed;
  function duration(){
    const seconds=Math.floor((performance.now()-started)/1000);
    return (seconds>=60?Math.floor(seconds/60)+'分':'')+seconds%60+'秒経過';
  }
  function render(label){
    row.innerHTML=Sherpa.progressHTML({label,detail,elapsed:duration(),announce:false});
    elapsed=row.querySelector('.ui-progress-elapsed');
    elapsed.setAttribute('aria-hidden','true');
  }
  render('調査中');
  status.replaceChildren(row);
  const timer=setInterval(()=>{
    if(!row.isConnected)clearInterval(timer);
    else elapsed.textContent=duration();
  },1000);
  return {
    loading(){render('結果を読み込み中');},
    stop(){clearInterval(timer);row.remove();}
  };
}
function investigationView(root,draft){
  root.innerHTML='<div class="adm-research"><aside hidden class="adm-box"><h2>調査履歴</h2>'+
    '<input type="search" aria-label="調査名と本文" placeholder="調査名と本文"><input aria-label="参加者 ID" placeholder="参加者 ID">'+
    '<section></section></aside><section class="adm-box adm-thread"><div class="adm-row"><h2>新しい調査</h2></div>'+
    '<small>全管理者で共有します。サーバーの状態を調べ、必要に応じて架空データで道具を試します。質問・引用・回答や診断結果は調査用のAIに送られる場合があります。個人情報や認証情報は入力しないでください。</small>'+
    '<div class="adm-discussion"></div><div class="adm-row adm-find"></div><div class="suggest"></div>'+
    '<div role="status"></div><textarea maxlength="4000" rows="3" aria-label="調査内容" placeholder="例　回答 A-123 で候補に出た資料と実際に読んだ資料の違いを調べて"></textarea>'+
    '<div class="adm-row"><small></small><button type="button" class="btn-primary mini">送信</button></div></section></div>';
  const sel=s=>root.querySelector(s);
  const panel=sel('aside'),input=sel('textarea'),list=sel('aside section'),query=sel('input'),who=sel('input:last-of-type');
  const chat=sel('.adm-discussion'),head=sel('.adm-thread h2'),status=sel('[role=status]'),send=sel('button');
  input.value=draft;
  const fail=e=>{status.textContent=e.message||'調査を開けませんでした。';};
  return {root,sel,panel,input,list,query,who,chat,head,status,send,fail};
}
return {node,button,renderThread,investigationView,showRoute,showProgress};
})();
