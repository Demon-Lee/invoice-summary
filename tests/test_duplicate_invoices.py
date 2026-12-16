import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from invoice_desktop.controller import Controller, load_engine
from tests.fixtures import template


ENGINE = Path(__file__).resolve().parents[1] / "engine"


class DuplicateInvoiceTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.engine = load_engine(ENGINE, "invoice_pipeline.py")
        self.files = [self.root / "原版.pdf", self.root / "renamed.pdf"]
        for index, path in enumerate(self.files):
            path.write_bytes(f"different PDF representation {index}".encode())

    def records(self, number, codes=(None, None)):
        return [dict(pdf=str(path), invoice_number=number, invoice_code=code, sequence=index,
                     grand_total="10.00", detail_total="10.00",
                     rows=[dict(sequence=index, product_name="端子", spec="A", unit="个",
                                quantity="1", amount="10.00", manufacturer="测试供货单位")])
                for index, (path, code) in enumerate(zip(self.files, codes), 1)]

    def test_desktop_preview_blocks_duplicate_number_in_different_files(self):
        number = "00000000000000000001"
        records = {record["pdf"]: record for record in self.records(number, ("0000000010", "0000000020"))}
        workbook = template(self.root / "验收领用.xlsx")
        before = {path: path.read_bytes() for path in [workbook, *self.files]}
        self.addCleanup(lambda: self.assertEqual(before, {path: path.read_bytes() for path in before}))
        def extract(path, sequence):
            record = records[str(path)]
            return dict(record, sequence=sequence, rows=[dict(record["rows"][0], sequence=sequence)]), []

        with (patch("invoice_desktop.controller.load_engine", return_value=self.engine),
              patch.object(self.engine, "classify_pdf_document", return_value={"kind": "invoice"}),
              patch.object(self.engine, "extract_pdf_record", side_effect=extract)):
            controller = Controller(ENGINE, state_dir=self.root / "state")
            preview = controller.preview(self.root, workbook)
            self.assertFalse(preview.clean)
            issue = preview.payload["exceptions"][0]
            self.assertEqual(issue["field"], "duplicate_invoice")
            for text in (number, "原版.pdf", "renamed.pdf"):
                self.assertIn(text, issue["message"])
            with self.assertRaisesRegex(ValueError, "存在未解决异常"):
                controller.apply(preview)

    def test_legacy_invoices_use_code_as_part_of_identity(self):
        number = "00001234"
        self.assertEqual(self.engine._duplicate_invoice_issues(self.records(number, ("0000000010", "0000000020"))), [])
        exact = self.engine._duplicate_invoice_issues(self.records(number, ("0000000010", "0000000010")))
        self.assertIn("重复发票", exact[0]["message"])
        suspected = self.engine._duplicate_invoice_issues(self.records(number, ("0000000010", None)))
        self.assertIn("疑似重复发票", suspected[0]["message"])

    def test_rename_apply_rechecks_duplicates_from_saved_records(self):
        records = self.root / "records.json"
        records.write_text(json.dumps({"records": self.records("00000000000000000002")}), encoding="utf-8")
        before = {path: path.read_bytes() for path in self.files}
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.engine.main(["rename", "--records", str(records), "--apply"])
        self.assertEqual(json.loads(output.getvalue())["exceptions"][0]["field"], "duplicate_invoice")
        self.assertEqual({path: path.read_bytes() for path in self.root.glob("*.pdf")}, before)
