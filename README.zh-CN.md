<div align="center">

# mihomo-py

**服务器代理，一屏掌控。**

订阅、节点、日志，都在终端里。SSH 连上就能用。

[![PyPI](https://img.shields.io/pypi/v/mihomo-py?color=8bbbc5)](https://pypi.org/project/mihomo-py/)
[![Python](https://img.shields.io/badge/Python-3.11%2B-8bbbc5)](https://pypi.org/project/mihomo-py/)
![Platform](https://img.shields.io/badge/Linux%20%7C%20macOS%20%7C%20Windows-x86__64%20%7C%20ARM64-a3afc2)

[English](README.md) · [简体中文](README.zh-CN.md)

</div>

![TUI：订阅列表、内核操作与服务器状态](docs/assets/tui-subscriptions.png)

面向 Linux 服务器、Apple Silicon Mac 和 Windows（x86_64）的 [mihomo](https://github.com/MetaCubeX/mihomo) 客户端。添加订阅、启动内核，用鼠标或键盘管理代理。**内核和默认 GEO 数据库随包附带**，无需单独下载。

TUI 截图展示 v0.1.5 的中文界面（100 × 32）；点击右上角语言按钮可以切换中英文。

## 安装，打开，开始用

```bash
python -m pip install mihomo-py
mihomo-py
```

需要 **Python 3.11+**；支持 **Linux 5.3+（x86_64 / aarch64，需 pidfd）**、**macOS 12+（Apple Silicon / arm64）**及 **Windows 10/11（x86_64）**，可使用系统 Python、虚拟环境和 Conda。macOS 和 Windows 支持 CLI、TUI、订阅、普通 HTTP/SOCKS 代理、系统代理及可选 Web；TUN 和 `--sudo` 仅支持 Linux，`service` 服务管理支持 Linux/macOS。建议终端至少 **80 × 24**；TUI 首次按系统语言选择中文或英文，也可以在语言按钮中切换跟随系统、中文和 English。

1. 点击 **添加**，或按 `Ctrl+A`，填写名称和订阅 URL / 本地 YAML 路径。
2. 单击浏览订阅，双击或按 `Enter` 使用。
3. 点击 **启动**，HTTP/SOCKS 代理默认位于 `127.0.0.1:7897`。在 GNOME、KDE Plasma、macOS 或 Windows 上，点击 **设置 → 开启系统代理**，浏览器即可跟随系统设置。命令行使用 `mihomo-py system-proxy enable`。[系统代理开关](docs/tui.md#系统代理)

订阅须为完整的 Clash/mihomo YAML 配置；不支持 Base64 节点列表或单节点链接。

## Docker

仓库内的 Dockerfile 支持 `linux/amd64` 和 `linux/arm64`，默认镜像启动 TUI。构建并运行时需要给 TUN 容器添加 `CAP_NET_ADMIN` 和 `/dev/net/tun`；需要接管宿主机流量时使用 host 网络：

```bash
docker buildx build --platform linux/amd64 --tag mihomo-py:latest --load .
mkdir -p ./mihomo-data
docker run --rm -it --network host \
  --cap-add NET_ADMIN --device /dev/net/tun:/dev/net/tun \
  --volume "$PWD/mihomo-data:/data" mihomo-py:latest
```

也可以把镜像后的参数替换为 `tun doctor`、`tun enable --yes` 或其他 `mihomo-py` 子命令。多架构发布、Web 资源和安装验收见[离线安装与发行](docs/packaging.md#docker-多架构镜像)。

## 找节点，切换，测速

![TUI：代理组选择、节点切换与延迟测试](docs/assets/tui-nodes.png)

按 `2` 打开节点页，选择代理组，按 `/` 搜索。手动组中按 `Enter` **立即切换节点**，点击 **测试延迟** 测试单个节点。重启内核后，节点选择仍会保留。

## 看日志，不丢阅读位置

![TUI：实时日志与暂停、恢复跟随](docs/assets/tui-logs.png)

按 `3` 查看日志，向上滚动暂停跟随，按 `End` 回到最新内容。按 `q` 退出界面，**后台内核继续运行**。

`1 / 2 / 3` 切页 · `i` 查看详情 · `?` 查看快捷键。[完整 TUI 指南 →](docs/tui.md)

## 想用浏览器？也可以

![Web：与 TUI 共用配置的订阅管理](docs/assets/web-subscriptions.png)

执行 `python -m pip install 'mihomo-py[web]'`，进入 TUI 后点击 **开启 Web**。服务默认使用 `9091` 端口和设置中的管理监听地址，退出 TUI 后仍在后台运行；点击 **Web 面板** 获取地址和登录密钥，**设置**中可以修改共享登录密钥。这个独立 Web 入口同时提供订阅管理和节点面板。[配置方法 →](docs/subscriptions-web.md)

## Shell 代理与本机 TUN

```bash
# 仅对这条命令设置代理（命令须支持代理环境变量）
mihomo-py proxy run -- curl https://example.com
# 输出当前 Shell 可执行的代理设置；退出可用 --unset
eval "$(mihomo-py proxy env --shell bash)"
```

需要接管本机流量时，用 `mihomo-py --sudo` 启动并输入 sudo 密码，再在设置中启用 TUN。CLI 可先运行 `mihomo-py --sudo tun doctor`，再执行 `mihomo-py --sudo tun enable`。需要 Linux、iproute2、CAP_NET_ADMIN 和 `/dev/net/tun`；可能影响 SSH 和现有连接，节点不可用时可能断网。用 `tun status` 查看实际状态，`tun disable` 关闭。不会自动提权、配置防火墙或写入 Shell 启动文件。[详细配置与恢复方法 →](docs/cli.md#shell-代理与-tun)

## 更多用法

[命令行与脚本](docs/cli.md) · [TUI 指南](docs/tui.md) · [文档导航](docs/README.md) · [离线安装](docs/packaging.md)

代理默认监听 `127.0.0.1:7897`；带密钥验证的管理 API 默认监听 `0.0.0.0:9090`，可选 Web 服务默认监听 `0.0.0.0:9091`。请在可信网络使用，或在 **设置** 中修改监听地址。支持显式启用 Linux 本机 TUN；默认关闭，不自动提权。Shell 代理支持环境变量输出和命令包装。

*TUI 截图由当前应用和固定演示数据渲染（日志和延迟均为示例），不含真实订阅凭证；Web 截图来自隔离的本地实例。内置资源保留各自的[上游许可与归属说明](src/mihomo_py/_vendor/NOTICE.txt)。*
