import re

import numpy as np
import torch
from PIL import Image

from comfy_api.latest import ComfyExtension, io

PosterDesign = io.Custom("ALA_POSTER_DESIGN")
FRAMING = {
    "右侧人物": "主体偏右，面部或物件的关键细节置于右上三分点，左下留出安静的环境。",
    "中心主视觉": "视觉重心居中略高，主体轮廓完整，背景向四边自然延伸。",
    "连续分镜": "按照指定的分镜顺序，用同一组主体串联连续时刻，前后景错落，画面上下呼应。",
    "纸张拼贴": "正面俯拍，干净的纸面层次和侧光投影，主体集中在中部。",
    "线索图解": "结构清楚，沿引导线从左上走向右下，突出一个视觉焦点。",
    "文字主导": "以极简的几何剪影或单一象征物提炼主题，中心区域保持简洁。",
    "票据": "物件的正面特写，规整的轴线，细节清晰，边缘留出干净的底色。",
    "报刊": "编辑摄影构图，单一焦点，清晰的黑白层次与局部强调色。",
}
FONTS = ["黑体", "宋体", "动感斜体", "红底白字", "笔墨", "竖题", "立体金字"]


def field(name, label, multiline=False, hint=None):
    return io.String.Input(
        name,
        display_name=label,
        default="",
        multiline=multiline,
        placeholder=hint or label,
        tooltip=hint or label,
        dynamic_prompts=False,
    )


class AlaPosterArt(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="AlaPosterArt",
            display_name="主题与画面风格",
            category="海报",
            inputs=[
                field("theme", "新主题", True, "直接改写主体、场景和动作，原主题可整段替换"),
                field("art", "表现形式", True, "风格、镜头、材质和构图，可独立修改"),
                io.Combo.Input("mode", options=list(FRAMING), display_name="构图"),
                io.Combo.Input("heading", options=FONTS, display_name="标题风格"),
                io.String.Input("accent", display_name="强调色", default="#EF4D4B"),
            ],
            outputs=[
                io.String.Output(display_name="无字主视觉"),
                PosterDesign.Output(display_name="排版风格"),
            ],
        )

    @classmethod
    def execute(cls, theme, art, mode, heading, accent):
        color = accent.strip().removeprefix("#")
        color = "#" + color if re.fullmatch("[0-9a-fA-F]{6}", color) else "#EF4D4B"
        prompt = (
            f"无字商业主视觉。画面主题是{theme.strip().rstrip('。')}。"
            f"以本次主题决定人物、产品、道具和环境，将下述表现手法迁移到当前主题。{art.strip().rstrip('。')}。"
            f"{FRAMING[mode]}使用{color}作为主强调色，优先于风格中描述的强调色。"
            "只画场景和物件，画面干净，物件表面无印刷。所有字母、汉字、数字、符号、"
            "字幕、商标、水印、二维码、文本框和图文版式都不要出现。"
        )
        return io.NodeOutput(prompt, (mode, heading, color))


class AlaPosterLayout(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="AlaPosterLayout",
            display_name="全部文案与自适应排版",
            category="海报",
            inputs=[
                io.Image.Input("image", display_name="新主视觉"),
                PosterDesign.Input("design", display_name="排版风格"),
                field("brand", "品牌"),
                field("category", "栏目"),
                field("title", "主标题", True, "主标题，可指定换行，长句自动折行"),
                field("subtitle", "副标题"),
                field("emblem", "画面强调字", True, "图内大字或数字，可留空"),
                field("quote", "引语", True, "每行一条，可写成 署名｜原话"),
                field("notes", "信息与对话", True, "每行一组，可写成 标签｜内容"),
                field("footer", "页脚", True, "页脚文案，可换行"),
            ],
            outputs=[io.Image.Output(display_name="成图 1080 × 1920")],
        )

    @classmethod
    def execute(cls, image, design, brand, category, title, subtitle, emblem, quote, notes, footer):
        from .layout import Poster

        layout = Poster(*design, brand, category, title, subtitle, emblem, quote, notes, footer)
        result = []
        for frame in image:
            rgb = frame[..., :3].detach().cpu().numpy()
            art = Image.fromarray(np.clip(np.rint(rgb * 255), 0, 255).astype(np.uint8))
            poster = layout.render(art)
            result.append(torch.from_numpy(np.asarray(poster, dtype=np.float32) / 255.0))
        return io.NodeOutput(torch.stack(result))


class PosterExtension(ComfyExtension):
    async def get_node_list(self):
        return [AlaPosterArt, AlaPosterLayout]


async def comfy_entrypoint():
    return PosterExtension()
