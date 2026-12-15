"""Model replacement controls used by the settings page."""
BODY = '''
<section class="card" id="wizard" style="margin-top:12px" aria-labelledby="wizardTitle">
<style>
#wizard .wizard-steps{display:flex;gap:6px;flex-wrap:wrap;list-style:none;padding:0}
#wizard .wizard-steps li{border-block-end:2px solid currentColor;padding:4px 8px;opacity:.65}
#wizard .wizard-steps [aria-current=step]{color:#8bd8ff;opacity:1;font-weight:700}
#wizard .wizard-table{overflow-x:auto}
#wizard .wizard-table input[type=number]{width:7ch}
#wizard .wizard-table .changed{color:#ff9696}
#wizard .wizard-warning{color:#ffd37a}
#wizard :focus-visible{outline:2px solid #8bd8ff;outline-offset:2px}
</style>
<h3 id="wizardTitle">模型更换向导</h3>
<ol class="wizard-steps" aria-label="更换进度">
<li>① 导入</li><li>② 转换</li><li>③ 类别审批</li><li>④ 板端验证</li><li>⑤ 上线</li><li>⑥ 观察 / 回滚</li>
</ol>
<p class="muted" id="wizStatus" role="status">上传 .pt 后开始转换。</p>
<div class="row"><label>外部候选包 <input type="file" accept=".zip" id="wizZip" data-wiz-write></label>
<button class="btn" data-wiz-write onclick="wizardImport()">导入 ZIP</button><span id="wizImportStatus" role="status"></span></div>
<div class="row"><button class="btn sm ghost" onclick="loadWizard(true)">刷新候选与备份</button></div>
<div class="wizard-table"><table id="wizList"></table></div>
<div id="wizReview" hidden>
  <h4>与现役类别对比</h4><p id="wizRemoved" class="wizard-warning"></p>
  <div class="wizard-table"><table id="wizClasses"></table></div>
  <details><summary>查看全部字段差异</summary><pre id="wizDiff"></pre></details>
  <div class="row"><button class="btn" id="wizSave" onclick="wizardSave()">保存类别</button>
  <label><input id="wizConfirm" type="checkbox" onchange="wizardControls()"> 我已核对差异</label>
  <button class="btn primary" id="wizApprove" onclick="wizardAction('approve',{confirm_diff:true,revision:wz.data.revision})">批准</button>
  <span id="wizApproveHint" class="muted"></span></div>
  <div class="row"><button class="btn" id="wizValidate" onclick="wizardValidate()">开始板端验证</button>
  <span id="wizValidateHint" class="muted"></span></div>
  <p id="wizMetrics"></p>
  <div class="row"><button class="btn primary" id="wizPromote" onclick="wizardPromote()">上线</button>
  <span id="wizPromoteHint" class="muted"></span>
  <button class="btn ghost" id="wizDelete" onclick="wizardDelete()">删除候选</button></div>
</div>
<h4>观察与回滚</h4><p class="muted">上线后重启服务并在视觉页试扫。发现异常时恢复对应备份，再重启。</p>
<div id="wizBackups"></div>
<h4>回归集与难例集</h4><p id="wizCoverage" class="muted"></p>
<div class="row"><label>图像来源 <select id="wizRecording" data-wiz-write></select></label>
<label><input type="checkbox" id="wizUseCandidate" data-wiz-write> 用选中候选检测</label>
<button class="btn" data-wiz-write onclick="wizardPreview()">检测并预览</button></div>
<div id="wizCapture" hidden>
  <canvas id="wizImage" style="max-width:100%;height:auto" aria-label="检测框预览"></canvas>
  <div id="wizLabels" class="row"></div>
  <div class="row"><button class="btn" data-wiz-write onclick="wizardCapture('regression')">加入回归集</button>
  <button class="btn" data-wiz-write onclick="wizardCapture('hard_cases')">加入难例集</button></div>
</div>
</section>
'''

JS = '''
function wizardAttr(s){return esc(s).replaceAll('"','&quot;').replaceAll("'",'&#39;')}
let wz={rows:[], id:null, data:null, readOnly:true, ready:false, busy:false, dirty:false, files:[]};
const wzApi='/api/settings/';
const stageText={converted:'待审批',approved:'待板端验证',validated:'可上线',promoted:'已上线',rejected:'编译门禁未通过'};
function wzCurrent(){return wz.rows.find(x=>x.id===wz.id)}
function wzFormat(value,digits=2){return typeof value==='number'?value.toFixed(digits):'—'}
function wizardControls(){
  const c=wzCurrent(), stage=c?.stage;
  const locked=wz.readOnly?'比赛锁存在，设置只读':wz.busy||wz.importing?'已有任务在运行':'';
  const editable=['converted','approved','validated'].includes(stage);
  const approve=locked||(!editable?'当前候选不可审批':wz.dirty?'请先保存类别':!$('wizConfirm').checked?'请先勾选已核对差异':'');
  const validate=locked||(!wz.ready?'需在 RDK X5 上运行':!c?.has_bin?'缺少 .bin，请完整转换或导入候选包':wz.dirty||!['approved','validated'].includes(stage)?'请先完成类别审批':'');
  const promote=locked||(wz.dirty||stage!=='validated'?'请先完成类别审批和板端验证':'');
  for(const [id,reason] of [['Approve',approve],['Validate',validate],['Promote',promote]]){
    $('wiz'+id).disabled=!!reason; $('wiz'+id+'Hint').textContent=reason;
  }
  $('wizSave').disabled=!!locked||!editable||!wz.dirty;
  $('wizConfirm').disabled=!!locked||!editable||wz.dirty;
  $('wizDelete').disabled=!!locked||stage==='promoted';
  $('wizDelete').title=locked||(stage==='promoted'?'已上线的候选保留作审计':'');
  $('wizClasses').querySelectorAll('input').forEach(el=>el.disabled=!!locked||!editable);
  $('wizard').querySelectorAll('[data-wiz-write]').forEach(el=>el.disabled=!!locked);
  document.querySelectorAll('[data-settings-write]').forEach(el=>el.disabled=wz.readOnly);
  $('binstall').disabled=wz.readOnly||!probeOk;
  $('wizUseCandidate').disabled=!!locked||!c;
  updateConvertBtn();
  $('wizStatus').textContent=locked||(c?(stageText[stage]||stage):'上传 .pt 后开始转换，或导入已编译的候选包。');
  let current=({converted:2,approved:3,validated:4,promoted:5,rejected:1})[stage]??(wz.busy?1:0);
  $('wizard').querySelectorAll('.wizard-steps li').forEach((el,i)=>{
    if(i===current) el.setAttribute('aria-current','step'); else el.removeAttribute('aria-current');
  });
}
async function loadWizard(detail=false){
  let d=await J(wzApi+'candidates'); if(!d.ok){$('wizStatus').textContent=d.error||'读取候选失败';return}
  wz.rows=d.candidates; wz.readOnly=d.read_only; wz.ready=d.board_ready; wz.files=d.current_files;
  let prev=wz.id;
  if(!wzCurrent()) wz.id=wz.rows[0]?.id||null;
  $('wizList').innerHTML='<tr><th>候选</th><th>来源</th><th>类数</th><th>最低余弦</th><th>一致率</th><th>FPS</th><th>状态</th><th>创建时间</th></tr>'+
    (wz.rows.map(c=>`<tr><td><button class="btn sm ghost" aria-pressed="${c.id===wz.id}" onclick="wizardSelect('${esc(c.id)}')">${esc(c.id)}</button></td><td>${c.source==='import'?'外部包':'转换'}</td><td>${c.class_count}</td><td>${wzFormat(c.cosine_min,5)}</td><td>${wzFormat(c.consistency,3)}</td><td>${wzFormat(c.performance?.fps,1)}</td><td>${esc(stageText[c.stage]||c.stage)}</td><td>${esc(c.created_at)}</td></tr>`).join('')||'<tr><td colspan="8">暂无候选</td></tr>');
  $('wizReview').hidden=!wz.id;
  if(wz.id&&(wz.id!==prev||detail||!wz.data)) await wizardDetails();
  let c=wzCurrent(), p=c?.performance;
  let r=c?.regression; let reg=r==='no_dataset'||r?.status==='no_dataset'?'无回归集':r?.status==='evaluated'?`回归 P ${wzFormat(r.precision*100,1)}% / R ${wzFormat(r.recall*100,1)}% / IoU ${wzFormat(r.mean_iou,3)}，${r.box_images} 张带框图`:r?'回归集缺少目标框标注':'';
  $('wizMetrics').textContent=[c?.validation_error,...(c?.gate_reasons||[]),p&&`一致率 ${wzFormat(c.consistency,3)}，BPU ${wzFormat(c.bpu_ms,1)} ms，平均 ${wzFormat(p.mean_ms,1)} ms，P95 ${wzFormat(p.p95_ms,1)} ms，${wzFormat(p.fps,1)} FPS，峰值 RSS ${wzFormat(p.peak_rss_bytes/1048576,1)} MiB`,reg].filter(Boolean).join('；');
  $('wizMetrics').classList.toggle('wizard-warning',!!c?.validation_error||!!r&&r.status!=='evaluated');
  let b=await J(wzApi+'backups');
  $('wizBackups').innerHTML=b.ok?(b.backups.map(v=>`<div class="row"><span>${esc(v.id)}</span><button class="btn sm" data-wiz-write onclick="wizardRollback('${esc(v.id)}')">回滚到此版本</button></div>`).join('')||'暂无备份'):esc(b.error||'读取备份失败');
  wizardControls();
  if(detail||!$('wizRecording').length)loadWizardDataset();
}
async function wizardImport(){
  const file=$('wizZip').files[0];
  if(!file){toast('请选择候选 ZIP',false);return}
  if(wz.dirty&&!window.confirm('放弃未保存的类别修改？'))return;
  wz.importing=true;wizardControls();$('wizImportStatus').textContent='正在上传并校验…';
  try{
    const resp=await fetch(wzApi+'candidate/import',{method:'POST',headers:{'Content-Type':'application/zip'},body:file});
    const d=await resp.json();
    $('wizImportStatus').textContent=d.ok?'已导入 '+d.id:d.error||'导入失败';
    if(d.ok){wz.id=d.id;wz.data=null;$('wizZip').value='';await loadWizard(true)}
  }catch(e){$('wizImportStatus').textContent='导入中断：'+e.message}
  finally{wz.importing=false;wizardControls()}
}
async function wizardSelect(id){
  if(wz.id===id)return;
  if(wz.dirty&&!window.confirm('放弃未保存的类别修改？'))return;
  wz.id=id; wz.data=null; await loadWizard(true);
}
async function wizardDetails(){
  const id=wz.id;
  let d=await J(wzApi+'candidate/classes?id='+encodeURIComponent(id));
  if(wz.id!==id)return;
  if(!d.ok){toast(d.error||'无法读取类别',false);return}
  wz.data=d; wz.dirty=false; $('wizConfirm').checked=false;
  const removed=d.diff.removed;
  $('wizRemoved').textContent=removed.length?'现役有、新模型无：'+removed.join('、')+'。请对照赛规和实物确认五棱柱等类别的去留。':'';
  $('wizDiff').textContent=JSON.stringify(d.diff,null,2);
  let changed=(r,k)=>d.diff.added.includes(r.name)||Object.hasOwn(d.diff.changed[r.name]||{},k)?'changed':'';
  $('wizClasses').innerHTML='<tr><th>ID</th><th>模型类别</th><th>形状键</th><th>高度 (mm)</th><th>薄壁件</th></tr>'+
    d.classes.map(r=>`<tr><td>${r.id}</td><td class="${changed(r,'id')}">${esc(r.name)}</td><td class="${changed(r,'shape_cn')}"><input aria-label="形状键 ${wizardAttr(r.name)}" value="${wizardAttr(r.shape_cn||'')}" oninput="wizardDirty()"></td><td class="${changed(r,'height_mm')}"><input aria-label="高度 ${wizardAttr(r.name)}" type="number" min="0.01" step="any" value="${wizardAttr(r.height_mm??'')}" oninput="wizardDirty()"></td><td class="${changed(r,'thin_wall')}"><input aria-label="薄壁件 ${wizardAttr(r.name)}" type="checkbox" ${r.thin_wall?'checked':''} onchange="wizardDirty()"></td></tr>`).join('');
  wizardControls();
}
function wizardDirty(){wz.dirty=true;$('wizConfirm').checked=false;wizardControls()}
async function wizardSave(){
  let classes=Array.from($('wizClasses').rows).slice(1).map((tr,i)=>{
    let [shape,height,thin]=tr.querySelectorAll('input');
    return {id:i,name:wz.data.classes[i].name,shape_cn:shape.value.trim(),height_mm:height.valueAsNumber,thin_wall:thin.checked};
  });
  let d=await post(wzApi+'candidate/classes?id='+encodeURIComponent(wz.id),{classes});
  toast(d.ok?'类别已保存':d.error,d.ok); if(d.ok)await loadWizard(true);
}
async function wizardAction(action,body={}){
  let d=await post(wzApi+'candidate/'+action,{id:wz.id,...body});
  toast(d.ok?(d.restart_hint||'操作完成'):d.error,d.ok);
  if(d.ok)await loadWizard(true);
  return d;
}
async function wizardValidate(){
  let d=await wizardAction('validate');
  if(d.ok){wz.busy=true;jobId=d.job_id;jobSince=0;$('joblog').textContent='';pollJob()}
}
function wizardPromote(){
  if(!confirm2('上线 '+wz.id+'？\\n写入 model.bin、model.onnx、model.json、classes.json、ACTIVE.json。\\n备份 '+wz.files.join('、')+'。'))return;
  wizardAction('promote').then(d=>{if(d.ok)loadCurrent()});
}
function wizardDelete(){if(confirm2('删除候选 '+wz.id+'？'))wizardAction('delete')}
let wzCapture=null;
async function loadWizardDataset(){
  let d=await J(wzApi+'dataset');if(!d.ok)return;
  const label=(kind,title)=>title+' '+d[kind].images+' 张'+Object.entries(d[kind].coverage).map(([n,v])=>' / '+n+' '+v).join('');
  $('wizCoverage').textContent=label('regression','回归集')+'；'+label('hard_cases','难例集');
  let select=$('wizRecording'),prev=select.value;
  select.replaceChildren(new Option('当前帧',''),...d.recordings.map(n=>new Option(n,n)));
  if(d.recordings.includes(prev))select.value=prev;
}
async function wizardPreview(){
  let d=await post(wzApi+'dataset/preview',{recording:$('wizRecording').value,id:$('wizUseCandidate').checked?wz.id:null});
  if(!d.ok){toast(d.error,false);return}
  wzCapture=d.capture_id;
  $('wizCapture').hidden=false;
  $('wizLabels').replaceChildren(...d.targets.map((r,i)=>{
    let label=document.createElement('label'),select=document.createElement('select');
    label.textContent=`目标 ${i+1} `;select.setAttribute('data-wiz-write','');
    select.replaceChildren(...d.names.map(n=>new Option(n,n)));select.value=r.name;
    label.append(select);return label;
  }));
  if(!d.targets.length)$('wizLabels').textContent='未检测到目标，可保存为背景图。';
  const image=new Image();
  image.onload=()=>{
    if(wzCapture!==d.capture_id)return;
    const canvas=$('wizImage'),ctx=canvas.getContext('2d');
    canvas.width=image.width;canvas.height=image.height;ctx.drawImage(image,0,0);
    ctx.font='bold 15px sans-serif';ctx.strokeStyle='#8bd8ff';ctx.fillStyle='#8bd8ff';ctx.lineWidth=2;
    d.targets.forEach(({box:[x,y,w,h]},i)=>{
      let left=(x-w/2)*image.width,top=(y-h/2)*image.height;
      ctx.strokeRect(left,top,w*image.width,h*image.height);ctx.fillText(String(i+1),left+3,top+16);
    });
  };
  image.src='data:image/jpeg;base64,'+d.image;
  wizardControls();
}
async function wizardCapture(kind){
  let labels=Array.from($('wizLabels').querySelectorAll('select'),el=>el.value);
  let d=await post(wzApi+'dataset/save',{kind,capture_id:wzCapture,labels});
  toast(d.ok?'已保存 '+d.file:d.error,d.ok);if(d.ok)loadWizardDataset();
}
async function wizardRollback(id){
  if(!confirm2('恢复备份 '+id+' 的模型和类别？当前版本也会备份。'))return;
  let d=await post(wzApi+'rollback',{backup_id:id});toast(d.ok?d.restart_hint:d.error,d.ok);
  if(d.ok){await loadWizard(true);loadCurrent()}
}
'''
