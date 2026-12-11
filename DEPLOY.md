# 部署到新机器

给朋友的部署说明。只需 Windows 10/11、Python 3.10+ 和约 2GB 磁盘。

## 最快路径

```bat
git clone https://github.com/YiFan-1010/video-workbench.git
cd video-workbench
python bootstrap.py
```

脚本会自动创建虚拟环境、安装依赖、下载 FFmpeg 和两套 ASR 模型，最后跑单元测试。整个下载约 600MB，视网络需要几分钟。

完成后启动：

```bat
.venv\Scripts\python.exe server.py
```

浏览器打开 `http://127.0.0.1:8765`。

## 手动步骤（脚本失败时）

1. **创建环境**

   ```bat
   python -m venv .venv
   .venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

   国内网络可加清华镜像：`-i https://pypi.tuna.tsinghua.edu.cn/simple`

2. **FFmpeg**

   下载 [ffmpeg-master-latest-win64-gpl.zip](https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip)，解压后把 `bin/ffmpeg.exe` 与 `bin/ffprobe.exe` 放进：

   ```
   ffmpeg-skill\ffmpeg-bin\
   ```

3. **ASR 模型**

   从 [hf-mirror.com](https://hf-mirror.com) 下载：

   | 目标目录 | 文件 | 来源仓库 |
   |---|---|---|
   | `asr-model\base\` | `config.json`、`model.bin`、`tokenizer.json`、`vocabulary.txt` | `Systran/faster-whisper-base` |
   | `asr-model\sense-voice\` | `model.int8.onnx`、`tokens.txt` | `csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17` |

   也可以直接重跑 `python bootstrap.py --skip-deps --skip-ffmpeg`，只补模型。

4. **校验**

   ```bat
   .venv\Scripts\python.exe bootstrap.py --check
   .venv\Scripts\python.exe -m unittest discover -p "test_*.py"
   ```

## 目录说明

```
server.py              FastAPI 服务与出片链路
alignment.py           字幕对齐、分句与质检
static/                单页前端
ffmpeg-skill/          FFmpeg 工具封装（MIT，不含二进制）
assets/                默认背景音乐
asr-model/             ASR 模型（部署时下载，不入库）
data/                  任务中间文件与成片（不入库）
bootstrap.py           一键部署脚本
```

## 常见问题

**启动报端口占用**：8765 已有实例在跑，先关闭旧进程。

**自动识别报模型缺失**：确认 `asr-model/sense-voice/model.int8.onnx` 与 `asr-model/base/model.bin` 存在，再重跑 `--check`。

**出片时找不到 ffmpeg**：确认 `ffmpeg-skill/ffmpeg-bin/ffmpeg.exe` 存在。也可以把系统 ffmpeg 的路径写进 `config.json` 的 `ffmpeg_path`。

**想让同一 WiFi 的人用**：把 `server.py` 末尾的 `host="127.0.0.1"` 改为 `0.0.0.0`，用内网 IP 访问。服务无鉴权，只在可信网络使用。

**想让 AI 智能体自动部署**：把仓库链接发给它，并让它先读 `AGENTS.md`。
