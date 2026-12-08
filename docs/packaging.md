# 离线安装与发行

## 安装契约

Python 3.11+；Linux x86_64 / aarch64、Linux 5.3+（允许 pidfd），macOS 12+（Apple Silicon arm64），或 Windows 10/11（x86_64）。macOS 和 Windows 按平台安装 `psutil>=7.2,<8`，支持普通 HTTP/SOCKS 代理、系统代理、订阅管理、TUI 和 Web；TUN / `--sudo` 仅支持 Linux，`service` 服务管理支持 Linux/macOS。

```bash
python -m pip install mihomo-py --index-url https://your-mirror.example/simple
```

pip 镜像需要同步项目发行包及 `pyproject.toml` 声明的 Python 依赖。目标机器不需要 GitHub、Go、编译器或预装 mihomo。wheel 按操作系统和 CPU 架构分开，内含静态内核及四份数据库；`pip install 'mihomo-py[web]'` 额外安装 `mihomo-py-web` 静态资源包及 `aiohttp` Web 服务依赖，普通安装不含面板；源码包包含四个平台目标，pip 从源码构建也不会下载资源。构建依赖 hatchling 从 pip 源获取。

安装后默认使用包内内核，不探测系统 PATH；`--core-binary` / `MIHOMO_PY_BINARY` 可显式覆盖。包内资源只读，首次校验从本地复制到每个订阅的数据目录；后续保留有效的已有文件，不共享可变缓存。GEO 自动更新固定关闭。

远程订阅、用户自定义 `geox-url`、rule/proxy providers 是订阅内容，不属于通用软件依赖。如果它们也无法直连，首次启动使用本地完整 YAML、内嵌节点和规则。自定义 GEO 数据可放进 `MIHOMO_PY_GEODATA_DIR`；该环境变量指定唯一数据来源，不再回退到包内数据。自定义 `geox-url` 不会被默认数据库替代，即使 URL 指向公共下载站。

## 资源与更新

`src/mihomo_py/_vendor/manifest.json` 锁定 mihomo v1.19.32、GEO 的不可变 Git revision、下载内容 SHA-256、解压后 SHA-256。`NOTICE.txt` 和 `licenses/` 随所有发行包分发，提供上游许可、源码链接和归属信息。`web/src/mihomo_py_web/_vendor/manifest.json` 单独锁定 zashboard 版本和静态资源哈希。

二进制和数据直接提交 Git（不使用需要额外下载的 LFS 指针），构建 hook 只读取本地资源，缺少文件或哈希不符立即失败。维护者需要恢复缺失资源时可联网运行：

```bash
python scripts/restore_vendor.py
python scripts/restore_vendor.py --web
```

此脚本不参与 pip 安装、构建或运行。更新资源时先审查官方发行版本与数据来源，修改 manifest 并校验下载及解压哈希，更新 NOTICE，验证后一起提交。不要让安装流程使用 `latest` URL。

升级客户端会安装新版内核和快照；已有订阅的有效数据保持原样。如需改用新快照，应在停止内核后备份并删除对应 `core-data/<标识>/` 下的 GEO 文件，再启动使其重新复制。不要删除 provider 或节点选择缓存。

## 构建与验收

```bash
python -m pip install -e ./web -e '.[dev,web]'
pytest
ruff check .
python -m build --installer uv
MIHOMO_BUILD_ARCH=aarch64 python -m build --wheel --installer uv
MIHOMO_BUILD_PLATFORM=darwin MIHOMO_BUILD_ARCH=arm64 python -m build --wheel --installer uv
MIHOMO_BUILD_PLATFORM=win32 MIHOMO_BUILD_ARCH=amd64 python -m build --wheel --installer uv
```

默认按构建主机系统和架构生成 wheel；`MIHOMO_BUILD_PLATFORM`（linux/darwin/win32）和 `MIHOMO_BUILD_ARCH` 仅用于维护者交叉打包预编译资源。Linux wheel 使用 `py3-none-manylinux_2_17_<arch>.musllinux_1_2_<arch>`，内核是静态 ELF，不依赖 Python ABI 或 glibc。macOS wheel 使用 `py3-none-macosx_12_0_arm64`，只包含 Mach-O ARM64 内核；Intel Mac 不在当前支持范围。Windows wheel 使用 `py3-none-win_amd64`，只包含 `mihomo.exe`（x86_64）。Python 依赖自身的 wheel/平台支持仍由 pip 解析。源码包必须包含全部资源、构建 hook、脚本和文档。

主包和 Web 包的 wheel、源码包均显式使用 Core Metadata 2.4，保持与 Twine 6 的元数据解析兼容。构建后运行 `python -m twine check --strict <本次发行包路径>`，通过后再上传。

发行前必须验证：

- wheel 包含且仅包含目标架构内核，带可执行权限、四份数据库、许可和 manifest；独立的 `mihomo-py-web` 包含面板 ZIP、接入脚本、许可和 manifest；源码包离线重建成功。
- 新虚拟环境只用 pip 镜像或本地 wheelhouse 安装完整依赖，不使用已有 mihomo 或用户数据。
- 真实内核在 `geodata-mode: false/true` 下校验 `GEOIP`、`GEOSITE`、`IP-ASN`，并完成启动、健康检查、代理访问本地 HTTP 服务、停止。
- 安装和首次启动期间阻断/审计外部联网，证明没有隐藏下载。Python mock 无法证明 Go 内核没有联网。
- aarch64 wheel 已通过 x86 主机上的 binfmt/QEMU ARM 容器和完整 AArch64 Linux 虚拟机验证：ARM Python、`pip check`、两种 GEO 模式下的真实内核校验、启动、代理访问和停止均成功。该结果验证了 ARM 镜像运行链路；仍建议发布前在真实 ARM 主机上做一次性能和内核兼容性检查。

可在全新环境中运行 `python scripts/check_install.py`，验证包内资源、两种 GEO 模式以及真实 CLI 的校验、启动、本地代理访问和停止。使用该环境的 Python，避免误用开发环境的 editable 安装；可通过 `strace -f -e trace=network -o network.log` 包裹命令审计 Python 和 Go 子进程。

macOS 进程身份读取 [Apple XNU 定义的 `PROC_PIDUNIQIDENTIFIERINFO`](https://github.com/apple-oss-distributions/xnu/blob/main/bsd/sys/proc_info_private.h) 和 `kern.bootsessionuuid`，不持久化会随校时改变的墙钟时间。

macOS 真实机器验收同样运行 `python scripts/check_install.py`（临时目录、空闲端口、本地 HTTP 目标）；Linux 特有的 pidfd、网络命名空间和 127.0.0.2 别名检查不适用于默认 macOS 网络配置。进程测试 `pytest tests/test_process.py -q` 在两个系统验证身份不匹配时拒绝停止、正常停止及 SIGKILL 超时升级。

本地构建不代表已发布；只有上传发行包并等待镜像同步后，用户才能直接从镜像执行 `pip install mihomo-py`。

GitHub 的 `.github/workflows/python-publish.yml` 在推送 `v*` tag 时构建 Linux x86_64/aarch64、macOS arm64、Windows amd64 四个 wheel 和源码包，检查发行包元数据，先发布 `web/` 中的 `mihomo-py-web`，再发布主包到 PyPI。发布凭据保存在仓库的 `PYPI_API_TOKEN` Actions secret 中。版本号在 `pyproject.toml`、`src/mihomo_py/__init__.py`、`web/pyproject.toml` 和 `web/src/mihomo_py_web/__init__.py` 中保持一致；使用 `make bump VERSION=0.1.6` 同步这四处（省略 `VERSION` 时自动递增补丁号），再创建对应的 `v<版本号>` tag。

## Docker 多架构镜像

仓库根目录的 `Dockerfile` 使用 BuildKit 多阶段构建：第一阶段在目标架构生成 wheel 和对应的 mihomo 内核，并从 `PIP_INDEX_URL` 下载 Python 依赖；运行阶段只用本地 wheelhouse 以 `--no-index` 安装。默认目标是可直接运行的镜像，`verify` 目标保留真实 mihomo 的安装、启动、代理访问和停止检查。构建和安装阶段不依赖 GitHub。

构建单个平台并加载到本机：

```bash
docker buildx build \
  --platform linux/amd64 \
  --build-arg PIP_INDEX_URL=https://your-pypi-mirror/simple \
  --build-arg INSTALL_WEB=true \
  --tag mihomo-py:latest \
  --load .
```

构建并推送 amd64/arm64 manifest：

```bash
docker buildx build \
  --platform linux/amd64,linux/arm64 \
  --build-arg PIP_INDEX_URL=https://your-pypi-mirror/simple \
  --build-arg INSTALL_WEB=true \
  --tag registry.example/mihomo-py:latest \
  --push .
```

多平台构建需要 BuildKit；ARM 在 x86 主机运行需要 QEMU，或使用带 ARM 原生节点的 builder：

```bash
docker run --privileged --rm tonistiigi/binfmt --install arm64
docker buildx build --platform linux/amd64,linux/arm64 --push \
  --tag registry.example/mihomo-py:latest .
```

运行容器内的 TUN 并接管宿主机流量时，需要共享宿主机网络命名空间、添加 `CAP_NET_ADMIN`，并映射 TUN 设备：

```bash
mkdir -p ./mihomo-data
docker run --rm -it \
  --name mihomo-py \
  --network host \
  --cap-add NET_ADMIN \
  --device /dev/net/tun:/dev/net/tun \
  --volume "$PWD/mihomo-data:/data" \
  mihomo-py:latest
```

镜像默认启动 TUI；也可以直接执行命令，例如：

```bash
docker run --rm -it --network host \
  --cap-add NET_ADMIN \
  --device /dev/net/tun:/dev/net/tun \
  --volume "$PWD/mihomo-data:/data" \
  mihomo-py:latest tun doctor
```

`--network host` 只在需要接管宿主机流量时使用；省略它时，TUN 和路由只作用于容器网络命名空间。容器内不需要传 `--sudo`，Docker 参数已经提供所需 capability。通常不需要 `--privileged`；如果宿主机 `/dev/net/tun` 的设备节点不是当前容器用户可读写，需要调整设备节点 ACL/组权限。镜像默认使用 root 运行，以便 capability 和设备访问在不同 Docker 主机上保持一致；挂载宿主机目录时请按本机权限策略处理数据目录。容器退出时，容器内的 mihomo 进程也会停止。

只验证安装链路时使用 `verify` 目标：

```bash
docker buildx build \
  --target verify \
  --platform linux/amd64 \
  --build-arg INSTALL_WEB=true \
  --tag mihomo-py:verify \
  --load .
docker run --rm --network=none mihomo-py:verify
```

若只验证当前机器，使用对应的 `--platform ... --load`；多平台镜像需要推送到仓库，或分别构建单平台镜像。

`--build-arg INSTALL_WEB=true` 会构建资源包并在运行镜像安装 `[web]`。资源包在 `web/` 独立构建：`python -m build --outdir web-dist web`。开发测试和浏览器验证需要先安装本地 `web/` 包。
