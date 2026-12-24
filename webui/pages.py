# -*- coding: utf-8 -*-
"""调试台三节页面 (流程调试 / 通讯调试 / 完整过程调试) 的 HTML。

由 tools/vision_tool.py 的网页服务在 /flow /comm /run 三个路由直接返回，
共用 /static/app.css 与 /static/common.js，顶部导航与视觉页一致。
纯字符串拼接 (脚本里的花括号不做 Python 格式化)。
"""
from __future__ import annotations

LINKS = [("视觉调试", "/"), ("流程调试", "/flow"), ("通讯调试", "/comm"), ("完整调试", "/run"), ("设置", "/settings")]
OFFICIAL_BADGE_ONLY_RUN = True
SYNC_PHYSICAL_SCREEN_GRID = False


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
<div class="card" style="margin-top:12px"><h3>收发日志 <span class="sub" id="logsub"></span></h3>
  <div class="log" id="log"></div></div>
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
  renderLog(d.logs||[]);
}
function renderLog(logs){
  let h=logs.map(l=>'<div class="'+l.kind+'">'+(l.kind=='tx'?'TX ':l.kind=='rx'?'RX ':'· ')+esc(l.text)+'</div>').join('');
  let el=$('log'); let atBottom=(el.scrollHeight-el.scrollTop-el.clientHeight)<40;
  el.innerHTML=h; $('logsub').innerText=logs.length+' 条';
  if(atBottom)el.scrollTop=el.scrollHeight;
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
<div class="row">
  <button class="btn primary" onclick="step('scan')">扫描一次</button>
  <button class="btn" onclick="step('plan')">规划一次</button>
  <button class="btn" onclick="step('exec')">执行一件</button>
  <button class="btn warn" onclick="step('shake')">抖料</button>
  <button class="btn ghost" onclick="step('reset')">重置</button>
  <span id="connbadge" class="badge">--</span>
</div>
<div class="grid2" style="margin-top:12px">
  <div class="card"><h3>识别结果</h3><table id="targets"></table></div>
  <div class="card"><h3>料盒 / 规划</h3>
    <div id="slots" class="mono"></div>
    <div id="warn" class="warn" style="margin-top:6px"></div>
    <h3 style="margin-top:12px">选中 / 上次结果</h3><pre id="chosen" class="mono muted"></pre></div>
</div>
<div class="card" style="margin-top:12px"><h3>流程事件</h3><div class="log" id="log"></div></div>
"""

_FLOW_JS = """
async function step(a){
  let d;
  if(a=='scan'){d=await post('/api/flow/scan');toast('扫描: '+((d.targets||[]).length)+' 件',d.ok)}
  else if(a=='plan'){d=await post('/api/flow/plan');toast(d.ok?('选中 '+(d.chosen||{}).label):'无可抓目标',d.ok)}
  else if(a=='exec'){d=await post('/api/flow/exec');toast(d.ok?'执行成功':('执行失败: '+(d.message||d.error||'')),d.ok)}
  else if(a=='shake'){d=await post('/api/flow/shake');toast('抖料',d.ok)}
  else if(a=='reset'){d=await post('/api/flow/reset');toast('已重置',d.ok)}
  refresh();
}
async function refresh(){
  let d=await J('/api/flow/state');
  $('connbadge').innerText=d.connected?'下位机已连接':'下位机未连接 (执行时自动 Mock)';
  $('connbadge').className='badge '+(d.connected?'ok':'');
  let ts=d.targets||[];
  $('targets').innerHTML='<tr><th>#</th><th>名称</th><th>类别</th><th>置信</th><th>像素</th><th>mm</th></tr>'+
    ts.map(t=>'<tr><td>'+esc(t.id)+'</td><td>'+esc(t.label)+'</td><td>'+esc(t.class)+'</td><td>'+(t.conf||0).toFixed(2)+'</td><td>'+esc(t.u)+','+esc(t.v)+'</td><td>'+esc(t.x_mm)+','+esc(t.y_mm)+'</td></tr>').join('')||'<tr><td colspan=6 class="muted">(无, 先扫描)</td></tr>';
  $('slots').innerHTML=Object.entries(d.slots||{}).map(([k,v])=>k+' 号盒: '+esc(v.label)+' ×'+v.count).join('<br>')||'(空)';
  $('warn').innerHTML=(d.warnings||[]).map(w=>esc(w)).join('<br>');
  let last=d.last_result?JSON.stringify(d.last_result,null,1):'(无)';
  $('chosen').innerText='上次结果: '+last+'\\n\\n'+((d.scan_stat)?('扫描统计: '+JSON.stringify(d.scan_stat)):'');
  $('log').innerHTML=(d.events||[]).map(e=>'<div class="ev">['+e.t.toFixed(1)+'] '+esc(e.msg)+'</div>').join('');
}
poll(refresh,900);
"""


# ------------------------------------------------------------------ 完整调试
_RUN_SCREEN_TITLE = "分拣大屏（与装置屏一致）" if SYNC_PHYSICAL_SCREEN_GRID else "分拣大屏（本页渲染）"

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
let autoChecked=false,lastScrSig='',lastEvents=[],logPaused=false,lastLogKey='';
function imgErr(el){el.style.display='none';if(el.nextElementSibling)el.nextElementSibling.style.display='inline';}
function renderScreen(d){
  let st=d.state||(d.running?'running':'standby');
  $('scrTotal').innerText='总计 '+(d.total_done||0)+' 件';
  $('scrState').innerText=SN[st]||st;
  let slots=d.slots||{};
  let imgs=d.slot_images||{};
  let runId=d.run_id==null?0:d.run_id;
  let activeSlot=0;
  let items=d.items||[];
  for(let i=items.length-1;i>=0;i--){
    if(items[i]&&items[i].result=='ok'){
      let sl=Number(items[i].slot);
      if(sl>=1&&sl<=6){activeSlot=sl;break;}
    }
  }
  let sig=JSON.stringify([runId,slots,imgs,activeSlot]);
  if(sig===lastScrSig)return;
  lastScrSig=sig;
  let seqRow='<div class="scr-cell row-hdr">序号</div>';
  let nameRow='<div class="scr-cell row-hdr">名称</div>';
  let imgRow='<div class="scr-cell row-hdr">图片</div>';
  let qtyRow='<div class="scr-cell row-hdr">数量</div>';
  for(let s=1;s<=6;s++){
    let k=String(s);
    let info=slots[k];
    let ac=(s===activeSlot)?' active-col':'';
    seqRow+='<div class="scr-cell c-seq'+ac+'">'+(info?s:'-')+'</div>';
    nameRow+='<div class="scr-cell c-name'+(info?'':' empty')+ac+'">'+esc(info&&info.label?info.label:'空')+'</div>';
    let ver=imgs[k];
    if(ver!==undefined&&ver!==null){
      let url='/api/run/slot_image?slot='+s+'&v='+encodeURIComponent(runId+'-'+ver);
      imgRow+='<div class="scr-cell c-img'+ac+'"><img src="'+url+'" alt="" onerror="imgErr(this)"><span class="no-img" style="display:none">无图</span></div>';
    }else{
      imgRow+='<div class="scr-cell c-img'+ac+'"><span class="no-img">无图</span></div>';
    }
    let cnt=info?Number(info.count||0):0;
    qtyRow+='<div class="scr-cell c-qty'+(cnt>0?' has':'')+ac+'">'+cnt+'</div>';
  }
  $('scrGrid').innerHTML=seqRow+nameRow+imgRow+qtyRow;
}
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
  renderScreen(d);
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
