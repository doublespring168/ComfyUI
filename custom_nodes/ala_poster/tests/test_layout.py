import unittest

from PIL import Image

from custom_nodes.ala_poster import AlaPosterArt
from custom_nodes.ala_poster.layout import Poster, pairs
from custom_nodes.ala_poster.typography import fit, text


class LayoutTests(unittest.TestCase):
    def test_storyboard_keeps_both_edges_of_the_new_artwork(self):
        scene = Image.new("RGB", (896, 1088), "#535353")
        scene.paste("#11AA44", (0, 0, 896, 110))
        scene.paste("#2244CC", (0, 978, 896, 1088))
        poster = Poster(
            "连续分镜",
            "黑体",
            "#EF4D4B",
            "品牌",
            "栏目",
            "分镜示例",
            "",
            "",
            "店员｜如何将当天的配送订单按出发时间排好？",
            "先登记｜把订单按配送时间分类。\n再复核｜检查客户地址和订单数量。",
            "周末配送",
        )
        result = poster.render(scene)
        self.assertEqual(result.size, (1080, 1920))
        pixels = {result.getpixel((200, y)) for y in range(1920)}
        self.assertIn((17, 170, 68), pixels)
        self.assertIn((34, 68, 204), pixels)

    def test_mixed_script(self):
        content = "业务数据（FooBar1234）"
        block = text(content, 187, 32)
        self.assertLessEqual(block.width, 187)
        self.assertEqual("".join(value for value, _ in block.lines), content)

    def test_labels_are_optional(self):
        rows = list(pairs("第一行\n地点｜东湖\n第二行|还有｜分隔符\n标题｜\n"))
        self.assertEqual(
            rows, [("", "第一行"), ("地点", "东湖"), ("第二行|还有", "分隔符"), ("标题", "")]
        )

    def test_empty_copy_has_no_default_text(self):
        clean = Image.new("RGB", (1080, 1920), "#feebd1")
        result = Poster("中心主视觉", "宋体", "#EA5554", *([""] * 8)).render(clean)
        self.assertEqual(clean.tobytes(), result.tobytes())

    def test_longer_headline_wraps_without_cutting_words(self):
        short = fit("每日咖啡", 920, 320, 130, "headline")
        content = "为什么同一包咖啡豆每天早晨冲出的味道都不一样？"
        long = fit(content, 920, 320, 130, "headline")
        self.assertLess(long.size, short.size)
        self.assertEqual("".join(v for v, _ in long.lines), content)
        self.assertLessEqual(long.height, 320)
        self.assertLessEqual(long.width, 920)

    def test_new_scene_changes_visual_instructions(self):
        style = ("黑白纪实摄影", "右侧人物", "黑体", "#EF4D4B")
        first = AlaPosterArt.execute("手冲咖啡", *style).result[0]
        second = AlaPosterArt.execute("修复提琴", *style).result[0]
        self.assertIn("手冲咖啡", first)
        self.assertNotIn("手冲咖啡", second)
        self.assertIn("修复提琴", second)
        self.assertIn("黑白纪实摄影", second)


if __name__ == "__main__":
    unittest.main()
