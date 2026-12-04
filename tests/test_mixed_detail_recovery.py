import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from invoice_desktop.controller import load_engine


class MixedDetailRecoveryTests(unittest.TestCase):
    def extract(self, *, gap=3, amount="19.01"):
        engine = load_engine(Path(__file__).resolve().parents[1] / "engine", "invoice_pipeline.py")
        broken = ["*电子元件*端子", "ZX-2", "PCS", "29.505", amount, "10%", "1.90"]
        intact = ["*电子元件*端子", "ZX-3", "PCS", "1", "4.00", "4.00", "10%", "0.40"]

        def word(text, left, top):
            return {"text": text, "x0": left, "x1": left + len(text) * 4.5, "top": top, "bottom": top + 9}

        words = [word(text, left, 160) for text, left in zip(broken, [13, 120, 198, 286, 411, 467, 562])]
        words.append(word("/A01", 120, 174))
        words.extend(word(text, left, 198) for text, left in zip(intact, [13, 120, 198, 286, 334, 411, 467, 562]))
        words.append(word("合计", 60, 225))
        chars = [word("2", 286, 160)] + [word(char, 290.5 + gap + 4.5 * i, 160) for i, char in enumerate("9.505")]
        text = "\n".join([
            "发票号码：00000000000000000001", "名称：测试采购单位", "名称：测试供货单位",
            "项目名称 规格型号 单位 数量 单价 金额 税率 税额", " ".join(broken), "/A01", " ".join(intact),
            "合计", "价税合计（小写）¥25.31",
        ])
        page = SimpleNamespace(extract_text=lambda: text, extract_words=lambda: words,
                               extract_tables=lambda: [[]], chars=chars)
        with patch.object(engine.pdfplumber, "open", return_value=nullcontext(SimpleNamespace(pages=[page]))):
            return engine.extract_pdf_record("test-invoice.pdf", 7)

    def test_recovers_only_the_affected_row_and_keeps_its_continuation(self):
        record, issues = self.extract()
        self.assertEqual(issues, [])
        self.assertEqual(record["detail_total"], "25.31")
        self.assertEqual([(row["spec"], row["quantity"], row["amount"]) for row in record["details"]],
                         [("ZX-2/A01", "2", "19.01"), ("ZX-3", "1", "4.00")])

    def test_blocks_when_the_printed_amount_or_character_positions_do_not_confirm_the_split(self):
        for options in ({"gap": 0}, {"amount": "19.02"}):
            with self.subTest(options=options):
                record, issues = self.extract(**options)
                self.assertIsNone(record)
                self.assertTrue(any(issue["field"] == "detail" for issue in issues))
