# -*- coding: utf-8 -*-
"""小肥猴 H3-tela Studio - 本地后端（只用 Python 标准库）。

启停 tela serve、素材上传与素材库、视频截取与截帧、任务队列、进度、历史、设置、GPU 状态。
"""
import copy
import errno
import hashlib
import json
import math
import mimetypes
import os
import random
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))   # 自带的精简版 Python 不会自动把脚本目录加进来
import updater
import tela_errors

ROOT = Path(__file__).resolve().parent            # .../H3-tela/webui
TELA_HOME = ROOT.parent                           # .../H3-tela
DATA = ROOT / "data"
INPUTS = ROOT / "inputs"
OUTPUTS = ROOT / "outputs"
CACHE = ROOT / "cache"
STATIC = ROOT / "static"
for d in (DATA, INPUTS, OUTPUTS, CACHE):
    d.mkdir(parents=True, exist_ok=True)

SETTINGS_FILE = DATA / "settings.json"
HISTORY_FILE = DATA / "history.json"
INDEX_FILE = DATA / "inputs.json"
RESUME_FILE = DATA / "window_resume.json"
NOFLAGS = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

# 完整包自带 ffmpeg 时放在 ffmpeg 文件夹里；没有就用系统里装的
os.environ["PATH"] = os.pathsep.join([str(TELA_HOME / "ffmpeg"), str(TELA_HOME / "tela" / "bin"), str(TELA_HOME / "bin"), os.environ.get("PATH", "")])

OWN_MODELS = TELA_HOME / "models"                 # 项目自带的模型目录：H3-tela/models（结构同 ComfyUI 的 models）
OWN_TELA = (TELA_HOME / "bin" / "tela.exe") if (TELA_HOME / "bin" / "tela.exe").exists() else (
    (TELA_HOME / "tela" / "bin" / "tela.exe") if (TELA_HOME / "tela" / "bin" / "tela.exe").exists() else (TELA_HOME / "bin" / "tela.exe")
)

DEFAULT_SETTINGS = {
    "tela_exe": "",       # 留空 = 项目自带的 bin/tela.exe
    "models_dir": "",     # 留空 = 项目自带的 models 文件夹
    "tela_port": 8765,
    "webui_port": 8770,
    "vram_budget": "auto",
    "preload_codecs": "auto",
    "extra_args": "",
    "notify": True,
    "notify_sound": True,
    "gpu_limit": "off",
    "gpu": "",            # 用哪块显卡（nvidia-smi 的编号）；留空 = 第一块   # 新版 tela：GPU 占用上限（百分比），off = 不限
    "text_quant": "auto", # 新版 tela：文本编码器用哪种精度的文件，auto = tela 自己挑
    "spark": "on",        # tela 的稀疏注意力：on 快但少算一部分注意力，off 画质更接近 ComfyUI 但明显变慢
    "crf": 12,            # 成片 H.264 的 CRF：0 无损，数字越大文件越小、画质越差
    "cache_dir": "",      # tela 的缓存位置（TELA_CACHE），留空 = tela 默认的 用户文件夹\.cache\h3
    "sample_preview": "on",  # 采样预览：tela 0.5.26 原生分步 PNG 预览
    "spark_reuse": "auto",  # Spark 分块复用（0.5.20 起）：auto = tela 默认，on / off 强制
    "spectral": "off",    # 0.5.23 起：Spectral 由粗到细提速，off / on / speed；不兼容的任务自动不用
    "step_cache": "off",  # 0.5.24 起：LiteCa 步数缓存，off / liteca；只对 10 步以上的 euler 类采样起作用
    "video_codec": "libx264",  # 0.5.24 起：成片编码 libx264（CPU）或 nvenc（显卡，失败自动退回 CPU）
    "depth_model": "",    # 人脸白模用的 Depth-Anything-V2 Large 文件；留空 = 在模型目录里找
    "ui_zoom": "auto",    # 界面缩放（只在 Studio 窗口里起作用）：auto 或 0.5~2
    "window_blend": "warmup",  # 长视频分窗跑法：auto = 自动，pin = 逐窗(seq)，average = 融合(joint)，warmup = 混合(前x步seq+后续joint，默认)
    "window_warmup_steps": 2,  # warmup 模式下前 x 步走 seq（5 帧短前缀），剩余步数走 joint
    "window_carry_damp": 0.15,  # carry 高频抑制（0 关闭，0~0.5，推荐 0.15）：对跨窗接力参考帧做轻度空间平滑，抑制长视频多窗接力的高频噪点累积与过锐化劣化
    "window_overlap": 39,    # 长视频分窗重叠帧数（17n+5）：5 / 22 / 39
}


def resolve_window_blend_opt():
    gwb = str(SETTINGS.get("window_blend") or "warmup").strip()
    if gwb in ("pin", "average"):
        return gwb
    if gwb == "warmup":
        try:
            ws = max(1, min(50, int(SETTINGS.get("window_warmup_steps") or 2)))
        except (TypeError, ValueError):
            ws = 2
        return f"warmup:{ws}:5"
    return ""


def resolve_window_carry_damp_opt():
    raw = SETTINGS.get("window_carry_damp", 0.15)
    try:
        v = float(raw)
    except (TypeError, ValueError):
        v = 0.15
    return max(0.0, min(0.5, round(v, 3)))


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------- 便携相对路径（inputs / outputs / cache）
# 落盘到 data/*.json 时把位于 ROOT 下的 inputs/outputs/cache 绝对路径转成相对路径（POSIX 斜杠），
# 启动加载时再按当前 ROOT 还原为绝对路径；整个工程挪到任意盘符/目录都能无缝打开。
_ROOT_RESOLVED = ROOT.resolve()
_PORTABLE_DIRS = ("inputs", "outputs", "cache")
_SKIP_PATH_KEYS = frozenset({"prompt", "prompt_sent", "error", "error_raw", "log", "name", "title"})
_REL_PATH_RE = re.compile(r"^(inputs|outputs|cache)[/\\](.+)$", re.IGNORECASE)
_ABS_PATH_RE = re.compile(r"^(?:[A-Za-z]:[/\\]|[/\\]{2}[^/\\]+[/\\]|/)")
_MOVED_ABS_RE = re.compile(
    r"^(?:[A-Za-z]:[/\\]|[/\\]{2}[^/\\]+[/\\][^/\\]+[/\\]|/).*[/\\](inputs|outputs|cache)[/\\](.+)$",
    re.IGNORECASE,
)
_OPT_PATH_PREFIXES = ("window-checkpoint=",)


def _split_path_affix(s: str):
    prefix, suffix = "", ""
    for pre in _OPT_PATH_PREFIXES:
        if s.startswith(pre):
            prefix, s = pre, s[len(pre):]
            break
    if s.endswith(":prompt"):
        s, suffix = s[:-7], ":prompt"
    return prefix, s, suffix


def _safe_rel_target(sub: str, rest: str):
    rest_clean = rest.replace("\\", "/").lstrip("/")
    if not rest_clean or ".." in Path(rest_clean).parts:
        return None
    base = (_ROOT_RESOLVED / sub.lower()).resolve()
    cand = (base / rest_clean).resolve()
    if base == cand or base in cand.parents:
        return cand
    return None


def to_rel_path(s: str) -> str:
    if not isinstance(s, str) or not s or len(s) > 1024 or "\n" in s or "\r" in s:
        return s
    prefix, val, suffix = _split_path_affix(s)
    m = _REL_PATH_RE.match(val)
    if m:
        sub, rest = m.group(1).lower(), m.group(2).replace("\\", "/").lstrip("/")
        if rest and ".." not in Path(rest).parts:
            return f"{prefix}{sub}/{rest}{suffix}"
        return s
    if not _ABS_PATH_RE.match(val):
        return s
    try:
        rel = Path(val).resolve().relative_to(_ROOT_RESOLVED)
        if rel.parts and rel.parts[0].lower() in _PORTABLE_DIRS:
            return f"{prefix}{rel.as_posix()}{suffix}"
    except Exception:
        pass
    m2 = _MOVED_ABS_RE.match(val)
    if m2:
        cand = _safe_rel_target(m2.group(1), m2.group(2))
        if cand is not None and (cand.exists() or re.search(r"[/\\]webui[/\\](inputs|outputs|cache)[/\\]", val, re.IGNORECASE)):
            rel = cand.relative_to(_ROOT_RESOLVED)
            return f"{prefix}{rel.as_posix()}{suffix}"
    return s


def from_rel_path(s: str) -> str:
    if not isinstance(s, str) or not s or len(s) > 1024 or "\n" in s or "\r" in s:
        return s
    prefix, val, suffix = _split_path_affix(s)
    m = _REL_PATH_RE.match(val)
    if m:
        cand = _safe_rel_target(m.group(1), m.group(2))
        if cand is not None:
            return f"{prefix}{cand}{suffix}"
        return s
    if _ABS_PATH_RE.match(val):
        m2 = _MOVED_ABS_RE.match(val)
        if m2:
            try:
                p = Path(val)
                in_root = False
                try:
                    p.resolve().relative_to(_ROOT_RESOLVED)
                    in_root = True
                except Exception:
                    pass
                if not in_root:
                    cand = _safe_rel_target(m2.group(1), m2.group(2))
                    if cand is not None and (cand.exists() or (not p.exists() and re.search(r"[/\\]webui[/\\](inputs|outputs|cache)[/\\]", val, re.IGNORECASE))):
                        return f"{prefix}{cand}{suffix}"
            except Exception:
                pass
    return s


def _walk_paths(obj, fn):
    if isinstance(obj, str):
        return fn(obj)
    if isinstance(obj, list):
        return [_walk_paths(x, fn) for x in obj]
    if isinstance(obj, dict):
        return {k: (v if k in _SKIP_PATH_KEYS else _walk_paths(v, fn)) for k, v in obj.items()}
    return obj


def relativize_paths(obj):
    return _walk_paths(obj, to_rel_path)


def absolutize_paths(obj):
    return _walk_paths(obj, from_rel_path)


def save_portable_json(path, obj):
    save_json(path, relativize_paths(obj))


def load_portable_json(path, default):
    raw = load_json(path, None)
    if raw is None:
        return copy.deepcopy(default)
    expanded = absolutize_paths(raw)
    # 旧版 JSON 里还留着绝对路径时，启动时自动迁移成相对路径落盘
    try:
        rel = relativize_paths(expanded)
        if rel != raw and path.is_file():
            save_json(path, rel)
    except Exception:
        pass
    return expanded


SETTINGS = {**DEFAULT_SETTINGS, **load_json(SETTINGS_FILE, {})}
# 以前会把自带 tela 的完整路径存进设置，文件夹一挪就失效。存的就是自带那份的，改回留空
if SETTINGS.get("tela_exe") and Path(SETTINGS["tela_exe"]).name.lower() == "tela.exe" and not Path(SETTINGS["tela_exe"]).exists() and OWN_TELA.exists():
    SETTINGS["tela_exe"] = ""
try:
    if SETTINGS.get("tela_exe") and Path(SETTINGS["tela_exe"]).resolve() == OWN_TELA.resolve():
        SETTINGS["tela_exe"] = ""
except Exception:
    pass
save_json(SETTINGS_FILE, SETTINGS)
_TELA_PORT = [int(SETTINGS.get("tela_port") or 8765)]   # 这次 tela 实际监听的端口（设置的端口被占时会换）


ANNOUNCE_URL = os.environ.get("TELA_ANNOUNCE_URL") or "https://dl.fei-hou.net/h3-tela-studio-updates/announce/announce.json"
ANNOUNCE_FILE = DATA / "announce_cache.json"
ANNOUNCE = {"t": 0.0, "items": None, "lock": threading.Lock()}


def _ann_url(u):
    u = str(u or "").strip()
    if u.startswith("https://") or u.startswith("http://127.0.0.1") or u.startswith("http://localhost"):
        return u[:1000]
    return ""


def _ann_ver(v):
    try:
        return tuple(int(x) for x in str(v).split(".")[:3])
    except ValueError:
        return None


def _ann_clean(raw):
    out = []
    for it in (raw or {}).get("items") or []:
        if not isinstance(it, dict) or not str(it.get("id") or "").strip():
            continue
        btns = []
        for b in it.get("buttons") or []:
            if isinstance(b, dict) and _ann_url(b.get("url")) and str(b.get("text") or "").strip():
                btns.append({"text": str(b["text"]).strip()[:24], "url": _ann_url(b["url"])})
        out.append({"id": str(it["id"]).strip()[:80], "title": str(it.get("title") or "")[:120], "body": str(it.get("body") or "")[:4000],
                    "media": _ann_url(it.get("media")), "poster": _ann_url(it.get("poster")), "new": bool(it.get("new")),
                    "buttons": btns[:3], "start": str(it.get("start") or "")[:10], "end": str(it.get("end") or "")[:10],
                    "min_version": str(it.get("min_version") or ""), "max_version": str(it.get("max_version") or "")})
    return out[:20]


def announcements():
    with ANNOUNCE["lock"]:
        if ANNOUNCE["items"] is None:
            ANNOUNCE["items"] = (load_json(ANNOUNCE_FILE, {}) or {}).get("items") or []
        if time.time() - ANNOUNCE["t"] > 600:
            ANNOUNCE["t"] = time.time()
            try:
                req = urllib.request.Request(ANNOUNCE_URL, headers={"User-Agent": "FeiHou-H3-tela-Studio/1.0", "Cache-Control": "no-cache"})
                with urllib.request.urlopen(req, timeout=6) as r:
                    items = _ann_clean(json.loads(r.read(1 << 20).decode("utf-8-sig")))
                ANNOUNCE["items"] = items
                try:
                    DATA.mkdir(parents=True, exist_ok=True)
                    save_json(ANNOUNCE_FILE, {"items": items})
                except OSError:
                    pass
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    ANNOUNCE["items"] = []
            except Exception:
                pass
        items = list(ANNOUNCE["items"])
    today, ver = time.strftime("%Y-%m-%d"), _ann_ver(app_version())
    keep = []
    for it in items:
        if (it.get("start") and today < it["start"]) or (it.get("end") and today > it["end"]):
            continue
        lo, hi = _ann_ver(it.get("min_version")), _ann_ver(it.get("max_version"))
        if ver and ((lo and ver < lo) or (hi and ver > hi)):
            continue
        keep.append(it)
    return keep


def taeh3_file():
    """采样预览的清晰版要 TAEH3 小解码模型（tela 在模型目录的 vae_approx/、vae/ 里找）。返回找到的文件名，没有返回空。"""
    for sub in ("vae_approx", "vae"):
        for name in ("taeh3_decoder_int8.safetensors", "taeh3.safetensors"):
            try:
                if (models_dir() / sub / name).is_file():
                    return f"{sub}/{name}"
            except OSError:
                pass
    return ""


def tela_url():
    return f"http://127.0.0.1:{_TELA_PORT[0]}"


def _port_free(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def pick_tela_port():
    want = int(SETTINGS.get("tela_port") or 8765)
    if _port_free(want):
        return want
    for port in range(want + 1, want + 60):
        if _port_free(port):
            return port
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def models_dir():
    """设置里填了别的目录就用那个，留空用项目自带的 models 文件夹。"""
    d = (SETTINGS.get("models_dir") or "").strip().strip('"')
    return Path(d) if d else OWN_MODELS


# ---- tela 只认固定文件名的几个配套模型。用户的 ComfyUI 里常常是别的名字（比如 _uncensored 版、放在子文件夹里），
#      这里放宽：找到同一种模型的其他名字，就在原地建一个标准名字的硬链接（不占空间，原文件不动）。
#      (说明, 子目录, tela 要的文件名, 还去哪些目录找, 认作同一种模型的名字, 优先带这个词的, 是否必需)
SUPPORT_MODELS = [
    ("文本编码器", "text_encoders", "qwen3vl_32b_minimax_h3_int8_convrot.safetensors", ("text_encoders", "clip"),
     r"qwen3vl[_-]?32b.*minimax[_-]?h3.*int8", "", True),
    ("视频 VAE", "vae", "minimax_h3_video_vae_int8_convrot.safetensors", ("vae",),
     r"minimax[_-]?h3[_-]?video[_-]?vae.*int8", "", True),
    ("音频 VAE", "vae", "minimax_h3_audio_vae_fp32.safetensors", ("vae",),
     r"minimax[_-]?h3[_-]?audio[_-]?vae", "fp32", True),
    ("生图 VAE", "vae", "minimax_h3_image_vae_fp16.safetensors", ("vae",),
     r"minimax[_-]?h3[_-]?image[_-]?vae", "fp16", False),
]


def support_models(fix=False):
    """查配套模型齐不齐。fix=True 时给名字不标准的建硬链接。
    返回 (linked, missing)：linked = [(说明, 原文件名, 标准名)]；missing = [给用户看的一句话]（只含必需的）。"""
    m = models_dir()
    linked, missing = [], []
    for label, sub, name, dirs, pat, prefer, required in SUPPORT_MODELS:
        dst = m / sub / name
        if dst.exists():
            continue
        cands = []
        for d in dirs:
            if (m / d).is_dir():
                for f in (m / d).rglob("*.safetensors"):
                    try:
                        if re.search(pat, f.name, re.I) and f.stat().st_size > 2**20 and not (sub == "text_encoders" and check_text_encoder(f)[0] == "no"):
                            cands.append(f)
                    except OSError:
                        pass
        # 名字最接近标准名的优先：先看有没有指定的精度，再挑名字最短的
        cands.sort(key=lambda f: (0 if (prefer and prefer in f.name.lower()) else 1, len(f.name), f.name.lower()))
        if not cands and sub == "text_encoders" and tela_caps()["new"]:
            # 新引擎自己认官方的 4bit 编码器（int4 / nvfp4_awq），只有这种也能跑
            if any(re.search(r"qwen3vl[_-]?32b.*minimax[_-]?h3.*(int4|nvfp4)", f.name, re.I)
                   for d in dirs if (m / d).is_dir() for f in (m / d).rglob("*.safetensors")):
                continue
        if not cands:
            if required:
                missing.append(f"缺少{label}：把 {name} 放到 {m / sub}")
            continue
        src = cands[0]
        if not fix:
            continue                                  # 有可以代用的，启动时会自动处理，不算缺
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.link(src, dst)
            linked.append((label, src.name, name))
            log(f"{label}：{src.name} 不是 tela 认的名字，已建立同名链接 {name}（不占空间，原文件没动）")
        except OSError as e:
            if required:
                missing.append(f"{label}找到了 {src.name}，但 tela 只认 {name}，自动建链接又失败了（{e.strerror or e}）。"
                               f"请把它复制一份，改名为 {name}，放到 {m / sub}")
    return linked, missing


# ---- 文本编码器 / 视频 VAE 的选项。
#      tela 没有换文本编码器的参数，只认 text_encoders 里固定的那个文件名。要换，就另建一个「影子」模型目录：
#      diffusion_models、vae、loras 是指回原文件夹的目录链接，text_encoders 里放一个用标准名字的硬链接，指向选中的文件。
#      都不占空间，原来的文件不动。视频 VAE 的精度用 tela 自己的 --quant 参数。
TE_NAME = "qwen3vl_32b_minimax_h3_int8_convrot.safetensors"


def text_encoders():
    """text_encoders 里的文件。ok = 名字看起来是 tela 能用的（Qwen3-VL 32B 的 int8 版）。"""
    d = models_dir() / "text_encoders"
    out = []
    if d.is_dir():
        for f in sorted(d.rglob("*.safetensors"), key=lambda x: x.name.lower()):
            try:
                if f.stat().st_size < 2**20:
                    continue
            except OSError:
                continue
            lv, why = check_text_encoder(f)
            out.append({"name": f.relative_to(d).as_posix(), "default": f.name == TE_NAME, "level": lv, "why": why, "ok": lv == "ok"})
    return out


# 模型去哪里下。只放确认过的地址
MODEL_LINKS = [["小肥猴网盘（夸克）", "https://pan.quark.cn/s/73cc0f024eb7"],
               ["魔搭 ModelScope · Comfy-Org/MiniMax-H3", "https://www.modelscope.cn/models/Comfy-Org/MiniMax-H3"],
               ["Hugging Face · Comfy-Org/MiniMax-H3", "https://huggingface.co/Comfy-Org/MiniMax-H3"],
               ["Hugging Face · Depth-Anything-V2-Large（人脸白模用）", "https://huggingface.co/depth-anything/Depth-Anything-V2-Large"]]
LORA_LINKS = {n: [["Hugging Face · lightx2v/MiniMax-H3-Turbo", "https://huggingface.co/lightx2v/MiniMax-H3-Turbo/blob/main/" + n],
                  ["hf-mirror（国内镜像）· lightx2v/MiniMax-H3-Turbo", "https://hf-mirror.com/lightx2v/MiniMax-H3-Turbo/blob/main/" + n],
                  MODEL_LINKS[0]]
              for n in ("minimax_h3_fl2v_turbo_8step_v1.0_768p_comfyui_bf16.safetensors", "minimax_h3_ref2v_turbo_8step_v1.1_768p_comfyui_bf16.safetensors")}
VAE_NAMES = {"int8": "minimax_h3_video_vae_int8_convrot.safetensors", "fp16": "minimax_h3_video_vae_fp16.safetensors"}
_VAE_CACHE = {}


def check_video_vae(path):
    """(level, kind, why)。按文件里的标记和精度认，不看文件名，改过名的也认得出。kind = int8 / fp16。"""
    try:
        st = Path(path).stat()
        key = (str(path), st.st_size, st.st_mtime)
    except OSError:
        return "no", "", "文件读不了"
    if key in _VAE_CACHE:
        return _VAE_CACHE[key]
    h = st_header(path)
    if h is None:
        res = ("no", "", "不是 safetensors 文件，或者文件没下完整")
    else:
        meta = h.pop("__metadata__", None) or {}
        dts = {v.get("dtype") for v in h.values() if isinstance(v, dict)}
        if "minimax_h3_video_vae" not in meta:
            other = "音频 VAE" if "minimax_h3_audio_vae" in meta else "别的模型的 VAE"
            res = ("no", "", f"不是 H3 的视频 VAE（文件里没有它的标记，看起来是{other}）")
        elif "I8" in dts:
            res = ("ok", "int8", "")
        elif dts <= {"F16"}:
            res = ("ok", "fp16", "")
        else:
            res = ("no", "", "是 H3 的视频 VAE，但精度不是 tela 能用的 int8 或 fp16")
    _VAE_CACHE[key] = res
    return res


def video_vaes():
    """模型目录 vae 文件夹里的文件，逐个检测能不能当视频 VAE。"""
    d = models_dir() / "vae"
    out = []
    if d.is_dir():
        for f in sorted(d.rglob("*.safetensors"), key=lambda x: x.name.lower()):
            try:
                if f.stat().st_size < 2**20:
                    continue
            except OSError:
                continue
            lv, kind, why = check_video_vae(f)
            out.append({"name": f.relative_to(d).as_posix(), "level": lv, "kind": kind, "why": why})
    return out


def picked_vae():
    """设置里手动选的视频 VAE：(文件, 精度)。没选、文件不在了或用不了就是 (None, "")，走自动扫描。"""
    vf = str(SETTINGS.get("vae_file") or "")
    if not vf:
        return None, ""
    f = models_dir() / "vae" / vf
    if not f.is_file():
        return None, ""
    lv, kind, _ = check_video_vae(f)
    return (f, kind) if lv != "no" else (None, "")
_HEAD_CACHE = {}
_GPU_CC = {"cc": None, "asked": False}


def st_header(path):
    """safetensors 的文件头（哪些权重、什么精度、多大），只读开头几 MB，不加载模型。读不了返回 None。"""
    try:
        with open(path, "rb") as f:
            n = int.from_bytes(f.read(8), "little")
            if not 2 <= n <= 256 * 2**20:
                return None
            return json.loads(f.read(n))
    except Exception:
        return None


def check_text_encoder(path):
    """(level, why)。ok = 和 tela 认的那份同一种格式；maybe = 对得上大半但有差别，没验证过；no = 肯定用不了。"""
    try:
        st = Path(path).stat()
        key = (str(path), st.st_size, st.st_mtime, tela_caps()["new"])
    except OSError:
        return "no", "文件读不了"
    if key in _HEAD_CACHE:
        return _HEAD_CACHE[key]
    h = st_header(path)
    if h is None:
        res = ("no", "不是 safetensors 文件，或者文件没下完整")
    else:
        meta = h.pop("__metadata__", None) or {}
        layers = set()
        for k in h:
            m = re.search(r"layers\.(\d+)\.", k)
            if m:
                layers.add(int(m.group(1)))
        n = max(layers) + 1 if layers else 0
        dts = {v.get("dtype") for v in h.values() if isinstance(v, dict)}
        if n != 50:
            res = ("no", f"这是 {n} 层的模型。H3 要的是 Qwen3-VL 32B（50 层），小一号的 4B、8B 或别的型号都不行" if n else "里面没有语言模型的权重，不是文本编码器")
        elif tela_caps()["new"] and (h.get("model.layers.0.self_attn.q_proj.weight") or {}).get("shape") != [8192, 5120]:
            if re.search(r"minimax_h3_(int4|nvfp4_awq)\.safetensors$", Path(path).name, re.I):
                res = ("ok", "")                         # tela 文档点名支持的两个 4 位文件
            else:
                res = ("maybe", "这是 4 位一类的再压缩版。tela 文档只写了支持 qwen3vl_32b_minimax_h3_int4 和 qwen3vl_32b_minimax_h3_nvfp4_awq 这两个文件，别的版本没提，能不能加载不确定")
        elif "I8" not in dts:
            prec = "fp8" if "F8_E4M3" in dts else "bf16 / fp16"
            res = ("no", f"精度是 {prec}。tela 只能加载 int8 convrot 版")
        elif (h.get("model.layers.0.self_attn.q_proj.weight") or {}).get("shape") != [8192, 5120]:
            res = ("no", "这是再压缩过的版本（比如 w4a8、int4），里面的权重排法和官方 int8 版不一样，tela 加载不了")
        elif "minimax_h3_te" not in meta:
            res = ("maybe", "层数和精度对得上，但文件里没有 H3 文本编码器的标记，tela 能不能加载没验证过")
        elif any(k.endswith("embed_tokens.weight_scale") for k in h):
            res = ("no", "这是改过的版本（比如 uncensored），词表也做了量化，和官方那份格式不一样，tela 加载不了")
        else:
            res = ("ok", "")
    _HEAD_CACHE[key] = res
    return res


def gpu_cc():
    """显卡的计算能力代号（tela doctor 报的，比如 5090 是 120）。第一次问的时候在后台查，查到之前返回 None。"""
    if not _GPU_CC["asked"]:
        _GPU_CC["asked"] = True

        def ask():
            try:
                r = run([ascii_path(tela_exe()), "doctor", "--json"], timeout=60)
                _GPU_CC["cc"] = int(json.loads(r.stdout.decode("utf-8", "replace"))["gpu"]["cc"])
            except Exception:
                pass
        threading.Thread(target=ask, daemon=True).start()
    return _GPU_CC["cc"]


def vae_info():
    """视频 VAE 的两种精度各自能不能选。"""
    v = models_dir() / "vae"

    def has(name, dtype):
        h = st_header(v / name) if (v / name).is_file() else None
        return bool(h) and any(isinstance(x, dict) and x.get("dtype") == dtype for x in h.values())
    cc = gpu_cc()
    pk = picked_vae()[1]
    return {"int8": pk == "int8" or has("minimax_h3_video_vae_int8_convrot.safetensors", "I8"), "fp16": pk == "fp16" or has("minimax_h3_video_vae_fp16.safetensors", "F16"),
            "files": video_vaes(), "picked": pk,
            "fp16_file": "minimax_h3_video_vae_fp16.safetensors", "dir": str(v), "cc": cc, "int4": None if cc is None else cc < 90}


def _mkjunction(target: Path, link: Path):
    if link.exists():
        return
    if os.path.lexists(link):
        os.rmdir(link)
    try:
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    except Exception:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, creationflags=0x08000000)


def tela_opts():
    """会影响 tela 启动参数的设置；变了就要重新加载。"""
    te = str(SETTINGS.get("text_encoder") or "")
    new = tela_caps()["new"]          # 老引擎没有这两个参数，改了也不该重启它
    return (te if te != TE_NAME else "", str(SETTINGS.get("vae_enc") or "auto"), str(SETTINGS.get("vae_dec") or "auto"), str(SETTINGS.get("vae_file") or ""),
            str(SETTINGS.get("gpu_limit") or "off") if new else "off", str(SETTINGS.get("text_quant") or "auto") if new else "auto",
            str(gpu_index()), str(SETTINGS.get("spark_reuse") or "auto"),
            str(SETTINGS.get("sample_preview") or "on") if tela_caps().get("preview") else "off")


def _hardlink(src, dst):
    if dst.exists() and not os.path.samefile(dst, src):
        dst.unlink()                                     # 只会删我们自己在影子目录里建的旧链接
    if not dst.exists():
        os.link(src, dst)


def tela_models():
    """交给 tela 的模型目录和缓存标记。没手动换文本编码器、视频 VAE 就是原目录。
    换了的话另建一个「影子」目录：里面全是指向原文件的链接，只把选中的那个文件挂在 tela 认的名字上。原文件不动、不占空间。"""
    m = models_dir()
    te = tela_opts()[0]
    if os.name != "nt":
        return m, ""
    te_src = m / "text_encoders" / te if te else None
    if te_src and not te_src.is_file():
        log(f"设置里选的文本编码器不在了：{te}，改用默认的")
        te_src = None
    vae_src, kind = picked_vae()
    if SETTINGS.get("vae_file") and not vae_src:
        log(f"设置里选的视频 VAE 不在了或用不了：{SETTINGS.get('vae_file')}，改用自动扫描")
    if vae_src and vae_src.parent == m / "vae" and vae_src.name == VAE_NAMES[kind]:
        vae_src = None                                   # 选的就是标准名字的那个，不用绕
    if not te_src and not vae_src:
        return m, ""
    te_tag = hashlib.sha1(str(te_src).lower().encode("utf-8")).hexdigest()[:8] if te_src else ""
    tag = te_tag if not vae_src else hashlib.sha1(f"{te_src}|{vae_src}".lower().encode("utf-8")).hexdigest()[:8]
    sh = m / "_h3tela_shadow" / tag
    try:
        sh.mkdir(parents=True, exist_ok=True)
        for sub in ("diffusion_models", "loras", "refmods") + (() if te_src else ("text_encoders",)) + (() if vae_src else ("vae",)):
            if (m / sub).is_dir():
                _mkjunction(m / sub, sh / sub)
        if te_src:
            (sh / "text_encoders").mkdir(exist_ok=True)
            if (m / "text_encoders" / "qwen2-tokenizer").is_dir():
                _mkjunction(m / "text_encoders" / "qwen2-tokenizer", sh / "text_encoders" / "qwen2-tokenizer")
            _hardlink(te_src, sh / "text_encoders" / TE_NAME)
        if vae_src:
            (sh / "vae").mkdir(exist_ok=True)
            for f in (m / "vae").iterdir():              # 其余的 VAE（音频、生图、另一种精度的视频 VAE）照原样带过去
                if f.is_file() and f.suffix == ".safetensors" and f.name != VAE_NAMES[kind]:
                    _hardlink(f, sh / "vae" / f.name)
            _hardlink(vae_src, sh / "vae" / VAE_NAMES[kind])
        if not (sh / "diffusion_models").exists():
            raise OSError("目录链接没建成")
    except OSError as e:
        raise RuntimeError(f"换模型文件失败：建链接时出错（{e.strerror or e}）。可以在设置里把文本编码器、视频 VAE 改回默认 / 自动")
    if te_src:
        log(f"文本编码器：用 {te}（通过链接交给 tela，原文件没动）")
    if vae_src:
        log(f"视频 VAE：用 {vae_src.name}（{kind}，通过链接交给 tela，原文件没动）")
    return sh, te_tag


def models_note():
    """设置里模型目录下面的提示。没问题返回空串。"""
    if not (models_dir() / "diffusion_models").is_dir():
        return "这个目录里还没有 diffusion_models 文件夹，模型列表会是空的"
    try:
        return "；".join(support_models(False)[1])
    except Exception:
        return ""


def codepage_diag(launch=None):
    """tela 报 1113（编码错误）时附上的诊断：系统版本、系统编码、用的哪个 tela、启动参数里哪些带非英文字符。"""
    out = []
    try:
        import ctypes
        acp = ctypes.windll.kernel32.GetACP()
        b = sys.getwindowsversion().build
        out.append(f"Windows 版本号 {b}，系统编码 {acp}")
        if b < 18362:
            out.append("这个 Windows 版本太老（低于 Win10 1903），tela 自带的 UTF-8 设置在这里不起作用，"
                       "也没有「Beta 版：使用 Unicode UTF-8」选项可用，请升级到 Win10 1903 以上或 Win11")
        elif acp != 65001:
            out.append("可以勾选「Beta 版：使用 Unicode UTF-8」（Win+R → intl.cpl → 管理 → 更改系统区域设置）后重启")
    except Exception:
        pass
    exe = tela_exe()
    try:
        own = Path(exe).resolve() == Path(OWN_TELA).resolve()
    except Exception:
        own = False
    if SETTINGS.get("tela_exe") and not own:
        out.append(f"设置里指定了自己的 tela：{exe}，它可能是旧版，清空「tela 路径」改用自带的试试")
    if launch:
        cmd, env = launch
        bad = [c for c in cmd if not _is_ascii(c)] + [f"{k}={v}" for k, v in env.items() if v and not _is_ascii(v)]
        if bad:
            out.append("启动参数里还有非英文字符：" + "；".join(bad[:4]))
    return "。".join(out) + "。" if out else ""


def tela_fail_hint(tail):
    """把 tela 启动失败时的英文报错翻成能照着做的话。"""
    text = " | ".join(tail)
    m = re.search(r"(text encoder|video vae|audio vae|image vae|vae)[^|]*not found:?\s*([^|]+)", text, re.I)
    if m:
        what = {"text encoder": "文本编码器", "video vae": "视频 VAE", "audio vae": "音频 VAE", "image vae": "生图 VAE"}.get(m.group(1).lower(), "VAE")
        f = Path(m.group(2).strip())
        return f"模型目录里缺少{what}：把 {f.name} 放到 {f.parent}。这个文件在模型包里；自己下载的话，文件名必须完全一样。"
    m = re.search(r"failed to bind [\d.]+:(\d+)", text)
    if m:
        return f"tela 用不了端口 {m.group(1)}：刚好被别的程序抢先占了。再点一次生成，工作台会自动换一个空的端口"
    return ""


# ---- tela 读不了带中文（非英文字符）的路径：它按系统的本地编码开文件，而工作台发给它的是 UTF-8。
#      程序文件夹、素材、成片、模型目录的路径里只要有中文，就在一个纯英文的位置建一个目录链接（junction，
#      不占空间、不用管理员权限），发给 tela 的路径一律换成链接那边的。原文件夹不动。
_ALIAS = {}
_ALIAS_LOCK = threading.Lock()


def _is_ascii(s):
    return all(ord(c) < 128 for c in s)


def _junction(target: Path):
    """给 target（文件夹）找一个纯英文路径的链接，建不出来返回 None。"""
    key = hashlib.sha1(str(target).lower().encode("utf-8")).hexdigest()[:10]
    stores = [Path(os.environ.get("ProgramData") or r"C:\ProgramData") / "H3telaStudio" / "paths",
              Path(target.anchor) / ".h3tela-paths", Path(tempfile.gettempdir()) / "h3tela-paths"]
    for store in stores:
        if not _is_ascii(str(store)):
            continue
        link = store / key
        try:
            store.mkdir(parents=True, exist_ok=True)
            if link.exists():
                if os.path.samefile(link, target):
                    return link
                os.rmdir(link)                       # 指到别处的旧链接。rmdir 只删链接本身，不碰里面的东西
            elif os.path.lexists(link):
                os.rmdir(link)                       # 目标已经不在了的旧链接
            try:
                import _winapi
                _winapi.CreateJunction(str(target), str(link))
            except Exception:
                subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, creationflags=0x08000000)
            if link.exists() and os.path.samefile(link, target):
                return link
        except OSError:
            continue
    return None


def _ascii_name(P: Path):
    """中文名.safetensors → 保留英文数字部分 + 短校验码：minimax_h3_ref2va__3fa2c1.safetensors（tela 会从文件名认模型类型，英文部分要留着）"""
    stem = re.sub(r"[^\x21-\x7e]+", "_", P.stem).strip("_ ") or "file"
    return f"{stem}_{hashlib.sha1(str(P).lower().encode('utf-8')).hexdigest()[:6]}{P.suffix if _is_ascii(P.suffix) else ''}"


def _ascii_file(P: Path, store=None):
    """文件名本身带中文的文件：在同一个盘上建一个英文名的硬链接（不占空间，原文件不动）。
    store = 指定放链接的文件夹（只试这一个）。建不了硬链接的盘（exFAT、U 盘）上，4GB 以内的文件复制一份到缓存。"""
    stores = [store] if store else ([CACHE / "ascii"] if CACHE.anchor.lower() == P.anchor.lower() else []) + [Path(P.anchor) / ".h3tela-paths" / "files"]
    for d in stores:
        link = d / _ascii_name(P)
        try:
            d.mkdir(parents=True, exist_ok=True)
            if link.exists():
                if os.path.samefile(link, P):
                    return link
                link.unlink()                        # 同名的旧链接（原文件被换过）：只删我们自己建的这个链接
            os.link(P, link)
            return link
        except OSError:
            continue
    if store:
        return None
    try:
        st = P.stat()
        if st.st_size <= 4 * 2**30:
            d = CACHE / "ascii"
            d.mkdir(parents=True, exist_ok=True)
            link = d / _ascii_name(P)
            if not (link.is_file() and link.stat().st_size == st.st_size and link.stat().st_mtime >= st.st_mtime):
                shutil.copy2(P, link)
            return link
    except OSError:
        pass
    return None


def lora_arg(f):
    """LoRA 是按 models/loras 里的相对名字传给 tela 的。名字带中文的，在 loras/_h3tela_ascii 里建一个英文名的硬链接。"""
    f = str(f)
    base = models_dir() / "loras"
    if tela_caps()["new"]:
        # tela 0.5.18 起，带 / 的名字按「相对当前目录的路径」找，不再去 models/loras 里找，
        # 所以「H3/xxx.safetensors」会报 LoRA not found。改传完整路径（中文路径换成英文的链接）。
        src = Path(f) if re.match(r"^[A-Za-z]:", f) else base / f
        return ascii_path(src) if src.is_file() else str(src)
    if _is_ascii(f) or os.name != "nt":
        return f
    src = Path(f) if re.match(r"^[A-Za-z]:", f) else base / f
    link = _ascii_file(src, base / "_h3tela_ascii") if src.is_file() else None
    if link:
        log(f"LoRA 名字里有中文，已建立英文名链接：{f} → _h3tela_ascii/{link.name}")
        return "_h3tela_ascii/" + link.name
    log(f"LoRA 名字里有中文，英文名链接没建成：{f}。加载失败的话请把文件改成英文名")
    return f


def ascii_path(path):
    """把路径换成 tela 读得了的纯英文路径（内容是同一个）。本来就是纯英文、或者换不了时原样返回。"""
    s = str(path)
    if os.name != "nt" or _is_ascii(s):
        return s
    P = Path(s)
    if not _is_ascii(P.name) and P.is_file():        # 文件名本身带中文：先换成英文名的硬链接
        f = _ascii_file(P)
        if f:
            P, s = f, str(f)
            if _is_ascii(s):
                return s
        else:
            log(f"文件名里有中文，tela 读不了，英文名链接也没建成：{P}。请把这个文件改成英文名")
    parts = P.parts
    dirs = parts if P.is_dir() else parts[:-1]
    bad = [i for i, x in enumerate(dirs) if not _is_ascii(x)]
    if not bad:
        return s
    head, rest = Path(*parts[:bad[-1] + 1]), parts[bad[-1] + 1:]
    with _ALIAS_LOCK:
        k = str(head).lower()
        if k not in _ALIAS:
            _ALIAS[k] = _junction(head)
            if _ALIAS[k]:
                log(f"路径里有中文，tela 读不了，已建立英文路径链接：{_ALIAS[k]} → {head}")
            else:
                log(f"路径里有中文，tela 读不了，而且英文路径链接没建成：{head}。请把程序（或模型）放到纯英文路径下")
        link = _ALIAS[k]
    return str(Path(link, *rest)) if link else s


# 素材路径后面可以跟的小尾巴：大小（:0.5mp、:512x512）、只用于哪几个窗口（:w0、:w0-2）、遮罩的处理（:invert、:grow=8、:feather=12）
REF_SUFFIX = re.compile(r"(?::(?:[\dx.]+(?:mp)?|w[\d,\-]+|invert|inv|grow=\d+|feather=\d+|match|max|prompt))+$", re.I)


def ref_base(p):
    """去掉小尾巴，剩下文件本身的路径。"""
    return REF_SUFFIX.sub("", str(p))


def tela_paths(o):
    """发给 tela 的请求里，所有带中文的绝对路径（素材、输出位置，可以带 :0.5mp 这类后缀）都换成纯英文的。不改原对象。"""
    if isinstance(o, dict):
        return {k: tela_paths(v) for k, v in o.items()}
    if isinstance(o, list):
        return [tela_paths(v) for v in o]
    if isinstance(o, str) and not _is_ascii(o) and "\n" not in o and re.match(r"^[A-Za-z]:[\\/]", o):
        m = REF_SUFFIX.search(o)
        base, suffix = (o[:m.start()], o[m.start():]) if m else (o, "")
        return ascii_path(base) + suffix
    return o


def tela_exe():
    d = (SETTINGS.get("tela_exe") or "").strip().strip('"')
    return str(Path(d)) if d else str(OWN_TELA)


_TELA_CAPS = {}


def tela_caps():
    """这份 tela 会什么。直接看程序文件里有没有对应的文字，所以新旧引擎都能判断：
    legacy_flag        新版默认关掉了 POST /render，要加 --allow-legacy-render 才能用
    multi_audio        能不能一次放多段音频参考（<Audio 1..N>）
    async_preview      支持 /v1/videos 实时进度、分步预览 PNG 和无重启取消
    refmod_present     支持 --refmod-present 让 RefMod 进入 Qwen3-VL 多模态 <Picture/Video/Audio n> 序列
    allow_local_paths  支持 --allow-local-paths 在 /v1/videos 中直接传本地路径与 out 路径"""
    exe = Path(tela_exe())
    try:
        st = exe.stat()
        key = (str(exe), st.st_mtime, st.st_size)
    except OSError:
        return {"legacy_flag": False, "multi_audio": False, "new": False,
                "async_preview": False, "refmod_present": False, "allow_local_paths": False,
                "window_checkpoint": False, "cu13": False}
    if key not in _TELA_CAPS:
        blob = b""
        for n in (exe.name, "tela.dll", "h3.dll"):
            try:
                blob += (exe.parent / n).read_bytes()
            except OSError:
                pass
        _TELA_CAPS.clear()
        _TELA_CAPS[key] = {
            "legacy_flag": b"allow-legacy-render" in blob,
            "multi_audio": b"multiple voice refs" in blob,
            "new": b"allow-legacy-render" in blob,   # new = 0.5 以后的引擎：多段参考视频、局部重绘、RefMod、新采样器都在这一代
            "preview": (b"X-Tela-Preview-Step" in blob or b"sampling previews are off" in blob or b"/preview" in blob),
            "async_preview": b"/preview" in blob and b"/cancel" in blob,
            "refmod_present": b"refmod-present" in blob,
            "allow_local_paths": b"allow-local-paths" in blob,
            "window_checkpoint": b"window-checkpoint" in blob,
            # 0.5.19 / 0.5.20 加的：latent 放大二采、像素超分、ControlNet、dial、参考图 match/max/prompt、res_2s、音频分段锁定
            "lup": b"latent-upscaler" in blob, "ups": b"--upscaler" in blob, "cn": b"--controlnet" in blob,
            "dial": b"--dial" in blob, "refsz": b":match|:max" in blob, "res2s": b"res_2s" in blob,
            "audio_win": b"<start>-<end>" in blob, "reblock": b"spark-reblock-reuse" in blob,
            # 0.5.21：视频续写、只配音、引导方式（--guidance / --slg）
            "extend": b"extend: video has no frames" in blob, "dub": b"dub: --dub requires a video file" in blob,
            "guide": b"guidance: --guidance stages" in blob,
            # 0.5.23 / 0.5.24：Spectral 提速、LiteCa 步数缓存、显卡编码出片
            "spectral": b"spectral: is incompatible with windowed mode" in blob, "liteca": b"liteca" in blob,
            "nvenc": b"h264_nvenc" in blob,
            "cu13": (exe.parent / "cudart64_13.dll").exists(),
        }
    return _TELA_CAPS[key]


_ENGINE = {}


def engine_info():
    """tela 内核版本、CUDA 版本、显卡驱动，给设置页显示。"""
    exe = Path(tela_exe())
    try:
        key = (str(exe), exe.stat().st_mtime)
    except OSError:
        return {"version": "", "cuda": "", "driver": GPU.get("driver") or "", "need_driver": None}
    if _ENGINE.get("key") != key:
        ver = ""
        try:
            r = run([str(exe), "--version"], timeout=20)
            m = re.search(r"tela\s+([\d.]+)", r.stdout.decode(errors="replace") + r.stderr.decode(errors="replace"))
            ver = m.group(1) if m else ""
        except Exception:
            pass
        _ENGINE.update(key=key, version=ver)
    cu13 = tela_caps().get("cu13")
    return {"version": _ENGINE.get("version", ""), "cuda": "13" if cu13 else "12", "driver": GPU.get("driver") or "",
            "need_driver": CU13_DRIVER if cu13 else 570}


def app_version():
    try:
        return str(json.loads((ROOT / "version.json").read_text(encoding="utf-8-sig"))["version"])
    except Exception:
        return "1.0.0"


def log(msg, tag="工作台"):
    """打到启动窗口里。窗口编码不认的字符换成 ?，不让打印把任务弄挂。"""
    line = f"[{time.strftime('%H:%M:%S')}] [{tag}] {msg}"
    try:
        print(line, flush=True)
    except Exception:
        try:
            enc = sys.stdout.encoding or "utf-8"
            print(line.encode(enc, "replace").decode(enc, "replace"), flush=True)
        except Exception:
            pass


# ---- 不留孤儿进程：工作台被关掉（包括直接关窗口）时 tela 跟着退出；启动 tela 前先清掉占着同一端口的旧 tela
_JOB = None


def _job_handle():
    """Windows 作业对象：本进程一结束，放进去的子进程由系统一起结束。"""
    global _JOB
    if _JOB is not None or os.name != "nt":
        return _JOB
    try:
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.restype = wintypes.HANDLE
        k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

        class IOC(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in ("a", "b", "c", "d", "e", "f")]

        class EXT(ctypes.Structure):
            _fields_ = [("Basic", BASIC), ("Io", IOC), ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        h = k.CreateJobObjectW(None, None)
        info = EXT()
        info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if h and k.SetInformationJobObject(h, 9, ctypes.byref(info), ctypes.sizeof(info)):
            _JOB = (k, h)
        else:
            _JOB = False
    except Exception:
        _JOB = False
    return _JOB


def bind_child(proc):
    j = _job_handle()
    if j:
        try:
            j[0].AssignProcessToJobObject(j[1], int(proc._handle))
        except Exception:
            pass


def stale_tela(port, keep=None):
    """找出旧后台残留的 tela.exe：返回 [(pid, 原因)]。
    算残留的两种情况：还占着 tela 端口的；用我们这份 tela.exe 跑 serve、但启动它的工作台已经不在了的（孤儿进程）。
    别的工作台正开着时它的 tela 不算，正在用命令行单独跑的 tela render 也不算。"""
    if os.name != "nt":
        return []
    ps = ("$l=@(Get-NetTCPConnection -State Listen -LocalPort %d -ErrorAction SilentlyContinue|ForEach-Object{$_.OwningProcess});"
          "Get-CimInstance Win32_Process -Filter \"Name='tela.exe'\"|ForEach-Object{"
          "$alive=[bool](Get-Process -Id $_.ParentProcessId -ErrorAction SilentlyContinue);"
          "'{0}|{1}|{2}|{3}|{4}' -f $_.ProcessId,[int]$alive,[int]($l -contains $_.ProcessId),$_.ExecutablePath,$_.CommandLine}") % int(port)
    out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True, text=True,
                         timeout=25, creationflags=NOFLAGS, encoding="utf-8", errors="replace").stdout
    mine = str(Path(tela_exe()).resolve()).lower()
    found = []
    for ln in out.splitlines():
        p = ln.strip().split("|", 4)
        if len(p) < 5 or not p[0].isdigit():
            continue
        pid, parent_alive, listening, exe, cmd = int(p[0]), p[1] == "1", p[2] == "1", p[3], p[4]
        if pid == keep or pid == os.getpid():
            continue
        try:
            same = str(Path(exe).resolve()).lower() == mine
        except Exception:
            same = False
        if listening:
            found.append((pid, f"还占着 tela 端口 {port}"))
        elif same and " serve" in cmd and not parent_alive:
            found.append((pid, "启动它的工作台已经关了"))
    return found


def kill_stale_tela(port, keep=None, quiet=False):
    """结束旧后台残留的 tela.exe，否则两份模型一起占显存，生成会慢好几倍。返回清掉了几个。"""
    n = 0
    try:
        for pid, why in stale_tela(port, keep):
            r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=15, creationflags=NOFLAGS)
            if r.returncode == 0:
                n += 1
                log(f"发现旧后台残留的 tela（进程 {pid}，{why}），已结束，显存已让出")
            else:
                log(f"旧后台残留的 tela（进程 {pid}，{why}）结束不掉，请在任务管理器里手动结束 tela.exe")
        if n:
            time.sleep(1.5)      # 等显存真正放出来再加载新模型
        elif not quiet:
            log("检查过了：没有旧后台残留的 tela")
    except Exception as e:
        log(f"检查旧 tela 进程时出错：{e}")
    return n


# ---------------------------------------------------------------- tela 的缓存
# tela 把文本编码器的转换结果、量化校准、提示词编码和“内存不够时转存到硬盘的临时分片（spill）”都放在 TELA_CACHE 下，
# 默认是 C:\Users\<用户>\.cache\h3，可能有几十 GB。spill 分片按 run_<进程号>_… 分文件夹，tela 正常退出会删，
# 但工作台换模型、停止 tela 时是直接结束进程的，分片就留下了：启动 tela 前、停掉 tela 后把已结束进程的分片清掉。

def default_tela_cache():
    """tela 自己的默认缓存位置（没在设置里改时）。"""
    env = os.environ.get("TELA_CACHE", "").strip()
    return Path(env) if env else Path.home() / ".cache" / "h3"


def tela_cache_root():
    """设置里指定的缓存位置；没指定返回 None（= 用 tela 默认的）。"""
    d = str(SETTINGS.get("cache_dir") or "").strip().strip('"')
    return Path(d) if d else None


def cache_roots():
    """tela 可能写过缓存的所有位置：默认位置、设置里指定的位置、工作台给自选文本编码器单独建的位置。"""
    roots, seen = [], set()
    cands = [default_tela_cache(), tela_cache_root()]
    for base in (CACHE, tela_cache_root()):
        if base and base.is_dir():
            cands += sorted(p for p in base.glob("tela-te-*") if p.is_dir())
    for r in cands:
        if not r:
            continue
        k = os.path.normcase(os.path.abspath(str(r)))
        if k not in seen:
            seen.add(k)
            roots.append(r)
    return roots


def pid_alive(pid):
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except OSError:
            return False
    import ctypes
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, pid)              # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ctypes.GetLastError() == 5                  # 没权限查 = 进程还在
    try:
        code = ctypes.c_ulong()
        return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259   # STILL_ACTIVE
    finally:
        k32.CloseHandle(h)


def dir_size(p):
    total = 0
    try:
        for e in os.scandir(p):
            try:
                if e.is_dir(follow_symlinks=False):
                    total += dir_size(e.path)
                else:
                    total += e.stat(follow_symlinks=False).st_size
            except OSError:
                pass
    except OSError:
        pass
    return total


def spill_dirs():
    """所有 spill 根目录（每个缓存位置下的 spill，加上环境变量 TELA_SPILL_DIR 指的）。"""
    out = [r / "spill" for r in cache_roots()]
    env = os.environ.get("TELA_SPILL_DIR", "").strip()
    if env:
        out.append(Path(env))
    return [d for d in out if d.is_dir()]


def spill_runs():
    """[(文件夹, 进程号, 进程还在不在)]"""
    runs = []
    for d in spill_dirs():
        try:
            for e in d.iterdir():
                m = re.match(r"run_(\d+)_", e.name)
                if m and e.is_dir():
                    runs.append((e, int(m.group(1)), pid_alive(m.group(1))))
        except OSError:
            pass
    return runs


def gb_text(n):
    return f"{n / 2**30:.1f} GB" if n >= 2**30 * 0.1 else f"{max(1, round(n / 2**20))} MB"


def sweep_spill(quiet=True):
    """删掉已结束的 tela 留下的 spill 分片，返回删掉的字节数。"""
    freed = 0
    for d, pid, alive in spill_runs():
        if alive:
            continue
        n = dir_size(d)
        shutil.rmtree(d, ignore_errors=True)
        if not d.exists():
            freed += n
    if freed or not quiet:
        log(f"清掉了已结束的 tela 留下的临时分片（spill），腾出 {gb_text(freed)}" if freed else "检查过了：没有 tela 留下的临时分片")
    return freed


def _cache_kind(name):
    n = name.lower()
    if n.startswith("text"):
        return "text", "文本编码器转换缓存", "tela 第一次加载文本编码器时转换出来的，下次启动直接读，加载更快。删了下次启动会重新转换一遍（多等几分钟，文件还会再生成）"
    if n in ("nvfp4", "w4a4", "w4a8", "w8a8") or n.startswith(("dit", "calib")):
        return "calib", "主模型量化校准缓存", "用 4 位精度跑主模型时自动校准的结果。删了下次会重新校准"
    if n.startswith("tela-te-"):
        return "te", "自选文本编码器的缓存", "设置里换过文本编码器时单独存的缓存。现在不用那个编码器了就可以删"
    if "prompt" in n or "blob" in n:
        return "prompt", "提示词编码缓存", "同样的提示词再生成时直接用，省掉编码时间。删了只是下次重新编码"
    return "other", f"其他缓存（{name}）", "tela 自己的缓存，删了需要时会重新生成"


def cache_report():
    items = []
    busy = TELA.alive()
    for root in cache_roots():
        if not root.is_dir():
            continue
        is_te = root.name.startswith("tela-te-")
        if is_te:
            k, label, note = _cache_kind(root.name)
            items.append({"path": str(root), "kind": k, "label": label, "note": note, "size": dir_size(root), "root": str(root.parent),
                          "busy": busy, "suggest": False})
            continue
        try:
            kids = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for p in kids:
            if p.name == "spill" or p.name.startswith("tela-te-"):
                continue
            k, label, note = _cache_kind(p.name)
            items.append({"path": str(p), "kind": k, "label": label, "note": note, "size": dir_size(p) if p.is_dir() else p.stat().st_size,
                          "root": str(root), "busy": busy, "suggest": False})
    for d, pid, alive in spill_runs():
        items.append({"path": str(d), "kind": "spill", "root": str(d.parent.parent), "size": dir_size(d),
                      "label": "正在用的临时分片" if alive else "tela 留下的临时分片（spill）",
                      "note": "tela 正在运行，内存不够时转存到硬盘的权重，退出时会删" if alive else
                              "内存不够时转存到硬盘的权重。那次的 tela 已经结束，没删干净，可以放心删",
                      "busy": alive, "suggest": not alive})
    root = tela_cache_root() or default_tela_cache()
    try:
        probe_dir = root if root.exists() else Path(root.anchor)
        free = shutil.disk_usage(str(probe_dir)).free
    except Exception:
        free = None
    return {"ok": True, "items": items, "total": sum(i["size"] for i in items), "root": str(root),
            "default": str(default_tela_cache()), "custom": bool(tela_cache_root()), "free": free, "tela_running": busy}


def clean_cache(paths):
    """只删 cache_report 里列出来的东西；tela 在运行时不删它正在用的。"""
    allowed = {os.path.normcase(i["path"]): i for i in cache_report()["items"]}
    freed, failed = 0, []
    for p in paths or []:
        it = allowed.get(os.path.normcase(str(p)))
        if not it:
            failed.append(f"{p}：不在缓存列表里，没删")
            continue
        if it["busy"]:
            failed.append(f"{it['label']}：tela 正在用，先点状态条里的释放按钮停掉 tela 再删")
            continue
        q = Path(it["path"])
        if q.is_dir():
            shutil.rmtree(q, ignore_errors=True)
        else:
            try:
                q.unlink()
            except OSError:
                pass
        if q.exists():
            failed.append(f"{it['label']}：有文件删不掉（可能正被别的程序占用）")
            freed += max(0, it["size"] - dir_size(q))
        else:
            freed += it["size"]
    log(f"清理缓存：腾出 {gb_text(freed)}" + (f"；{len(failed)} 项没删掉" if failed else ""))
    return freed, failed


IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
VIDEO_EXT = {".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v"}
AUDIO_EXT = {".wav", ".mp3", ".flac", ".m4a", ".ogg", ".aac"}


def kind_of(name):
    ext = Path(name).suffix.lower()
    if ext in IMAGE_EXT:
        return "image"
    if ext in VIDEO_EXT:
        return "video"
    if ext in AUDIO_EXT:
        return "audio"
    return "other"


# ---------------------------------------------------------------- ffmpeg 工具

def run(cmd, timeout=600):
    return subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=NOFLAGS)


def probe(path):
    """返回 {duration, width, height, fps, audio}。失败返回 {}。"""
    try:
        r = run(["ffprobe", "-v", "error", "-show_entries",
                 "stream=codec_type,width,height,r_frame_rate:format=duration",
                 "-of", "json", str(path)], timeout=30)
        d = json.loads(r.stdout.decode("utf-8", "replace") or "{}")
    except Exception:
        return {}
    meta = {"audio": False}
    for s in d.get("streams", []):
        if s.get("codec_type") == "video" and "width" not in meta:
            meta["width"], meta["height"] = s.get("width"), s.get("height")
            try:
                a, b = s.get("r_frame_rate", "0/1").split("/")
                meta["fps"] = round(float(a) / float(b), 3) if float(b) else 0
            except Exception:
                pass
        if s.get("codec_type") == "audio":
            meta["audio"] = True
    try:
        meta["duration"] = round(float(d.get("format", {}).get("duration")), 3)
    except Exception:
        pass
    return meta


def make_poster(path, kind, at=None):
    """给图片 / 视频生成 480 宽的 jpg 缩略图，放在 cache/。"""
    out = CACHE / (Path(path).stem + ".jpg")
    if out.exists():
        return str(out)
    try:
        if kind == "video":
            ss = "0.4" if at is None else str(at)
            run(["ffmpeg", "-y", "-v", "error", "-ss", ss, "-i", str(path), "-frames:v", "1",
                 "-vf", "scale=480:-2", "-q:v", "4", str(out)], timeout=60)
            if not out.exists():
                run(["ffmpeg", "-y", "-v", "error", "-i", str(path), "-frames:v", "1",
                     "-vf", "scale=480:-2", "-q:v", "4", str(out)], timeout=60)
        elif kind == "image":
            run(["ffmpeg", "-y", "-v", "error", "-i", str(path), "-vf", "scale='min(480,iw)':-2",
                 "-q:v", "3", str(out)], timeout=60)
    except Exception:
        pass
    return str(out) if out.exists() else None


def make_strip(path, duration):
    """视频时间轴用的横向缩略条：均匀取 10 帧拼成一张图。"""
    out = CACHE / (Path(path).stem + "_strip.jpg")
    if out.exists():
        return str(out)
    if not duration:
        return None
    n = 10
    try:
        run(["ffmpeg", "-y", "-v", "error", "-i", str(path), "-vf",
             f"fps={n / max(duration, 0.1):.5f},scale=96:72:force_original_aspect_ratio=increase,crop=96:72,tile={n}x1",
             "-frames:v", "1", "-q:v", "5", str(out)], timeout=300)
    except Exception:
        pass
    return str(out) if out.exists() else None


def recycle(path):
    """删到回收站（可恢复）。"""
    p = str(path).replace("'", "''")
    ps = ("Add-Type -AssemblyName Microsoft.VisualBasic; "
          f"[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile('{p}', 'OnlyErrorDialogs', 'SendToRecycleBin')")
    run(["powershell", "-NoProfile", "-Command", ps], timeout=30)


# ---------------------------------------------------------------- 素材库

IDX_LOCK = threading.Lock()
INDEX = load_portable_json(INDEX_FILE, {})


def save_index():
    with IDX_LOCK:
        save_portable_json(INDEX_FILE, INDEX)


# 素材回收站：工作台自己的，在 inputs\_trash 里。清理素材 = 把文件挪进来，素材库不再显示；在回收站里再删才是真的删。
TRASH = INPUTS / "_trash"
TRASH_FILE = INDEX_FILE.with_name("trash.json")
TRASH_IDX = load_portable_json(TRASH_FILE, {})


def save_trash():
    with IDX_LOCK:
        save_portable_json(TRASH_FILE, TRASH_IDX)


def register_input(p: Path, name, kind, origin="upload"):
    meta = probe(p) if kind in ("video", "image", "audio") else {}
    poster = make_poster(p, kind)
    strip = make_strip(p, meta.get("duration")) if kind == "video" else None
    item = {"path": str(p), "name": name, "kind": kind, "meta": meta, "poster": poster, "strip": strip,
            "origin": origin, "created": time.time()}
    with IDX_LOCK:
        INDEX[p.name] = item
    save_index()
    return item


def file_sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 22), b""):
            h.update(b)
    return h.hexdigest()


def find_same_input(data, kind):
    """上传去重：inputs 里已经有一模一样的文件就返回它的记录（先比大小，再比 sha256；算过的 sha 记在记录里）。"""
    size, sha = len(data), None
    with IDX_LOCK:
        items = list(INDEX.items())
    for name, it in items:
        p = INPUTS / name
        if it.get("kind") != kind or not p.is_file():
            continue
        try:
            if p.stat().st_size != size:
                continue
            if sha is None:
                sha = hashlib.sha256(data).hexdigest()
            if not it.get("sha"):
                it["sha"] = file_sha256(p)
            if it["sha"] == sha:
                return it
        except OSError:
            continue
    return None


def detect_cuts(path, duration, threshold=0.3):
    """用 ffmpeg 的 scene 滤镜找硬切点（秒）。先缩小到 320 宽再算，快很多；
    两个切点挨得太近（0.4 秒内，多半是闪光、爆闪）只留第一个；开头结尾 0.2 秒内的不算。结果按文件大小和修改时间缓存。"""
    p = Path(path)
    st = p.stat()
    cache = CACHE / f"{p.stem}_cuts.json"
    key = f"{st.st_size}:{int(st.st_mtime)}:{threshold}"
    try:
        c = json.loads(cache.read_text(encoding="utf-8"))
        if c.get("key") == key:
            return c["cuts"]
    except Exception:
        pass
    r = run(["ffmpeg", "-hide_banner", "-nostats", "-v", "info", "-i", str(p), "-an", "-sn",
             "-vf", f"scale=320:-2,select='gt(scene,{threshold})',showinfo", "-f", "null", "-"], timeout=900)
    times = sorted(float(m) for m in re.findall(r"pts_time:([0-9.]+)", r.stderr.decode("utf-8", "replace")))
    cuts = []
    for t in times:
        if t < 0.2 or (duration and t > duration - 0.2):
            continue
        if cuts and t - cuts[-1] < 0.4:
            continue
        cuts.append(round(t, 3))
    try:
        cache.write_text(json.dumps({"key": key, "cuts": cuts}), encoding="utf-8")
    except OSError:
        pass
    return cuts


def backfill_index():
    for p in sorted(INPUTS.iterdir()):
        if p.is_file() and p.name not in INDEX and kind_of(p.name) != "other":
            register_input(p, p.name, kind_of(p.name), origin="scan")


threading.Thread(target=backfill_index, daemon=True).start()


# ---------------------------------------------------------------- 模型扫描

# tela 读不了的主模型：启动时报 “no tensor …” 的记下来，模型列表里标出来，下次直接拦住不再白等
BAD_FILE = DATA / "unsupported_checkpoints.json"


def bad_ckpts():
    try:
        return set(json.loads(BAD_FILE.read_text(encoding="utf-8")))
    except Exception:
        return set()


def mark_bad(path):
    s = bad_ckpts() | {Path(path).name}
    try:
        BAD_FILE.write_text(json.dumps(sorted(s), ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def bad_msg(path):
    return (f"tela 读不了这个主模型：{Path(path).name}。tela 只能加载剪枝版（文件名一般带 pruned），这个是未剪枝的，只能在 ComfyUI 里用。"
            "请在「模型」里换一个带 pruned 的。")


_PRUNED = {}


def ckpt_unreadable(path):
    """这个主模型 tela 读不了吗。新版 tela 多认了几种：自家的 INT4 / NVFP4、Viggle Remake，这几种不按“有没有剪枝”拦。"""
    if tela_caps()["new"] and re.search(r"int4|nvfp4|w4a\d|remake", Path(path).name, re.I):
        return False
    return not is_pruned(path)


def refmod_dir():
    return models_dir() / "refmods"


def _infer_refmod_tensor_kind(hdr, key, fallback="image"):
    info = hdr.get(key) if isinstance(hdr, dict) else None
    shape = info.get("shape") if isinstance(info, dict) else None
    if isinstance(shape, list):
        if len(shape) == 4:
            return "audio"
        if len(shape) == 5:
            return "image" if shape[2] == 1 else "video"
    return fallback


def _parse_refmod_info(f: Path):
    kb = round(f.stat().st_size / 1024)
    hdr = st_header(f) or {}
    hdr_meta = hdr.get("__metadata__") or {}
    raw_meta = hdr_meta.get("refmod_meta") or hdr_meta.get("audio_refmod_meta")
    meta = {}
    if isinstance(raw_meta, str) and raw_meta.strip():
        try:
            meta = json.loads(raw_meta)
        except Exception:
            meta = {}
    elif isinstance(raw_meta, dict):
        meta = raw_meta
    kind = str(meta.get("kind") or "")
    desc = str(meta.get("description") or "")
    ctype = str(meta.get("concept_type") or "")
    members = []
    if kind == "bundle" and isinstance(meta.get("members"), list):
        for i, m in enumerate(meta["members"]):
            if not isinstance(m, dict):
                continue
            mk = str(m.get("kind") or "")
            if mk not in ("image", "video", "audio"):
                mk = _infer_refmod_tensor_kind(hdr, f"ref_{i}")
            members.append({
                "kind": mk,
                "name": str(m.get("name") or f"ref_{i}"),
                "concept_type": str(m.get("concept_type") or ""),
            })
    else:
        mk = kind if kind in ("image", "video", "audio") else _infer_refmod_tensor_kind(hdr, "latent")
        kind = mk
        members.append({
            "kind": mk,
            "name": str(meta.get("name") or f.stem),
            "concept_type": ctype,
        })
    return {"name": f.stem, "kb": kb, "kind": kind or "image", "description": desc,
            "concept_type": ctype, "members": members}


def list_refmods():
    d = refmod_dir()
    if not d.is_dir():
        return []
    return [_parse_refmod_info(f) for f in sorted(d.glob("*.safetensors"), key=lambda x: x.name.lower())]


def build_refmod(name, refs, size="1.0mp", concept="", description=""):
    """把几张参考图存成一个 RefMod（tela refmod）：以后直接挂上去用，不用每次再编码。"""
    if not tela_caps()["new"]:
        raise RuntimeError("现在这份 tela 还没有 RefMod 功能")
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,48}", name or ""):
        raise RuntimeError("名字只能用英文字母、数字、下划线和短横线，最长 48 个字")
    refs = [str(r) for r in refs or [] if r and Path(str(r)).is_file()]
    if not refs:
        raise RuntimeError("没有可以用的参考图")
    if not re.fullmatch(r"[\d.]+mp", size or ""):
        size = "1.0mp"
    refmod_dir().mkdir(parents=True, exist_ok=True)
    cmd = [ascii_path(tela_exe()), "refmod"]
    for r in refs:
        cmd += ["--ref", f"{ascii_path(r)}:{size}"]
    # 写到完整路径，模型目录也换成英文路径：目录里有中文时 tela 读不了
    cmd += ["-o", ascii_path(refmod_dir() / f"{name}.safetensors"), "--models", ascii_path(models_dir())]
    if concept in ("character", "object", "style", "scene"):
        cmd += ["--concept", concept]
    if description.strip():
        cmd += ["--description", description.strip()[:300]]
    log(f"制作 RefMod：{name}（{len(refs)} 张图，{size}）")
    r = run(cmd, timeout=900)
    out = refmod_dir() / f"{name}.safetensors"
    if r.returncode != 0 or not out.is_file():
        tail = ((r.stderr or b"") + (r.stdout or b"")).decode("utf-8", "replace").strip().splitlines()[-3:]
        raise RuntimeError("RefMod 没做成：" + (" / ".join(tail) or f"tela 退出码 {r.returncode}"))
    log(f"RefMod 已保存：{out.name}（{round(out.stat().st_size / 1024)} KB）")
    return _parse_refmod_info(out)


FIX_PROMPT = "脸部清晰自然：眼睛有神，嘴唇、牙齿和皮肤纹理细腻真实，五官、脸型和发际线{who}，表情、口型和视线保持原样不变，真实画质。"


def make_fix_job(src):
    """给一条成片修脸（FaceFix）：成片当底片，逐帧找脸做遮罩，只把脸那一块放大高清重画再贴回去。
    原来的人物图照样当参考，主模型、LoRA、采样参数沿用那一条的；声音沿用成片的。返回新任务，失败抛 RuntimeError。"""
    if not tela_caps()["new"]:
        raise RuntimeError("现在这份 tela 还没有 FaceFix，要 0.5 以后的引擎")
    out = str(src.get("out") or "")
    if src.get("status") != "done" or not out or not Path(out).is_file():
        raise RuntimeError("这条成片不在了，修不了")
    still = kind_of(out) == "image"
    req0 = src.get("request") or {}
    pics = []
    for r in req0.get("refs") or []:
        b = ref_base(r)
        if kind_of(b) == "image" and Path(b).is_file() and b not in pics:
            pics.append(b)
    who = "和 " + "、".join(f"<Picture {i + 1}>" for i in range(len(pics))) + " 里的人完全一致" if pics else "保持不变"
    req = {"prompt": FIX_PROMPT.format(who=who), "seed": -1}
    if pics:
        req["refs"] = pics
    for k in ("sampler", "cfg", "steps", "prompt_neg"):
        if req0.get(k) not in (None, ""):
            req[k] = req0[k]
    opts = [o for o in req0.get("options") or [] if re.match(r"(knots|shift)=", str(o))]
    if opts:
        req["options"] = opts
    trim, cut = None, None
    if still:
        req["frames"] = 1
    else:
        meta = probe(out)
        dur = float(meta.get("duration") or 0)
        n = max(5, round(dur * 24))
        need = n + (5 - n % 17 + 17) % 17                 # tela 的帧数是 17k+5：底片末尾用最后一帧补够，出片后再裁回原长
        req["frames"] = need
        req["audio"] = "forced" if meta.get("audio") else "none"
        # 长片沿用原来的分窗口；原来没分（比如分镜 md 拼起来的长片）又太长的，按默认 141/39 分，免得一口气吃爆显存
        wf, wo = int(req0.get("window_frames") or 0), int(req0.get("window_overlap") or 0)
        if not wf and need > 241:
            wf, wo = 141, 39
        if wf and need > wf:
            req["window_frames"], req["window_overlap"] = wf, wo or 39
            if req0.get("window_blend"):
                req["window_blend"] = req0["window_blend"]
            req["cfg"] = 1
        trim = {"path": out, "start": 0, "end": dur, "need": need / 24}
        if need > n:
            cut = round(dur, 3)
    return {"id": uuid.uuid4().hex, "tab": src.get("tab") or "ref", "status": "queued", "request": req, "trim": trim, "cut": cut,
            "expand": False, "profile": src.get("profile") or {}, "form": src.get("form"), "created_at": time.time(),
            "inpaint": {"mode": "face", "canvas": out if still else "", "grow": 8, "feather": 12, "denoise": 0.65, "facefix": True},
            "fix_of": src.get("id"), "thumb": src.get("poster")}


def _src_video(src, what):
    out = str(src.get("out") or "")
    if src.get("status") != "done" or not out or not Path(out).is_file():
        raise RuntimeError(f"这条成片不在了，{what}不了")
    if kind_of(out) != "video":
        raise RuntimeError(f"图片不能{what}，要视频")
    return out


def _carry_sampling(req0, req):
    """沿用原来那一条的采样设置（采样器、CFG、步数、sigma 表 / 偏移、反向提示词）。"""
    for k in ("sampler", "cfg", "steps", "prompt_neg"):
        if req0.get(k) not in (None, ""):
            req[k] = req0[k]
    opts = [o for o in req0.get("options") or [] if re.match(r"(knots|shift|guidance|slg)=", str(o))]
    if opts:
        req["options"] = opts
    return req


EXTEND_TAILS = (39, 90)          # 带声音接续时 tela 只认 39 + 51k 帧


def make_extend_job(src, p):
    """视频续写：截出成片的最后 N 帧交给 tela 当开头（--extend），接着往后生成；出片后把原片前面的部分接上，存成一整条。"""
    caps = tela_caps()
    if not caps.get("extend"):
        raise RuntimeError("现在的 tela 内核不支持续写，要 0.5.21 以上")
    out = _src_video(src, "续写")
    meta = probe(out)
    dur = float(meta.get("duration") or 0)
    tail = int(p.get("tail") or 39)
    if tail not in EXTEND_TAILS:
        tail = 39
    if dur * 24 < tail + 2:
        raise RuntimeError(f"这条成片只有 {dur:.1f} 秒，比接续长度（{tail} 帧）还短")
    try:
        sec = max(1.0, min(20.0, float(p.get("sec") or 5)))
    except (TypeError, ValueError):
        sec = 5.0
    n = tail + round(sec * 24)
    frames = n + (5 - n % 17 + 17) % 17
    req0 = src.get("request") or {}
    prompt = str(p.get("prompt") or "").strip() or str(req0.get("prompt") or "").strip()
    if not prompt:
        raise RuntimeError("写一下接下来发生什么")
    keep_audio = bool(p.get("audio", True)) and bool(meta.get("audio"))
    req = {"prompt": prompt, "seed": int(p.get("seed")) if str(p.get("seed") or "").lstrip("-").isdigit() and int(p.get("seed")) >= 0 else -1,
           "frames": frames, "audio": "generate" if str(p.get("sound") or "generate") != "none" else "none"}
    pics = [b for b in (ref_base(r) for r in req0.get("refs") or []) if kind_of(b) == "image" and Path(b).is_file()]
    if pics and p.get("pics", True):
        req["refs"] = list(dict.fromkeys(pics))          # 原来的人物图照样当参考，人物不走样
    _carry_sampling(req0, req)
    form = dict(src.get("form") or {})
    return {"id": uuid.uuid4().hex, "tab": src.get("tab") or "ref", "status": "queued", "request": req, "trim": None, "cut": None,
            "expand": False, "profile": src.get("profile") or {}, "form": form or None, "created_at": time.time(),
            "extend": {"src": out, "tail": tail, "audio": keep_audio and req["audio"] != "none", "dur": dur},
            "extend_of": src.get("id"), "thumb": src.get("poster")}


def make_dub_job(src, p):
    """只配音：画面一帧不动（tela --dub 直接复制原视频码流），按提示词重新生成声音。"""
    if not tela_caps().get("dub"):
        raise RuntimeError("现在的 tela 内核不支持配音，要 0.5.21 以上")
    out = _src_video(src, "配音")
    meta = probe(out)
    n = int(round(float(meta.get("duration") or 0) * float(meta.get("fps") or 24)))
    if n < 5:
        raise RuntimeError("视频太短，至少要 5 帧")
    prompt = str(p.get("prompt") or "").strip()
    if not prompt:
        raise RuntimeError("写一下要什么声音（环境声、音效、说话内容…）")
    w, h = int(meta.get("width") or 0), int(meta.get("height") or 0)
    req = {"prompt": prompt, "seed": -1, "frames": ((n - 5) // 17) * 17 + 5, "audio": "generate",
           "options": [f"dub={out}"]}
    if w and h:
        req["width"], req["height"] = max(32, round(w / 32) * 32), max(32, round(h / 32) * 32)
    _carry_sampling(src.get("request") or {}, req)
    req["options"] = [f"dub={out}"] + [o for o in req.get("options") or [] if not str(o).startswith("dub=")]
    return {"id": uuid.uuid4().hex, "tab": src.get("tab") or "ref", "status": "queued", "request": req, "trim": None, "cut": None,
            "expand": False, "profile": src.get("profile") or {}, "form": src.get("form"), "created_at": time.time(),
            "dub_of": src.get("id"), "thumb": src.get("poster")}


def extend_tail(src, tail, dur, jid):
    """成片的最后 tail 帧（24 帧/秒，带声音），给 tela 当续写的开头。"""
    out = CACHE / f"extend_{time.strftime('%Y%m%d_%H%M%S')}_{jid[:6]}.mp4"
    start = max(0.0, dur - tail / 24.0 - 0.02)
    r = run(["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.3f}", "-i", str(src), "-vf", "fps=24", "-frames:v", str(tail),
             "-af", "apad", "-t", f"{tail / 24.0:.4f}", "-c:v", "libx264", "-crf", "12", "-preset", "fast", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-b:a", "192k", str(out)], timeout=600)
    if not out.exists():
        raise RuntimeError("续写：截取成片结尾失败：" + r.stderr.decode("utf-8", "replace")[-200:])
    return str(out)


def extend_join(src, new, tail, dur, out):
    """原片去掉最后 tail 帧 + 续写出来的整段（它的开头就是那 tail 帧）→ 一整条。尺寸按原片，没声音的一段补静音。"""
    head = max(0.0, dur - tail / 24.0)
    ms, mn = probe(src), probe(new)
    w, h = int(ms.get("width") or 0), int(ms.get("height") or 0)
    if not w or not h:
        raise RuntimeError("续写：读不到原片尺寸")
    a0 = "[0:a]" if ms.get("audio") else None
    a1 = "[1:a]" if mn.get("audio") else None
    fc = (f"[0:v]trim=duration={head:.4f},setpts=PTS-STARTPTS,fps=24,format=yuv420p,setsar=1[v0];"
          f"[1:v]fps=24,scale={w}:{h}:flags=lanczos,format=yuv420p,setsar=1[v1];")
    if a0 or a1:
        fc += (f"{a0}atrim=duration={head:.4f},asetpts=PTS-STARTPTS,aresample=48000,aformat=channel_layouts=stereo[a0];" if a0 else
               f"anullsrc=r=48000:cl=stereo,atrim=duration={head:.4f}[a0];")
        nd = float(mn.get("duration") or 0)
        fc += (f"{a1}aresample=48000,aformat=channel_layouts=stereo[a1];" if a1 else f"anullsrc=r=48000:cl=stereo,atrim=duration={nd:.4f}[a1];")
        fc += "[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][a]"
        maps = ["-map", "[v]", "-map", "[a]", "-c:a", "aac", "-b:a", "192k"]
    else:
        fc += "[v0][v1]concat=n=2:v=1:a=0[v]"
        maps = ["-map", "[v]"]
    r = run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-i", str(new), "-filter_complex", fc] + maps +
            ["-c:v", "libx264", "-crf", str(out_crf()), "-preset", "medium", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)],
            timeout=1800)
    if not Path(out).exists() or Path(out).stat().st_size < 1024:
        raise RuntimeError("续写：拼接原片和续写部分失败：" + r.stderr.decode("utf-8", "replace")[-300:])


UPS_NAMES = {"relayvsr": "RelayVSR ×2", "relayvsr-x4": "RelayVSR ×4", "seedvr2": "SeedVR2 3B", "seedvr2-7b": "SeedVR2 7B",
             "seedvr2-7b-sharp": "SeedVR2 7B sharp"}
UPS_DIRS = ("diffusion_models", "upscale_models")


def _ups_kind(n):
    """文件名 → 它是哪种超分模型的主模型 / VAE（都小写比较）。认不出返回 (None, None)。"""
    n = n.lower()
    if "relayvsr" in n:
        role = "vae" if ("vae" in n or "flash" in n) else "dit"
        return ("relayvsr-x4" if "x4" in n else "relayvsr"), role
    if "seedvr2" in n or n.startswith("ema_vae"):
        if "vae" in n:
            return "seedvr2-vae", "vae"
        if "7b" in n:
            return ("seedvr2-7b-sharp" if "sharp" in n else "seedvr2-7b"), "dit"
        return "seedvr2", "dit"
    return None, None


_COND_OK = {}


def _seedvr2_ok(f):
    """tela 只认带 positive_conditioning 的 SeedVR2（Comfy-Org 版）；numz 插件版没有这个张量，tela 报 unrecognized。只读文件头。"""
    try:
        st = f.stat()
        key = (str(f), st.st_size, st.st_mtime)
        if key not in _COND_OK:
            with open(f, "rb") as h:
                n = struct.unpack("<Q", h.read(8))[0]
                _COND_OK[key] = n < 100_000_000 and b'"positive_conditioning"' in h.read(n)
        return _COND_OK[key]
    except OSError:
        return False


def ups_files(m=None):
    """在 models 里找各个超分模型的主模型和 VAE，子目录也找。
    返回 {名字: {"dit": Path|None, "dit_top": 主模型是否在第一层, "vae": Path|None, "vae_top": ...}}。
    同一种有好几个文件时：先 fp16、再 fp32、再 fp8、再其它；第一层的优先。7B sharp 单独算一种。"""
    m = m or models_dir()
    dits, vaes = {}, {}
    for d in UPS_DIRS:
        base = m / d
        if base.is_dir():
            for f in base.rglob("*.safetensors"):
                k, role = _ups_kind(f.name)
                if role == "dit" and (not k.startswith("seedvr2") or _seedvr2_ok(f)):
                    dits.setdefault(k, []).append((f, f.parent == base))
    if (m / "vae").is_dir():
        for f in (m / "vae").rglob("*.safetensors"):
            k, role = _ups_kind(f.name)
            if role == "vae":
                vaes.setdefault(k, []).append((f, f.parent == m / "vae"))
    def best(lst):
        if not lst:
            return None, False
        rank = lambda x: (not x[1], 0 if "fp16" in x[0].name.lower() else 1 if "fp32" in x[0].name.lower() else 2 if "fp8" in x[0].name.lower() else 3, x[0].name.lower())
        f, top = sorted(lst, key=rank)[0]
        return f, top
    out = {}
    for name, vk in (("relayvsr", "relayvsr"), ("relayvsr-x4", "relayvsr-x4"), ("seedvr2", "seedvr2-vae"), ("seedvr2-7b", "seedvr2-vae"),
                     ("seedvr2-7b-sharp", "seedvr2-vae")):
        dit, dtop = best(dits.get(name))
        vae, vtop = best(vaes.get(vk))
        out[name] = {"dit": dit, "dit_top": dtop, "vae": vae, "vae_top": vtop}
    return out


def ups_spec(name):
    """超分选项交给 tela 的写法：一律传 Studio 找到的主模型和 VAE 的完整路径（RelayVSR 再写明 ×2/×4）。
    不传名字让 tela 自己找：它不进子目录，也不一定认 Comfy-Org 的文件名，7B 和 7B sharp 都在时还可能拿错。"""
    key = "relayvsr" if name == "relayvsr-x2" else name
    f = ups_files().get(key)
    if not f or not f["dit"]:
        raise RuntimeError(f"模型目录里没找到 {UPS_NAMES.get(key, name)} 的模型")
    if not f["vae"]:
        raise RuntimeError(f"模型目录的 vae 里没找到 {UPS_NAMES.get(key, name)} 要的 VAE")
    if key.startswith("relayvsr"):            # ×2、×4 是两套权重，写明倍数（和名字 relayvsr-x2/-x4 一样）
        return f"{f['dit']}:x{4 if key == 'relayvsr-x4' else 2}:vae={f['vae']}"
    return f"{f['dit']}:vae={f['vae']}"        # SeedVR2 倍数不写，用 tela 的默认


UPS_KEYS = ("relayvsr", "relayvsr-x2", "relayvsr-x4", "seedvr2", "seedvr2-7b", "seedvr2-7b-sharp")
UPS_COLOR_FIX = ("lab", "wavelet", "adain", "off")


def ups_option(p):
    """界面给的超分设置 → 交给 tela 的 upscaler=… 选项。p: name，以及可选的
    detail（RelayVSR 细节强度 0–1）、interval（RelayVSR 关键帧间隔，tela 默认 15）、
    cfix（SeedVR2 颜色校正，tela 默认 lab）、tile（SeedVR2 VAE 分块边长，0 = 自动）。空的不写，用 tela 默认。"""
    name = str(p.get("name") or "relayvsr")
    spec = ups_spec(name) if name in UPS_KEYS else extra_path(name)
    def given(k):
        v = p.get(k)
        return v not in (None, "") and str(v).strip() not in ("", "None")
    if name.startswith("relayvsr"):
        if given("detail"):
            spec += f":detail={max(0.0, min(1.0, float(p['detail']))):g}"
        if given("interval"):
            spec += f":interval={max(1, min(120, int(float(p['interval']))))}"
    elif name.startswith("seedvr2"):
        if str(p.get("cfix") or "") in UPS_COLOR_FIX and p.get("cfix") != "lab":
            spec += f":color-fix={p['cfix']}"
        if given("tile") and int(float(p["tile"])) > 0:
            spec += f":tile={max(256, min(2048, int(float(p['tile']))))}"
    return "upscaler=" + spec


def ups_label(opt):
    """日志里显示用：upscaler=… → “SeedVR2 7B（seedvr2_7b_fp16.safetensors · color-fix=wavelet）”。"""
    spec = opt.split("=", 1)[1]
    head = re.split(r":(?:x\d|vae=|detail=|interval=|color-fix=|tile=)", spec)[0]
    mods = [m for m in re.findall(r":((?:detail|interval|color-fix|tile)=[^:]+)", spec)]
    return Path(head).name + (" · " + " ".join(mods) if mods else "")


def make_ups_job(src, name, params=None):
    """给一条成片单独超分（RelayVSR / SeedVR2）：成片当输入，不再生成，声音照搬。params 见 ups_option。"""
    if not tela_caps().get("ups"):
        raise RuntimeError("现在这份 tela 还不能超分，要 0.5.19 以上的内核")
    if name not in UPS_NAMES and name != "relayvsr-x2":
        raise RuntimeError("不认识的超分模型")
    out = str(src.get("out") or "")
    if src.get("status") != "done" or not out or not Path(out).is_file():
        raise RuntimeError("这条成片不在了")
    req = {"refs": [out], "options": [ups_option({**(params or {}), "name": name})], "seed": -1}
    return {"id": uuid.uuid4().hex, "tab": src.get("tab") or "ref", "status": "queued", "request": req, "trim": None, "cut": None,
            "expand": False, "profile": src.get("profile") or {}, "form": src.get("form"), "created_at": time.time(),
            "ups_of": src.get("id"), "thumb": src.get("poster")}


def apply_inpaint(job, req, inp, canvas, trim):
    """局部重绘：canvas 是底片（截好的参考视频或底图），遮罩里白色的地方重画、黑色的保留。"""
    jid = job["id"]
    still = kind_of(str(canvas)) == "image"
    if inp.get("mode") == "face":
        import face_blur
        job["stage"] = "找脸做遮罩"
        log("局部重绘：逐帧找脸，做脸部遮罩…")
        out = CACHE / f"mask_{time.strftime('%Y%m%d_%H%M%S')}_{jid[:6]}{'.png' if still else '.mp4'}"
        mask, st = face_blur.face_mask(canvas, out, probe(canvas), log)
        if not mask:
            raise RuntimeError("局部重绘：这一段里没有找到脸，做不出脸部遮罩。可以改成自己上传遮罩")
        log(f"局部重绘：{st['found']}/{st['frames']} 帧有脸")
    else:
        mask = str(inp.get("mask") or "")
        if not mask or not Path(mask).is_file():
            raise RuntimeError("局部重绘：遮罩文件不存在")
        if kind_of(mask) == "video" and trim and trim.get("path"):
            mask = trim_video(mask, trim["start"], trim["end"], "m" + jid, trim.get("need"))   # 遮罩视频和底片截同一段
    if job.get("cancel"):
        raise RuntimeError("已取消")

    def num(v, lo, hi, d):
        try:
            return max(lo, min(hi, float(v)))
        except (TypeError, ValueError):
            return d
    sfx = ":invert" if inp.get("invert") and inp.get("mode") != "face" else ""
    grow, feather = int(num(inp.get("grow"), 0, 256, 0)), int(num(inp.get("feather"), 0, 256, 0))
    sfx += (f":grow={grow}" if grow else "") + (f":feather={feather}" if feather else "")
    den = num(inp.get("denoise"), 0.05, 1.0, 1.0)
    opts = [o for o in (req.get("options") or []) if not re.match(r"(canvas|mask|denoise|facefix)=", str(o))]
    opts += [f"canvas={ascii_path(canvas)}", f"mask={ascii_path(mask)}{sfx}"]
    if den < 0.999:
        opts.append(f"denoise={den:g}")
    if inp.get("facefix"):
        opts.append("facefix=on")
    req["options"] = opts
    req["refs"] = [r for r in req.get("refs") or [] if ref_base(r) != str(canvas)]
    if not req["refs"]:
        req.pop("refs")
    if req.get("audio") == "forced":                     # “原片声音”：直接沿用底片自己的声音
        req["audio"] = str(canvas) if (not still and probe(canvas).get("audio")) else "generate"
    log(f"局部重绘：重画强度 {den:g}" + (f"，遮罩外扩 {grow}px" if grow else "") + (f"，羽化 {feather}px" if feather else "") + ("，只高清重画遮罩那一块" if inp.get("facefix") else ""))
    return req


def is_pruned(path):
    """tela 的加载器只认剪枝版：文件里要有 adaln_t_table（时间步查表）。只读文件头，结果按修改时间缓存。
    读不出来时返回 True，不乱拦。"""
    try:
        st = Path(path).stat()
        key = (str(path), st.st_mtime, st.st_size)
        if key not in _PRUNED:
            import struct
            with open(path, "rb") as fh:
                n = struct.unpack("<Q", fh.read(8))[0]
                head = fh.read(n) if n < 64 * 2**20 else b""
            _PRUNED[key] = (b'adaln_t_table"' in head) if head else True
        return _PRUNED[key]
    except Exception:
        return True


def scan_models():
    m = models_dir()
    dm = m / "diffusion_models"
    ckpts = []
    bad = bad_ckpts()
    if dm.is_dir():
        for p in sorted(dm.rglob("*.safetensors"), key=lambda x: x.name.lower()):
            rel = p.relative_to(dm).as_posix()
            low = rel.lower()
            if not any(k in low for k in ("h3", "minimax", "viggle", "dasiwa")) or "music3" in low:
                continue
            ckpts.append({"path": str(p), "name": p.name, "rel": rel, "gb": round(p.stat().st_size / 2**30, 1), "bad": p.name in bad or ckpt_unreadable(p)})
    loras, more = [], []      # more：名字看不出是 H3 的，放在「更多 LoRA」里让用户自己选
    lr = m / "loras"
    if lr.is_dir():
        for p in sorted(lr.rglob("*.safetensors"), key=lambda x: x.name.lower()):
            rel = p.relative_to(lr).as_posix()
            low = rel.lower()
            if low.startswith("_h3tela_ascii/") or low.startswith("dials/"):     # 给中文名 LoRA 建的英文名链接、dial 文件，不当 LoRA 列出来
                continue
            item = {"file": rel, "name": p.stem, "mb": round(p.stat().st_size / 2**20)}
            (loras if low.startswith("h3/") or any(k in low for k in ("minimax_h3", "pika_h3", "pi_h3")) else more).append(item)
    more.sort(key=lambda x: (x["file"].rsplit("/", 1)[0].lower() if "/" in x["file"] else "", x["name"].lower()))
    return {"checkpoints": ckpts, "loras": loras, "loras_more": more, **scan_extras(m)}


EXTRA_DIRS = {"latent_upscalers": ("latent_upscale_models",), "controlnets": ("model_patches",), "dials": ("dials", "loras/dials")}


LATENT_UPS_KEYS = ("conv_in.weight", "conv_in.bias", "in_blocks.0.emb_layers.1.weight", "in_blocks.1.dwconv.weight",
                   "conv_out.weight", "conv_out.bias", "embed.0.weight", "embed.0.bias", "embed.2.weight", "embed.2.bias",
                   "norm_out.weight", "norm_out.bias")
_LUPS_OK = {}


def latent_upscaler_ok(p):
    """这个文件是不是 tela 能用的 H3 latent 放大模型：只读文件头，按大小和修改时间缓存。"""
    try:
        st = p.stat()
    except OSError:
        return False
    k = (str(p), st.st_size, st.st_mtime)
    if k not in _LUPS_OK:
        h = st_header(p)
        _LUPS_OK[k] = bool(h) and all(x in h for x in LATENT_UPS_KEYS)
    return _LUPS_OK[k]


def scan_extras(m=None):
    """0.5.20 的新模型：latent 放大模型、ControlNet、dial，以及像素超分（RelayVSR / SeedVR2）有没有对应的文件。"""
    m = m or models_dir()
    out = {}
    for key, dirs in EXTRA_DIRS.items():
        items = []
        for d in dirs:
            base = m / d
            if not base.is_dir():
                continue
            for p in sorted(base.rglob("*.safetensors"), key=lambda x: (not x.name.lower().startswith("minimax"), x.name.lower())):   # 官方的排前面，当默认
                low = p.name.lower()
                if key == "latent_upscalers" and not ("h3" in low or "minimax" in low):
                    continue                     # LTX 之类别家的放大模型 tela 用不了
                if key == "latent_upscalers" and not latent_upscaler_ok(p):
                    continue                     # 名字像、但不是 tela 认的格式（缺必需的权重），选了也会报错
                if key == "controlnets" and not ("h3" in low or "minimax" in low):
                    continue
                items.append({"file": f"{d}/{p.relative_to(base).as_posix()}", "name": p.stem, "mb": round(p.stat().st_size / 2**20)})
        out[key] = items
    uf = ups_files(m)       # 主模型和 VAE 都要有；放子目录也算
    out["upscalers"] = {("relayvsr-x2" if k == "relayvsr" else k): bool(v["dit"] and v["vae"]) for k, v in uf.items()}
    return out


def extra_path(rel):
    """界面传来的 models 下相对路径（如 latent_upscale_models/xxx.safetensors）→ tela 能读的完整路径。"""
    rel = str(rel or "").replace("\\", "/").lstrip("/")
    p = (models_dir() / rel).resolve()
    if ".." in Path(rel).parts or not p.is_file():
        raise RuntimeError(f"模型文件不在了：{rel}。检查设置里的模型目录")
    return ascii_path(p)


# ---------------------------------------------------------------- GPU 状态（后台采样）

GPU = {"util": None, "mem_used": None, "mem_total": None, "name": ""}


def driver_major():
    """显卡驱动的主版本号（如 591.44 → 591）；查不到返回 None。"""
    v = str(GPU.get("driver") or "")
    if not v:
        try:
            r = run(["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"], timeout=10)
            v = r.stdout.decode(errors="replace").strip().splitlines()[0].strip()
        except Exception:
            return None
    m = re.match(r"(\d+)", v)
    return int(m.group(1)) if m else None


CU13_DRIVER = 580   # 自带的 tela 是 CUDA 13.4 编译的（cu134），显卡驱动要 R580 以上
SYS = {"cpu": None, "ram_used": None, "ram_total": None}        # CPU 占用 %、内存 MB


def _ram():
    """(已用 MB, 总共 MB)"""
    import ctypes

    class MS(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong)] + [(n, ctypes.c_ulonglong) for n in
                    ("ullTotalPhys", "ullAvailPhys", "ullTotalPageFile", "ullAvailPageFile", "ullTotalVirtual", "ullAvailVirtual", "ullAvailExtendedVirtual")]
    m = MS(); m.dwLength = ctypes.sizeof(MS)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    return (m.ullTotalPhys - m.ullAvailPhys) >> 20, m.ullTotalPhys >> 20


def _cpu_times():
    import ctypes
    idle, kern, user = ctypes.c_ulonglong(), ctypes.c_ulonglong(), ctypes.c_ulonglong()
    ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user))
    return idle.value, kern.value + user.value                  # 内核时间里已经包含空闲时间


def sys_sampler():
    last = None
    while True:
        try:
            used, total = _ram()
            SYS.update(ram_used=used, ram_total=total)
            now = _cpu_times()
            if last and now[1] > last[1]:
                SYS["cpu"] = round(max(0.0, min(100.0, 100.0 * (1 - (now[0] - last[0]) / (now[1] - last[1])))), 1)
            last = now
        except Exception:
            pass
        time.sleep(2)


def trim_memory():
    """让能碰到的进程把闲置的内存交还给系统（和常见的「内存清理」是同一个做法）。只是把闲置页换出，不关任何程序。"""
    import ctypes
    k32, psapi = ctypes.windll.kernel32, ctypes.windll.psapi
    k32.OpenProcess.restype = ctypes.c_void_p
    ids = (ctypes.c_ulong * 4096)(); got = ctypes.c_ulong()
    if not psapi.EnumProcesses(ctypes.byref(ids), ctypes.sizeof(ids), ctypes.byref(got)):
        return
    for pid in ids[:got.value // ctypes.sizeof(ctypes.c_ulong)]:
        h = k32.OpenProcess(0x0100 | 0x0400, False, pid)        # SET_QUOTA | QUERY_INFORMATION
        if h:
            try:
                psapi.EmptyWorkingSet(ctypes.c_void_p(h))
            finally:
                k32.CloseHandle(ctypes.c_void_p(h))


GPUS = []     # 所有显卡：[{index, name, mem_total}]


def vram_reserve_gb(total_mb):
    """「自动」时给桌面和别的程序留多少显存：24 GB 以下的卡留 1~2 GB（8 GB 及以下留 1，其余留 1.5），24 GB 及以上留 2 GB。"""
    nominal = round(total_mb / 1024)
    return 2.0 if nominal >= 24 else 1.0 if nominal <= 8 else 1.5


def auto_vram_budget():
    """设置里显存上限选「自动」时实际给 tela 的上限：显卡显存减去保留量，按 256 MB 取整。读不到显卡就交给 tela。"""
    g = next((x for x in GPUS if x["index"] == gpu_index()), GPUS[0] if GPUS else None)
    mb = (g or {}).get("mem_total", 0)
    if not mb:
        return ""
    return f"{max(3072, int(mb - vram_reserve_gb(mb) * 1024) // 256 * 256)}mb"


def vram_flag():
    """设置里的显存上限 → 传给 tela 的 --vram-budget 值；空 = 不传（不限制）。"""
    v = str(SETTINGS.get("vram_budget") or "auto").strip().lower()
    if v == "auto":
        return auto_vram_budget()
    if v == "unlimited":
        return ""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(gb|mb)", v)
    if not m:
        return auto_vram_budget()
    x = float(m.group(1))
    if m.group(2) == "mb":
        return f"{int(x)}mb"
    return f"{int(x)}gb" if x == int(x) else f"{int(x * 1024)}mb"


def _preprocess_cuda_dirs():
    """收集可能存放 CUDA / cuDNN 运行库 DLL 的目录。"""
    dirs = []
    try:
        te = tela_exe()
        if te:
            dirs.append(str(Path(te).parent))
    except Exception:
        pass
    for d in (TELA_HOME / "tela" / "bin", TELA_HOME / "bin"):
        dirs.append(str(d))
    return dirs


def gpu_index():
    """设置里选的显卡编号（nvidia-smi 的顺序）；没选或那块卡不在了就用第一块。"""
    g = str(SETTINGS.get("gpu") or "")
    return int(g) if g.isdigit() and (not GPUS or any(x["index"] == int(g) for x in GPUS)) else 0


def gpu_sampler():
    while True:
        try:
            r = run(["nvidia-smi", "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,driver_version",
                     "--format=csv,noheader,nounits"], timeout=10)
            rows = [[x.strip() for x in ln.split(",")] for ln in r.stdout.decode().splitlines() if ln.strip()]
            GPUS[:] = [{"index": int(x[0]), "name": x[1].replace("NVIDIA GeForce ", ""), "mem_total": int(x[4])} for x in rows]
            want = gpu_index()
            idx, name, util, used, total, temp, drv = (next((x for x in rows if int(x[0]) == want), rows[0]) + [""])[:7]
            GPU.update(index=int(idx), name=name.replace("NVIDIA GeForce ", ""), util=int(util),
                       mem_used=int(used), mem_total=int(total), temp=int(temp) if temp.isdigit() else None, count=len(rows), driver=drv)
        except Exception:
            pass
        time.sleep(2)


threading.Thread(target=gpu_sampler, daemon=True).start()
if os.name == "nt":
    threading.Thread(target=sys_sampler, daemon=True).start()


# ---------------------------------------------------------------- AI 控制通道（给 mcp_server.py 用）
# 生成参数、素材、分镜 md 都在界面里拼，所以 AI 的「界面操作」交给打开着的界面去执行：
# AI → POST /api/agent/ui → 排进队列 → 界面长轮询 GET /api/agent/next 取走 → 执行完 POST /api/agent/result → 返回给 AI
AGENT = {"q": deque(), "res": {}, "seen": 0.0, "cv": threading.Condition()}


def agent_ui(action, args, timeout=60):
    if time.time() - AGENT["seen"] > 30:
        return {"ok": False, "error": "软件界面没有打开：AI 的界面操作要靠打开着的窗口执行。先打开小肥猴 H3-tela Studio（或调用 launch_app）"}
    cid = uuid.uuid4().hex
    with AGENT["cv"]:
        AGENT["q"].append({"id": cid, "action": action, "args": args or {}})
        AGENT["cv"].notify_all()
        end = time.time() + max(1, min(float(timeout or 60), 600))
        while cid not in AGENT["res"]:
            left = end - time.time()
            if left <= 0:
                AGENT["q"] = deque(x for x in AGENT["q"] if x["id"] != cid)
                return {"ok": False, "error": f"界面 {int(timeout)} 秒内没有完成「{action}」"}
            AGENT["cv"].wait(left)
        return AGENT["res"].pop(cid)


# ---------------------------------------------------------------- tela serve 进程

class TelaServe:
    def __init__(self):
        self.proc = None
        self.profile = None
        self.state = "stopped"       # stopped | starting | ready | error
        self.error = ""
        self.health = {}
        self.log = deque(maxlen=600)
        self.log_seq = 0
        self.started_at = 0
        self.lock = threading.RLock()

    def _push(self, line):
        self.log.append(line)
        self.log_seq += 1
        log(line, "tela")
        if "window_ckpt" in line:
            _handle_window_ckpt_log(line)

    def _reader(self, proc):
        buf = b""
        while True:
            chunk = proc.stdout.read1(4096)
            if not chunk:
                break
            buf += chunk
            parts = re.split(rb"[\r\n]", buf)
            buf = parts.pop()
            for part in parts:
                line = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", part.decode("utf-8", "replace")).rstrip()
                if line.strip():
                    self._push(line)
        if buf.strip():
            self._push(buf.decode("utf-8", "replace"))

    def start(self, checkpoint, loras):
        with self.lock:
            self.stop()
            # 配套模型（文本编码器、VAE）名字不标准的先补上链接；真缺的直接说清楚缺哪个、放哪里
            try:
                _, miss = support_models(fix=True)
            except Exception as e:
                miss = []
                log(f"检查配套模型时出错：{e}")
            if miss:
                self.state, self.error = "error", "模型不全，tela 没法启动。" + "；".join(miss)
                self._push(self.error)
                return False
            try:
                mdir, te_tag = tela_models()
            except RuntimeError as e:
                self.state, self.error = "error", str(e)
                self._push(self.error)
                return False
            dm = driver_major()
            if tela_caps().get("cu13") and dm is not None and dm < CU13_DRIVER:
                self.state, self.error = "error", (f"显卡驱动版本太旧（{GPU.get('driver') or dm}）。自带的 tela 内核是 CUDA 13 版，"
                                                   f"要 NVIDIA 驱动 {CU13_DRIVER} 或更新的版本。到 NVIDIA 官网或 GeForce Experience / NVIDIA App 更新显卡驱动后重开软件")
                self._push(self.error)
                return False
            self.opts = tela_opts()
            cmd = [ascii_path(tela_exe()), "serve", "--models", ascii_path(mdir),
                   "--checkpoint", ascii_path(checkpoint), "--lora", "none"]
            enc = self.opts[1]
            if enc == "auto" and picked_vae()[1] == "fp16":
                enc = "fp16"
            if enc in ("int8", "fp16"):
                cmd += ["--quant", f"vae-video-enc={enc}"]
            if self.opts[2] in ("int8", "int4"):
                cmd += ["--quant", f"vae-video-dec={self.opts[2]}"]
            env = dict(os.environ, NO_COLOR="1")
            if os.name == "nt":
                for ek in ("TEMP", "TMP", "TMPDIR"):
                    ev = env.get(ek) or ""
                    if ev and not _is_ascii(ev):
                        env[ek] = ascii_path(ev)
            # 选了显卡：按 nvidia-smi 的编号顺序（PCI 总线顺序）只把这一块给 tela 看见，tela 里它就是第 0 块
            if len(GPUS) > 1 or gpu_index():
                env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
                env["CUDA_VISIBLE_DEVICES"] = str(gpu_index())
                log(f"tela 用第 {gpu_index()} 块显卡" + next((f"（{g['name']}）" for g in GPUS if g["index"] == gpu_index()), ""))
            croot = tela_cache_root()
            if te_tag:
                # 换了文本编码器：tela 的缓存另放一处，免得用到默认编码器算过的结果
                tc = (croot or CACHE) / f"tela-te-{te_tag}"
                tc.mkdir(parents=True, exist_ok=True)
                env["TELA_CACHE"] = ascii_path(tc)
            elif croot:
                try:
                    croot.mkdir(parents=True, exist_ok=True)
                    env["TELA_CACHE"] = ascii_path(croot)
                except OSError as e:
                    log(f"设置里的 tela 缓存位置建不了（{e}），这次先用默认位置 {default_tela_cache()}")
            if "TELA_CACHE" not in env or not _is_ascii(env["TELA_CACHE"]):
                dc = Path(env.get("TELA_CACHE") or default_tela_cache())
                if not _is_ascii(str(dc)):              # 用户名是中文时默认缓存在 C:\Users\中文名\…：换成英文链接，还是同一个文件夹
                    try:
                        dc.mkdir(parents=True, exist_ok=True)
                        env["TELA_CACHE"] = ascii_path(dc)
                    except OSError:
                        pass
            for k in ("TEMP", "TMP"):                   # 临时文件夹同理
                v = env.get(k) or ""
                if v and not _is_ascii(v) and Path(v).is_dir():
                    env[k] = ascii_path(v)
            sweep_spill()
            for f, st, mode in map(lora_key, loras):
                cmd += ["--lora", f"{lora_arg(f)}:{st}" + (f":{mode}" if mode else "")]
            self.spark = "off" if SETTINGS.get("spark") == "off" else "on"
            pv = "on" if tela_caps().get("preview") and SETTINGS.get("sample_preview", "on") != "off" else "off"
            cmd += ["--spark", self.spark, "--preview", pv]
            if tela_caps().get("reblock") and SETTINGS.get("spark_reuse") in ("on", "off"):
                cmd += ["--spark-reblock-reuse", SETTINGS["spark_reuse"]]
            vb = vram_flag()
            if vb:
                cmd += ["--vram-budget", vb]
                if str(SETTINGS.get("vram_budget") or "auto") == "auto":
                    log(f"显存上限选的自动：这块卡按 {vb} 给 tela，留出余量给桌面和别的程序，免得显存挤满后变得很慢")
            else:
                log("显存上限选的不限制：tela 会用满显存，桌面和别的程序抢显存时可能慢几十倍")
            if SETTINGS.get("preload_codecs", "auto") in ("on", "off"):
                cmd += ["--preload-codecs", SETTINGS["preload_codecs"]]
            if tela_caps()["legacy_flag"]:
                cmd += ["--allow-legacy-render"]                # 新版 tela 默认不开 /render
            if tela_caps()["allow_local_paths"]:
                cmd += ["--allow-local-paths"]                  # 异步 /v1/videos 允许传本地素材路径与输出路径
            if tela_caps()["new"]:
                if re.fullmatch(r"\d{2,3}", self.opts[4]):
                    cmd += ["--gpu-limit", self.opts[4]]
                if self.opts[5] in ("int8", "w4a8", "nvfp4a8"):
                    cmd += ["--quant", f"text={self.opts[5]}"]
                te_pick = models_dir() / "text_encoders" / self.opts[0] if self.opts[0] else None
                if te_pick and te_pick.is_file():
                    cmd += ["--text-encoder", ascii_path(te_pick)]   # 自选的文本编码器直接指给 tela，格式由它自己认
            extra = (SETTINGS.get("extra_args") or "").split()
            want = int(SETTINGS.get("tela_port") or 8765)
            kill_stale_tela(want, quiet=True)
            if _TELA_PORT[0] != want:
                kill_stale_tela(_TELA_PORT[0], quiet=True)
            port = pick_tela_port()
            if port != want:
                msg = (f"端口 {want} 被别的程序占着，或者被 Windows 保留了（开过 Hyper-V、WSL、Docker 常见），"
                       f"tela 改用端口 {port}")
                log(msg)
                self._push("[工作台] " + msg)
            _TELA_PORT[0] = port
            cmd += extra + ["--listen", f"127.0.0.1:{port}"]
            self._push("$ " + " ".join(f'"{c}"' if " " in c else c for c in cmd))
            self.last_launch = (list(cmd), {k: env.get(k, "") for k in ("TELA_CACHE", "TEMP", "TMP")})
            try:
                self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                             stdin=subprocess.DEVNULL, cwd=ascii_path(TELA_HOME),
                                             env=env, creationflags=NOFLAGS)
                bind_child(self.proc)
            except Exception as e:
                self.state, self.error = "error", f"无法启动 tela：{tela_errors.explain(str(e))[0]}（{e}）。检查 设置 里 tela 程序的位置对不对"
                return False
            self.profile = (checkpoint, tuple(lora_key(l) for l in loras))
            self.state, self.error, self.started_at = "starting", "", time.time()
            threading.Thread(target=self._reader, args=(self.proc,), daemon=True).start()
        t0 = time.time()
        while time.time() - t0 < 900:
            proc = self.proc
            if proc is None:
                return False
            if proc.poll() is not None:
                with self.lock:
                    self.state = "error"
                    tail = list(self.log)[-3:]
                    if any("no tensor" in x for x in tail):
                        mark_bad(checkpoint)
                        self.error = bad_msg(checkpoint)
                    else:
                        zh, raw = tela_errors.explain_tail(list(self.log)[-8:])
                        self.error = tela_fail_hint(tail) or (f"tela 启动失败：{zh}" + (f"（原文：{raw[-300:]}）" if raw else ""))
                        if any(re.search(r"No mapping for the Unicode|error 1113", x, re.I) for x in self.log):
                            d = codepage_diag(getattr(self, "last_launch", None))
                            self.error += "\n" + d
                            self._push("[编码诊断] " + d)
                return False
            if self.fetch_health().get("ready"):
                with self.lock:
                    self.state = "ready"
                return True
            time.sleep(1)
        with self.lock:
            self.state, self.error = "error", "等了 15 分钟 tela 还没准备好。模型可能放在很慢的硬盘上，或者内存不够在反复读盘；关掉占内存的程序再试，日志里能看到它卡在哪一步"
        return False

    def stop(self):
        with self.lock:
            p, self.proc, self.profile, self.health = self.proc, None, None, {}
            if p and p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=10)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
            self.state = "stopped"
        if p:
            # 直接结束的 tela 来不及删自己的临时分片（spill），稍等进程完全退出后替它删
            threading.Timer(2, lambda: sweep_spill()).start()

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def fetch_health(self):
        try:
            with urllib.request.urlopen(tela_url() + "/health", timeout=2) as r:
                self.health = json.loads(r.read().decode("utf-8"))
                return self.health
        except Exception:
            return {}

    def post(self, path, obj, timeout=None):
        _, res = self.post_status(path, obj, timeout=timeout)
        return res

    def post_status(self, path, obj=None, timeout=None):
        data = json.dumps(tela_paths(obj) if obj is not None else {}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(tela_url() + path, data=data, method="POST",
                                     headers={"Content-Type": "application/json",
                                              "Content-Length": str(len(data))})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
                return r.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as e:
            try:
                raw = e.read().decode("utf-8", "replace")
                return e.code, (json.loads(raw) if raw.strip() else {"ok": False, "error": f"HTTP {e.code}"})
            except Exception:
                return e.code, {"ok": False, "error": f"HTTP {e.code}"}
        except Exception as e:
            return 0, {"ok": False, "error": str(e)}

    def get_json(self, path, timeout=10):
        req = urllib.request.Request(tela_url() + path, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode("utf-8", "replace"))
            except Exception:
                return e.code, {"ok": False, "error": f"HTTP {e.code}"}
        except Exception as e:
            return 0, {"ok": False, "error": str(e)}

    def get_bytes(self, path, timeout=10):
        req = urllib.request.Request(tela_url() + path, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                hdrs = {k.lower(): v for k, v in r.headers.items()}
                return r.status, hdrs, r.read()
        except urllib.error.HTTPError as e:
            hdrs = {k.lower(): v for k, v in e.headers.items()} if e.headers else {}
            return e.code, hdrs, b""
        except Exception:
            return 0, {}, b""


TELA = TelaServe()


# ---------------------------------------------------------------- 队列与历史

HIST_LOCK = threading.Lock()
HISTORY = load_portable_json(HISTORY_FILE, [])


def save_history():
    with HIST_LOCK:
        save_portable_json(HISTORY_FILE, HISTORY)


QUEUE = []
QUEUE_LOCK = threading.Condition()
CURRENT = {"job": None}
REFMOD_BUSY = [False]                  # 正在做 RefMod：队列先等着


def stage_from_log(lines, prev):
    stage = prev
    for line in lines:
        low = line.lower()
        if low.startswith(("stages ", "render ", "clip ")):
            stage = "收尾"
        elif low.startswith("decode") or ("video_vae loaded" in low and stage == "采样") or "vae_decode" in low:
            stage = "解码"
        elif "window_step" in low or "window_substep" in low or "window_resume" in low or "sampl" in low or re.search(r"\bstep[\s=]+\d+", low):
            stage = "采样"
        elif "text_encoder" in low or low.startswith("cache prompt") or "codecs evicted" in low or low.startswith("refmod "):
            stage = "编码" if stage in ("准备", "编码") else stage
    return stage


TE_LOAD_TAGS = ("text_weights", "text_w4", "text_w4a8", "text_nvfp4", "text_bf16")


def enc_detail(lines, prev=None):
    d = dict(prev or {})
    for line in lines:
        low = line.strip().lower()
        if not low:
            continue
        tag = low.split(None, 1)[0].strip("[]:")
        if tag == "text_encoder" and "prefix=" in low:
            d["sub"] = "加载文本编码器、编码提示词"
        elif tag in TE_LOAD_TAGS:
            d["sub"] = "编码提示词"
        elif (tag == "text_encoder" and "prompt_cache=hit" in low) or (tag == "codecs" and "text_encoder after encode" in low):
            d["sub"] = "编码参考图和视频"
        elif tag == "cache" and "prompt=" in low:
            d["sub"] = "加载主模型、准备采样"
        elif tag in ("dit_load", "dit_stream"):
            d["sub"] = "加载主模型、准备采样"
        if "weight_spill" in low or "degraded to disk" in low or ("host_ram_budget" in low and "stream" in low):
            d["slow"] = "内存不够，tela 正在借硬盘中转，会慢很多"
    return d


def calib_running(lines):
    start = done = -1
    for i, line in enumerate(lines):
        low = line.lower()
        if "calibrating" in low and "cache miss" in low:
            start = i
        elif "calibrated & cached" in low or "calibrated and cached" in low:
            done = i
    return start > done


def win_from_log(lines, prev=None):
    """分窗口生成时 tela 打的日志，支持：
      context_window … windows=N … blend=auto|pin|average … seq_steps=k/S
      window_resume  phase=seq skipped_windows=k/N | phase=seq skipped_all windows=N | phase=joint skipped_steps=k/S
      window_substep phase=joint step=s/S [sub=a/b] window=k/N ms=…（每扫完一个窗口实时打点）
      window_step    phase=seq window=k/N step=s/S ms=… | phase=joint step=s/S windows=N ms=…
    返回 {n, steps, seq, blend, phase, w, s, step_done, done, total, frac, unit_ms, resumed}；没分窗口返回 None。"""
    w = dict(prev) if prev else None
    for line in lines:
        m = re.search(r"context_window\b.*?\bwindows=(\d+)", line)
        if m:
            n = int(m.group(1))
            sq = re.search(r"\bseq_steps=(\d+)/(\d+)", line)
            bl = re.search(r"\bblend=([a-zA-Z0-9_:]+)", line)
            S = int(sq.group(2)) if sq else 0
            seq = int(sq.group(1)) if sq else 0
            blend = (bl.group(1).split(":", 1)[0] if bl else "")
            w = {"n": n, "steps": S, "seq": seq, "blend": blend, "phase": "", "w": 0, "s": 0,
                 "step_done": False, "done": 0, "total": n * S, "frac": 0.0, "unit_ms": 0, "resumed": False}
            continue
        mr = re.search(r"window_resume\b(.*)", line)
        if mr and w:
            rt = mr.group(1)
            n = max(1, int(w.get("n") or 1))
            S = max(1, int(w.get("steps") or 1))
            seq = int(w.get("seq") or 0)
            msq = re.search(r"phase=seq\s+skipped_windows=(\d+)/(\d+)", rt)
            msa = re.search(r"phase=seq\s+skipped_all\s+windows=(\d+)", rt)
            mj = re.search(r"phase=joint\s+skipped_steps=(\d+)/(\d+)", rt)
            if msq:
                k, n2 = int(msq.group(1)), int(msq.group(2))
                n = w["n"] = n2
                seq_eff = seq or S
                done = k * seq_eff
                w.update(phase="seq", w=k, s=seq_eff, step_done=True, done=done, total=n * S,
                         frac=min(1.0, done / max(1, n * S)), resumed=True)
            elif msa:
                n2 = int(msa.group(1))
                n = w["n"] = n2
                done = seq * n
                w.update(phase="joint", w=0, s=seq, step_done=True, done=done, total=n * S,
                         frac=min(1.0, done / max(1, n * S)), resumed=True)
            elif mj:
                k, S2 = int(mj.group(1)), int(mj.group(2))
                S = w["steps"] = S2
                done = k * n
                w.update(phase="joint", w=0, s=k, step_done=True, done=done, total=n * S,
                         frac=min(1.0, done / max(1, n * S)), resumed=True)
            continue
        msub = re.search(r"window_substep\b(.*)", line)
        if msub:
            t = msub.group(1)
            st = re.search(r"\bstep=(\d+)/(\d+)", t)
            wn = re.search(r"\bwindow=(\d+)/(\d+)", t)
            if not st or not wn:
                continue
            s, S = int(st.group(1)), int(st.group(2))
            k, n = int(wn.group(1)), int(wn.group(2))
            sb = re.search(r"\bsub=(\d+)/(\d+)", t)
            sub_i, sub_n = (int(sb.group(1)), int(sb.group(2))) if sb else (1, 1)
            ms_m = re.search(r"\bms=([\d.]+)", t)
            ms = float(ms_m.group(1)) if ms_m else 0.0
            if not w:
                w = {"n": n, "steps": S, "seq": 0, "blend": "", "unit_ms": 0}
            w["n"], w["steps"] = n, S
            in_step = ((sub_i - 1) * n + k) / max(1, sub_n)
            done_f = max(0.0, (s - 1) * n + in_step)
            w.update(phase="joint", w=k, s=s, sub_i=sub_i, sub_n=sub_n, step_done=False,
                     done=min(n * S, int(round(done_f))), total=n * S,
                     unit_ms=(ms if ms > 0 else w.get("unit_ms", 0)),
                     frac=min(1.0, done_f / max(1, n * S)), resumed=False)
            continue
        m = re.search(r"window_step\b(.*)", line)
        if not m:
            continue
        t = m.group(1)
        g = lambda k: re.search(k, t)
        st = g(r"\bstep=(\d+)/(\d+)")
        if not st:
            continue
        s, S = int(st.group(1)), int(st.group(2))
        wn = g(r"\bwindow=(\d+)/(\d+)")
        nw = g(r"\bwindows=(\d+)")
        n = int(wn.group(2)) if wn else int(nw.group(1)) if nw else (w or {}).get("n", 1)
        ms = g(r"\bms=([\d.]+)")
        ms = float(ms.group(1)) if ms else 0.0
        if not w:
            w = {"n": n, "steps": S, "seq": S if wn else 0, "blend": ""}
        w["n"], w["steps"] = n, S
        joint = "phase=joint" in t or not wn
        seq = w.get("seq") or 0
        if joint:
            done = seq * n + max(0, s - seq) * n
            w.update(phase="joint", w=n, s=s, step_done=True, done=done, total=n * S,
                     unit_ms=(ms / max(1, n) if ms > 0 else w.get("unit_ms", 0)), resumed=False)
        else:
            k = int(wn.group(1))
            if not seq or seq < s:
                seq = w["seq"] = S if not seq else max(seq, s)
            done = (k - 1) * seq + s
            w.update(phase="seq", w=k, s=s, step_done=(s >= seq), done=done, total=n * S,
                     unit_ms=(ms if ms > 0 else w.get("unit_ms", 0)), resumed=False)
        w["frac"] = min(1.0, done / max(1, n * S))
    return w


def trim_video(src, start, end, jid, need=None):
    """截出交给 tela 的参考片段：统一成 24 帧/秒（和成片一致）。
    need 是要生成的秒数，片段不够长时用最后一帧补足。临时文件放 cache/，不进素材库。"""
    out = CACHE / f"trim_{time.strftime('%Y%m%d_%H%M%S')}_{jid[:6]}.mp4"
    dur = max(0.2, float(end) - float(start))
    cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{float(start):.3f}", "-t", f"{dur:.3f}", "-i", str(src)]
    if need:
        # 末尾先补够，再按需要的长度截断：素材实际比标称短一点也不会缺帧
        total = float(need) + 0.05
        cmd += ["-vf", f"fps=24,tpad=stop_mode=clone:stop_duration={total:.3f}", "-af", "apad", "-t", f"{total:.3f}"]
    else:
        cmd += ["-vf", "fps=24"]
    cmd += ["-c:v", "libx264", "-crf", "14", "-preset", "fast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", str(out)]
    r = run(cmd, timeout=900)
    if not out.exists():
        raise RuntimeError("截取视频失败：" + r.stderr.decode("utf-8", "replace")[-200:])
    return str(out)


# ---------------------------------------------------------------- 原片脸部模糊 & 人脸白模深度模型

def depth_info():
    """人脸白模的深度模型：找到的文件、要用的那个、缺什么。"""
    import face_white
    use, err = face_white.pick_model(SETTINGS.get("depth_model"), models_dir())
    graph_ok = face_white.GRAPH.is_file() and face_white.GRAPH_INFO.is_file()
    if not graph_ok:
        err = f"缺少深度网络结构文件：{face_white.GRAPH.name}（请从上游 v2.1 压缩包复制 assets/depth/）"
    return {"files": face_white.find_models(models_dir()), "use": use or "", "error": err, "chosen": SETTINGS.get("depth_model") or "",
            "graph_ok": graph_ok, "link": face_white.DOWNLOAD, "hint": face_white.FILE_HINT}


def blur_ref(video, setting, jid):
    """把截好的参考片段里的脸模糊掉。返回 (交给 tela 的文件, 统计)。没找到脸就原样返回。"""
    import face_blur
    out = CACHE / f"blur_{time.strftime('%Y%m%d_%H%M%S')}_{jid[:6]}.mp4"
    t0 = time.time()
    res, st = face_blur.blur_video(video, out, setting, probe(video), log)
    if not st.get("found"):
        log("脸部模糊：这一段没有找到脸，参考视频不做模糊")
    else:
        gaps = st.get("gaps") or []
        log(f"脸部模糊：{st['text']}，{st['found']}/{st['frames']} 帧有脸，用时 {time.time() - t0:.0f} 秒"
            + ("，没找到脸的时间段：" + "、".join(f"{a:.1f}–{b:.1f}s" for a, b in gaps[:6]) + ("…" if len(gaps) > 6 else "") if gaps else ""))
    return res, st


# ---------------------------------------------------------------- 分镜 md：原片直出、合并

CHAINS = {}          # 一次分镜 md 的各块成片：{chain_id: {块序号: 成片路径}}
RELAYS = {}          # 一次长片接力的各段成片：{relay_id: {段序号: {"out", "width", "height", "overlap"}}}
PREPROCESS_LOCK = threading.Lock()
PREPROCESS_JOB = {}
PREPROCESS_DL = {}
CUTSPLIT_LOCK = threading.Lock()
CUTSPLIT_JOB = {}
RESUME_LOCK = threading.Lock()


def _load_resumes_unlocked():
    try:
        if RESUME_FILE.is_file():
            data = load_portable_json(RESUME_FILE, [])
            if isinstance(data, list):
                return [x for x in data if isinstance(x, dict) and x.get("id")]
    except Exception:
        pass
    return []


def _save_resumes_unlocked(items):
    RESUME_FILE.parent.mkdir(parents=True, exist_ok=True)
    save_portable_json(RESUME_FILE, items)


def upsert_resume(rec):
    with RESUME_LOCK:
        items = [x for x in _load_resumes_unlocked() if x.get("id") != rec.get("id")]
        items.insert(0, rec)
        _save_resumes_unlocked(items[:20])


def remove_resume(rid, unlink_file=True):
    if not rid:
        return False
    removed = None
    with RESUME_LOCK:
        items = _load_resumes_unlocked()
        kept = []
        for x in items:
            if x.get("id") == rid:
                removed = x
            else:
                kept.append(x)
        if removed is not None:
            _save_resumes_unlocked(kept)
    if unlink_file and removed and removed.get("ckpt_path"):
        try:
            Path(removed["ckpt_path"]).unlink(missing_ok=True)
        except OSError:
            pass
    return removed is not None


def _note_window_ckpt(rid, phase, done_n, total_n):
    if not rid:
        return
    with RESUME_LOCK:
        items = _load_resumes_unlocked()
        changed = False
        for x in items:
            if x.get("id") == rid:
                x["phase"] = phase
                if phase == "seq":
                    x["done_win"] = done_n
                    x["total_win"] = total_n
                else:
                    x["done_step"] = done_n
                    x["total_step"] = total_n
                x["updated_at"] = time.time()
                changed = True
                break
        if changed:
            _save_resumes_unlocked(items)


def _handle_window_ckpt_log(line):
    cur = CURRENT.get("job")
    if not cur or not cur.get("resume_id"):
        return
    m = re.search(r"window_ckpt\s+phase=seq\s+saved_window=(\d+)/(\d+)", line)
    if m:
        _note_window_ckpt(cur["resume_id"], "seq", int(m.group(1)), int(m.group(2)))
        return
    m = re.search(r"window_ckpt\s+phase=joint\s+saved_step=(\d+)/(\d+)", line)
    if m:
        _note_window_ckpt(cur["resume_id"], "joint", int(m.group(1)), int(m.group(2)))


def list_resumes():
    active_rids = set()
    cur = CURRENT.get("job")
    if cur and cur.get("resume_id"):
        active_rids.add(cur["resume_id"])
    with QUEUE_LOCK:
        for j in QUEUE:
            if j.get("resume_id"):
                active_rids.add(j["resume_id"])
    with RESUME_LOCK:
        items = _load_resumes_unlocked()
        kept = []
        valid = []
        changed = False
        for x in items:
            ck = Path(x.get("ckpt_path") or "")
            if x.get("id") in active_rids or ck.is_file():
                kept.append(x)
                if x.get("id") not in active_rids and ck.is_file():
                    valid.append(x)
            else:
                changed = True
        if changed:
            _save_resumes_unlocked(kept)
    return valid


def merge_videos(files, out, keeps=None):
    """把几段成片按顺序接成一个视频：尺寸统一成第一段的，24 帧/秒。每段都有声音才带声音。"""
    keeps = keeps or [None] * len(files)
    metas = [probe(f) for f in files]
    w, h = int(metas[0].get("width") or 0), int(metas[0].get("height") or 0)
    if not w or not h:
        raise RuntimeError("读不到第一段的尺寸")
    w, h = w - w % 2, h - h % 2
    audio = all(m.get("audio") for m in metas)
    cmd = ["ffmpeg", "-y", "-v", "error"]
    for f in files:
        cmd += ["-i", str(f)]
    fc = ""
    for i in range(len(files)):
        k = keeps[i]
        vt = f"trim=duration={k:.3f},setpts=PTS-STARTPTS," if k else ""
        at = f"atrim=duration={k:.3f},asetpts=PTS-STARTPTS," if k else ""
        fc += f"[{i}:v]{vt}fps=24,scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1[v{i}];"
        if audio:
            fc += f"[{i}:a]{at}aresample=48000,aformat=channel_layouts=stereo[a{i}];"
    fc += "".join(f"[v{i}]" + (f"[a{i}]" if audio else "") for i in range(len(files)))
    fc += f"concat=n={len(files)}:v=1:a={1 if audio else 0}[v]" + ("[a]" if audio else "")
    cmd += ["-filter_complex", fc, "-map", "[v]"] + (["-map", "[a]", "-c:a", "aac", "-b:a", "192k"] if audio else [])
    cmd += ["-c:v", "libx264", "-crf", str(out_crf()), "-preset", "medium", "-pix_fmt", "yuv420p", str(out)]
    r = run(cmd, timeout=3600)
    if not Path(out).exists():
        raise RuntimeError(r.stderr.decode("utf-8", "replace")[-200:])
    return str(out)


def run_copy(job):
    """分镜 md 的「原片直出」块：不生成，直接把参考视频的这一段放进成片。"""
    trim = job.get("trim") or {}
    if not trim.get("path"):
        raise RuntimeError("原片直出需要参考视频")
    job["stage"] = "截取视频"
    log(f"原片直出 {float(trim['start']):.1f}–{float(trim['end']):.1f}s")
    new = trim_video(trim["path"], trim["start"], trim["end"], job["id"])
    out = OUTPUTS / f"{time.strftime('%Y%m%d_%H%M%S')}_{job['tab']}_{job['id'][:6]}.mp4"
    shutil.move(new, out)
    job["out"] = str(out)
    job["out_meta"] = probe(out)
    job["poster"] = make_poster(out, "video")


def chain_done(job):
    """分镜 md / 按镜头分段的一块跑完：记下成片；最后一块跑完后按顺序合并，合并结果单独记一条历史。"""
    ch = job.get("chain") or {}
    cid = ch.get("id")
    if not cid:
        return
    outs = CHAINS.setdefault(cid, {})
    what = "按镜头分段" if ch.get("shots") else "分镜 md"
    if job.get("status") == "done" and job.get("out") and Path(job["out"]).is_file():
        try:
            keep = float(ch.get("keep") or 0) or None
        except (TypeError, ValueError):
            keep = None
        outs[int(ch.get("index") or 0)] = (job["out"], keep)
    if not ch.get("last"):
        return
    CHAINS.pop(cid, None)
    total = int(ch.get("total") or 0)
    if not ch.get("merge") or job.get("cancel") or len(outs) < 2:
        return
    files, keeps = [outs[i][0] for i in sorted(outs)], [outs[i][1] for i in sorted(outs)]
    if len(files) < total:
        log(f"{what}：{total} 段里有 {total - len(files)} 段没有成片，合并结果里会缺这些段")
    t0 = time.time()
    out = OUTPUTS / f"{time.strftime('%Y%m%d_%H%M%S')}_{job['tab']}_{cid[:6]}_merged.mp4"
    try:
        log(f"{what}：合并 {len(files)} 段…")
        merge_videos(files, out, keeps)
    except Exception as e:
        log(f"{what}：合并失败：{e}")
        return
    meta = probe(out)
    rec = {"id": uuid.uuid4().hex, "tab": job["tab"], "status": "done", "error": None, "form": job.get("form"), "profile": job.get("profile"),
           "request": {"prompt": f"{what}合并 · {len(files)} 段", "frames": round(float(meta.get("duration") or 0) * 24), "size": (job.get("request") or {}).get("size")},
           "trim": None, "cut": None, "expand": False, "prompt_sent": None, "request_sent": None,
           "out": str(out), "out_meta": meta, "poster": make_poster(out, "video"), "result": None, "merged": True,
           "created_at": t0, "started_at": t0, "render_started": t0, "finished_at": time.time(), "star": False}
    with HIST_LOCK:
        HISTORY.insert(0, rec)
    save_history()
    log(f"{what}：已合并成 {out.name}")


def _extract_last_frame_png(prev_out, jid):
    """提取上一段成片的最后一帧 PNG，用于『尾帧(1帧)』接力。"""
    out = CACHE / f"relay_last_{jid[:8]}.png"
    out.unlink(missing_ok=True)
    r = run(["ffmpeg", "-y", "-v", "error", "-sseof", "-1", "-i", str(prev_out),
             "-vf", "reverse,trim=end_frame=1", "-frames:v", "1", str(out)], timeout=60)
    if not out.exists() or out.stat().st_size == 0:
        r = run(["ffmpeg", "-y", "-v", "error", "-i", str(prev_out),
                 "-vf", "reverse,trim=end_frame=1", "-frames:v", "1", str(out)], timeout=120)
    if not out.exists() or out.stat().st_size == 0:
        raise RuntimeError(f"长片接力提取尾帧失败：{r.stderr.decode('utf-8', 'replace')[-200:]}")
    return out


def _build_relay_canvas_and_mask(prev_out, w, h, overlap, full_frames, jid):
    """取上一段最后 overlap 帧作为底片前缀并生成遮罩（0..overlap-1 黑=保留，后续白=重画）。"""
    w = max(64, int(w) - int(w) % 2)
    h = max(64, int(h) - int(h) % 2)
    canvas = CACHE / f"relay_canvas_{jid[:8]}.mp4"
    mask = CACHE / f"relay_mask_{jid[:8]}.mp4"
    canvas.unlink(missing_ok=True)
    mask.unlink(missing_ok=True)
    pad_dur = max(1.0, (full_frames + 12) / 24.0)
    fc_canvas = (
        f"[0:v]fps=24,scale={w}:{h}:force_original_aspect_ratio=decrease,"
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
        f"reverse,trim=start_frame=0:end_frame={overlap},reverse,setpts=PTS-STARTPTS,"
        f"tpad=stop_mode=clone:stop_duration={pad_dur:.3f},"
        f"trim=end_frame={full_frames},setpts=PTS-STARTPTS[v]"
    )
    r1 = run(["ffmpeg", "-y", "-v", "error", "-i", str(prev_out), "-filter_complex", fc_canvas,
              "-map", "[v]", "-r", "24", "-c:v", "libx264", "-crf", "8", "-preset", "veryfast",
              "-pix_fmt", "yuv420p", str(canvas)], timeout=300)
    if not canvas.exists() or canvas.stat().st_size == 0:
        raise RuntimeError(f"长片接力生成底片失败：{r1.stderr.decode('utf-8', 'replace')[-200:]}")
    b_dur = (overlap + 4) / 24.0
    w_frames = max(1, full_frames - overlap)
    w_dur = (w_frames + 4) / 24.0
    fc_mask = (
        f"color=c=black:s={w}x{h}:r=24:d={b_dur:.3f},trim=end_frame={overlap},setpts=PTS-STARTPTS[b];"
        f"color=c=white:s={w}x{h}:r=24:d={w_dur:.3f},trim=end_frame={w_frames},setpts=PTS-STARTPTS[w];"
        f"[b][w]concat=n=2:v=1:a=0,trim=end_frame={full_frames},setpts=PTS-STARTPTS[m]"
    )
    r2 = run(["ffmpeg", "-y", "-v", "error", "-filter_complex", fc_mask,
              "-map", "[m]", "-r", "24", "-c:v", "libx264", "-crf", "8", "-preset", "veryfast",
              "-pix_fmt", "yuv420p", str(mask)], timeout=300)
    if not mask.exists() or mask.stat().st_size == 0:
        canvas.unlink(missing_ok=True)
        raise RuntimeError(f"长片接力生成遮罩失败：{r2.stderr.decode('utf-8', 'replace')[-200:]}")
    return canvas, mask


def _prepare_relay_segment(job, req):
    """长片接力单段预处理：第一段保留常规输入；后续段按重叠帧数接上一段成片。"""
    rl = job.get("relay")
    if not isinstance(rl, dict) or not rl.get("id"):
        return
    cid = str(rl["id"])
    idx = int(rl.get("index") or 0)
    overlap = int(rl.get("overlap") or 0)
    if idx == 0:
        overlap = 0
    elif overlap not in (0, 1, 5, 22, 39):
        overlap = 1
    rl["overlap"] = overlap
    if not rl.get("last"):
        req.pop("last_frame", None)
    if idx == 0 or overlap == 0:
        return
    prev = (RELAYS.get(cid) or {}).get(idx - 1)
    if not prev or not prev.get("out") or not Path(prev["out"]).is_file():
        raise RuntimeError(f"长片接力：第 {idx} 段未完成或已取消，无法接力第 {idx + 1} 段")
    if overlap in (5, 22, 39) and not tela_caps()["new"]:
        raise RuntimeError("当前 tela 版本不支持重叠帧遮罩（canvas/mask），请改用「尾帧(1帧)」接力或更新 tela")
    pw, ph = int(prev.get("width") or 0), int(prev.get("height") or 0)
    if pw and ph:
        req["size"] = f"{pw}x{ph}"
    else:
        m = probe(prev["out"])
        pw, ph = int(m.get("width") or 832), int(m.get("height") or 480)
        req["size"] = f"{pw}x{ph}"
    temps = job.setdefault("_relay_temps", [])
    total = rl.get("total") or "?"
    if overlap == 1:
        job["stage"] = "提取尾帧"
        last_png = _extract_last_frame_png(prev["out"], job["id"])
        temps.append(last_png)
        req["first_frame"] = str(last_png)
        if req.get("options"):
            req["options"] = [o for o in req["options"] if not str(o).startswith("pins=")]
        log(f"长片接力 第 {idx + 1}/{total} 段：提取上一段尾帧作为首帧")
        return
    req.pop("first_frame", None)
    full_frames = int(req.get("frames") or 73)
    if full_frames <= overlap:
        k = (overlap - 5) // 17 + 1
        full_frames = 5 + 17 * k
        req["frames"] = full_frames
    job["stage"] = "准备接力遮罩"
    canvas_mp4, mask_mp4 = _build_relay_canvas_and_mask(prev["out"], pw, ph, overlap, full_frames, job["id"])
    temps.extend([canvas_mp4, mask_mp4])
    opts = [o for o in (req.get("options") or []) if not re.match(r"(canvas|mask|denoise|facefix)=", str(o))]
    opts += [f"canvas={ascii_path(canvas_mp4)}", f"mask={ascii_path(mask_mp4)}"]
    req["options"] = opts
    log(f"长片接力 第 {idx + 1}/{total} 段：保留上一段最后 {overlap} 帧，续生 {full_frames - overlap} 新帧")


def _merge_relay_videos(entries, out):
    """按长片接力顺序拼接各段，自动裁掉第 2 段起与前段重叠的前缀帧。"""
    metas = [probe(e["out"]) for e in entries]
    w, h = int(metas[0].get("width") or 0), int(metas[0].get("height") or 0)
    if not w or not h:
        raise RuntimeError("读不到第一段的尺寸")
    w, h = w - w % 2, h - h % 2
    audio = all(m.get("audio") for m in metas)
    cmd = ["ffmpeg", "-y", "-v", "error"]
    for e in entries:
        cmd += ["-i", str(e["out"])]
    fc = ""
    for i, e in enumerate(entries):
        skip = int(e.get("overlap") or 0) if i > 0 else 0
        v_trim = f",trim=start_frame={skip},setpts=PTS-STARTPTS" if skip > 0 else ",setpts=PTS-STARTPTS"
        fc += f"[{i}:v]fps=24,scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1{v_trim}[v{i}];"
        if audio:
            a_trim = f"atrim=start={skip / 24.0:.6f},asetpts=PTS-STARTPTS," if skip > 0 else ""
            fc += f"[{i}:a]{a_trim}aresample=48000,aformat=channel_layouts=stereo[a{i}];"
    fc += "".join(f"[v{i}]" + (f"[a{i}]" if audio else "") for i in range(len(entries)))
    fc += f"concat=n={len(entries)}:v=1:a={1 if audio else 0}[v]" + ("[a]" if audio else "")
    cmd += ["-filter_complex", fc, "-map", "[v]"] + (["-map", "[a]", "-c:a", "aac", "-b:a", "192k"] if audio else [])
    cmd += ["-c:v", "libx264", "-crf", str(out_crf()), "-preset", "medium", "-pix_fmt", "yuv420p", str(out)]
    r = run(cmd, timeout=3600)
    if not Path(out).exists():
        raise RuntimeError(r.stderr.decode("utf-8", "replace")[-200:])
    return str(out)


def _build_sandwich_canvas_and_mask(src_mp4, w, h, clip_start, lead_f, bad_f, tail_f, total_f, jid, mid_src_mp4=None, mid_start=None):
    """坏段局部夹心重绘：截取 [clip_start, clip_start + total_f/24] 作为底片，生成黑(前缓冲)-白(坏段)-黑(后缓冲)时间轴遮罩；可选用原片替换中间坏段底片。"""
    w = max(64, int(w) - int(w) % 2)
    h = max(64, int(h) - int(h) % 2)
    canvas = CACHE / f"repair_canvas_{jid[:8]}.mp4"
    mask = CACHE / f"repair_mask_{jid[:8]}.mp4"
    canvas.unlink(missing_ok=True)
    mask.unlink(missing_ok=True)
    rem_bad = max(1, min(bad_f, total_f - lead_f))
    rem_tail = max(0, total_f - lead_f - rem_bad)
    use_mid = bool(mid_src_mp4 and Path(str(mid_src_mp4)).is_file() and mid_start is not None)
    if use_mid:
        c_inputs, c_parts, c_labels = [], [], []
        idx = 0
        if lead_f > 0:
            ld = max(0.5, (lead_f + 12) / 24.0)
            c_inputs += ["-ss", f"{float(clip_start):.3f}", "-t", f"{ld:.3f}", "-i", str(src_mp4)]
            c_parts.append(f"[{idx}:v]fps=24,scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,tpad=stop_mode=clone:stop_duration={ld:.3f},trim=end_frame={lead_f},setpts=PTS-STARTPTS[c0]")
            c_labels.append("[c0]")
            idx += 1
        md = max(0.5, (rem_bad + 12) / 24.0)
        c_inputs += ["-ss", f"{max(0.0, float(mid_start)):.3f}", "-t", f"{md:.3f}", "-i", str(mid_src_mp4)]
        c_parts.append(f"[{idx}:v]fps=24,scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,tpad=stop_mode=clone:stop_duration={md:.3f},trim=end_frame={rem_bad},setpts=PTS-STARTPTS[c1]")
        c_labels.append("[c1]")
        idx += 1
        if rem_tail > 0:
            td = max(0.5, (rem_tail + 12) / 24.0)
            tail_ss = float(clip_start) + (lead_f + rem_bad) / 24.0
            c_inputs += ["-ss", f"{tail_ss:.3f}", "-t", f"{td:.3f}", "-i", str(src_mp4)]
            c_parts.append(f"[{idx}:v]fps=24,scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,tpad=stop_mode=clone:stop_duration={td:.3f},trim=end_frame={rem_tail},setpts=PTS-STARTPTS[c2]")
            c_labels.append("[c2]")
        if len(c_labels) == 1:
            fc_canvas = c_parts[0].replace("[c1]", "[v]")
        else:
            fc_canvas = ";".join(c_parts) + f";{''.join(c_labels)}concat=n={len(c_labels)}:v=1:a=0,trim=end_frame={total_f},setpts=PTS-STARTPTS[v]"
        r1 = run(["ffmpeg", "-y", "-v", "error", *c_inputs, "-filter_complex", fc_canvas, "-map", "[v]", "-r", "24",
                  "-c:v", "libx264", "-crf", "8", "-preset", "veryfast", "-pix_fmt", "yuv420p", str(canvas)], timeout=600)
    else:
        pad_dur = max(1.0, (total_f + 24) / 24.0)
        fc_canvas = (
            f"[0:v]fps=24,scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
            f"tpad=stop_mode=clone:stop_duration={pad_dur:.3f},"
            f"trim=end_frame={total_f},setpts=PTS-STARTPTS[v]"
        )
        r1 = run(["ffmpeg", "-y", "-v", "error", "-ss", f"{float(clip_start):.3f}", "-t", f"{pad_dur:.3f}", "-i", str(src_mp4),
                  "-filter_complex", fc_canvas, "-map", "[v]", "-r", "24",
                  "-c:v", "libx264", "-crf", "8", "-preset", "veryfast", "-pix_fmt", "yuv420p", str(canvas)], timeout=600)
    if not canvas.exists() or canvas.stat().st_size == 0:
        raise RuntimeError(f"局部修补生成底片失败：{r1.stderr.decode('utf-8', 'replace')[-200:]}")
    parts, labels = [], []
    if lead_f > 0:
        parts.append(f"color=c=black:s={w}x{h}:r=24:d={(lead_f + 4) / 24.0:.3f},trim=end_frame={lead_f},setpts=PTS-STARTPTS[m0]")
        labels.append("[m0]")
    parts.append(f"color=c=white:s={w}x{h}:r=24:d={(rem_bad + 4) / 24.0:.3f},trim=end_frame={rem_bad},setpts=PTS-STARTPTS[m1]")
    labels.append("[m1]")
    if rem_tail > 0:
        parts.append(f"color=c=black:s={w}x{h}:r=24:d={(rem_tail + 4) / 24.0:.3f},trim=end_frame={rem_tail},setpts=PTS-STARTPTS[m2]")
        labels.append("[m2]")
    if len(labels) == 1:
        fc_mask = parts[0].replace("[m1]", "[m]")
    else:
        fc_mask = ";".join(parts) + f";{''.join(labels)}concat=n={len(labels)}:v=1:a=0,trim=end_frame={total_f},setpts=PTS-STARTPTS[m]"
    r2 = run(["ffmpeg", "-y", "-v", "error", "-filter_complex", fc_mask, "-map", "[m]", "-r", "24",
              "-c:v", "libx264", "-crf", "8", "-preset", "veryfast", "-pix_fmt", "yuv420p", str(mask)], timeout=300)
    if not mask.exists() or mask.stat().st_size == 0:
        canvas.unlink(missing_ok=True)
        raise RuntimeError(f"局部修补生成遮罩失败：{r2.stderr.decode('utf-8', 'replace')[-200:]}")
    return canvas, mask


def _splice_repair_video(orig_mp4, patch_mp4, clip_start, clip_end, orig_dur, out_mp4):
    """把重绘好的局部片段 [clip_start, clip_end] 拼回原长视频，前后好画面与原音轨完整保留。"""
    m0 = probe(orig_mp4)
    w = max(64, int(m0.get("width") or 0) - int(m0.get("width") or 0) % 2)
    h = max(64, int(m0.get("height") or 0) - int(m0.get("height") or 0) % 2)
    has_audio = bool(m0.get("audio"))
    patch_dur = max(0.1, float(clip_end) - float(clip_start))
    segs, labels = [], []
    if clip_start > 0.04:
        segs.append(f"[0:v]fps=24,scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,trim=start=0:end={clip_start:.4f},setpts=PTS-STARTPTS[vp0]")
        labels.append("[vp0]")
    segs.append(f"[1:v]fps=24,scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,trim=start=0:end={patch_dur:.4f},setpts=PTS-STARTPTS[vp1]")
    labels.append("[vp1]")
    if orig_dur - clip_end > 0.04:
        segs.append(f"[0:v]fps=24,scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,trim=start={clip_end:.4f},setpts=PTS-STARTPTS[vp2]")
        labels.append("[vp2]")
    if len(labels) == 1:
        fc = segs[0].replace("[vp1]", "[vout]")
    else:
        fc = ";".join(segs) + f";{''.join(labels)}concat=n={len(labels)}:v=1:a=0[vout]"
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(orig_mp4), "-i", str(patch_mp4),
           "-filter_complex", fc, "-map", "[vout]"]
    if has_audio:
        cmd += ["-map", "0:a:0?", "-c:a", "copy"]
    cmd += ["-c:v", "libx264", "-crf", str(out_crf()), "-preset", "medium", "-pix_fmt", "yuv420p", "-shortest", str(out_mp4)]
    r = run(cmd, timeout=3600)
    if not Path(out_mp4).exists() or Path(out_mp4).stat().st_size == 0:
        raise RuntimeError("拼回原长视频失败：" + r.stderr.decode("utf-8", "replace")[-240:])
    return str(out_mp4)


def _concat_stitch_videos(vid_a, vid_b, out_mp4):
    """把前后两段视频统一成前段分辨率和 24fps 并顺序拼合，保留音轨（单侧无声时补静音），供接缝重绘使用。"""
    ma = probe(vid_a)
    mb = probe(vid_b)
    dur_a = float(ma.get("duration") or 0)
    dur_b = float(mb.get("duration") or 0)
    w = max(64, int(ma.get("width") or 0) - int(ma.get("width") or 0) % 2)
    h = max(64, int(ma.get("height") or 0) - int(ma.get("height") or 0) % 2)
    if dur_a < 0.5 or dur_b < 0.5 or not w or not h:
        raise RuntimeError("读不到两段待拼接视频的时长或尺寸")
    ha, hb = bool(ma.get("audio")), bool(mb.get("audio"))
    va = f"[0:v]fps=24,scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,setpts=PTS-STARTPTS[va]"
    vb = f"[1:v]fps=24,scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,setpts=PTS-STARTPTS[vb]"
    if ha or hb:
        aa = "[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS[aa]" if ha else f"anullsrc=r=48000:cl=stereo,atrim=duration={dur_a:.4f},asetpts=PTS-STARTPTS[aa]"
        ab = "[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS[ab]" if hb else f"anullsrc=r=48000:cl=stereo,atrim=duration={dur_b:.4f},asetpts=PTS-STARTPTS[ab]"
        fc = f"{va};{vb};{aa};{ab};[va][aa][vb][ab]concat=n=2:v=1:a=1[vout][aout]"
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(vid_a), "-i", str(vid_b),
               "-filter_complex", fc, "-map", "[vout]", "-map", "[aout]",
               "-r", "24", "-c:v", "libx264", "-crf", "8", "-preset", "veryfast", "-pix_fmt", "yuv420p",
               "-c:a", "aac", "-b:a", "192k", str(out_mp4)]
    else:
        fc = f"{va};{vb};[va][vb]concat=n=2:v=1:a=0[vout]"
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(vid_a), "-i", str(vid_b),
               "-filter_complex", fc, "-map", "[vout]",
               "-r", "24", "-c:v", "libx264", "-crf", "8", "-preset", "veryfast", "-pix_fmt", "yuv420p", str(out_mp4)]
    r = run(cmd, timeout=1800)
    if not Path(out_mp4).exists() or Path(out_mp4).stat().st_size == 0:
        raise RuntimeError("合并两段原视频失败：" + r.stderr.decode("utf-8", "replace")[-240:])
    mc = probe(out_mp4)
    dur_total = float(mc.get("duration") or (dur_a + dur_b))
    return str(out_mp4), dur_a, dur_b, dur_total, w, h


def _build_repair_segments(orig_dur, raw_segs, pad):
    """解析、排序、合并重叠坏段，并为每段计算夹心缓冲与对齐帧数（17k+5）。"""
    parsed = []
    for item in (raw_segs or []):
        if not isinstance(item, dict):
            continue
        try:
            s = float(item.get("start") if item.get("start") is not None else item.get("s", 0))
            e = float(item.get("end") if item.get("end") is not None else item.get("e", orig_dur))
        except (TypeError, ValueError):
            raise RuntimeError("修补时间段参数格式不正确")
        s = max(0.0, min(orig_dur - 0.2, s))
        e = max(s, min(orig_dur, e))
        if e - s < 0.2:
            raise RuntimeError("坏段时长太短，请至少选择 0.2 秒以上")
        parsed.append((s, e))
    if not parsed:
        raise RuntimeError("请至少选择一段需要修补的时间范围")
    parsed.sort(key=lambda x: x[0])
    merged = []
    for s, e in parsed:
        if merged and s <= merged[-1][1] + 0.05:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    segs = []
    for start, end in merged:
        clip_start = max(0.0, start - pad)
        clip_end = min(orig_dur, end + pad)
        lead_f = int(round((start - clip_start) * 24))
        bad_f = max(4, int(round((end - start) * 24)))
        tail_f = int(round((clip_end - end) * 24))
        raw_f = lead_f + bad_f + tail_f
        total_f = 5 + max(1, math.ceil((max(22, raw_f) - 5) / 17)) * 17
        clip_end = min(orig_dur, clip_start + total_f / 24.0)
        tail_f = max(0, total_f - lead_f - bad_f)
        segs.append({
            "start": round(start, 3),
            "end": round(end, 3),
            "clip_start": round(clip_start, 3),
            "clip_end": round(clip_end, 3),
            "lead_f": lead_f,
            "bad_f": bad_f,
            "tail_f": tail_f,
            "total_f": total_f,
        })
    return segs


def make_repair_job(src, body):
    """坏段局部夹心重绘任务（支持单段或多段）：逐段前后缓冲锁死原片并依次拼回，最终导出 1 份完整成片。"""
    if not tela_caps()["new"]:
        raise RuntimeError("当前 tela 内核不支持局部夹心重绘（需要支持 canvas/mask 的新版引擎）")
    out_path = str(src.get("out") or "")
    if src.get("status") != "done" or not out_path or not Path(out_path).is_file() or kind_of(out_path) != "video":
        raise RuntimeError("只能对已完成的视频成片做局部修补")
    meta = probe(out_path)
    orig_dur = float(meta.get("duration") or 0)
    w, h = int(meta.get("width") or 0), int(meta.get("height") or 0)
    if orig_dur < 0.5 or not w or not h:
        raise RuntimeError("读不到原成片的时长或尺寸")
    try:
        pad = max(0.3, min(4.0, float(body.get("pad") if body.get("pad") is not None else 1.5)))
        denoise = max(0.2, min(1.0, float(body.get("denoise") if body.get("denoise") is not None else 1.0)))
    except (TypeError, ValueError):
        raise RuntimeError("修补参数格式不正确")
    raw_segs = body.get("segments")
    if not isinstance(raw_segs, list) or not raw_segs:
        raw_segs = [{"start": body.get("start") or 0, "end": body.get("end") or orig_dur}]
    segs = _build_repair_segments(orig_dur, raw_segs, pad)
    first = segs[0]

    req0 = src.get("request") or {}
    fallback_prompt = str(src.get("prompt_sent") or req0.get("prompt") or "").strip()
    prompt = str(body.get("prompt") if body.get("prompt") is not None else fallback_prompt).strip()
    try:
        seed = int(body.get("seed")) if str(body.get("seed") or "").strip() not in ("", "-1") else -1
    except (TypeError, ValueError):
        seed = -1
    req = {
        "prompt": prompt or fallback_prompt,
        "frames": first["total_f"],
        "size": f"{w - w % 2}x{h - h % 2}",
        "seed": seed,
        "audio": "none",
    }
    for k in ("sampler", "cfg", "steps", "prompt_neg"):
        if req0.get(k) not in (None, ""):
            req[k] = req0[k]
    opts = [o for o in (req0.get("options") or []) if re.match(r"(knots|shift)=", str(o))]
    if opts:
        req["options"] = opts

    pics = []
    for r in req0.get("refs") or []:
        b = ref_base(r)
        if kind_of(b) == "image" and Path(b).is_file() and b not in pics:
            pics.append(r)
    ref_vid = str(body.get("ref_video") or "").strip()
    orig_trim = src.get("trim") if isinstance(src.get("trim"), dict) else None
    ref_offset = 0.0
    if ref_vid:
        if not Path(ref_vid).is_file():
            raise RuntimeError("指定的动作参考视频不存在")
    elif orig_trim and orig_trim.get("path") and Path(orig_trim["path"]).is_file():
        ref_vid = str(orig_trim["path"])
        ref_offset = float(orig_trim.get("start") or 0.0)
    else:
        for r in req0.get("refs") or []:
            b = ref_base(r)
            if kind_of(b) == "video" and Path(b).is_file():
                ref_vid = b
                break
    if pics:
        req["refs"] = list(pics)

    return {
        "id": uuid.uuid4().hex,
        "tab": src.get("tab") or "ref",
        "status": "queued",
        "request": req,
        "trim": None,
        "cut": None,
        "expand": False,
        "profile": src.get("profile") or {},
        "form": src.get("form"),
        "refmods": src.get("refmods") or [],
        "created_at": time.time(),
        "thumb": src.get("poster"),
        "repair": {
            "src_id": src.get("id"),
            "src_out": out_path,
            "orig_dur": orig_dur,
            "start": first["start"],
            "end": first["end"],
            "clip_start": first["clip_start"],
            "clip_end": first["clip_end"],
            "lead_f": first["lead_f"],
            "bad_f": first["bad_f"],
            "tail_f": first["tail_f"],
            "total_f": sum(x["total_f"] for x in segs),
            "segments": segs,
            "count": len(segs),
            "pad": pad,
            "width": w - w % 2,
            "height": h - h % 2,
            "denoise": denoise,
            "ref_video": ref_vid if (ref_vid and Path(ref_vid).is_file()) else "",
            "ref_offset": ref_offset,
            "use_ref_canvas": bool(body.get("use_ref_canvas")),
        },
    }


def relay_done(job):
    """长片接力单段结束：记录成片供下一段接力；最后一段完成且勾选合并时裁剪重叠帧拼接。"""
    for p in job.pop("_relay_temps", []) or []:
        try:
            Path(p).unlink(missing_ok=True)
        except Exception:
            pass
    rl = job.get("relay") or {}
    cid = rl.get("id")
    if not cid:
        return
    outs = RELAYS.setdefault(cid, {})
    if job.get("status") == "done" and job.get("out") and Path(job["out"]).is_file():
        m = job.get("out_meta") or probe(job["out"])
        outs[int(rl.get("index") or 0)] = {
            "out": job["out"],
            "width": int(m.get("width") or 0),
            "height": int(m.get("height") or 0),
            "overlap": int(rl.get("overlap") or 0),
        }
    if not rl.get("last"):
        return
    RELAYS.pop(cid, None)
    total = int(rl.get("total") or 0)
    if not rl.get("merge") or job.get("cancel") or len(outs) < 2:
        return
    entries = [outs[i] for i in sorted(outs)]
    if len(entries) < total:
        log(f"长片接力：{total} 段里有 {total - len(entries)} 段没有成片，合并结果会跳过这些段")
    t0 = time.time()
    out = OUTPUTS / f"{time.strftime('%Y%m%d_%H%M%S')}_{job['tab']}_{cid[:6]}_relay.mp4"
    try:
        log(f"长片接力：去重叠拼接 {len(entries)} 段…")
        _merge_relay_videos(entries, out)
    except Exception as e:
        log(f"长片接力：合并失败：{e}")
        return
    meta = probe(out)
    rec = {"id": uuid.uuid4().hex, "tab": job["tab"], "status": "done", "error": None, "form": job.get("form"), "profile": job.get("profile"),
           "request": {"prompt": f"长片接力合并 · {len(entries)} 段", "frames": round(float(meta.get("duration") or 0) * 24), "size": (job.get("request") or {}).get("size")},
           "trim": None, "cut": None, "expand": False, "prompt_sent": None, "request_sent": None,
           "out": str(out), "out_meta": meta, "poster": make_poster(out, "video"), "result": None, "merged": True,
           "created_at": t0, "started_at": t0, "render_started": t0, "finished_at": time.time(), "star": False}
    with HIST_LOCK:
        HISTORY.insert(0, rec)
    save_history()
    log(f"长片接力：已拼接成 {out.name}")


# ---------------------------------------------------------------- 提示词补齐（固定规则，不调用大模型）

SIX_RE = re.compile(r"subject_definitions|detailed_description|retention_analysis", re.I)
TRANSFER_RE = re.compile(r"动作迁移|迁移|做出|做.{0,24}动作|跳.{0,24}舞|舞蹈|模仿|照着.{0,24}(动|跳|做)|motion|dance", re.I)
REPLACE_RE = re.compile(r"替换|换成|换为|换脸|换人|换掉|replace|swap", re.I)
SCENE_RE = re.compile(r"(场景|背景|环境)[^。；;\n]{0,12}<Picture\s*(\d+)>|<Picture\s*(\d+)>[^。；;\n]{0,12}(场景|背景|环境)")


# 人物替换的通用模板。2026-12-05 在 tela 上实测（HSA turbo v0.8 + pika 6 步，同一段素材、同一张人物图）：
#   中文通用模板、英文一句话、tela 文档示例那种英文六段式，CFG 1 时全部原样照抄参考视频；
#   下面这份英文模板 + CFG 1.5 + 反向提示词，两个种子都整段换成功，没有多出图里没有的配饰。
#   模板里不写任何具体外观；提到“项链”“耳环”这类词会让成片凭空多出这些东西，所以只保留眼镜这一条。
REPLACE_CFG = 1.0          # 2.4 起和 ComfyUI 原生工作流一样用 1（1.5 时每步算两遍，慢一倍）
REPLACE_NEG = "the original performer from the guide video, unchanged face, unchanged clothes"      # 英文模板用
REPLACE_NEG_ZH = "参考视频里原来的表演者，没有变化的脸，没有变化的衣服"
REPLACE_MARK = "<Subject 1>：<Picture 1> 里的人物"      # 中文人物替换模板的开头，用来认出“这是自动补齐的人物替换”


def replace_template_zh(text, extra_tags, audio, look="", scene_pic=None, env="", lead_pic=1):
    """人物替换的中文通用六段式。正文用中文；段名、<Picture n> 这类标签和 fully_preserved 这类关键字保持英文（H3 认的是这些）。"""
    forced = audio == "forced"
    lk = f"（{look}）" if look else ""
    more = f"{extra_tags} 是同一个人的其他角度和远近，脸部细节以其中最清楚的那张脸为准。" if extra_tags else ""
    snd = "声音来自 <Audio 1>。" if forced else ""
    lip = "表情和对口型的说话" if audio != "none" else "和表情"
    lp = f"<Picture {lead_pic}>"
    lead_mark = f"<Subject 1>：{lp} 里的人物"
    # 环境：scene_pic = 当场景图用的那张 <Picture n>；env = 环境页里填的文字。两样都没有就保留 <Video 1> 的背景
    ev = f"（{env}）" if env else ""
    new_bg = bool(scene_pic or env)
    sp = f"<Picture {scene_pic}>" if scene_pic else ""
    where = " <Subject 2> 的场景里" if scene_pic else f"新的场景里{ev}" if env else "<Video 1> 的同一个地点"
    L = ["subject_definitions:",
         f"{lead_mark}{lk}，和 <Video 1> 里原来的表演者不是同一个人。脸、脸型、眼睛、眉毛、鼻子、嘴唇、肤色、发型、头发长度，"
         f"以及 {lp} 里身上穿戴的一切都按 {lp}，服装的款式和颜色完全一致。{more}"]
    if scene_pic:
        L.append(f"<Subject 2>：{sp} 里的场景{ev}，地点、布局、主要物件、材质、光线方向和颜色都按 {sp}。")
    L += ["",
          "summary:",
          f"[reference generation] 一段新的视频：<Subject 1> 在{where}，做 <Video 1> 里表演者做的事。"
          f"<Video 1> 里原来的表演者不出现，画面里只有 <Subject 1>，脸、头发、配饰和服装都是 {lp} 的样子。{snd}",
          "",
          "retention_analysis:",
          f"<Subject 1> (throughout [Shot 1]): 脸、身份、发型、配饰、服装 fully_preserved from {lp}."]
    if scene_pic:
        L.append(f"<Subject 2> (throughout [Shot 1]): 场景的地点、布局、物件、材质、光线和颜色 fully_preserved from {sp}.")
    L.append("<Video 1> (throughout [Shot 1]): 只有身体动作、手势、转头、表情节奏、镜头取景和手里的道具 attribute_transfer from <Video 1>；原表演者的脸、发型、配饰、服装和 <Video 1> 原来的背景都不保留。"
             if new_bg else
             "<Video 1> (throughout [Shot 1]): 只有身体动作、手势、转头、表情节奏、镜头取景、背景和道具 attribute_transfer from <Video 1>；原表演者的脸、发型、配饰和服装不保留。")
    if forced:
        L.append("<Audio 1> (throughout [Shot 1]): 语音和节奏 fully_copy from <Audio 1>.")
    L += ["",
          "detailed_description:",
          f"[Shot 1] 真人实拍镜头，取景和镜头运动与 <Video 1> 相同。画面里唯一的人物是 <Subject 1>{lk}，每一帧都和 {lp} 一模一样："
          f"同样的脸和脸型，同样的发型和头发长度，穿戴着 {lp} 里的全部服饰。"
          f"<Subject 1> 从第一帧到最后一帧都穿着和 {lp} 同款同色的服装，身上的配饰和 {lp} 里的一样，不多也不少。"
          "<Video 1> 里表演者的脸、发型、配饰和衣服被完全替换，任何一帧都看不到。"
          f"<Subject 1> 做出和 <Video 1> 里表演者相同的手势、姿态变化、{lip}，拿着同样的道具。"
          + ((f"背景是 <Subject 2>：{sp} 里的地点、布局和物件{ev}。" if scene_pic else f"背景换成新的场景：{env}。")
             + "<Video 1> 原来的背景任何一帧都看不到。场景的光照在 <Subject 1> 的皮肤、头发和衣服上，亮度、色调和影子都和场景一致，像是在现场一起拍下来的。"
             if new_bg else "背景、物件和光线都是 <Video 1> 的，<Subject 1> 的受光与之匹配。")
          + "真实画质，皮肤有自然纹理。",
          f"用户要求：{text}",
          "",
          "overall_soundscape: " + ("与 <Audio 1> 完全一致，口型同步。" if forced
                                    else "现场自然环境声，与动作同步。" if audio == "generate" else "N/A"),
          "",
          "non_diegetic_music: N/A"]
    return "\n".join(L)


def look_zh(look):
    """外貌卡片里填的内容拼成一句自然的中文：女人，深棕色波波头，上身穿针织开衫，下身穿百褶裙，配饰有蝴蝶结发箍，过膝袜。"""
    if not isinstance(look, dict):
        return ""
    g = lambda k: re.sub(r"[<>\r\n（）()]+", " ", str(look.get(k) or "")).strip()[:80]
    who, hair, color, top, bottom, acc, other = (g(k) for k in ("who", "hair", "hairColor", "top", "bottom", "acc", "other"))
    parts = [who]
    if hair or color:
        human = not who or re.search(r"[人孩男女]", who)      # 猫、狗、机器人这类不说“头发”
        parts.append(color + (hair or ("头发" if human else "毛发")) if color else hair)
    if top:
        parts.append("上身穿" + top)
    if bottom:
        parts.append("下身穿" + bottom)
    if acc:
        parts.append("配饰有" + acc)
    parts.append(other)
    return "，".join(x for x in parts if x)


def env_zh(look):
    """环境页里填的内容拼成一句：医院病房，黄昏，晴天，柔和的窗光，温馨的氛围，白墙。"""
    if not isinstance(look, dict):
        return ""
    g = lambda k: re.sub(r"[<>\r\n（）()]+", " ", str(look.get(k) or "")).strip()[:80]
    place, time_, weather, light, mood, other = (g(k) for k in ("place", "time", "weather", "light", "mood", "envOther"))
    if mood and not re.search(r"氛围|感$|风$|风格", mood):
        mood += "的氛围"
    return "，".join(x for x in (place, time_, weather, light, mood, other) if x)


def replace_template(text, extra_tags, audio, scene_pic=None, env="", lead_pic=1):
    forced = audio == "forced"
    more = (f" {extra_tags} show the same person from other angles and distances; take the facial details from the clearest face among them."
            if extra_tags else "")
    snd = " Soundtrack from <Audio 1>." if forced else ""
    lip = "expressions, and lip-synced speech" if audio != "none" else "and expressions"
    lp = f"<Picture {lead_pic}>"
    L = ["subject_definitions:",
         f"<Subject 1>: The person shown in {lp}, a different person from the performer in <Video 1>, keeping the exact face, face shape, eyes, eyebrows, nose, lips, skin tone, hairstyle, hair length, and everything worn in {lp}, with the outfit in its exact color." + more,
         "",
         "summary:",
         "[reference generation] A new video of <Subject 1> " + (f"in the scene shown in <Picture {scene_pic}>" if scene_pic else f"in a new setting ({env})" if env else "in the same place as <Video 1>") + f", doing what the performer in <Video 1> does. The performer of <Video 1> does not appear; only <Subject 1> appears, with the face, hair, accessories, and outfit of {lp}." + snd,
         "",
         "retention_analysis:",
         f"<Subject 1> (throughout [Shot 1]): face, identity, hairstyle, accessories, and outfit fully_preserved from {lp}.",
         "<Video 1> (throughout [Shot 1]): only body motion, gestures, head turns, expression timing, camera framing, background, and props attribute_transfer from <Video 1>; the performer's face, hairstyle, accessories, and clothing are not kept."]
    if forced:
        L.append("<Audio 1> (throughout [Shot 1]): speech and timing fully_copy from <Audio 1>.")
    L += ["",
          "detailed_description:",
          f"[Shot 1] Live-action shot with the same framing and camera motion as <Video 1>. The only person on screen is <Subject 1>, looking exactly like {lp} in every frame: the same face and face shape, the same hairstyle and hair length, and wearing everything that is worn in {lp}. "
          f"From the first frame to the last, <Subject 1> wears the same outfit in the same color and exactly the same accessories as in {lp}, nothing added. "
          "The face, hairstyle, accessories, and clothes of the performer in <Video 1> are completely replaced and are not visible in any frame. "
          f"<Subject 1> makes the same gestures, posture shifts, {lip} as the performer in <Video 1>, holding the same props. "
          + ((f"The background is the scene shown in <Picture {scene_pic}>" + (f" ({env})" if env else "") if scene_pic else f"The background is a new setting: {env}")
             + "; the original background of <Video 1> is not visible in any frame, and <Subject 1> is lit to match the new scene. "
             if (scene_pic or env) else "The background, objects, and lighting are those of <Video 1>, and <Subject 1> is lit to match them. ")
          + "Realistic footage with natural skin texture.",
          f"User request: {text}",
          "",
          "overall_soundscape: " + ("Matches <Audio 1> verbatim with synchronized lip motion." if forced
                                    else "Natural on-location sound synchronized with the action." if audio == "generate" else "N/A"),
          "",
          "non_diegetic_music: N/A"]
    return "\n".join(L)


LOOK_FIELDS = [("who", "subject", "类型"), ("hair", "hairstyle", "发型"), ("hairColor", "hair color", "发色"),
               ("top", "top", "上衣"), ("bottom", "bottom", "下装"), ("acc", "accessories", "配饰"), ("other", "other details", "其他")]


def look_text(look, zh=False):
    """把用户在人物图卡片里填的外貌（类型、发型、发色、上衣、下装、配饰…）拼成一句，原样带进补齐模板。没填返回空串。"""
    if not isinstance(look, dict):
        return ""
    parts = []
    for key, en, cn in LOOK_FIELDS:
        v = re.sub(r"[<>\r\n]+", " ", str(look.get(key) or "")).strip()[:80]
        if v:
            parts.append(f"{cn}：{v}" if zh else f"{en}: {v}")
    return ("，" if zh else "; ").join(parts)


def _looks_scene_indices(looks, npic):
    """允许第 1 张在内的任意图片标成场景图。未显式开关但只填了环境、没填人物外貌的也算场景图。"""
    looks = [x if isinstance(x, dict) else None for x in (looks or [])]
    is_scene = lambda x: x is not None and (x.get("scene") is True or (x.get("scene") is None and bool(env_zh(x)) and not look_zh(x)))
    return [i + 1 for i, x in enumerate(looks[:npic]) if is_scene(x)], looks


def _refmod_modality_counts(refmods, req=None):
    """计算启用的 RefMod 在 Qwen3-VL 中占用的 <Picture>/<Video>/<Audio> 数量。"""
    if not refmods or not tela_caps().get("refmod_present"):
        return 0, 0, 0
    opts = [str(x) for x in ((req or {}).get("options") or [])]
    if any(o.lower() == "remake=on" for o in opts):
        return 0, 0, 0
    by_name = {x["name"]: x for x in list_refmods()}
    pi = vi = ai = 0
    for rm in refmods:
        if not isinstance(rm, dict) or not rm.get("name"):
            continue
        try:
            st = float(rm.get("strength", 1))
            cp = max(1, min(10, int(rm.get("copies", 1))))
        except (TypeError, ValueError):
            st, cp = 1.0, 1
        if st <= 0:
            continue
        info = by_name.get(str(rm["name"]))
        members = (info or {}).get("members") or [{"kind": (info or {}).get("kind") or "image"}]
        for m in members:
            k = m.get("kind") or "image"
            if k == "audio":
                ai += cp
            elif k == "video":
                vi += cp
            else:
                pi += cp
    return pi, vi, ai


def expand_prompt(tab, req, looks=None, refmods=None):
    """补齐成六段式，并把人物图上填写的外貌带进去。looks 按普通上传的 <Picture> 顺序排列（如有 RefMod 则序号顺延）。"""
    rm_pic, rm_vid, rm_aud = _refmod_modality_counts(refmods, req)
    looks_in = [x if isinstance(x, dict) else None for x in (looks or [])]
    is_scene = lambda x: x is not None and (x.get("scene") is True or (x.get("scene") is None and bool(env_zh(x)) and not look_zh(x)))
    look = next((x for x in looks_in if not is_scene(x) and look_zh(x)), None)
    scene_pics = [rm_pic + i + 1 for i, x in enumerate(looks_in) if is_scene(x)]
    scene_pic = scene_pics[0] if scene_pics else None
    env = env_zh(looks_in[scene_pic - rm_pic - 1]) if scene_pic else ""
    env = env or next((env_zh(x) for x in looks_in if env_zh(x)), "")
    full = _expand_prompt(tab, req, look_zh(look), scene_pic, env, scene_pics=scene_pics,
                          rm_pic=rm_pic, rm_vid=rm_vid, rm_aud=rm_aud)
    if not full or not look:
        return full
    en, zh = look_text(look), look_zh(look)
    # 找出实际作为人物主的 <Picture n>，把外貌精确插在对应标签旁
    if rm_pic > 0:
        person_lead = 1
    else:
        person_lead = next((i + 1 for i, x in enumerate(looks_in) if not is_scene(x)), 1)
    ptag = f"<Picture {person_lead}>"
    for a, b in ((f"The person shown in {ptag},", f"The person shown in {ptag} ({en}),"),
                 ("The only person on screen is <Subject 1>,", f"The only person on screen is <Subject 1> ({en}),"),
                 (f"<Subject 1> 是 {ptag} 中的目标人物：", f"<Subject 1> 是 {ptag} 中的目标人物（{zh}）：")):
        full = full.replace(a, b, 1)
    return full


def _expand_image_only_ref(text, person_pics, scene_pics, audio, look, env):
    """无参考视频（仅有参考图：人物+场景，或纯场景图）时的六段式补齐。"""
    forced = audio == "forced"
    ev = f"（{env}）" if env else ""
    lk = f"（{look}）" if look else ""
    L = ["subject_definitions:"]
    if person_pics:
        lead = person_pics[0]
        extra = [i for i in person_pics if i != lead]
        more = "、" + "、".join(f"<Picture {i}>" for i in extra) + " 是同一个人的其他角度和特写，五官以其中最清楚的那张脸为准。" if extra else ""
        L.append(f"<Subject 1> 是 <Picture {lead}> 中的目标人物{lk}：脸、五官、发型、身材比例、服装和配饰全部按 <Picture {lead}>。{more}")
        if scene_pics:
            sp = scene_pics[0]
            more_s = ("；" + "、".join(f"<Picture {i}>" for i in scene_pics[1:]) + " 提供同一场景的其他角度与细节") if len(scene_pics) > 1 else ""
            L.append(f"<Subject 2> 是 <Picture {sp}> 里的场景{ev}：地点、建筑空间、布局、主要物件、材质、光线方向和颜色都按 <Picture {sp}>{more_s}。")
    else:
        sp = scene_pics[0]
        more_s = ("；" + "、".join(f"<Picture {i}>" for i in scene_pics[1:]) + " 提供该场景或物体的补充参考视角") if len(scene_pics) > 1 else ""
        L.append(f"<Subject 1> 是 <Picture {sp}> 里的场景与环境{ev}：地点、布局、主要物件、材质、光线方向和颜色全部按 <Picture {sp}>{more_s}。")
    if forced:
        L.append("<Audio 1> 是提供声音的音频参考。")
    L += ["", "summary:"]
    reuse = " + audio reuse" if forced else ""
    if person_pics:
        where = "在 <Subject 2> 的场景里" if scene_pics else (f"在新的场景里{ev}" if env else "在合适的新场景里")
        L.append(f"[reference generation{reuse}] 一段新的视频：<Subject 1> {where}按照用户要求进行动作与表演，人物的脸、发型和服装保持 <Picture {person_pics[0]}>，人物受光与色调跟场景自然一致。")
    else:
        L.append(f"[reference generation{reuse}] 一段新的视频：在 <Subject 1>（<Picture {scene_pics[0]}>）的场景中生成画面并完成用户要求的动作与构图，人物与环境的光照、影子和色调完全融为一体。")
    L += ["", "retention_analysis:"]
    if person_pics:
        all_p = "、".join(f"<Picture {i}>" for i in person_pics)
        L.append(f"<Subject 1> (throughout [Shot 1]): 脸、身份、发型、配饰和服装 fully_preserved from {all_p}，受光与色调融入画面场景。")
        if scene_pics:
            all_s = "、".join(f"<Picture {i}>" for i in scene_pics)
            L.append(f"<Subject 2> (throughout [Shot 1]): 场景的地点、布局、物件、材质、光线和颜色 fully_preserved from {all_s}。")
    else:
        all_s = "、".join(f"<Picture {i}>" for i in scene_pics)
        L.append(f"<Subject 1> (throughout [Shot 1]): 场景布局、建筑环境、物体、材质、光线和色调 fully_preserved from {all_s}。")
    if forced:
        L.append("<Audio 1> (throughout [Shot 1]): 语音和声音特征 partially_copy from <Audio 1>.")
    L += ["", "detailed_description:"]
    if person_pics:
        where = "是 <Subject 2> 的场景，地点、布局和光线都按 <Picture {}>".format(scene_pics[0]) if scene_pics else (f"是这样的场景：{env}" if env else "根据下方用户要求构建")
        L.append(f"[Shot 1] 真人实拍镜头，画面背景{where}。<Subject 1>{lk} 从头到脚保持 <Picture {person_pics[0]}> 的五官、发型、服装和配饰，画面连贯自然。")
    else:
        L.append(f"[Shot 1] 真人实拍镜头，背景空间和主要景物完全按 <Picture {scene_pics[0]}>（<Subject 1>{ev}）呈现。画面里生成的人物自然出现在场景地面与空间透视中，皮肤、头发和衣物的光照、阴影和色温与 <Picture {scene_pics[0]}> 一致。")
    L.append(f"真实画质，动作自然连贯，皮肤有自然纹理。用户要求：{text}")
    L += ["", "overall_soundscape:",
          "<Audio 1> 的声音特征。" if forced else ("和画面动作同步的现场自然环境声。" if audio == "generate" else "无。"),
          "", "non_diegetic_music:", "无。"]
    return "\n".join(L)


def _expand_prompt(tab, req, look="", scene_from_card=None, env="", scene_pics=None, rm_pic=0, rm_vid=0, rm_aud=0):
    """把一句话的人物替换 / 动作迁移 / 场景图参考提示词，按通用规则补齐成 H3 Ref2VA 的六段式。
    不满足条件（不是人物替换页、已经是六段式、既没有参考图也没有图片 RefMod）时返回 None，原样发送。"""
    text = (req.get("prompt") or "").strip()
    if tab != "ref" or not text or SIX_RE.search(text):
        return None
    kinds = [kind_of(ref_base(r)) for r in req.get("refs") or []]
    npic, nvid = kinds.count("image"), kinds.count("video")
    total_pic = rm_pic + npic
    if not total_pic:
        return None
    audio = req.get("audio") or "forced"
    if str(audio).startswith("forced:"):                    # 原片声音只锁一段，也算“原片声音”
        audio = "forced"
    if not nvid and audio == "forced" and "audio" not in kinds and rm_aud == 0:
        audio = "generate"
    forced = audio == "forced"
    transfer = bool(TRANSFER_RE.search(text)) and not REPLACE_RE.search(text)
    explicit_scenes = [n for n in (scene_pics or []) if 1 <= n <= total_pic]
    scene_pic = explicit_scenes[0] if explicit_scenes else None
    if not scene_pic and (transfer or not nvid):
        m = SCENE_RE.search(text)
        if m:
            n = int(m.group(2) or m.group(3))
            if (2 if total_pic >= 2 else 1) <= n <= total_pic:
                scene_pic = n
                explicit_scenes = [n]
    if scene_from_card and 1 <= scene_from_card <= total_pic and scene_from_card not in explicit_scenes:
        scene_pic = scene_from_card
        explicit_scenes = [scene_from_card] + explicit_scenes
    person_pics = [i for i in range(1, total_pic + 1) if i not in explicit_scenes]
    # 无参考视频：仅凭参考图（人物图 / 场景图 / 两者皆有）自由生成视频
    if not nvid:
        all_scenes = explicit_scenes if (explicit_scenes or person_pics) else list(range(1, total_pic + 1))
        return _expand_image_only_ref(text, person_pics, all_scenes, audio, look, env)
    # 有参考视频，但所有图片都标成了场景图（没有人物参考图）：按场景迁移/换背景生成，不要强把场景图当人物
    if not person_pics:
        sp = scene_pic or 1
        ev = f"（{env}）" if env else ""
        L = ["subject_definitions:",
             f"<Subject 1> 是 <Picture {sp}> 里的场景{ev}：地点、布局、主要物件、材质、光线方向和颜色全部按 <Picture {sp}>。",
             "<Subject 2> 是 <Video 1> 里的人物、姿势、身体动作和镜头运动。"]
        if forced:
            L.append("<Audio 1> 是 <Video 1> 的同步原声。")
        reuse = " + audio reuse" if forced else ""
        L += ["", "summary:",
              f"[reference generation{reuse}] 把 <Video 1> 里的人物动作和镜头放到 <Subject 1>（<Picture {sp}>）的场景里，背景完全替换为 <Picture {sp}>，人物受光与色调和场景一致。",
              "", "retention_analysis:",
              f"<Subject 1> (throughout [Shot 1]): 场景布局、建筑、物件、材质、光线和颜色 fully_preserved from <Picture {sp}>.",
              "<Subject 2> (throughout [Shot 1]): <Video 1> 中人物动作、表情节奏、镜头机位与运动 attribute_transfer from <Video 1>；<Video 1> 原来的背景不保留。"]
        if forced:
            L.append("<Audio 1> (throughout [Shot 1]): 语音与声音节奏 fully_copy from <Audio 1>.")
        L += ["", "detailed_description:",
              f"[Shot 1] 真人实拍镜头，画面场景完全是 <Picture {sp}> 的环境{ev}。<Video 1> 的人物和动作在 <Picture {sp}> 的空间中自然呈现，机位与运镜跟随 <Video 1>，皮肤和衣物的光照与阴影同场景一致，真实画质。",
              f"用户要求：{text}",
              "", "overall_soundscape:",
              "<Audio 1> 的原声。" if forced else ("和画面动作同步的现场环境声。" if audio == "generate" else "无。"),
              "", "non_diegetic_music:",
              "<Audio 1> 里的配乐，保持原片的时间。" if forced else "无。"]
        return "\n".join(L)
    lead = person_pics[0]
    extra = [i for i in person_pics if i != lead]
    extra_tags = "、".join(f"<Picture {i}>" for i in extra)
    pics_all = "、".join(f"<Picture {i}>" for i in person_pics)
    if not transfer:
        return (replace_template(text, extra_tags, audio, scene_pic, env, lead_pic=lead)
                if SETTINGS.get("fill_lang") == "en"
                else replace_template_zh(text, extra_tags, audio, look, scene_pic, env, lead_pic=lead))
    L = []
    # ---- subject_definitions
    L.append("subject_definitions:")
    s1 = f"<Subject 1> 是 <Picture {lead}> 中的目标人物：脸、五官、发型、发饰、身材比例、全身服装、配饰和鞋全部按 <Picture {lead}>。"
    if extra:
        s1 += f"{extra_tags} 是同一个人的补充参考，提供脸部特写和其他角度的细节，五官以其中最清楚的那张脸为准。"
    L.append(s1)
    L.append("<Subject 2> 是 <Video 1> 中原来那个主要人物完整的身体动作、姿势和面部表演，由 <Subject 1> 完成。")
    if scene_pic:
        L.append(f"<Subject 3> 是 <Picture {scene_pic}> 里的场景" + (f"（{env}）" if env else "") + f"：地点、布局、主要物件、材质、光线方向和颜色全部按 <Picture {scene_pic}>。")
    if forced:
        L.append("<Audio 1> 是 <Video 1> 的同步原声。")
    L.append("")
    # ---- summary
    L.append("summary:")
    reuse = " + audio reuse" if forced else ""
    if not transfer:
        L.append(f"[video editing{reuse}] 把 <Video 1> 里的主要人物换成 <Subject 1>，动作和表情跟随原片，人物每一刻的色调都和原片画面一致，场景和镜头保留原片。")
    elif scene_pic:
        L.append(f"[reference generation{reuse}] <Subject 1> 在 <Subject 3> 的场景里完成 <Video 1> 里的动作，机位、景别和运镜跟随 <Video 1>，人物的光线和色调跟场景一致。")
    else:
        L.append(f"[reference generation{reuse}] <Subject 1> 在新的场景里完成 <Video 1> 里的动作，机位、景别和运镜跟随 <Video 1>，人物的光线和色调跟场景一致。")
    L.append("")
    # ---- retention_analysis
    L.append("retention_analysis:")
    if not transfer:
        L.append(f"<Subject 1>: fully_preserved - 长相、脸型、发型、发饰、身材、服装、配饰和鞋全部来自 {pics_all}，整体色调和受光融入 <Video 1>。")
        L.append("<Video 1>: weak_reference - 场景、其他人物、道具、光线、色调、机位、景别、运镜和节奏。")
        L.append("<Subject 2>: attribute_transfer - 原片的动作、姿势、表情、视线和嘴型由 <Subject 1> 完成，原人物的脸、五官、发型、服装和配饰都不保留。")
    else:
        L.append(f"<Subject 1>: fully_preserved - 长相、脸型、发型、发饰、身材、服装、配饰和鞋全部来自 {pics_all}，受光和色调融入场景。")
        if scene_pic:
            L.append(f"<Subject 3>: fully_preserved - 场景的布局、物件、材质、光线和颜色来自 <Picture {scene_pic}>。")
        L.append("<Subject 2>: attribute_transfer - 原片的动作、姿势、表情、视线和节奏由 <Subject 1> 完成，原人物的脸、发型、服装和原片的场景都不保留。")
        L.append("<Video 1>: weak_reference - 机位、景别、构图、运镜和动作时间。")
    if forced:
        L.append("<Audio 1>: partially_copy - 原片的声音。")
    L.append("")
    # ---- detailed_description
    L.append("detailed_description:")
    lip = "嘴型配合 <Audio 1>，" if forced else ""
    if not transfer:
        L.append(f"[Shot 1] 从这个镜头的第一帧起，<Video 1> 里的主要人物就是 <Subject 1>，从头到脚都是 <Picture {lead}> 里的样子，看不到的背面和被遮挡的部分按 <Picture {lead}> 补全。"
                 "原人物的脸、五官、发型、上衣、下装、鞋和配饰全部不保留，换成 <Subject 1> 的脸、五官、发型、发饰、上衣、下装、鞋和配饰。"
                 f"人物在画面里很小的时候，轮廓是 <Subject 1> 的发型和服装；脸部特写时，脸就是 <Picture {lead}> 里那张脸。人物手里拿的东西照原片。")
        L.append(f"动作跟随原片：走路、转身、坐下、抬手、跳跃和停下都按原片的姿势和时间。表情、眉眼、眨眼、视线和嘴型逐刻跟随原片，{lip}转头和换角度时保持 <Subject 1> 的脸型。头发和衣服随动作自然摆动。")
        L.append(f"<Subject 1> 每一刻的颜色、明暗、饱和度和受光方向，都和人物所在位置的原片画面相同。服装的款式和本来的颜色按 <Picture {lead}>，只是按每一刻的环境色压暗、变色，跟周围画面融成一体，像是在原片现场一起拍下来的。"
                 "场景、其他人物、光线、景别和运镜保留原片。真实画质，皮肤有自然纹理。")
    else:
        where = "<Subject 3> 的场景，布局、物件和光线都按它来" if scene_pic else f"这样的场景：{env}" if env else f"下面“用户的要求”里写的场景；没有写场景时，用 <Picture {lead}> 里人物所在的环境"
        L.append(f"[Shot 1] 从第一帧起，画面是{where}。<Subject 1> 从头到脚都是 <Picture {lead}> 里的样子，看不到的背面按 <Picture {lead}> 补全。人物在画面里的位置、大小和机位跟 <Video 1> 一样。")
        L.append(f"动作跟随原片：走路、转身、抬手、跳跃、舞步和停下都按 <Video 1> 的姿势、节奏和时间。表情、视线和嘴型逐刻跟随原片，{lip}保持 <Subject 1> 的脸型。头发和衣服随动作自然摆动。")
        L.append("场景的光照在人物的皮肤、头发和每件衣服上，人物的亮度、色调和影子跟场景一致，像是在现场一起拍下来的。运镜跟随 <Video 1>。真实画质，皮肤有自然纹理。")
    L.append(f"用户的要求：{text}")
    L.append("")
    # ---- 声音
    L.append("overall_soundscape:")
    L.append("<Audio 1> 的原声。" if forced else ("和画面动作同步的现场环境声。" if audio == "generate" else "无。"))
    L.append("")
    L.append("non_diegetic_music:")
    L.append("<Audio 1> 里的配乐，保持原片的时间。" if forced else "无。")
    return "\n".join(L)


# ---------------------------------------------------------------- 生成参数写进成片 / 从成片读回

META_KEY = "tela_webui"


def png_text_write(path: Path, text):
    import struct, zlib
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return False
    body = META_KEY.encode("latin-1") + b"\0\0\0\0\0" + text.encode("utf-8")       # iTXt：不压缩，UTF-8
    chunk = struct.pack(">I", len(body)) + b"iTXt" + body + struct.pack(">I", zlib.crc32(b"iTXt" + body) & 0xffffffff)
    i = data.rfind(b"IEND") - 4
    if i < 8:
        return False
    tmp = path.with_name(path.stem + "_meta" + path.suffix)
    tmp.write_bytes(data[:i] + chunk + data[i:])
    os.replace(tmp, path)
    return True


def png_text_read(path: Path):
    import struct
    data = path.read_bytes()
    pos = 8
    while pos + 8 <= len(data):
        n, typ = struct.unpack(">I", data[pos:pos + 4])[0], data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + n]
        if typ == b"iTXt" and body.startswith(META_KEY.encode() + b"\0"):
            return body[len(META_KEY) + 5:].decode("utf-8", "replace")
        if typ == b"IEND":
            break
        pos += 12 + n
    return None


def out_crf():
    try:
        return max(0, min(51, int(SETTINGS.get("crf", 12))))
    except Exception:
        return 12


def write_meta(out: Path, meta, cut=None):
    """把这次生成的全部参数写进成片：mp4 写在 comment 标签里，png 写在 iTXt 块里。需要裁尾巴时一并做。"""
    text = json.dumps({META_KEY: relativize_paths(meta)}, ensure_ascii=False, separators=(",", ":"))
    if out.suffix.lower() == ".png":
        return png_text_write(out, text)
    tmp = out.with_name(out.stem + "_tmp" + out.suffix)
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(out)]
    if cut:
        # H3 只能生成 17k+5 帧，多出的尾巴在这里裁掉。直接复制码流会多带一两帧，所以画面按帧数重新编码，声音原样复制
        n = max(1, round(float(cut) * 24))
        cmd += ["-frames:v", str(n), "-t", f"{n / 24:.4f}", "-c:v", "libx264", "-crf", str(out_crf()), "-preset", "medium",
                "-pix_fmt", "yuv420p", "-c:a", "copy"]
    else:
        cmd += ["-c", "copy"]
    cmd += ["-map_metadata", "0", "-metadata", "comment=" + text, "-movflags", "+faststart", str(tmp)]
    run(cmd, timeout=600)
    if tmp.exists() and tmp.stat().st_size > 1024:
        os.replace(tmp, out)
        return True
    tmp.unlink(missing_ok=True)
    return False


def read_meta(path: Path):
    try:
        if path.suffix.lower() == ".png":
            text = png_text_read(path)
        else:
            r = run(["ffprobe", "-v", "error", "-show_entries", "format_tags=comment", "-of", "json", str(path)], timeout=30)
            text = (json.loads(r.stdout.decode("utf-8", "replace") or "{}").get("format", {}).get("tags", {}) or {}).get("comment")
        meta = json.loads(text).get(META_KEY) if text else None
    except Exception:
        return None
    return absolutize_paths(meta) if isinstance(meta, dict) else None


def lora_key(lo):
    mode = lo.get("mode") if lo.get("mode") in ("fold", "branch", "ref") else ""
    return (lo["file"], float(lo["strength"]), mode)


def run_job(job):
    job["status"] = "running"
    job["started_at"] = time.time()
    req = dict(job["request"])
    names = {"ref": "人物替换", "fl": "首尾帧", "t2v": "文生视频", "repair": "视频局部重绘", "stitch": "视频拼接", "img": "生图"}
    log(f"开始任务 {job['id'][:6]} · {names.get(job['tab'], job['tab'])} · {req.get('frames') or 1} 帧 · {req.get('size') or '跟随素材'}")
    log("提示词：" + (req.get("prompt") or "").replace("\n", " ")[:120])
    if job.get("copy"):
        return run_copy(job)
    trim = job.get("trim")
    if trim and trim.get("path"):
        job["stage"] = "截取视频"
        log(f"截取参考视频 {float(trim['start']):.1f}–{float(trim['end']):.1f}s")
        new = trim_video(trim["path"], trim["start"], trim["end"], job["id"], trim.get("need"))
        job["_trim_raw"] = new           # 没模糊过的片段：ControlNet 从这里提边缘
        if job.get("blur"):
            job["stage"] = "脸部模糊"
            log("脸部模糊：逐帧找脸…")
            new, job["blur_stats"] = blur_ref(new, job["blur"], job["id"])
            if job.get("cancel"):
                raise RuntimeError("已取消")
        req["refs"] = [new if r == trim["path"] else r for r in req.get("refs", [])]
        if not req["refs"]:
            req.pop("refs")
    inp = job.get("inpaint") if tela_caps()["new"] and isinstance(job.get("inpaint"), dict) else None
    if inp:
        canvas = new if (trim and trim.get("path")) else str(inp.get("canvas") or "")
        if not canvas or not Path(canvas).is_file():
            raise RuntimeError("局部重绘：没有底片可以改")
        req = apply_inpaint(job, req, inp, canvas, trim)
    if tela_caps()["new"]:
        have = {x["name"] for x in list_refmods()}
        for rm in job.get("refmods") or []:
            nm = str(rm.get("name") or "")
            if nm not in have:
                raise RuntimeError(f"RefMod 不在了：{nm}。在右边「RefMod」里去掉它，或重新做一个")
            try:
                st, cp = max(0.0, min(1.0, float(rm.get("strength", 1)))), max(1, min(10, int(rm.get("copies", 1))))
            except (TypeError, ValueError):
                st, cp = 1.0, 1
            req.setdefault("options", [])
            # 一律给完整文件路径（中文换成英文的）：按名字找时 tela 只看启动那会儿的模型目录，之后新做的会找不到
            tgt = ascii_path(refmod_dir() / f"{nm}.safetensors")
            req["options"] = list(req["options"]) + [f"refmod={tgt}:{st:g}:{cp}"]
        if job.get("refmods") and tela_caps()["refmod_present"]:
            opts_now = list(req.get("options") or [])
            if not any(str(o).split("=", 1)[0] == "refmod-present" for o in opts_now):
                opts_now.append("refmod-present=auto")
            req["options"] = opts_now
    if job.get("extras"):
        req = apply_extras(job, req, inp)
    ext_job = job.get("extend")
    if ext_job:
        job["stage"] = "截取视频"
        log(f"续写：截取原片最后 {ext_job['tail']} 帧当开头")
        tail_clip = extend_tail(ext_job["src"], int(ext_job["tail"]), float(ext_job["dur"]), job["id"])
        req["options"] = list(req.get("options") or []) + [f"extend={ascii_path(Path(tail_clip))}:{int(ext_job['tail'])}" + ("" if ext_job.get("audio") else ":no-audio")]
    if any(str(o).startswith("dub=") for o in req.get("options") or []):
        src_v = next(str(o)[4:] for o in req["options"] if str(o).startswith("dub="))
        if not Path(src_v).is_file():
            raise RuntimeError("配音：原视频不在了")
        job["stage"] = "截取视频"
        req["options"] = [f"dub={ascii_path(Path(src_v))}" if str(o).startswith("dub=") else o for o in req["options"]]
        log("只配音：画面不动，按提示词生成声音")
    _prepare_relay_segment(job, req)
    try:
        import video_preprocess
        video_preprocess.release_sessions()
    except Exception:
        pass
    prof = job["profile"]
    want = (prof["checkpoint"], tuple(lora_key(l) for l in prof["loras"]))
    spark_now = "off" if SETTINGS.get("spark") == "off" else "on"
    reused_tela = True
    if not TELA.alive() or TELA.profile != want or TELA.state != "ready" or getattr(TELA, "spark", "on") != spark_now or getattr(TELA, "opts", tela_opts()) != tela_opts():
        reused_tela = False
        job["stage"] = "加载模型"
        log("加载模型 " + Path(prof["checkpoint"]).name + "".join(f" + {Path(l['file']).name}:{l['strength']}" for l in prof["loras"]))
        if Path(prof["checkpoint"]).name in bad_ckpts() or ckpt_unreadable(prof["checkpoint"]):
            raise RuntimeError(bad_msg(prof["checkpoint"]))
        if not TELA.start(prof["checkpoint"], prof["loras"]):
            te = tela_opts()[0]
            raise RuntimeError((TELA.error or "tela 启动失败") + (f"。现在用的是自选文本编码器 {te}，可能是它加载不了，请在设置里换回默认" if te else ""))
    rl = job.get("relay")
    if job.get("cancel"):
        raise RuntimeError("已取消")
    if job.get("expand"):
        full = expand_prompt(job["tab"], req, job.get("looks"), refmods=job.get("refmods"))
        if full:
            req["prompt"] = full
            job["prompt_sent"] = full
            zh_tpl = bool(re.match(r"subject_definitions:\n<Subject 1>：<Picture \d+> 里的人物", full))
            if zh_tpl or full.startswith("subject_definitions:\n<Subject 1>: The person shown in"):
                # 人物替换：CFG 1 时模型会照抄参考视频，把引导强度提到 1.5 并配一句反向提示词（采样时间约翻倍）
                if req.get("cfg") in (None, ""):
                    req["cfg"] = REPLACE_CFG
                    log(f"人物替换：没有指定 CFG，自动设为 {REPLACE_CFG}（CFG 1 会照抄原片）")
                try:
                    cur = float(req.get("cfg") or 1)
                except Exception:
                    cur = 1.0
                if cur > 1.0 and not (req.get("prompt_neg") or "").strip():
                    req["prompt_neg"] = REPLACE_NEG_ZH if zh_tpl else REPLACE_NEG
    # tela 的分窗口（MultiDiffusion）不支持 CFG 大于 1：片段比一个窗口长时，CFG 固定为 1，反向提示词也用不上
    try:
        windowed = int(req.get("window_frames") or 0) > 0 and int(req.get("frames") or 0) > int(req.get("window_frames") or 0)
    except Exception:
        windowed = False
    if windowed:
        try:
            over = float(req.get("cfg") or 1) > 1.0
        except Exception:
            over = False
        if over:
            log(f"开了长视频分窗口：tela 分窗口时不支持 CFG 大于 1，已把 CFG {req.get('cfg')} 改成 1")
        req["cfg"] = 1
        req.pop("prompt_neg", None)
        if not req.get("window_blend"):
            gwb = resolve_window_blend_opt()
            if gwb:
                req["window_blend"] = gwb
        opts_cd = [o for o in (req.get("options") or [])]
        if any(str(o).startswith("keyframe-until=") for o in opts_cd):
            opts_cd = [o for o in opts_cd if not str(o).startswith("keyframe-until=")]
            req["options"] = opts_cd
            log("开了长视频分窗口：tela 分窗口不支持 keyframe-until > 0，已自动改为全程锁定")
        if not any(str(o).startswith("window-carry-damp=") for o in opts_cd):
            wb_eff = str(req.get("window_blend") or "")
            if wb_eff == "pin" or wb_eff.startswith("warmup"):
                cd = resolve_window_carry_damp_opt()
                if cd > 0:
                    opts_cd.append(f"window-carry-damp={cd:.2f}")
                    req["options"] = opts_cd
    try:
        cfg_now = float(req.get("cfg") or 1)
    except Exception:
        cfg_now = 1.0
    if cfg_now <= 1.0 and any(re.match(r"(guidance|slg)=", str(o)) for o in req.get("options") or []):
        req["options"] = [o for o in req["options"] if not re.match(r"(guidance|slg)=", str(o))]
        log("引导方式 / SLG 要 CFG 大于 1 才起作用，这次 CFG 是 1，已经去掉")
    speed_opts(job, req, windowed)
    caps = tela_caps()
    resume_id = None
    try:
        seed_val = int(req.get("seed")) if req.get("seed") not in (None, "") else -1
    except (TypeError, ValueError):
        seed_val = -1
    if seed_val < 0:
        seed_val = random.randint(1, 2 ** 31 - 1)
    req["seed"] = seed_val
    if isinstance(job.get("request"), dict):
        job["request"]["seed"] = seed_val
    if windowed and caps.get("window_checkpoint"):
        resume_id = str(job.get("resume_id") or job["id"])
        job["resume_id"] = resume_id
        opts_now = [o for o in (req.get("options") or [])]
        existing_ckpt = next((str(o).split("=", 1)[1] for o in opts_now if str(o).startswith("window-checkpoint=")), "")
        ckpt_path = Path(existing_ckpt) if existing_ckpt else (CACHE / f"win_ckpt_{resume_id[:10]}.bin")
        opts_now = [o for o in opts_now if not str(o).startswith("window-checkpoint=")]
        opts_now.append(f"window-checkpoint={ascii_path(ckpt_path)}")
        req["options"] = opts_now
        req_spec = json.loads(json.dumps(job["request"]))
        req_spec["seed"] = seed_val
        req_spec["cfg"] = 1
        req_spec.pop("prompt_neg", None)
        spec_opts = [o for o in (req_spec.get("options") or []) if not str(o).startswith("window-checkpoint=")]
        spec_opts.append(f"window-checkpoint={ascii_path(ckpt_path)}")
        req_spec["options"] = spec_opts
        upsert_resume({
            "id": resume_id,
            "tab": job["tab"],
            "prompt": (job["request"].get("prompt") or "")[:120],
            "frames": int(req.get("frames") or 0),
            "size": req.get("size") or "跟随素材",
            "ckpt_path": str(ckpt_path),
            "phase": job.get("_resume_phase") or "seq",
            "done_win": int(job.get("_resume_done_win") or 0),
            "total_win": int(job.get("_resume_total_win") or 0),
            "done_step": int(job.get("_resume_done_step") or 0),
            "total_step": int(job.get("_resume_total_step") or 0),
            "updated_at": time.time(),
            "job_spec": {
                "tab": job["tab"], "request": req_spec, "trim": job.get("trim"), "cut": job.get("cut"),
                "expand": bool(job.get("expand")), "looks": job.get("looks"), "profile": prof,
                "form": job.get("form"), "thumb": job.get("thumb"), "inpaint": job.get("inpaint"),
                "autofix": bool(job.get("autofix")), "refmods": job.get("refmods") or [],
                "blur": job.get("blur"),
            },
        })
    ch = job.get("chain") or {}
    job["stage"] = "编码"
    job["render_started"] = time.time()
    job["log_start"] = TELA.log_seq
    ext = ".png" if job["tab"] == "img" else ".mp4"
    out = OUTPUTS / f"{time.strftime('%Y%m%d_%H%M%S')}_{job['tab']}_{job['id'][:6]}{ext}"
    if isinstance(job.get("repair"), dict):
        rp = job["repair"]
        segs = rp.get("segments") or [{
            "start": rp["start"], "end": rp["end"],
            "clip_start": rp["clip_start"], "clip_end": rp["clip_end"],
            "lead_f": rp["lead_f"], "bad_f": rp["bad_f"],
            "tail_f": rp["tail_f"], "total_f": rp["total_f"],
        }]
        n_segs = len(segs)
        cur_video = str(rp["src_out"])
        ref_vid = str(rp.get("ref_video") or "").strip()
        ref_offset = float(rp.get("ref_offset") or 0.0)
        ref_dur = float((probe(ref_vid) or {}).get("duration") or rp["orig_dur"]) if (ref_vid and Path(ref_vid).is_file()) else 0.0
        base_refs = [r for r in (req.get("refs") or []) if kind_of(ref_base(r)) != "video"]
        base_seed = int(req.get("seed") if req.get("seed") is not None else -1)
        res = {"ok": True}
        mid_temps = []
        seg_briefs = [{"start": round(float(x["start"]), 2), "end": round(float(x["end"]), 2)} for x in segs]
        try:
            for seg_i, seg in enumerate(segs):
                if job.get("cancel"):
                    raise RuntimeError("已取消")
                tag = f" ({seg_i + 1}/{n_segs})" if n_segs > 1 else ""
                job["repair_seg"] = {"index": seg_i + 1, "total": n_segs, "start": round(float(seg["start"]), 2), "end": round(float(seg["end"]), 2), "frames": int(seg["total_f"]), "phase": "prep", "segments": seg_briefs}
                job["progress"] = 0
                job["preview_step"] = 0
                job["stage"] = f"准备夹心遮罩{tag}"
                use_ext_ref = bool(ref_vid and Path(ref_vid).is_file())
                use_ref_canvas = bool(rp.get("use_ref_canvas") and use_ext_ref)
                mid_start = max(0.0, min(max(0.0, ref_dur - 0.2), ref_offset + seg["start"])) if use_ref_canvas else None
                if use_ref_canvas:
                    log(f"局部夹心重绘{tag}：中间坏段底片已替换为原片 ({mid_start:.1f}s 起)")
                canvas_mp4, mask_mp4 = _build_sandwich_canvas_and_mask(
                    cur_video, rp["width"], rp["height"], seg["clip_start"],
                    seg["lead_f"], seg["bad_f"], seg["tail_f"], seg["total_f"], f"{job['id']}_s{seg_i}",
                    mid_src_mp4=(ref_vid if use_ref_canvas else None), mid_start=mid_start,
                )
                seg_temps = [canvas_mp4, mask_mp4]
                seg_req = copy.deepcopy(req)
                seg_req["frames"] = seg["total_f"]
                seg_req["size"] = f"{rp['width']}x{rp['height']}"
                seg_req["audio"] = "none"
                seg_req["seed"] = -1 if base_seed == -1 else base_seed + seg_i
                if seg["total_f"] > 241 and not seg_req.get("window_frames"):
                    gwo = int(SETTINGS.get("window_overlap") or 39)
                    seg_req["window_frames"], seg_req["window_overlap"] = 141, (gwo if gwo in (5, 22, 39) else 39)
                    seg_req["cfg"] = 1
                    seg_req.pop("prompt_neg", None)
                if seg_req.get("window_frames") and seg["total_f"] > int(seg_req["window_frames"]) and not seg_req.get("window_blend"):
                    gwb = resolve_window_blend_opt()
                    if gwb:
                        seg_req["window_blend"] = gwb
                seg_refs = list(base_refs)
                guide_src = ref_vid if use_ext_ref else cur_video
                guide_dur = ref_dur if use_ext_ref else float(rp["orig_dur"])
                guide_off = ref_offset if use_ext_ref else 0.0
                if guide_src and Path(guide_src).is_file():
                    t_s = max(0.0, min(max(0.0, guide_dur - 0.5), guide_off + seg["clip_start"]))
                    t_e = min(guide_dur, t_s + seg["total_f"] / 24.0 + 0.05)
                    clipped_ref = trim_video(guide_src, t_s, t_e, f"{job['id']}_rv{seg_i}", need=seg["total_f"] / 24.0)
                    seg_temps.append(clipped_ref)
                    seg_refs.insert(0, clipped_ref)
                    if (probe(clipped_ref) or {}).get("audio"):
                        seg_req["audio"] = "forced"
                if seg_refs:
                    seg_req["refs"] = seg_refs
                else:
                    seg_req.pop("refs", None)
                opts = [o for o in (seg_req.get("options") or []) if not re.match(r"(canvas|mask|denoise|facefix)=", str(o))]
                opts += [f"canvas={ascii_path(canvas_mp4)}", f"mask={ascii_path(mask_mp4)}"]
                if float(rp.get("denoise", 1.0)) < 0.999:
                    opts.append(f"denoise={float(rp['denoise']):g}")
                seg_req["options"] = opts
                seg_out = CACHE / f"repair_seg_{job['id'][:8]}_{seg_i}.mp4"
                seg_out.unlink(missing_ok=True)
                seg_req["out"] = str(seg_out)
                seg_req["crf"] = out_crf()
                job["request_sent"] = seg_req
                job.pop("tela_video_id", None)
                job["win"] = None
                job["log_start"] = TELA.log_seq
                job["repair_seg"]["phase"] = "render"
                job["stage"] = f"局部重绘{tag}"
                log(f"局部夹心重绘{tag}：修补 {seg['start']:.1f}–{seg['end']:.1f}s（含前后缓冲 {seg['clip_start']:.1f}–{seg['clip_end']:.1f}s，共 {seg['total_f']} 帧）")
                res = _run_render(job, seg_req, ".mp4")
                if job.get("cancel"):
                    seg_out.unlink(missing_ok=True)
                    raise RuntimeError("已取消")
                if not res.get("ok") or not seg_out.is_file():
                    seg_out.unlink(missing_ok=True)
                    raise RuntimeError(res.get("error") or "tela 返回失败")
                job["repair_seg"]["phase"] = "splice"
                job["progress"] = 100
                job["stage"] = f"拼回原成片{tag}"
                is_last = (seg_i == n_segs - 1)
                next_vid = (OUTPUTS / f"{time.strftime('%Y%m%d_%H%M%S')}_{job['tab']}_{job['id'][:6]}_repaired.mp4") if is_last else (CACHE / f"repair_mid_{job['id'][:8]}_{seg_i}.mp4")
                log(f"局部夹心重绘{tag}完成，正在把 {seg['clip_start']:.1f}–{seg['clip_end']:.1f}s 拼回原视频…")
                _splice_repair_video(cur_video, seg_out, seg["clip_start"], seg["clip_end"], rp["orig_dur"], next_vid)
                seg_out.unlink(missing_ok=True)
                for tp in seg_temps:
                    try:
                        Path(tp).unlink(missing_ok=True)
                    except Exception:
                        pass
                if cur_video != str(rp["src_out"]):
                    try:
                        Path(cur_video).unlink(missing_ok=True)
                    except Exception:
                        pass
                cur_video = str(next_vid)
                if not is_last:
                    mid_temps.append(cur_video)
            out = Path(cur_video)
        finally:
            for tp in mid_temps:
                if str(tp) != str(out):
                    try:
                        Path(tp).unlink(missing_ok=True)
                    except Exception:
                        pass
    elif isinstance(job.get("stitch"), dict):
        st = job["stitch"]
        raw_concat = CACHE / f"stitch_raw_{job['id'][:8]}.mp4"
        seg_out = CACHE / f"stitch_seg_{job['id'][:8]}.mp4"
        st_temps = [raw_concat, seg_out]
        res = {"ok": True}
        try:
            job["stage"] = "合并原视频"
            log(f"视频拼接：正在合并两段原视频（前尾 {st['seam_a']:.1f}s + 后首 {st['seam_b']:.1f}s = 过渡 {st['seam_a'] + st['seam_b']:.1f}s）…")
            _, dur_a, dur_b, dur_total, w, h = _concat_stitch_videos(st["video_a"], st["video_b"], raw_concat)
            if job.get("cancel"):
                raise RuntimeError("已取消")
            bad_start = max(0.0, dur_a - float(st["seam_a"]))
            bad_end = min(dur_total, dur_a + float(st["seam_b"]))
            seg = _build_repair_segments(dur_total, [{"start": bad_start, "end": bad_end}], float(st.get("pad") or 1.0))[0]
            job["stage"] = "准备拼接遮罩"
            canvas_mp4, mask_mp4 = _build_sandwich_canvas_and_mask(
                raw_concat, w, h, seg["clip_start"],
                seg["lead_f"], seg["bad_f"], seg["tail_f"], seg["total_f"], f"{job['id']}_st"
            )
            st_temps += [canvas_mp4, mask_mp4]
            seg_req = copy.deepcopy(req)
            seg_req["frames"] = seg["total_f"]
            seg_req["size"] = f"{w}x{h}"
            seg_req["audio"] = "none"
            if seg["total_f"] > 241 and not seg_req.get("window_frames"):
                gwo = int(SETTINGS.get("window_overlap") or 39)
                seg_req["window_frames"], seg_req["window_overlap"] = 141, (gwo if gwo in (5, 22, 39) else 39)
                seg_req["cfg"] = 1
                seg_req.pop("prompt_neg", None)
            if seg_req.get("window_frames") and seg["total_f"] > int(seg_req["window_frames"]) and not seg_req.get("window_blend"):
                gwb = resolve_window_blend_opt()
                if gwb:
                    seg_req["window_blend"] = gwb
            base_refs = [r for r in (seg_req.get("refs") or []) if kind_of(ref_base(r)) != "video"]
            if base_refs:
                seg_req["refs"] = base_refs
            else:
                seg_req.pop("refs", None)
            opts = [o for o in (seg_req.get("options") or []) if not re.match(r"(canvas|mask|denoise|facefix)=", str(o))]
            opts += [f"canvas={ascii_path(canvas_mp4)}", f"mask={ascii_path(mask_mp4)}"]
            if float(st.get("denoise", 1.0)) < 0.999:
                opts.append(f"denoise={float(st['denoise']):g}")
            seg_req["options"] = opts
            seg_out.unlink(missing_ok=True)
            seg_req["out"] = str(seg_out)
            seg_req["crf"] = out_crf()
            job["request_sent"] = seg_req
            job.pop("tela_video_id", None)
            job["win"] = None
            job["log_start"] = TELA.log_seq
            job["stage"] = "重绘过渡片段"
            log(f"视频拼接：重绘接缝 {seg['start']:.1f}–{seg['end']:.1f}s（含前后锁帧缓冲 {seg['clip_start']:.1f}–{seg['clip_end']:.1f}s，共 {seg['total_f']} 帧）")
            res = _run_render(job, seg_req, ".mp4")
            if job.get("cancel"):
                raise RuntimeError("已取消")
            if not res.get("ok") or not seg_out.is_file():
                raise RuntimeError(res.get("error") or "tela 返回失败")
            job["stage"] = "拼回完整成片"
            final_out = OUTPUTS / f"{time.strftime('%Y%m%d_%H%M%S')}_{job['tab']}_{job['id'][:6]}_stitched.mp4"
            log(f"视频拼接：过渡重绘完成，正在拼回完整长视频（共 {dur_total:.1f}s）…")
            _splice_repair_video(raw_concat, seg_out, seg["clip_start"], seg["clip_end"], dur_total, final_out)
            out = final_out
        finally:
            for tp in st_temps:
                try:
                    Path(tp).unlink(missing_ok=True)
                except Exception:
                    pass
    else:
        async_tmp = CACHE / f"tela_out_{job['id'][:10]}{ext}" if (ext == ".mp4" and caps.get("async_preview") and caps.get("allow_local_paths")) else None
        if async_tmp is not None:
            async_tmp.unlink(missing_ok=True)
        req["out"] = str(async_tmp or out)
        if ext == ".mp4" and "crf" not in req:
            # 要裁尾巴的：tela 先无损出片，裁的时候按设置的 CRF 只压这一遍；不用裁的：tela 直接按设置的 CRF 出片
            req["crf"] = 0 if job.get("cut") else out_crf()
        job["request_sent"] = req
        log("已发给 tela，开始生成…")
        res = _run_render(job, req, ext)
        sp = [o for o in req.get("options") or [] if re.match(r"(spectral|step-cache)=", str(o))]
        if not res.get("ok") and not job.get("cancel") and (sp or req.get("video_codec")) and \
                re.search(r"spectral|step.cache|liteca|nvenc|video_codec|video_preset", str(res.get("error") or ""), re.I):
            log(f"提速选项这次用不了（{str(res.get('error') or '')[:120]}），去掉 Spectral / 步数缓存 / 显卡编码再试一次")
            req["options"] = [o for o in req.get("options") or [] if o not in sp]
            req.pop("video_codec", None)
            req.pop("video_preset", None)
            job.pop("tela_video_id", None)
            res = _run_render(job, req, ext)
        if ch and req.get("first_frame") and not res.get("ok") and not job.get("cancel"):
            log(f"带首帧生成失败（{res.get('error') or '未知错误'}），去掉首帧再试一次")
            req.pop("first_frame", None)
            job.pop("tela_video_id", None)
            res = _run_render(job, req, ext)
        if job.get("cancel"):
            if async_tmp is not None:
                async_tmp.unlink(missing_ok=True)
            raise RuntimeError("已取消")
        if not res.get("ok"):
            if async_tmp is not None:
                async_tmp.unlink(missing_ok=True)
            err = res.get("error") or "tela 返回失败"
            te = getattr(TELA, "opts", ("",))[0]
            if te and re.search(r"text|encoder|qwen|tokeniz|embed|shape|tensor|safetensors|missing|not found", err, re.I):
                err += f"。现在用的是自选文本编码器 {te}，多半是它加载不了，请在设置里换回默认"
            raise RuntimeError(err)
        if async_tmp is not None and async_tmp.is_file():
            # 旧版 tela /v1/videos 的 ArtifactFile 会在退出或过期时删除 spec.out；先生成到 cache 再原子移进 outputs
            try:
                os.replace(async_tmp, out)
            except OSError:
                shutil.move(str(async_tmp), str(out))
    req["out"] = str(out)
    job["result"] = res
    if ext_job and out.exists():
        job["stage"] = "收尾"
        part = out.with_name(out.stem + "_part" + out.suffix)
        os.replace(out, part)
        log("续写：把原片接在前面，拼成一整条…")
        try:
            extend_join(ext_job["src"], part, int(ext_job["tail"]), float(ext_job["dur"]), out)
        finally:
            if out.exists():
                part.unlink(missing_ok=True)
            else:
                os.replace(part, out)
    if out.exists():
        job["stage"] = "收尾"
        meta = {"v": 1, "tab": job["tab"], "prompt": job["request"].get("prompt"), "prompt_sent": job.get("prompt_sent"),
                "expand": bool(job.get("expand")), "request": {k: v for k, v in req.items() if k != "out"},
                "profile": prof, "trim": job.get("trim"), "cut": job.get("cut"), "blur": job.get("blur"), "form": job.get("form"),
                "repair": job.get("repair"), "stitch": job.get("stitch"), "result": res, "created": time.strftime("%Y-%m-%d %H:%M:%S")}
        try:
            if job.get("cut") and ext == ".mp4":
                log(f"裁到选区长度 {float(job['cut']):.2f}s，并写入生成参数")
            write_meta(out, meta, job.get("cut") if ext == ".mp4" else None)
        except Exception as e:
            log(f"写入生成参数失败：{e}")
    job["out"] = str(out)
    job["out_meta"] = probe(out)
    job["poster"] = make_poster(out, "image" if ext == ".png" else "video")
    if resume_id:
        remove_resume(resume_id, unlink_file=True)


def _extract_tela_err(res, default="tela 返回失败"):
    if not isinstance(res, dict):
        return default
    err = res.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err.get("error") or default)
    return str(err or default)


def _fetch_job_preview(job, vid_id):
    code, hdrs, png = TELA.get_bytes(f"/v1/videos/{vid_id}/preview", timeout=10)
    if code != 200 or not png:
        return
    p = CACHE / f"preview_{job['id'][:10]}.png"
    tmp = CACHE / f"preview_{job['id'][:10]}.tmp.png"
    try:
        tmp.write_bytes(png)
        os.replace(tmp, p)
        job["preview_path"] = str(p)
        seq = hdrs.get("x-tela-preview-seq") or hdrs.get("x-preview-seq")
        step = hdrs.get("x-tela-preview-step") or hdrs.get("x-preview-step")
        steps = hdrs.get("x-tela-preview-steps") or hdrs.get("x-preview-steps")
        if seq:
            job["preview_seq"] = int(seq)
        if step:
            job["preview_step"] = int(step)
        if steps:
            job["preview_steps"] = int(steps)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def _run_video_async(job, req):
    """通过异步 /v1/videos 提交视频任务：轮询真实百分比进度、抓取分步预览 PNG，并支持不重启 tela 直接取消。"""
    code, res = TELA.post_status("/v1/videos", req, timeout=60)
    vid_id = res.get("id") if isinstance(res, dict) else None
    if code >= 400 or not vid_id:
        return {"ok": False, "error": _extract_tela_err(res)}
    job["tela_video_id"] = vid_id
    job["tela_pct"] = None
    job["progress"] = int(res.get("progress") or 0)
    cancel_sent = False
    last_seq = int(job.get("preview_seq") or 0)
    while True:
        if job.get("cancel") and not cancel_sent:
            cancel_sent = True
            TELA.post_status(f"/v1/videos/{vid_id}/cancel", {}, timeout=5)
        if not TELA.alive():
            if job.get("cancel"):
                raise RuntimeError("已取消")
            return {"ok": False, "error": "tela 进程意外退出"}
        scode, st = TELA.get_json(f"/v1/videos/{vid_id}", timeout=10)
        if scode >= 400 and scode != 404 and not isinstance(st, dict):
            return {"ok": False, "error": f"查询进度失败：HTTP {scode}"}
        if isinstance(st, dict) and st.get("status"):
            if st.get("progress") is not None:
                p_int = max(0, min(100, int(st.get("progress") or 0)))
                job["progress"] = p_int
                job["tela_pct"] = p_int
            pstep = int(st.get("preview_step") or 0)
            psteps = int(st.get("preview_steps") or 0)
            pseq = int(st.get("preview_seq") or 0)
            if pstep:
                job["preview_step"] = pstep
            if psteps:
                job["preview_steps"] = psteps
            status = st.get("status")
            if status == "in_progress":
                if (pstep > 0 or pseq > 0) and job["stage"] in ("准备", "编码"):
                    job["stage"] = "采样"
                if psteps > 0 and pstep >= psteps and job["progress"] >= 92:
                    job["stage"] = "解码"
            if pseq > last_seq:
                _fetch_job_preview(job, vid_id)
                last_seq = max(last_seq, pseq)
            if status == "completed":
                job["progress"] = 100
                tela_stats = dict(st.get("tela") or {})
                if "dit_ms" in tela_stats and "sample_ms" not in tela_stats:
                    tela_stats["sample_ms"] = tela_stats["dit_ms"]
                return {"ok": True, "id": vid_id, **tela_stats}
            if status == "failed":
                if job.get("cancel") or str(st.get("error") or "").lower() == "cancelled":
                    raise RuntimeError("已取消")
                return {"ok": False, "error": _extract_tela_err(st)}
        time.sleep(0.35)


def _run_render(job, req, ext):
    caps = tela_caps()
    if ext == ".mp4" and caps.get("async_preview") and caps.get("allow_local_paths"):
        return _run_video_async(job, req)
    return TELA.post("/render", req)


def _cancel_running_job(cur):
    if not cur:
        return
    cur["cancel"] = True
    vid_id = cur.get("tela_video_id")
    if vid_id:
        threading.Thread(target=TELA.post_status, args=(f"/v1/videos/{vid_id}/cancel", {}), kwargs={"timeout": 5}, daemon=True).start()
    else:
        TELA.stop()


def edge_video(src, jid):
    """参考片段 → 黑底白线的边缘视频（近似 Canny），给 ControlNet 当结构参考。"""
    out = CACHE / f"edges_{time.strftime('%Y%m%d_%H%M%S')}_{jid[:6]}.mp4"
    r = run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-an", "-vf", "edgedetect=low=0.08:high=0.22:mode=wires,format=yuv420p",
             "-c:v", "libx264", "-crf", "12", "-preset", "fast", str(out)], timeout=900)
    if not out.exists():
        raise RuntimeError("从参考视频提取边缘失败：" + r.stderr.decode("utf-8", "replace")[-200:])
    return str(out)


def apply_extras(job, req, inp):
    """0.5.20 的新功能：latent 放大二采、像素超分、ControlNet、dial。界面只传 models 下的相对路径，这里换成完整路径拼进 options。"""
    ex = job.get("extras") or {}
    caps = tela_caps()
    opts = list(req.get("options") or [])
    num = lambda v, lo, hi, d: max(lo, min(hi, float(v))) if str(v).strip() not in ("", "None") else d
    lup, ups, cn = ex.get("lup"), ex.get("ups"), ex.get("cn")
    if lup and ups:
        if not ups.get("after"):
            raise RuntimeError("latent 二采和像素超分只能选一个")
        # tela 不让二采和超分在同一次里跑：这一次只做二采，出片后再排一条超分接着做（worker 里接上）
        if not caps.get("ups"):
            raise RuntimeError("现在的 tela 内核不支持超分，要 0.5.19 以上")
        ups_option(ups)                      # 先试一遍，缺模型现在就报，不等二采跑完
        job["then_ups"] = dict(ups)
        ups = None
        log("二采后接着超分：这一次先出二采的片子，完成后自动排一条超分")
    if lup:
        if not caps.get("lup"):
            raise RuntimeError("现在的 tela 内核不支持 latent 二采，要 0.5.20 以上")
        if any(str(o).startswith("remake=") for o in opts):
            raise RuntimeError("Viggle Remake 不能和 latent 二采一起用（tela 不支持），把二采关掉")
        spec = extra_path(lup.get("file"))
        sc = num(lup.get("scale"), 1.0, 4.0, 1.5)
        spec += f":x{sc:g}"
        mode = lup.get("mode") or "split"
        if mode == "split":
            s1, s2 = int(lup.get("s1") or 0), int(lup.get("s2") or 0)
            if s1 < 1 or s2 < 1:
                raise RuntimeError("latent 二采：一采、二采步数都要至少 1 步")
            spec += f":{s1}+{s2}"
            if lup.get("split"):
                spec += f":split={num(lup['split'], 0.01, 0.99, 0.5):g}"
            # 分段模式下总步数 = 一采 + 二采；sigma 表照这个步数重新给
            opts = [o for o in opts if not str(o).startswith("knots=")]
            if lup.get("knots"):
                opts.append("knots=" + str(lup["knots"]))
            req.pop("steps", None)
            if not lup.get("knots"):
                req["steps"] = s1 + s2
        elif mode == "refine":
            spec += f":denoise={num(lup.get('denoise'), 0.05, 1.0, 0.55):g}"
        opts.append("latent-upscaler=" + spec)
        log(f"latent 二采：{Path(lup.get('file')).name} ×{sc:g} · " + ({"split": f"分段 {lup.get('s1')}+{lup.get('s2')}", "refine": f"重采 denoise {lup.get('denoise')}"}.get(mode, "只放大")))
    if ups:
        if not caps.get("ups"):
            raise RuntimeError("现在的 tela 内核不支持超分，要 0.5.19 以上")
        name = str(ups.get("name") or "relayvsr")
        o = ups_option(ups)
        opts.append(o)
        log(f"出片后超分：{UPS_NAMES.get('relayvsr' if name == 'relayvsr-x2' else name, name)}（{ups_label(o)}）")
    if cn:
        if not caps.get("cn"):
            raise RuntimeError("现在的 tela 内核不支持 ControlNet，要 0.5.20 以上")
        if inp:
            raise RuntimeError("ControlNet 不能和局部重绘一起用（tela 不支持），关掉其中一个")
        if int(req.get("window_frames") or 0) > 0 and int(req.get("frames") or 0) > int(req.get("window_frames") or 0):
            raise RuntimeError("ControlNet 不能和长视频分窗口一起用（tela 不支持），关掉分窗口或把时长缩到一个窗口以内")
        st, a, b = num(cn.get("strength"), 0, 3, 1), num(cn.get("start"), 0, 1, 0), num(cn.get("end"), 0, 1, 1)
        if b <= a:
            raise RuntimeError("ControlNet：结束要比开始晚")
        media = cn.get("media") or ""
        if media == "edges":
            src = job.get("_trim_raw")
            if not src:
                raise RuntimeError("ControlNet 选了「用参考视频的边缘」，但没有参考视频")
            job["stage"] = "提取边缘"
            log("ControlNet：从参考视频提取边缘…")
            media = edge_video(src, job["id"])
        elif not media or not Path(media).is_file():
            raise RuntimeError("ControlNet：先放一张控制图或一段控制视频（深度、骨骼或边缘）")
        opts += [f"controlnet={extra_path(cn.get('file'))}:{st:g}:{a:g}:{b:g}", f"control={ascii_path(Path(media))}"]
        log(f"ControlNet：{Path(cn.get('file')).name} · 强度 {st:g} · {a:g}–{b:g}")
    for d in ex.get("dials") or []:
        if not caps.get("dial"):
            raise RuntimeError("现在的 tela 内核不支持 dial，要 0.5.20 以上")
        if not d.get("file"):
            continue
        opts.append(f"dial={extra_path(d['file'])}:{num(d.get('strength'), -5, 5, 1):g}" + (":hold" if d.get("hold") else ""))
    if opts:
        req["options"] = opts
    return req


def worker():
    while True:
        with QUEUE_LOCK:
            while not QUEUE or REFMOD_BUSY[0]:          # 正在做 RefMod 时先不开下一条，免得两个 tela 抢显存
                QUEUE_LOCK.wait(2)
            job = QUEUE.pop(0)
            CURRENT["job"] = job
        try:
            run_job(job)
            job["status"] = "done"
            log(f"完成 {job['id'][:6]} · 用时 {time.time() - job['started_at']:.0f} 秒 · {Path(job.get('out') or '').name}")
        except Exception as e:
            job["status"] = "cancelled" if job.get("cancel") else "failed"
            job["error"], job["error_raw"] = tela_errors.explain(str(e))      # 英文报错翻成中文，原文另存
            log(("已取消 " if job.get("cancel") else "失败 ") + f"{job['id'][:6]} · {e}")
        job["finished_at"] = time.time()
        job["stage"] = ""
        if job.get("preview_path"):
            try:
                Path(job["preview_path"]).unlink(missing_ok=True)
            except Exception:
                pass
        with QUEUE_LOCK:
            CURRENT["job"] = None
        rec = {k: job.get(k) for k in ("id", "tab", "status", "error", "error_raw", "form", "profile", "request", "trim", "cut", "expand", "prompt_sent",
                                       "request_sent", "out", "out_meta", "poster", "result", "chain", "relay", "copy", "blur", "blur_stats",
                                       "created_at", "started_at", "render_started", "finished_at", "fix_of", "repair", "stitch",
                                       "inpaint", "refmods", "autofix", "extras", "ups_of", "extend_of", "dub_of")}
        rec["star"] = False
        with HIST_LOCK:
            HISTORY.insert(0, rec)
        save_history()
        nxt = job.get("then_ups") if job["status"] == "done" else None
        if job.get("autofix") and job["status"] == "done":
            try:
                fx = make_fix_job(rec)
                if nxt:
                    fx["then_ups"], nxt = nxt, None    # 要修脸的：修完再超分
                with QUEUE_LOCK:
                    QUEUE.insert(0, fx)                       # 紧接着修这一条，不排到别的任务后面
                    QUEUE_LOCK.notify()
                log(f"出片后自动修脸：{Path(rec.get('out') or '').name} 排进队列")
            except Exception as e:
                log(f"自动修脸没排上：{e}")
        if nxt:
            try:
                uj = make_ups_job(rec, str(nxt.get("name") or "relayvsr"), nxt)
                with QUEUE_LOCK:
                    QUEUE.insert(0, uj)                       # 紧接着超分，不排到别的任务后面
                    QUEUE_LOCK.notify()
                log(f"第 2 段：{UPS_NAMES.get(nxt.get('name') or 'relayvsr', nxt.get('name'))} 超分 {Path(rec.get('out') or '').name}，排进队列")
            except Exception as e:
                log(f"二采后的超分没排上：{e}")
        try:
            chain_done(job)
        except Exception as e:
            log(f"分镜 md 收尾出错：{e}")
        try:
            relay_done(job)
        except Exception as e:
            log(f"长片接力收尾出错：{e}")


threading.Thread(target=worker, daemon=True).start()


def job_brief(job):
    now = time.time()
    req = job["request"]
    pp = job.get("preview_path")
    rp = job.get("repair") if isinstance(job.get("repair"), dict) else None
    rp_segs = rp.get("segments") if rp else None
    rp_count = len(rp_segs) if isinstance(rp_segs, list) and rp_segs else (1 if rp else 0)
    return {
        "id": job["id"], "tab": job["tab"], "status": job["status"], "stage": job.get("stage", ""),
        "progress": job.get("progress"), "preview_seq": job.get("preview_seq") or 0,
        "preview_step": job.get("preview_step") or 0, "preview_steps": job.get("preview_steps") or 0,
        "has_preview": bool(pp and Path(pp).is_file()),
        "prompt": req.get("prompt", "")[:120], "frames": (rp.get("total_f") if rp and rp.get("total_f") else req.get("frames")), "size": req.get("size"),
        "elapsed": round(now - job["started_at"], 1) if job.get("started_at") else 0,
        "render_elapsed": round(now - job["render_started"], 1) if job.get("render_started") else 0,
        "thumb": job.get("thumb"), "chain": job.get("chain"), "relay": job.get("relay"),
        "steps": req_steps(req), "windowed": bool(req.get("window_frames")),
        "repair_seg": job.get("repair_seg"), "repair_count": rp_count,
    }


SPECTRAL_SAMPLERS = ("lcm", "euler", "piflow", "res_multistep", "dpmpp_2m")
LITECA_SAMPLERS = ("euler", "dpmpp_2m", "res_multistep", "piflow")


def speed_opts(job, req, windowed):
    """设置里的提速开关（0.5.23 起）：Spectral 由粗到细、LiteCa 步数缓存、显卡编码出片。
    tela 对不兼容的组合会直接报错，所以这里先按 tela 文档把用不了的任务排除掉，并在日志里说一句。"""
    caps = tela_caps()
    opts = [o for o in req.get("options") or [] if not re.match(r"(spectral|step-cache)=", str(o))]
    image = job.get("tab") == "img"
    has = lambda *ks: any(re.match(r"(%s)=" % "|".join(ks), str(o)) for o in opts)
    sampler = str(req.get("sampler") or "lcm").lower()
    sp = str(SETTINGS.get("spectral") or "off")
    if sp in ("on", "speed") and caps.get("spectral") and not image:
        why = ("长视频分窗口" if windowed else
               "续写" if has("extend") else "只配音" if has("dub") else
               "引导方式 / SLG" if has("guidance", "slg") else
               "局部重绘" if has("canvas", "mask", "facefix") or any(re.fullmatch(r"denoise=0?\.\d+", str(o)) for o in opts) else
               "ControlNet" if has("controlnet") else "latent 二采" if has("latent-upscaler") else
               "Viggle Remake" if "remake=on" in opts or any(re.fullmatch(r"keyframe-until=0*\.?0*[1-9].*", str(o)) for o in opts) else
               f"{sampler} 采样器" if sampler not in SPECTRAL_SAMPLERS else "")
        if why:
            log(f"Spectral 提速：这次是{why}，tela 不支持一起用，这条不开")
        else:
            opts.append(f"spectral={sp}")
            log(f"Spectral 提速：{'speed（参考图和参考视频也一起缩）' if sp == 'speed' else 'on'}")
    if SETTINGS.get("step_cache") == "liteca" and caps.get("liteca") and not image:
        steps = req_steps(req) or 0
        why = ("长视频分窗口" if windowed else "ControlNet" if has("controlnet") else
               f"{sampler} 采样器" if sampler not in LITECA_SAMPLERS else
               f"只有 {steps} 步（10 步以上才有用）" if steps < 10 else "")
        if why:
            log(f"LiteCa 步数缓存：这次是{why}，不开")
        else:
            opts.append("step-cache=liteca")
            log(f"LiteCa 步数缓存：开（{steps} 步）")
    if opts or req.get("options"):
        req["options"] = opts
    if SETTINGS.get("video_codec") == "nvenc" and caps.get("nvenc") and not image and not job.get("cut"):
        req["video_codec"], req["video_preset"] = "auto", "p4"     # auto：显卡编码不可用时 tela 自己退回 libx264


def req_steps(req):
    """这次采样几步：knots 有几个点就是几步减一；没写就看 steps；都没有返回 None（tela 默认）。"""
    for o in req.get("options") or []:
        if str(o).startswith("knots="):
            return max(1, len(str(o)[6:].split(",")) - 1)
    try:
        return int(req.get("steps")) or None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- HTTP

def safe_file(path_str):
    try:
        p = Path(from_rel_path(str(path_str or ""))).resolve()
    except Exception:
        return None
    for base in (INPUTS.resolve(), OUTPUTS.resolve(), CACHE.resolve()):
        if base in p.parents:
            return p if p.is_file() else None
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "telaWebUI/2.0"

    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def read_json(self):
        try:
            return json.loads(self.read_body().decode("utf-8") or "{}")
        except Exception:
            return {}

    def send_file(self, p: Path, download=False):
        size = p.stat().st_size
        ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        if p.suffix == ".js":
            ctype = "text/javascript; charset=utf-8"
        elif p.suffix in (".css", ".html"):
            ctype += "; charset=utf-8"
        rng = self.headers.get("Range")
        start, end, code = 0, size - 1, 200
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                    if m.group(2):
                        end = min(int(m.group(2)), size - 1)
                elif m.group(2):
                    start = max(0, size - int(m.group(2)))
                code = 206
        if start > end:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.end_headers()
            return
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if p.parent == STATIC or STATIC in p.parents:
            self.send_header("Cache-Control", "no-store")
        if download:
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(p.name))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with open(p, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            pass

    # --------------------------------------------------------- GET
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path, q = u.path, urllib.parse.parse_qs(u.query)
        if path in ("/", "/index.html"):
            return self.send_file(STATIC / "index.html")
        if path.startswith("/static/"):
            p = (STATIC / urllib.parse.unquote(path[len("/static/"):])).resolve()
            if STATIC.resolve() in p.parents and p.is_file():
                return self.send_file(p)
            return self.send_json({"ok": False, "error": "not found"}, 404)
        if path == "/file":
            p = safe_file(q.get("path", [""])[0])
            if p:
                return self.send_file(p, download=q.get("dl", ["0"])[0] == "1")
            return self.send_json({"ok": False, "error": "not found"}, 404)
        if path == "/api/config":
            return self.send_json({"ok": True, "models_dir": str(models_dir()), **scan_models(), "model_links": MODEL_LINKS, "lora_links": LORA_LINKS})
        if path == "/api/depth":
            return self.send_json({"ok": True, **depth_info()})
        if path == "/api/announce":
            return self.send_json({"ok": True, "items": announcements()})
        if path == "/api/skills":
            import skills_install
            return self.send_json({"ok": True, "skills": skills_install.status()})
        if path == "/api/skills/logo":
            import skills_install
            p = skills_install.logo(q.get("id", [""])[0], DATA / "client-logos")
            return self.send_file(p) if p else self.send_json({"ok": False, "error": "没找到图标"}, 404)
        if path == "/api/skills/zip":
            import skills_install
            try:
                sk, data = skills_install.package(q.get("id", [""])[0])
            except ValueError as e:
                return self.send_json({"ok": False, "error": str(e)}, 404)
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(f"{sk['id']}{'-' + sk['version'] if sk['version'] else ''}.zip"))
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/api/settings":
            return self.send_json({"ok": True, "settings": SETTINGS, "version": app_version(),
                                   "own_models": str(OWN_MODELS), "own_tela": str(OWN_TELA), "cache_default": str(default_tela_cache()), "gpus": GPUS, "auto_vram": auto_vram_budget(), "engine": engine_info(), "mcp": {"python": str(Path(sys.executable).resolve()), "script": str(Path(__file__).resolve().parent / "mcp_server.py")}, "text_encoders": text_encoders(), "te_default": TE_NAME, "vae": vae_info(), "depth": depth_info(), "model_links": MODEL_LINKS,
                                   "models_ok": (models_dir() / "diffusion_models").is_dir(), "models_note": models_note(), "taeh3": taeh3_file(),
                                   "home": str(ROOT.parent), "host": os.environ.get("TELA_STUDIO_HOST", "")})
        if path == "/api/refmods":
            return self.send_json({"ok": True, "refmods": list_refmods(), "dir": str(refmod_dir())})
        if path == "/api/cache":
            return self.send_json(cache_report())
        if path == "/api/busy":
            return self.send_json({"ok": True, "busy": bool(CURRENT["job"] or QUEUE)})
        if path == "/api/update":
            return self.send_json(UPDATER.snapshot())
        if path == "/api/resumes":
            return self.send_json({"ok": True, "items": [
                {k: v for k, v in it.items() if k != "job_spec"} for it in list_resumes()
            ]})
        if path == "/api/preprocess/status":
            import video_preprocess
            with PREPROCESS_LOCK:
                job_snap = dict(PREPROCESS_JOB) if PREPROCESS_JOB else None
                dl_snap = dict(PREPROCESS_DL) if PREPROCESS_DL else None
            return self.send_json({
                "ok": True,
                **video_preprocess.model_status(models_dir(), SETTINGS.get("depth_model")),
                "device": video_preprocess.device_info(_preprocess_cuda_dirs()),
                "job": job_snap,
                "download": dl_snap,
            })
        if path == "/api/cuts/split_status":
            with CUTSPLIT_LOCK:
                snap = dict(CUTSPLIT_JOB) if CUTSPLIT_JOB else None
            return self.send_json({"ok": True, "job": snap})
        if path == "/api/status":
            return self.send_json(self.status())
        if path == "/api/preview":
            return self.job_preview(q.get("id", [""])[0], q.get("have", [""])[0])
        if path == "/api/jobs/preview":
            jid = q.get("id", [""])[0]
            cur = CURRENT["job"]
            pp = cur.get("preview_path") if (cur and cur.get("id") == jid) else None
            if not pp and re.fullmatch(r"[0-9a-f]{10,64}", jid):
                cand = CACHE / f"preview_{jid[:10]}.png"
                if cand.is_file():
                    pp = str(cand)
            if pp and Path(pp).is_file():
                p = Path(pp)
                data = p.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return
            return self.send_json({"ok": False, "error": "no preview yet"}, 404)
        if path == "/api/log":
            return self.send_json({"ok": True, "lines": list(TELA.log)[-300:]})
        if path == "/api/agent/next":
            # 界面来取 AI 的操作：最多等 20 秒；顺便记下界面还开着
            with AGENT["cv"]:
                AGENT["seen"] = time.time()
                end = time.time() + 20
                while not AGENT["q"] and time.time() < end:
                    AGENT["cv"].wait(end - time.time())
                    AGENT["seen"] = time.time()
                cmd = AGENT["q"].popleft() if AGENT["q"] else None
            return self.send_json({"ok": True, "cmd": cmd})
        if path == "/api/agent/ping":
            return self.send_json({"ok": True, "ui": time.time() - AGENT["seen"] < 30, "version": app_version(), "port": int(SETTINGS["webui_port"])})
        if path == "/api/history":
            with HIST_LOCK:
                items = list(HISTORY[:500])
            return self.send_json({"ok": True, "items": items})
        if path == "/api/inputs":
            with IDX_LOCK:
                items = [v for v in INDEX.values() if not v.get("hidden") and Path(v["path"]).is_file()]
            items.sort(key=lambda x: x.get("created", 0), reverse=True)
            return self.send_json({"ok": True, "items": items[:400], "trash": sum(1 for f in TRASH.iterdir() if f.is_file()) if TRASH.is_dir() else 0})
        if path == "/api/inputs/trash":
            with IDX_LOCK:
                items = [v for v in TRASH_IDX.values() if Path(v["path"]).is_file()]
                known = {Path(v["path"]).name for v in items}
            if TRASH.is_dir():                           # 回收站里有、但记录丢了的文件，也列出来
                items += [{"path": str(f), "name": f.name, "kind": kind_of(f.name), "meta": {}, "poster": None, "trashed": f.stat().st_mtime}
                          for f in TRASH.iterdir() if f.is_file() and f.name not in known]
            items.sort(key=lambda x: x.get("trashed", 0), reverse=True)
            return self.send_json({"ok": True, "items": items})
        return self.send_json({"ok": False, "error": "not found"}, 404)

    def job_preview(self, jid, have):
        """转发 tela 0.5.26 原生分步 PNG 预览（或兼容旧版 MP4 预览）。204=暂无新步；404=未开启预览。"""
        cur = CURRENT["job"]
        if not tela_caps().get("preview") or SETTINGS.get("sample_preview", "on") == "off":
            return self.send_json({"ok": False, "error": "采样预览没开"}, 404)
        vid = cur.get("tela_video_id") if cur and cur.get("id") == jid else None
        data, ctype, step, steps, seq, kind = None, "image/png", "", "", "", "png"
        if vid:
            code, hdrs, raw = TELA.get_bytes(f"/v1/videos/{vid}/preview", timeout=15)
            if code == 200 and raw:
                ctype = (hdrs.get("content-type") or "image/png").split(";", 1)[0].strip().lower()
                step = hdrs.get("x-tela-preview-step") or hdrs.get("x-preview-step") or ""
                steps = hdrs.get("x-tela-preview-steps") or hdrs.get("x-preview-steps") or ""
                seq = hdrs.get("x-tela-preview-seq") or hdrs.get("x-preview-seq") or step
                kind = hdrs.get("x-preview-kind") or ("png" if ctype.startswith("image/") else "neural")
                token = seq or step
                if token and token != have:
                    data = raw
        if not data and cur and cur.get("id") == jid:
            pp = cur.get("preview_path")
            cseq = str(cur.get("preview_seq") or "")
            if pp and Path(pp).is_file() and cseq and cseq != have:
                data = Path(pp).read_bytes()
                ctype, kind = "image/png", "png"
                step = str(cur.get("preview_step") or "")
                steps = str(cur.get("preview_steps") or "")
                seq = cseq
        if not data:
            self.send_response(204)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Step", step)
        self.send_header("X-Steps", steps)
        self.send_header("X-Seq", seq)
        self.send_header("X-Kind", kind)
        self.end_headers()
        self.wfile.write(data)

    def status(self):
        if TELA.alive() and TELA.state == "ready" and not CURRENT["job"]:
            TELA.fetch_health()
        if TELA.state in ("ready", "starting") and not TELA.alive():
            zh, raw = tela_errors.explain_tail(list(TELA.log)[-8:])
            TELA.state, TELA.error = "error", "tela 自己退出了。" + (zh if raw and "还不认识" not in zh else "最常见的原因是显存或系统内存不够；具体看「日志」的最后几行")
        cur = CURRENT["job"]
        brief = None
        if cur:
            brief = job_brief(cur)
            lines = list(TELA.log)
            if cur.get("render_started"):
                new = TELA.log_seq - cur.get("log_start", TELA.log_seq)
                if new > 0:
                    seen = lines[-min(new, len(lines)):]
                    cur["stage"] = stage_from_log(seen, cur.get("stage", "编码"))
                    cur["enc"] = enc_detail(seen)
                    w = win_from_log(seen)
                    if w:
                        old = cur.get("win") or {}
                        if w.get("frac") != old.get("frac") or w.get("n") != old.get("n") or w.get("w") != old.get("w") or w.get("s") != old.get("s"):
                            cur["win_t"] = time.time()
                        cur["win"] = w
                        if w.get("phase") and cur["stage"] in ("编码", "准备"):
                            cur["stage"] = "采样"
                p = cur.get("tela_pct")
                if p is not None and cur["stage"] in ("准备", "编码", "采样"):
                    cur["stage"] = "解码" if p >= 86 else "采样" if p >= 18 else cur["stage"]
                brief["stage"] = cur["stage"]
                brief["tela_pct"] = p
                e = cur.get("enc") or {}
                brief["enc_sub"] = e.get("sub") if cur["stage"] == "编码" else None
                brief["slow"] = e.get("slow")
                brief["win"] = dict(cur["win"], age=round(time.time() - cur.get("win_t", time.time()), 2)) if cur.get("win") else None
            brief["last_log"] = lines[-1] if lines else ""
            brief["calib"] = calib_running(lines[-80:])
        with QUEUE_LOCK:
            queued = [job_brief(j) for j in QUEUE]
        prof = TELA.profile
        return {
            "ok": True,
            "tela": {"state": TELA.state, "error": TELA.error, "health": TELA.health,
                     "multi_audio": tela_caps()["multi_audio"], "new": tela_caps()["new"],
                     "async_preview": tela_caps()["async_preview"],
                     "refmod_present": tela_caps()["refmod_present"],
                     "allow_local_paths": tela_caps()["allow_local_paths"],
                     "window_checkpoint": tela_caps()["window_checkpoint"],
                     "preview_on": SETTINGS.get("sample_preview", "on") != "off",
                     "caps": {k: v for k, v in tela_caps().items() if k not in ("legacy_flag",)}, "driver": GPU.get("driver") or "",
                     "checkpoint": Path(prof[0]).name if prof else "",
                     "loras": [f"{Path(a).stem}:{b}" + (f":{c}" if c else "") for a, b, c in prof[1]] if prof else [],
                     "uptime": round(time.time() - TELA.started_at) if TELA.alive() else 0},
            "gpu": GPU, "sys": SYS, "current": brief, "queue": queued,
        }

    # --------------------------------------------------------- POST
    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        h = getattr(self, "post_" + path.strip("/").replace("/", "_"), None)
        if not h:
            return self.send_json({"ok": False, "error": "not found"}, 404)
        try:
            return h()
        except Exception as e:
            return self.send_json({"ok": False, "error": str(e)}, 500)

    def post_api_upload(self):
        name = urllib.parse.unquote(self.headers.get("X-Filename") or "file.bin")
        ext = Path(name).suffix.lower() or ".bin"
        data = self.read_body()
        if not data:
            return self.send_json({"ok": False, "error": "空文件"}, 400)
        same = find_same_input(data, kind_of(name))
        if same:                                          # 一模一样的文件传过了：直接用那一份，不再多存
            same["created"] = time.time()
            save_index()
            log(f"上传的 {name} 和素材库里的 {same.get('name')} 一模一样，直接用那一份")
            return self.send_json({"ok": True, **same, "dup": True})
        p = INPUTS / f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}{ext}"
        p.write_bytes(data)
        item = register_input(p, name, kind_of(name))
        item["sha"] = hashlib.sha256(data).hexdigest()
        save_index()
        return self.send_json({"ok": True, **item})

    def post_api_cache_image(self):
        """保存临时编辑生成的图片（遮罩 / 扩图）到 cache/ 目录，不污染素材库 inputs/。"""
        name = urllib.parse.unquote(self.headers.get("X-Filename") or "edit.png")
        ext = Path(name).suffix.lower()
        if ext not in (".png", ".jpg", ".jpeg", ".webp"):
            ext = ".png"
        data = self.read_body()
        if not data:
            return self.send_json({"ok": False, "error": "空文件"}, 400)
        CACHE.mkdir(parents=True, exist_ok=True)
        p = CACHE / f"edit_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}{ext}"
        p.write_bytes(data)
        meta = probe(p) or {}
        if not (meta.get("width") and meta.get("height")) and data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
            import struct
            w, h = struct.unpack(">II", data[16:24])
            meta["width"], meta["height"] = w, h
        item = {
            "path": str(p), "name": name, "kind": "image", "meta": meta,
            "poster": None, "strip": None, "origin": "cache", "created": time.time(),
        }
        return self.send_json({"ok": True, **item})

    def post_api_cuts(self):
        """找参考视频里的硬切点，界面上按镜头选截取片段。"""
        body = self.read_json()
        src = safe_file(body.get("path", ""))
        if not src or kind_of(src.name) != "video":
            return self.send_json({"ok": False, "error": "视频不存在"}, 404)
        dur = float((probe(src) or {}).get("duration") or 0)
        cuts = detect_cuts(src, dur, float(body.get("threshold") or 0.3))
        return self.send_json({"ok": True, "cuts": cuts, "duration": dur})

    def post_api_cuts_split(self):
        """按自动切镜片段把长视频批量切分为多段素材，直接入库到 inputs/，不占用 H3 任务队列。"""
        body = self.read_json()
        src = safe_file(body.get("path", ""))
        if not src or kind_of(src.name) != "video":
            return self.send_json({"ok": False, "error": "视频不存在"}, 404)
        raw_segs = body.get("segments") or []
        segs = []
        for i, seg in enumerate(raw_segs):
            try:
                s = max(0.0, float(seg.get("start", 0)))
                e = float(seg.get("end", 0))
            except (TypeError, ValueError):
                continue
            if e - s >= 0.25:
                segs.append({"start": s, "end": e, "idx": int(seg.get("idx", i + 1))})
        if not segs:
            return self.send_json({"ok": False, "error": "没有可导出的有效片段"}, 400)
        with CUTSPLIT_LOCK:
            if CUTSPLIT_JOB and CUTSPLIT_JOB.get("state") == "running":
                return self.send_json({"ok": False, "error": "已有切镜导出任务正在运行，请等待完成或先取消"}, 409)
            jid = uuid.uuid4().hex[:8]
            CUTSPLIT_JOB.clear()
            CUTSPLIT_JOB.update({
                "id": jid, "state": "running", "src": str(src), "src_name": src.stem,
                "done": 0, "total": len(segs), "message": f"准备切分 {len(segs)} 段素材…",
                "cancel": False, "error": "", "assets": [],
            })

        def _worker():
            out_assets = []
            t0 = time.time()
            try:
                base_stem = re.sub(r'[\\/:*?"<>|]+', '_', src.stem)[:40]
                for k, seg in enumerate(segs, 1):
                    with CUTSPLIT_LOCK:
                        if CUTSPLIT_JOB.get("cancel"):
                            raise RuntimeError("已取消切分")
                        CUTSPLIT_JOB.update({"done": k - 1, "message": f"正在导出第 {k}/{len(segs)} 段（{seg['start']:.1f}s - {seg['end']:.1f}s）…"})
                    dur = max(0.25, seg["end"] - seg["start"])
                    out_name = f"cut_{time.strftime('%Y%m%d_%H%M%S')}_{jid}_{seg['idx']:02d}.mp4"
                    out_path = INPUTS / out_name
                    cmd = [
                        "ffmpeg", "-y", "-v", "error",
                        "-ss", f"{seg['start']:.3f}", "-t", f"{dur:.3f}", "-i", str(src),
                        "-c:v", "libx264", "-crf", "16", "-preset", "fast", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-b:a", "192k", str(out_path),
                    ]
                    r = run(cmd, timeout=600)
                    if not out_path.is_file():
                        raise RuntimeError(f"第 {k} 段切分失败：" + r.stderr.decode("utf-8", "replace")[-180:])
                    seg_prefix = "分段" if body.get("prefix") == "分段" else "镜头"
                    disp = f"{base_stem}_{seg_prefix}{seg['idx']:02d}_{seg['start']:.1f}-{seg['end']:.1f}s.mp4"
                    asset = register_input(out_path, disp, "video", origin="scene_cut")
                    out_assets.append(asset)
                    with CUTSPLIT_LOCK:
                        CUTSPLIT_JOB.update({"done": k, "assets": list(out_assets)})
                with CUTSPLIT_LOCK:
                    CUTSPLIT_JOB.update({
                        "state": "done", "done": len(segs),
                        "message": f"已导出 {len(out_assets)} 段素材到素材库（用时 {time.time() - t0:.1f} 秒）",
                        "assets": out_assets,
                    })
            except Exception as e:
                with CUTSPLIT_LOCK:
                    st_name = "cancelled" if CUTSPLIT_JOB.get("cancel") else "error"
                    CUTSPLIT_JOB.update({"state": st_name, "error": str(e), "message": str(e), "assets": out_assets})

        threading.Thread(target=_worker, daemon=True).start()
        return self.send_json({"ok": True, "id": jid, "total": len(segs)})

    def post_api_cuts_split_cancel(self):
        with CUTSPLIT_LOCK:
            if CUTSPLIT_JOB and CUTSPLIT_JOB.get("state") == "running":
                CUTSPLIT_JOB["cancel"] = True
        return self.send_json({"ok": True})

    def post_api_inputs_clear(self):
        """清理素材：把 inputs 里的这份副本挪进工作台自己的回收站，素材库里不再显示。不删文件。"""
        n = 0
        TRASH.mkdir(parents=True, exist_ok=True)
        for x in (self.read_json().get("paths") or []):
            p = INPUTS / Path(str(x)).name                # 只认 inputs 文件夹里的文件名，别处的路径一律不动
            if not p.is_file():
                continue
            try:
                os.replace(p, TRASH / p.name)
            except OSError as e:
                log(f"清理素材：{p.name} 没能移进回收站（{e.strerror or e}）")
                continue
            with IDX_LOCK:
                item = INDEX.pop(p.name, None) or {"name": p.name, "kind": kind_of(p.name), "meta": {}, "poster": None}
                TRASH_IDX[p.name] = dict(item, path=str(TRASH / p.name), trashed=time.time())
            n += 1
        save_index()
        save_trash()
        return self.send_json({"ok": True, "cleared": n})

    def post_api_inputs_restore(self):
        """从回收站还原到素材库。"""
        n = 0
        for x in (self.read_json().get("paths") or []):
            name = Path(str(x)).name
            src = TRASH / name
            if not src.is_file() or (INPUTS / name).exists():
                continue
            try:
                os.replace(src, INPUTS / name)
            except OSError as e:
                log(f"还原素材：{name} 失败（{e.strerror or e}）")
                continue
            with IDX_LOCK:
                item = TRASH_IDX.pop(name, None)
                if item:
                    item.pop("trashed", None)
                    INDEX[name] = dict(item, path=str(INPUTS / name))
            if not item:
                register_input(INPUTS / name, name, kind_of(name), origin="scan")
            n += 1
        save_index()
        save_trash()
        return self.send_json({"ok": True, "restored": n})

    def post_api_inputs_purge(self):
        """回收站里彻底删除。只删 inputs/_trash 里的文件，删了找不回来。"""
        n = 0
        for x in (self.read_json().get("paths") or []):
            name = Path(str(x)).name
            f = TRASH / name
            try:
                if f.is_file():
                    f.unlink()
                    n += 1
            except OSError as e:
                log(f"彻底删除：{name} 失败（{e.strerror or e}）")
                continue
            with IDX_LOCK:
                TRASH_IDX.pop(name, None)
        save_trash()
        return self.send_json({"ok": True, "deleted": n})

    def post_api_inputs_delete(self):
        p = safe_file(self.read_json().get("path", ""))
        if not p:
            return self.send_json({"ok": False, "error": "文件不存在"}, 404)
        with IDX_LOCK:
            INDEX.pop(p.name, None)
        save_index()
        recycle(p)
        return self.send_json({"ok": True})

    def post_api_frame(self):
        """从视频截一帧做成图片素材。at = first | last | 秒数"""
        body = self.read_json()
        src = safe_file(body.get("path", ""))
        if not src:
            return self.send_json({"ok": False, "error": "视频不存在"}, 404)
        at = body.get("at", "last")
        out = INPUTS / f"frame_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}.png"
        if at == "last":
            run(["ffmpeg", "-y", "-v", "error", "-sseof", "-0.25", "-i", str(src), "-update", "1", "-q:v", "1", str(out)])
        else:
            ss = "0" if at == "first" else f"{float(at):.3f}"
            run(["ffmpeg", "-y", "-v", "error", "-ss", ss, "-i", str(src), "-frames:v", "1", str(out)])
        if not out.exists():
            return self.send_json({"ok": False, "error": "截帧失败"}, 500)
        label = {"first": "首帧", "last": "末帧"}.get(at, f"{float(at):.1f}s")
        return self.send_json({"ok": True, **register_input(out, f"{label} · {src.name}", "image", origin="frame")})

    def post_api_strip(self):
        """为任意已有视频（如历史成片）按需生成时间轴缩略胶片条，避免轨道黑屏。"""
        body = self.read_json()
        src = safe_file(body.get("path", ""))
        if not src or kind_of(str(src)) != "video":
            return self.send_json({"ok": False, "error": "视频不存在"}, 404)
        dur = float((probe(src) or {}).get("duration") or 0)
        strip = make_strip(src, dur)
        return self.send_json({"ok": bool(strip), "strip": strip})

    def post_api_serve_start(self):
        body = self.read_json()
        ck = body.get("checkpoint")
        if not ck or not Path(ck).is_file():
            return self.send_json({"ok": False, "error": "主模型文件不存在"}, 400)
        if CURRENT["job"]:
            return self.send_json({"ok": False, "error": "有任务正在运行"}, 409)
        threading.Thread(target=TELA.start, args=(ck, body.get("loras") or []), daemon=True).start()
        return self.send_json({"ok": True})

    def post_api_serve_stop(self):
        cur = CURRENT["job"]
        if cur:
            cur["cancel"] = True
        TELA.stop()
        return self.send_json({"ok": True})

    def post_api_release(self):
        """一键释放。mode=all：停掉 tela（显存和它占的内存都放掉）+ 整理系统内存；mode=vram：只让 tela 把显存腾出来。"""
        mode = self.read_json().get("mode") or "all"
        if CURRENT["job"]:
            return self.send_json({"ok": False, "error": "有任务正在生成，等它跑完或先取消"}, 409)
        v0, r0 = GPU.get("mem_used"), (_ram()[0] if os.name == "nt" else None)
        try:
            import video_preprocess
            video_preprocess.release_sessions()
        except Exception:
            pass
        if mode == "vram":
            if not TELA.alive():
                return self.send_json({"ok": False, "error": "tela 没有运行，显存不是它占的"}, 400)
            res = TELA.post("/free", {}, timeout=60)
            if not res.get("ok"):
                return self.send_json({"ok": False, "error": tela_errors.explain(res.get("error"))[0] or "tela 没有释放成功"}, 500)
        else:
            TELA.stop()
            try:
                if os.name == "nt":
                    trim_memory()
            except Exception as e:
                log(f"整理内存时出错：{e}")
        time.sleep(2.5)                                          # 等显存和内存的读数更新
        v1, r1 = GPU.get("mem_used"), (_ram()[0] if os.name == "nt" else None)
        parts = []
        if v0 is not None and v1 is not None:
            parts.append(f"显存 {max(0, v0 - v1) / 1024:.1f} GB")
        if mode != "vram" and r0 is not None and r1 is not None:
            parts.append(f"内存 {max(0, r0 - r1) / 1024:.1f} GB")
        msg = "已释放：" + "，".join(parts) if parts else "已释放"
        log(("一键释放显存和内存 · " if mode != "vram" else "释放显存 · ") + msg)
        return self.send_json({"ok": True, "message": msg})

    def post_api_free(self):
        if not TELA.alive():
            return self.send_json({"ok": False, "error": "tela 没有运行"}, 400)
        if CURRENT["job"]:
            return self.send_json({"ok": False, "error": "有任务正在运行"}, 409)
        return self.send_json(TELA.post("/free", {}, timeout=60))

    def post_api_agent_result(self):
        body = self.read_json()
        with AGENT["cv"]:
            AGENT["seen"] = time.time()
            if body.get("id"):
                AGENT["res"][body["id"]] = {"ok": bool(body.get("ok")), **({"data": body.get("data")} if body.get("ok") else {"error": str(body.get("error") or "界面执行失败")})}
                AGENT["cv"].notify_all()
        return self.send_json({"ok": True})

    def post_api_agent_ui(self):
        body = self.read_json()
        if not body.get("action"):
            return self.send_json({"ok": False, "error": "缺少 action"}, 400)
        return self.send_json(agent_ui(str(body["action"]), body.get("args") or {}, body.get("timeout") or 60))

    def _enqueue_job_body(self, body, resume_id=None, resume_meta=None):
        body = absolutize_paths(body) if isinstance(body, dict) else {}
        tab, req, prof = body.get("tab"), body.get("request") or {}, body.get("profile") or {}
        if tab not in ("ref", "fl", "t2v", "repair", "stitch", "img"):
            return None, ("未知页面", 400)
        if not (req.get("prompt") or "").strip():
            return None, ("提示词不能为空", 400)
        if not prof.get("checkpoint") or not Path(prof["checkpoint"]).is_file():
            return None, ("主模型文件不存在", 400)
        for p in list(req.get("refs") or []) + [req.get("first_frame"), req.get("last_frame")]:
            if p and not Path(ref_base(p)).is_file():
                return None, (f"素材不存在：{Path(ref_base(p)).name}", 400)
        trim_spec = body.get("trim")
        cut_spec = body.get("cut")
        repair_spec = None
        repair_in = body.get("repair") if isinstance(body.get("repair"), dict) else None
        if repair_in:
            if not tela_caps()["new"]:
                return None, ("当前 tela 内核不支持局部夹心重绘（需要支持 canvas/mask 的新版引擎）", 400)
            src_out = str(repair_in.get("src_out") or "").strip()
            if not src_out or not Path(src_out).is_file() or kind_of(src_out) != "video":
                return None, ("待修补视频文件不存在或不是视频", 400)
            meta = probe(src_out)
            orig_dur = float(meta.get("duration") or 0)
            w, h = int(meta.get("width") or 0), int(meta.get("height") or 0)
            if orig_dur < 0.5 or not w or not h:
                return None, ("读不到待修补视频的时长或尺寸", 400)
            try:
                pad = max(0.3, min(4.0, float(repair_in.get("pad") if repair_in.get("pad") is not None else 1.5)))
                denoise = max(0.2, min(1.0, float(repair_in.get("denoise") if repair_in.get("denoise") is not None else 1.0)))
                raw_segs = repair_in.get("segments")
                if not isinstance(raw_segs, list) or not raw_segs:
                    raw_segs = [{"start": repair_in.get("start") or 0, "end": repair_in.get("end") or orig_dur}]
                segs = _build_repair_segments(orig_dur, raw_segs, pad)
            except (TypeError, ValueError, RuntimeError) as e:
                return None, (str(e), 400)
            first = segs[0]
            req = dict(req)
            req["frames"] = first["total_f"]
            req["size"] = f"{w - w % 2}x{h - h % 2}"
            req["audio"] = "none"
            ref_vid = str(repair_in.get("ref_video") or "").strip()
            if not ref_vid and isinstance(trim_spec, dict) and trim_spec.get("path"):
                ref_vid = str(trim_spec["path"])
            if ref_vid and not Path(ref_vid).is_file():
                ref_vid = ""
            if req.get("refs"):
                req["refs"] = [r for r in req["refs"] if kind_of(ref_base(r)) != "video"]
            trim_spec = None
            cut_spec = None
            repair_spec = {
                "src_out": src_out,
                "orig_dur": orig_dur,
                "start": first["start"],
                "end": first["end"],
                "clip_start": first["clip_start"],
                "clip_end": first["clip_end"],
                "lead_f": first["lead_f"],
                "bad_f": first["bad_f"],
                "tail_f": first["tail_f"],
                "total_f": sum(x["total_f"] for x in segs),
                "segments": segs,
                "count": len(segs),
                "pad": pad,
                "width": w - w % 2,
                "height": h - h % 2,
                "denoise": denoise,
                "ref_video": ref_vid,
                "ref_offset": float(repair_in.get("ref_offset") or 0.0),
                "use_ref_canvas": bool(repair_in.get("use_ref_canvas")),
            }
        stitch_spec = None
        stitch_in = body.get("stitch") if isinstance(body.get("stitch"), dict) else None
        if stitch_in:
            if not tela_caps()["new"]:
                return None, ("当前 tela 内核不支持视频拼接重绘（需要支持 canvas/mask 的新版引擎）", 400)
            va = str(stitch_in.get("video_a") or "").strip()
            vb = str(stitch_in.get("video_b") or "").strip()
            if not va or not Path(va).is_file() or kind_of(va) != "video":
                return None, ("前段视频（视频 1）不存在或不是视频", 400)
            if not vb or not Path(vb).is_file() or kind_of(vb) != "video":
                return None, ("后段视频（视频 2）不存在或不是视频", 400)
            ma, mb = probe(va), probe(vb)
            dur_a, dur_b = float(ma.get("duration") or 0), float(mb.get("duration") or 0)
            w, h = int(ma.get("width") or 0), int(ma.get("height") or 0)
            if dur_a < 0.5 or dur_b < 0.5 or not w or not h:
                return None, ("读不到两段待拼接视频的时长或尺寸", 400)
            try:
                seam = max(0.3, min(4.0, float(stitch_in.get("seam") if stitch_in.get("seam") is not None else 1.5)))
                pad = max(0.3, min(3.0, float(stitch_in.get("pad") if stitch_in.get("pad") is not None else 1.0)))
                denoise = max(0.2, min(1.0, float(stitch_in.get("denoise") if stitch_in.get("denoise") is not None else 1.0)))
            except (TypeError, ValueError) as e:
                return None, (str(e), 400)
            seam_a = min(seam, max(0.2, dur_a))
            seam_b = min(seam, max(0.2, dur_b))
            dur_total = dur_a + dur_b
            seg = _build_repair_segments(dur_total, [{"start": max(0.0, dur_a - seam_a), "end": min(dur_total, dur_a + seam_b)}], pad)[0]
            req = dict(req)
            req["frames"] = seg["total_f"]
            req["size"] = f"{w - w % 2}x{h - h % 2}"
            req["audio"] = "none"
            if req.get("refs"):
                req["refs"] = [r for r in req["refs"] if kind_of(ref_base(r)) != "video"]
            trim_spec = None
            cut_spec = None
            stitch_spec = {
                "video_a": va,
                "video_b": vb,
                "dur_a": dur_a,
                "dur_b": dur_b,
                "dur_total": dur_total,
                "seam": seam,
                "seam_a": seam_a,
                "seam_b": seam_b,
                "pad": pad,
                "denoise": denoise,
                "width": w - w % 2,
                "height": h - h % 2,
                "total_f": seg["total_f"],
            }
        job = {"id": uuid.uuid4().hex, "tab": tab, "status": "queued", "request": req, "trim": trim_spec, "cut": cut_spec, "expand": bool(body.get("expand")), "looks": body.get("looks"),
               "profile": {"checkpoint": prof["checkpoint"], "loras": prof.get("loras") or []},
               "form": body.get("form"), "thumb": body.get("thumb"), "created_at": time.time(),
               "chain": body.get("chain") if isinstance(body.get("chain"), dict) else None,
               "relay": body.get("relay") if isinstance(body.get("relay"), dict) else None, "copy": bool(body.get("copy")),
               "inpaint": body.get("inpaint") if isinstance(body.get("inpaint"), dict) else None,
               "repair": repair_spec,
               "stitch": stitch_spec,
               "autofix": bool(body.get("autofix")),
               "refmods": [x for x in (body.get("refmods") or []) if isinstance(x, dict) and x.get("name")][:8],
               "blur": body.get("blur") if str(body.get("blur") or "") in ("auto", "1", "2", "3", "4", "5") else None,
               "extras": body.get("extras") if isinstance(body.get("extras"), dict) else None}
        if resume_id:
            job["resume_id"] = resume_id
        if resume_meta:
            job["_resume_phase"] = resume_meta.get("phase") or "seq"
            job["_resume_done_win"] = int(resume_meta.get("done_win") or 0)
            job["_resume_total_win"] = int(resume_meta.get("total_win") or 0)
            job["_resume_done_step"] = int(resume_meta.get("done_step") or 0)
            job["_resume_total_step"] = int(resume_meta.get("total_step") or 0)
        with QUEUE_LOCK:
            QUEUE.append(job)
            QUEUE_LOCK.notify()
            n = len(QUEUE) + (1 if CURRENT["job"] else 0)
        log(f"收到任务 {job['id'][:6]}" + (f"，排在第 {n} 个" if n > 1 else ""))
        return job["id"], None

    def post_api_jobs(self):
        jid, err = self._enqueue_job_body(self.read_json())
        if err:
            return self.send_json({"ok": False, "error": err[0]}, err[1])
        return self.send_json({"ok": True, "id": jid})

    def post_api_resumes_continue(self):
        rid = str(self.read_json().get("id") or "")
        rec = next((x for x in list_resumes() if x.get("id") == rid), None)
        if not rec:
            return self.send_json({"ok": False, "error": "断点记录不存在或缓存文件已清理"}, 404)
        spec = rec.get("job_spec")
        if not isinstance(spec, dict):
            return self.send_json({"ok": False, "error": "断点记录不完整，无法续传"}, 400)
        jid, err = self._enqueue_job_body(spec, resume_id=rid, resume_meta=rec)
        if err:
            return self.send_json({"ok": False, "error": err[0]}, err[1])
        log(f"断点续传：{rid[:6]} -> 任务 {jid[:6]}")
        return self.send_json({"ok": True, "id": jid})

    def post_api_resumes_delete(self):
        rid = str(self.read_json().get("id") or "")
        removed = remove_resume(rid, unlink_file=True)
        return self.send_json({"ok": True, "removed": removed})

    def post_api_blur_preview(self):
        """预览：参考视频的这一段做完脸部模糊是什么样，哪些时间段没找到脸。"""
        body = self.read_json()
        p = safe_file(body.get("path", ""))
        if not p:
            return self.send_json({"ok": False, "error": "参考视频不存在"}, 404)
        if CURRENT["job"] and (CURRENT["job"].get("stage") in ("截取视频", "脸部模糊")):
            return self.send_json({"ok": False, "error": "正在给任务处理参考视频，等它过了这一步再预览"}, 409)
        jid = uuid.uuid4().hex
        try:
            clip = trim_video(p, float(body.get("start") or 0), float(body.get("end") or 0), jid)
            out, st = blur_ref(clip, body.get("setting") or "auto", jid)
        except Exception as e:
            return self.send_json({"ok": False, "error": str(e)}, 500)
        return self.send_json({"ok": True, "path": out, "stats": st})

    def post_api_preprocess_download(self):
        import video_preprocess
        body = self.read_json()
        key = str(body.get("key") or "all")
        with PREPROCESS_LOCK:
            if PREPROCESS_DL and PREPROCESS_DL.get("state") == "running":
                return self.send_json({"ok": False, "error": "正在下载预处理模型，请稍候"}, 409)
            PREPROCESS_DL.clear()
            PREPROCESS_DL.update({"state": "running", "key": key, "model": "", "got": 0, "total": 0, "error": ""})

        def _worker():
            try:
                def on_prog(k, name, got, total):
                    with PREPROCESS_LOCK:
                        PREPROCESS_DL.update({"key": k, "model": name, "got": got, "total": total})
                video_preprocess.download_model(key, progress_cb=on_prog)
                with PREPROCESS_LOCK:
                    PREPROCESS_DL.update({"state": "done"})
            except Exception as e:
                with PREPROCESS_LOCK:
                    PREPROCESS_DL.update({"state": "error", "error": str(e)})

        threading.Thread(target=_worker, daemon=True).start()
        return self.send_json({"ok": True})

    def post_api_preprocess_preview(self):
        import video_preprocess
        body = self.read_json()
        p = safe_file(body.get("path", ""))
        if not p:
            return self.send_json({"ok": False, "error": "请选择有效视频"}, 404)
        mode = str(body.get("mode") or "face_blur_landmarks")
        opts = dict(body.get("opts")) if isinstance(body.get("opts"), dict) else {}
        opts.setdefault("device_id", gpu_index())
        opts["extra_dirs"] = _preprocess_cuda_dirs()
        if mode == "face_white":
            import face_white
            dm, derr = face_white.pick_model(SETTINGS.get("depth_model"), models_dir())
            if not dm:
                return self.send_json({"ok": False, "error": derr}, 400)
            opts["depth_model"] = dm
        t_sec = float(body.get("t_sec") or 0.0)
        res = video_preprocess.run_preview_subprocess(p, mode, opts, t_sec, probe(p), CACHE)
        return self.send_json({
            "ok": True,
            "orig_url": "/file?path=" + urllib.parse.quote(res["orig"]),
            "proc_url": "/file?path=" + urllib.parse.quote(res["proc"]),
            "info": res["info"],
        })

    def post_api_preprocess_run(self):
        import video_preprocess
        body = self.read_json()
        p = safe_file(body.get("path", ""))
        if not p:
            return self.send_json({"ok": False, "error": "请选择有效视频"}, 404)
        mode = str(body.get("mode") or "face_blur_landmarks")
        opts = dict(body.get("opts")) if isinstance(body.get("opts"), dict) else {}
        opts.setdefault("device_id", gpu_index())
        opts["extra_dirs"] = _preprocess_cuda_dirs()
        if mode == "face_white":
            import face_white
            dm, derr = face_white.pick_model(SETTINGS.get("depth_model"), models_dir())
            if not dm:
                return self.send_json({"ok": False, "error": derr}, 400)
            opts["depth_model"] = dm
        with PREPROCESS_LOCK:
            if PREPROCESS_JOB and PREPROCESS_JOB.get("state") == "running":
                return self.send_json({"ok": False, "error": "已有视频正在预处理，请等待完成或先取消"}, 409)
            jid = uuid.uuid4().hex[:8]
            out_name = f"prep_{mode}_{time.strftime('%Y%m%d_%H%M%S')}_{jid}.mp4"
            out_path = INPUTS / out_name
            PREPROCESS_JOB.clear()
            PREPROCESS_JOB.update({
                "id": jid, "state": "running", "mode": mode, "src": str(p), "out": str(out_path),
                "done": 0, "total": 0, "message": "准备中…", "cancel": False, "error": "", "asset": None,
            })

        def _worker():
            try:
                meta = probe(p)
                def on_prog(done, total, msg):
                    with PREPROCESS_LOCK:
                        PREPROCESS_JOB.update({"done": done, "total": total, "message": msg})
                def is_cancelled():
                    with PREPROCESS_LOCK:
                        return bool(PREPROCESS_JOB.get("cancel"))
                st = video_preprocess.run_process_subprocess(p, out_path, mode, opts, meta, progress_cb=on_prog, cancel_check=is_cancelled)
                disp = f"预处理_{mode}_{Path(p).stem}.mp4"
                asset = register_input(out_path, disp, "video", origin="preprocess")
                with PREPROCESS_LOCK:
                    avg_txt = f"，平均 {st['avg_ms']:.0f} ms/帧" if st.get("avg_ms") else ""
                    PREPROCESS_JOB.update({
                        "state": "done", "done": st.get("frames", 0), "total": st.get("frames", 0),
                        "message": f"完成（{st.get('frames', 0)} 帧，耗时 {st.get('elapsed', 0)} 秒{avg_txt}）",
                        "asset": asset, "stats": st,
                    })
            except Exception as e:
                with PREPROCESS_LOCK:
                    st_name = "cancelled" if PREPROCESS_JOB.get("cancel") else "error"
                    PREPROCESS_JOB.update({"state": st_name, "error": str(e), "message": str(e)})

        threading.Thread(target=_worker, daemon=True).start()
        return self.send_json({"ok": True, "id": jid})

    def post_api_preprocess_cancel(self):
        with PREPROCESS_LOCK:
            if PREPROCESS_JOB and PREPROCESS_JOB.get("state") == "running":
                PREPROCESS_JOB["cancel"] = True
        return self.send_json({"ok": True})

    def post_api_open_url(self):
        """用系统浏览器打开模型下载页。只开名单里的地址。"""
        url = str(self.read_json().get("url") or "")
        ann = [b["url"] for it in (ANNOUNCE["items"] or []) for b in it.get("buttons") or []]
        if url not in [u for _, u in MODEL_LINKS] + [u for L in LORA_LINKS.values() for _, u in L] + ann:
            return self.send_json({"ok": False, "error": "不在名单里的地址"}, 400)
        try:
            os.startfile(url)
        except Exception as e:
            return self.send_json({"ok": False, "error": str(e)}, 500)
        return self.send_json({"ok": True})

    def post_api_expand(self):
        """预览：这句提示词会被补齐成什么样。"""
        body = self.read_json()
        full = expand_prompt(body.get("tab"), body.get("request") or {}, body.get("looks"), refmods=body.get("refmods"))
        return self.send_json({"ok": True, "prompt": full})

    def post_api_meta(self):
        """读成片里记录的生成参数。传 path（outputs 里的文件），或者直接把文件作为请求体传上来。"""
        name = urllib.parse.unquote(self.headers.get("X-Filename") or "")
        tmp = None
        if name:
            data = self.read_body()
            tmp = CACHE / f"meta_{uuid.uuid4().hex[:8]}{Path(name).suffix.lower() or '.mp4'}"
            tmp.write_bytes(data)
            p = tmp
        else:
            p = safe_file(self.read_json().get("path", ""))
        if not p:
            return self.send_json({"ok": False, "error": "文件不存在"}, 404)
        try:
            meta = read_meta(p)
        finally:
            if tmp:
                tmp.unlink(missing_ok=True)
        if not meta:
            return self.send_json({"ok": False, "error": "这个文件里没有记录生成参数（只有这个版本之后生成的文件才有）"}, 400)
        missing = []
        for items in ((meta.get("form") or {}).get("assets") or {}).values():
            for x in items or []:
                if not Path(x.get("path", "")).is_file():
                    missing.append(x.get("name") or Path(x.get("path", "")).name)
        return self.send_json({"ok": True, "meta": meta, "missing": missing})

    def post_api_facefix(self):
        """给历史里的一条成片修脸：排一个 FaceFix 任务。"""
        jid = self.read_json().get("id")
        with HIST_LOCK:
            src = next((h for h in HISTORY if h.get("id") == jid), None)
        if not src:
            return self.send_json({"ok": False, "error": "找不到这条记录"}, 404)
        try:
            job = make_fix_job(src)
        except RuntimeError as e:
            return self.send_json({"ok": False, "error": str(e)}, 400)
        with QUEUE_LOCK:
            QUEUE.append(job)
            QUEUE_LOCK.notify()
            n = len(QUEUE) + (1 if CURRENT["job"] else 0)
        log(f"收到修脸任务 {job['id'][:6]}：{Path(src['out']).name}" + (f"，排在第 {n} 个" if n > 1 else ""))
        return self.send_json({"ok": True, "id": job["id"]})

    def _queue_from_history(self, maker, what):
        body = self.read_json()
        with HIST_LOCK:
            src = next((h for h in HISTORY if h.get("id") == body.get("id")), None)
        if not src:
            return self.send_json({"ok": False, "error": "找不到这条记录"}, 404)
        try:
            job = maker(src, body.get("params") or {})
        except RuntimeError as e:
            return self.send_json({"ok": False, "error": str(e)}, 400)
        with QUEUE_LOCK:
            QUEUE.append(job)
            QUEUE_LOCK.notify()
        log(f"收到{what}任务 {job['id'][:6]}：{Path(src['out']).name}")
        return self.send_json({"ok": True, "id": job["id"]})

    def post_api_extend(self):
        """给历史里的一条成片续写。"""
        return self._queue_from_history(make_extend_job, "续写")

    def post_api_dub(self):
        """给历史里的一条成片重新配音（画面不动）。"""
        return self._queue_from_history(make_dub_job, "配音")

    def _skills_do(self, fn):
        import skills_install
        b = self.read_json()
        try:
            r = getattr(skills_install, fn)(str(b.get("skill") or ""), str(b.get("client") or ""), DATA / "skill-backups")
        except ValueError as e:
            return self.send_json({"ok": False, "error": str(e)}, 400)
        except OSError as e:
            return self.send_json({"ok": False, "error": f"写不进去：{e}。把那个客户端关掉再试，或者用「下载压缩包」手动装"}, 500)
        log(("装好" if fn == "install" else "卸载") + f" Skills：{r.get('title') or r.get('skill')} → {r.get('client') or ''}" + (f"（旧的备份在 {r['backup']}）" if r.get("backup") else ""))
        return self.send_json({**r, "skills": skills_install.status()})

    def post_api_skills_install(self):
        return self._skills_do("install")

    def post_api_skills_uninstall(self):
        return self._skills_do("uninstall")

    def post_api_repair(self):
        """坏段局部夹心重绘：只重画成片中间的指定时间段并双向锚定拼回原长视频。"""
        body = self.read_json()
        jid = body.get("id")
        with HIST_LOCK:
            src = next((h for h in HISTORY if h.get("id") == jid), None)
        if not src:
            return self.send_json({"ok": False, "error": "找不到这条历史记录"}, 404)
        try:
            job = make_repair_job(src, body)
        except RuntimeError as e:
            return self.send_json({"ok": False, "error": str(e)}, 400)
        with QUEUE_LOCK:
            QUEUE.append(job)
            QUEUE_LOCK.notify()
            n = len(QUEUE) + (1 if CURRENT["job"] else 0)
        rp = job["repair"]
        seg_desc = f"共 {len(rp.get('segments') or [])} 段" if len(rp.get("segments") or []) > 1 else f"{rp['start']:.1f}–{rp['end']:.1f}s"
        log(f"收到局部夹心重绘任务 {job['id'][:6]}：{Path(src['out']).name} ({seg_desc})" + (f"，排在第 {n} 个" if n > 1 else ""))
        return self.send_json({"ok": True, "id": job["id"]})

    def post_api_upscale(self):
        """给历史里的一条成片单独超分。"""
        body = self.read_json()
        with HIST_LOCK:
            src = next((h for h in HISTORY if h.get("id") == body.get("id")), None)
        if not src:
            return self.send_json({"ok": False, "error": "找不到这条记录"}, 404)
        try:
            job = make_ups_job(src, str(body.get("name") or "relayvsr"), body.get("params") or {})
        except RuntimeError as e:
            return self.send_json({"ok": False, "error": str(e)}, 400)
        with QUEUE_LOCK:
            QUEUE.append(job)
            QUEUE_LOCK.notify()
        log(f"收到超分任务 {job['id'][:6]}：{Path(src['out']).name} · {UPS_NAMES[body.get('name') or 'relayvsr']}")
        return self.send_json({"ok": True, "id": job["id"]})

    def post_api_refmods_build(self):
        body = self.read_json()
        with QUEUE_LOCK:
            if CURRENT["job"] or REFMOD_BUSY[0]:
                return self.send_json({"ok": False, "error": "正在生成（或正在做另一个 RefMod），等跑完再做"}, 409)
            REFMOD_BUSY[0] = True
        try:
            rm = build_refmod(str(body.get("name") or "").strip(), body.get("refs"), str(body.get("size") or "1.0mp"),
                              str(body.get("concept") or ""), str(body.get("description") or ""))
        except subprocess.TimeoutExpired:
            return self.send_json({"ok": False, "error": "RefMod 做了 15 分钟还没完，已放弃"}, 500)
        except RuntimeError as e:
            return self.send_json({"ok": False, "error": str(e)}, 400)
        finally:
            with QUEUE_LOCK:
                REFMOD_BUSY[0] = False
                QUEUE_LOCK.notify_all()
        return self.send_json({"ok": True, "refmod": rm, "refmods": list_refmods()})

    def post_api_jobs_cancel(self):
        jid = self.read_json().get("id")
        with QUEUE_LOCK:
            for j in QUEUE:
                if j["id"] == jid:
                    QUEUE.remove(j)
                    return self.send_json({"ok": True})
        cur = CURRENT["job"]
        if cur and cur["id"] == jid:
            _cancel_running_job(cur)
            return self.send_json({"ok": True})
        return self.send_json({"ok": False, "error": "任务不存在"}, 404)

    def post_api_jobs_cancel_all(self):
        """停掉全部：排队的都撤掉，正在跑的取消。"""
        with QUEUE_LOCK:
            n = len(QUEUE)
            QUEUE.clear()
        cur = CURRENT["job"]
        if cur:
            _cancel_running_job(cur)
        return self.send_json({"ok": True, "queued": n, "running": bool(cur)})

    def post_api_jobs_move(self):
        """调整排队中 H3 任务的顺序：top 置顶 / up 上移 / down 下移。"""
        body = self.read_json()
        jid = body.get("id")
        direction = str(body.get("dir") or "up")
        with QUEUE_LOCK:
            q_list = list(QUEUE)
            idx = next((i for i, j in enumerate(q_list) if j["id"] == jid), -1)
            if idx < 0:
                return self.send_json({"ok": False, "error": "排队任务不存在或已开始执行"}, 404)
            if direction == "top" and idx > 0:
                q_list.insert(0, q_list.pop(idx))
            elif direction == "up" and idx > 0:
                q_list[idx - 1], q_list[idx] = q_list[idx], q_list[idx - 1]
            elif direction == "down" and idx < len(q_list) - 1:
                q_list[idx + 1], q_list[idx] = q_list[idx], q_list[idx + 1]
            QUEUE.clear()
            QUEUE.extend(q_list)
        return self.send_json({"ok": True})

    def post_api_history_star(self):
        body = self.read_json()
        with HIST_LOCK:
            for h in HISTORY:
                if h.get("id") == body.get("id"):
                    h["star"] = bool(body.get("star"))
        save_history()
        return self.send_json({"ok": True})

    def post_api_history_delete(self):
        body = self.read_json()
        removed = None
        with HIST_LOCK:
            for h in list(HISTORY):
                if h.get("id") == body.get("id"):
                    HISTORY.remove(h)
                    removed = h
        save_history()
        if removed and body.get("file") and removed.get("out"):
            p = safe_file(removed["out"])
            if p:
                recycle(p)
        return self.send_json({"ok": True})

    def post_api_open(self):
        p = safe_file(self.read_json().get("path", ""))
        if not p:
            return self.send_json({"ok": False, "error": "文件不存在"}, 404)
        subprocess.Popen(["explorer", "/select,", str(p)])
        return self.send_json({"ok": True})

    def post_api_open_dir(self):
        which = self.read_json().get("dir", "outputs")
        d = {"outputs": OUTPUTS, "inputs": INPUTS}.get(which, OUTPUTS)
        subprocess.Popen(["explorer", str(d)])
        return self.send_json({"ok": True})

    # ---- 软件更新
    def post_api_update_check(self):
        UPDATER.check()
        return self.send_json(UPDATER.snapshot())

    def post_api_update_download(self):
        return self.send_json({"ok": False, "error": "当前为定制分支，已禁用直接下载与覆盖更新；仅提示上游最新版本，请通过 Git 同步合并"}, 403)

    def post_api_update_pause(self):
        return self.send_json({"ok": False, "error": "当前为定制分支，已禁用直接下载与覆盖更新；仅提示上游最新版本，请通过 Git 同步合并"}, 403)

    def post_api_update_ack(self):
        UPDATER.ack()
        return self.send_json({"ok": True})

    def post_api_update_local(self):
        return self.send_json({"ok": False, "error": "当前为定制分支，已禁用本地更新包覆盖安装；请通过 Git 同步合并"}, 403)

    def post_api_update_install(self):
        return self.send_json({"ok": False, "error": "当前为定制分支，已禁用自动覆盖安装；请通过 Git 同步合并"}, 403)

    def post_api_cache_clean(self):
        body = self.read_json()
        freed, failed = clean_cache(body.get("paths") or [])
        return self.send_json({"ok": not failed, "freed": freed, "failed": failed, **{k: v for k, v in cache_report().items() if k != "ok"}})

    def post_api_settings(self):
        body = self.read_json()
        if "cache_dir" in body:
            d = str(body.get("cache_dir") or "").strip().strip('"')
            if d:
                p = Path(d)
                if not p.is_absolute():
                    return self.send_json({"ok": False, "error": "缓存位置要填完整路径，比如 D:\\tela-cache"})
                try:
                    p.mkdir(parents=True, exist_ok=True)
                    t = p / ".h3tela-write-test"
                    t.write_bytes(b"ok")
                    t.unlink()
                except OSError as e:
                    return self.send_json({"ok": False, "error": f"这个文件夹建不了或者写不进去：{e}"})
            SETTINGS["cache_dir"] = d
        if "gpu" in body:
            g = str(body.get("gpu") or "")
            if g and not g.isdigit():
                return self.send_json({"ok": False, "error": "显卡编号不对"})
            SETTINGS["gpu"] = g
        if "window_overlap" in body and body["window_overlap"] is not None:
            try:
                wo = int(body["window_overlap"])
            except (TypeError, ValueError):
                return self.send_json({"ok": False, "error": "重叠帧数格式不对"}, 400)
            if wo not in (5, 22, 39):
                return self.send_json({"ok": False, "error": "重叠帧数只支持 5 / 22 / 39（满足 17n+5）"}, 400)
            SETTINGS["window_overlap"] = wo
        if "window_warmup_steps" in body and body["window_warmup_steps"] is not None:
            try:
                ws = int(body["window_warmup_steps"])
            except (TypeError, ValueError):
                return self.send_json({"ok": False, "error": "warmup 前置 seq 步数格式不对"}, 400)
            if ws < 1 or ws > 50:
                return self.send_json({"ok": False, "error": "warmup 前置 seq 步数须在 1 到 50 之间"}, 400)
            SETTINGS["window_warmup_steps"] = ws
        if "window_carry_damp" in body and body["window_carry_damp"] is not None:
            try:
                cd = float(body["window_carry_damp"])
            except (TypeError, ValueError):
                return self.send_json({"ok": False, "error": "carry 高频抑制格式不对"}, 400)
            if cd < 0 or cd > 0.5:
                return self.send_json({"ok": False, "error": "carry 高频抑制须在 0 到 0.5 之间"}, 400)
            SETTINGS["window_carry_damp"] = round(cd, 3)
        if "depth_model" in body:
            d = str(body.get("depth_model") or "").strip().strip('"')
            if d and not Path(d).is_file():
                return self.send_json({"ok": False, "error": f"找不到这个文件：{d}"})
            SETTINGS["depth_model"] = d
        if "vram_budget" in body and body["vram_budget"] is not None:
            vb = str(body["vram_budget"]).strip().lower()
            if not (vb in ("auto", "unlimited") or re.fullmatch(r"\d+(\.\d+)?(gb|mb)", vb)):
                return self.send_json({"ok": False, "error": f"显存上限的值不对：{body['vram_budget']}（可以是 auto、unlimited 或 9.5gb 这样的数）"})
            body["vram_budget"] = vb
        if "gpu_limit" in body and body["gpu_limit"] is not None:
            gl = str(body["gpu_limit"]).strip().lower().rstrip("%")
            if not (gl == "off" or (gl.isdigit() and 10 <= int(gl) <= 100)):
                return self.send_json({"ok": False, "error": f"GPU 占用上限的值不对：{body['gpu_limit']}（10~100 或 off）"})
            body["gpu_limit"] = "off" if gl in ("off", "100") else gl
        if "ui_zoom" in body and body["ui_zoom"] is not None:
            z = str(body["ui_zoom"]).strip().lower()
            try:
                ok = z == "auto" or 0.5 <= float(z) <= 2
            except ValueError:
                ok = False
            if not ok:
                return self.send_json({"ok": False, "error": f"界面缩放的值不对：{body['ui_zoom']}（auto 或 0.5~2）"})
            SETTINGS["ui_zoom"] = z
        for k in ("tela_exe", "models_dir", "vram_budget", "preload_codecs", "extra_args", "notify", "notify_sound", "spark", "crf", "text_encoder", "vae_enc", "vae_dec", "vae_file", "gpu_limit", "text_quant", "spark_reuse", "spectral", "step_cache", "video_codec", "sample_preview", "window_blend"):
            if k in body and body[k] is not None:
                SETTINGS[k] = body[k]
        save_json(SETTINGS_FILE, SETTINGS)
        return self.send_json({"ok": True, "settings": SETTINGS,
                               "note": "下次启动 tela 时生效" if TELA.alive() else ""})


UPDATER = updater.Updater()


class ExclusiveHTTPServer(ThreadingHTTPServer):
    """Windows 下启用 SO_EXCLUSIVEADDRUSE，防止新实例叠绑在旧进程同一端口上。"""
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def main():
    port = int(SETTINGS["webui_port"])
    try:
        srv = ExclusiveHTTPServer(("127.0.0.1", port), Handler)
    except OSError:
        print(f"端口 {port} 被占用：H3-tela Studio 可能已经开着，直接打开 http://127.0.0.1:{port}")
        import webbrowser
        webbrowser.open(f"http://127.0.0.1:{port}")
        return
    shown = re.sub(r"^(\d+\.\d+)\.0$", r"\1", app_version())                 # 对外只写两段：1.1.0 → 1.1
    print(f"小肥猴 H3-tela Studio v{shown}：http://127.0.0.1:{port}    （关掉这个窗口会同时停止 tela）")
    print(f"模型目录：{models_dir()}" + ("" if (models_dir() / "diffusion_models").is_dir() else "    （里面还没有 diffusion_models，先把模型包解压进去）"))
    updater.cleanup()
    # 启动后悄悄查一次有没有新版本，查不到不打扰
    threading.Timer(4, lambda: UPDATER.check(quiet=True)).start()
    # 新后台一启动就查一遍旧后台有没有留下 tela，有就清掉，免得占着显存
    threading.Thread(target=kill_stale_tela, args=(SETTINGS["tela_port"],), daemon=True).start()
    threading.Timer(3, sweep_spill).start()                # 上次留下的 spill 分片（等旧 tela 被结束后再删）
    if "--no-browser" not in sys.argv:
        import webbrowser
        threading.Timer(0.8, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        TELA.stop()


if __name__ == "__main__":
    main()
