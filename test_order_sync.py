import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock, patch
import sync as s

class FakeAPIError(Exception):
    def __init__(self, status):
        self.response = SimpleNamespace(status_code=status, headers={})

def sale(day="2026-12-31", typ="판매"):
    return {"date":day,"store":"성수","barcode":"PHEKR010001",
            "name":"test","option":"test","qty":2,"receipt":"A",
            "order_number":"1","item_idx":"1","sale_type":typ,"datetime":day}

class OrderSyncTests(unittest.TestCase):
    def setUp(self):
        s._last_sheet_request = None
        s._checkpoint_ws = None
        s._checkpoint_rows = None
        s._sheet_cache = None
    def test_429_retry_then_success(self):
        request=Mock(side_effect=[FakeAPIError(429),FakeAPIError(429),"ok"])
        with patch.object(s.gspread.exceptions,"APIError",FakeAPIError), patch.object(s.time,"sleep") as sleep:
            self.assertEqual(s.quota_safe_request(request,"get"),"ok")
        self.assertEqual(request.call_count,3)
        self.assertTrue(sleep.called)
    def test_ambiguous_and_non_quota_not_retried(self):
        for error in (FakeAPIError(503), TimeoutError("ambiguous append")):
            req=Mock(side_effect=error)
            with patch.object(s.gspread.exceptions,"APIError",FakeAPIError), patch.object(s.time,"sleep"):
                with self.assertRaises(type(error)): s.quota_safe_request(req)
            self.assertEqual(req.call_count,1)
    def test_checkpoint_cached_and_server_row_used(self):
        ws=Mock()
        ws.row_values.return_value=s.CHECKPOINT_HEADER
        ws.get_all_values.return_value=[s.CHECKPOINT_HEADER,["sales_v3:hetras","2026-12-30","2026-12-30","8","진행중",""]]
        ws.append_row.return_value={"updates":{"updatedRange":"'동기화체크포인트'!A57:F57"}}
        d=date(2026,12,31)
        with patch.object(s,"open_sheet"),patch.object(s,"ensure_worksheet",return_value=ws):
            self.assertEqual(s.checkpoint_get("sales_v3:hetras",d,d),1)
            s.checkpoint_save("sales_v3:hetras",d,d,1,"진행중")
            for p in range(2,100):
                s.checkpoint_save("sales_v3:hetras",d,d,p,"진행중")
            s.checkpoint_save("sales_v3:hetras",d,d,1,"완료")
        ws.get_all_values.assert_called_once()
        ws.append_row.assert_called_once()
        self.assertEqual(ws.update.call_args.args[1],"A57:F57")
    def test_append_failed_does_not_mark_seen(self):
        ws=Mock();ws.append_rows.side_effect=TimeoutError("ambiguous")
        seen=set()
        with self.assertRaises(TimeoutError):s.append_sales_page(ws,[sale(),sale()],seen)
        self.assertEqual(seen,set())
        ws.append_rows.side_effect=None
        self.assertEqual(s.append_sales_page(ws,[sale(),sale()],seen),1)
        self.assertEqual(s.append_sales_page(ws,[sale()],seen),0)
        self.assertEqual(s.append_sales_page(ws,[sale(typ="반품")],seen),1)
    def test_dedup_after_restart(self):
        item=sale()
        ws=Mock()
        existing={s.sale_key(item)}
        self.assertEqual(s.append_sales_page(ws,[item],existing),0)
        ws.append_rows.assert_not_called()
    def test_last_completed_korean_day_windows(self):
        dates=[]
        def page(session,n,a,b):
            dates.append((n,a,b))
            return [{"date":a.isoformat()}],1
        with patch.object(s,"get_today",return_value=date(2026,12,31)),patch.object(s,"SALES_RANGE_DAYS",2),patch.object(s,"checkpoint_get",return_value=1),patch.object(s,"checkpoint_save"),patch.object(s,"get_sales_page",side_effect=page),patch.object(s,"order_to_sales",side_effect=lambda x:[sale(x["date"])]):
            self.assertTrue(s.sync_sales(Mock(),Mock(),{s.sale_key(sale("2026-12-29"))}))
        self.assertEqual(dates,[(1,date(2026,12,30),date(2026,12,30)),(1,date(2026,12,31),date(2026,12,31))])
    def test_empty_previously_populated_day_fails(self):
        d=date(2026,12,31)
        with patch.object(s,"get_today",return_value=d),patch.object(s,"SALES_RANGE_DAYS",1),patch.object(s,"checkpoint_get",return_value=1),patch.object(s,"checkpoint_save") as checkpoint,patch.object(s,"get_sales_page",return_value=([],1)):
            with self.assertRaises(RuntimeError):s.sync_sales(Mock(),Mock(),{s.sale_key(sale())})
        self.assertNotEqual(checkpoint.call_args.args[-1],"완료")
    def test_atomic_velocity_write_and_readback(self):
        row=["2026-12-31","성수","PHEKR010001","test","test","2","A","1","1","판매","2026-12-31"]
        raw=Mock();raw.get_all_values.return_value=[s.SALES_HEADER,row]
        ws=Mock();ws.row_values.return_value=s.VELOCITY_HEADER
        expected=[s.VELOCITY_HEADER,["2026-12-31","2026-12-25 ~ 2026-12-31","성수","PHEKR010001","test","test",2,0.29,7]]
        ws.get.side_effect=[[s.VELOCITY_HEADER,["old"],["old"]],list(expected)]
        book=Mock();book.worksheet.return_value=raw
        with patch.object(s,"open_sheet",return_value=book),patch.object(s,"ensure_worksheet",return_value=ws),patch.object(s,"get_today",return_value=date(2026,12,31)):
            s.calculate_7day_velocity()
        ws.clear.assert_not_called()
        self.assertEqual(ws.update.call_args.args[0],expected+[[""]*9])
    def test_wrong_velocity_readback_fails(self):
        row=["2026-12-31","성수","PHEKR010001","test","test","2","A","1","1","판매","2026-12-31"]
        raw=Mock();raw.get_all_values.return_value=[s.SALES_HEADER,row]
        ws=Mock();ws.row_values.return_value=s.VELOCITY_HEADER;ws.get.side_effect=[[s.VELOCITY_HEADER],[[ "wrong" ]]]
        book=Mock();book.worksheet.return_value=raw
        with patch.object(s,"open_sheet",return_value=book),patch.object(s,"ensure_worksheet",return_value=ws),patch.object(s,"get_today",return_value=date(2026,12,31)):
            with self.assertRaises(RuntimeError):s.calculate_7day_velocity()
if __name__=="__main__":unittest.main()
