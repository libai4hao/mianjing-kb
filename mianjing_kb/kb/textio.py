# -*- coding: utf-8 -*-
"""文本读取：gate / extract 共用的唯一解码顺序。

utf-8-sig 必须先试：普通 utf-8 也能读带 BOM 的文件，但会把 U+FEFF 留在正文。
gb18030 作为第二候选；两者都失败才用 replace 兜底，并记录实际编码，避免静默错解。
"""
from __future__ import annotations

from pathlib import Path

from mianjing_kb.kb import paths


def decode_bytes(raw: bytes) -> tuple[str, str]:
    """按与 `read_text_info` 相同的顺序解码**已读入**的字节，返回 (正文, 实际编码)。

    评审 T65：`chunk_regress` 先 `read_bytes()` 算指纹、再让 textio 读一次取正文，两次读之间
    文件被改写时"指纹一致"与"计量一致"会指向不同版本。给一个字节入口后，调用方读一次即可
    同时拿到指纹与正文，解码顺序仍然只有这一处。
    """
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8-replace"


def read_bytes(path: Path, *, root: Path | None = None) -> bytes:
    """读字节；给了 root 就走 `open_verified`（句柄级 no-follow + 打开后复核，T44 #64）。

    不传 root 时保持旧行为（直接 `read_bytes`）——某些调用点读的是自己扫出来的路径，
    没有"清单给的根"可比对，硬塞一个 root 只会制造假阳性。
    """
    if root is None:
        return Path(path).read_bytes()
    with paths.open_verified(path, root=root) as f:
        return f.read()


def read_text_info(path: Path, *, root: Path | None = None) -> tuple[str, str]:
    """返回 (正文, 实际编码)。"""
    return decode_bytes(read_bytes(path, root=root))


def read_text(path: Path, *, root: Path | None = None) -> str:
    return read_text_info(path, root=root)[0]
