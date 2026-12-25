# 캔들노트 — Claude 작업 안내

큰 움직임이 있었던 날(갭 ±3%, 등락 ±5%, 거래량 20일 평균 3배)의 뉴스·공시를 캔들 위에서 보여주는 주식 차트 사이트.
진행 상황과 결정 사항은 `진행상황.md`를 먼저 읽을 것.

## 구조
- `index.html` — 화면 전체 (한 파일, lightweight-charts 4.1.3 CDN). `data/kr/index.json`이 없으면 샘플 데이터로 표시
- `scripts/collect_kr.py` — 국내 데이터 수집 (공공데이터 시세 → 시총 상위 100, DART 재무·배당·기업정보·공시, NAVER API HUB 뉴스)
- `scripts/collect_us.py` — 해외(미국) 데이터 수집 (Yahoo 시세·지수·환율, SEC 재무·8-K 공시·업종, Finnhub 주식 수, 한국어 기사). 이벤트 판정·기사 고르기는 collect_kr.py 함수를 그대로 씀. 종목 목록은 파일 안 `UNIVERSE`
- `.github/workflows/update.yml` — 평일 14:07 KST 자동 실행. 국내(`update`)·해외(`update_us`) 두 작업이 동시에 돌고 각자 커밋 (`git pull --rebase` 후 push, 겹치면 재시도)
- `data/kr/*.json`, `data/us/*.json` — 수집 결과 (자동 생성, 직접 고치지 말 것). `_market.json`은 코스피·코스닥 일별 평균 등락(동반 움직임 판정용), `_why.json`은 동반 움직임 이유 기사
- `data/kr_notes.json`, `data/kr_pins.json`, `data/sector_avg.json` — 사이트 편집 모드에서 사용자가 직접 입력한 값 (GitHub API로 저장됨)

## 규칙
- GitHub 저장소(eykim0100/candlenote, main)가 원본. 작업 전 `git pull`
- API 키는 GitHub Secrets에만: DATA_GO_KR_KEY(Decoding 키), DART_API_KEY, NAVER_CLIENT_ID, NAVER_CLIENT_SECRET, FINNHUB_API_KEY. 로컬 테스트용 키는 `.env`에 두고 절대 커밋하지 말 것
- 뉴스 API는 무료 한도(하루 25,000회) 안에서만: 국내(최근 400 + 과거 5,000 + 이유 1,500) + 해외(최근 400 + 과거 3,000 + 이유 1,500) = 하루 최대 약 11,800회 유지
  - 2027-01-25 16시부터 네이버 한도가 하루 5,000회로 줄어듦 → 그날 15:30부터 자동으로 새 방식(`naver_limited()`): 국내 2,900(최근 1,000 + 과거 1,200 + 이유 700) + 해외 1,900(600 + 700 + 600) = 하루 최대 4,800회 유지
- 기사 본문 복사 금지(제목·링크만). 화면 하단 데이터 출처 표시 유지. "투자 권유 아님" 문구 유지
- 사용자는 비개발자. 설명은 쉬운 한국어로, 바꾼 내용은 짧게 요약
- 바뀐 결정·남은 일은 `진행상황.md`에 반영
