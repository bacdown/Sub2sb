"""四期：前端 MIHOMO_DNS_PRESETS 常量与后端 mihomo_options.DNS_PRESETS 一致性。

前端在 /api/options 返回前用内嵌常量先渲染 mihomo DNS 预置项，两份数据
必须完全一致，否则首屏与服务端渲染结果会漂移。
"""

import json
import re
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from mihomo_options import DNS_PRESETS


def _extract_js_object_constant(html, name):
    match = re.search(rf"const {name} = ", html)
    if not match:
        raise AssertionError(f"未在 public/index.html 中找到常量 {name}")
    start = html.index("{", match.end())
    depth = 0
    for index in range(start, len(html)):
        char = html[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return json.loads(html[start:index + 1])
    raise AssertionError(f"常量 {name} 的对象字面量未闭合")


class FrontendPresetConsistencyTests(unittest.TestCase):
    def test_mihomo_dns_presets_match_backend(self):
        html = (PROJECT_ROOT / "public" / "index.html").read_text(encoding="utf-8")
        frontend = _extract_js_object_constant(html, "MIHOMO_DNS_PRESETS")
        self.assertEqual(frontend, DNS_PRESETS)


if __name__ == "__main__":
    unittest.main()
