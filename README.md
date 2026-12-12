# sunshine-vdisp

English | [简体中文](README.zh-CN.md)

On-demand virtual display manager for Linux Wayland and [Sunshine](https://github.com/LizardByte/Sunshine), built with pure Python 3 standard library and the Linux kernel's native DRM `debugfs` interface.

When a stream starts, `sunshine-vdisp` computes a CVT-RBv2 timing and generates a matching EDID 1.4 / DisplayID 2.0 binary for the client's requested resolution and refresh rate (tested up to `2944x1840@120` and `3200x1440@120`), injects it into an unused GPU connector, and unplugs it cleanly when streaming ends, crashes, or the system suspends.

## Why this approach

| Approach | Boot / Login screen clean? | Per-client dynamic resolution & >655 MHz (>1080p/1440p high Hz)? | Kernel module / DKMS needed? |
|---|---|---|---|
| Kernel cmdline (`drm.edid_firmware` + `video=...:e`) | No (virtual output stays active at boot & DM) | No (fixed static binary baked into initramfs) | No |
| Out-of-tree DKMS VKMS | Yes | Often limited by 128-byte Base EDID (655.35 MHz cap) or card renumbering | Yes |
| **`sunshine-vdisp` (`debugfs` + DisplayID 2.0)** | **Yes (unplugged until stream starts)** | **Yes (dynamically upgrades to 256-byte DisplayID 2.0)** | **No** |

## Compatibility

| Layer | Status | Notes |
|---|---|---|
| **Arch / CachyOS** | Tested | Tested on Linux `7.3.7` with `systemd` and Secure Boot disabled |
| **Debian / Ubuntu / Fedora / openSUSE** | Untested | Expected to work with Python 3.10+ and `systemd`, **unless Secure Boot / kernel lockdown blocks `debugfs` writes** |
| **Immutable distros** (SteamOS, Bazzite, Silverblue, NixOS) | Not supported by `install.sh` | `/usr/local` or `/usr/lib/systemd/system-sleep` may be read-only |
| **GPU: AMD (`amdgpu`)** | Tested | Injects via unused iGPU/dGPU `DP-*` connector (`edid_override`, `force`, `trigger_hotplug`) |
| **GPU: Intel (`i915` / `xe`)** | Untested | Exposes DRM `debugfs`, may lack `trigger_hotplug` on some kernels (handled gracefully if absent) |
| **GPU: NVIDIA proprietary (`nvidia-drm`)** | Not supported | Usually does not expose writable `debugfs` `edid_override`; on dual-GPU laptops, target the unused AMD/Intel iGPU port |
| **Compositor: `niri`** | Tested | Tested on `niri 26.04` (`extend` and `exclusive` modes) |
| **Other Wayland / X11** (`--compositor none`) | Partial (untested) | Kernel hotplug + EDID works independently of DE; handle compositor `on`/`off` commands in your own `prep-cmd` or extend `sunshine_vdisp/compositor.py` |

## Architecture & Anti-Black-Screen Flow

A minimal root `systemd` service holds `debugfs` write access and exposes a group-writable Unix socket (`/run/sunshine-vdisp/ctl.sock`). Sunshine runs as your regular user — **no `sudoers` rules required**.

```mermaid
flowchart LR
    Moonlight["Moonlight Client (width/height/fps)"] -->|stream start| Sunshine["Sunshine (User Session)"]
    Sunshine -->|"prep-cmd: sunshine-vdisp-ctl"| Ctl["sunshine-vdisp-ctl"]
    Ctl -->|"JSON over /run/sunshine-vdisp/ctl.sock (no sudo)"| Daemon["sunshine-vdisp.service (root)"]
    Daemon -->|"CVT-RBv2 + EDID 1.4 / DisplayID 2.0"| Dbg["/sys/kernel/debug/dri/pci/connector/"]
    Ctl -->|"niri msg outputs / output ... on or off"| Comp["niri Compositor"]
    Sleep["systemd-sleep / SIGTERM / Watchdog"] -->|crash or suspend| Daemon
```

In `--mode exclusive`, physical displays are never turned off before the compositor confirms the virtual display is actively scanning out; on disconnect or crash, physical displays are restored before unplugging the virtual connector:

```mermaid
sequenceDiagram
    participant S as Sunshine
    participant C as sunshine-vdisp-ctl
    participant D as root daemon (debugfs)
    participant N as niri

    S->>C: connect --mode exclusive
    C->>D: inject EDID, force=on, trigger_hotplug
    D-->>C: injected
    C->>N: wait for output and enable DP-1
    N-->>C: DP-1 active (logical output ready)
    C->>N: output eDP-1 off
    Note over S,N: Stream runs, watchdog and daemon monitor Sunshine PID

    S->>C: disconnect (or watchdog / daemon triggers on crash)
    C->>N: output eDP-1 on and wait until ready
    N-->>C: eDP-1 active
    C->>D: edid_override=reset, force=unspecified, trigger_hotplug
    D-->>C: DP-1 unplugged
```

## 10-Second Pre-Flight Check

Before installing, verify your machine exposes an unused DRM connector and writable `debugfs`:

```bash
# 1. List DRM connectors and PCI addresses without root
python3 -m sunshine_vdisp.ctl probe

# 2. Check kernel lockdown (must be "[none]", not "integrity" or "confidentiality")
cat /sys/kernel/security/lockdown

# 3. Verify edid_override and force exist on your target unused connector (replace <pci> and <conn>)
sudo ls -l /sys/kernel/debug/dri/<pci>/<conn>/
```

## Installation & Uninstall

Clone the repository and preview every destination path without touching your system:

```bash
git clone https://github.com/Sunburstnewdu/sunshine-virtual-display-linux.git
cd sunshine-virtual-display-linux
bash install.sh --dry-run --connector DP-1 --pci 0000:01:00.0
```

Install (omit `--pci` if you only have one GPU or unique connector names):

```bash
sudo ./install.sh --connector DP-1 --pci 0000:01:00.0
sunshine-vdisp-ctl status
```

Files installed by `install.sh`:
- `/usr/local/lib/sunshine-vdisp/sunshine_vdisp/` (Python package)
- `/usr/local/bin/sunshine-vdisp-ctl` (CLI wrapper)
- `/etc/sunshine-vdisp.conf` (created only if absent)
- `/etc/systemd/system/sunshine-vdisp.service` (`Type=notify` daemon)
- `/usr/lib/systemd/system-sleep/sunshine-vdisp` (pre-sleep cleanup hook)

Uninstall cleanly:

```bash
bash uninstall.sh --dry-run
sudo ./uninstall.sh                 # keeps /etc/sunshine-vdisp.conf
sudo ./uninstall.sh --purge-config  # removes config too
```

## Sunshine Configuration

By default, `sunshine-vdisp-ctl` reads `SUNSHINE_CLIENT_WIDTH`, `SUNSHINE_CLIENT_HEIGHT`, and `SUNSHINE_CLIENT_FPS` from Sunshine and falls back to `--preset`. Add `--prefer-preset` to ignore client-requested modes, or `--scale 1.5` to override compositor scale.

### Extend mode (keep laptop/desktop monitor on)

- `do`:
  ```bash
  /usr/local/bin/sunshine-vdisp-ctl connect --mode extend --preset 2944x1840@120
  ```
- `undo`:
  ```bash
  /usr/local/bin/sunshine-vdisp-ctl disconnect
  ```

### Exclusive mode (virtual display only; auto-restores physical screen)

- `do`:
  ```bash
  /usr/local/bin/sunshine-vdisp-ctl connect --mode exclusive --preset 2944x1840@120
  ```
- `undo`:
  ```bash
  /usr/local/bin/sunshine-vdisp-ctl disconnect
  ```

## Troubleshooting & TTY Recovery

### Desktop hotplug managers conflict with `exclusive` mode

If a display-selector popup appears on stream start, or your physical screen turns back on ~1 second after `--mode exclusive` turns it off, another hotplug daemon is overriding `niri`:

- **DMS / Dux Shell**: Disable **Display Profile Auto Select** (`displayProfileAutoSelect`) in Display Settings so DMS does not reapply an older dual-display profile on hotplug.
- **`niriDS` or similar popup plugins**: Set the "on monitor connected" action to **Do Nothing**.
- **`kanshi` / `shikane`**: Disable profiles that automatically re-enable your physical output whenever the target connector appears.

### Manual TTY recovery

If the compositor freezes while physical outputs are disabled, switch to a TTY (`Ctrl+Alt+F3`) and run:

```bash
sudo systemctl restart sunshine-vdisp.service
WAYLAND_DISPLAY=wayland-1 NIRI_SOCKET="$(ls "$XDG_RUNTIME_DIR"/niri.*.sock | head -n1)" niri msg output eDP-1 on
```

## Testing & Extending

Run unit tests (uses `edid-decode --check` if installed to validate 128-byte EDID 1.4 and 256-byte DisplayID 2.0 binaries across 7 desktop/tablet/phone modes):

```bash
python3 -m unittest discover -s tests -v
```

To add another Wayland compositor or X11 backend, implement the `CompositorBackend` protocol in [compositor.py](sunshine_vdisp/compositor.py).

For users letting an AI coding assistant deploy this on their machine, see the guarded checklist in [docs/agent-setup.md](docs/agent-setup.md).

## Notes & License

- **Verified environments**: Tested on CachyOS (Linux `7.3.7`, `amdgpu` iGPU `DP-1`, `niri 26.04`) with both tablet (`2944x1840@120`) and phone (`3200x1440@120`) Moonlight clients, plus `edid-decode --check` (0 failures, 0 warnings).
- **Development transparency**: Parts of the implementation and documentation were drafted with AI assistance; all EDID timings and hotplug/recovery flows were verified against `edid-decode` and tested manually on real hardware.
- Licensed under the [MIT License](LICENSE).
