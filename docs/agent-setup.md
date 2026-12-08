# AI Agent Deployment Guardrails

If an AI coding assistant is helping a user inspect or deploy `sunshine-vdisp`, follow this checklist strictly.

## 1. Read-Only Pre-Flight First (No `sudo`, No Edits)

Run read-only checks before proposing installation:

```bash
python3 -m sunshine_vdisp.ctl probe
cat /sys/kernel/security/lockdown
python3 -V
systemctl --version | head -n1
```

Stop and inform the user instead of forcing installation if:
- `/sys/kernel/security/lockdown` shows `[integrity]` or `[confidentiality]` (Secure Boot lockdown blocks `debugfs` writes).
- No unused non-NVIDIA DRM connector exists (`probe` shows only `nvidia` connectors or all connectors are physically `connected`).
- The target system is immutable (`/usr/local` read-only) or lacks `systemd`.

Ask the user to verify `debugfs` nodes on the chosen unused connector:

```bash
sudo ls -l /sys/kernel/debug/dri/<pci_addr>/<connector>/
```

Confirm both `edid_override` and `force` exist.

## 2. Hard Safety Rules

- **Never** modify bootloaders (`/etc/default/limine`, GRUB, `systemd-boot`), `mkinitcpio.conf`, `/etc/fstab`, or kernel modules. `sunshine-vdisp` does not need boot changes.
- **Never** set `ALLOW_OVERRIDE=true` on a connector attached to a physical monitor.
- **Never** run `--mode exclusive` unattended on a remote session without ensuring TTY/recovery access or verifying `--mode extend` first.
- **Always** preview `bash install.sh --dry-run ...` before asking the user to run `sudo ./install.sh ...`.
- **Always** back up `~/.config/sunshine/apps.json` before editing it.

## 3. Safe Verification Order

1. Install (`sudo ./install.sh --connector <CONN> [--pci <PCI>]`) and verify `sunshine-vdisp-ctl status`.
2. Test `extend` mode first:
   - `sunshine-vdisp-ctl connect --mode extend --preset 1920x1080@60`
   - Verify output appears in compositor (`niri msg outputs`), then run `sunshine-vdisp-ctl disconnect` and verify it disappears.
3. Test `exclusive` mode with a built-in safety restore timer:
   - `sunshine-vdisp-ctl connect --mode exclusive --preset 1920x1080@60 && sleep 3 && sunshine-vdisp-ctl disconnect`
4. Only after both pass, help the user update `~/.config/sunshine/apps.json` and check for hotplug manager conflicts (such as DMS `displayProfileAutoSelect` or `niriDS`).

## 4. Clean Rollback

If anything behaves unexpectedly:

```bash
sudo ./uninstall.sh --purge-config
```

And restore the backup of `~/.config/sunshine/apps.json`.
