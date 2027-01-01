"""Detailed report RAW: exact product lines, verified archives, compact analysis history.

Never log receipts/customer fields or publish unprocessed API payloads. Never
rotate detailed RAW until the archive fingerprint and analysis verification exist.
"""
from __future__ import annotations
import argparse, collections, hashlib, json, math, pathlib, re, time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

REPORT_ID = "1rrcix9IXg865cEQa5p-Q9awOnE1TvlbKM0H7eUSt_MI"
ARCHIVE_2026 = "1VGwMctR406rWAsZpqS1OKXWjdJkcvLchFraoOkUlAuY"
RAW = "매출_raw"
ANALYSIS = "매출_분석raw"
MANIFEST = "RAW월별보관"
LOG = "RAW동기화로그"
HEADER = ["매장","단말기","영수증 번호","거래 일시","거래 구분","수령 구분","상품명","옵션명","바코드 번호","단가","수량","금액","상품 할인","할인율"]
MANIFEST_HEADER = ["기간","시작일","종료일","상세행수","SHA256","보관파일ID","보관 링크","상태","검증시각"]
LOG_HEADER = ["기준일","상세행수","현재RAW시작일","현재RAW종료일","현재RAW행수","현재RAWSHA256","상태","검증시각"]
DEPENDENTS = ["안국점","명동점","성수점","제주점","한남점","홍대점","해운대점","신제품","향수"]
ALLOWED_STORES = {"안국","명동","성수","제주","한남","홍대","해운대","서촌","헤리트","팝업","서울역팝업"}
BASE = date(1899,12,30)
BATCH = 12000
LEGACY_LAST_ROW = 618135
RECOVERY_DATE = date(2026,12,31)
CHECK_DATE = date(2026,12,30)

def now():
    return datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d %H:%M:%S")

def serial(d):
    return (d-BASE).days

def date_of(v):
    if isinstance(v,(int,float)) and not isinstance(v,bool) and float(v).is_integer():
        return BASE+timedelta(days=int(v))
    if isinstance(v,str):
        return date.fromisoformat(v[:10])
    raise ValueError("RAW 날짜 형식 오류")

def normal(v):
    if v is None: return ""
    if isinstance(v,float) and v.is_integer(): return int(v)
    return v

def pad(row,n=14):
    return [normal(v) for v in list(row)[:n]]+[""]*max(0,n-len(row))

def asnum(v):
    if v is None or v=="": return 0
    n=float(v)
    if not math.isfinite(n) or not n.is_integer(): raise ValueError("정수가 아닌 거래 수치")
    return int(n)

def stable(row):
    return json.dumps(pad(row),ensure_ascii=False,separators=(",",":"))

def hash_add(h, rows):
    for row in rows:
        h.update((stable(row)+"\n").encode("utf-8"))

def digest(rows):
    h=hashlib.sha256()
    hash_add(h,rows)
    return h.hexdigest()

def barcode(line):
    codes=line.get("barcode") or {}
    vals=[str(codes.get(k) or "").strip() for k in ("code1","code2","code","code3")]
    return next((x for x in vals if x.upper().startswith("PHEKR")),next((x for x in vals if x),""))

def text_identifier(v):
    return str(normal(v)) if v is not None else ""

def flatten_order(order,expected):
    typ=order.get("type")
    terminal=order.get("terminal") or {}
    store=(order.get("store") or terminal.get("store") or {}).get("name")
    if store not in ALLOWED_STORES:
        # The report is an offline-store export; unexpected store activity must
        # be surfaced rather than guessing which commercial channel to include.
        raise ValueError("미등록 매장 거래 존재")
    t=(order.get("transaction") or {}).get("datetime")
    if not isinstance(t,str): raise ValueError("거래일시 누락")
    dt=datetime.fromisoformat(t.replace("Z","+00:00"))
    if dt.tzinfo is not None: dt=dt.astimezone(ZoneInfo("Asia/Seoul"))
    if dt.date()!=expected: raise ValueError("대상일 외 거래가 포함됨")
    if typ not in ("sale","return"): raise ValueError("미확인 거래구분")
    receipt=(order.get("receipt") or {}).get("number")
    if not receipt or order.get("idx") is None or not terminal.get("name"):
        raise ValueError("영수증/단말기/거래 식별자 누락")
    ret=typ=="return"
    lines=order.get("returned_unit" if ret else "ordered_unit")
    if not isinstance(lines,list) or not lines: raise ValueError("거래 상품상세 누락")
    result=[]
    for line in lines:
        base=line.get("ordered_unit") if ret else line
        if not isinstance(base,dict) or line.get("idx") is None:
            raise ValueError("상품상세 식별자 누락")
        unit=base.get("sales_unit") or {}
        qty=asnum(line.get("qty"))
        price=asnum(base.get("unit_price"))
        discount=asnum(base.get("discount_amount"))
        # The native POS export preserves the signed API qty, including return
        # corrections with positive qty. Return product discount is negative.
        if ret: discount=-abs(discount)
        rate=asnum(base.get("discount_rate"))
        if ret and rate: rate=-abs(rate)
        sku=barcode(unit)
        product=(unit.get("product_class") or {}).get("name")
        if not sku or not product: raise ValueError("상품명/바코드 누락")
        option=unit.get("origin_option_name") or unit.get("option_name") or ""
        row=[store,terminal["name"],str(receipt),serial(expected),
             "반품" if ret else "판매","반품" if ret else "일반",
             product,option,sku,price if price else "",qty,
             price*qty if price*qty else "",discount if discount else "",
             rate if rate or discount else ""]
        result.append(((order["idx"],typ,line["idx"]),row))
    return result

def detailed(orders,expected):
    seen={}
    for o in orders:
        for k,row in flatten_order(o,expected):
            if k in seen and seen[k]!=row: raise ValueError("동일 상품행 식별자 충돌")
            seen[k]=row
    if not seen: raise ValueError("상세매출 없음; 기존 값 유지")
    return list(seen.values())

def aggregate_key(row):
    r=pad(row)
    # All inventoried SUMIFS compare only store/date/product/barcode/discount rate.
    # Keep original data types and preserve blank vs zero and signed 100% rates.
    return (r[0],r[3],r[6],r[8],r[13])

def aggregate_add(acc,rows):
    for row in rows:
        r=pad(row); k=aggregate_key(r)
        a=acc.setdefault(k,[0,0,0])
        for n,i in enumerate((10,11,12)): a[n]+=asnum(r[i])

def aggregate_rows(acc):
    out=[]
    for k,a in sorted(acc.items(),key=lambda e:(date_of(e[0][1]),str(e[0][0]),str(e[0][2]),str(e[0][3]),str(e[0][4]),json.dumps(e[0],ensure_ascii=False))):
        store,d,product,sku,rate=k
        out.append([store,"분석용 집계","",d,"","",product,"",sku,"",a[0],a[1],a[2],rate])
    return out

def aggregate_day(rows):
    acc={}; aggregate_add(acc,rows); return aggregate_rows(acc)

def stats(rows):
    out=collections.defaultdict(lambda:[0,0,0,0])
    for x in rows:
        x=pad(x); a=out[x[0]]; a[0]+=1
        for n,i in enumerate((10,11,12),1): a[n]+=asnum(x[i])
    return dict(out)

def read(ws,first,end,col="A",lastcol="N",render="UNFORMATTED_VALUE"):
    if end<first:return []
    # retry read only; write reconciliation is handled separately
    for attempt in range(5):
        try:
            return list(ws.get(f"{col}{first}:{lastcol}{end}",value_render_option=render))
        except Exception as e:
            if attempt==4:raise
            print("READ_RETRY",type(e).__name__,attempt+1,flush=True)
            time.sleep(2**attempt)
    raise AssertionError

def chunks(ws,first,end):
    for i in range(first,end+1,BATCH):
        j=min(end,i+BATCH-1); v=read(ws,i,j)
        if len(v)!=j-i+1: raise RuntimeError("RAW 행 수 불일치")
        yield i,[pad(row) for row in v]

def index(ws):
    if ws.row_values(1)!=HEADER: raise ValueError("상세 RAW 헤더 불일치")
    d=ws.col_values(4,value_render_option="UNFORMATTED_VALUE")
    if not d or d[0]!=HEADER[3]:raise ValueError("RAW 날짜열 헤더 불일치")
    bounds={}
    prev=None
    for i,v in enumerate(d[1:],2):
        day=date_of(v)
        if prev is not None and day<prev:raise ValueError("RAW 날짜순 정렬 불일치")
        if day in bounds:bounds[day][1]=i
        else:bounds[day]=[i,i]
        prev=day
    return bounds,len(d)

def read_day(ws,day,bounds=None):
    if bounds is None:bounds,_=index(ws)
    if day not in bounds:return []
    a,b=bounds[day]
    return [r for _,v in chunks(ws,a,b) for r in v]

def row_counter(rows):
    return collections.Counter(stable(x) for x in rows)

def missing_rows(old,new):
    prior=row_counter(old); wanted=row_counter(new)
    if prior-wanted:raise ValueError("기존 상세행과 원본 불일치; 덮어쓰기 금지")
    remain=wanted-prior
    out=[]
    for row in new:
        k=stable(row)
        if remain[k]:
            out.append(row);remain[k]-=1
    return out

def format_data(ws,first,end):
    if end<first:return
    req=[]
    for a,b,typ,pattern in [(2,3,"TEXT","@"),(3,4,"DATE","yyyy. m. d"),(8,9,"TEXT","@"),(9,14,"NUMBER","#,##0")]:
        req.append({"repeatCell":{"range":{"sheetId":ws.id,"startRowIndex":first-1,"endRowIndex":end,"startColumnIndex":a,"endColumnIndex":b},"cell":{"userEnteredFormat":{"numberFormat":{"type":typ,"pattern":pattern}}},"fields":"userEnteredFormat.numberFormat"}})
    ws.spreadsheet.batch_update({"requests":req})

def update_rows(ws,start,rows):
    if not rows:return
    end=start+len(rows)-1
    if end>ws.row_count:ws.resize(rows=end,cols=14)
    for i in range(0,len(rows),1500):
        part=rows[i:i+1500]; a=start+i;b=a+len(part)-1
        ws.update(part,f"A{a}:N{b}",value_input_option="RAW")
        got=[pad(row) for row in read(ws,a,b)]
        if got!=[pad(row) for row in part]:raise RuntimeError("상세 RAW 실제 쓰기 검증 실패")
    format_data(ws,start,end)

def append_day(ws,day,rows):
    bounds,last=index(ws)
    old=read_day(ws,day,bounds)
    missing=missing_rows(old,rows)
    if not missing:
        print("DAY_ALREADY_COMPLETE",ws.title,day,len(rows),flush=True)
        return
    if bounds and day<max(bounds):raise ValueError("이전 일자 중간 삽입 필요; 기존 행 보존")
    update_rows(ws,last+1,missing)
    actual=read_day(ws,day)
    if row_counter(actual)!=row_counter(rows):raise RuntimeError("일자별 ROW 검증 불일치")
    print("DAY_VERIFIED",ws.title,day,len(rows),flush=True)

def hash_sheet(ws):
    bounds,last=index(ws)
    h=hashlib.sha256()
    for _,rows in chunks(ws,2,last):hash_add(h,rows)
    return (min(bounds).isoformat() if bounds else "",max(bounds).isoformat() if bounds else "",last-1,h.hexdigest())

def ensure_aux(wb,title,header):
    try: ws=wb.worksheet(title)
    except Exception as e:
        if type(e).__name__!="WorksheetNotFound":raise
        ws=wb.add_worksheet(title=title,rows=1000,cols=len(header))
    old=ws.row_values(1)
    if not old:ws.update([header],"A1",value_input_option="RAW")
    elif old!=header:raise RuntimeError("관리 탭 헤더 불일치")
    return ws

def upsert_aux(ws,row):
    data=ws.get_all_values()
    key=str(row[0])
    hits=[i for i,x in enumerate(data[1:],2) if x and x[0]==key]
    if len(hits)>1:raise RuntimeError("관리키 중복")
    at=hits[0] if hits else len(data)+1
    ws.update([row],f"A{at}",value_input_option="RAW")
    if ws.row_values(at)[0]!=key:raise RuntimeError("관리로그 쓰기 검증 실패")

def read_artifact(root,day,sync):
    key=day.isoformat()+"_"+day.isoformat()
    files=sorted(p for p in pathlib.Path(root).rglob("page_*.json") if key in str(p))
    if not files:raise ValueError("원본 주문 파일 없음")
    orders=[]
    for expected,p in enumerate(files,1):
        if p.stem!=f"page_{expected:06d}":raise ValueError("원본 페이지 누락")
        batch=sync.find_list_payload(json.loads(p.read_text()))
        orders.extend(batch)
    return orders

def fetch_day(session,day,sync):
    out=[];page=1
    while page<=500:
        orders,last=sync.get_sales_page(session,page,day,day)
        if not orders:
            if page==1:raise ValueError("API 응답 비어 있음")
            break
        out.extend(orders)
        if page>=last:break
        page+=1
    else:raise ValueError("조회 페이지 제한 초과")
    return out

def safe_key(v):
    # SUMIFS may coerce numeric barcodes. Normalize only for comparison with
    # prior POS export; archival rows themselves are not changed.
    if isinstance(v,(int,float)):return str(normal(v))
    return str(v or "")

def grouping_check(rows):
    g=collections.Counter()
    for r in rows:
        r=pad(r); rate=asnum(r[13]); bucket=rate if rate in (100,-100) else 0
        sku=safe_key(r[8]); name=r[6]
        # The prior-day comparison proved these three POS export number-rounding
        # cases and a name change for one SKU. Canonicalize *only for validation*.
        # Never round API identifiers or rewrite older source product labels.
        gwp={"성수":"10020720004","제주":"10020720003","해운대":"10020720008"}
        if name=="매장 GWP" and sku==gwp.get(r[0]):
            sku="10000000000"
        if sku=="PHEKR090049" and name in ("헤트라스 2026 윈터 에디션","헤트라스 윈터 리미티드 에디션"):
            name="PHEKR090049 검증용 동일 SKU"
        g[(r[0],sku,name,bucket)]+=asnum(r[10])
    return {k:v for k,v in g.items() if v}

def validate_legacy(source,old_api):
    old=read_day(source,CHECK_DATE)
    if len(old)!=10304:raise RuntimeError("12/30 기존 원본 행수 변경")
    if stats(old)!=stats(old_api):raise RuntimeError("기존 POS 상세 매출 집계와 API 변환 불일치")
    a,b=grouping_check(old),grouping_check(old_api)
    mismatch=sum(a.get(k,0)!=b.get(k,0) for k in a.keys()|b.keys())
    print("LEGACY_COMPARE",len(old),"rows, store qty gross product-discount exact; barcode/product/discount-bin mismatches",mismatch,flush=True)
    # The original export may use different historical barcode representations;
    # require exact SKU quantity equivalence for the matched export schema.
    if mismatch:
        for key in sorted(a.keys()|b.keys(),key=str):
            if a.get(key,0)!=b.get(key,0):
                print("LEGACY_SKU_DIFF",json.dumps([key,a.get(key,0),b.get(key,0)],ensure_ascii=False),flush=True)
        raise RuntimeError("기존 SKU 집계와 신규 상세 변환 불일치")

def read_verify_old(source,archive):
    h=hashlib.sha256(); acc={}
    for i in range(2,LEGACY_LAST_ROW+1,BATCH):
        end=min(i+BATCH-1,LEGACY_LAST_ROW)
        s=[pad(v) for v in read(source,i,end)]
        a=[pad(v) for v in read(archive,i,end)]
        if len(s)!=end-i+1 or s!=a:
            raise RuntimeError(f"2026 원본 보관본 불일치 구간 {i}-{end}")
        hash_add(h,s);aggregate_add(acc,s)
        if i==2 or (i-2)//BATCH%10==0:print("ARCHIVE_PREFIX_VERIFIED",end,flush=True)
    return h,acc

def get_analysis(wb):
    try: return wb.worksheet(ANALYSIS)
    except Exception as e:
        if type(e).__name__!="WorksheetNotFound":raise
        ws=wb.add_worksheet(title=ANALYSIS,rows=2,cols=14)
        ws.update([HEADER],"A1",value_input_option="RAW")
        return ws

def colname(n):
    x=""
    while n:n,r=divmod(n-1,26);x=chr(65+r)+x
    return x

def formula_cells(wb,mode):
    out={}
    for name in DEPENDENTS:
        ws=wb.worksheet(name)
        step=max(1,20000//ws.col_count)
        n=0
        for first in range(1,ws.row_count+1,step):
            end=min(ws.row_count,first+step-1)
            f=read(ws,first,end,"A",colname(ws.col_count),"FORMULA")
            items=[]
            for i,row in enumerate(f):
                for j,v in enumerate(row):
                    if not isinstance(v,str) or not v.startswith("="):continue
                    if mode not in v:continue
                    refs=re.findall(r"'"+re.escape(RAW if mode=="'"+RAW+"'!" else ANALYSIS)+r"'!\$?([A-Z]+):\$?[A-Z]+",v)
                    if not refs or not re.search(r"SUMIFS\s*\(",v,re.I) or not set(refs)<={"A","D","G","I","K","L","N"}:
                        raise RuntimeError("분석 수식에 미확인 상세기준 존재")
                    items.append((i,j,v))
            if not items: continue
            values=read(ws,first,end,"A",colname(ws.col_count))
            for i,j,v in items:
                value=normal(values[i][j]) if i<len(values) and j<len(values[i]) else ""
                out[(name,first+i,j+1)]=(v,value);n+=1
        print("FORMULA_SCAN",name,n,flush=True)
    return out

def value_equal(a,b):
    if isinstance(a,(int,float)) and isinstance(b,(int,float)):
        return math.isclose(a,b,rel_tol=1e-10,abs_tol=1e-6)
    return normal(a)==normal(b)

def replace_refs(wb,old,new):
    req=[]
    for title in DEPENDENTS:
        ws=wb.worksheet(title)
        req.append({"findReplace":{"sheetId":ws.id,"find":"'"+old+"'!","replacement":"'"+new+"'!",
                     "includeFormulas":True,"matchCase":True,"searchByRegex":False,"matchEntireCell":False}})
    wb.batch_update({"requests":req})

def link_digest(records):
    h=hashlib.sha256()
    for (r,c),(f,v) in sorted(records.items()):
        h.update((json.dumps([r,c,f,normal(v)],ensure_ascii=False,separators=(",",":"))+"\n").encode("utf-8"))
    return h.hexdigest()

def chunk_records(ws,first,end):
    form=read(ws,first,end,"A",colname(ws.col_count),"FORMULA")
    old="'"+RAW+"'!"; new="'"+ANALYSIS+"'!"
    found={}
    for i,row in enumerate(form):
        for j,f in enumerate(row):
            if not isinstance(f,str) or not f.startswith("=") or not (old in f or new in f):
                continue
            base=f.replace(new,old)
            cols=re.findall(r"'"+re.escape(RAW)+r"'!\$?([A-Z]+):\$?[A-Z]+",base)
            if not cols or not re.search(r"SUMIFS\s*\(",base,re.I) or not set(cols)<={"A","D","G","I","K","L","N"}:
                raise RuntimeError("미확인 분석수식 기준 발견; 기존 RAW 보존")
            found[(first+i,j+1)]=f
    if not found:return {}
    values=read(ws,first,end,"A",colname(ws.col_count))
    return {k:(f,normal(values[k[0]-first][k[1]-1]) if k[0]-first<len(values) and k[1]-1<len(values[k[0]-first]) else "")
            for k,f in found.items()}

def write_formula_chunk(ws,first,end,expected,prior):
    """Explicit formula-only update, with read-before-retry after ambiguous writes."""
    def current():
        f=read(ws,first,end,"A",colname(ws.col_count),"FORMULA")
        return {k:f[k[0]-first][k[1]-1] if k[0]-first<len(f) and k[1]-1<len(f[k[0]-first]) else "" for k in expected}
    for attempt in range(3):
        actual=current()
        if all(actual[k]==v for k,v in expected.items()):return
        if any(actual[k] not in (prior[k],expected[k]) for k in expected):
            raise RuntimeError("분석 수식이 작업 중 변경됨; 덮어쓰기 중단")
        data=[]; byrow=collections.defaultdict(list)
        for (r,c),f in sorted(expected.items()):
            if actual[(r,c)]!=f:byrow[r].append((c,f))
        title="'"+ws.title.replace("'","''")+"'!"
        for r,pairs in byrow.items():
            start=last=None; v=[]
            for c,f in pairs:
                if last is not None and c!=last+1:
                    data.append({"range":f"{title}{colname(start)}{r}:{colname(last)}{r}","values":[v]})
                    start=None;v=[]
                if start is None:start=c
                last=c;v.append(f)
            if v:data.append({"range":f"{title}{colname(start)}{r}:{colname(last)}{r}","values":[v]})
        try:
            ws.spreadsheet.values_batch_update({"valueInputOption":"USER_ENTERED","data":data})
        except Exception as exc:
            print("LINK_WRITE_UNCERTAIN",ws.title,first,end,type(exc).__name__,flush=True)
        actual=current()
        if all(actual[k]==v for k,v in expected.items()):return
        time.sleep(3*(attempt+1))
    raise RuntimeError("분석수식 부분 쓰기 검증 실패; 기존 상세 RAW 유지")

def verify_link(wb):
    check=ensure_aux(wb,"RAW분석검증",["검증구간","수식수","검증SHA256","상태","검증시각"])
    checkpoints={r[0]:r for r in check.get_all_values()[1:] if len(r)>=4}
    count=0
    old="'"+RAW+"'!";new="'"+ANALYSIS+"'!"
    for title in DEPENDENTS:
        ws=wb.worksheet(title)
        step=max(1,3000//ws.col_count)
        for first in range(1,ws.row_count+1,step):
            end=min(ws.row_count,first+step-1)
            rec=chunk_records(ws,first,end)
            if not rec:continue
            key=f"{title}:{first}-{end}"
            old_form={k:f.replace(new,old) for k,(f,v) in rec.items()}
            new_form={k:f.replace(old,new) for k,f in old_form.items()}
            cp=checkpoints.get(key)
            if cp and cp[3]=="VERIFIED" and cp[2]==link_digest(rec) and all(rec[k][0]==v for k,v in new_form.items()):
                count+=len(rec);continue
            if any(rec[k][0]!=old_form[k] for k in rec):
                write_formula_chunk(ws,first,end,old_form,{k:v[0] for k,v in rec.items()})
                rec=chunk_records(ws,first,end)
                if rec.keys()!=old_form.keys() or any(rec[k][0]!=v for k,v in old_form.items()):
                    raise RuntimeError("이전 수식 복원 확인 실패")
            baseline=rec
            try:
                write_formula_chunk(ws,first,end,new_form,old_form)
                for attempt in range(4):
                    after=chunk_records(ws,first,end)
                    ok=after.keys()==baseline.keys() and all(after[k][0]==new_form[k] and value_equal(baseline[k][1],after[k][1]) for k in baseline)
                    if ok:break
                    time.sleep(4*(attempt+1))
                else:
                    mismatch=sum(k not in after or not value_equal(baseline[k][1],after[k][1]) or after[k][0]!=new_form[k] for k in baseline)
                    print("LINK_MISMATCH",title,first,end,mismatch,flush=True)
                    raise RuntimeError("분석값 검증 불일치")
            except Exception:
                try:write_formula_chunk(ws,first,end,old_form,new_form)
                except Exception as e:print("BLOCK_ROLLBACK_PENDING",title,first,end,type(e).__name__,flush=True)
                raise
            upsert_aux(check,[key,len(baseline),link_digest(after),"VERIFIED",now()])
            count+=len(baseline)
            print("ANALYSIS_CHUNK_VERIFIED",title,first,end,len(baseline),"total",count,flush=True)
    if count<73000:raise RuntimeError("분석 연결 대상 수식 수 불일치")
    print("ANALYSIS_READBACK",count,count,"mismatches",0,flush=True)
    return count

def build_history(wb,source,archive,artifact,sync):
    old_api=detailed(read_artifact(artifact,CHECK_DATE,sync),CHECK_DATE)
    validate_legacy(source,old_api)
    data=detailed(read_artifact(artifact,RECOVERY_DATE,sync),RECOVERY_DATE)
    print("RECOVERY_DETAIL_ROWS",len(data),flush=True)
    h,acc=read_verify_old(source,archive)
    # Archive first; retain current RAW on every failure.
    for ws in (archive,source):append_day(ws,RECOVERY_DATE,data)
    # actual native order is identical across copies, including identical rows.
    sa=read_day(source,RECOVERY_DATE); aa=read_day(archive,RECOVERY_DATE)
    if sa!=aa:raise RuntimeError("12/31 원본과 보관본 순서/값 불일치")
    hash_add(h,sa);aggregate_add(acc,sa)
    history=aggregate_rows(acc)
    analysis=get_analysis(wb)
    existing,_=index(analysis)
    # The old detail stays in place until the summary has been verified.
    if existing:
        if read_day(analysis,min(existing)) and max(existing)>RECOVERY_DATE:
            raise RuntimeError("2027 분석 데이터가 이미 저장됨; 덮어쓰기 금지")
        # Initial recovery replays are safe only while source still has 2026 data.
    existing_bounds,existing_last=index(analysis)
    actual=[r for _,part in chunks(analysis,2,existing_last) for r in part]
    if actual!=history:
        if actual!=history[:len(actual)]:
            raise RuntimeError("기존 분석 집계와 검증된 원본 불일치; 덮어쓰기 금지")
        update_rows(analysis,2+len(actual),history[len(actual):])
        if analysis.row_count>len(history)+1:analysis.resize(rows=len(history)+1,cols=14)
        actual=[r for _,part in chunks(analysis,2,len(history)+1) for r in part]
        if actual!=history:raise RuntimeError("분석용 집계 읽기 검증 실패")
    print("SUMMARY_VERIFIED",len(history),flush=True)
    n=verify_link(wb)
    manifest=ensure_aux(wb,MANIFEST,MANIFEST_HEADER)
    fp=h.hexdigest()
    upsert_aux(manifest,["2026-11~12","2026-11-01",RECOVERY_DATE.isoformat(),LEGACY_LAST_ROW-1+len(sa),fp,ARCHIVE_2026,
                       "https://docs.google.com/spreadsheets/d/"+ARCHIVE_2026+"/edit","VERIFIED",now()])
    log=ensure_aux(wb,LOG,LOG_HEADER)
    upsert_aux(log,[RECOVERY_DATE.isoformat(),len(sa),"2026-11-01",RECOVERY_DATE.isoformat(),LEGACY_LAST_ROW-1+len(sa),fp,"VERIFIED",now()])
    print("RECOVERY_COMPLETE",len(sa),"archive rows",LEGACY_LAST_ROW-1+len(sa),"analysis rows",len(history),"verified formulas",n,flush=True)

def archive_gate(wb,raw,day,gc):
    first,last,count,fp=hash_sheet(raw)
    if not count:return
    if date.fromisoformat(last)!=day-timedelta(days=1):
        raise RuntimeError("이전 월 마지막 일자 누락; 원본 보존")
    manifest=ensure_aux(wb,MANIFEST,MANIFEST_HEADER)
    rows=manifest.get_all_values()[1:]
    matches=[x for x in rows if len(x)>=8 and x[1]==first and x[2]==last and str(x[3])==str(count)
             and x[5] not in ("",REPORT_ID) and x[7] in ("PENDING","VERIFIED")]
    if len(matches)!=1:raise RuntimeError("월별 원본 보관 검증 미완료/중복; 원본 보존")
    record=matches[0]
    if record[4] and record[4]!=fp:raise RuntimeError("보관 요청 시점 이후 원본 변경")
    # Even VERIFIED manifests are rechecked against the actual archived sheet
    # before replacement; only exact date, count and SHA-256 permit rotation.
    backup=gc.open_by_key(record[5]).worksheet(RAW)
    if hash_sheet(backup)!=(first,last,count,fp):
        raise RuntimeError("월별 보관본 실제 상세 데이터 불일치; 원본 보존")
    if record[7]!="VERIFIED":
        record=list(record[:9]);record += [""]*(9-len(record))
        record[4]=fp;record[7]="VERIFIED";record[8]=now()
        upsert_aux(manifest,record)
    # Require that the analysis exists and has a completed last day.
    analysis=wb.worksheet(ANALYSIS)
    dates,_=index(analysis)
    if date.fromisoformat(last) not in dates:raise RuntimeError("이전 월 분석 데이터 누락")
    print("ARCHIVE_GATE_VERIFIED",first,last,count,flush=True)

def rotate(wb,raw,day,rows,gc):
    archive_gate(wb,raw,day,gc)
    # Atomic update of new complete day + removal of old data tail, header kept.
    needed=len(rows)+1
    req=[]
    old=raw.row_count
    if needed>old:
        req.append({"appendDimension":{"sheetId":raw.id,"dimension":"ROWS","length":needed-old}})
    def cell(v):
        if v=="":return {}
        return {"userEnteredValue":{"numberValue":v}} if isinstance(v,(int,float)) else {"userEnteredValue":{"stringValue":str(v)}}
    req.append({"updateCells":{"range":{"sheetId":raw.id,"startRowIndex":1,"endRowIndex":needed,"startColumnIndex":0,"endColumnIndex":14},
                               "rows":[{"values":[cell(v) for v in r]} for r in rows],"fields":"userEnteredValue"}})
    if old>needed:req.append({"deleteDimension":{"range":{"sheetId":raw.id,"dimension":"ROWS","startIndex":needed,"endIndex":old}}})
    wb.batch_update({"requests":req})
    format_data(raw,2,needed)
    got=read_day(raw,day)
    if row_counter(got)!=row_counter(rows):raise RuntimeError("당월 RAW 전환 검증 실패")
    print("ROTATED",day,len(rows),flush=True)

def daily(wb,raw,sync,gc):
    cutoff=sync.get_today()
    bounds,_=index(raw)
    if not bounds:raise RuntimeError("RAW 초기화 여부 확인 필요")
    latest=max(bounds)
    if latest>cutoff:raise RuntimeError("완료 전 데이터 있음; 자동 덮어쓰기 금지")
    session=sync.issue_external_token()
    analysis=wb.worksheet(ANALYSIS)
    log=ensure_aux(wb,LOG,LOG_HEADER)
    start=latest if latest==cutoff else latest+timedelta(days=1)
    if latest==cutoff and cutoff in bounds:
        # Completed date readback only: do not overwrite a manual edit.
        start=cutoff
    day=start
    while day<=cutoff:
        orders=fetch_day(session,day,sync)
        rows=detailed(orders,day)
        day_summary=aggregate_day(rows)
        append_day(analysis,day,day_summary)
        b,_=index(raw)
        current=max(b)
        if (current.year,current.month)!=(day.year,day.month):
            rotate(wb,raw,day,rows,gc)
            raw=wb.worksheet(RAW)
        else:append_day(raw,day,rows)
        first,last,count,fp=hash_sheet(raw)
        upsert_aux(log,[day.isoformat(),len(rows),first,last,count,fp,"VERIFIED",now()])
        print("DAILY_VERIFIED",day,len(orders),len(rows),len(day_summary),flush=True)
        day+=timedelta(days=1)

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--recover-2026",action="store_true")
    p.add_argument("--artifact-dir",default="recovered_raw")
    args=p.parse_args()
    import sync
    gc=sync.get_google_client()
    wb=gc.open_by_key(REPORT_ID)
    raw=wb.worksheet(RAW)
    if args.recover_2026:
        try:
            manifest=wb.worksheet(MANIFEST)
            if any(len(r)>=8 and r[0]=="2026-11~12" and r[2]=="2026-12-31" and r[7]=="VERIFIED"
                   for r in manifest.get_all_values()[1:]):
                print("RECOVERY_ALREADY_VERIFIED",flush=True)
                return
        except Exception as e:
            if type(e).__name__!="WorksheetNotFound":raise
        archive=gc.open_by_key(ARCHIVE_2026).worksheet(RAW)
        build_history(wb,raw,archive,args.artifact_dir,sync)
    else:daily(wb,raw,sync,gc)

if __name__=="__main__":
    main()
