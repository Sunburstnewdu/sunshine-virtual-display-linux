# sunshine-vdisp

[English](README.md) | 简体中文

面向 Linux Wayland 与 [Sunshine](https://github.com/LizardByte/Sunshine) 的**按需虚拟副屏**管理工具，使用纯 Python 3 标准库实现，零外部运行时依赖，直接调用 Linux 内核原生 DRM `debugfs` 接口。

串流开始时，`sunshine-vdisp` 按客户端请求的分辨率与刷新率实时计算 CVT-RBv2 时序并生成合规 EDID 1.4 / DisplayID 1.3 二进制（实测支持 `2944x1840@120`、`3200x1440@120` 等高像素时钟模式），注入到空闲显卡接口；串流结束、Sunshine 异常退出或系统睡眠时自动拔除并恢复物理屏幕。

## 方案对比

| 方案 | 开机与登录界面干净 | 按客户端动态切分辨率 / 突破 655 MHz 上限 | 需要编译内核模块 / DKMS |
|---|---|---|---|
| 内核启动参数（`drm.edid_firmware` + `video=...:e`） | 否（开机与登录阶段常亮） | 否（固定静态文件打进 initramfs） | 否 |
| 第三方 DKMS VKMS 模块 | 是 | 常受限于 128B Base EDID（655.35 MHz 上限）或重排 `card0` | 是 |
| **`sunshine-vdisp`（`debugfs` + DisplayID 1.3）** | **是（未串流时处于拔出状态）** | **是（超限自动生成 256B DisplayID 1.3）** | **否** |

## 兼容性矩阵

| 层级 | 状态 | 说明 |
|---|---|---|
| **Arch / CachyOS** | **已实测** | 在 Linux `7.3.7`、`systemd`、关闭 Secure Boot 环境下实测通过 |
| **Debian / Ubuntu / Fedora / openSUSE** | 未实测 | 需 Python 3.10+ 与 `systemd`；**若开启 Secure Boot 进入内核 Lockdown，会拦截写 `/sys/kernel/debug`** |
| **不可变系统**（SteamOS / Bazzite / Silverblue / NixOS） | 不直接支持 | `install.sh` 需向 `/usr/local` 与 `/usr/lib/systemd/system-sleep` 写入，不可变系统须自行适配打包 |
| **显卡：AMD（`amdgpu`）** | **已实测** | 通过核显/独显空闲 `DP-*` 接口的 `edid_override`、`force`、`trigger_hotplug` 注入 |
| **显卡：Intel（`i915` / `xe`）** | 未实测 | 原生暴露 DRM `debugfs`，部分内核可能无 `trigger_hotplug` 节点（代码中已做兼容跳过） |
| **显卡：NVIDIA 闭源驱动（`nvidia-drm`）** | 不支持 | 通常不暴露可写 `debugfs` `edid_override`；双显卡笔记本请挂载在 AMD/Intel 核显空闲接口 |
| **合成器：`niri`** | **已实测** | 在 `niri 26.04` 实测通过 `extend` 与 `exclusive` 双模式 |
| **其他合成器 / X11**（`--compositor none`） | 部分支持（未实测） | 内核热插拔与动态 EDID 无关桌面；开关输出可自行在 `prep-cmd` 调用对应工具，或扩展 `sunshine_vdisp/compositor.py` |

## 架构与防黑屏流程

轻量 root `systemd` 守护进程仅负责读写 `debugfs`，对外暴露组可写的 Unix Socket（`/run/sunshine-vdisp/ctl.sock`），Sunshine 以普通用户调用控制命令，**无需配置 `sudoers`**。

```mermaid
flowchart LR
    Moonlight["Moonlight 客户端 (width/height/fps)"] -->|发起串流| Sunshine["Sunshine (用户会话)"]
    Sunshine -->|"prep-cmd: sunshine-vdisp-ctl"| Ctl["sunshine-vdisp-ctl"]
    Ctl -->|"Unix Socket JSON (免 sudo)"| Daemon["sunshine-vdisp.service (root)"]
    Daemon -->|"CVT-RBv2 + EDID 1.4 / DisplayID 1.3"| Dbg["/sys/kernel/debug/dri/pci/connector/"]
    Ctl -->|"niri msg outputs / output ... on or off"| Comp["niri 合成器"]
    Sleep["systemd-sleep / SIGTERM / 看门狗"] -->|崩溃或睡眠| Daemon
```

在 `--mode exclusive` 下，必须等合成器确认虚拟副屏已进入渲染状态后才会关闭物理屏；退出、崩溃或睡眠时先恢复物理屏再拔除虚拟接口，防止黑屏：

```mermaid
sequenceDiagram
    participant S as Sunshine
    participant C as sunshine-vdisp-ctl
    participant D as root 守护进程 (debugfs)
    participant N as niri

    S->>C: connect --mode exclusive
    C->>D: 写 edid_override + force=on + trigger_hotplug
    D-->>C: 注入完成
    C->>N: 等待出现并激活 DP-1
    N-->>C: DP-1 就绪 (logical 非空)
    C->>N: output eDP-1 off
    Note over S,N: 串流进行中；看门狗与守护进程同时监视 Sunshine PID

    S->>C: disconnect（或异常崩溃由看门狗/守护进程触发）
    C->>N: output eDP-1 on 并等待就绪
    N-->>C: eDP-1 恢复渲染
    C->>D: edid_override=reset + force=unspecified + trigger_hotplug
    D-->>C: DP-1 已拔除
```

## 10 秒前置自检

安装前先确认本机存在空闲接口且 `/sys/kernel/debug` 可写：

```bash
# 1. 免 root 查看所有 DRM 接口与 PCI 地址
python3 -m sunshine_vdisp.ctl probe

# 2. 检查内核 Lockdown 状态（必须为 "[none]"，不能是 integrity / confidentiality）
cat /sys/kernel/security/lockdown

# 3. 确认目标空闲接口下存在 edid_override 与 force（替换 <pci> 与 <conn>）
sudo ls -l /sys/kernel/debug/dri/<pci>/<conn>/
```

## 安装与卸载

克隆仓库并先预览安装操作（不改动系统）：

```bash
git clone https://github.com/Sunburstnewdu/sunshine-virtual-display-linux.git
cd sunshine-virtual-display-linux
bash install.sh --dry-run --connector DP-1 --pci 0000:01:00.0
```

确认无误后安装（若只有一张显卡或接口名唯一，可省略 `--pci`）：

```bash
sudo ./install.sh --connector DP-1 --pci 0000:01:00.0
sunshine-vdisp-ctl status
```

`install.sh` 写入的固定路径清单：
- `/usr/local/lib/sunshine-vdisp/sunshine_vdisp/`（Python 核心包）
- `/usr/local/bin/sunshine-vdisp-ctl`（用户侧控制入口）
- `/etc/sunshine-vdisp.conf`（仅不存在时创建，升级覆盖会保留）
- `/etc/systemd/system/sunshine-vdisp.service`（`Type=notify` 守护服务）
- `/usr/lib/systemd/system-sleep/sunshine-vdisp`（睡眠前清理钩子）

卸载命令：

```bash
bash uninstall.sh --dry-run
sudo ./uninstall.sh                 # 保留 /etc/sunshine-vdisp.conf
sudo ./uninstall.sh --purge-config  # 连同配置一并删除
```

## 在 Sunshine 中配置

默认自动读取客户端传入的 `SUNSHINE_CLIENT_WIDTH`、`SUNSHINE_CLIENT_HEIGHT`、`SUNSHINE_CLIENT_FPS`，缺失时回退 `--preset`。若要强制锁定预设分辨率可加 `--prefer-preset`，需要覆盖缩放可加 `--scale 1.5`。

### 扩展副屏模式（物理屏幕保持开启）

- `do`:
  ```bash
  /usr/local/bin/sunshine-vdisp-ctl connect --mode extend --preset 2944x1840@120
  ```
- `undo`:
  ```bash
  /usr/local/bin/sunshine-vdisp-ctl disconnect
  ```

### 仅虚拟屏模式（关掉主屏，结束或异常时自动亮回）

- `do`:
  ```bash
  /usr/local/bin/sunshine-vdisp-ctl connect --mode exclusive --preset 2944x1840@120
  ```
- `undo`:
  ```bash
  /usr/local/bin/sunshine-vdisp-ctl disconnect
  ```

## 常见问题与 TTY 救急

### 与桌面环境热插拔管理冲突

连接串流时如果弹出显示器选择窗口，或在 `--mode exclusive` 下物理内屏熄灭约 1 秒后又重新亮起，通常是桌面壳在热插拔瞬间自动套用了旧布局：

- **DMS / Dux Shell**：在「设置 → 显示」关闭 **自动选择显示器配置**（`displayProfileAutoSelect`），防止按历史双屏记录强行重新点亮内屏。
- **`niriDS` 等热插拔弹窗插件**：将「连接显示器时」设为 **无操作（Do Nothing）**。
- **`kanshi` / `shikane`**：检查是否有针对该接口组合自动打开内屏的规则。

### TTY 手动恢复

若合成器卡死导致物理屏仍未亮起，按 `Ctrl+Alt+F3` 切到 TTY 执行：

```bash
sudo systemctl restart sunshine-vdisp.service
WAYLAND_DISPLAY=wayland-1 NIRI_SOCKET="$(ls "$XDG_RUNTIME_DIR"/niri.*.sock | head -n1)" niri msg output eDP-1 on
```

## 测试与扩展

运行全套单元测试（如已安装 `edid-decode`，会自动校验 6 组桌面/平板/手机分辨率生成结果的合规性）：

```bash
python3 -m unittest discover -s tests -v
```

如需接入其他合成器，可在 [compositor.py](sunshine_vdisp/compositor.py) 中实现 `CompositorBackend` 接口。如果希望让 AI 编程助手协助部署，可让其先阅读 [docs/agent-setup.md](docs/agent-setup.md)。

## 说明与许可证

- **实测环境**：已在 CachyOS（Linux `7.3.7`、`amdgpu` 核显 `DP-1`、`niri 26.04`）上通过平板（`2944x1840@120`）与手机（`3200x1440@120`）异构分辨率 Moonlight 实机串流验收，并通过 `edid-decode --check`（0 failures、0 warnings）。
- **开发说明**：部分代码与文档在 AI 辅助下编写；所有 EDID 规范与热插拔/防黑屏逻辑均经过 `edid-decode` 检验与真实硬件手动实测验证。
- 采用 [MIT License](LICENSE) 开源（允许复制、修改与再分发，需保留版权与许可来源声明）。
