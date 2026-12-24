"""后台配置页左边的标题只显示一行，放不下会被省略（11-08 截图），长说明要放进 hint，hint 会换行。"""
import json
import unittest
from pathlib import Path

SCHEMA = Path(__file__).resolve().parents[1] / "plugins/ling_core/_conf_schema.json"
LIMIT = 18   # 11-08 的窗口里一行放得下 26 个汉字，窗口窄时更少


def width(text):
    return sum(0.5 if ord(c) < 128 else 1 for c in text)


def entries(schema):
    for value in schema.values():
        yield value
        yield from entries(value.get("items", {}))
        for template in value.get("templates", {}).values():
            yield from entries(template.get("items", {}))


class ConfigLabelTests(unittest.TestCase):
    def test_every_label_fits_on_one_line(self):
        schema = json.loads(SCHEMA.read_text(encoding="utf-8-sig"))
        self.assertEqual([v["description"] for v in entries(schema) if width(v.get("description", "")) > LIMIT], [])


if __name__ == "__main__":
    unittest.main()
