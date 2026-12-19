import unittest

import review_i18n as i18n
from review_server import HTML_PAGE


class LanguageTests(unittest.TestCase):
    def test_precedence(self):
        headers = {"Accept-Language": "fr,zh-HK;q=0.9,en;q=0.5"}
        self.assertEqual(i18n.select(headers, "/"), "zh-Hant")
        headers["Cookie"] = "paper_review_lang=en"
        self.assertEqual(i18n.select(headers, "/"), "en")
        self.assertEqual(i18n.select(headers, "/?lang=zh-CN"), "zh-Hans")
        headers["X-Paper-Language"] = "ja"
        self.assertEqual(i18n.select(headers, "/?lang=zh-CN"), "ja")

    def test_controls(self):
        for code in ("ja", "en", "zh-Hans", "zh-Hant"):
            token = i18n.current.set(code)
            try:
                self.assertEqual(i18n.MESSAGES["ja"].keys(), i18n.MESSAGES[code].keys())
                page = i18n.render(HTML_PAGE)
                self.assertNotIn("{{", page)
                self.assertIn(f'<html lang="{code}">', page)
            finally:
                i18n.current.reset(token)
