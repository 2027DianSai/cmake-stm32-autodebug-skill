#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""env_doctor —— cmake-stm32-autodebug-skill 的环境体检

检查 6 类：
  1) 工具链：gcc/gdb/cmake/ninja/python/pyocd/openocd（存在 + 版本门禁）
  2) OpenOCD scripts 目录（interface/target 配置文件是否在）
  3) 调试探针（ST-Link 等）是否枚举
  4) 串口：列表 + 目标串口是否被占用
  5) 残留进程（pyocd/openocd 占着探针）
  6) 工程：CMakePresets、构建产物、产物是否比源码新
  （可选 --probe-net：实测各下载源连通性）

用法：
  python scripts/env_doctor.py                    人读
  python scripts/env_doctor.py --json             机器读（AI 用）
  python scripts/env_doctor.py --project <path>   指定工程目录
  python scripts/env_doctor.py --config <file>    指定 project.json
  python scripts/env_doctor.py --allow-no-probe   允许未连接调试探针（仅编译预检用）
  python scripts/env_doctor.py --allow-no-serial  允许串口未连接/未安装 pyserial（仅编译预检用）
  python scripts/env_doctor.py --allow-stale      允许产物缺失或过期（flash_loop 编译前预检用）
  python scripts/env_doctor.py --install-hints    只打印缺项的安装命令
  python scripts/env_doctor.py --probe-net        额外测网络源
  python scripts/env_doctor.py --fix --yes        结束残留 pyocd/openocd 进程（必须带 --yes）

退出码：0 = 必需项齐全；6 = 缺必需项/探针不可用（对应 skill 的 CONFIG 类错误）
"""
from __future__ import annotations

import csv
import errno
import glob
import io
import json
import os
import platform
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL_ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

try:
    import toolresolve as TR
except Exception as e:                                   # noqa: BLE001
    print("[FATAL] 无法 import toolresolve.py: %s" % e)
    sys.exit(6)

IS_WIN = (os.name == "nt")

# ---------------------------------------------------------------- 安装指引
# verified: True = 本机实测可用；"partial" = 镜像存在但内容不全；False = 未验证
INSTALL_HINTS = {
    "gcc": [
        {"source": "winget (xpack)", "verified": False,
         "cmd": 'winget install -e --id xpack-dev-tools.arm-none-eabi-gcc'},
        {"source": "ARM 官方", "verified": True,
         "url": "https://developer.arm.com/downloads/-/arm-gnu-toolchain-downloads"},
        {"source": "MSYS2 pacman", "verified": "partial",
         "cmd": 'pacman -S mingw-w64-x86_64-arm-none-eabi-gcc',
         "note": "镜像根 https://mirrors.tuna.tsinghua.edu.cn/msys2/ 可用，但具体包名请现场确认"},
    ],
    "gdb": [{"source": "随 ARM GCC 工具链附带", "verified": True, "note": "装 gcc 即可，无需单独装"}],
    "cmake": [
        {"source": "pip 清华源", "verified": True,
         "cmd": 'python -m pip install cmake -i https://pypi.tuna.tsinghua.edu.cn/simple'},
        {"source": "pip 阿里源", "verified": True,
         "cmd": 'python -m pip install cmake -i https://mirrors.aliyun.com/pypi/simple/'},
    ],
    "ninja": [
        {"source": "pip 清华源", "verified": True,
         "cmd": 'python -m pip install ninja -i https://pypi.tuna.tsinghua.edu.cn/simple'},
    ],
    "python": [
        {"source": "官网", "verified": True, "url": "https://www.python.org/downloads/"},
        {"source": "微软商店", "verified": False, "cmd": 'winget install -e --id Python.Python.3.12'},
    ],
    "pyocd": [
        {"source": "pip 清华源", "verified": True,
         "cmd": 'python -m pip install pyocd pyserial -i https://pypi.tuna.tsinghua.edu.cn/simple'},
        {"source": "pip 阿里源", "verified": True,
         "cmd": 'python -m pip install pyocd pyserial -i https://mirrors.aliyun.com/pypi/simple/'},
    ],
    "cubemx": [
        {"source": "ST 官网（需 ST 账号）", "verified": True,
         "url": "https://www.st.com/en/development-tools/stm32cubemx.html",
         "note": "改 .ioc / 重新生成 Core+Drivers 时必需；纯命令行编译可以不装"},
    ],
    "cubeprog": [
        {"source": "ST 官网（需 ST 账号）", "verified": True,
         "url": "https://www.st.com/en/development-tools/stm32cubeprog.html",
         "note": "openocd 因 VTREF 偏低连不上时的备选烧录器（它不做电压门槛检查）"},
    ],
    "clion": [
        {"source": "JetBrains 官网（学生可申请免费）", "verified": True,
         "url": "https://www.jetbrains.com/clion/download/",
         "note": "可选；CLion 自带 cmake/ninja，也可用它的工具链"},
    ],
    "vscode": [
        {"source": "微软官网", "verified": True,
         "url": "https://code.visualstudio.com/download",
         "note": "可选；配 CMake Tools / Cortex-Debug 扩展更顺手"},
    ],
    "openocd": [
        {"source": "winget (xpack) ★本机实测", "verified": True,
         "cmd": 'winget install -e --id xpack-dev-tools.openocd-xpack'},
        {"source": "xpack releases", "verified": True,
         "url": "https://github.com/xpack-dev-tools/openocd-xpack/releases"},
        {"source": "清华 github-release 镜像", "verified": False,
         "note": "实测该镜像站【不收录】xpack-dev-tools，不要指望这条路"},
    ],
}

DEFAULT_SOURCES = [
    {"name": "pypi-tuna", "url": "https://pypi.tuna.tsinghua.edu.cn/simple/pyocd/", "verified": True},
    {"name": "pypi-aliyun", "url": "https://mirrors.aliyun.com/pypi/simple/pyocd/", "verified": True},
    {"name": "github", "url": "https://github.com/xpack-dev-tools/openocd-xpack/releases", "verified": True},
    {"name": "arm-official", "url": "https://developer.arm.com/downloads/-/arm-gnu-toolchain-downloads", "verified": True},
]


# ------------------------------------------------------------------ 小工具
def run(cmd, timeout=25):
    try:
        r = subprocess.run(cmd, shell=isinstance(cmd, str),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=timeout)
        return r.returncode, r.stdout.decode("utf-8", "replace")
    except Exception as e:                              # noqa: BLE001
        return -1, str(e)


def find_project(start=None):
    """从当前目录向上找含 CMakePresets.json 或 CMakeLists.txt 的目录"""
    d = os.path.abspath(start or os.getcwd())
    for _ in range(8):
        if os.path.isfile(os.path.join(d, "CMakePresets.json")) or \
           os.path.isfile(os.path.join(d, "CMakeLists.txt")):
            return d
        nd = os.path.dirname(d)
        if nd == d:
            break
        d = nd
    return None


def newest_mtime(root):
    """统计会影响固件产物的源码/构建脚本最新修改时间（排除 IDE/生成物目录）"""
    newest = 0.0
    src_exts = (".c", ".h", ".cpp", ".hpp", ".s", ".ld", ".cmake")
    exact_names = {"cmakelists.txt", "cmakepresets.json", "cmakeuserpresets.json"}
    skip = {"build", ".git", "__pycache__", "Drivers", ".cmsk", ".vscode", ".idea"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [x for x in dirnames if x not in skip and not x.startswith("cmake-build-")]
        for fn in filenames:
            low = fn.lower()
            if low.endswith(src_exts) or low in exact_names:
                try:
                    newest = max(newest, os.path.getmtime(os.path.join(dirpath, fn)))
                except OSError:
                    pass
    return newest


def resolve_artifact_path(proj, pattern):
    """支持字面路径和 glob 通配（如 build/Release/*.elf）；多个命中时取最新"""
    if not pattern:
        return None
    full = pattern if os.path.isabs(pattern) else os.path.join(proj, pattern)
    if any(ch in pattern for ch in ("*", "?", "[")):
        hits = [p for p in glob.glob(full) if os.path.isfile(p)]
        if not hits:
            return None
        hits.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        return os.path.abspath(hits[0])
    return os.path.abspath(full) if os.path.isfile(full) else None


def list_serial_ports():
    try:
        import serial.tools.list_ports as lp
    except Exception:                                   # noqa: BLE001
        return None
    return [(p.device, p.description or "") for p in lp.comports()]


def port_busy(port, baud=115200):
    try:
        import serial
    except Exception:                                   # noqa: BLE001
        return None, "pyserial 未安装，无法判断"
    try:
        s = serial.Serial(port, baud, timeout=0.1)
        s.close()
        return False, "空闲"
    except Exception as e:                              # noqa: BLE001
        msg = str(e)
        err_no = getattr(e, "errno", None)
        if err_no in (errno.EACCES, errno.EBUSY) or \
           "Permission" in msg or "拒绝访问" in msg or "Access is denied" in msg or \
           "Device or resource busy" in msg:
            return True, "被占用"
        if "FileNotFound" in msg or "找不到" in msg or "could not open port" in msg:
            return None, "不存在"
        return None, msg[:60]


def detect_probe(cfg=None):
    """先问 pyocd；pyocd 不在就问系统 USB"""
    out = {"backend": None, "found": False, "detail": ""}
    pyocd = TR.find_tool("pyocd", cfg)
    if pyocd:
        rc, txt = run([pyocd, "list"], 40)
        out["backend"] = "pyocd"
        # ★ pyOCD 输出的是 "STM32 STLink"（没有连字符）；旧写法只认 "ST-Link" 会漏判
        KEYS = ("ST-Link", "STLink", "STLINK", "CMSIS-DAP", "CMSIS", "J-Link", "JLink")
        if any(k in txt for k in KEYS):
            out["found"] = True
            out["detail"] = "、".join(l.strip() for l in txt.splitlines()
                                      if any(k in l for k in KEYS))[:120]
        else:
            out["detail"] = "pyocd 未枚举到探针"
        return out
    if IS_WIN:
        rc, txt = run('powershell -NoProfile -Command "Get-PnpDevice -PresentOnly | '
                      'Where-Object {$_.FriendlyName -match \'ST-Link|STLink|CMSIS-DAP|J-Link\'} | '
                      'Select-Object -ExpandProperty FriendlyName"', 40)
        out["backend"] = "pnp"
        names = [l.strip() for l in txt.splitlines() if l.strip()]
        out["found"] = bool(names)
        out["detail"] = "、".join(names)[:120] or "未检测到 ST-Link/CMSIS-DAP"
    else:
        rc, txt = run(["lsusb"], 15)
        if rc == 0:
            out["backend"] = "lsusb"
            KEYS = ("ST-Link", "STLINK", "CMSIS-DAP", "J-Link", "0483:374")
            names = [l.strip() for l in txt.splitlines() if any(k.lower() in l.lower() for k in KEYS)]
            out["found"] = bool(names)
            out["detail"] = "、".join(names)[:120] or "lsusb 未检测到 ST-Link/CMSIS-DAP/J-Link"
        else:
            out["detail"] = "未装 pyocd 且无法自动枚举 USB 探针（可装 pyocd 或加 --allow-no-probe）"
    return out


def stale_procs():
    target_names = {"pyocd", "openocd", "pyocd-gdbserver"}
    hits = []
    if IS_WIN:
        rc, txt = run(["tasklist", "/FO", "CSV", "/NH"], 30)
        if rc == 0:
            for row in csv.reader(io.StringIO(txt)):
                if not row:
                    continue
                img = row[0].strip().lower()
                stem = img[:-4] if img.endswith(".exe") else img
                if stem in target_names:
                    pid = row[1].strip() if len(row) > 1 else "?"
                    hits.append("%s (PID %s)" % (row[0].strip(), pid))
    else:
        my_pid = str(os.getpid())
        for n in sorted(target_names):
            rc, txt = run(["pgrep", "-a", "-x", n], 10)
            if rc == 0:
                for l in txt.splitlines():
                    if l.strip() and not l.strip().startswith(my_pid + " "):
                        hits.append(l.strip()[:80])
    return hits


def net_probe(sources, timeout=3):
    results = []
    null_dev = "NUL" if IS_WIN else "/dev/null"
    for s in sources:
        t0 = time.time()
        try:
            r = subprocess.run(
                ["curl", "-sS", "-o", null_dev, "-m", str(timeout),
                 "-w", "%{http_code}", s["url"]],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout + 5
            )
            raw = r.stdout.decode("utf-8", "replace").strip()
            code = raw[:3] if re.match(r"^\d{3}", raw) else "ERR"
        except Exception:                               # noqa: BLE001
            code = "ERR"
        ms = int((time.time() - t0) * 1000)
        results.append({"name": s["name"], "url": s["url"],
                        "http": code, "ms": ms, "ok": code.startswith(("2", "3")),
                        "verified": s.get("verified")})
    return results


# ------------------------------------------------------------------ 主流程
def main(argv):
    as_json = "--json" in argv
    hints_only = "--install-hints" in argv
    do_net = "--probe-net" in argv
    do_fix = "--fix" in argv
    allow_no_probe = "--allow-no-probe" in argv
    allow_no_serial = "--allow-no-serial" in argv
    allow_stale = "--allow-stale" in argv
    assume_yes = "--yes" in argv or "-y" in argv

    cfg_path = None
    proj_arg = None
    for i, a in enumerate(argv):
        if a == "--config" and i + 1 < len(argv):
            cfg_path = argv[i + 1]
        elif a == "--project" and i + 1 < len(argv):
            proj_arg = argv[i + 1]

    proj = find_project(proj_arg) if proj_arg else find_project()
    if not cfg_path:
        cands = []
        if proj:
            cands.append(os.path.join(proj, "config", "project.json"))
        cands.append(os.path.join(SKILL_ROOT, "config", "project.json"))
        cfg_path = next((c for c in cands if os.path.isfile(c)), None)
    cfg = TR.load_project_config(cfg_path, root=proj) if cfg_path else {}

    report = {"skill": "cmake-stm32-autodebug-skill",
              "when": time.strftime("%Y-%m-%d %H:%M:%S"),
              "platform": platform.platform(),
              "config": cfg_path,
              "tools": [], "openocd_scripts": None, "probe": {},
              "serial": {}, "stale": [], "project": {}, "net": [],
              "problems": [], "ok": False}

    # 1) 工具
    rows = TR.scan(cfg)
    report["tools"] = rows
    core_rows = [r for r in rows if not r.get("optional")]
    opt_rows = [r for r in rows if r.get("optional")]
    for r in core_rows:
        if r["need"] and not r["ok"]:
            report["problems"].append("缺少必需工具 %s（%s）" % (r["label"], r["reason"]))

    has_flash_backend = any(r["tool"] in ("openocd", "pyocd") and r["ok"] for r in core_rows)
    if not has_flash_backend:
        report["problems"].append("未找到可用烧录后端（openocd 或 pyocd 至少安装一个）")

    # 2) openocd scripts
    oocd = next((r["path"] for r in core_rows if r["tool"] == "openocd" and r["ok"]), None)
    scripts = TR.find_openocd_scripts(oocd, cfg) if oocd else None
    report["openocd_scripts"] = scripts
    if oocd and not scripts:
        report["problems"].append("找到 openocd 但定位不到 scripts 目录（interface/target 配置）")

    # 3) 探针
    probe = detect_probe(cfg)
    report["probe"] = probe
    if not probe["found"] and not allow_no_probe:
        report["problems"].append("未检测到调试探针（ST-Link/CMSIS-DAP）：%s" % probe["detail"])

    # 4) 串口
    ports = list_serial_ports()
    sp = (cfg.get("serial") or {})
    target_port = sp.get("port")
    serial_info = {"ports": ports, "target": target_port, "busy": None, "detail": ""}
    if ports is None:
        serial_info["detail"] = "pyserial 未安装（python -m pip install pyserial）"
        if not allow_no_serial:
            report["problems"].append("缺少必需 Python 包 pyserial（python -m pip install pyserial）")
    elif target_port:
        busy, detail = port_busy(target_port, int(sp.get("baud", 115200)))
        serial_info["busy"], serial_info["detail"] = busy, detail
        if not allow_no_serial:
            if busy:
                report["problems"].append("串口 %s 被占用（关掉上位机/串口助手）" % target_port)
            elif busy is None:
                report["problems"].append("串口 %s 不可用：%s" % (target_port, detail))
    report["serial"] = serial_info

    # 5) 残留进程（--fix --yes 时先清理再复查）
    stale = stale_procs()
    fixed_stale = False
    if do_fix and stale and assume_yes:
        for n in ("pyocd", "pyocd-gdbserver", "openocd"):
            if IS_WIN:
                run(["taskkill", "/F", "/IM", "%s.exe" % n], 20)
            else:
                run(["pkill", "-x", n], 20)
        fixed_stale = True
        stale = stale_procs()
    report["stale"] = stale
    if stale:
        report["problems"].append("发现 %d 个残留 pyocd/openocd 进程（可能占着探针）" % len(stale))

    # 6) 工程
    pinfo = {"root": proj}
    if proj:
        presets = os.path.join(proj, "CMakePresets.json")
        pinfo["presets"] = os.path.isfile(presets)
        bld = cfg.get("build") or {}
        art_pat = bld.get("bin") or bld.get("elf")
        if art_pat:
            resolved = resolve_artifact_path(proj, art_pat)
            pinfo["artifact_pattern"] = art_pat
            pinfo["bin"] = resolved
            pinfo["bin_exists"] = bool(resolved)
            if resolved:
                newest = newest_mtime(proj)
                pinfo["bin_stale"] = os.path.getmtime(resolved) < newest
                if pinfo["bin_stale"] and not allow_stale:
                    report["problems"].append("产物比源码旧（需要重新编译）")
            elif not allow_stale:
                report["problems"].append("找不到产物 %s" % art_pat)
        if not pinfo["presets"]:
            report["problems"].append("工程里没有 CMakePresets.json")
    else:
        report["problems"].append("当前目录向上找不到 CMake 工程")
    report["project"] = pinfo

    # 7) 网络源（可选）
    if do_net:
        report["net"] = net_probe((cfg.get("net") or {}).get("sources") or DEFAULT_SOURCES)

    report["ok"] = not report["problems"]

    # ---- 输出 ----
    if hints_only:
        for r in report["tools"]:
            if r["ok"]:
                continue
            tag = "[可选] " if r.get("optional") else ""
            print("== %s%s（%s）" % (tag, r["label"], r["reason"]))
            for h in INSTALL_HINTS.get(r["tool"], []):
                tail = h.get("cmd") or h.get("url") or h.get("note", "")
                print("   [%s] %s\n        %s" % ("已验证" if h.get("verified") is True else
                                                  ("部分" if h.get("verified") == "partial" else "未验证"),
                                                  h["source"], tail))
        if report["problems"]:
            print("\n== 其他问题")
            for p in report["problems"]:
                print("   - " + p)
        return 0 if report["ok"] else 6

    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 6

    print("=" * 78)
    print(" cmake-stm32-autodebug-skill · env_doctor")
    print(" 平台 %s" % report["platform"])
    print(" 配置 %s" % (report["config"] or "（未提供，走自动发现）"))
    print("=" * 78)
    for r in core_rows:
        mark = "OK  " if r["ok"] else ("MISS" if not r["path"] else "BAD ")
        print("[%s] %-28s %-12s %s" % (mark, r["label"], r["version_raw"] or "-",
                                       r["path"] or r["reason"]))
        if not r["ok"] and r["tool"] in INSTALL_HINTS:
            for h in INSTALL_HINTS[r["tool"]][:2]:
                print("        → %s: %s" % (h["source"], h.get("cmd") or h.get("url") or h.get("note")))
    print("-" * 78)
    if opt_rows:
        for r in opt_rows:
            print("[OPT ] %-52s %s" % (r["label"], r["path"] or "未安装（可选，需要时再装）"))
            if not r["ok"]:
                for h in INSTALL_HINTS.get(r["tool"], [])[:1]:
                    print("        → %s: %s" % (h["source"], h.get("url") or h.get("cmd") or h.get("note", "")))
    print("-" * 78)
    print("[%s] openocd scripts: %s" % ("OK  " if scripts else "WARN", scripts or "-"))
    print("[%s] 探针: %s" % ("OK  " if probe["found"] else "MISS",
                             probe["detail"] or "-"))
    if ports:
        print("[INFO] 串口: %s" % "、".join("%s(%s)" % (d, s) for d, s in ports))
    elif ports is None:
        print("[MISS] 串口: pyserial 未安装（python -m pip install pyserial）")
    else:
        print("[MISS] 串口: 无可用串口设备")
    if target_port:
        print("[%s] 目标串口 %s: %s" % ("OK  " if serial_info["busy"] is False else "WARN",
                                        target_port, serial_info["detail"]))
    if fixed_stale:
        print("[FIX ] 已尝试结束残留 pyocd/openocd 进程")
    if stale:
        print("[WARN] 残留进程 %d 个：%s" % (len(stale), stale[:3]))
    if proj:
        if "bin_exists" not in pinfo:
            art_state = "未配置产物"
        elif not pinfo["bin_exists"]:
            art_state = "缺失"
        elif pinfo.get("bin_stale"):
            art_state = "已过期"
        else:
            art_state = "最新"
        preset_state = "有Presets" if pinfo.get("presets") else "缺Presets"
        print("[INFO] 工程: %s（%s，产物 %s）" % (proj, preset_state, art_state))
    if do_net:
        print("-" * 78)
        for n in report["net"]:
            print("[%s] %-16s %4dms  HTTP %s" % ("OK  " if n["ok"] else "FAIL",
                                                 n["name"], n["ms"], n["http"]))
    print("=" * 78)
    if report["ok"]:
        print(" 结论：环境齐全，可以进入 build/flash 闭环")
    else:
        print(" 结论：还有 %d 个问题（exit 6）" % len(report["problems"]))
        for p in report["problems"]:
            print("   - " + p)
        print(" 修好后重跑：python scripts/env_doctor.py")

    if do_fix and stale and not assume_yes:
        print("\n[--fix] 检测到残留进程但未带 --yes，未执行。")

    return 0 if report["ok"] else 6


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
