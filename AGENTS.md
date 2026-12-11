# AGENTS.md

本文件是给 AI 智能体的部署指令。按顺序执行即可把本项目装到一台新的 Windows 机器上。

## 项目是什么

本地竖屏视频工作台：把多段视频按文件名顺序拼接，用本地 ASR 识别对白生成字幕，逐句校对后烧录，统一响度并混入背景音乐，输出成片。全程离线，不上传素材。

技术栈：Python 3.10+、FastAPI、faster-whisper、sherpa-onnx（SenseVoice）、FFmpeg、ffsubsync。

## 硬性约束

- 只执行本文给出的命令，不要改写业务源码。
- 不要删除 `data/`、`asr-model/`、`ffmpeg-skill/ffmpeg-bin/`。
- 不要把这些目录提交进 git：`data/`、`asr-model/`、`ffmpeg-skill/ffmpeg-bin/`、`.venv/`、`.cache/`。
- 不要启动多个实例；端口固定 8765。
- 下载总量约 600MB，预留至少 2GB 磁盘。

## 前置检查

```bat
python --version
git --version
```

要求 Python 3.10 或更高。若 `python` 不存在，先安装 Python 3.12+ 并勾选 Add to PATH。

## 一键部署

在项目根目录执行：

```bat
python bootstrap.py
```

脚本会依次完成：

1. 创建 `.venv` 并安装 `requirements.txt`
2. 下载 FFmpeg（BtbN 构建）到 `ffmpeg-skill/ffmpeg-bin/`
3. 下载 faster-whisper base 与 SenseVoice int8 模型到 `asr-model/`
4. 校验文件并运行全部单元测试

重复执行会跳过已完成项。

## 验证

```bat
.venv\Scripts\python.exe bootstrap.py --check
.venv\Scripts\python.exe -m unittest discover -p "test_*.py"
```

两条命令都应成功。`--check` 只校验文件，不下载。

## 启动

```bat
.venv\Scripts\python.exe server.py
```

服务只监听 `http://127.0.0.1:8765`。启动后用下面的命令做一次冒烟测试：

```bat
curl -s -o NUL -w "%{http_code}" http://127.0.0.1:8765/api/config
```

返回 `200` 即正常。浏览器打开该地址即可使用。

## 失败处理

| 现象 | 处理 |
|---|---|
| pip 安装慢或超时 | `python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple` |
| 模型下载失败 | 脚本会依次尝试 `hf-mirror.com` 与 `huggingface.co`；仍失败时配置代理后重跑 `python bootstrap.py` |
| FFmpeg 下载失败 | 手动下载 `ffmpeg-master-latest-win64-gpl.zip`，把 `bin/ffmpeg.exe`、`bin/ffprobe.exe` 放进 `ffmpeg-skill/ffmpeg-bin/` |
| 端口 8765 被占用 | 先确认是否已有实例在运行；不要并行启动 |
| `bootstrap.py --check` 报缺少文件 | 按提示的路径补齐，或重跑 `python bootstrap.py` |

## 可选：局域网共享

默认只允许本机访问。若要让同一 WiFi 下的其他设备使用，把 `server.py` 末尾的 `host="127.0.0.1"` 改为 `host="0.0.0.0"`，重启后用 `http://本机内网IP:8765` 访问。注意服务没有登录鉴权，只在可信网络使用。

## 数据与回退

- 任务状态保存在 `data/jobs_state.json`，中间文件在 `data/jobs/`，成片在 `data/outputs/`。
- 代码版本用 git 管理，当前基线标签为 `v2026.12.11`。回退：`git reset --hard v2026.12.11`。
