import unittest
from pathlib import Path

from invoice_desktop.controller import load_engine


class ShippingFeeRulesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        engine_dir = Path(__file__).resolve().parents[1] / "engine"
        cls.engine = load_engine(engine_dir, "invoice_pipeline.py")

    @staticmethod
    def detail(name, specification, amount, tax):
        return dict(name=name, spec=specification, amount=amount, tax=tax, unit="件", quantity="2")

    def test_fee_label_in_specification_accumulates_on_the_most_recent_product(self):
        details = [self.detail("端子", "A1", "20.00", "2.60"), self.detail("端子", "A2", "40.00", "5.20"),
                   self.detail("端子", " 快件费 ", "3.00", "0.39"), self.detail("端子", "快递费", "1.00", "0.13")]
        rows = self.engine.build_rows(1, "测试供货单位", details)
        self.assertEqual([(row["spec"], row["quantity"], row["net_amount"], row["tax"], row["amount"]) for row in rows],
                         [("A1", "2", "20.00", "2.60", "22.60"), ("A2", "2", "44.00", "5.72", "49.72")])

    def test_courier_fee_alias_in_product_name_is_recognized(self):
        details = [self.detail("端子", "A1", "20.00", "2.60"), self.detail("*运输服务*快件费（补收）", "", "3.00", "0.39")]
        rows = self.engine.build_rows(1, "测试供货单位", details)
        self.assertEqual([row["amount"] for row in rows], ["25.99"])

    def test_partial_match_in_specification_keeps_the_product_row(self):
        details = [self.detail("端子", "A1", "20.00", "2.60"), self.detail("端子", "A2（含快件费）", "3.00", "0.39")]
        rows = self.engine.build_rows(1, "测试供货单位", details)
        self.assertEqual([row["spec"] for row in rows], ["A1", "A2（含快件费）"])

    def test_fee_at_start_requires_a_preceding_product_in_the_same_invoice(self):
        details = [self.detail("端子", "快件费", "3.00", "0.39"), self.detail("端子", "A1", "20.00", "2.60")]
        with self.assertRaisesRegex(ValueError, "no previous normal detail"):
            self.engine.build_rows(1, "测试供货单位", details)
