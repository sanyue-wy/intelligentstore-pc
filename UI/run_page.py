# -*- coding: utf-8 -*-
"""
比赛执行页  http://<X5_IP>:8088   (比赛程序自带, 随 start_competition.sh 启动)

和网页调试台 (tools/vision_tool.py web, :8090) 的区别:
    执行页只做"看"和"开关": 状态、流程、每件结果、错误、自检清单、相机画面、大屏预览,
    以及 开始 / 停止本轮 / 急停 / 一键重启 四个按钮。没有任何手动控制机械臂、改参数的功能。
    比赛模式下网页调试台会被自动关闭 (避免被认定为遥控), 执行页保留。
    运行中只有「急停」「停止本轮」可用; 「开始」只在待机时可用, 按下后双手离开即可。

app 需要提供 (UI/run_competition.py 的 CompetitionApp):
    app.state_dict() -> dict
    app.frame_jpeg() -> bytes | None
    app.screen_png() -> bytes | None
    app.request(action: str) -> (ok: bool, msg: str)       action: start / stop / estop / restart / precheck
"""

from __future__ import annotations

import hashlib
import hmac
from http.cookies import SimpleCookie, CookieError
import json
import logging
import os
from pathlib import Path
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

logger = logging.getLogger(__name__)
TOKEN_FILE = Path(__file__).resolve().parents[1] / "tools" / ".run_page_token"
SESSION_SECONDS = 8 * 60 * 60


def _load_run_page_token():
    token = os.environ.get("IS_RUN_PAGE_TOKEN", "").strip()
    if token:
        if len(token) < 32:
            raise ValueError("IS_RUN_PAGE_TOKEN 至少需要 32 个字符")
        return token
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    if TOKEN_FILE.is_symlink():
        raise ValueError("执行页口令文件不能是符号链接")
    try:
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError:
        token = TOKEN_FILE.read_text(encoding="utf-8").strip()
    else:
        token = secrets.token_urlsafe(32)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(token + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(TOKEN_FILE, 0o600)
        except BaseException:
            TOKEN_FILE.unlink(missing_ok=True)
            raise
    if len(token) < 32:
        raise ValueError("执行页口令缺失或过短，请删除口令文件后重启生成")
    return token


def _session_value(token, expires):
    message = str(expires).encode("ascii")
    signature = hmac.new(token.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return f"{expires}.{signature}"


def _has_valid_session(headers, token):
    cookie = SimpleCookie()
    try:
        cookie.load(headers.get("Cookie", ""))
        morsel = cookie.get("run_page_session")
        if morsel is None:
            return False
        expires_text, signature = morsel.value.split(".", 1)
        expires = int(expires_text)
    except (CookieError, ValueError, TypeError):
        return False
    now = int(time.time())
    if expires < now or expires > now + SESSION_SECONDS:
        return False
    expected = _session_value(token, expires).split(".", 1)[1]
    return hmac.compare_digest(signature, expected)


LOGIN_HTML = r"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>比赛执行页登录</title>
<style>body{font-family:sans-serif;background:#10141c;color:#dde;margin:4rem auto;max-width:28rem;padding:1rem}
input,button{font-size:1rem;padding:.7rem}input{width:90%}button{margin-top:.7rem}#msg{color:#f99}</style></head>
<body><h2>比赛执行页</h2><form id="login"><label>执行页口令<br><input id="token" type="password" autocomplete="current-password" required></label>
<br><button>登录</button><p id="msg" role="status"></p></form>
<script>document.getElementById('login').addEventListener('submit',async e=>{e.preventDefault();
const response=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({token:document.getElementById('token').value})});
const result=await response.json().catch(()=>({}));if(response.ok){location.reload();return}
document.getElementById('msg').textContent=result.msg||'登录失败';});</script></body></html>"""

HTML = r"""<!doctype html><html><head><meta charset="utf-8"><title>智能分拣 · 执行页</title>
<meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="/static/app.css">
<style>
body{font-family:"Microsoft YaHei",sans-serif;background:#10141c;color:#dde;margin:0}
header{display:flex;align-items:center;gap:16px;padding:10px 16px;background:#18202c}
#state{font-size:28px;font-weight:bold;padding:4px 14px;border-radius:6px}
.standby{background:#225}.running{background:#063}.finished{background:#335}.error{background:#811}.checking{background:#552}
#timer{font-size:28px;font-family:monospace}#done{font-size:28px}
button{font-size:18px;padding:10px 18px;margin:0 4px;border:0;border-radius:6px;color:#fff;cursor:pointer}
button:disabled{opacity:.3;cursor:not-allowed}
#bstart{background:#0a6}#bstop{background:#a60}#bestop{background:#c00}#brestart{background:#446}#bcheck{background:#335}
main{display:grid;grid-template-columns:1fr 1fr;gap:10px;padding:10px}
.card{background:#18202c;border-radius:8px;padding:10px}
h3{margin:0 0 6px 0;font-size:15px;color:#9ab}
img{max-width:100%;border-radius:4px}
table{border-collapse:collapse;width:100%;font-size:13px}td,th{border-bottom:1px solid #2a3444;padding:3px 5px;text-align:left}
.ok{color:#3d8}.warn{color:#fb3}.err{color:#f55}.mono{font-family:monospace;font-size:12px}
#events{max-height:230px;overflow:auto}#msg{color:#fb3}
</style></head><body class="is-competition">
<header><span id="state" class="standby">--</span><span id="timer">0.0s</span><span id="done">0 件</span><span class="badge compet">比赛模式</span>
<span style="flex:1"></span>
<button id="bstart" onclick="act('start')">开始</button>
<button id="bstop" onclick="if(confirm('停止本轮, 回到待机?'))act('stop')">停止本轮</button>
<button id="bestop" onclick="act('estop')">急停</button>
<button id="brestart" onclick="if(confirm('重启比赛程序? (约 10 秒回到待机)'))act('restart')">一键重启</button>
<button id="bcheck" onclick="act('precheck')">刷新自检</button></header>
<div style="padding:4px 16px"><span id="hint"></span> <span id="msg"></span></div>
<main>
<div class="card"><h3>相机 (最近一次识别)</h3><img id="cam" src="/frame.jpg"></div>
<div class="card"><h3>大屏预览 (与装置屏一致)</h3><img id="scr" src="/screen.png"></div>
<div class="card"><h3>自检 <span id="checksum"></span></h3><table id="check"></table></div>
<div class="card"><h3>本轮分拣</h3><table id="items"></table><div id="slots" class="mono"></div></div>
<div class="card" style="grid-column:span 2"><h3>流程 / 错误</h3><div id="events" class="mono"></div></div>
</main>
<script>
const $=i=>document.getElementById(i);
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function act(a){let r=await fetch('/api/'+a,{method:'POST'});let d=await r.json();$('msg').innerText=d.msg||'';tick()}
const SN={standby:'待机',running:'分拣中',finished:'已完成',error:'异常',checking:'自检中',restarting:'重启中'};
let lastSeq=-1,lastScan=-1;
async function tick(){
 let s; try{s=await (await fetch('/api/state')).json()}catch(e){$('state').innerText='连接断开';$('state').className='error';return}
 $('state').innerText=SN[s.state]||s.state;$('state').className=s.state;
 $('timer').innerText=s.elapsed_s.toFixed(1)+'s';$('done').innerText=s.total_done+' 件';
 $('bstart').disabled=s.state!='standby'&&s.state!='finished';$('bstop').disabled=s.state!='running';
 $('hint').innerText=s.hint||'';
 $('checksum').innerHTML=s.precheck_summary?`<span class="${s.precheck_ok?'ok':'err'}">${esc(s.precheck_summary)}</span>`:'';
 $('check').innerHTML=(s.precheck||[]).map(i=>`<tr><td class="${i.level=='ok'?'ok':i.level=='warn'?'warn':'err'}">${i.level=='ok'?'✔':i.level=='warn'?'!':'✘'} ${esc(i.name)}</td><td>${esc(i.detail)}</td></tr>`).join('');
 $('items').innerHTML='<tr><th>#</th><th>货物</th><th>置信</th><th>盒</th><th>结果</th><th>用时</th></tr>'+(s.items||[]).slice(-14).reverse().map(i=>
  `<tr><td>${esc(i.seq||'')}</td><td>${esc(i.label)}</td><td>${(i.conf||0).toFixed(2)}</td><td>${esc(i.slot)}</td><td class="${i.result=='ok'?'ok':'err'}">${esc(i.result)}</td><td>${(i.elapsed_s||0).toFixed(1)}s</td></tr>`).join('');
 $('slots').innerHTML=Object.entries(s.slots||{}).map(([k,v])=>`${esc(k)}号盒: ${esc(v.label)} ×${esc(v.count)}`).join('<br>')+((s.warnings||[]).length?'<br><span class="warn">'+s.warnings.map(esc).join('<br>')+'</span>':'');
 $('events').innerHTML=(s.events||[]).slice(-60).reverse().map(e=>`<div class="${e.level=='error'?'err':e.level=='warn'?'warn':''}">[${e.t.toFixed(1)}] ${esc(e.msg)}</div>`).join('');
 if(s.screen_seq!=lastSeq){lastSeq=s.screen_seq;$('scr').src='/screen.png?'+Date.now()}
 if(s.scan_n!=lastScan){lastScan=s.scan_n;$('cam').src='/frame.jpg?'+Date.now()}
}
setInterval(tick,700);tick();
</script></body></html>"""


class RunPage:
    def __init__(self, app, port: int = 8088, host: str = "0.0.0.0", token=None):
        self.app = app
        self.port = port
        self.host = host
        self.token = token
        self._srv = None

    def start(self) -> bool:
        app = self.app
        try:
            token = self.token or _load_run_page_token()
            if len(token) < 32:
                raise ValueError("执行页口令至少需要 32 个字符")
        except Exception as exc:
            logger.error("执行页认证初始化失败: %s", exc)
            return False
        failed_attempts, blocked_until = {}, {}
        auth_lock = threading.Lock()

        def login_locked(client_ip):
            now = time.monotonic()
            with auth_lock:
                if blocked_until.get(client_ip, 0) > now:
                    return True
                if client_ip in blocked_until:
                    blocked_until.pop(client_ip, None)
                    failed_attempts.pop(client_ip, None)
                return False

        def record_login_failure(client_ip):
            with auth_lock:
                failed_attempts[client_ip] = failed_attempts.get(client_ip, 0) + 1
                if failed_attempts[client_ip] >= 5:
                    blocked_until[client_ip] = time.monotonic() + 300

        def clear_login_failures(client_ip):
            with auth_lock:
                failed_attempts.pop(client_ip, None)
                blocked_until.pop(client_ip, None)

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, body: bytes, ctype: str, code: int = 200, headers=()):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Security-Policy",
                                 "default-src 'self'; img-src 'self' data:; connect-src 'self'; "
                                 "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
                                 "object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
                for name, value in headers:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def _json(self, obj, code=200, headers=()):
                self._send(json.dumps(obj, ensure_ascii=False, default=str).encode(),
                           "application/json; charset=utf-8", code, headers)

            def _authenticated(self):
                return _has_valid_session(self.headers, token)

            def _origin_ok(self):
                origin = self.headers.get("Origin")
                if not origin:
                    return True
                parsed = urlparse(origin)
                return parsed.scheme in ("http", "https") and parsed.netloc == self.headers.get("Host")

            def _login(self):
                client_ip = self.client_address[0]
                if login_locked(client_ip):
                    self._json({"ok": False, "msg": "尝试次数过多，请 5 分钟后重试"}, 429)
                    return
                if not self._origin_ok():
                    self._json({"ok": False, "msg": "请求来源无效"}, 403)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._json({"ok": False, "msg": "请求格式无效"}, 400)
                    return
                if length < 0 or length > 4096:
                    self._json({"ok": False, "msg": "请求过大"}, 413)
                    return
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except (json.JSONDecodeError, UnicodeDecodeError):
                    self._json({"ok": False, "msg": "请求格式无效"}, 400)
                    return
                supplied = body.get("token") if isinstance(body, dict) else None
                if not isinstance(supplied, str) or not hmac.compare_digest(supplied, token):
                    record_login_failure(client_ip)
                    self._json({"ok": False, "msg": "口令错误"}, 401)
                    return
                clear_login_failures(client_ip)
                expires = int(time.time()) + SESSION_SECONDS
                cookie = (f"run_page_session={_session_value(token, expires)}; Path=/; HttpOnly; "
                          f"SameSite=Strict; Max-Age={SESSION_SECONDS}")
                self._json({"ok": True}, headers=(("Set-Cookie", cookie),))

            def do_GET(self):
                p = urlparse(self.path).path
                if p == "/":
                    page = HTML if self._authenticated() else LOGIN_HTML
                    self._send(page.encode(), "text/html; charset=utf-8")
                    return
                if not self._authenticated():
                    self._json({"ok": False, "msg": "请先登录执行页"}, 401)
                    return
                try:
                    if p == "/":
                        self._send(HTML.encode(), "text/html; charset=utf-8")
                    elif p == "/api/state":
                        self._json(app.state_dict())
                    elif p == "/frame.jpg":
                        b = app.frame_jpeg()
                        self._send(b, "image/jpeg") if b else self.send_error(404)
                    elif p == "/screen.png":
                        b = app.screen_png()
                        self._send(b, "image/png") if b else self.send_error(404)
                    elif p == "/screen":
                        from webui.screen import SCREEN_HTML
                        self._send(SCREEN_HTML.encode(), "text/html; charset=utf-8")
                    elif p.startswith("/static/"):
                        from webui.base import read_static, guess_type
                        name = p.rsplit("/", 1)[-1]
                        b = read_static(name)
                        self._send(b, guess_type(name)) if b else self.send_error(404)
                    else:
                        self.send_error(404)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except Exception as e:
                    logger.debug("执行页 GET 异常: %s", e)

            def do_POST(self):
                p = urlparse(self.path).path
                if p == "/api/login":
                    self._login()
                    return
                if not p.startswith("/api/"):
                    self.send_error(404)
                    return
                if not self._authenticated():
                    self._json({"ok": False, "msg": "请先登录执行页"}, 401)
                    return
                if not self._origin_ok():
                    self._json({"ok": False, "msg": "请求来源无效"}, 403)
                    return
                action = p[5:]
                if action not in {"start", "stop", "estop", "restart", "precheck"}:
                    self.send_error(404)
                    return
                try:
                    ok, msg = app.request(action)
                except Exception:
                    logger.exception("执行页操作失败: %s", action)
                    ok, msg = False, "执行操作失败"
                self._json({"ok": ok, "msg": msg})

        try:
            ThreadingHTTPServer.allow_reuse_address = True
            self._srv = ThreadingHTTPServer((self.host, self.port), H)
            self._srv.daemon_threads = True
        except OSError as e:
            logger.error("执行页端口 %d 打不开: %s (比赛流程不受影响)", self.port, e)
            return False
        threading.Thread(target=self._srv.serve_forever, name="RunPage", daemon=True).start()
        logger.info("执行页: http://<本机IP>:%d", self.port)
        return True

    def stop(self):
        if self._srv:
            try:
                self._srv.shutdown()
                self._srv.server_close()
            except Exception:
                pass
