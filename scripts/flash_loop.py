#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""flash_loop —— 编译 → 烧录 → 串口令牌 的闭环（退出码契约见 SKILL.md）

    python scripts/flash_loop.py --project . --config config/project.json
    python scripts/flash_loop.py --project . --dry-run        # 只编译 + 新鲜度 + 预检
    python scripts/flash_loop.py --project . --backend pyocd
    python scripts/flash_loop.py --project . --skip-precheck

退出码：0 通过 / 1 编译 / 2 烧录 / 3 运行时崩溃 / 4 串口 / 5 停机 / 6 环境

★ 两条硬顺序（改不得）：
   1) 先 halt → 再开串口 → 最后 resume     否则漏掉启动横幅 → 每轮假超时
   2) 烧录失败立即中止                     否则串口读到旧固件 → 结论全反
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL_ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

try:
    import toolresolve as TR
except Exception as e:                                      # noqa: BLE001
    print("[FATAL] 需要 scripts/toolresolve.py: %s" % e)
    sys.exit(6)

IS_WIN = (os.name == "nt")
EXIT = {"pass": 0, "build": 1, "flash": 2, "runtime": 3, "serial": 4, "stall": 5, "env": 6}


# ------------------------------------------------------------------ 工具
def run(cmd, timeout=600, cwd=None, env=None):
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       timeout=timeout, cwd=cwd, env=env)
    return r.returncode, r.stdout.decode("utf-8", "replace")


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


def report(proj, data):
    d = os.path.join(proj, "build", ".cmsk")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "diagnostic_report.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return p


def resolve_one_artifact(proj, pattern):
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
    return os.path.abspath(full)


def _preset_binary_dir(proj, preset):
    """从 CMakePresets.json 读取 preset 对应的 binaryDir，失败则退回 build/<preset>"""
    presets_file = os.path.join(proj, "CMakePresets.json")
    if os.path.isfile(presets_file):
        try:
            with open(presets_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            by_name = {p["name"]: p for p in data.get("configurePresets", []) if "name" in p}
            cur = preset
            seen = set()
            while cur in by_name and cur not in seen:
                seen.add(cur)
                p = by_name[cur]
                if p.get("binaryDir"):
                    bd = p["binaryDir"].replace("${sourceDir}", proj).replace("${presetName}", preset)
                    return bd if os.path.isabs(bd) else os.path.join(proj, bd)
                inherits = p.get("inherits")
                cur = inherits[0] if isinstance(inherits, list) and inherits else (inherits if isinstance(inherits, str) else None)
        except Exception:                                   # noqa: BLE001
            pass
    return os.path.join(proj, "build", preset)


def _free_local_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _is_python_exe(path):
    return bool(re.match(r"^python(\d+(\.\d+)*)?(\.exe)?$", os.path.basename(path).lower()))


def _sig_path(proj):
    return os.path.join(proj, "build", ".cmsk", "last_signature.txt")


def record_signature(proj, code, detail=""):
    """步骤 ⑨：失败签名去重。返回 (final_code, stalled, sig)"""
    sig = "%d|%s" % (code, (detail or "").strip().splitlines()[0][:120] if detail else "")
    hist = _sig_path(proj)
    os.makedirs(os.path.dirname(hist), exist_ok=True)
    if code == EXIT["pass"]:
        with open(hist, "w", encoding="utf-8") as f:
            f.write("0|")
        return EXIT["pass"], False, "0|"
    prev = ""
    if os.path.isfile(hist):
        with open(hist, "r", encoding="utf-8") as f:
            prev = f.read().strip()
    with open(hist, "w", encoding="utf-8") as f:
        f.write(sig)
    if prev and prev == sig:
        return EXIT["stall"], True, sig
    return code, False, sig


# ------------------------------------------------------------------ 步骤
def step_build(proj, cfg, preset):
    cmake = TR.find_tool("cmake", cfg) or "cmake"
    bdir = _preset_binary_dir(proj, preset)
    combined_out = []
    if not os.path.isfile(os.path.join(bdir, "CMakeCache.txt")):
        rc_cfg, out_cfg = run([cmake, "--preset", preset], 300, cwd=proj)
        combined_out.append(out_cfg)
        if rc_cfg != 0:
            errs = [l for l in out_cfg.splitlines()
                    if re.search(r"CMake Error|error:|No such file", l, re.I)]
            return EXIT["build"], {"step": "build", "phase": "configure",
                                   "preset": preset, "rc": rc_cfg,
                                   "errors": errs[:20], "tail": out_cfg.splitlines()[-30:]}
    rc, out = run([cmake, "--build", "--preset", preset], 900, cwd=proj)
    combined_out.append(out)
    full_out = "\n".join(combined_out)
    errs = [l for l in out.splitlines()
            if re.search(r"error:|undefined reference|multiple definition|No such file|region .* overflowed|ld returned 1 exit status|CMake Error", l, re.I)]
    info = {"step": "build", "preset": preset, "rc": rc, "errors": errs[:20]}
    if rc != 0:
        info["tail"] = full_out.splitlines()[-30:]
        return EXIT["build"], info
    return EXIT["pass"], info


def resolve_artifacts(proj, cfg, preset=None):
    b = (cfg.get("build") or {})
    elf_pat = b.get("elf")
    bin_pat = b.get("bin")
    elf = resolve_one_artifact(proj, elf_pat) if elf_pat else None
    binp = resolve_one_artifact(proj, bin_pat) if bin_pat else None
    if not elf_pat and not bin_pat and preset:
        bdir = _preset_binary_dir(proj, preset)
        elf = resolve_one_artifact(proj, os.path.join(bdir, "*.elf"))
        binp = resolve_one_artifact(proj, os.path.join(bdir, "*.bin"))
    return elf, binp


def _openocd_telnet_cmd(port, cmd, timeout=5.0):
    last_err = None
    for attempt in range(5):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
                sock.settimeout(timeout)
                sock.recv(4096)                             # banner / prompt
                sock.sendall((cmd + "\r\n").encode("ascii"))
                time.sleep(0.05)
                try:
                    sock.recv(4096)
                except (socket.timeout, OSError):
                    pass
                return
        except OSError as e:
            last_err = e
            time.sleep(0.05)
    raise last_err


def _openocd_prog_cmd(art, verify, base_addr, after="verify reset exit"):
    ap = art.replace("\\", "/")
    parts = ['program "%s"' % ap]
    if art.lower().endswith(".bin"):
        parts.append(str(base_addr))
    if verify:
        parts.append("verify")
    if after:
        parts.append(after)
    return " ".join(parts)


def step_flash(proj, cfg, backend, preset=None):
    """烧录。keep_halted=True 时返回 (code, info, do_go, cleanup)，保证先开串口再释放运行"""
    t = (cfg.get("target") or {})
    fl = (cfg.get("flash") or {})
    verify = bool(fl.get("verify", True))
    keep_halted = bool(fl.get("keep_halted", True))
    base_addr = fl.get("base_address") or "0x08000000"
    elf, binp = resolve_artifacts(proj, cfg, preset)
    target_cfg = t.get("openocd_target") or "target/stm32h7x.cfg"
    iface = t.get("openocd_interface") or "interface/stlink.cfg"

    if backend == "openocd":
        oocd = TR.find_tool("openocd", cfg)
        if not oocd:
            return EXIT["env"], {"step": "flash", "error": "openocd 未找到"}, None, None
        scripts = TR.find_openocd_scripts(oocd, cfg)
        if not scripts:
            return EXIT["env"], {"step": "flash", "error": "openocd scripts 目录定位失败"}, None, None
        art = elf if (elf and os.path.isfile(elf)) else binp
        if not art or not os.path.isfile(art):
            return EXIT["env"], {"step": "flash", "error": "找不到 elf/bin 产物"}, None, None

        if not keep_halted:
            prog = _openocd_prog_cmd(art, verify, base_addr, after="reset exit")
            cmd = [oocd, "-s", scripts, "-f", iface, "-f", target_cfg, "-c", prog]
            rc, out = run(cmd, 300, cwd=proj)
            if verify:
                ok = rc == 0 and "** Verified OK **" in out and "Verify Failed" not in out
            else:
                ok = rc == 0 and "** Programming Finished **" in out
            return (EXIT["pass"] if ok else EXIT["flash"],
                    {"step": "flash", "backend": "openocd", "keep_halted": False,
                     "cmd": " ".join(cmd), "rc": rc, "tail": out.splitlines()[-15:]},
                    None, None)

        # keep_halted=True：烧录校验后 reset halt 并驻留 telnet，待串口打开后再 resume + shutdown
        port = _free_local_port()
        prog = _openocd_prog_cmd(art, verify, base_addr, after="")
        cmd = [oocd, "-s", scripts, "-f", iface, "-f", target_cfg,
               "-c", "gdb_port disabled; tcl_port disabled; telnet_port %d" % port,
               "-c", prog, "-c", "reset halt"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=proj)
        lines = []
        ready_ev = threading.Event()
        telnet_ev = threading.Event()

        def _drain():
            for raw in iter(proc.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                lines.append(line)
                if "halted" in line.lower():
                    ready_ev.set()
                if "Listening on port %d for telnet" % port in line:
                    telnet_ev.set()

        reader = threading.Thread(target=_drain, daemon=True)
        reader.start()

        def _cleanup():
            if proc.poll() is None:
                try:
                    _openocd_telnet_cmd(port, "shutdown", timeout=2.0)
                except Exception:                           # noqa: BLE001
                    pass
                try:
                    proc.wait(timeout=5)
                except Exception:                           # noqa: BLE001
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except Exception:                       # noqa: BLE001
                        proc.kill()
            reader.join(timeout=2)

        def _do_go():
            _openocd_telnet_cmd(port, "resume", timeout=5.0)
            _openocd_telnet_cmd(port, "shutdown", timeout=5.0)
            try:
                proc.wait(timeout=5)
            except Exception:                               # noqa: BLE001
                _cleanup()

        t0 = time.time()
        port_open = False
        while time.time() - t0 < 120:
            if proc.poll() is not None:
                break
            if telnet_ev.is_set() and ready_ev.is_set():
                time.sleep(0.05)
                port_open = True
                break
            time.sleep(0.05)

        out = "\n".join(lines)
        if verify:
            verified = "** Verified OK **" in out and "Verify Failed" not in out
        else:
            verified = "** Programming Finished **" in out

        if proc.poll() is not None or not port_open or not verified:
            _cleanup()
            return (EXIT["flash"],
                    {"step": "flash", "backend": "openocd", "keep_halted": True,
                     "cmd": " ".join(cmd), "rc": proc.returncode, "tail": lines[-15:]},
                    None, None)

        return (EXIT["pass"],
                {"step": "flash", "backend": "openocd", "keep_halted": True,
                 "cmd": " ".join(cmd), "rc": 0, "tail": lines[-15:]},
                _do_go, _cleanup)

    # pyocd
    py = TR.find_tool("pyocd", cfg) or TR.find_tool("python", cfg)
    if not py:
        return EXIT["env"], {"step": "flash", "error": "pyocd 和 python 均未找到"}, None, None
    chip = t.get("chip") or "stm32h723xx"
    art = binp if (binp and os.path.isfile(binp)) else elf
    if not art or not os.path.isfile(art):
        return EXIT["env"], {"step": "flash", "error": "找不到 elf/bin 产物"}, None, None
    if _is_python_exe(py):
        chk_rc, _ = run([py, "-c", "import pyocd"], 15, cwd=proj)
        if chk_rc != 0:
            return EXIT["env"], {"step": "flash", "error": "pyocd 未安装"}, None, None
        base = [py, "-m", "pyocd"]
    else:
        base = [py]

    cmd = base + ["flash", "-t", chip, "--connect", "under-reset"]
    if art.lower().endswith(".bin"):
        cmd += ["--format", "bin", "-a", str(base_addr)]
    if keep_halted:
        cmd.append("--no-reset")
    cmd.append(art)
    rc, out = run(cmd, 300, cwd=proj)
    if rc != 0:
        return (EXIT["flash"],
                {"step": "flash", "backend": "pyocd", "keep_halted": keep_halted,
                 "cmd": " ".join(cmd), "rc": rc, "tail": out.splitlines()[-15:]},
                None, None)

    if not keep_halted:
        return (EXIT["pass"],
                {"step": "flash", "backend": "pyocd", "keep_halted": False,
                 "cmd": " ".join(cmd), "rc": rc, "tail": out.splitlines()[-15:]},
                None, None)

    # keep_halted=True：先复位停住，等串口打开后再复位运行
    h_rc, h_out = run(base + ["reset", "-t", chip, "--halt"], 30, cwd=proj)
    if h_rc != 0:
        return (EXIT["flash"],
                {"step": "flash", "backend": "pyocd", "keep_halted": True,
                 "cmd": " ".join(base + ["reset", "-t", chip, "--halt"]),
                 "rc": h_rc, "tail": h_out.splitlines()[-15:]},
                None, None)

    def _pyocd_go():
        r_rc, r_out = run(base + ["reset", "-t", chip], 30, cwd=proj)
        if r_rc != 0:
            raise RuntimeError("pyocd reset 失败: %s" % (r_out.strip()[-120:]))

    return (EXIT["pass"],
            {"step": "flash", "backend": "pyocd", "keep_halted": True,
             "cmd": " ".join(cmd), "rc": 0, "tail": out.splitlines()[-15:]},
            _pyocd_go, None)


def step_serial(cfg, do_go=None):
    """返回 (code, info)；顺序：halt 已由 flash 保证 -> 开串口 -> resume -> 等令牌"""
    s = (cfg.get("serial") or {})
    port = s.get("port")
    baud = int(s.get("baud", 115200))
    probe = s.get("probe_cmd", "PING")
    token = s.get("token", "@PONG")
    timeout = float(s.get("timeout_s", 5))
    if not port:
        return EXIT["env"], {"step": "serial", "error": "config.serial.port 未配置"}

    try:
        import serial
    except Exception:                                       # noqa: BLE001
        return EXIT["env"], {"step": "serial", "error": "pyserial 未安装"}

    try:
        ser = serial.Serial(port, baud, timeout=0.05, write_timeout=1.0)
    except Exception as e:                                  # noqa: BLE001
        return EXIT["serial"], {"step": "serial", "error": "打开 %s 失败: %s" % (port, e)}

    try:
        ser.reset_input_buffer()
        if do_go:                                            # 释放内核（在串口已打开之后）
            try:
                do_go()
            except Exception as e:                           # noqa: BLE001
                return EXIT["serial"], {"step": "serial", "error": "resume 失败: %s" % e}
            time.sleep(0.05)
        if probe:
            ser.write((probe + "\r\n").encode("utf-8"))
            ser.flush()
        last_tx = time.time()
        buf = b""
        t0 = time.time()
        while time.time() - t0 < timeout:
            buf += ser.read(4096)
            txt = buf.decode("utf-8", "replace")
            if token in txt:
                return EXIT["pass"], {"step": "serial", "token": token, "got": txt[:200]}
            # MCU 启动初始化期间可能错过第一次 probe，每隔 1s 重发一次
            if probe and (time.time() - last_tx >= 1.0) and (time.time() - t0 + 0.2 < timeout):
                try:
                    ser.write((probe + "\r\n").encode("utf-8"))
                    ser.flush()
                except Exception:                            # noqa: BLE001
                    pass
                last_tx = time.time()
            time.sleep(0.02)
        return EXIT["serial"], {"step": "serial", "error": "等不到令牌 %s" % token,
                                "got": buf.decode("utf-8", "replace")[:200]}
    finally:
        try:
            ser.close()
        except Exception:                                    # noqa: BLE001
            pass


def _emit(as_json, msg, rep=None):
    if not as_json:
        print(msg)


def _finish(proj, rep, code, as_json, sig_detail=""):
    stalled = False
    sig = ""
    if code in (EXIT["build"], EXIT["flash"], EXIT["runtime"], EXIT["serial"], EXIT["pass"]):
        code, stalled, sig = record_signature(proj, code, sig_detail)
        if stalled:
            rep["stalled"] = True
            rep["signature"] = sig
            _emit(as_json, "[stall] 连续两轮相同失败（%s）→ 停机交人工（exit 5）" % sig)
    rep["exit_code"] = code
    rp = report(proj, rep)
    rep["report_path"] = rp
    if as_json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    return code


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", default=".")
    ap.add_argument("--config", default=None)
    ap.add_argument("--preset", default=None)
    ap.add_argument("--backend", choices=["openocd", "pyocd"], default=None)
    ap.add_argument("--dry-run", action="store_true", help="只做 precheck+build+新鲜度")
    ap.add_argument("--allow-unchanged", action="store_true",
                    help="允许产物 sha256 与编译前相同（例如修好接线后重烧同一版固件）")
    ap.add_argument("--skip-precheck", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    proj = os.path.abspath(a.project)
    if a.config:
        cfg_path = a.config
    else:
        cands = [os.path.join(proj, "config", "project.json"),
                 os.path.join(SKILL_ROOT, "config", "project.json")]
        cfg_path = next((c for c in cands if os.path.isfile(c)), None)
    cfg = TR.load_project_config(cfg_path, root=proj) if cfg_path else {"_root": proj}
    preset = a.preset or (cfg.get("build") or {}).get("preset") or "Release"
    backend = a.backend or (cfg.get("flash") or {}).get("backend") or "openocd"

    rep = {"skill": "cmake-stm32-autodebug-skill", "when": time.strftime("%Y-%m-%d %H:%M:%S"),
           "project": proj, "config": cfg_path, "preset": preset, "backend": backend, "steps": []}

    # ③ 预检（先做：环境不对后面都是白费；允许产物缺失/过期，因为下一步就会编）
    if not a.skip_precheck:
        doctor = os.path.join(HERE, "env_doctor.py")
        doc_cmd = [sys.executable, doctor, "--json", "--project", proj, "--allow-stale"]
        if cfg_path and os.path.isfile(cfg_path):
            doc_cmd += ["--config", cfg_path]
        if a.dry_run:
            doc_cmd += ["--allow-no-probe", "--allow-no-serial"]
        rc, out = run(doc_cmd, 180, cwd=proj)
        try:
            d = json.loads(out)
        except Exception:                                   # noqa: BLE001
            d = {"ok": False, "problems": ["env_doctor 输出无法解析"]}
        rep["steps"].append({"step": "precheck", "rc": rc, "ok": d.get("ok"),
                             "problems": d.get("problems", [])[:6]})
        if rc != 0:
            _emit(a.json, "[precheck] 环境不齐（exit 6），先修：")
            for p in d.get("problems", [])[:8]:
                _emit(a.json, "   - " + p)
            return _finish(proj, rep, EXIT["env"], a.json)

    # 编译前记录产物 sha256（用于新鲜度对比）
    elf_pre, bin_pre = resolve_artifacts(proj, cfg, preset)
    art_pre = bin_pre if (bin_pre and os.path.isfile(bin_pre)) else elf_pre
    h_before = sha256(art_pre) if (art_pre and os.path.isfile(art_pre)) else None

    # ① 编译
    code, info = step_build(proj, cfg, preset)
    rep["steps"].append(info)
    if code != 0:
        _emit(a.json, "[build] 失败（exit 1）")
        for e in info.get("errors", [])[:10]:
            _emit(a.json, "   " + e)
        sig_detail = "build:" + (info["errors"][0] if info.get("errors") else str(info.get("rc")))
        return _finish(proj, rep, code, a.json, sig_detail)
    _emit(a.json, "[build] OK")

    # ② 产物新鲜度（编译前后 sha256 对比）
    elf, binp = resolve_artifacts(proj, cfg, preset)
    art = binp if (binp and os.path.isfile(binp)) else elf
    if not art or not os.path.isfile(art):
        rep["steps"].append({"step": "artifact", "error": "产物不存在"})
        _emit(a.json, "[artifact] 找不到产物（exit 6）")
        return _finish(proj, rep, EXIT["env"], a.json)
    h_after = sha256(art)
    unchanged = (h_before is not None and h_after == h_before)
    rep["artifact"] = {"path": art, "sha256": h_after,
                       "sha256_before": h_before, "unchanged": unchanged}
    _emit(a.json, "[artifact] %s  sha256=%s…" % (os.path.basename(art), h_after[:16]))
    if unchanged and not a.allow_unchanged:
        rep["steps"].append({"step": "artifact", "error": "产物未变化（禁止烧旧产物）"})
        _emit(a.json, "[artifact] 编译前后 sha256 相同，禁止烧旧产物（exit 5；若确认要重烧同一版请加 --allow-unchanged）")
        return _finish(proj, rep, EXIT["stall"], a.json)

    if a.dry_run:
        _emit(a.json, "[dry-run] 到预检+编译+新鲜度为止，不再烧录")
        return _finish(proj, rep, EXIT["pass"], a.json)

    # ④⑤ 烧录（keep_halted=True 时烧完保持 halt，由 step_serial 开串口后再 resume）
    code, info, do_go, cleanup = step_flash(proj, cfg, backend, preset)
    rep["steps"].append(info)
    if code != 0:
        _emit(a.json, "[flash] 失败（exit 2）——这是硬件/环境问题，不要改业务代码")
        for l in info.get("tail", [])[-8:]:
            _emit(a.json, "   " + l)
        sig_detail = "flash:%s:%s" % (backend, info.get("error") or (info.get("tail") or [""])[-1])
        return _finish(proj, rep, code, a.json, sig_detail)
    _emit(a.json, "[flash] OK（后端 %s）" % backend)

    # ⑥⑦⑧ 串口（先开串口再 resume 的顺序在 step_serial 内部保证）
    try:
        code, info = step_serial(cfg, do_go=do_go)
    finally:
        if cleanup:
            cleanup()
    rep["steps"].append(info)
    if code != 0:
        _emit(a.json, "[serial] 失败（exit 4）: %s" % info.get("error", ""))
        sig_detail = "serial:" + str(info.get("error", ""))
        return _finish(proj, rep, code, a.json, sig_detail)
    _emit(a.json, "[serial] 收到令牌 %s" % info.get("token"))

    _emit(a.json, "[done] 全通过（exit 0）  报告: %s" % os.path.join(proj, "build", ".cmsk", "diagnostic_report.json"))
    return _finish(proj, rep, EXIT["pass"], a.json)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(130)
