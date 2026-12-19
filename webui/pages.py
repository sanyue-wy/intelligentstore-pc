# -*- coding: utf-8 -*-
"""调试台三节页面 (流程调试 / 通讯调试 / 完整过程调试) 的 HTML。

由 tools/vision_tool.py 的网页服务在 /flow /comm /run 三个路由直接返回，
共用 /static/app.css 与 /static/common.js，顶部导航与视觉页一致。
纯字符串拼接 (脚本里的花括号不做 Python 格式化)。
"""
from __future__ import annotations

LINKS = [("视觉调试", "/"), ("流程调试", "/flow"), ("通讯调试", "/comm"), ("完整调试", "/run"), ("设置", "/settings")]


def nav(active):
    s = '<div class="topnav"><span class="brand">智能分拣调试台</span>'
    for name, href in LINKS:
        cls = ' class="on"' if href == active else ''
        s += '<a href="%s"%s>%s</a>' % (href, cls, name)
    s += '<span class="spacer"></span><span class="badge dbg">调试模式 · 非比赛</span>'
    s += '<a href="/screen.png" target="_blank" style="margin-left:8px">大屏预览</a></div>'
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
_RUN_BODY = """
<div class="row" style="align-items:center">
  <span id="state" class="stat idle">待机</span>
  <span id="timer" class="mono" style="font-size:22px">0.0s</span>
  <span id="done" class="mono" style="font-size:22px">0 件</span>
  <span id="runbadge" class="badge">--</span>
  <span style="flex:1"></span>
  <button class="btn primary" id="bstart" onclick="start()">开始完整流程</button>
  <button class="btn warn" id="bstop" onclick="stop()">暂停 / 停止</button>
  <button class="btn danger" onclick="estop()">急停</button>
  <button class="btn ghost" id="bcheck" onclick="precheck()">刷新自检</button>
</div>
<div class="row"><span id="hint" class="muted">默认用 MockSTM32 + 合成相机离线联调; 接真机前先在通讯调试页连接。</span></div>
<div class="grid2" style="margin-top:6px">
  <div class="card"><h3>相机画面 (实时识别叠加)</h3>
    <img id="cam" src="/stream" style="width:100%;border-radius:6px;border:1px solid #2a3444"></div>
  <div class="card"><h3>大屏预览 (与装置屏一致)</h3>
    <img id="scr" src="/screen.png" style="width:100%;border-radius:6px;border:1px solid #2a3444"></div>
  <div class="card"><h3>自检 <span id="checksum"></span></h3><table id="check"></table></div>
  <div class="card"><h3>本轮分拣</h3><table id="items"></table>
    <div id="slots" class="mono" style="margin-top:8px"></div><div id="warn" class="warn" style="margin-top:6px"></div></div>
</div>
<div class="card" style="margin-top:12px"><h3>当前目标 (调试)</h3><table id="targets"></table></div>
<div class="card" style="margin-top:12px"><h3>流程 / 错误</h3><div class="log mono" id="log" style="height:260px"></div></div>
"""

_RUN_JS = """
async function start(){let d=await post('/api/run/start');toast(d.ok?'已开始完整流程':'无法开始: '+(d.error||''),d.ok);refresh()}
async function stop(){let d=await post('/api/run/stop');toast(d.ok?'已请求停止':'停止失败',d.ok);refresh()}
async function estop(){let d=await post('/api/run/estop');toast(d.ok?'已发送急停':'急停失败: '+(d.error||''),d.ok===true)}
async function precheck(){let d=await post('/api/run/precheck');toast(d.ok?(d.precheck_summary||'自检完成'):('自检失败: '+(d.error||'')),d.ok);refresh()}
const SN={standby:'待机',running:'运行中',finished:'已完成',error:'异常'};
let lastScan=-1;
let autoChecked=false;
async function refresh(){
  let d=await J('/api/run/state');
  let st=d.state||(d.running?'running':'standby');
  $('state').innerText=SN[st]||st;
  $('state').className='stat '+(st=='running'?'ok':st=='error'?'bad':'idle');
  $('timer').innerText=Number(d.elapsed_s||0).toFixed(1)+'s';
  $('done').innerText=(d.total_done||0)+' 件';
  $('runbadge').innerText=d.connected?(d.mock?'下位机: Mock 已连接':'下位机: 已连接'):'下位机: 未连接 (执行时自动 Mock)';
  $('runbadge').className='badge '+(d.connected?'ok':'');
  $('hint').innerText=d.hint||'默认用 MockSTM32 + 合成相机离线联调; 接真机前先在通讯调试页连接。';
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
  $('log').innerHTML=(d.events||[]).slice(-60).reverse().map(e=>'<div class="'+
    (e.level=='error'?'bad':e.level=='warn'?'warn':'ev')+'">['+Number(e.t||0).toFixed(1)+'] '+esc(e.msg)+'</div>').join('');
  if(d.scan_n!==lastScan){lastScan=d.scan_n;$('scr').src='/screen.png?'+Date.now();}
  if(!autoChecked&&!pc.length&&!d.running){autoChecked=true;post('/api/run/precheck').then(()=>refresh());}
}
poll(refresh,900);
"""


# ------------------------------------------------------------------ 设置 / 模型导入
from .model_wizard import BODY as _WIZARD_BODY, JS as _WIZARD_JS

_SETTINGS_BODY = """
<div class="card"><h3>远程编译机 <span class="sub">卡片 A · tools/convert_config.json</span></h3>
  <div id="envwarn" class="badge bad" style="display:none;margin-bottom:8px"></div>
  <div class="grid2">
    <div>
      <div class="row"><label>编译机</label><input data-settings-write id="remote" placeholder="用户名@IP" style="width:220px"></div>
      <div class="row"><label>类型</label><select data-settings-write id="remote_type">
        <option value="windows">windows (Windows OpenSSH + WSL)</option>
        <option value="linux">linux (Linux / WSL 内 sshd)</option></select></div>
      <div class="row"><label>WSL 发行版</label><input data-settings-write id="wsl_distro" placeholder="Ubuntu-22.04" style="width:180px"></div>
      <div class="row"><label>SSH 端口</label><input data-settings-write id="ssh_port" value="22" style="width:90px"></div>
      <div class="row"><label>远程目录</label><input data-settings-write id="remote_dir" value="~/rdk_convert" style="width:200px"></div>
      <div class="row"><label>初始化命令</label><input data-settings-write id="remote_init" placeholder="可空, 例 conda activate" style="width:260px"></div>
    </div>
    <div>
      <div class="row"><label>余弦下限</label><input data-settings-write id="cosine_min" style="width:90px"></div>
      <div class="row"><label>一致率下限</label><input data-settings-write id="consistency_min" style="width:90px"></div>
      <div class="row"><label>校准图下限</label><input data-settings-write id="calib_min_images" style="width:90px"></div>
      <div class="row"><label>校准图上限</label><input data-settings-write id="calib_max_images" style="width:90px"></div>
      <div class="muted" style="margin-top:8px">门禁阈值与远程编译机在同一个配置文件里; 保存只覆盖表单里的键。</div>
    </div>
  </div>
  <div class="row" style="margin-top:10px">
    <button data-settings-write class="btn primary" onclick="saveRemote()">保存</button>
    <button data-settings-write class="btn" onclick="showKey()">板子公钥</button>
    <button data-settings-write class="btn sm ghost" id="bcopykey" onclick="copyKey()" style="display:none">复制公钥</button>
    <button data-settings-write class="btn" onclick="probe()">测试连接</button>
    <button data-settings-write class="btn warn" id="binstall" onclick="install()" disabled>在编译机安装 hb_mapper</button>
    <span id="remotest" class="badge">--</span>
  </div>
  <pre id="keyout" class="log" style="display:none;white-space:pre-wrap"></pre>
  <pre id="probeout" class="log" style="display:none;white-space:pre-wrap"></pre>
</div>

<div class="card" style="margin-top:12px"><h3>导入模型 <span class="sub">卡片 B · .pt 只进暂存区</span></h3>
  <div class="row">
    <input data-settings-write type="file" id="ptfile" accept=".pt">
    <button data-settings-write class="btn primary" id="bupload" onclick="upload()">上传</button>
    <progress id="uprog" value="0" max="100" style="width:220px;display:none"></progress>
    <span id="upinfo" class="muted"></span>
  </div>
  <div class="row"><label>暂存区</label><span class="muted">tools/build/incoming/ (视觉程序不会选中这里的文件)</span>
    <button class="btn sm ghost" onclick="loadStaged()">刷新</button></div>
  <table id="staged"></table>
  <div class="row" style="margin-top:10px"><label>模式</label>
    <select data-settings-write id="cmode" onchange="updateConvertBtn()">
      <option value="full">完整 (ONNX + BPU .bin)</option>
      <option value="onnx">仅 ONNX</option></select>
    <label>校准类型</label><select data-settings-write id="caltype">
      <option value="">默认</option><option value="default">default</option>
      <option value="max">max</option><option value="kl">kl</option><option value="mix">mix</option></select>
    <label><input data-settings-write type="checkbox" id="perch"> per-channel</label>
    <label><input data-settings-write type="checkbox" id="int16"> int16 (pip 工具链会静默忽略)</label>
  </div>
  <div class="row"><label>校准图目录</label><input data-settings-write id="calib" placeholder="可空, 必须在工程根内" style="width:240px">
    <label>输出名</label><input data-settings-write id="cname" placeholder="可空" style="width:140px"></div>
  <div class="row"><label><input data-settings-write type="checkbox" id="nosync"> 不同步 classes.json</label>
    <label><input data-settings-write type="checkbox" id="dryrun"> dry-run (只判定)</label>
    <label style="color:#f66"><input data-settings-write type="checkbox" id="force"> --force 跳过转换数值门禁</label></div>
  <div class="row"><button class="btn primary" id="bconvert" onclick="startConvert()">开始转换</button>
    <span id="convst" class="badge">--</span>
    <span class="muted" id="convhint"></span></div>
</div>


<div class="card" style="margin-top:12px"><h3>任务进度与日志 <span class="sub">卡片 C</span></h3>
  <div class="row"><progress id="prog" value="0" max="100" style="width:320px"></progress>
    <span id="progtext" class="muted">空闲</span>
    <span id="elapsed" class="badge"></span>
    <button data-settings-write class="btn danger sm" onclick="cancelJob()">取消</button></div>
  <pre id="joblog" class="log" style="height:260px;overflow:auto;white-space:pre-wrap"></pre>
  <div id="conclusion"></div>
</div>

<div class="card" style="margin-top:12px"><h3>当前模型 (只读) <span class="sub">卡片 D</span></h3>
  <div class="row"><label>当前模型</label><span id="curmodel" class="mono"></span></div>
  <div class="grid2">
    <div><h3>vision/models/</h3><table id="models"></table></div>
    <div><h3>vision/models/old/</h3><table id="oldmodels"></table></div>
  </div>
  <div class="row"><label>classes.json</label><span id="classes"></span></div>
</div>

""" + _WIZARD_BODY

_SETTINGS_JS = """
let jobId='', jobSince=0, selectedStaged='', probeOk=false, remoteReady=false, lastKey='';
function fmtSize(n){n=+n||0;if(n>=1048576)return (n/1048576).toFixed(1)+' MB';if(n>=1024)return (n/1024).toFixed(0)+' KB';return n+' B'}
function fileTable(ts){return '<tr><th>文件</th><th>大小</th><th>修改时间</th></tr>'+
  ((ts||[]).map(f=>'<tr><td class="mono">'+esc(f.name)+'</td><td>'+fmtSize(f.size)+'</td><td>'+esc(f.mtime)+'</td></tr>').join('')||
   '<tr><td colspan=3 class="muted">(空)</td></tr>')}
async function loadRemote(){
  let d=await J('/api/settings/remote');
  if(!d.ok){toast('读取配置失败: '+(d.error||''),false);return}
  let r=d.remote||{};
  for(const k of ['remote','wsl_distro','remote_dir','remote_init']) if($(k)) $(k).value=r[k]||'';
  if($('remote_type')) $('remote_type').value=r.remote_type||'windows';
  if($('ssh_port')) $('ssh_port').value=r.ssh_port||22;
  let g=d.gate||{};
  for(const k of ['cosine_min','consistency_min','calib_min_images','calib_max_images']) if($(k)) $(k).value=g[k];
  let w=$('envwarn');
  if(d.env_override){w.style.display='';w.innerText='环境变量 IS_COMPILE_HOST 生效中, 实际编译机为 '+d.env_override+', 表单里的 remote 不起作用'}
  else w.style.display='none';
  remoteReady=!!(r.remote||d.env_override);
  updateConvertBtn();
}
function remoteBody(){
  return {remote:$('remote').value.trim(),remote_type:$('remote_type').value,
    wsl_distro:$('wsl_distro').value.trim(),ssh_port:+$('ssh_port').value,
    remote_dir:$('remote_dir').value.trim(),remote_init:$('remote_init').value,
    cosine_min:+$('cosine_min').value,consistency_min:+$('consistency_min').value,
    calib_min_images:+$('calib_min_images').value,calib_max_images:+$('calib_max_images').value};
}
async function saveRemote(){
  let d=await post('/api/settings/remote',remoteBody());
  toast(d.ok?'配置已保存':('保存失败: '+(d.error||'')),d.ok); if(d.ok) loadRemote();
}
async function showKey(){
  let d=await post('/api/settings/remote/key',{}); let o=$('keyout'); o.style.display='';
  if(!d.ok){o.innerText='生成失败: '+(d.error||'');return}
  lastKey=d.public_key;$('bcopykey').style.display='';
  let c=d.commands||{};
  o.innerText='板子公钥:\\n'+d.public_key+'\\n\\nWindows 管理员 PowerShell:\\n'+c.windows_admin+'\\n\\nWindows 普通账户 PowerShell:\\n'+c.windows_user+'\\n\\nLinux (在板子上执行):\\n'+c.linux;
  toast('公钥已就绪',true);
}
async function probe(){
  let st=$('remotest'); st.innerText='测试中...'; st.className='badge';
  let d=await post('/api/settings/remote/probe',{});
  probeOk=!!d.connected;
  st.innerText=d.connected?'连接成功':(d.error||'连接失败');
  st.className='badge '+(d.connected?'ok':'bad');
  let o=$('probeout'); o.style.display='';
  o.innerText='能否连接: '+(d.connected?'是':'否')+'\\nhb_mapper: '+(d.hb_mapper?'有':'没有')+'\\n'+(d.python||'')+'\\n\\n'+(d.output||'')+(d.hint?('\\n\\n提示: '+d.hint):'');
  $('binstall').disabled=!d.connected;
  updateConvertBtn();
}
function copyKey(){
  if(!lastKey){toast('先点「板子公钥」',false);return}
  function fallback(){
    const t=document.createElement('textarea'); t.value=lastKey; t.style.position='fixed'; t.style.opacity='0';
    document.body.appendChild(t); t.select(); let ok=false;
    try{ok=document.execCommand('copy')}catch(e){}
    t.remove(); toast(ok?'公钥已复制':'复制失败, 请手动选择',ok);
  }
  if(navigator.clipboard&&navigator.clipboard.writeText){
    navigator.clipboard.writeText(lastKey).then(()=>toast('公钥已复制',true),fallback);
  } else fallback();
}
async function install(){
  if(!confirm2('确认在编译机上安装 rdkx5-yolo-mapper? 需要已测试连接通过。')) return;
  let d=await post('/api/settings/remote/install',{});
  if(d.ok){toast('安装任务已开始',true);jobId=d.job_id;jobSince=0;$('joblog').innerText='';$('conclusion').innerHTML='';pollJob()}
  else toast('无法开始: '+(d.error||''),false);
}
function upload(){
  let f=$('ptfile').files[0]; if(!f){toast('先选一个 .pt 文件',false);return}
  let p=$('uprog'); p.style.display=''; p.value=0; $('upinfo').innerText='上传中...';
  let xhr=new XMLHttpRequest();
  xhr.open('POST','/api/settings/model/upload');
  xhr.setRequestHeader('X-Filename',encodeURIComponent(f.name));
  xhr.upload.onprogress=e=>{if(e.lengthComputable)p.value=Math.round(e.loaded*100/e.total)};
  xhr.onload=()=>{
    let d; try{d=JSON.parse(xhr.responseText||'{}')}catch(e){d={ok:false,error:xhr.responseText}}
    if(xhr.status>=200&&xhr.status<300&&d.ok){
      $('upinfo').innerText='已上传: '+d.name+'  '+fmtSize(d.size)+'  MD5 '+d.md5+'  路径 '+d.path+'  时间 '+d.uploaded_at;
      toast('上传成功',true); loadStaged(); loadCurrent();
    } else {$('upinfo').innerText='上传失败: '+(d.error||('HTTP '+xhr.status)); toast('上传失败',false)}
  };
  xhr.onerror=()=>{toast('上传网络错误',false);$('upinfo').innerText='上传网络错误'};
  xhr.send(f);
}
async function loadStaged(){
  let d=await J('/api/settings/model/staged'); let ts=d.files||[];
  $('staged').innerHTML='<tr><th>暂存 .pt</th><th>大小</th><th>上传时间</th><th></th></tr>'+
    (ts.map(f=>'<tr><td class="mono">'+esc(f.name)+'</td><td>'+fmtSize(f.size)+'</td><td>'+esc(f.mtime)+'</td>'+
      '<td><button class="btn sm" onclick="pickStaged(\\''+esc(f.name)+'\\')">选中</button> '+
      '<button class="btn sm danger" data-settings-write onclick="delStaged(\\''+esc(f.name)+'\\')">删除</button></td></tr>').join('')||
     '<tr><td colspan=4 class="muted">(空, 先上传)</td></tr>');
  if(!ts.some(f=>f.name===selectedStaged)) selectedStaged='';
  wizardControls();
}
function pickStaged(n){selectedStaged=n;$('convst').innerText='已选 '+n;$('convst').className='badge ok'}
async function delStaged(n){
  if(!confirm2('删除暂存文件 '+n+' ?'))return;
  let d=await post('/api/settings/model/delete',{name:n});
  toast(d.ok?'已删除':('删除失败: '+(d.error||'')),d.ok); loadStaged();
}
function updateConvertBtn(){
  if(wz.readOnly||wz.busy){$('bconvert').disabled=true;$('convhint').textContent=wz.readOnly?'比赛锁存在，设置只读':'已有任务在运行';return}
  let full=$('cmode').value==='full';
  let ok=!full||(remoteReady&&probeOk);
  $('bconvert').disabled=!ok;
  $('convhint').innerText=ok?'':(full?'先保存编译机并测试连接通过, 或改用「仅 ONNX」':'');
}
async function startConvert(){
  if(!selectedStaged){toast('先上传并在暂存区选中一个 .pt',false);return}
  let force=$('force').checked;
  if(force&&!confirm2('--force 会跳过余弦数值门禁。类别审批和板端验证仍必需。确认？'))return;
  let body={staged:selectedStaged,mode:$('cmode').value,cal_type:$('caltype').value,
    per_channel:$('perch').checked,int16:$('int16').checked,calib:$('calib').value.trim(),
    name:$('cname').value.trim(),no_sync_classes:$('nosync').checked,dry_run:$('dryrun').checked,force:force};
  let d=await post('/api/settings/convert/start',body);
  if(d.ok){toast('转换任务已开始',true);jobId=d.job_id;jobSince=0;$('joblog').innerText='';$('conclusion').innerHTML='';pollJob()}
  else toast('无法开始: '+(d.error||''),false);
}
async function cancelJob(){
  let d=await post('/api/settings/convert/cancel',jobId?{job_id:jobId}:{});
  toast(d.ok?'已请求取消':('取消失败: '+(d.error||'')),d.ok);
}
async function pollJob(){
  let u='/api/settings/convert/state?since='+jobSince+(jobId?('&job_id='+encodeURIComponent(jobId)):'');
  let d=await J(u); if(!d.ok) return;
  if(d.job_id) jobId=d.job_id;
  if(d.log){let el=$('joblog');el.innerText+=d.log;el.scrollTop=el.scrollHeight}
  if(typeof d.next_offset==='number') jobSince=d.next_offset;
  let p=d.progress||{};
  $('prog').value=p.percent||0;
  $('progtext').innerText=p.text||(d.status==='running'?'运行中':'空闲');
  $('elapsed').innerText=(d.elapsed_s!=null)?(d.elapsed_s.toFixed(0)+'s'):'';
  let st=$('convst'); st.innerText=d.status||'';
  st.className='badge '+(d.status==='done'?'ok':(d.status==='running'?'':'bad'));
  wz.busy=d.status==='running';
  if(d.status!=='running'&&d.conclusion) showConclusion(d.conclusion);
  await loadWizard();
}
function preForce(){$('force').checked=true;toast('已勾选 --force, 确认后点「开始转换」',false)}
function preOnnx(){$('cmode').value='onnx';updateConvertBtn();toast('已改为仅 ONNX, 点「开始转换」',true)}
function showConclusion(c){
  let h='<div class="card" style="margin-top:8px"><h3>结论</h3>';
  h+='<div class="'+(c.kind==='done'?'stat ok':'stat bad')+'">'+esc(c.summary)+'</div>';
  if(c.deployed&&c.deployed.length) h+='<div>写入: '+c.deployed.map(esc).join(', ')+'</div>';
  if(c.archived&&c.archived.length) h+='<div>归档旧模型: '+c.archived.map(esc).join(', ')+'</div>';
  if(c.missing_meta&&c.missing_meta.length) h+='<div class="stat warn">类别元数据缺失: '+
    c.missing_meta.map(x=>esc(x.name)+' ('+esc((x.missing||[]).join('/'))+')').join('; ')+' (薄壁件还需要 thin_wall: true)</div>';
  if(c.restart_hint) h+='<div class="muted">'+esc(c.restart_hint)+'</div>';
  if(c.lines&&c.lines.length) h+='<pre class="log" style="white-space:pre-wrap">'+esc(c.lines.join('\\n'))+'</pre>';
  if(c.kind==='gate_failed') h+='<div class="row"><button class="btn warn sm" data-settings-write onclick="preForce()">勾选 --force 重跑</button>'+
    '<button class="btn sm" data-settings-write onclick="preOnnx()">改为仅 ONNX 重跑</button></div>';
  h+='</div>'; $('conclusion').innerHTML=h;
}
async function loadCurrent(){
  let d=await J('/api/settings/model/current'); if(!d.ok) return;
  $('curmodel').innerText=d.current||'(未找到)';
  $('models').innerHTML=fileTable(d.models);
  $('oldmodels').innerHTML=fileTable(d.old);
  let c=d.classes||{}; $('classes').innerText=(c.count!=null?c.count+' 类':'--')+
    ((c.missing_meta&&c.missing_meta.length)?('; 缺元数据: '+c.missing_meta.map(x=>x.name).join(', ')):'');
}
""" + _WIZARD_JS + """
loadRemote(); loadStaged(); loadCurrent(); loadWizard(); poll(pollJob,1500);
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
