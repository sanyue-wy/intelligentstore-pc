#!/usr/bin/env python3
"""
视觉调试工具 (RDK X5 上直接运行, 无需显示器: 用笔记本浏览器打开网页即可)

    python3 tools/vision_tool.py web                 # 网页调试台 http://<板子IP>:8090
    python3 tools/vision_tool.py check               # 自检 + 实拍 3 次 scan, 打印每件结果
    python3 tools/vision_tool.py check --images DIR  # 对图片目录逐张识别 (PC/板子都可), 标注图存 /tmp/vision_check
    python3 tools/vision_tool.py capture --out dataset/raw --interval 1   # 采集训练/校准图片
    python3 tools/vision_tool.py bench               # 推理测速
    python3 tools/vision_tool.py regress             # 回归集: 换模型后重跑归档的问题画面, 对比结果

通用参数: --camera uvc|hikrobot|replay|synthetic  --replay DIR  (临时覆盖 vision_config.json)

网页调试台功能 (python3 tools/vision_tool.py web [--arm]):
    * 实时标注画面 (MJPEG), 帧率 / 推理耗时 / 自检问题
    * [Scan] 按比赛方式做一次多帧融合识别;  [Snap] 保存原图 (训练数据、量化校准图)
    * 点击画面: 像素对应的机械臂坐标 + HSV 值
    * 点哪去哪 (--arm): 机械臂开到点击位置上方停住 0.8s 再取消 (不下潜不夹取), 肉眼验标定
    * 托盘: 白色区域或 HSV 黑线自动定位 + 托盘坐标系 (内框尺寸/外沿/参考点/机械臂轴向), 叠加显示检测结果
    * 畸变: 棋盘格逐张拍摄 + 计算内参; 或用托盘直边估计畸变; 可切换去畸变画面对比
    * 托盘/标定: 托盘定位 + 画面点选标定/参考点 (--arm 时自动读取机械臂坐标) + 折叠手动 ROI
    * 相机: 曝光/增益/白平衡滑块实时生效, 一键写回 vision_config.json
    * 颜色: 点选各色货物采样, 自动生成 classes.json 的 HSV 区间 (换灯光后 1 分钟重标)
    * 大屏: 按最近一次识别渲染比赛大屏画面 (与装置屏一致)
    * 复盘: 浏览每轮比赛报告 (每件结果/截图/识别画面/流程), 识别错的画面一键归档到回归集
比赛程序运行时 (执行页 :8088 在跑) 拒绝启动, 避免遥控嫌疑和抢相机/串口; --force 强制。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

# RDK X5 容器的 OpenCL 上下文不可用, 畸变页「一键校正」走 undistortPoints 会无限挂起
# (见 vision/__init__.py)。必须在 import cv2 前关掉。
os.environ.setdefault("OPENCV_OPENCL_RUNTIME", "disabled")

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from webui.white_map import WhiteMapHTTP, sample_color, validate_samples, validate_base_domain  # noqa: E402

import logging  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("vision_tool")


def build_service(args, continuous=True):
    if args.camera:
        os.environ["IS_CAM_TYPE"] = args.camera
    if args.replay:
        os.environ["IS_CAM_REPLAY"] = args.replay
    if args.model:
        os.environ["IS_YOLO_MODEL"] = os.path.abspath(args.model)
    from vision import create_vision_service
    svc = create_vision_service(backend=args.backend or None, continuous_detect=continuous)
    svc.set_camera_source(use_synthetic=(args.camera == "synthetic"))
    svc.start()
    return svc


def t2d(t):
    # A1: 多带 shape 与 diagnostics —— 调试台靠 color_conflict 把冲突目标标红并给三个按钮。
    return {"id": t.target_id, "label": t.label, "class": t.class_name, "color": t.color,
            "conf": round(t.confidence, 3), "u": t.u_pixel, "v": t.v_pixel,
            "x_mm": t.x_mm, "y_mm": t.y_mm, "hits": t.hits, "category": t.category,
            "shape": getattr(t, "shape", ""),
            "auto_pick_allowed": getattr(t, "auto_pick_allowed", True),
            "auto_pick_reason": getattr(t, "auto_pick_reason", ""),
            "diag": dict(getattr(t, "diagnostics", None) or {}),
            "angle": t.angle_deg}


def print_targets(ts):
    if not ts:
        print("  (无目标)")
    for t in ts:
        print(f"  #{t.target_id:<2} {t.label or t.color:<12} cls={t.class_name or '-':<16} "
              f"color={t.color:<10} conf={t.confidence:.2f} px=({t.u_pixel:6.1f},{t.v_pixel:6.1f}) "
              f"mm=({t.x_mm:7.1f},{t.y_mm:7.1f}) hits={t.hits}")


# ============================================================================== check
def cmd_check(args):
    if args.images:
        from vision.calibration import CoordinateCalibrator
        from vision.yolo_detector import YoloWorkpieceDetector
        det = YoloWorkpieceDetector(CoordinateCalibrator())
        print(det.engine.describe() if det.using_yolo else "YOLO 不可用, HSV 检测")
        os.makedirs("/tmp/vision_check", exist_ok=True)
        files = sorted(f for f in glob.glob(os.path.join(args.images, "*"))
                       if f.lower().endswith((".jpg", ".jpeg", ".png", ".bmp")))
        for f in files:
            img = cv2.imread(f)
            if img is None:
                continue
            t0 = time.perf_counter()
            ts = det.detect(img)
            ms = (time.perf_counter() - t0) * 1e3
            print(f"{os.path.basename(f)}: {len(ts)} 件 {ms:.0f} ms | {det.engine.describe()} | 过滤 {det.rejected}")
            print_targets(ts)
            cv2.imwrite(os.path.join("/tmp/vision_check", os.path.basename(f)), det.annotate(img, ts))
        print("标注图: /tmp/vision_check")
        return
    svc = build_service(args, continuous=False)
    try:
        rep = svc.self_check()
        print(json.dumps(rep, ensure_ascii=False, indent=2, default=str))
        for i in range(args.n):
            ts, _ = svc.scan()
            print(f"scan {i + 1}: {svc.last_scan}")
            print_targets(ts)
    finally:
        svc.stop()


# ============================================================================== capture
def cmd_capture(args):
    svc = build_service(args, continuous=False)
    os.makedirs(args.out, exist_ok=True)
    n = 0
    try:
        print(f"采集到 {args.out}, 每 {args.interval}s 一张, 共 {args.count} 张 (Ctrl+C 结束)。"
              f"建议: 每次换货物摆放/数量/角度, 覆盖托盘各区域与现场灯光")
        while n < args.count:
            fr = svc.get_fresh_frames(1, 3.0)
            if fr:
                p = os.path.join(args.out, time.strftime("%Y%m%d_%H%M%S") + f"_{n:04d}.jpg")
                cv2.imwrite(p, fr[0], [cv2.IMWRITE_JPEG_QUALITY, 95])
                n += 1
                print(f"  [{n}] {p}")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    finally:
        svc.stop()


# ============================================================================== bench
def cmd_bench(args):
    svc = build_service(args, continuous=False)
    try:
        fr = svc.get_fresh_frames(1, 5.0)
        if not fr:
            print("无图像")
            return
        det = svc.detector
        eng = getattr(det, "engine", None)
        for _ in range(3):
            det.detect(fr[0])
        ts = []
        for _ in range(args.n):
            t0 = time.perf_counter()
            if eng is not None and eng.is_ready:
                eng.infer(fr[0])
            ts.append((time.perf_counter() - t0) * 1e3)
        print(f"纯推理: 平均 {np.mean(ts):.1f} ms, P95 {np.percentile(ts, 95):.1f} ms | "
              f"{eng.describe() if eng else 'HSV'}")
        t0 = time.perf_counter()
        for _ in range(3):
            svc.scan()
        print(f"scan() 平均 {(time.perf_counter() - t0) / 3 * 1e3:.0f} ms (含取 {svc.cfg.scan['frames']} 帧 + 融合 + 精定位)")
    finally:
        svc.stop()


# ============================================================================== regress
def cmd_regress(args):
    """
    回归集对比: dataset/regression/ 里每张图 (从复盘页归档的识别出错/可疑画面) 用当前模型重新识别,
    与归档时的结果并排打印; 差异行标黄。换模型 (./convert.sh) 后跑一遍, 确认老问题修好、没有新问题。
    """
    from vision.calibration import CoordinateCalibrator
    from vision.yolo_detector import YoloWorkpieceDetector
    from tools.model_dataset import compare, detection_rows, images, targets
    det = YoloWorkpieceDetector(CoordinateCalibrator())
    print(det.engine.describe() if det.using_yolo else "YOLO 不可用, HSV 检测")
    files = images(args.dir)
    if not files:
        print(f"{args.dir} 里没有图片 (在调试台「复盘」页点「归档」添加)")
        return
    out = os.path.join(args.dir, "_latest")
    os.makedirs(out, exist_ok=True)
    changed = 0
    for f in files:
        img = cv2.imread(str(f))
        if img is None:
            continue
        if f.with_suffix('.txt').is_file() and det.using_yolo:
            expected = targets(f, det.engine.class_names)
            detected = detection_rows(img, det.engine.infer(img))
            hit, same = compare(expected, detected)
            changed += not same
            print(f'{f.name}  类别正确 {hit}/{len(expected)}')
            continue
        ts = det.detect(img)
        new = sorted(t.label for t in ts)
        old = []
        jp = os.path.splitext(f)[0] + ".json"
        if os.path.exists(jp):
            with open(jp, encoding="utf-8") as fh:
                meta = json.load(fh)
            old = sorted(x.get("label", "") for x in meta.get("targets", []))
            note = meta.get("note", "")
        else:
            note = ""
        diff = old != new
        changed += diff
        c = "\033[1;33m" if diff else ""
        print(f"{c}{os.path.basename(f)}  {note}\n   归档时: {old}\n   现在:   {new}\033[0m")
        cv2.imwrite(os.path.join(out, os.path.basename(f)), det.annotate(img, ts))
    print(f"\n{len(files)} 张, {changed} 张结果有变化。标注图: {out}")


# ============================================================================== web
MAX_JSON_BODY = 64 * 1024
OFFICIAL_NO_MOCK = True


class _RequestBodyError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


HTML = r"""<!doctype html><html><head><meta charset="utf-8"><title>智能分拣调试台 · 视觉</title><link rel="stylesheet" href="/static/app.css"><script src="/static/screen_grid.js"></script>
<style>body{font-family:"Microsoft YaHei",sans-serif;background:#1e1e24;color:#ddd;margin:0;display:flex}
#l{padding:8px}#r{padding:8px;flex:1;font-size:13px;max-width:560px}img{border:1px solid #555}#v{cursor:crosshair}
button{margin:2px;padding:6px 10px;background:#335;color:#fff;border:0;border-radius:4px;cursor:pointer}
button.on{background:#a60}table{border-collapse:collapse}td,th{border:1px solid #444;padding:2px 5px}
pre{white-space:pre-wrap;background:#111;padding:6px;max-height:200px;overflow:auto}.bad{color:#f66}.ok{color:#3d8}.hint{color:#fa4}
.tabs button{background:#223}.tabs button.on{background:#a60}.pane{display:none}.pane.on{display:block}.dim{opacity:.6}
.wbmap-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;margin:8px 0}.wbmap-grid label{display:flex;align-items:center;justify-content:space-between;gap:4px}.wbmap-grid input{width:70px;min-width:0}#wbmap summary{cursor:pointer;padding:6px 0}#wbmap button:disabled{opacity:.5;cursor:wait}#wbmap input:focus-visible,#wbmap button:focus-visible{outline:2px solid #fa4;outline-offset:2px}@media(max-width:650px){.wbmap-grid{grid-template-columns:1fr}}
input[type=range]{width:220px}#msg{color:#fb3;min-height:18px}.thumb{width:160px;cursor:pointer}.screen-box img{border:0}#p_scr .screen-box{min-width:640px}</style></head>
<body><style>.isnav{position:fixed;top:0;left:0;right:0;height:36px;background:#12161e;display:flex;align-items:center;gap:4px;padding:0 10px;z-index:999;border-bottom:1px solid #2a3444;font-family:"Microsoft YaHei",sans-serif}.isnav a{color:#9aa7b8;text-decoration:none;padding:7px 12px;border-radius:6px;font-size:14px}.isnav a:hover{background:#26303f;color:#fff}.isnav a.on{background:#2f6fdf;color:#fff}.isnav .sp{flex:1}.isnav .bdg{font-size:12px;color:#8fa6c6;border:1px solid #34435c;border-radius:10px;padding:2px 8px}body{padding-top:40px}</style><div class="isnav"><span style="color:#fff;font-weight:700;margin-right:10px">智能分拣调试台</span><a href="/" class="on">视觉调试</a><a href="/flow">流程调试</a><a href="/comm">通讯调试</a><a href="/run">完整调试</a><a href="/settings">设置</a><span class="sp"></span><span class="bdg">调试模式 · 非比赛</span><a href="/screen" target="_blank">大屏预览</a></div><div id="l"><img id="v" src="/stream"><br>
<button onclick="scan()">Scan (比赛同款)</button><button onclick="snap()">Snap 存原图</button><a href="/doc/调参验收手册.pdf" target="_blank" style="color:#8cf;margin-left:8px">调参手册</a>
置信度 <input type="range" min="5" max="95" value="40" id="conf" oninput="setconf(this.value)" style="width:120px"> <span id="cv">0.40</span>
<div><label><input type="checkbox" id="rejectv" disabled onchange="diagset()"> 显示过滤前</label>
<label title="仅当前调试会话生效，不改 ROI 过滤规则；关闭后用于 A/B 对比。比赛模式禁止修改。"><input type="checkbox" id="maskv" disabled onchange="diagset()"> 启用推理掩膜</label></div>
<div class="dim">预览与 Scan 共用；过滤框/原因仅显示最近一帧，不是 Scan 累计过滤列表。</div>
<div id="roi_status"></div><div id="diag_status" class="hint"></div>
<div id="msg"></div><div id="tb"></div></div>
<div id="r"><div class="tabs"><button onclick="tab('st')" id="t_st" class="on">状态</button><button onclick="tab('tray')" id="t_tray">托盘/标定</button><button onclick="tab('dist')" id="t_dist">畸变</button>
<button onclick="tab('cam')" id="t_cam">相机</button><button onclick="tab('col')" id="t_col">颜色</button>
<button onclick="tab('scr')" id="t_scr">大屏</button><button onclick="tab('run')" id="t_run">复盘</button></div>
<div class="pane on" id="p_st"><pre id="st"></pre>
 <b>点击画面</b>: 显示像素对应的机械臂坐标。<span id="gotobox"><br><label><input type="checkbox" id="goto"> 点哪去哪: 机械臂开到点击位置上方停住 (不夹取), 用来验标定</label>
 抓取高 <input type="number" id="gh" value="0" min="0" max="150" step="1" style="width:52px"> mm
 <span class="dim">(0 = 按托盘底面算; 点货物顶面时填实际抓取高度, 例如 30mm 货 × 0.6 = 18, 用来验高度投影)</span></span></div>
<div class="pane" id="p_tray"><p>托盘坐标系: 原点 = 画面左上方的内框角, +x 沿画面向右, +y 沿画面向下。画面里绿框 = 检测到的定位边界 (红 = 本帧没检测到), 青框 = 推算的内框, 红/绿箭头 = 托盘 +x/+y, 紫叉 = 参考点。</p>
 <label><input type="checkbox" id="tr_en"> 启用托盘模式</label> <label><input type="checkbox" id="tr_roi"> 托盘内框自动作 ROI</label>
 <label>定位方式 <select id="tr_loc"><option value="white_region">白色区域轮廓</option><option value="hsv_black_line">HSV 黑色定位线</option></select></label><br>
 内框 W (左右) <input id="tr_w" size="5"> mm  H (上下) <input id="tr_h" size="5"> mm<br>
 外沿 rim <input id="tr_rim" size="4"> mm (白色外边界到内框)  壁高 <input id="tr_rh" size="4"> mm
 镜头高 <input id="tr_ch" size="5"> mm (镜头光心到托盘底面的垂直高度; 和反算值差得多会报警)<br>
 机械臂 +X = <select id="tr_ax"><option>tray_x</option><option>-tray_x</option><option>tray_y</option><option>-tray_y</option></select>
 机械臂 +Y = <select id="tr_ay"><option>tray_y</option><option>-tray_y</option><option>tray_x</option><option>-tray_x</option></select> (≥2 个参考点时自动求, 此项忽略)<br>
 <div style="border:1px solid #444;padding:6px;margin:6px 0"><b>画面点选标定</b> <button id="bc" onclick="mode('calib')">标定模式</button><span id="extra"></span>
 <p style="margin:4px 0">标定: 托盘内均匀放 9 个标记, 逐个点击并输入机械臂坐标 (--arm 时自动读取当前位置)。</p><b>标定点</b><div id="cp"></div></div>
 <b>参考点</b> (托盘坐标 → 机械臂坐标; 也可用上方『画面点选标定』点击画面添加):<div id="tr_refs"></div>
 托盘 x,y <input id="tr_rt" size="9" placeholder="20,30"> 机械臂 x,y <input id="tr_rr" size="9" placeholder="150,-20"> <button onclick="trref()">加参考点</button><br>
 <button onclick="trsave()">保存并应用</button><button onclick="trdet()">重新检测托盘</button><button onclick="trverify()">确认当前定位基准</button><button onclick="trk1(false)">用托盘直边估计畸变</button><button onclick="trk1(true)">估计并写入</button>
 <p><b>固定托盘 (托盘不动时推荐)</b>: 点「点四角」, 在画面上依次点托盘<b>内框底面</b>的四个角 (顺序随意), 点满 4 个自动保存, 之后不再自动检测托盘。
 相机斜着看时托盘是梯形, 必须点四角 (矩形 x,y,w,h 只适合正对)。青框应贴住内框, 红/绿箭头从左上内角出发。</p>
 <label><input type="checkbox" id="fx_snap" checked> 自动吸附到当前定位边界 (白色外沿或黑线, 按壁顶高度计算)</label> 不吸附时点的是 <select id="fx_z"><option value="0">底面内角</option><option value="rim">壁顶内沿</option></select>
 <button id="bfx" onclick="mode('corners')">点四角</button><button onclick="fxoff()">取消固定 (恢复自动检测)</button> <span id="fxst"></span><br>
 透视 <select id="tr_ps"><option value="auto">auto (按相机位姿, 斜看也准)</option><option value="off">off (旧公式)</option></select>
 焦距 <input id="tr_f" size="5" placeholder="自动"> px (一般留空)
 <pre id="trst"></pre>
 <details id="roi_details" style="margin-top:8px"><summary>手动 ROI（仅关闭『托盘内框自动作 ROI』时使用）</summary>
 <button id="br" onclick="mode('roi')">ROI 模式</button><span id="extra_roi"></span>
 <p>ROI: 依次点击托盘轮廓。</p>
 </details></div>
<div class="pane" id="p_dist"><p><b>一键校正 (推荐)</b>: <a href="/calib_board.pdf" target="_blank" style="color:#8cf">下载打印纸</a> (A4 棋盘格, 打印缩放无所谓), 平铺在托盘上 (尽量盖满托盘, 压平, 别反光) → 点「一键校正」, 几秒后自动写入并切到去畸变画面, 托盘边/格子线应变直。
 想更准: 把纸挪到画面另一侧/角落, 点「再拍一张叠加」(2~3 张就够)。不满意点「撤销」。</p>
 <button onclick="done(false)">一键校正</button><button onclick="done(true)">再拍一张叠加</button><button onclick="dundo()">撤销 (恢复上一次内参)</button><pre id="dost"></pre>
<details><summary>完整棋盘格标定 (一般不需要)</summary><p>棋盘格贴在硬板上, 每次换位置/倾角点「拍一张」(检测到角点才保存, 画面上出现橙点), 覆盖画面四角, 15~25 张后「计算内参」。</p>
 内角点 列 <input id="ch_c" size="2" value="9"> 行 <input id="ch_r" size="2" value="6"> 方格 <input id="ch_s" size="3" value="20"> mm<br>
 <button onclick="chsnap()">拍一张</button><button onclick="chsolve()">计算内参并写入</button><button onclick="chclear()">清空图片</button>
 <pre id="chst"></pre></details>
 <label><input type="checkbox" id="undv" onchange="post('/api/view',{undist:this.checked})"> 画面显示去畸变结果 (直线应变直)</label>
 <label title="只读预览: 送 YOLO 的那张副本 (掩膜外已涂黑/填均值)。比赛模式强制关闭。"><input type="checkbox" id="infv" onchange="post('/api/view',{infer:this.checked})"> 推理输入图预览 (非比赛)</label></div>
<div class="pane" id="p_cam"><p>曝光、增益和相机白平衡会改变成像。固定现场光线后再保存。</p><p class="dim">每行“发送”只应用该项、不保存；需要持久保存请用下方按钮。改曝光/增益/白平衡后需重新做颜色标定（成像指纹会变）。</p>
 <p class="dim">曝光输入为请求值；实际曝光见结果 actual_exposure_us，驱动限制时使用回读值。</p>
 <div id="exp_row" style="display:flex;align-items:center;gap:6px;margin:4px 0"><label style="width:66px;flex-shrink:0;white-space:nowrap">曝光 us</label><input type="range" id="exp" min="100" max="40000" step="100" style="width:160px;flex-shrink:0" oninput="camSync('exp','range')"><input type="number" id="expn" min="100" max="40000" step="100" required aria-label="曝光时间 us" style="width:82px;flex-shrink:0" oninput="camSync('exp','number')"><button id="expbtn" type="button" style="white-space:nowrap;flex-shrink:0" onclick="camsetOne('exposure_us','exp')">发送</button><span id="expv" style="white-space:nowrap;font-size:12px"></span></div>
 <div style="margin:2px 0 6px 72px"><button type="button" id="exp_10k" onclick="expPreset(10000)">10000 us</button><button type="button" id="exp_20k" onclick="expPreset(20000)">20000 us</button> <span class="dim">适配 50Hz 市电下 100Hz 灯光闪烁；比 7800 亮约 28%，注意过曝；改曝光后需重新做颜色标定（成像指纹会变）</span></div>
 <div id="gain_row" style="display:flex;align-items:center;gap:6px;margin:4px 0"><label style="width:66px;flex-shrink:0;white-space:nowrap">增益 dB</label><input type="range" id="gain" min="0" max="24" step="0.5" style="width:160px;flex-shrink:0" oninput="camSync('gain','range')"><input type="number" id="gainn" min="0" max="24" step="0.5" required aria-label="增益 dB" style="width:82px;flex-shrink:0" oninput="camSync('gain','number')"><button id="gainbtn" type="button" style="white-space:nowrap;flex-shrink:0" onclick="camsetOne('gain_db','gain')">发送</button><span id="gainv" style="white-space:nowrap;font-size:12px"></span></div>
 <div id="gain_note" class="hint" style="margin:0 0 4px 72px"></div>
 <div id="wb_mode_row" style="display:flex;align-items:center;gap:6px;margin:6px 0"><label style="width:66px;flex-shrink:0;white-space:nowrap">WB 模式</label><select id="wb_mode" onchange="wbModeSet(false)"><option value="auto_freeze">AWB 收敛冻结（推荐）</option><option value="manual">手动色温 K</option></select><button id="btn_wb_freeze" type="button" style="white-space:nowrap;flex-shrink:0" onclick="wbFreezeNow()">立即 AWB 冻结</button><button id="btn_wb_mode_save" type="button" style="white-space:nowrap;flex-shrink:0" onclick="wbModeSet(true)">保存模式</button><span id="wb_mode_st" class="dim" style="font-size:12px"></span></div>
 <div id="wb_row" style="display:flex;align-items:center;gap:6px;margin:4px 0"><label style="width:66px;flex-shrink:0;white-space:nowrap">白平衡 K</label><input type="range" id="wb" min="2500" max="7500" step="100" style="width:160px;flex-shrink:0" oninput="camSync('wb','range')"><input type="number" id="wbn" min="2500" max="7500" step="100" required aria-label="白平衡 K" style="width:82px;flex-shrink:0" oninput="camSync('wb','number')"><button id="wbbtn" type="button" style="white-space:nowrap;flex-shrink:0" onclick="camsetOne('wb_kelvin','wb')">发送</button><span id="wbv" style="white-space:nowrap;font-size:12px"></span></div>
 <div id="wb_note" class="hint" style="margin:0 0 4px 72px"></div>
 <div id="pl_row" style="display:flex;align-items:center;gap:6px;margin:6px 0"><label style="width:66px">抗频闪</label><select id="pl_hz"><option value="0">关</option><option value="50">50Hz</option><option value="60">60Hz</option></select><button id="plbtn" type="button" onclick="plset(false)">应用</button><button id="plsavebtn" type="button" onclick="plset(true)">保存</button><span id="pl_st" class="dim"></span></div>
 <button onclick="camset(false)">应用相机设置</button><button onclick="camset(true)">应用并保存相机设置</button><button id="btn_cam_reset" type="button" onclick="camreset()">恢复驱动默认值</button><pre id="camst"></pre>
 <section id="wbmap" style="border-top:1px solid #444;margin-top:12px;padding-top:8px" aria-labelledby="wm_title">
 <b id="wm_title">白基准空间地图</b>
 <p class="dim">将空白托盘底面划为网格，冻结当前光照下的局部增益。空间地图启用时优先于全局白基准；不匹配时不回退全局。请先锁定曝光、增益、相机白平衡并完成托盘标定。</p>
 <label><input type="checkbox" id="wm_enabled"> 启用空间地图</label>
 <div class="wbmap-grid">
 <label>网格行 rows <input id="wm_rows" type="number" min="2" max="32" step="1" value="8"></label>
 <label>网格列 cols <input id="wm_cols" type="number" min="2" max="32" step="1" value="8"></label>
 <label>采集帧数 frames <input id="wm_frames" type="number" min="3" max="60" step="1" value="25"></label>
 <label>补偿强度 strength <input id="wm_strength" type="number" min="0" max="1" step="0.05" value="0.5"></label>
 </div>
 <details><summary>高级采样与增益参数</summary><div class="wbmap-grid">
 <label>S 上限 s_max <input id="wm_s_max" type="number" min="0" max="255" step="1" value="70"></label>
 <label>V 下限 v_min <input id="wm_v_min" type="number" min="0" max="255" step="1" value="150"></label>
 <label>V 上限 v_max <input id="wm_v_max" type="number" min="0" max="255" step="1" value="245"></label>
 <label>每格最少像素 min_pixels <input id="wm_min_pixels" type="number" min="1" step="1" value="40"></label>
 <label>每格有效比例 min_fraction <input id="wm_min_fraction" type="number" min="0" max="1" step="0.05" value="0.2"></label>
 <label>最少有效格覆盖率 min_valid_fraction <input id="wm_min_valid_fraction" type="number" min="0" max="1" step="0.05" value="0.75"></label>
 <label>最少有效帧比例 min_frame_fraction <input id="wm_min_frame_fraction" type="number" min="0" max="1" step="0.05" value="0.8"></label>
 <label>最大帧间波动 max_temporal_cv <input id="wm_max_temporal_cv" type="number" min="0" max="1" step="0.01" value="0.04"></label>
 <label>增益下限 gain_min <input id="wm_gain_min" type="number" min="0.5" max="1" step="0.01" value="0.85"></label>
 <label>增益上限 gain_max <input id="wm_gain_max" type="number" min="1" max="2" step="0.01" value="1.15"></label>
 </div></details>
 <button type="button" onclick="wbmapact('config',false)">应用地图参数</button><button type="button" onclick="wbmapact('config',true)">应用并保存地图参数</button>
 <p class="dim">保存参数不采集地图。修改相机、几何或网格采样参数后须重建；启用与强度不要求重建。先应用参数，再单独建立地图；日常识别不会更新地图。</p>
 <label><input type="checkbox" id="wm_empty"> 我已清空白色托盘，保持现场光源和相机固定</label><br>
 <button type="button" onclick="wbmapact('build')">建立并保存空盘地图</button><button type="button" onclick="wbmapact('load')">读取已保存地图</button><button type="button" onclick="wbmapget(false)">刷新地图状态</button>
 <pre id="wm_status" role="status" aria-live="polite">尚未读取地图状态</pre>
 <div id="wm_result" class="hint" role="status" aria-live="polite"></div>
 </section>
 <div style="border-top:1px solid #444;margin-top:12px;padding-top:8px"><b>托盘全局白基准（空间地图关闭时生效）</b>
 <p class="dim">空间地图关闭时，全局参考增益用于 HSV 颜色投票。参数应用后，下一次 Scan 更新样本数和增益。参数保存不等于空盘地图采集。</p>
 <label><input type="checkbox" id="wbmode"> 启用白基准</label><br>
 S 饱和度上限 <input type="number" id="wb_smax" min="0" max="255" step="1" style="width:58px">
 V 亮度下限 <input type="number" id="wb_vmin" min="0" max="255" step="1" style="width:58px"><br>
 有效像素至少 <input type="number" id="wb_minpix" min="1" max="50000" step="20" style="width:72px">
 增益限幅 <input type="number" id="wb_gainmin" min="0.1" max="1.9" step="0.05" style="width:58px"> ~ <input type="number" id="wb_gainmax" min="0.2" max="2" step="0.05" style="width:58px"><br>
 <div id="wb_status" class="dim" aria-live="polite">读取托盘参考状态…</div>
 <button onclick="wbset(false)">仅本次应用</button><button onclick="wbset(true)">应用并保存参考参数</button></div></div>
<div class="pane" id="p_col"><p class="hint">颜色采样与识别共用校正域。地图失配时会阻止采样；改变地图、补偿强度或相机参数后，请清空旧采样并重新标定 HSV；切换空间补偿域时须补采旧区间涉及的全部颜色，不能把未采的旧阈值标成新域。</p><p>选颜色, 点击画面里该颜色的货物 (每色 5 点以上, 不同位置), 点「生成」写入 classes.json 并立即生效。<b>支持增量补录</b>: 每次只重算本次采到的颜色, 没采到的颜色沿用上次区间; 生成成功后采样列表自动清空, 下次只补采新颜色即可。要修改某个颜色, 重新采它再生成。
<div class="dim">颜色冲突处理 (Scan 表格里「颜色冲突」列, 画面里洋红框 + 「冲突」字样): <b>按 HSV</b> = 接受 HSV 判定 (本类本次会话生效);
<b>去颜色页重新采样</b> = 跳本页并预选该类名色, 重新点几处后先「预览区间」确认覆盖, 再「生成颜色区间」; <b>本类强制颜色</b> = 把 HSV 判定的颜色写进 classes.json 该类的 color (唯一写 color 的路径, 写前备份), 之后该类不再投票。详见 vision/QUICKSTART.md。</div></p>
 <select id="cname"><option>red</option><option>orange</option><option>yellow</option><option>green</option><option>light_blue</option><option>blue</option><option>purple</option><option>white</option><option>black</option><option>gray</option></select>
 <label><input type="checkbox" id="colmode"> 采样模式</label> <button onclick="colpreview()">预览区间</button><button onclick="colsolve()">生成颜色区间</button><button onclick="colclear()">清空</button><pre id="cols"></pre>
 </div>
<div class="pane" id="p_scr"><p id="scrNote">与装置屏 (:8756) 实时一致, 每 1.2 秒自动刷新。</p><div id="scrGridWrap" style="overflow-x:auto"><div class="screen-box"><div class="screen-hdr"><span>智能分拣</span><span class="scr-meta"><span id="scrTotal">总计 0 件</span><span id="scrState" class="scr-state">待机</span></span></div><div id="scrGrid" class="screen-grid"></div></div></div><img id="scrFallback" src="/screen.png" style="width:100%;display:none"></div>
<div class="pane" id="p_run"><div id="runs"></div><div id="rundetail"></div></div>
</div>
<script>
let M='view', roi=[], ARM=false;
const $=id=>document.getElementById(id);
async function J(u,o){let r=await fetch(u,o);return r.json()}
function post(u,b){return J(u,{method:'POST',body:JSON.stringify(b||{})})}
function tab(t){for(let k of ['st','tray','dist','cam','col','scr','run']){$('p_'+k).className='pane'+(k==t?' on':'');$('t_'+k).className=k==t?'on':''}
 if(t=='cam'){camget();wbget();wbmapget(false)}if(t=='scr'){if(window.ISScreenGrid)ISScreenGrid.reset();scrget()}if(t=='run')runs();if(t=='col')collist();if(t=='tray')trget();if(t=='dist')chget()}
let TR={};
async function trget(){let d=await J('/api/tray');TR=d.cfg;$('tr_en').checked=!!d.cfg.enabled;$('tr_roi').checked=d.cfg.auto_roi!==false;
 $('tr_loc').value=d.cfg.locator||'white_region';
 $('tr_w').value=d.cfg.inner_w_mm||'';$('tr_h').value=d.cfg.inner_h_mm||'';$('tr_rim').value=d.cfg.rim_mm||0;$('tr_rh').value=d.cfg.rim_height_mm||0;$('tr_ch').value=d.cam_height_mm||0;
 $('tr_ps').value=d.cfg.perspective||'auto';$('tr_f').value=d.cfg.focal_px||'';
 $('fxst').innerText=d.cfg.fixed_px&&Object.keys(d.cfg.fixed_px).length?('已固定: '+JSON.stringify(d.cfg.fixed_px.corners||d.cfg.fixed_px)):'未固定 (自动检测)';
 let ax=d.cfg.axes||['tray_x','tray_y'];$('tr_ax').value=ax[0];$('tr_ay').value=ax[1];trrefs();$('trst').innerText=JSON.stringify(d.status,null,1)}
function trrefs(){$('tr_refs').innerHTML=(TR.ref_points||[]).map((r,i)=>`${i+1}: 托盘(${r.tray_mm}) → 机械臂(${r.robot_mm}) ${r.src||''} <a href="#" onclick="TR.ref_points.splice(${i},1);trrefs();return false">删</a>`).join('<br>')||'(无)'}
function trref(){let t=$('tr_rt').value.split(/[ ,，]+/).map(Number),r=$('tr_rr').value.split(/[ ,，]+/).map(Number);if(t.length<2||r.length<2||t.concat(r).some(isNaN)){alert('格式: x,y');return}
 TR.ref_points=(TR.ref_points||[]).concat([{tray_mm:t.slice(0,2),robot_mm:r.slice(0,2),src:'manual'}]);trrefs()}
async function trsave(){let d=await post('/api/tray',{enabled:$('tr_en').checked,auto_roi:$('tr_roi').checked,locator:$('tr_loc').value,inner_w_mm:$('tr_w').value,inner_h_mm:$('tr_h').value,rim_mm:$('tr_rim').value,
 rim_height_mm:$('tr_rh').value,cam_height_mm:$('tr_ch').value,perspective:$('tr_ps').value,focal_px:$('tr_f').value,axes:[$('tr_ax').value,$('tr_ay').value],ref_points:TR.ref_points||[]});$('trst').innerText=JSON.stringify(d,null,1)}
async function trdet(){let d=await post('/api/tray/redetect');$('trst').innerText=JSON.stringify(d,null,1)}
async function trverify(){if(!confirm('把当前多帧识别到的定位边界设为核验基准? 只在托盘已放好、画面稳定时确认。'))return;let d=await post('/api/tray/verify',{});$('trst').innerText=JSON.stringify(d,null,1);trget()}
async function trk1(save){if(save&&!confirm('用托盘直边估计的畸变覆盖当前内参? (已用棋盘格标定的话不要覆盖)'))return;let d=await post('/api/tray/k1',{save});$('trst').innerText=JSON.stringify(d,null,1)}
async function chget(){let d=await J('/api/chess');$('ch_c').value=d.cols;$('ch_r').value=d.rows;$('ch_s').value=d.square;$('undv').checked=d.view_undist;$('chst').innerText=`已拍 ${d.n} 张  当前${d.undistort?'已有':'没有'}内参`}
async function chsnap(){let d=await post('/api/chess/snap',{cols:+$('ch_c').value,rows:+$('ch_r').value,square:+$('ch_s').value});$('chst').innerText=d.ok?`已保存, 共 ${d.n} 张`:d.error}
async function chsolve(){$('chst').innerText='计算中...';let d=await post('/api/chess/solve');$('chst').innerText=JSON.stringify(d,null,1)}
async function done(add){$('dost').innerText='拍照计算中...';let d=await post('/api/dist/oneshot',{add});
 let t=d.ok?`✔ 已写入: k1=${d.k1} k2=${d.k2}, 共 ${d.views} 张\n格线拟合误差 ${d.before_px}px → ${d.after_px}px, 画面边角最大修正 ${d.max_shift_px}px`:'✘ '+(d.error||JSON.stringify(d));
 if(d.tip)t+='\n提示: '+d.tip; if(d.ok){$('undv').checked=true;t+='\n已切到去畸变画面; 托盘模式会自动重新定位托盘'}$('dost').innerText=t}
async function dundo(){if(!confirm('恢复上一次的内参?'))return;let d=await post('/api/dist/undo');$('dost').innerText=d.ok?'已恢复: '+d.source:'✘ '+d.error}
async function chclear(){if(!confirm('删除已拍的棋盘格图片?'))return;let d=await post('/api/chess/clear');chget()}
let FX=[];
async function fxoff(){if(!confirm('取消固定托盘, 恢复自动检测?'))return;let d=await post('/api/tray/fixed',{off:true});$('trst').innerText=JSON.stringify(d,null,1);trget()}
function mode(m){M=(M==m)?'view':m;roi=[];FX=[];$('bc').className=M=='calib'?'on':'';$('br').className=M=='roi'?'on':'';$('bfx').className=M=='corners'?'on':'';
 if(M=='corners')$('msg').innerText='依次点定位框的 4 个角 (顺序随意)';
 if(M=='roi'&&$('roi_details'))$('roi_details').open=true;
 $('extra').innerHTML=M=='calib'?'<button onclick="csolve()">求解并保存</button><button onclick="cclear()">清空</button>':'';
 $('extra_roi').innerHTML=M=='roi'?'<button onclick="rsave()">保存 ROI</button><button onclick="rclear()">清除 ROI</button>':'';refresh()}
$('v').onclick=async e=>{let r=$('v').getBoundingClientRect();let k=$('v').naturalWidth/r.width;
 let u=Math.round((e.clientX-r.left)*k),v=Math.round((e.clientY-r.top)*k);
 if($('colmode').checked){let d=await post('/api/color/add',{u,v,color:$('cname').value});collist();$('msg').innerText=d.ok===false?('采样被阻止：'+(d.reason||d.error)):`采样 ${$('cname').value}: H=${d.h} S=${d.s} V=${d.v} 域=${d.domain} 地图=${d.map_id||'-'}`;return}
 if(M=='calib'){let a=await J('/api/arm');let def=a.ok?(a.x_mm+','+a.y_mm):'';
  let s=prompt(`像素(${u},${v}) 对应的机械臂坐标 x,y (mm)`+(TRAYMODE?' [托盘模式: 作为参考点]':'')+(a.ok?' [已读取机械臂当前位置]':''),def);if(!s)return;
  let [x,y]=s.split(/[ ,，]+/).map(Number);await post('/api/calib/add',{u,v,x,y});refresh();return}
 if(M=='corners'){FX.push([u,v]);$('msg').innerText=`角点 ${FX.length}/4: `+JSON.stringify(FX);
  if(FX.length==4){let d=await post('/api/tray/fixed',{corners:FX,snap:$('fx_snap').checked,z:$('fx_z').value});mode('corners');
   $('msg').innerText=d.ok?('已固定托盘四角 '+(d.snap||'')+' '+((d.status.perspective||{}).msg||'')):'失败: '+d.error;$('trst').innerText=JSON.stringify(d,null,1);trget()}return}
 if(M=='roi'){roi.push([u,v]);$('msg').innerText='ROI 点: '+JSON.stringify(roi);return}
 let hh=+($('gh').value||0);
 let d=await J('/api/pixel?u='+u+'&v='+v+'&h='+hh);let hsv=await J('/api/hsv?u='+u+'&v='+v);
 $('msg').innerText=hsv.ok===false?('颜色采样不可用：'+(hsv.reason||hsv.error)):`像素(${u},${v})${hh>0?` @高${hh}mm`:''} -> 机械臂(${d.x_mm}, ${d.y_mm}) mm   HSV=(${hsv.h},${hsv.s},${hsv.v}) 域=${hsv.domain} 地图=${hsv.map_id||'-'} 原始HSV=${JSON.stringify(hsv.raw_hsv||{})}`;
 if($('goto').checked){if(!confirm(`机械臂开到 (${d.x_mm}, ${d.y_mm}) 上方? 确认周围无障碍`))return;$('msg').innerText+='  移动中...';
  let g=await post('/api/goto',{u,v,h:hh});$('msg').innerText=g.ok?`到位: 目标(${g.target}) 实际(${g.reached}) 偏差 ${g.err_mm} mm — 看夹爪是否正对货物中心`:'失败: '+g.error}}
async function scan(){$('msg').innerText='扫描中...';let d=await post('/api/scan');
 $('msg').innerText=JSON.stringify(d.stat);let h='<table><tr><th>#</th><th>名称</th><th>类别</th><th>颜色</th><th>置信</th><th>像素</th><th>mm</th><th>帧</th><th>颜色冲突</th><th>抓取状态</th></tr>';
 for(let t of d.targets){let g=t.diag||{},cf=g.color_conflict;
  h+=`<tr${cf?' style="background:#3a1030"':''}><td>${t.id}</td><td>${t.label}</td><td>${t.class}</td><td>${t.color}</td><td>${t.conf}</td><td>${t.u},${t.v}</td><td>${t.x_mm},${t.y_mm}</td><td>${t.hits}</td>`;
  h+=cf?`<td><span class=bad>HSV=${g.hsv_color} / 类名=${g.model_color}</span><br><button onclick="accHSV('${t.class}','${t.shape}','${g.model_color}','${g.hsv_color}')">按 HSV</button><button onclick="goColor('${g.model_color}')">去颜色页重新采样</button><button onclick="forceColor('${t.class}','${g.hsv_color}')">本类强制颜色</button></td>`:'<td>-</td>';
  h+=t.auto_pick_allowed===false?'<td class=bad>待确认／禁止自动抓取</td>':'<td>通过托盘归属检查</td>';
  h+='</tr>'}
 $('tb').innerHTML=h+'</table>';await wbget()}
async function accHSV(cls,shape,mc,hc){let d=await post('/api/color/accept_hsv',{class_name:cls,shape:shape,model_color:mc,hsv_color:hc});
 $('msg').innerText=d.ok?`已接受 HSV=${hc} (本类/本次会话), key=${d.key}`:('失败: '+d.error)}
function goColor(mc){tab('col');let s=$('cname');if(mc){for(let o of s.options)if(o.value==mc)s.value=mc}
 $('msg').innerText='颜色页: 点画面里该颜色的货物重新采样 (2~5 点), 再点「生成颜色区间」'}
async function forceColor(cls,c){if(!confirm(`把 ${cls} 的 color 强制写成 ${c}?\n会写 classes.json (先备份 .bak), 之后该类不再走 HSV 投票。`))return;
 let d=await post('/api/color/force_class',{class_name:cls,color:c});$('msg').innerText=d.ok?`已写入 ${d.saved}: ${cls}.color=${d.color}`:('失败: '+d.error)}
async function snap(){let d=await post('/api/snap');$('msg').innerText='已保存 '+d.path}
async function setconf(v){$('cv').innerText=(v/100).toFixed(2);await J('/api/conf?value='+(v/100))}
async function csolve(){let d=await post('/api/calib/solve');$('msg').innerText=JSON.stringify(d);refresh()}
async function cclear(){await post('/api/calib/clear');refresh()}
async function rsave(){let d=await post('/api/roi',{points:roi});$('msg').innerText=JSON.stringify(d);roi=[]}
async function rclear(){let d=await post('/api/roi',{points:[]});$('msg').innerText=JSON.stringify(d);roi=[]}
let CAM_CAPS={exposure_supported:null,gain_supported:null,wb_supported:null},CAM_ACTUAL={exp:null,wb:null},CAM_WB_MODE='manual';
function camLabel(id,req){let rs=(req===''||req==null)?'自动':req;if(id==='wb'&&CAM_WB_MODE==='auto_freeze'){let a=CAM_ACTUAL[id];return 'AWB冻结 / 实际 '+(a==null?'-':a)}if(id==='exp'||id==='wb'){let a=CAM_ACTUAL[id];return '请求 '+rs+' / 实际 '+(a==null?'-':a)}return rs}
function camApplyRange(id,rng,sliderCap){if(!rng)return;let r=$(id),n=$(id+'n');if(rng.min!=null){r.min=rng.min;n.min=rng.min}if(rng.max!=null){n.max=rng.max;r.max=sliderCap?Math.min(rng.max,sliderCap):rng.max}if(rng.step!=null){r.step=rng.step;n.step=rng.step}}
function camApplySupport(c){CAM_CAPS={exposure_supported:c.exposure_supported,gain_supported:c.gain_supported,wb_supported:c.wb_supported};if(c.wb_mode)CAM_WB_MODE=c.wb_mode;$('wb_mode').value=CAM_WB_MODE;let isFreeze=CAM_WB_MODE==='auto_freeze';let eDis=c.exposure_supported===false,gDis=c.gain_supported===false,wDis=c.wb_supported===false||isFreeze;for(let id of ['exp','expn','expbtn','exp_10k','exp_20k'])$(id).disabled=eDis;for(let id of ['gain','gainn','gainbtn'])$(id).disabled=gDis;for(let id of ['wb','wbn','wbbtn'])$(id).disabled=wDis;$('gain_row').className=gDis?'dim':'';$('wb_row').className=wDis?'dim':'';$('gain_note').innerText=gDis?'当前模组不支持手动增益（配置值保留，仅用于成像指纹）':'';$('wb_note').innerText=c.wb_supported===false?'模组不支持手动色温，请用白基准地图':(isFreeze?'AWB 收敛冻结模式：打开相机或点「立即 AWB 冻结」时先开 auto_wb=1 读帧收敛再锁 auto_wb=0，不写 wb_temperature（规避 1BCF:2281 滞回/偏青 bug）':'');$('wb_mode_st').innerText=c.auto_wb===1?'auto_wb=1':(c.auto_wb===0?'已锁定(auto_wb=0)':'');let pl=c.power_line||{},pDis=pl.supported===false;for(let id of ['pl_hz','plbtn','plsavebtn'])$(id).disabled=pDis;if(pl.value!=null)$('pl_hz').value=String(pl.value);else if(c.power_line_hz!=null)$('pl_hz').value=String(c.power_line_hz);$('pl_st').innerText=pDis?'当前模组不支持抗频闪':(pl.value!=null?'当前 '+pl.value+'Hz':'');$('btn_cam_reset').disabled=!!c.race_mode}
function camUpdateActual(d){if('actual_exposure_us' in d)CAM_ACTUAL.exp=d.actual_exposure_us;if('actual_wb_kelvin' in d)CAM_ACTUAL.wb=d.actual_wb_kelvin;$('expv').innerText=camLabel('exp',$('expn').value);$('wbv').innerText=camLabel('wb',$('wbn').value)}
async function camget(){let c=await J('/api/camera');camApplyRange('exp',c.exposure_range,100000);camApplyRange('wb',c.wb_range,0);CAM_ACTUAL.exp=c.actual_exposure_us??null;CAM_ACTUAL.wb=c.actual_wb_kelvin??null;if(c.wb_mode)CAM_WB_MODE=c.wb_mode;for(let k of [['exp','exposure_us'],['gain','gain_db'],['wb','wb_kelvin']]){let r=$(k[0]),n=$(k[0]+'n');if(c[k[1]]!=null){r.value=c[k[1]];n.value=c[k[1]];$(k[0]+'v').innerText=camLabel(k[0],c[k[1]])}else{n.value='';$(k[0]+'v').innerText=camLabel(k[0],'')}}camApplySupport(c);$('camst').innerText=JSON.stringify(c,null,1)}
async function camset(save){let body={save:!!save};if(CAM_CAPS.exposure_supported!==false&&$('expn').value!==''&&$('expn').checkValidity())body.exposure_us=Number($('expn').value);if(CAM_CAPS.gain_supported!==false&&$('gainn').value!==''&&$('gainn').checkValidity())body.gain_db=Number($('gainn').value);if(CAM_CAPS.wb_supported!==false&&CAM_WB_MODE!=='auto_freeze'&&$('wbn').value!==''&&$('wbn').checkValidity())body.wb_kelvin=Number($('wbn').value);let d=await post('/api/camera',body);camUpdateActual(d);camApplySupport(d);$('camst').innerText=JSON.stringify(d,null,1)}
function camSync(id,source){let r=$(id),n=$(id+'n');if(source==='range')n.value=r.value;else if(n.value!==''&&n.checkValidity())r.value=n.value;$(id+'v').innerText=camLabel(id,n.value)}
async function camsetOne(key,id){let n=$(id+'n');if(n.disabled)return;if(!n.value||!n.checkValidity()){n.reportValidity();return}let body={};body[key]=n.valueAsNumber;let d=await post('/api/camera',body);camUpdateActual(d);camApplySupport(d);$('camst').innerText=JSON.stringify(d,null,1)}
async function wbModeSet(save){let m=$('wb_mode').value;let d=await post('/api/camera',{wb_mode:m,save:!!save});if(d.wb_mode)CAM_WB_MODE=d.wb_mode;camUpdateActual(d);camApplySupport(d);$('wb_mode_st').innerText=(save?'已保存 ':'已切换 ')+m;$('camst').innerText=JSON.stringify(d,null,1)}
async function wbFreezeNow(){$('btn_wb_freeze').disabled=true;$('wb_mode_st').innerText='AWB 收敛中...';try{let d=await post('/api/camera/wb_freeze',{});camUpdateActual(d);camApplySupport(d);$('wb_mode_st').innerText=d.ok?('已冻结 auto_wb='+(d.auto_wb??'-')):('失败: '+(d.error||JSON.stringify(d)));$('camst').innerText=JSON.stringify(d,null,1)}finally{$('btn_wb_freeze').disabled=false}}
function expPreset(v){if($('expn').disabled)return;$('expn').value=v;camSync('exp','number');camsetOne('exposure_us','exp')}
async function plset(save){if($('pl_hz').disabled)return;let d=await post('/api/camera/power_line',{hz:Number($('pl_hz').value),save:!!save});$('pl_st').innerText=d.ok?((save?'已保存 ':'已应用 ')+d.hz+'Hz'):('失败: '+(d.error||JSON.stringify(d)));$('camst').innerText=JSON.stringify(d,null,1)}
async function camreset(){if($('btn_cam_reset').disabled)return;if(!confirm('确定将相机硬件参数恢复为驱动默认值？（不会修改 vision_config.json，重启后仍按配置重新下发）'))return;let d=await post('/api/camera/reset_defaults',{});$('camst').innerText=JSON.stringify(d,null,1)}
async function collist(){let d=await J('/api/color/list');$('cols').innerText=d.samples.map(s=>`${s.color}: H${s.h} S${s.s} V${s.v}`).join('\n')||'(无采样)'}
function colreport(d,preview){
 let hsv=d.hsv||{},bins=hsv.hue_bins||[],by={};
 bins.forEach(b=>{by[b[0]]=(by[b[0]]||[]).concat(b[1]+'-'+b[2])});
 let out=[];
 (d.stats||[]).forEach(s=>{
  let seg=(by[s.color]||[]).join(' + ')||'(无)';
  let cover=(s.covered===undefined)?'':`  覆盖 ${s.covered}/${s.n}`;
  out.push(`${s.color}: ${s.n}点  H跨度${s.h_span}°  H[${s.h_min}~${s.h_max}]  S[${s.s_min}~${s.s_max}]  V[${s.v_min}~${s.v_max}]${cover}  =>  ${seg}`);
  if(s.miss_hues&&s.miss_hues.length)out.push(`  未覆盖色相: ${s.miss_hues.join(',')}`);
 });
 if(!(d.stats||[]).length)out.push('(本次没有可统计的采样)');
 out.push('');
 out.push('更新: '+((hsv._updated||[]).join(', ')||'-')+(hsv._标定?('    '+hsv._标定):''));
 out.push('hue_bins: '+JSON.stringify(bins));
 if(hsv.white_s_max!==undefined)out.push(`white_s_max=${hsv.white_s_max}  white_v_min=${hsv.white_v_min}  black_v_max=${hsv.black_v_max}`);
 if((d.warnings||[]).length){out.push('');out.push('⚠ '+d.warnings.join('\n⚠ '))}
 out.push('');out.push(preview?'（预览，未写入 classes.json）':'（已写入 classes.json）');
 return out.join('\n');
}
async function colpreview(){let d=await post('/api/color/preview');$('cols').innerText=d.ok?colreport(d,true):('错误: '+(d.error||''));$('msg').innerText=d.ok?(d.note||'预览完成'):(d.error||'预览失败')}
async function colsolve(){
 let p=await post('/api/color/preview');
 if(!p.ok){$('cols').innerText='错误: '+(p.error||'');$('msg').innerText=p.error||'预览失败';return}
 $('cols').innerText=colreport(p,true);
 if(!confirm('以上区间将写入 classes.json，确认生成？')){$('msg').innerText='已取消，采样点还在';return}
 let d=await post('/api/color/solve');
 if(!d.ok){$('cols').innerText=colreport(p,true)+'\n写入失败: '+(d.error||'');$('msg').innerText=d.error||'写入失败';return}
 $('cols').innerText=colreport(d,false);
 $('msg').innerText=d.note||'已生成';
}
async function colclear(){await post('/api/color/clear');$('cols').innerText='';$('msg').innerText='已清空待生成采样，已保存的区间不变'}
const WM_KEYS=['rows','cols','frames','strength','s_max','v_min','v_max','min_pixels','min_fraction','min_valid_fraction','min_frame_fraction','max_temporal_cv','gain_min','gain_max'];
let WM_BUSY=false,WM_LOADED=false,WM_SETTINGS=null;
function wbmapbusy(on){WM_BUSY=on;for(const el of document.querySelectorAll('#wbmap input,#wbmap button'))el.disabled=on}
function wbmapvalues(){let b={enabled:$('wm_enabled').checked};for(const k of WM_KEYS){let el=$('wm_'+k);if(!el.checkValidity()||el.value.trim()==='')throw Error('请检查 '+k+' 的取值');b[k]=Number(el.value);if(!Number.isFinite(b[k]))throw Error(k+' 必须是有限数值')}return b}
function wbmapreason(reason){let r=String(reason||'');const hints={disabled:'空间地图已关闭；如启用旧全局白基准则使用全局补偿',map_missing:'尚无地图：锁定成像、完成托盘标定并清空托盘后建立地图',ready:'地图与当前相机、几何和采样参数匹配',camera_unavailable:'相机不可用：请检查连接并恢复图像',camera_frame_unavailable:'未收到图像：请检查相机连接',camera_controls_unlocked:'成像未锁定：为曝光、增益和白平衡设置有限数值并成功发送',camera_control_not_applied:'硬件未确认控制成功：请发送该项，查看相机是否支持手动控制',tray_calibration_required:'托盘标定无效：先完成托盘定位与标定',map_incompatible:'地图与相机、几何或采样参数不匹配：请重建，或读取匹配地图',map_source_generation_changed:'相机采集代际已变化：请读取匹配地图或重建',white_map_capture_timeout:'新鲜原图不足：检查相机帧率与连接后重试',white_map_capture_not_fresh:'采集帧不新鲜：检查相机后重新建图',white_map_capture_camera_changed:'采集期间相机发生变化：固定相机后重试',white_map_capture_configuration_changed:'采集期间参数发生变化：停止修改后重新建图'};let key=Object.keys(hints).find(k=>r===k||r.startsWith(k+':'));return key?hints[key]+' ['+r+']':r||'无'}
function wbmaprender(d){let m=d.map||{},s=d.settings||{},lines=[d.active?'空间补偿：已生效':'空间补偿：未生效', '原因：'+wbmapreason(d.reason), '网格覆盖：'+(m.valid_cells??'-')+'/'+(m.total_cells??'-')+'（'+(m.valid_fraction==null?'-':(m.valid_fraction*100).toFixed(1)+'%')+'）', '地图版本 / ID：'+(m.id||m.map_id||'-'), '图像尺寸：'+JSON.stringify(m.image_shape||null), '配置路径（只读）：'+(d.path||s.path||'-')];if(d.busy)lines.push('操作中：'+d.busy);if(d.imaging||d.controls||d.camera_controls)lines.push('成像控制：'+JSON.stringify(d.imaging||d.controls||d.camera_controls));if(d.last_error)lines.push('最近失败：'+d.last_error);$('wm_status').innerText=lines.join('\n')}
async function wbmaprequest(url,body){let r=await fetch(url,body===undefined?undefined:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}),d=await r.json();if(!r.ok||d.ok===false)throw Error(wbmapreason(d.reason||d.error||('HTTP '+r.status)));return d}
async function wbmapget(fill){if(WM_BUSY)return;wbmapbusy(true);try{let d=await wbmaprequest('/api/wb/map');wbmaprender(d);if(fill||!WM_LOADED){WM_SETTINGS=d.settings||{};$('wm_enabled').checked=!!WM_SETTINGS.enabled;for(const k of WM_KEYS)if(WM_SETTINGS[k]!=null)$('wm_'+k).value=WM_SETTINGS[k];WM_LOADED=true}$('wm_result').innerText=d.busy?'其他请求正在操作地图，请稍后刷新。':''}catch(e){$('wm_result').innerText='读取失败：'+e.message+'。表单未改变。'}finally{wbmapbusy(false)}}
async function wbmapact(action,save){if(WM_BUSY)return;let body={};try{if(action==='config')body={...wbmapvalues(),save:!!save};if(action==='build'){if(!$('wm_empty').checked)throw Error('请先清空托盘并勾选空盘确认');let current=wbmapvalues();if(!WM_SETTINGS||Object.keys(current).some(k=>current[k]!==WM_SETTINGS[k]))throw Error('参数尚未应用，请先点击“应用地图参数”');if(!confirm('确认空盘、光源与相机固定？将独立采集新鲜原图并替换已保存地图；期间不会扫描或发送抓取目标。'))return;body={empty_confirmed:true}}}catch(e){$('wm_result').innerText=e.message;return}wbmapbusy(true);$('wm_result').innerText=action==='build'?'正在采集空盘地图，请勿放入物体或改动成像配置…':'正在操作…';try{let d=await wbmaprequest('/api/wb/map/'+action,body);wbmaprender(d);if(action==='config'){WM_SETTINGS=d.settings||body;WM_LOADED=true}$('wm_result').innerText=action==='build'?'空盘地图已建立并保存。请在当前颜色域重新采样颜色。':action==='load'?'已读取保存的地图；是否生效请看状态。':save?'地图参数已应用并保存；未采集地图。':'地图参数已应用（未保存）；未采集地图。';if(action==='build')$('wm_empty').checked=false}catch(e){$('wm_result').innerText='操作失败：'+e.message+'。表单和旧地图保留，请修正原因后重试。'}finally{wbmapbusy(false)}}
async function wbget(){
 let d=await J('/api/wb');
 $('wbmode').checked=!!d.enabled;
 for(const [id,key,fallback] of [['wb_smax','saturation_max',70],['wb_vmin','brightness_min',150],['wb_minpix','min_pixels',200],['wb_gainmin','gain_min',0.7],['wb_gainmax','gain_max',1.4]])$(id).value=d[key]??fallback;
 const states={not_run:'等待扫描取样',parameters_changed:'参数已应用，等待下次 Scan',too_few_pixels:`样本不足 ${d.pixels||0}/${d.min_pixels||200} 像素`,no_tray:'未找到托盘内框',ok:'补偿已计算',disabled:'已关闭'};
 let state=states[d.reason]||d.reason||'等待扫描';
 if(d.reason==='too_few_pixels')state+=d.gain?'，沿用上次增益':'，当前没有有效增益';
 $('wb_status').innerText=`${state} · 有效像素 ${d.pixels||0}/${d.min_pixels||200} · S≤${d.saturation_max??70} · V≥${d.brightness_min??150}${d.gain?' · BGR 增益 '+JSON.stringify(d.gain):''}${d.means?' · 样本均值 '+JSON.stringify(d.means):''}`;
}
async function wbset(save){
 const d=await post('/api/wb',{enabled:$('wbmode').checked,saturation_max:Number($('wb_smax').value),brightness_min:Number($('wb_vmin').value),min_pixels:Number($('wb_minpix').value),gain_min:Number($('wb_gainmin').value),gain_max:Number($('wb_gainmax').value),save});
 if(d.ok===false){$('wb_status').innerText=d.error||'托盘参考参数无效';return}
 await wbget();
 $('wb_status').innerText+=save&&typeof d.saved==='string'?' · 参数已保存':' · 参数仅在当前会话生效';
}
async function runs(){let d=await J('/api/runs');$('runs').innerHTML='<table><tr><th>时间</th><th>结果</th><th>件数</th><th>用时</th><th>告警</th></tr>'+
 d.runs.map(r=>`<tr onclick="run('${r.id}')" style="cursor:pointer"><td>${r.start}</td><td>${r.result}</td><td>${r.total_done}</td><td>${r.elapsed_s}s</td><td>${r.warnings}</td></tr>`).join('')+'</table>'}
async function run(id){let r=await J('/api/run?id='+id);let h=`<h4>${id} ${r.result} ${r.total_done} 件 ${r.elapsed_s}s</h4>`+(r.warnings||[]).map(w=>`<div class=bad>${w}</div>`).join('');
 h+='<table><tr><th>#</th><th>货物</th><th>盒</th><th>结果</th><th>截图</th><th>识别画面</th><th></th></tr>'+r.items.map(i=>`<tr><td>${i.seq||''}</td><td>${i.label} ${(i.conf||0).toFixed(2)}</td><td>${i.slot}</td><td class="${i.result=='ok'?'ok':'bad'}">${i.result}</td>
 <td>${i.shot?`<img class=thumb style="width:70px" src="/runs/${id}/${i.shot}">`:''}</td><td>${i.scan?`<img class=thumb src="/runs/${id}/${i.scan}" onclick="window.open(this.src)">`:''}</td>
 <td>${i.scan?`<button onclick="arch('${id}','${i.scan}')">归档</button>`:''}</td></tr>`).join('')+'</table>';
 h+='<pre>'+(r.events||[]).map(e=>`[${e.t}] ${e.msg}`).join('\n')+'</pre>';$('rundetail').innerHTML=h}
async function arch(id,scan){let note=prompt('备注 (哪里识别错了)','');if(note===null)return;let d=await post('/api/regress/add',{run:id,scan,note});$('msg').innerText=d.ok?'已归档到 '+d.path+' (换模型后: vision_tool.py regress)':d.error}
let TRAYMODE=false, diagBusy=false;
function diagstatus(d){
 const v=d.debug_view||{}, r=d.roi_test||{};
 if(!diagBusy){$('rejectv').checked=!!v.show_rejected;$('maskv').checked=!!v.mask_outside_roi}
 $('rejectv').disabled=diagBusy||!v.show_rejected_supported;
 $('maskv').disabled=diagBusy||!v.mask_supported||!!v.race_mode;
 $('roi_status').className=r.available===false?'hint':'';
 $('roi_status').innerText=`ROI 模式: ${r.mode||'未知'}${r.available===false?' · 回退/不可用':''}${r.fallback_reason?' · '+r.fallback_reason:''}`;
 $('diag_status').innerText=v.race_mode?'比赛模式：禁止切换推理掩膜':v.mask_supported&&!v.mask_outside_roi?'诊断 A/B：推理掩膜已关闭（ROI 过滤仍生效；不保存配置）':'';
}
async function diagset(){
 diagBusy=true;$('rejectv').disabled=true;$('maskv').disabled=true;
 try{const d=await post('/api/view',{show_rejected:$('rejectv').checked,mask_outside_roi:$('maskv').checked});
  diagBusy=false;diagstatus(d);if(d.error)$('diag_status').innerText=d.error;
 }catch(e){diagBusy=false;$('diag_status').innerText='切换失败，下次状态刷新将恢复实际值：'+e}
}
async function refresh(){let s=await J('/api/status');ARM=s.arm;TRAYMODE=s.tray_mode;diagstatus(s);$('gotobox').style.display=ARM?'':'none';
 let p=s.problems.length?'<span class=bad>'+s.problems.join('\n')+'</span>':'<span class=ok>无问题</span>';
 if(s.hints&&s.hints.length)p+='\n<span class=hint>提示: '+s.hints.join('\n')+'</span>';
 $('st').innerHTML=`相机: ${s.camera}\nFPS: ${s.fps}  相机FPS: ${s.camera_fps}\n引擎: ${s.engine}\n标定: ${s.calib}${s.tray_mode?`\n托盘: ${s.tray.ok?'已定位':'未定位'} ${s.tray.msg||''} 参考点 ${s.tray.ref_points||0} 个 误差 ${JSON.stringify(s.tray.per_point_mm||[])} mm`:''}\n下位机: ${s.arm?'已连接 (--arm)':'未连接'}\n${p}`;
 let c=await J('/api/calib/list');$('cp').innerHTML=c.points.map((q,i)=>`${i+1}: 像素(${q.u},${q.v}) -> (${q.x},${q.y})`).join('<br>')||'(无)'}
async function scrget(){
 try{
  let r=await fetch('/api/run/state');
  if(!r.ok){
   if($('scrNote'))$('scrNote').innerText='完整流程未加载，显示装置屏画面';
   if($('scrGridWrap'))$('scrGridWrap').style.display='none';
   let fb=$('scrFallback');if(fb){fb.style.display='block';fb.src='/screen.png?'+Date.now();}
   return;
  }
  let d=await r.json();
  if($('scrNote'))$('scrNote').innerText='与装置屏 (:8756) 实时一致, 每 1.2 秒自动刷新。';
  if($('scrGridWrap'))$('scrGridWrap').style.display='';
  let fb=$('scrFallback');if(fb)fb.style.display='none';
  if(window.ISScreenGrid)ISScreenGrid.render(d);
 }catch(e){
  if($('scrNote'))$('scrNote').innerText='完整流程未加载，显示装置屏画面';
  if($('scrGridWrap'))$('scrGridWrap').style.display='none';
  let fb=$('scrFallback');if(fb){fb.style.display='block';fb.src='/screen.png?'+Date.now();}
 }
}
setInterval(function(){var p=$('p_scr');if(p&&p.className.indexOf('on')>=0)scrget();},1200);setInterval(refresh,2500);refresh();
</script></body></html>"""


def _competition_running() -> bool:
    try:
        pid = int(open("/tmp/is_competition.lock").read().strip())
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _load_json(p, default):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def apply_preview_white_balance(frame, settings):
    """Apply display-only BGR channel gains to a camera preview frame."""
    if frame is None or getattr(frame, "ndim", 0) != 3 or frame.shape[2] != 3:
        return frame
    gains = np.asarray([
        settings.get("blue_gain", 1.0),
        settings.get("green_gain", 1.0),
        settings.get("red_gain", 1.0),
    ], dtype=np.float32)
    if (not np.isfinite(gains).all() or np.any(gains < 0.5) or np.any(gains > 2.0)):
        raise ValueError("预览白平衡增益必须在 0.5 到 2.0 之间")
    if np.allclose(gains, 1.0, rtol=0.0, atol=1e-6):
        return frame
    corrected = frame.astype(np.float32) * gains.reshape(1, 1, 3)
    return np.clip(corrected, 0.0, 255.0).astype(np.uint8)


def cmd_web(args):
    if _competition_running() and not args.force:
        print("比赛程序正在运行 (比赛模式下不允许网页调试台, 避免遥控嫌疑, 也会抢相机/串口)。\n"
              "需要调试请先在执行页停止或 ./is.sh race off; 强制启动加 --force")
        sys.exit(2)
    svc = build_service(args, continuous=True)
    calib_pts = []
    color_samples = []
    white_map_http = WhiteMapHTTP(svc)
    arm = {"client": None, "task": 200, "lock": threading.Lock()}
    from UI.run_report import RUNS_DIR, list_runs
    if args.arm:
        try:
            from communication import create_comm_client
            c = create_comm_client()
            c.motion_calib_path = svc.calibrator.config_path
            if c.connect(None):
                arm["client"] = c
                log.info("已连接下位机: 标定时自动读取机械臂坐标, 可用「点哪去哪」")
            else:
                log.warning("下位机连接失败, 标定坐标需手动输入")
        except Exception as e:
            log.warning("下位机不可用: %s", e)

    # ---- 统一网页附加章节: 通讯调试 / 流程调试 / 完整过程调试 (webui 包) ----
    _wpages = None
    _webui_comm = None
    _webui_flow = None
    _webui_settings = None
    try:
        from webui import pages as _wpages
        from webui.comm_debug import CommDebug
        from webui.flow_debug import FlowDebug
        from webui.settings import ModelSwitch
        from communication import create_comm_client as _mk_client
        try:
            # 同一串口只能有一个读取者: 若 --arm 已连接下位机则复用同一 client,
            # 否则两个 client 同时读 /dev/ttyACM* 会互相抢字节, 状态帧被拆散导致"无 ACK"。
            _shared_client = arm.get("client")
            if _shared_client is None:
                _shared_client = _mk_client()
                _shared_client.motion_calib_path = svc.calibrator.config_path
        except Exception:
            _shared_client = None
        # A2: 把 calibrator 交给 /comm 页, MOVE 才能在发送前用 vision/limits.py 的同一检查函数拦越界
        _webui_comm = CommDebug(_shared_client, calibrator=svc.calibrator)
        try:
            from UI.remote_screen_client import ScreenClient
            _screen_client = ScreenClient()
        except Exception:
            _screen_client = None
        _webui_flow = FlowDebug(svc=svc, client=_shared_client, target_to_dict=t2d,
                                screen_client=_screen_client,
                                allow_mock=not (args.arm and OFFICIAL_NO_MOCK))
        _webui_settings = ModelSwitch()
        log.info("调试台附加章节已就绪: 流程 / 通讯 / 完整过程 / 设置")
    except Exception as e:
        log.warning("调试台附加章节不可用: %s", e)

    def goto(u, v, h=0.0):
        c = arm["client"]
        if c is None:
            return {"ok": False, "error": "未连接下位机 (启动时加 --arm)"}
        if not arm["lock"].acquire(blocking=False):    # 并发请求不能穿透: 一次只允许一个运动
            return {"ok": False, "error": "上一次移动还没结束"}
        try:
            # h = 点击处离托盘底面的高度。0 只验平面标定; 填实际抓取高度 (货物高 × parallax_factor)
            # 才会走透视位姿的高度投影, 这时夹爪对准的才是货物顶面中心而不是底面投影点。
            x, y = svc.calibrator.pixel_to_robot(float(u), float(v), float(h or 0.0))
            # A2/A3: 发送前越界拦截 —— 与 scan() 的过滤、调试台 /comm MOVE 共用同一个检查函数
            # (vision/limits.py::check_point, 闭区间, 唯一硬拦截项 robot_limits_mm)。
            # 越界就不发 send_move (物理上不会走到下面), 页面用 g.error 显示中文原因与三套坐标。
            verdict = svc.calibrator.check_robot_xy(x, y)
            if not verdict.ok:
                return {"ok": False, "target": [round(x, 1), round(y, 1)],
                        "error": "机械臂限位拦截 (指令未下发): %s | 触发=%s 轴=%s | %s"
                                 % (verdict.reason, verdict.trigger or "-",
                                    "/".join(verdict.axes) or "-", verdict.text()),
                        "limit": verdict.as_dict()}
            arm["task"] = 200 + (arm["task"] - 199) % 50
            tid = arm["task"]
            try:
                c.send_clear()
            except Exception:
                pass
            status_rx_before = getattr(c, "last_rx_time", None)
            if not c.send_move(tid, x, y, timeout_ms=10000):
                return {"ok": False, "error": "运动指令无 ACK"}
            t0 = time.time()
            st = None
            confirmed = None
            while time.time() - t0 < 9.0:
                st = c.latest_status
                rx_now = getattr(c, "last_rx_time", None)
                fresh = status_rx_before is None or (
                    rx_now is not None and rx_now > status_rx_before
                )
                if fresh and st is not None and st.is_estop:
                    break
                if (
                    fresh
                    and st is not None
                    and st.task_id == tid
                    and st.is_permit_required
                ):
                    confirmed = st
                    break
                time.sleep(0.05)
            reached = confirmed is not None
            pos = (
                (round(confirmed.cur_x_mm, 1), round(confirmed.cur_y_mm, 1))
                if confirmed is not None
                else (None, None)
            )
            time.sleep(0.8)                      # 停 0.8s 便于肉眼看夹爪是否正对货物
            c.send_cancel(tid)                   # 不发 PERMIT: 不下潜不夹取, 直接取消
            if not reached:
                return {"ok": False, "error": "9 秒内未到达取件位 (或急停)"}
            err = round(float(np.hypot(pos[0] - x, pos[1] - y)), 2) if pos[0] is not None else None
            return {"ok": True, "target": [round(x, 1), round(y, 1)], "reached": list(pos), "err_mm": err}
        finally:
            arm["lock"].release()

    def wb_get():
        """A6: 托盘白基准状态 (只读; 调试台显示当前增益与取样情况)。"""
        det = getattr(svc, "detector", None)
        info = det.wb_info() if hasattr(det, "wb_info") else {}
        out = dict(info)
        out["saved"] = bool((svc.cfg.color or {}).get("tray_white_balance", False))
        out["tip"] = ("有效像素达到门槛后才更新增益。托盘参考增益用于 HSV 颜色投票。")
        return out

    def wb_set(body):
        """更新托盘参考开关和 S/V 取样参数; 可仅应用于会话或写回配置。"""
        col = svc.cfg.color
        defaults = {"wb_saturation_max": 70, "wb_brightness_min": 150,
                    "wb_min_pixels": 200, "wb_gain_min": 0.7, "wb_gain_max": 1.4}
        limits = {
            "saturation_max": ("wb_saturation_max", 0, 255, int),
            "brightness_min": ("wb_brightness_min", 0, 255, int),
            "min_pixels": ("wb_min_pixels", 1, 50000, int),
            "gain_min": ("wb_gain_min", 0.1, 1.9, float),
            "gain_max": ("wb_gain_max", 0.2, 2.0, float),
        }
        updates = {}
        for request_key, (config_key, lower, upper, convert) in limits.items():
            if body.get(request_key) is None:
                continue
            try:
                value = float(body[request_key])
            except (TypeError, ValueError):
                return {"ok": False, "error": f"{request_key} 必须是数字"}
            if not lower <= value <= upper:
                return {"ok": False, "error": f"{request_key} 必须在 {lower} 到 {upper} 之间"}
            updates[config_key] = convert(value)

        gain_min = updates.get("wb_gain_min", float(col.get("wb_gain_min", defaults["wb_gain_min"])))
        gain_max = updates.get("wb_gain_max", float(col.get("wb_gain_max", defaults["wb_gain_max"])))
        if gain_min >= gain_max:
            return {"ok": False, "error": "增益下限必须小于上限"}

        settings_changed = any(col.get(key, defaults[key]) != value for key, value in updates.items())
        det = getattr(svc, "detector", None)
        was_enabled = bool(getattr(det, "wb_enabled", col.get("tray_white_balance", False)))
        col.update(updates)
        if body.get("enabled") is not None:
            col["tray_white_balance"] = bool(body.get("enabled"))
        enabled = bool(col.get("tray_white_balance", False))
        if det is not None and hasattr(det, "wb_enabled"):
            det.wb_saturation_max = int(col.get("wb_saturation_max", defaults["wb_saturation_max"]))
            det.wb_brightness_min = int(col.get("wb_brightness_min", defaults["wb_brightness_min"]))
            det.wb_min_pixels = max(1, int(col.get("wb_min_pixels", defaults["wb_min_pixels"])))
            det.wb_gain_min = float(col.get("wb_gain_min", defaults["wb_gain_min"]))
            det.wb_gain_max = float(col.get("wb_gain_max", defaults["wb_gain_max"]))
            det.wb_enabled = enabled
            if not enabled or settings_changed or was_enabled != enabled:
                det._wb_gain = None
                reason = "disabled" if not enabled else "parameters_changed"
                det._wb_info.update({"reason": reason, "pixels": 0, "gain": None, "means": None})
        saved = ""
        if body.get("save"):
            from vision.config import DEFAULT_CONFIG_PATH
            path = os.environ.get("IS_VISION_CONFIG") or DEFAULT_CONFIG_PATH
            data = _load_json(path, {})
            saved_color = data.setdefault("color", {})
            saved_color["tray_white_balance"] = enabled
            for key, default in defaults.items():
                saved_color[key] = col.get(key, getattr(det, key, default) if det is not None else default)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            saved = path
        out = wb_get()
        out["saved"] = saved or out["saved"]
        return out

    _CAM_CORE_KEYS = ("exposure_us", "gain_db", "wb_kelvin")
    _CAM_CAP_MAP = {"exposure_us": "exposure_absolute", "gain_db": "gain", "wb_kelvin": "wb_temperature"}
    _PL_MENU_TO_HZ = {0: 0, 1: 50, 2: 60}
    _PL_HZ_TO_MENU = {0: 0, 50: 1, 60: 2}

    def _cam_caps():
        caps = getattr(svc, "camera_capabilities", None)
        if isinstance(caps, dict):
            return caps
        cam = svc.camera
        if cam is not None:
            try:
                caps = getattr(cam, "capabilities", None)
                if isinstance(caps, dict):
                    return caps
            except Exception:
                return None
        return None

    def _cam_supported(key, caps):
        if not isinstance(caps, dict):
            return None
        cap_name = _CAM_CAP_MAP.get(key)
        if cap_name is None or cap_name not in caps:
            return None
        return caps[cap_name] is not None

    def _cam_is_unsupported(key):
        try:
            fn = getattr(svc, "_control_unsupported", None)
            if callable(fn):
                return bool(fn(key))
        except Exception:
            pass
        return _cam_supported(key, _cam_caps()) is False

    def _safe_read_control(cam, key):
        if cam is None:
            return None
        try:
            if key == "exposure_us":
                fn = getattr(cam, "get_exposure_us", None)
                val = fn() if callable(fn) else None
            elif key == "wb_kelvin":
                fn = getattr(cam, "get_white_balance_kelvin", None)
                val = fn() if callable(fn) else None
            elif key == "gain_db":
                fn = getattr(cam, "get_control", None)
                val = fn("gain") if callable(fn) else None
            else:
                val = None
        except Exception:
            return None
        if isinstance(val, (int, float)) and not isinstance(val, bool) and np.isfinite(val):
            return val
        return None

    def _range_from_cap(meta, scale=1):
        if not isinstance(meta, dict):
            return None
        out = {}
        for field in ("min", "max", "step", "default"):
            v = meta.get(field)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not np.isfinite(v):
                return None
            out[field] = int(v) * scale
        return out

    def _power_line_info(cam, caps):
        supported = None if not isinstance(caps, dict) else (caps.get("power_line_frequency") is not None)
        val = None
        if cam is not None and supported is not False:
            try:
                fn = getattr(cam, "get_control", None)
                raw = fn("power_line_frequency") if callable(fn) else None
                if isinstance(raw, int) and not isinstance(raw, bool):
                    val = _PL_MENU_TO_HZ.get(raw)
            except Exception:
                val = None
        return {"supported": supported, "value": val}

    def _read_auto_wb(cam):
        if cam is None:
            return None
        try:
            fn = getattr(cam, "get_control", None)
            val = fn("auto_wb") if callable(fn) else None
            if isinstance(val, int) and not isinstance(val, bool):
                return val
        except Exception:
            return None
        return None

    def _camera_extra(cam, actual_exposure):
        from vision.config import race_mode as _race_mode
        caps = _cam_caps()
        actual_wb = _safe_read_control(cam, "wb_kelvin")
        baseline = getattr(svc, "camera_baseline", None)
        wb_mode = str(svc._cam_cfg.get("wb_mode") or "manual").strip().lower()
        if wb_mode not in ("manual", "auto_freeze"):
            wb_mode = "manual"
        return {
            "actual_exposure_us": actual_exposure,
            "actual_wb_kelvin": actual_wb,
            "auto_wb": _read_auto_wb(cam),
            "wb_mode": wb_mode,
            "wb_freeze_s": float(svc._cam_cfg.get("wb_freeze_s", 1.5)),
            "gain_supported": _cam_supported("gain_db", caps),
            "wb_supported": _cam_supported("wb_kelvin", caps),
            "exposure_supported": _cam_supported("exposure_us", caps),
            "wb_range": _range_from_cap(caps.get("wb_temperature"), scale=1) if isinstance(caps, dict) else None,
            "exposure_range": _range_from_cap(caps.get("exposure_absolute"), scale=100) if isinstance(caps, dict) else None,
            "power_line": _power_line_info(cam, caps),
            "baseline": baseline,
            "capabilities": caps,
            "race_mode": bool(_race_mode()),
        }

    def camera_get():
        cfg = svc._cam_cfg
        cam = svc.camera
        actual_exposure = _safe_read_control(cam, "exposure_us")
        try:
            desc = cam.describe() if cam else "未打开"
        except Exception:
            desc = type(cam).__name__ if cam else "未打开"
        return {
            "type": cfg.get("type"),
            "exposure_us": cfg.get("exposure_us"),
            "gain_db": cfg.get("gain_db"),
            "wb_kelvin": cfg.get("wb_kelvin"),
            "power_line_hz": cfg.get("power_line_hz"),
            "desc": desc,
            **_camera_extra(cam, actual_exposure),
        }

    def camera_set(body):
        from vision.cameras import apply_controls
        cam = svc.camera
        extra_persist = {}
        wb_mode_cur = str(svc._cam_cfg.get("wb_mode") or "manual").strip().lower()
        if "wb_mode" in body and body.get("wb_mode") is not None:
            req_mode = str(body.get("wb_mode")).strip().lower()
            if req_mode not in ("manual", "auto_freeze"):
                return {"ok": False, "error": "wb_mode 只能是 manual 或 auto_freeze"}
            extra_persist["wb_mode"] = req_mode
            wb_mode_cur = req_mode
        vals = {k: body[k] for k in _CAM_CORE_KEYS if body.get(k) is not None}
        # In auto_freeze mode, never write wb_temperature accidentally (e.g. changing exposure).
        if wb_mode_cur == "auto_freeze":
            vals.pop("wb_kelvin", None)
        unsupported = {}
        supported_vals = {}
        for k, v in vals.items():
            if _cam_is_unsupported(k):
                unsupported[k] = "unsupported"
            else:
                supported_vals[k] = v
        # Prefer real hardware readback so dropped firmware writes can be resent;
        # fall back to cached _cam_cfg when readback is unavailable (e.g. mocks/non-UVC).
        changed = {}
        for k, v in supported_vals.items():
            rb = _safe_read_control(cam, k)
            if rb is not None:
                if abs(float(rb) - float(v)) > 0.5:
                    changed[k] = v
            elif svc._cam_cfg.get(k) != v:
                changed[k] = v
        res = apply_controls(cam, changed) if cam and changed else {}
        if extra_persist.get("wb_mode") == "auto_freeze" and cam is not None:
            freeze_fn = None
            try:
                freeze_fn = getattr(cam, "freeze_white_balance", None)
            except Exception:
                freeze_fn = None
            if callable(freeze_fn):
                fraw = freeze_fn(settle_s=float(svc._cam_cfg.get("wb_freeze_s", 1.5)))
                res["wb_kelvin"] = "unsupported" if fraw is None else bool(fraw)
        actual_exposure = _safe_read_control(cam, "exposure_us")
        persist_vals = {**supported_vals, **extra_persist}
        if "exposure_us" in changed and res.get("exposure_us") is False and actual_exposure is not None:
            persist_vals["exposure_us"] = actual_exposure
        svc._cam_cfg.update(persist_vals)
        # Record only controls actually attempted; unchanged values were deliberately not written.
        record_controls = getattr(svc, "white_map_camera_controls_applied", None)
        rec_changed = dict(changed)
        if extra_persist.get("wb_mode") == "auto_freeze" and "wb_kelvin" in res:
            rec_changed["wb_kelvin"] = svc._cam_cfg.get("wb_kelvin")
        if callable(record_controls) and rec_changed:
            record_controls(rec_changed, res)
        applied_out = dict(res)
        applied_out.update(unsupported)
        saved = ""
        if body.get("save") and persist_vals:
            from vision.config import DEFAULT_CONFIG_PATH
            p = os.environ.get("IS_VISION_CONFIG") or DEFAULT_CONFIG_PATH
            data = _load_json(p, {})
            data.setdefault("camera", {}).update(persist_vals)
            with open(p, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            saved = p
        return {
            **_camera_extra(cam, actual_exposure),
            "applied": applied_out,
            "saved": saved,
            "tip": "不支持的项说明该相机/驱动不能手动控制 (UVC 需关自动曝光)",
        }

    def camera_wb_freeze(body):
        cam = svc.camera
        fn = None
        if cam is not None:
            try:
                fn = getattr(cam, "freeze_white_balance", None)
            except Exception:
                fn = None
        if not callable(fn):
            return {"ok": False, "error": "当前相机不支持 AWB 收敛冻结"}, 409
        settle_s = body.get("settle_s", svc._cam_cfg.get("wb_freeze_s", 1.5))
        try:
            settle_s = float(settle_s)
            if not (0.0 <= settle_s <= 10.0):
                raise ValueError
        except (TypeError, ValueError):
            return {"ok": False, "error": "settle_s 必须在 0 到 10 秒之间"}, 400
        raw = fn(settle_s=settle_s)
        if raw is None:
            return {"ok": False, "error": "当前模组不支持 auto_wb 冻结"}, 409
        ok = bool(raw)
        record_controls = getattr(svc, "white_map_camera_controls_applied", None)
        if callable(record_controls) and svc._cam_cfg.get("wb_kelvin") is not None:
            record_controls({"wb_kelvin": svc._cam_cfg.get("wb_kelvin")}, {"wb_kelvin": ok})
        saved = ""
        if ok and body.get("save"):
            from vision.config import DEFAULT_CONFIG_PATH
            p = os.environ.get("IS_VISION_CONFIG") or DEFAULT_CONFIG_PATH
            data = _load_json(p, {})
            data.setdefault("camera", {}).update({"wb_mode": "auto_freeze", "wb_freeze_s": settle_s})
            with open(p, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            svc._cam_cfg["wb_mode"] = "auto_freeze"
            svc._cam_cfg["wb_freeze_s"] = settle_s
            saved = p
        actual_exposure = _safe_read_control(cam, "exposure_us")
        return {"ok": ok, "saved": saved, **_camera_extra(cam, actual_exposure)}, 200

    def camera_reset_defaults():
        from vision.config import race_mode as _race_mode
        if _race_mode():
            return {"ok": False, "error": "比赛模式禁止恢复默认"}, 409
        cam = svc.camera
        fn = None
        if cam is not None:
            try:
                fn = getattr(cam, "reset_to_driver_defaults", None)
            except Exception:
                fn = None
        if not callable(fn):
            return {"ok": False, "error": "当前相机不支持恢复驱动默认值"}, 409
        res = fn()
        return {
            "ok": True,
            "reset": res,
            "saved": False,
            "tip": "未保存，重启后按 vision_config.json 重新下发",
        }, 200

    def camera_power_line(body):
        if not isinstance(body, dict) or "hz" not in body:
            return {"ok": False, "error": "需要 hz (0|50|60)"}, 400
        hz = body.get("hz")
        if isinstance(hz, bool) or hz not in (0, 50, 60):
            return {"ok": False, "error": "hz 只能是 0、50 或 60"}, 400
        hz = int(hz)
        caps = _cam_caps()
        if isinstance(caps, dict) and caps.get("power_line_frequency") is None:
            return {"ok": False, "error": "当前模组不支持抗频闪设置", "supported": False}, 409
        cam = svc.camera
        set_ctrl = None
        if cam is not None:
            try:
                set_ctrl = getattr(cam, "set_control", None)
            except Exception:
                set_ctrl = None
        if not callable(set_ctrl):
            return {"ok": False, "error": "当前相机不支持抗频闪控制", "supported": False}, 409
        ok, rb = set_ctrl("power_line_frequency", _PL_HZ_TO_MENU[hz])
        actual_hz = _PL_MENU_TO_HZ.get(rb) if isinstance(rb, int) and not isinstance(rb, bool) else None
        saved = ""
        if ok and body.get("save"):
            from vision.config import DEFAULT_CONFIG_PATH
            p = os.environ.get("IS_VISION_CONFIG") or DEFAULT_CONFIG_PATH
            data = _load_json(p, {})
            data.setdefault("camera", {})["power_line_hz"] = hz
            with open(p, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            svc._cam_cfg["power_line_hz"] = hz
            saved = p
        return {
            "ok": bool(ok),
            "hz": hz,
            "menu_value": _PL_HZ_TO_MENU[hz],
            "readback": rb,
            "actual_hz": actual_hz,
            "saved": saved,
        }, 200

    def preview_wb_get():
        with preview_wb_lock:
            return {"ok": True, **preview_wb}

    def preview_wb_set(body):
        keys = ("red_gain", "green_gain", "blue_gain")
        allowed = set(keys) | {"save"}
        if set(body) - allowed:
            raise ValueError("包含未知预览白平衡参数")
        if set(keys) - set(body):
            raise ValueError("需要同时提供 red_gain、green_gain、blue_gain")
        if "save" in body and type(body["save"]) is not bool:
            raise ValueError("save 必须是布尔值")

        updates = {}
        for key in keys:
            value = body[key]
            if isinstance(value, bool):
                raise ValueError(f"{key} 必须是 0.5 到 2.0 之间的数字")
            try:
                gain = float(value)
            except (TypeError, ValueError):
                raise ValueError(f"{key} 必须是 0.5 到 2.0 之间的数字") from None
            if not np.isfinite(gain) or not 0.5 <= gain <= 2.0:
                raise ValueError(f"{key} 必须在 0.5 到 2.0 之间")
            updates[key] = gain

        with preview_wb_lock:
            preview_wb.update(updates)
            settings = dict(preview_wb)
            svc._cam_cfg["preview_wb"] = settings

        saved = ""
        if body.get("save", False):
            from vision.config import DEFAULT_CONFIG_PATH
            path = os.environ.get("IS_VISION_CONFIG") or DEFAULT_CONFIG_PATH
            data = _load_json(path, {})
            data.setdefault("camera", {})["preview_wb"] = settings
            with open(path, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
            saved = path
        return {"ok": True, **settings, "saved": saved}

    def _color_stats(new):
        """按颜色汇总本次采样: 点数 / 色相跨度 / S,V 范围 / 生成区间是否覆盖住采样点。"""
        from vision.color_calib import ACHROMATIC
        bins = new.get("hue_bins") or []

        def owner(h):
            for n, lo, hi in bins:
                try:
                    if int(lo) <= h <= int(hi):
                        return str(n)
                except (TypeError, ValueError):
                    continue
            return None

        groups = {}
        for s in color_samples:
            groups.setdefault(str(s.get("color")), []).append(s)
        rows, warns = [], []
        for name, pts in groups.items():
            hs = sorted({int(p["h"]) for p in pts})
            span = 0
            if len(hs) > 1:                       # 最短覆盖弧 = 180 - 最大空档
                gaps = [(hs[(i + 1) % len(hs)] + (180 if i == len(hs) - 1 else 0)) - hs[i]
                        for i in range(len(hs))]
                span = 180 - max(gaps)
            ss = [int(p["s"]) for p in pts]
            vv = [int(p["v"]) for p in pts]
            row = {"color": name, "n": len(pts), "hues": hs,
                   "h_min": hs[0], "h_max": hs[-1], "h_span": int(span),
                   "s_min": min(ss), "s_max": max(ss),
                   "v_min": min(vv), "v_max": max(vv)}
            if name not in ACHROMATIC:
                if name == "light_blue" and new.get("light_blue_s_max") is not None:
                    # 浅蓝与蓝色相接近时用饱和度区分, 不按 hue_bins 判覆盖
                    miss = []
                else:
                    miss = [int(p["h"]) for p in pts if owner(int(p["h"])) != name]
                row["covered"] = len(pts) - len(miss)
                row["miss_hues"] = sorted(set(miss))
                if miss:
                    warns.append(f"{name}: {len(miss)}/{len(pts)} 个采样点不在生成区间内 {sorted(set(miss))}")
                if len(pts) < 5:
                    warns.append(f"{name}: 只有 {len(pts)} 个采样点 (建议每种 ≥5)")
                if span > 15:
                    warns.append(f"{name}: 色相跨度 {int(span)}° > 15° (采样不纯或光照不均)")
            if max(vv) - min(vv) > 40:
                warns.append(f"{name}: 亮度 V 极差 {max(vv) - min(vv)} > 40")
            rows.append(row)
        return rows, warns

    def color_solve(dry_run=False):
        """dry_run=True 只试算并返回采样覆盖报告, 不写 classes.json、不清空采样。"""
        from vision.color_calib import solve_hsv
        meta_path = getattr(svc.detector, "meta_path", os.path.join(ROOT, "vision", "classes.json"))
        data = _load_json(meta_path, {})
        if not color_samples:
            return {"ok": False, "error": "还没有采样点, 先在画面上点几处货物"}
        try:
            domain = validate_samples(svc, color_samples)
            validate_base_domain(data.get("hsv", {}), color_samples, domain)
            new = solve_hsv(color_samples, data.get("hsv", {}))
        except (ValueError, RuntimeError) as e:
            return {"ok": False, "error": str(e)}
        new["correction_domain"] = domain
        stats, warns = _color_stats(new)
        used = len(color_samples)
        if dry_run:
            return {"ok": True, "dry_run": True, "hsv": new, "stats": stats, "warnings": warns,
                    "used_samples": used,
                    "note": "预览未写入; 确认每种颜色的点数/跨度/覆盖都正常后, 再点「生成颜色区间」"}
        # A3 门禁 color_imaging: 记下这套 HSV 区间是在什么成像条件下采的。指纹与 vision/gates.py
        # 的 imaging_fp() 是同一个函数 (曝光/增益/白平衡/分辨率/device/fourcc/swap_rb), 保证写读一致;
        # 之后换照明、自动曝光漂了、或分辨率变了, 门禁立刻判"颜色标定与当前成像不一致"。
        try:
            from vision import gates as _gates
            cam = dict(getattr(svc, "_cam_cfg", None) or getattr(svc.cfg, "camera", {}) or {})
            new["imaging_fp"] = _gates.imaging_fp(cam, color_domain=domain.get("color_domain"))
            if domain.get("color_domain") is not None:
                new["color_domain"] = domain["color_domain"]
            else:
                new.pop("color_domain", None)
        except Exception as e:
            return {"ok": False, "error": "颜色成像域验证失败，请重新采样: " + str(e)}
        if os.path.exists(meta_path):
            import shutil
            shutil.copy(meta_path, meta_path + ".bak")
        data["hsv"] = new
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        if hasattr(svc.detector, "hsv_cfg"):
            svc.detector.hsv_cfg = new
        # 本次采样已经写入 classes.json, 清空列表, 下次只补采要新增/修改的颜色即可。
        # 没采到的颜色由 solve_hsv 沿用 base, 不会被覆盖。
        color_samples.clear()
        return {"ok": True, "hsv": new, "saved": meta_path, "used_samples": used,
                "stats": stats, "warnings": warns,
                "note": "本次采样已写入并清空; 没采到的颜色沿用旧区间, 下次可只补采新颜色"}

    def color_force_class(body):
        """A1 调试台「本类强制颜色」: 把 classes.json 里该类的 color 写死。

        这是唯一允许写 classes.json `color` 字段的路径, 写前备份 .bak 且其余键原样保留。
        该类 color 非 null 后 -> detector 不再对它走 HSV 投票 (人为强制优先)。
        """
        cls = str(body.get("class_name") or "")
        col = str(body.get("color") or "")
        if not cls or not col:
            return {"ok": False, "error": "需要 class_name 与 color"}
        meta_path = getattr(svc.detector, "meta_path", os.path.join(ROOT, "vision", "classes.json"))
        data = _load_json(meta_path, None)
        if not isinstance(data, dict):
            return {"ok": False, "error": f"读不到 {meta_path}"}
        hit = None
        for c in (data.get("classes") or []):
            if c.get("name") == cls:
                hit = c
                break
        if hit is None:
            return {"ok": False, "error": f"classes.json 里没有类 {cls}"}
        names = list((data.get("color_names") or {}).keys())
        if names and col not in names:
            return {"ok": False, "error": f"颜色 {col} 不在 color_names: {names}"}
        if os.path.exists(meta_path):
            import shutil
            shutil.copy(meta_path, meta_path + ".bak")
        hit["color"] = col
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        cm = getattr(svc.detector, "class_meta", None)
        if isinstance(cm, dict) and cls in cm:      # 立即生效, 不必重启
            cm[cls]["color"] = col
        return {"ok": True, "saved": meta_path, "class_name": cls, "color": col}

    def color_accept_hsv(body):
        """A1 调试台「按 HSV」: 把该冲突组合记进 service 的冲突记忆 (本类/本次会话生效)。

        等价于"第二次遇见该组合自动采信 HSV", 省掉现场再抖一次料。
        """
        key = f"{body.get('shape', '')}|{body.get('model_color', '')}|{body.get('hsv_color', '')}"
        mem = getattr(svc, "_color_conflict_mem", None)
        if mem is None:
            return {"ok": False, "error": "当前视觉服务不支持冲突记忆"}
        mem[key] = time.time()
        return {"ok": True, "key": key, "entries": len(mem)}

    def _screen_snapshot():
        """物理屏当前内容签名 (state, image_path, signature); 服务不可达时 state=None。"""
        from webui.screen import x5_screen_state, resolve_image_path, screen_signature
        st = x5_screen_state()
        fallback_img = getattr(_webui_flow, "screen_image_path", "") if _webui_flow is not None else ""
        fallback_rev = getattr(_webui_flow, "scan_n", 0) if _webui_flow is not None else 0
        img_path = resolve_image_path(st, fallback_img or "")
        return st, img_path, screen_signature(st, img_path, fallback_rev)

    def screen_png():
        from webui.screen import screen_frame_png
        return screen_frame_png(flow=_webui_flow)

    view = {"undist": False, "infer": False}
    preview_wb_lock = threading.RLock()
    raw_preview_wb = svc._cam_cfg.get("preview_wb")
    if not isinstance(raw_preview_wb, dict):
        raw_preview_wb = {}
    preview_wb = {}
    for key in ("red_gain", "green_gain", "blue_gain"):
        try:
            gain = float(raw_preview_wb.get(key, 1.0))
        except (TypeError, ValueError):
            gain = 1.0
        if not np.isfinite(gain) or not 0.5 <= gain <= 2.0:
            gain = 1.0
        preview_wb[key] = gain

    def diagnostic_status():
        from vision.config import race_mode
        with svc._detect_lock:
            det = svc.detector
            roi_status = (det.roi_test_status() if hasattr(det, "roi_test_status") else
                          {"mode": "legacy", "available": False,
                           "fallback_reason": "当前检测器不提供 ROI 模式诊断"})
            return {"roi_test": roi_status, "debug_view": {
                "show_rejected": bool(getattr(det, "show_rejected", False)),
                "show_rejected_supported": hasattr(det, "show_rejected"),
                "mask_outside_roi": bool(getattr(det, "mask_outside_roi", False)),
                "mask_supported": hasattr(det, "mask_outside_roi"),
                "race_mode": bool(race_mode()),
            }}

    chess = {"dir": os.path.join(ROOT, "tools", "chess_images"), "cols": 9, "rows": 6, "square": 20.0}

    def tray_get():
        cal = svc.calibrator
        keys = ("enabled", "inner_w_mm", "inner_h_mm", "rim_mm", "rim_height_mm", "axes", "ref_points", "auto_roi",
                "fixed_px", "fixed_z_mm", "verify_px", "perspective", "focal_px", "locator",
                "black_s_max", "black_v_max", "black_min_contrast", "black_min_length_ratio",
                "black_max_gap_ratio", "black_angle_tol_deg", "black_corridor_px", "black_min_coverage")
        return {"cfg": {k: cal.tray_cfg.get(k) for k in keys}, "status": cal.tray_status,
                "cam_height_mm": cal.cam_height_mm, "undistort": cal.camera_matrix is not None}

    def tray_set(body):
        cal = svc.calibrator
        upd = {k: body[k] for k in ("enabled", "inner_w_mm", "inner_h_mm", "rim_mm", "rim_height_mm",
                                    "axes", "ref_points", "auto_roi", "perspective", "focal_px",
                                    "locator", "black_s_max", "black_v_max", "black_min_contrast",
                                    "black_min_length_ratio", "black_max_gap_ratio",
                                    "black_angle_tol_deg", "black_corridor_px",
                                    "black_min_coverage") if k in body}
        if "focal_px" in upd:
            try:
                upd["focal_px"] = float(upd["focal_px"]) if upd["focal_px"] not in ("", None) else None
            except ValueError:
                upd["focal_px"] = None
        for k in ("inner_w_mm", "inner_h_mm", "rim_mm", "rim_height_mm"):
            if k in upd:
                upd[k] = float(upd[k] or 0)
        for k in ("black_s_max", "black_v_max", "black_min_contrast",
                  "black_min_length_ratio", "black_max_gap_ratio",
                  "black_angle_tol_deg", "black_corridor_px", "black_min_coverage"):
            if k in upd:
                try:
                    upd[k] = float(upd[k])
                except (TypeError, ValueError):
                    return {"ok": False, "error": f"{k} 必须是数字"}
        if "locator" in upd:
            upd["locator"] = str(upd["locator"] or "").strip().lower()
            if upd["locator"] not in ("white_region", "hsv_black_line"):
                return {"ok": False, "error": "locator 只支持 white_region 或 hsv_black_line"}
        if "cam_height_mm" in body:
            cal.cam_height_mm = float(body["cam_height_mm"] or 0)
        try:
            st = cal.configure_tray(upd)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        fr = svc.get_latest_raw_frame()
        if fr is not None and cal.tray_mode:
            with svc._detect_lock:
                svc._update_tray(svc.get_fresh_frames(3, 2.0) or [fr])
        cal.save_config()
        return {"ok": True, "status": cal.tray_status, "saved": cal.config_path}

    def tray_fixed(body):
        """网页点四角 -> tray.fixed_px.corners (可选吸附到白色边缘); off=True 取消固定。"""
        from vision.tray import order_corners, snap_corners
        cal = svc.calibrator
        if body.get("off"):
            st = cal.configure_tray({"fixed_px": {}})
            cal.save_config()
            return {"ok": True, "status": st}
        if not (cal.tray_cfg.get("inner_w_mm") and cal.tray_cfg.get("inner_h_mm")):
            return {"ok": False, "error": "先填内框 W/H 并保存"}
        pts = body.get("corners") or []
        if len(pts) != 4:
            return {"ok": False, "error": "需要 4 个角点"}
        q = order_corners(pts)
        fr = svc.get_latest_raw_frame()
        if fr is None:
            return {"ok": False, "error": "无画面"}
        h, w = fr.shape[:2]
        snap_msg, snap_ok = "", False
        if body.get("snap"):
            undist = (lambda p: cal._undistort(p)) if cal.camera_matrix is not None else None
            r = snap_corners(fr, q, cal.tray_cfg, undist)
            q, snap_msg, snap_ok = np.float32(r["corners"]), r["msg"], bool(r["ok"])
        z = body.get("z", 0)
        rim_h = float(cal.tray_cfg.get("rim_height_mm") or 0)
        if snap_ok:
            # 现有定位线与白色外沿都位于壁顶；吸附后统一按壁高计算。
            z = "rim"
            snap_msg += f"; 吸附结果按壁顶高度 {rim_h} mm 计算" + ("" if rim_h > 0 else " (请填壁高!)")
        z_mm = rim_h if z == "rim" else float(z or 0)
        st = cal.configure_tray({"enabled": True, "fixed_z_mm": z_mm,
                                 "fixed_px": {"corners": np.round(q, 1).tolist(), "image_size": [w, h]}})
        with svc._detect_lock:
            svc._update_tray([fr])
        cal.save_config()
        return {"ok": True, "status": cal.tray_status, "snap": snap_msg, "corners": np.round(q, 1).tolist()}

    def tray_redetect():
        cal = svc.calibrator
        if not cal.tray_mode:
            return {"ok": False, "error": "托盘模式未开启 (先填内框尺寸并勾选启用)"}
        cal.tray_tracker.hist.clear()
        cal.tray_tracker.locked_live = False
        with svc._detect_lock:
            svc._update_tray(svc.get_fresh_frames(5, 3.0))
        cal.save_config()
        return {"ok": bool(cal.tray_status.get("ok")), "status": cal.tray_status}

    def tray_verify():
        """Explicitly accept the current stable detection as the live reference."""
        from vision.tray import detect_tray, observation_reliable

        cal = svc.calibrator
        if not cal.tray_mode:
            return {"ok": False, "error": "托盘模式未开启"}
        frames = svc.get_fresh_frames(3, 2.0)
        if len(frames) < 2:
            return {"ok": False, "error": "新鲜画面不足，无法确认稳定定位基准"}
        undist = cal._undistort if cal.camera_matrix is not None else None
        observations = []
        for frame in frames:
            result = detect_tray(
                frame, cal.tray_cfg, undist,
                check_aspect=not bool(cal.tray_cfg.get("fixed_px")),
            )
            if observation_reliable(result):
                observations.append(result.corners)
        if len(observations) < 2:
            return {"ok": False, "error": "当前画面未连续可靠定位到托盘，未修改核验基准"}
        stack = np.stack(observations)
        reference = np.median(stack, axis=0)
        jump = float(cal.tray_cfg.get("jump_px", 4.0))
        spread = float(np.linalg.norm(stack - reference, axis=2).max())
        if not np.isfinite(spread) or spread > jump:
            return {"ok": False,
                    "error": f"连续画面托盘角点波动 {spread:.1f}px，超过 {jump:.1f}px，未修改基准"}
        old_verify = [list(point) for point in cal.tray_cfg.get("verify_px") or []]
        cal.configure_tray({"verify_px": np.round(reference, 2).tolist()})
        with svc._detect_lock:
            svc._update_tray(frames)
        if not cal.tray_status.get("verified"):
            reason = (cal.tray_status.get("authorization_reason")
                      or "新基准复核失败，已恢复旧基准")
            cal.configure_tray({"verify_px": old_verify})
            with svc._detect_lock:
                svc._update_tray(frames)
            return {"ok": False, "error": reason}
        cal.save_config()
        return {"ok": True, "samples": len(observations),
                "max_spread_px": round(spread, 2),
                "verify_px": np.round(reference, 2).tolist(),
                "status": cal.tray_status}

    def tray_k1(save):
        from vision.tray import estimate_k1
        cal = svc.calibrator
        fr = svc.get_latest_raw_frame()
        if fr is None:
            return {"ok": False, "error": "无画面"}
        r = estimate_k1(fr, cal.tray_cfg)
        if r.get("ok") and save:
            cal.set_intrinsics(r["camera_matrix"], r["dist_coeffs"], persist=True)
            r["saved"] = cal.config_path
        return r

    def chess_snap(body):
        from tools.calib_intrinsics import find_corners
        chess.update({k: type(chess[k])(body[k]) for k in ("cols", "rows", "square") if body.get(k)})
        fr = svc.get_fresh_frames(1, 2.0)
        if not fr:
            return {"ok": False, "error": "无画面"}
        g = cv2.cvtColor(fr[0], cv2.COLOR_BGR2GRAY)
        c = find_corners(g, chess["cols"], chess["rows"])
        if c is None:
            return {"ok": False, "error": f"没找到 {chess['cols']}x{chess['rows']} 内角点棋盘格 (整块进画面, 别反光)"}
        os.makedirs(chess["dir"], exist_ok=True)
        p = os.path.join(chess["dir"], time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time()*1000)%1000:03d}.png")
        cv2.imwrite(p, fr[0])
        chess["last"] = c.reshape(-1, 2).tolist()
        return {"ok": True, "n": len(glob.glob(os.path.join(chess["dir"], "*.png")))}

    def chess_solve():
        from tools.calib_intrinsics import calibrate
        files = sorted(glob.glob(os.path.join(chess["dir"], "*.png")))
        r = calibrate(files, chess["cols"], chess["rows"], chess["square"], svc.calibrator.config_path)
        if r.get("ok"):
            svc.calibrator.set_intrinsics(r["camera_matrix"], r["dist_coeffs"], source="chessboard")
        return r

    oneshot = {"views": [], "size": None}

    def dist_oneshot(body):
        from tools.calib_intrinsics import detect_board, calibrate_views, write_intrinsics
        frs = svc.get_fresh_frames(5, 3.0)
        if not frs:
            return {"ok": False, "error": "无画面"}
        g = np.mean([cv2.cvtColor(f, cv2.COLOR_BGR2GRAY).astype(np.float32) for f in frs], 0)
        g = np.clip(g, 0, 255).astype(np.uint8)
        c, cr = detect_board(g)
        if c is None:
            return {"ok": False, "error": "没认出棋盘格: 整张纸要在画面里、压平、别反光; 太小就把纸放近/换大方格"}
        size = (g.shape[1], g.shape[0])
        if not body.get("add") or oneshot["size"] != size:
            oneshot["views"] = []
        oneshot["size"] = size
        oneshot["views"].append((c, cr))
        chess["last"] = c.tolist()
        r = calibrate_views(oneshot["views"], size)
        r["board"] = f"{cr[0]}x{cr[1]}"
        if r.get("ok"):
            cal = svc.calibrator
            write_intrinsics(r["camera_matrix"], r["dist_coeffs"], cal.config_path,
                             f"one-shot k1={r['k1']} k2={r['k2']} views={r['views']}")
            cal.set_intrinsics(r["camera_matrix"], r["dist_coeffs"])
            view["undist"] = True
            if cal.tray_mode:
                with svc._detect_lock:
                    svc._update_tray(svc.get_fresh_frames(3, 2.0))
            r["saved"] = cal.config_path
        r.pop("camera_matrix", None)
        r.pop("dist_coeffs", None)
        return r

    def dist_undo():
        cal = svc.calibrator
        data = _load_json(cal.config_path, {})
        prev = data.get("prev_intrinsics")
        if prev is None:
            if data.get("camera_matrix") is None:
                return {"ok": False, "error": "没有可恢复的内参"}
            cal.set_intrinsics(None, None, persist=True)
            src = "无内参 (不做去畸变)"
        else:
            cal.set_intrinsics(prev.get("camera_matrix"), prev.get("dist_coeffs"), persist=True,
                              source=prev.get("source") or "")
            src = prev.get("source") or "上一次内参"
        data = _load_json(cal.config_path, {})
        data.pop("prev_intrinsics", None)
        data["intrinsics_source"] = src
        with open(cal.config_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
        if cal.tray_mode:
            with svc._detect_lock:
                svc._update_tray(svc.get_fresh_frames(3, 2.0))
        return {"ok": True, "source": src}

    def chess_clear():
        for f in glob.glob(os.path.join(chess["dir"], "*.png")):
            os.remove(f)
        chess.pop("last", None)
        return {"ok": True, "n": 0}

    def regress_add(body):
        import shutil
        run, scan = os.path.basename(body.get("run", "")), os.path.basename(body.get("scan", ""))
        src = os.path.join(RUNS_DIR, run, scan.replace(".jpg", "_raw.jpg"))
        if not os.path.exists(src):
            return {"ok": False, "error": f"没有原图 {src}"}
        d = os.path.join(ROOT, args.regress_dir)
        os.makedirs(d, exist_ok=True)
        base = f"{run}_{os.path.splitext(scan)[0]}"
        shutil.copy(src, os.path.join(d, base + ".jpg"))
        targets = _load_json(os.path.join(RUNS_DIR, run, scan.replace(".jpg", ".json")), [])
        with open(os.path.join(d, base + ".json"), "w", encoding="utf-8") as f:
            json.dump({"note": body.get("note", ""), "targets": targets}, f, ensure_ascii=False, indent=1)
        hard = os.path.join(ROOT, "dataset", "hard_cases")          # 待标注的难例, 下次训练加进去
        os.makedirs(hard, exist_ok=True)
        shutil.copy(src, os.path.join(hard, base + ".jpg"))
        return {"ok": True, "path": os.path.join(args.regress_dir, base + ".jpg")}

    def _settings_reply(handler, fn):
        try:
            handler._json(fn())
        except _RequestBodyError:
            raise
        except Exception as e:
            code = getattr(e, "code", None)
            if isinstance(code, int) and 400 <= code < 600:
                handler._json({"ok": False, "error": str(e)}, code)
            else:
                log.error("设置接口异常 (%s)", type(e).__name__)
                handler._json({"ok": False, "error": "内部错误"}, 500)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, b, ctype, code=200, headers=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            if headers:
                for k, v in headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(b)

        def _json(self, obj, code=200):
            try:
                from webui.base import json_bytes as _jb
                self._send(_jb(obj), "application/json; charset=utf-8", code)
            except Exception:
                self._send(json.dumps(obj, ensure_ascii=False, default=str).encode(), "application/json; charset=utf-8", code)

        def _read_body(self, limit):
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get("Transfer-Encoding") is not None or len(lengths) > 1:
                raise _RequestBodyError(400, "不支持此请求体传输格式")
            raw = lengths[0].strip() if lengths else "0"
            if not raw.isascii() or not raw.isdecimal():
                raise _RequestBodyError(400, "Content-Length 无效")
            raw = raw.lstrip("0") or "0"
            ceiling = str(limit)
            if len(raw) > len(ceiling) or (len(raw) == len(ceiling) and raw > ceiling):
                raise _RequestBodyError(413, "请求体超过接口上限")
            n = int(raw)
            data = self.rfile.read(n) if n else b""
            if len(data) != n:
                raise _RequestBodyError(400, "请求体不完整")
            return data

        def _body(self):
            try:
                body = json.loads(self._read_body(MAX_JSON_BODY) or b"{}")
            except _RequestBodyError:
                raise
            except (ValueError, RecursionError):
                raise _RequestBodyError(400, "请求体不是有效 JSON") from None
            if not isinstance(body, dict):
                raise _RequestBodyError(400, "请求体必须是 JSON 对象")
            return body

        def _same_origin_ok(self) -> bool:
            if self.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
                return False
            origin = self.headers.get("Origin")
            if origin is None:
                return True
            parsed = urlparse(origin)
            host = self.headers.get("Host", "").strip().lower()
            return parsed.scheme in ("http", "https") and parsed.netloc.lower() == host

        def _guard(self, fn):
            try:
                if self.command == "POST" and not self._same_origin_ok():
                    self._json({"ok": False, "error": "拒绝跨站请求，请在调试台原页面操作",
                                "reason": "拒绝跨站请求，请在调试台原页面操作"}, 403)
                    return
                fn()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except _RequestBodyError as e:
                self.close_connection = True
                self._safe_json({"ok": False, "error": str(e)}, e.code)
            except (ValueError, KeyError, TypeError):
                log.warning("网页请求参数错误")
                self._safe_json({"ok": False, "error": "参数错误"}, 400)
            except Exception as e:
                log.error("网页请求处理异常 (%s)", type(e).__name__)
                self._safe_json({"ok": False, "error": "内部错误"}, 500)

        def _safe_json(self, obj, code):
            try:
                self._json(obj, code)
            except Exception:
                pass

        def do_GET(self):
            self._guard(self._get)

        def do_POST(self):
            self._guard(self._post)

        def _get(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path == "/":
                self._send(HTML.encode(), "text/html; charset=utf-8")
            elif u.path.startswith("/doc/"):
                # 文档只读: 仅 ROOT 与 ROOT/docs 下的 .pdf, 避免暴露其他敏感文件
                name = os.path.basename(unquote(u.path[len("/doc/"):]))
                if not name.lower().endswith(".pdf"):
                    self._json({"ok": False, "error": "只允许 .pdf"}, 404)
                    return
                for base in (ROOT, os.path.join(ROOT, "docs")):
                    base_r = os.path.realpath(base)
                    p = os.path.realpath(os.path.join(base_r, name))
                    if os.path.dirname(p) != base_r or not os.path.isfile(p):
                        continue
                    with open(p, "rb") as fh:
                        self._send(fh.read(), "application/pdf")
                    return
                self._json({"ok": False, "error": "文件不存在"}, 404)
            elif u.path == "/stream":
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=f")
                self.end_headers()
                try:
                    while True:
                        img, _ = svc.get_latest_frame_and_targets()
                        use_infer = False
                        if view.get("infer") and hasattr(svc, "get_latest_infer_frame"):
                            inf = svc.get_latest_infer_frame()
                            if inf is not None:      # 只读预览: 直接编码, 不画叠加层/不去畸变
                                img, use_infer = inf, True
                        if img is not None:
                            if not use_infer:
                                with preview_wb_lock:
                                    gains = dict(preview_wb)
                                img = apply_preview_white_balance(img, gains)
                            cal = svc.calibrator
                            if use_infer:
                                pass
                            elif view["undist"] and cal.camera_matrix is not None:
                                img = cv2.undistort(img, cal.camera_matrix, cal.dist_coeffs)
                            else:
                                ov = cal.tray_overlay_px() if cal.tray_mode else {}
                                if ov:
                                    good = cal.tray_status.get("detect_ok", False)
                                    cv2.polylines(img, [np.int32(ov["outer"])], True, (0, 255, 0) if good else (0, 0, 255), 1)
                                    cv2.polylines(img, [np.int32(ov["inner"])], True, (255, 255, 0), 1)
                                    o, ax, ay = [tuple(int(v) for v in p) for p in ov["axes"]]
                                    cv2.arrowedLine(img, o, ax, (0, 0, 255), 2, tipLength=0.15)
                                    cv2.arrowedLine(img, o, ay, (0, 255, 0), 2, tipLength=0.15)
                                    cv2.putText(img, "x", ax, cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 255), 1)
                                    cv2.putText(img, "y", ay, cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 1)
                                    for rp in ov["refs"]:
                                        cv2.drawMarker(img, (int(rp[0]), int(rp[1])), (255, 0, 255), cv2.MARKER_TILTED_CROSS, 12, 2)
                                if chess.get("last"):
                                    for q in chess["last"]:
                                        cv2.circle(img, (int(q[0]), int(q[1])), 2, (0, 200, 255), -1)
                            if not use_infer:        # 不往只读的推理副本上画任何东西
                                for p in calib_pts:
                                    cv2.circle(img, (int(p["u"]), int(p["v"])), 5, (255, 0, 255), 2)
                                for s_ in color_samples:
                                    cv2.circle(img, (int(s_["u"]), int(s_["v"])), 4, (0, 255, 255), 1)
                            ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 75])
                            self.wfile.write(b"--f\r\nContent-Type: image/jpeg\r\n\r\n" + jpg.tobytes() + b"\r\n")
                        time.sleep(0.08)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            elif u.path == "/api/status":
                rep = svc.self_check(log=False)
                cal = rep["calibration"]
                self._json({"camera": rep["camera"]["desc"], "fps": round(svc.fps, 1),
                            "camera_fps": rep["camera"]["fps"], "engine": rep["engine"]["desc"],
                            "calib": f"{cal['points']} 点, 误差 {cal['reproj_error_mm']} mm, "
                                     f"{'已标定' if cal['calibrated'] else '未标定'}",
                            "problems": rep["problems"], "hints": rep.get("hints", []),
                            "last_scan": svc.last_scan,
                            "arm": arm["client"] is not None, "tray_mode": svc.calibrator.tray_mode,
                            "tray": svc.calibrator.tray_status, **diagnostic_status()})
            elif u.path == "/api/pixel":
                hh = float(q.get("h", ["0"])[0] or 0)
                x, y = svc.calibrator.pixel_to_robot(float(q["u"]), float(q["v"]), hh)
                self._json({"x_mm": round(x, 1), "y_mm": round(y, 1)})
            elif u.path == "/api/hsv":
                try:
                    self._json(sample_color(svc, svc.get_latest_raw_frame(), q["u"], q["v"]))
                except ValueError as e:
                    self._json({"ok": False, "error": str(e), "reason": str(e)}, 400)
                except RuntimeError as e:
                    self._json({"ok": False, "error": str(e), "reason": str(e)}, 409)
            elif u.path == "/api/conf":
                eng = getattr(svc.detector, "engine", None)
                if eng is not None:
                    eng.conf_thresh = float(q.get("value", 0.4))
                self._json({"ok": eng is not None})
            elif u.path == "/api/arm":
                c = arm["client"]
                st = c.latest_status if c else None
                self._json({"ok": st is not None, "x_mm": getattr(st, "cur_x_mm", None),
                            "y_mm": getattr(st, "cur_y_mm", None)})
            elif u.path == "/api/calib/list":
                self._json({"points": calib_pts})
            elif u.path == "/api/camera":
                self._json(camera_get())
            elif u.path == "/api/preview-wb":
                self._json(preview_wb_get())
            elif u.path == "/api/wb":
                self._json(wb_get())
            elif u.path == "/api/wb/map":
                result, code = white_map_http.status()
                self._json(result, code)
            elif u.path == "/api/tray":
                self._json(tray_get())
            elif u.path == "/calib_board.pdf":
                pdf = os.path.join(ROOT, "tools", "calib_board_A4.pdf")
                if not os.path.exists(pdf):
                    from tools.calib_intrinsics import make_board_pdf
                    make_board_pdf(pdf)
                with open(pdf, "rb") as fh:
                    self._send(fh.read(), "application/pdf")
            elif u.path == "/api/chess":
                self._json({**{k: chess[k] for k in ("cols", "rows", "square")},
                            "n": len(glob.glob(os.path.join(chess["dir"], "*.png"))),
                            "undistort": svc.calibrator.camera_matrix is not None, "view_undist": view["undist"]})
            elif u.path == "/api/color/list":
                self._json({"samples": color_samples})
            elif u.path == "/screen.png":
                self._send(screen_png(), "image/png")
            elif u.path == "/screen":
                from webui.screen import SCREEN_HTML
                self._send(SCREEN_HTML.encode(), "text/html; charset=utf-8")
            elif u.path == "/api/runs":
                self._json({"runs": list_runs()})
            elif u.path == "/api/run":
                r = _load_json(os.path.join(RUNS_DIR, os.path.basename(q.get("id", "")), "report.json"), {})
                self._json(r or {"items": [], "events": []})
            elif u.path.startswith("/runs/"):
                parts = u.path.split("/")
                p = os.path.join(RUNS_DIR, os.path.basename(parts[2]), os.path.basename(parts[-1])) if len(parts) >= 4 else ""
                if p and os.path.isfile(p):
                    self._send(open(p, "rb").read(), "image/jpeg")
                else:
                    self.send_error(404)
            elif u.path in ("/static/app.css", "/static/common.js", "/static/screen_grid.js"):
                from webui.base import read_static, guess_type
                name = u.path.rsplit("/", 1)[-1]
                b = read_static(name)
                if b is None:
                    self.send_error(404)
                else:
                    self._send(b, guess_type(name))
            elif _webui_comm is not None and u.path in ("/comm", "/flow", "/run"):
                h = _wpages.page(u.path)
                if h:
                    self._send(h.encode(), "text/html; charset=utf-8")
                else:
                    self.send_error(404)
            elif _webui_comm is not None and u.path == "/api/comm/state":
                self._json(_webui_comm.snapshot())
            elif _webui_comm is not None and u.path == "/api/comm/ports":
                self._json({"ports": _webui_comm.list_ports()})
            elif _webui_comm is not None and u.path == "/api/comm/logs.txt":
                self._send(_webui_comm.export_logs().encode("utf-8"), "text/plain; charset=utf-8",
                           headers={"Cache-Control": "no-store"})
            elif _webui_flow is not None and u.path == "/api/flow/state":
                self._json(_webui_flow.snapshot())
            elif _webui_flow is not None and u.path == "/api/flow/scan_image.jpg":
                raw_id = q.get("id")
                scan_id = None
                if raw_id is not None and raw_id != "":
                    if not raw_id.isascii() or not raw_id.isdecimal():
                        self.send_error(404)
                        return
                    scan_id = int(raw_id)
                    if scan_id <= 0:
                        self.send_error(404)
                        return
                kind = q.get("kind", "annotated")
                if kind not in ("annotated", "raw", "infer"):
                    self.send_error(404)
                    return
                data = _webui_flow.get_scan_image(scan_id, kind)
                if not data:
                    self.send_error(404)
                else:
                    self._send(data, "image/jpeg", headers={"Cache-Control": "no-store"})
            elif _webui_flow is not None and u.path == "/api/run/state":
                d = _webui_flow.snapshot()
                d["running"] = _webui_flow.running()
                d["screen_seq"] = _screen_snapshot()[2]
                self._json(d)
            elif _webui_flow is not None and u.path == "/api/run/slot_image":
                try:
                    slot = int(q.get("slot", ""))
                except (TypeError, ValueError):
                    self.send_error(404)
                    return
                data = _webui_flow.get_slot_image(slot) if 1 <= slot <= 6 else None
                if not data:
                    self.send_error(404)
                else:
                    self._send(data, "image/jpeg", headers={"Cache-Control": "no-store"})
            elif _wpages is not None and u.path == "/settings":
                h = _wpages.page("/settings")
                if h:
                    self._send(h.encode(), "text/html; charset=utf-8")
                else:
                    self.send_error(404)
            elif _webui_settings is not None and u.path == "/api/settings/models":
                _settings_reply(self, _webui_settings.list)
            else:
                self.send_error(404)

        def _post(self):
            u = urlparse(self.path).path
            if u == "/api/scan":
                ts, _ = svc.scan()
                self._json({"targets": [t2d(t) for t in ts], "stat": svc.last_scan})
            elif u == "/api/snap":
                fr = svc.get_fresh_frames(1, 2.0)
                os.makedirs(args.snap_dir, exist_ok=True)
                p = os.path.join(args.snap_dir, time.strftime("%Y%m%d_%H%M%S") + ".jpg")
                if fr:
                    cv2.imwrite(p, fr[0], [cv2.IMWRITE_JPEG_QUALITY, 95])
                self._json({"path": p if fr else "无图像"})
            elif u == "/api/calib/add":
                calib_pts.append(self._body())
                self._json({"n": len(calib_pts)})
            elif u == "/api/calib/clear":
                calib_pts.clear()
                self._json({"n": 0})
            elif u == "/api/calib/solve":
                self._json(solve_calib(svc, calib_pts, args.cam_height))
            elif u == "/api/roi":
                pts = self._body().get("points", [])
                save_roi(pts)
                if hasattr(svc.detector, "set_roi"):
                    svc.detector.set_roi(pts)
                self._json({"ok": True, "roi": pts})
            elif u == "/api/goto":
                b = self._body()
                self._json(goto(b["u"], b["v"], b.get("h", 0)))
            elif u == "/api/camera":
                self._json(camera_set(self._body()))
            elif u == "/api/camera/reset_defaults":
                res, code = camera_reset_defaults()
                self._json(res, code)
            elif u == "/api/camera/power_line":
                res, code = camera_power_line(self._body())
                self._json(res, code)
            elif u == "/api/camera/wb_freeze":
                res, code = camera_wb_freeze(self._body())
                self._json(res, code)
            elif u == "/api/preview-wb":
                try:
                    self._json(preview_wb_set(self._body()))
                except ValueError as e:
                    self._json({"ok": False, "error": str(e)}, 400)
            elif u == "/api/wb":
                self._json(wb_set(self._body()))
            elif u in ("/api/wb/map/config", "/api/wb/map/build", "/api/wb/map/load"):
                result, code = white_map_http.post(u.rsplit("/", 1)[-1], self._body())
                self._json(result, code)
            elif u == "/api/color/add":
                b = self._body()
                try:
                    smp = sample_color(svc, svc.get_latest_raw_frame(), b["u"], b["v"])
                    if smp:
                        smp.update(color=b.get("color", "red"), u=b["u"], v=b["v"])
                        color_samples.append(smp)
                    self._json(smp)
                except ValueError as e:
                    self._json({"ok": False, "error": str(e), "reason": str(e)}, 400)
                except RuntimeError as e:
                    self._json({"ok": False, "error": str(e), "reason": str(e)}, 409)
            elif u == "/api/color/clear":
                color_samples.clear()
                self._json({"ok": True})
            elif u == "/api/color/preview":
                self._json(color_solve(True))
            elif u == "/api/color/solve":
                self._json(color_solve())
            elif u == "/api/color/force_class":
                self._json(color_force_class(self._body()))
            elif u == "/api/color/accept_hsv":
                self._json(color_accept_hsv(self._body()))
            elif u == "/api/tray":
                self._json(tray_set(self._body()))
            elif u == "/api/tray/fixed":
                self._json(tray_fixed(self._body()))
            elif u == "/api/tray/redetect":
                self._json(tray_redetect())
            elif u == "/api/tray/verify":
                self._json(tray_verify())
            elif u == "/api/tray/k1":
                self._json(tray_k1(bool(self._body().get("save"))))
            elif u == "/api/chess/snap":
                self._json(chess_snap(self._body()))
            elif u == "/api/chess/solve":
                self._json(chess_solve())
            elif u == "/api/dist/oneshot":
                self._json(dist_oneshot(self._body()))
            elif u == "/api/dist/undo":
                self._json(dist_undo())
            elif u == "/api/chess/clear":
                self._json(chess_clear())
            elif u == "/api/view":
                body = self._body()
                error = None
                if "show_rejected" in body or "mask_outside_roi" in body:
                    from vision.config import race_mode
                    with svc._detect_lock:
                        det = svc.detector
                        if "show_rejected" in body and hasattr(det, "show_rejected"):
                            det.show_rejected = bool(body["show_rejected"])
                        if "mask_outside_roi" in body and hasattr(det, "mask_outside_roi"):
                            requested = bool(body["mask_outside_roi"])
                            if requested != det.mask_outside_roi:
                                if race_mode():
                                    error = "比赛模式禁止修改推理掩膜"
                                else:
                                    det.mask_outside_roi = requested
                if "undist" in body:
                    view["undist"] = bool(body.get("undist"))
                if "infer" in body:
                    on = bool(body.get("infer"))
                    try:
                        view["infer"] = bool(svc.set_infer_preview_enabled(on)) if hasattr(
                            svc, "set_infer_preview_enabled") else False
                    except Exception:
                        log.exception("切换推理输入图预览失败")
                        view["infer"] = False
                result = {**view, **diagnostic_status()}
                if error:
                    result.update(ok=False, error=error)
                self._json(result)
            elif u == "/api/regress/add":
                self._json(regress_add(self._body()))
            elif _webui_comm is not None and u == "/api/comm/connect":
                self._json(_webui_comm.connect(self._body()))
            elif _webui_comm is not None and u == "/api/comm/mock":
                self._json(_webui_comm.connect_mock())
            elif _webui_comm is not None and u == "/api/comm/disconnect":
                self._json(_webui_comm.disconnect())
            elif _webui_comm is not None and u == "/api/comm/send":
                self._json(_webui_comm.send(self._body()))
            elif _webui_comm is not None and u == "/api/comm/logs/limit":
                self._json(_webui_comm.set_log_limit(self._body()))
            elif _webui_comm is not None and u == "/api/comm/logs/clear":
                self._json(_webui_comm.clear_logs())
            elif _webui_flow is not None and u == "/api/flow/scan":
                self._json(_webui_flow.scan())
            elif _webui_flow is not None and u == "/api/flow/plan":
                self._json(_webui_flow.plan())
            elif _webui_flow is not None and u == "/api/flow/exec":
                self._json(_webui_flow.exec_one(self._body()))
            elif _webui_flow is not None and u == "/api/flow/shake":
                self._json(_webui_flow.shake())
            elif _webui_flow is not None and u == "/api/flow/reset":
                self._json(_webui_flow.reset())
            elif _webui_flow is not None and u == "/api/run/start":
                self._json(_webui_flow.start_full(self._body()))
            elif _webui_flow is not None and u == "/api/run/stop":
                self._json(_webui_flow.stop_full())
            elif _webui_flow is not None and u == "/api/run/restart":
                self._json(_webui_flow.restart_full(self._body()))
            elif _webui_flow is not None and u == "/api/run/precheck":
                self._json(_webui_flow.refresh_precheck())
            elif _webui_flow is not None and u == "/api/run/estop":
                c = _webui_flow.client
                self._json({"ok": bool(c and getattr(c, "is_connected", False) and c.send_estop())}
                           if (c and getattr(c, "is_connected", False)) else {"ok": False, "error": "未连接"})
            elif _webui_settings is not None and u == "/api/settings/switch":
                _settings_reply(self, lambda: _webui_settings.switch(self._body()))
            else:
                self.send_error(404)

    srv = ThreadingHTTPServer((args.host, args.port), H)
    log.info("网页调试台监听 %s:%d (Ctrl+C 退出)", args.host, args.port)
    log.warning("网页调试台无口令，仅限调试网络使用")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        svc.stop()
        if arm["client"]:
            arm["client"].disconnect()


def solve_calib(svc, pts, cam_height):
    cal = svc.calibrator
    if cal.tray_mode:
        # 托盘模式: 点击的点换算成托盘坐标存为参考点 (1 点也行, >=2 点自动求旋转, >=5 点残差修正)
        if not pts:
            return {"ok": False, "error": "托盘模式: 至少点 1 个参考点 (建议 2 点以上, 9 点最好)"}
        if cal.tray_H is None:
            return {"ok": False, "error": "托盘还没定位成功, 先在「托盘」页检查"}
        if cam_height:
            cal.cam_height_mm = float(cam_height)
        st = cal.set_tray_ref_points([(p["u"], p["v"]) for p in pts], [(p["x"], p["y"]) for p in pts])
        cal.save_config()
        return {"ok": True, "mode": "tray", "ref_points": st.get("ref_points"), "per_point_mm": st.get("per_point_mm"),
                "angle_deg": st.get("angle_deg"), "mirror": st.get("mirror"), "scale": st.get("scale"),
                "warn": st.get("warn", ""), "saved": cal.config_path}
    if len(pts) < 4:
        return {"ok": False, "error": "至少 4 个点 (建议托盘内均匀 9 点)"}
    try:
        cal.set_calibration_points([(p["u"], p["v"]) for p in pts], [(p["x"], p["y"]) for p in pts])
    except Exception as e:
        return {"ok": False, "error": str(e)}
    fr = svc.get_latest_raw_frame()
    if fr is not None:
        cal.image_size = (fr.shape[1], fr.shape[0])
    if cam_height:
        cal.cam_height_mm = float(cam_height)
    cal.save_config()
    res = []
    for p in pts:
        x, y = cal.pixel_to_robot(p["u"], p["v"])
        res.append(round(float(np.hypot(x - p["x"], y - p["y"])), 2))
    return {"ok": True, "reproj_error_mm": round(cal.reproj_error_mm, 2), "per_point_mm": res,
            "saved": cal.config_path, "tip": "单点误差 > 2mm 的点建议重新点选" if max(res) > 2 else ""}


def save_roi(pts):
    from vision.config import DEFAULT_CONFIG_PATH
    p = os.environ.get("IS_VISION_CONFIG") or DEFAULT_CONFIG_PATH
    data = {}
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    data.setdefault("detect", {})["roi"] = [[int(a), int(b)] for a, b in pts]
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def main():
    ap = argparse.ArgumentParser(description="视觉调试工具")
    sub = ap.add_subparsers(dest="cmd")
    for name in ("web", "check", "capture", "bench", "regress"):
        p = sub.add_parser(name)
        p.add_argument("--camera", default="", help="uvc|hikrobot|replay|synthetic (覆盖配置)")
        p.add_argument("--replay", default="", help="回放图片目录/视频")
        p.add_argument("--model", default="", help="指定模型文件")
        p.add_argument("--backend", default="", help="yolo|hsv_color")
        if name == "web":
            p.add_argument("--port", type=int, default=8090)
            p.add_argument("--host", default=os.environ.get("IS_WEB_HOST") or "0.0.0.0",
                           help="监听地址 (默认 0.0.0.0)，仅限可信调试网络")
            p.add_argument("--no-auth", action="store_true", help="已废弃，无作用")
            p.add_argument("--arm", action="store_true", help="连接下位机, 标定时自动读取机械臂坐标")
            p.add_argument("--snap-dir", default="tools/calib_images")
            p.add_argument("--cam-height", type=float, default=0, help="镜头到托盘面高度 mm (视差校正)")
            p.add_argument("--force", action="store_true", help="比赛程序运行中也强制启动")
            p.add_argument("--regress-dir", default="dataset/regression")
        if name == "regress":
            p.add_argument("--dir", default=os.path.join(ROOT, "dataset", "regression"))
        if name == "check":
            p.add_argument("--images", default="")
            p.add_argument("-n", type=int, default=3)
        if name == "capture":
            p.add_argument("--out", default="tools/calib_images")
            p.add_argument("--interval", type=float, default=1.0)
            p.add_argument("--count", type=int, default=100)
        if name == "bench":
            p.add_argument("-n", type=int, default=50)
    a = ap.parse_args()
    if not a.cmd:
        ap.print_help()
        return
    {"web": cmd_web, "check": cmd_check, "capture": cmd_capture, "bench": cmd_bench,
     "regress": cmd_regress}[a.cmd](a)


if __name__ == "__main__":
    main()
