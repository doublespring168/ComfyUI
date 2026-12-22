import math
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import ImageFont

LOCAL = Path.home() / "Library/Fonts"
APPLE = Path("/System/Library/Fonts")
FALLBACK = (
    (APPLE / "STHeiti Medium.ttc", 1),
    (Path("C:/Windows/Fonts/msyh.ttc"), 0),
    (Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"), 2),
    (Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"), 0),
)
FACES = {
    "headline": ((LOCAL / "AlibabaPuHuiTi-3-115-Black.ttf", 0),),
    "bold": ((LOCAL / "AlibabaPuHuiTi-3-95-ExtraBold.ttf", 0),),
    "body": ((LOCAL / "AlibabaPuHuiTi-3-65-Medium.ttf", 0),),
    "slant": ((LOCAL / "DingTalk JinBuTi.ttf", 0),),
    "serif": ((APPLE / "Supplemental/Songti.ttc", 0), (Path("C:/Windows/Fonts/simsun.ttc"), 0)),
    "brush": ((LOCAL / "新叶念体.otf", 0), (APPLE / "Supplemental/Songti.ttc", 0)),
}
BREAK_BEFORE = "，。！？；：、…）》”’】〕」』,.;:?!%)]"
BREAK_AFTER = "（《“‘【〔「『(["
TOKENS = re.compile(r"[a-zA-Z0-9]+(?:[./:@_-][a-zA-Z0-9]+)*|.", re.DOTALL)


@lru_cache(maxsize=192)
def font(face, size):
    for path, index in FACES[face] + FALLBACK:
        if path.is_file():
            return ImageFont.truetype(
                str(path), size, index=index, layout_engine=ImageFont.Layout.BASIC
            )
    raise RuntimeError("未找到中文字体，请安装思源黑体或系统中文字体。")


def lines_for(text, face, width):
    for paragraph in text.splitlines():
        if not paragraph.strip():
            continue
        parts = []
        for word in TOKENS.findall(paragraph.strip()):
            parts.extend(word if face.getlength(word) > width else [word])
        line = ""
        length = 0
        for word in parts:
            size = face.getlength(word)
            if line and length + size > width:
                carry = ""
                if (
                    len(line) > 1
                    and (word[0] in BREAK_BEFORE or line[-1] in BREAK_AFTER)
                    and face.getlength(line[-1]) + size <= width
                ):
                    carry = line[-1]
                    line = line[:-1]
                yield line.rstrip()
                line = carry
                length = face.getlength(carry)
            if line or not word.isspace():
                line += word
                length += size
        if line.strip():
            yield line.rstrip()


@dataclass(frozen=True)
class Text:
    lines: tuple
    face: str
    size: int
    step: int

    @property
    def height(self):
        return len(self.lines) * self.step

    @property
    def width(self):
        return max((w for _, w in self.lines), default=0)

    def draw(self, draw, x, y, fill, align="left", stroke=0, edge=None):
        face = font(self.face, self.size)
        for line, width in self.lines:
            left = x - (width if align == "right" else width // 2 if align == "center" else 0)
            _, t, _, b = face.getbbox(line)
            draw.text(
                (left, y + (self.step - b + t) // 2),
                line,
                fill=fill,
                font=face,
                anchor="lt",
                stroke_width=stroke,
                stroke_fill=edge,
            )
            y += self.step


def text(value, width, size, face="body", leading=1.34, balance=False):
    size = max(1, round(size))
    family = font(face, size)
    lines = list(lines_for(value, family, width))
    if balance and len(lines) > 1 and "\n" not in value:
        narrow = min(width, math.ceil(family.getlength(value) / len(lines) + size * 0.8))
        balanced = list(lines_for(value, family, narrow))
        if len(balanced) == len(lines):
            lines = balanced
    measured = tuple((line, math.ceil(family.getlength(line))) for line in lines)
    step = max(
        round(leading * size),
        max((family.getbbox(s)[3] - family.getbbox(s)[1] for s, _ in measured), default=0),
    )
    return Text(measured, face, size, step)


def fit(value, width, height, top, face, leading=1.16):
    lo, hi = 1, max(1, int(top))
    while lo < hi:
        middle = (lo + hi + 1) // 2
        block = text(value, width, middle, face, leading, True)
        if block.height <= height and block.width <= width:
            lo = middle
        else:
            hi = middle - 1
    result = text(value, width, lo, face, leading, True)
    if result.width > width or result.height > height:
        raise ValueError("内容超出了排版区域，请减少手动换行或拆成多张海报。")
    return result
