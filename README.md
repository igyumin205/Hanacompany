# 하나컴퍼니 관리 — 독립 웹앱 (PWA)

본점 · 와동2호점 · 도일점 · 선부점 4개 매장의 **급여 · 일마감 · 손익(세금·페이백지출 포함) · 페이백 정리 · 매장오픈/매장마감 · 스케줄 · 회의록 · 활동방/건의방(사진 첨부)**을 관리하는 독립 웹앱입니다.
Pickle 앱 없이도 폰 홈 화면에 설치해 직원들이 각자 6자리 코드로 로그인해 쓸 수 있습니다.

- 백엔드: Flask + SQLite (`app.py`)
- 프론트: 단일 `static/index.html` (모바일 우선, 라이트/다크 모드)
- PWA: `static/manifest.json`, `static/sw.js`, `static/icon-192.png`, `static/icon-512.png`
- 인증: 서버 세션 쿠키 (사장님 비밀번호 `OWNER_PASSWORD` / 직원 6자리 코드)

---

## 1. Render 원클릭 배포

1. Render에 로그인 → **New → Blueprint** → GitHub 저장소 `igyumin205/hanacompany-ops` 선택
   - 바로가기: <https://render.com/deploy?repo=https://github.com/igyumin205/hanacompany-ops>
   - (비공개 저장소이므로 Render가 해당 저장소 접근 권한을 요청합니다. 허용해 주세요.)
2. 저장소의 `render.yaml`을 Render가 자동으로 읽습니다. **Apply**를 누르면 서비스가 생성됩니다.
3. 서비스 화면 → **Environment**에서 `OWNER_PASSWORD` 값을 직접 입력하고 저장합니다.
   - 이 값이 없으면 사장님 로그인(`POST /api/login/owner`)이 503으로 거절됩니다.
   - `SECRET_KEY`는 `render.yaml`의 `generateValue: true`로 Render가 자동 생성합니다.
4. 배포가 끝나면 `https://hanacompany-ops.onrender.com` (또는 Render가 준 주소)로 접속합니다.

> 수동 배포를 선호하면: New → Web Service → 이 저장소 선택 → Build `pip install -r requirements.txt` → Start `gunicorn app:app --bind 0.0.0.0:$PORT` → Environment에 `SECRET_KEY`(임의의 긴 문자열), `OWNER_PASSWORD`, `DB_PATH=/data/hanacompany.db`, `COOKIE_SECURE=1`을 넣습니다.

### 환경변수

| 이름 | 필수 | 설명 |
|---|---|---|
| `OWNER_PASSWORD` | 필수(사장님 로그인) | 사장님 로그인 비밀번호. 코드/저장소에 저장하지 않음 |
| `SECRET_KEY` | 권장 | 세션 쿠키 서명 키. 없으면 실행 시마다 랜덤(로컬 개발용, 재시작하면 로그아웃됨) |
| `DB_PATH` | 선택 | SQLite 경로. 기본 `/data/hanacompany.db`. 디렉터리를 만들 수 없으면 `./hanacompany.db`로 자동 폴백 |
| `COOKIE_SECURE` | 선택 | `1`이면 세션 쿠키에 Secure 플래그. Render에서는 자동으로 켜짐 |

---

## 2. 로그인

- **사장님**: 로그인 화면 → `사장님 (비밀번호)` 탭 → `OWNER_PASSWORD` 입력. 모든 직원·급여·손익·직원 관리 가능.
- **직원**: 로그인 화면 → `직원 (6자리 코드)` 탭 → 사장님이 알려 준 6자리 코드 입력.
  - 로그인하면 **본인 급여명세서 · 본인 매장오픈/매장마감 · 본인 일마감 · 공유 스케줄/휴무 · 활동방/건의방**만 보이고, 다른 직원 급여와 손익은 서버에서 차단됩니다.
- 코드를 잃어버리면 사장님이 `직원` 탭에서 해당 직원을 눌러 **코드 재발급**을 합니다.
- 헤더 오른쪽 **로그아웃** 버튼으로 언제든 로그아웃할 수 있습니다. 로그인 유지 기간은 30일입니다.

---

## 3. 폰 홈 화면에 앱으로 설치 (PWA)

- **iPhone (Safari)**: 주소 열기 → 하단 **공유(□↑)** → **홈 화면에 추가** → **추가**
- **Android (Chrome)**: 주소 열기 → 오른쪽 위 **⋮** → **홈 화면에 추가 / 앱 설치**

홈 화면 아이콘(`/icon-192.png`), 오프라인 셸(`/sw.js`), 테마 컬러(`#0f172a`)가 함께 설정됩니다.

---

## 4. 데이터 가져오기 (직원 11명 · 본점 일마감 85행 등)

배포 후 **사장님으로 로그인 → `직원` 탭 → `JSON 가져오기`** 버튼에서 JSON 파일을 고르거나 붙여넣고 실행합니다.
또는 서버 API를 직접 호출할 수도 있습니다 (사장님 세션 쿠키 필요).

```bash
# 1) 사장님 로그인 (쿠키 저장)
curl -c cookies.txt -H 'Content-Type: application/json' \
     -d '{"password":"<OWNER_PASSWORD>"}' \
     https://<배포주소>/api/login/owner

# 2) JSON 가져오기
curl -b cookies.txt -H 'Content-Type: application/json' \
     --data-binary @hanacompany-import.json \
     https://<배포주소>/api/admin/import-json
```

### JSON 형식 (모든 키는 선택, 필요한 것만 넣으면 됩니다)

```json
{
  "mode": "merge",
  "staff": [
    {"name": "홍길동", "role": "운영 실장", "base": 3000000,
     "incType": "combo", "incRate": 5.0, "incPerDeal": 50000, "taxRate": 3.3,
     "phone": "010-0000-0000", "memo": "", "claimCode": "123456"}
  ],
  "dailyCloses": [
    {"date": "2026-12-01", "branch": "본점", "seller": "홍길동",
     "vendor": "SK", "contractType": "공시", "customer": "고객명",
     "carrier": "SK", "model": "아이폰17", "plan": "5GX", "joinType": "기기변경",
     "usim": 100000, "rb": 50000, "extra": 0, "free": 0, "addon": 20000,
     "cash": 0, "usedPhone": 0, "grade": 0, "quickFee": 0, "nextPay": 0}
  ],
  "payroll": [
    {"month": "2026-12", "staffName": "홍길동", "sales": 18000000, "deals": 6,
     "bonus": 200000, "deductExtra": 0, "paid": false, "memo": ""}
  ],
  "pnl": [
    {"month": "2026-12", "branch": "본점", "revenue": 0, "labor": 0,
     "utilities": 0, "card": 0, "rent": 0, "internet": 0,
     "quickDelivery": 0, "mgmtFee": 0, "printer": 0, "s1": 0,
     "tax": 0, "payback": 0, "etc": 0}
  ],
  "paybacks": [
    {"date": "2026-12-05", "branch": "본점", "customer": "고객명",
     "bankAccount": "국민 123456-78-901234", "amount": 300000,
     "seller": "담당자", "paid": false, "memo": ""}
  ]
}
```

- `손익`의 `tax`는 **세금지출(원)**, `payback`은 **페이백지출(원)** 이며, 순수익 = 매출 − (인건비 + 공과금 + 카드 + 월세 + 인터넷 + 퀵비 + 관리비 + 프린터 + 에스원 + **세금** + **페이백** + 기타)에서 차감됩니다. 매장 상세 화면의 `페이백 합계 불러오기` 버튼은 `페이백 정리`에 등록된 그 매장·그 달의 페이백 합계를 자동으로 채워 줍니다.
- `페이백 정리`는 **사장님 전용** 기능입니다 (`/api/payback`, `/api/payback/<id>/toggle`, `DELETE /api/payback/<id>` 모두 `is_owner()` 보호). 고객명·은행/계좌번호가 들어가는 만큼 페이백 JSON 파일은 저장소에 커밋하지 말고, 가져오기 후에도 안전하게 보관하세요.

- `mode: "merge"` — 기존 데이터 유지, 같은 id/이름/동일 일마감 건은 갱신(중복 생성 안 됨)
- `mode: "replace"` — payload에 들어 있는 항목(`staff`, `dailyCloses`, `payroll`, `pnl`, `paybacks`, `schedules`, `meetings`, `posts`)만 비우고 새로 채움
- `dailyCloses`의 `gross` / `afterTax` / `finalSum`은 서버가 자동 계산합니다:
  - `gross = usim + rb + extra + free + addon`
  - `afterTax = round(gross * 0.85)` (gross > 0일 때, 아니면 gross 그대로 — 마이너스 건은 100%)
  - `finalSum (최종 마감정산) = afterTax + cash + usedPhone - grade - quickFee - nextPay + extraSubsidy + dealerSubsidy` (2027-01-02부터 퀵비도 차감)
- `일마감`에서 `익월대납(nextPay)`을 입력하면(계좌 `bankAccount` 포함) `페이백 정리`에 `pb_dc_<일마감 id>` 행이 자동으로 생성·갱신되고, 0으로 바꾸면 삭제됩니다. 일마감 건을 삭제하면 연결된 페이백 행도 함께 삭제됩니다.
- 기존 데이터 보정용 사장님 전용 보조 라우트: `POST /api/admin/recalc-daily-close` (모든 일마감 AA 수식 재계산), `POST /api/admin/sync-nextpay` (기존 익월대납 건을 페이백 정리로 일괄 동기화).
- `페이백 정리` 화면은 매장별 총 건수·총액과 **다계좌 CSV 저장**(은행 대량이체 5열: `은행, 계좌번호, 금액, 고객명, 주식회사 하나컴퍼니`), **목록 복사**를 제공합니다.
- `활동방`/`건의방` 글에는 사진(`imageData`, `data:image/` 2MB 이하)을 첨부할 수 있고, `posts.image_data` 컬럼은 기존 DB에 자동 `ALTER TABLE` 마이그레이션됩니다.
- `claimCode`를 생략하면 서버가 6자리 코드를 자동 생성합니다 (사장님 화면 `직원` 탭에서 확인).
- `schedules`(`date, time, type, staff, title, done`), `meetings`(`date, title, attendees, notes, actions`), `posts`(`channel, title, body, ...`)도 같은 방식으로 가져올 수 있습니다.
- 가져오기가 성공하면 `is_sample` 표시가 해제됩니다. 처음 화면에 보이는 예시 데이터는 `직원` 탭 → **예시 데이터 비우기**로 지우세요.

---

## 5. 데이터 영속성 (중요)

- **Render 무료 티어**는 파일 시스템이 **임시(ephemeral)** 입니다. 재배포·재시작 시 `./hanacompany.db`가 초기화됩니다.
  - `/data` 디스크가 없으면 앱이 자동으로 `./hanacompany.db`로 폴백합니다(동작은 하지만 위험).
- **데이터를 계속 보관하려면** 아래 중 하나를 선택하세요.
  1. Render 유료 인스턴스(Starter 이상) + **Persistent Disk**(`/data`, 1GB) — `render.yaml`의 `disk:` 주석을 해제하고 재배포. `DB_PATH=/data/hanacompany.db`가 그대로 동작합니다.
  2. 외부 Postgres(Supabase/Neon 무료 티어)로 이전 — 이 코드는 SQLite 기준이며, Postgres 전환은 별도 작업이 필요합니다.
- 무료 티어로 먼저 써 보는 동안에는 `직원` 탭의 **JSON 가져오기**로 데이터를 다시 넣을 수 있도록, 가져오기용 JSON 원본을 따로 보관해 두세요.

---

## 6. 로컬 실행

```bash
pip install -r requirements.txt
OWNER_PASSWORD=테스트비밀번호 SECRET_KEY=dev-secret python3 app.py
# http://localhost:5000
```

## 7. 보안 메모

- 저장소에는 실제 고객 정보, 엑셀, `.db` 파일, 비밀번호, 직원 코드가 커밋되지 않습니다(`.gitignore`로 차단).
- 모든 `/api/*` 엔드포인트는 세션 로그인이 필요하며, 사장님 전용 엔드포인트는 `403`으로 차단됩니다.
- 고객 이름·연락처 등 민감 정보는 가급적 최소한으로 입력하고, JSON 가져오기 파일도 공유하지 마세요.
