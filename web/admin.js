'use strict';
(() => {
const sections = [
 [
  "概要",
  [
   "dashboard",
   "ダッシュボード",
   "障害と処理中の作業を確認します。30秒ごとに更新します。"
  ],
  [
   "investigate",
   "運用アシスタント",
   "管理者間で調査を共有します。"
  ]
 ],
 [
  "AI接続管理",
  [
   "connections",
   "接続先登録",
   "通信するサーバーと認証を設定します。"
  ],
  [
   "profiles",
   "モデル登録",
   "接続先からモデルを取得するか、名前を入力して用途を選びます。"
  ]
 ],
 [
  "チャット・調査",
  [
   "model-settings",
   "調べ方の設定",
   "チャットで選べる調べ方と、それぞれに使うAI、既定の調べ方を設定します。"
  ],
  [
   "chat-options",
   "チャット設定",
   "回答の既定値、同時実行数、質問例を設定します。"
  ],
  [
   "tool-settings",
   "ツールの有効無効",
   "追加ツールを全利用者向けに設定し、架空データで動作を確認します。"
  ]
 ],
 [
  "資料・検索",
  [
   "folders",
   "登録フォルダ",
   "一覧の更新と資料の取り込みは別の操作です。検索と関係の更新には取り込みが必要です。"
  ],
  [
   "ingest-settings",
   "取り込み設定",
   "Office の変換方法と画像の文字の読み取りを設定します。"
  ],
  [
   "vector-settings",
   "検索設定",
   "資料の検索に使う埋め込みと再ランキングのモデルを設定します。"
  ],
  [
   "jobs",
   "処理状況の詳細確認",
   "取り込みと文字の読み取りを確認します。"
  ]
 ],
 [
  "システム",
  [
   "resources",
   "リソース",
   "サーバー全体と Slouch の使用量を分けて確認します。"
  ],
  [
   "checks",
   "動作確認",
   "接続確認と、実際の処理を通す確認を区別します。"
  ],
  [
   "advanced",
   "詳細設定",
   "調査の実行条件と検索の設定を確認します。"
  ]
 ],
 [
  "ユーザー・アクセス",
  [
   "users",
   "ユーザー",
   "アカウントと権限を管理します。"
  ],
  [
   "policies",
   "利用制限",
   "会話や個人ファイルに関する制限を設定します。"
  ]
 ],
 [
  "外部連携",
  [
   "integrations",
   "API公開設定",
   "外部アプリからの依頼を受け付けるキーを管理します。"
  ],
  [
   "notifications",
   "外部への通知",
   "Slouch から外部へ通知する登録先を確認します。"
  ]
 ],
 [
  "運用・分析",
  [
   "usage",
   "利用統計",
   "利用者やモデルごとに利用実績を確認します。"
  ],
  [
   "answers",
   "回答履歴",
   "質問・回答と評価、記録された処理の内訳を確認します。"
  ],
  [
   "errors",
   "障害・警告",
   "同じ原因と対象の記録をまとめて表示します。"
  ],
  [
   "logs",
   "ログ管理",
   "アプリのログの保存日数と容量を設定し、分割や削除の状況を確認します。"
  ],
  [
   "audit",
   "監査ログ",
   "操作の記録を検索し、ファイルに保存できます。"
  ]
 ],
 [
  "試作（ベータ）",
  [
   "chat-plugins",
   "チャットプラグイン",
   "配置先にプラグインごとのフォルダを置き、「定義を再読み込み」を押します。指示文と出力定義を確認して、有効・無効を切り替えます。サーバーの再起動は不要です。"
  ]
 ]
];
const {esc} = Sherpa;
const getJSON = (url,timeoutMs=15000) => Sherpa.api('GET',url,undefined,{timeoutMs});
const menu = document.getElementById('sections');
const tools = document.getElementById('tools');
const pages = new Map();
const link = (id,text) => '<a class="btn-secondary mini" href="#'+id+'">'+esc(text)+'</a>';
const table = (cols,rows,empty) => '<table class="adm-table"><thead><tr>'+cols.map(c=>'<th>'+esc(c)+'</th>').join('')+
  '</tr></thead><tbody>'+ (rows.length ? rows.map(row=>'<tr>'+row.map(x=>'<td>'+esc(String(x??'未計測'))+'</td>').join('')+'</tr>').join('') :
  '<tr><td colspan="'+cols.length+'">'+esc(empty)+'</td></tr>')+'</tbody></table>';
const box = (title,body,action='') => '<section class="adm-box"><div class="adm-row"><h2>'+esc(title)+'</h2>'+action+'</div>'+body+'</section>';
const bytes = v=>v==null?'未計測':(v/1073741824).toFixed(1)+' GB';
function card(title,num,total,unit=bytes){
  return '<div class="adm-box">'+esc(title)+'<strong>'+unit(num)+(num==null||total==null?'':' / '+unit(total))+'</strong>'+
    (Number.isFinite(num)&&total>0?'<meter value="'+num+'" max="'+total+'"></meter>':'')+'</div>';
}
async function folders(update,history){
  const data=await getJSON('/worlds');
  const rows=data.worlds.map(w=>({...w,pending:true}));
  update(rows);
  const tasks=rows.map(async(w,i)=>{
    try{rows[i]=await getJSON('/worlds/'+encodeURIComponent(w.world_id)+'/status');}
    catch{rows[i]={label:w.label,world_id:w.world_id,unavailable:true};}
    update(rows);
  });
  if(history)tasks.push(...data.worlds.map(history));
  await Promise.all(tasks);
}
function progress(w){
  const o=w.ocr_remaining;
  const left=o?.counted?o.scan_pages+o.embedded_images:null;
  const p=w.running_progress;
  const remaining=p?.total!=null&&p?.done!=null?Math.max(0,p.total-p.done):null;
  return [w.label||w.world_id,w.pending?'確認中':w.unavailable?'取得失敗':w.source_reachable===false?'参照元に接続できません（最終記録を表示）':w.ingest_active?'処理中':w.last_run_interrupted?'中断':w.last_run_status||'記録なし',
    [p?.stage_label,p?.step_label].filter(Boolean).join(' ・ ')||'—',remaining,w.indexed,w.scanned,w.failed_files?.total??w.office_failed,o?.enabled===false?'停止中':left,w.last_synced_at];
}
async function dashboard(root){
  const results=Array.from({length:3},()=>({status:'pending'}));
  const update=(i,value,status='fulfilled')=>{
    results[i]={status,value};
    if(root.isConnected)drawDashboard(root,results);
  };
  await Promise.all([
    getJSON('/admin/health',70000).then(v=>update(0,v),()=>update(0,null,'rejected')),
    AdminOps.measureResources().then(v=>update(1,v),()=>update(1,null,'rejected')),
    folders(rows=>update(2,rows)).catch(()=>update(2,null,'rejected'))
  ]);
}
function drawDashboard(root,results){
  const [health,r,worlds]=results.map(x=>x.value);
  const waiting=results.some(x=>x.status==='pending')||worlds?.some(w=>w.pending);
  const services=health?.components||[];
  const issues=services.filter(c=>!c.ok&&c.impact!=='none').map(c=>c.label+'の接続を確認してください。');
  for (const w of r?.workers||[]) if(w.status==='ng'||w.status==='incomplete')issues.push(w.label+' — '+w.reason);
  for(const w of worlds||[]){
    if(w.source_reachable===false)issues.push((w.label||w.world_id)+' — 参照元に接続できません（最終記録を表示）');
    if(w.unavailable||w.last_run_interrupted||w.last_failure_message||w.es_error)
      issues.push((w.label||w.world_id)+' — '+(w.last_failure_message||w.es_error||(w.unavailable?'状態の取得失敗':'取り込みが中断しました')));
  }
  results.forEach((x,i)=>{if(x.status==='rejected')issues.push(['サービス','リソース','取り込み'][i]+'の状態を取得できません。');});
  if(!waiting&&(!services.length||!r?.workers?.length))issues.push('確認結果がそろっていません。');
  const server=r?.server;
  const pct=x=>x==null?'未計測':Number(x).toFixed(1)+'%';
  root.innerHTML='<div class="adm-box '+(issues.length?'adm-alert':waiting?'':'adm-good')+'" role="status">'+
    (issues.length?'<b>確認が必要な項目</b><ul>'+issues.map(i=>'<li>'+esc(i)+'</li>').join('')+'</ul>':waiting?'':'確認した範囲で異常はありません。')+'</div>'+
    '<div class="adm-grid">'+card('サーバーのメモリ',server?.memory_used,server?.memory_total)+card('CPU',server?.cpu_pct,100,pct)+
    card('ディスク',server?.disk_used,server?.disk_total)+card('実行中の回答',r?.workers?.find(w=>w.id==='answer')?.active,null,x=>x==null?'未計測':x+'件')+'</div>'+
    '<div class="adm-row">Slouch　CPU '+pct(r?.app?.cpu_pct)+'　メモリ '+bytes(r?.app?.memory_used)+link('resources','リソースの詳細')+'</div>'+
    box('取り込みと OCR',table(['登録フォルダ','状態','処理段階','段階の残り','利用可','確認済み','読み取り失敗','OCR 残り','最終更新'],(worlds||[]).map(progress),worlds?'未登録':results[2].status==='pending'?'確認中':'取得失敗'),link('jobs','処理状況の詳細'))+
    box('サービスとワーカー',table(['対象','状態','詳細'],[
      ...services.map(c=>[c.label,c.ok?'正常':c.impact==='none'?'未設定・停止':'確認が必要',c.detail||'—']),
      ...(r?.workers||[]).map(w=>[w.label,({ok:'正常',ng:'異常',incomplete:'未確認',skipped:'対象外'})[w.status],w.reason])
    ],waiting?'確認中':'取得失敗'),link('checks','動作確認を開く'));
  if(waiting){
    const pending=['サービス','リソース','取り込み'].filter((_,i)=>results[i].status==='pending'||(i===2&&worlds?.some(w=>w.pending)));
    const indicator=loading('ダッシュボードを更新中です。'+pending.join('・')+'を確認しています…',false);
    root.firstElementChild.append(indicator);
  }
}
async function notices(root){
  const [{keys},settings,log]=await Promise.all([getJSON('/ext/v1/admin/keys').catch(()=>({keys:null})),getJSON('/admin/settings').catch(()=>null),
    getJSON('/admin/audit?resource_type=webhook&limit=100').catch(()=>null)]);
  if(!root.isConnected)return;
  const hosts=settings?.webhook_allowlist.configured||[];
  const allowed=settings?.webhook_allowlist.effective||[];
  const names=new Map((keys||[]).map(k=>[String(k.id),k.label]));
  const outcomes={'webhook.delivered':'送信済み','webhook.failed':'失敗','webhook.dropped':'配送待ち上限'};
  const history=log?.rows?.filter(row=>Object.hasOwn(outcomes,row.action))||[];
  root.innerHTML=box('通知先',!keys?'キーの一覧を取得できませんでした。':table(['名前','通知先ホスト','送信先の許可','キーの状態','有効期限'],keys.filter(k=>k.webhook).map(k=>[
    k.label,k.webhook_host||'登録済み',!settings?'未確認':allowed.includes(k.webhook_host)?'許可':'対象外',
    k.revoked_at?'失効':k.expires_at&&Date.parse(k.expires_at)<=Date.now()?'期限切れ':'有効',k.expires_at||'無期限'
  ]),'通知先は登録されていません。')+'<p>通知先はキー発行時に指定します。URL のパスと署名鍵は表示しません。</p>',link('integrations','API キーの発行・失効'))+
    box('通知を許可する宛先',!settings?'許可する宛先を取得できませんでした。':'<form><label>ホスト名:ポートを1行に1つ入力してください。空欄ではすべての通知を止めます。'+
    '<textarea rows="4" class="adm-hosts" spellcheck="false" placeholder="hooks.example.com:443"></textarea></label>'+
    '<div class="adm-row"><button type="submit" class="btn-primary mini" disabled>変更を保存</button><button type="reset" class="btn-secondary mini">取り消す</button><output role="status"></output></div></form>')+
    box('通知履歴（直近100件）',log?table(['記録日時','キー','結果'],history.map(r=>[Sherpa.fmtDateTime(r.created_at),
      keys?names.get(String(r.resource_id))||'登録なし':'未確認',outcomes[r.action]]),'通知の記録はありません。'):'通知履歴を取得できませんでした。',link('audit','監査ログ'));
  if(!settings)return;
  const form=root.querySelector('form'),field=form.querySelector('textarea'),save=form.querySelector('[type=submit]');
  const output=form.querySelector('output');
  field.defaultValue=hosts.join('\n');
  field.oninput=()=>{
    save.disabled=field.value===field.defaultValue;
    if(save.disabled)delete form.dataset.unsaved;
    else form.dataset.unsaved='1';
    output.textContent=save.disabled?'':'未保存';
  };
  form.onreset=()=>{delete form.dataset.unsaved;save.disabled=true;output.textContent='';};
  form.onsubmit=async e=>{
    e.preventDefault();
    const next=[...new Set(field.value.split(/\r?\n/).map(v=>v.trim().toLowerCase()).filter(Boolean))];
    const removed=allowed.filter(v=>!next.includes(v));
    if(!confirm('通知を許可する宛先を更新します。'+(removed.length?'許可から外す宛先への通知は停止します。\n'+removed.join('\n'):'')+'\n保存しますか？'))return;
    for(const el of form.elements)el.disabled=true;
    try{
      const latest=await getJSON('/admin/settings');
      if(JSON.stringify(latest.webhook_allowlist.configured||[])!==JSON.stringify(hosts)){
        output.textContent='別の管理者が変更しました。再読み込みしてください。';return;
      }
      await Sherpa.api('PUT','/admin/settings',{webhook_allowlist:next.length?next:null},{webhookBefore:settings.webhook_allowlist.configured??null});
      delete form.dataset.unsaved;
      await notices(root);
      const saved=root.querySelector('output');
      if(saved)saved.textContent='保存しました。';
    }catch(err){output.textContent=err.status===409?'許可先が変更されました。再読み込みしてください。':'保存状態を確認できません。宛先の形式を確認し、再読み込みしてください。';}
    finally{for(const el of form.elements)el.disabled=false;}
  };
}
const frames={logs:'admin-settings.html#logs',users:'admin-users.html',usage:'usage.html',audit:'audit.html',folders:'ingest.html',
  'ingest-settings':'admin-settings.html#ingest',advanced:'admin-settings.html#research',
  policies:'admin-settings.html#chat',integrations:'admin-settings.html#extkeys',feedback:'feedback.html',status:'status.html'};
function loading(message,announce=true){
  const row=document.createElement('span');
  row.className='adm-loading';
  row.innerHTML=Sherpa.progressHTML({label:message,announce});
  setTimeout(()=>{
    if(row.isConnected)row.append('　時間がかかっています。待っている間も別の画面を開けます。');
  },5000);
  return row;
}
window.adminLoading=loading;

function frame(root,id){
  const el=document.createElement('iframe');
  const url=new URL(frames[id],location.href);
  url.searchParams.set('embed','1');
  url.searchParams.set('section',id);
  if(id==='folders' && new URLSearchParams(location.search).get('publication')==='1') url.hash='publication';
  el.title=pages.get(id)[0];
  const pending=loading(el.title+'を読み込んでいます…');
  const fail=()=>{
    if(!root.isConnected)return;
    root.textContent=el.title+'を読み込めませんでした。接続を確認して再読み込みしてください。';
  };
  el.onerror=fail;
  el.onload=()=>{
    if(!pending.isConnected)return;
    if(!el.contentDocument?.querySelector('.pagehead'))return fail();
    pending.remove();
    const heading=el.contentDocument?.querySelector(".pagehead h1");
    if(heading)heading.hidden=true;
  };
  el.src=url.href;
  root.append(pending,el);
}
function failurePanel(w,runs){
  const panel=document.createElement('section');
  panel.className='adm-box';
  const stages={legacy_conversion:'旧形式の変換',conversion:'文書の変換',document_ir:'文書構造の解析',
    evidence_ir:'根拠の抽出',rag:'検索用データの作成',unhandled:'文書の読み取り'};
  const last=new Map();
  for(const r of runs){
    for(const item of r.extraction_snapshot?.failed_files?.items||[]){
      if(!last.has(item.doc))last.set(item.doc,r);
    }
  }
  const entries=(w.failed_files?.items||[]).map(item=>{
    const info=w.failure_reason_catalog?.[item.reason];
    const suffix=item.doc.split('/').pop().match(/[.][^.]+$/)?.[0]||'なし';
    const run=last.get(item.doc);
    return [item.doc,suffix,item.size_bytes??null,stages[item.stage]||'記録なし',
      info?.label||item.reason||'不明',info?.advice||'—',run?.created_at||null,run?.id??null];
  });
  panel.innerHTML='<div class="adm-row"><h2>未解消の読み取り失敗</h2>'+link('folders','概要・更新でやり直す')+'</div>'+
    '<div class="adm-row"><input type="search" aria-label="失敗を絞り込む" placeholder="ファイル名・拡張子・理由">'+
    '<select aria-label="失敗の並べ替え"><option value="0">ファイル名順</option><option value="2">サイズの大きい順</option>'+
    '<option value="3">処理段階順</option><option value="6">記録の新しい順</option></select><output></output></div>'+
    '<p>日時は履歴から照合できた回の開始時刻です。記録がない項目は未計測と表示します。</p><div data-results></div>';
  const input=panel.querySelector('input'),select=panel.querySelector('select');
  function update(){
    const col=Number(select.value),q=input.value.trim().toLowerCase();
    const filtered=entries.filter(row=>row.some(x=>String(x??'').toLowerCase().includes(q)));
    filtered.sort((a,b)=>col===2?(b[col]??-1)-(a[col]??-1):col===6?
      String(b[col]||'').localeCompare(a[col]||''):a[col].localeCompare(b[col],'ja'));
    panel.querySelector('output').textContent=filtered.length+' 件を表示（記録 '+entries.length+' 件、未解消 '+w.failed_files.total+' 件）';
    panel.querySelector('[data-results]').innerHTML=table(['ファイル','拡張子','バイト','処理段階','理由','対処','記録の開始日時','実行 ID'],filtered,'一致する失敗はありません。');
  }
  input.oninput=select.onchange=update;update();
  return panel;
}
async function jobs(root){
  const summary=document.createElement('div'),workers=document.createElement('div'),history=document.createElement('div');
  summary.append(loading('資料フォルダを確認しています…'));
  workers.append(loading('稼働状況を確認しています…'));
  root.replaceChildren(summary,workers,history);
  const panels=new Map();
  const update=rows=>{
    if(!root.isConnected)return;
    summary.innerHTML=box('資料フォルダ別の処理',table(['名前','状態','処理段階','段階の残り','利用可','確認済み','読み取り失敗','OCR 残り','最終更新'],rows.map(progress),'未登録'),link('folders','ファイル一覧へ'));
    for(const w of rows){
      const section=panels.get(w.world_id);
      if(!section||section.pending||w.pending||section.complete)continue;
      if(w.failed_files?.items?.length)section.panel.append(failurePanel(w,section.runs));
      section.complete=true;
    }
  };
  let currentRows=[];
  const rowsTask=folders(rows=>{currentRows=rows;update(rows);},async w=>{
    if(!root.isConnected)return;
    const panel=document.createElement('div'),title=w.label||w.world_id;
    const section={panel,pending:true,runs:[]};
    panels.set(w.world_id,section);
    panel.append(loading(title+'の履歴を読み込んでいます…'));
    history.append(panel);
    try{
      const data=await getJSON('/ingest/runs?world='+encodeURIComponent(w.world_id));
      if(!root.isConnected)return;
      section.runs=data.runs;
      panel.innerHTML=box(title,table(['実行 ID','状態','開始','公開','新規','再利用','入力トークン','通信回数','失敗理由'],data.runs.map(r=>{
        const e=r.extraction_snapshot?.counts?.embedding;
        return [r.id,r.status,r.created_at,r.published_at,e?.new,e?.reused?.total,e?.new_input_tokens,e?.api_calls,r.failure_message||'—'];
      }),'取り込み履歴なし'));
    }catch{panel.innerHTML=box(title,'履歴を取得できませんでした。');}
    section.pending=false;
    update(currentRows);
  }).catch(()=>{summary.textContent='資料フォルダを取得できませんでした。';});
  const resourceTask=AdminOps.measureResources().then(snapshot=>{
    if(!root.isConnected)return;
    workers.innerHTML=box('取り込みと OCR の稼働状況',table(['対象','状態'],(snapshot?.workers||[]).filter(w=>['ocr','ingest'].includes(w.id)).map(w=>[w.label,w.reason]),'未確認'),link('resources','リソース'));
  }).catch(()=>{workers.textContent='稼働状況を取得できませんでした。';});
  await Promise.all([rowsTask,resourceTask]);
}
let timer,current;
let stopWatchingWait;
async function openPage(){
  const id=pages.has(location.hash.slice(1))?location.hash.slice(1):'dashboard';
  if(current===id)return;
  const previous=document.getElementById('screen');
  if(previous.querySelector('[aria-busy="true"]:not(.adm-thread textarea,.admin-ai)')){history.replaceState(null,'','#'+current);return;}
  if(previous.querySelector('.admin-ai[aria-busy="true"]')){
    if(!confirm('処理中です。画面を移動しても処理は取り消されません。移動しますか？')){
      history.replaceState(null,'','#'+current);return;
    }
  }else if((previous.querySelector('[data-unsaved]')||previous.querySelector('iframe')?.contentDocument?.querySelector('.tab-dot:not([hidden])'))&&
      !confirm('保存していない変更を破棄しますか？')){
    history.replaceState(null,'','#'+current);return;
  }
  current=id;
  stopWatchingWait?.();
  Sherpa.showUpdateWait({waiting:false});
  stopWatchingWait=id==='jobs'?Sherpa.watchUpdateWait(Sherpa.showUpdateWait):null;
  clearInterval(timer);
  const [title,help]=pages.get(id);
  document.title=title+' — Slouch';
  menu.querySelectorAll('a').forEach(a=>{if(a.hash==='#'+id)a.setAttribute('aria-current','page');else a.removeAttribute('aria-current');});
  const heading=document.getElementById('screen-title');
  heading.textContent=title;
  const detail=document.getElementById('screen-help');
  detail.open=false;
  detail.querySelector('p').textContent=help;
  const root=document.createElement('div');
  root.id='screen';
  previous.replaceWith(root);
  root.parentElement.scrollTop=0;
  tools.replaceChildren();
  const related={investigate:['profiles'],connections:['profiles','checks'],
    profiles:['connections','model-settings','vector-settings','checks'],
    'model-settings':['profiles','chat-options','checks'],'chat-options':['model-settings'],
    'vector-settings':['profiles','ingest-settings','jobs','checks'],'ingest-settings':['vector-settings'],
    checks:['tool-settings'],'tool-settings':['checks'],integrations:['notifications'],folders:['jobs'],advanced:['checks'],answers:['errors']};
  for(const item of related[id]||[])tools.insertAdjacentHTML('beforeend',link(item,pages.get(item)[0]));
  if(frames[id]){frame(root,id);return;}
  let busy=false;
  const render=async(automatic=false)=>{
    if(busy||!root.isConnected)return;
    if(automatic&&id==='jobs'&&root.querySelector('[data-results]')&&
        (root.contains(document.activeElement)||[...root.querySelectorAll('input,select')].some(el=>el.value&&el.value!=='0'))){
      tools.querySelector('time').textContent='絞り込み中は手動で更新できます';
      return;
    }
    busy=true;
    try{
      const handler=({dashboard,jobs,notifications:notices,...window.AdminOps,...window.AdminAI,...window.AdminHistory,...window.AdminInvestigation,'chat-plugins':window.adminChatPlugins})[id];
      if(!handler)throw Error();
      if(root.childElementCount)tools.querySelector('time')?.replaceChildren(loading(title+'を更新しています…'));
      const result=handler(root);
      if(!root.childElementCount)root.replaceChildren(loading(title+'を読み込んでいます…'));
      await result;
      if(root.isConnected && tools.querySelector('time'))tools.querySelector('time').textContent='最終更新 '+new Date().toLocaleTimeString('ja-JP');
    }catch{
      if(root.isConnected)tools.querySelector('time')?.replaceChildren();
      root.textContent='読み込めませんでした。接続と管理者権限を確認してください。';
    }finally{busy=false;}
  };
  if(id==='dashboard'||id==='jobs'){
    tools.innerHTML='<time></time><button class="btn-secondary mini">今すぐ更新</button>';
    tools.querySelector('button').onclick=()=>render();
    timer=setInterval(()=>{if(!document.hidden)render(true);},30000);
  }
  await render();
}
async function init(){
  const access=document.getElementById('admin-access');
  try{
    const user=await getJSON('/auth/me');
    if(user.role!=='admin'){access.textContent='管理者権限が必要です。';return;}
  }catch{access.textContent='管理者権限を確認できませんでした。';return;}
  for(const [name,...items] of sections){
    const h=document.createElement('h2');h.textContent=name;menu.append(h);
    for(const [id,label,help] of items){
      pages.set(id,[label,help]);
      const a=document.createElement('a');a.href='#'+id;a.textContent=label;menu.append(a);
    }
  }
  pages.set('feedback',['評価の詳細','評価の内容を確認します。']);
  pages.set('status',['システム状態','サービスと検索の状態を確認します。']);
  access.hidden=true;
  document.getElementById('console').hidden=false;
  window.addEventListener('hashchange',openPage);
  window.addEventListener('beforeunload',e=>{
    if(window.AdminInvestigation?.isBusy()||document.querySelector('#screen [data-unsaved], #screen [aria-busy="true"]'))e.preventDefault();
  });
  document.addEventListener('sherpa-themechange',()=>{
    const doc=document.querySelector('#screen iframe')?.contentDocument;
    if(doc)doc.documentElement.dataset.theme=document.documentElement.dataset.theme;
  });
  AdminOps.background.init();
  await openPage();
}
init();
})();
