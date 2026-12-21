#!/usr/bin/env python3
"""Waveshare ESP32-S3-Touch-AMOLED-1.75C (Brookesia firmware) USB 诊断助手

串口: /dev/cu.usbmodem1101 @115200
固件内置 ui_diag 命令通道: help|apps|run|close|home|back|tap|drag|capture|stats|audio_probe

用法:
  python3 tools/uidiag.py help
  python3 tools/uidiag.py apps
  python3 tools/uidiag.py stats
  python3 tools/uidiag.py capture out.png   # 抓屏保存为 PNG
  python3 tools/uidiag.py run 12            # 启动应用 id=12 (AIChats)
  python3 tools/uidiag.py tap 233 233
  python3 tools/uidiag.py bootlog 8         # 复位后抓 N 秒串口日志
"""
import os, sys, time, select, termios, fcntl, struct, base64, subprocess

PORT = os.environ.get("UIDIAG_PORT", "/dev/cu.usbmodem1101")
BAUD = 115200


def _open():
    fd = os.open(PORT, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    attrs = termios.tcgetattr(fd)
    attrs[3] = attrs[3] & ~(termios.ECHO | termios.ICANON | termios.ISIG)
    attrs[4] = attrs[5] = BAUD
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    return fd


def _drain(fd, wait=0.2):
    end = time.time() + wait
    while time.time() < end:
        r, _, _ = select.select([fd], [], [], 0.05)
        if r:
            try:
                os.read(fd, 65536)
            except BlockingIOError:
                pass


def send(cmds, wait=2.0, quiet=0.2):
    fd = _open()
    time.sleep(quiet)
    _drain(fd, quiet)
    for c in ([cmds] if isinstance(cmds, str) else cmds):
        os.write(fd, (c + "\r\n").encode())
        time.sleep(0.3)
    buf = b""
    start = time.time()
    while time.time() - start < wait:
        r, _, _ = select.select([fd], [], [], 0.2)
        if r:
            try:
                buf += os.read(fd, 65536)
            except BlockingIOError:
                pass
    os.close(fd)
    return buf.decode("utf-8", "replace").replace("\r", "")


def capture(out_path):
    # 发 capture 后持续读取，直到 UIDIAG CAPTURE END 或超时
    fd = _open()
    time.sleep(0.2)
    _drain(fd, 0.2)
    os.write(fd, b"capture\r\n")
    buf = b""
    start = time.time()
    while time.time() - start < 20:
        r, _, _ = select.select([fd], [], [], 0.3)
        if r:
            try:
                buf += os.read(fd, 1 << 20)
            except BlockingIOError:
                pass
        if b"UIDIAG CAPTURE END" in buf or b"UIDIAG CAPTURE FAIL" in buf:
            break
        if len(buf) > 8 << 20:
            break
    os.close(fd)
    text = buf.decode("utf-8", "replace").replace("\r", "")
    w = h = None
    chunks = []
    cf = "RGB565"
    for line in text.splitlines():
        if "UIDIAG CAPTURE BEGIN" in line:
            parts = line.split()
            for p in parts:
                if p.startswith("w="):
                    w = int(p[2:])
                elif p.startswith("h="):
                    h = int(p[2:])
                elif p.startswith("cf="):
                    cf = p[3:]
        elif line.startswith("UIDIAG DATA "):
            chunks.append(line[len("UIDIAG DATA "):].strip())
    if not chunks:
        print(text[:2000])
        raise SystemExit("capture failed: no data")
    raw = base64.b64decode("".join(chunks))
    pp = 2 if cf == "RGB565" else 3
    rgb = bytearray(w * h * 3)
    if cf == "RGB565":
        for i in range(w * h):
            v = raw[i * 2] | (raw[i * 2 + 1] << 8)
            r = (v >> 11) & 0x1F
            g = (v >> 5) & 0x3F
            b = v & 0x1F
            rgb[i * 3] = (r * 255) // 31
            rgb[i * 3 + 1] = (g * 255) // 63
            rgb[i * 3 + 2] = (b * 255) // 31
    else:
        rgb = raw[: w * h * 3]
    ppm = out_path.rsplit(".", 1)[0] + ".ppm"
    with open(ppm, "wb") as f:
        f.write(f"P6\n{w} {h}\n255\n".encode())
        f.write(rgb)
    subprocess.run(["sips", "-s", "format", "png", ppm, "--out", out_path], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.path.exists(ppm):
        os.remove(ppm)
    print(f"captured {w}x{h} {cf} -> {out_path}")


def bootlog(seconds):
    fd = _open()
    # USB-Serial-JTAG: toggle RTS to reset chip
    fcntl.ioctl(fd, termios.TIOCMBIS, struct.pack("I", termios.TIOCM_RTS))
    time.sleep(0.1)
    fcntl.ioctl(fd, termios.TIOCMBIC, struct.pack("I", termios.TIOCM_RTS))
    buf = b""
    start = time.time()
    while time.time() - start < seconds:
        r, _, _ = select.select([fd], [], [], 0.2)
        if r:
            try:
                buf += os.read(fd, 65536)
            except BlockingIOError:
                pass
    os.close(fd)
    return buf.decode("utf-8", "replace").replace("\r", "")


if __name__ == "__main__":
    # argparse-lite
    args = sys.argv[1:]
    if not args or args[0] in ("help", "-h"):
        print(__doc__)
        raise SystemExit(0)
    cmd = args[0]
    if cmd == "capture":
        capture(args[1] if len(args) > 1 else "screen.png")
    elif cmd == "bootlog":
        print(bootlog(float(args[1]) if len(args) > 1 else 8.0))
    elif cmd == "run":
        print(send("run " + args[1], 2.0))
    elif cmd == "tap":
        print(send(f"tap {args[1]} {args[2]}", 1.5))
    elif cmd in ("apps", "stats", "home", "back", "audio_probe", "close"):
        print(send(" ".join(args), 3.0))
    else:
        print(send(" ".join(args), 2.5))
