#!/usr/bin/env python3
"""宠物照片 → Q版卡通形象 转换工具（M2）

用法:
    python3 tools/pet2cartoon.py <宠物照片> [-o 输出文件] [--prompt 自定义提示词]

流程: 本地照片(base64) → 火山方舟 seedream 图生图 → 下载 → 缩放 480x480 → 设备用 JPG
输出一律为 JPG（设备 image.load_file() 仅支持 JPG/JPEG）。
"""

import argparse
import base64
import json
import mimetypes
import sys
import urllib.request
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
SECRETS = ROOT / "config" / "secrets.local.json"
OUT_SIZE = 480

DEFAULT_PROMPT = (
    "将照片中的宠物转换成Q版卡通形象：头身比约1:1的大头圆脸，大大的圆眼睛，"
    "柔和可爱的手绘插画风格。必须保留宠物本身的特征：毛色、毛发质感、头顶标志性的发型。"
    "正面半身构图，宠物居中，背景为纯色浅米色（RGB 255,244,224），无文字、无水印、无边框。"
)


def load_api_config():
    cfg = json.loads(SECRETS.read_text())["image"]
    return cfg["base_url"].rstrip("/") + "/images/generations", cfg["api_key"], cfg["model"]


def generate_cartoon(photo_path: Path, prompt: str) -> str:
    """调用图生图接口，返回生成图片的临时 URL。"""
    url, api_key, model = load_api_config()
    mime = mimetypes.guess_type(photo_path.name)[0] or "image/jpeg"
    b64 = base64.b64encode(photo_path.read_bytes()).decode()
    body = json.dumps({
        "model": model,
        "prompt": prompt,
        "image": [f"data:{mime};base64,{b64}"],
        "response_format": "url",
        "size": "1K",
        "watermark": False,
    }).encode()
    req = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    })
    print(f"[1/3] 请求图生图: model={model}, 输入照片 {photo_path.name}")
    with urllib.request.urlopen(req, timeout=180) as r:
        resp = json.loads(r.read())
    usage = resp.get("usage", {})
    print(f"      生成完成: {usage.get('generated_images', '?')} 张, "
          f"输入图 {usage.get('input_images', '?')} 张")
    return resp["data"][0]["url"]


def download(url: str, dest: Path) -> None:
    print(f"[2/3] 下载生成图 → {dest.name}")
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=60) as r:
        dest.write_bytes(r.read())


def to_device_jpg(src: Path, dest: Path) -> None:
    """缩放至 480x480 并输出设备可用的 JPG。"""
    img = Image.open(src).convert("RGB")
    if img.size != (OUT_SIZE, OUT_SIZE):
        img = img.resize((OUT_SIZE, OUT_SIZE), Image.LANCZOS)
    img.save(dest, "JPEG", quality=90)
    print(f"[3/3] 设备素材就绪: {dest} ({OUT_SIZE}x{OUT_SIZE} JPEG)")


def main():
    parser = argparse.ArgumentParser(description="宠物照片 → Q版卡通形象")
    parser.add_argument("photo", type=Path, help="宠物照片路径")
    parser.add_argument("-o", "--output", type=Path, default=None,
                        help="输出 JPG 路径（默认 assets/cartoon_<照片名>.jpg）")
    parser.add_argument("--prompt", default=DEFAULT_PROMPT, help="自定义风格提示词")
    args = parser.parse_args()

    if not args.photo.exists():
        sys.exit(f"照片不存在: {args.photo}")
    output = args.output or ROOT / "assets" / f"cartoon_{args.photo.stem}.jpg"
    output.parent.mkdir(parents=True, exist_ok=True)

    url = generate_cartoon(args.photo, args.prompt)
    raw = output.with_suffix(".raw.jpg")  # 1024 原图留档
    download(url, raw)
    to_device_jpg(raw, output)
    print(f"完成 ✅  设备素材: {output}")
    print(f"          原图留档: {raw}")


if __name__ == "__main__":
    main()
