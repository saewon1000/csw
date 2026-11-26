import base64
import io
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import app
from openpyxl import Workbook


class PayslipAppTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test.sqlite3"
        app.initialize_db(self.db_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    @staticmethod
    def make_legacy_file(first_year, second_year, first_salary=50000, second_salary=60000):
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = "정리"
        worksheet["C3"] = first_year
        worksheet["P3"] = second_year
        worksheet["B5"] = "월봉"
        worksheet["C5"] = first_salary
        worksheet["P5"] = second_salary
        worksheet["B17"] = "소득세"
        worksheet["C17"] = first_salary // 10
        worksheet["P17"] = second_salary // 10
        worksheet["C33"] = first_salary * 12
        worksheet["P33"] = second_salary * 12
        buffer = io.BytesIO()
        workbook.save(buffer)
        workbook.close()
        return {
            "name": "%s-%s.xlsm" % (first_year, second_year),
            "content_base64": base64.b64encode(buffer.getvalue()).decode("ascii"),
        }

    def test_parse_html_extracts_amounts_and_preserves_unparsed_rows(self):
        source = """
        <table>
          <tr><th>항목</th><th>금액</th></tr>
          <tr><td>기본급</td><td>3,500,000원</td></tr>
          <tr><td>소득세</td><td>500,000원</td></tr>
          <tr><td>정산</td><td>(12,000)</td></tr>
          <tr><td>실지급액</td><td>2,988,000원</td></tr>
          <tr><td>참고</td><td>별도 안내</td></tr>
        </table>
        """

        result = app.parse_html(source)

        self.assertEqual(
            result["items"],
            [
                {"label": "기본급", "amount": 3500000},
                {"label": "소득세", "amount": -500000},
                {"label": "정산", "amount": -12000},
            ],
        )
        self.assertIn(["실지급액", "2,988,000원"], result["unparsed_rows"])
        self.assertNotIn(["참고", "별도 안내"], result["unparsed_rows"])

    def test_parser_keeps_repeated_identical_pay_items(self):
        source = """
        <table>
          <tr><td>수당</td><td>1000</td></tr>
          <tr><td>수당</td><td>1000</td></tr>
        </table>
        """

        result = app.parse_html(source)

        self.assertEqual(len(result["items"]), 2)

    def test_parser_pairs_separate_label_and_amount_rows_only_in_salary_sections(self):
        source = """
        <table>
          <tr><td>지 급 명 세</td></tr>
          <tr><td>월봉</td><td>휴일근로수당</td></tr>
          <tr><td>3000000</td><td>100000</td></tr>
          <tr><td>공 제 명 세</td></tr>
          <tr><td>소득세</td><td>지방소득세</td></tr>
          <tr><td>100000</td><td>10000</td></tr>
          <tr><td>기 본 사 항</td></tr>
          <tr><td>법정통상일급</td><td>200000</td></tr>
        </table>
        """

        result = app.parse_html(source)

        self.assertEqual(
            result["items"],
            [
                {"label": "월봉", "amount": 3000000},
                {"label": "휴일근로수당", "amount": 100000},
                {"label": "소득세", "amount": -100000},
                {"label": "지방소득세", "amount": -10000},
            ],
        )

    def test_decode_html_upload_supports_korean_legacy_encoding(self):
        source = '<table><tr><td>기본급</td><td>1000원</td></tr></table>'.encode("cp949")
        content, raw = app.decode_html_upload(base64.b64encode(source).decode("ascii"))

        self.assertIn("기본급", content)
        self.assertEqual(source, raw)
        self.assertEqual(app.parse_html(content)["items"], [{"label": "기본급", "amount": 1000}])

    def test_metadata_uses_body_heading_not_document_title_or_payment_date(self):
        for heading, expected_kind in (("급여", "salary"), ("상여", "bonus")):
            with self.subTest(kind=expected_kind):
                source = """
                <html><head><title>2025년 01월 급여명세서</title>
                <style>2024년 01월 급여명세서</style></head>
                <body><script>2023년 01월 급여명세서</script>
                <table><tr><td>2026년&nbsp;<b>07월</b> %s 명세서 ( Confidential )</td></tr>
                <tr><td>( 지급일자 : 2026.08.01 )</td></tr></table></body></html>
                """ % heading
                content, _ = app.decode_html_upload(base64.b64encode(source.encode("cp949")).decode("ascii"))

                self.assertEqual(
                    app.parse_statement_metadata(content),
                    {"period": "2026-07", "kind": expected_kind},
                )

    def test_metadata_rejects_missing_invalid_and_conflicting_headings(self):
        cases = [
            ("<title>2026년 11월 급여명세서</title><p>지급일자 : 2026.11.25</p>", "본문 제목"),
            ("<p>급여 명세서</p><p>지급일자 : 2026.11.25</p>", "본문 제목"),
            ("<p>2026년 13월 급여 명세서</p>", "1~12월"),
            ("<p>2026년 00월 상여 명세서</p>", "1~12월"),
            ("<p>2026년 07월 상여 명세서</p><p>2026년 11월 급여 명세서</p>", "서로 다른"),
            ("<p>2026년 07월 급여 명세서</p><p>2026년 07월 상여 명세서</p>", "서로 다른"),
        ]
        for source, error in cases:
            with self.subTest(source=source):
                with self.assertRaisesRegex(ValueError, error):
                    app.parse_statement_metadata(source)

    def test_metadata_accepts_repeated_matching_headings_and_split_text(self):
        source = "<h1>2026 년 <span>7 월 상 여</span><br>명 세 서</h1><p>2026년 07월 상여 명세서</p>"
        self.assertEqual(app.parse_statement_metadata(source), {"period": "2026-07", "kind": "bonus"})

    def test_import_persists_items_and_rejects_duplicate_file(self):
        source = "<table><tr><td>기본급</td><td>1000</td></tr></table>"
        items = [{"label": "기본급", "amount": 1000}, {"label": "정산", "amount": -50}]
        import_id = app.save_import(self.db_path, "2026-01", "salary", "pay.htm", source, items)

        data = app.read_data(self.db_path)
        self.assertEqual(data["imports"][0]["id"], import_id)
        self.assertEqual(data["imports"][0]["total"], 950)
        with self.assertRaisesRegex(ValueError, "이미 가져온 파일"):
            app.save_import(self.db_path, "2026-02", "bonus", "pay.htm", source, items)

    def test_import_validates_period_and_amounts(self):
        with self.assertRaisesRegex(ValueError, "YYYY-MM"):
            app.save_import(self.db_path, "2026-13", "salary", "pay.htm", "source", [{"label": "급여", "amount": 1}])
        with self.assertRaisesRegex(ValueError, "정수"):
            app.save_import(self.db_path, "2026-01", "salary", "pay.htm", "source", [{"label": "급여", "amount": 1.5}])

    def test_compensation_history_and_csv_export(self):
        app.add_compensation(self.db_path, "2026-01-01", 60000000, "연봉 조정")
        app.save_import(
            self.db_path,
            "2026-01",
            "salary",
            "pay.htm",
            "source",
            [{"label": "기본급", "amount": 5000000}],
        )

        data = app.read_data(self.db_path)
        export = app.export_csv(self.db_path).decode("utf-8-sig")
        self.assertEqual(data["compensation"][0]["annual_salary"], 60000000)
        self.assertIn("기본급", export)
        self.assertIn("연봉 조정", export)

    def test_backup_is_a_valid_database_and_csv_text_is_formula_safe(self):
        app.save_import(
            self.db_path,
            "2026-01",
            "salary",
            "pay.htm",
            "source",
            [{"label": "=1+1", "amount": 500}],
        )

        self.assertTrue(app.backup_database(self.db_path).startswith(b"SQLite format 3\x00"))
        self.assertIn("'=1+1", app.export_csv(self.db_path).decode("utf-8-sig"))

    def test_legacy_workbooks_deduplicate_overlap_and_import_once(self):
        files = [
            self.make_legacy_file(2025, 2026),
            self.make_legacy_file(2026, 2027, first_salary=60000, second_salary=70000),
        ]

        plan = app.parse_legacy_workbooks(files)
        self.assertEqual([record["period"] for record in plan["records"]], ["2025-01", "2026-01", "2027-01"])
        self.assertEqual(plan["duplicate_months"], 1)
        self.assertEqual(plan["duplicate_salaries"], 1)
        self.assertEqual(plan["records"][0]["items"][1], {"label": "소득세", "amount": -5000})

        imported = app.import_legacy_workbooks(self.db_path, files)
        self.assertEqual(len(imported["imported_periods"]), 3)
        self.assertEqual(imported["imported_compensation"], 3)
        repeated = app.import_legacy_workbooks(self.db_path, files)
        self.assertEqual(repeated["imported_periods"], [])
        self.assertEqual(len(repeated["skipped_periods"]), 3)
        self.assertEqual(len(app.read_data(self.db_path)["imports"]), 3)

    def test_legacy_workbook_prefers_latest_filename_and_detects_database_conflicts(self):
        files = [
            self.make_legacy_file(2025, 2026),
            self.make_legacy_file(2026, 2027, first_salary=61000, second_salary=70000),
        ]
        plan = app.parse_legacy_workbooks(files)
        overlap = next(record for record in plan["records"] if record["period"] == "2026-01")
        self.assertEqual(overlap["filename"], "2026-2027.xlsm")
        self.assertEqual(overlap["items"][0]["amount"], 61000)
        self.assertEqual(plan["overlap_conflicts"][0]["period"], "2026-01")

        app.save_import(
            self.db_path,
            "2026-01",
            "salary",
            "manual.htm",
            "manual source",
            [{"label": "월봉", "amount": 60000}, {"label": "소득세", "amount": -6000}],
        )
        app.add_compensation(self.db_path, "2026-01-01", 720000, "existing")
        with self.assertRaisesRegex(ValueError, "2026-01"):
            app.import_legacy_workbooks(self.db_path, files)
        self.assertEqual(len(app.read_data(self.db_path)["imports"]), 1)

    def test_local_http_server_serves_ui_and_preview_api(self):
        previous_port = app.PORT
        previous_db_path = app.PayslipHandler.db_path
        server = ThreadingHTTPServer((app.HOST, 0), app.PayslipHandler)
        app.PORT = server.server_port
        app.PayslipHandler.db_path = self.db_path
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        url = "http://%s:%s" % (app.HOST, server.server_port)
        try:
            with urlopen(url + "/") as response:
                self.assertEqual(response.status, 200)
                page = response.read().decode("utf-8")
                self.assertIn("급여 기록", page)
                self.assertNotIn('id="import-period"', page)
                self.assertNotIn('id="import-kind"', page)
                self.assertIn('id="preview-metadata"', page)

            for heading, expected_kind, expected_period in (
                ("2026년 11월 급여 명세서", "salary", "2026-11"),
                ("2026년 07월 상여 명세서", "bonus", "2026-07"),
            ):
                source = (
                    "<html><head><title>급여명세서</title></head><body>"
                    "<table><tr><td>%s</td></tr><tr><td>Base</td><td>1000</td></tr></table>"
                    "</body></html>" % heading
                )
                payload = {"content_base64": base64.b64encode(source.encode("utf-8")).decode("ascii")}
                request = Request(
                    url + "/api/preview",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Origin": url},
                    method="POST",
                )
                with urlopen(request) as response:
                    result = json.loads(response.read().decode("utf-8"))
                self.assertEqual(result["items"], [{"label": "Base", "amount": 1000}])
                self.assertEqual(result["period"], expected_period)
                self.assertEqual(result["kind"], expected_kind)

                payload.update(filename="salary.htm", items=result["items"])
                if expected_kind == "bonus":
                    payload.update(period="2020-01", kind="salary")
                request = Request(
                    url + "/api/imports",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Origin": url},
                    method="POST",
                )
                with urlopen(request) as response:
                    self.assertEqual(response.status, 201)
                    import_id = json.loads(response.read().decode("utf-8"))["id"]
                saved = next(record for record in app.read_data(self.db_path)["imports"] if record["id"] == import_id)
                self.assertEqual((saved["period"], saved["kind"]), (expected_period, expected_kind))

            for endpoint in ("/api/preview", "/api/imports"):
                payload = {
                    "content_base64": base64.b64encode(b"<p>No statement heading</p>").decode("ascii"),
                    "period": "2026-11",
                    "kind": "salary",
                    "filename": "invalid.htm",
                    "items": [{"label": "Base", "amount": 1000}],
                }
                request = Request(
                    url + endpoint,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Origin": url},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as raised:
                    urlopen(request)
                with raised.exception as response:
                    self.assertEqual(response.code, 400)
                    self.assertIn("본문 제목", json.loads(response.read().decode("utf-8"))["error"])
            self.assertEqual(len(app.read_data(self.db_path)["imports"]), 2)

            legacy = self.make_legacy_file(2024, 2025)
            legacy_payload = {"files": [legacy]}
            preview_request = Request(
                url + "/api/legacy/preview",
                data=json.dumps(legacy_payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "Origin": url},
                method="POST",
            )
            with urlopen(preview_request) as response:
                preview = json.loads(response.read().decode("utf-8"))
            self.assertEqual(len(preview["records"]), 2)
            self.assertEqual(len(preview["compensation"]), 2)

            import_request = Request(
                url + "/api/legacy/import",
                data=json.dumps(legacy_payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "Origin": url},
                method="POST",
            )
            with urlopen(import_request) as response:
                imported = json.loads(response.read().decode("utf-8"))
            self.assertEqual(len(imported["imported_periods"]), 2)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
            app.PORT = previous_port
            app.PayslipHandler.db_path = previous_db_path


if __name__ == "__main__":
    unittest.main()
