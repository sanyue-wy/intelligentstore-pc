# -*- coding: utf-8 -*-
"""调试台三节页面 (流程调试 / 通讯调试 / 完整过程调试) 的 HTML。

由 tools/vision_tool.py 的网页服务在 /flow /comm /run 三个路由直接返回，
共用 /static/app.css 与 /static/common.js，顶部导航与视觉页一致。
纯字符串拼接 (脚本里的花括号不做 Python 格式化)。
"""
from __future__ import annotations

LINKS = [("视觉调试", "/"), ("流程调试", "/flow"), ("通讯调试", "/comm"), ("完整调试", "/run"), ("设置", "/settings")]
OFFICIAL_BADGE_ONLY_RUN = True


def nav(active):
    s = '<div class="topnav"><span class="brand">智能分拣调试台</span>'
    for name, href in LINKS:
        cls = ' class="on"' if href == active else ''
        s += '<a href="%s"%s>%s</a>' % (href, cls, name)
    official = (not OFFICIAL_BADGE_ONLY_RUN) or (active in ("/run", "完整调试"))
    badge = ('<span class="badge ok">正式比赛 · ./is.sh web --arm</span>'
             if official else '<span class="badge dbg">调试模式 · 非比赛</span>')
    s += '<span class="spacer"></span>' + badge
    s += '<a href="/screen" target="_blank" style="margin-left:8px">大屏预览</a></div>'
    return s


def _doc(title, active, body, script):
    return ('<!doctype html><html lang="zh"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>' + title + '</title>'
            '<link rel="stylesheet" href="/static/app.css"></head>'
            '<body class="is-debug">' + nav(active) +
            '<main class="page">' + body + '</main>'
            '<script src="/static/common.js"></script>'
            '<script src="/static/screen_grid.js"></script>'
            '<script>' + script + '</script></body></html>')


# ------------------------------------------------------------------ 通讯调试
_COMM_BODY = """
<div class="grid2">
  <div class="card"><h3>串口连接</h3>
    <div class="row"><label>端口</label><select id="port" style="min-width:220px"></select>
      <button class="btn sm ghost" onclick="ports()">刷新</button></div>
    <div class="row"><label>波特率</label><input id="baud" value="115200" style="width:100px">
      <button class="btn primary" onclick="conn()">连接</button>
      <button class="btn" onclick="mock()">Mock 模拟</button>
      <button class="btn danger" onclick="disc()">断开</button>
      <span id="link" class="badge">--</span></div>
    <h3 style="margin-top:16px">实时状态帧 (HostStatus)</h3>
    <table id="status"></table>
  </div>
  <div class="card"><h3>发送命令 <span class="sub">急停一键直达, 危险动作二次确认</span></h3>
    <div class="row">
      <button class="btn sm" onclick="send('clear')">清报警</button>
      <button class="btn sm danger" onclick="send('estop')">急停</button>
      <button class="btn sm" onclick="send('cancel')">取消任务</button>
      <button class="btn sm" onclick="send('permit')">允许抓取</button>
    </div>
    <div class="row">
      <button class="btn sm" onclick="send('grip_open')">夹爪开</button>
      <button class="btn sm" onclick="send('grip_close')">夹爪合</button>
      <button class="btn sm" onclick="send('z_up')">Z 抬</button>
      <button class="btn sm" onclick="send('z_down')">Z 下潜</button>
    </div>
    <div class="row">
      <button class="btn sm" onclick="send('tray_shake')">托盘抖料</button>
      <button class="btn sm" onclick="send('tray_home')">托盘回零</button>
      <button class="btn sm" onclick="send('poll')">轮询</button>
    </div>
    <div class="row"><label>储物盘到槽</label><input id="slot" value="0" style="width:64px">
      <button class="btn sm" onclick="send('storage_slot',{slot:+$('slot').value})">GOTO_SLOT</button>
      <button class="btn sm" onclick="send('storage_step',{ccw:true})">步进 CCW</button>
      <button class="btn sm" onclick="send('storage_step',{ccw:false})">步进 CW</button></div>
    <div class="row"><label>点动 x,y (mm)</label><input id="mx" type="number" step="0.1" value="80" style="width:76px">
      <input id="my" type="number" step="0.1" value="120" style="width:76px">
      <button class="btn sm" onclick="move()">MOVE</button>
      <span class="muted">task_id=0 纯点动 · 绝对坐标</span></div>
    <div class="row muted">状态帧包含 state / busy / estop / alarm / res_flags / pick_ready / 当前坐标 / 储物盘槽位。</div>
  </div>
</div>
<div class="card" style="margin-top:12px">
  <div class="card-hdr">
    <h3>收发日志 <span class="sub" id="logsub">0 条</span></h3>
    <div class="log-tools">
      <label class="muted" style="font-size:12px" for="logLimit">保存上限</label>
      <select id="logLimit" onchange="setLogLimit()" style="padding:3px 6px;font-size:12px">
        <option>100</option><option>200</option><option selected>400</option>
        <option>1000</option><option>2000</option><option>5000</option>
      </select>
      <button class="btn sm ghost" type="button" onclick="copyLogs()">复制日志</button>
      <button class="btn sm ghost" type="button" onclick="clearLogs()">一键清理</button>
    </div>
  </div>
  <div class="log" id="log"></div>
</div>
"""

_COMM_JS = """
async function ports(){
  let d=await J('/api/comm/ports'); let s=$('port');
  s.innerHTML=(d.ports||[]).map(p=>'<option value="'+esc(p.port)+'">'+esc(p.port)+' — '+esc(p.desc)+'</option>').join('')||'<option value="">(未发现串口, 可用 Mock)</option>';
}
async function refresh(){
  let d=await J('/api/comm/state');
  if(!d.available){$('link').innerText='通讯客户端不可用';$('link').className='badge bad';return}
  let lb=d.connected?(d.mock?'Mock 已连接':'已连接'):'未连接';
  $('link').innerText=lb+(d.link?' · '+d.link:'');
  $('link').className='badge '+(d.connected?'ok':'bad');
  let st=d.status||{}; let R=[
    ['状态',st.state_desc||st.state],['忙',st.busy?'是':'否'],['急停',st.estop?'是':'否'],
    ['报警',st.alarm?'是':'否'],['取件位',st.pick_ready?'是':'否'],
    ['坐标',(st.x_mm!==undefined?st.x_mm:'-')+', '+(st.y_mm!==undefined?st.y_mm:'-')+' mm'],
    ['res_flags','0x'+(st.res_flags||0).toString(16)],['res_stage',st.res_stage],
    ['储物槽',st.storage_slot],['链路年龄',(d.age_s===null||d.age_s===undefined)?'-':(d.age_s+' s')]];
  $('status').innerHTML=R.map(r=>'<tr><th>'+r[0]+'</th><td>'+esc(r[1])+'</td></tr>').join('');
  let logs=d.logs||[];
  let count=(d.log_count!==undefined&&d.log_count!==null)?d.log_count:logs.length;
  let maxLogs=(d.max_logs!==undefined&&d.max_logs!==null)?d.max_logs:400;
  let sub='已保存 '+count+' / 上限 '+maxLogs+' 条';
  if(count>logs.length)sub+='（显示最近 '+logs.length+' 条）';
  $('logsub').innerText=sub;
  let sel=$('logLimit');
  if(sel&&d.max_logs!==undefined&&d.max_logs!==null&&document.activeElement!==sel){
    let val=String(d.max_logs);
    if(![...sel.options].some(o=>o.value===val)){
      let opt=document.createElement('option');
      opt.value=val;opt.textContent=val;
      sel.appendChild(opt);
    }
    sel.value=val;
  }
  renderLog(logs,d.log_seq);
}
let lastLogSeq=null,lastLogLen=-1;
function hasLogSelection(){
  let sel=window.getSelection&&window.getSelection();
  if(!sel||sel.isCollapsed||!sel.toString())return false;
  let box=$('log');
  if(!box)return false;
  let a=sel.anchorNode,f=sel.focusNode;
  return (a&&box.contains(a))||(f&&box.contains(f));
}
function fmtLogTime(t){
  if(t===undefined||t===null||!isFinite(t))return '';
  let dt=new Date(Number(t)*1000);
  let p=n=>String(n).padStart(2,'0');
  return p(dt.getHours())+':'+p(dt.getMinutes())+':'+p(dt.getSeconds())+' ';
}
function renderLog(logs,seq){
  if(seq===lastLogSeq&&logs.length===lastLogLen)return;
  if(hasLogSelection())return;
  let el=$('log'); let atBottom=(el.scrollHeight-el.scrollTop-el.clientHeight)<40;
  let h=logs.map(l=>'<div class="'+esc(l.kind)+'">'+fmtLogTime(l.t)+(l.kind=='tx'?'TX ':l.kind=='rx'?'RX ':'· ')+esc(l.text)+'</div>').join('');
  el.innerHTML=h;
  lastLogSeq=seq;lastLogLen=logs.length;
  if(atBottom)el.scrollTop=el.scrollHeight;
}
async function copyText(text,okMsg){
  let ok=false;
  if(navigator.clipboard&&window.isSecureContext){
    try{await navigator.clipboard.writeText(text);ok=true;}catch(e){}
  }
  if(!ok){
    try{
      let ta=document.createElement('textarea');
      ta.value=text;
      ta.setAttribute('readonly','');
      ta.style.position='fixed';
      ta.style.left='-9999px';
      document.body.appendChild(ta);
      ta.select();
      ok=document.execCommand('copy');
      document.body.removeChild(ta);
    }catch(e){ok=false;}
  }
  if(ok){toast(okMsg,true);}
  else{toast('复制失败，请手动拖选',false);}
}
async function setLogLimit(){
  let sel=$('logLimit');
  let d=await post('/api/comm/logs/limit',{max_logs:Number(sel.value)});
  if(d.ok){toast('保存上限已设为 '+d.max_logs+' 条',true);}
  else{toast(d.error||'设置失败',false);}
  sel.blur();
  refresh();
}
async function clearLogs(){
  let d=await post('/api/comm/logs/clear');
  if(d.ok){$('log').innerHTML='';lastLogSeq=null;lastLogLen=-1;toast('日志已清空',true);}
  else{toast(d.error||'清空失败',false);}
  refresh();
}
async function copyLogs(){
  let r;
  try{r=await fetch('/api/comm/logs.txt');}catch(e){toast('复制失败，请手动拖选',false);return;}
  if(!r.ok){toast('读取日志失败 (HTTP '+r.status+')',false);return;}
  let text=await r.text();
  if(!text.trim()){toast('当前无日志可复制',false);return;}
  let n=text.replace(/\\n$/,'').split('\\n').length;
  await copyText(text,'已复制 '+n+' 条日志');
}
async function conn(){let d=await post('/api/comm/connect',{port:$('port').value,baudrate:+$('baud').value});toast(d.ok?'连接成功':'连接失败: '+(d.error||''),d.ok);refresh()}
async function mock(){let d=await post('/api/comm/mock');toast(d.ok?'已用 MockSTM32 模拟':'失败: '+(d.error||''),d.ok);refresh()}
async function disc(){let d=await post('/api/comm/disconnect');toast(d.ok?'已断开':'失败',d.ok);refresh()}
async function move(){
  let x=+$('mx').value, y=+$('my').value;
  if(!isFinite(x)||!isFinite(y)){toast('坐标必须是数字',false);return;}
  if(!confirm2('确认点动到绝对坐标 '+x+','+y+' mm ?'))return;
  let d=await post('/api/comm/send',{cmd:'move',x:x,y:y});
  toast('点动'+(d.ok?' 已发送':' 失败'+(d.error?' ('+d.error+')':'')),d.ok);refresh();
}
async function send(cmd,extra){
  if(cmd!='estop'&&['move','storage_slot','storage_step','tray_shake','tray_home','grip_close','z_down'].includes(cmd)){
    if(!confirm2('确认发送 '+cmd+' ?'))return;
  }
  let b=Object.assign({cmd:cmd},extra||{});
  let d=await post('/api/comm/send',b);
  let msg=d.ok?(cmd+' 有 ACK'):((d.error&&d.error!=='无响应')?(cmd+' 拒绝: '+d.error):(cmd+' 无响应'));toast(msg,d.ok);refresh();
}
ports();poll(refresh,700);
"""


# ------------------------------------------------------------------ 流程调试
_FLOW_BODY = """
<div class="row flow-actionbar">
  <button class="btn primary" onclick="step('scan')">扫描一次</button>
  <button class="btn" onclick="step('plan')">规划一次</button>
  <button class="btn" onclick="step('exec')">执行一件</button>
  <button class="btn warn" onclick="step('shake')">抖料</button>
  <button class="btn ghost" onclick="step('reset')">重置</button>
  <span id="connbadge" class="badge">--</span>
  <span class="flow-spacer"></span>
  <span id="snapMetaBadge" class="badge mono">未扫描</span>
</div>
<div class="flow-layout">
  <div class="card">
    <div class="flow-bar">
      <h3 style="margin:0">算法画面 <span class="sub" id="flowViewSub">定格快照</span></h3>
      <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
        <div class="flow-seg" id="flowViewSeg">
          <button type="button" data-view="annotated" class="on">标注图</button>
          <button type="button" data-view="raw">原图</button>
          <button type="button" data-view="roi">ROI</button>
          <button type="button" data-view="filter">过滤</button>
          <button type="button" data-view="infer" id="btnViewInfer" style="display:none">推理图</button>
        </div>
        <button type="button" class="btn sm ghost" id="btnFlowZoom" onclick="openFlowModal()">放大</button>
      </div>
    </div>
    <div class="flow-toggles" id="flowToggles">
      <label id="lblOvRoi"><input type="checkbox" id="ovRoi" checked> 托盘 ROI <span id="flowRoiMode" class="flow-roi-tag" style="display:none"></span></label>
      <label id="lblOvBox"><input type="checkbox" id="ovBox"> 检测框/编号</label>
      <label id="lblOvCoord"><input type="checkbox" id="ovCoord"> 坐标 (mm)</label>
      <label id="lblOvReject"><input type="checkbox" id="ovReject"> 被过滤候选</label>
    </div>
    <div class="flow-img-wrap" id="flowImgWrap">
      <img id="flowImg" alt="扫描算法画面">
      <canvas id="flowOverlay" class="flow-overlay"></canvas>
      <div id="flowEmpty" class="flow-img-empty">尚无扫描快照，请先点『扫描一次』</div>
    </div>
    <div id="flowInspect" class="flow-inspect mono muted">点击画布目标或右侧表格行查看详情</div>
    <div id="snapStrip" class="flow-snap-strip"></div>
  </div>
  <div class="flow-side">
    <div class="card">
      <h3>识别结果 <span class="sub" id="targetsSub"></span></h3>
      <div class="flow-table-wrap"><table id="targets"></table></div>
    </div>
    <div class="card">
      <h3>料盒 / 规划</h3>
      <div id="slots" class="flow-slot-grid"></div>
      <div id="warn" class="warn" style="margin-top:6px;font-size:12px"></div>
      <h3 style="margin-top:10px">选中 / 上次结果</h3>
      <pre id="chosen" class="mono muted flow-chosen-pre"></pre>
    </div>
  </div>
</div>
<div class="card" style="margin-top:12px">
  <div class="card-hdr">
    <h3>流程事件</h3>
    <div class="log-tools">
      <button type="button" class="btn sm ghost" id="btnFlowCopyLog" onclick="copyFlowLog()">复制日志</button>
      <button type="button" class="btn sm ghost" id="btnFlowClearLog" onclick="clearFlowLog()">清屏</button>
    </div>
  </div>
  <div class="log flow-log" id="log"></div>
</div>
<div id="imgModal" class="flow-modal" aria-hidden="true">
  <div class="flow-modal-box">
    <div class="flow-modal-hdr">
      <span id="modalMeta" class="mono muted" style="font-size:12px">未扫描</span>
      <div class="flow-seg" id="modalViewSeg">
        <button type="button" data-view="annotated" class="on">标注图</button>
        <button type="button" data-view="raw">原图</button>
        <button type="button" data-view="roi">ROI</button>
        <button type="button" data-view="filter">过滤</button>
        <button type="button" data-view="infer" id="btnModalInfer" style="display:none">推理图</button>
      </div>
      <button type="button" class="btn sm ghost" onclick="closeFlowModal()">关闭 (Esc)</button>
    </div>
    <div class="flow-modal-wrap">
      <div class="flow-modal-stage">
        <img id="flowModalImg" alt="放大算法画面">
        <canvas id="flowModalOverlay"></canvas>
      </div>
    </div>
    <div id="flowModalInspect" class="flow-inspect mono muted" style="margin-top:0">点击目标查看详情</div>
  </div>
</div>
"""

_FLOW_JS = """
let flowState=null,activeSnapId=0,followLatest=true,viewMode='annotated';
let ovPref={roi:true,box:true,coord:true,reject:false};
let selectedTargetId=null,selectedReject=null;
let lastImgKey='',lastModalImgKey='',modalOpen=false;
let lastEvents=[],logClearedMarker=null,lastLogKey='';
let imgLoadErr=false;

function findSnap(d,id){
  let list=(d&&d.scan_snapshots)||[];
  for(let i=0;i<list.length;i++){if(list[i].id===id)return list[i];}
  return null;
}
function activeSnap(){return findSnap(flowState,activeSnapId);}
function viewKind(mode){return mode==='annotated'?'annotated':(mode==='infer'?'infer':'raw');}
function slotLabel(snap,prefix){
  if(!snap||snap.planned_slot===null||snap.planned_slot===undefined)return '';
  return (prefix||'')+(snap.slot_assigned?'':'预计 ')+snap.planned_slot+'号盒';
}
function targetStatus(t,snap){
  let done=snap&&Array.isArray(snap.done_ids)&&snap.done_ids.indexOf(t.id)>=0;
  if(done){
    let sl=(snap.chosen_id===t.id&&snap.planned_slot!=null)?(' → '+slotLabel(snap,'')):'';
    return '已抓取'+sl;
  }
  if(snap&&snap.chosen_id===t.id){
    let sl=snap.planned_slot!=null?(' → '+slotLabel(snap,'')):'';
    return '拟抓'+sl;
  }
  if(t.auto_pick_allowed===false){
    return '待确认'+(t.auto_pick_reason?' ('+t.auto_pick_reason+')':'');
  }
  return '待抓';
}
function fmtInspect(){
  let snap=activeSnap();
  let txt='点击画布目标或右侧表格行查看详情';
  let cls='flow-inspect mono muted';
  if(selectedReject){
    let r=selectedReject;
    txt=r.kind==='limit'
      ?('越界拦截 LIMIT · 像素('+escNum(r.u)+','+escNum(r.v)+') · 世界('+escNum(r.x_mm)+','+escNum(r.y_mm)+') mm · '+(r.reason||''))
      :('检测过滤 · '+(r.class_name||'')+' · '+(r.reason||'')+(r.phase?' · '+r.phase:''));
    cls='flow-inspect mono';
  }else if(snap&&selectedTargetId!==null){
    let ts=activeTableTargets();
    let t=null;
    for(let i=0;i<ts.length;i++){if(ts[i].id===selectedTargetId){t=ts[i];break;}}
    if(!t){
      let st=snap.targets||[];
      for(let i=0;i<st.length;i++){if(st[i].id===selectedTargetId){t=st[i];break;}}
    }
    if(t){
      let c=(t.conf!==undefined&&t.conf!==null)?Number(t.conf).toFixed(2):'-';
      txt='#'+t.id+' '+(t.label||t.class||'-')+' · '+c+
        ' · 像素('+escNum(t.u)+','+escNum(t.v)+')'+
        ' · 世界('+escNum(t.x_mm)+','+escNum(t.y_mm)+') mm'+
        ' · '+targetStatus(t,snap);
      cls='flow-inspect mono';
    }
  }
  $('flowInspect').innerText=txt;$('flowInspect').className=cls;
  $('flowModalInspect').innerText=txt;$('flowModalInspect').className=cls+'';
  $('flowModalInspect').style.marginTop='0';
}
function escNum(v){
  if(v===undefined||v===null||v===''||isNaN(Number(v)))return '-';
  let n=Number(v);
  return Math.abs(n-Math.round(n))<0.05?String(Math.round(n)):n.toFixed(1);
}
function activeTableTargets(){
  if(!flowState)return [];
  let snap=activeSnap();
  let latestId=flowState.latest_scan_id||0;
  if(snap&&snap.id!==latestId)return snap.targets||[];
  return flowState.targets||[];
}
function syncControls(){
  let snap=activeSnap();
  let hasInfer=!!(snap&&snap.has_infer);
  $('btnViewInfer').style.display=hasInfer?'':'none';
  $('btnModalInfer').style.display=hasInfer?'':'none';
  if(viewMode==='infer'&&!hasInfer)viewMode='annotated';
  let sets=[$('flowViewSeg'),$('modalViewSeg')];
  for(let s=0;s<sets.length;s++){
    let bs=sets[s].querySelectorAll('button[data-view]');
    for(let i=0;i<bs.length;i++){bs[i].classList.toggle('on',bs[i].getAttribute('data-view')===viewMode);}
  }
  let isAnn=viewMode==='annotated',isInf=viewMode==='infer',isFlt=viewMode==='filter';
  let roiEl=$('ovRoi'),boxEl=$('ovBox'),crdEl=$('ovCoord'),rejEl=$('ovReject');
  roiEl.disabled=isInf;roiEl.checked=!isInf&&(viewMode==='roi'||ovPref.roi);
  boxEl.disabled=isAnn||isInf;boxEl.checked=!(isAnn||isInf)&&ovPref.box;
  crdEl.disabled=isAnn||isInf;crdEl.checked=!(isAnn||isInf)&&ovPref.coord;
  rejEl.disabled=isInf;rejEl.checked=!isInf&&(isFlt||ovPref.reject);
  $('lblOvRoi').classList.toggle('flow-disabled',roiEl.disabled);
  $('lblOvBox').classList.toggle('flow-disabled',boxEl.disabled);
  $('lblOvCoord').classList.toggle('flow-disabled',crdEl.disabled);
  $('lblOvReject').classList.toggle('flow-disabled',rejEl.disabled);
  let rm=(snap&&snap.roi_mode)||'';
  let rtag=$('flowRoiMode');
  if(rm){
    rtag.style.display='';
    rtag.innerText=rm;
    rtag.title=rm==='conservative'?'conservative 下框出界为「待确认」，不会被删掉':'center_px 模式按中心点判定 ROI';
  }else{rtag.style.display='none';}
  $('flowViewSub').innerText=snap?('快照 #'+snap.id+' · '+(snap.time||'')):'定格快照';
}
function updateImgEl(img,snap,mode,isModal){
  let kind=viewKind(mode);
  let hasImg=snap&&((kind==='annotated'&&(snap.has_ann||snap.has_raw))||(kind==='raw'&&snap.has_raw)||(kind==='infer'&&snap.has_infer));
  if(!snap||!hasImg){
    if(isModal){if(lastModalImgKey!==''){lastModalImgKey='';img.removeAttribute('src');}}
    else{if(lastImgKey!==''){lastImgKey='';img.removeAttribute('src');}}
    return false;
  }
  let key=snap.id+'|'+kind;
  let prev=isModal?lastModalImgKey:lastImgKey;
  if(key!==prev){
    if(isModal)lastModalImgKey=key;
    else{lastImgKey=key;imgLoadErr=false;}
    img.src='/api/flow/scan_image.jpg?id='+encodeURIComponent(snap.id)+'&kind='+encodeURIComponent(kind);
  }
  return true;
}
function syncCanvas(img,cv){
  if(!img||!cv)return;
  let w=img.clientWidth,h=img.clientHeight;
  if(!w||!h)return;
  let dpr=window.devicePixelRatio||1;
  let cw=Math.round(w*dpr),ch=Math.round(h*dpr);
  if(cv.width!==cw||cv.height!==ch){cv.width=cw;cv.height=ch;}
  cv.style.width=w+'px';cv.style.height=h+'px';
}
function drawTag(ctx,text,x,y,bg,fg,cw,ch){
  ctx.font='12px ui-monospace, Consolas, monospace';
  let pad=4,tw=ctx.measureText(text).width+pad*2,th=18;
  let tx=Math.max(2,Math.min(cw-tw-2,x));
  let ty=y-th-2;
  if(ty<2)ty=Math.min(ch-th-2,Math.max(2,y+2));
  ctx.fillStyle=bg;
  ctx.fillRect(tx,ty,tw,th);
  ctx.fillStyle=fg;
  ctx.fillText(text,tx+pad,ty+13);
}
function drawOverlay(img,cv,snap,mode){
  if(!img||!cv)return;
  syncCanvas(img,cv);
  let ctx=cv.getContext('2d');
  if(!ctx)return;
  let dpr=window.devicePixelRatio||1;
  ctx.setTransform(dpr,0,0,dpr,0,0);
  ctx.clearRect(0,0,cv.width/dpr,cv.height/dpr);
  if(!img.clientWidth||!img.clientHeight||!snap||!snap.width||!snap.height)return;
  if(mode==='infer')return;
  let cw=img.clientWidth,ch=img.clientHeight;
  let sx=cw/snap.width,sy=ch/snap.height;
  let isAnn=mode==='annotated';
  let poly=Array.isArray(snap.roi_poly)?snap.roi_poly:[];
  if(poly.length>=3){
    if(mode==='roi'){
      ctx.save();
      ctx.fillStyle='rgba(0,0,0,0.52)';
      ctx.beginPath();
      ctx.rect(0,0,cw,ch);
      ctx.moveTo(poly[0][0]*sx,poly[0][1]*sy);
      for(let i=1;i<poly.length;i++)ctx.lineTo(poly[i][0]*sx,poly[i][1]*sy);
      ctx.closePath();
      ctx.fill('evenodd');
      ctx.restore();
    }
    if(mode==='roi'||ovPref.roi){
      ctx.save();
      ctx.strokeStyle=mode==='roi'?'#22d3ee':'rgba(34,211,238,0.88)';
      ctx.lineWidth=mode==='roi'?2:1.5;
      ctx.setLineDash(snap.roi_mode==='conservative'?[6,4]:[]);
      ctx.beginPath();
      ctx.moveTo(poly[0][0]*sx,poly[0][1]*sy);
      for(let i=1;i<poly.length;i++)ctx.lineTo(poly[i][0]*sx,poly[i][1]*sy);
      ctx.closePath();
      ctx.stroke();
      ctx.setLineDash([]);
      let rtxt='ROI'+(snap.roi_mode?' ('+snap.roi_mode+')':'');
      drawTag(ctx,rtxt,poly[0][0]*sx,poly[0][1]*sy,'rgba(8,47,73,0.85)','#7dd3fc',cw,ch);
      ctx.restore();
    }
  }
  let showRej=mode==='filter'||ovPref.reject;
  if(showRej){
    let drej=snap.det_rejects||[];
    for(let i=0;i<drej.length;i++){
      let r=drej[i];
      if(!r||!Array.isArray(r.bbox)||r.bbox.length!==4)continue;
      let x1=r.bbox[0]*sx,y1=r.bbox[1]*sy,x2=r.bbox[2]*sx,y2=r.bbox[3]*sy;
      ctx.save();
      ctx.strokeStyle='#fb923c';
      ctx.lineWidth=2;
      ctx.setLineDash([5,3]);
      ctx.strokeRect(x1,y1,x2-x1,y2-y1);
      ctx.setLineDash([]);
      let lb=(r.class_name?r.class_name+' ':'')+(r.reason||'reject');
      drawTag(ctx,lb,x1,y1,'rgba(124,45,18,0.9)','#ffedd5',cw,ch);
      ctx.restore();
    }
    if(!isAnn){
      let lrej=snap.limit_rejects||[];
      for(let i=0;i<lrej.length;i++){
        let r=lrej[i];
        if(!r||r.u===undefined||r.v===undefined)continue;
        let px=r.u*sx,py=r.v*sy,arm=8;
        ctx.save();
        ctx.strokeStyle='#ef4444';
        ctx.lineWidth=2.5;
        ctx.beginPath();
        ctx.moveTo(px-arm,py-arm);ctx.lineTo(px+arm,py+arm);
        ctx.moveTo(px-arm,py+arm);ctx.lineTo(px+arm,py-arm);
        ctx.stroke();
        drawTag(ctx,'LIMIT',px+8,py-2,'rgba(127,29,29,0.9)','#fecaca',cw,ch);
        ctx.restore();
      }
    }
  }
  let ts=snap.targets||[];
  let doneIds=Array.isArray(snap.done_ids)?snap.done_ids:[];
  for(let i=0;i<ts.length;i++){
    let t=ts[i];
    let hasBb=Array.isArray(t.bbox)&&t.bbox.length===4;
    let x1=hasBb?t.bbox[0]*sx:(t.u-14)*sx;
    let y1=hasBb?t.bbox[1]*sy:(t.v-14)*sy;
    let x2=hasBb?t.bbox[2]*sx:(t.u+14)*sx;
    let y2=hasBb?t.bbox[3]*sy:(t.v+14)*sy;
    let bw=Math.max(4,x2-x1),bh=Math.max(4,y2-y1);
    let isDone=doneIds.indexOf(t.id)>=0;
    let isChosen=snap.chosen_id!==null&&snap.chosen_id!==undefined&&t.id===snap.chosen_id;
    let isPending=t.auto_pick_allowed===false;
    let isSel=selectedTargetId!==null&&t.id===selectedTargetId;
    if(!isAnn&&!isDone&&!isChosen&&!isSel){
      ctx.save();
      if(isPending){
        ctx.strokeStyle='#94a3b8';ctx.lineWidth=2;ctx.setLineDash([5,4]);
        ctx.strokeRect(x1,y1,bw,bh);ctx.setLineDash([]);
        if(ovPref.box){
          drawTag(ctx,'#'+t.id+' 待确认 '+(t.auto_pick_reason||''),x1,y1,'rgba(30,41,59,0.88)','#cbd5e1',cw,ch);
        }
      }else if(ovPref.box){
        ctx.strokeStyle='#38bdf8';ctx.lineWidth=1.8;
        ctx.strokeRect(x1,y1,bw,bh);
        drawTag(ctx,'#'+t.id+' '+(t.label||t.class||''),x1,y1,'rgba(12,74,110,0.85)','#e0f2fe',cw,ch);
      }
      if(ovPref.coord){
        drawTag(ctx,'('+escNum(t.x_mm)+','+escNum(t.y_mm)+')mm',x1,y2+20,'rgba(15,23,42,0.82)','#93c5fd',cw,ch);
      }
      ctx.restore();
    }
    if(isDone){
      ctx.save();
      ctx.strokeStyle='#35c46b';ctx.lineWidth=3;ctx.setLineDash([6,4]);
      ctx.strokeRect(x1,y1,bw,bh);ctx.setLineDash([]);
      let sl=(isChosen&&snap.planned_slot!=null)?(' → '+slotLabel(snap,'')):'';
      drawTag(ctx,'已抓取 #'+t.id+sl,x1,y1,'rgba(20,83,45,0.92)','#bbf7d0',cw,ch);
      if(!isAnn&&ovPref.coord)drawTag(ctx,'('+escNum(t.x_mm)+','+escNum(t.y_mm)+')mm',x1,y2+20,'rgba(15,23,42,0.82)','#86efac',cw,ch);
      ctx.restore();
    }else if(isChosen){
      ctx.save();
      ctx.strokeStyle='#facc15';ctx.lineWidth=3.5;
      ctx.strokeRect(x1,y1,bw,bh);
      let sl=snap.planned_slot!=null?(' → '+slotLabel(snap,'')):'';
      drawTag(ctx,'★ #'+t.id+' '+(t.label||t.class||'')+sl,x1,y1,'rgba(113,63,18,0.94)','#fef08a',cw,ch);
      if(!isAnn&&ovPref.coord)drawTag(ctx,'('+escNum(t.x_mm)+','+escNum(t.y_mm)+')mm',x1,y2+20,'rgba(15,23,42,0.82)','#fde047',cw,ch);
      ctx.restore();
    }
    if(isSel){
      ctx.save();
      ctx.strokeStyle='#3b82f6';ctx.lineWidth=3.5;
      let pad=(isChosen||isDone)?3:0;
      ctx.strokeRect(x1-pad,y1-pad,bw+pad*2,bh+pad*2);
      ctx.restore();
    }
  }
}
function redrawAll(){
  let snap=activeSnap();
  drawOverlay($('flowImg'),$('flowOverlay'),snap,viewMode);
  if(modalOpen)drawOverlay($('flowModalImg'),$('flowModalOverlay'),snap,viewMode);
}
function renderSnapStrip(d){
  let list=(d&&d.scan_snapshots)||[];
  let latestId=(d&&d.latest_scan_id)||0;
  let el=$('snapStrip');
  if(!list.length){el.innerHTML='';return;}
  el.innerHTML=list.map(function(s){
    let cls='flow-snap-chip'+(s.id===activeSnapId?' on':'')+(s.id===latestId?' latest':'');
    let n=(s.targets||[]).length;
    return '<button type="button" class="'+cls+'" data-snap-id="'+s.id+'">#'+s.id+' ('+n+'件 · '+esc(s.time||'')+')</button>';
  }).join('');
}
function renderMeta(d){
  let snap=activeSnap();
  let txt='未扫描';
  if(snap){
    let sz=(snap.width&&snap.height)?(' · '+snap.width+'×'+snap.height):'';
    txt='快照 #'+snap.id+' · '+(snap.time||'')+sz;
  }
  $('snapMetaBadge').innerText=txt;
  $('modalMeta').innerText=txt;
  let empty=$('flowEmpty');
  let kind=viewKind(viewMode);
  let hasImg=snap&&((kind==='annotated'&&(snap.has_ann||snap.has_raw))||(kind==='raw'&&snap.has_raw)||(kind==='infer'&&snap.has_infer));
  if(!snap){empty.style.display='';empty.innerText='尚无扫描快照，请先点『扫描一次』';}
  else if(imgLoadErr||!hasImg){empty.style.display='';empty.innerText='当前快照没有'+({annotated:'标注图',raw:'原图',infer:'推理图'}[kind]||'图像');}
  else{empty.style.display='none';}
}
function renderTable(d){
  let snap=activeSnap();
  let latestId=(d&&d.latest_scan_id)||0;
  let isHist=!!(snap&&snap.id!==latestId);
  $('targetsSub').innerText=snap?(isHist?('快照 #'+snap.id+'（历史）'):('快照 #'+snap.id)):'';
  let ts=activeTableTargets();
  let doneIds=(snap&&Array.isArray(snap.done_ids))?snap.done_ids:[];
  let chosenId=snap?snap.chosen_id:null;
  let rows=ts.map(function(t){
    let cls=['flow-row'];
    let isDone=doneIds.indexOf(t.id)>=0;
    if(chosenId!==null&&chosenId!==undefined&&t.id===chosenId)cls.push('flow-row-chosen');
    if(isDone)cls.push('flow-row-done');
    if(selectedTargetId!==null&&t.id===selectedTargetId)cls.push('flow-row-sel');
    if(t.auto_pick_allowed===false)cls.push('flow-row-pending');
    return '<tr class="'+cls.join(' ')+'" data-tid="'+esc(t.id)+'">'+
      '<td>'+esc(t.id)+'</td><td>'+esc(t.label)+'</td><td>'+esc(t.class)+'</td>'+
      '<td>'+(Number(t.conf)||0).toFixed(2)+'</td>'+
      '<td>'+escNum(t.u)+','+escNum(t.v)+'</td>'+
      '<td>'+escNum(t.x_mm)+','+escNum(t.y_mm)+'</td></tr>';
  }).join('');
  $('targets').innerHTML='<tr><th>#</th><th>名称</th><th>类别</th><th>置信</th><th>像素</th><th>mm</th></tr>'+
    (rows||'<tr><td colspan=6 class="muted">(无, 先扫描)</td></tr>');
}
function renderSlots(d){
  let slots=(d&&d.slots)||{};
  let html='';
  for(let k=1;k<=6;k++){
    let v=slots[String(k)];
    if(v){
      html+='<div class="flow-slot has"><span class="flow-slot-idx">'+k+'号盒</span>'+
        '<span class="flow-slot-val" title="'+esc(v.label)+' ×'+esc(v.count)+'">'+esc(v.label)+' ×'+esc(v.count)+'</span></div>';
    }else{
      html+='<div class="flow-slot empty"><span class="flow-slot-idx">'+k+'号盒</span>'+
        '<span class="flow-slot-val">空</span></div>';
    }
  }
  $('slots').innerHTML=html;
}
function hasLogSelection(){
  let sel=window.getSelection&&window.getSelection();
  if(!sel||sel.isCollapsed||!sel.toString())return false;
  let box=$('log');
  if(!box)return false;
  return (sel.anchorNode&&box.contains(sel.anchorNode))||(sel.focusNode&&box.contains(sel.focusNode));
}
function visibleEvents(evs){
  if(!logClearedMarker)return evs;
  if(evs.length<logClearedMarker.len){logClearedMarker=null;return evs;}
  let idx=-1;
  for(let i=evs.length-1;i>=0;i--){
    if((evs[i].t+'|'+evs[i].msg)===logClearedMarker.tailKey){idx=i;break;}
  }
  if(idx>=0)return evs.slice(idx+1);
  return evs.slice(logClearedMarker.len);
}
function renderFlowLog(evs){
  let shown=visibleEvents(evs||[]);
  let tail=shown.length?shown[shown.length-1]:null;
  let key=shown.length+'|'+(tail?(tail.t+'|'+tail.msg):'')+'|'+(logClearedMarker?logClearedMarker.len:0);
  if(hasLogSelection()||key===lastLogKey)return;
  lastLogKey=key;
  $('log').innerHTML=shown.map(function(e){
    return '<div class="'+(e.level==='error'?'bad':e.level==='warn'?'warn':'ev')+'">['+Number(e.t||0).toFixed(1)+'] '+esc(e.msg)+'</div>';
  }).join('');
}
async function copyText(text,okMsg){
  let ok=false;
  if(navigator.clipboard&&window.isSecureContext){
    try{await navigator.clipboard.writeText(text);ok=true;}catch(e){}
  }
  if(!ok){
    try{
      let ta=document.createElement('textarea');
      ta.value=text;ta.setAttribute('readonly','');
      ta.style.position='fixed';ta.style.left='-9999px';
      document.body.appendChild(ta);ta.select();
      ok=document.execCommand('copy');
      document.body.removeChild(ta);
    }catch(e){ok=false;}
  }
  toast(ok?okMsg:'复制失败，请手动拖选复制',ok);
}
function copyFlowLog(){
  let shown=visibleEvents(lastEvents);
  if(!shown.length){toast('没有可复制的日志',false);return;}
  let txt=shown.map(function(e){return '['+Number(e.t||0).toFixed(1)+'] '+String(e.level||'info').toUpperCase()+' '+(e.msg||'');}).join('\\n');
  copyText(txt,'已复制流程日志');
}
function clearFlowLog(){
  if(!lastEvents.length){logClearedMarker=null;}
  else{
    let last=lastEvents[lastEvents.length-1];
    logClearedMarker={len:lastEvents.length,tailKey:last.t+'|'+last.msg};
  }
  lastLogKey='';
  renderFlowLog(lastEvents);
}
function setViewMode(m){
  viewMode=m;
  syncControls();
  let snap=activeSnap();
  updateImgEl($('flowImg'),snap,viewMode,false);
  if(modalOpen)updateImgEl($('flowModalImg'),snap,viewMode,true);
  renderMeta(flowState);
  redrawAll();
}
function openFlowModal(){
  modalOpen=true;
  let m=$('imgModal');m.classList.add('open');m.setAttribute('aria-hidden','false');
  syncControls();
  let snap=activeSnap();
  updateImgEl($('flowModalImg'),snap,viewMode,true);
  renderMeta(flowState);
  fmtInspect();
  setTimeout(redrawAll,30);
}
function closeFlowModal(){
  modalOpen=false;
  let m=$('imgModal');m.classList.remove('open');m.setAttribute('aria-hidden','true');
}
function hitTestCanvas(ev,img){
  let snap=activeSnap();
  if(!snap||!snap.width||!snap.height||!img.clientWidth||!img.clientHeight)return;
  let r=img.getBoundingClientRect();
  if(!r.width||!r.height)return;
  let u=(ev.clientX-r.left)/r.width*snap.width;
  let v=(ev.clientY-r.top)/r.height*snap.height;
  let ts=snap.targets||[],hit=null,bestArea=Infinity;
  for(let i=0;i<ts.length;i++){
    let t=ts[i];
    if(Array.isArray(t.bbox)&&t.bbox.length===4){
      let x1=t.bbox[0],y1=t.bbox[1],x2=t.bbox[2],y2=t.bbox[3];
      if(u>=x1&&u<=x2&&v>=y1&&v<=y2){
        let area=Math.max(1,(x2-x1)*(y2-y1));
        if(area<bestArea){bestArea=area;hit=t;}
      }
    }else if(t.u!==undefined&&t.v!==undefined&&Math.abs(u-t.u)<=12&&Math.abs(v-t.v)<=12){
      let area=576;
      if(area<bestArea){bestArea=area;hit=t;}
    }
  }
  if(hit){selectedTargetId=hit.id;selectedReject=null;}
  else{
    selectedTargetId=null;selectedReject=null;
    if(viewMode==='filter'||ovPref.reject){
      let drej=snap.det_rejects||[];
      for(let i=0;i<drej.length;i++){
        let q=drej[i];
        if(q&&Array.isArray(q.bbox)&&q.bbox.length===4&&u>=q.bbox[0]&&u<=q.bbox[2]&&v>=q.bbox[1]&&v<=q.bbox[3]){
          selectedReject=Object.assign({kind:'det'},q);break;
        }
      }
      if(!selectedReject&&viewMode!=='annotated'){
        let lrej=snap.limit_rejects||[];
        for(let i=0;i<lrej.length;i++){
          let q=lrej[i];
          if(q&&Math.abs(u-q.u)<=12&&Math.abs(v-q.v)<=12){
            selectedReject=Object.assign({kind:'limit'},q);break;
          }
        }
      }
    }
  }
  fmtInspect();
  if(flowState)renderTable(flowState);
  redrawAll();
}
function bindViewSeg(el){
  el.addEventListener('click',function(ev){
    let btn=ev.target.closest('button[data-view]');
    if(!btn)return;
    setViewMode(btn.getAttribute('data-view'));
  });
}
bindViewSeg($('flowViewSeg'));
bindViewSeg($('modalViewSeg'));
$('ovRoi').addEventListener('change',function(){ovPref.roi=this.checked;redrawAll();});
$('ovBox').addEventListener('change',function(){ovPref.box=this.checked;redrawAll();});
$('ovCoord').addEventListener('change',function(){ovPref.coord=this.checked;redrawAll();});
$('ovReject').addEventListener('change',function(){ovPref.reject=this.checked;redrawAll();});
$('snapStrip').addEventListener('click',function(ev){
  let chip=ev.target.closest('button[data-snap-id]');
  if(!chip||!flowState)return;
  let id=Number(chip.getAttribute('data-snap-id'));
  if(!id)return;
  activeSnapId=id;
  followLatest=(id===(flowState.latest_scan_id||0));
  selectedTargetId=null;selectedReject=null;
  syncControls();
  let snap=activeSnap();
  updateImgEl($('flowImg'),snap,viewMode,false);
  if(modalOpen)updateImgEl($('flowModalImg'),snap,viewMode,true);
  renderSnapStrip(flowState);renderMeta(flowState);renderTable(flowState);fmtInspect();redrawAll();
});
$('targets').addEventListener('click',function(ev){
  let tr=ev.target.closest('tr[data-tid]');
  if(!tr)return;
  let raw=tr.getAttribute('data-tid');
  let num=Number(raw);
  selectedTargetId=isNaN(num)?raw:num;
  selectedReject=null;
  fmtInspect();
  if(flowState)renderTable(flowState);
  redrawAll();
});
$('flowOverlay').addEventListener('click',function(ev){hitTestCanvas(ev,$('flowImg'));});
$('flowModalOverlay').addEventListener('click',function(ev){hitTestCanvas(ev,$('flowModalImg'));});
$('flowOverlay').addEventListener('dblclick',openFlowModal);
$('flowImg').addEventListener('load',function(){imgLoadErr=false;renderMeta(flowState);redrawAll();});
$('flowImg').addEventListener('error',function(){imgLoadErr=true;renderMeta(flowState);redrawAll();});
$('flowModalImg').addEventListener('load',redrawAll);
$('imgModal').addEventListener('click',function(ev){if(ev.target===this)closeFlowModal();});
document.addEventListener('keydown',function(ev){if(ev.key==='Escape'&&modalOpen)closeFlowModal();});
window.addEventListener('resize',redrawAll);

async function step(a){
  let d;
  if(a==='scan'){d=await post('/api/flow/scan');toast('扫描: '+((d.targets||[]).length)+' 件',d.ok)}
  else if(a==='plan'){d=await post('/api/flow/plan');toast(d.ok?('选中 '+(d.chosen||{}).label):'无可抓目标',d.ok)}
  else if(a==='exec'){d=await post('/api/flow/exec');toast(d.ok?'执行成功':('执行失败: '+(d.message||d.error||'')),d.ok)}
  else if(a==='shake'){d=await post('/api/flow/shake');toast('抖料',d.ok)}
  else if(a==='reset'){
    d=await post('/api/flow/reset');
    activeSnapId=0;followLatest=true;selectedTargetId=null;selectedReject=null;
    lastImgKey='';lastModalImgKey='';logClearedMarker=null;lastLogKey='';viewMode='annotated';
    toast('已重置',d.ok);
  }
  refresh();
}
async function refresh(){
  let d=await J('/api/flow/state');
  flowState=d;
  let latestId=d.latest_scan_id||0;
  if(!latestId){activeSnapId=0;followLatest=true;}
  else if(followLatest||!findSnap(d,activeSnapId)){activeSnapId=latestId;followLatest=true;}
  $('connbadge').innerText=d.connected?'下位机已连接':'下位机未连接 (执行时自动 Mock)';
  $('connbadge').className='badge '+(d.connected?'ok':'');
  syncControls();
  let snap=activeSnap();
  updateImgEl($('flowImg'),snap,viewMode,false);
  if(modalOpen)updateImgEl($('flowModalImg'),snap,viewMode,true);
  renderMeta(d);
  renderSnapStrip(d);
  renderTable(d);
  renderSlots(d);
  $('warn').innerHTML=(d.warnings||[]).map(function(w){return esc(w);}).join('<br>');
  let last=d.last_result?JSON.stringify(d.last_result,null,1):'(无)';
  let stat=(snap&&snap.scan_stat)?snap.scan_stat:d.scan_stat;
  $('chosen').innerText='上次结果: '+last+'\\n\\n'+(stat?('扫描统计: '+JSON.stringify(stat)):'');
  lastEvents=d.events||[];
  renderFlowLog(lastEvents);
  fmtInspect();
  redrawAll();
}
poll(refresh,900);
"""

# ------------------------------------------------------------------ 完整调试
_RUN_SCREEN_TITLE = "分拣大屏（与装置屏一致）"

_RUN_BODY = """
<div class="row" style="align-items:center">
  <span id="state" class="stat idle">待机</span>
  <span id="timer" class="mono" style="font-size:22px">0.0s</span>
  <span id="done" class="mono" style="font-size:22px">0 件</span>
  <span id="runbadge" class="badge">--</span>
  <span style="flex:1"></span>
  <button class="btn primary" id="bstart" onclick="start()">开始完整流程</button>
  <button class="btn warn" id="bstop" onclick="stop()">暂停 / 停止</button>
  <button class="btn info" id="brestart" onclick="restartRun()" title="清空缓存、槽位计数、分拣表、告警与大屏状态并立即开始新一轮分拣（无需重启 ./is.sh web --arm）">刷新重新开始</button>
  <button class="btn danger" id="bestop" onclick="estop()">急停</button>
  <button class="btn ghost" id="bcheck" onclick="precheck()">刷新自检</button>
</div>
<div class="row"><span id="hint" class="muted">启动方式: ./is.sh web --arm（自动连接下位机与相机；本页即正式比赛执行界面）</span></div>
<div class="grid2" style="margin-top:6px">
  <div class="card"><h3>相机画面 (实时识别叠加)</h3>
    <img id="cam" src="/stream" style="width:100%;border-radius:6px;border:1px solid #2a3444"></div>
  <div class="card"><h3>""" + _RUN_SCREEN_TITLE + """</h3>
    <div class="screen-box">
      <div class="screen-hdr">
        <span>智能分拣</span>
        <span class="scr-meta"><span id="scrTotal">总计 0 件</span><span id="scrState" class="scr-state">待机</span></span>
      </div>
      <div id="scrGrid" class="screen-grid"></div>
    </div></div>
  <div class="card"><h3>自检 <span id="checksum"></span></h3><table id="check"></table></div>
  <div class="card"><h3>本轮分拣</h3><table id="items"></table>
    <div id="slots" class="mono" style="margin-top:8px"></div><div id="warn" class="warn" style="margin-top:6px"></div></div>
</div>
<div class="card" style="margin-top:12px"><h3>当前目标 (调试)</h3><table id="targets"></table></div>
<div class="card" style="margin-top:12px"><div class="card-hdr"><h3>流程 / 错误</h3>
  <div class="log-tools">
    <button class="btn sm ghost" id="btnCopyAll" onclick="copyAllLogs()">复制全部日志</button>
    <button class="btn sm ghost" id="btnCopyErr" onclick="copyErrLogs()">仅复制错误 / 告警</button>
    <button class="btn sm ghost" id="btnPauseLog" onclick="togglePauseLog()">暂停日志刷新</button>
  </div></div>
  <div class="log mono" id="log" style="height:260px"></div></div>
"""

_RUN_JS = """
async function start(){let d=await post('/api/run/start');toast(d.ok?'已开始完整流程':'无法开始: '+(d.error||''),d.ok);refresh()}
async function stop(){let d=await post('/api/run/stop');toast(d.ok?'已请求停止':'停止失败',d.ok);refresh()}
async function restartRun(){
  if(!confirm('确认 6 个储物盒已清空、托盘已放好新一轮货物？将清零计数并立即开始分拣。'))return;
  let b=$('brestart');b.disabled=true;
  try{
    let d=await post('/api/run/restart');
    if(d.ok){logPaused=false;lastLogKey='';syncPauseBtn();toast('已清空缓存并立即开始新一轮分拣',true);}
    else{toast(d.error||'重新开始失败',false);}
  }finally{b.disabled=false;refresh();}
}
async function estop(){let d=await post('/api/run/estop');toast(d.ok?'已发送急停':'急停失败: '+(d.error||''),d.ok===true)}
async function precheck(){let d=await post('/api/run/precheck');toast(d.ok?(d.precheck_summary||'自检完成'):('自检失败: '+(d.error||'')),d.ok);refresh()}
const SN={standby:'待机',running:'运行中',finished:'已完成',error:'异常'};
let autoChecked=false,lastEvents=[],logPaused=false,lastLogKey='';
function hasLogSelection(){
  let sel=window.getSelection&&window.getSelection();
  if(!sel||sel.isCollapsed||!sel.toString())return false;
  let box=$('log');
  if(!box)return false;
  let a=sel.anchorNode,f=sel.focusNode;
  return (a&&box.contains(a))||(f&&box.contains(f));
}
function formatEvents(list){
  return (list||[]).map(e=>'['+Number(e.t||0).toFixed(1)+'] '+String(e.level||'info').toUpperCase()+' '+(e.msg||'')).join('\\n');
}
async function copyText(text,okMsg){
  let ok=false;
  if(navigator.clipboard&&window.isSecureContext){
    try{await navigator.clipboard.writeText(text);ok=true;}catch(e){}
  }
  if(!ok){
    try{
      let ta=document.createElement('textarea');
      ta.value=text;
      ta.setAttribute('readonly','');
      ta.style.position='fixed';
      ta.style.left='-9999px';
      document.body.appendChild(ta);
      ta.select();
      ok=document.execCommand('copy');
      document.body.removeChild(ta);
    }catch(e){ok=false;}
  }
  if(ok){toast(okMsg,true);}
  else{toast('复制失败，请先点「暂停日志刷新」再手动拖选复制',false);}
}
function copyAllLogs(){
  if(!lastEvents.length){toast('没有可复制的日志',false);return;}
  copyText(formatEvents(lastEvents),'已复制全部日志');
}
function copyErrLogs(){
  let errs=lastEvents.filter(e=>e.level=='error'||e.level=='warn');
  if(!errs.length){toast('没有可复制的错误 / 告警',false);return;}
  copyText(formatEvents(errs),'已复制错误 / 告警日志');
}
function syncPauseBtn(){
  let b=$('btnPauseLog');
  if(!b)return;
  b.innerText=logPaused?'恢复日志刷新':'暂停日志刷新';
  b.classList.toggle('active',logPaused);
}
function togglePauseLog(){
  logPaused=!logPaused;
  syncPauseBtn();
  if(!logPaused){lastLogKey='';refresh();}
}
async function refresh(){
  let d=await J('/api/run/state');
  let st=d.state||(d.running?'running':'standby');
  $('state').innerText=SN[st]||st;
  $('state').className='stat '+(st=='running'?'ok':st=='error'?'bad':'idle');
  $('timer').innerText=Number(d.elapsed_s||0).toFixed(1)+'s';
  $('done').innerText=(d.total_done||0)+' 件';
  if(d.connected){
    $('runbadge').innerText=d.mock?'下位机: Mock 已连接':'下位机: 已连接';
    $('runbadge').className='badge ok';
  }else if(d.allow_mock===false){
    $('runbadge').innerText='下位机: 未连接';
    $('runbadge').className='badge bad';
  }else{
    $('runbadge').innerText='下位机: 未连接 (执行时自动 Mock)';
    $('runbadge').className='badge';
  }
  $('hint').innerText=d.hint||'启动方式: ./is.sh web --arm（自动连接下位机与相机；本页即正式比赛执行界面）';
  $('bstart').disabled=!!d.running;
  $('bstop').disabled=!d.running;
  $('checksum').innerHTML=d.precheck_summary?('<span class="'+(d.precheck_ok?'ok':'bad')+'">'+esc(d.precheck_summary)+'</span>'):'';
  let pc=d.precheck||[];
  $('check').innerHTML=pc.map(i=>'<tr><td class="'+(i.level=='ok'?'ok':i.level=='warn'?'warn':'bad')+'">'+
    (i.level=='ok'?'✔':i.level=='warn'?'!':'✘')+' '+esc(i.name)+'</td><td>'+esc(i.detail)+'</td></tr>').join('')||
    '<tr><td colspan=2 class="muted">(未自检, 点「刷新自检」或在开始完整流程时自动检查)</td></tr>';
  let its=(d.items||[]).slice(-14).reverse();
  $('items').innerHTML='<tr><th>#</th><th>货物</th><th>置信</th><th>盒</th><th>结果</th><th>用时</th></tr>'+
    (its.map(i=>'<tr><td>'+esc(i.seq===null||i.seq===undefined?'':i.seq)+'</td><td>'+esc(i.label)+'</td><td>'+
      (i.conf||0).toFixed(2)+'</td><td>'+esc(i.slot)+'</td><td class="'+(i.result=='ok'?'ok':'bad')+'">'+
      esc(i.result)+'</td><td>'+Number(i.elapsed_s||0).toFixed(1)+'s</td></tr>').join('')||
      '<tr><td colspan=6 class="muted">(无)</td></tr>');
  $('slots').innerHTML=Object.entries(d.slots||{}).map(([k,v])=>esc(k)+'号盒: '+esc(v.label)+' ×'+v.count).join('<br>');
  $('warn').innerHTML=(d.warnings||[]).map(w=>esc(w)).join('<br>');
  let ts=d.targets||[];
  $('targets').innerHTML='<tr><th>#</th><th>名称</th><th>置信</th><th>mm</th></tr>'+
    (ts.map(t=>'<tr><td>'+esc(t.id)+'</td><td>'+esc(t.label)+'</td><td>'+(t.conf||0).toFixed(2)+'</td><td>'+
      esc(t.x_mm)+','+esc(t.y_mm)+'</td></tr>').join('')||'<tr><td colspan=4 class="muted">(无)</td></tr>');
  let evs=d.events||[];
  lastEvents=evs;
  let lastEv=evs.length?evs[evs.length-1]:null;
  let logKey=evs.length+'|'+(lastEv?(lastEv.t+'|'+lastEv.msg):'');
  if(!logPaused&&!hasLogSelection()&&logKey!==lastLogKey){
    lastLogKey=logKey;
    $('log').innerHTML=evs.slice(-60).reverse().map(e=>'<div class="'+
      (e.level=='error'?'bad':e.level=='warn'?'warn':'ev')+'">['+Number(e.t||0).toFixed(1)+'] '+esc(e.msg)+'</div>').join('');
  }
  ISScreenGrid.render(d);
  if(!autoChecked&&!pc.length&&!d.running){autoChecked=true;post('/api/run/precheck').then(()=>refresh());}
}
poll(refresh,900);
"""


# ------------------------------------------------------------------ 设置（精简：已转换 .bin 模型切换）
_SETTINGS_BODY = """
<div class="card">
  <div class="row" style="justify-content:space-between;align-items:center">
    <h3 style="margin:0">板上已转换 YOLO 模型</h3>
    <button class="btn sm ghost" onclick="loadModels()">刷新</button>
  </div>
  <p id="msum" class="muted" style="margin:8px 0">加载中...</p>
  <div id="lockwarn" class="badge bad" style="display:none;margin:8px 0;padding:8px 10px">比赛进行中，不能切换模型</div>
  <div id="txwarn" class="badge bad" style="display:none;margin:8px 0;padding:8px 10px">检测到未完成模型事务，请先恢复对应备份</div>
  <div id="restartbox" class="card" style="display:none;margin:8px 0;border:1px solid #2f6fdf;background:#162235"></div>
  <p class="muted" style="font-size:12px;margin:6px 0">本页仅保留查看并切换已转换 .bin 模型；转换、导入、审批、验证与上线请用 <code>python3 tools/model_cli.py</code>（见 <code>tools/AI_MODEL_WORKFLOW.md</code>）。切换后需同时重启比赛程序（<code>./is.sh restart</code> 或执行页「一键重启」）与调试台（<code>./is.sh web</code>，无热重载）。</p>
</div>

<div class="card" style="margin-top:12px">
  <h3>现役模型</h3>
  <div id="activebox" class="muted">--</div>
</div>

<div class="card" style="margin-top:12px">
  <h3>可切换备份 <span class="sub">vision/models/old/&lt;备份ID&gt;/</span></h3>
  <table id="backuptbl"></table>
</div>

<div class="card" style="margin-top:12px">
  <h3>未上线候选（只读） <span class="sub">tools/build/candidates/</span></h3>
  <table id="candtbl"></table>
</div>

<details class="card" style="margin-top:12px">
  <summary style="cursor:pointer;font-weight:600">旧式散文件（只读） <span class="sub" id="legacycnt"></span></summary>
  <table id="legacytbl" style="margin-top:8px"></table>
</details>
"""

_SETTINGS_JS = """
let LOCKED=false;
function fmtSize(n){if(n==null)return '—';n=+n||0;if(n>=1048576)return (n/1048576).toFixed(1)+' MB';if(n>=1024)return (n/1024).toFixed(0)+' KB';return n+' B'}
async function loadModels(){
  let d=await J('/api/settings/models');
  if(!d.ok){toast('读取模型列表失败: '+(d.error||''),false);return}
  LOCKED=!!d.competition_lock;
  $('lockwarn').style.display=LOCKED?'':'none';
  let a=d.active||{};
  $('txwarn').style.display=a.pending_transaction?'':'none';
  let s=d.summary||{};
  $('msum').innerText='板上已转换 .bin 模型共 '+(s.total||0)+' 个（现役 '+(s.active||0)+' + 可切换备份 '+(s.backups||0)+' + 未上线候选 '+(s.candidates||0)+'）；与现役 sha 相同的备份只计一次。';
  $('activebox').innerHTML='<table><tr><th>模型 ID</th><th>sha8</th><th>上线时间</th><th>类别数</th><th>实际加载文件</th><th>来源备份</th></tr>'+
    '<tr><td class="mono">'+esc(a.id||'—')+'</td><td class="mono">'+esc(a.sha8||'—')+'</td><td>'+esc(a.promoted_at||'—')+'</td>'+
    '<td>'+esc(a.class_count!=null?a.class_count:'—')+'</td><td class="mono">'+esc(a.loaded_path||'—')+'</td><td class="mono">'+esc(a.backup_id||'—')+'</td></tr></table>';
  let bs=d.backups||[];
  $('backuptbl').innerHTML='<tr><th>备份 ID</th><th>创建时间</th><th>模型 ID</th><th>类别数</th><th>model.bin 大小</th><th>sha8</th><th>状态</th><th>操作</th></tr>'+
    (bs.map(b=>{
      let disabled=LOCKED||!b.switchable;
      let st=b.same_as_active?'<span class="badge">与现役相同</span>':(b.switchable?'<span class="badge ok">可切换</span>':'<span class="muted">'+esc(b.note||'无 .bin，不可切换')+'</span>');
      let btn=b.switchable?'<button class="btn sm primary" '+(disabled?'disabled':'')+' onclick="doSwitch('+JSON.stringify(b.id).replace(/"/g,'&quot;')+','+JSON.stringify(b.model_id||'—').replace(/"/g,'&quot;')+','+JSON.stringify(b.class_count!=null?b.class_count:'—').replace(/"/g,'&quot;')+')">切换到此模型</button>':'<span class="muted">—</span>';
      let cls=b.switchable?'':' class="dim"';
      return '<tr'+cls+'><td class="mono">'+esc(b.id)+'</td><td>'+esc(b.created_at||'—')+'</td><td class="mono">'+esc(b.model_id||'—')+'</td>'+
        '<td>'+esc(b.class_count!=null?b.class_count:'—')+'</td><td>'+fmtSize(b.size)+'</td><td class="mono">'+esc(b.sha8||'—')+'</td><td>'+st+'</td><td>'+btn+'</td></tr>';
    }).join('')||'<tr><td colspan=8 class="muted">(无备份)</td></tr>');
  let cs=d.candidates||[];
  $('candtbl').innerHTML='<tr><th>候选 ID</th><th>阶段</th><th>类别数</th><th>创建时间</th><th>说明</th></tr>'+
    (cs.map(c=>'<tr><td class="mono">'+esc(c.id)+'</td><td>'+esc(c.stage||'—')+'</td><td>'+esc(c.class_count!=null?c.class_count:'—')+'</td><td>'+esc(c.created_at||'—')+'</td><td class="mono muted">'+esc(c.hint||('上线请用 python3 tools/model_cli.py promote '+c.id))+'</td></tr>').join('')||'<tr><td colspan=5 class="muted">(无候选)</td></tr>');
  let ls=d.legacy_files||[];
  $('legacycnt').innerText='（'+ls.length+' 个文件）';
  $('legacytbl').innerHTML='<tr><th>文件名</th><th>大小</th><th>修改时间</th></tr>'+
    (ls.map(f=>'<tr><td class="mono">'+esc(f.name)+'</td><td>'+fmtSize(f.size)+'</td><td>'+esc(f.mtime||'—')+'</td></tr>').join('')||'<tr><td colspan=3 class="muted">(无)</td></tr>');
}
async function doSwitch(bid,mid,cnt){
  if(LOCKED){toast('比赛进行中，不能切换模型',false);return}
  if(!confirm('将用备份 '+bid+'（模型 '+mid+'，'+cnt+' 类）替换现役模型；当前模型会先自动备份。切换后需重启比赛程序和调试台才生效。'))return;
  let d=await post('/api/settings/switch',{backup_id:bid,confirm:true});
  if(!d.ok){toast('切换失败: '+(d.error||''),false);return}
  let box=$('restartbox');
  box.style.display='';
  box.innerHTML='<strong>已切换到备份 '+esc(d.switched_to)+'</strong>（原现役已备份为 <code>'+esc(d.new_backup_id)+'</code>）。<br>'+esc(d.restart_hint||'');
  toast('切换完成，请重启比赛程序和调试台',true);
  loadModels();
}
loadModels();
"""

_PAGES = {
    "/comm": ("通讯调试 · 智能分拣", "通讯调试", _COMM_BODY, _COMM_JS),
    "/flow": ("流程调试 · 智能分拣", "流程调试", _FLOW_BODY, _FLOW_JS),
    "/run": ("完整过程调试 · 智能分拣", "完整调试", _RUN_BODY, _RUN_JS),
    "/settings": ("设置 · 智能分拣", "设置", _SETTINGS_BODY, _SETTINGS_JS),
}


def page(path):
    item = _PAGES.get(path)
    if not item:
        return None
    title, active, body, script = item
    return _doc(title, active, body, script)
