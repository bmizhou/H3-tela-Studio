# 小肥猴 H3-tela Studio

给 [tela](https://github.com/sfumato-ai/tela)（MiniMax-H3 推理引擎）做的本地工作台：一个窗口里做多图参考生视频、首尾帧、文生视频、视频局部重绘、视频拼接、生图，带长视频预处理与切镜工具、任务中心、素材管理、历史记录和在线更新。Windows 10/11 64 位，NVIDIA 显卡，显卡驱动 580 或更新（自带的 tela 内核是 CUDA 13.4 版）。

免费，仅限非商业使用。

## 增强功能与工作流

- **创作模式（顶部导航）**：支持人物替换/多图参考（`Ref2VA`）、首尾帧（`FL2VA`）、文生视频（`T2VA`）、**视频局部重绘（`Sandwich Repair`）**、**视频拼接（`Seamless Stitch`）** 与生图（`H3 Image`）。
- **视频局部重绘（多段夹心修补）**：导入任意视频或从历史成片一键转入，在时间轴上框选单段或多段坏段，自动在每段前后加锁帧缓冲（默认 ±1.5s）进行夹心重绘；支持重新挂载 RefMod、参考图、动作参考视频（含原声 `<Audio 1>` 绑定）与提示词，多段一次排队完成并自动拼回完整原片、保留无损原声。
- **视频拼接（无缝过渡重绘）**：选择前后两段视频，自动取前片尾部 1.5s 与后片首部 1.5s（共 3s，可调）加前后锁帧缓冲进行过渡重绘，消除两段独立视频硬切时的跳变，拼回双段完整总时长并保留原声。
- **长视频支持与分段进度可视化**：取消参考视频 60 秒上限（动态按 `17k+5` 对齐帧数），支持分窗口断点续传；任务进度条、最小化胶囊与任务中心统一展示分段/分窗口可视化轨道、当前段帧数与实时步数。
- **视频预处理与统一播放器**：提供人物模糊、人像分割+骨架、纯骨架（可直连 ControlNet-Union）预处理及智能切镜；全站统一采用简洁自定义视频播放器，支持时间轴白线指针拖动预览与并排 / 滑块对比 / 结果视图切换。

## 下载

到 [Releases](https://github.com/FX-FeiHou/H3-tela-Studio/releases/latest) 下载 `H3-tela-Studio-Win-<版本>-full.zip`，解压后双击 `小肥猴H3-tela Studio.exe`。

模型不在包里：

- 把模型包解压到程序文件夹里的 `models`（结构和 ComfyUI 的 `models` 一样），或者
- 在 设置 → 模型目录 里填已有的 ComfyUI `models` 文件夹。

需要的模型：

| 位置 | 文件 |
| --- | --- |
| `text_encoders/` | `qwen3vl_32b_minimax_h3_int8_convrot.safetensors` |
| `vae/` | `minimax_h3_video_vae_int8_convrot.safetensors`、`minimax_h3_audio_vae_fp32.safetensors`，生图另需 `minimax_h3_image_vae_fp16.safetensors` |
| `diffusion_models/` | 剪枝版（pruned）主模型，如 `minimax_h3_ref2va_pruned_int8_convrot`、`minimax_h3_fl2va_pruned_int8_convrot`、`minimax_h3_image_pruned_bf16` |
| `loras/` | 加速 LoRA 等，按需 |
| `latent_upscale_models/` | latent 二采用的放大模型，如 `minimax_h3_latent_upscaler_3d_conv_v1_bf16`，按需 |
| `model_patches/` | ControlNet-Union v2（剪枝版 `minimax_h3_fun_controlnet_union_2.0_pruned_*`），按需 |
| `dials/` | dial 风格引导向量，按需 |
| `diffusion_models/` 或 `upscale_models/` | 超分用的 RelayVSR（`relayvsr_x2_lightx2v_*`，Flash VAE 放 `vae/`）或 SeedVR2，按需 |

文本编码器和 VAE 的文件名不完全一样（比如 uncensored 版、放在子文件夹里）也能认。

## 更新

设置 → 软件更新 → 检查更新。只换程序文件，`models`、素材、成片、设置不动；装到一半出错会自动回滚。没有网络时可以「从本地更新包安装」（Releases 里的 `H3-tela-Studio-<版本>-update.zip`）。

## AI 控制（MCP）

支持 MCP 的 AI（Claude Desktop、Claude Code、Cursor、Codex 等）可以直接控制这个软件：改生成参数、放素材、读分镜 md、提交生成、等出片、看历史、改设置、清缓存。AI 改的参数界面上马上能看到，你在界面上改的 AI 也读得到。

配置：打开软件 → 右上角设置 → 「AI 控制（MCP）」，点「复制 MCP 配置」，粘贴进 AI 客户端的 MCP 配置文件（Claude Desktop 是 `claude_desktop_config.json`，Cursor 是 `.cursor/mcp.json`）；Claude Code 点「复制 Claude Code 命令」在终端运行。配置大致是：

```json
{ "mcpServers": { "h3-tela-studio": {
    "command": "<程序目录>\\python\\python.exe",
    "args": ["<程序目录>\\webui\\mcp_server.py"] } } }
```

用的时候软件要开着（没开时 AI 可以调 `launch_app` 启动）。设置、素材库、历史、任务、引擎、缓存走后台接口；生成参数、素材格、分镜 md 和提交生成由打开着的软件界面执行，所以要有一个软件窗口开着。

## 源码

- `webui/`：后台（`server.py`，只用 Python 标准库）和页面（`static/`）
- `tools/launcher/`：启动器（C# WinForms + WebView2，用系统自带的 `csc.exe` 编译）
- `tools/make_release.py`、`tools/build_update.py`：打完整包和更新包，见 [tools/发布说明.md](tools/发布说明.md)

直接跑源码：把 tela 的 Windows 发行包（`tela-windows-x86_64-cu134.zip`，0.5.20 以上）解压到仓库根目录（得到 `bin/`、`assets/` 等），然后 `python webui/server.py`。

更新包带 RSA 签名，私钥不在仓库里。自己改了再分发的话，`python tools/launcher/build.py` 会生成你自己的密钥，并且要把 `webui/update-sources.json` 换成你自己的地址。

## 第三方组件

见 [third_party/NOTICE.md](third_party/NOTICE.md)。tela 按 Sfumato Source-Available Community License，FFmpeg 按 GPLv3。
