"""Official bill import and local reconciliation. Fixtures are synthetic only."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from decimal import Decimal
from pathlib import Path
from xml.etree.ElementTree import Element, SubElement, tostring

from scripts.bookkeeping.official_import import (
    OfficialSourceNotVerified,
    import_official_file,
    parse_official_text,
    normalize_wechat_row,
)
from scripts.bookkeeping.reconcile import append_official_rows, monthly_totals, read_ledger
from scripts.bookkeeping.sanitize import assert_safe_for_external_model, contains_long_digits
from scripts.bookkeeping.__main__ import main

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "bookkeeping"


def _minimal_xlsx(rows):
    """Build a tiny xlsx (shared strings + sheet1) for parser coverage."""
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    sst = Element("sst", xmlns=ns)
    index = {}

    def sid(text):
        if text not in index:
            index[text] = len(index)
            si = SubElement(sst, "si")
            SubElement(si, "t").text = text
        return index[text]

    sheet = Element("worksheet", xmlns=ns)
    data = SubElement(sheet, "sheetData")
    for r, row in enumerate(rows, 1):
        el = SubElement(data, "row", r=str(r))
        for value in row:
            cell = SubElement(el, "c", t="s")
            SubElement(cell, "v").text = str(sid(value))
    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>
</Types>"""
    rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""
    wb = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets>
</workbook>"""
    wb_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>
</Relationships>"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("xl/workbook.xml", wb)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/sharedStrings.xml", tostring(sst, encoding="unicode"))
        zf.writestr("xl/worksheets/sheet1.xml", tostring(sheet, encoding="unicode"))
    return buf.getvalue()


class OfficialImportTests(unittest.TestCase):
    def test_wechat_official_csv_strips_ids_and_skips_closed(self):
        rows = import_official_file(FIXTURES / "wechat_official_sample.csv", "wechat")
        self.assertEqual(len(rows), 2)
        expense, income = rows
        self.assertEqual(expense["merchant"], "示例便利店")
        self.assertEqual(expense["amount"], "-12.30")
        self.assertEqual(income["amount"], "50.00")
        for row in rows:
            blob = json.dumps(row, ensure_ascii=False)
            self.assertFalse(contains_long_digits(blob))
            self.assertNotIn("交易单号", blob)
            self.assertNotIn("420000", blob)
            assert_safe_for_external_model(row)
            self.assertEqual(row["source"], "wechat")
            self.assertIn("+08:00", row["time"])

    def test_alipay_official_source_is_rejected(self):
        with self.assertRaises(OfficialSourceNotVerified) as ctx:
            parse_official_text("time,amount\n2026-01-01,1", "alipay")
        self.assertIn("尚未核实", str(ctx.exception))

    def test_unverified_generic_csv(self):
        rows = import_official_file(FIXTURES / "generic_sanitized.csv", "unverified_generic")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "unverified_generic")
        self.assertEqual(rows[0]["amount"], "-8.50")
        self.assertEqual(rows[0]["kind"], "unverified")

    def test_xlsx_and_zip_round_trip(self):
        csv_text = (FIXTURES / "wechat_official_sample.csv").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            zpath = tmp_path / "wechat.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("微信支付账单明细.csv", csv_text)
            rows = import_official_file(zpath, "wechat")
            self.assertEqual(len(rows), 2)
            xlsx_path = tmp_path / "wechat.xlsx"
            xlsx_path.write_bytes(_minimal_xlsx([
                ["微信支付账单明细"],
                ["交易时间", "交易对方", "商品", "收/支", "金额(元)", "当前状态", "交易单号"],
                ["2026-01-08 11:00:00", "示例书店", "书", "支出", "23.00", "支付成功", "4200001234567890123"],
            ]))
            xrows = import_official_file(xlsx_path, "wechat")
            self.assertEqual(len(xrows), 1)
            self.assertEqual(xrows[0]["amount"], "-23.00")
            self.assertNotIn("420000", json.dumps(xrows[0]))

    def test_sanitize_drops_card_like_digits(self):
        row = normalize_wechat_row({
            "交易时间": "2026-01-06 09:00:00",
            "交易对方": "示例",
            "收/支": "支出",
            "金额(元)": "3.00",
            "当前状态": "支付成功",
            "交易单号": "123456789012345678",
            "备注": "含卡号1234567890123456应去掉",
        })
        self.assertIsNotNone(row)
        self.assertNotIn("1234567890123456", json.dumps(row, ensure_ascii=False))
        assert_safe_for_external_model(row)

    def test_append_and_dedupe(self):
        rows = import_official_file(FIXTURES / "wechat_official_sample.csv", "wechat")
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            first = append_official_rows(ledger, rows, window_minutes=30)
            second = append_official_rows(ledger, rows, window_minutes=30)
            self.assertEqual(first["added"], 2)
            self.assertEqual(second["added"], 0)
            self.assertEqual(second["skipped_duplicates"], 2)
            stored = read_ledger(ledger)
            self.assertEqual(len(stored), 2)
            totals = monthly_totals(stored, "2026-01")
            self.assertEqual(Decimal(totals["expense"]), Decimal("-12.30"))
            self.assertEqual(Decimal(totals["income"]), Decimal("50.00"))
            self.assertEqual(Decimal(totals["net"]), Decimal("37.70"))

    def test_cli_refuses_ledger_inside_repo(self):
        code = main([
            "--source", "wechat",
            "--input", str(FIXTURES / "wechat_official_sample.csv"),
            "--ledger", str(ROOT / "should-not-write.jsonl"),
            "--window-minutes", "30",
        ])
        self.assertEqual(code, 2)
        self.assertFalse((ROOT / "should-not-write.jsonl").exists())

    def test_cli_dry_run_and_write_outside_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            dry = main([
                "--source", "wechat",
                "--input", str(FIXTURES / "wechat_official_sample.csv"),
                "--ledger", str(ledger),
                "--window-minutes", "30",
                "--dry-run",
            ])
            self.assertEqual(dry, 0)
            self.assertFalse(ledger.exists())
            written = main([
                "--source", "wechat",
                "--input", str(FIXTURES / "wechat_official_sample.csv"),
                "--ledger", str(ledger),
                "--window-minutes", "30",
            ])
            self.assertEqual(written, 0)
            self.assertTrue(ledger.exists())

    def test_cli_rejects_alipay(self):
        with tempfile.TemporaryDirectory() as tmp:
            code = main([
                "--source", "alipay",
                "--input", str(FIXTURES / "generic_sanitized.csv"),
                "--ledger", str(Path(tmp) / "ledger.jsonl"),
                "--window-minutes", "30",
            ])
            self.assertEqual(code, 2)

    def test_window_minutes_required_positive(self):
        rows = import_official_file(FIXTURES / "generic_sanitized.csv", "unverified_generic")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                append_official_rows(Path(tmp) / "l.jsonl", rows, window_minutes=0)


    def test_xls_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            xls = Path(tmp) / "bill.xls"
            xls.write_bytes(b"\xd0\xcf\x11\xe0" + b"not-a-csv")
            with self.assertRaises(ValueError) as ctx:
                import_official_file(xls, "wechat")
            self.assertIn("xls_not_supported", str(ctx.exception))
            zpath = Path(tmp) / "bill.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("bill.xls", xls.read_bytes())
            with self.assertRaises(ValueError) as ctx:
                import_official_file(zpath, "wechat")
            self.assertIn("xls_not_supported", str(ctx.exception))

    def test_xlsx_keeps_column_alignment_with_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Header and data skip a middle cell via cell refs (merchant empty).
            path = Path(tmp) / "gap.xlsx"
            path.write_bytes(_minimal_xlsx([
                ["交易时间", "交易对方", "商品", "收/支", "金额(元)", "当前状态"],
                ["2026-01-09 12:00:00", "", "仅商品", "支出", "9.00", "支付成功"],
            ]))
            rows = import_official_file(path, "wechat")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["amount"], "-9.00")
            self.assertEqual(rows[0]["memo"], "仅商品")
            self.assertEqual(rows[0]["merchant"], "仅商品")

    def test_separated_digits_are_stripped(self):
        row = normalize_wechat_row({
            "交易时间": "2026-01-10 09:00:00",
            "交易对方": "示例",
            "收/支": "支出",
            "金额(元)": "1.00",
            "当前状态": "支付成功",
            "备注": "卡 6222-0212-3456-7890",
        })
        self.assertIsNotNone(row)
        self.assertNotIn("6222", json.dumps(row, ensure_ascii=False))

    def test_neutral_flow_excluded_from_monthly_totals(self):
        rows = parse_official_text(
            "交易时间,交易对方,收/支,金额(元),当前状态\n"
            "2026-01-11 10:00:00,示例,/ ,100.00,支付成功\n"
            "2026-01-11 11:00:00,示例店,支出,10.00,支付成功\n",
            "wechat",
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["flow_type"], "neutral")
        self.assertEqual(rows[1]["flow_type"], "expense")
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            append_official_rows(ledger, rows, window_minutes=30)
            totals = monthly_totals(read_ledger(ledger), "2026-01")
            self.assertEqual(Decimal(totals["income"]), Decimal("0"))
            self.assertEqual(Decimal(totals["expense"]), Decimal("-10.00"))

    def test_append_refuses_ledger_inside_repo(self):
        rows = import_official_file(FIXTURES / "generic_sanitized.csv", "unverified_generic")
        inside = ROOT / "should-not-write-api.jsonl"
        with self.assertRaises(ValueError) as ctx:
            append_official_rows(inside, rows, window_minutes=30)
        self.assertIn("refuse_to_write_ledger_inside_repo", str(ctx.exception))
        self.assertFalse(inside.exists())


if __name__ == "__main__":
    unittest.main()
