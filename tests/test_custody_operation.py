from datetime import datetime, timezone, timedelta
from email.utils import format_datetime
import threading
import unittest
from unittest.mock import Mock, patch
import requests

from mini_core.custody_operation import CustodyOperation, operation_settings, sell_settings


class Api:
    def __init__(self):
        self.clock = datetime(2026,12,9,9,27,tzinfo=timezone.utc)
        self.records = [dict(id=90, memberId=7, signals='panda', status='IN_CUSTODY', orderSerialId='OLD-APPROVED'),
                        dict(id=91, memberId=8, signals='panda', status='REJECTED', orderSerialId='OLD-REJECTED'),
                        dict(id=92, memberId=9, signals='panda', status='APPLYING', orderSerialId='OLD-PENDING'),
                        dict(id=101, memberId=42, signals='panda', status='IN_CUSTODY', orderSerialId='NEW-101')]
        self.operations = []
        self.posts = []
        self.details = []
        self.rounds = [dict(tradingPair='BTCUSDT', periodType='_5m', state='CLOSED', startTime='2026-12-09T09:20:00Z', endTime='2026-12-09T09:25:00Z', roundCode='ROUND-0920')]
        self.create_timeout = self.buy_timeout = self.stop_after_create = False
        self.details_delay = 0
        self.include_unapproved = False
        self.sell_timeout = False

    def response(self, data):
        response = Mock(status_code=200, headers={'Date':format_datetime(self.clock,usegmt=True)})
        response.json.return_value = dict(code=200,data=data)
        return response

    def get(self, path, params=None, **kwargs):
        if path == '/admin/custody/robot/page-query': rows=[dict(id=9,type='FUTURES')]
        elif path == '/admin/custody/robot/signals/page-query': rows=[dict(id=13,signals='panda')]
        elif path == '/admin/futures/rounds/page-query': rows=self.rounds
        elif path == '/admin/custody/entrust/page-query':
            rows=sorted(self.records,key=lambda row:row['id'],reverse=True)
            if self.operations and self.operations[0]['status'] in ('HOLDING','SETTLED') and self.details_delay:
                self.details_delay -= 1
                rows=[{**row,'custodyOperationId':None} for row in rows]
        elif path == '/admin/custody/operation/page-query': rows=sorted(self.operations,key=lambda row:row['id'],reverse=True)
        elif path.startswith('/admin/custody/operation/entrust-detail/'):
            if self.details_delay:
                self.details_delay -= 1
                return self.response([])
            return self.response(self.details)
        else: raise AssertionError(path)
        page=(params or {}).get('pageNo',1);size=(params or {}).get('pageSize',200)
        return self.response(dict(content=rows[(page-1)*size:page*size],totalElements=len(rows),last=page*size>=len(rows)))

    def post(self, path, json):
        self.posts.append((path,json))
        if path == '/admin/custody/operation':
            self.operations.append(dict(id=1,signals='panda',status='PENDING',positionPercentage=None,followCount=0,**json))
            if self.stop_after_create:self.stop_after_create.set()
            if self.create_timeout:raise requests.Timeout('unknown create outcome')
            return self.response(None)  # Production may not return an ID.
        if path == '/admin/custody/operation/buy':
            self.operations[0].update(status='HOLDING',positionPercentage=json['positionPercentage'])
            for row in self.records:
                if (row['status']=='IN_CUSTODY' and row.get('custodyOperationId') in (None,'',0,'0')) or (self.include_unapproved and row['id']==92):
                    row['custodyOperationId']=1
            self.details=[dict(id=row['id'],memberId=row['memberId']) for row in self.records if row.get('custodyOperationId')==1]
            if self.include_unapproved:
                self.details.append(dict(id=92, memberId=9))
            self.operations[0]['followCount']=len(self.details)
            if self.buy_timeout:raise requests.Timeout('unknown buy outcome')
            return self.response(None)
        if path == '/admin/custody/operation/sell':
            self.operations[0].update(status='SETTLED',orderTrend=json['orderTrend'],profitRate=json['profitRate'])
            if self.sell_timeout:raise requests.Timeout('unknown sell outcome')
            return self.response(None)
        raise AssertionError(path)


class OperationTests(unittest.TestCase):
    def setUp(self):
        self.api=Api();self.snapshots=[]
        self.service=CustodyOperation(self.api,self.snapshots.append)
        self.expected=[dict(self.api.records[-1])]
        self.stop=threading.Event()

    def test_latest_closed_round_and_only_approved_orders_including_existing_are_followed(self):
        self.service.run(self.expected,self.stop)
        self.assertEqual(self.api.posts[0],('/admin/custody/operation',dict(type='FUTURES',signalsId=13,tradingPair='BTCUSDT',periodType='_5m',roundCode='ROUND-0920',activityPoint=10)))
        self.assertEqual(self.api.posts[1],('/admin/custody/operation/buy',{'id':1,'positionPercentage':100.0}))
        self.assertEqual({row['id'] for row in self.api.details},{90,101})
        self.assertEqual(self.snapshots[-1]['follow_status'],'已跟買')
        self.assertEqual(self.snapshots[-1]['operation_follow_count'],2)

    def test_unapproved_new_order_blocks_all_operation_writes(self):
        self.api.records[-1]['status']='APPLYING'
        with self.assertRaisesRegex(ValueError,'尚未全部通過'):
            self.service.run(self.expected,self.stop)
        self.assertEqual(self.api.posts,[])

    def test_existing_approved_orders_in_other_operations_are_excluded_through_sale(self):
        self.api.records.append(dict(id=95, memberId=500, signals='panda', status='IN_CUSTODY',
                                     orderSerialId='ALREADY-HOLDING', custodyOperationId=222))
        self.service.run(self.expected, self.stop)
        self.assertEqual({row['id'] for row in self.api.details}, {90, 101})
        self.assertEqual(self.snapshots[-1]['operation_follow_count'], 2)
        self.assertEqual(self.snapshots[-1]['sell_status'], '已賣出')
        self.assertEqual(self.api.records[-1]['custodyOperationId'], 222)
        self.assertEqual(len(self.api.posts), 3)

    def test_new_batch_order_already_in_another_operation_blocks_writes(self):
        self.api.records[-1]['custodyOperationId'] = 222
        with self.assertRaisesRegex(ValueError, '已參與其他操盤'):
            self.service.run(self.expected, self.stop)
        self.assertEqual(self.api.posts, [])

    def test_closed_round_with_future_end_is_not_selected(self):
        self.api.rounds[0]['endTime']='2026-12-09T09:30:00Z'
        with self.assertRaisesRegex(ValueError,'已結束'):
            self.service.run(self.expected,self.stop)
        self.assertEqual(self.api.posts,[])

    def test_selects_latest_closed_round_even_when_backend_rows_are_unsorted(self):
        latest = dict(self.api.rounds[0])
        self.api.rounds = [dict(latest, state='OPEN', startTime='2026-12-09T09:25:00Z',
                                endTime='2026-12-09T09:30:00Z', roundCode='OPEN'),
                           dict(latest, startTime='2026-12-09T09:10:00Z',
                                endTime='2026-12-09T09:15:00Z', roundCode='OLDER'), latest]
        self.service.run(self.expected, self.stop)
        self.assertEqual(self.api.posts[0][1]['roundCode'], 'ROUND-0920')

    def test_duplicate_latest_round_blocks_writes(self):
        self.api.rounds.append(dict(self.api.rounds[0], roundCode='DUPLICATE'))
        with self.assertRaisesRegex(ValueError, '多筆匹配'):
            self.service.run(self.expected, self.stop)
        self.assertEqual(self.api.posts, [])

    def test_create_timeout_does_not_retry_or_buy(self):
        self.api.create_timeout=True
        with self.assertRaises(requests.Timeout):self.service.run(self.expected,self.stop)
        self.assertEqual(len(self.api.posts),1)
        self.assertEqual(self.snapshots[-1]['follow_status'],'新增操盤提交中')

    def test_explicit_create_rejection_is_not_an_unknown_follow_outcome(self):
        response = Mock(status_code=400)
        response.json.return_value = dict(code=400, message='托管操作状态不允许此操作')
        self.api.post = Mock(return_value=response)
        with self.assertRaisesRegex(ValueError, '托管操作状态'):
            self.service.run(self.expected, self.stop)
        self.api.post.assert_called_once()
        self.assertEqual(self.snapshots[-1]['operation_status'], '建立遭拒')
        self.assertEqual(self.snapshots[-1]['follow_status'], '未跟買')

    def test_buy_timeout_does_not_retry(self):
        self.api.buy_timeout=True
        with self.assertRaises(requests.Timeout):self.service.run(self.expected,self.stop)
        self.assertEqual(len(self.api.posts),2)
        self.assertEqual(self.snapshots[-1]['follow_status'],'跟買提交中')

    def test_stop_after_create_blocks_follow_write(self):
        self.api.stop_after_create=self.stop
        with self.assertRaisesRegex(ValueError,'已停止'):
            self.service.run(self.expected,self.stop)
        self.assertEqual(len(self.api.posts),1)

    def test_stop_before_work_creates_nothing(self):
        self.stop.set()
        with self.assertRaisesRegex(ValueError,'已停止'):self.service.run(self.expected,self.stop)
        self.assertEqual(self.api.posts,[])

    def test_delayed_details_are_polled_without_repeating_buy(self):
        self.api.details_delay = 1
        self.service.run(self.expected, self.stop)
        self.assertEqual(len(self.api.posts), 3)
        self.assertEqual(self.snapshots[-1]['sell_status'], '已賣出')
        self.assertEqual(self.snapshots[-1]['follow_status'], '已跟買')

    def test_transient_detail_timeout_retries_only_reads_and_preserves_holding_state(self):
        original = self.api.get
        attempts = []
        def get(path, **kwargs):
            if path == '/admin/custody/entrust/page-query' and self.api.operations and self.api.operations[0]['status']=='HOLDING':
                attempts.append(kwargs)
                if len(attempts) == 1:
                    raise ConnectionError('明細查詢逾時')
            return original(path, **kwargs)
        self.api.get = get
        self.service.run(self.expected, self.stop)
        self.assertEqual(len(self.api.posts), 3)
        self.assertGreaterEqual(len(attempts), 2)
        self.assertLessEqual(attempts[0]['timeout'], 15)
        self.assertTrue(any(s.get('operation_status') == 'HOLDING' and
                            s.get('follow_status') == '跟買已送出，查核中' for s in self.snapshots))
        self.assertEqual(self.snapshots[-1]['follow_status'], '已跟買')

    def test_unapproved_order_in_backend_details_is_not_confirmed(self):
        self.api.include_unapproved = True
        with self.assertRaisesRegex(ValueError, '已同意'):
            self.service.run(self.expected, self.stop)
        self.assertEqual(len(self.api.posts), 2)
        self.assertEqual(self.snapshots[-1]['follow_status'], '跟買已送出，查核中')

    def test_follow_verification_pages_orders_without_calling_position_detail_endpoint(self):
        self.api.records.extend(dict(id=i, memberId=i+1000, signals='panda',
                                     status='IN_CUSTODY', orderSerialId=f'ORDER-{i}')
                                for i in range(200, 450))
        original = self.api.get
        pages = []
        def get(path, **kwargs):
            self.assertNotIn('/entrust-detail/', path)
            if path == '/admin/custody/entrust/page-query' and self.api.operations:
                pages.append(kwargs['params']['pageNo'])
            return original(path, **kwargs)
        self.api.get = get
        self.service.run(self.expected, self.stop)
        self.assertIn(2, pages)
        self.assertEqual(self.snapshots[-1]['operation_follow_count'], 252)
        self.assertEqual(self.snapshots[-1]['follow_status'], '已跟買')

    def test_already_settled_operation_still_verifies_prior_follow_without_selling(self):
        original = self.api.post
        def post(path, json):
            response = original(path, json)
            if path.endswith('/buy'):
                self.api.operations[0]['status'] = 'SETTLED'
            return response
        self.api.post = post
        with self.assertRaisesRegex(ValueError, '賣出前'):
            self.service.run(self.expected, self.stop)
        self.assertEqual(len(self.api.posts), 2)
        self.assertTrue(any(s.get('operation_status') == 'SETTLED' and s.get('follow_status') == '已跟買'
                            for s in self.snapshots))
        self.assertEqual(self.snapshots[-1]['sell_status'], '未賣出')

    def test_settings_bounds(self):
        self.assertEqual(operation_settings('0','0.01'),(0,0.01))
        for points,pct in [('NaN','100'),('-1','100'),('10','0'),('10','100.01'),('10','1.001')]:
            with self.assertRaises(ValueError):operation_settings(points,pct)

    def test_sell_timeout_is_not_retried_and_keeps_confirmed_follow_result(self):
        self.api.sell_timeout = True
        with self.assertRaises(requests.Timeout):
            self.service.run(self.expected, self.stop, trend='GO_SHORT', profit_rate='25')
        self.assertEqual(len(self.api.posts), 3)
        self.assertEqual(self.api.posts[-1], ('/admin/custody/operation/sell',
                                            {'id': 1, 'orderTrend': 'GO_SHORT', 'profitRate': 25}))
        self.assertEqual(self.snapshots[-1]['sell_status'], '賣出提交中')
        self.assertTrue(any(s.get('follow_status') == '已跟買' for s in self.snapshots))

    def test_stop_after_verified_follow_does_not_sell(self):
        def checkpoint(metadata):
            self.snapshots.append(metadata)
            if metadata.get('follow_status') == '已跟買':
                self.stop.set()
        self.service.checkpoint = checkpoint
        with self.assertRaisesRegex(ValueError, '已跟買但未賣出'):
            self.service.run(self.expected, self.stop)
        self.assertEqual(len(self.api.posts), 2)
        self.assertEqual(self.snapshots[-1]['sell_status'], '未賣出')

    def test_sell_settings_are_checked_before_any_writes(self):
        for trend, rate in [('INVALID', '80'), ('GO_LONG', '0'), ('GO_LONG', '1.5')]:
            with self.assertRaises(ValueError):
                self.service.run(self.expected, self.stop, trend=trend, profit_rate=rate)
        self.assertEqual(self.api.posts, [])

    def test_settled_sale_with_different_profit_rate_is_not_confirmed_or_retried(self):
        original = self.api.post
        def post(path, json):
            response = original(path, json)
            if path.endswith('/sell'):
                self.api.operations[0]['profitRate'] = 99
            return response
        self.api.post = post
        with self.assertRaisesRegex(ValueError, '盈利率與請求不符'):
            self.service.run(self.expected, self.stop)
        self.assertEqual(len(self.api.posts), 3)
        self.assertEqual(self.snapshots[-1]['sell_status'], '賣出已送出，查核中')


class OperationGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app=QApplication.instance() or QApplication([])

    def test_operation_selection_serializes_approval_and_follow_configuration(self):
        import json
        import main
        window=main.Window()
        try:
            window.custody_review.setCurrentIndex(window.custody_review.findData('reject'))
            window.task.setCurrentIndex(window.task.findData('custody'))
            self.assertEqual(window.task.findData('custody_operation'), -1)
            self.assertTrue(window.operation_points.isHidden())
            self.assertFalse(window.custody_review.isHidden())
            window.custody_mode.setCurrentIndex(window.custody_mode.findData('operation'))
            self.assertTrue(window.custody_review.isHidden())
            self.assertFalse(window.operation_points.isHidden())
            self.assertFalse(window.sell_trend.isHidden())
            self.assertFalse(window.sell_profit_rate.isHidden())
            self.assertIn('既有',window.operation_hint.text())
            window.custody_mode.setCurrentIndex(window.custody_mode.findData('custody'))
            self.assertTrue(window.operation_points.isHidden())
            self.assertTrue(window.operation_percentage.isHidden())
            self.assertTrue(window.sell_trend.isHidden())
            self.assertTrue(window.sell_profit_rate.isHidden())
            self.assertTrue(window.operation_hint.isHidden())
            self.assertFalse(window.custody_review.isHidden())
            window.custody_mode.setCurrentIndex(window.custody_mode.findData('operation'))
            window.operation_percentage.setText('0')
            window.start.click()
            self.assertIsNone(window.process)
            self.assertTrue(window.operation_percentage.property('invalid'))
            window.operation_percentage.setText('25.5')
            window.count.setText('2')
            with patch('main.QProcess') as factory:
                window.start.click()
                process=factory.return_value
                process.started.connect.call_args.args[0]()
                payload=json.loads(process.write.call_args.args[0])
                self.assertTrue(payload['operation'])
                self.assertEqual(payload['review'],'approve')
                self.assertEqual(payload['position_percentage'],'25.5')
                self.assertEqual(payload['activity_point'],'10')
                self.assertEqual(payload['sell_order_trend'], 'GO_LONG')
                self.assertEqual(payload['sell_profit_rate'], '80')
        finally:
            window.process=None
            window.close()
