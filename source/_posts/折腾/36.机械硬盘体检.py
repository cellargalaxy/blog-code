#!/usr/bin/env python3
"""Linux 机械硬盘检查：交互选择、后台运行、只读扫描、自检、单文件报告。仅使用 Python 标准库。"""

import argparse
import collections
import datetime as dt
import errno
import json
import math
import mmap
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time


TEST_NAMES = {"short": "短自检", "conveyance": "运输损伤自检", "long": "长自检", "read": "全盘读取"}
FULL_TESTS = list(TEST_NAMES)


def planned_tests(args):
    selected = getattr(args, "tests", None)
    return selected if selected is not None else (["short"] if args.quick else FULL_TESTS[:])


def parse_tests(value):
    if value.strip().lower() == "info":
        return []
    items = [s.strip().lower() for s in value.split(",")]
    if not items or any(s not in TEST_NAMES for s in items):
        raise argparse.ArgumentTypeError("项目只能使用 short,conveyance,long,read；仅采集信息使用 info。")
    return [name for name in FULL_TESTS if name in items]


def ask(message, default=None):
    suffix = f" [默认 {default}]" if default is not None else ""
    try:
        value = input(message + suffix + "：").strip()
    except (EOFError, KeyboardInterrupt) as exc:
        raise RuntimeError("已取消设置，没有启动检测。") from exc
    if value.lower() in ("exit", "退出"):
        raise RuntimeError("已取消设置，没有启动检测。")
    return value or (str(default) if default is not None else "")


def choose(message, options, default=None, numbered=True):
    while True:
        labels = [f"{i}={option}" if numbered else option for i, option in enumerate(options, 1)]
        value = ask(message + "（" + "/".join(labels) + "）", default).lower()
        if numbered and value in {str(i) for i in range(1, len(options) + 1)}:
            return options[int(value) - 1]
        if value in options:
            return value
        print("输入无效，请从括号内选择；输入“退出”可取消。")


def ask_number(message, default, minimum, maximum, integral=False):
    while True:
        try:
            raw = ask(message, default)
            value = int(raw) if integral else float(raw)
            if math.isfinite(value) and minimum <= value <= maximum:
                return value
        except ValueError:
            pass
        print(f"请输入 {minimum} 至 {maximum} 之间的{'整数' if integral else '数字'}。")


def disk_candidates():
    rc, out = command(["lsblk", "-b", "-J", "-d", "-o", "NAME,PATH,MODEL,SERIAL,SIZE,TYPE,TRAN,ROTA"])
    if rc:
        raise RuntimeError("无法列出硬盘：" + out)
    try:
        rows = json.loads(out)["blockdevices"]
        return [row for row in rows if row.get("type") == "disk"
                and str(row.get("rota")).lower() in ("true", "1")]
    except (ValueError, KeyError, TypeError) as exc:
        raise RuntimeError("无法解析硬盘列表，请检查 util-linux 版本。") from exc


def pick_disk():
    rows = disk_candidates()
    if not rows:
        raise RuntimeError("没有找到机械硬盘；请检查连接，并在 Linux 宿主机运行。")
    available = {}
    print("\n可见机械硬盘（型号和序列号应与盘体标签对应）：")
    for index, row in enumerate(rows, 1):
        path = row.get("path") or "/dev/" + row["name"]
        try:
            device_info(path)
            status = "可选择"
            available[str(index)] = path
        except (OSError, RuntimeError) as exc:
            status = "不可选择：" + str(exc)
        size = int(row.get("size") or 0) / 1_000_000_000_000
        print(f"[{index}] {path} | {row.get('model') or '型号未知'} | {size:.2f} 万亿字节 | "
              f"序列号 {row.get('serial') or '未透传'} | {status}")
    if not available:
        raise RuntimeError("没有可检测的空闲整盘；请解除占用或在能访问设备的宿主机运行。")
    while True:
        value = ask("输入可选择硬盘的序号，不能留空")
        if value in available:
            return available[value]
        print("未选中可用硬盘，请重新输入上方可选择的序号。")


def identity_probe(device, smart_type):
    argv = ["smartctl"] + (["-d", smart_type] if smart_type else []) + ["-i", "-j", device]
    rc, out = command(argv)
    try:
        data = json.loads(out)
    except (ValueError, TypeError):
        raise RuntimeError("无法读取硬盘身份：" + out[-1000:])
    if not isinstance(data, dict):
        raise RuntimeError("硬盘身份数据格式异常。")
    if rc < 0 or rc in (124, 127) or rc & 3 or not data.get("serial_number"):
        messages = "; ".join(str(m.get("string", "")) for m in data.get("smartctl", {}).get("messages", []))
        raise RuntimeError("无法取得完整身份和序列号，请检查连接方式。" + messages)
    if data.get("rotation_rate") == 0 or data.get("device", {}).get("protocol") == "NVMe":
        raise RuntimeError("设备自报为固态盘，本脚本仅用于机械硬盘。")
    return data


def default_report(device):
    return Path.cwd() / f"hdd-report-{Path(device).name}-{dt.datetime.now():%Y%m%d-%H%M%S-%f}.txt"


def validate_output(output, ids):
    # 不跟随已有目标文件的符号链接，也不覆盖空文件。
    if output.exists() or output.is_symlink():
        raise RuntimeError("报告位置已经存在，请换一个新文件名。")
    parent = output.parent.resolve(strict=True)
    if not parent.is_dir():
        raise RuntimeError("报告的上级路径不是目录。")
    dev = parent.stat().st_dev
    if f"{os.major(dev)}:{os.minor(dev)}" in ids:
        raise RuntimeError("报告必须保存到另一块硬盘上。")
    if not os.access(parent, os.W_OK):
        raise RuntimeError("报告目录不可写，请选择其他目录。")
    return output


def launch_background(args, device, output, ids):
    """设置在前台完成，子进程脱离终端后重新验证设备并执行检测。"""
    output = output.absolute()
    logfile = validate_output(Path(str(output) + ".log"), ids)
    argv = [sys.executable, "-u", str(Path(__file__).resolve()), "--non-interactive",
            "--device", device, "--serial", args.serial, "--output", str(output),
            "--tests", ",".join(args.tests) or "info",
            "--max-temp", str(args.max_temp), "--max-hours", str(args.max_hours)]
    if args.smart_type:
        argv += ["--smart-type", args.smart_type]
    logfd = os.open(logfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(logfd, "w", encoding="utf-8", buffering=1) as log:
        if os.environ.get("SUDO_UID", "").isdigit() and os.environ.get("SUDO_GID", "").isdigit():
            os.fchown(log.fileno(), int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"]))
        log.write(f"后台任务提交时间：{stamp()}\n调用：{shlex.join(argv)}\n")
        try:
            child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log,
                                     stderr=subprocess.STDOUT, start_new_session=True,
                                     close_fds=True)
        except OSError as exc:
            log.write(f"后台进程启动失败：{exc}\n")
            raise
        log.write(f"后台进程号：{child.pid}\n")
    print(f"已提交后台任务，进程号：{child.pid}\n报告：{output}\n运行日志：{logfile}\n"
          "后台进程会重新检查设备和序列号；请先查看运行日志，确认检测已经开始。\n"
          "可以断开远程连接；关机、重启或休眠会中断或暂停检测，本功能不支持断点续检。\n"
          f"查看进度：{shlex.join(['tail', '-n', '40', '-f', str(logfile)])}\n"
          f"停止检测：sudo kill -TERM {child.pid}", flush=True)
    return 0


def interactive_setup(args):
    original = vars(args).copy()
    print("交互设置：输入“退出”可取消；硬盘无默认选择，不会格式化或覆盖盘内数据。")
    while True:
        selected = argparse.Namespace(**original)
        selected.device = selected.device or pick_disk()
        while True:
            try:
                _, _, ids = device_info(selected.device)
                break
            except (OSError, RuntimeError) as exc:
                print(f"设备不可用：{exc}")
                if choose("请选择下一步", ("重选硬盘", "取消"), "取消") == "取消":
                    raise RuntimeError("已取消设置，没有启动检测。")
                selected.device = pick_disk()
                selected.serial = None
                selected.smart_type = None
        if selected.smart_type is None:
            mode = choose("连接方式：通常选自动；硬盘盒不能读取健康数据时可尝试 sat",
                          ("自动", "sat", "scsi", "其他"), "自动")
            if mode == "其他":
                value = ""
                while not value:
                    value = ask("请输入 smartctl 支持的设备类型，不能留空")
                selected.smart_type = value
            else:
                selected.smart_type = None if mode == "自动" else mode
        while True:
            try:
                data = identity_probe(selected.device, selected.smart_type)
                break
            except RuntimeError as exc:
                print(exc)
                action = choose("请选择下一步", ("重选硬盘", "更改连接", "取消"), "取消")
                if action == "取消":
                    raise RuntimeError("已取消设置，没有启动检测。")
                if action == "重选硬盘":
                    selected.device = pick_disk()
                    _, _, ids = device_info(selected.device)
                    selected.serial = None
                    selected.smart_type = None
                else:
                    value = ask("输入设备类型（自动、sat、scsi 或其他 smartctl 支持的类型）", "自动")
                    selected.smart_type = None if value == "自动" else value
        serial = str(data["serial_number"])
        model = data.get("model_name") or data.get("product") or "型号未知"
        size = data.get("user_capacity", {}).get("bytes", "未知")
        print(f"\n选中设备：{selected.device}\n型号：{model}\n序列号：{serial}\n硬盘自报容量：{size} 字节")
        if selected.serial is not None and selected.serial != serial:
            print("传入序列号与所选硬盘不一致；尚未启动检测，必须重新核对并输入。")
            selected.serial = None
        if selected.serial is None:
            while ask("请核对盘体标签，并输入完整序列号（区分大小写，不能留空）") != serial:
                print("序列号不匹配，未启动检测，请重新核对。")
            selected.serial = serial
        if selected.tests is None and selected.quick is None:
            mode = choose("检查范围", ("完整", "快速", "自选", "仅信息"), "完整")
            selected.tests = (FULL_TESTS[:] if mode == "完整" else ["short"] if mode == "快速" else [])
            if mode == "自选":
                selected.tests = [name for name, title in TEST_NAMES.items()
                                  if choose("是否执行" + title, ("是", "否"), "是") == "是"]
        selected.quick = bool(selected.quick)
        if selected.max_temp is None:
            selected.max_temp = ask_number("过热停止温度，单位摄氏度", 55, 1, 60, integral=True)
        if selected.max_hours is None:
            selected.max_hours = ask_number("整个检测最长运行小时数", 72, 0.01, 720)
        if selected.output is not None:
            try:
                validate_output(selected.output, ids)
            except (OSError, RuntimeError) as exc:
                print(f"传入报告位置不可用：{exc}；需要重新选择。")
                selected.output = None
        if selected.output is None:
            suggestion = default_report(selected.device)
            while True:
                value = ask("报告文件路径，也可输入已有目录", suggestion)
                output = Path(value).expanduser()
                if output.is_dir():
                    output = output / suggestion.name
                try:
                    selected.output = validate_output(output, ids)
                    break
                except (OSError, RuntimeError) as exc:
                    print(f"报告位置不可用：{exc}；请重新输入。")
        print(f"\n即将检测：{selected.device}\n型号：{model}\n序列号：{serial}\n"
              f"检查项目：{'、'.join(TEST_NAMES[k] for k in planned_tests(selected)) or '仅采集信息'}\n"
              f"运行方式：{'后台，确认后可断开远程连接' if getattr(selected, 'background', False) else '前台'}\n"
              f"连接方式：{selected.smart_type or '自动'}\n报告：{selected.output.absolute()}\n"
              f"过热停止：{selected.max_temp}℃\n总时限：{selected.max_hours} 小时")
        action = choose("核对后输入“开始”才能启动，直接回车会取消", ("开始", "修改", "取消"), "取消", numbered=False)
        if action == "开始":
            return selected
        if action == "取消":
            raise RuntimeError("已取消设置，没有启动检测。")


def stamp():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def command(argv, timeout=120):
    try:
        p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, errors="replace", timeout=timeout,
                           env={**os.environ, "LC_ALL": "C"})
        return p.returncode, p.stdout
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or b""
        if isinstance(out, bytes):
            out = out.decode(errors="replace")
        return 124, out + "\n命令超时，输出可能不完整。"
    except OSError as exc:
        return 127, str(exc)


def read_sys(path, default="未知"):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return default


def attrs(data):
    return {a["id"]: a for a in data.get("ata_smart_attributes", {}).get("table", [])}


def dev_stats(data):
    result = {}
    for page in data.get("ata_device_statistics", {}).get("pages", []):
        pnum = page.get("number")
        for entry in page.get("table", []):
            flags = entry.get("flags", {})
            if flags.get("valid", True) is False:
                continue
            name = entry.get("name")
            val = entry.get("value")
            if name and isinstance(val, int):
                result[(pnum, entry.get("offset", name))] = (name, val, bool(flags.get("normalized")))
    return result


def phy_counters(data):
    return {
        item.get("id"): (item.get("name", f"Phy_Event_{item.get('id')}"), item.get("value"))
        for item in data.get("sata_phy_event_counters", {}).get("table", [])
        if isinstance(item.get("value"), int)
    }


def test_log(data):
    ata = data.get("ata_smart_self_test_log", {})
    for key in ("extended", "standard"):
        if ata.get(key, {}).get("table"):
            return ata[key]["table"]
    # smartmontools 的 SCSI 日志使用单独的 scsi_self_test_0 等字段。
    names = sorted((k for k in data if re.fullmatch(r"scsi_self_test_\d+", k)),
                   key=lambda k: int(k.rsplit("_", 1)[1]))
    return [data[k] for k in names]


def running(data):
    value = data.get("ata_smart_data", {}).get("self_test", {}).get("status", {}).get("value")
    return ((isinstance(value, int) and value >> 4 == 15)
            or data.get("scsi_self_test_status", {}).get("in_progress", False)
            or any(e.get("self_test_in_progress") or e.get("result", {}).get("value") == 15
                   for e in test_log(data)[:1]))


def test_result(data, kind):
    table = test_log(data)
    if not table:
        return None
    row = table[0]
    code = row.get("type", row.get("code", {})).get("value", -1)
    expected = {"short": 1, "long": 2, "conveyance": 3}[kind]
    if code not in (expected, expected + 128):
        return None
    status = row.get("status", row.get("result", {}))
    if status.get("passed") is True or status.get("value") == 0:
        return "完成且通过"
    if status.get("value") not in (None, 15) and not running(data):
        return "失败或被中断：" + status.get("string", str(status))
    return None


def device_info(device):
    path = Path(device).resolve(strict=True)
    s = path.stat()
    if not stat.S_ISBLK(s.st_mode):
        raise RuntimeError("必须指定整块硬盘设备，不能指定普通文件。")
    sysdev = Path(f"/sys/dev/block/{os.major(s.st_rdev)}:{os.minor(s.st_rdev)}")
    base = sysdev.resolve(strict=True)
    if (base / "partition").exists():
        raise RuntimeError("请指定整块硬盘，例如 /dev/sdd，不能使用 /dev/sdd1。")
    if read_sys(base / "queue/rotational") != "1":
        raise RuntimeError("目标没有被系统识别为旋转硬盘，请核对设备。")
    # 整盘、分区、映射设备的占用都会使结果不稳定。禁止自动卸载。
    nodes = [base] + [p for p in base.iterdir() if (p / "partition").exists()]
    ids = {read_sys(n / "dev") for n in nodes}
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    for row in mounts:
        fields = row.split()
        if len(fields) > 4 and fields[2] in ids:
            raise RuntimeError(f"目标或其分区已挂载在 {fields[4]}；请先在宿主机卸载。")
    for row in Path("/proc/swaps").read_text().splitlines()[1:]:
        swap = row.split()[0]
        try:
            swstat = Path(swap).stat()
            swapdev = swstat.st_rdev if stat.S_ISBLK(swstat.st_mode) else swstat.st_dev
            if f"{os.major(swapdev)}:{os.minor(swapdev)}" in ids:
                raise RuntimeError("目标正在作为交换空间使用，请先停用。")
        except FileNotFoundError:
            raise RuntimeError("无法核实交换空间的设备归属，请在宿主机运行。")
    for node in nodes:
        if list((node / "holders").iterdir()):
            raise RuntimeError("目标被磁盘阵列、卷管理或加密映射占用，请先解除占用。")
    return str(path), base, ids


class Checker:
    def __init__(self, args, device, base, report, fd):
        self.args, self.device, self.base = args, device, base
        self.report, self.fd = report, fd
        self.warnings = []
        self.tests = {}
        self.scan = "未执行"
        self.before = self.after = {}
        self.own_test = False
        self.max_seen = None
        self.deadline = time.monotonic() + args.max_hours * 3600
        self.scmd = ["smartctl"] + (["-d", args.smart_type] if args.smart_type else [])

    def log(self, message):
        self.report.write(message + "\n")
        self.report.flush()

    def progress(self, message):
        line = f"[{stamp()}] {message}"
        print(line, flush=True)
        self.log(line)

    def warn(self, message):
        if message not in self.warnings:
            self.warnings.append(message)
            self.progress("需留意：" + message)

    def capture(self, title, argv, timeout=120, tail=None):
        rc, out = command(argv, timeout)
        if tail:
            out = "\n".join(out.splitlines()[-tail:])
        self.log(f"\n--- {title} ---\n$ {shlex.join(argv)}\n退出码：{rc}\n{out}")
        return rc, out

    def smart(self, full=False):
        rc, out = command(self.scmd + ["-x" if full else "-a", "-j", self.device])
        try:
            data = json.loads(out)
        except (ValueError, TypeError):
            self.log(f"健康数据读取失败，退出码 {rc}：\n{out}")
            raise RuntimeError("未读到有效健康数据；请检查连接方式和 smartmontools 版本。")
        if not isinstance(data, dict):
            raise RuntimeError("健康数据格式异常，缺项不能判定正常。")
        # smartctl 返回位掩码；历史错误位不能按普通命令失败处理。
        if rc < 0 or rc & 3 or rc in (124, 127):
            self.log(json.dumps(data, ensure_ascii=False, indent=2))
            raise RuntimeError(f"设备访问或参数错误，smartctl 退出码 {rc}。")
        if rc & 4:
            self.warn("部分健康查询命令不受支持或读取失败；报告中的缺项不代表正常。")
        return data

    def snapshot(self, title):
        self.capture(title + "：原始文本", self.scmd + ["-x", self.device])
        data = self.smart(full=True)
        self.log(title + "：结构化原始数据\n" + json.dumps(data, ensure_ascii=False, indent=2))
        return data

    def guard(self, data):
        if self.before and data.get("serial_number") != self.before.get("serial_number"):
            raise RuntimeError("检测期间硬盘身份变化或序列号无法读取，已停止。")
        if time.monotonic() >= self.deadline:
            raise RuntimeError("达到总时限，剩余检查未完成。")
        temp = data.get("temperature", {}).get("current")
        if isinstance(temp, (int, float)):
            self.max_seen = temp if self.max_seen is None else max(self.max_seen, temp)
            if temp >= self.args.max_temp:
                raise RuntimeError(f"温度达到 {temp}℃，停止检测；请改善散热后重新运行。")
        else:
            self.warn("读不到当前温度，无法提供过热自动停止保护。")

    def selftest(self, kind):
        title = {"short": "短自检", "conveyance": "运输损伤自检", "long": "长自检"}[kind]
        self.tests[kind] = "未完成"
        before = self.smart()
        self.guard(before)
        if running(before):
            raise RuntimeError("已有自检正在运行；为避免覆盖现有检测，已停止。")
        if kind == "conveyance" and not before.get("ata_smart_data", {}).get(
                "capabilities", {}).get("conveyance_self_test_supported", False):
            self.tests[kind] = "不支持或无法确认支持，已跳过"
            self.progress(title + "：" + self.tests[kind])
            return
        if before.get("ata_smart_data", {}).get("capabilities", {}).get("self_tests_supported") is False:
            self.tests[kind] = "设备明确报告不支持，已跳过"
            self.warn(title + "：" + self.tests[kind])
            return
        self.progress("启动" + title)
        rc, _ = self.capture(title + "启动", self.scmd + ["-t", kind, self.device])
        if rc < 0 or rc in (124, 127):
            raise RuntimeError(title + "启动状态不明，已停止后续测试。")
        if rc & 7:
            self.tests[kind] = "启动失败或不支持"
            self.warn(title + "未能启动，请查看原始输出。")
            return
        self.own_test = True
        started = last_log = time.monotonic()
        log_grace = started + 180
        saw_running = False
        initial_log = test_log(before)
        last_message = None
        poll_key = "extended" if kind == "long" else kind
        est_min = before.get("ata_smart_data", {}).get("self_test", {}).get("polling_minutes", {}).get(poll_key)
        while True:
            time.sleep(15 if not saw_running else 60)
            data = self.smart()
            self.guard(data)
            active = running(data)
            saw_running |= bool(active)
            if active:
                now = time.monotonic()
                log_grace = now + 180
                status = data.get("ata_smart_data", {}).get("self_test", {}).get("status", {})
                desc = status.get("string", str(data.get("scsi_self_test_status", {})))
                message = f"{title}进行中：{desc}；温度 {data.get('temperature', {}).get('current', '未知')}℃"
                if message != last_message:
                    self.progress(message)
                    last_message = message
                    last_log = now
                elif now - last_log >= 1800:
                    elapsed_h = (now - started) / 3600
                    est_note = (f"，预计总时长约 {est_min / 60:.1f} 小时"
                                if isinstance(est_min, (int, float)) and est_min > 0 else "")
                    self.progress(f"{message}（已运行 {elapsed_h:.1f} 小时{est_note}）")
                    last_log = now
                continue
            outcome = test_result(data, kind)
            fresh = saw_running or test_log(data) != initial_log
            if fresh and outcome:
                self.own_test = False
                self.tests[kind] = outcome
                self.progress(title + "：" + outcome)
                self.log(json.dumps(data, ensure_ascii=False, indent=2))
                return
            # 不使用旧的成功日志证明本次成功；允许设备短暂延迟更新日志。
            if time.monotonic() >= min(self.deadline, log_grace):
                self.tests[kind] = "未能确认本次自检完成，不能判定通过"
                raise RuntimeError(title + "状态与日志无法确认，请查看原始输出。")
            self.progress(title + "等待日志更新")

    def zones(self):
        zoned = read_sys(self.base / "queue/zoned")
        self.log("\n--- 存储区管理方式 ---")
        for key in ("zoned", "chunk_sectors", "nr_zones", "max_open_zones", "max_active_zones"):
            self.log(f"{key}: {read_sys(self.base / ('queue/' + key))}")
        model = self.before.get("model_name") or self.before.get("product", "")
        if zoned == "host-managed":
            self.warn("系统识别为主机管理叠瓦盘，写入需要支持分区顺序写入的软件；普通硬盘的使用方式不适用。")
        elif re.search(r"HC620|HSH7214", model, re.I):
            self.warn("型号属于 HC620 系列，但系统未报告 host-managed；请核对接口、转接器与真实型号。")
        elif zoned == "host-aware":
            self.log("系统识别为主机感知分区存储设备，区域状态见下方原始查询。")
        elif zoned == "none":
            self.log("系统按普通块设备访问；仅凭此信息不能区分普通磁记录与盘内管理叠瓦记录。")
        if zoned not in ("none", "未知"):
            if shutil.which("blkzone"):
                argv = ["blkzone", "report", self.device]
                rc, output = command(argv, 180)
                lines = output.splitlines()
                if len(lines) > 20:
                    sample = "\n".join(lines[:10] + [f"...（中间省略 {len(lines) - 20} 行）..."] + lines[-10:])
                else:
                    sample = output
                self.log(f"\n--- 全部存储区状态（仅查询，共 {len(lines)} 行） ---\n"
                         f"$ {shlex.join(argv)}\n退出码：{rc}\n{sample}")
                if rc:
                    self.warn("存储区状态查询失败，分区兼容性检查不完整。")
                conditions = collections.Counter(re.findall(r"zcond:\s*(\d+)", output))
                self.log("存储区状态计数：" + str(dict(conditions)))
                if conditions["13"] or conditions["15"]:
                    self.warn(f"发现只读存储区 {conditions['13']} 个、离线存储区 {conditions['15']} 个，请重点复核。")
            else:
                self.warn("缺少 blkzone，未取得各存储区状态；可安装 util-linux 后重跑。")
            self.warn("叠瓦盘未写入区域的读取可能由固件返回零；全地址读取不等于这些区域都经过物理读写验证。")

    def scan_read(self):
        self.scan = "未完成"
        total = int(read_sys(self.base / "size", "0")) * 512
        logical = int(read_sys(self.base / "queue/logical_block_size", "512"))
        zone_sectors = int(read_sys(self.base / "queue/chunk_sectors", "0"))
        boundary = zone_sectors * 512
        if total <= 0 or total % logical:
            raise RuntimeError("系统报告的容量或扇区尺寸异常，无法执行全盘读取。")
        smart_size = self.before.get("user_capacity", {}).get("bytes")
        if smart_size and smart_size != total:
            self.warn(f"系统可见容量 {total} 字节与硬盘自报容量 {smart_size} 字节不一致。")
        self.progress(f"开始全盘只读扫描，共 {total} 字节；每分钟记录进度、速度和温度。")
        block = 8 * 1024 * 1024
        pos = good = failures = slow_reads = 0
        max_lat_ms = 0.0
        started = last = time.monotonic()
        with mmap.mmap(-1, block) as buf:
            while pos < total:
                size = min(block, total - pos)
                if boundary:
                    size = min(size, boundary - pos % boundary)
                view = memoryview(buf)[:size]
                t0 = time.monotonic()
                try:
                    count = os.preadv(self.fd, [view], pos)
                except OSError as exc:
                    if exc.errno in (errno.EINVAL, errno.EOPNOTSUPP):
                        raise RuntimeError("直接读取不受支持或对齐不兼容；未降级为缓存读取，扫描未完成。") from exc
                    failures += 1
                    self.log(f"读取失败：字节范围 [{pos}, {pos + size})，{exc}；此为失败范围，不是坏扇区数量。")
                    pos += size
                    if failures >= 16:
                        self.scan = f"未完成，已有 {failures} 个读取范围失败，提前停止"
                        self.warn(self.scan)
                        return
                    continue
                finally:
                    view.release()
                lat_ms = (time.monotonic() - t0) * 1000
                if lat_ms > max_lat_ms:
                    max_lat_ms = lat_ms
                if lat_ms >= 500:
                    slow_reads += 1
                    if slow_reads <= 20:
                        self.log(f"慢速读取：字节范围 [{pos}, {pos + count}) 耗时 {lat_ms:.0f} 毫秒。")
                if count <= 0 or count % logical:
                    raise RuntimeError(f"字节位置 {pos} 发生提前结束或非对齐短读，扫描未完成。")
                pos += count
                good += count
                now = time.monotonic()
                if now - last >= 60 or pos == total:
                    current = self.smart()
                    self.guard(current)
                    speed = good / max(now - started, 0.001) / 1_000_000
                    eta = (total - pos) / max(speed * 1_000_000, 1) / 3600
                    self.progress(f"读取进度 {pos / total:.2%}，成功 {good}/{total} 字节，"
                                  f"平均 {speed:.1f} 兆字节/秒，预计剩余 {eta:.1f} 小时，失败范围 {failures} 个，"
                                  f"慢速块 {slow_reads} 个，温度 {current.get('temperature', {}).get('current', '未知')}℃")
                    last = now
        if slow_reads:
            self.warn(f"全盘读取期间发现 {slow_reads} 个分块读取耗时超过 500 毫秒（最高 {max_lat_ms:.0f} 毫秒），需留意盘片响应延迟。")
        self.scan = ("完成且无读取错误" if not failures else f"已遍历全部地址，但有 {failures} 个范围读取失败")
        self.progress(f"全盘扫描：{self.scan}；耗时 {(time.monotonic() - started) / 3600:.2f} 小时")

    def summary(self):
        self.log("\n================ 检查汇总 ================")
        self.log(f"结束时间：{stamp()}\n全盘只读扫描：{self.scan}")
        for name, title in TEST_NAMES.items():
            result = ("未选择" if name not in planned_tests(self.args) else
                      self.scan if name == "read" else self.tests.get(name, "未执行"))
            self.log(f"{title}：{result}")
        self.log(f"检测期间采样最高温度：{self.max_seen if self.max_seen is not None else '未知'}℃")
        a, b = attrs(self.before), attrs(self.after)
        self.log("\n设备实际提供的属性：检测前 → 检测后（原始值变化；缺项不按零处理）")
        self.log("属性名称和数值由设备及工具提供，含义依厂商而定，不能只凭属性编号判断故障。")
        for key in sorted(a.keys() | b.keys()):
            title = (b.get(key) or a[key]).get("name", "厂商未命名属性")
            old, new = a.get(key, {}).get("raw", {}), b.get(key, {}).get("raw", {})
            diff = "无法计算"
            if isinstance(old.get("value"), int) and isinstance(new.get("value"), int):
                diff = f"变化 {new['value'] - old['value']:+d}"
            self.log(f"{title} [{key}]：{old.get('string', old.get('value', '缺失'))} → "
                     f"{new.get('string', new.get('value', '缺失'))}（{diff}）")
        if not a and not b:
            self.log("设备没有提供此类属性表；企业接口硬盘请结合下方缺陷及错误计数复核。")
        sa, sb = dev_stats(self.before), dev_stats(self.after)
        if sa or sb:
            self.log("\n设备统计日志（GP Log 0x04）：检测前 → 检测后")
            stat_alert_names = {
                "Number of Reported Uncorrectable Errors",
                "Number of Reallocated Logical Sectors",
                "Read Recovery Attempts",
                "Number of Mechanical Start Failures",
                "Resets Between Cmd Acceptance and Completion",
                "Number of Interface CRC Errors",
                "Time in Over-Temperature",
            }
            for key in sorted(sa.keys() | sb.keys()):
                name = (sb.get(key) or sa[key])[0]
                old_v = sa[key][1] if key in sa else None
                new_v = sb[key][1] if key in sb else None
                norm = (sb.get(key) or sa[key])[2]
                diff = f"变化 {new_v - old_v:+d}" if isinstance(old_v, int) and isinstance(new_v, int) else "无法计算"
                self.log(f"{name}：{old_v if old_v is not None else '缺失'} → "
                         f"{new_v if new_v is not None else '缺失'}（{diff}）")
                if name in stat_alert_names and not norm:
                    if isinstance(old_v, int) and isinstance(new_v, int) and new_v > old_v:
                        self.warnings.append(f"设备统计 {name} 在检测期间增加了 {new_v - old_v}（{old_v} → {new_v}）。")
                    elif (new_v or old_v or 0) > 0:
                        val = new_v if new_v is not None else old_v
                        self.warnings.append(f"设备统计 {name} 为 {val}，需结合前后变化重点复核。")
        pa = self.before.get("ata_pending_defects_log", {}).get("count")
        pb = self.after.get("ata_pending_defects_log", {}).get("count")
        if isinstance(pa, int) or isinstance(pb, int):
            self.log(f"\n待处理缺陷日志（GP Log 0x0c）数量：{pa if pa is not None else '缺失'} → {pb if pb is not None else '缺失'}")
            if (pb or pa or 0) > 0:
                self.warnings.append(f"待处理缺陷日志记录了 {pb if pb is not None else pa} 个缺陷。")
        pha, phb = phy_counters(self.before), phy_counters(self.after)
        if pha or phb:
            self.log("\nSATA 物理层事件计数（GP Log 0x11）：检测前 → 检测后")
            for key in sorted(pha.keys() | phb.keys()):
                name = (phb.get(key) or pha[key])[0]
                old_v = pha[key][1] if key in pha else None
                new_v = phb[key][1] if key in phb else None
                diff = f"变化 {new_v - old_v:+d}" if isinstance(old_v, int) and isinstance(new_v, int) else "无法计算"
                self.log(f"{name} [0x{key:04x}]：{old_v if old_v is not None else '缺失'} → "
                         f"{new_v if new_v is not None else '缺失'}（{diff}）")
                if isinstance(old_v, int) and isinstance(new_v, int) and new_v > old_v:
                    self.warnings.append(f"SATA 链路计数 {name} 在检测期间增加了 {new_v - old_v}（{old_v} → {new_v}）。")
        for field, title in (("scsi_grown_defect_list", "新增缺陷数量"),
                             ("scsi_error_counter_log", "读写与校验错误记录")):
            if field in self.before or field in self.after:
                self.log(f"{title}：\n检测前：{json.dumps(self.before.get(field, '缺失'), ensure_ascii=False)}\n"
                         f"检测后：{json.dumps(self.after.get(field, '缺失'), ensure_ascii=False)}")
        for title, data in (("检测前", self.before), ("检测后", self.after)):
            self.log(f"{title}总体健康状态：{data.get('smart_status', {}).get('passed', '未知')}")
            self.log(f"{title}通电时长：{data.get('power_on_time', {}).get('hours', '未知')} 小时")
            self.log(f"{title}通电次数：{data.get('power_cycle_count', '未知')}")
            if data.get("smart_status", {}).get("passed") is False:
                self.warnings.append(title + "硬盘自报健康失败。")
            review_names = {"reallocatedsectorct", "reallocatedeventcount", "currentpendingsector",
                            "offlineuncorrectable", "reporteduncorrect", "udmacrcerrorcount",
                            "interfacecrcerrorcount", "spinretrycount", "endtoenderror"}
            for item in attrs(data).values():
                name = item.get("name", "未知属性")
                normalized = re.sub(r"[^a-z0-9]", "", name.lower())
                val = item.get("raw", {}).get("value")
                if normalized in review_names and isinstance(val, int) and val > 0:
                    self.warnings.append(f"{title} {name} 原始值为 {val}，需结合厂商定义复核。")
                if item.get("when_failed"):
                    self.warnings.append(f"{title}属性 {item.get('name')} 有阈值失败记录。")
            defects = data.get("scsi_grown_defect_list")
            if isinstance(defects, int) and defects > 0:
                self.warnings.append(f"{title}企业接口硬盘报告新增缺陷 {defects} 个。")
            for op, counters in data.get("scsi_error_counter_log", {}).items():
                count = counters.get("total_uncorrected_errors")
                if isinstance(count, int) and count > 0:
                    self.warnings.append(f"{title} {op} 操作有 {count} 次无法纠正的错误。")
        complete = (set(("short", "long", "read")).issubset(planned_tests(self.args))
                    and self.scan == "完成且无读取错误"
                    and all(self.tests.get(k) == "完成且通过" for k in ("short", "long"))
                    and bool(self.after))
        self.log("\n检查覆盖：" + ("已完成主要只读项目，请结合异常记录复核。" if complete
                                      else "未满足完整只读检查条件，不能据此判定验收通过。"))
        self.log("\n需要复核的情况：\n" + "\n".join("- " + w for w in dict.fromkeys(self.warnings)))
        self.log("\n范围限制：未测试写入、数据写入后回读、真实可写容量及断电可靠性；"
                 "不能证明没有翻新、清除过历史记录或将来不会故障。总体健康通过不等于没有坏块。"
                 "本报告保留序列号，请仅向可信的人提供。")
        self.log("内核日志为本次启动的末尾片段，可能包含其他硬盘的记录，也可能因权限或日志轮换缺失。")
        return complete


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("--list", action="store_true", help="列出硬盘型号、容量、序列号后退出")
    p.add_argument("--device", help="整盘路径，建议使用 /dev/disk/by-id/ 下的稳定路径")
    p.add_argument("--serial", help="必须与硬盘实际序列号完全一致")
    p.add_argument("--output", type=Path, help="报告文件路径；默认写入当前目录，拒绝覆盖已有文件")
    p.add_argument("--smart-type", help="传给 smartctl -d，例如部分转接器使用 sat；直连通常不需要")
    modes = p.add_mutually_exclusive_group()
    modes.add_argument("--quick", action="store_true", default=None, help="仅采集信息和运行短自检")
    modes.add_argument("--tests", type=parse_tests, help="自选 short,conveyance,long,read；仅信息使用 info")
    interaction = p.add_mutually_exclusive_group()
    interaction.add_argument("--interactive", action="store_true", help="显式启用交互设置")
    interaction.add_argument("--non-interactive", action="store_true", help="关闭提问；设备和序列号必须提供")
    p.add_argument("--background", action="store_true", help="完成设置后脱离终端执行；另存 .log 运行日志")
    p.add_argument("--max-temp", type=int, help="采样温度达到此摄氏度时停止，默认 55")
    p.add_argument("--max-hours", type=float, help="整个检测的时限，默认 72 小时")
    args = p.parse_args(argv)
    if platform.system() != "Linux":
        p.error("请在连接硬盘的 Linux 宿主机运行。")
    if args.list:
        rc, out = command(["lsblk", "-d", "-o", "NAME,PATH,MODEL,SERIAL,SIZE,TRAN,ROTA,ZONED"])
        print(out, end="")
        return rc
    interactive = args.interactive or (not args.non_interactive and sys.stdin.isatty())
    if args.interactive and not sys.stdin.isatty():
        p.error("交互模式需要终端输入；请在宿主机终端运行，或使用 --non-interactive 并提供参数。")
    if not interactive and (not args.device or not args.serial):
        p.error("非交互运行必须同时提供 --device 与 --serial；终端直接运行可逐项选择。")
    if ((args.max_temp is not None and not 1 <= args.max_temp <= 60)
            or (args.max_hours is not None and not (math.isfinite(args.max_hours) and 0 < args.max_hours <= 720))):
        p.error("--max-temp 应为 1 至 60；--max-hours 应大于 0 且不超过 720。")
    if os.geteuid() != 0:
        p.error("读取硬盘和启动内部自检需要管理员权限，请使用 sudo python3 运行。")
    for tool in ("smartctl", "lsblk"):
        if not shutil.which(tool):
            p.error(f"缺少 {tool}；Debian/Ubuntu 可执行 sudo apt install smartmontools util-linux。")
    fd = None
    try:
        if interactive:
            args = interactive_setup(args)
        args.quick = bool(args.quick)
        args.tests = planned_tests(args)
        args.max_temp = args.max_temp if args.max_temp is not None else 55
        args.max_hours = args.max_hours if args.max_hours is not None else 72
        device, base, ids = device_info(args.device)
        output = validate_output(args.output or default_report(device), ids)
        if args.background:
            return launch_background(args, device, output, ids)
        # O_EXCL 占用整盘，拒绝内核已知的挂载和设备占用；O_DIRECT 绕过系统页缓存。
        fd = os.open(device, os.O_RDONLY | os.O_EXCL | os.O_DIRECT | os.O_CLOEXEC)
        outfd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        if os.environ.get("SUDO_UID", "").isdigit() and os.environ.get("SUDO_GID", "").isdigit():
            os.fchown(outfd, int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"]))
        with os.fdopen(outfd, "w", encoding="utf-8", buffering=1) as report:
            c = Checker(args, device, base, report, fd)
            c.progress(f"报告位置：{output.resolve()}")
            c.log(f"开始时间：{stamp()}\n进程号：{os.getpid()}\n系统：{platform.platform()}\n设备：{device}\n"
                  f"调用：{shlex.join(sys.argv)}\n检查项目：{'、'.join(TEST_NAMES[k] for k in args.tests) or '仅信息'}\n"
                  f"连接方式：{args.smart_type or '自动'}\n温度上限：{args.max_temp}℃\n总时限：{args.max_hours} 小时\n"
                  "不修改分区和文件内容；内部自检会更新硬盘自身的诊断记录。")
            problem = False
            verified = False
            try:
                c.before = c.snapshot("检测前")
                if c.before.get("serial_number") != args.serial:
                    raise RuntimeError("序列号不匹配，未启动自检和扫描。请按硬盘标签重新核对设备。")
                if (c.before.get("rotation_rate") == 0
                        or c.before.get("device", {}).get("protocol") == "NVMe"):
                    raise RuntimeError("设备自报为固态盘，未启动机械硬盘检测。")
                verified = True
                c.guard(c.before)
                if running(c.before):
                    raise RuntimeError("已有自检运行，未启动新测试，也不会终止原自检。")
                if c.before.get("smart_support", {}).get("enabled") is False:
                    raise RuntimeError("硬盘健康监测未启用，请先确认原因；脚本不会自动修改此设置。")
                c.capture("工具版本", ["smartctl", "--version"])
                c.capture("设备与分区", ["lsblk", "-b", "-O", device])
                c.capture("内核日志：检测前末尾片段", ["dmesg", "--ctime", "--level=err,warn"], 30, tail=400)
                c.zones()
                for kind in args.tests:
                    if kind == "read":
                        c.guard(c.smart())
                        c.scan_read()
                    else:
                        c.selftest(kind)
                if not set(("short", "long", "read")).issubset(args.tests):
                    c.warn("选择的项目未覆盖短自检、长自检和全盘读取，属于部分检查。")
            except (Exception, KeyboardInterrupt) as exc:
                problem = True
                c.warn("检查停止：" + (str(exc) or "用户中断或收到终止信号"))
            finally:
                if c.own_test:
                    c.capture("停止本脚本启动的自检", c.scmd + ["-X", device])
                    c.own_test = False
                if verified:
                    try:
                        c.after = c.snapshot("检测后")
                    except Exception as exc:
                        c.warn("检测后健康数据采集失败：" + str(exc))
                rc, logs = command(["dmesg", "--ctime", "--level=err,warn"], 30)
                if rc:
                    c.warn("内核日志无法读取，连接错误排查缺少此项证据。")
                c.log(f"\n--- 内核日志：检测后末尾片段，退出码 {rc} ---\n" + "\n".join(logs.splitlines()[-400:]))
                complete = c.summary()
                c.progress("报告已保存。退出码仅表示检查覆盖情况，硬盘是否可接受仍需复核报告。")
            result = 0 if complete and not problem else 2
            c.progress(f"检测进程即将退出，退出码：{result}")
            return result
    except (OSError, RuntimeError, KeyboardInterrupt) as exc:
        print(f"检查未能开始或已停止：{str(exc) or '用户取消，没有启动检测。'}", file=sys.stderr)
        return 2
    finally:
        if fd is not None:
            os.close(fd)


def stop(_signum, _frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop)
    sys.exit(main())
