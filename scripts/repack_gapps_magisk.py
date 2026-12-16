import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

UPDATES_URL = "https://raw.githubusercontent.com/mateusseiboth/lineage-pc-updates/main/updates.json"
MAGISK_API_URL = "https://api.github.com/repos/topjohnwu/Magisk/releases/latest"
RESERVE_BYTES = 64 << 20
GROW_BYTES = 256 << 20
INSTALLER_BUFFER = 256 << 10
GITHUB_ASSET_LIMIT = 1900 << 20
FOLDER = "lineage"
LIVE_ID = "live"
VOLUME_ID = "LINEAGE_PC"
BIOS_GRUB_DIR = "grub-pc"
BIOS_GRUB_PREFIX = "/pc-grub"
BIOS_GRUB_LIB = Path("/usr/lib/grub/i386-pc")
BIOS_CORE_MODULES = (
    "biosdisk", "part_msdos", "part_gpt", "fat", "exfat", "ntfs",
    "ext2", "f2fs", "btrfs", "search", "search_fs_file",
)
BIOS_ELTORITO = "boot/grub/i386-pc/eltorito.img"
BIOS_HYBRID_MBR = BIOS_GRUB_LIB / "boot_hybrid.img"
ISO_GRUB_PREFIX = "/boot/grub"
ISO_GRUB_MODULES = (
    "part_gpt", "part_msdos", "fat", "ext2", "f2fs", "btrfs", "ntfs",
    "exfat", "iso9660", "search", "search_fs_file", "search_fs_uuid",
    "normal", "linux", "configfile", "echo", "test", "all_video",
    "efi_gop", "gfxterm", "font", "gzio", "xzio", "zstd", "reboot",
    "halt", "chain", "efifwsetup", "loadenv", "sleep", "cat", "search_label",
)
BASE_CMDLINE = (
    "androidboot.hardware=pc androidboot.selinux=permissive "
    "firmware_class.path=/vendor/firmware console=tty0 loglevel=4 printk.devkmsg=on"
)
BOOT_ENTRIES = (
    ("LineageOS", f"pc.live=1 pc.id={LIVE_ID} quiet"),
    ("LineageOS (persistent: keep data on the USB stick)", f"pc.live=1 pc.id={LIVE_ID} pc.persist=1 quiet"),
    ("LineageOS (safe graphics)", f"pc.live=1 pc.id={LIVE_ID} nomodeset"),
    ("LineageOS (NVIDIA)", f"pc.live=1 pc.id={LIVE_ID} nouveau.modeset=0 quiet"),
    ("LineageOS (MacBook: Intel GPU, experimental)", f"pc.live=1 pc.id={LIVE_ID} apple_gmux.igd=1 quiet"),
    ("LineageOS (debug: serial console, kernel log)", f"pc.live=1 pc.id={LIVE_ID} loglevel=7 8250.nr_uarts=4 console=ttyS0,115200"),
    ("LineageOS (debug: adb over network)", f"pc.live=1 pc.id={LIVE_ID} androidboot.pc.adb=1"),
)
DEBLOAT_NAMES = ("CapivaRDP", "PcPrint", "PcRemote", "PcClocks")
TUNING_PROPS = (
    "profiler.force_disable_err_rpt=1",
    "profiler.force_disable_ulog=1",
    "ro.kernel.android.checkjni=0",
    "persist.sys.purgeable_assets=1",
)

BOOTSTRAP_SH = """#!/system/bin/sh
MOD_DIR="/system/etc/init/magisk"
RAMDISK="/debug_ramdisk"

case "$1" in
  post-fs-data)
    mkdir -p "$RAMDISK"
    mount -t tmpfs -o mode=0755 tmpfs "$RAMDISK" 2>/dev/null || true
    for bin in magisk magisk32 magiskpolicy busybox init-ld; do
      if [ -f "$MOD_DIR/$bin" ]; then
        cp -f "$MOD_DIR/$bin" "$RAMDISK/$bin"
        chmod 0755 "$RAMDISK/$bin"
      fi
    done
    ln -sf magisk "$RAMDISK/su"
    ln -sf magisk "$RAMDISK/resetprop"
    ln -sf magiskpolicy "$RAMDISK/supolicy"
    if [ ! -f /data/adb/magisk/util_functions.sh ]; then
      mkdir -p /data/adb/magisk
      chmod 0700 /data/adb
      cp -f "$MOD_DIR"/*.sh "$MOD_DIR"/*.jar /data/adb/magisk/ 2>/dev/null || true
      cp -f "$RAMDISK/magisk" "$RAMDISK/magisk32" "$RAMDISK/magiskpolicy" "$RAMDISK/busybox" /data/adb/magisk/ 2>/dev/null || true
      chmod 0755 /data/adb/magisk/* 2>/dev/null || true
    fi
    "$RAMDISK/magiskpolicy" --live --magisk 2>/dev/null || true
    exec "$RAMDISK/magisk" --post-fs-data
    ;;
  service)
    exec "$RAMDISK/magisk" --service
    ;;
  boot-complete)
    exec "$RAMDISK/magisk" --boot-complete
    ;;
esac
"""

MAGISK_RC = """on post-fs-data
    start logd
    exec u:r:su:s0 root root -- /system/bin/sh /system/etc/init/magisk/bootstrap.sh post-fs-data

on nonencrypted
    exec u:r:su:s0 root root -- /system/bin/sh /system/etc/init/magisk/bootstrap.sh service

on property:vold.decrypt=trigger_restart_framework
    exec u:r:su:s0 root root -- /system/bin/sh /system/etc/init/magisk/bootstrap.sh service

on property:sys.boot_completed=1
    exec u:r:su:s0 root root -- /system/bin/sh /system/etc/init/magisk/bootstrap.sh boot-complete
"""


def run(args, check=True, ok_codes=(0,)):
    done = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and done.returncode not in ok_codes:
        raise SystemExit(f"command failed ({done.returncode}): {' '.join(args[:4])}\n{done.stderr}")
    return done


def http_get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "lineage-pc-repack"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download_file(url, dest, expected_sha256=None):
    req = urllib.request.Request(url, headers={"User-Agent": "lineage-pc-repack"})
    hasher = hashlib.sha256()
    with urllib.request.urlopen(req, timeout=120) as resp, open(dest, "wb") as out:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
            if expected_sha256:
                hasher.update(chunk)
    if expected_sha256 and hasher.hexdigest().lower() != expected_sha256.lower():
        raise SystemExit(f"sha256 mismatch for {dest.name}: got {hasher.hexdigest()}")


def resolve_magisk_url(custom_url):
    if custom_url:
        return custom_url
    release = http_get_json(MAGISK_API_URL)
    for asset in release.get("assets", []):
        name = asset.get("name", "")
        if name.startswith("Magisk-") and name.endswith(".apk"):
            return asset["browser_download_url"]
    raise SystemExit("no Magisk APK asset found in latest release")


def extract_magisk(apk_path, stage_dir):
    stage_dir.mkdir(parents=True, exist_ok=True)
    bin_map = {
        "lib/x86_64/libmagisk.so": "magisk",
        "lib/x86/libmagisk.so": "magisk32",
        "lib/x86_64/libmagiskpolicy.so": "magiskpolicy",
        "lib/x86_64/libbusybox.so": "busybox",
        "lib/x86_64/libinit-ld.so": "init-ld",
    }
    with zipfile.ZipFile(apk_path, "r") as zf:
        names = set(zf.namelist())
        for src, dst in bin_map.items():
            if src in names:
                out = stage_dir / dst
                out.write_bytes(zf.read(src))
                out.chmod(0o755)
        for member in names:
            if member.startswith("assets/") and (member.endswith(".sh") or member.endswith(".jar")):
                out = stage_dir / Path(member).name
                out.write_bytes(zf.read(member))
                out.chmod(0o644)


def set_selinux_label(path, label):
    subprocess.run(["setfattr", "-n", "security.selinux", "-v", label, str(path)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def find_system_root(mnt_dir):
    if (mnt_dir / "system" / "etc" / "init").is_dir():
        return mnt_dir / "system"
    if (mnt_dir / "etc" / "init").is_dir():
        return mnt_dir
    raise SystemExit("unable to locate Android etc/init inside system.img")


def apply_debloat(sys_root):
    app_dirs = (
        sys_root / "app",
        sys_root / "priv-app",
        sys_root / "product" / "app",
        sys_root / "product" / "priv-app",
        sys_root / "system_ext" / "app",
        sys_root / "system_ext" / "priv-app",
    )
    removed = []
    for base in app_dirs:
        if not base.is_dir():
            continue
        for name in DEBLOAT_NAMES:
            target = base / name
            if target.is_dir():
                shutil.rmtree(target)
                removed.append(str(target.relative_to(sys_root)))
    return removed


def apply_build_prop_tuning(sys_root):
    prop_path = sys_root / "build.prop"
    if not prop_path.is_file():
        return
    existing = prop_path.read_text(encoding="utf-8", errors="replace")
    lines = [line for line in TUNING_PROPS if line.split("=", 1)[0] not in existing]
    if lines:
        sep = "" if existing.endswith("\n") else "\n"
        prop_path.write_text(existing + sep + "\n".join(lines) + "\n", encoding="utf-8")


def patch_system_image(system_img, magisk_stage, magisk_apk, work, do_debloat):
    run(["e2fsck", "-fy", str(system_img)], ok_codes=(0, 1))
    current_size = system_img.stat().st_size
    os.truncate(system_img, current_size + GROW_BYTES)
    run(["resize2fs", str(system_img)])

    mnt_dir = work / "mnt"
    mnt_dir.mkdir(parents=True, exist_ok=True)
    run(["mount", "-o", "loop,rw", str(system_img), str(mnt_dir)])
    try:
        debug_ramdisk = mnt_dir / "debug_ramdisk"
        debug_ramdisk.mkdir(mode=0o755, exist_ok=True)
        os.chmod(debug_ramdisk, 0o755)
        set_selinux_label(debug_ramdisk, "u:object_r:rootfs:s0")

        sys_root = find_system_root(mnt_dir)
        init_dir = sys_root / "etc" / "init"
        magisk_dir = init_dir / "magisk"
        magisk_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
        os.chmod(magisk_dir, 0o755)
        set_selinux_label(magisk_dir, "u:object_r:system_file:s0")

        for item in magisk_stage.iterdir():
            dst = magisk_dir / item.name
            shutil.copy2(item, dst)
            mode = 0o755 if item.suffix not in (".sh", ".jar") else 0o644
            os.chmod(dst, mode)
            set_selinux_label(dst, "u:object_r:system_file:s0")

        bootstrap = magisk_dir / "bootstrap.sh"
        bootstrap.write_bytes(BOOTSTRAP_SH.encode("utf-8"))
        os.chmod(bootstrap, 0o755)
        set_selinux_label(bootstrap, "u:object_r:system_file:s0")

        rc_file = init_dir / "magisk.rc"
        rc_file.write_bytes(MAGISK_RC.encode("utf-8"))
        os.chmod(rc_file, 0o644)
        set_selinux_label(rc_file, "u:object_r:system_file:s0")

        priv_app_dir = sys_root / "priv-app" / "Magisk"
        priv_app_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
        os.chmod(priv_app_dir, 0o755)
        set_selinux_label(priv_app_dir, "u:object_r:system_file:s0")
        apk_dst = priv_app_dir / "Magisk.apk"
        shutil.copy2(magisk_apk, apk_dst)
        os.chmod(apk_dst, 0o644)
        set_selinux_label(apk_dst, "u:object_r:system_file:s0")

        if do_debloat:
            removed = apply_debloat(sys_root)
            print(f"debloat removed: {removed}")
            apply_build_prop_tuning(sys_root)
    finally:
        run(["umount", str(mnt_dir)])

    run(["e2fsck", "-fy", str(system_img)], ok_codes=(0, 1))
    run(["resize2fs", "-M", str(system_img)])
    head = run(["dumpe2fs", "-h", str(system_img)]).stdout
    meta = {k.strip(): v.strip() for k, v in (line.split(":", 1) for line in head.splitlines() if ":" in line)}
    block_size = int(meta["Block size"])
    block_count = int(meta["Block count"])
    min_bytes = block_count * block_size
    final_bytes = ((min_bytes + RESERVE_BYTES + block_size - 1) // block_size) * block_size
    if final_bytes % INSTALLER_BUFFER == 0:
        final_bytes += block_size
    os.truncate(system_img, final_bytes)
    run(["resize2fs", str(system_img)])
    run(["e2fsck", "-fn", str(system_img)], ok_codes=(0,))


def grub_mkimage_bin():
    for name in ("grub-mkimage", "grub2-mkimage"):
        found = shutil.which(name)
        if found:
            return found
    raise SystemExit("grub-mkimage is missing")


def grub_cfg(folder, extra_args=""):
    entries = []
    for title, extra in BOOT_ENTRIES:
        args = " ".join(filter(None, [BASE_CMDLINE, f"pc.src={folder}", extra, extra_args]))
        entries.append(f'menuentry "{title}" {{\n    linux /{folder}/kernel {args}\n    initrd /{folder}/initrd.img\n}}\n')
    help_entry = f'menuentry "Secure Boot: help" {{\n    cat /{folder}/SECURE_BOOT.txt\n}}\n'
    return "set timeout=5\nset default=0\n\n" + "\n".join(entries) + "\n" + help_entry


def copy_bios_modules(out_dir):
    out_dir.mkdir(parents=True, exist_ok=True)
    for mod in [*BIOS_GRUB_LIB.glob("*.mod"), *BIOS_GRUB_LIB.glob("*.lst")]:
        shutil.copy2(mod, out_dir)


def build_repacked_iso(kernel, initrd, system_img, out_iso, work):
    mkimage = grub_mkimage_bin()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "00"
    uuid = "-".join([stamp[0:4], *(stamp[i:i + 2] for i in range(4, 16, 2))])

    tree = work / "iso"
    folder_dir = tree / FOLDER
    grub_dir = tree / "boot" / "grub"
    efi_boot_dir = tree / "EFI" / "BOOT"
    folder_dir.mkdir(parents=True, exist_ok=True)
    grub_dir.mkdir(parents=True, exist_ok=True)
    efi_boot_dir.mkdir(parents=True, exist_ok=True)

    shutil.copy2(kernel, folder_dir / "kernel")
    shutil.copy2(initrd, folder_dir / "initrd.img")
    os.link(system_img, folder_dir / "system.img")
    live_id_rel = f"{FOLDER}/install-{LIVE_ID}.id"
    (tree / live_id_rel).write_text(LIVE_ID + "\n", encoding="utf-8")
    (folder_dir / "SECURE_BOOT.txt").write_text("Unsigned custom Magisk build: disable Secure Boot in BIOS.\n", encoding="utf-8")

    (grub_dir / "grub.cfg").write_text(grub_cfg(FOLDER), encoding="utf-8")
    (grub_dir / "loopback.cfg").write_text(grub_cfg(FOLDER, "iso-scan/filename=${iso_path}"), encoding="utf-8")

    bios_grub_dir = folder_dir / BIOS_GRUB_DIR
    bios_early = work / "bios-early.cfg"
    bios_early.write_text(f"search --no-floppy --set=root --file {BIOS_GRUB_PREFIX}/grub.cfg\nset prefix=($root){BIOS_GRUB_PREFIX}\n", encoding="utf-8")
    copy_bios_modules(bios_grub_dir / "i386-pc")
    run([mkimage, "-O", "i386-pc", "-p", BIOS_GRUB_PREFIX, "-c", str(bios_early),
         "-o", str(bios_grub_dir / "core.img"), *BIOS_CORE_MODULES])
    shutil.copy2(BIOS_GRUB_LIB / "boot.img", bios_grub_dir / "boot.img")

    copy_bios_modules(grub_dir / "i386-pc")
    run([mkimage, "-O", "i386-pc-eltorito", "-p", ISO_GRUB_PREFIX,
         "-o", str(tree / BIOS_ELTORITO), "biosdisk", "iso9660"])

    efi_early = work / "efi-early.cfg"
    efi_early.write_text(
        f"search --no-floppy --set=root --file /{live_id_rel}\n"
        f"search --no-floppy --set=root --fs-uuid {uuid}\n"
        f"set prefix=($root){ISO_GRUB_PREFIX}\n",
        encoding="utf-8",
    )
    bootx64 = efi_boot_dir / "BOOTX64.EFI"
    run([mkimage, "-O", "x86_64-efi", "-p", ISO_GRUB_PREFIX, "-c", str(efi_early),
         "-o", str(bootx64), *ISO_GRUB_MODULES])

    efi_img = tree / "efi.img"
    run(["mkfs.vfat", "-C", "-n", VOLUME_ID, str(efi_img), str((8 << 20) // 1024)])
    run(["mmd", "-i", str(efi_img), "::/EFI", "::/EFI/BOOT"])
    run(["mcopy", "-i", str(efi_img), str(bootx64), "::/EFI/BOOT/BOOTX64.EFI"])

    run([
        "xorriso", "-as", "mkisofs", "-graft-points", f"--modification-date={stamp}",
        "-b", BIOS_ELTORITO, "-no-emul-boot", "-boot-load-size", "4", "-boot-info-table", "--grub2-boot-info",
        "--grub2-mbr", str(BIOS_HYBRID_MBR),
        "--efi-boot", "efi.img", "-efi-boot-part", "--efi-boot-image", "--protective-msdos-label",
        "-r", "-iso-level", "3", "-volid", VOLUME_ID, "-o", str(out_iso), str(tree),
    ])


def compress_output(iso_path, out_dir):
    archive = out_dir / f"{iso_path.name}.7z"
    run(["7z", "a", "-mx=5", "-mmt=on", str(archive), str(iso_path)])
    if archive.stat().st_size > GITHUB_ASSET_LIMIT:
        archive.unlink()
        run(["7z", "a", "-mx=5", "-mmt=on", "-v1900m", str(archive), str(iso_path)])
    iso_path.unlink()

    assets = sorted(p for p in out_dir.iterdir() if p.is_file() and p.name.startswith(f"{iso_path.name}.7z"))
    lines = []
    for asset in assets:
        with open(asset, "rb") as fh:
            digest = hashlib.file_digest(fh, "sha256").hexdigest()
        lines.append(f"{digest}  {asset.name}")
    (out_dir / "SHA256SUMS.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--flavor", choices=("gapps", "microg"), default="gapps")
    ap.add_argument("--debloat", action="store_true")
    ap.add_argument("--magisk-url", default="")
    ap.add_argument("--out-dir", type=Path, required=True)
    args = ap.parse_args()

    repo_root = Path(__file__).resolve().parent.parent
    args.out_dir.mkdir(parents=True, exist_ok=True)

    updates = http_get_json(UPDATES_URL)
    entry = updates["updates"][args.flavor]
    version = entry["version"]
    ota_url = entry["url"]
    ota_sha = entry["sha256"]

    with tempfile.TemporaryDirectory(prefix="pc-magisk-", dir=str(args.out_dir)) as tmp:
        work = Path(tmp)
        ota_tar = work / "ota.tar"
        print(f"downloading {ota_url}")
        download_file(ota_url, ota_tar, expected_sha256=ota_sha)

        ota_dir = work / "ota"
        ota_dir.mkdir()
        with tarfile.open(ota_tar, "r") as tf:
            tf.extractall(ota_dir, filter="data")
        ota_tar.unlink()

        kernel = next(ota_dir.rglob("kernel"))
        initrd = next(ota_dir.rglob("initrd.img"))
        sys_zst = next(ota_dir.rglob("system.img.zst"), None)
        if sys_zst:
            run(["zstd", "-d", "--rm", str(sys_zst)])
        system_img = next(ota_dir.rglob("system.img"))

        magisk_url = resolve_magisk_url(args.magisk_url)
        magisk_apk = work / "Magisk.apk"
        print(f"downloading {magisk_url}")
        download_file(magisk_url, magisk_apk)

        magisk_stage = work / "magisk_stage"
        extract_magisk(magisk_apk, magisk_stage)
        patch_system_image(system_img, magisk_stage, magisk_apk, work, args.debloat)

        iso_name = f"lineage-pc-{args.flavor}-magisk-{version}.iso"
        out_iso = args.out_dir / iso_name
        build_repacked_iso(kernel, initrd, system_img, out_iso, work)
        compress_output(out_iso, args.out_dir)

    (args.out_dir / "version.txt").write_text(version + "\n", encoding="utf-8")
    print(f"done: {iso_name}")


if __name__ == "__main__":
    main()
