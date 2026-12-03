# RMC 情绪灯 Demo

**Manager 用户**可通过 GitHub Release 或本地离线 ZIP 添加这个应用。平台、首次配置、退出与升级见[在 Manager 中运行](docs/manager-demo.md)。以下保留独立源码运行方式。

启动后在浏览器打开本地界面。摄像头、麦克风及 LED 就绪后，8×8 LED 从青色呼吸切换到**整块白色常亮**，页面开放「开始分析」。如果配置了雷达，Demo 会在后台启动采集和生理推理。

左侧实时显示 RMC 摄像头画面。点击「开始分析」后，看见实体 LED 蓝色边框时面向 RMC 自然说一句话。录制期间边框按最新的有效心率脉动，缺少新鲜心率时保持常亮。约 5 秒录制完成后，左侧切换到本轮回放并静音播放，可在播放器里打开声音。Demo 将同一个 MP4 与可用的雷达心率、呼吸率提交到 Finnox。

网页展示开放的情绪标签和分析依据，DeepSeek 给出灯效类别。例如「欣慰」归为 `happy` 时，实体 LED 显示绿色笑脸，约 5 秒后恢复白色常亮。网页保留本轮详情和录制回放，开始下一轮时清除。

## 准备

使用 Ubuntu、Python 3.10+、FFmpeg、FFprobe 和 `pactl`。安装 EmoraOS Dev Kit Manager 0.7.27 系列和配套 SDK 0.4.0。Demo 使用 Manager 随包的 worker 发现 RMC。启用雷达时还需要 RMC Host 集成包，默认在本项目的 `../../radar` 查找，目录应包含 `client/rmc_client`。

1. 接入带摄像头和双麦的 RMC，并插入 2.4G 接收机。
2. 在 Manager 连接 MQTT，确认 LED 已配对并在线，应用无线全画面设置。建议 25 Hz。Demo 会读取 Manager 默认生成的 operator 连接文件。
3. 获取 Finnox 云端 API Token 和 DeepSeek API Key。若需要雷达读数，再配置 WebSocket v3 生理推理地址。如果 Manager 正在运行该 RMC 的雷达示例，先结束该示例。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --no-index \
  --find-links "/usr/lib/EmoraOS Dev Kit Manager/examples/sdk-wheels" emoraos-manager==0.4.0
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip check
```

## 配置与启动

把 [`.env.example`](.env.example) 复制为项目根目录的 `.env`，填入服务地址和凭据。Demo 启动后会自动选中唯一可用的 RMC 和唯一在线的 LED，并使用这台 RMC 的摄像头和麦克风。

| 环境变量 | 用途 |
| --- | --- |
| `FINNOX_RADAR_WS_URL` | 可选的雷达生理推理地址，例如 `ws://127.0.0.1:18765/emoraos/v3/radar`，留空可关闭雷达 |
| `FINNOX_API_BASE_URL` | Finnox 云端基础地址，默认 `https://api-t.emoraos.com:4443` |
| `DEEPSEEK_API_URL` | DeepSeek Chat Completions 完整地址，默认 `https://api.deepseek.com/chat/completions` |
| `FINNOX_API_TOKEN` | Finnox 云端 API Token，提交和查询均使用 Bearer 鉴权 |
| `DEEPSEEK_API_KEY` | DeepSeek 二次归类凭据 |

服务地址可以在 `.env` 中替换，修改后重启 Demo。终端中已设置的同名环境变量优先。密钥由后端读取，`.env` 由 Git 忽略。其余可选项见模板，包括 `RMC_HOST_ROOT`、`FINNOX_VIDEO_FPS`（录制帧率，默认 30）和 `DEEPSEEK_MODEL`（默认 `deepseek-flash`）。

有多台同类设备时，可以在 `.env` 中用 `FINNOX_RMC_UID` 或 `FINNOX_LED_UID` 指定 Manager 设备详情中的 UID。`FINNOX_CAMERA_DEVICE` 和 `FINNOX_MIC_SOURCE` 可以覆盖自动发现的音视频输入。`FINNOX_OPERATOR_JSON` 可以覆盖 Manager 的默认连接文件 `~/.local/state/finnox-sensor/broker/app-access.json`。如果设置了 `XDG_STATE_HOME`，Demo 会在该目录下查找同一相对路径。

```bash
.venv/bin/python demo.py --check    # 检查音视频、LED 及已配置的雷达，无录音录像
.venv/bin/python demo.py            # 自动打开本地页面，地址也会打印在终端
```

预检会自动发现设备，配置雷达时会等待有效数据。正常启动时可在雷达预热或不可用期间直接分析音视频。`Ctrl+C` 停止 Demo 并释放设备。可使用 `--port` 指定端口，或用 `--no-browser` 仅启动本地服务。

## 改成自己的示例

- 在 `hardware.py` 的 `PATTERNS` 修改实体 LED 的 8×8 像素图和 RGB。就绪帧点亮全部 64 个像素，通道亮度上限为 48。
- 在 `emotion_api.py` 修改 `OPEN_EMOTION_TASK` 和 `classify` 的归类指令。原始情绪类型开放，DeepSeek 从灯效白名单选择类别。归类失败时网页保留 Finnox 结果，灯显示琥珀色问号。
- 在 `media.py` 修改 `CAPTURE_SECONDS`。录制文件为 MP4，视频为 H.264、640×360，音频为 AAC、16 kHz 单声道。

每轮向 `POST /v1/analyses` 上传一个 MP4，请求携带 `Idempotency-Key` 并使用账号默认模型。收到 `202` 后，按回执中的 `request_id` 查询 `GET /v1/analyses/{request_id}`，完成时从同一响应的 `result` 读取分析结果。默认每 5 秒查询，最多等待 10 分钟。网页展示 `primary_tag`、`explanation`、`confidence` 和完整原始结果。请求实现见 [emotion_api.py](emotion_api.py)，协议见 [Finnox HTTP 文件分析接入](https://developers.finnox.cn/docs/api/http)。

有有效雷达读数时，随官网接口的 `prompt` 提交。每个指标每秒最多取一条有效读数，时间相对于录制起点。某个指标缺少同期读数时，最多取录制前 5 秒内最近的一条并标为参考值。两项均无可用读数时，使用音视频完成分析。

摄像头预览和回放通过本机网页显示，媒体在内存中处理。点击分析会提交音视频和可用的雷达读数。只在参与者同意后操作，服务端保留规则由部署方说明。DeepSeek 只接收主情绪标签与整段摘要。

## 排查

- 雷达持续准备中时，确认有人在 RMC 前、v3 地址可用且授予串口访问权限。若 Manager 报设备忙，结束占用该 RMC 的采集。页面约 120 秒后提供重试。
- LED 提示 `LED_SETTINGS_ROUTE_UNAVAILABLE` 或 `LED_ROUTE_CHANGED` 时，检查接收机、LED 供电和无线链路，在 Manager 确认在线并应用无线全画面设置，再启动 Demo。
- 摄像头或双麦不可用时，核对设备路径、输入名称和占用状态。预检验证设备可访问，默认分析按钮才触发录音录像。
- 网页显示原始结果但灯为问号时，检查 DeepSeek 配置和归类状态。

本地测试包括 FFmpeg 合成音视频、模拟 Finnox 文件任务、DeepSeek 返回校验和状态转换。

```bash
.venv/bin/python -m unittest discover -s tests -v
```
