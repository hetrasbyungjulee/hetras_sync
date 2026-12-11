"""Daily SKU quantities only: date, store, barcode, signed net quantity."""
import argparse
import json
import os
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

KST=ZoneInfo('Asia/Seoul')
TARGET_ID=os.environ.get('RAW_SPREADSHEET_ID','1hGSFTLZxa9ObtDPdMtiCbxcU0GnTlsO9Xq3tMAQOuTQ')
HEADER=['판매일','매장','바코드','순판매수량']
STORES={'안국','명동','성수','제주','한남','홍대','해운대'}
INITIAL_END=date(2026,10,29)
LOOKBACK_DAYS=int(os.environ.get('RAW_LOOKBACK_DAYS','7'))
STATE_MARKER='COMPACT_RAW_STATE_V1:'


def local_datetime(value):
    dt=datetime.fromisoformat(str(value).replace('Z','+00:00'))
    return dt.replace(tzinfo=KST) if dt.tzinfo is None else dt.astimezone(KST)


def number(value):
    n=float(value)
    if not -1e15<n<1e15:
        raise ValueError('Invalid quantity')
    return int(n) if n.is_integer() else n


def normalize_order(order):
    terminal=order.get('terminal') or {}
    store=str((terminal.get('store') or order.get('store') or {}).get('name','')).strip().removesuffix('점')
    if store not in STORES:
        return []
    transaction=order.get('transaction') or terminal.get('transaction') or {}
    when=local_datetime(transaction.get('datetime')).date()
    if order.get('idx') is None:
        raise ValueError('Order ID missing')
    units=[('sale',u,u) for u in order.get('ordered_unit') or []]
    units += [('return',u,u.get('ordered_unit') or {}) for u in order.get('returned_unit') or []]
    result=[]
    for kind,line,product_line in units:
        barcodes=(product_line.get('sales_unit') or {}).get('barcode') or {}
        barcode=barcodes.get('code1') or barcodes.get('code2')
        if not barcode or line.get('idx') is None:
            raise ValueError('Line ID or barcode missing')
        qty=number(line['qty'])  # Both sales and nested returns already carry CSV-compatible signs.
        identity=(str(order['idx']),kind,str(line['idx']))
        result.append((identity,when,[when.isoformat(),store,str(barcode),qty]))
    return result


class DayOrders:
    def __init__(self):
        self.records={}
        self.totals=set()
        self.overlaps=0

    def agrees(self,other):
        return self.records==other.records

    def contains(self,other):
        return all(self.records.get(k)==v for k,v in other.records.items())

    def count_matches(self,totals):
        return not totals or totals=={len(self.records)}


def collect_day(api,day):
    result=DayOrders()
    page_ids=set()
    locations={}
    for page in range(1,10001):
        response=api(page,day,day)
        orders,last_page,page_size=response[:3]
        total=response[3] if len(response)>3 else None
        if total is not None:
            result.totals.add(total)
        fingerprint=tuple(str(o.get('idx')) for o in orders)
        if orders and fingerprint in page_ids:
            raise RuntimeError(f'Repeated API page on {day}; refusing incomplete snapshot')
        page_ids.add(fingerprint)
        for position,order in enumerate(orders):
            if order.get('idx') is None:
                raise RuntimeError(f'Order ID missing on {day}')
            key=str(order['idx'])
            lines={}
            for identity,when,row in normalize_order(order):
                if when!=day:
                    raise RuntimeError(f'API returned an unexpected transaction date for {day}')
                if identity in lines:
                    raise RuntimeError(f'Duplicate line ID within one order on {day}')
                lines[identity]=tuple(row)
            terminal=order.get('terminal') or {}
            transaction=order.get('transaction') or terminal.get('transaction') or {}
            receipt=order.get('receipt') or terminal.get('receipt') or {}
            value=(str(transaction.get('datetime')),str(receipt.get('number')),
                   str(order.get('type')),str(order.get('status')),tuple(sorted(lines.items())))
            if key in result.records:
                previous_page,previous_position,previous_n=locations[key]
                if result.records[key]!=value:
                    raise RuntimeError(f'Conflicting order contents for one ID on {day}')
                adjacent=(previous_page==page and previous_position+1==position)
                boundary=(previous_page==page-1 and previous_position==previous_n-1 and position==0)
                if not(adjacent or boundary):
                    raise RuntimeError(f'Non-adjacent repeated order on {day}')
                result.overlaps+=1
            else:
                result.records[key]=value
            locations[key]=(page,position,len(orders))
        if not orders or len(orders)<page_size or page>=last_page:
            return result
    raise RuntimeError(f'API pagination limit reached on {day}')


def reconcile_overlapping_layouts(layouts):
    # A returned overlap can mask a different missing order at each page size.
    # Accept complementary pages only when the API total is stable, every returned
    # row is explained by its per-layout overlaps, and every order is reproduced
    # by at least two independent layouts with identical contents.
    totals=set().union(*(layout.totals for layout in layouts))
    if len(layouts)<3 or len(totals)!=1:
        return None
    total=next(iter(totals))
    if any(layout.totals!={total} or len(layout.records)+layout.overlaps!=total for layout in layouts):
        return None
    recovered=DayOrders()
    witnessed=Counter()
    for layout in layouts:
        for key,value in layout.records.items():
            if key in recovered.records and recovered.records[key]!=value:
                return None
            recovered.records[key]=value
            witnessed[key]+=1
    if len(recovered.records)!=total or any(n<2 for n in witnessed.values()):
        return None
    recovered.totals=totals
    return recovered


def choose_day(day,primary,confirm_api=None,tiebreak_api=None):
    if not primary.overlaps and primary.count_matches(primary.totals):
        return primary
    if confirm_api is None:
        raise RuntimeError(f'Overlapping pages or order count mismatch on {day}')
    second=collect_day(confirm_api,day)
    totals=primary.totals|second.totals
    if primary.agrees(second) and primary.count_matches(totals):
        print(f'RAW_PAGE_OVERLAP_RECONCILED date={day} orders={len(primary.records)} overlap={primary.overlaps}',flush=True)
        return primary
    if tiebreak_api is not None:
        third=collect_day(tiebreak_api,day)
        totals|=third.totals
        # Prefer two independent, identical and complete sets, never a union
        # that cannot be reproduced or a smaller set that drops existing records.
        for left,right,other in ((primary,second,third),(primary,third,second),(second,third,primary)):
            if left.agrees(right) and left.contains(other) and left.count_matches(totals):
                print(f'RAW_PAGINATION_RECONCILED date={day} orders={len(left.records)}',flush=True)
                return left
        recovered=reconcile_overlapping_layouts((primary,second,third))
        if recovered is not None:
            print(f'RAW_PAGINATION_RECONCILED date={day} orders={len(recovered.records)} '
                  f'recovered={len(recovered.records)-len(primary.records)} layouts=3',flush=True)
            return recovered
    raise RuntimeError(f'Sellmate page sizes disagree or do not match the order total on {day}')


def collect_snapshot(api,start,end,confirm_api=None,tiebreak_api=None):
    daily=defaultdict(int)
    identities=set()
    current=start
    while current<=end:
        result=choose_day(current,collect_day(api,current),confirm_api,tiebreak_api)
        for order in result.records.values():
            for identity,row in order[-1]:
                if identity in identities:
                    raise RuntimeError(f'Order-line identity repeated across transaction dates on {current}')
                identities.add(identity)
                daily[tuple(row[:3])]+=row[3]
        current+=timedelta(days=1)
    return {key:[*key,qty] for key,qty in daily.items()}


def declared_order_total(payload):
    # Only recognized pagination total fields; absence is permitted.
    if not isinstance(payload,dict):
        return None
    containers=[payload]+[payload.get(key) for key in
        ('meta','pagination','paginate','pageInfo','page_info','paging')]
    for container in containers:
        if isinstance(container,dict):
            value=container.get('total')
            if type(value) is int and value>=0:
                return value
            if isinstance(value,str) and value.isdigit():
                return int(value)
    return None


def read_existing(raw):
    values=raw.get_all_values(value_render_option='UNFORMATTED_VALUE')
    if not values or values[0]!=HEADER:
        raise RuntimeError('RAW must first be migrated to the four-column daily layout')
    existing={}
    for at,row in enumerate(values[1:],2):
        if len(row)!=4:
            raise RuntimeError('Incomplete daily RAW row')
        date.fromisoformat(row[0])
        key=tuple(row[:3])
        if key in existing:
            raise RuntimeError('Duplicate day/store/barcode rows in RAW')
        existing[key]=(at,[*row[:3],number(row[3])])
    return existing,len(values)


def validate_snapshot(snapshot,existing,start,end):
    active_days={row[0] for _,row in existing.values()
                 if start.isoformat()<=row[0]<=end.isoformat() and row[3]!=0}
    actual_days={key[0] for key in snapshot}
    if active_days-actual_days:
        raise RuntimeError('API returned no sales for a previously populated day; keeping existing quantities')


def plan_updates(snapshot,existing,last_row,start,end):
    updates=[]
    for key,row in sorted(snapshot.items()):
        if key in existing:
            at,old=existing[key]
            if row!=old:
                updates.append((at,row))
        else:
            last_row+=1
            updates.append((last_row,row))
    for key,(at,row) in existing.items():
        if start.isoformat()<=row[0]<=end.isoformat() and key not in snapshot and row[3]!=0:
            updates.append((at,[*row[:3],0]))
    return sorted(updates),last_row


def cell(value):
    return {'userEnteredValue':{'numberValue':value} if isinstance(value,(int,float))
            else {'stringValue':str(value)}}


def checkpoint_date(sh):
    meta=sh.fetch_sheet_metadata(params={'includeGridData':True,'ranges':"'raw'!A1",
        'fields':'sheets(data(rowData(values(note))))'})
    for sheet in meta.get('sheets',[]):
        for block in sheet.get('data',[]):
            for row in block.get('rowData',[]):
                note=(row.get('values') or [{}])[0].get('note','')
                if STATE_MARKER in note:
                    data=json.loads(note.split(STATE_MARKER,1)[1])
                    return date.fromisoformat(data['complete_through'])
    return None


def get_complete_through(sh,raw,existing,end):
    recorded=checkpoint_date(sh)
    if recorded is not None:
        return recorded
    # An absent status does not make partially written latest rows authoritative.
    latest=max((date.fromisoformat(k[0]) for k in existing),default=INITIAL_END)
    return min(latest-timedelta(days=1),end)


def summarize_snapshot(snapshot,start,end):
    by_day=defaultdict(set)
    for day,store,_ in snapshot:
        by_day[day].add(store)
    current=start
    while current<=end:
        key=current.isoformat()
        stores=by_day.get(key,set())
        if not stores:
            raise RuntimeError(f'No in-scope store data for {key}; not advancing checkpoint')
        missing=','.join(sorted(STORES-stores)) or '-'
        print(f'RAW_COVERAGE date={key} stores={len(stores)}/{len(STORES)} missing={missing}',flush=True)
        current+=timedelta(days=1)


def verify_readback(snapshot,updates,after,new_last,actual_last):
    # Planned zeroes also need readback; the returned snapshot has no row for them.
    expected=dict(snapshot)
    expected.update((tuple(v[:3]),v) for _,v in updates)
    if actual_last!=new_last or any(k not in after or after[k][1]!=v for k,v in expected.items()):
        raise RuntimeError('Daily RAW verification failed; next run will reconcile fixed daily keys')



def publish_status(sh,raw,end,ready=False):
    now=datetime.now(KST).strftime('%Y-%m-%d %H:%M:%S')
    note=(('일별 집계 변환 및 자동 수집 준비 완료' if ready else '일별 집계 자동 수집 성공')+' · '+now+' KST\n'
          '판매일·매장·바코드별 순판매수량만 누적 보관합니다. 거래별 상세 원본은 별도 백업에 있습니다.\n'
          '매일 06시경 전일까지 수집하고 최근 7일을 재조회해 취소·반품을 반영합니다.\n'
          '자동화가 관리하는 RAW에 수동 행을 추가하지 마세요.\n'+STATE_MARKER+
          json.dumps({'complete_through':end.isoformat()},separators=(',',':')))
    sh.batch_update({'requests':[{'updateCells':{'start':{'sheetId':raw.id,'rowIndex':0,'columnIndex':0},
        'rows':[{'values':[{'note':note}]}],'fields':'note'}}]})


def write_updates(sh,raw,updates,last_row):
    if last_row>raw.row_count:
        rows=max(last_row+1000,raw.row_count+10000)
        meta=sh.fetch_sheet_metadata()
        used=sum(s['properties']['gridProperties']['rowCount']*s['properties']['gridProperties']['columnCount']
                 for s in meta['sheets'] if s['properties'].get('sheetType')=='GRID')
        if used+(rows-raw.row_count)*4>10000000:
            raise RuntimeError('Spreadsheet capacity reached; archive before further collection')
        raw.resize(rows=rows,cols=4)
    for offset in range(0,len(updates),3000):
        requests=[]
        for at,row in updates[offset:offset+3000]:
            data={'values':[cell(v) for v in row]}
            if requests and requests[-1]['updateCells']['start']['rowIndex']+len(requests[-1]['updateCells']['rows'])==at-1:
                requests[-1]['updateCells']['rows'].append(data)
            else:
                requests.append({'updateCells':{'start':{'sheetId':raw.id,'rowIndex':at-1,'columnIndex':0},
                    'rows':[data],'fields':'userEnteredValue'}})
        sh.batch_update({'requests':requests})


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--dry-run',action='store_true')
    args=parser.parse_args()
    import sync
    sh=sync.get_google_client().open_by_key(TARGET_ID)
    raw=sh.worksheet('raw')
    existing,last=read_existing(raw)
    end=datetime.now(KST).date()-timedelta(days=1)
    if end<=INITIAL_END:
        if not args.dry_run:publish_status(sh,raw,end,ready=True)
        print('DAILY_RAW_READY: compact imported history is ready for the next complete day.')
        return
    complete=get_complete_through(sh,raw,existing,end)
    start=max(date(2026,10,1),min(complete+timedelta(days=1),end)-timedelta(days=LOOKBACK_DAYS-1))
    session=sync.issue_external_token()
    def source_at(page_size):
        def api(page,start,end):
            previous=sync.PER_PAGE
            try:
                sync.PER_PAGE=page_size
                orders,last_page=sync.get_sales_page(session,page,start,end)
                total=None
                if page==1:
                    total=declared_order_total(sync.load_raw_json(sync._raw_order_path(start,end,page)))
                return orders,last_page,page_size,total
            finally:
                sync.PER_PAGE=previous
        return api
    primary_size=sync.PER_PAGE
    alternatives=[n for n in (73,89,67) if n!=primary_size]
    snapshot=collect_snapshot(source_at(primary_size),start,end,
                              source_at(alternatives[0]),source_at(alternatives[1]))
    validate_snapshot(snapshot,existing,start,end)
    summarize_snapshot(snapshot,start,end)
    updates,new_last=plan_updates(snapshot,existing,last,start,end)
    print(f'RAW_PLAN from={start} through={end} keys={len(snapshot)} updates={len(updates)}',flush=True)
    if args.dry_run:
        print('DAILY_RAW_DRY_RUN_OK: complete snapshot and update plan validated.')
        return
    write_updates(sh,raw,updates,new_last)
    after,actual_last=read_existing(raw)
    verify_readback(snapshot,updates,after,new_last,actual_last)
    summary_day=sh.worksheet('Summary').acell('C1').value
    if summary_day!=end.isoformat():
        raise RuntimeError(f'Summary date is not {end}; not advancing checkpoint')
    publish_status(sh,raw,end)
    if checkpoint_date(sh)!=end:
        raise RuntimeError('RAW checkpoint readback did not match the verified day')
    print(f'DAILY_RAW_SYNC_OK: daily SKU quantities updated and verified through {end}.')


if __name__=='__main__':main()
