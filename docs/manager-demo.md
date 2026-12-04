# 在 Manager 中运行 RMC 情绪灯

支持 Ubuntu amd64 与 Manager 0.7.27-studio.142（随包 SDK 0.4.3）。当前音视频采集依赖 Linux V4L2、PulseAudio、FFmpeg 与 FFprobe，发行清单只声明已支持的 Linux 平台。请在系统中安装 FFmpeg 和提供 `pactl` 的 `pulseaudio-utils`。Manager 提供 Python、SDK、串口和 USB 库，发行 ZIP 带有锁定的 python-dotenv 和 websockets 及其许可证。

## 添加与首次打开

- **本地导入**：在「示例程序」选择添加本地文件，选 Release 中的 `emoraos_api_demo-<版本>-linux-x86_64-offline.zip`，确认来源后打开。
- **GitHub 添加**：正式 Release 对 Manager 匿名可读时，在「示例程序」填写仓库根地址 `https://github.com/emoraos/devkit-example-emoraos_api_demo`。Manager 根据 Release 附件中的清单取对应平台包。私有仓可通过离线包分享。
- 首次未配置时可以打开网页查看提示。示例以 `standalone` 运行。若要它实际控制设备，须由操作者显式指定已获授权的 operator 连接文件。

在源码目录执行以下命令，按需编辑配置。这个目录独立于 Manager 管理的安装副本，升级后仍可使用。

```bash
install -d -m 700 "$HOME/.config/emoraos/emoraos_api_demo"
config="$HOME/.config/emoraos/emoraos_api_demo/.env"
test -e "$config" || install -m 600 .env.example "$config"
```

在该文件中填写 `FINNOX_OPERATOR_JSON` 的绝对路径，以及 `FINNOX_API_TOKEN`、`DEEPSEEK_API_KEY`。如需雷达，填写 `RMC_HOST_ROOT` 的绝对路径（含 `client/rmc_client`）与适配的 V3 服务地址；原始采集启动方式见[原 Demo 说明](../README.md)。Manager 下的配置文件不使用源码目录的相对雷达路径。保持采集设备空闲，并在参与者同意后开始硬件操作与分析。

配置完成后点击页面「退出示例」，再从 Manager 打开。视频预览和分析沿用原 Demo 的操作。点击「开始分析」会按原流程录制并提交数据；退出时释放本轮 LED、摄像头和雷达任务。关闭浏览器标签页可能保留进程，更新或删除前请使用「退出示例」。

## 从源码打包与验收

使用 Python 3.12，先提交需要发行的代码，再运行：

```bash
python3 tools/package.py --repository emoraos/devkit-example-emoraos_api_demo --output dist
python3 tools/smoke_release.py dist/*-offline.zip \
  --python "/usr/lib/EmoraOS Dev Kit Manager/runtime-python/bin/python3"
```

打包器只读取当前 Git 提交的应用白名单，从锁定的 wheel 取运行依赖，用 SHA-256 验证后写入包内。配置文件、operator 凭据、录制和本地环境均不入包。`dist` 含 Manager 清单、Linux 应用内层 ZIP 和供文件选择器使用的离线外层 ZIP。

维护者合入后按 `app.json` 中的版本发布 `v<version>` 标签。工作流先构建和测试，再挂载三项发行附件。新增功能时保持应用 ID 稳定并递增版本；SDK 兼容范围按实测调整。[标准模板](https://github.com/emoraos/devkit-example-blank) · [开发者手册](https://developers.finnox.cn/docs/emoraos/install)
