"""회사 설명 초안을 쓰기 위한 원문 발췌 모으기 (한 번만 돌리는 도구).

- 국내: DART 최신 정기보고서(없으면 증권신고서)의 'II. 사업의 내용 > 1. 사업의 개요' 앞부분
- 해외: SEC 최신 10-K의 'Item 1. Business' 앞부분 (외국 회사는 20-F의 'Business Overview')

결과는 data/overview_src.json 에 저장. 화면에는 쓰지 않고, 이걸 읽고 쉬운 말로 요약한 초안을
data/notes_draft.json 에 따로 넣어요. 사용법: python scripts/fetch_overview.py [kr|us]
"""
import html
import io
import json
import re
import sys
import time
import zipfile

import collect_kr as K
import collect_us as U

OUT = K.ROOT / "data" / "overview_src.json"
CAP = 3500          # 회사당 발췌 글자 수


def clean(text):
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text).replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


# ------------------------------------------------------------------ 국내 (DART)
def dart_reports(corp):
    """최신 정기보고서 → 없으면 증권신고서(지분증권) 순으로 접수번호 후보."""
    out = []
    for ty in ("A", "C"):
        j = K.dart("list.json", corp_code=corp, bgn_de="20240101", pblntf_ty=ty, page_count=20)
        for r in (j or {}).get("list", []):
            nm = r.get("report_nm", "")
            if ty == "A" and re.search(r"사업보고서|반기보고서|분기보고서", nm) or ty == "C" and "지분증권" in nm:
                out.append((r["rcept_no"], nm.strip()))
    return out


def dart_overview(rcept):
    r = K.http_get(f"{K.DART}/document.xml", params={"crtfc_key": K.KEY_DART, "rcept_no": rcept}, timeout=120)
    if r.content[:2] != b"PK":
        return None
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        for name in sorted(z.namelist(), key=lambda n: z.getinfo(n).file_size, reverse=True):
            raw = z.read(name)
            for enc in ("utf-8", "euc-kr", "cp949"):
                try:
                    x = raw.decode(enc)
                    break
                except UnicodeDecodeError:
                    x = None
            if not x:
                continue
            m = re.search(r"<TITLE[^>]*>\s*\d?\.?\s*사업의\s*개요\s*</TITLE>", x)
            if not m:
                m = re.search(r"<TITLE[^>]*>[^<]*사업의\s*내용[^<]*</TITLE>", x)
            if not m:
                continue
            rest = x[m.end():]
            nxt = re.search(r"<TITLE", rest)
            body = clean(rest[:nxt.start()] if nxt and nxt.start() > 500 else rest[:40000])
            if len(body) > 200:
                return body[:CAP]
    return None


def run_kr(out):
    if not K.KEY_DART:
        K.warn("DART_API_KEY가 없어 국내는 건너뛰어요.")
        return
    idx = K.load_json(K.DATA / "index.json", {})
    corp = K.dart_corp_codes()
    t0 = time.monotonic()
    for n, s in enumerate(idx.get("stocks", [])):
        code = s["code"]
        if out.get(code, {}).get("text"):
            continue
        if time.monotonic() - t0 > 25 * 60:          # 작업 시간 제한(40분) 전에 멈추고, 남은 건 다음 실행에서
            K.warn("시간이 부족해서 남은 종목은 다음 실행 때 받아요.")
            break
        if n % 5 == 0:
            K.save_json(OUT, out)                     # 중간 저장
        c = corp.get(code)
        if not c:
            K.warn(f"{s['name']}: DART 고유번호 없음")
            continue
        try:
            for rcept, nm in dart_reports(c)[:3]:    # 최신 보고서 3개까지만 시도
                t = dart_overview(rcept)
                if t:
                    out[code] = {"name": s["name"], "src": f"DART {nm}", "rcept": rcept, "text": t}
                    K.log(f"   {s['name']}: {nm} ({len(t)}자)")
                    break
            else:
                K.warn(f"{s['name']}: 사업의 개요를 못 찾음")
        except Exception as e:
            K.warn(f"{s['name']}: {e}")
        time.sleep(0.3)


# ------------------------------------------------------------------ 해외 (SEC)
def sec_text(url):
    time.sleep(0.15)
    r = K.SESSION.get(url, headers=U.SEC_UA, timeout=90)
    r.raise_for_status()
    return clean(r.text)


def sec_business(text, form):
    if form.startswith("20-F") or form.startswith("40-F"):
        pats = [r"Business\s+Overview", r"Item\s*4\.?\s*Information\s+on\s+the\s+Company"]
    else:
        pats = [r"Item\s*1\.?\s*[-–—:]?\s*B\s?usiness\b", r"Items?\s*1\.?\s*and\s*2\.?\s*[-–—:]?\s*B\s?usiness"]
    for pat in pats:
        for m in re.finditer(pat, text, re.I):
            seg = text[m.end():m.end() + 600]
            if re.search(r"Item\s*1A|Item\s*2\b|Item\s*4A|\bPage\b", seg, re.I):   # 목차 줄은 건너뜀
                continue
            return text[m.end():m.end() + CAP].strip(" .:-")
    # 그래도 없으면: 표지·목차를 지나 처음 나오는 개요 소제목
    for m in re.finditer(r"\b(Business\s+Summary|Company\s+Overview|Our\s+Company|Overview|General)\b", text[1500:]):
        st = 1500 + m.end()
        if not re.search(r"\bItem\s*\d|\bPage\b", text[st:st + 800], re.I):
            return text[st:st + CAP].strip(" .:-")
    return None


def run_us(out):
    idx = K.load_json(K.ROOT / "data" / "us" / "index.json", {})
    ciks = U.sec_ciks()
    for s in idx.get("stocks", []):
        tk = s["code"]
        if out.get(tk, {}).get("text"):
            continue
        cik = ciks.get(tk.replace(".", "-")) or ciks.get(tk)
        if not cik:
            K.warn(f"{tk}: SEC CIK 없음")
            continue
        try:
            sub = U.sec_get(f"https://data.sec.gov/submissions/CIK{cik}.json")["filings"]["recent"]
            if "10-K" not in sub["form"]:          # 지주회사 재편 등으로 CIK가 바뀐 회사는 예전 CIK에서
                for oc in U.OLD_CIKS.get(tk, ()):
                    sub, cik = U.sec_get(f"https://data.sec.gov/submissions/CIK{oc}.json")["filings"]["recent"], oc
            for i, form in enumerate(sub["form"]):
                if form in ("10-K", "20-F", "40-F"):
                    acc = sub["accessionNumber"][i].replace("-", "")
                    url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc}/{sub['primaryDocument'][i]}"
                    t = sec_business(sec_text(url), form)
                    if t:
                        out[tk] = {"name": s["name"], "src": f"SEC {form} ({sub['reportDate'][i][:7]})", "url": url, "text": t}
                        K.log(f"   {tk}: {form} ({len(t)}자)")
                    else:
                        K.warn(f"{tk}: {form}에서 사업 설명을 못 찾음")
                    break
            else:
                K.warn(f"{tk}: 10-K/20-F 없음")
        except Exception as e:
            K.warn(f"{tk}: {e}")


if __name__ == "__main__":
    which = sys.argv[1:] or ["kr", "us"]
    out = K.load_json(OUT, {})
    for w in which:
        (run_kr if w == "kr" else run_us)(out)
        K.save_json(OUT, out)
    K.log(f"완료: {sum(1 for v in out.values() if v.get('text'))}개 회사")
