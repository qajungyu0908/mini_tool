import csv
import io
import unittest

from mini_core.reports import ReportWriter


class ReportTests(unittest.TestCase):
    def test_chinese_report_preserves_values_and_removes_all_per_account_timings(self):
        output = io.StringIO(newline='')
        writer = ReportWriter(output, ['index', 'account', 'message', 'elapsed_seconds',
                                      'registration_seconds', 'binding_seconds', 'deposit_seconds'])
        writer.writeheader()
        writer.writerow(dict(index=1, account='qa@qa.qa', message='成功，已入帳\n核對完成',
                             elapsed_seconds=3, registration_seconds=1, binding_seconds=1, deposit_seconds=1))
        output.seek(0)
        reader = csv.DictReader(output)
        self.assertEqual(reader.fieldnames, ['序號', '帳號', '說明'])
        self.assertEqual(list(reader), [{'序號': '1', '帳號': 'qa@qa.qa', '說明': '成功，已入帳\n核對完成'}])
