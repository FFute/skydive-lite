# skydive-lite（Windows）

用国产模型复刻 OpenAI Skydive 思路的最小可运行 demo：
**屏幕实时画面 + 麦克风语音 → 实时全模态模型（Qwen-Omni Realtime）→ 工具调用 → 直接操作你的 Windows 电脑**。

```
┌────────────── 你的电脑 (Windows) ──────────────┐
│  屏幕 mss → 1280 宽 JPEG，≤2 帧/秒，帧差跳过   │
│  麦克风 sounddevice → 16k 单声道 PCM           │
│                                                 │
│  叠加层 Tk 透明窗口（annotate 画圈写字）        │
│  执行层 pyautogui（click / type / scroll …）    │
└───────────────┬───────────────────▲─────────────┘
                │ WebSocket         │ function call / tool output
                ▼                   │
        Qwen3.8-Omni-Flash-Realtime（听 + 看 + 决定何时动手）
```

和 Skydive 一样的地方：模型持续接收**桌面视频流 + 音频流**，不是「截图 → 推理 → 再截图」的回合制；
工具化的动作空间；屏幕叠加标注；用户可随时打断。
不一样的地方：这是 demo，安全层只做了最小版本（见下文「安全」）。

## 安装

需要 Python 3.10+（Windows 10/11）。

```powershell
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```

设置 API Key 和 Realtime 地址（百炼）：

```powershell
$env:DASHSCOPE_API_KEY="sk-xxx"
# qwen3.8-omni-flash-realtime 必须使用业务空间专属域名（{WorkspaceId} 换成你的业务空间 ID）
$env:DASHSCOPE_WS_URL="wss://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime"
# 旧型号也可以用通用域名：wss://dashscope.aliyuncs.com/api-ws/v1/realtime
# 或者复制 .env.example 为 .env：程序启动时会自动读取项目根目录的 .env（不会覆盖已有环境变量）
```

## 运行

```powershell
# 最安全：只打印动作，不真的动鼠标键盘
python main.py --dry-run --say "打开记事本，输入 hello"

# 真正操作电脑（建议先在 --dry-run 下确认模型行为正常）
python main.py

# 不接麦克风，用文字下指令
python main.py --say "把桌面上的 test.txt 用记事本打开"

# 排查协议问题：打印服务端原始事件
python main.py --log-events --dry-run
```

常用参数：

| 参数 | 作用 |
|---|---|
| `--dry-run` | 只记录动作，不注入鼠标键盘 |
| `--confirm-all` | 每个动作在终端敲 y 才执行 |
| `--say TEXT` | 开场用文字下指令 |
| `--fps N` | 屏幕帧率，官方上限 2（内部已钳到 2） |
| `--max-width N` | 送进模型的画面宽度，默认 1280 |
| `--monitor N` | 显示器索引，`1`=主屏 |
| `--coord-space` | `auto` / `image` / `normalized` / `screen` |
| `--no-diff` | 关闭帧差，屏幕没变也照发 |
| `--play-audio` | 播放模型语音（务必戴耳机，否则回声会触发 VAD） |
| `--speak` | 模型同时输出文字+语音并播放想法/动作（对应 `SKYDIVE_SPEAK=1`；播报期间麦克风自动静音送入防回声） |
| `--auto-continue` | 模型只回文字没调用工具时，自动补一帧画面并催它继续操作（对应 `SKYDIVE_AUTO_CONTINUE=1`，默认关闭） |
| `--fake` | 假屏幕 + 假麦克风，不碰真实设备 |

中止：**双击 Esc**（全局监听），或 Ctrl+C。

## 坐标是怎么换算的

模型看到的是缩放后的画面（比如 1920×1080 → 1280×720），执行层要按真实屏幕换算。
`--coord-space` 决定模型给的坐标怎么解释：

- `auto`（默认）：x、y 都在 0~1 → 归一化；否则按「画面像素」等比放大；
- `image` / `normalized` / `screen`：强制指定。

如果发现点不准，先试 `--coord-space image`，再用 `--log-events` 看模型实际输出。

## 安全（demo 版，别直接给真实用户用）

已经做了：
- `--dry-run`：完全不注入输入事件；
- `--confirm-all`：逐个确认；
- 组合键黑名单：Alt+F4、Ctrl+Alt+Del、Ctrl+Shift+Esc、Win+L；
- 双击 Esc 立即停止执行并 `response.cancel`；
- 模型 system prompt 里要求危险操作（发消息、删除、付款）先问用户。

没做（Skydive 有、这里没有）：
- **鼠标移动抢占**（用户一动鼠标就夺回控制权）——需要区分「我们注入的移动」和「真人移动」，demo 里没做；
- 动作前拦截器（对每个动作做风险分类后再放行）；
- 高危动作的数秒暂停确认；
- 审计日志持久化。

## 协议要点（实现里踩到的约束）

- 连接地址是业务空间域名 + `/api-ws/v1/realtime?model=...`（不是 `/api/v1/realtime`）；
- 连接后必须等 `session.created` → 发 `session.update` → 等 `session.updated`，**之后**才能发输入；
- `session.update` 按 Qwen-Omni-Realtime 文档字段发送：音频格式/音色在 `session.audio` 下，**没有** `input_modalities`、`tool_choice` 字段；
- 图像必须是 JPG/JPEG，Base64 前建议 ≤190KB（Base64 后 ≤256KB），建议 480p/720p，建议 1 张/秒；
- 会话默认 `turn_detection: null`（manual 模式）+ 客户端本地能量 VAD：用户说完后由客户端
  `input_audio_buffer.commit` + `response.create`。不用 `server_vad` 是因为它会丢弃静音音频，
  工具调用后提交最新截图时 commit 会报 `buffer too small, or have no audio`；
- 发 `input_image_buffer.append` 之前，**必须已经发过至少一次** `input_audio_buffer.append`
  —— `pumps.py` 里用 `audio_gate` 做首帧门控；`realtime.py` 在新建对话项 / `response.create` /
  `input_audio_buffer.commit` 等事件后清掉就绪标记，等下一段音频发出再放行图像；
- 模型响应进行期间（发出 `response.create` 到收到 `response.done`）服务端不接受图像追加，
  这期间图像帧会跳过，响应结束后等一段新音频再恢复；
- 工具执行后不立即回传结果：等当前响应 `response.done`，强制抓一帧新画面并提交
  （`input_audio_buffer.commit` 会把音频和图像缓冲一起提交），再 `response.create`，
  保证模型下一轮能看到操作后的最新屏幕；
- 叠加层通过 `WS_EX_TRANSPARENT` 实现鼠标穿透，避免挡住点击；
- 叠加层按所选显示器的真实物理分辨率与偏移定位（支持 DPI 缩放/多屏）；
- 鼠标动作直接用 Windows API（`SetCursorPos` + `mouse_event`），避免 pyautogui 在高 DPI/多屏下的坐标换算误差；
- 自动连续模式是可选的客户端兜底，默认关闭（`SKYDIVE_AUTO_CONTINUE=0`）；默认情况下
  持续操作完全依赖系统提示词让模型每轮继续调用工具。设为 `1` 时，用户说“自己玩/继续/不要停”
  后，或本次任务中已经调用过工具，若模型某轮只回文字未调工具，客户端会补发最新画面、发送“继续”并再次 `response.create`；
- 输入音频 16k PCM，输出音频 24k PCM；
- 工具调用：服务端下发 function call → 执行 → `conversation.item.create(function_call_output)` → `response.create`。

⚠️ **需要你实机核对的地方**：`realtime.py` 里解析的服务端事件名（`response.function_call_arguments.delta/done`、
`response.output_item.added/done` 等）按百炼文档实现；`--say` 用的 `conversation.item.create(message)`
在文档里未列出（文档只明确支持 `function_call_output`），若服务端报错属已知限制。跑 `--log-events` 对照
[服务端事件](https://www.alibabacloud.com/help/zh/model-studio/server-events) /
[客户端事件](https://www.alibabacloud.com/help/zh/model-studio/client-events) 校正即可，改动只在 `_dispatch` 一处。

## 离线测试

不需要联网、不需要 API Key、不需要装第三方依赖（协议状态机 / 坐标换算 / 采集节流都有覆盖）：

```powershell
python -m unittest tests.test_offline -v
```

## 文件结构

| 文件 | 职责 |
|---|---|
| `main.py` | CLI + 组装 |
| `config.py` | 配置（环境变量 + 命令行） |
| `realtime.py` | Realtime WebSocket 协议客户端（事件状态机） |
| `pumps.py` | 音频/屏幕两路泵：音频门控、2fps 限速、帧差 |
| `capture.py` | 屏幕抓取缩放编码、麦克风采集、可选语音播放、假数据源 |
| `tools.py` | 工具 schema、system prompt、坐标换算 |
| `actions.py` | 动作执行层 + 安全闸门 |
| `overlay.py` | 屏幕叠加标注（Windows 透明窗口） |
| `tests/test_offline.py` | 离线单测 |

## 下一步可做

1. 实机跑通后校准 `--coord-space`，必要时接一个专门的 grounding 模型做坐标兜底（双模型方案）；
2. 补上鼠标抢占和动作前拦截；
3. 把屏幕窗口限定在某个应用（只抓目标窗口，减少 token 和误操作）；
4. 用 OSWorld 做回归评测。


## 运行日志

每次运行都会自动把终端输出和服务端收发事件写入 `logs/session-YYYYMMDD-HHMMSS.log`（启动时会打印路径），便于排查问题；可用 `--log-file 路径` 或 `SKYDIVE_LOG_FILE` 指定文件。日志目录已加入 `.gitignore`。
