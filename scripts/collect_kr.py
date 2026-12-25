"""캔들노트 국내 데이터 수집기

매일 GitHub Actions에서 실행돼요.
- 시세: 금융위원회_주식시세정보 (공공데이터포털)  → 코스피·코스닥 시가총액 상위 종목
- 재무·배당·기업정보·공시: DART 오픈API
- 뉴스: NAVER API HUB 뉴스 검색 (무료 한도 안에서만)

결과는 data/kr/ 폴더의 JSON 파일로 저장되고, index.html이 이 파일을 읽어요.
한 가지 데이터가 실패해도 이미 저장된 데이터는 지우지 않아요.
"""
import datetime as dt
import html
import io
import json
import os
import re
import sys
import time
import zipfile
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import unquote, urlparse
from xml.etree import ElementTree as ET

import requests

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "kr"
NOTES_FILE = ROOT / "data" / "kr_notes.json"
PINS_FILE = ROOT / "data" / "kr_pins.json"
KST = dt.timezone(dt.timedelta(hours=9))

TOP_N = int(os.environ.get("TOP_N", "100"))   # 시가총액 상위 몇 종목까지 모을지
KEEP_BARS = 400            # 종목별로 보관할 일봉 개수 (1년 차트 + 120일 이동평균)
BACKFILL_DAYS = 600        # 처음 수집할 때 거슬러 올라갈 달력 일수
KEEP_DROPPED_DAYS = 30     # 상위권에서 빠진 종목도 30일간은 계속 갱신
FIN_REFRESH_DAYS = 7       # 재무·배당은 7일마다 다시 확인
FIN_VER = 2                # 재무 읽는 규칙 버전. 올리면 다음 실행 때 모든 종목 재무를 바로 다시 받음
INFO_REFRESH_DAYS = 30     # 기업 기본정보는 30일마다
NEWS_LOOKBACK_DAYS = 4     # 뉴스는 최근 며칠 안의 이벤트만 찾음 (검색 API가 날짜 필터를 지원하지 않음)
NEWS_MAX_CALLS = 400       # 최근 이벤트용 하루 뉴스 API 호출 상한
BACKFILL_MAX_CALLS = 5000  # 과거 이벤트 기사 채우기용 하루 상한 (둘을 합쳐도 무료 한도 하루 25,000회의 약 20%)
BACKFILL_PAGES = 10        # 검색어 하나당 최대 100건 × 10쪽

# 네이버 검색 API 변경 (2027-01-25 16시부터): 하루 5,000회·초당 20회, 한 번에 20건, 검색어당 200건까지, 최신순 정렬 없음.
# 그 시각이 되면 자동으로 새 방식으로 찾음 (30분 여유). NAVER_LIMIT=1이면 미리 새 방식으로 시험
NAVER_LIMIT_FROM = dt.datetime(2027, 1, 25, 15, 30, tzinfo=KST)
LIMIT_CAPS = {"news": 1000, "backfill": 1200, "reason": 700}   # 국내 하루 2,900 + 해외 1,900 = 4,800회

KEY_PRICE = os.environ.get("DATA_GO_KR_KEY", "").strip()
if "%" in KEY_PRICE:   # Encoding 키를 넣었어도 Decoding 키로 바꿔서 사용 (Decoding 키에는 %가 없음)
    KEY_PRICE = unquote(KEY_PRICE)
KEY_DART = os.environ.get("DART_API_KEY", "").strip()
NAVER_ID = os.environ.get("NAVER_CLIENT_ID", "").strip()
NAVER_SECRET = os.environ.get("NAVER_CLIENT_SECRET", "").strip()

PRICE_URL = "https://apis.data.go.kr/1160100/GetStockSecuritiesInfoService_V2/getStockPriceInfo_V2"  # 금융위원회_주식시세정보 (V2)
DART = "https://opendart.fss.or.kr/api"
NEWS_URL = "https://naverapihub.apigw.ntruss.com/search/v1/news"

TODAY = dt.datetime.now(KST).date()
WARNINGS = []

# 워크플로 제한(60분)에 걸리면 모은 게 다 사라지므로, 이 시간이 지나면 남은 일은 다음 실행으로 미루고 저장
TIME_BUDGET = int(os.environ.get("TIME_BUDGET_MIN", "45")) * 60
START = time.monotonic()


def elapsed():
    return int(time.monotonic() - START)


def time_up():
    return elapsed() >= TIME_BUDGET


def log(msg):
    print(f"[{elapsed() // 60:02d}:{elapsed() % 60:02d}] {msg}", flush=True)


def warn(msg):
    WARNINGS.append(msg)
    print("⚠️  " + msg, flush=True)


# ---------------------------------------------------------------- HTTP
SESSION = requests.Session()
SESSION.headers["User-Agent"] = "candlenote-collector/1.0"


def http_get(url, params=None, headers=None, timeout=30):
    """재시도 3번. 테스트에서는 이 함수를 바꿔 끼워요."""
    last = None
    for attempt in range(3):
        try:
            r = SESSION.get(url, params=params, headers=headers, timeout=timeout)
            if r.status_code == 429 or r.status_code >= 500:
                last = RuntimeError(f"HTTP {r.status_code}")
                time.sleep(2 + attempt * 3)
                continue
            return r
        except requests.RequestException as e:
            last = e
            time.sleep(2 + attempt * 3)
    raise RuntimeError(f"{urlparse(url).netloc} 연결 실패: {last}")


# ---------------------------------------------------------------- helpers
def ymd(d):
    return d.strftime("%Y%m%d")


def iso(s):
    s = str(s)
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}"


def to_int(v):
    if v is None:
        return None
    s = str(v).replace(",", "").strip()
    if s in ("", "-"):
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)


def next_weekday(d):
    d += dt.timedelta(days=1)
    while d.weekday() >= 5:
        d += dt.timedelta(days=1)
    return d


def days_since(iso_date):
    if not iso_date:
        return 10 ** 6
    return (TODAY - dt.date.fromisoformat(iso_date)).days


# ---------------------------------------------------------------- 시세 (공공데이터포털)
def price_call(**params):
    p = {"serviceKey": KEY_PRICE, "resultType": "json", "numOfRows": 1000, "pageNo": 1}
    p.update(params)
    r = http_get(PRICE_URL, params=p)
    text = r.text.strip()
    if not text.startswith("{"):
        # 키 오류 등은 XML로 와요
        m = re.search(r"<returnAuthMsg>(.*?)</returnAuthMsg>|<resultMsg>(.*?)</resultMsg>", text)
        reason = (m.group(1) or m.group(2)) if m else text[:200]
        raise RuntimeError(f"공공데이터포털 응답 오류: {reason} "
                           "(인증키가 아직 활성화 전이거나 DATA_GO_KR_KEY에 Decoding 키가 아닌 값이 들어갔을 수 있어요)")
    j = r.json()
    auth = (j.get("OpenAPI_ServiceResponse") or {}).get("cmmMsgHeader") if isinstance(j, dict) else None
    if auth:   # 키 오류가 JSON으로 오는 경우
        raise RuntimeError(f"공공데이터포털 인증 오류: {auth.get('returnAuthMsg') or auth.get('errMsg')} "
                           f"(코드 {auth.get('returnReasonCode')}). DATA_GO_KR_KEY 값과 '금융위원회_주식시세정보' 활용신청 상태를 확인해 주세요")
    resp = j.get("response", j)          # 보통은 {"response": {...}}, 형식이 다르면 그대로
    header = resp.get("header", {}) if isinstance(resp, dict) else {}
    code = header.get("resultCode") or j.get("resultCode")
    if code not in (None, "00", "0"):
        msg = header.get("resultMsg") or j.get("resultMsg")
        raise RuntimeError(f"공공데이터포털 오류 {code}: {msg}")
    body = resp.get("body") if isinstance(resp, dict) else None
    if not isinstance(body, dict):
        raise RuntimeError(f"공공데이터포털 응답 형식이 예상과 달라요 (HTTP {r.status_code}): {text[:300]}")
    items = body.get("items") or {}
    items = items.get("item", []) if isinstance(items, dict) else []
    if isinstance(items, dict):
        items = [items]
    return items, int(body.get("totalCount") or 0)


def price_all(**params):
    rows, page = [], 1
    while True:
        items, total = price_call(pageNo=page, **params)
        rows += items
        if not items or len(rows) >= total:
            return rows
        page += 1
        if page > 60:
            return rows


def latest_trading_day():
    """데이터가 올라와 있는 가장 최근 거래일 (보통 전 영업일)."""
    for back in range(0, 12):
        d = TODAY - dt.timedelta(days=back)
        if d.weekday() >= 5:
            continue
        _, total = price_call(basDt=ymd(d), numOfRows=1)
        if total > 0:
            return d
    raise RuntimeError("최근 12일 동안 시세 데이터를 찾지 못했어요.")


def code_of(row):
    return str(row.get("srtnCd", "")).lstrip("A").strip()


def row_to_bar(row):
    c = to_int(row.get("clpr")) or 0
    o = to_int(row.get("mkp")) or 0
    h = to_int(row.get("hipr")) or 0
    lo = to_int(row.get("lopr")) or 0
    if o <= 0 or h <= 0 or lo <= 0:      # 거래정지일 등
        o = h = lo = c
    return [iso(row["basDt"]), o, max(h, o, c), min(lo, o, c), c, to_int(row.get("trqu")) or 0]


def is_common_stock(row):
    code, name = code_of(row), row.get("itmsNm", "")
    if row.get("mrktCtg") not in ("KOSPI", "KOSDAQ"):
        return False
    if not code.endswith("0"):           # 우선주(5, 7, 9, K 등으로 끝남) 제외
        return False
    if "스팩" in name or re.search(r"\d+호$", name):
        return False
    return True


def fetch_history(code, since, until):
    rows = price_all(likeSrtnCd=code, beginBasDt=ymd(since), endBasDt=ymd(until + dt.timedelta(days=1)))
    return [row_to_bar(r) for r in rows if code_of(r) == code]


# ---------------------------------------------------------------- 이벤트 판정 (화면과 같은 기준)
def detect_events(bars):
    out = set()
    for i in range(1, len(bars)):
        prev = bars[i - 1][4]
        if not prev:
            continue
        o, c, v = bars[i][1], bars[i][4], bars[i][5]
        win = [b[5] for b in bars[max(0, i - 20):i]]
        avg = sum(win) / len(win) if win else v
        gap, chg = o / prev - 1, c / prev - 1
        vr = v / avg if avg else 0
        if abs(gap) >= 0.03 or abs(chg) >= 0.05 or vr >= 3:
            out.add(bars[i][0])
    return out


# ---------------------------------------------------------------- 액면분할·분할 재상장·권리락 (주가 기준 조정)
# 공공데이터 시세의 vs(대비)는 '그날의 기준가' 대비라서, 종가 - vs = 기준가.
# 기준가가 전날 종가와 다르면 그날 주가 단위가 바뀐 것 → 그 전 가격을 같은 비율로 맞춤.
ADJ_LIMIT = 0.305      # 국내 가격제한폭(±30%)을 넘은 날만 다시 확인 (평소 날은 오늘 시세의 vs로 바로 확인)


def base_factor(row, prev_close):
    c, vs = to_int(row.get("clpr")), to_int(row.get("vs"))
    if not c or vs is None or not prev_close:
        return None
    base = c - vs
    if base <= 0:
        return None
    f = base / prev_close
    return f if abs(f - 1) > 0.015 else None


def note_adjust(s, d, f, prev_close, sh_before, sh_after):
    sr = (sh_after / sh_before) if sh_before and sh_after else None
    s.setdefault("adj", {})[d] = {"f": round(f, 6), "p": prev_close, "sr": round(sr, 4) if sr else None}
    log(f"   ✂️ {s.get('name')} {d} 주가 기준 조정 ×{f:.4f}" + (f" (주식 수 ×{sr:.2f})" if sr else ""))


def find_adjust(code, s, bars, row, old_shares):
    """오늘 시세의 기준가 확인 + 예전에 ±30%를 넘은 날 한 번씩 다시 확인."""
    adj, chk = s.setdefault("adj", {}), set(s.get("adj_chk") or [])
    dates = [b[0] for b in bars]
    d = iso(row["basDt"])
    if d in dates and d not in adj:
        i = dates.index(d)
        if i:
            f = base_factor(row, bars[i - 1][4])
            if f:
                note_adjust(s, d, f, bars[i - 1][4], old_shares, to_int(row.get("lstgStCnt")))
    for i in range(1, len(bars)):
        d, p, c = bars[i][0], bars[i - 1][4], bars[i][4]
        if d in adj or d in chk or not p or abs(c / p - 1) <= ADJ_LIMIT:
            continue
        rows = [r for r in price_all(likeSrtnCd=code, beginBasDt=ymd(dt.date.fromisoformat(bars[i - 1][0])),
                                     endBasDt=ymd(dt.date.fromisoformat(d) + dt.timedelta(days=1))) if code_of(r) == code]
        by = {iso(r["basDt"]): r for r in rows}
        f = base_factor(by[d], p) if d in by else None
        if f:
            note_adjust(s, d, f, p, to_int((by.get(bars[i - 1][0]) or {}).get("lstgStCnt")), to_int(by[d].get("lstgStCnt")))
        else:
            chk.add(d)
    if chk:
        s["adj_chk"] = sorted(chk)
    if not adj:
        s.pop("adj", None)


def apply_adjust(s, bars):
    """bars(오래된 순)에 조정 비율을 적용. 이미 맞춘 가격은 다시 건드리지 않음(전날 종가가 원래 값일 때만)."""
    adj = s.get("adj") or {}
    for d in sorted(adj):
        a = adj[d]
        idx = next((i for i, b in enumerate(bars) if b[0] == d), None)
        if not idx or bars[idx - 1][4] != a["p"]:
            continue
        f, sr = a["f"], a.get("sr")
        share = bool(sr and abs(sr * f - 1) < 0.06)    # 주식 수가 같은 비율로 바뀜(분할·무상증자) → 거래량도 맞춤
        for b in bars[:idx]:
            b[1], b[2], b[3], b[4] = (round(x * f) for x in b[1:5])
            if share:
                b[5] = round(b[5] / f)
    return bars


# ---------------------------------------------------------------- DART
def dart(path, **params):
    params["crtfc_key"] = KEY_DART
    r = http_get(f"{DART}/{path}", params=params)
    j = r.json()
    status = j.get("status")
    if status == "013":                 # 조회된 데이터 없음
        return None
    if status != "000":
        raise RuntimeError(f"DART 오류 {status}: {j.get('message')}")
    return j


def dart_corp_codes():
    r = http_get(f"{DART}/corpCode.xml", params={"crtfc_key": KEY_DART}, timeout=120)
    if r.content[:2] != b"PK":
        try:
            j = r.json()
            raise RuntimeError(f"DART 오류 {j.get('status')}: {j.get('message')}")
        except ValueError:
            raise RuntimeError("DART 고유번호 파일을 받지 못했어요.")
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        xml = z.read(z.namelist()[0])
    m = {}
    for el in ET.fromstring(xml).iter("list"):
        sc = (el.findtext("stock_code") or "").strip()
        if sc:
            m[sc] = el.findtext("corp_code").strip()
    return m


ACCOUNTS = {
    "rev": ("매출액", "수익(매출액)", "영업수익", "매출"),
    "op": ("영업이익", "영업이익(손실)"),
    "ni": ("당기순이익", "당기순이익(손실)"),   # 그 밖의 이름(분기순이익·당기순손실 등)은 NI_NAME_RE로
    "eq": ("자본총계",),
}


# 회사·보고서마다 순이익 계정 이름이 달라요: 분기순이익, 반기순이익(손실), 연결당기순이익, 당기순손익 …
NI_NAME_RE = re.compile(r"^(연결)?(당기|분기|반기)순(이익|손익|손실|이익\(손실\)|손익\(손실\))$")


def pick_accounts(items):
    """한 회사·한 보고서의 주요계정 → {key: (당기, 당기누적, 전기, 전전기)}. 연결(CFS) 우선."""
    out = {}
    for fs in ("CFS", "OFS"):
        for it in items:
            if it.get("fs_div") != fs:
                continue
            name = (it.get("account_nm") or "").replace(" ", "")
            for key, names in ACCOUNTS.items():
                if key in out:
                    continue
                if name in names or (key == "ni" and NI_NAME_RE.match(name)):
                    out[key] = (to_int(it.get("thstrm_amount")), to_int(it.get("thstrm_add_amount")),
                                to_int(it.get("frmtrm_amount")), to_int(it.get("bfefrmtrm_amount")))
        if out:
            out["_fs"] = fs
            break
    return out


REPRT = {"11013": 1, "11012": 2, "11014": 3, "11011": 4}


def collect_financials(corp_codes):
    """corp_code 목록 → {corp: {'y': [...], 'q': [...], 'eq': 최근자본총계, 'ni': 최근연간순이익, 'fs': 'CFS'|'OFS'}}"""
    reports = {}   # (corp, year, q) -> accounts
    y0 = TODAY.year
    plan = [(y, "11011") for y in (y0 - 1, y0 - 2, y0 - 3)]
    plan += [(y, rc) for y in (y0, y0 - 1) for rc in ("11013", "11012", "11014")]
    for i in range(0, len(corp_codes), 100):
        batch = corp_codes[i:i + 100]
        for year, rc in plan:
            try:
                j = dart("fnlttMultiAcnt.json", corp_code=",".join(batch), bsns_year=str(year), reprt_code=rc)
            except Exception as e:
                warn(f"재무 {year} {rc}: {e}")
                continue
            if not j:
                continue
            by_corp = {}
            for it in j.get("list", []):
                by_corp.setdefault(it.get("corp_code"), []).append(it)
            for corp, items in by_corp.items():
                acc = pick_accounts(items)
                if acc:
                    reports[(corp, year, REPRT[rc])] = acc
    result = {}
    for corp in corp_codes:
        annual, fs = {}, None
        for year in (y0 - 3, y0 - 2, y0 - 1):          # 오래된 것부터 → 최신 보고서 값으로 덮어씀
            acc = reports.get((corp, year, 4))
            if not acc:
                continue
            fs = fs or acc.get("_fs")
            for k in ("rev", "op", "ni", "eq"):
                if k not in acc:
                    continue
                cur, _, prev, prev2 = acc[k]
                for yy, v in ((year, cur), (year - 1, prev), (year - 2, prev2)):
                    if v is not None and (yy == year or k not in annual.get(yy, {})):
                        annual.setdefault(yy, {})[k] = v
        quarters = {}
        for year in (y0 - 1, y0):
            for q in (1, 2, 3):
                acc = reports.get((corp, year, q))
                if acc:
                    quarters[(year, q)] = {k: acc[k][0] for k in ("rev", "op", "ni") if k in acc}
            # 4분기 = 연간 − (1~3분기)
            if all((year, q) in quarters for q in (1, 2, 3)) and year in annual:
                q4 = {}
                for k in ("rev", "op", "ni"):
                    vals = [quarters[(year, q)].get(k) for q in (1, 2, 3)]
                    if annual[year].get(k) is not None and None not in vals:
                        q4[k] = annual[year][k] - sum(vals)
                if q4:
                    quarters[(year, 4)] = q4
        ys = sorted(annual)[-4:]
        qs = sorted(quarters)[-4:]
        if not ys and not qs:
            continue
        latest_eq = None
        latest_q = max((k for k in reports if k[0] == corp), key=lambda k: (k[1], k[2]), default=None)
        if latest_q and "eq" in reports[latest_q]:
            latest_eq = reports[latest_q]["eq"][0]
        elif ys:
            latest_eq = annual[ys[-1]].get("eq")
        result[corp] = {
            "fs": fs or "CFS",
            "y": [{"l": str(y), "r": annual[y].get("rev"), "o": annual[y].get("op"), "n": annual[y].get("ni")} for y in ys],
            "q": [{"l": f"{str(y)[2:]}.{q}Q", "r": quarters[(y, q)].get("rev"), "o": quarters[(y, q)].get("op"),
                   "n": quarters[(y, q)].get("ni")} for (y, q) in qs],
            "ni": annual[ys[-1]].get("ni") if ys else None,
            "ni_year": ys[-1] if ys else None,
            "eq": latest_eq,
        }
    return result


def collect_dividend(corp):
    for year in (TODAY.year - 1, TODAY.year - 2):
        j = dart("alotMatter.json", corp_code=corp, bsns_year=str(year), reprt_code="11011")
        if not j:
            continue
        for it in j.get("list", []):
            se = (it.get("se") or "").replace(" ", "")
            if se.startswith("주당현금배당금") and "보통" in (it.get("stock_knd") or "보통"):
                return {"dps": to_int(it.get("thstrm")) or 0, "year": year}
        return {"dps": 0, "year": year}
    return None


def collect_company(corp):
    j = dart("company.json", corp_code=corp)
    if not j:
        return None
    hm = (j.get("hm_url") or "").strip()
    if hm and not hm.startswith("http"):
        hm = "http://" + hm
    est = j.get("est_dt") or ""
    return {"ceo": j.get("ceo_nm"), "est": iso(est) if len(est) == 8 else None, "hm": hm or None,
            "adres": j.get("adres"), "eng": j.get("corp_name_eng"),
            "ind": j.get("induty_code") or ""}


DISC_SKIP = ("임원ㆍ주요주주특정증권등소유상황보고서", "주식등의대량보유상황보고서", "특정증권등소유상황",
             "증권발행실적보고서", "투자설명서", "일괄신고", "공정거래자율준수", "대규모기업집단현황공시")
DISC_PRIORITY = ("잠정", "실적", "공급계약", "유상증자", "무상증자", "자기주식", "합병", "분할", "최대주주",
                 "공개매수", "기업가치제고", "배당", "전환사채", "신주인수권", "소송", "영업정지", "조회공시",
                 "투자판단", "주요사항보고서", "타법인주식")


def collect_disclosures(corp, since, until):
    out, page = [], 1
    while True:
        j = dart("list.json", corp_code=corp, bgn_de=ymd(since), end_de=ymd(until), page_no=page, page_count=100)
        if not j:
            break
        out += j.get("list", [])
        if page >= int(j.get("total_page") or 1) or page >= 15:
            break
        page += 1
    return out


def best_disclosure(discs, date_iso, prev_iso):
    cands = []
    for d in discs:
        rd = iso(d.get("rcept_dt", "00000000"))
        if rd not in (date_iso, prev_iso):
            continue
        name = re.sub(r"\s+", "", d.get("report_nm", ""))
        if any(s in name for s in DISC_SKIP):
            continue
        rank = next((k for k, w in enumerate(DISC_PRIORITY) if w in name), len(DISC_PRIORITY))
        cands.append((rank, 0 if rd == date_iso else 1, d))
    if not cands:
        return None
    cands.sort(key=lambda x: (x[0], x[1]))
    d = cands[0][2]
    return {"t": re.sub(r"\s+", " ", d.get("report_nm", "")).strip(),
            "u": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={d.get('rcept_no')}",
            "dt": iso(d.get("rcept_dt"))}


# ---------------------------------------------------------------- 뉴스 (NAVER API HUB)
PRESS = {
    "yna.co.kr": "연합뉴스", "yonhapnewstv.co.kr": "연합뉴스TV", "hankyung.com": "한국경제", "mk.co.kr": "매일경제",
    "sedaily.com": "서울경제", "edaily.co.kr": "이데일리", "mt.co.kr": "머니투데이", "chosun.com": "조선일보",
    "biz.chosun.com": "조선비즈", "joongang.co.kr": "중앙일보", "donga.com": "동아일보", "hani.co.kr": "한겨레",
    "khan.co.kr": "경향신문", "hankookilbo.com": "한국일보", "kbs.co.kr": "KBS", "imbc.com": "MBC", "sbs.co.kr": "SBS",
    "ytn.co.kr": "YTN", "mbn.co.kr": "MBN", "newsis.com": "뉴시스", "news1.kr": "뉴스1", "fnnews.com": "파이낸셜뉴스",
    "asiae.co.kr": "아시아경제", "heraldcorp.com": "헤럴드경제", "etnews.com": "전자신문", "zdnet.co.kr": "지디넷코리아",
    "bizwatch.co.kr": "비즈니스워치", "thebell.co.kr": "더벨", "infostockdaily.co.kr": "인포스탁데일리",
}
NEWS_WORDS = ("급등", "급락", "상승", "하락", "강세", "약세", "신고가", "신저가", "상한가", "하한가", "폭등", "폭락",
              "공시", "실적", "계약", "주가", "특징주", "매수", "매도", "거래량")
NEWS_CALLS = 0
BACKFILL_CALLS = 0


def press_of(url):
    host = (urlparse(url).hostname or "").lower()
    for dom, name in PRESS.items():
        if host == dom or host.endswith("." + dom):
            return name, True
    return host.replace("www.", ""), False


def clean(s):
    return html.unescape(re.sub(r"<[^>]+>", "", s or "")).strip()


NAVER_USED = 0        # 오늘 쓴 검색 횟수 (같은 날 앞서 실행한 것 포함, _meta.json의 naver)
NAVER_OUT = False     # 새 방식에서 하루 한도 오류를 받음 → 오늘은 그만


def naver_limited():
    if os.environ.get("NAVER_LIMIT"):
        return os.environ["NAVER_LIMIT"] == "1"
    return dt.datetime.now(KST) >= NAVER_LIMIT_FROM


def load_naver_used(meta):
    global NAVER_USED
    n = meta.get("naver") or {}
    NAVER_USED = int(n.get("n") or 0) if n.get("d") == dt.datetime.now(KST).date().isoformat() else 0


def naver_used_meta():
    return {"d": dt.datetime.now(KST).date().isoformat(), "n": NAVER_USED}


def limited_items(query, start, size, kind):
    """새 방식: 20건씩 나눠 받아 예전처럼 최대 100건을 돌려줌. 200건 너머는 빈 목록, 오늘 한도면 None."""
    global NEWS_CALLS, BACKFILL_CALLS, REASON_CALLS, NAVER_USED, NAVER_OUT
    out = []
    for st in range(start, min(start + size, 201), 20):
        used = {"news": NEWS_CALLS, "backfill": BACKFILL_CALLS, "reason": REASON_CALLS}[kind]
        if NAVER_OUT or used >= LIMIT_CAPS[kind] or NAVER_USED >= sum(LIMIT_CAPS.values()):
            return None
        if kind == "news":
            NEWS_CALLS += 1
        elif kind == "backfill":
            BACKFILL_CALLS += 1
        else:
            REASON_CALLS += 1
        NAVER_USED += 1
        time.sleep(0.07)                       # 초당 20회 제한
        try:
            r = http_get(NEWS_URL, params={"query": query, "display": 20, "start": st, "sort": "sim"},
                         headers={"X-NCP-APIGW-API-KEY-ID": NAVER_ID, "X-NCP-APIGW-API-KEY": NAVER_SECRET})
        except RuntimeError as err:
            if "429" not in str(err):
                raise
            NAVER_OUT = True
            warn("네이버 검색 한도에 걸려서 나머지는 다음 실행 때 찾아요.")
            return None
        if r.status_code != 200:
            raise RuntimeError(f"뉴스 API HTTP {r.status_code}: {r.text[:200]}")
        items = r.json().get("items", [])
        out += items
        if len(items) < 20:
            break
    return out


def limited_find(name, date_iso, up, score, pick):
    """새 방식의 최근 이벤트 기사: 최신순이 없어서 날짜·방향을 넣은 검색어 여러 개로 모아 고름 (이벤트당 최대 19회)."""
    m, d = int(date_iso[5:7]), int(date_iso[8:10])
    cands, seen = [], set()
    for q, n in ((f"{name} 주가", 200), (f"{name} {m}월 {d}일", 60), (f"{name} {'상승' if up else '하락'}", 60),
                 (f"{name} 주가 {'급등' if up else '급락'}", 60)):
        for start in range(1, n, 100):
            size = min(100, n - start + 1)
            items = news_page(q, start, "sim", "news", size)
            if items is None:
                raise RuntimeError("오늘 검색 횟수를 다 써서 다음 실행 때 찾아요.")
            for it in items:
                c = score(it)
                if c and c[2]["u"] not in seen:
                    seen.add(c[2]["u"])
                    cands.append(c)
            if len(items) < size:
                break
    return pick(cands)


def news_full():
    """최근 이벤트 뉴스를 더 찾을 수 없는지 (새 방식은 이벤트 하나에 최대 19회라 그만큼 남아 있어야 함)."""
    if naver_limited():
        return NAVER_OUT or NEWS_CALLS + 19 > LIMIT_CAPS["news"] or NAVER_USED + 19 > sum(LIMIT_CAPS.values())
    return NEWS_CALLS >= NEWS_MAX_CALLS


def news_page(query, start, sort="date", kind=None, size=100):
    global NEWS_CALLS, BACKFILL_CALLS, NAVER_USED
    if naver_limited():
        return limited_items(query, start, size, kind or ("news" if sort == "date" else "backfill"))
    if sort == "date":
        if NEWS_CALLS >= NEWS_MAX_CALLS:
            return None
        NEWS_CALLS += 1
    else:
        if BACKFILL_CALLS >= BACKFILL_MAX_CALLS:
            return None
        BACKFILL_CALLS += 1
    NAVER_USED += 1
    r = http_get(NEWS_URL, params={"query": query, "display": 100, "start": start, "sort": sort},
                 headers={"X-NCP-APIGW-API-KEY-ID": NAVER_ID, "X-NCP-APIGW-API-KEY": NAVER_SECRET})
    if r.status_code != 200:
        raise RuntimeError(f"뉴스 API HTTP {r.status_code}: {r.text[:200]}")
    return r.json().get("items", [])


MATCH_VER = 3   # 기사 고르는 규칙 버전. 올리면 이미 붙은 자동 기사를 새 규칙으로 다시 골라요
UP_WORDS = ("급등", "상승", "강세", "신고가", "상한가", "폭등", "반등", "오름", "올라", "오른", "↑", "랠리",
            "껑충", "치솟", "훨훨", "뛰", "불기둥", "달리", "달린", "질주")
DOWN_WORDS = ("급락", "하락", "약세", "신저가", "하한가", "폭락", "내림", "내려", "내린", "↓", "추락",
              "털썩", "뚝", "미끄러", "곤두박질", "파란불", "주저앉")
RECAP_WORDS = ("마감", "종합", "핫스탁", "핫종목", "시황", "장마감", "폐장")
CAUSE_WORDS = ("특징주", "공시", "실적", "계약", "수주", "인수", "합병", "유상증자", "무상증자", "자사주", "배당",
               "상장", "승인", "허가", "임상", "규제", "관세", "소송", "제재", "목표주가", "투자의견")
PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%\s*(?:대\s*)?(?:급등|급락|상승|하락|강세|약세|올|내|오른|내린|뛴|빠진|폭등|폭락)")
MD_RE = re.compile(r"(\d{1,2})월\s*(\d{1,2})일")
# "OO 주가, 8월 5일 장중 72,400원 3.43% 상승"처럼 주가만 알려주고 이유가 없는 자동 생성형 기사
PRICE_ONLY_RE = re.compile(r"주가,?\s*\d{1,2}(월\s*\d{1,2})?일|장중\s*[\d,만]+원|[\d,]+원\s*[\d.]+%\s*(상승|하락)|주가\s*[-+]\d|\d{1,2}일\s*장중\s*\d+%대")
REASON_RE = re.compile(r"((?<!만)에|에도|여파|속|기대감?|우려|소식|덕|탓|영향|부각|모멘텀)([\s,…·.⋯'\"’”\]]|$)")
# 원인으로 치지 않는 표시("특징주"는 '오늘 많이 움직인 종목'이라는 말일 뿐)
NOT_CAUSE = ("특징주",)
# 장 초반·프리마켓 주가만 말하는 기사 ("삼성전자, 프리마켓 3%대 약세…")
EARLY_PRICE_RE = re.compile(r"(프리마켓|장\s?초반|개장\s?전|개장\s?직후|시간외|장중|장\s?마감)[^…⋯]{0,12}?\d")
# 이 종목에 나쁜/좋은 일이라는 말. 오른 날 나쁜 말(또는 반대)만 있고 이 종목 방향 말이 없으면 원인 기사가 아님
NEG_WORDS = ("비상", "우려", "악재", "쇼크", "경고", "리스크", "부진", "타격", "직격탄", "먹구름", "위기", "적자", "손실")
POS_WORDS = ("호재", "수혜", "훈풍", "호실적", "기대", "최대 실적", "흑자")
# 종목명 뒤에 붙어도 같은 회사인 말(조사 등). 이 밖의 글자가 붙으면 다른 회사(GS→GS건설, LS→LS ELECTRIC)
NAME_TAIL = ("은", "는", "이", "가", "을", "를", "의", "도", "와", "과", "에", "만", "로", "으로", "에서", "에도",
             "까지", "보다", "주가", "그룹주", "주", "株", "그룹")


def name_positions(title, name):
    """제목에서 이 종목 이름이 (다른 회사 이름의 일부가 아니라) 그대로 나온 위치들."""
    out = []
    i = title.find(name)
    while i >= 0:
        rest = title[i + len(name):]
        before = title[i - 1] if i else " "
        if not re.match(r"[가-힣A-Za-z0-9]", before):
            if not rest or not re.match(r"[가-힣A-Za-z一-鿿]|\s+[A-Z]{3,}", rest) or any(
                    rest.startswith(t) and not re.match(r"[가-힣]", rest[len(t):len(t) + 1]) for t in NAME_TAIL):
                out.append(i)
        i = title.find(name, i + 1)
    return out


def name_in(title, name):
    """제목에 이 종목이 (다른 회사 이름의 앞부분이 아니라) 그대로 나오는지."""
    i = title.find(name)
    while i >= 0:
        rest = title[i + len(name):]
        before = title[i - 1] if i else " "
        if not re.match(r"[가-힣A-Za-z0-9]", before):
            if not rest or not re.match(r"[가-힣A-Za-z一-鿿]|\s+[A-Z]{3,}", rest):
                return True
            for tail in NAME_TAIL:
                if rest.startswith(tail) and not re.match(r"[가-힣]", rest[len(tail):len(tail) + 1]):
                    return True
        i = title.find(name, i + 1)
    return False


# 제목 맨 앞 "OO," 가 다른 회사면(예: "두산, 젠슨황 엔비디아 복귀 소식에…16% 급등") 그 회사 기사.
# 이 종목 이름 뒤에 바로 주가 움직임이 붙어 있을 때만("…SK하이닉스도 4.8%↑") 이 종목 기사로 봄.
SUBJ_RE = re.compile(r"^(?:\s*[\[(【<][^\])】>]*[\])】>])*\s*([^,，…⋯'\"‘’“”\[]+?)\s*[,，]")
GENERIC_SUBJ_RE = re.compile(r"\s|증시|코스피|코스닥|나스닥|다우|S&P|지수|주$|株|증권가|업앤다운|외국인|外人|기관|개인|^美$|^中$|^반도체$|관련")
BROKER_RE = re.compile(r"증권|證|투자$|리서치|UBS|베어드|모건|골드만|씨티|JP|BofA|노무라|제프리스|번스타인")
MOVE_RE = re.compile(r"급등|급락|상승|하락|강세|약세|껑충|뚝|↑|↓|폭등|폭락|신고가|최고가|최고치|반등|상한가|하한가|\d%|활짝|추락|올라|내려|떨어|치솟|날았|미끄러|주춤|랠리|질주|훨훨|털썩|폭발|동반")
TARGET_RE = re.compile(r"목표|투자의견|상향|하향|언더퍼폼|아웃퍼폼|매수|중립|매도")
OTHER_CAUSE_RE = re.compile(r"(에|에도|와|과|의|로|으로|을|를)(\s|…|$|['\"’”])|소식|효과|여파|영향|동행|협업|협력|계약|공급|수주|참여|부각|손잡|덕|탓|제치")


def about_this(title, names):
    """제목이 다른 회사(주어) 이야기에 이 종목이 곁들여 나온 것이면 False."""
    m = SUBJ_RE.match(title)
    if not m:
        return True
    subj = m.group(1).strip()
    if any(n in subj for n in names) or len(subj) > 15:
        return True
    generic, broker = bool(GENERIC_SUBJ_RE.search(subj)), bool(BROKER_RE.search(subj))
    rest_all = title[m.end():]
    # 시장·업종이 주어인 기사("반도체주, 앤트로픽 훈풍에 급등…SK하이닉스·마이크론")나
    # "로봇 부품의 강자, 로보티즈" 처럼 바로 이 종목이 이어지면 이 종목 기사로 봄
    if generic and (MOVE_RE.search(rest_all) or any(rest_all.lstrip().startswith(n) for n in names)):
        return True
    for n in names:
        i = rest_all.find(n)
        while i >= 0:
            seg = re.split(r"…|⋯|\.\.|\[|\(", rest_all[i + len(n):])[0][:22]
            if re.match(r"(은|는|이|가|도)?\s*[,，]", seg):            # "…메타, '어닝서프'에 폭등"
                return True
            if broker and TARGET_RE.search(seg):                           # "하나증권, 키움증권 목표가 하향"
                return True
            if MOVE_RE.search(seg) and (generic or not OTHER_CAUSE_RE.search(seg)):
                return True
            i = rest_all.find(n, i + 1)
    return False


def drop_other_company(stock, names=None):
    """붙어 있는 기사를 지금 규칙으로 다시 분류 (API 호출 없음). 지운 개수 반환.
    다른 회사가 주인공이거나 이 종목 움직임과 반대 이야기면 지우고 다음 실행 때 다시 찾음.
    원인을 설명하지 못하는 기사는 '참고 기사'(g='r')로 표시."""
    names = names or [stock["name"]]
    bars = stock.get("bars") or []
    idx = {b[0]: i for i, b in enumerate(bars)}
    dropped = 0
    for d, e in stock.get("events", {}).items():
        n = e.get("n")
        if not n:
            continue
        g = "c"
        if not about_this(n.get("t", ""), names):
            g = None
        elif d in idx:
            chg, gap = event_move(bars, idx[d])
            g, _ = grade_title(n.get("t", ""), names, chg if abs(chg) >= abs(gap) else gap)
        if g is None:
            e.pop("n", None)
            e.pop("nb", None)          # 다음 실행 때 새 규칙으로 맞는 기사를 다시 찾아봄
            e.pop("nc", None)
            dropped += 1
        else:
            if g == "r" and n.get("g") != "r":
                e.pop("nb", None)      # 처음 참고 기사로 내려간 날은 원인 기사가 있는지 한 번 더 찾아봄
                e.pop("nc", None)
            e["n"] = saved(n, g)
    return dropped


def event_move(bars, i):
    """(등락률, 시가 갭) — 이벤트 날 주가가 어느 쪽으로 얼마나 움직였는지."""
    prev = bars[i - 1][4] if i else bars[i][1]
    if not prev:
        return 0.0, 0.0
    return bars[i][4] / prev - 1, bars[i][1] / prev - 1


def score_item(it, name):
    """(발행시각, 기본점수, 기사정보) 또는 None. 제목에 종목명이 있어야 함."""
    try:
        t = parsedate_to_datetime(it.get("pubDate")).astimezone(KST)
    except (TypeError, ValueError):
        return None
    title = clean(it.get("title"))
    if not name_in(title, name) or not about_this(title, [name]):
        return None
    url = it.get("originallink") or it.get("link")
    press, major = press_of(url)
    score = (2 if major else 0) + (1 if any(w in title for w in NEWS_WORDS) else 0)
    return t, score, {"t": title, "u": url, "p": press, "tm": t.strftime("%Y-%m-%d %H:%M"), "_nm": name}


def grade_title(title, names, main):
    """기사 제목이 이 종목의 움직임 원인을 설명하는지: ('c' 원인 기사 | 'r' 참고 기사 | None 안 붙임, 방향 일치)
    - 방향은 이 종목 이름 뒤쪽에서 봄 ("메모리값 급등에 애플도 '비상'"의 급등은 메모리값 이야기)
    - "특징주", 장 초반·프리마켓 주가만 말하는 기사는 원인으로 안 침"""
    hits = [(i, len(n)) for n in names if n for i in name_positions(title, n)]
    pos, nm_len = min(hits) if hits else (-1, 0)
    before, after = (title[:pos], title[pos + nm_len:]) if pos >= 0 else ("", title)
    up_a, down_a = any(w in after for w in UP_WORDS), any(w in after for w in DOWN_WORDS)
    up_b, down_b = any(w in before for w in UP_WORDS), any(w in before for w in DOWN_WORDS)
    # 방향이 반대인 기사 탈락 (이름 뒤 방향 말 기준. 둘 다 있으면 '급등 후 급락' 같은 경우라 통과)
    if (main > 0 and down_a and not up_a) or (main < 0 and up_a and not down_a):
        return None, False
    # 이름 뒤에 방향 말이 없으면, 이름 앞의 방향 말은 다른 대상(업종·원자재 등) 이야기일 수 있음
    if up_a or down_a:
        dir_ok = (main > 0 and up_a) or (main < 0 and down_a)
    else:
        dir_ok = pos <= 0 and ((main > 0 and up_b) or (main < 0 and down_b))
    # 이 종목 이름 뒤에 반대 분위기 말만 있으면("…애플도 '비상'") 이 종목 움직임을 설명하지 않음
    bad_mood = any(w in after for w in (NEG_WORDS if main > 0 else POS_WORDS))
    good_mood = any(w in title for w in (POS_WORDS if main > 0 else NEG_WORDS))
    if bad_mood and not any(w in after for w in (POS_WORDS if main > 0 else NEG_WORDS)) and not dir_ok:
        return None, False                       # 오른 날 악재 기사처럼 반대 이야기
    cause = any(w in title for w in CAUSE_WORDS if w not in NOT_CAUSE)
    reason = cause or bool(REASON_RE.search(title)) or good_mood
    price_only = bool(PRICE_ONLY_RE.search(title) or EARLY_PRICE_RE.search(title))
    if reason and (dir_ok or cause) and not (price_only and not cause and not REASON_RE.search(title)):
        return "c", dir_ok
    if dir_ok or reason or "특징주" in title or (main > 0 and up_b) or (main < 0 and down_b):
        return "r", dir_ok
    return None, False


def judge2(cand, date_iso, prev_iso, move, md=None, names=None):
    """이벤트에 맞는 기사면 (점수, 등급), 아니면 None. 등급 'c' 원인 기사, 'r' 참고 기사.
    1) 방향이 반대인 기사 탈락  2) 전날 장 정리 기사 탈락  3) 원인 기사 > 방향 일치 > 당일 > 특징주
    4) 제목의 날짜·등락률이 실제와 다르면 탈락  5) 원인을 짐작할 단서가 없으면 참고 기사로만"""
    t, base, info = cand
    title = info["t"]
    start_t = dt.datetime.fromisoformat(prev_iso + "T15:30:00+09:00")
    end_t = dt.datetime.fromisoformat(date_iso + "T23:59:59+09:00")
    if not (start_t < t <= end_t):
        return None
    chg, gap = move
    main = chg if abs(chg) >= abs(gap) else gap
    names = names or ([info["_nm"]] if info.get("_nm") else [])
    g, dir_ok = grade_title(title, names, main)
    if g is None:
        return None
    same_day = t.date().isoformat() == date_iso
    # 2) 전날(이벤트 전) 나온 장 정리 기사는 전날 이야기
    if not same_day and any(w in title for w in RECAP_WORDS):
        return None
    # 4) 제목 속 날짜·등락률 맞춰보기
    m = MD_RE.search(title)
    if m and (int(m.group(1)), int(m.group(2))) not in (md or {(int(date_iso[5:7]), int(date_iso[8:10]))}):
        return None
    biggest = max(abs(chg), abs(gap), abs(chg - gap)) * 100
    for p in PCT_RE.findall(title):
        if float(p) > biggest + 2.5:          # 실제보다 훨씬 큰 움직임을 말하면 다른 날 기사
            return None
    score = (base + (6 if g == "c" else 0) + (3 if dir_ok else 0) + (2 if same_day else 0)
             + (1 if "특징주" in title else 0))
    return score, g


def judge(cand, date_iso, prev_iso, move, md=None, names=None):
    r = judge2(cand, date_iso, prev_iso, move, md, names)
    return r[0] if r else None


def saved(info, g):
    """저장할 기사 정보: 임시 값(_로 시작) 빼고, 참고 기사면 g='r'."""
    out = {k: v for k, v in info.items() if not k.startswith("_")}
    out.pop("g", None)
    if g == "r":
        out["g"] = "r"
    return out


def pick_for_event(cands, date_iso, prev_iso, move, md=None):
    best = None
    for c in cands:
        r = judge2(c, date_iso, prev_iso, move, md)
        if r is None:
            continue
        sc, g = r
        if best is None or sc > best[0] or (sc == best[0] and c[0] < best[1]):   # 같은 점수면 이른 기사
            best = (sc, c[0], c[2], g)
    return saved(best[2], best[3]) if best else None


def backfill_news(stock, pending):
    """과거 이벤트: 날짜 필터가 없어서 관련도순 검색 결과를 모아 날짜로 걸러요.
    종목당 검색어 4개 × 최대 10쪽을 한 번 모아서 그 종목의 모든 과거 이벤트에 같이 써요."""
    name, cands, seen = stock["name"], [], set()
    for q in (f"{name} 특징주", f"{name} 급등", f"{name} 급락", f"{name} 주가"):
        for page in range(BACKFILL_PAGES):
            items = news_page(q, 1 + page * 100, sort="sim")
            if items is None:
                return False                             # 오늘 상한 도달 → 내일 이어서
            for it in items:
                c = score_item(it, name)
                if c and c[2]["u"] not in seen:
                    seen.add(c[2]["u"])
                    cands.append(c)
            if len(items) < 100:
                break
    if naver_limited():                                  # 검색어당 200건뿐이라 날짜를 넣은 검색도 더함
        for d in pending:
            items = news_page(f"{name} {int(d[5:7])}월 {int(d[8:10])}일", 1, "sim", "backfill", 40)
            if items is None:
                return False
            cands += [c for c in (score_item(it, name) for it in items) if c]
    bars = stock["bars"]
    dates = [b[0] for b in bars]
    for d in pending:
        i = dates.index(d)
        e = stock["events"].setdefault(d, {})
        found = pick_for_event(cands, d, dates[i - 1] if i else d, event_move(bars, i))
        if found:
            e["n"] = found
        else:
            if (e.get("n") or {}).get("g") != "r":   # 다시 찾아도 없으면 참고 기사는 그대로 둠
                e.pop("n", None)                             # 예전 규칙으로 붙은 틀린 기사도 지움
        e["nb"] = MATCH_VER                              # 과거 기사 찾기 시도 완료 (규칙 버전)
    return True


def drop_bad_old_articles(stock):
    """예전 규칙으로 붙은 기사를 새 규칙으로 검사해서 틀린 건 바로 지움 (API 호출 없음). 지운 개수 반환."""
    bars = stock["bars"]
    dates = [b[0] for b in bars]
    dropped = 0
    for d, e in stock.get("events", {}).items():
        n = e.get("n")
        if not n or d not in dates or max(int(e.get("nb") or 0), int(e.get("nc") or 0)) >= MATCH_VER:
            continue
        i = dates.index(d)
        try:
            t = dt.datetime.fromisoformat(n["tm"] + ":00+09:00")
        except (KeyError, ValueError):
            continue
        base = (2 if press_of(n.get("u", ""))[1] else 0) + (1 if any(w in n.get("t", "") for w in NEWS_WORDS) else 0)
        if not name_in(n.get("t", ""), stock["name"]) or judge((t, base, n), d, dates[i - 1] if i else d, event_move(bars, i), names=[stock["name"]]) is None:
            e.pop("n", None)
            dropped += 1
    return dropped


def find_news(name, date_iso, prev_iso, move, md=None):
    """최근 이벤트 기사 1건: 날짜순 검색으로 (전 거래일 15:30, 당일 23:59] 기사를 모아 judge()로 고름."""
    if naver_limited():
        return limited_find(name, date_iso, max(move, key=abs) > 0, lambda it: score_item(it, name),
                            lambda cands: pick_for_event(cands, date_iso, prev_iso, move, md))
    start_t = dt.datetime.fromisoformat(prev_iso + "T15:30:00+09:00")
    cands = []
    for start in range(1, 1000, 100):
        items = news_page(name, start)
        if not items:
            break
        oldest = None
        for it in items:
            c = score_item(it, name)
            try:
                t = parsedate_to_datetime(it.get("pubDate")).astimezone(KST)
                oldest = t if oldest is None or t < oldest else oldest
            except (TypeError, ValueError):
                pass
            if c:
                cands.append(c)
        if oldest is not None and oldest <= start_t:
            break
        if len(items) < 100:
            break
    return pick_for_event(cands, date_iso, prev_iso, move, md)


# ---------------------------------------------------------------- 직접 고정한 기사: 제목 채우기

# ---------------------------------------------------------------- 시장·업종 동반 움직임
# 시장 전체나 같은 업종이 다 같이 움직인 날은 '이 종목만의 이벤트'가 아니므로 따로 표시 (뉴스도 안 찾음)
MARKET_FILE = DATA / "_market.json"
MARKET_DAYS = 300          # 시장 흐름을 계산해 둘 최근 거래일 수
MARKET_BUDGET = 10 * 60    # 한 번 실행에서 과거 시장 흐름 받기에 쓸 최대 시간(초)
MKT_NAME = {"KOSPI": "코스피", "KOSDAQ": "코스닥"}
FALLBACK_MKT = "KOSPI"     # 업종 이유 기사를 못 찾으면 대신 쓸 시장
# DART 업종코드(한국표준산업분류) 앞 두 자리 → 화면에 쓸 업종 이름. 여러 업종이 섞인 도매(46)·지주회사(71)는 제외
SECTOR_NAME = {
    "10": "식품", "11": "음료", "13": "섬유", "14": "의류", "20": "화학", "21": "제약·바이오", "70": "제약·바이오",
    "22": "고무·플라스틱", "23": "시멘트·유리", "24": "철강·금속", "25": "금속가공", "26": "반도체·전자",
    "27": "의료·정밀기기", "28": "전기장비·배터리", "29": "기계", "30": "자동차", "31": "조선·항공·방산",
    "35": "전력·가스", "41": "건설", "42": "건설", "47": "유통", "49": "운송", "50": "해운", "51": "항공",
    "52": "물류", "58": "게임·소프트웨어", "59": "엔터·미디어", "60": "방송", "61": "통신", "62": "IT 서비스",
    "63": "인터넷·플랫폼", "64": "은행·금융지주", "65": "보험", "66": "증권",
}


def load_themes(region):
    """비슷한 사업끼리 직접 나눈 세부 묶음 {코드: 묶음} (data/themes.json)."""
    return load_json(ROOT / "data" / "themes.json", {}).get(region, {})


THEMES = load_themes("kr")


def sector_of(stock):
    """동반 움직임 판정·같은 날 비교에 쓰는 묶음: themes.json이 먼저, 없는 종목만 DART 업종."""
    ind = str((stock.get("info") or {}).get("ind") or "")[:2]
    return THEMES.get(stock.get("code")) or SECTOR_NAME.get(ind)


def market_of_day(rows):
    """그날 전체 종목 시세 → 시장별 시가총액 가중 평균 [등락률, 시가 갭]."""
    acc = {}
    for r in rows:
        if not is_common_stock(r):
            continue
        c, vs, o, cap = to_int(r.get("clpr")), to_int(r.get("vs")), to_int(r.get("mkp")), to_int(r.get("mrktTotAmt"))
        if not c or not cap:
            continue
        prev = c - (vs or 0)
        if prev <= 0:
            continue
        a = acc.setdefault(r.get("mrktCtg"), [0.0, 0.0, 0.0])
        a[0] += cap * (c / prev - 1)
        a[1] += cap * ((o / prev - 1) if o and o > 0 else 0)
        a[2] += cap
    return {m: [round(a[0] / a[2], 5), round(a[1] / a[2], 5)] for m, a in acc.items() if a[2]}


INDEX_FILE = DATA / "_index.json"
KR_INDEX = {"KOSPI": "^KS11", "KOSDAQ": "^KQ11"}    # 화면의 시장 흐름 선(실제 지수)용. 동반 움직임 판정은 _market.json 그대로


def index_extra(s):
    """종목 목록(index.json)에 넣을 마지막 날 정보: 거래량 배수(20일 평균 대비), 시가 갭, 그날 이벤트의 이유.
    화면 왼쪽 '큰 움직임'·'거래량' 메뉴용 (종목 파일을 다 받지 않고도 줄 세우기)."""
    bars = s.get("bars") or []
    if len(bars) < 2:
        return {}
    last, prev = bars[-1], bars[-2]
    vols = [b[5] for b in bars[-21:-1] if b[5]]
    out = {"day": last[0], "gap": round(last[1] / prev[4] - 1, 5) if prev[4] else 0,
           "vr": round(last[5] / (sum(vols) / len(vols)), 2) if vols and last[5] else None}
    e = (s.get("events") or {}).get(last[0])
    if e:
        ev = {}
        if e.get("co"):
            ev["co"] = 1
        n = e.get("n") or {}
        if n.get("t") and n.get("g") != "r":       # 원인 기사만 (참고 기사는 이유가 아니라서 뺌)
            ev["t"] = n["t"]
        if (e.get("d") or {}).get("t"):
            ev["d"] = e["d"]["t"]
        out["ev"] = ev
    if (s.get("adj") or {}).get(last[0]):           # 액면분할 등으로 1주 가격 기준이 바뀐 날
        out.setdefault("ev", {})["adj"] = 1
    return out


def write_days(stocks, path, sector_fn, keep=260, week=10):
    """화면용 날짜별 요약 파일 (_days.json).
    s: 종목마다 이름·업종·날짜별 종가 등락(0.01% 단위) → '같은 날 같은 업종' 표시용
    w: 최근 week거래일의 이벤트 [날짜, 코드, 등락, 갭, 동반여부, 원인 기사 제목, 공시 제목] → '이번 주 정리'용"""
    dates = sorted({b[0] for s in stocks.values() for b in s["bars"]})[-keep:]
    pos = {d: i for i, d in enumerate(dates)}
    recent = set(dates[-week:])
    out = {"d": dates, "s": {}, "w": []}
    missing = [f"{s.get('name')}({code})" for code, s in stocks.items() if code not in THEMES]
    if missing:   # 새로 시가총액 100위에 들어온 종목 등 → data/themes.json에 묶음을 넣어 줘야 함
        warn("묶음 없음(data/themes.json에 추가 필요): " + ", ".join(missing))
    for code, s in stocks.items():
        bars = s["bars"]
        c = [None] * len(dates)
        for i in range(1, len(bars)):
            if bars[i][0] in pos and bars[i - 1][4]:
                c[pos[bars[i][0]]] = round((bars[i][4] / bars[i - 1][4] - 1) * 10000)
        out["s"][code] = {"n": s.get("name"), "k": sector_fn(s) or "", "c": c}
        idx = {b[0]: i for i, b in enumerate(bars)}
        for d in sorted(detect_events(bars) & recent):
            chg, gap = event_move(bars, idx[d])
            e = (s.get("events") or {}).get(d) or {}
            n = e.get("n") or {}
            out["w"].append([d, code, round(chg, 5), round(gap, 5), 1 if e.get("co") else 0,
                             n.get("t") if n.get("g") != "r" else None, (e.get("d") or {}).get("t"),
                             1 if (s.get("adj") or {}).get(d) else 0])
    save_json(path, out)


def update_index():
    """Yahoo에서 실제 코스피·코스닥 지수 종가(최근 2년)를 받아 _index.json에 저장. 실패한 지수는 예전 값 유지."""
    out = load_json(INDEX_FILE, {})
    for mk, sym in KR_INDEX.items():
        try:
            r = SESSION.get("https://query1.finance.yahoo.com/v8/finance/chart/" + sym,
                            params={"range": "2y", "interval": "1d"}, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
            r.raise_for_status()
            res = r.json()["chart"]["result"][0]
            off = res["meta"].get("gmtoffset") or 0
            closes = res["indicators"]["quote"][0]["close"]
            rows = [[dt.datetime.fromtimestamp(ts + off, dt.timezone.utc).date().isoformat(), round(c, 2)]
                    for ts, c in zip(res.get("timestamp") or [], closes) if c]
            if len(rows) > 100:
                out[mk] = rows
        except Exception as e:
            warn(f"지수 {sym}: {e}")
    if out:
        save_json(INDEX_FILE, out)


def update_market(stocks, latest_rows, latest):
    """오늘 것은 이미 받은 전체 시세로 계산, 빠진 과거 날짜는 최근 것부터 시간 예산 안에서 채움."""
    mk = load_json(MARKET_FILE, {})
    days = mk.setdefault("days", {})
    days[latest.isoformat()] = market_of_day(latest_rows)
    dates = sorted({b[0] for s in stocks.values() for b in s["bars"]})[-MARKET_DAYS:]
    need = [d for d in reversed(dates) if d not in days]
    t0, done = time.monotonic(), 0
    for d in need:
        if time_up() or time.monotonic() - t0 > MARKET_BUDGET:
            break
        try:
            days[d] = market_of_day(price_all(basDt=d.replace("-", "")))
            done += 1
        except Exception as e:
            warn(f"시장 흐름 {d}: {e}")
            break
    keep = set(dates)
    mk["days"] = {d: v for d, v in sorted(days.items()) if d in keep}
    left = len(need) - done
    if need:
        log(f"🌐 과거 시장 흐름 {done}일 받음" + (f", {left}일은 다음 실행 때" if left else ""))
    save_json(MARKET_FILE, mk)
    return mk["days"]


def _move_word(r, gap):
    return ("갭상승" if r > 0 else "갭하락") if gap else ("상승" if r > 0 else "하락")


def co_move(chg, gap, vr, ref_c, ref_g, strong_c, strong_g):
    """기준(시장/업종) 움직임으로 설명되는 날이면 ('c' 또는 'g', 기준값) 아니면 None."""
    if abs(ref_c) < strong_c and abs(ref_g) < strong_g:
        return None                                   # 기준이 별로 안 움직임
    if abs(chg - ref_c) >= 0.04 or abs(gap - ref_g) >= 0.025:
        return None                                   # 기준을 빼고도 크게 움직임 → 이 종목만의 일
    by_chg, by_gap = abs(chg) >= 0.05, abs(gap) >= 0.03
    if by_chg and chg * ref_c > 0:
        return ("c", ref_c)
    if by_gap and gap * ref_g > 0:
        return ("g", ref_g)
    if not by_chg and not by_gap:                      # 거래량만 급증한 날
        return ("v", ref_c) if abs(ref_c) >= strong_c else None
    return None


def mark_co_moves(stocks, market):
    """이벤트마다 시장·업종 동반 여부를 판단해 events[d]['co']에 한 줄 요약 저장."""
    groups = {}
    for code, s in stocks.items():
        sec = sector_of(s)
        if sec:
            groups.setdefault(sec, []).append(code)
    moves = {code: {s["bars"][i][0]: event_move(s["bars"], i) for i in range(1, len(s["bars"]))}
             for code, s in stocks.items()}
    total = 0
    for code, s in stocks.items():
        bars = s["bars"]
        dates = [b[0] for b in bars]
        sec = sector_of(s)
        peers = [p for p in groups.get(sec, []) if p != code]
        for d in detect_events(bars):
            i = dates.index(d)
            chg, gap = event_move(bars, i)
            win = [b[5] for b in bars[max(0, i - 20):i]]
            vr = bars[i][5] / (sum(win) / len(win)) if win and sum(win) else 0
            text, ck = None, None
            m = (market.get(d) or {}).get(s.get("market"))
            if m:
                hit = co_move(chg, gap, vr, m[0], m[1], 0.02, 0.015)
                if hit:
                    who = MKT_NAME.get(s.get("market"), s.get("market"))
                    k, r = hit
                    ck = why_key(d, s.get("market"), k, r)
                    text = (f"{who} {abs(r) * 100:.1f}% {'상승' if r > 0 else '하락'}한 날 거래량 동반 급증" if k == "v"
                            else f"{who} {'시초가 ' if k == 'g' else ''}{abs(r) * 100:.1f}% 동반 {_move_word(r, k == 'g')}")
            if not text and len(peers) >= 2:
                pm = [moves[p][d] for p in peers if d in moves[p]]
                if len(pm) >= 2:
                    pc = sorted(x[0] for x in pm)[len(pm) // 2]
                    pg = sorted(x[1] for x in pm)[len(pm) // 2]
                    hit = co_move(chg, gap, vr, pc, pg, 0.03, 0.02)
                    if hit:
                        k, r = hit
                        ck = why_key(d, sec, k, r)
                        names = [stocks[p]["name"] for p, x in zip([p for p in peers if d in moves[p]], pm)
                                 if (x[1] if k == "g" else x[0]) * r > 0][:2]
                        tail = f" ({'·'.join(names)} 등)" if names else ""
                        text = (f"{sec} 관련주 평균 {abs(r) * 100:.1f}% {'상승' if r > 0 else '하락'}한 날 거래량 동반 급증{tail}" if k == "v"
                                else f"{sec} 관련주 {'시초가 ' if k == 'g' else ''}평균 {abs(r) * 100:.1f}% 동반 {_move_word(r, k == 'g')}{tail}")
            e = s["events"].get(d)
            if text:
                s["events"].setdefault(d, {}).update({"co": text, "ck": ck})
                total += 1
            elif e:
                for f in ("co", "ck", "cw"):
                    e.pop(f, None)
    return total


def own_events(stock):
    """시장·업종 동반을 뺀, 이 종목만의 이벤트 날짜."""
    return {d for d in detect_events(stock["bars"]) if not stock["events"].get(d, {}).get("co")}



# ---------------------------------------------------------------- 동반 움직임의 이유 기사 (시장·업종 시황)
WHY_FILE = DATA / "_why.json"
WHY_VER = 1
REASON_MAX_CALLS = 1500    # 하루 상한 (날짜당 3~4회)
REASON_CALLS = 0
SECTOR_KW = {   # 업종 → (검색어, 제목에서 찾을 말들...)
    "반도체·전자": ("반도체", "반도체"), "전기장비·배터리": ("2차전지", "2차전지", "이차전지", "배터리", "전력기기", "전선"),
    "제약·바이오": ("제약바이오", "바이오", "제약"), "자동차": ("자동차주", "자동차", "완성차"),
    "조선·항공·방산": ("조선 방산", "조선", "방산"), "은행·금융지주": ("은행주", "은행", "금융지주", "금융주"),
    "증권": ("증권주", "증권"), "보험": ("보험주", "보험"), "화학": ("화학주", "화학", "석유화학"),
    "철강·금속": ("철강주", "철강", "비철"), "건설": ("건설주", "건설"), "게임·소프트웨어": ("게임주", "게임"),
    "엔터·미디어": ("엔터주", "엔터"), "인터넷·플랫폼": ("인터넷 플랫폼", "플랫폼", "인터넷"), "통신": ("통신주", "통신"),
    "전력·가스": ("유틸리티", "전력", "가스", "한전", "유틸리티"), "해운": ("해운주", "해운"), "항공": ("항공주", "항공"),
    "유통": ("유통주", "유통"), "식품": ("음식료", "음식료", "식품"),
    # 세부 묶음(data/themes.json)용. 동반 판정은 같은 묶음이 3종목 이상일 때만 하므로 작은 묶음은 없어도 됨
    "반도체": ("반도체주", "반도체"), "반도체 장비·부품": ("반도체주", "소부장", "반도체", "기판", "MLCC"),
    "전력기기·원전": ("원전주", "전력기기", "전력주", "전력 인프라", "원전", "전선"),
    "2차전지": ("2차전지", "2차전지", "이차전지", "배터리"), "정유·화학": ("정유 화학", "정유", "화학"),
    "방산·우주": ("방산주", "방산", "우주항공"), "조선": ("조선주", "조선"),
    "핀테크·카드": ("핀테크", "핀테크", "카드주", "스테이블코인", "인터넷은행"),
    "IT 서비스": ("IT서비스", "IT서비스", "IT 서비스", "시스템통합"), "철강·소재": ("철강주", "철강", "비철"),
    "음식료·생활": ("음식료", "음식료", "식품", "소비재"), "지주회사": ("지주사", "지주사", "지주회사"),
}
WHY_UP = ("상승", "급등", "강세", "반등", "올라", "오른", "폭등", "랠리", "훈풍", "회복", "돌파", "최고", "↑", "껑충", "날아")
WHY_DN = ("하락", "급락", "약세", "내려", "내린", "폭락", "추락", "쇼크", "충격", "공포", "↓", "털썩", "무너", "와르르", "흔들", "검은")
WHY_SKIP = re.compile(r"중국|日 증시|일본 증시|美 증시|미국 증시|뉴욕|유럽|야간선물|선물|모닝|브리핑|\[AI|해외 증시")
WHY_WEAK = re.compile(r"전망|프리뷰|투자전략|데이터랩|오늘의 증시|주요 종목|ETF|종목은\?|수익률|어제장|내일|새벽배송|장전|\?|될까|할까|반등하나|TOP|상승주|하락주|순위|주가[,\s]+\d|팟캐스트|채권|체감경기")
WHY_CAUSE = re.compile(r"(에|여파|속|우려|기대|덕|탓|발|영향|충격|쇼크|공포|훈풍)[\s,…·.]")


def reason_page(query, start=1, sort="sim"):
    global REASON_CALLS, NAVER_USED
    if naver_limited():
        return limited_items(query, start, 100, "reason")
    if REASON_CALLS >= REASON_MAX_CALLS:
        return None
    REASON_CALLS += 1
    NAVER_USED += 1
    r = http_get(NEWS_URL, params={"query": query, "display": 100, "start": start, "sort": sort},
                 headers={"X-NCP-APIGW-API-KEY-ID": NAVER_ID, "X-NCP-APIGW-API-KEY": NAVER_SECRET})
    if r.status_code != 200:
        raise RuntimeError(f"뉴스 API HTTP {r.status_code}: {r.text[:200]}")
    return r.json().get("items", [])


def why_key(d, who, kind, r):
    return f"{d}|{who}|{'g' if kind == 'g' else 'c'}|{'+' if r > 0 else '-'}"


def pick_reason(items, d, words, up, gap, bonus=0):
    best = None
    for it in items:
        try:
            t = parsedate_to_datetime(it.get("pubDate")).astimezone(KST)
        except (TypeError, ValueError):
            continue
        title = clean(it.get("title"))
        if t.date().isoformat() != d or not any(w in title for w in words) or WHY_SKIP.search(title):
            continue
        if not any(w in title for w in (WHY_UP if up else WHY_DN)):
            continue
        sc = (2 if WHY_CAUSE.search(title) else 0) - (3 if WHY_WEAK.search(title) else 0)
        if any(w in title for w in (WHY_DN if up else WHY_UP)):
            sc -= 2                                       # 반대 방향 말도 섞인 제목은 뒤로
        if gap and re.search("출발|개장|갭", title):
            sc += 2
        if not gap and "마감" in title:
            sc += 2
        url = it.get("originallink") or it.get("link")
        press, major = press_of(url)
        sc += (1 if major else 0) + bonus
        when = t.timestamp() if gap else -t.timestamp()    # 갭은 이른 기사, 등락은 늦은(마감) 기사 우선
        cand = (sc, -when, {"t": title, "u": url, "p": press, "tm": t.strftime("%Y-%m-%d %H:%M")})
        if best is None or cand[:2] > best[:2]:
            best = cand
    return best[2] if best and best[0] >= 1 else None


_GAP_FEED = {}


def gap_feed(name, up):
    """'코스피 갭상승' 같은 드문 검색어는 최신순으로 몇 쪽만 넘겨도 몇 년 치가 나와서 한 번만 받아 둠."""
    key = (name, up)
    if key not in _GAP_FEED:
        items = []
        for st in (1, 101, 201, 301):
            page = reason_page(f"{name} {'갭상승' if up else '갭하락'}", st, "date")
            if not page:
                break
            items += page
        _GAP_FEED[key] = items
    return _GAP_FEED[key]


def find_reason(key):
    """이유 기사 dict, 못 찾으면 None, 오늘 호출 상한이면 False."""
    d, who, kind, sign = key.split("|")
    up, gap = sign == "+", kind == "g"
    m, dd = int(d[5:7]), int(d[8:10])
    word = "상승" if up else "하락"
    if who in MKT_NAME:
        name = MKT_NAME[who]
        words = (name,)
        queries = [f"{m}월 {dd}일 {name}", f"{m}월 {dd}일 {name} {'출발' if gap else '마감'}",
                   f"{name} {word} {'출발' if gap else '마감'} {m}월 {dd}일"]
        items = list(gap_feed(name, up)) if gap else []
    else:
        kw = SECTOR_KW.get(who)
        if not kw:
            return None
        words = kw[1:]
        queries = [f"{m}월 {dd}일 {kw[0]}", f"{kw[0]} {word} {m}월 {dd}일"]
        items = []
    for qy in queries:
        page = reason_page(qy)
        if page is None:
            return False
        items += page
    return pick_reason(items, d, words, up, gap, 0 if who in MKT_NAME else 1)   # 업종 기사는 마감 시황 형식이 드물어서 +1


def attach_reasons(stocks):
    """동반 이벤트의 이유 기사: 날짜·시장(업종)별로 한 번만 찾아서 모든 종목이 같이 씀. 남은 건수 반환."""
    why = load_json(WHY_FILE, {})
    keys = sorted({e["ck"] for s in stocks.values() for e in s["events"].values() if e.get("ck")}, reverse=True)
    todo = [k for k in keys if k not in why or (why[k].get("none") and why[k].get("v", 0) < WHY_VER)
            or WHY_WEAK.search(why[k].get("t", ""))]    # 약한 기사로 골라 둔 건 다시 찾기
    done = 0
    if todo and NAVER_ID and NAVER_SECRET:
        log(f"🧭 동반 움직임 이유 기사 찾기: {len(todo)}건")
        for k in todo:
            if time_up():
                break
            try:
                found = find_reason(k)
                if found is None and k.split("|")[1] not in MKT_NAME:
                    # 업종 기사가 없으면 같은 날 같은 방향의 시장 시황 기사로 대신 (업종이 시장 따라 움직인 경우가 많음)
                    d, _, kind, sign = k.split("|")
                    mkey = f"{d}|{FALLBACK_MKT}|{kind}|{sign}"
                    if mkey not in why:
                        why[mkey] = find_reason(mkey) or {"none": 1, "v": WHY_VER}
                    found = why[mkey] if why[mkey] and not why[mkey].get("none") else None
            except Exception as err:
                warn(f"이유 기사 {k}: {err}")
                break
            if found is False:
                break
            why[k] = found or {"none": 1, "v": WHY_VER}
            done += 1
        log(f"   {done}건 확인, 호출 {REASON_CALLS}회" + (" (나머지는 다음 실행 때)" if done < len(todo) else ""))
    keep = set(keys)
    why = {k: v for k, v in why.items() if k in keep}
    save_json(WHY_FILE, why)
    for s in stocks.values():
        for e in s["events"].values():
            w = why.get(e.get("ck") or "")
            if w and not w.get("none"):
                e["cw"] = w
            else:
                e.pop("cw", None)
    return len(todo) - done


def fill_pin_titles(limit=50):
    pins = load_json(PINS_FILE, {})
    done = 0
    for code, days in pins.items():
        for d, p in days.items():
            if done >= limit:
                break
            if not isinstance(p, dict) or not p.get("u"):
                continue
            if not p.get("p"):
                p["p"] = press_of(p["u"])[0]
                done += 1
            if p.get("t") or p.get("tf", 0) >= 3:
                continue
            done += 1
            try:
                r = SESSION.get(p["u"], timeout=15, headers={"User-Agent": "Mozilla/5.0 (compatible; candlenote/1.0)"})
                if not r.encoding or r.encoding.lower() == "iso-8859-1":
                    r.encoding = r.apparent_encoding
                text = r.text[:300000]
                m = (re.search(r'<meta[^>]+property=["\']og:title["\'][^>]*content=["\']([^"\']+)', text, re.I)
                     or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*property=["\']og:title', text, re.I)
                     or re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S))
                title = clean(m.group(1))[:200] if m else ""
                if title:
                    p["t"] = title
                else:
                    p["tf"] = p.get("tf", 0) + 1
            except Exception:
                p["tf"] = p.get("tf", 0) + 1
    if done:
        save_json(PINS_FILE, pins)
        log(f"📌 고정한 기사 {done}건 정리")


# ---------------------------------------------------------------- main
def main():
    missing = [k for k, v in (("DATA_GO_KR_KEY", KEY_PRICE), ("DART_API_KEY", KEY_DART),
                              ("NAVER_CLIENT_ID", NAVER_ID), ("NAVER_CLIENT_SECRET", NAVER_SECRET)) if not v]
    if "DATA_GO_KR_KEY" in missing:
        log("❌ DATA_GO_KR_KEY가 없어요. GitHub 저장소 Settings → Secrets and variables → Actions에 넣어 주세요.")
        sys.exit(1)
    if missing:
        warn("다음 키가 없어서 해당 부분은 건너뛰어요: " + ", ".join(missing))

    try:
        fill_pin_titles()
    except Exception as e:
        warn(f"고정 기사 제목: {e}")

    meta = load_json(DATA / "_meta.json", {})
    load_naver_used(meta)
    notes = load_json(NOTES_FILE, {})

    # 1) 최근 거래일 전체 시세 → 상위 종목
    latest = latest_trading_day()
    log(f"📅 최근 거래일: {latest}")
    meta.setdefault("news_since", latest.isoformat())   # 처음 실행한 날의 데이터부터 기사 연결
    all_rows = price_all(basDt=ymd(latest))
    log(f"   전체 종목 {len(all_rows)}개")
    rows = {code_of(r): r for r in all_rows if is_common_stock(r)}
    ranked = sorted(rows.values(), key=lambda r: to_int(r.get("mrktTotAmt")) or 0, reverse=True)
    top = [code_of(r) for r in ranked[:TOP_N]]
    tracked = list(top)
    for f in DATA.glob("[0-9A-Z]*.json"):
        code = f.stem
        if code in tracked or code not in rows:
            continue
        old = load_json(f, {})
        if days_since(old.get("last_top")) <= KEEP_DROPPED_DAYS:
            tracked.append(code)
    log(f"   상위 {len(top)}개 + 유지 {len(tracked) - len(top)}개 갱신")

    # 2) 종목별 일봉 갱신
    stocks = {}
    skipped_hist = 0
    for n, code in enumerate(tracked, 1):
        row = rows[code]
        path = DATA / f"{code}.json"
        s = load_json(path, {})
        bars = {b[0]: b for b in s.get("bars", [])}
        last_date = max(bars) if bars else None
        try:
            if time_up():
                skipped_hist += 1
            elif len(bars) < 200:
                log(f"   [{n}/{len(tracked)}] {row['itmsNm']} 과거 시세 수집")
                for b in fetch_history(code, latest - dt.timedelta(days=BACKFILL_DAYS), latest):
                    bars[b[0]] = b
            elif last_date and next_weekday(dt.date.fromisoformat(last_date)) < latest:   # 빠진 날 채우기
                for b in fetch_history(code, dt.date.fromisoformat(last_date) + dt.timedelta(days=1), latest):
                    bars[b[0]] = b
        except Exception as e:
            warn(f"{row['itmsNm']} 과거 시세: {e}")
        b = row_to_bar(row)
        bars[b[0]] = b
        blist = [bars[k] for k in sorted(bars)]
        try:
            find_adjust(code, s, blist, row, s.get("shares"))
        except Exception as e:
            warn(f"{row['itmsNm']} 주가 기준 조정 확인: {e}")
        apply_adjust(s, blist)
        s.update({
            "code": code, "name": row.get("itmsNm"), "market": row.get("mrktCtg"),
            "shares": to_int(row.get("lstgStCnt")), "isin": row.get("isinCd"),
            "bars": blist[-KEEP_BARS:],
        })
        if code in top:
            s["last_top"] = TODAY.isoformat()
        s.setdefault("events", {})
        stocks[code] = s
    if skipped_hist:
        warn(f"시간이 부족해서 {skipped_hist}종목의 과거 시세는 다음 실행 때 이어서 받아요.")
    log("   일봉 갱신 끝")

    # 2-2) 시장 전체 흐름 (코스피·코스닥 평균 등락)
    try:
        market = update_market(stocks, all_rows, latest)
    except Exception as e:
        warn(f"시장 흐름: {e}")
        market = load_json(MARKET_FILE, {}).get("days", {})
    update_index()

    # 3) DART: 재무·배당·기업정보·공시
    if KEY_DART and time_up():
        warn("시간이 부족해서 DART 재무·공시는 다음 실행 때 받아요.")
    elif KEY_DART:
        try:
            corp_map = dart_corp_codes()
        except Exception as e:
            warn(f"DART 고유번호: {e}")
            corp_map = {}
        for code, s in stocks.items():
            if code in corp_map:
                s["corp"] = corp_map[code]
        need_fin = [s["corp"] for s in stocks.values() if s.get("corp") and (days_since(s.get("fin_at")) >= FIN_REFRESH_DAYS or int(s.get("fin_ver") or 0) < FIN_VER)]
        if need_fin:
            log(f"📊 재무 갱신 {len(need_fin)}개")
            fin = collect_financials(need_fin)
            for s in stocks.values():
                c = s.get("corp")
                if c in need_fin:
                    if c in fin:
                        s["fin"] = fin[c]
                    s["fin_at"] = TODAY.isoformat()
                    s["fin_ver"] = FIN_VER
                    try:
                        div = collect_dividend(c)
                        if div is not None:
                            s["div"] = div
                    except Exception as e:
                        warn(f"{s['name']} 배당: {e}")
        for s in stocks.values():
            c = s.get("corp")
            if time_up():
                break
            if c and (days_since(s.get("info_at")) >= INFO_REFRESH_DAYS or "ind" not in (s.get("info") or {})):
                try:
                    info = collect_company(c)
                    if info:
                        s["info"] = info
                    s["info_at"] = TODAY.isoformat()
                except Exception as e:
                    warn(f"{s['name']} 기업정보: {e}")
        # 공시: 아직 확인 안 한 이벤트 날짜만
        log("📑 이벤트 날 공시 확인")
        for s in stocks.values():
            c = s.get("corp")
            if time_up():
                warn("시간이 부족해서 나머지 공시는 다음 실행 때 확인해요.")
                break
            if not c:
                continue
            dates = [b[0] for b in s["bars"]]
            ev = sorted(d for d in detect_events(s["bars"]) if not s["events"].get(d, {}).get("dc"))
            if not ev:
                continue
            first_idx = max(0, dates.index(ev[0]) - 1)
            try:
                discs = collect_disclosures(c, dt.date.fromisoformat(dates[first_idx]), latest)
            except Exception as e:
                warn(f"{s['name']} 공시: {e}")
                continue
            for d in ev:
                i = dates.index(d)
                e = s["events"].setdefault(d, {})
                e["d"] = best_disclosure(discs, d, dates[i - 1] if i else d)
                e["dc"] = 1

    # 3-2) 시장·업종과 같이 움직인 날 표시
    co = mark_co_moves(stocks, market)
    log(f"🌊 시장·업종 동반 움직임으로 분류한 이벤트 {co}건")
    meta["co_events"] = co

    # 4) 뉴스: 연결한 날 이후, 최근 며칠 이벤트만 (시장·업종 동반 날은 제외)
    dropped = sum(drop_bad_old_articles(s) + drop_other_company(s) for s in stocks.values())
    if dropped:
        log(f"🧹 새 기준에 안 맞는 예전 기사 {dropped}건 지움")

    if NAVER_ID and NAVER_SECRET and time_up():
        warn("시간이 부족해서 뉴스는 다음 실행 때 찾아요.")
    elif NAVER_ID and NAVER_SECRET:
        log("📰 이벤트 날 뉴스 찾기")
        for s in stocks.values():
            dates = [b[0] for b in s["bars"]]
            for d in sorted(own_events(s)):
                e = s["events"].setdefault(d, {})
                if int(e.get("nc") or 0) >= MATCH_VER or d < meta["news_since"] or days_since(d) > NEWS_LOOKBACK_DAYS:
                    continue
                if news_full():
                    warn("오늘 뉴스 호출 상한에 도달해서 나머지는 내일 이어서 찾아요.")
                    break
                i = dates.index(d)
                try:
                    found = find_news(s["name"], d, dates[i - 1] if i else d, event_move(s["bars"], i))
                    if found:
                        e["n"] = found
                    else:
                        if (e.get("n") or {}).get("g") != "r":   # 다시 찾아도 없으면 참고 기사는 그대로 둠
                            e.pop("n", None)
                    e["nc"] = MATCH_VER
                except Exception as err:
                    warn(f"{s['name']} 뉴스: {err}")
        log(f"   뉴스 API 호출 {NEWS_CALLS}회")

        # 4-2) 과거 이벤트 기사 채우기: 하루 상한만큼씩 매일 이어서
        todo = []
        def ver(e, k):
            return int(e.get(k) or 0)

        for s in stocks.values():
            pend = []
            for d in sorted(own_events(s)):
                e = s["events"].get(d, {})
                if ver(e, "nb") >= MATCH_VER:                          # 새 규칙으로 이미 찾아봄
                    continue
                if e.get("n") and ver(e, "nc") >= MATCH_VER:           # 최근 기사 검색으로 이미 찾음
                    continue
                if d < meta["news_since"] or ver(e, "nc") >= MATCH_VER or days_since(d) > NEWS_LOOKBACK_DAYS:
                    pend.append(d)
            if pend:
                todo.append((s, pend))
        if todo:
            log(f"🗂️  과거 이벤트 기사 채우기: {len(todo)}종목 남음")
            done = 0
            for s, pend in todo:
                if time_up():
                    break
                try:
                    if not backfill_news(s, pend):
                        break
                    done += 1
                except Exception as err:
                    warn(f"{s['name']} 과거 기사: {err}")
            log(f"   {done}종목 완료, 호출 {BACKFILL_CALLS}회" + (" (나머지는 내일 이어서)" if done < len(todo) else ""))
        meta["backfill_left"] = len(todo) - (done if todo else 0)

    # 4-3) 동반 움직임 이유 기사 (시장·업종 시황)
    try:
        meta["why_left"] = attach_reasons(stocks)
    except Exception as err:
        warn(f"이유 기사: {err}")

    # 5) 저장
    index = []
    for code, s in stocks.items():
        if code in notes:
            s["notes"] = notes[code]
        else:
            s.pop("notes", None)
        valid = {b[0] for b in s["bars"]}
        s["events"] = {d: e for d, e in s["events"].items() if d in valid}
        save_json(DATA / f"{code}.json", s)
        last, prev = s["bars"][-1], (s["bars"][-2] if len(s["bars"]) > 1 else s["bars"][-1])
        if code in top:
            index.append({"code": code, "name": s["name"], "market": s["market"], "close": last[4],
                          "chg": round(last[4] / prev[4] - 1, 5) if prev[4] else 0,
                          "cap": last[4] * (s.get("shares") or 0), **index_extra(s)})
    index.sort(key=lambda x: -x["cap"])
    try:
        write_days(stocks, DATA / "_days.json", sector_of)
    except Exception as err:
        warn(f"날짜별 요약: {err}")
    meta.update({"updated": latest.isoformat(), "generated_at": dt.datetime.now(KST).isoformat(timespec="minutes"),
                 "count": len(index), "warnings": WARNINGS[-20:], "naver": naver_used_meta()})
    save_json(DATA / "_meta.json", meta)
    save_json(DATA / "index.json", {"updated": latest.isoformat(), "news_since": meta["news_since"], "stocks": index})
    log(f"✅ 완료: {len(index)}종목, 경고 {len(WARNINGS)}건")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        log("❌ " + str(e))
        sys.exit(1)
