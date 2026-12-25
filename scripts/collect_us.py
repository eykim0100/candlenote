"""캔들노트 해외(미국) 데이터 수집기

매일 GitHub Actions에서 국내 수집과 따로 실행돼요.
- 시세·지수·환율: Yahoo Finance 차트 (키 없음, 비공식 공개 주소)
- 주식 수·시가총액: Finnhub (FINNHUB_API_KEY, 없으면 SEC 값으로 대신)
- 재무·공시(8-K 등)·업종: SEC EDGAR (키 없음)
- 뉴스: NAVER API HUB 뉴스 검색 (한국어 기사, 국내와 같은 규칙으로 고름)

이벤트 판정·기사 고르기·동반 움직임은 국내 수집기(collect_kr.py)의 함수를 그대로 써요.
결과는 data/us/ 폴더에 저장돼요.
"""
import datetime as dt
import os
import sys
import time
from email.utils import parsedate_to_datetime

os.environ.setdefault("TIME_BUDGET_MIN", "40")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect_kr as K  # noqa: E402

DATA = K.ROOT / "data" / "us"
FINNHUB_KEY = os.environ.get("FINNHUB_API_KEY", "").strip()
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/"
SEC_UA = {"User-Agent": "candlenote-collector research@example.com"}
FIN_REFRESH_DAYS = 7
FIN_VER = 2      # 재무 읽는 규칙 버전 (올리면 다음 실행 때 바로 다시 받음)
# 순이익 태그: 회사마다 달라서 앞에서부터 있는 것을 씀 (기간마다 따로)
#   NetIncomeLoss → 보통주 귀속 순이익(부킹·캐터필러) → 비지배지분 포함 순이익(브로드컴·마스터카드)
NI_TAGS = ("NetIncomeLoss", "NetIncomeLossAvailableToCommonStockholdersBasic", "ProfitLoss")
PROFILE_REFRESH_DAYS = 30
K.BACKFILL_MAX_CALLS = 3000          # 국내 5,000 + 해외 3,000 (+ 최근 400씩, 이유 1,500씩) → 하루 약 11,800회
K.LIMIT_CAPS = {"news": 600, "backfill": 700, "reason": 600}   # 2027-01-25부터 (국내 2,900 + 해외 1,900)
K.WHY_FILE = DATA / "_why.json"
K.FALLBACK_MKT = "NYSE"
K.MKT_NAME = {"NASDAQ": "나스닥", "NYSE": "S&P500"}
INDEX_OF = {"NASDAQ": "^IXIC", "NYSE": "^GSPC"}     # 종목이 상장된 거래소 → 비교할 지수
log, warn, load_json, save_json, time_up = K.log, K.warn, K.load_json, K.save_json, K.time_up

# 미국 대형주 + 국내 투자자가 많이 보는 종목. (티커, 화면 이름, 기사에서 찾을 다른 이름들...)
UNIVERSE = [
    ("AAPL", "애플"), ("MSFT", "마이크로소프트"), ("NVDA", "엔비디아"), ("GOOGL", "알파벳", "구글"),
    ("AMZN", "아마존"), ("META", "메타", "메타플랫폼스"), ("AVGO", "브로드컴"), ("TSLA", "테슬라"),
    ("BRK-B", "버크셔해서웨이", "버크셔 해서웨이", "버크셔"), ("LLY", "일라이릴리", "일라이 릴리"), ("JPM", "JP모건", "JP모간"),
    ("V", "비자"), ("WMT", "월마트"), ("ORCL", "오라클"), ("MA", "마스터카드"), ("XOM", "엑슨모빌"),
    ("UNH", "유나이티드헬스", "유나이티드헬스그룹"), ("NFLX", "넷플릭스"), ("COST", "코스트코"),
    ("JNJ", "존슨앤드존슨", "존슨앤존슨", "J&J"), ("HD", "홈디포"), ("PG", "P&G", "프록터앤드갬블"), ("ABBV", "애브비"),
    ("BAC", "뱅크오브아메리카", "뱅크 오브 아메리카", "BofA"), ("PLTR", "팔란티어"), ("KO", "코카콜라"), ("AMD", "AMD"),
    ("CRM", "세일즈포스"), ("CVX", "셰브론"), ("CSCO", "시스코"), ("TMUS", "T모바일"), ("WFC", "웰스파고"),
    ("PM", "필립모리스"), ("MRK", "머크"), ("IBM", "IBM"), ("GE", "GE에어로스페이스"), ("ABT", "애보트"),
    ("MCD", "맥도날드"), ("PEP", "펩시코"), ("ISRG", "인튜이티브서지컬", "인튜이티브 서지컬"), ("GS", "골드만삭스"),
    ("TMO", "써모피셔"), ("INTU", "인튜이트"), ("DIS", "디즈니", "월트디즈니"), ("MS", "모건스탠리"),
    ("AXP", "아메리칸익스프레스", "아멕스"), ("QCOM", "퀄컴"), ("NOW", "서비스나우"), ("T", "AT&T"), ("VZ", "버라이즌"),
    ("CAT", "캐터필러"), ("UBER", "우버"), ("TXN", "텍사스인스트루먼트", "텍사스 인스트루먼트"), ("BKNG", "부킹홀딩스"),
    ("RTX", "RTX", "레이시온"), ("AMGN", "암젠"), ("PFE", "화이자"), ("BX", "블랙스톤"), ("ADBE", "어도비"),
    ("MU", "마이크론"), ("AMAT", "어플라이드머티리얼즈", "어플라이드 머티리얼즈"), ("LRCX", "램리서치"), ("KLAC", "KLA"),
    ("INTC", "인텔"), ("ANET", "아리스타네트웍스", "아리스타"), ("PANW", "팔로알토네트웍스", "팔로알토"),
    ("CRWD", "크라우드스트라이크"), ("SCHW", "찰스슈왑", "찰스 슈왑"), ("BA", "보잉"), ("LMT", "록히드마틴"),
    ("HON", "하니웰"), ("DE", "디어앤컴퍼니", "존디어"), ("NEE", "넥스트에라에너지", "넥스트에라"), ("UNP", "유니온퍼시픽"),
    ("LOW", "로우스"), ("NKE", "나이키"), ("SBUX", "스타벅스"), ("C", "씨티그룹", "씨티"), ("BLK", "블랙록"),
    ("GILD", "길리어드"), ("VRTX", "버텍스"), ("ACN", "액센츄어"), ("LIN", "린데"), ("SPGI", "S&P글로벌"),
    ("APP", "앱러빈"), ("MSTR", "스트래티지", "마이크로스트래티지"), ("COIN", "코인베이스"), ("HOOD", "로빈후드"),
    ("SNOW", "스노우플레이크"), ("DELL", "델테크놀로지스", "델 테크놀로지스"), ("SMCI", "슈퍼마이크로컴퓨터", "슈퍼마이크로"),
    ("MRVL", "마벨", "마벨테크놀로지"), ("ABNB", "에어비앤비"), ("PYPL", "페이팔"), ("CEG", "컨스텔레이션에너지"),
    ("VST", "비스트라"), ("GEV", "GE버노바"), ("ETN", "이튼"), ("IONQ", "아이온큐"), ("RKLB", "로켓랩"),
    ("OKLO", "오클로"), ("SOFI", "소파이"), ("RIVN", "리비안"), ("LULU", "룰루레몬"),
]
NAMES = {u[0]: u[1:] for u in UNIVERSE}

# SEC 업종코드(SIC) → 화면·동반 판정에 쓸 업종 이름
SIC_RANGES = [
    ((3674, 3674), "반도체"), ((3570, 3579), "컴퓨터·하드웨어"), ((3661, 3669), "통신장비"),
    ((7370, 7379), "소프트웨어·인터넷"), ((2833, 2836), "제약·바이오"), ((8731, 8731), "제약·바이오"),
    ((3841, 3851), "의료기기"), ((8000, 8099), "헬스케어 서비스"), ((6324, 6324), "헬스케어 서비스"),
    ((6020, 6029), "은행"), ((6200, 6299), "증권·자산운용"), ((6141, 6199), "카드·결제"), ((6300, 6411), "보험"),
    ((1300, 1399), "에너지"), ((2900, 2999), "에너지"), ((4900, 4991), "전력·유틸리티"),
    ((3711, 3716), "자동차"), ((3720, 3729), "항공·방산"), ((3760, 3769), "항공·방산"), ((3812, 3812), "항공·방산"),
    ((5200, 5999), "유통·소매"), ((5812, 5812), "외식"), ((2000, 2099), "음식료"), ((2100, 2199), "담배"),
    ((4810, 4899), "통신·미디어"), ((7810, 7819), "통신·미디어"), ((3500, 3569), "기계·산업재"), ((3600, 3629), "전기장비"),
    ((4000, 4799), "운송"), ((2800, 2829), "화학"), ((7000, 7099), "여행·숙박"),
]
# SIC가 너무 넓거나 엉뚱한 종목은 직접 지정
SECTOR_OVERRIDE = {
    "AMAT": "반도체", "LRCX": "반도체", "KLAC": "반도체", "V": "카드·결제", "MA": "카드·결제", "PYPL": "카드·결제",
    "AXP": "카드·결제", "UBER": "소프트웨어·인터넷", "ABNB": "소프트웨어·인터넷", "NFLX": "통신·미디어", "DIS": "통신·미디어",
    "ACN": "소프트웨어·인터넷", "TMO": "의료기기", "NKE": "의류", "LULU": "의류", "PG": "생활용품",
    "SPGI": "증권·자산운용", "ETN": "전기장비", "GEV": "전기장비", "MSTR": "소프트웨어·인터넷", "COIN": "증권·자산운용",
}
K.SECTOR_KW.update({   # 업종 이유 기사 검색어 (한국 기사 기준)
    "반도체": ("미국 반도체주", "반도체"), "소프트웨어·인터넷": ("미국 기술주", "기술주", "빅테크", "소프트웨어"),
    "컴퓨터·하드웨어": ("미국 기술주", "기술주", "빅테크"), "제약·바이오": ("미국 제약주", "제약", "바이오"),
    "은행": ("미국 은행주", "은행주", "은행"), "증권·자산운용": ("미국 금융주", "금융주"), "카드·결제": ("미국 금융주", "금융주"),
    "에너지": ("미국 에너지주", "에너지주", "정유", "유가"), "전력·유틸리티": ("미국 전력주", "전력", "원전", "유틸리티"),
    "항공·방산": ("미국 방산주", "방산"), "자동차": ("미국 자동차주", "자동차"), "유통·소매": ("미국 소매주", "소매", "유통"),
    # 세부 묶음(data/themes.json)용
    "반도체 칩": ("미국 반도체주", "반도체"), "반도체 장비": ("미국 반도체주", "반도체"),
    "빅테크": ("미국 기술주", "빅테크", "기술주", "M7", "매그니피센트"), "소프트웨어": ("미국 기술주", "소프트웨어", "기술주"),
    "AI 서버·네트워크": ("미국 기술주", "서버", "네트워크", "AI주", "기술주"), "여행·모빌리티": ("미국 여행주", "여행주", "여행"),
    "가상자산": ("비트코인", "비트코인", "가상자산", "가상화폐", "암호화폐"),
    "전력·원전": ("미국 원전주", "원전", "전력", "유틸리티"), "산업재": ("미국 산업재", "산업재", "경기민감주"),
    "항공·방산·우주": ("미국 방산주", "방산", "우주"), "유통": ("미국 소매주", "소매", "유통"),
    "필수소비재": ("미국 필수소비재", "필수소비재", "소비재"), "통신": ("미국 통신주", "통신주"), "의료기기": ("미국 의료기기주", "의료기기", "헬스케어"),
})
FORM8K_ITEMS = {"2.02": "실적 발표", "1.01": "주요 계약", "2.01": "인수·매각 완료", "1.05": "사이버 보안 사고",
                "5.02": "임원 변동", "7.01": "투자자 설명자료", "8.01": "기타 주요 사항", "3.02": "주식 발행",
                "5.07": "주주총회 결과", "2.05": "구조조정", "2.06": "자산 손상", "1.02": "계약 해지", "4.02": "재무제표 정정"}


def sector_of_sic(sic):
    try:
        n = int(sic)
    except (TypeError, ValueError):
        return None
    hit = None
    for (a, b), name in SIC_RANGES:
        if a <= n <= b and (hit is None or b - a < hit[0]):
            hit = (b - a, name)       # 가장 좁은 범위 우선 (외식 5812가 유통 5200~5999보다 우선)
    return hit[1] if hit else None


K.THEMES = K.load_themes("us")
K.sector_of = lambda s: K.THEMES.get(s.get("code")) or s.get("sector")    # 세부 묶음이 먼저, 없으면 SEC 업종


# ---------------------------------------------------------------- Yahoo 시세
def yahoo_bars(ticker, rng):
    r = K.SESSION.get(YAHOO + ticker, params={"range": rng, "interval": "1d", "includePrePost": "false"},
                      headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"Yahoo HTTP {r.status_code}")
    res = (r.json().get("chart") or {}).get("result") or []
    if not res:
        raise RuntimeError("Yahoo 응답에 시세가 없어요")
    res = res[0]
    meta, q = res["meta"], res["indicators"]["quote"][0]
    off = meta.get("gmtoffset") or 0
    end = ((meta.get("currentTradingPeriod") or {}).get("regular") or {}).get("end") or 0
    out = []
    for i, ts in enumerate(res.get("timestamp") or []):
        o, h, lo, c, v = (q[k][i] for k in ("open", "high", "low", "close", "volume"))
        last_ok = i == len(res["timestamp"]) - 1 and end and time.time() >= end and meta.get("regularMarketTime", 0) >= ts
        if c is None and last_ok:     # 장 마감 직후엔 마지막 날 종가 칸이 비어 있고 meta에만 있어요
            c = meta.get("regularMarketPrice")
            h, lo = meta.get("regularMarketDayHigh") or h, meta.get("regularMarketDayLow") or lo
        if c is None or o is None:
            continue
        d = dt.datetime.fromtimestamp(ts + off, dt.timezone.utc).date().isoformat()
        out.append([d, round(o, 4), round(max(h or c, o, c), 4), round(min(lo or c, o, c), 4), round(c, 4), int(v or 0)])
    if out and time.time() < end and out[-1][0] == dt.datetime.fromtimestamp(end + off, dt.timezone.utc).date().isoformat():
        out.pop()                     # 아직 장이 안 끝난 날
    exch = meta.get("exchangeName") or ""
    return out, ("NASDAQ" if exch in ("NMS", "NGM", "NCM", "NAS", "NIM") else "NYSE")


# ---------------------------------------------------------------- SEC EDGAR
def sec_get(url):
    time.sleep(0.12)                  # 초당 10회 제한
    r = K.SESSION.get(url, headers=SEC_UA, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"SEC HTTP {r.status_code}")
    return r.json()


def sec_ciks():
    j = sec_get("https://www.sec.gov/files/company_tickers.json")
    return {v["ticker"].upper(): str(v["cik_str"]).zfill(10) for v in j.values()}


REV_TAGS = ("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet",
            "RevenuesNetOfInterestExpense", "RevenueFromContractWithCustomerIncludingAssessedTax")


def _periods(facts, tag):
    """태그의 USD 값 → {(시작, 끝): 값} (같은 기간은 나중에 제출한 값)."""
    units = (facts.get("us-gaap", {}).get(tag) or {}).get("units", {}).get("USD", [])
    out = {}
    for x in sorted(units, key=lambda x: x.get("filed", "")):
        if x.get("form") not in ("10-K", "10-Q", "10-K/A", "10-Q/A") or "start" not in x:
            continue
        out[(x["start"], x["end"])] = x["val"]
    return out


def _days(p):
    return (dt.date.fromisoformat(p[1]) - dt.date.fromisoformat(p[0])).days


def _series(facts, tags):
    """여러 태그를 합쳐 연간·분기 값. 분기는 3개월 값, 없으면 연간 − 앞 3분기로 4분기 계산."""
    per = {}
    for t in tags:
        for k, v in _periods(facts, t).items():
            per.setdefault(k, v)
    years = {p: v for p, v in per.items() if 350 <= _days(p) <= 380}
    qs = {p: v for p, v in per.items() if 80 <= _days(p) <= 100}
    for (s, e), v in years.items():
        inside = [(p, x) for p, x in qs.items() if p[0] >= s and p[1] <= e]
        if len(inside) == 3 and not any(p[1] == e for p, _ in inside):
            q4s = max(p[1] for p, _ in inside)
            qs[(q4s, e)] = v - sum(x for _, x in inside)
    return years, qs


def _qlabel(end, year_ends):
    """분기 끝 날짜 → '26.1Q' (회계연도 기준: 그 분기가 끝난 뒤 처음 오는 회계연도 끝의 연도)."""
    e = dt.date.fromisoformat(end)
    fy_end = min((y for y in year_ends if y >= e - dt.timedelta(days=10)), default=None)
    if fy_end is None:      # 아직 연간 보고서가 없는 회계연도 → 마지막 회계연도 끝에서 1년씩 더함
        last = max(year_ends) if year_ends else dt.date(e.year, 12, 31)
        fy_end = last
        while fy_end < e - dt.timedelta(days=10):
            fy_end = fy_end.replace(year=fy_end.year + 1) if not (fy_end.month == 2 and fy_end.day == 29) else fy_end.replace(year=fy_end.year + 1, day=28)
    months = (fy_end.year - e.year) * 12 + fy_end.month - e.month
    q = 4 - round(months / 3)
    return f"{fy_end.year % 100:02d}.{max(1, min(4, q))}Q"


# 회사 재편으로 SEC 등록번호가 바뀐 종목: 예전 번호의 재무도 합쳐 읽음 (엑슨모빌 2026년 새 지주회사)
OLD_CIKS = {"XOM": ("0000034088",)}


def _merge_facts(a, b):
    for tax, tags in b.items():
        for tag, v in tags.items():
            for unit, rows in (v.get("units") or {}).items():
                a.setdefault(tax, {}).setdefault(tag, {}).setdefault("units", {}).setdefault(unit, []).extend(rows)
    return a


def collect_fin(cik, old=()):
    facts = sec_get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json").get("facts", {})
    for oc in old:
        facts = _merge_facts(facts, sec_get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{oc}.json").get("facts", {}))
    ry, rq = _series(facts, REV_TAGS)
    oy, oq = _series(facts, ("OperatingIncomeLoss",))
    ny, nq = _series(facts, NI_TAGS)
    if not (ry or ny or rq or nq):
        return None, {}
    # 연간 보고서가 아직 없는 회사(예: 엑슨모빌은 2026년 새 등록번호로 바뀜)는 분기만
    year_ends = sorted({dt.date.fromisoformat(p[1]) for p in (ry or ny)})
    ylist = sorted(set(ry) | set(ny), key=lambda p: p[1])[-4:]
    qlist = sorted(set(rq) | set(nq), key=lambda p: p[1])[-4:]
    y = [{"l": p[1][:4],      # 회계연도 = 그 해가 끝나는 연도 (분기 표기와 같은 기준)
          "r": ry.get(p), "o": oy.get(p), "n": ny.get(p)} for p in ylist]
    q = [{"l": _qlabel(p[1], year_ends), "r": rq.get(p), "o": oq.get(p), "n": nq.get(p)} for p in qlist]
    eq = [x for x in (facts.get("us-gaap", {}).get("StockholdersEquity") or {}).get("units", {}).get("USD", [])
          if x.get("form", "").startswith("10-")]
    last_y = ylist[-1] if ylist else None
    fin = {"fs": "SEC", "y": y, "q": q, "ni": ny.get(last_y) if last_y else None,
           "ni_year": y[-1]["l"] if y else None, "eq": max(eq, key=lambda x: x["end"])["val"] if eq else None}
    dps = None
    for tag in ("CommonStockDividendsPerShareDeclared", "CommonStockDividendsPerShareCashPaid"):
        units = (facts.get("us-gaap", {}).get(tag) or {}).get("units", {})
        vals = [x for u in units.values() for x in u if "start" in x and 350 <= _days((x["start"], x["end"])) <= 380]
        if vals:
            last = max(vals, key=lambda x: (x["end"], x.get("filed", "")))
            if last["end"] >= (dt.date.today() - dt.timedelta(days=550)).isoformat():   # 오래된 값(배당 중단 등)은 안 씀
                dps = {"dps": last["val"], "year": last["end"][:4]}
            break
    shares = [x for x in (facts.get("dei", {}).get("EntityCommonStockSharesOutstanding") or {}).get("units", {}).get("shares", [])]
    sh = None
    if shares:
        last = max(x["end"] for x in shares)
        if last >= (dt.date.today() - dt.timedelta(days=200)).isoformat():
            sh = sum(x["val"] for x in shares if x["end"] == last and x["accn"] == max(shares, key=lambda z: z["end"])["accn"])
    return fin, {"div": dps, "shares": sh}


def collect_filings(cik):
    j = sec_get(f"https://data.sec.gov/submissions/CIK{cik}.json")
    r = j.get("filings", {}).get("recent", {})
    out = []
    for i, form in enumerate(r.get("form", [])):
        if form not in ("8-K", "10-Q", "10-K", "6-K"):
            continue
        acc = r["accessionNumber"][i]
        items = [x.strip() for x in (r.get("items", [""] * (i + 1))[i] or "").split(",") if x.strip()]
        out.append({"f": form, "dt": r["filingDate"][i], "at": r.get("acceptanceDateTime", [""] * (i + 1))[i],
                    "it": items, "u": f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/{r['primaryDocument'][i]}"})
    info = {"eng": j.get("name"), "sic": j.get("sic"), "sicd": j.get("sicDescription"),
            "hm": (j.get("website") or "") or None, "fy": j.get("fiscalYearEnd")}
    return out, info


def filing_title(f):
    if f["f"] == "8-K":
        names = [FORM8K_ITEMS[i] for i in f["it"] if i in FORM8K_ITEMS and i != "9.01"]
        return "8-K · " + (", ".join(names[:2]) if names else "수시 공시")
    return {"10-Q": "10-Q · 분기 보고서", "10-K": "10-K · 연간 보고서"}.get(f["f"], f["f"])


def best_filing(filings, date_iso, prev_iso):
    """이벤트 날 주가에 반영될 공시: 전 거래일 장 마감(16시) 뒤 ~ 당일 장 마감 전."""
    def when(f):
        a = f.get("at") or ""
        return a[:19] if a else f["dt"] + "T12:00:00"
    lo, hi = prev_iso + "T16:00:00", date_iso + "T16:00:00"
    cand = [f for f in filings if lo < when(f) <= hi]     # SEC 접수 시각은 미국 동부시간
    if not cand:
        return None
    pri = lambda f: (("2.02" in f["it"]) * 3 + (f["f"] in ("10-Q", "10-K")) * 2 + ("1.01" in f["it"] or "2.01" in f["it"]), when(f))
    f = max(cand, key=pri)
    return {"t": filing_title(f), "u": f["u"], "dt": f["dt"]}


# ---------------------------------------------------------------- Finnhub (주식 수·시가총액)
# Finnhub가 '클래스 A 환산' 주식 수를 주는 종목 → 우리가 보여주는 주식(클래스 B) 기준으로 바꾸는 배수
# 버크셔: A주 1주 = B주 1,500주. Finnhub 143만 주(A 환산) × 1,500 = 약 21.5억 주(B 환산)
SHARE_FACTOR = {"BRK-B": 1500}
PROF_VER = 2     # 주식 수 읽는 규칙 버전 (올리면 다음 실행 때 바로 다시 받음)


def finnhub_profile(ticker):
    time.sleep(1.1)                   # 분당 60회 제한
    r = K.SESSION.get("https://finnhub.io/api/v1/stock/profile2", params={"symbol": ticker.replace("-", "."), "token": FINNHUB_KEY}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"Finnhub HTTP {r.status_code}")
    j = r.json() or {}
    return {"shares": (j.get("shareOutstanding") or 0) * 1e6 or None, "logo": j.get("logo") or None,
            "hm": j.get("weburl") or None, "ind": j.get("finnhubIndustry") or None}


# ---------------------------------------------------------------- 뉴스 (한국어 기사)
# 미국 장(D)은 한국시간 D일 밤 ~ D+1일 새벽. 기사는 D일 오후(프리마켓 소식) ~ D+1일에 나와요.
def next_day(d):
    return (dt.date.fromisoformat(d) + dt.timedelta(days=1)).isoformat()


def md_of(*days):
    return {(int(d[5:7]), int(d[8:10])) for d in days}


def score_any(it, names):
    for nm in names:
        c = K.score_item(it, nm)
        if c:
            return c
    return None


def find_news_us(names, d, move):
    if K.naver_limited():
        nd = next_day(d)
        return K.limited_find(names[0], nd, max(move, key=abs) > 0, lambda it: score_any(it, names),
                              lambda cands: K.pick_for_event(cands, nd, d, move, md_of(d, nd)))
    start_t = dt.datetime.fromisoformat(d + "T15:30:00+09:00")
    cands = []
    for start in range(1, 1000, 100):
        items = K.news_page(names[0], start)
        if not items:
            break
        oldest = None
        for it in items:
            try:
                t = parsedate_to_datetime(it.get("pubDate")).astimezone(K.KST)
                oldest = t if oldest is None or t < oldest else oldest
            except (TypeError, ValueError):
                pass
            c = score_any(it, names)
            if c:
                cands.append(c)
        if (oldest is not None and oldest <= start_t) or len(items) < 100:
            break
    return K.pick_for_event(cands, next_day(d), d, move, md_of(d, next_day(d)))


def backfill_news_us(stock, names, pending):
    cands, seen = [], set()
    for q in (f"{names[0]} 주가", f"{names[0]} 급등", f"{names[0]} 급락", f"{names[0]} 특징주"):
        for page in range(K.BACKFILL_PAGES):
            items = K.news_page(q, 1 + page * 100, sort="sim")
            if items is None:
                return False
            for it in items:
                c = score_any(it, names)
                if c and c[2]["u"] not in seen:
                    seen.add(c[2]["u"])
                    cands.append(c)
            if len(items) < 100:
                break
    if K.naver_limited():                                # 검색어당 200건뿐이라 날짜를 넣은 검색도 더함
        for d in pending:
            nd = next_day(d)
            items = K.news_page(f"{names[0]} {int(nd[5:7])}월 {int(nd[8:10])}일", 1, "sim", "backfill", 40)
            if items is None:
                return False
            cands += [c for c in (score_any(it, names) for it in items) if c]
    bars = stock["bars"]
    dates = [b[0] for b in bars]
    for d in pending:
        i = dates.index(d)
        e = stock["events"].setdefault(d, {})
        found = K.pick_for_event(cands, next_day(d), d, K.event_move(bars, i), md_of(d, next_day(d)))
        if found:
            e["n"] = found
        else:
            if (e.get("n") or {}).get("g") != "r":   # 다시 찾아도 없으면 참고 기사는 그대로 둠
                e.pop("n", None)
        e["nb"] = K.MATCH_VER
    return True


# ---------------------------------------------------------------- 동반 움직임 이유 (뉴욕증시 시황)
K.WHY_SKIP = K.re.compile(r"중국|日 증시|일본 증시|유럽|야간선물|모닝|브리핑|\[AI|코스피|코스닥|국내 증시|韓|삼성|하이닉스|삼전|닉스")
US_MARK = ("美", "미국", "뉴욕", "나스닥", "필라델피아", "S&P", "월가", "다우")
US_MKT_WORDS = ("뉴욕증시", "뉴욕 증시", "나스닥", "S&P", "다우", "美 증시", "미국 증시", "미 증시", "월가")


def find_reason_us(key):
    d, who, kind, sign = key.split("|")
    up, gap = sign == "+", kind == "g"
    m, dd = int(d[5:7]), int(d[8:10])
    word = "상승" if up else "하락"
    if who in K.MKT_NAME:
        words = US_MKT_WORDS
        queries = [f"뉴욕증시 {m}월 {dd}일", f"{m}월 {dd}일 뉴욕증시 {word} 마감", f"{K.MKT_NAME[who]} {word} 마감 {m}월 {dd}일"]
    else:
        kw = K.SECTOR_KW.get(who)
        if not kw:
            return None
        words = kw[1:]
        queries = [f"{m}월 {dd}일 {kw[0]}", f"{kw[0]} {word} {m}월 {dd}일"]
    items = []
    for qy in queries:
        page = K.reason_page(qy)
        if page is None:
            return False
        items += page
    if who not in K.MKT_NAME:      # 업종 기사는 미국 이야기만 (한국 반도체주 기사 제외)
        items = [it for it in items if any(w in K.clean(it.get("title")) for w in US_MARK)]
    # 미국 장 마감 기사는 한국시간 다음 날 아침에 나와요
    return K.pick_reason(items, next_day(d), words, up, False, bonus=1 if who not in K.MKT_NAME else 0)


K.find_reason = find_reason_us


# ---------------------------------------------------------------- main
def main():
    if not (K.NAVER_ID and K.NAVER_SECRET):
        warn("네이버 키가 없어서 뉴스는 건너뛰어요.")
    if not FINNHUB_KEY:
        warn("FINNHUB_API_KEY가 없어서 주식 수는 SEC 값으로 대신해요 (일부 종목은 시가총액이 비어요).")
    DATA.mkdir(parents=True, exist_ok=True)
    meta = load_json(DATA / "_meta.json", {})
    K.load_naver_used(meta)
    timing, t0 = {}, [time.monotonic()]

    def lap(name):                     # 단계별 걸린 시간(초) → _meta.json에 남김 (느린 곳 찾기용)
        timing[name] = round(time.monotonic() - t0[0])
        t0[0] = time.monotonic()
    today = dt.date.today().isoformat()

    # 1) 지수·환율
    market, idx_bars = load_json(DATA / "_market.json", {}).get("days", {}), {}
    for mk, sym in INDEX_OF.items():
        try:
            bars, _ = yahoo_bars(sym, "2y")
            idx_bars[mk] = bars
            for i in range(1, len(bars)):
                c, g = K.event_move(bars, i)
                market.setdefault(bars[i][0], {})[mk] = [round(c, 5), round(g, 5)]
        except Exception as e:
            warn(f"지수 {sym}: {e}")
    fx = None
    try:
        fxb, _ = yahoo_bars("KRW=X", "5d")
        fx = {"rate": round(fxb[-1][4], 2), "date": fxb[-1][0]}
    except Exception as e:
        warn(f"환율: {e}")
        fx = load_json(DATA / "index.json", {}).get("fx")
    market = dict(sorted(market.items())[-K.MARKET_DAYS:])
    save_json(DATA / "_market.json", {"days": market})
    latest = max(market) if market else today
    log(f"📅 미국 최근 거래일: {latest}, 환율 {fx}")
    meta.setdefault("news_since", latest)

    # 2) 종목별 일봉·회사 정보
    try:
        ciks = sec_ciks()
    except Exception as e:
        warn(f"SEC 종목 목록: {e}")
        ciks = {}
    stocks = {}
    for n, (tk, *names) in enumerate(UNIVERSE, 1):
        path = DATA / f"{tk}.json"
        s = load_json(path, {})
        bars = {b[0]: b for b in s.get("bars", [])}
        try:
            if time_up():
                raise RuntimeError("시간 부족")
            got, exch = yahoo_bars(tk, "2y" if len(bars) < 200 else "1mo")
            for b in got:
                bars[b[0]] = b
            s["market"] = exch
        except Exception as e:
            warn(f"{names[0]} 시세: {e}")
            if not bars:
                continue
        s.update({"code": tk, "name": names[0], "bars": [bars[k] for k in sorted(bars)][-K.KEEP_BARS:], "region": "US"})
        s.setdefault("events", {})
        s.setdefault("market", "NYSE")
        cik = ciks.get(tk) or s.get("cik")
        s["cik"] = cik
        if cik and not time_up():
            try:
                filings, info = collect_filings(cik)
                s["info"] = {**(s.get("info") or {}), **{k: v for k, v in info.items() if v}}
                s["sector"] = SECTOR_OVERRIDE.get(tk) or sector_of_sic(info.get("sic")) or s.get("sector")
                s["_filings"] = filings
            except Exception as e:
                warn(f"{names[0]} SEC 공시: {e}")
            if K.days_since(s.get("fin_at")) >= FIN_REFRESH_DAYS or int(s.get("fin_ver") or 0) < FIN_VER:
                try:
                    fin, extra = collect_fin(cik, OLD_CIKS.get(tk, ()))
                    if fin:
                        s["fin"] = fin
                    if extra.get("div") is not None or fin:
                        s["div"] = extra.get("div")
                    if extra.get("shares") and not FINNHUB_KEY:
                        s["shares"] = extra["shares"]
                    s["fin_at"] = today
                    s["fin_ver"] = FIN_VER
                except Exception as e:
                    warn(f"{names[0]} SEC 재무: {e}")
        if FINNHUB_KEY and (K.days_since(s.get("prof_at")) >= PROFILE_REFRESH_DAYS or int(s.get("prof_ver") or 0) < PROF_VER) and not time_up():
            try:
                p = finnhub_profile(tk)
                if p["shares"]:
                    s["shares"] = p["shares"] * SHARE_FACTOR.get(tk, 1)
                if p["hm"]:
                    s.setdefault("info", {})["hm"] = p["hm"]
                s["prof_at"] = today
                s["prof_ver"] = PROF_VER
            except Exception as e:
                warn(f"{names[0]} Finnhub: {e}")
        stocks[tk] = s
        if n % 20 == 0:
            log(f"   [{n}/{len(UNIVERSE)}] 시세·공시")
    log(f"   {len(stocks)}종목 시세 갱신 끝")
    lap("prices_sec")

    # 3) 이벤트 날 공시(8-K 등)
    for s in stocks.values():
        filings = s.pop("_filings", None)
        if filings is None:
            continue
        dates = [b[0] for b in s["bars"]]
        oldest = min((f["dt"] for f in filings), default=today)
        for d in K.detect_events(s["bars"]):
            e = s["events"].setdefault(d, {})
            if e.get("dc") or d < oldest:
                continue
            i = dates.index(d)
            e["d"] = best_filing(filings, d, dates[i - 1] if i else d)
            e["dc"] = 1

    # 4) 지수·업종과 같이 움직인 날
    co = K.mark_co_moves(stocks, market)
    log(f"🌊 지수·업종 동반 움직임 {co}건")
    meta["co_events"] = co
    lap("filings_co")

    # 5) 뉴스 — 먼저 다른 회사가 주인공인 예전 기사 지우기
    dropped = sum(K.drop_other_company(s, list(NAMES[s["code"]])) for s in stocks.values() if s["code"] in NAMES)
    if dropped:
        log(f"🧹 다른 회사 기사 {dropped}건 지움")
    if K.NAVER_ID and K.NAVER_SECRET and not time_up():
        log("📰 이벤트 날 뉴스 찾기")
        for s in stocks.values():
            names = NAMES[s["code"]]
            for d in sorted(K.own_events(s)):
                e = s["events"].setdefault(d, {})
                if int(e.get("nc") or 0) >= K.MATCH_VER or d < meta["news_since"] or K.days_since(d) > K.NEWS_LOOKBACK_DAYS:
                    continue
                if K.news_full():
                    break
                i = [b[0] for b in s["bars"]].index(d)
                try:
                    found = find_news_us(names, d, K.event_move(s["bars"], i))
                    if found:
                        e["n"] = found
                    else:
                        if (e.get("n") or {}).get("g") != "r":   # 다시 찾아도 없으면 참고 기사는 그대로 둠
                            e.pop("n", None)
                    e["nc"] = K.MATCH_VER
                except Exception as err:
                    warn(f"{s['name']} 뉴스: {err}")
        lap("news_recent")
        try:      # 이유 기사는 호출이 적어서 과거 기사 채우기보다 먼저
            meta["why_left"] = K.attach_reasons(stocks)
        except Exception as err:
            warn(f"이유 기사: {err}")
        lap("reasons")
        todo = []
        for s in stocks.values():
            pend = [d for d in sorted(K.own_events(s))
                    if int(s["events"].get(d, {}).get("nb") or 0) < K.MATCH_VER
                    and not (s["events"].get(d, {}).get("n") and int(s["events"][d].get("nc") or 0) >= K.MATCH_VER)]
            if pend:
                todo.append((s, pend))
        done = 0
        if todo:
            log(f"🗂️  과거 이벤트 기사 채우기: {len(todo)}종목")
            for s, pend in todo:
                if time_up():
                    break
                try:
                    if not backfill_news_us(s, NAMES[s["code"]], pend):
                        break
                    done += 1
                except Exception as err:
                    warn(f"{s['name']} 과거 기사: {err}")
            log(f"   {done}종목 완료, 호출 {K.BACKFILL_CALLS}회")
        meta["backfill_left"] = len(todo) - done
        meta["backfill_calls"] = K.BACKFILL_CALLS
        lap("news_backfill")

    # 6) 저장
    index = []
    for tk, s in stocks.items():
        valid = {b[0] for b in s["bars"]}
        s["events"] = {d: e for d, e in s["events"].items() if d in valid}
        save_json(DATA / f"{tk}.json", s)
        if len(s["bars"]) < 2:
            continue
        last, prev = s["bars"][-1], s["bars"][-2]
        index.append({"code": tk, "name": s["name"], "market": s["market"], "close": last[4],
                      "chg": round(last[4] / prev[4] - 1, 5) if prev[4] else 0,
                      "cap": round(last[4] * (s.get("shares") or 0)), "sector": s.get("sector"), **K.index_extra(s)})
    index.sort(key=lambda x: -x["cap"])
    try:
        K.write_days(stocks, DATA / "_days.json", K.sector_of)
    except Exception as err:
        K.warn(f"날짜별 요약: {err}")
    meta.update({"updated": latest, "generated_at": dt.datetime.now(K.KST).isoformat(timespec="minutes"),
                 "count": len(index), "warnings": K.WARNINGS[-20:], "timing": timing, "naver": K.naver_used_meta()})
    save_json(DATA / "_meta.json", meta)
    save_json(DATA / "index.json", {"updated": latest, "fx": fx, "stocks": index})
    log(f"✅ 해외 완료: {len(index)}종목, 경고 {len(K.WARNINGS)}건")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        log("❌ " + str(e))
        sys.exit(1)
