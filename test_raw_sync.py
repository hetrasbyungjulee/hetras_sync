import copy
import unittest
from datetime import date
from raw_sync import normalize_order,collect_snapshot,plan_updates,validate_snapshot,read_existing,HEADER,verify_readback,summarize_snapshot,DayOrders,reconcile_overlapping_layouts
from migrate_raw_daily import aggregate,source_date

DAY=date(2026,10,30)

def order(qty=2,idx=1):
    return {'idx':idx,'terminal':{'store':{'name':'안국'}},
        'transaction':{'datetime':'2026-10-30 12:00:00'},
        'ordered_unit':[{'idx':100,'qty':qty,'sales_unit':{'barcode':{'code1':'PHEKRTEST'}}}],
        'returned_unit':[]}

class DailyTests(unittest.TestCase):
    def test_only_four_fields_are_kept(self):
        self.assertEqual(normalize_order(order())[0][2],['2026-10-30','안국','PHEKRTEST',2])

    def test_quantity_reads_use_unformatted_numbers(self):
        class Raw:
            def get_all_values(self,**kwargs):
                self.kwargs=kwargs
                return [HEADER,['2026-10-30','안국','PHEKRTEST',1399]]
        raw=Raw();existing,last=read_existing(raw)
        self.assertEqual(raw.kwargs,{'value_render_option':'UNFORMATTED_VALUE'})
        self.assertEqual(next(iter(existing.values()))[1][3],1399)

    def test_compaction_preserves_date_store_barcode_boundaries(self):
        rows=[['2026-10-29','안국','001',3],['2026-10-29','안국','001',-1],
              ['2026-10-28','안국','001',4],['2026-10-29','성수','001',5],
              ['2026-10-29','안국','002',0]]
        compact=aggregate(rows)
        self.assertEqual(len(compact),4)
        self.assertEqual(sum(r[3] for r in compact),sum(r[3] for r in rows))
        self.assertIn(['2026-10-29','안국','001',2],compact)

    def test_google_date_serial_and_text_date_agree(self):
        self.assertEqual(source_date(46324.96628472222),'2026-10-29')
        self.assertEqual(source_date('2026-10-29 23:11:27'),'2026-10-29')

    def test_return_sign_and_reversal_preserved(self):
        for qty in [-2,2]:
            o=order();original=o['ordered_unit'].pop()
            o['returned_unit']=[{'idx':300,'qty':qty,'ordered_unit':original}]
            self.assertEqual(normalize_order(o)[0][2][3],qty)

    def test_daily_aggregation_counts_distinct_transactions(self):
        orders=[order(4,1),order(-1,2),order(2,3)]
        s=collect_snapshot(lambda *args:(orders,1,100),DAY,DAY)
        self.assertEqual(list(s.values()),[['2026-10-30','안국','PHEKRTEST',5]])

    def test_same_barcode_multiple_lines_are_summed(self):
        o=order();other=copy.deepcopy(o['ordered_unit'][0]);other['idx']=101
        o['ordered_unit'].append(other)
        s=collect_snapshot(lambda *args:([o],1,100),DAY,DAY)
        self.assertEqual(next(iter(s.values()))[3],4)

    def test_repeated_page_rejected(self):
        with self.assertRaises(RuntimeError):collect_snapshot(lambda *args:([order()],999,1),DAY,DAY)

    def test_duplicate_lines_rejected(self):
        with self.assertRaises(RuntimeError):collect_snapshot(lambda *args:([order(),order()],1,100),DAY,DAY)

    @staticmethod
    def pages(groups,size,total=None):
        def api(page,*_):
            return groups[page-1],len(groups),size,total
        return api

    def test_adjacent_overlap_is_counted_once_after_independent_agreement(self):
        a,b,c=order(3,1),order(5,2),order(-2,3)
        first=self.pages([[a,b],[b,c]],2,3)
        second=self.pages([[a,b,c]],3,3)
        result=collect_snapshot(first,DAY,DAY,second)
        self.assertEqual(next(iter(result.values()))[3],6)

    def test_incomplete_layout_without_duplicate_is_not_trusted(self):
        a,b,c=order(3,1),order(5,2),order(-2,3)
        first=self.pages([[a,b]],2,3)
        second=self.pages([[a,b,c]],3,3)
        third=self.pages([[a],[b],[c]],1,3)
        result=collect_snapshot(first,DAY,DAY,second,third)
        self.assertEqual(next(iter(result.values()))[3],6)

    def test_adjacent_overlap_can_move_inside_a_page_in_other_layout(self):
        a,b,c=order(3,1),order(5,2),order(-2,3)
        first=self.pages([[a,b],[b,c]],2,3)
        second=self.pages([[a,b,b,c]],4,3)
        result=collect_snapshot(first,DAY,DAY,second)
        self.assertEqual(next(iter(result.values()))[3],6)

    def test_unequal_layouts_without_tiebreak_are_rejected(self):
        a,b,c=order(3,1),order(5,2),order(-2,3)
        with self.assertRaisesRegex(RuntimeError,'page sizes disagree'):
            collect_snapshot(self.pages([[a,b],[b,c]],2),DAY,DAY,self.pages([[a,c]],3))

    def test_same_order_id_with_different_quantity_is_not_dropped(self):
        a,b,c=order(3,1),order(5,2),order(-2,3)
        changed=order(6,2)
        with self.assertRaisesRegex(RuntimeError,'Conflicting order'):
            collect_snapshot(self.pages([[a,b],[changed,c]],2),DAY,DAY,self.pages([[a,b,c]],3))

    def test_order_line_repeated_within_same_order_is_rejected(self):
        a=order(3,1)
        a['ordered_unit'].append(copy.deepcopy(a['ordered_unit'][0]))
        with self.assertRaisesRegex(RuntimeError,'within one order'):
            collect_snapshot(self.pages([[a]],5),DAY,DAY)

    def test_reconciled_total_is_checked(self):
        a,b,c=order(3,1),order(5,2),order(-2,3)
        with self.assertRaisesRegex(RuntimeError,'order total'):
            collect_snapshot(self.pages([[a,b],[b,c]],2,4),DAY,DAY,self.pages([[a,b,c]],3,4))

    @staticmethod
    def observed(records,overlaps,total):
        result=DayOrders()
        result.records=dict(records)
        result.overlaps=overlaps
        result.totals={total} if total is not None else set()
        return result

    def test_complementary_overlaps_recover_orders_witnessed_twice(self):
        a,b,c,d,e=[order(qty,i) for i,qty in enumerate([2,4,8,16,32],1)]
        primary=self.pages([[a,b],[b,d],[e]],2,5)  # C omitted
        second=self.pages([[a,c],[c,d],[e]],2,5)  # B omitted
        third=self.pages([[a,b],[b,c],[e]],2,5)  # D omitted
        result=collect_snapshot(primary,DAY,DAY,second,third)
        self.assertEqual(next(iter(result.values()))[3],62)

    def test_complementary_overlaps_refuse_single_witness(self):
        m=self.observed({'a':1,'b':2},1,3)
        n=self.observed({'a':1,'c':3},1,3)
        self.assertIsNone(reconcile_overlapping_layouts((m,m,n)))

    def test_complementary_overlaps_refuse_conflicting_values(self):
        m=self.observed({'a':1,'b':2},1,3)
        n=self.observed({'a':1,'c':3},1,3)
        o=self.observed({'b':9,'c':3},1,3)
        self.assertIsNone(reconcile_overlapping_layouts((m,n,o)))

    def test_complementary_overlaps_require_authoritative_total(self):
        m=self.observed({'a':1,'b':2},1,None)
        n=self.observed({'a':1,'c':3},1,None)
        o=self.observed({'b':2,'c':3},1,None)
        self.assertIsNone(reconcile_overlapping_layouts((m,n,o)))

    def test_missing_date_does_not_allow_publishing(self):
        with self.assertRaisesRegex(RuntimeError,'No in-scope store data'):
            summarize_snapshot({},DAY,DAY)

    def test_readback_checks_zeroed_rows(self):
        key=('2026-10-30','안국','PHEKRTEST')
        updates=[(2,[*key,0])]
        with self.assertRaisesRegex(RuntimeError,'verification failed'):
            verify_readback({},updates,{key:(2,[*key,9])},2,2)
        verify_readback({},updates,{key:(2,[*key,0])},2,2)

    def test_network_failure_does_not_produce_partial_snapshot(self):
        def api(page,*args):
            if page==2:raise RuntimeError('network')
            return [order()],2,1
        with self.assertRaises(RuntimeError):collect_snapshot(api,DAY,DAY)

    def test_same_daily_key_updates_without_append(self):
        key=('2026-10-30','안국','PHEKRTEST')
        updates,last=plan_updates({key:[*key,8]},{key:(2,[*key,5])},2,DAY,DAY)
        self.assertEqual(updates,[(2,[*key,8])]);self.assertEqual(last,2)
        self.assertEqual(plan_updates({key:[*key,8]},{key:(2,[*key,8])},2,DAY,DAY),([],2))

    def test_missing_product_zeroed_but_history_preserved(self):
        key=('2026-10-30','안국','PHEKRTEST');old=('2026-10-01','안국','PHEKRTEST')
        updates,last=plan_updates({},{key:(3,[*key,2]),old:(2,[*old,9])},3,DAY,DAY)
        self.assertEqual(updates,[(3,[*key,0])]);self.assertEqual(last,3)

    def test_empty_populated_day_aborts_changes(self):
        key=('2026-10-30','안국','PHEKRTEST')
        with self.assertRaises(RuntimeError):validate_snapshot({},{key:(2,[*key,5])},DAY,DAY)

    def test_lost_response_repeat_keeps_new_daily_row_unique(self):
        key=('2026-10-30','안국','PHEKRTEST');s={key:[*key,2]}
        self.assertEqual(plan_updates(s,{},1,DAY,DAY),([(2,[*key,2])],2))
        self.assertEqual(plan_updates(s,{key:(2,[*key,2])},2,DAY,DAY),([],2))

    def test_zero_net_rows_are_retained(self):
        s=collect_snapshot(lambda *args:([order(2,1),order(-2,2)],1,100),DAY,DAY)
        self.assertEqual(next(iter(s.values()))[3],0)

if __name__=='__main__':unittest.main()
