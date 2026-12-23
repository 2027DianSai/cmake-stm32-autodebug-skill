#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""serial_probe —— 串口发命令 / 收应答 / 断言

用法示例：
  python scripts/serial_probe.py --port COM14 --cmd PING --expect "@PONG"
  python scripts/serial_probe.py --port COM14 --cmd "STAT 1" --read-seconds 0.8
  python scripts/serial_probe.py --port COM14 --cmd "@RX" --expect-re "ovf=0.*pend=0"
  python scripts/serial_probe.py --list

退出码：
  0 匹配成功（或未给 --expect* 时"收到非空数据"）
  4 串口打不开 / 超时没匹配（对应 skill 的 exit 4）
"""
from __future__ import annotations

import argparse
import re
import sys
import time


def parse_arg(argv):
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--port", help="串口名，如 COM14 / /dev/ttyUSB0")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--cmd", action="append", default=[], help="要发送的命令（可重复），自动加 CRLF")
    ap.add_argument("--expect", help="包含匹配（子串）")
    ap.add_argument("--expect-re", help="正则匹配")
    ap.add_argument("--expect-hex", help="二进制帧头匹配，如 \"AA 55\"（可带空格/冒号）")
    ap.add_argument("--timeout", type=float, default=3.0, help="等待期望的总超时（秒）")
    ap.add_argument("--read-seconds", type=float, default=0.0,
                    help="不做断言，只读这么久（秒）；与 --expect* 互斥")
    ap.add_argument("--raw", action="store_true", help="打印原始字节（排查编码/二进制）")
    ap.add_argument("--list", action="store_true", help="只列出串口")
    return ap.parse_args(argv)


def list_ports():
    try:
        import serial.tools.list_ports as lp
    except Exception as e:                                  # noqa: BLE001
        print("[ERR] 需要 pyserial: python -m pip install pyserial  (%s)" % e)
        return 4
    ports = list(lp.comports())
    if not ports:
        print("[MISS] 没有可用串口")
        return 4
    for p in ports:
        print("%-10s %s" % (p.device, p.description or ""))
    return 0


def main(argv):
    a = parse_arg(argv)

    if a.list:
        return list_ports()

    try:
        import serial
    except Exception as e:                                  # noqa: BLE001
        print("[ERR] 需要 pyserial: python -m pip install pyserial  (%s)" % e)
        return 4

    if not a.port:
        print("[ERR] 缺少 --port（用 --list 查看可用串口）")
        return 4

    # 先校验断言参数，避免打开串口后再失败导致句柄泄漏
    hexpat = None
    if a.expect_hex:
        hx = re.sub(r"[^0-9a-fA-F]", "", a.expect_hex)
        if len(hx) < 2 or len(hx) % 2:
            print("[ERR] --expect-hex 需要偶数个十六进制字符，如 \"AA 55\"")
            return 4
        hexpat = bytes.fromhex(hx)

    pat = None
    if a.expect_re:
        try:
            pat = re.compile(a.expect_re)
        except re.error as e:
            print("[ERR] --expect-re 正则无效: %s" % e)
            return 4

    try:
        ser = serial.Serial(a.port, a.baud, timeout=0.05, write_timeout=1.0)
    except Exception as e:                                  # noqa: BLE001
        msg = str(e)
        print("[ERR] 打不开 %s: %s" % (a.port, msg))
        if "Permission" in msg or "拒绝访问" in msg or "Access is denied" in msg:
            print("      串口被占用：关掉上位机/串口助手，或 env_doctor.py 看 serial.busy")
        elif "FileNotFound" in msg or "找不到" in msg:
            print("      端口不存在：检查 USB 线/驱动，或换口")
        return 4

    buf = bytearray()
    elapsed = 0.0
    try:
        time.sleep(0.05)
        ser.reset_input_buffer()
        for c in a.cmd:
            ser.write((c + "\r\n").encode("utf-8"))
            ser.flush()
            time.sleep(0.02)
            print("[TX] %s" % c)

        t0 = time.time()
        has_assert = bool(a.expect or pat or hexpat is not None)
        if a.read_seconds > 0 and not has_assert:
            while time.time() - t0 < a.read_seconds:
                buf += ser.read(4096)
        else:
            while time.time() - t0 < a.timeout:
                buf += ser.read(4096)
                txt = buf.decode("utf-8", "replace")
                checks = []
                if a.expect:
                    checks.append(a.expect in txt)
                if pat:
                    checks.append(bool(pat.search(txt)))
                if hexpat is not None:
                    checks.append(hexpat in bytes(buf))
                if checks and all(checks):
                    break
                time.sleep(0.01)
        elapsed = time.time() - t0
    finally:
        try:
            ser.close()
        except Exception:                                   # noqa: BLE001
            pass

    if a.raw:
        print("[RX-HEX] %s" % bytes(buf).hex(" "))
    txt = buf.decode("utf-8", "replace")
    if txt:
        for line in txt.splitlines():
            if line.strip():
                print("[RX] %s" % line)
    else:
        print("[RX] （无数据）")

    all_ok = True
    has_any_assert = False
    if hexpat is not None:
        has_any_assert = True
        n = bytes(buf).count(hexpat)
        ok = n > 0
        all_ok = all_ok and ok
        print("[%s] 二进制帧头 %s 出现 %d 次（共 %d 字节 / %.2fs）"
              % ("PASS" if ok else "FAIL", hexpat.hex(" ").upper(), n, len(buf), elapsed))

    if a.expect:
        has_any_assert = True
        ok = a.expect in txt
        all_ok = all_ok and ok
        print("[%s] 期望 %s" % ("PASS" if ok else "FAIL", a.expect))

    if pat is not None:
        has_any_assert = True
        ok = bool(pat.search(txt))
        all_ok = all_ok and ok
        print("[%s] 正则 %s" % ("PASS" if ok else "FAIL", a.expect_re))

    if has_any_assert:
        return 0 if all_ok else 4

    return 0 if buf else 4


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
