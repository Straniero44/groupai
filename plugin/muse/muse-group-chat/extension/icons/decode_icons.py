#!/usr/bin/env python3
"""把 icons/*.png.b64 解码成 manifest 引用的 PNG 图标。

仓库里图标以 base64 文本存放（推送通道只支持文本），
克隆后在 extension/icons/ 目录运行一次本脚本生成 PNG。
"""
import base64
import pathlib

here = pathlib.Path(__file__).parent
for src in sorted(here.glob("*.png.b64")):
    dst = here / src.name[: -len(".b64")]
    dst.write_bytes(base64.b64decode(src.read_text()))
    print("wrote", dst.name)
