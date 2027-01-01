import unittest
from datetime import date
import report_detailed_raw as s
D=date(2026,12,31)

def order(typ="sale",qty=2,idx=1,line_idx=2,discount=200,rate=10,store="성수"):
    line={"idx":line_idx,"qty":qty,"unit_price":1000,"discount_amount":discount,"discount_rate":rate,
          "sales_unit":{"barcode":{"code1":"PHEKR123","code2":"8801234567890"},
                        "product_class":{"name":"상품"},"origin_option_name":"향"}}
    o={"idx":idx,"type":typ,"terminal":{"name":"성수점_1번","store":{"name":store}},
       "transaction":{"datetime":"2026-12-31 12:00:00"},"receipt":{"number":"00123456789012345"},
       "ordered_unit":[],"returned_unit":[]}
    if typ=="return":
        o["returned_unit"]=[{"idx":line_idx,"qty":qty,"ordered_unit":line}]
    else:o["ordered_unit"]=[line]
    return o

class DetailTests(unittest.TestCase):
    def test_sale_and_identifiers(self):
        row=s.detailed([order()],D)[0]
        self.assertEqual(row,["성수","성수점_1번","00123456789012345",46387,"판매","일반","상품","향","PHEKR123",1000,2,2000,200,10])
    def test_return_positive_correction_preserved(self):
        row=s.detailed([order("return",qty=1)],D)[0]
        self.assertEqual(row[4:6],["반품","반품"])
        self.assertEqual(row[10:14],[1,1000,-200,-10])
    def test_return_negative(self):
        row=s.detailed([order("return",qty=-2,rate=100)],D)[0]
        self.assertEqual(row[10:14],[-2,-2000,-200,-100])
    def test_sale_negative_adjustment(self):
        self.assertEqual(s.detailed([order(qty=-1)],D)[0][10:12],[-1,-1000])
    def test_duplicate_order_preserve_distinct_lines(self):
        a=order();b=order(line_idx=3)
        self.assertEqual(len(s.detailed([a,a,b],D)),2)
    def test_conflicting_duplicate(self):
        with self.assertRaises(ValueError):s.detailed([order(),order(qty=3)],D)
    def test_wrong_day_or_missing(self):
        with self.assertRaises(ValueError):s.detailed([order()],date(2027,1,1))
        with self.assertRaises(ValueError):s.detailed([],D)
    def test_unknown_store_fails_closed(self):
        with self.assertRaises(ValueError):s.detailed([order(store="미등록")],D)
    def test_new_store_and_popup_labels_preserved(self):
        for store in ("서촌","헤리트","팝업","서울역팝업"):
            with self.subTest(store=store):
                self.assertEqual(s.detailed([order(store=store)],D)[0][0],store)
    def test_aggregation_preserves_criteria_and_totals(self):
        data=s.detailed([order(idx=1),order(idx=2),order(idx=3,rate=100),order("return",qty=-1,idx=4,rate=100)],D)
        grouped=s.aggregate_day(data)
        self.assertEqual(len(grouped),3)
        self.assertEqual(sum(r[10] for r in data),sum(r[10] for r in grouped))
        self.assertEqual(sum(r[11] for r in data),sum(r[11] for r in grouped))
        self.assertEqual(sum(r[10] for r in data if r[13] not in (100,-100)),sum(r[10] for r in grouped if r[13] not in (100,-100)))
    def test_subset_recovery_counts_legitimate_duplicates(self):
        a=s.detailed([order()],D)[0];b=s.detailed([order(qty=3)],D)[0]
        self.assertEqual(s.missing_rows([a],[a,a,b]),[a,b])
        self.assertEqual(s.missing_rows([b,a],[a,b]),[])
        with self.assertRaises(ValueError):s.missing_rows([a,b],[a])
    def test_hash_types_normalization(self):
        a=s.detailed([order()],D)[0]
        b=a.copy();b[9]=1000.0
        self.assertEqual(s.digest([a]),s.digest([b]))
        b[2]=123456
        self.assertNotEqual(s.digest([a]),s.digest([b]))
    def test_blank_zero_distinct(self):
        base=s.detailed([order(discount=0,rate=0)],D)[0]
        other=base.copy();other[13]=0
        self.assertEqual(len(s.aggregate_day([base,other])),2)

if __name__=="__main__":unittest.main()
