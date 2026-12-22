import re

from PIL import Image, ImageColor, ImageDraw, ImageOps

from .typography import Text, fit, text

W, H = 1080, 1920
M = 58
LIVE = W - M * 2
INK = "#19191C"
WHITE = "#FFFFFF"


def pairs(content):
    for row in content.splitlines():
        if not row.strip():
            continue
        name, separator, body = row.partition("｜" if "｜" in row else "|")
        yield (name.strip(), body.strip()) if separator else ("", row.strip())


def tint(color, ratio):
    return tuple(round(255 + (v - 255) * ratio) for v in ImageColor.getrgb(color))


def contrast(color):
    r, g, b = ImageColor.getrgb(color)
    return INK if 0.2126 * r + 0.7152 * g + 0.0722 * b > 166 else WHITE


class Poster:
    def __init__(
        self, mode, heading, accent, brand, category, title, subtitle, emblem, quote, notes, footer
    ):
        self.mode = mode
        self.heading = heading
        self.accent = accent
        self.on_accent = contrast(accent)
        self.ink = accent if self.on_accent == WHITE else INK
        self.paper = mode in ("纸张拼贴", "票据", "报刊") or heading in ("笔墨", "竖题", "宋体")
        self.base = "#FBF8EF" if self.paper else WHITE
        self.cover = heading in ("红底白字", "立体金字")
        self.right = mode == "右侧人物"
        self.press = mode == "报刊"
        self.type = mode == "文字主导"
        self.ticket = mode == "票据"
        self.grid = mode == "线索图解"
        self.stack = mode == "连续分镜"
        self.gold = heading == "立体金字"
        self.vertical = heading == "竖题"
        self.face = {
            "宋体": "serif",
            "笔墨": "brush",
            "动感斜体": "slant",
            "立体金字": "slant",
            "竖题": "serif",
        }.get(heading, "headline")
        self.brand, self.category = brand.strip(), category.strip()
        self.title, self.subtitle = title.strip(), subtitle.strip()
        self.emblem, self.footer = emblem.strip(), footer.strip()
        self.quotes, self.notes = list(pairs(quote)), list(pairs(notes))
        self.full_art = not any((brand, category, title, subtitle, emblem, quote, notes, footer))

    def measure(self, scale):
        self.gap = max(2, round(26 * scale))
        g = self.gap
        header = 0
        if self.brand or self.category:
            self.logo = fit(
                self.brand, 410 if self.category else LIVE, 68 * scale, 56 * scale, "headline"
            )
            self.section = fit(
                self.category, 520 if self.brand else LIVE, 64 * scale, 34 * scale, "bold"
            )
            header = max(self.logo.height, self.section.height) + g
        if self.press:
            header += g
        title_height = min(720, max(320, 38 * len(self.title.splitlines())))
        self.headline = fit(
            self.title,
            LIVE - 12,
            title_height * scale,
            (158 if self.gold else 130) * scale,
            self.face,
            1.12,
        )
        self.sub = text(self.subtitle, LIVE, 40 * scale, "bold", 1.27, True)
        header += self.headline.height + self.sub.height + (g if self.sub.height else 0)
        self.top = header + g * 3 if header else 0
        self.foot = text(self.footer, LIVE, 37 * scale, "bold", 1.32, True)
        self.bottom = self.foot.height + 2 * g if self.foot.height else 0
        col = min(
            335,
            max(
                182,
                max(
                    (text(k, LIVE, 39 * scale, "headline").width + 8 for k, v in self.notes if v),
                    default=0,
                ),
            ),
        )
        self.rows = []
        self.indent = 48 if self.grid else 0
        usable = LIVE - self.indent
        for label, body in self.notes:
            side = label and body and not self.stack and not self.ticket and not self.gold
            key = (
                fit(label, col, 50 * scale, 39 * scale, "headline", 1.23)
                if side and len(label) <= 10
                else text(
                    label,
                    col if side else usable,
                    (39 if body else 48) * scale,
                    "headline",
                    1.23,
                    True,
                )
            )
            value = text(body, usable - col - g if side else usable, 40 * scale, "body", 1.33, True)
            h = max(key.height, value.height) if side else key.height + value.height
            self.rows.append((key, value, col + g if side else 0, h + 2 * g))
        self.bottom += sum(r[3] for r in self.rows)
        self.free = H - self.top - self.bottom
        self.qwidth = 480 if self.right else LIVE
        if self.type and not self.emblem:
            self.qwidth = LIVE - 88
        self.entries = []
        main_size = 62 if self.type and not self.emblem else 43 if self.right else 48
        for name, body in self.quotes:
            name_box = text(name, self.qwidth - 2 * g, 31 * scale, "bold")
            body_box = text(body, self.qwidth - 2 * g, main_size * scale, "headline", 1.28, True)
            self.entries.append((name_box, body_box))
        self.quote_height = sum(a.height + b.height + g for a, b in self.entries) + (
            g if self.entries else 0
        )
        return self.free - self.quote_height

    def header(self, draw):
        g = self.gap
        if not self.top:
            return
        fill = self.accent if self.cover else self.base
        dark = self.on_accent if self.cover else INK
        spot = self.on_accent if self.cover else self.ink
        draw.rectangle((0, 0, W, self.top - 1), fill)
        y = g * 3 // 2
        if self.brand or self.category:
            h = max(self.logo.height, self.section.height)
            self.logo.draw(draw, M, y + (h - self.logo.height) // 2, spot)
            self.section.draw(draw, W - M, y + (h - self.section.height) // 2, dark, "right")
            y += h + g
        if self.press:
            for dy, width in ((0, 6), (10, 2)):
                draw.line((M, y + dy, W - M, y + dy), INK, width)
            y += g
        centered = self.gold or self.heading in ("宋体", "笔墨", "竖题") or self.press
        for index, (line, width) in enumerate(self.headline.lines):
            color = spot if index or self.press else dark
            left = (W - width) // 2 if centered else M
            single = Text(((line, width),), self.face, self.headline.size, self.headline.step)
            if self.gold:
                single.draw(draw, left, y + 7, "#972410", stroke=5, edge="#972410")
                color = "#FFE893"
            single.draw(draw, left, y, color)
            y += single.height
        self.sub.draw(
            draw, W // 2 if centered else M, y + g, dark, "center" if centered else "left"
        )

    def body(self, draw):
        y = H - self.bottom
        g = self.gap
        strip = not self.footer and not (
            self.press or self.grid or self.ticket or self.type or self.cover
        )
        bg = self.accent if strip else "#FFEA9A" if self.gold else self.base
        fg = self.on_accent if strip else INK
        label = fg if strip else self.ink
        if self.rows:
            draw.rectangle((0, y, W, H), bg)
        if self.grid and self.rows:
            draw.line((M + 10, y + g, M + 10, y + sum(r[3] for r in self.rows) - g), self.ink, 4)
        for i, (key, value, offset, height) in enumerate(self.rows):
            left = M + self.indent
            if self.stack and i % 2 == 0:
                draw.rectangle((0, y, W, y + height - 1), self.accent)
                main = key_color = self.on_accent
            else:
                main, key_color = fg, label
            if self.ticket:
                for x in range(M, W - M, 22):
                    draw.line((x, y, x + 12, y), INK, 2)
            elif not self.stack and (i or self.press or self.type):
                draw.line(
                    (left, y, W - M, y),
                    fg if strip or self.press or self.type else tint(self.accent, 0.42),
                    2,
                )
            if self.grid:
                draw.ellipse((M, y + g - 3, M + 20, y + g + 17), WHITE, self.ink, 5)
            key.draw(draw, left, y + g, key_color)
            value.draw(draw, left + offset, y + g + (0 if offset else key.height), main)
            y += height
        if self.foot.height:
            draw.rectangle((0, y, W, H), self.accent)
            self.foot.draw(draw, W // 2, y + g, self.on_accent, "center")

    def quote(self, draw, y):
        if not self.entries:
            return
        g = self.gap
        x = M if self.right else (W - self.qwidth) // 2
        right = x + self.qwidth
        bottom = y + self.quote_height
        if self.mode == "纸张拼贴":
            draw.rectangle((x + 10, y + 10, right + 10, bottom + 10), "#C2B6A3")
            draw.rectangle((x, y, right, bottom), "#FFF7E0")
            draw.polygon(
                [(x + 95, y - 13), (x + 260, y - 6), (x + 255, y + 19), (x + 91, y + 10)], "#E9DDCB"
            )
        elif self.ticket or self.press or self.stack or self.type:
            draw.rectangle((x, y, right, bottom), self.base)
            draw.line((x, y, right, y), INK if self.press else self.ink, 6)
        else:
            draw.rounded_rectangle((x, y, right, bottom), min(36, g + 6), WHITE, self.accent, 3)
            if self.right:
                tail = y + self.quote_height // 2
                draw.polygon(
                    [(right - 4, tail - 12), (right + 32, tail - 24), (right - 4, tail + 22)], WHITE
                )
                draw.line(
                    (right - 1, tail - 12, right + 32, tail - 24, right - 1, tail + 22),
                    self.accent,
                    3,
                )
        for name, body in self.entries:
            y += g
            name.draw(draw, x + g, y, self.ink)
            y += name.height
            body.draw(draw, x + g, y, INK)
            y += body.height

    def emblem_text(self, draw, height):
        if not self.emblem:
            return
        if not self.type and not self.right and not self.grid and len(self.emblem) <= 2:
            mark = fit(self.emblem, 145, 102, 78, "headline")
            draw.rounded_rectangle(
                (M, self.top + 33, M + mark.width + 40, self.top + 55 + mark.height),
                10,
                self.accent,
            )
            mark.draw(draw, M + 20, self.top + 44, self.on_accent)
            return
        side = self.right or self.grid
        width = 422 if side else LIVE - 45
        if self.grid and ("\n" in self.emblem or "　" in self.emblem):
            rows = self.emblem.replace("　", "\n").splitlines()
            longest = max(len(row) for row in rows)
            maximum = max(32, min(76, width // max(longest, 1)))
            badge = fit("\n".join(rows), width, height * 0.8, maximum, "bold", 1.56)
            y = self.top + (height - badge.height) // 2
            for line in badge.lines:
                item = Text((line,), badge.face, badge.size, badge.step)
                draw.rounded_rectangle(
                    (M - 12, y + 2, M + item.width + 12, y + item.height - 2), 8, WHITE
                )
                item.draw(draw, M, y, self.ink)
                y += badge.step
            return
        amount = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*([^\d\s]{1,5})", self.emblem)
        if self.right and amount:
            number = fit(amount[1], width, height * 0.52, 350, "headline", 1.02)
            unit = fit(amount[2], width, height * 0.22, 79, "bold")
            y = self.top + (height - number.height - unit.height) // 2
            number.draw(draw, M, y, self.ink, stroke=4, edge=self.base)
            unit.draw(draw, M + 6, y + number.height, INK, stroke=3, edge=self.base)
            return
        content = "\n".join(self.emblem.replace("\n", "")) if self.vertical else self.emblem
        maximum = 510 if self.type else 185 if self.right else 112
        max_height = height * (0.9 if self.type else 0.66)
        if "\n" not in content and len(content) <= 10:
            max_height = min(max_height, maximum * 1.18)
        badge = fit(content, width, max_height, maximum, self.face, 1.1)
        x = M + width // 2 if side else W // 2
        y = self.top + (height - badge.height) // 2
        if self.ticket or self.vertical or len(badge.lines) > 1 and not self.grid:
            w = badge.width // 2 + 22
            draw.rounded_rectangle(
                (x - w, y - 14, x + w, y + badge.height + 14),
                12,
                INK if self.ticket else self.accent,
            )
            badge.draw(draw, x, y, WHITE if self.ticket else self.on_accent, "center")
        else:
            badge.draw(draw, x, y, self.ink, "center", max(2, badge.size // 35), WHITE)

    def storyboard(self, canvas, draw, art):
        has_copy = bool(self.entries or self.emblem)
        width = 680 if has_copy else W
        view = ImageOps.contain(art, (width, self.free), Image.Resampling.LANCZOS)
        x = 0 if has_copy else (W - view.width) // 2
        y = self.top + (self.free - view.height) // 2
        canvas.paste(view, (x, y))
        if not has_copy:
            return
        left = view.width + 35
        available = W - left - 35
        for size in range(52, 0, -1):
            blocks = []
            if self.emblem:
                blocks.append((text(self.emblem, available, size, "headline", 1.25), self.ink))
            for name, body in self.quotes:
                if name:
                    blocks.append((text(name, available, size * 0.66, "bold"), self.ink))
                if body:
                    blocks.append((text(body, available, size, "headline", 1.32, True), INK))
            height = sum(block.height + self.gap for block, _ in blocks)
            if height + 2 * self.gap <= self.free:
                break
        else:
            raise ValueError("分镜旁的文字放不下，请把部分内容移到信息与对话栏。")
        y = self.top + (self.free - height) // 2
        draw.line((left, y - self.gap, left + 72, y - self.gap), self.ink, 8)
        for block, fill in blocks:
            block.draw(draw, left, y, fill)
            y += block.height + self.gap

    def render(self, art):
        if self.full_art:
            if self.stack:
                return ImageOps.pad(art, (W, H), Image.Resampling.LANCZOS, color=self.base)
            return ImageOps.fit(art, (W, H), Image.Resampling.LANCZOS)
        for percent in range(100, 0, -4):
            if self.measure(percent / 100) >= (435 if self.emblem else 365):
                break
        else:
            raise ValueError("当前文字量超出单张海报可容纳的行数，请分成多张。")
        canvas = Image.new("RGB", (W, H), self.base)
        draw = ImageDraw.Draw(canvas)
        self.header(draw)
        if self.stack:
            self.storyboard(canvas, draw, art)
            self.body(draw)
            return canvas
        gap = self.gap if self.entries else 0
        tail = H - self.bottom
        quote_start = tail - self.quote_height - gap
        if self.right:
            image_end = tail
        elif self.type and not self.emblem and self.entries:
            image_end = tail
            quote_start = self.top + (self.free - self.quote_height) // 2
        else:
            image_end = quote_start + self.quote_height // 3
        margin = M if self.press or self.ticket else 0
        box = (W - 2 * margin, image_end - self.top)
        view = ImageOps.fit(
            art, box, Image.Resampling.LANCZOS, centering=(0.72 if self.right else 0.5, 0.45)
        )
        canvas.paste(view, (margin, self.top))
        self.emblem_text(draw, quote_start - self.top)
        self.quote(draw, quote_start)
        self.body(draw)
        return canvas
