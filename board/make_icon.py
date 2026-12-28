#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 MaixCAM2 桌面应用图标 `icon.png`（128×128 圆角深空超萌无眼镜小瑞）。"""
from __future__ import annotations

from pathlib import Path
import sys

from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from pet_renderer import render_board_pet_frame  # noqa: E402


def generate_icon(out_path: Path = HERE / "icon.png", size: int = 128) -> Path:
    hi = render_board_pet_frame(
        256,
        256,
        visual_state="focusing",
        phase=1.1,
        show_chrome=False,
    )
    img = hi.resize((size, size), Image.Resampling.LANCZOS).convert("RGBA")
    mask = Image.new("L", (size, size), 0)
    mdr = ImageDraw.Draw(mask)
    mdr.rounded_rectangle([0, 0, size - 1, size - 1], radius=size // 4, fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(img, (0, 0), mask)
    out_p = Path(out_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out.save(str(out_p))
    return out_p


if __name__ == "__main__":
    p = generate_icon()
    print(f'{{"ok": true, "path": "{p}"}}')
