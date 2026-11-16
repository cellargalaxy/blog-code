#!/usr/bin/env python3
"""交互式机械硬盘格式化与开机自动挂载工具。仅使用 Python 标准库。"""

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import sys

import hdd_check as h


MIN_KERNEL = (6, 1)
MIN_BTRFS = (6, 1)
MIN_LSBLK = (2, 38)
MAX_TEMP_C = 55

SYSTEM_MOUNT_ROOTS = (
    "/",
    "/bin",
    "/boot",
    "/dev",
    "/etc",
    "/home",
    "/lib",
    "/lib64",
    "/lost+found",
    "/media",
    "/mnt",
    "/opt",
    "/proc",
    "/root",
    "/run",
    "/sbin",
    "/sys",
    "/tmp",
    "/usr",
    "/var",
)

STRICT_FORBIDDEN_SUBTREES = (
    "/bin",
    "/boot",
    "/dev",
    "/etc",
    "/lib",
    "/lib64",
    "/lost+found",
    "/proc",
    "/root",
    "/run",
    "/sbin",
    "/sys",
    "/tmp",
    "/usr",
    "/var",
)


class CancelOperation(RuntimeError):
    """用户主动取消或输入中断。"""


def ask(message, default=None):
    """读取用户交互输入，支持输入“退出”或中断快捷键安全取消。"""
    suffix = f" [默认 {default}]" if default is not None else ""
    try:
        value = input(message + suffix + "：").strip()
    except (EOFError, KeyboardInterrupt) as exc:
        raise CancelOperation("已取消操作，未修改硬盘或系统配置。") from exc
    if value.lower() in ("exit", "quit", "退出"):
        raise CancelOperation("已取消操作，未修改硬盘或系统配置。")
    return value or (str(default) if default is not None else "")


def choose(message, options, default=None, numbered=True):
    """提供固定选项菜单，支持序号或名称选择。"""
    while True:
        labels = [f"{i}={option}" if numbered else option for i, option in enumerate(options, 1)]
        value = ask(message + "（" + "/".join(labels) + "）", default).lower()
        if numbered and value in {str(i) for i in range(1, len(options) + 1)}:
            return options[int(value) - 1]
        for option in options:
            if value == option.lower():
                return option
        print("输入无效，请从括号内选择；输入“退出”可取消。")


def find_executable(*candidates):
    """在常见管理目录与命令搜索路径中查找可执行程序。"""
    for item in candidates:
        if os.path.isabs(item):
            if os.access(item, os.X_OK):
                return item
        else:
            found = shutil.which(item)
            if found:
                return found
    return None


def parse_version(argv, minimum, label):
    """读取程序或内核版本并核对最低版本要求。"""
    rc, out = h.command(argv, timeout=30)
    if rc != 0:
        raise RuntimeError(f"无法读取{label}版本：{out.strip()}")
    match = re.search(r"(\d+)\.(\d+)", out)
    if not match:
        raise RuntimeError(f"无法解析{label}版本输出：{out.strip()}")
    version = tuple(int(part) for part in match.groups())
    if version < minimum:
        req = ".".join(str(x) for x in minimum)
        cur = ".".join(str(x) for x in version)
        raise RuntimeError(f"{label}版本过低（当前 {cur}，要求至少 {req}）。")
    return version


def resolve_by_id(device_path):
    """查找对应整块硬盘的稳定设备路径，优先返回非纯编号别名。"""
    by_id_dir = Path("/dev/disk/by-id")
    if not by_id_dir.is_dir():
        return None
    target_real = os.path.realpath(device_path)
    matches = []
    for entry in sorted(by_id_dir.iterdir()):
        if "-part" in entry.name:
            continue
        try:
            if os.path.realpath(entry) == target_real:
                matches.append(entry)
        except OSError:
            continue
    if not matches:
        return None
    preferred = [p for p in matches if not p.name.startswith("wwn-")]
    return str((preferred or matches)[0])


def list_block_disks():
    """调用系统磁盘列表工具读取整盘及分区信息。"""
    argv = [
        "lsblk", "-b", "-J", "-o",
        "NAME,PATH,MODEL,SERIAL,SIZE,TYPE,TRAN,ROTA,FSTYPE,LABEL,PTTYPE,UUID,PARTUUID,PARTLABEL,MOUNTPOINTS,ZONED",
    ]
    rc, out = h.command(argv, timeout=30)
    if rc != 0:
        raise RuntimeError("无法列出硬盘信息：" + out.strip())
    try:
        rows = json.loads(out)["blockdevices"]
    except (ValueError, KeyError, TypeError) as exc:
        raise RuntimeError("无法解析硬盘列表输出，请确认工具版本。") from exc
    return [row for row in rows if row.get("type") == "disk"]


def format_size(size_bytes):
    """将字节数格式化为直观的 TB 或 GB 单位。"""
    if not isinstance(size_bytes, int) or size_bytes <= 0:
        return "容量未知"
    if size_bytes >= 1_000_000_000_000:
        return f"{size_bytes / 1_000_000_000_000:.2f} TB"
    if size_bytes >= 1_000_000_000:
        return f"{size_bytes / 1_000_000_000:.2f} GB"
    return f"{size_bytes / 1_000_000:.2f} MB"


def collect_disk_tokens(row, by_id=None):
    """收集整盘及子分区的设备路径与标识，用于核对 /etc/fstab 是否已有条目。"""
    tokens = {"paths": set(), "realpaths": set(), "uuids": set(), "partuuids": set(),
              "labels": set(), "partlabels": set()}
    nodes = [row] + list(row.get("children") or [])
    for node in nodes:
        path = node.get("path") or (f"/dev/{node['name']}" if node.get("name") else None)
        if path:
            tokens["paths"].add(path)
            if os.path.exists(path):
                tokens["realpaths"].add(os.path.realpath(path))
        if node.get("uuid"):
            tokens["uuids"].add(node["uuid"])
        if node.get("partuuid"):
            tokens["partuuids"].add(node["partuuid"])
        if node.get("label"):
            tokens["labels"].add(node["label"])
        if node.get("partlabel"):
            tokens["partlabels"].add(node["partlabel"])
    if by_id:
        tokens["paths"].add(by_id)
        if os.path.exists(by_id):
            tokens["realpaths"].add(os.path.realpath(by_id))
    return tokens


def find_fstab_conflicts(fstab_entries, disk_tokens=None, mountpoint=None, label=None, fs_uuid=None):
    """检查 /etc/fstab 中是否存在目标盘、挂载目录、卷标或唯一标识的既有条目，防止重复添加。"""
    conflicts = []
    norm_mnt = os.path.normpath(mountpoint) if mountpoint else None
    for entry in fstab_entries:
        spec = entry["spec"]
        raw = entry["raw"]
        if norm_mnt and entry["mountpoint"] == norm_mnt:
            conflicts.append(f"挂载目录 {norm_mnt} 已存在条目：{raw}")
            continue
        upper_spec = spec.upper()
        if fs_uuid and upper_spec == f"UUID={fs_uuid.upper()}":
            conflicts.append(f"唯一标识 UUID={fs_uuid} 已存在条目：{raw}")
            continue
        if label and upper_spec == f"LABEL={label.upper()}":
            conflicts.append(f"卷标 LABEL={label} 已存在条目：{raw}")
            continue
        if disk_tokens:
            matched = False
            if "=" in spec:
                key, val = spec.split("=", 1)
                k_up = key.strip().upper()
                v_clean = val.strip()
                if ((k_up == "UUID" and v_clean in disk_tokens["uuids"])
                        or (k_up == "PARTUUID" and v_clean in disk_tokens["partuuids"])
                        or (k_up == "LABEL" and v_clean in disk_tokens["labels"])
                        or (k_up == "PARTLABEL" and v_clean in disk_tokens["partlabels"])):
                    matched = True
            elif spec in disk_tokens["paths"]:
                matched = True
            elif spec.startswith("/dev/") and os.path.exists(spec):
                if os.path.realpath(spec) in disk_tokens["realpaths"]:
                    matched = True
            if matched:
                conflicts.append(f"目标硬盘或其旧分区已在 /etc/fstab 中配置：{raw}")
    return conflicts


def _describe_existing(row):
    notes = []
    if row.get("pttype"):
        notes.append(f"分区表 {row['pttype']}")
    if row.get("fstype"):
        label = f"，卷标 {row['label']}" if row.get("label") else ""
        notes.append(f"整盘格式 {row['fstype']}{label}")
    children = row.get("children") or []
    if children:
        parts = []
        for child in children:
            mounts = [m for m in (child.get("mountpoints") or []) if m]
            m_info = f"（已挂载 {','.join(mounts)}）" if mounts else ""
            f_info = child.get("fstype") or "未格式化"
            parts.append(f"{child.get('name')}={f_info}{m_info}")
        notes.append("子分区：" + "，".join(parts))
    return "；".join(notes) if notes else "未检测到分区或文件系统"


def inspect_disk_candidates(fstab_entries):
    """扫描全部磁盘并标注可选择状态与禁止原因，防止误格式化系统盘或业务盘。"""
    rows = list_block_disks()
    candidates = []
    for row in rows:
        path = row.get("path") or f"/dev/{row['name']}"
        rota = str(row.get("rota")).lower() in ("true", "1")
        zoned = row.get("zoned") or "none"
        by_id = resolve_by_id(path)
        tokens = collect_disk_tokens(row, by_id=by_id)
        selectable = False
        reason = ""
        if not rota:
            reason = "固态盘或非旋转硬盘，已锁定禁止选择"
        else:
            try:
                _, _, _ = h.device_info(path)
                conflicts = find_fstab_conflicts(fstab_entries, disk_tokens=tokens)
                if conflicts:
                    reason = "该硬盘或分区已写入 /etc/fstab（" + conflicts[0] + "），请先核对清理后再操作"
                else:
                    selectable = True
            except (OSError, RuntimeError) as exc:
                reason = str(exc)
        candidates.append({
            "path": path,
            "by_id": by_id,
            "model": (row.get("model") or "型号未知").strip(),
            "serial": row.get("serial") or "未在列表透传",
            "size": row.get("size"),
            "zoned": zoned,
            "uuid": row.get("uuid"),
            "fstype": row.get("fstype"),
            "label": row.get("label"),
            "pttype": row.get("pttype"),
            "tokens": tokens,
            "existing_summary": _describe_existing(row),
            "selectable": selectable,
            "reason": reason,
        })
    return candidates


def pick_disk(fstab_entries):
    """向用户展示所有磁盘并强制要求从空闲机械硬盘中手动选择编号。"""
    candidates = inspect_disk_candidates(fstab_entries)
    if not candidates:
        raise RuntimeError("未检测到任何硬盘，请在连接硬盘的宿主机终端运行。")
    available = {}
    print("\n当前系统检测到的硬盘列表：")
    for idx, item in enumerate(candidates, 1):
        zoned_text = "主机管理叠瓦盘" if item["zoned"] == "host-managed" else "普通机械盘"
        status_text = "可选择" if item["selectable"] else f"不可选择：{item['reason']}"
        if item["selectable"]:
            available[str(idx)] = item
        print(
            f"[{idx}] {item['path']} | {item['model']} | {format_size(item['size'])} | "
            f"{zoned_text} | 序列号 {item['serial']}\n"
            f"    现状：{item['existing_summary']}\n"
            f"    状态：{status_text}"
        )
    if not available:
        raise RuntimeError("没有可供格式化的空闲机械硬盘；请先卸载目标盘或解除占用后重试。")
    while True:
        choice = ask("\n请输入可选择硬盘的序号（无默认选择，不能直接回车）")
        if choice in available:
            return available[choice]
        print("序号无效或该硬盘不可选择，请只输入状态为“可选择”的序号。")


def probe_and_verify_disk(device, smart_type):
    """查询硬盘实时健康状态，核实型号、序列号、温度与自检冲突。"""
    resolved_dev, base, _ = h.device_info(device)
    identity = h.identity_probe(resolved_dev, smart_type)
    rc, raw = h.command(
        ["smartctl"] + (["-d", smart_type] if smart_type else []) + ["-a", "-j", resolved_dev],
        timeout=60,
    )
    if rc < 0 or rc in (124, 127) or rc & 3:
        raise RuntimeError(f"无法读取硬盘运行状态，检查工具返回码 {rc}。")
    try:
        status_data = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise RuntimeError("硬盘状态数据解析失败。") from exc
    if h.running(status_data):
        raise RuntimeError("检测到硬盘内部自检仍在运行中，请等待体检完成并退出后再执行格式化。")
    temp = status_data.get("temperature", {}).get("current")
    if isinstance(temp, (int, float)) and temp >= MAX_TEMP_C:
        raise RuntimeError(f"硬盘当前温度 {temp}℃ 已达到或超过 {MAX_TEMP_C}℃，请先改善散热。")
    serial = str(identity["serial_number"]).strip()
    model = str(identity.get("model_name") or identity.get("product") or "型号未知").strip()
    size_bytes = identity.get("user_capacity", {}).get("bytes")
    zoned = h.read_sys(base / "queue/zoned", "none")
    by_id = resolve_by_id(resolved_dev)
    return {
        "device": resolved_dev,
        "base": base,
        "by_id": by_id,
        "model": model,
        "serial": serial,
        "size_bytes": size_bytes,
        "zoned": zoned,
        "temperature": temp,
        "smart_type": smart_type,
    }


def check_tools_and_kernel(fstype, zoned):
    """核对操作系统与格式化所需工具是否满足要求，缺项立即给出安装提示。"""
    tools = {}
    for cmd in ("lsblk", "blkid", "findmnt", "smartctl"):
        found = find_executable(f"/usr/sbin/{cmd}", f"/sbin/{cmd}", cmd)
        if not found:
            raise RuntimeError(f"缺少系统工具 {cmd}，请先在宿主机执行：sudo apt install util-linux smartmontools")
        tools[cmd] = found

    kernel_ver = parse_version(["uname", "-r"], MIN_KERNEL, "Linux 内核") if zoned == "host-managed" else None
    parse_version([tools["lsblk"], "--version"], MIN_LSBLK, "磁盘列表工具")

    if fstype == "btrfs":
        mkfs = find_executable("/usr/sbin/mkfs.btrfs", "/sbin/mkfs.btrfs", "mkfs.btrfs")
        btrfs_cli = find_executable("/usr/sbin/btrfs", "/sbin/btrfs", "/bin/btrfs", "btrfs")
        if not mkfs or not btrfs_cli:
            raise RuntimeError("缺少 Btrfs 工具，请先在宿主机执行：sudo apt install btrfs-progs")
        if zoned == "host-managed":
            parse_version([mkfs, "--version"], MIN_BTRFS, "Btrfs 格式化工具")
            if not Path("/sys/fs/btrfs/features/zoned").exists():
                raise RuntimeError("当前内核未提供 Btrfs 分区存储支持，无法安全使用主机管理叠瓦盘。")
        tools["mkfs"] = mkfs
        tools["btrfs"] = btrfs_cli
    elif fstype == "ext4":
        if zoned == "host-managed":
            raise RuntimeError("主机管理叠瓦盘不支持 ext4 文件系统，禁止格式化。")
        mkfs = find_executable("/usr/sbin/mkfs.ext4", "/sbin/mkfs.ext4", "mkfs.ext4")
        wipefs = find_executable("/usr/sbin/wipefs", "/sbin/wipefs", "wipefs")
        if not mkfs or not wipefs:
            raise RuntimeError("缺少磁盘格式化工具，请先执行：sudo apt install e2fsprogs util-linux")
        tools["mkfs"] = mkfs
        tools["wipefs"] = wipefs
    else:
        raise RuntimeError(f"不支持的文件系统类型：{fstype}")

    if zoned != "host-managed" and "wipefs" not in tools:
        wipefs = find_executable("/usr/sbin/wipefs", "/sbin/wipefs", "wipefs")
        if not wipefs:
            raise RuntimeError("缺少签名清理工具 wipefs，请先执行：sudo apt install util-linux")
        tools["wipefs"] = wipefs

    return tools, kernel_ver


def validate_label(label, fstype, fstab_entries=None):
    """检查小写卷标规范、长度限制以及是否与既有开机挂载配置冲突。"""
    if not label:
        raise ValueError("卷标不能为空。")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", label):
        raise ValueError("卷标只能使用小写字母、数字、下划线或短横线，且以小写字母或数字开头（例如 hc620）。")
    encoded = label.encode("utf-8")
    limit = 16 if fstype == "ext4" else 255
    if len(encoded) > limit:
        raise ValueError(f"{fstype} 卷标长度不能超过 {limit} 字节。")
    if fstab_entries:
        conflicts = find_fstab_conflicts(fstab_entries, label=label)
        if conflicts:
            raise ValueError(conflicts[0])
    return label


def parse_fstab(text):
    """解析 /etc/fstab 中的有效挂载条目。"""
    entries = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) < 2:
            continue
        entries.append({
            "spec": parts[0],
            "mountpoint": os.path.normpath(parts[1]),
            "fstype": parts[2] if len(parts) > 2 else "",
            "options": parts[3] if len(parts) > 3 else "",
            "raw": raw_line,
        })
    return entries


def validate_mountpoint(raw_path, fstab_entries):
    """严格校验挂载目录，拒绝系统目录、已有挂载点及非空目录。"""
    text = raw_path.strip()
    if not text.startswith("/"):
        raise ValueError("挂载路径必须是绝对路径，例如 /mnt/hc620。")
    norm = os.path.normpath(text)
    if norm in SYSTEM_MOUNT_ROOTS:
        raise ValueError(f"禁止直接挂载到系统根目录或公共父目录：{norm}，请指定具体子目录例如 /mnt/hc620。")
    for prefix in STRICT_FORBIDDEN_SUBTREES:
        if norm == prefix or norm.startswith(prefix + "/"):
            raise ValueError(f"禁止将硬盘挂载到系统目录内部：{norm}。")
    if any(entry["mountpoint"] == norm for entry in fstab_entries):
        raise ValueError(f"开机挂载配置文件中已存在该挂载路径：{norm}。")
    rc, _ = h.command(["findmnt", "--mountpoint", norm], timeout=15)
    if rc == 0:
        raise ValueError(f"该目录当前已处于挂载状态：{norm}。")
    path = Path(norm)
    if path.is_symlink():
        raise ValueError("挂载路径不能是符号链接。")
    if path.exists():
        if not path.is_dir():
            raise ValueError(f"挂载路径已存在且不是目录：{norm}。")
        if any(path.iterdir()):
            raise ValueError(f"目录 {norm} 非空；为避免挂载后遮盖已有文件，请选择空目录或新路径。")
    return norm


def resolve_owner(username):
    """验证目录归属系统用户是否存在，并返回用户编号与主组编号。"""
    try:
        pw = pwd.getpwnam(username)
    except KeyError as exc:
        raise ValueError(f"系统用户不存在：{username}") from exc
    return pw.pw_name, pw.pw_uid, pw.pw_gid


def build_fstab_line(fs_uuid, mountpoint, fstype):
    """生成使用文件系统唯一标识的开机自动挂载配置行。"""
    options = "defaults,noatime,nofail,x-systemd.device-timeout=30s"
    passno = "0" if fstype == "btrfs" else "2"
    return f"UUID={fs_uuid} {mountpoint} {fstype} {options} 0 {passno}"


def configure_scheduler_if_needed(base, kernel_ver):
    """为主机管理叠瓦盘优先启用 mq-deadline 调度器，兼容旧内核要求。"""
    scheduler = base / "queue/scheduler"
    if not scheduler.exists():
        return
    choices = scheduler.read_text().replace("[", "").replace("]", "").split()
    if "mq-deadline" in choices:
        scheduler.write_text("mq-deadline\n")
    elif kernel_ver is not None and kernel_ver < (6, 10):
        raise RuntimeError("当前内核需要 mq-deadline 磁盘调度器，但目标设备未提供该选项。")


def check_exclusive_open(device):
    """尝试以独占方式打开设备，防止与其他进程写入或挂载冲突。"""
    fd = os.open(device, os.O_RDONLY | os.O_EXCL | os.O_CLOEXEC)
    os.close(fd)


def execute_format(info, fstype, label, tools, kernel_ver):
    """再次核验设备状态后执行不可逆格式化，并读取新生成的唯一标识。"""
    fresh = probe_and_verify_disk(info["device"], info["smart_type"])
    if fresh["serial"] != info["serial"] or fresh["zoned"] != info["zoned"]:
        raise RuntimeError("操作期间检测到目标硬盘状态或序列号发生变化，已紧急中止。")
    check_exclusive_open(fresh["device"])

    if fresh["zoned"] == "host-managed":
        configure_scheduler_if_needed(fresh["base"], kernel_ver)
        cmd = [tools["mkfs"], "-f", "-O", "zoned", "-d", "single", "-m", "dup", "-L", label, fresh["device"]]
    else:
        wipe_rc, wipe_out = h.command([tools["wipefs"], "-a", fresh["device"]], timeout=60)
        if wipe_rc != 0:
            raise RuntimeError("清理旧分区签名失败：" + wipe_out.strip())
        if fstype == "btrfs":
            cmd = [tools["mkfs"], "-f", "-d", "single", "-m", "dup", "-L", label, fresh["device"]]
        else:
            cmd = [tools["mkfs"], "-F", "-L", label, fresh["device"]]

    print("\n正在格式化硬盘，请勿断电或拔线...", flush=True)
    rc, out = h.command(cmd, timeout=600)
    if rc != 0:
        raise RuntimeError("格式化命令执行失败：\n" + out.strip())
    print(out.strip())

    udevadm = find_executable("/usr/bin/udevadm", "/bin/udevadm", "udevadm")
    if udevadm:
        h.command([udevadm, "settle"], timeout=30)

    rc_id, out_id = h.command([tools["blkid"], "-p", "-s", "UUID", "-o", "value", fresh["device"]], timeout=30)
    fs_uuid = out_id.strip()
    if rc_id != 0 or not fs_uuid:
        raise RuntimeError("格式化看似完成，但无法读取新文件系统唯一标识：" + out_id.strip())
    return fs_uuid


def setup_mount_and_fstab(fs_uuid, mountpoint, fstype, owner_uid, owner_gid, enable_fstab,
                          tools, fstab_path=Path("/etc/fstab"), label=None, disk_tokens=None):
    """创建安全空挂载点、写入开机配置（可选）、挂载硬盘并验证结果，失败自动回滚。"""
    mnt_path = Path(mountpoint)
    mnt_path.mkdir(parents=True, exist_ok=True)
    if any(mnt_path.iterdir()):
        raise RuntimeError(f"挂载点 {mountpoint} 出现非空内容，已停止挂载。")
    # 挂载前将底层空目录设为仅管理员只读，防止日后万一脱盘未挂载时普通程序误写入系统盘。
    os.chown(mnt_path, 0, 0)
    os.chmod(mnt_path, 0o555)

    backup_path = None
    original_text = None
    if enable_fstab:
        original_text = fstab_path.read_text(encoding="utf-8") if fstab_path.exists() else ""
        entries = parse_fstab(original_text)
        conflicts = find_fstab_conflicts(
            entries, disk_tokens=disk_tokens, mountpoint=mountpoint, label=label, fs_uuid=fs_uuid
        )
        if conflicts:
            raise RuntimeError("配置冲突，已阻止重复写入 /etc/fstab：\n" + "\n".join(conflicts))
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_path = fstab_path.parent / f"{fstab_path.name}.bak.{stamp}"
        shutil.copy2(fstab_path, backup_path) if fstab_path.exists() else backup_path.write_text("", encoding="utf-8")

        new_line = build_fstab_line(fs_uuid, mountpoint, fstype)
        sep = "" if (not original_text or original_text.endswith("\n")) else "\n"
        updated = f"{original_text}{sep}# 由交互式磁盘初始化工具添加（{stamp}）\n{new_line}\n"
        tmp_fstab = fstab_path.parent / f".{fstab_path.name}.tmp.{os.getpid()}"
        tmp_fstab.write_text(updated, encoding="utf-8")
        os.chmod(tmp_fstab, 0o644)
        os.replace(tmp_fstab, fstab_path)

    try:
        if enable_fstab:
            verify_rc, verify_out = h.command([tools["findmnt"], "--verify", "--fstab", str(fstab_path)], timeout=30)
            if verify_rc != 0:
                raise RuntimeError("开机挂载表语法校验失败：\n" + verify_out.strip())
            systemctl = find_executable("/usr/bin/systemctl", "/bin/systemctl", "systemctl")
            if systemctl and Path("/run/systemd/system").is_dir():
                h.command([systemctl, "daemon-reload"], timeout=30)
            mnt_rc, mnt_out = h.command(["mount", mountpoint], timeout=60)
        else:
            mnt_rc, mnt_out = h.command(["mount", "-t", fstype, "-o", "noatime", f"UUID={fs_uuid}", mountpoint], timeout=60)

        if mnt_rc != 0:
            raise RuntimeError("执行挂载失败：\n" + mnt_out.strip())

        chk_rc, chk_out = h.command([tools["findmnt"], "-n", "-o", "UUID,FSTYPE", "--mountpoint", mountpoint], timeout=15)
        parts = chk_out.strip().split()
        if chk_rc != 0 or len(parts) < 2 or parts[0] != fs_uuid or parts[1] != fstype:
            raise RuntimeError(f"挂载校验未通过，实际挂载结果与预期不符：{chk_out.strip()}")

        os.chown(mnt_path, owner_uid, owner_gid)
        os.chmod(mnt_path, 0o755)
    except Exception:
        if enable_fstab and backup_path is not None and original_text is not None:
            tmp_restore = fstab_path.parent / f".{fstab_path.name}.restore.{os.getpid()}"
            tmp_restore.write_text(original_text, encoding="utf-8")
            os.chmod(tmp_restore, 0o644)
            os.replace(tmp_restore, fstab_path)
            print(f"\n挂载阶段出现异常，已自动从备份还原 {fstab_path}。", file=sys.stderr)
        raise

    return str(backup_path) if backup_path else None


def verify_mounted_rw(mountpoint, fstype, tools):
    """写入临时小文件并回读校验，确认新挂载的文件系统可正常读写。"""
    probe_file = Path(mountpoint) / f".init-verify-{os.getpid()}.tmp"
    payload = b"hc620-mount-read-write-verify\n"
    try:
        with open(probe_file, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        read_back = probe_file.read_bytes()
        if read_back != payload:
            raise RuntimeError("读写自检失败：回读内容与写入内容不一致。")
    finally:
        if probe_file.exists():
            probe_file.unlink()

    if fstype == "btrfs":
        rc, out = h.command([tools["btrfs"], "device", "stats", mountpoint], timeout=30)
        if rc != 0:
            raise RuntimeError("无法查询文件系统错误统计：" + out.strip())
        for line in out.splitlines():
            tokens = line.strip().split()
            if tokens and tokens[-1].isdigit() and int(tokens[-1]) != 0:
                raise RuntimeError(f"文件系统检测到非零错误计数：{line.strip()}")


def default_label_for(item):
    model = item["model"].upper()
    if "HSH721414ALN6M0" in model or "HC620" in model:
        return "hc620"
    return "data"


def default_owner_username():
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user and sudo_user != "root":
        try:
            pwd.getpwnam(sudo_user)
            return sudo_user
        except KeyError:
            pass
    return "root"


def print_scope_banner():
    """启动时输出脚本适用范围、文件系统选定规则、命名规范及防重入说明。"""
    print(
        "================ 交互式硬盘格式化与开机自动挂载工具 ================\n"
        "适用范围说明（任意步骤输入“退出”均可立即安全中止）：\n"
        "  支持硬盘：Linux 宿主机直连的空闲整块机械硬盘（涵盖主机管理叠瓦盘与普通机械盘）。\n"
        "  禁止范围：自动锁定固态硬盘、已挂载任意分区的盘、交换空间盘、阵列/卷管理/加密占用盘，\n"
        "            以及已写入 /etc/fstab 开机挂载表的盘；不支持保留原有分区只格式化单个分区。\n"
        "文件格式选定规则：\n"
        "  主机管理叠瓦盘（例如 HC620）：强制整盘采用 Btrfs 分区存储模式（数据单份、元数据双份，不建分区表）。\n"
        "  普通机械硬盘：由你选择 ext4（默认推荐）或普通 Btrfs 整盘格式化。\n"
        "命名与挂载规范：\n"
        "  卷标强制使用全小写（例如 hc620），挂载目录自动设为 /mnt/硬盘卷标（例如 /mnt/hc620），\n"
        "  并在写入 /etc/fstab 前核验盘符、唯一标识、卷标与挂载目录，避免重复添加条目。\n"
        "===================================================================="
    )


def interactive_flow():
    """引导用户完成选盘、核对、参数配置、双重确认、格式化、自动挂载和写入校验。"""
    if os.geteuid() != 0:
        raise RuntimeError("必须使用管理员权限运行，请执行：sudo python3 " + sys.argv[0])

    print_scope_banner()
    fstab_path = Path("/etc/fstab")
    fstab_text = fstab_path.read_text(encoding="utf-8") if fstab_path.exists() else ""
    fstab_entries = parse_fstab(fstab_text)

    selected = pick_disk(fstab_entries)
    mode = choose("读取硬盘身份信息的连接方式（通常直接回车选自动）", ("自动", "sat", "scsi"), "自动")
    smart_type = None if mode == "自动" else mode
    info = probe_and_verify_disk(selected["path"], smart_type)

    print(
        f"\n已读取硬盘真实身份：\n"
        f"  当前盘符：{info['device']}\n"
        f"  稳定路径：{info['by_id'] or '未生成，将使用文件系统唯一标识'}\n"
        f"  硬盘型号：{info['model']}\n"
        f"  序列号  ：{info['serial']}\n"
        f"  容量    ：{format_size(info['size_bytes'])}（{info['size_bytes']} 字节）\n"
        f"  当前温度：{info['temperature']}℃\n"
        f"  管理方式：{'主机管理叠瓦盘（需整盘 Btrfs 分区存储模式）' if info['zoned'] == 'host-managed' else '普通机械硬盘'}\n"
        f"  现有内容：{selected['existing_summary']}"
    )

    while ask("\n防误操作核对：请照上方或盘体标签手动输入完整序列号（区分大小写，不能留空）") != info["serial"]:
        print("序列号不匹配，未执行任何修改，请重新核对。")

    if info["zoned"] == "host-managed":
        fstype = "btrfs"
        print("\n格式规则触发：检测到主机管理叠瓦盘，已强制选定整盘 Btrfs 分区存储模式（数据单份、元数据双份，不建分区表）。")
    else:
        fstype = choose("\n格式规则触发：检测到普通机械硬盘，请选择文件系统类型", ("ext4", "btrfs"), "ext4")

    tools, kernel_ver = check_tools_and_kernel(fstype, info["zoned"])

    suggested_label = default_label_for(info)
    while True:
        try:
            label = validate_label(
                ask("请输入新硬盘小写卷标（挂载目录将自动设为 /mnt/硬盘卷标）", suggested_label),
                fstype,
                fstab_entries=fstab_entries,
            )
            mountpoint = validate_mountpoint(f"/mnt/{label}", fstab_entries)
            break
        except ValueError as exc:
            print(f"卷标或挂载目录不可用：{exc}")
    print(f"挂载目录已按规范设定为：{mountpoint}")

    suggested_owner = default_owner_username()
    while True:
        try:
            owner_name, owner_uid, owner_gid = resolve_owner(ask("挂载后目录归属给哪个系统用户读写", suggested_owner))
            break
        except ValueError as exc:
            print(f"用户无效：{exc}")

    enable_fstab = choose("是否写入 /etc/fstab 设置开机自动挂载", ("是", "否"), "是") == "是"

    print("\n================ 最终破坏性操作清单 ================")
    print(f"目标硬盘：{info['device']}（稳定路径 {info['by_id'] or '无'}）")
    print(f"型号与序列号：{info['model']} | {info['serial']}")
    print(f"硬盘容量：{format_size(info['size_bytes'])}")
    print(f"已有数据状态：{selected['existing_summary']}（格式化将彻底清除原有数据）")
    print(f"目标格式：{'整盘 Btrfs 分区存储模式（数据单份、元数据双份）' if info['zoned'] == 'host-managed' else f'整盘 {fstype}'}")
    print(f"新卷标：{label}")
    print(f"挂载目录：{mountpoint}（归属用户 {owner_name}）")
    print(f"开机自动挂载：{'是（按新生成的文件系统唯一标识写入 /etc/fstab，带 noatime,nofail 与 30 秒超时保护）' if enable_fstab else '否（仅本次临时挂载）'}")
    print("====================================================")

    expected_confirm = f"确认格式化 {info['serial']}"
    user_confirm = ask(f"最后确认：输入“{expected_confirm}”并回车才开始执行，其他任何输入或直接回车均取消")
    if user_confirm != expected_confirm:
        raise CancelOperation("口令未匹配，已取消所有操作，硬盘数据完好无损。")

    fs_uuid = execute_format(info, fstype, label, tools, kernel_ver)
    backup_path = setup_mount_and_fstab(
        fs_uuid, mountpoint, fstype, owner_uid, owner_gid, enable_fstab, tools,
        fstab_path=fstab_path, label=label, disk_tokens=selected.get("tokens"),
    )
    verify_mounted_rw(mountpoint, fstype, tools)

    print("\n================ 初始化与挂载全部完成 ================")
    print(f"设备与标识：{info['device']} | UUID={fs_uuid}")
    print(f"挂载目录：{mountpoint}（已验证读写正常，属主 {owner_name}）")
    if enable_fstab:
        print(f"开机自动挂载：已写入 {fstab_path}（原文件已备份至 {backup_path}）")
    if info["zoned"] == "host-managed":
        print("叠瓦盘日常提示：不要对该盘重新建立分区表，使用下载或存储软件时务必关闭磁盘空间预分配。")
    print("======================================================")


def main(argv=None):
    parser = argparse.ArgumentParser(description="交互式机械硬盘防呆格式化与开机自动挂载工具")
    parser.parse_args(argv)
    try:
        interactive_flow()
        return 0
    except CancelOperation as exc:
        print(f"\n{exc}")
        return 1
    except Exception as exc:
        print(f"\n停止：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
