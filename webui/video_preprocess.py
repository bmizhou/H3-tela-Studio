# -*- coding: utf-8 -*-
"""视频预处理工作台（numpy + onnxruntime + ffmpeg，支持 DirectML GPU 加速与 CPU 回退）。

支持 5 种预处理方案：
1. face_blur           ：仅脸部模糊（复用 YuNet）
2. face_blur_landmarks ：脸部/头发模糊 + 眉眼折线与嘴唇关键点（类似 crush 预处理）
3. face_white          ：原片人脸白模（YuNet + Depth-Anything-V2 深度浮雕）
4. seg_pose            ：人像分割涂色（红发/绿脸/蓝身）+ 全身姿态骨架 + 面部关键点
5. pose_only           ：纯黑底全身姿态骨架 + 面部关键点（可直接配 ControlNet 使用）
"""
import gc
import json
import math
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # 便携版 embeddable Python 不会自动把脚本目录加入 sys.path
import face_blur

ROOT = Path(__file__).resolve().parent
HOME = ROOT.parent
ASSETS = HOME / "assets"
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)

MODELS = {
    "yunet": {
        "name": "YuNet 人脸检测",
        "path": ASSETS / "face" / "face_detection_yunet_2023mar.onnx",
        "size_mb": 0.2,
        "required_for": ["face_blur", "face_blur_landmarks", "face_white"],
        "urls": [
            "https://huggingface.co/opencv/face_detection_yunet/resolve/main/face_detection_yunet_2023mar.onnx",
            "https://hf-mirror.com/opencv/face_detection_yunet/resolve/main/face_detection_yunet_2023mar.onnx",
            "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
        ],
    },
    "seg": {
        "name": "人像部位分割 (Selfie Multiclass)",
        "path": ASSETS / "preprocess" / "selfie_multiclass_256x256.onnx",
        "size_mb": 15.7,
        "required_for": ["face_blur_landmarks", "seg_pose"],
        "urls": [
            "https://huggingface.co/FreeHugsForRobots/ps-skin-seg/resolve/main/selfie_multiclass_256x256.onnx",
            "https://hf-mirror.com/FreeHugsForRobots/ps-skin-seg/resolve/main/selfie_multiclass_256x256.onnx",
        ],
    },
    "dwpose": {
        "name": "DWPose 全身姿态与面部关键点",
        "path": ASSETS / "preprocess" / "dw-ll_ucoco_384.onnx",
        "size_mb": 128.2,
        "required_for": ["face_blur_landmarks", "seg_pose", "pose_only"],
        "urls": [
            "https://huggingface.co/yzd-v/DWPose/resolve/main/dw-ll_ucoco_384.onnx",
            "https://hf-mirror.com/yzd-v/DWPose/resolve/main/dw-ll_ucoco_384.onnx",
        ],
    },
}

MODES = ("face_blur", "face_blur_landmarks", "face_white", "seg_pose", "pose_only")

# COCO-17 躯干连接与配色 (R, G, B)
BODY_EDGES = [
    (15, 13, (0, 200, 255)), (13, 11, (0, 170, 255)),
    (16, 14, (0, 255, 140)), (14, 12, (0, 220, 100)),
    (11, 12, (80, 140, 255)), (5, 11, (60, 180, 255)), (6, 12, (60, 255, 180)),
    (5, 6, (255, 180, 60)),
    (5, 7, (255, 120, 60)), (7, 9, (255, 70, 70)),
    (6, 8, (180, 255, 60)), (8, 10, (120, 255, 80)),
    (1, 2, (200, 120, 255)), (0, 1, (200, 120, 255)), (0, 2, (200, 120, 255)),
    (1, 3, (170, 90, 255)), (2, 4, (170, 90, 255)),
]

HAND_EDGES = [
    (0, 1), (1, 2), (2, 3), (3, 4),
    (0, 5), (5, 6), (6, 7), (7, 8),
    (0, 9), (9, 10), (10, 11), (11, 12),
    (0, 13), (13, 14), (14, 15), (15, 16),
    (0, 17), (17, 18), (18, 19), (19, 20),
]

_SESSIONS = {}


def _libs():
    return face_blur._libs()


def device_info(extra_dirs=None):
    """返回当前 onnxruntime 版本及 DirectML GPU Provider 可用性。"""
    _, ort = _libs()
    providers = list(ort.get_available_providers())
    dml = "DmlExecutionProvider" in providers
    return {
        "dml_available": dml,
        "gpu_available": dml,
        "cuda_available": dml,
        "providers": providers,
        "ort_version": getattr(ort, "__version__", ""),
    }


def release_sessions():
    """释放缓存的 ONNX 推理会话，回收显存与内存。"""
    _SESSIONS.clear()
    try:
        import face_white
        face_white.release()
    except Exception:
        pass
    gc.collect()


def _get_session(key, device="auto", device_id=0, extra_dirs=None):
    """获取或创建指定模型与设备的 ONNX 推理会话（优先 DirectML GPU，失败自动回退 CPU），返回 (sess, actual_provider)。"""
    dev_id = int(device_id or 0)
    dev_mode = str(device or "auto").lower()
    want_dml = (dev_mode != "cpu") and device_info(extra_dirs)["dml_available"]
    cache_key = (key, want_dml, dev_id)
    if cache_key in _SESSIONS:
        return _SESSIONS[cache_key]

    _, ort = _libs()
    info = MODELS.get(key)
    if not info:
        raise RuntimeError(f"未知预处理模型：{key}")
    p = info["path"]
    if not p.is_file():
        raise RuntimeError(f"缺少预处理模型 {info['name']}（{p.name}），请先点击「一键下载模型」")
    model_bytes = p.read_bytes()

    sess = None
    actual = "CPUExecutionProvider"
    if want_dml:
        try:
            opt = ort.SessionOptions()
            opt.log_severity_level = 3
            opt.enable_mem_pattern = False
            opt.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            dml_opts = {"performance_preference": "high_performance", "device_filter": "gpu"}
            sess = ort.InferenceSession(
                model_bytes,
                sess_options=opt,
                providers=[("DmlExecutionProvider", dml_opts), "CPUExecutionProvider"],
            )
            provs = sess.get_providers() if hasattr(sess, "get_providers") else []
            actual = provs[0] if provs else "CPUExecutionProvider"
        except Exception:
            sess = None

    if sess is None:
        opt = ort.SessionOptions()
        opt.log_severity_level = 3
        sess = ort.InferenceSession(model_bytes, sess_options=opt, providers=["CPUExecutionProvider"])
        actual = "CPUExecutionProvider"
        cache_key = (key, False, dev_id)

    _SESSIONS[cache_key] = (sess, actual)
    return sess, actual


def _run_with_fallback(key, feed_fn, device="auto", device_id=0, extra_dirs=None):
    """执行 ONNX 推理；若 DirectML 运行期失败，则淘汰会话并自动回退到 CPU 重试。"""
    dev_id = int(device_id or 0)
    sess, prov = _get_session(key, device=device, device_id=dev_id, extra_dirs=extra_dirs)
    in_name = sess.get_inputs()[0].name
    try:
        return sess.run(None, {in_name: feed_fn()}), prov
    except Exception:
        if prov != "DmlExecutionProvider":
            raise
        _SESSIONS.pop((key, True, dev_id), None)
        sess_cpu, prov_cpu = _get_session(key, device="cpu", device_id=dev_id, extra_dirs=extra_dirs)
        in_cpu = sess_cpu.get_inputs()[0].name
        return sess_cpu.run(None, {in_cpu: feed_fn()}), prov_cpu


def model_status(models_dir=None, depth_model=""):
    """返回各预处理模型就绪情况，以及 5 种模式是否可用。"""
    items = {}
    for k, m in MODELS.items():
        p = m["path"]
        ok = p.is_file() and p.stat().st_size > 1024
        items[k] = {
            "key": k,
            "name": m["name"],
            "file": p.name,
            "exists": ok,
            "size_mb": round(p.stat().st_size / (1024 * 1024), 1) if ok else m["size_mb"],
            "can_download": bool(m["urls"]),
        }
    depth_st = {"exists": False, "graph_ok": False, "use": "", "error": "", "link": "", "hint": ""}
    try:
        import face_white as fw
        graph_ok = fw.GRAPH.is_file() and fw.GRAPH_INFO.is_file()
        use_model, derr = fw.pick_model(depth_model, models_dir)
        depth_st = {
            "exists": bool(use_model and graph_ok),
            "graph_ok": graph_ok,
            "use": use_model or "",
            "error": ("" if graph_ok else f"缺少深度网络结构文件：{fw.GRAPH.name}（请从上游 v2.1 压缩包复制 assets/depth/）") or derr,
            "link": fw.DOWNLOAD,
            "hint": fw.FILE_HINT,
        }
    except Exception as e:
        depth_st["error"] = str(e)
    modes = {
        "face_blur": items["yunet"]["exists"],
        "face_blur_landmarks": items["dwpose"]["exists"] and (items["seg"]["exists"] or items["yunet"]["exists"]),
        "face_white": bool(items["yunet"]["exists"] and depth_st["exists"]),
        "seg_pose": items["seg"]["exists"] and items["dwpose"]["exists"],
        "pose_only": items["dwpose"]["exists"],
    }
    return {"models": items, "modes": modes, "depth": depth_st}


def download_model(key, progress_cb=None):
    """下载单个或全部缺失的预处理模型（先主源 HuggingFace，失败切 hf-mirror）。"""
    keys = ["yunet", "seg", "dwpose"] if key == "all" else [key]
    done = []
    for k in keys:
        info = MODELS.get(k)
        if not info or not info["urls"]:
            continue
        dst = info["path"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_file() and dst.stat().st_size > 1024:
            done.append(k)
            continue
        last_err = None
        for url in info["urls"]:
            tmp = dst.with_suffix(".tmp")
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "H3-tela-Studio"})
                with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
                    total = int(r.headers.get("Content-Length") or 0)
                    got = 0
                    while True:
                        chunk = r.read(256 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                        got += len(chunk)
                        if progress_cb:
                            progress_cb(k, info["name"], got, total)
                os.replace(tmp, dst)
                _SESSIONS.pop(k, None)
                done.append(k)
                last_err = None
                break
            except Exception as e:
                last_err = e
                tmp.unlink(missing_ok=True)
        if last_err is not None:
            raise RuntimeError(f"下载 {info['name']} 失败：{last_err}")
    return done


def _resize_bilinear(img, out_h, out_w):
    """纯 NumPy 双线性缩放：img 为 (H, W) 或 (H, W, C) float32/uint8。"""
    np, _ = _libs()
    h, w = img.shape[0], img.shape[1]
    if h == out_h and w == out_w:
        return img.astype(np.float32, copy=False)
    ys = np.linspace(0, max(0, h - 1), out_h, dtype=np.float32)
    xs = np.linspace(0, max(0, w - 1), out_w, dtype=np.float32)
    y0 = np.floor(ys).astype(np.int32)
    x0 = np.floor(xs).astype(np.int32)
    y1 = np.minimum(y0 + 1, h - 1)
    x1 = np.minimum(x0 + 1, w - 1)
    wy = (ys - y0).astype(np.float32)[:, None]
    wx = (xs - x0).astype(np.float32)[None, :]
    if img.ndim == 3:
        wy = wy[:, :, None]
        wx = wx[:, :, None]
    iy0, ix0 = y0[:, None], x0[None, :]
    iy1, ix1 = y1[:, None], x1[None, :]
    top = img[iy0, ix0].astype(np.float32, copy=False) * (np.float32(1.0) - wx) + img[iy0, ix1].astype(np.float32, copy=False) * wx
    bot = img[iy1, ix0].astype(np.float32, copy=False) * (np.float32(1.0) - wx) + img[iy1, ix1].astype(np.float32, copy=False) * wx
    return (top * (np.float32(1.0) - wy) + bot * wy).astype(np.float32, copy=False)


def _run_seg(rgb, device="auto", device_id=0, extra_dirs=None):
    """运行人像部位分割，返回 (cls_256, probs_256, person_bbox_or_none, provider)。
    类别：0=背景, 1=头发, 2=身体皮肤, 3=脸部皮肤, 4=衣服, 5=其他。
    """
    np, _ = _libs()
    h, w = rgb.shape[:2]
    inp = (_resize_bilinear(rgb, 256, 256) / np.float32(255.0)).astype(np.float32, copy=False)
    outs, prov = _run_with_fallback("seg", lambda: inp[None], device=device, device_id=device_id, extra_dirs=extra_dirs)
    logits = outs[0][0]  # (256, 256, 6)
    ex = np.exp(logits - np.max(logits, axis=-1, keepdims=True))
    probs_256 = ex / np.sum(ex, axis=-1, keepdims=True)
    cls_256 = np.argmax(logits, axis=-1).astype(np.uint8)
    bbox = None
    ys, xs = np.nonzero(cls_256 > 0)
    if len(xs) >= 2:
        bbox = (
            float(xs.min()) * w / 256.0,
            float(ys.min()) * h / 256.0,
            float(xs.max() + 1) * w / 256.0,
            float(ys.max() + 1) * h / 256.0,
        )
    return cls_256, probs_256, bbox, prov


def _run_dwpose(rgb, bbox=None, device="auto", device_id=0, extra_dirs=None):
    """运行 DWPose，返回 (pts_133x2_in_frame, scores_133, provider)。"""
    np, _ = _libs()
    h, w = rgb.shape[:2]
    if bbox is not None:
        x1, y1, x2, y2 = bbox
        bw, bh = max(16.0, x2 - x1), max(16.0, y2 - y1)
        cx, cy = (x1 + x2) * 0.5, (y1 + y2) * 0.5
        half_w, half_h = bw * 0.625, bh * 0.625
        # 按 3:4 (288:384) 调整裁剪框避免拉伸
        if half_w / half_h > 288.0 / 384.0:
            half_h = half_w * (384.0 / 288.0)
        else:
            half_w = half_h * (288.0 / 384.0)
    else:
        cx, cy = w * 0.5, h * 0.5
        if w / max(1.0, h) > 288.0 / 384.0:
            half_w = w * 0.52
            half_h = half_w * (384.0 / 288.0)
        else:
            half_h = h * 0.52
            half_w = half_h * (288.0 / 384.0)

    cx1, cy1 = cx - half_w, cy - half_h
    cx2, cy2 = cx + half_w, cy + half_h
    crop_w, crop_h = max(1.0, cx2 - cx1), max(1.0, cy2 - cy1)

    # 双线性采样映射原图到 (384, 288)
    ys = np.linspace(cy1, cy2, 384, dtype=np.float32)
    xs = np.linspace(cx1, cx2, 288, dtype=np.float32)
    valid_y = (ys >= 0) & (ys <= h - 1)
    valid_x = (xs >= 0) & (xs <= w - 1)
    yi = np.clip(ys, 0, h - 1)
    xi = np.clip(xs, 0, w - 1)
    y0 = np.floor(yi).astype(np.int32)
    x0 = np.floor(xi).astype(np.int32)
    y1 = np.minimum(y0 + 1, h - 1)
    x1 = np.minimum(x0 + 1, w - 1)
    wy = (yi - y0).astype(np.float32)[:, None, None]
    wx = (xi - x0).astype(np.float32)[None, :, None]
    iy0, ix0 = y0[:, None], x0[None, :]
    iy1, ix1 = y1[:, None], x1[None, :]
    top = rgb[iy0, ix0].astype(np.float32, copy=False) * (np.float32(1.0) - wx) + rgb[iy0, ix1].astype(np.float32, copy=False) * wx
    bot = rgb[iy1, ix0].astype(np.float32, copy=False) * (np.float32(1.0) - wx) + rgb[iy1, ix1].astype(np.float32, copy=False) * wx
    patch = (top * (np.float32(1.0) - wy) + bot * wy).astype(np.float32, copy=False)
    mask_in = (valid_y[:, None] & valid_x[None, :])[..., None]
    patch = np.where(mask_in, patch, np.float32(0.0))

    # MMPose DWPose 标准 BGR + ImageNet 均值方差
    bgr = patch[:, :, ::-1]
    mean = np.array([123.675, 116.28, 103.53], dtype=np.float32)
    std = np.array([58.395, 57.12, 57.375], dtype=np.float32)
    norm = ((bgr - mean) / std).astype(np.float32, copy=False).transpose(2, 0, 1)[None]  # (1, 3, 384, 288)

    (simcc_x, simcc_y), prov = _run_with_fallback(
        "dwpose", lambda: norm, device=device, device_id=device_id, extra_dirs=extra_dirs
    )
    sx = simcc_x[0]  # (133, 576)
    sy = simcc_y[0]  # (133, 768)
    ix = np.argmax(sx, axis=-1)
    iy = np.argmax(sy, axis=-1)
    vx = sx[np.arange(sx.shape[0]), ix]
    vy = sy[np.arange(sy.shape[0]), iy]
    scores = np.minimum(vx, vy)
    px = (ix.astype(np.float32) / 2.0) / 288.0 * crop_w + cx1
    py = (iy.astype(np.float32) / 2.0) / 384.0 * crop_h + cy1
    pts = np.stack([px, py], axis=-1)
    return pts, scores, prov


def _draw_dot(img, x, y, r, color):
    h, w = img.shape[:2]
    ix, iy = int(round(x)), int(round(y))
    if ix < -r or iy < -r or ix >= w + r or iy >= h + r:
        return
    x0, x1 = max(0, ix - r), min(w, ix + r + 1)
    y0, y1 = max(0, iy - r), min(h, iy + r + 1)
    if x1 <= x0 or y1 <= y0:
        return
    np, _ = _libs()
    yy = np.arange(y0, y1, dtype=np.int32)[:, None]
    xx = np.arange(x0, x1, dtype=np.int32)[None, :]
    m = (xx - ix) ** 2 + (yy - iy) ** 2 <= r * r + 0.25
    img[y0:y1, x0:x1][m] = color


def _draw_line(img, x0, y0, x1, y1, color, thickness=2):
    h, w = img.shape[:2]
    r = max(1.0, thickness * 0.5)
    bx0 = max(0, int(math.floor(min(x0, x1) - r)))
    bx1 = min(w, int(math.ceil(max(x0, x1) + r)) + 1)
    by0 = max(0, int(math.floor(min(y0, y1) - r)))
    by1 = min(h, int(math.ceil(max(y0, y1) + r)) + 1)
    if bx1 <= bx0 or by1 <= by0:
        return
    np, _ = _libs()
    yy = np.arange(by0, by1, dtype=np.float32)[:, None]
    xx = np.arange(bx0, bx1, dtype=np.float32)[None, :]
    dx, dy = float(x1 - x0), float(y1 - y0)
    seg_len2 = dx * dx + dy * dy
    if seg_len2 <= 1e-6:
        dist2 = (xx - x0) ** 2 + (yy - y0) ** 2
    else:
        t = np.clip(((xx - x0) * dx + (yy - y0) * dy) / seg_len2, 0.0, 1.0)
        dist2 = (xx - (x0 + t * dx)) ** 2 + (yy - (y0 + t * dy)) ** 2
    img[by0:by1, bx0:bx1][dist2 <= r * r + 0.25] = color


def _draw_face_landmarks(img, pts, scores, opts):
    """绘制眉眼折线与眼嘴关键点（对应 DWPose 133 点中的 23..90 为 68 点人脸）。"""
    if pts is None or len(pts) < 91:
        return
    face = pts[23:91]
    fsc = scores[23:91]
    thr = float(opts.get("kp_thresh", 0.25))
    h, w = img.shape[:2]
    r = max(1, round(min(h, w) / 360))
    thick = max(1, round(min(h, w) / 280))

    if opts.get("draw_brow_line", True):
        # 眉眼连线（类似 crush 示例中的紫色折线）：左眉外->左眉心->左眼->鼻梁->右眼->右眉心->右眉外
        brow_seq = [17, 19, 21, 27, 22, 24, 26]
        valid = [idx for idx in brow_seq if fsc[idx] > thr]
        for a, b in zip(valid, valid[1:]):
            _draw_line(img, face[a, 0], face[a, 1], face[b, 0], face[b, 1], (145, 55, 190), thick)

    if opts.get("draw_face_dots", True):
        # 眉毛 (17..26) + 眼睛 (36..47) + 嘴唇 (48..67)
        for idx in list(range(17, 27)) + list(range(36, 48)) + list(range(48, 68)):
            if fsc[idx] > thr:
                _draw_dot(img, face[idx, 0], face[idx, 1], r, (245, 245, 245))


def _draw_pose(img, pts, scores, opts):
    """在图像上绘制 COCO-17 躯干、双手（可选）与面部关键点。"""
    if pts is None or len(pts) < 133:
        return
    thr = float(opts.get("kp_thresh", 0.25))
    h, w = img.shape[:2]
    thick = max(2, round(min(h, w) / 240))
    dot_r = max(2, round(min(h, w) / 210))

    for a, b, col in BODY_EDGES:
        if scores[a] > thr and scores[b] > thr:
            _draw_line(img, pts[a, 0], pts[a, 1], pts[b, 0], pts[b, 1], col, thick)
    for i in range(17):
        if scores[i] > thr:
            _draw_dot(img, pts[i, 0], pts[i, 1], dot_r, (255, 240, 120))

    if opts.get("draw_hands", True):
        for base, col in ((91, (90, 175, 255)), (112, (255, 130, 190))):
            for a, b in HAND_EDGES:
                ia, ib = base + a, base + b
                if scores[ia] > thr and scores[ib] > thr:
                    _draw_line(img, pts[ia, 0], pts[ia, 1], pts[ib, 0], pts[ib, 1], col, max(1, thick - 1))
            for i in range(base, base + 21):
                if scores[i] > thr:
                    _draw_dot(img, pts[i, 0], pts[i, 1], max(1, dot_r - 1), col)

    _draw_face_landmarks(img, pts, scores, {**opts, "draw_brow_line": opts.get("draw_brow_line", False)})


def _blur_with_soft_mask_256(frame, soft_mask_256, divisor):
    """用 256x256 的 [0, 1] 软遮罩把原图局部区域高斯模糊后混回 frame（就地修改）。"""
    np, _ = _libs()
    ys, xs = np.nonzero(soft_mask_256 > 0.02)
    if len(xs) < 2:
        return False
    h, w = frame.shape[:2]
    x_min, x_max = float(xs.min()) * w / 256.0, float(xs.max() + 1) * w / 256.0
    y_min, y_max = float(ys.min()) * h / 256.0, float(ys.max() + 1) * h / 256.0
    bw = max(16.0, x_max - x_min)
    sigma = max(4.0, bw / max(4.0, float(divisor)))
    pad = int(min(64, max(8, sigma * 1.5)))
    left, right = max(0, int(x_min) - pad), min(w, int(math.ceil(x_max)) + pad + 1)
    top, bottom = max(0, int(y_min) - pad), min(h, int(math.ceil(y_max)) + pad + 1)
    if right <= left or bottom <= top:
        return False
    region = frame[top:bottom, left:right].astype(np.float32)
    k = max(1, int(sigma / 2.5))
    if k > 1:
        rh, rw = region.shape[0], region.shape[1]
        hh, ww = -(-rh // k), -(-rw // k)
        padded = np.pad(region, ((0, hh * k - rh), (0, ww * k - rw), (0, 0)), mode="edge")
        small = padded.reshape(hh, k, ww, k, 3).mean(axis=(1, 3), dtype=np.float32)
        small = face_blur._gaussian(small, sigma / k)
        soft = np.repeat(np.repeat(small, k, axis=0), k, axis=1)[:rh, :rw]
        soft = face_blur._box_blur(face_blur._box_blur(soft, max(1, k // 2), 0), max(1, k // 2), 1)
    else:
        soft = face_blur._gaussian(region, sigma)
    # 仅对 ROI 范围双线性采样 256x256 遮罩，避免全图放大 6 通道概率图
    y_f = np.clip(np.arange(top, bottom, dtype=np.float32) * (255.0 / max(1, h - 1)), 0.0, 255.0)
    x_f = np.clip(np.arange(left, right, dtype=np.float32) * (255.0 / max(1, w - 1)), 0.0, 255.0)
    my0 = np.floor(y_f).astype(np.int32)
    mx0 = np.floor(x_f).astype(np.int32)
    my1 = np.minimum(my0 + 1, 255)
    mx1 = np.minimum(mx0 + 1, 255)
    mwy = (y_f - my0).astype(np.float32)[:, None]
    mwx = (x_f - mx0).astype(np.float32)[None, :]
    m_top = soft_mask_256[my0[:, None], mx0[None, :]] * (np.float32(1.0) - mwx) + soft_mask_256[my0[:, None], mx1[None, :]] * mwx
    m_bot = soft_mask_256[my1[:, None], mx0[None, :]] * (np.float32(1.0) - mwx) + soft_mask_256[my1[:, None], mx1[None, :]] * mwx
    roi_mask = np.clip(m_top * (np.float32(1.0) - mwy) + m_bot * mwy, 0.0, 1.0)[..., None]
    frame[top:bottom, left:right] = np.clip(region * (1.0 - roi_mask) + soft * roi_mask + 0.5, 0, 255).astype(np.uint8)
    return True


def _smooth_bbox(prev_bbox, cur_bbox, alpha=0.65):
    if cur_bbox is None:
        return prev_bbox
    if prev_bbox is None:
        return cur_bbox
    return tuple(prev_bbox[i] * (1.0 - alpha) + cur_bbox[i] * alpha for i in range(4))


def _render_frame(rgb, mode, opts, prev_bbox=None, yunet_box=None):
    """处理单帧 RGB uint8，返回 (out_rgb, bbox, stats_dict)。"""
    np, _ = _libs()
    out = rgb.copy()
    h, w = out.shape[:2]
    info = {"mode": mode, "person": False, "face": False, "provider": "CPUExecutionProvider"}
    dev = str((opts or {}).get("device") or "auto").lower()
    dev_id = int((opts or {}).get("device_id") or 0)
    extra_dirs = (opts or {}).get("extra_dirs")

    if mode == "face_blur":
        setting = face_blur.parse(opts.get("blur_level", "auto")) or "auto"
        box = yunet_box
        if box is None:
            # 单帧预览快速用 YuNet 找最大脸
            scale = min(face_blur.SIDE / w, face_blur.SIDE / h)
            sw, sh = max(1, round(w * scale)), max(1, round(h * scale))
            px, py = (face_blur.SIDE - sw) // 2, (face_blur.SIDE - sh) // 2
            canvas = np.zeros((face_blur.SIDE, face_blur.SIDE, 3), np.uint8)
            canvas[py:py + sh, px:px + sw] = _resize_bilinear(rgb[:, :, ::-1], sh, sw).astype(np.uint8)
            found = face_blur._detect(canvas)
            if found:
                x1, y1, x2, y2, _ = found[0]
                box = ((x1 - px) / scale, (y1 - py) / scale, (x2 - px) / scale, (y2 - py) / scale)
        if box is not None:
            lv = face_blur.auto_level(box, h) if setting == "auto" else float(setting)
            div = face_blur.level_divisor(lv)
            if div > 0:
                face_blur.blur_face(out, box, div)
            info["face"] = True
            info["person"] = True
        return out, prev_bbox, info

    if mode == "face_white":
        import face_white as fw
        depth_path = str((opts or {}).get("depth_model") or "").strip()
        if not depth_path or not Path(depth_path).is_file():
            raise RuntimeError(f"人脸白模需要 Depth-Anything-V2 Large 深度模型（{fw.FILE_HINT}），请先在 设置 → 模型 中选择")
        if not fw.GRAPH.is_file() or not fw.GRAPH_INFO.is_file():
            raise RuntimeError(f"缺少深度网络结构文件：{fw.GRAPH.name}（请从上游 v2.1 压缩包复制 assets/depth/）")
        w_depth = max(1, min(6, int((opts or {}).get("white_depth", fw.DEPTH_DEFAULT))))
        w_mask = max(fw.MASK_MIN, min(fw.MASK_MAX, int((opts or {}).get("white_mask", fw.MASK_DEFAULT))))
        w_up = max(fw.UP_MIN, min(fw.UP_MAX, int((opts or {}).get("white_up", fw.UP_DEFAULT))))
        cfg = {"depth": w_depth, "mask": w_mask, "up": w_up}
        box = yunet_box
        if box is None:
            scale = min(face_blur.SIDE / w, face_blur.SIDE / h)
            sw, sh = max(1, round(w * scale)), max(1, round(h * scale))
            px, py = (face_blur.SIDE - sw) // 2, (face_blur.SIDE - sh) // 2
            canvas = np.zeros((face_blur.SIDE, face_blur.SIDE, 3), np.uint8)
            canvas[py:py + sh, px:px + sw] = _resize_bilinear(rgb[:, :, ::-1], sh, sw).astype(np.uint8)
            found = face_blur._detect(canvas)
            if found:
                x1, y1, x2, y2, _ = found[0]
                box = ((x1 - px) / scale, (y1 - py) / scale, (x2 - px) / scale, (y2 - py) / scale)
        if box is not None:
            geo = fw.geometry(box, cfg, h, w)
            if geo is not None:
                left, top, right, bottom, weight = geo
                sq = fw._square(geo, h, w)
                sx, sy, side = sq
                crop = fw._crop(np, rgb, *sq)
                sess = fw._session(depth_path, "cpu" if dev == "cpu" else "auto")
                size = int(json.loads(fw.GRAPH_INFO.read_text(encoding="utf-8"))["input"][-1])
                try:
                    d_raw = fw._infer(np, sess, crop, size)
                except Exception:
                    if sess._h3_device != "gpu":
                        raise
                    fw.release()
                    sess = fw._session(depth_path, "cpu")
                    d_raw = fw._infer(np, sess, crop, size)
                lo = float(np.percentile(d_raw, 2))
                hi = float(np.percentile(d_raw, 98))
                span = max(hi - lo, 1e-6)
                d = fw._resize(d_raw, side, side)
                d = face_blur._gaussian(d[..., None], max(2.0, side / 120.0))[..., 0]
                d = d[top - sy:bottom - sy, left - sx:right - sx]
                shade = np.repeat((np.clip((d - lo) / span, 0, 1) * 255.0)[..., None], 3, axis=2)
                region = out[top:bottom, left:right].astype(np.float32)
                blend = cfg["depth"] / 6.0
                mix = shade
                if blend < 1.0:
                    lv = face_blur.auto_level(box, h)
                    div = face_blur.level_divisor(lv) or face_blur.LEVEL_DIVISORS[3]
                    soft = face_blur._gaussian(region, max(1.5, (right - left) / div))
                    mix = soft * (1.0 - blend) + shade * blend
                out[top:bottom, left:right] = np.clip(region * (1.0 - weight) + mix * weight + 0.5, 0, 255).astype(np.uint8)
                info["provider"] = "DmlExecutionProvider" if sess._h3_device == "gpu" else "CPUExecutionProvider"
                info["face"] = True
                info["person"] = True
        return out, prev_bbox, info

    cls_256, probs_256, cur_bbox = (None, None, None)
    used_prov = "CPUExecutionProvider"
    if mode in ("face_blur_landmarks", "seg_pose"):
        if mode == "seg_pose" or MODELS["seg"]["path"].is_file():
            cls_256, probs_256, cur_bbox, seg_prov = _run_seg(rgb, device=dev, device_id=dev_id, extra_dirs=extra_dirs)
            if seg_prov == "DmlExecutionProvider":
                used_prov = seg_prov
    bbox = _smooth_bbox(prev_bbox, cur_bbox)

    pts, scores, pose_prov = _run_dwpose(rgb, bbox=bbox, device=dev, device_id=dev_id, extra_dirs=extra_dirs)
    if pose_prov == "DmlExecutionProvider":
        used_prov = pose_prov
    info["provider"] = used_prov
    info["person"] = bool(np.any(scores[:17] > float(opts.get("kp_thresh", 0.25))))
    info["face"] = bool(np.any(scores[23:91] > float(opts.get("kp_thresh", 0.25))))

    if mode == "face_blur_landmarks":
        setting = face_blur.parse(opts.get("blur_level", "3")) or 3
        div = face_blur.level_divisor(4.0 if setting == "auto" else float(setting))
        blurred = False
        if probs_256 is not None:
            blur_hair = bool(opts.get("blur_hair", True))
            raw_mask_256 = probs_256[:, :, 3] + (probs_256[:, :, 1] if blur_hair else 0.0)
            rad = max(2, round(256 / 48))
            soft_mask_256 = face_blur._box_blur(face_blur._box_blur(raw_mask_256.astype(np.float32), rad, 0), rad, 1)
            blurred = _blur_with_soft_mask_256(out, soft_mask_256, div)
        if not blurred and info["face"]:
            fpts = pts[23:91][scores[23:91] > 0.2]
            if len(fpts) >= 4:
                pad = max(16.0, (fpts[:, 1].max() - fpts[:, 1].min()) * 0.45)
                fbox = (float(fpts[:, 0].min() - pad * 0.5), float(fpts[:, 1].min() - pad),
                        float(fpts[:, 0].max() + pad * 0.5), float(fpts[:, 1].max() + pad * 0.3))
                face_blur.blur_face(out, fbox, div)
        _draw_face_landmarks(out, pts, scores, opts)
        return out, bbox, info

    if mode == "seg_pose":
        alpha = float(opts.get("mask_alpha", 0.78))
        alpha = min(1.0, max(0.2, alpha))
        if cls_256 is not None:
            # 1=头发(红) 3=脸部(绿) 2/4/5=身体与衣物(蓝)
            yi = (np.arange(h, dtype=np.int32) * 256) // max(1, h)
            xi = (np.arange(w, dtype=np.int32) * 256) // max(1, w)
            cls_map = cls_256[yi[:, None], xi[None, :]]
            fg = cls_map > 0
            if np.any(fg):
                lut = np.array(
                    [
                        [0.0, 0.0, 0.0],
                        [210.0, 50.0, 45.0],
                        [50.0, 90.0, 195.0],
                        [60.0, 190.0, 55.0],
                        [50.0, 90.0, 195.0],
                        [50.0, 90.0, 195.0],
                    ],
                    dtype=np.float32,
                )
                out[fg] = np.clip(
                    out[fg].astype(np.float32) * np.float32(1.0 - alpha) + lut[cls_map[fg]] * np.float32(alpha) + np.float32(0.5),
                    0,
                    255,
                ).astype(np.uint8)
        _draw_pose(out, pts, scores, opts)
        return out, bbox, info

    if mode == "pose_only":
        canvas = np.zeros_like(out)
        _draw_pose(canvas, pts, scores, opts)
        return canvas, bbox, info

    raise ValueError(f"不支持的预处理模式：{mode}")


def _write_png(rgb, path):
    h, w = rgb.shape[:2]
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
           "-s", f"{w}x{h}", "-i", "-", "-frames:v", "1", str(path)]
    r = subprocess.run(cmd, input=rgb.tobytes(), capture_output=True, creationflags=NOWIN)
    if r.returncode != 0 or not Path(path).is_file():
        raise RuntimeError("写预览图失败：" + r.stderr.decode("utf-8", "replace")[-200:])


def preview_frame(src, mode, opts, t_sec, meta, out_dir):
    """提取指定时间点的 1 帧，生成原图与预处理效果图 PNG 供并排对比。"""
    if mode not in MODES:
        raise ValueError(f"不支持的预处理模式：{mode}")
    np, _ = _libs()
    w, h = int(meta.get("width") or 0), int(meta.get("height") or 0)
    if not w or not h:
        raise RuntimeError("读不到视频分辨率")
    t_sec = max(0.0, float(t_sec or 0.0))
    cmd = ["ffmpeg", "-v", "error", "-ss", f"{t_sec:.3f}", "-i", str(src),
           "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    r = subprocess.run(cmd, capture_output=True, creationflags=NOWIN)
    need = w * h * 3
    if len(r.stdout) < need:
        raise RuntimeError("提取预览帧失败，请检查时间点是否在视频时长内")
    rgb = np.frombuffer(r.stdout[:need], np.uint8).reshape(h, w, 3).copy()
    t0 = time.time()
    proc, _bbox, info = _render_frame(rgb, mode, opts or {})
    info["ms"] = round((time.time() - t0) * 1000, 1)
    tag = f"{int(time.time() * 1000)}_{os.getpid()}"
    orig_p = Path(out_dir) / f"prep_orig_{tag}.png"
    proc_p = Path(out_dir) / f"prep_proc_{tag}.png"
    _write_png(rgb, orig_p)
    _write_png(proc, proc_p)
    return {"orig": str(orig_p), "proc": str(proc_p), "info": info}


def _fmt_eta(sec):
    """格式化剩余秒数为简短中文时长。"""
    sec = max(0, int(round(sec)))
    if sec < 60:
        return f"{sec} 秒"
    m, s = divmod(sec, 60)
    return f"{m} 分 {s:02d} 秒"


def process_video(src, out, mode, opts, meta, progress_cb=None, cancel_check=None):
    """流式处理整段（或截取片段）视频并写出 H.264 MP4，保留原音轨。"""
    if mode not in MODES:
        raise ValueError(f"不支持的预处理模式：{mode}")
    opts = dict(opts or {})
    start = opts.get("start")
    end = opts.get("end")

    # 纯脸部模糊且未指定起止裁切时，直接走已有两遍平滑的 face_blur.blur_video
    if mode == "face_blur" and start in (None, "") and end in (None, ""):
        t0_fb = time.time()
        res, st = face_blur.blur_video(
            src, out, opts.get("blur_level", "auto"), meta,
            log=(lambda msg: progress_cb(0, int(meta.get("duration", 0) * float(meta.get("fps") or 24)), msg))
            if progress_cb else None,
        )
        if res == str(src):
            raise RuntimeError("视频里没有检测到人脸，未生成新文件")
        elapsed_fb = time.time() - t0_fb
        frames_fb = st.get("frames", 0)
        return {
            "out": str(out),
            "frames": frames_fb,
            "found": st.get("found", 0),
            "elapsed": round(elapsed_fb, 1),
            "avg_ms": round(elapsed_fb * 1000.0 / frames_fb, 1) if frames_fb > 0 else 0.0,
        }

    # 原片人脸白模：走两遍平滑 + 全段统一灰度范围的 face_white.white_video
    if mode == "face_white":
        import face_white as fw
        depth_path = str(opts.get("depth_model") or "").strip()
        if not depth_path or not Path(depth_path).is_file():
            raise RuntimeError(f"人脸白模需要 Depth-Anything-V2 Large 深度模型（{fw.FILE_HINT}），请先在 设置 → 模型 中选择")
        w_depth = max(1, min(6, int(opts.get("white_depth", fw.DEPTH_DEFAULT))))
        w_mask = max(fw.MASK_MIN, min(fw.MASK_MAX, int(opts.get("white_mask", fw.MASK_DEFAULT))))
        w_up = max(fw.UP_MIN, min(fw.UP_MAX, int(opts.get("white_up", fw.UP_DEFAULT))))
        setting = f"white:{w_depth}:{w_mask}:{w_up}"
        dev = str(opts.get("device") or "auto").lower()
        work_src = str(src)
        work_meta = dict(meta)
        tmp_trim = None
        t0_fw = time.time()
        try:
            if (start not in (None, "") and float(start) > 0) or (end not in (None, "") and float(end) > 0):
                t_args = []
                if start not in (None, "") and float(start) > 0:
                    t_args += ["-ss", f"{float(start):.3f}"]
                if end not in (None, "") and float(end) > 0:
                    s0 = float(start or 0.0)
                    if float(end) > s0:
                        t_args += ["-t", f"{float(end) - s0:.3f}"]
                tmp_trim = Path(out).with_name(f"{Path(out).stem}_trim.mp4")
                r = subprocess.run(["ffmpeg", "-y", "-v", "error"] + t_args + ["-i", str(src), "-c:v", "libx264", "-crf", "12", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "copy", str(tmp_trim)], capture_output=True, creationflags=NOWIN)
                if r.returncode != 0 or not tmp_trim.is_file():
                    raise RuntimeError("截取白模片段失败：" + r.stderr.decode("utf-8", "replace")[-200:])
                work_src = str(tmp_trim)
            est_n = max(1, int(round(float(work_meta.get("duration") or 0) * float(work_meta.get("fps") or 24))))
            res, st = fw.white_video(
                work_src, out, setting, work_meta, depth_path,
                log=(lambda msg: progress_cb(0, est_n, msg)) if progress_cb else None,
                cancel=cancel_check,
                device="cpu" if dev == "cpu" else "auto",
            )
        finally:
            fw.release()
            if tmp_trim:
                tmp_trim.unlink(missing_ok=True)
        if res == work_src:
            raise RuntimeError("视频里没有检测到人脸，未生成白模文件")
        elapsed_fw = time.time() - t0_fw
        frames_fw = st.get("frames", 0)
        return {
            "out": str(out),
            "frames": frames_fw,
            "found": st.get("found", 0),
            "elapsed": round(elapsed_fw, 1),
            "avg_ms": round(elapsed_fw * 1000.0 / frames_fw, 1) if frames_fw > 0 else 0.0,
            "provider": "DmlExecutionProvider" if st.get("device") == "gpu" else "CPUExecutionProvider",
        }

    np, _ = _libs()
    w, h = int(meta.get("width") or 0), int(meta.get("height") or 0)
    fps = float(meta.get("fps") or 24) or 24.0
    dur = float(meta.get("duration") or 0.0)
    if not w or not h:
        raise RuntimeError("读不到视频分辨率")

    trim_args = []
    if start not in (None, "") and float(start) > 0:
        trim_args += ["-ss", f"{float(start):.3f}"]
        dur = max(0.0, dur - float(start))
    if end not in (None, "") and float(end) > 0:
        s0 = float(start or 0.0)
        if float(end) > s0:
            trim_args += ["-t", f"{float(end) - s0:.3f}"]
            dur = float(end) - s0
    est_total = max(1, round(dur * fps)) if dur > 0 else 0

    dec_cmd = ["ffmpeg", "-v", "error"] + trim_args + ["-i", str(src), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    enc_cmd = (["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
                "-s", f"{w}x{h}", "-r", f"{fps:.6g}", "-i", "-"] + trim_args +
               ["-i", str(src), "-map", "0:v", "-map", "1:a?", "-c:v", "libx264", "-crf", "14",
                "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "copy", "-shortest", str(out)])

    dec = subprocess.Popen(dec_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=NOWIN)
    enc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, creationflags=NOWIN)
    size = w * h * 3
    prev_bbox = None
    idx = 0
    found_cnt = 0
    last_prov = "CPUExecutionProvider"
    t0 = time.time()
    t_after_first = None
    cancelled = False
    try:
        while True:
            if cancel_check and cancel_check():
                cancelled = True
                break
            buf = dec.stdout.read(size)
            if len(buf) < size:
                break
            rgb = np.frombuffer(buf, np.uint8).reshape(h, w, 3).copy()
            proc, prev_bbox, info = _render_frame(rgb, mode, opts, prev_bbox=prev_bbox)
            if info.get("provider"):
                last_prov = info["provider"]
            if info.get("face") or info.get("person"):
                found_cnt += 1
            enc.stdin.write(proc.tobytes())
            idx += 1
            if idx == 1:
                t_after_first = time.time()
            if progress_cb and (idx == 1 or idx % 4 == 0):
                now = time.time()
                avg_s = (now - t_after_first) / (idx - 1) if (idx > 1 and t_after_first is not None) else (now - t0)
                avg_ms = avg_s * 1000.0
                dev_tag = "DirectML" if last_prov == "DmlExecutionProvider" else "CPU"
                msg = (f"已处理 {idx}/{est_total} 帧" if est_total else f"已处理 {idx} 帧") + f" · {dev_tag} · 平均 {avg_ms:.0f} ms/帧"
                if est_total and idx < est_total:
                    msg += f" · 预计剩余 {_fmt_eta(avg_s * (est_total - idx))}"
                progress_cb(idx, max(est_total, idx), msg)
    finally:
        dec.stdout.close()
        try:
            enc.stdin.close()
        except OSError:
            pass
        dec.wait()
        err = enc.stderr.read().decode("utf-8", "replace") if enc.stderr else ""
        enc.wait()
        release_sessions()

    if cancelled:
        Path(out).unlink(missing_ok=True)
        raise RuntimeError("已取消预处理")
    if not Path(out).is_file() or Path(out).stat().st_size < 1000:
        raise RuntimeError("写出预处理视频失败：" + err[-200:])
    elapsed = time.time() - t0
    return {
        "out": str(out),
        "frames": idx,
        "found": found_cnt,
        "elapsed": round(elapsed, 1),
        "avg_ms": round(elapsed * 1000.0 / idx, 1) if idx > 0 else 0.0,
        "provider": last_prov,
    }


def _subproc_env():
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def run_preview_subprocess(src, mode, opts, t_sec, meta, out_dir):
    """在独立短生命周期子进程中执行单帧预览，结束后由操作系统彻底回收 CUDA 上下文显存。"""
    import json
    payload = json.dumps({
        "src": str(src), "mode": mode, "opts": opts or {},
        "t_sec": float(t_sec or 0.0), "meta": meta or {}, "out_dir": str(out_dir),
    }, ensure_ascii=False).encode("utf-8")
    p = subprocess.run(
        [sys.executable, "-u", str(Path(__file__).resolve()), "--worker", "preview"],
        input=payload, capture_output=True, creationflags=NOWIN, env=_subproc_env(),
    )
    out_txt = p.stdout.decode("utf-8", "replace")
    err_txt = p.stderr.decode("utf-8", "replace")
    for ln in reversed(out_txt.splitlines()):
        if ln.startswith("DONE "):
            return json.loads(ln[5:])
        if ln.startswith("ERR "):
            raise RuntimeError(json.loads(ln[4:]).get("error") or "预览失败")
    raise RuntimeError("预览子进程异常退出：" + (err_txt or out_txt)[-300:])


def run_process_subprocess(src, out, mode, opts, meta, progress_cb=None, cancel_check=None):
    """在独立短生命周期子进程中执行整段预处理，结束后立即退出以 100% 释放 CUDA 显存。"""
    import json
    payload = json.dumps({
        "src": str(src), "out": str(out), "mode": mode,
        "opts": opts or {}, "meta": meta or {},
    }, ensure_ascii=False).encode("utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-u", str(Path(__file__).resolve()), "--worker", "process"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=NOWIN, env=_subproc_env(),
    )
    try:
        proc.stdin.write(payload)
        proc.stdin.close()
    except OSError:
        pass

    result = None
    err_msg = None
    cancelled = False
    try:
        for raw in proc.stdout:
            if cancel_check and cancel_check():
                cancelled = True
                break
            ln = raw.decode("utf-8", "replace").strip()
            if ln.startswith("PROG "):
                if progress_cb:
                    d = json.loads(ln[5:])
                    progress_cb(d["done"], d["total"], d["msg"])
            elif ln.startswith("DONE "):
                result = json.loads(ln[5:])
            elif ln.startswith("ERR "):
                err_msg = json.loads(ln[4:]).get("error") or "预处理失败"
        if not cancelled and cancel_check and cancel_check():
            cancelled = True
    finally:
        if cancelled:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        try:
            proc.stdout.close()
        except OSError:
            pass
        stderr_txt = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
        try:
            proc.stderr.close()
        except OSError:
            pass
        rc = proc.wait()

    if cancelled:
        Path(out).unlink(missing_ok=True)
        raise RuntimeError("已取消预处理")
    if err_msg:
        raise RuntimeError(err_msg)
    if rc != 0 or result is None:
        raise RuntimeError("预处理子进程异常退出：" + stderr_txt[-300:])
    return result


def _worker_main(argv):
    import json
    if len(argv) < 2 or argv[0] != "--worker":
        return 2
    action = argv[1]
    try:
        req = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        if action == "preview":
            res = preview_frame(
                req["src"], req["mode"], req.get("opts") or {},
                req.get("t_sec", 0.0), req.get("meta") or {}, req["out_dir"],
            )
            sys.stdout.write("DONE " + json.dumps(res, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            return 0
        if action == "process":
            def _on_prog(done, total, msg):
                sys.stdout.write("PROG " + json.dumps({"done": done, "total": total, "msg": msg}, ensure_ascii=False) + "\n")
                sys.stdout.flush()
            res = process_video(
                req["src"], req["out"], req["mode"], req.get("opts") or {},
                req.get("meta") or {}, progress_cb=_on_prog,
            )
            sys.stdout.write("DONE " + json.dumps(res, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            return 0
        raise ValueError(f"未知 worker 模式：{action}")
    except Exception as e:
        sys.stdout.write("ERR " + json.dumps({"error": str(e)}, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return 1


if __name__ == "__main__":
    sys.exit(_worker_main(sys.argv[1:]))
