# -*- coding: utf-8 -*-
"""设置页后端: 远程编译机配置 / 模型上传暂存 / 转换任务。仅用标准库。

由 tools/vision_tool.py 的 cmd_web() 实例化; 所有路由都经过 H._guard() 鉴权。
写操作在比赛程序运行时一律 409 (与调试台其它页面一致)。

约定:
  * 上传的 .pt 只进 tools/build/incoming/ 暂存区, 绝不直接放进 vision/models/ ——
    视觉程序按 "models/ 里最新的 .pt" 选模型, 提前放进去会让它用未完成转换的模型走 CPU。
  * 转换一律用子进程跑 tools/convert_model.py, 不在网页进程里调 main() (它会 sys.exit)。
  * 子进程带 IS_SSH_BATCH=1, 让 convert_model._ssh_base() 加 BatchMode=yes, 没有 TTY 也不会卡在输密码。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import tempfile
import time
import urllib.parse

from tools import model_candidates as candidates

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONVERT_CFG = os.path.join(ROOT, "tools", "convert_config.json")
STAGE_DIR = os.path.join(ROOT, "tools", "build", "incoming")
JOBS_DIR = os.path.join(ROOT, "tools", "build", "convert_jobs")
MODELS_DIR = os.path.join(ROOT, "vision", "models")
OLD_DIR = os.path.join(MODELS_DIR, "old")
CLASSES_JSON = os.path.join(ROOT, "vision", "classes.json")
SSH_DIR = os.path.join(ROOT, "tools", ".convert_ssh")
SSH_KEY = os.path.join(SSH_DIR, "id_ed25519")
CONVERT_PY = os.path.join(ROOT, "tools", "convert_model.py")
COMPETITION_LOCK = "/tmp/is_competition.lock"

MAX_UPLOAD = 1024 ** 3          # 单文件上限 1 GB
CHUNK = 1024 ** 2              # 上传分块 1 MB
LOG_LIMIT = 2 * 1024 ** 2      # 进度解析最多读 2 MB
DELTA_LIMIT = 256 * 1024       # 单次返回的日志增量上限

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
STEP_RE = re.compile(r"^\[(\d+)/(\d+)\]\s*(.*)$")

ALLOWED_REMOTE_TYPES = ("windows", "linux")
ALLOWED_CAL_TYPES = ("default", "max", "kl", "mix")
SAVE_KEYS = {"remote", "remote_type", "wsl_distro", "ssh_port", "remote_dir", "remote_init",
             "cosine_min", "consistency_min", "calib_min_images", "calib_max_images"}
CONVERT_KEYS = {"staged", "mode", "cal_type", "per_channel", "int16", "calib", "name",
                "no_sync_classes", "dry_run", "force"}


class SettingsError(Exception):
    """带 HTTP 状态码的接口错误, 由 vision_tool 转成 {"ok": false, "error": ...}。"""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = int(code)


# ------------------------------------------------------------------ 小工具
def _competition_running():
    try:
        return os.path.exists(COMPETITION_LOCK)
    except OSError:
        return True


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path, obj):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, path)


def _md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _fmt_mtime(ts):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
    except Exception:
        return ""


def _file_info(p):
    st = os.stat(p)
    return {"name": os.path.basename(p), "size": st.st_size, "mtime": _fmt_mtime(st.st_mtime)}


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def _pid_is_convert(pid):
    """非 Linux / 读不到 cmdline 时不因此判定进程已死。"""
    try:
        with open("/proc/%d/cmdline" % int(pid), "rb") as f:
            return b"convert_model.py" in f.read()
    except Exception:
        return True


def parse_progress(text):
    """去掉 ANSI 后解析最后一条 [n/N] 步骤行。"""
    clean = ANSI_RE.sub("", text or "")
    step = total = None
    msg = ""
    for line in clean.splitlines():
        m = STEP_RE.match(line.strip())
        if m:
            step, total = int(m.group(1)), int(m.group(2))
            msg = m.group(3).strip()
    pct = int(round(step * 100.0 / total)) if step and total else 0
    if not msg:
        for line in reversed(clean.splitlines()):
            if line.strip():
                msg = line.strip()[:160]
                break
    return {"step": step, "total": total, "percent": max(0, min(100, pct)), "text": msg}


def _as_str(v, name, allow_empty=True, maxlen=500):
    if not isinstance(v, str):
        raise SettingsError(400, "%s 必须是字符串" % name)
    s = v.strip()
    if not allow_empty and not s:
        raise SettingsError(400, "%s 不能为空" % name)
    if "\n" in s or "\r" in s or len(s) > maxlen:
        raise SettingsError(400, "%s 不合法" % name)
    return s


def _as_int(v, name, lo, hi):
    if isinstance(v, bool):
        raise SettingsError(400, "%s 必须是整数" % name)
    if isinstance(v, str) and re.fullmatch(r"\d+", v.strip()):
        n = int(v.strip())
    elif isinstance(v, int):
        n = v
    elif isinstance(v, float) and float(v).is_integer():
        n = int(v)
    else:
        raise SettingsError(400, "%s 必须是整数" % name)
    if not (lo <= n <= hi):
        raise SettingsError(400, "%s 超出范围 %d..%d" % (name, lo, hi))
    return n


def _as_float01(v, name):
    if isinstance(v, bool):
        raise SettingsError(400, "%s 必须是数字" % name)
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise SettingsError(400, "%s 必须是数字" % name)
    if not (0.0 <= f <= 1.0):
        raise SettingsError(400, "%s 必须在 0..1 之间" % name)
    return f


# ------------------------------------------------------------------ 主体
class SettingsDebug:
    def __init__(self, command=None, competition_check=None):
        self._lock = threading.RLock()
        self._capture = None
        self._jobs = {}                 # job_id -> {"proc", "meta", "cancel"}
        self._command = command         # 测试可注入假脚本; None = tools/convert_model.py
        self._competition_check = competition_check or _competition_running
        self._recover()

    # ------------------------------------------------------------ 基础
    def _cmd(self):
        return self._command or CONVERT_PY

    def _require_write(self):
        if self._competition_check():
            raise SettingsError(409, "比赛程序正在运行, 设置页的写操作已拒绝")

    def _meta_path(self, job_id):
        return os.path.join(JOBS_DIR, job_id + ".json")

    def _log_path(self, job_id):
        return os.path.join(JOBS_DIR, job_id + ".log")

    def _save_meta(self, meta):
        _write_json(self._meta_path(meta["job_id"]), meta)

    def _all_metas(self):
        out = []
        try:
            names = os.listdir(JOBS_DIR)
        except Exception:
            return out
        for n in names:
            if n.endswith(".json"):
                m = _read_json(os.path.join(JOBS_DIR, n), None)
                if isinstance(m, dict) and m.get("job_id"):
                    out.append(m)
        out.sort(key=lambda m: m.get("started_ts") or 0, reverse=True)
        return out

    def _recover(self):
        """网页进程重启后收拾残留任务: pid 已死的 running 改成 failed, 不留僵尸锁。"""
        os.makedirs(JOBS_DIR, exist_ok=True)
        for m in self._all_metas():
            if m.get("status") != "running":
                continue
            pid = m.get("pid")
            if _pid_alive(pid) and _pid_is_convert(pid):
                threading.Thread(target=self._watch_recovered, args=(m["job_id"], pid),
                                 daemon=True).start()
                continue
            m["status"] = "failed"
            m["exit_code"] = None
            m["finished_ts"] = time.time()
            m["conclusion"] = {"kind": "failed",
                               "summary": "调试台重启时任务已中断 (未能取得退出码)", "lines": []}
            self._save_meta(m)

    def _watch_recovered(self, job_id, pid):
        while _pid_alive(pid):
            time.sleep(2)
        m = _read_json(self._meta_path(job_id), None)
        if isinstance(m, dict) and m.get("status") == "running":
            cancelled = bool(m.get("cancel_requested"))
            m["status"] = "cancelled" if cancelled else "failed"
            m["exit_code"] = None
            m["finished_ts"] = time.time()
            m["conclusion"] = {"kind": "cancelled", "summary": "任务已取消"} if cancelled else \
                {"kind": "failed", "summary": "调试台重启时任务已中断 (未能取得退出码)", "lines": []}
            self._save_meta(m)

    def _running_job(self):
        with self._lock:
            for j in self._jobs.values():
                p = j.get("proc")
                if p is not None and p.poll() is None:
                    return j["meta"]
        for m in self._all_metas():
            if m.get("status") == "running" and _pid_alive(m.get("pid")) and _pid_is_convert(m.get("pid")):
                return m
        return None

    # ------------------------------------------------------------ 卡片 A: 远程编译机
    def remote_info(self):
        raw = _read_json(CONVERT_CFG, {})
        if not isinstance(raw, dict):
            raw = {}
        file_cfg = {k: v for k, v in raw.items() if not str(k).startswith("_")}
        remote = {
            "remote": file_cfg.get("remote", ""),
            "remote_type": file_cfg.get("remote_type", "windows") or "windows",
            "wsl_distro": file_cfg.get("wsl_distro", ""),
            "ssh_port": file_cfg.get("ssh_port", 22),
            "remote_dir": file_cfg.get("remote_dir", "~/rdk_convert"),
            "remote_init": file_cfg.get("remote_init", ""),
        }
        gate = {
            "cosine_min": file_cfg.get("cosine_min", 0.99),
            "consistency_min": file_cfg.get("consistency_min", 0.85),
            "calib_min_images": file_cfg.get("calib_min_images", 20),
            "calib_max_images": file_cfg.get("calib_max_images", 200),
        }
        run = self._running_job()
        return {"ok": True, "remote": remote, "gate": gate,
                "has_key": os.path.exists(SSH_KEY),
                "env_override": os.environ.get("IS_COMPILE_HOST") or "",
                "running_job": (run or {}).get("job_id")}

    def save_remote(self, body):
        """只覆盖表单提交的键, 保留配置文件里其它键和 _ 注释键; 不把环境变量写进文件。"""
        self._require_write()
        if self._running_job():
            raise SettingsError(409, "转换任务进行中, 不能保存配置")
        if not isinstance(body, dict):
            raise SettingsError(400, "请求体必须是 JSON 对象")
        unknown = set(body) - SAVE_KEYS
        if unknown:
            raise SettingsError(400, "不认识的配置项: %s" % ", ".join(sorted(unknown)))

        raw = _read_json(CONVERT_CFG, {})
        if not isinstance(raw, dict):
            raw = {}
        new = {}
        if "remote" in body:
            s = _as_str(body["remote"], "remote", allow_empty=True, maxlen=200)
            if s and not re.fullmatch(r"[^\s@]+@[^\s@]+", s):
                raise SettingsError(400, "remote 必须是 用户名@IP")
            new["remote"] = s
        if "remote_type" in body:
            s = _as_str(body["remote_type"], "remote_type", allow_empty=False, maxlen=20)
            if s not in ALLOWED_REMOTE_TYPES:
                raise SettingsError(400, "remote_type 只能是 windows / linux")
            new["remote_type"] = s
        if "wsl_distro" in body:
            new["wsl_distro"] = _as_str(body["wsl_distro"], "wsl_distro", maxlen=80)
        if "ssh_port" in body:
            new["ssh_port"] = _as_int(body["ssh_port"], "ssh_port", 1, 65535)
        if "remote_dir" in body:
            new["remote_dir"] = _as_str(body["remote_dir"], "remote_dir", allow_empty=False, maxlen=300)
        if "remote_init" in body:
            new["remote_init"] = _as_str(body["remote_init"], "remote_init", maxlen=500)
        if "cosine_min" in body:
            new["cosine_min"] = _as_float01(body["cosine_min"], "cosine_min")
        if "consistency_min" in body:
            new["consistency_min"] = _as_float01(body["consistency_min"], "consistency_min")
        if "calib_min_images" in body:
            new["calib_min_images"] = _as_int(body["calib_min_images"], "calib_min_images", 1, 100000)
        if "calib_max_images" in body:
            new["calib_max_images"] = _as_int(body["calib_max_images"], "calib_max_images", 1, 100000)

        mn = int(new.get("calib_min_images", raw.get("calib_min_images", 20)))
        mx = int(new.get("calib_max_images", raw.get("calib_max_images", 200)))
        if mn > mx:
            raise SettingsError(400, "calib_min_images 不能大于 calib_max_images")

        raw.update(new)
        _write_json(CONVERT_CFG, raw)
        return self.remote_info()

    def make_key(self):
        self._require_write()
        os.makedirs(SSH_DIR, exist_ok=True)
        if not os.path.exists(SSH_KEY):
            if not shutil.which("ssh-keygen"):
                raise SettingsError(500, "板上没有 ssh-keygen (apt-get install -y openssh-client)")
            r = subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-C", "rdkx5-convert",
                                "-f", SSH_KEY, "-q"],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, timeout=20)
            if r.returncode != 0:
                out = (r.stdout or b"").decode(errors="ignore")[-300:]
                raise SettingsError(500, "ssh-keygen 失败: %s" % out)
        try:
            with open(SSH_KEY + ".pub", encoding="utf-8") as f:
                pub = f.read().strip()
        except OSError as e:
            raise SettingsError(500, "读不到公钥: %s" % e)
        cfg = _read_json(CONVERT_CFG, {})
        port = cfg.get("ssh_port", 22) if isinstance(cfg, dict) else 22
        remote = cfg.get("remote", "用户名@IP") if isinstance(cfg, dict) else "用户名@IP"
        return {"ok": True, "public_key": pub, "commands": {
            "windows_admin": (
                "Add-Content -Encoding ascii C:\\ProgramData\\ssh\\administrators_authorized_keys '%s'\n"
                "icacls C:\\ProgramData\\ssh\\administrators_authorized_keys /inheritance:r "
                "/grant Administrators:F /grant SYSTEM:F" % pub),
            "windows_user": (
                "Add-Content -Encoding ascii $env:USERPROFILE\\.ssh\\authorized_keys '%s'" % pub),
            "linux": "ssh-copy-id -i %s.pub -p %s %s" % (SSH_KEY, port, remote),
        }}

    def probe(self):
        """用子进程跑 remote_probe, 带 IS_SSH_BATCH=1, 没有 TTY 也不会卡在密码提示。"""
        code = ("import sys; sys.path.insert(0, 'tools'); import convert_model as c; "
                "ok, hb, out = c.remote_probe(c.load_remote_cfg()); print(ok, hb); print(out)")
        env = os.environ.copy()
        env["IS_SSH_BATCH"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        try:
            r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, timeout=40)
        except subprocess.TimeoutExpired as e:
            out = (e.output or b"").decode(errors="ignore")
            return {"ok": False, "connected": False, "hb_mapper": False, "python": "",
                    "error": "测试连接超时 (40s)", "output": out[-4000:],
                    "hint": "最常见原因: 公钥还没加到编译机"}
        except Exception as e:
            raise SettingsError(500, "测试连接失败: %s" % e)
        out = (r.stdout or b"").decode(errors="ignore")
        connected = hb = False
        lines = out.splitlines()
        if lines:
            parts = lines[0].split()
            if len(parts) >= 2:
                connected = parts[0] == "True"
                hb = parts[1] == "True"
        m = re.search(r"Python \d+\.\d+(?:\.\d+)?", out)
        res = {"ok": connected, "connected": connected, "hb_mapper": hb,
               "python": m.group(0) if m else "", "output": out[-4000:]}
        if not connected:
            res["hint"] = "最常见原因: 公钥还没加到编译机"
        return res

    def install(self):
        """固定执行 convert_model.py --setup-remote --install-remote (走任务日志)。"""
        return self._start_job("install", [sys.executable, "-u", self._cmd(),
                                           "--setup-remote", "--install-remote"])

    # ------------------------------------------------------------ 卡片 B: 上传 / 暂存
    def upload(self, headers, rfile):
        """原始字节流上传, 不走 _body()。失败时 finally 删掉 .part。"""
        self._require_write()
        cl_raw = headers.get("Content-Length") if hasattr(headers, "get") else None
        if cl_raw is None or str(cl_raw).strip() == "":
            raise SettingsError(411, "缺少 Content-Length")
        try:
            length = int(cl_raw)
        except (TypeError, ValueError):
            raise SettingsError(400, "Content-Length 不是整数")
        if length <= 0:
            raise SettingsError(400, "空文件")
        if length > MAX_UPLOAD:
            raise SettingsError(413, "文件超过上限 %d MB" % (MAX_UPLOAD // 1024 // 1024))

        raw_name = urllib.parse.unquote(headers.get("X-Filename") or "")
        name = os.path.basename(raw_name.replace("\\", "/"))
        if not name.lower().endswith(".pt"):
            raise SettingsError(400, "只接受 .pt 文件")
        stem = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.splitext(name)[0]).strip("._") or "model"
        stem = stem[:80]

        os.makedirs(STAGE_DIR, exist_ok=True)
        free = shutil.disk_usage(STAGE_DIR).free
        if free < length * 3:
            raise SettingsError(507, "磁盘空间不足: 需要约 %d MB, 剩余 %d MB"
                                % (length * 3 // 1024 // 1024, free // 1024 // 1024))

        stamp = time.strftime("%Y%m%d_%H%M%S")
        final = os.path.join(STAGE_DIR, "%s_%s.pt" % (stem, stamp))
        n = 1
        while os.path.exists(final):
            final = os.path.join(STAGE_DIR, "%s_%s_%d.pt" % (stem, stamp, n))
            n += 1
        part = final + ".part"
        h = hashlib.md5()
        remaining = length
        try:
            with open(part, "wb") as f:
                first = True
                while remaining > 0:
                    chunk = rfile.read(min(CHUNK, remaining))
                    if not chunk:
                        raise SettingsError(400, "上传中断: 数据不完整")
                    if first:
                        if not (chunk[:2] == b"PK" or chunk[:1] == b"\x80"):
                            raise SettingsError(400, "不是有效的 .pt 文件 (文件头既不是 zip 也不是 pickle)")
                        first = False
                    f.write(chunk)
                    h.update(chunk)
                    remaining -= len(chunk)
            os.replace(part, final)
        finally:
            if os.path.exists(part):
                try:
                    os.unlink(part)
                except OSError:
                    pass
        st = os.stat(final)
        return {"ok": True, "name": os.path.basename(final),
                "path": os.path.relpath(final, ROOT), "size": st.st_size,
                "md5": h.hexdigest(), "uploaded_at": _fmt_mtime(st.st_mtime)}

    def staged(self):
        try:
            names = sorted(os.listdir(STAGE_DIR))
        except Exception:
            return {"ok": True, "files": []}
        files = []
        for n in names:
            p = os.path.join(STAGE_DIR, n)
            if n.lower().endswith(".pt") and os.path.isfile(p):
                try:
                    d = _file_info(p)
                    d["md5"] = _md5(p)
                    files.append(d)
                except OSError:
                    pass
        files.sort(key=lambda d: d["mtime"], reverse=True)
        return {"ok": True, "files": files}

    def delete_staged(self, body):
        self._require_write()
        name = _as_str((body or {}).get("name", ""), "name", allow_empty=False)
        base = os.path.basename(name.replace("\\", "/"))
        if base != name or not base.lower().endswith(".pt"):
            raise SettingsError(400, "只能删除暂存区里的 .pt 文件")
        p = os.path.join(STAGE_DIR, base)
        if not os.path.isfile(p):
            raise SettingsError(404, "文件不存在")
        run = self._running_job()
        if run and run.get("staged_file") and \
                os.path.realpath(run["staged_file"]) == os.path.realpath(p):
            raise SettingsError(409, "该文件正在转换, 不能删除")
        os.unlink(p)
        return {"ok": True, "name": base}

    # ------------------------------------------------------------ 卡片 C: 转换任务
    def _start_job(self, kind, argv, staged_file=None):
        self._require_write()
        with self._lock:
            run = self._running_job()
            if run:
                raise SettingsError(409, "已有任务在运行: %s" % run.get("job_id"))
            os.makedirs(JOBS_DIR, exist_ok=True)
            job_id = time.strftime("%Y%m%d_%H%M%S") + "_" + os.urandom(3).hex()
            log_path = self._log_path(job_id)
            env = os.environ.copy()
            env["IS_SSH_BATCH"] = "1"
            env["PYTHONUNBUFFERED"] = "1"
            f = open(log_path, "wb")
            try:
                proc = subprocess.Popen(argv, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=f,
                                        stderr=subprocess.STDOUT, start_new_session=True, env=env)
            except Exception as e:
                raise SettingsError(500, "启动任务失败: %s" % e)
            finally:
                f.close()
            meta = {"job_id": job_id, "kind": kind, "pid": proc.pid, "argv": argv,
                    "staged_file": staged_file, "started_at": _fmt_mtime(time.time()),
                    "started_ts": time.time(), "status": "running", "exit_code": None}
            self._save_meta(meta)
            self._jobs[job_id] = {"proc": proc, "meta": meta, "cancel": False}
            threading.Thread(target=self._wait_job, args=(job_id, proc), daemon=True).start()
            return {"ok": True, "job_id": job_id, "kind": kind, "pid": proc.pid}

    def _wait_job(self, job_id, proc):
        rc = proc.wait()
        with self._lock:
            j = self._jobs.get(job_id) or {}
            meta = j.get("meta") or _read_json(self._meta_path(job_id), {})
            cancelled = bool(j.get("cancel") or meta.get("cancel_requested"))
        if cancelled:
            status = "cancelled"
        elif rc == 0:
            status = "done"
        elif rc == 3:
            status = "gate_failed"
        else:
            status = "failed"
        meta.update({"status": status, "exit_code": rc, "finished_ts": time.time(),
                     "finished_at": _fmt_mtime(time.time())})
        log_text = self._read_log(job_id, 0, LOG_LIMIT)[0]
        meta["conclusion"] = self._conclusion(meta, log_text)
        self._save_meta(meta)
        with self._lock:
            if job_id in self._jobs:
                self._jobs[job_id]["meta"] = meta

    def candidates(self):
        from tools.candidate_validation import board_ready
        return {'ok': True, 'candidates': candidates.summaries(),
                'read_only': self._competition_check(), 'board_ready': board_ready(),
                'current_files': sorted(name for name, path in candidates._production(
                    candidates.Path(candidates.MODELS), candidates.Path(candidates.CLASSES_JSON)).items()
                    if path.exists())}

    def candidate_classes(self, cid):
        return {'ok': True, **candidates.details(cid)}

    def save_candidate_classes(self, cid, body):
        self._require_write()
        return {'ok': True, **candidates.review(cid, body.get('classes'))}

    def approve(self, body):
        self._require_write()
        if body.get('confirm_diff') is not True:
            raise SettingsError(400, '请确认已核对类别差异')
        reviewer = _as_str(body.get('approved_by', '本地操作员'), 'approved_by', allow_empty=False)
        return {'ok': True, **candidates.review(body.get('id'), approve=True, reviewer=reviewer,
                                               revision=body.get('revision'))}

    def import_candidate(self, headers, stream):
        self._require_write()
        from tools.candidate_import import import_candidate, MAX_ZIP
        try:
            remaining = int(headers.get('Content-Length', ''))
        except ValueError as exc:
            raise SettingsError(400, '缺少有效的 Content-Length') from exc
        if not 0 < remaining <= MAX_ZIP:
            raise SettingsError(400, 'ZIP 大小超出限制')
        with tempfile.TemporaryFile() as archive:
            while remaining:
                self._require_write()
                block = stream.read(min(CHUNK, remaining))
                if not block:
                    raise SettingsError(400, 'ZIP 上传不完整')
                archive.write(block)
                remaining -= len(block)
            archive.seek(0)
            path = import_candidate(archive)
        state = candidates.read(path / 'state.json')
        return {'ok': True, 'id': path.name, 'stage': state['stage']}

    def dataset(self):
        from tools import model_dataset as ds
        return {'ok': True, **ds.stats(), 'recordings': [p.name for p in ds.recordings()]}

    def preview_dataset(self, recording, svc, cid=None):
        self._require_write()
        from tools import model_dataset as ds
        import cv2
        if recording:
            path = next((p for p in ds.recordings() if p.name == recording), None)
            if path is None:
                raise SettingsError(404, '记录已不存在，请刷新列表')
            frame = cv2.imread(str(path))
        else:
            frame = svc.get_latest_raw_frame()
            if frame is None:
                frames = svc.get_fresh_frames(1, 2.0)
                frame = frames[0] if frames else None
        if cid:
            from vision.yolo_engine import YoloEngine
            with candidates.mutation():
                path = candidates.candidate(cid)
                names = candidates.read(path / 'meta.json')['names']
                engine = YoloEngine(model_path=str(path / 'model.onnx'), class_names=names, backend='onnx')
                jpg, preview = ds.preview(frame, engine)
        else:
            with svc._detect_lock:
                self._require_write()
                jpg, preview = ds.preview(frame, getattr(svc.detector, 'engine', None))
        with self._lock:
            token = os.urandom(16).hex()
            self._capture = (token, jpg, preview['names'], preview['targets'])
        return {'ok': True, 'capture_id': token, **preview}

    def save_dataset(self, body):
        self._require_write()
        from tools import model_dataset as ds
        with self._lock:
            if self._capture is None or body.get('capture_id') != self._capture[0]:
                raise SettingsError(409, '预览已更新，请重新取帧')
            _, jpg, names, targets = self._capture
            name = ds.save(body.get('kind'), jpg, names, targets, body.get('labels'))
        return {'ok': True, 'file': name}

    def validate(self, cid, force=False):
        self._require_write()
        from tools.candidate_validation import board_ready
        if type(force) is not bool:
            raise SettingsError(400, 'force 必须为布尔值')
        path = candidates.candidate(cid)
        state = candidates.read(path / 'state.json')
        if state['stage'] not in ('approved', 'validated'):
            raise SettingsError(409, '请先完成类别审批')
        if not (path / 'model.bin').is_file():
            raise SettingsError(409, '缺少 .bin，请完整转换或导入候选包')
        if not board_ready():
            raise SettingsError(409, '需在 RDK X5 上运行')
        cmd = [sys.executable, '-u', self._cmd(), '--validate', cid]
        if force:
            cmd.append('--force')
        return self._start_job('validate', cmd)

    def promote(self, cid):
        self._require_write()
        return {'ok': True, **candidates.promote_candidate(candidates.candidate(cid))}

    def rollback(self, bid):
        self._require_write()
        return {'ok': True, **candidates.rollback(bid)}

    def backups(self):
        return {'ok': True, 'backups': candidates.backups()}

    def delete_candidate(self, cid):
        self._require_write()
        candidates.delete(cid)
        return {'ok': True}

    def start_convert(self, body):
        self._require_write()
        if not isinstance(body, dict):
            raise SettingsError(400, "请求体必须是 JSON 对象")
        unknown = set(body) - CONVERT_KEYS
        if unknown:
            raise SettingsError(400, "不认识的选项: %s" % ", ".join(sorted(unknown)))

        staged = _as_str(body.get("staged", ""), "staged", allow_empty=False)
        base = os.path.basename(staged.replace("\\", "/"))
        if base != staged or not base.lower().endswith(".pt"):
            raise SettingsError(400, "staged 必须是暂存区里的 .pt 文件名")
        pt = os.path.join(STAGE_DIR, base)
        if not os.path.isfile(pt):
            raise SettingsError(404, "暂存文件不存在: %s" % base)

        mode = body.get("mode", "full")
        if mode not in ("full", "onnx"):
            raise SettingsError(400, "mode 只能是 full / onnx")
        cal_type = body.get("cal_type", "") or ""
        if cal_type and cal_type not in ALLOWED_CAL_TYPES:
            raise SettingsError(400, "cal_type 只能是 default / max / kl / mix")
        for k in ("per_channel", "int16", "no_sync_classes", "dry_run", "force"):
            if k in body and not isinstance(body[k], bool):
                raise SettingsError(400, "%s 必须是布尔值" % k)

        calib = _as_str(body.get("calib", "") or "", "calib", allow_empty=True)
        if calib:
            root_real = os.path.realpath(ROOT)
            p = os.path.realpath(os.path.join(root_real, calib))
            try:
                inside = os.path.commonpath([root_real, p]) == root_real
            except ValueError:
                inside = False
            if not inside:
                raise SettingsError(400, "calib 目录必须在工程根内")
            if not os.path.isdir(p):
                raise SettingsError(400, "calib 目录不存在: %s" % calib)
            calib = p

        name = _as_str(body.get("name", "") or "", "name", allow_empty=True, maxlen=64)
        if name and (name in (".", "..") or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}", name)):
            raise SettingsError(400, "name 只能以字母/数字/下划线开头, 且只含字母数字 . _ -")

        argv = [sys.executable, "-u", self._cmd(), pt, "--candidate-only"]
        if mode == "onnx":
            argv.append("--onnx-only")
        if cal_type:
            argv += ["--cal-type", cal_type]
        if body.get("per_channel"):
            argv.append("--per-channel")
        if body.get("int16"):
            argv.append("--int16")
        if calib:
            argv += ["--calib", calib]
        if name:
            argv += ["--name", name]
        if body.get("no_sync_classes"):
            argv.append("--no-sync-classes")
        if body.get("dry_run"):
            argv.append("--dry-run")
        if body.get("force"):
            argv.append("--force")
        return self._start_job("convert", argv, staged_file=pt)

    def cancel(self, job_id=""):
        self._require_write()
        meta = None
        if job_id:
            meta = (self._jobs.get(job_id) or {}).get("meta") or \
                _read_json(self._meta_path(job_id), None)
        if not isinstance(meta, dict):
            meta = self._running_job()
        if not isinstance(meta, dict) or meta.get("status") != "running":
            raise SettingsError(409, "没有正在运行的任务")
        pid = meta.get("pid")
        with self._lock:
            if meta["job_id"] in self._jobs:
                self._jobs[meta["job_id"]]["cancel"] = True
        meta["cancel_requested"] = True
        try:
            self._save_meta(meta)
        except Exception:
            pass
        try:
            os.killpg(os.getpgid(int(pid)), signal.SIGTERM)
        except Exception:
            try:
                os.kill(int(pid), signal.SIGTERM)
            except Exception:
                pass

        def _force():
            time.sleep(3)
            if _pid_alive(pid):
                try:
                    os.killpg(os.getpgid(int(pid)), signal.SIGKILL)
                except Exception:
                    pass
        threading.Thread(target=_force, daemon=True).start()
        return {"ok": True, "job_id": meta["job_id"], "cancelled": True}

    def _read_log(self, job_id, since, limit=DELTA_LIMIT):
        p = self._log_path(job_id)
        try:
            size = os.path.getsize(p)
        except OSError:
            return "", 0
        if since > size:
            since = 0
        try:
            with open(p, "rb") as f:
                if since:
                    f.seek(since)
                data = f.read(limit)
                next_off = since + len(data)
        except OSError:
            return "", since
        return ANSI_RE.sub("", data.decode("utf-8", errors="ignore")), next_off

    def state(self, job_id="", since=0):
        try:
            since = max(0, int(since))
        except (TypeError, ValueError):
            since = 0
        meta = None
        if job_id:
            meta = (self._jobs.get(job_id) or {}).get("meta") or \
                _read_json(self._meta_path(job_id), None)
        if not isinstance(meta, dict):
            metas = self._all_metas()
            meta = metas[0] if metas else None
        if not isinstance(meta, dict):
            return {"ok": True, "job_id": None, "status": "idle", "log": "", "next_offset": 0,
                    "progress": {"step": None, "total": None, "percent": 0, "text": ""},
                    "conclusion": None, "elapsed_s": None}
        jid = meta["job_id"]
        with self._lock:
            if jid in self._jobs:
                meta = self._jobs[jid]["meta"]
        full = self._read_log(jid, 0, LOG_LIMIT)[0]
        delta, next_off = self._read_log(jid, since)
        status = meta.get("status", "failed")
        elapsed = None
        if meta.get("started_ts"):
            end = meta.get("finished_ts") or time.time()
            elapsed = max(0.0, end - meta["started_ts"])
        conclusion = meta.get("conclusion")
        if status != "running" and conclusion is None:
            conclusion = self._conclusion(meta, full)
        return {"ok": True, "job_id": jid, "kind": meta.get("kind"), "status": status,
                "exit_code": meta.get("exit_code"), "started_at": meta.get("started_at"),
                "elapsed_s": round(elapsed, 1) if elapsed is not None else None,
                "progress": parse_progress(full), "log": delta,
                "next_offset": next_off, "conclusion": conclusion}

    def _conclusion(self, meta, log_text):
        status = meta.get("status")
        lines = (log_text or "").splitlines()
        if status == "cancelled":
            return {"kind": "cancelled", "summary": "任务已取消"}
        if meta.get('kind') == 'validate':
            return {'kind': status, 'summary': '板端验证通过，下一步：上线' if status == 'done'
                    else '板端验证未通过', 'lines': lines[-20:]}
        if status == "gate_failed":
            picked = [l for l in lines if ("不通过" in l or "余弦" in l or "一致率" in l or "门禁" in l)]
            return {"kind": "gate_failed",
                    "summary": "门禁不通过, 未部署 (vision/models 未改动)",
                    "lines": picked[-20:] or lines[-20:]}
        if status == "failed":
            return {"kind": "failed", "summary": "转换失败 (退出码 %s)" % meta.get("exit_code"),
                    "lines": lines[-40:]}
        generated = [line for line in lines if '候选已生成' in line]
        if generated:
            clean = ANSI_RE.sub('', generated[-1]).strip()
            return {'kind': 'done', 'summary': clean}
        deployed, archived = [], []
        for line in lines:
            m = re.match(r"^\s*->\s+(.+?)\s*$", line)
            if m:
                deployed.append(m.group(1))
            m = re.search(r"旧模型移到 models/old/:\s*(.+?)\s*$", line)
            if m:
                archived.append(m.group(1))
        dry = any("--dry-run" in str(a) for a in (meta.get("argv") or []))
        return {"kind": "done", "summary": "dry-run 完成, 未部署" if dry else "已部署",
                "deployed": deployed, "archived": archived,
                "missing_meta": self._missing_meta(),
                "restart_hint": ("比赛程序下次启动时加载新模型; 调试台自身的视觉服务仍是旧模型, "
                                 "要在调试台里看新模型效果需重启调试台 (./is.sh restart), 不会自动重启。")}

    def _missing_meta(self):
        data = _read_json(CLASSES_JSON, {})
        out = []
        classes = data.get("classes") if isinstance(data, dict) else None
        if not isinstance(classes, list):
            return out
        for c in classes:
            if not isinstance(c, dict):
                continue
            miss = []
            if not c.get("shape_cn"):
                miss.append("shape_cn")
            if c.get("height_mm") in (None, ""):
                miss.append("height_mm")
            if miss:
                out.append({"id": c.get("id"), "name": c.get("name") or "", "missing": miss})
        return out

    # ------------------------------------------------------------ 卡片 D: 当前模型
    def current(self):
        cur = None
        try:
            tools_dir = os.path.join(ROOT, "tools")
            if tools_dir not in sys.path:
                sys.path.insert(0, tools_dir)
            import convert_model as _cm
            cur = _cm.current_model_path()
        except Exception:
            cur = None

        def _list(d):
            out = []
            try:
                for n in sorted(os.listdir(d)):
                    p = os.path.join(d, n)
                    if os.path.isfile(p):
                        out.append(_file_info(p))
            except OSError:
                pass
            return out

        data = _read_json(CLASSES_JSON, {})
        classes = data.get("classes") if isinstance(data, dict) else None
        return {"ok": True, "current": cur, "models": _list(MODELS_DIR), "old": _list(OLD_DIR),
                "classes": {"count": len(classes) if isinstance(classes, list) else 0,
                            "missing_meta": self._missing_meta()}}
