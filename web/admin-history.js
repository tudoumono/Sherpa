'use strict';
(() => {
const {esc}=Sherpa;
const getJSON=url=>Sherpa.api('GET',url,undefined,{timeoutMs:15000});
const val=x=>esc(String(x??'未計測'));
const states={completed:'完了',stopped_by_user:'停止',budget:'上限到達',no_evidence:'根拠不足',transport_error:'通信失敗',timeout:'時間切れ',codex_silent:'応答なし',codex_partial:'途中まで'};
const ratings={up:'良い',down:'良くない'};
const option=(v,k)=>'<option value="'+esc(v)+'">'+esc(k)+'</option>';
const options=o=>Object.entries(o).map(([v,k])=>option(v,k)).join('');
function toolTable(tools){
  if(!tools?.length)return '<p>未計測</p>';
  const labels={es_search:'全文検索',ripgrep_search:'文字検索',glob_search:'ファイル名検索',read_doc:'資料の読取',
    read_around:'指定箇所の読取',view_image:'画像の確認',pdf_page_image:'PDF の画像取得',pdf_thumbnails:'PDF の縮小画像',
    pdf_page_ocr:'PDF の文字認識',graph_neighbors:'関係の検索',graph_impact:'影響の確認'};
  return '<p>呼び出し記録と実行記録は同じ操作を含むため、合算しません。画像を開く操作の回数から、外部送信の有無は判定できません。</p>'+
    '<table class="adm-table"><thead><tr><th>記録</th><th>ツール</th><th>呼出</th><th>失敗</th><th>検出件数</th><th>打ち切り</th><th>時間 (ms)</th></tr></thead><tbody>'+
    tools.map(t=>'<tr><td>'+(t.source==='calls'?'呼び出し':'実行')+'</td><td>'+val(labels[t.tool]||t.tool)+'</td><td>'+
      [t.calls,t.errors,t.found,t.truncated,t.ms].map(val).join('</td><td>')+'</td></tr>').join('')+'</tbody></table>';
}
function endLabel(r){
  return r.shutdown?'システム停止':states[r.stop_kind]||r.stop_kind;
}
async function loadRoute(target,id){
  try{
    const view=await getJSON('/admin/answers?fmt=route&query=A-'+encodeURIComponent(id));
    target.replaceChildren(investigationUI.showRoute({id,view}));
  }catch{
    target.textContent='調査経路を取得できませんでした。';
  }
}
function show(root,r){
  const d=document.createElement('dialog');
  d.className='adm-box adm-dialog';
  const partial=r.stop_kind==='stopped_by_user'||r.completion==='partial'||r.stop_kind==='codex_partial';
  const signals={resume_restarted:'再開に失敗し履歴から再試行',listing_failed:'一覧作成に失敗',created_files_failed:'成果物の作成に失敗',
    investigation_record_failed:'調査記録の保存に失敗',coverage_write_failed:'調査範囲の保存に失敗',run_files_failed:'実行ファイルの処理に失敗',
    marp_failed:'スライドの変換に失敗',sources_unverified:'出典未確認',no_sources:'出典なし',graph_degraded:'関係検索の縮退',
    recovered_error:'エラー後に回答を回収',session_unsaved:'セッション未保存',stats_unsaved:'統計未保存'};
  const rounds=r.compaction_rounds?.map((ns,i)=>ns.length?'担当 '+(i+1)+' の '+ns.join('、')+' 往復目':'').filter(Boolean);
  const fields={'利用者':r.user_id,'接続先':r.provider,'モデル':r.model,'終了':endLabel(r),
    '回答の状態':({partial:'部分回答',complete:'完了',failed:'失敗',stopped:'停止'})[r.completion],
    '停止の監査記録（操作時刻は不明）':r.stop_logged_at?Sherpa.fmtDateTime(r.stop_logged_at):'—',
    '再試行・失敗段階などの記録':r.signals?.map(k=>signals[k]).join('、')||'該当記録なし',
    '圧縮位置':rounds?.join(' ／ ')||'該当記録なし','検索の打ち切り':r.search_truncated,
    '画像の確認・文字認識':r.tools?.filter(t=>['view_image','pdf_page_ocr','pdf_thumbnails','pdf_page_image'].includes(t.tool)).map(t=>t.tool+' '+(t.source==='calls'?'呼び出し':'実行')+' '+t.calls+' 回').join(' ／ ')||'該当記録なし',
    '所要時間 (ms)':r.duration_ms,'準備 (ms)':r.phase_prepare_ms,'調査 (ms)':r.phase_agent_ms,'後処理 (ms)':r.phase_post_ms,
    'エラー':r.codex_error_code,'入力':r.input_tokens,'うちキャッシュ':r.cached_input_tokens,'出力':r.output_tokens,
    'うち推論':r.reasoning_output_tokens,'往復':r.api_rounds_total,'自動継続':r.auto_continues,'圧縮':r.compactions_total,
    'ツール呼び出し':r.tool_calls_total,'ツール失敗':r.tool_errors,'回答に付いた出典数':r.sources_count,
    '開いた資料数':r.opened_unknown?'一部不明（確認できた資料 '+(r.opened_docs_count??'未計測')+'）':r.opened_docs_count,
    '呼び出し記録の欠け':r.call_log_missing,
    '評価':ratings[r.rating]||'未評価','理由':r.tags?.join('、')||'—','コメント':r.comment||'—'};
  d.innerHTML='<div class="adm-row"><h2>回答 A-'+val(r.message_id)+'</h2><button class="btn-secondary mini">閉じる</button></div>'+
    '<h3>質問</h3><pre>'+val(r.question)+'</pre><h3>回答'+(partial?'（保存分・表示範囲は不明）':'')+'</h3><pre>'+
    val(partial&&r.saved_body!=null?r.saved_body||'本文の記録なし':r.answer||'本文の記録なし')+'</pre>'+
    (partial&&r.saved_body!=null&&r.answer!==r.saved_body?'<details><summary>注記を含む保存内容</summary><pre>'+val(r.answer)+'</pre></details>':'')+
    '<a href="#investigate" class="btn-secondary mini">この回答を AI で調査</a><section class="adm-route" aria-live="polite">調査経路を取得中…</section><h3>記録</h3><table class="adm-table">'+
    Object.entries(fields).map(([k,v])=>'<tr><th>'+k+'</th><td>'+val(v)+'</td></tr>').join('')+'</table><h3>ツール別の記録</h3>'+toolTable(r.tools);
  d.querySelector('button').onclick=()=>d.close();
  d.querySelector('a').onmousedown=e=>e.preventDefault();
  d.querySelector('a').onclick=()=>{
    const selection=getSelection();
    const quote=selection&&d.contains(selection.anchorNode)&&d.contains(selection.focusNode)?selection.toString().slice(0,800):'';
    const route=d.querySelector('.adm-route');
    window.AdminInvestigation?.quote(r.message_id,quote&&!selection.containsNode(route,true)?quote:'');
    d.close();
  };
  d.onclose=()=>d.remove();
  root.append(d);
  d.showModal();
  loadRoute(d.querySelector('.adm-route'),r.message_id);
}
async function answers(root){
  root.innerHTML='<section class="adm-box"><form class="adm-row">'+
    '<input type="date" aria-label="開始日" name="start">〜<input type="date" aria-label="終了日" name="end">'+
    '<input name="query" placeholder="質問・回答・回答 ID" aria-label="質問・回答・回答 ID">'+
    '<input name="user" placeholder="利用者 ID" aria-label="利用者 ID" size="12"><input name="model" aria-label="モデル名" placeholder="モデル名" size="14">'+
    '<select name="state" aria-label="終了状態">'+option('','全状態')+options(states)+'</select>'+
    '<select name="rating" aria-label="評価">'+options({all:'全評価',rated:'評価あり',none:'未評価',...ratings})+'</select>'+
    '<input name="tag" aria-label="評価理由" placeholder="評価理由のタグ" size="14"><button class="btn-secondary mini">絞り込む</button>'+
    '<button class="btn-secondary mini" type="reset">条件をクリア</button></form>'+
    '<div class="adm-row">期間省略時は直近30日間（日本時間）。個人領域を含む会話は表示しません。'+
    '<button class="btn-secondary mini" data-dl="csv">CSV で保存</button><button class="btn-secondary mini" data-dl="jsonl">JSONL で保存</button>'+
    '<a href="#feedback">評価の集計</a></div><p role="status"></p><div class="records"></div></section>';
  const form=root.querySelector('form'),status=root.querySelector('p'),target=root.querySelector('.records');
  let offset=0,sort='date',dir='desc',seq=0;
  function url(fmt){
    const q=new URLSearchParams({sort,direction:dir,offset:String(offset),fmt});
    for(const [k,v] of new FormData(form))if(v.trim())q.set(k,v.trim());
    return '/admin/answers?'+q;
  }
  for(const btn of root.querySelectorAll('[data-dl]'))btn.onclick=async()=>{
    const fmt=btn.dataset.dl;
    btn.disabled=true;
    try{
      const res=await fetch(url(fmt));
      if(!res.ok||!res.headers.get('Content-Disposition')?.includes('attachment'))throw Error();
      Sherpa.downloadBlob(await res.blob(), 'answers.'+fmt);
    }catch{status.textContent='保存できません。権限を確認し、2,000 件以内に絞ってください。';}
    finally{btn.disabled=false;}
  };
  async function load(){
    const id=++seq;
    status.replaceChildren(adminLoading('回答履歴を検索しています…'));target.replaceChildren();
    try{
      const {items,more,unsaved}=await getJSON(url('json'));
      if(id!==seq)return;
      status.textContent=items.length?(offset+1)+'〜'+(offset+items.length)+' 件を表示':'該当する保存済み回答はありません。';
      const labels={date:'日時',user:'利用者',model:'モデル',id:'質問',rating:'評価',state:'終了状態',duration:'時間',tools:'呼出',compressed:'圧縮'};
      target.innerHTML='<table class="adm-table"><thead><tr>'+Object.entries(labels).map(([k,v])=>'<th>'+
        (['rating','state'].includes(k)?v:'<button class="btn-secondary mini" data-sort="'+k+'">'+v+(sort===k?(dir==='desc'?' ↓':' ↑'):'')+'</button>')+'</th>').join('')+
        '</tr></thead><tbody>'+items.map((r,i)=>'<tr><td>'+val(new Date(r.created_at).toLocaleString('ja-JP'))+'</td><td>'+val(r.user_id)+'</td><td>'+val(r.model)+
          '</td><td><button class="btn-secondary mini" data-i="'+i+'">'+val(r.question?.slice(0,84)||('A-'+r.message_id))+'</button></td><td>'+
          val(ratings[r.rating]||'未評価')+'</td><td>'+val(endLabel(r))+'</td><td>'+
          val(r.duration_ms==null?null:(r.duration_ms/1000).toFixed(1)+'秒')+'</td><td>'+val(r.tool_calls_total)+'</td><td>'+val(r.compactions_total)+'</td></tr>').join('')+
        '</tbody></table><div class="adm-row"><button class="btn-secondary mini" data-prev>前へ</button><button class="btn-secondary mini" data-next>次へ</button></div>';
      if(unsaved?.length)target.insertAdjacentHTML('beforeend','<h3>回答を保存せずに停止（監査記録の新しい順に最大50件）</h3>'+
        '<p>表示の有無は不明です。この一覧は保存用ファイルには含みません。</p>'+
        unsaved.map(r=>'<details><summary>'+val(Sherpa.fmtDateTime(r.stop_logged_at))+'　'+val(r.user_id)+'</summary><pre>'+val(r.question)+'</pre></details>').join(''));
      for(const b of target.querySelectorAll('[data-i]'))b.onclick=()=>show(root,items[b.dataset.i]);
      for(const b of target.querySelectorAll('[data-sort]'))b.onclick=()=>{
        dir=sort===b.dataset.sort&&dir==='desc'?'asc':'desc';sort=b.dataset.sort;offset=0;load();
      };
      const prev=target.querySelector('[data-prev]'),next=target.querySelector('[data-next]');
      prev.disabled=!offset;next.disabled=!more;
      prev.onclick=()=>{offset-=50;load();};next.onclick=()=>{offset+=50;load();};
    }catch{if(id===seq)status.textContent='検索に失敗しました。期間は366日以内で指定してください。';}
  }
  form.onsubmit=e=>{e.preventDefault();offset=0;load();};
  form.onreset=()=>setTimeout(()=>{offset=0;load();});
  await load();
}
async function errors(root){
  const [audit,answersResult]=await Promise.allSettled([
    getJSON('/admin/audit?limit=500'),getJSON('/admin/answers?state=errors')
  ]);
  const groups=new Map(),warnings=[];
  function add(kind,target,reason,r){
    const key=JSON.stringify([kind,target,reason]);
    if(!groups.has(key))groups.set(key,{kind,target,reason,records:[]});
    groups.get(key).records.push(r);
  }
  if(answersResult.status==='fulfilled'){
    for(const r of answersResult.value.items){
      const target=(r.provider||'接続方式未計測')+' / '+(r.model||'モデル未計測');
      add('回答',target,r.codex_error_code||states[r.stop_kind]||r.stop_kind||'回答失敗',r);
    }
    if(answersResult.value.more)warnings.push('回答の障害が500件を超えたため、新しい500件を表示しています。');
  }else warnings.push('回答の障害を取得できませんでした。');
  if(audit.status==='fulfilled'){
    for(const r of audit.value.rows){
      if(r.action==='chat.turn'||r.detail?.personal||r.detail?.stopped||r.detail?.stop_kind==='stopped_by_user')continue;
      if(!['error','failure','failed','deny','denied'].includes(r.outcome)&&r.severity!=='warning')continue;
      const cause=r.detail?.code||r.detail?.error_code||r.reason||r.outcome||r.severity;
      add('監査',[r.action,r.resource_type,r.resource_id].filter(Boolean).join(' / '),cause,r);
    }
  }else warnings.push('監査ログを取得できませんでした。');
  const stamp=r=>new Date(r.created_at).getTime();
  const date=r=>val(new Date(r.created_at).toLocaleString('ja-JP',{timeZone:'Asia/Tokyo'}));
  const list=[...groups.values()];
  for(const g of list)g.records.sort((a,b)=>stamp(b)-stamp(a));
  list.sort((a,b)=>stamp(b.records[0])-stamp(a.records[0]));
  root.innerHTML='<section class="adm-box"><p>直近30日間の回答の障害（最大500件）と、監査ログの最新500件に含まれる失敗・拒否・警告を集計します。回答は接続方式・モデル・原因でまとめています。停止操作・個人領域を含む会話・削除済み会話は回答の集計から除きます。</p>'+
    '<p>時刻は日本時間です。復旧の有無は記録から判定していません。 <a href="#audit">監査ログ</a></p>'+
    '<p role="status">'+warnings.map(val).join(' ')+'</p>'+
    (list.length?'<table class="adm-table"><thead><tr><th>種別</th><th>対象・原因</th><th>初回</th><th>最終</th><th>発生回数</th></tr></thead><tbody>'+
      list.map(({kind,target,reason,records})=>'<tr><td>'+kind+'</td><td><details><summary>'+val(target)+' ・ '+val(reason)+'</summary>'+
        records.map(r=>kind==='回答'?'<p><button class="btn-secondary mini" data-answer="'+val(r.message_id)+'">回答 A-'+val(r.message_id)+'</button> '+date(r)+'</p>':
          '<details><summary>監査 #'+val(r.id)+'　'+date(r)+'</summary><p>結果　'+val(r.outcome)+'　重要度　'+val(r.severity)+
          '<br>操作　'+val(r.action)+'<br>対象　'+val(r.resource_id||r.resource_type)+'<br>原因　'+val(reason)+
          (r.action.startsWith('ingest')?' <a href="#jobs">取り込み履歴</a>':'')+'</p></details>').join('')+
        '</details></td><td>'+date(records.at(-1))+'</td><td>'+date(records[0])+'</td><td>'+records.length+' 回</td></tr>').join('')+
      '</tbody></table>':warnings.length?'':'該当する記録はありません。')+'</section>';
  if(list.length){
    const filter=document.createElement('div');
    filter.className='adm-row';
    filter.innerHTML='<select aria-label="種別"><option value="">全種別</option><option>回答</option><option>監査</option></select>'+
      '<input type="search" placeholder="対象・原因" aria-label="対象・原因"><output></output>';
    const rows=root.querySelectorAll('tbody>tr');
    root.querySelector('table').before(filter);
    filter.oninput=()=>{
      const term=filter.querySelector('input').value.trim().toLowerCase(),kind=filter.querySelector('select').value;
      let count=0;
      rows.forEach((row,i)=>{
        const g=list[i];
        row.hidden=!!((kind&&kind!==g.kind)||!(g.target+' '+g.reason).toLowerCase().includes(term));
        if(!row.hidden)count++;
      });
      filter.querySelector('output').textContent=count+' グループ';
    };
    filter.oninput();
  }
  for(const btn of root.querySelectorAll('[data-answer]'))btn.onclick=async()=>{
    btn.disabled=true;
    try{
      const {items}=await getJSON('/admin/answers?state=errors&query=A-'+encodeURIComponent(btn.dataset.answer));
      if(!items.length)throw Error();
      if(root.isConnected)show(root,items[0]);
    }catch{root.querySelector('[role="status"]').textContent='この回答を表示できません。アクセス権限や記録の有無を確認してください。';}
    finally{btn.disabled=false;}
  };
}
window.AdminHistory={answers,errors};
})();
