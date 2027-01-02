import base64
import datetime
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from flask import Flask, jsonify, request, send_from_directory, session

APP_VERSION = "2027-01-02.1"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

app = Flask(__name__, static_folder=None)

# --- Security / auth configuration (all secrets come from environment variables) ---
# SECRET_KEY: set in production (render.yaml generateValue: true). Random fallback = dev only
# (restarting the process invalidates sessions).
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
# OWNER_PASSWORD: required for owner login. Never hardcoded here.
OWNER_PASSWORD = os.environ.get("OWNER_PASSWORD", "").strip()
# Session cookie hardening. On Render (HTTPS) cookies are flagged Secure automatically.
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=(
        os.environ.get("COOKIE_SECURE")
        or ("1" if os.environ.get("RENDER") or os.environ.get("RENDER_EXTERNAL_URL") else "0")
    )
    == "1",
    PERMANENT_SESSION_LIFETIME=datetime.timedelta(days=30),
    MAX_CONTENT_LENGTH=8 * 1024 * 1024,
    JSON_AS_ASCII=False,
)
app.json.ensure_ascii = False


def resolve_db_path():
    """Use DB_PATH (e.g. /data/hanacompany.db on a mounted disk); fall back to local file."""
    raw = (os.environ.get("DB_PATH") or "").strip()
    candidate = raw or os.path.join(BASE_DIR, "hanacompany.db")
    directory = os.path.dirname(os.path.abspath(candidate))
    try:
        os.makedirs(directory, exist_ok=True)
        probe = os.path.join(directory, ".hc_write_test")
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.remove(probe)
        return candidate
    except OSError:
        # e.g. Render free tier has no mounted /data disk -> keep data next to app
        return os.path.join(BASE_DIR, "hanacompany.db")


DB_PATH = resolve_db_path()
KST = datetime.timezone(datetime.timedelta(hours=9))

# DB 초기화(테이블 생성·마이그레이션·샘플 시딩)는 프로세스당 DB 경로별로 한 번만 실행한다.
# 예전에는 /api/* 요청마다 executescript + PRAGMA table_info + commit 을 반복해 체감 지연이 있었다.
_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS = set()

def now_kst():
    return datetime.datetime.now(KST)


def today_kst():
    return now_kst().strftime("%Y-%m-%d")


def hm_kst():
    return now_kst().strftime("%H:%M")


def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=8)
    conn.row_factory = sqlite3.Row
    # WAL 모드는 DB 파일에 영구 저장되며 _init_db_uncached()에서 한 번 설정한다.
    # 연결마다 journal_mode 를 다시 쓰면 불필요한 잠금을 잡으므로 busy_timeout 만 보강한다.
    conn.execute("PRAGMA busy_timeout=8000;")
    return conn


BRANCHES = ["본점", "와동2호점", "도일점", "선부점"]

# 목록 응답용 posts 컬럼: base64 image_data 본문은 빼고 존재 여부·버전(length)만 가져온다.
POST_LIST_COLS = "id, channel, author_name, author_user, is_anon, title, body, status, created_at, length(image_data) AS image_len"


def init_db():
    """Initialize/migrate the SQLite DB once per DB path per process (thread-safe)."""
    path = os.path.abspath(DB_PATH)
    if path in _INITIALIZED_DBS:
        return
    with _INIT_LOCK:
        if path in _INITIALIZED_DBS:
            return
        _init_db_uncached()
        _INITIALIZED_DBS.add(path)


def _init_db_uncached():
    conn = get_conn()
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS staff (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                role TEXT NOT NULL,
                base INTEGER NOT NULL DEFAULT 0,
                inc_type TEXT NOT NULL DEFAULT 'rate',
                inc_rate REAL NOT NULL DEFAULT 0,
                inc_per_deal INTEGER NOT NULL DEFAULT 0,
                tax_rate REAL NOT NULL DEFAULT 3.3,
                phone TEXT NOT NULL DEFAULT '',
                memo TEXT NOT NULL DEFAULT '',
                claim_code TEXT UNIQUE NOT NULL,
                bound_user TEXT UNIQUE,
                sort_order INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS payroll (
                month TEXT NOT NULL,
                staff_id TEXT NOT NULL,
                sales INTEGER NOT NULL DEFAULT 0,
                deals INTEGER NOT NULL DEFAULT 0,
                perf_pay INTEGER NOT NULL DEFAULT 0,
                other_deduct INTEGER NOT NULL DEFAULT 0,
                bonus INTEGER NOT NULL DEFAULT 0,
                deduct_extra INTEGER NOT NULL DEFAULT 0,
                paid INTEGER NOT NULL DEFAULT 0,
                memo TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (month, staff_id)
            );
            CREATE TABLE IF NOT EXISTS schedules (
                id TEXT PRIMARY KEY,
                date TEXT NOT NULL,
                time TEXT NOT NULL DEFAULT '',
                type TEXT NOT NULL DEFAULT 'work',
                staff_name TEXT NOT NULL DEFAULT '전체',
                title TEXT NOT NULL,
                done INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS meetings (
                id TEXT PRIMARY KEY,
                date TEXT NOT NULL,
                title TEXT NOT NULL,
                attendees TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                actions_json TEXT NOT NULL DEFAULT '[]'
            );
            CREATE TABLE IF NOT EXISTS attendance (
                date TEXT NOT NULL,
                staff_id TEXT NOT NULL,
                clock_in TEXT NOT NULL DEFAULT '',
                clock_out TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (date, staff_id)
            );
            CREATE TABLE IF NOT EXISTS pnl_branch (
                month TEXT NOT NULL,
                branch TEXT NOT NULL,
                revenue INTEGER NOT NULL DEFAULT 0,
                labor INTEGER NOT NULL DEFAULT 0,
                utilities INTEGER NOT NULL DEFAULT 0,
                card INTEGER NOT NULL DEFAULT 0,
                rent INTEGER NOT NULL DEFAULT 0,
                internet INTEGER NOT NULL DEFAULT 0,
                quick_delivery INTEGER NOT NULL DEFAULT 0,
                mgmt_fee INTEGER NOT NULL DEFAULT 0,
                printer INTEGER NOT NULL DEFAULT 0,
                s1 INTEGER NOT NULL DEFAULT 0,
                tax INTEGER NOT NULL DEFAULT 0,
                payback INTEGER NOT NULL DEFAULT 0,
                etc INTEGER NOT NULL DEFAULT 0,
                memo TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (month, branch)
            );
            CREATE TABLE IF NOT EXISTS daily_closes (
                id TEXT PRIMARY KEY,
                month TEXT NOT NULL,
                date TEXT NOT NULL,
                branch TEXT NOT NULL,
                seller TEXT NOT NULL DEFAULT '',
                vendor TEXT NOT NULL DEFAULT '',
                contract_type TEXT NOT NULL DEFAULT '공시',
                customer TEXT NOT NULL DEFAULT '',
                carrier TEXT NOT NULL DEFAULT 'SK',
                model TEXT NOT NULL DEFAULT '',
                plan TEXT NOT NULL DEFAULT '',
                join_type TEXT NOT NULL DEFAULT '기기변경',
                usim INTEGER NOT NULL DEFAULT 0,
                rb INTEGER NOT NULL DEFAULT 0,
                extra INTEGER NOT NULL DEFAULT 0,
                free INTEGER NOT NULL DEFAULT 0,
                addon INTEGER NOT NULL DEFAULT 0,
                cash INTEGER NOT NULL DEFAULT 0,
                used_phone INTEGER NOT NULL DEFAULT 0,
                grade INTEGER NOT NULL DEFAULT 0,
                quick_fee INTEGER NOT NULL DEFAULT 0,
                next_pay INTEGER NOT NULL DEFAULT 0,
                gross INTEGER NOT NULL DEFAULT 0,
                after_tax INTEGER NOT NULL DEFAULT 0,
                final_sum INTEGER NOT NULL DEFAULT 0,
                memo TEXT NOT NULL DEFAULT '',
                created_by TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS posts (
                id TEXT PRIMARY KEY,
                channel TEXT NOT NULL,
                author_name TEXT NOT NULL,
                author_user TEXT NOT NULL DEFAULT '',
                is_anon INTEGER NOT NULL DEFAULT 0,
                title TEXT NOT NULL,
                body TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open',
                image_data TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS post_comments (
                id TEXT PRIMARY KEY,
                post_id TEXT NOT NULL,
                author_user TEXT NOT NULL DEFAULT '',
                author_name TEXT NOT NULL,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS paybacks (
                id TEXT PRIMARY KEY,
                month TEXT NOT NULL,
                date TEXT NOT NULL,
                branch TEXT NOT NULL,
                customer TEXT NOT NULL DEFAULT '',
                bank_account TEXT NOT NULL DEFAULT '',
                amount INTEGER NOT NULL DEFAULT 0,
                seller TEXT NOT NULL DEFAULT '',
                paid INTEGER NOT NULL DEFAULT 0,
                memo TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS promotions (
                id TEXT PRIMARY KEY,
                month TEXT NOT NULL,
                branch TEXT NOT NULL DEFAULT '전체',
                metric TEXT NOT NULL DEFAULT 'deals',
                title TEXT NOT NULL,
                target_value INTEGER NOT NULL DEFAULT 0,
                current_value INTEGER NOT NULL DEFAULT 0,
                unit TEXT NOT NULL DEFAULT '건',
                reward TEXT NOT NULL DEFAULT '',
                deadline TEXT NOT NULL DEFAULT '',
                memo TEXT NOT NULL DEFAULT '',
                sort_order INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS gacha_boards (
                id TEXT PRIMARY KEY,
                month TEXT NOT NULL,
                title TEXT NOT NULL,
                total_slots INTEGER NOT NULL DEFAULT 30,
                prizes_json TEXT NOT NULL DEFAULT '[]',
                slots_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS gacha_draws (
                board_id TEXT NOT NULL,
                slot_no INTEGER NOT NULL,
                month TEXT NOT NULL,
                staff_id TEXT NOT NULL,
                staff_name TEXT NOT NULL,
                rank TEXT NOT NULL,
                label TEXT NOT NULL,
                drawn_at TEXT NOT NULL,
                PRIMARY KEY (board_id, slot_no)
            );
            CREATE TABLE IF NOT EXISTS push_subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role TEXT NOT NULL,
                user_id TEXT NOT NULL,
                endpoint TEXT NOT NULL UNIQUE,
                p256dh TEXT NOT NULL,
                auth TEXT NOT NULL,
                muted INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chat_reads (
                role TEXT NOT NULL,
                user_id TEXT NOT NULL,
                channel TEXT NOT NULL,
                last_read_ts TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (role, user_id, channel)
            );
            -- 조회 경로(월별 일마감·채팅 폴링·안읽음 집계)에 맞춘 인덱스
            CREATE INDEX IF NOT EXISTS idx_daily_closes_month ON daily_closes(month);
            CREATE INDEX IF NOT EXISTS idx_daily_closes_month_branch ON daily_closes(month, branch);
            CREATE INDEX IF NOT EXISTS idx_posts_channel_created ON posts(channel, created_at);
            CREATE INDEX IF NOT EXISTS idx_posts_created ON posts(created_at);
            CREATE INDEX IF NOT EXISTS idx_post_comments_post ON post_comments(post_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_paybacks_month ON paybacks(month);
            CREATE INDEX IF NOT EXISTS idx_schedules_date ON schedules(date);
            CREATE INDEX IF NOT EXISTS idx_gacha_draws_month ON gacha_draws(month);
            """
        )
        # Lightweight migration for DBs created before pnl_branch.tax / .payback existed
        pnl_cols = [r[1] for r in conn.execute("PRAGMA table_info(pnl_branch)").fetchall()]
        if pnl_cols and "tax" not in pnl_cols:
            conn.execute("ALTER TABLE pnl_branch ADD COLUMN tax INTEGER NOT NULL DEFAULT 0")
        if pnl_cols and "payback" not in pnl_cols:
            conn.execute("ALTER TABLE pnl_branch ADD COLUMN payback INTEGER NOT NULL DEFAULT 0")
        # Safe migration for DBs created before posts.image_data (활동방 사진 첨부) existed
        post_cols = [r[1] for r in conn.execute("PRAGMA table_info(posts)").fetchall()]
        if post_cols and "image_data" not in post_cols:
            conn.execute("ALTER TABLE posts ADD COLUMN image_data TEXT NOT NULL DEFAULT ''")
        # Safe migration for DBs created before meetings.image_data (회의록 사진 첨부) existed
        meet_cols = [r[1] for r in conn.execute("PRAGMA table_info(meetings)").fetchall()]
        if meet_cols and "image_data" not in meet_cols:
            conn.execute("ALTER TABLE meetings ADD COLUMN image_data TEXT NOT NULL DEFAULT ''")
        # Safe migration for extra_subsidy (추가지원금) & dealer_subsidy (유통망지원금)
        dc_cols = [r[1] for r in conn.execute("PRAGMA table_info(daily_closes)").fetchall()]
        if dc_cols and "extra_subsidy" not in dc_cols:
            conn.execute("ALTER TABLE daily_closes ADD COLUMN extra_subsidy INTEGER NOT NULL DEFAULT 0")
        if dc_cols and "dealer_subsidy" not in dc_cols:
            conn.execute("ALTER TABLE daily_closes ADD COLUMN dealer_subsidy INTEGER NOT NULL DEFAULT 0")
        if dc_cols and "addon_memo" not in dc_cols:
            conn.execute("ALTER TABLE daily_closes ADD COLUMN addon_memo TEXT NOT NULL DEFAULT ''")
        # Safe migration for payroll.perf_pay (성과보수액) & payroll.other_deduct (기타차감액)
        pay_cols = [r[1] for r in conn.execute("PRAGMA table_info(payroll)").fetchall()]
        if pay_cols and "perf_pay" not in pay_cols:
            conn.execute("ALTER TABLE payroll ADD COLUMN perf_pay INTEGER NOT NULL DEFAULT 0")
        if pay_cols and "other_deduct" not in pay_cols:
            conn.execute("ALTER TABLE payroll ADD COLUMN other_deduct INTEGER NOT NULL DEFAULT 0")
        # Safe migration for promotions.branch & promotions.metric (매장별 자동 실적 집계)
        promo_cols = [r[1] for r in conn.execute("PRAGMA table_info(promotions)").fetchall()]
        if promo_cols and "branch" not in promo_cols:
            conn.execute("ALTER TABLE promotions ADD COLUMN branch TEXT NOT NULL DEFAULT '전체'")
        if promo_cols and "metric" not in promo_cols:
            conn.execute("ALTER TABLE promotions ADD COLUMN metric TEXT NOT NULL DEFAULT 'manual'")
        # 2027-01-02 규민님 확정: 퀵비(quick_fee)를 최종 마감정산에서 차감한다.
        # 기존 건 중 quick_fee != 0 인 건만 final_sum 컬럼만 안전하게 재계산한다(다른 컬럼 불변).
        qf_done = conn.execute("SELECT v FROM meta WHERE k='quickfee_in_final_v1'").fetchone()
        if not qf_done:
            qf_rows = conn.execute(
                """SELECT id, after_tax, cash, used_phone, grade, quick_fee, next_pay,
                          extra_subsidy, dealer_subsidy, final_sum
                   FROM daily_closes WHERE quick_fee != 0"""
            ).fetchall()
            for qr in qf_rows:
                new_final = (
                    qr["after_tax"] + qr["cash"] + qr["used_phone"] - qr["grade"]
                    - qr["quick_fee"] - qr["next_pay"]
                    + int(qr["extra_subsidy"] or 0) + int(qr["dealer_subsidy"] or 0)
                )
                if new_final != qr["final_sum"]:
                    conn.execute("UPDATE daily_closes SET final_sum=? WHERE id=?", (new_final, qr["id"]))
            conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('quickfee_in_final_v1', '1')")
        cur = conn.execute("SELECT v FROM meta WHERE k='initialized'").fetchone()
        if not cur:
            seed_samples(conn)
            conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('initialized', '1')")
        conn.commit()
    finally:
        conn.close()


def seed_samples(conn):
    conn.execute("DELETE FROM payroll")
    conn.execute("DELETE FROM staff")
    conn.execute("DELETE FROM schedules")
    conn.execute("DELETE FROM meetings")

    # Claim codes are generated at runtime — never hardcoded in source control.
    used_codes = set()

    def sample_code():
        while True:
            c = f"{secrets.randbelow(900000) + 100000}"
            if c not in used_codes:
                used_codes.add(c)
                return c

    staff_rows = [
        ("st_1", "김민수", "운영 실장", 0, "combo", 5.0, 50000, 3.3, "010-0000-0001", "예시: 매출 5% + 건당 5만원 (3.3% 원천징수)", sample_code(), None, 1),
        ("st_2", "박서연", "예약 매니저", 0, "rate", 4.0, 0, 3.3, "010-0000-0002", "예시: 담당 매출 4% 인센티브", sample_code(), None, 2),
        ("st_3", "이준호", "현지 케어", 0, "per_deal", 0.0, 80000, 0.0, "010-0000-0003", "예시: 건당 8만원 정산", sample_code(), None, 3),
    ]
    conn.executemany(
        """INSERT INTO staff (id, name, role, base, inc_type, inc_rate, inc_per_deal, tax_rate, phone, memo, claim_code, bound_user, sort_order)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        staff_rows,
    )

    pay_rows = [
        ("2026-12", "st_1", 18000000, 6, 200000, 0, 0, "연말 풀빌라 단체 예약 반영"),
        ("2026-12", "st_2", 12500000, 5, 0, 0, 1, "1차 정산 완료"),
        ("2026-12", "st_3", 0, 11, 100000, 0, 0, "야간 픽업 수당 포함"),
    ]
    conn.executemany(
        """INSERT INTO payroll (month, staff_id, sales, deals, bonus, deduct_extra, paid, memo)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        pay_rows,
    )

    sched_rows = [
        ("sc_1", "2026-12-31", "16:00", "meeting", "전체", "연말 마감 · 1월 프로모션 점검 회의", 0),
        ("sc_2", "2027-01-01", "10:00", "work", "박서연", "신정 카톡 예약 문의 당직", 0),
        ("sc_3", "2027-01-02", "14:00", "booking", "이준호", "벨라 루체 빌라 체크인 안내", 0),
        ("sc_4", "2027-01-03", "", "off", "김민수", "정기 휴무", 0),
    ]
    conn.executemany(
        """INSERT INTO schedules (id, date, time, type, staff_name, title, done)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        sched_rows,
    )

    actions = [
        {"text": "1월 당직 스케줄 확정", "done": True},
        {"text": "연말 예약 건 인센티브 내역 대조", "done": False},
        {"text": "신규 거래처 수수료표 공유", "done": False},
    ]
    conn.execute(
        """INSERT INTO meetings (id, date, title, attendees, notes, actions_json)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            "mt_1",
            "2026-12-30",
            "12월 마감 및 1월 급여·인센 기준 점검",
            "이규민, 김민수, 박서연",
            "1) 1월 성수기 단체 풀빌라 예약 집중 대응\n2) 예약 확정 기준 인센티브 정산일 매월 5일로 통일\n3) 인스타·유튜브 유입 문의 태그 기록 시작",
            json.dumps(actions, ensure_ascii=False),
        ),
    )
    conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('is_sample', '1')")


def calc_payroll(staff_row, pay_row):
    base = int(staff_row["base"] or 0)
    sales = int(pay_row["sales"] or 0) if pay_row else 0
    deals = int(pay_row["deals"] or 0) if pay_row else 0
    perf_pay = int(pay_row["perf_pay"] or 0) if pay_row and "perf_pay" in pay_row.keys() else 0
    other_deduct = int(pay_row["other_deduct"] or 0) if pay_row and "other_deduct" in pay_row.keys() else 0
    bonus = int(pay_row["bonus"] or 0) if pay_row else 0
    deduct_extra = int(pay_row["deduct_extra"] or 0) if pay_row else 0
    inc_type = staff_row["inc_type"] or "none"
    inc_rate = float(staff_row["inc_rate"] or 0)
    inc_per_deal = int(staff_row["inc_per_deal"] or 0)
    tax_rate = float(staff_row["tax_rate"] or 0)

    incentive = 0
    if inc_type == "rate":
        incentive = round(sales * inc_rate / 100.0)
    elif inc_type == "per_deal":
        incentive = round(deals * inc_per_deal)
    elif inc_type == "combo":
        incentive = round(sales * inc_rate / 100.0 + deals * inc_per_deal)

    gross = base + incentive + perf_pay + bonus
    tax = round(gross * tax_rate / 100.0)
    deduct = tax + other_deduct + deduct_extra
    net = max(0, gross - deduct)
    return {
        "base": base,
        "sales": sales,
        "deals": deals,
        "perfPay": perf_pay,
        "otherDeduct": other_deduct,
        "incentive": incentive,
        "bonus": bonus,
        "gross": gross,
        "tax": tax,
        "deductExtra": deduct_extra,
        "deduct": deduct,
        "net": net,
        "paid": bool(pay_row["paid"]) if pay_row else False,
        "memo": (pay_row["memo"] or "") if pay_row else "",
    }


def calc_daily_close(d):
    usim = int(d.get("usim", 0) or 0)
    rb = int(d.get("rb", 0) or 0)
    extra = int(d.get("extra", 0) or 0)
    free = int(d.get("free", 0) or 0)
    addon = int(d.get("addon", 0) or 0)
    cash = int(d.get("cash", 0) or 0)
    used_phone = int(d.get("usedPhone", 0) or 0)
    grade = int(d.get("grade", 0) or 0)
    quick_fee = int(d.get("quickFee", 0) or 0)
    next_pay = int(d.get("nextPay", 0) or 0)
    gross = usim + rb + extra + free + addon
    # Exact Excel match: positive gross -> 85% after tax; negative refund/clawback stays 100% verbatim
    after_tax = round(gross * 0.85) if gross > 0 else gross
    # 2027-01-02 규민님 확정: 최종 마감정산 = 세금뗀후 + 현금 + 중고폰 - 그레이드 - 퀵비 - 익월대납.
    # (원본 엑셀 AA 수식 =U+V+W-X-Z 에는 Y열 퀵비가 빠져 있었으나, 앱에서는 퀵비를 차감하기로 확정)
    final_sum = after_tax + cash + used_phone - grade - quick_fee - next_pay
    return usim, rb, extra, free, addon, cash, used_phone, grade, quick_fee, next_pay, gross, after_tax, final_sum


def dc_to_dict(r):
    return {
        "id": r["id"],
        "month": r["month"],
        "date": r["date"],
        "branch": r["branch"],
        "seller": r["seller"],
        "vendor": r["vendor"],
        "contractType": r["contract_type"],
        "customer": r["customer"],
        "carrier": r["carrier"],
        "model": r["model"],
        "plan": r["plan"],
        "joinType": r["join_type"],
        "usim": r["usim"],
        "rb": r["rb"],
        "extra": r["extra"],
        "free": r["free"],
        "addon": r["addon"],
        "cash": r["cash"],
        "usedPhone": r["used_phone"],
        "grade": r["grade"],
        "quickFee": r["quick_fee"],
        "nextPay": r["next_pay"],
        "extraSubsidy": (r["extra_subsidy"] if "extra_subsidy" in r.keys() else 0) or 0,
        "dealerSubsidy": (r["dealer_subsidy"] if "dealer_subsidy" in r.keys() else 0) or 0,
        "addonMemo": (r["addon_memo"] if "addon_memo" in r.keys() else "") or "",
        "gross": r["gross"],
        "afterTax": r["after_tax"],
        "finalSum": r["final_sum"],
        "memo": r["memo"],
        "createdBy": r["created_by"],
    }


def make_code(conn):
    for _ in range(30):
        code = f"{secrets.randbelow(900000) + 100000}"
        row = conn.execute("SELECT 1 FROM staff WHERE claim_code=?", (code,)).fetchone()
        if not row:
            return code
    return str(int(time.time()))[-6:]


def caller_role():
    role = session.get("role")
    return role if role in ("owner", "member") else None


def caller_user():
    return session.get("user") or ""


def is_owner():
    return caller_role() == "owner"


# Public API paths that do not require a signed-in session.
PUBLIC_API_PATHS = {
    "/api/load",
    "/api/health",
    "/api/auth/status",
    "/api/login/owner",
    "/api/login/staff",
    "/api/logout",
}


@app.before_request
def require_api_session():
    """Block every /api/* route except the public auth ones. No header bypass exists."""
    path = request.path
    if request.method == "OPTIONS":
        return None
    if path.startswith("/api/") and path not in PUBLIC_API_PATHS:
        if caller_role() is None:
            return jsonify(ok=False, error="로그인이 필요합니다."), 401
    return None

def staff_to_dict(r, include_secret=False):
    d = {
        "id": r["id"],
        "name": r["name"],
        "role": r["role"],
        "base": r["base"],
        "incType": r["inc_type"],
        "incRate": r["inc_rate"],
        "incPerDeal": r["inc_per_deal"],
        "taxRate": r["tax_rate"],
        "phone": r["phone"],
        "memo": r["memo"],
        "isBound": bool(r["bound_user"]),
    }
    if include_secret:
        d["claimCode"] = r["claim_code"]
    return d


def sched_to_dict(r):
    return {
        "id": r["id"],
        "date": r["date"],
        "time": r["time"],
        "type": r["type"],
        "staff": r["staff_name"],
        "title": r["title"],
        "done": bool(r["done"]),
    }


def meet_to_dict(r):
    try:
        actions = json.loads(r["actions_json"] or "[]")
    except Exception:
        actions = []
    keys = r.keys()
    image_data = (r["image_data"] if "image_data" in keys else "") or ""
    image_len = int(r["image_len"] or 0) if "image_len" in keys else len(image_data)
    return {
        "id": r["id"],
        "date": r["date"],
        "title": r["title"],
        "attendees": r["attendees"],
        "notes": r["notes"],
        "actions": actions,
        # 목록 응답에는 base64 본문을 싣지 않고, /api/meetings/<id>/image 로 따로 받는다.
        "imageData": image_data,
        "hasImage": bool(image_len or image_data),
        "imageVer": int(image_len or len(image_data) or 0),
    }


# ---------------------------------------------------------------------------
# Static files / PWA assets
# ---------------------------------------------------------------------------
@app.get("/")
def serve_index():
    resp = send_from_directory(STATIC_DIR, "index.html", max_age=0)
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/manifest.json")
def serve_manifest():
    resp = send_from_directory(STATIC_DIR, "manifest.json", mimetype="application/manifest+json", max_age=3600)
    return resp


@app.get("/sw.js")
def serve_sw():
    resp = send_from_directory(STATIC_DIR, "sw.js", mimetype="application/javascript", max_age=0)
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp


@app.get("/icon-192.png")
def serve_icon_192():
    return send_from_directory(STATIC_DIR, "icon-192.png", mimetype="image/png", max_age=86400)


@app.get("/icon-512.png")
def serve_icon_512():
    return send_from_directory(STATIC_DIR, "icon-512.png", mimetype="image/png", max_age=86400)


@app.get("/hero-banner.png")
def serve_hero_banner():
    return send_from_directory(STATIC_DIR, "hero-banner.png", mimetype="image/png", max_age=86400)


# ---------------------------------------------------------------------------
# Authentication (server-side session cookies)
# ---------------------------------------------------------------------------
@app.post("/api/login/owner")
def api_login_owner():
    init_db()
    if not OWNER_PASSWORD:
        return jsonify(ok=False, error="OWNER_PASSWORD 환경변수가 설정되지 않았습니다. 서버 설정을 확인해 주세요."), 503
    data = request.get_json(silent=True) or {}
    password = str(data.get("password", ""))
    if not password or not hmac.compare_digest(password.encode("utf-8"), OWNER_PASSWORD.encode("utf-8")):
        return jsonify(ok=False, error="비밀번호가 맞지 않습니다."), 401
    session.clear()
    session["role"] = "owner"
    session["user"] = "owner"
    session.permanent = True
    return jsonify(ok=True, role="owner", name="사장님")


@app.post("/api/login/staff")
def api_login_staff():
    init_db()
    data = request.get_json(silent=True) or {}
    code = str(data.get("code", "")).strip()
    if not code:
        return jsonify(ok=False, error="6자리 코드를 입력해 주세요."), 400
    conn = get_conn()
    try:
        target = conn.execute("SELECT id, name FROM staff WHERE claim_code=?", (code,)).fetchone()
        if not target:
            return jsonify(ok=False, error="코드가 맞지 않습니다. 사장님께 본인 6자리 코드를 확인해 주세요."), 401
        conn.execute(
            "UPDATE staff SET bound_user=? WHERE id=? AND (bound_user IS NULL OR bound_user='')",
            (target["id"], target["id"]),
        )
        conn.commit()
        session.clear()
        session["role"] = "member"
        session["user"] = target["id"]
        session.permanent = True
        return jsonify(ok=True, role="member", name=target["name"])
    finally:
        conn.close()


@app.post("/api/logout")
def api_logout():
    session.clear()
    return jsonify(ok=True)


@app.get("/api/auth/status")
def api_auth_status():
    init_db()
    role = caller_role()
    if role is None:
        return jsonify(authenticated=False, role=None, name=None)
    if role == "owner":
        return jsonify(authenticated=True, role="owner", name="사장님")
    conn = get_conn()
    try:
        me = conn.execute("SELECT name FROM staff WHERE id=?", (caller_user(),)).fetchone()
    finally:
        conn.close()
    if not me:
        session.clear()
        return jsonify(authenticated=False, role=None, name=None)
    return jsonify(authenticated=True, role="member", name=me["name"])


# IMPORTANT: /api/load is delivered to everyone who opens the app.
# NEVER return salary figures, staff codes, or private notes here!
@app.get("/api/health")
def api_health():
    """Public non-PII storage health endpoint for disk-capacity monitoring."""
    import shutil
    db_path = resolve_db_path()
    db_dir = os.path.dirname(os.path.abspath(db_path)) or "."
    db_mb = round(os.path.getsize(db_path) / (1024 * 1024), 2) if os.path.exists(db_path) else 0.0
    try:
        du = shutil.disk_usage(db_dir)
        total_mb = round(du.total / (1024 * 1024), 1)
        used_mb = round(du.used / (1024 * 1024), 1)
        free_mb = round(du.free / (1024 * 1024), 1)
        used_pct = round((du.used / du.total) * 100.0, 1) if du.total > 0 else 0.0
    except Exception:
        total_mb = used_mb = free_mb = used_pct = 0.0
    return jsonify(
        ok=True,
        version=APP_VERSION,
        dbMb=db_mb,
        diskTotalMb=total_mb,
        diskUsedMb=used_mb,
        diskFreeMb=free_mb,
        diskUsedPct=used_pct,
    )


@app.get("/api/load")
def api_load():
    init_db()
    conn = get_conn()
    try:
        sample = conn.execute("SELECT v FROM meta WHERE k='is_sample'").fetchone()
        return jsonify(
            company="하나컴퍼니",
            requiresAuth=True,
            isSample=bool(sample and sample["v"] == "1"),
        )
    finally:
        conn.close()


def _get_manager_ids(conn):
    row = conn.execute("SELECT v FROM meta WHERE k='manager_room_members'").fetchone()
    if not row or not row["v"]:
        return []
    try:
        arr = json.loads(row["v"])
        return [str(x).strip() for x in arr if str(x).strip()] if isinstance(arr, list) else []
    except Exception:
        return []


def _can_access_manager_room(conn, role, user_id):
    if role == "owner":
        return True
    if role != "member" or not user_id:
        return False
    return str(user_id) in set(_get_manager_ids(conn))


@app.get("/api/manager-room/members")
def api_manager_members_get():
    if not is_owner():
        return jsonify(ok=False, error="대표자만 점장방 초대 목록을 관리할 수 있습니다."), 403
    init_db()
    conn = get_conn()
    try:
        staff_rows = conn.execute("SELECT id, name, role FROM staff ORDER BY sort_order ASC, id ASC").fetchall()
        invited = set(_get_manager_ids(conn))
        return jsonify(
            ok=True,
            members=[{"id": r["id"], "name": r["name"], "role": r["role"], "invited": r["id"] in invited} for r in staff_rows],
            invitedIds=list(invited),
        )
    finally:
        conn.close()


@app.post("/api/manager-room/members")
def api_manager_members_set():
    if not is_owner():
        return jsonify(ok=False, error="대표자만 점장방 초대 권한을 변경할 수 있습니다."), 403
    init_db()
    d = request.get_json(silent=True) or {}
    ids = d.get("staffIds", [])
    if not isinstance(ids, list):
        return jsonify(ok=False, error="잘못된 요청입니다."), 400
    clean = sorted({str(x).strip() for x in ids if str(x).strip()})
    conn = get_conn()
    try:
        valid = {r["id"] for r in conn.execute("SELECT id FROM staff").fetchall()}
        final_ids = [x for x in clean if x in valid]
        conn.execute(
            "INSERT OR REPLACE INTO meta (k, v) VALUES ('manager_room_members', ?)",
            (json.dumps(final_ids, ensure_ascii=False),),
        )
        conn.commit()
        return jsonify(ok=True, invitedIds=final_ids)
    finally:
        conn.close()


@app.get("/api/me")
def api_me():
    init_db()
    role = caller_role()
    user_id = caller_user()
    month = request.args.get("month", "2026-12")
    conn = get_conn()
    try:
        sample_row = conn.execute("SELECT v FROM meta WHERE k='is_sample'").fetchone()
        is_sample = bool(sample_row and sample_row["v"] == "1")
        scheds = [
            sched_to_dict(r)
            for r in conn.execute("SELECT * FROM schedules ORDER BY date ASC, time ASC").fetchall()
        ]
        meets = [
            meet_to_dict(r)
            for r in conn.execute(
                "SELECT id, date, title, attendees, notes, actions_json, length(image_data) AS image_len FROM meetings ORDER BY date DESC, id DESC"
            ).fetchall()
        ]
        promos = []
        agg_cache = {}
        def _branch_month_agg(mo, br):
            key = (mo, br)
            if key not in agg_cache:
                if br and br != "전체":
                    row_a = conn.execute(
                        "SELECT COUNT(*) AS cnt, COALESCE(SUM(final_sum), 0) AS sum_final FROM daily_closes WHERE month=? AND branch=?",
                        (mo, br),
                    ).fetchone()
                else:
                    row_a = conn.execute(
                        "SELECT COUNT(*) AS cnt, COALESCE(SUM(final_sum), 0) AS sum_final FROM daily_closes WHERE month=?",
                        (mo,),
                    ).fetchone()
                agg_cache[key] = (int(row_a["cnt"] or 0), int(row_a["sum_final"] or 0))
            return agg_cache[key]

        for r in conn.execute(
            "SELECT * FROM promotions ORDER BY month DESC, CASE branch WHEN '전체' THEN 0 ELSE 1 END, branch ASC, sort_order ASC, id DESC"
        ).fetchall():
            br = (r["branch"] or "전체").strip() or "전체"
            metric = (r["metric"] or "manual").strip() or "manual"
            unit = (r["unit"] or "건").strip() or "건"
            cnt_val, sum_val = _branch_month_agg(r["month"], br)
            if metric == "deals":
                effective_val = cnt_val
            elif metric == "sales":
                effective_val = round(sum_val / 10000) if unit == "만원" else sum_val
            else:
                effective_val = int(r["current_value"] or 0)
            promos.append({
                "id": r["id"],
                "month": r["month"],
                "branch": br,
                "metric": metric,
                "title": r["title"],
                "targetValue": r["target_value"],
                "currentValue": effective_val,
                "manualValue": r["current_value"],
                "autoDeals": cnt_val,
                "autoSales": sum_val,
                "unit": unit,
                "reward": r["reward"],
                "deadline": r["deadline"],
                "memo": r["memo"],
                "sortOrder": r["sort_order"],
                "updatedAt": r["updated_at"],
            })
        today = today_kst()
        att_rows = conn.execute(
            """SELECT a.date, a.staff_id, a.clock_in, a.clock_out, a.note, s.name, s.role
               FROM attendance a LEFT JOIN staff s ON s.id = a.staff_id
               ORDER BY a.date DESC, a.clock_in DESC LIMIT 80"""
        ).fetchall()
        all_today_att = {
            r["staff_id"]: {
                "date": r["date"],
                "staffId": r["staff_id"],
                "name": r["name"] or "",
                "role": r["role"] or "",
                "clockIn": r["clock_in"],
                "clockOut": r["clock_out"],
                "note": r["note"],
            }
            for r in att_rows
            if r["date"] == today
        }
        recent_att = [
            {
                "date": r["date"],
                "staffId": r["staff_id"],
                "name": r["name"] or "",
                "role": r["role"] or "",
                "clockIn": r["clock_in"],
                "clockOut": r["clock_out"],
                "note": r["note"],
            }
            for r in att_rows
        ]

        if role == "owner":
            staff_rows = conn.execute("SELECT * FROM staff ORDER BY sort_order ASC, id ASC").fetchall()
            active_ids = set()
            for q in (
                "SELECT DISTINCT user_id FROM push_subscriptions WHERE role='member'",
                "SELECT DISTINCT user_id FROM chat_reads WHERE role='member'",
                "SELECT DISTINCT author_user FROM posts WHERE author_role='member'",
                "SELECT DISTINCT staff_id FROM attendance",
                "SELECT DISTINCT staff_id FROM gacha_draws",
            ):
                try:
                    for row in conn.execute(q).fetchall():
                        if row[0]:
                            active_ids.add(row[0])
                except Exception:
                    pass
            staff_out = []
            for r in staff_rows:
                sd = staff_to_dict(r, include_secret=True)
                if r["id"] in active_ids:
                    sd["isBound"] = True
                staff_out.append(sd)
            payroll_out = {}
            payroll_net_total = 0
            payroll_gross_total = 0
            for r in staff_rows:
                p = conn.execute(
                    "SELECT * FROM payroll WHERE month=? AND staff_id=?", (month, r["id"])
                ).fetchone()
                c = calc_payroll(r, p)
                payroll_out[r["id"]] = c
                payroll_net_total += c["net"]
                payroll_gross_total += c["gross"]
            pnl_branches = {}
            for br in BRANCHES:
                row = conn.execute(
                    "SELECT * FROM pnl_branch WHERE month=? AND branch=?", (month, br)
                ).fetchone()
                pnl_branches[br] = {
                    "branch": br,
                    "revenue": row["revenue"] if row else 0,
                    "labor": row["labor"] if row else 0,
                    "utilities": row["utilities"] if row else 0,
                    "card": row["card"] if row else 0,
                    "rent": row["rent"] if row else 0,
                    "internet": row["internet"] if row else 0,
                    "quickDelivery": row["quick_delivery"] if row else 0,
                    "mgmtFee": row["mgmt_fee"] if row else 0,
                    "printer": row["printer"] if row else 0,
                    "s1": row["s1"] if row else 0,
                    "tax": (row["tax"] if "tax" in row.keys() else 0) if row else 0,
                    "payback": (row["payback"] if "payback" in row.keys() else 0) if row else 0,
                    "etc": row["etc"] if row else 0,
                    "memo": (row["memo"] or "") if row else "",
                }
            dc_rows = conn.execute(
                "SELECT * FROM daily_closes WHERE month=? ORDER BY date DESC, id DESC LIMIT 2000",
                (month,),
            ).fetchall()
            daily_closes = [dc_to_dict(r) for r in dc_rows]
            post_rows = conn.execute(
                f"SELECT {POST_LIST_COLS} FROM posts ORDER BY created_at DESC, id DESC LIMIT 120"
            ).fetchall()
            cmt_rows = conn.execute(
                "SELECT * FROM post_comments ORDER BY created_at ASC, id ASC"
            ).fetchall()
            cmt_map = {}
            for cr in cmt_rows:
                cmt_map.setdefault(cr["post_id"], []).append({
                    "id": cr["id"],
                    "authorName": cr["author_name"],
                    "isMine": cr["author_user"] == user_id,
                    "body": cr["body"],
                    "createdAt": cr["created_at"],
                })
            posts_out = [
                {
                    "id": r["id"],
                    "channel": r["channel"],
                    "authorName": "익명" if r["is_anon"] else r["author_name"],
                    "realAuthorName": r["author_name"] if is_owner() else "",
                    "isAnon": bool(r["is_anon"]),
                    "isMine": r["author_user"] == user_id,
                    "title": r["title"],
                    "body": r["body"],
                    "status": r["status"],
                    "imageData": "",
                    "hasImage": bool(r["image_len"]),
                    "imageVer": int(r["image_len"] or 0),
                    "createdAt": r["created_at"],
                    "comments": cmt_map.get(r["id"], []),
                }
                for r in post_rows
            ]
            payback_rows = conn.execute(
                "SELECT * FROM paybacks WHERE month=? ORDER BY paid ASC, date DESC, id DESC LIMIT 1000",
                (month,),
            ).fetchall()
            paybacks_out = [
                {
                    "id": r["id"],
                    "month": r["month"],
                    "date": r["date"],
                    "branch": r["branch"],
                    "customer": r["customer"],
                    "bankAccount": r["bank_account"],
                    "amount": r["amount"],
                    "seller": r["seller"],
                    "paid": bool(r["paid"]),
                    "memo": r["memo"],
                }
                for r in payback_rows
            ]
            return jsonify(
                role="owner",
                month=month,
                today=today,
                isSample=is_sample,
                branches=BRANCHES,
                staff=staff_out,
                payroll=payroll_out,
                payrollNetTotal=payroll_net_total,
                payrollGrossTotal=payroll_gross_total,
                pnlBranches=pnl_branches,
                dailyCloses=daily_closes,
                posts=posts_out,
                paybacks=paybacks_out,
                schedules=scheds,
                promotions=promos,
                meetings=meets,
                canAccessManagerRoom=True,
                managerRoomMembers=_get_manager_ids(conn),
                todayAttendance=all_today_att,
                recentAttendance=recent_att,
            )

        # Member (employee): strictly ONLY their own record (session user == staff.id)!
        me_row = conn.execute("SELECT * FROM staff WHERE id=?", (user_id,)).fetchone()
        if not me_row:
            session.clear()
            return jsonify(ok=False, error="직원 정보를 찾을 수 없습니다. 다시 로그인해 주세요."), 401

        p = conn.execute(
            "SELECT * FROM payroll WHERE month=? AND staff_id=?", (month, me_row["id"])
        ).fetchone()
        # Employees see shared team day-offs + their own schedules + team ("전체") schedules
        shared_scheds = [
            s for s in scheds if s["type"] == "off" or s["staff"] in ("전체", me_row["name"])
        ]
        my_att_today = all_today_att.get(me_row["id"]) or {"date": today, "staffId": me_row["id"], "clockIn": "", "clockOut": "", "note": ""}
        my_recent_att = [x for x in recent_att if x["staffId"] == me_row["id"]][:15]
        # Employees see daily closes they submitted (keeps customer privacy tight)
        my_dc_rows = conn.execute(
            "SELECT * FROM daily_closes WHERE month=? AND (created_by=? OR seller=?) ORDER BY date DESC, id DESC LIMIT 100",
            (month, user_id, me_row["name"]),
        ).fetchall()
        can_mgr = _can_access_manager_room(conn, role, user_id)
        if can_mgr:
            post_rows = conn.execute(
                f"SELECT {POST_LIST_COLS} FROM posts ORDER BY created_at DESC, id DESC LIMIT 120"
            ).fetchall()
        else:
            post_rows = conn.execute(
                f"SELECT {POST_LIST_COLS} FROM posts WHERE channel != 'manager' ORDER BY created_at DESC, id DESC LIMIT 120"
            ).fetchall()
        cmt_rows = conn.execute(
            "SELECT * FROM post_comments ORDER BY created_at ASC, id ASC"
        ).fetchall()
        cmt_map = {}
        for cr in cmt_rows:
            cmt_map.setdefault(cr["post_id"], []).append({
                "id": cr["id"],
                "authorName": cr["author_name"],
                "isMine": cr["author_user"] == user_id,
                "body": cr["body"],
                "createdAt": cr["created_at"],
            })
        posts_out = [
            {
                "id": r["id"],
                "channel": r["channel"],
                "authorName": "익명" if r["is_anon"] else r["author_name"],
                "isAnon": bool(r["is_anon"]),
                "isMine": r["author_user"] == user_id,
                "title": r["title"],
                "body": r["body"],
                "status": r["status"],
                "imageData": "",
                "hasImage": bool(r["image_len"]),
                "imageVer": int(r["image_len"] or 0),
                "createdAt": r["created_at"],
                "comments": cmt_map.get(r["id"], []),
            }
            for r in post_rows
        ]
        return jsonify(
            role="member",
            bound=True,
            month=month,
            today=today,
            isSample=is_sample,
            branches=BRANCHES,
            me=staff_to_dict(me_row, include_secret=False),
            myPayroll=calc_payroll(me_row, p),
            dailyCloses=[dc_to_dict(r) for r in my_dc_rows],
            posts=posts_out,
            schedules=shared_scheds,
            promotions=promos,
            meetings=meets,
            canAccessManagerRoom=can_mgr,
            myTodayAttendance=my_att_today,
            myRecentAttendance=my_recent_att,
            teamTodayAttendance=[
                {
                    "name": s["name"],
                    "clockIn": all_today_att.get(s["id"], {}).get("clockIn", ""),
                    "clockOut": all_today_att.get(s["id"], {}).get("clockOut", ""),
                }
                for s in conn.execute("SELECT id, name FROM staff ORDER BY sort_order ASC, id ASC").fetchall()
            ],
        )
    finally:
        conn.close()


@app.post("/api/claim")
def api_claim():
    """Compatibility endpoint. In standalone mode the 6-digit login code *is* the login,
    so a signed-in member is already bound to their own staff record."""
    init_db()
    if caller_role() == "owner":
        return jsonify(ok=True, name="사장님")
    conn = get_conn()
    try:
        me = conn.execute("SELECT id, name FROM staff WHERE id=?", (caller_user(),)).fetchone()
        if not me:
            return jsonify(ok=False, error="직원 정보를 찾을 수 없습니다. 다시 로그인해 주세요."), 401
        return jsonify(ok=True, name=me["name"], alreadyBound=True)
    finally:
        conn.close()


@app.post("/api/staff")
def api_staff_save():
    if not is_owner():
        return jsonify(ok=False, error="대표자만 수정할 수 있습니다."), 403
    init_db()
    d = request.get_json(silent=True) or {}
    name = str(d.get("name", "")).strip()
    if not name:
        return jsonify(ok=False, error="이름을 입력해 주세요."), 400

    sid = str(d.get("id", "")).strip() or ("st_" + secrets.token_hex(4))
    conn = get_conn()
    try:
        existing = conn.execute("SELECT * FROM staff WHERE id=?", (sid,)).fetchone()
        if existing:
            code = existing["claim_code"]
            conn.execute(
                """UPDATE staff SET name=?, role=?, base=?, inc_type=?, inc_rate=?, inc_per_deal=?,
                   tax_rate=?, phone=?, memo=? WHERE id=?""",
                (
                    name,
                    str(d.get("role", "직원")).strip() or "직원",
                    int(d.get("base", 0) or 0),
                    str(d.get("incType", "none")),
                    float(d.get("incRate", 0) or 0),
                    int(d.get("incPerDeal", 0) or 0),
                    float(d.get("taxRate", 0) or 0),
                    str(d.get("phone", "")).strip(),
                    str(d.get("memo", "")).strip(),
                    sid,
                ),
            )
        else:
            code = make_code(conn)
            max_ord = conn.execute("SELECT COALESCE(MAX(sort_order),0) FROM staff").fetchone()[0]
            conn.execute(
                """INSERT INTO staff (id, name, role, base, inc_type, inc_rate, inc_per_deal, tax_rate, phone, memo, claim_code, bound_user, sort_order)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)""",
                (
                    sid,
                    name,
                    str(d.get("role", "직원")).strip() or "직원",
                    int(d.get("base", 0) or 0),
                    str(d.get("incType", "none")),
                    float(d.get("incRate", 0) or 0),
                    int(d.get("incPerDeal", 0) or 0),
                    float(d.get("taxRate", 0) or 0),
                    str(d.get("phone", "")).strip(),
                    str(d.get("memo", "")).strip(),
                    code,
                    max_ord + 1,
                ),
            )
        conn.commit()
        return jsonify(ok=True, id=sid, claimCode=code)
    finally:
        conn.close()


@app.post("/api/staff/<sid>/reset-code")
def api_staff_reset_code(sid):
    if not is_owner():
        return jsonify(ok=False, error="대표자만 가능합니다."), 403
    init_db()
    conn = get_conn()
    try:
        new_code = make_code(conn)
        conn.execute("UPDATE staff SET claim_code=?, bound_user=NULL WHERE id=?", (new_code, sid))
        conn.commit()
        return jsonify(ok=True, claimCode=new_code)
    finally:
        conn.close()


@app.delete("/api/staff/<sid>")
def api_staff_delete(sid):
    if not is_owner():
        return jsonify(ok=False, error="대표자만 삭제할 수 있습니다."), 403
    init_db()
    conn = get_conn()
    try:
        conn.execute("DELETE FROM payroll WHERE staff_id=?", (sid,))
        conn.execute("DELETE FROM staff WHERE id=?", (sid,))
        conn.commit()
        return jsonify(ok=True)
    finally:
        conn.close()


@app.post("/api/payroll")
def api_payroll_save():
    if not is_owner():
        return jsonify(ok=False, error="대표자만 수정할 수 있습니다."), 403
    init_db()
    d = request.get_json(silent=True) or {}
    month = str(d.get("month", "")).strip()
    sid = str(d.get("staffId", "")).strip()
    if not month or not sid:
        return jsonify(ok=False, error="월과 직원 정보가 필요합니다."), 400
    conn = get_conn()
    try:
        conn.execute(
            """INSERT INTO payroll (month, staff_id, sales, deals, perf_pay, other_deduct, bonus, deduct_extra, paid, memo)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(month, staff_id) DO UPDATE SET
                 sales=excluded.sales, deals=excluded.deals,
                 perf_pay=excluded.perf_pay, other_deduct=excluded.other_deduct,
                 bonus=excluded.bonus, deduct_extra=excluded.deduct_extra,
                 paid=excluded.paid, memo=excluded.memo""",
            (
                month,
                sid,
                int(d.get("sales", 0) or 0),
                int(d.get("deals", 0) or 0),
                int(d.get("perfPay", 0) or 0),
                int(d.get("otherDeduct", 0) or 0),
                int(d.get("bonus", 0) or 0),
                int(d.get("deductExtra", 0) or 0),
                1 if d.get("paid") else 0,
                str(d.get("memo", "")).strip(),
            ),
        )
        conn.commit()
        return jsonify(ok=True)
    finally:
        conn.close()


@app.post("/api/schedule")
def api_schedule_save():
    if not is_owner():
        return jsonify(ok=False, error="대표자만 등록·수정할 수 있습니다."), 403
    init_db()
    d = request.get_json(silent=True) or {}
    title = str(d.get("title", "")).strip()
    if not title:
        return jsonify(ok=False, error="일정 제목을 입력해 주세요."), 400
    scid = str(d.get("id", "")).strip() or ("sc_" + secrets.token_hex(4))
    conn = get_conn()
    try:
        conn.execute(
            """INSERT INTO schedules (id, date, time, type, staff_name, title, done)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 date=excluded.date, time=excluded.time, type=excluded.type,
                 staff_name=excluded.staff_name, title=excluded.title, done=excluded.done""",
            (
                scid,
                str(d.get("date", "2026-12-31")).strip(),
                str(d.get("time", "")).strip(),
                str(d.get("type", "work")).strip(),
                str(d.get("staff", "전체")).strip(),
                title,
                1 if d.get("done") else 0,
            ),
        )
        conn.commit()
        return jsonify(ok=True, id=scid)
    finally:
        conn.close()


@app.delete("/api/schedule/<scid>")
def api_schedule_delete(scid):
    if not is_owner():
        return jsonify(ok=False, error="대표자만 삭제할 수 있습니다."), 403
    init_db()
    conn = get_conn()
    try:
        conn.execute("DELETE FROM schedules WHERE id=?", (scid,))
        conn.commit()
        return jsonify(ok=True)
    finally:
        conn.close()


@app.post("/api/promotion")
def api_promotion_save():
    if not is_owner():
        return jsonify(ok=False, error="대표자만 프로모션을 등록·수정할 수 있습니다."), 403
    init_db()
    d = request.get_json(silent=True) or {}
    title = str(d.get("title", "")).strip()
    if not title:
        return jsonify(ok=False, error="프로모션 제목을 입력해 주세요."), 400
    pid = str(d.get("id", "")).strip() or ("pr_" + secrets.token_hex(4))
    month = str(d.get("month", "")).strip() or today_kst()[:7]
    branch = str(d.get("branch", "전체")).strip() or "전체"
    if branch not in (["전체"] + BRANCHES):
        branch = "전체"
    metric = str(d.get("metric", "deals")).strip().lower()
    if metric not in ("deals", "sales", "manual"):
        metric = "deals"
    target_val = max(0, _to_int(d.get("targetValue", 0)))
    current_val = max(0, _to_int(d.get("currentValue", 0)))
    default_unit = "만원" if metric == "sales" else "건"
    unit = str(d.get("unit", default_unit)).strip() or default_unit
    reward = str(d.get("reward", "")).strip()
    deadline = str(d.get("deadline", "")).strip()
    memo = str(d.get("memo", "")).strip()
    updated_at = datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    conn = get_conn()
    try:
        conn.execute(
            """INSERT INTO promotions (id, month, branch, metric, title, target_value, current_value, unit, reward, deadline, memo, sort_order, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
               ON CONFLICT(id) DO UPDATE SET
                 month=excluded.month,
                 branch=excluded.branch,
                 metric=excluded.metric,
                 title=excluded.title,
                 target_value=excluded.target_value,
                 current_value=excluded.current_value,
                 unit=excluded.unit,
                 reward=excluded.reward,
                 deadline=excluded.deadline,
                 memo=excluded.memo,
                 updated_at=excluded.updated_at""",
            (pid, month, branch, metric, title, target_val, current_val, unit, reward, deadline, memo, updated_at),
        )
        conn.commit()
        return jsonify(ok=True, id=pid)
    finally:
        conn.close()


@app.delete("/api/promotion/<pid>")
def api_promotion_delete(pid):
    if not is_owner():
        return jsonify(ok=False, error="대표자만 프로모션을 삭제할 수 있습니다."), 403
    init_db()
    conn = get_conn()
    try:
        conn.execute("DELETE FROM promotions WHERE id=?", (pid,))
        conn.commit()
        return jsonify(ok=True)
    finally:
        conn.close()


def _gacha_member_tickets(conn, month, staff_id, staff_name):
    row_e = conn.execute(
        "SELECT COUNT(*) AS cnt FROM daily_closes WHERE month=? AND (created_by=? OR seller=?)",
        (month, staff_id, staff_name),
    ).fetchone()
    row_u = conn.execute(
        "SELECT COUNT(*) AS cnt FROM gacha_draws WHERE month=? AND staff_id=?",
        (month, staff_id),
    ).fetchone()
    earned = int(row_e["cnt"] or 0)
    used = int(row_u["cnt"] or 0)
    return earned, used, max(0, earned - used)


@app.get("/api/gacha")
def api_gacha_get():
    init_db()
    role = caller_role()
    user_id = caller_user()
    if role not in ("owner", "member") or not user_id:
        return jsonify(ok=False, error="로그인이 필요합니다."), 401
    month = str(request.args.get("month", "")).strip() or today_kst()[:7]
    conn = get_conn()
    try:
        board = conn.execute(
            "SELECT * FROM gacha_boards WHERE month=? ORDER BY created_at DESC, id DESC LIMIT 1",
            (month,),
        ).fetchone()
        my_tickets = {"earned": 0, "used": 0, "remaining": 0}
        if role == "member":
            me = conn.execute("SELECT id, name FROM staff WHERE id=?", (user_id,)).fetchone()
            if me:
                e, u, r = _gacha_member_tickets(conn, month, me["id"], me["name"])
                my_tickets = {"earned": e, "used": u, "remaining": r}

        staff_tickets = []
        if role == "owner":
            for s in conn.execute("SELECT id, name FROM staff ORDER BY sort_order ASC, id ASC").fetchall():
                e, u, r = _gacha_member_tickets(conn, month, s["id"], s["name"])
                staff_tickets.append({"id": s["id"], "name": s["name"], "earned": e, "used": u, "remaining": r})

        if not board:
            return jsonify(ok=True, month=month, board=None, myTickets=my_tickets, staffTickets=staff_tickets, draws=[])

        prizes = json.loads(board["prizes_json"] or "[]")
        draw_rows = conn.execute(
            "SELECT * FROM gacha_draws WHERE board_id=? ORDER BY drawn_at DESC, slot_no DESC",
            (board["id"],),
        ).fetchall()
        draw_map = {int(r["slot_no"]): r for r in draw_rows}
        total = int(board["total_slots"] or 0)

        # NEVER reveal unopened slot prizes to clients!
        slots_out = []
        for n in range(1, total + 1):
            dr = draw_map.get(n)
            if dr:
                slots_out.append({
                    "slotNo": n,
                    "opened": True,
                    "rank": dr["rank"],
                    "label": dr["label"],
                    "staffName": dr["staff_name"],
                    "drawnAt": dr["drawn_at"],
                })
            else:
                slots_out.append({"slotNo": n, "opened": False})

        # Prize remaining summary (counts only, not slot positions)
        opened_rank_counts = {}
        for dr in draw_rows:
            k = (dr["rank"], dr["label"])
            opened_rank_counts[k] = opened_rank_counts.get(k, 0) + 1
        prize_summary = []
        for pr in prizes:
            rk = str(pr.get("rank", "")).strip()
            lb = str(pr.get("label", "")).strip()
            cnt = int(pr.get("count", 0))
            used_cnt = opened_rank_counts.get((rk, lb), 0)
            prize_summary.append({
                "rank": rk,
                "label": lb,
                "total": cnt,
                "remaining": max(0, cnt - used_cnt),
            })

        draws_out = [
            {
                "slotNo": int(r["slot_no"]),
                "staffName": r["staff_name"],
                "rank": r["rank"],
                "label": r["label"],
                "drawnAt": r["drawn_at"],
            }
            for r in draw_rows[:30]
        ]

        return jsonify(
            ok=True,
            month=month,
            board={
                "id": board["id"],
                "month": board["month"],
                "title": board["title"],
                "totalSlots": total,
                "openedCount": len(draw_rows),
                "remainingSlots": max(0, total - len(draw_rows)),
                "prizes": prize_summary,
                "slots": slots_out,
                "createdAt": board["created_at"],
            },
            myTickets=my_tickets,
            staffTickets=staff_tickets,
            draws=draws_out,
        )
    finally:
        conn.close()


@app.post("/api/gacha/board")
def api_gacha_board_create():
    if not is_owner():
        return jsonify(ok=False, error="대표자만 뽑기판을 만들 수 있습니다."), 403
    init_db()
    d = request.get_json(silent=True) or {}
    title = str(d.get("title", "")).strip() or "문방구 추억의 뽑기판"
    month = str(d.get("month", "")).strip() or today_kst()[:7]
    total_slots = max(5, min(200, _to_int(d.get("totalSlots", 30), 30)))
    raw_prizes = d.get("prizes", [])
    if not isinstance(raw_prizes, list):
        raw_prizes = []

    pool = []
    prizes_clean = []
    for pr in raw_prizes:
        if not isinstance(pr, dict):
            continue
        rk = str(pr.get("rank", "")).strip()
        lb = str(pr.get("label", "")).strip()
        cnt = max(0, _to_int(pr.get("count", 0)))
        if not rk or cnt <= 0:
            continue
        if len(pool) + cnt > total_slots:
            cnt = max(0, total_slots - len(pool))
        if cnt <= 0:
            continue
        prizes_clean.append({"rank": rk, "label": lb or rk, "count": cnt})
        for _ in range(cnt):
            pool.append({"rank": rk, "label": lb or rk})

    if len(pool) < total_slots:
        miss = total_slots - len(pool)
        prizes_clean.append({"rank": "꽝", "label": "다음 기회에!", "count": miss})
        for _ in range(miss):
            pool.append({"rank": "꽝", "label": "다음 기회에!"})

    rng = secrets.SystemRandom()
    rng.shuffle(pool)

    bid = "gb_" + secrets.token_hex(4)
    ts = datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    conn = get_conn()
    try:
        conn.execute(
            """INSERT INTO gacha_boards (id, month, title, total_slots, prizes_json, slots_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (bid, month, title, total_slots, json.dumps(prizes_clean, ensure_ascii=False), json.dumps(pool, ensure_ascii=False), ts),
        )
        conn.commit()
        return jsonify(ok=True, id=bid)
    finally:
        conn.close()


@app.delete("/api/gacha/board/<bid>")
def api_gacha_board_delete(bid):
    if not is_owner():
        return jsonify(ok=False, error="대표자만 뽑기판을 삭제할 수 있습니다."), 403
    init_db()
    conn = get_conn()
    try:
        conn.execute("DELETE FROM gacha_draws WHERE board_id=?", (bid,))
        conn.execute("DELETE FROM gacha_boards WHERE id=?", (bid,))
        conn.commit()
        return jsonify(ok=True)
    finally:
        conn.close()


@app.post("/api/gacha/draw")
def api_gacha_draw():
    init_db()
    role = caller_role()
    user_id = caller_user()
    if role != "member" or not user_id:
        return jsonify(ok=False, error="개통 실적을 올린 직원 계정으로 직접 뽑을 수 있어요."), 403
    d = request.get_json(silent=True) or {}
    bid = str(d.get("boardId", "")).strip()
    slot_no = _to_int(d.get("slotNo", 0))
    conn = get_conn()
    try:
        me = conn.execute("SELECT id, name FROM staff WHERE id=?", (user_id,)).fetchone()
        if not me:
            return jsonify(ok=False, error="직원 정보를 찾을 수 없습니다."), 401
        board = conn.execute("SELECT * FROM gacha_boards WHERE id=?", (bid,)).fetchone()
        if not board:
            return jsonify(ok=False, error="진행 중인 뽑기판을 찾을 수 없습니다."), 404
        total = int(board["total_slots"] or 0)
        if slot_no < 1 or slot_no > total:
            return jsonify(ok=False, error="올바른 번호를 선택해 주세요."), 400
        month = board["month"]
        earned, used, remaining = _gacha_member_tickets(conn, month, me["id"], me["name"])
        if remaining <= 0:
            return jsonify(ok=False, error="남은 뽑기 기회가 없어요. 개통 건을 입력하면 기회 1회가 추가됩니다!"), 400
        exists = conn.execute(
            "SELECT 1 FROM gacha_draws WHERE board_id=? AND slot_no=?",
            (bid, slot_no),
        ).fetchone()
        if exists:
            return jsonify(ok=False, error="이미 다른 직원이 뽑은 번호예요!"), 409

        slots = json.loads(board["slots_json"] or "[]")
        prize = slots[slot_no - 1]
        rk = str(prize.get("rank", "꽝"))
        lb = str(prize.get("label", "다음 기회에!"))
        ts = datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M")
        conn.execute(
            """INSERT INTO gacha_draws (board_id, slot_no, month, staff_id, staff_name, rank, label, drawn_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (bid, slot_no, month, me["id"], me["name"], rk, lb, ts),
        )
        conn.commit()
        return jsonify(ok=True, slotNo=slot_no, rank=rk, label=lb, staffName=me["name"], remaining=remaining - 1)
    finally:
        conn.close()


@app.post("/api/meeting")
def api_meeting_save():
    if caller_role() not in ("owner", "member"):
        return jsonify(ok=False, error="로그인이 필요합니다."), 401
    init_db()
    d = request.get_json(silent=True) or {}
    title = str(d.get("title", "")).strip()
    if not title:
        return jsonify(ok=False, error="회의 제목을 입력해 주세요."), 400
    mid = str(d.get("id", "")).strip() or ("mt_" + secrets.token_hex(4))
    actions = d.get("actions", [])
    if not isinstance(actions, list):
        actions = []
    clean_actions = [
        {"text": str(a.get("text", "")).strip(), "done": bool(a.get("done"))}
        for a in actions
        if isinstance(a, dict) and str(a.get("text", "")).strip()
    ]
    image_data = str(d.get("imageData", "") or "").strip()
    remove_image = bool(d.get("removeImage"))
    if image_data and (not image_data.startswith("data:image/") or len(image_data) > 2_500_000):
        return jsonify(ok=False, error="사진은 2MB 이하 이미지 파일만 올릴 수 있습니다."), 400
    conn = get_conn()
    try:
        # 목록 응답은 사진 본문을 빼고 내려가므로, 수정 요청에 새 사진도 removeImage 도 없으면
        # 기존 사진을 그대로 보존한다(체크박스 토글 등 부분 수정이 사진을 지우지 않도록).
        existing = conn.execute("SELECT image_data FROM meetings WHERE id=?", (mid,)).fetchone()
        if remove_image:
            final_image = ""
        elif image_data:
            final_image = image_data
        elif existing is not None:
            final_image = existing["image_data"] or ""
        else:
            final_image = ""
        conn.execute(
            """INSERT INTO meetings (id, date, title, attendees, notes, actions_json, image_data)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 date=excluded.date, title=excluded.title, attendees=excluded.attendees,
                 notes=excluded.notes, actions_json=excluded.actions_json,
                 image_data=excluded.image_data""",
            (
                mid,
                str(d.get("date", "2026-12-31")).strip(),
                title,
                str(d.get("attendees", "")).strip(),
                str(d.get("notes", "")).strip(),
                json.dumps(clean_actions, ensure_ascii=False),
                final_image,
            ),
        )
        conn.commit()
        return jsonify(ok=True, id=mid)
    finally:
        conn.close()


@app.delete("/api/meeting/<mid>")
def api_meeting_delete(mid):
    if caller_role() not in ("owner", "member"):
        return jsonify(ok=False, error="로그인이 필요합니다."), 401
    init_db()
    conn = get_conn()
    try:
        conn.execute("DELETE FROM meetings WHERE id=?", (mid,))
        conn.commit()
        return jsonify(ok=True)
    finally:
        conn.close()


@app.post("/api/admin/clear-samples")
def api_clear_samples():
    if not is_owner():
        return jsonify(ok=False, error="대표자만 가능합니다."), 403
    init_db()
    conn = get_conn()
    try:
        conn.execute("DELETE FROM payroll")
        conn.execute("DELETE FROM staff")
        conn.execute("DELETE FROM schedules")
        conn.execute("DELETE FROM meetings")
        conn.execute("DELETE FROM attendance")
        conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('is_sample', '0')")
        conn.commit()
        return jsonify(ok=True)
    finally:
        conn.close()


@app.post("/api/attendance/clock")
def api_attendance_clock():
    init_db()
    role = caller_role()
    user_id = caller_user()
    d = request.get_json(silent=True) or {}
    action = str(d.get("action", "")).strip()
    note = str(d.get("note", "")).strip()
    if action not in ("in", "out"):
        return jsonify(ok=False, error="action은 in 또는 out이어야 합니다."), 400

    conn = get_conn()
    try:
        if role == "owner" and d.get("staffId"):
            target = conn.execute("SELECT id, name FROM staff WHERE id=?", (str(d.get("staffId")),)).fetchone()
        else:
            target = conn.execute("SELECT id, name FROM staff WHERE id=?", (user_id,)).fetchone()
        if not target:
            return jsonify(ok=False, error="연결된 직원 정보를 찾을 수 없습니다."), 404

        t_date = today_kst()
        t_hm = hm_kst()
        existing = conn.execute(
            "SELECT * FROM attendance WHERE date=? AND staff_id=?", (t_date, target["id"])
        ).fetchone()

        if action == "in":
            cin = existing["clock_in"] if (existing and existing["clock_in"]) else t_hm
            cout = existing["clock_out"] if existing else ""
            final_note = note or (existing["note"] if existing else "")
        else:
            cin = existing["clock_in"] if existing else ""
            cout = t_hm
            final_note = note or (existing["note"] if existing else "")

        conn.execute(
            """INSERT INTO attendance (date, staff_id, clock_in, clock_out, note)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(date, staff_id) DO UPDATE SET
                 clock_in=excluded.clock_in, clock_out=excluded.clock_out, note=excluded.note""",
            (t_date, target["id"], cin, cout, final_note),
        )
        conn.commit()
        return jsonify(ok=True, date=t_date, time=t_hm, action=action, clockIn=cin, clockOut=cout, name=target["name"])
    finally:
        conn.close()


@app.post("/api/dayoff")
def api_dayoff_add():
    init_db()
    role = caller_role()
    user_id = caller_user()
    d = request.get_json(silent=True) or {}
    off_date = str(d.get("date", "")).strip()
    note = str(d.get("note", "")).strip()
    if not off_date:
        return jsonify(ok=False, error="휴무 날짜를 선택해 주세요."), 400

    conn = get_conn()
    try:
        if role == "owner" and d.get("staffName"):
            staff_name = str(d.get("staffName")).strip()
        else:
            me = conn.execute("SELECT name FROM staff WHERE id=?", (user_id,)).fetchone()
            if not me:
                return jsonify(ok=False, error="본인 계정 연결 후 휴무를 등록할 수 있습니다."), 403
            staff_name = me["name"]

        title = f"{staff_name} 휴무" + (f" ({note})" if note else "")
        scid = "sc_" + secrets.token_hex(4)
        conn.execute(
            """INSERT INTO schedules (id, date, time, type, staff_name, title, done)
               VALUES (?, ?, '', 'off', ?, ?, 0)""",
            (scid, off_date, staff_name, title),
        )
        conn.commit()
        return jsonify(ok=True, id=scid)
    finally:
        conn.close()


@app.delete("/api/dayoff/<scid>")
def api_dayoff_delete(scid):
    init_db()
    role = caller_role()
    user_id = caller_user()
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM schedules WHERE id=?", (scid,)).fetchone()
        if not row:
            return jsonify(ok=False, error="일정을 찾을 수 없습니다."), 404
        if role != "owner":
            me = conn.execute("SELECT name FROM staff WHERE id=?", (user_id,)).fetchone()
            if not me or row["type"] != "off" or row["staff_name"] != me["name"]:
                return jsonify(ok=False, error="본인이 등록한 휴무만 취소할 수 있습니다."), 403
        conn.execute("DELETE FROM schedules WHERE id=?", (scid,))
        conn.commit()
        return jsonify(ok=True)
    finally:
        conn.close()


@app.post("/api/daily-close")
def api_daily_close_save():
    init_db()
    role = caller_role()
    user_id = caller_user()
    d = request.get_json(silent=True) or {}
    branch = str(d.get("branch", "본점")).strip()
    if branch not in BRANCHES:
        return jsonify(ok=False, error="매장을 선택해 주세요."), 400
    date_str = str(d.get("date", today_kst())).strip() or today_kst()
    month = date_str[:7]
    dcid = str(d.get("id", "")).strip() or ("dc_" + secrets.token_hex(4))

    conn = get_conn()
    try:
        seller = str(d.get("seller", "")).strip()
        if role != "owner":
            me = conn.execute("SELECT name FROM staff WHERE id=?", (user_id,)).fetchone()
            if not me:
                return jsonify(ok=False, error="본인 계정 연결 후 일마감을 입력할 수 있습니다."), 403
            if not seller:
                seller = me["name"]
            existing = conn.execute("SELECT created_by, seller FROM daily_closes WHERE id=?", (dcid,)).fetchone()
            if existing and existing["created_by"] != user_id and existing["seller"] != me["name"]:
                return jsonify(ok=False, error="본인이 입력한 일마감 건만 수정할 수 있습니다."), 403

        usim, rb, extra, free, addon, cash, used_phone, grade, quick_fee, next_pay, gross, after_tax, final_sum = calc_daily_close(d)
        extra_subsidy = _to_int(d.get("extraSubsidy", 0))
        dealer_subsidy = _to_int(d.get("dealerSubsidy", 0))
        addon_memo = str(d.get("addonMemo", "")).strip()
        final_sum = final_sum + extra_subsidy + dealer_subsidy
        conn.execute(
            """INSERT INTO daily_closes (
                 id, month, date, branch, seller, vendor, contract_type, customer, carrier,
                 model, plan, join_type, usim, rb, extra, free, addon, cash, used_phone,
                 grade, quick_fee, next_pay, extra_subsidy, dealer_subsidy, addon_memo, gross, after_tax, final_sum, memo, created_by
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 month=excluded.month, date=excluded.date, branch=excluded.branch,
                 seller=excluded.seller, vendor=excluded.vendor, contract_type=excluded.contract_type,
                 customer=excluded.customer, carrier=excluded.carrier, model=excluded.model,
                 plan=excluded.plan, join_type=excluded.join_type, usim=excluded.usim,
                 rb=excluded.rb, extra=excluded.extra, free=excluded.free, addon=excluded.addon,
                 cash=excluded.cash, used_phone=excluded.used_phone, grade=excluded.grade,
                 quick_fee=excluded.quick_fee, next_pay=excluded.next_pay,
                 extra_subsidy=excluded.extra_subsidy, dealer_subsidy=excluded.dealer_subsidy,
                 addon_memo=excluded.addon_memo,
                 gross=excluded.gross, after_tax=excluded.after_tax, final_sum=excluded.final_sum, memo=excluded.memo""",
            (
                dcid,
                month,
                date_str,
                branch,
                seller,
                str(d.get("vendor", "")).strip(),
                str(d.get("contractType", "공시")).strip(),
                str(d.get("customer", "")).strip(),
                str(d.get("carrier", "SK")).strip(),
                str(d.get("model", "")).strip(),
                str(d.get("plan", "")).strip(),
                str(d.get("joinType", "기기변경")).strip(),
                usim, rb, extra, free, addon, cash, used_phone, grade, quick_fee, next_pay,
                extra_subsidy, dealer_subsidy, addon_memo,
                gross, after_tax, final_sum,
                str(d.get("memo", "")).strip(),
                user_id,
            ),
        )
        # Auto-sync 익월대납 (nextPay) into owner's paybacks table so it's tracked & summed automatically
        pb_id = "pb_dc_" + dcid
        dc_bank = str(d.get("bankAccount", "")).strip()
        if next_pay != 0:
            pb_amt = abs(next_pay)
            pb_memo = ("일마감 익월대납 자동연동" + (f" ({str(d.get('memo', '')).strip()})" if str(d.get("memo", "")).strip() else ""))
            existing_pb = conn.execute("SELECT bank_account, paid FROM paybacks WHERE id=?", (pb_id,)).fetchone()
            final_bank = dc_bank or (existing_pb["bank_account"] if existing_pb else "")
            conn.execute(
                """INSERT INTO paybacks (id, month, date, branch, customer, bank_account, amount, seller, paid, memo)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     month=excluded.month, date=excluded.date, branch=excluded.branch,
                     customer=excluded.customer, bank_account=excluded.bank_account,
                     amount=excluded.amount, seller=excluded.seller, memo=excluded.memo""",
                (
                    pb_id,
                    month,
                    date_str,
                    branch,
                    str(d.get("customer", "")).strip(),
                    final_bank,
                    pb_amt,
                    seller,
                    0,
                    pb_memo,
                ),
            )
        else:
            # Remove auto-synced row only if user cleared nextPay to 0
            conn.execute("DELETE FROM paybacks WHERE id=?", (pb_id,))
        conn.commit()
        return jsonify(ok=True, id=dcid, gross=gross, afterTax=after_tax, finalSum=final_sum)
    finally:
        conn.close()


@app.delete("/api/daily-close/<dcid>")
def api_daily_close_delete(dcid):
    init_db()
    role = caller_role()
    user_id = caller_user()
    conn = get_conn()
    try:
        if role != "owner":
            me = conn.execute("SELECT name FROM staff WHERE id=?", (user_id,)).fetchone()
            row = conn.execute("SELECT created_by, seller FROM daily_closes WHERE id=?", (dcid,)).fetchone()
            if not row or not me or (row["created_by"] != user_id and row["seller"] != me["name"]):
                return jsonify(ok=False, error="본인이 입력한 일마감 건만 삭제할 수 있습니다."), 403
        conn.execute("DELETE FROM daily_closes WHERE id=?", (dcid,))
        conn.execute("DELETE FROM paybacks WHERE id=?", ("pb_dc_" + dcid,))
        conn.commit()
        return jsonify(ok=True)
    finally:
        conn.close()


@app.get("/api/posts")
def api_posts_list():
    init_db()
    role = caller_role()
    user_id = caller_user()
    if not role or not user_id:
        return jsonify(ok=False, error="로그인이 필요합니다."), 401
    ch = str(request.args.get("channel", "")).strip()
    conn = get_conn()
    try:
        can_mgr = _can_access_manager_room(conn, role, user_id)
        if ch == "manager" and not can_mgr:
            return jsonify(ok=False, error="초대된 점장만 열람할 수 있습니다."), 403
        if ch in ("meeting", "suggestion", "manager"):
            rows = conn.execute(
                f"SELECT {POST_LIST_COLS} FROM posts WHERE channel=? ORDER BY created_at ASC, id ASC LIMIT 200",
                (ch,),
            ).fetchall()
        elif can_mgr:
            rows = conn.execute(
                f"SELECT {POST_LIST_COLS} FROM posts ORDER BY created_at ASC, id ASC LIMIT 300"
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT {POST_LIST_COLS} FROM posts WHERE channel != 'manager' ORDER BY created_at ASC, id ASC LIMIT 300"
            ).fetchall()
        # Preload read watermarks & audience for KakaoTalk-style unread count per message
        audience_rows = []
        reads_map = {}
        if ch in ("meeting", "manager"):
            all_staff = conn.execute("SELECT id, name FROM staff ORDER BY sort_order ASC, id ASC").fetchall()
            mgr_set = set(_get_manager_ids(conn))
            audience_rows = [("owner", "대표")]
            for st in all_staff:
                if ch == "manager" and str(st["id"]) not in mgr_set:
                    continue
                audience_rows.append((str(st["id"]), st["name"]))
            for rr in conn.execute("SELECT user_id, last_read_ts FROM chat_reads WHERE channel=?", (ch,)).fetchall():
                uid = str(rr["user_id"])
                if uid not in reads_map or str(rr["last_read_ts"]) > reads_map[uid]:
                    reads_map[uid] = str(rr["last_read_ts"] or "")

        out = []
        for r in rows:
            unread_cnt = None
            read_cnt = None
            if audience_rows:
                msg_ts = str(r["created_at"] or "")
                author_u = str(r["author_user"] or "")
                u_cnt = 0
                rd_cnt = 0
                for uid, _ in audience_rows:
                    if uid == author_u:
                        continue
                    lrt = reads_map.get(uid, "")
                    if lrt and lrt >= msg_ts:
                        rd_cnt += 1
                    else:
                        u_cnt += 1
                unread_cnt = u_cnt
                read_cnt = rd_cnt
            out.append({
                "id": r["id"],
                "channel": r["channel"],
                "authorName": "익명" if r["is_anon"] else r["author_name"],
                "realAuthorName": r["author_name"] if is_owner() else "",
                "isAnon": bool(r["is_anon"]),
                "isMine": r["author_user"] == user_id,
                "title": r["title"],
                "body": r["body"],
                "status": r["status"],
                "imageData": "",
                "hasImage": bool(r["image_len"]),
                "imageVer": int(r["image_len"] or 0),
                "createdAt": r["created_at"],
                "unreadCount": unread_cnt,
                "readCount": read_cnt,
            })
        return jsonify(ok=True, posts=out)
    finally:
        conn.close()


@app.get("/api/posts/<pid>/image")
def api_post_image(pid):
    """Serve a post's attached photo separately so chat polling never re-downloads base64 images."""
    init_db()
    role = caller_role()
    user_id = caller_user()
    if not role:
        return jsonify(ok=False, error="로그인이 필요합니다."), 401
    conn = get_conn()
    try:
        r = conn.execute("SELECT channel, image_data FROM posts WHERE id=?", (pid,)).fetchone()
        if not r:
            return jsonify(ok=False, error="사진을 찾을 수 없습니다."), 404
        if r["channel"] == "manager" and not _can_access_manager_room(conn, role, user_id):
            return jsonify(ok=False, error="접근 권한이 없습니다."), 403
        return _image_response(r["image_data"] or "", f"post-{pid}-{len(r['image_data'] or '')}")
    finally:
        conn.close()


@app.get("/api/meetings/<mid>/image")
def api_meeting_image(mid):
    """Serve a meeting's attached photo separately from the /api/me payload."""
    init_db()
    if not caller_role():
        return jsonify(ok=False, error="로그인이 필요합니다."), 401
    conn = get_conn()
    try:
        r = conn.execute("SELECT image_data FROM meetings WHERE id=?", (mid,)).fetchone()
        if not r:
            return jsonify(ok=False, error="사진을 찾을 수 없습니다."), 404
        return _image_response(r["image_data"] or "", f"meet-{mid}-{len(r['image_data'] or '')}")
    finally:
        conn.close()


def _extract_image_bytes(image_data):
    s = (image_data or "").strip()
    if not s.startswith("data:image/") or "," not in s:
        return None, ""
    head, b64 = s.split(",", 1)
    mime = head[5:].split(";", 1)[0] or "image/jpeg"
    try:
        return base64.b64decode(b64), mime
    except Exception:
        return None, ""


def _image_response(image_data, etag_seed):
    raw, mime = _extract_image_bytes(image_data)
    if not raw:
        return jsonify(ok=False, error="사진이 없습니다."), 404
    etag = f'"{etag_seed}"'
    if request.headers.get("If-None-Match") == etag:
        resp = app.response_class(status=304)
        resp.headers["ETag"] = etag
        resp.headers["Cache-Control"] = "private, max-age=86400"
        return resp
    resp = app.response_class(raw, mimetype=mime)
    resp.headers["Cache-Control"] = "private, max-age=86400"
    resp.headers["ETag"] = etag
    return resp


@app.get("/api/posts/<pid>/readers")
def api_post_readers(pid):
    if not is_owner():
        return jsonify(ok=False, error="대표자만 읽음 명단을 확인할 수 있습니다."), 403
    init_db()
    conn = get_conn()
    try:
        r = conn.execute("SELECT id, channel, author_user, created_at FROM posts WHERE id=?", (pid,)).fetchone()
        if not r:
            return jsonify(ok=False, error="메시지를 찾을 수 없습니다."), 404
        ch = str(r["channel"])
        if ch not in ("meeting", "manager"):
            return jsonify(ok=False, error="익명 건의방은 읽음 명단을 제공하지 않습니다."), 400
        all_staff = conn.execute("SELECT id, name FROM staff ORDER BY sort_order ASC, id ASC").fetchall()
        mgr_set = set(_get_manager_ids(conn))
        reads_map = {}
        for rr in conn.execute("SELECT user_id, last_read_ts FROM chat_reads WHERE channel=?", (ch,)).fetchall():
            uid = str(rr["user_id"])
            if uid not in reads_map or str(rr["last_read_ts"]) > reads_map[uid]:
                reads_map[uid] = str(rr["last_read_ts"] or "")
        msg_ts = str(r["created_at"] or "")
        author_u = str(r["author_user"] or "")
        read_by, unread_by = [], []
        audience = [("owner", "대표")]
        for st in all_staff:
            if ch == "manager" and str(st["id"]) not in mgr_set:
                continue
            audience.append((str(st["id"]), st["name"]))
        for uid, uname in audience:
            if uid == author_u:
                continue
            lrt = reads_map.get(uid, "")
            if lrt and lrt >= msg_ts:
                read_by.append(uname)
            else:
                unread_by.append(uname)
        return jsonify(ok=True, readBy=read_by, unreadBy=unread_by)
    finally:
        conn.close()


@app.post("/api/posts")
def api_post_create():
    init_db()
    role = caller_role()
    user_id = caller_user()
    d = request.get_json(silent=True) or {}
    channel = str(d.get("channel", "meeting")).strip()
    title = str(d.get("title", "")).strip()
    body = str(d.get("body", "")).strip()
    is_anon = 1 if (channel == "suggestion" and d.get("isAnon")) else 0
    image_data = str(d.get("imageData", "")).strip()
    if image_data and (not image_data.startswith("data:image/") or len(image_data) > 2_000_000):
        return jsonify(ok=False, error="사진 용량이 너무 큽니다. 다시 선택해 주세요."), 400
    if channel not in ("meeting", "suggestion", "manager"):
        return jsonify(ok=False, error="채널을 확인해 주세요."), 400
    if not title and not body and not image_data:
        return jsonify(ok=False, error="메시지나 사진을 입력해 주세요."), 400
    if not title:
        title = (body[:28] + ("…" if len(body) > 28 else "")) if body else "사진"
    if not body and title and not image_data:
        body = title
    conn = get_conn()
    try:
        if channel == "manager" and not _can_access_manager_room(conn, role, user_id):
            return jsonify(ok=False, error="초대된 점장만 메시지를 보낼 수 있습니다."), 403
        if role == "owner":
            author_name = "대표"
        else:
            me = conn.execute("SELECT name FROM staff WHERE id=?", (user_id,)).fetchone()
            if not me:
                return jsonify(ok=False, error="본인 계정 연결 후 글을 작성할 수 있습니다."), 403
            author_name = me["name"]
        pid = "ps_" + secrets.token_hex(4)
        ts = now_kst().strftime("%Y-%m-%d %H:%M")
        conn.execute(
            """INSERT INTO posts (id, channel, author_name, author_user, is_anon, title, body, status, image_data, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)""",
            (pid, channel, author_name, user_id, is_anon, title, body, image_data, ts),
        )
        if role and user_id:
            conn.execute(
                """INSERT INTO chat_reads (role, user_id, channel, last_read_ts)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(role, user_id, channel) DO UPDATE SET last_read_ts=excluded.last_read_ts""",
                (role, user_id, channel, ts),
            )
        conn.commit()
        preview = (body or ("📷 사진" if image_data else title))[:80]
        _spawn_push_for_post(channel, pid, author_name, preview, role, user_id)
        return jsonify(ok=True, id=pid)
    finally:
        conn.close()


# ---------------- Web Push & Unread Badges ----------------
def _vapid_priv_to_b64(priv_val):
    """Accept either PEM string or raw urlsafe-b64 32-byte key; return raw urlsafe-b64 for pywebpush."""
    if not priv_val:
        return ""
    s = priv_val.strip()
    if "BEGIN" not in s:
        return s
    import base64
    from cryptography.hazmat.primitives import serialization
    key = serialization.load_pem_private_key(s.encode("ascii"), password=None)
    raw = key.private_numbers().private_value.to_bytes(32, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _get_vapid_keys(conn):
    env_pub = os.environ.get("VAPID_PUBLIC_KEY", "").strip()
    env_priv = os.environ.get("VAPID_PRIVATE_KEY", "").strip()
    if env_pub and env_priv:
        try:
            return env_pub, _vapid_priv_to_b64(env_priv)
        except Exception:
            return env_pub, env_priv
    r_pub = conn.execute("SELECT v FROM meta WHERE k='vapid_public_key'").fetchone()
    r_priv = conn.execute("SELECT v FROM meta WHERE k='vapid_private_key'").fetchone()
    if r_pub and r_priv and r_pub["v"] and r_priv["v"]:
        try:
            return r_pub["v"], _vapid_priv_to_b64(r_priv["v"])
        except Exception:
            return r_pub["v"], r_priv["v"]
    try:
        import base64
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives import serialization
        priv = ec.generate_private_key(ec.SECP256R1())
        priv_raw = priv.private_numbers().private_value.to_bytes(32, "big")
        priv_b64 = base64.urlsafe_b64encode(priv_raw).rstrip(b"=").decode("ascii")
        pub_raw = priv.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
        pub_b64 = base64.urlsafe_b64encode(pub_raw).rstrip(b"=").decode("ascii")
        conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('vapid_public_key', ?)", (pub_b64,))
        conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('vapid_private_key', ?)", (priv_b64,))
        conn.commit()
        return pub_b64, priv_b64
    except Exception:
        return "", ""


def _compute_unread_counts(conn, role, user_id):
    counts = {"meeting": 0, "suggestion": 0, "manager": 0}
    if not role or not user_id:
        return {**counts, "total": 0}
    channels = ["meeting", "suggestion"]
    if _can_access_manager_room(conn, role, user_id):
        channels.append("manager")
    for ch in channels:
        row = conn.execute(
            "SELECT last_read_ts FROM chat_reads WHERE role=? AND user_id=? AND channel=?",
            (role, user_id, ch),
        ).fetchone()
        last_ts = row["last_read_ts"] if row else ""
        if last_ts:
            cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM posts WHERE channel=? AND created_at > ? AND author_user != ?",
                (ch, last_ts, user_id),
            ).fetchone()["c"]
        else:
            cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM posts WHERE channel=? AND author_user != ?",
                (ch, user_id),
            ).fetchone()["c"]
        counts[ch] = int(cnt or 0)
    counts["total"] = counts["meeting"] + counts["suggestion"] + counts["manager"]
    return counts


def _spawn_push_for_post(channel, pid, author_name, body_preview, sender_role, sender_user_id):
    import threading

    def _worker():
        try:
            from pywebpush import webpush, WebPushException
        except Exception:
            return
        conn = get_conn()
        try:
            pub, priv = _get_vapid_keys(conn)
            if not pub or not priv:
                return
            ch_label = "👑 점장방" if channel == "manager" else ("🤫 건의방" if channel == "suggestion" else "💬 활동방")
            tab_param = "manager" if channel == "manager" else "chat"
            subs = conn.execute(
                "SELECT id, role, user_id, endpoint, p256dh, auth, muted FROM push_subscriptions"
            ).fetchall()
            for s in subs:
                if s["role"] == sender_role and s["user_id"] == sender_user_id:
                    continue
                if s["muted"]:
                    continue
                if channel == "manager" and not _can_access_manager_room(conn, s["role"], s["user_id"]):
                    continue
                unread = _compute_unread_counts(conn, s["role"], s["user_id"])
                payload = json.dumps({
                    "title": f"{ch_label} · {author_name}",
                    "body": body_preview or "새 메시지가 도착했습니다.",
                    "badge": unread["total"],
                    "channel": channel,
                    "url": f"/?tab={tab_param}",
                    "tag": f"hc-{channel}",
                    "silent": False,
                }, ensure_ascii=False)
                try:
                    webpush(
                        subscription_info={
                            "endpoint": s["endpoint"],
                            "keys": {"p256dh": s["p256dh"], "auth": s["auth"]},
                        },
                        data=payload,
                        vapid_private_key=priv,
                        vapid_claims={"sub": "https://hanacompany-ops.onrender.com"},
                        headers={"Urgency": "high"},
                        ttl=86400,
                    )
                except WebPushException as ex:
                    resp = getattr(ex, "response", None)
                    code = resp.status_code if resp is not None else 0
                    body = (resp.text[:160] if resp is not None and getattr(resp, "text", None) else str(ex)[:160])
                    conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('last_push_err', ?)", (f"{code}: {body}",))
                    if code in (404, 410):
                        conn.execute("DELETE FROM push_subscriptions WHERE id=?", (s["id"],))
                    conn.commit()
                except Exception as ex:
                    conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('last_push_err', ?)", (str(ex)[:160],))
                    conn.commit()
                    continue
        finally:
            conn.close()

    threading.Thread(target=_worker, daemon=True).start()


@app.get("/api/push/config")
def api_push_config():
    init_db()
    conn = get_conn()
    try:
        pub, priv = _get_vapid_keys(conn)
        role = caller_role()
        user_id = caller_user()
        muted = False
        subscribed = False
        if role and user_id:
            row = conn.execute(
                "SELECT muted FROM push_subscriptions WHERE role=? AND user_id=? ORDER BY updated_at DESC LIMIT 1",
                (role, user_id),
            ).fetchone()
            if row:
                subscribed = True
                muted = bool(row["muted"])
        return jsonify(ok=True, enabled=bool(pub and priv), publicKey=pub, subscribed=subscribed, muted=muted)
    finally:
        conn.close()


@app.post("/api/push/test")
def api_push_test():
    init_db()
    role = caller_role()
    user_id = caller_user()
    if not role or not user_id:
        return jsonify(ok=False, error="로그인이 필요합니다."), 401
    try:
        from pywebpush import webpush, WebPushException
    except Exception as ex:
        return jsonify(ok=False, error=f"pywebpush 미설치: {ex}"), 500
    conn = get_conn()
    try:
        pub, priv = _get_vapid_keys(conn)
        if not pub or not priv:
            return jsonify(ok=False, error="VAPID 키 생성 실패"), 500
        subs = conn.execute(
            "SELECT id, endpoint, p256dh, auth FROM push_subscriptions WHERE role=? AND user_id=?",
            (role, user_id),
        ).fetchall()
        if not subs:
            return jsonify(ok=False, error="이 계정에 등록된 알림 기기가 없습니다. '🔔 알림 켜기'를 먼저 눌러 주세요."), 400
        sent = 0
        errs = []
        payload = json.dumps({
            "title": "하나컴퍼니 · 테스트 알림",
            "body": "알림이 정상적으로 연결되었습니다! 🎉",
            "badge": 1,
            "channel": "meeting",
            "url": "/?tab=chat",
            "tag": "hc-test",
            "silent": False,
        }, ensure_ascii=False)
        for s in subs:
            try:
                webpush(
                    subscription_info={
                        "endpoint": s["endpoint"],
                        "keys": {"p256dh": s["p256dh"], "auth": s["auth"]},
                    },
                    data=payload,
                    vapid_private_key=priv,
                    vapid_claims={"sub": "https://hanacompany-ops.onrender.com"},
                    headers={"Urgency": "high"},
                    ttl=60,
                )
                sent += 1
            except WebPushException as ex:
                resp = getattr(ex, "response", None)
                code = resp.status_code if resp is not None else 0
                txt = (resp.text[:120] if resp is not None and getattr(resp, "text", None) else str(ex)[:120])
                errs.append(f"{code}: {txt}")
                if code in (404, 410):
                    conn.execute("DELETE FROM push_subscriptions WHERE id=?", (s["id"],))
                    conn.commit()
            except Exception as ex:
                errs.append(str(ex)[:120])
        return jsonify(ok=sent > 0, sent=sent, errors=errs)
    finally:
        conn.close()


@app.post("/api/push/subscribe")
def api_push_subscribe():
    init_db()
    role = caller_role()
    user_id = caller_user()
    if not role or not user_id:
        return jsonify(ok=False, error="로그인이 필요합니다."), 401
    d = request.get_json(silent=True) or {}
    sub = d.get("subscription") or {}
    endpoint = str(sub.get("endpoint", "")).strip()
    keys = sub.get("keys") or {}
    p256dh = str(keys.get("p256dh", "")).strip()
    auth = str(keys.get("auth", "")).strip()
    if not endpoint or not p256dh or not auth:
        return jsonify(ok=False, error="알림 구독 정보가 올바르지 않습니다."), 400
    ts = now_kst().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_conn()
    try:
        conn.execute(
            """INSERT INTO push_subscriptions (role, user_id, endpoint, p256dh, auth, muted, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 0, ?, ?)
               ON CONFLICT(endpoint) DO UPDATE SET
                 role=excluded.role, user_id=excluded.user_id,
                 p256dh=excluded.p256dh, auth=excluded.auth,
                 updated_at=excluded.updated_at""",
            (role, user_id, endpoint, p256dh, auth, ts, ts),
        )
        conn.commit()
        return jsonify(ok=True)
    finally:
        conn.close()


@app.post("/api/push/mute")
def api_push_mute():
    init_db()
    role = caller_role()
    user_id = caller_user()
    if not role or not user_id:
        return jsonify(ok=False, error="로그인이 필요합니다."), 401
    d = request.get_json(silent=True) or {}
    muted = 1 if d.get("muted") else 0
    ts = now_kst().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_conn()
    try:
        conn.execute(
            "UPDATE push_subscriptions SET muted=?, updated_at=? WHERE role=? AND user_id=?",
            (muted, ts, role, user_id),
        )
        conn.commit()
        return jsonify(ok=True, muted=bool(muted))
    finally:
        conn.close()


@app.get("/api/chat/unread")
def api_chat_unread():
    init_db()
    role = caller_role()
    user_id = caller_user()
    conn = get_conn()
    try:
        counts = _compute_unread_counts(conn, role, user_id)
        return jsonify(ok=True, **counts)
    finally:
        conn.close()


@app.post("/api/chat/read")
def api_chat_read():
    init_db()
    role = caller_role()
    user_id = caller_user()
    if not role or not user_id:
        return jsonify(ok=False, error="로그인이 필요합니다."), 401
    d = request.get_json(silent=True) or {}
    channel = str(d.get("channel", "meeting")).strip()
    if channel not in ("meeting", "suggestion", "manager"):
        return jsonify(ok=False, error="잘못된 채널입니다."), 400
    conn = get_conn()
    try:
        if channel == "manager" and not _can_access_manager_room(conn, role, user_id):
            return jsonify(ok=False, error="접근 권한이 없습니다."), 403
        row = conn.execute(
            "SELECT MAX(created_at) AS ts FROM posts WHERE channel=?",
            (channel,),
        ).fetchone()
        if row and row["ts"]:
            ts = row["ts"]
            conn.execute(
                """INSERT INTO chat_reads (role, user_id, channel, last_read_ts)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(role, user_id, channel) DO UPDATE SET last_read_ts=MAX(excluded.last_read_ts, chat_reads.last_read_ts)""",
                (role, user_id, channel, ts),
            )
            conn.commit()
        counts = _compute_unread_counts(conn, role, user_id)
        return jsonify(ok=True, **counts)
    finally:
        conn.close()


@app.post("/api/posts/<pid>/status")
def api_post_status(pid):
    if not is_owner():
        return jsonify(ok=False, error="대표자만 상태를 변경할 수 있습니다."), 403
    init_db()
    d = request.get_json(silent=True) or {}
    status = str(d.get("status", "open")).strip()
    if status not in ("open", "done"):
        status = "open"
    conn = get_conn()
    try:
        conn.execute("UPDATE posts SET status=? WHERE id=?", (status, pid))
        conn.commit()
        return jsonify(ok=True)
    finally:
        conn.close()


@app.post("/api/posts/<pid>/comments")
def api_post_comment_create(pid):
    init_db()
    role = caller_role()
    user_id = caller_user()
    if not role or not user_id:
        return jsonify(ok=False, error="로그인이 필요합니다."), 401
    d = request.get_json(silent=True) or {}
    body = str(d.get("body", "")).strip()
    if not body:
        return jsonify(ok=False, error="댓글 내용을 입력해 주세요."), 400
    conn = get_conn()
    try:
        post = conn.execute("SELECT id FROM posts WHERE id=?", (pid,)).fetchone()
        if not post:
            return jsonify(ok=False, error="글을 찾을 수 없습니다."), 404
        if role == "owner":
            author_name = "사장님"
        else:
            st = conn.execute("SELECT name FROM staff WHERE id=?", (user_id,)).fetchone()
            author_name = st["name"] if st else "직원"
        cid = "cm_" + secrets.token_hex(4)
        now = datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M")
        conn.execute(
            "INSERT INTO post_comments (id, post_id, author_user, author_name, body, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (cid, pid, user_id, author_name, body[:500], now),
        )
        conn.commit()
        return jsonify(ok=True, id=cid)
    finally:
        conn.close()


@app.delete("/api/posts/comments/<cid>")
def api_post_comment_delete(cid):
    init_db()
    role = caller_role()
    user_id = caller_user()
    if not role or not user_id:
        return jsonify(ok=False, error="로그인이 필요합니다."), 401
    conn = get_conn()
    try:
        row = conn.execute("SELECT id, author_user FROM post_comments WHERE id=?", (cid,)).fetchone()
        if not row:
            return jsonify(ok=False, error="댓글을 찾을 수 없습니다."), 404
        if role != "owner" and row["author_user"] != user_id:
            return jsonify(ok=False, error="본인 댓글만 삭제할 수 있습니다."), 403
        conn.execute("DELETE FROM post_comments WHERE id=?", (cid,))
        conn.commit()
        return jsonify(ok=True)
    finally:
        conn.close()


@app.put("/api/posts/<pid>")
def api_post_update(pid):
    init_db()
    role = caller_role()
    user_id = caller_user()
    if not role or not user_id:
        return jsonify(ok=False, error="로그인이 필요합니다."), 401
    d = request.get_json(silent=True) or {}
    title = str(d.get("title", "")).strip()
    body = str(d.get("body", "")).strip()
    image_data = str(d.get("imageData", "") or "").strip()
    remove_image = bool(d.get("removeImage"))
    if not title:
        return jsonify(ok=False, error="제목을 입력해 주세요."), 400
    if image_data and (not image_data.startswith("data:image/") or len(image_data) > 2_500_000):
        return jsonify(ok=False, error="사진은 2MB 이하 이미지 파일만 올릴 수 있습니다."), 400
    conn = get_conn()
    try:
        row = conn.execute("SELECT id, author_user, image_data FROM posts WHERE id=?", (pid,)).fetchone()
        if not row:
            return jsonify(ok=False, error="글을 찾을 수 없습니다."), 404
        if role != "owner" and row["author_user"] != user_id:
            return jsonify(ok=False, error="본인이 작성한 글만 수정할 수 있습니다."), 403
        # 새 사진도 삭제 플래그도 없으면 기존 사진 유지(목록에서 받은 imageData="" 로 지워지지 않게)
        if remove_image:
            final_image = ""
        elif image_data:
            final_image = image_data
        else:
            final_image = row["image_data"] or ""
        conn.execute(
            "UPDATE posts SET title=?, body=?, image_data=? WHERE id=?",
            (title, body, final_image, pid),
        )
        conn.commit()
        return jsonify(ok=True, id=pid)
    finally:
        conn.close()


@app.delete("/api/posts/<pid>")
def api_post_delete(pid):
    init_db()
    role = caller_role()
    user_id = caller_user()
    conn = get_conn()
    try:
        row = conn.execute("SELECT author_user FROM posts WHERE id=?", (pid,)).fetchone()
        if not row:
            return jsonify(ok=False, error="글을 찾을 수 없습니다."), 404
        if role != "owner" and row["author_user"] != user_id:
            return jsonify(ok=False, error="본인 글만 삭제할 수 있습니다."), 403
        conn.execute("DELETE FROM posts WHERE id=?", (pid,))
        conn.commit()
        return jsonify(ok=True)
    finally:
        conn.close()


@app.post("/api/admin/recalc-daily-close")
def api_recalc_daily_close():
    if not is_owner():
        return jsonify(ok=False, error="대표자만 실행할 수 있습니다."), 403
    init_db()
    conn = get_conn()
    try:
        rows = conn.execute("SELECT * FROM daily_closes").fetchall()
        cnt = 0
        sum_g = 0
        sum_t = 0
        sum_f = 0
        for r in rows:
            gross = r["usim"] + r["rb"] + r["extra"] + r["free"] + r["addon"]
            after_tax = round(gross * 0.85) if gross > 0 else gross
            keys = r.keys()
            extra_sub = int(r["extra_subsidy"] or 0) if "extra_subsidy" in keys else 0
            dealer_sub = int(r["dealer_subsidy"] or 0) if "dealer_subsidy" in keys else 0
            # 저장(/api/daily-close)과 동일한 공식. 퀵비(quick_fee)는 차감한다.
            final_sum = after_tax + r["cash"] + r["used_phone"] - r["grade"] - int(r["quick_fee"] or 0) - r["next_pay"] + extra_sub + dealer_sub
            conn.execute(
                "UPDATE daily_closes SET gross=?, after_tax=?, final_sum=? WHERE id=?",
                (gross, after_tax, final_sum, r["id"]),
            )
            cnt += 1
            sum_g += gross
            sum_t += after_tax
            sum_f += final_sum
        conn.commit()
        return jsonify(ok=True, count=cnt, gross=sum_g, afterTax=sum_t, finalSum=sum_f)
    finally:
        conn.close()


@app.post("/api/admin/sync-nextpay")
def api_sync_nextpay():
    if not is_owner():
        return jsonify(ok=False, error="대표자만 실행할 수 있습니다."), 403
    init_db()
    conn = get_conn()
    try:
        rows = conn.execute("SELECT * FROM daily_closes WHERE next_pay != 0").fetchall()
        synced = 0
        for r in rows:
            pb_id = "pb_dc_" + r["id"]
            existing_pb = conn.execute("SELECT bank_account, paid FROM paybacks WHERE id=?", (pb_id,)).fetchone()
            pb_memo = "일마감 익월대납 자동연동" + (f" ({r['memo']})" if r["memo"] else "")
            conn.execute(
                """INSERT INTO paybacks (id, month, date, branch, customer, bank_account, amount, seller, paid, memo)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     month=excluded.month, date=excluded.date, branch=excluded.branch,
                     customer=excluded.customer, amount=excluded.amount, seller=excluded.seller,
                     memo=excluded.memo""",
                (
                    pb_id,
                    r["month"],
                    r["date"],
                    r["branch"],
                    r["customer"],
                    existing_pb["bank_account"] if existing_pb else "",
                    abs(r["next_pay"]),
                    r["seller"],
                    existing_pb["paid"] if existing_pb else 0,
                    pb_memo,
                ),
            )
            synced += 1
        conn.commit()
        return jsonify(ok=True, synced=synced)
    finally:
        conn.close()


@app.post("/api/payback")
def api_payback_save():
    if not is_owner():
        return jsonify(ok=False, error="대표자만 조회·수정할 수 있습니다."), 403
    init_db()
    d = request.get_json(silent=True) or {}
    branch = str(d.get("branch", "본점")).strip()
    if branch not in BRANCHES:
        return jsonify(ok=False, error="매장을 선택해 주세요."), 400
    date_str = str(d.get("date", today_kst())).strip() or today_kst()
    month = date_str[:7]
    pbid = str(d.get("id", "")).strip() or ("pb_" + secrets.token_hex(4))
    conn = get_conn()
    try:
        conn.execute(
            """INSERT INTO paybacks (id, month, date, branch, customer, bank_account, amount, seller, paid, memo)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 month=excluded.month, date=excluded.date, branch=excluded.branch,
                 customer=excluded.customer, bank_account=excluded.bank_account,
                 amount=excluded.amount, seller=excluded.seller, paid=excluded.paid, memo=excluded.memo""",
            (
                pbid,
                month,
                date_str,
                branch,
                str(d.get("customer", "")).strip(),
                str(d.get("bankAccount", "")).strip(),
                int(d.get("amount", 0) or 0),
                str(d.get("seller", "")).strip(),
                1 if d.get("paid") else 0,
                str(d.get("memo", "")).strip(),
            ),
        )
        conn.commit()
        return jsonify(ok=True, id=pbid)
    finally:
        conn.close()


@app.post("/api/payback/<pbid>/toggle")
def api_payback_toggle(pbid):
    if not is_owner():
        return jsonify(ok=False, error="대표자만 변경할 수 있습니다."), 403
    init_db()
    d = request.get_json(silent=True) or {}
    conn = get_conn()
    try:
        conn.execute("UPDATE paybacks SET paid=? WHERE id=?", (1 if d.get("paid") else 0, pbid))
        conn.commit()
        return jsonify(ok=True)
    finally:
        conn.close()


@app.delete("/api/payback/<pbid>")
def api_payback_delete(pbid):
    if not is_owner():
        return jsonify(ok=False, error="대표자만 삭제할 수 있습니다."), 403
    init_db()
    conn = get_conn()
    try:
        conn.execute("DELETE FROM paybacks WHERE id=?", (pbid,))
        conn.commit()
        return jsonify(ok=True)
    finally:
        conn.close()


@app.post("/api/pnl")
def api_pnl_save():
    if not is_owner():
        return jsonify(ok=False, error="대표자만 조회·수정할 수 있습니다."), 403
    init_db()
    d = request.get_json(silent=True) or {}
    month = str(d.get("month", "")).strip()
    branch = str(d.get("branch", "")).strip()
    if not month or branch not in BRANCHES:
        return jsonify(ok=False, error="월과 매장 정보를 확인해 주세요."), 400
    conn = get_conn()
    try:
        conn.execute(
            """INSERT INTO pnl_branch (month, branch, revenue, labor, utilities, card, rent, internet, quick_delivery, mgmt_fee, printer, s1, tax, payback, etc, memo)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(month, branch) DO UPDATE SET
                 revenue=excluded.revenue, labor=excluded.labor, utilities=excluded.utilities,
                 card=excluded.card, rent=excluded.rent, internet=excluded.internet,
                 quick_delivery=excluded.quick_delivery, mgmt_fee=excluded.mgmt_fee,
                 printer=excluded.printer, s1=excluded.s1, tax=excluded.tax, payback=excluded.payback, etc=excluded.etc, memo=excluded.memo""",
            (
                month,
                branch,
                int(d.get("revenue", 0) or 0),
                int(d.get("labor", 0) or 0),
                int(d.get("utilities", 0) or 0),
                int(d.get("card", 0) or 0),
                int(d.get("rent", 0) or 0),
                int(d.get("internet", 0) or 0),
                int(d.get("quickDelivery", 0) or 0),
                int(d.get("mgmtFee", 0) or 0),
                int(d.get("printer", 0) or 0),
                int(d.get("s1", 0) or 0),
                int(d.get("tax", 0) or 0),
                int(d.get("payback", 0) or 0),
                int(d.get("etc", 0) or 0),
                str(d.get("memo", "")).strip(),
            ),
        )
        conn.commit()
        return jsonify(ok=True)
    finally:
        conn.close()


@app.post("/api/admin/restore-samples")
def api_restore_samples():
    if not is_owner():
        return jsonify(ok=False, error="대표자만 가능합니다."), 403
    init_db()
    conn = get_conn()
    try:
        seed_samples(conn)
        conn.commit()
        return jsonify(ok=True)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Owner-only bulk JSON import (staff, daily closes, payroll, P&L, schedules, meetings, posts)
# Example:
#   curl -X POST https://<your-app>.onrender.com/api/admin/import-json \
#        -H 'Content-Type: application/json' -b cookies.txt \
#        --data-binary @hanacompany-import.json
# Payload: {"mode": "merge"|"replace", "staff": [...], "dailyCloses": [...]}
# "replace" clears only the tables that are present in the payload before inserting.
# ---------------------------------------------------------------------------
def _to_int(v, default=0):
    try:
        if v is None or v == "":
            return default
        return int(round(float(str(v).replace(",", "").strip())))
    except (TypeError, ValueError):
        return default


def _to_float(v, default=0.0):
    try:
        if v is None or v == "":
            return default
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return default


def _pick(d, *keys, default=""):
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return default


def _norm_inc_type(v):
    s = str(v or "none").strip().lower()
    if s in ("rate", "per_deal", "combo", "none"):
        return s
    if "combo" in s or "혼합" in s or "+" in s:
        return "combo"
    if "deal" in s or "건당" in s:
        return "per_deal"
    if "rate" in s or "비율" in s or "%" in s:
        return "rate"
    return "none"


@app.get("/api/admin/export-json")
def api_admin_export_json():
    if not is_owner():
        return jsonify(ok=False, error="대표자만 백업할 수 있습니다."), 403
    init_db()
    conn = get_conn()
    try:
        staff_rows = conn.execute("SELECT * FROM staff ORDER BY sort_order ASC, id ASC").fetchall()
        staff_out = [staff_to_dict(r, include_secret=True) for r in staff_rows]
        dc_rows = conn.execute("SELECT * FROM daily_closes ORDER BY date DESC, id DESC").fetchall()
        dc_out = [dc_to_dict(r) for r in dc_rows]
        pb_rows = conn.execute("SELECT * FROM paybacks ORDER BY date DESC, id DESC").fetchall()
        pb_out = [
            {
                "id": r["id"], "month": r["month"], "date": r["date"], "branch": r["branch"],
                "customer": r["customer"], "bankAccount": r["bank_account"], "amount": r["amount"],
                "seller": r["seller"], "paid": bool(r["paid"]), "memo": r["memo"] or "",
            }
            for r in pb_rows
        ]
        pay_rows = conn.execute("SELECT * FROM payroll ORDER BY month DESC, staff_id ASC").fetchall()
        pay_out = [
            {
                "month": r["month"], "staffId": r["staff_id"], "sales": r["sales"], "deals": r["deals"],
                "bonus": r["bonus"], "deductExtra": r["deduct_extra"], "paid": bool(r["paid"]), "memo": r["memo"] or "",
            }
            for r in pay_rows
        ]
        pnl_rows = conn.execute("SELECT * FROM pnl_branch ORDER BY month DESC, branch ASC").fetchall()
        pnl_out = [dict(r) for r in pnl_rows]
        sched_rows = conn.execute("SELECT * FROM schedules ORDER BY date DESC, id DESC").fetchall()
        sched_out = [dict(r) for r in sched_rows]
        meet_rows = conn.execute("SELECT * FROM meetings ORDER BY date DESC, id DESC").fetchall()
        meet_out = [dict(r) for r in meet_rows]
        post_rows = conn.execute("SELECT * FROM posts ORDER BY created_at DESC, id DESC").fetchall()
        post_out = [dict(r) for r in post_rows]
        promo_rows = conn.execute("SELECT * FROM promotions ORDER BY month DESC, sort_order ASC, id DESC").fetchall()
        promo_out = [dict(r) for r in promo_rows]
        payload = {
            "exportedAt": today_kst(),
            "mode": "merge",
            "staff": staff_out,
            "dailyCloses": dc_out,
            "paybacks": pb_out,
            "payroll": pay_out,
            "pnl": pnl_out,
            "schedules": sched_out,
            "promotions": promo_out,
            "meetings": meet_out,
            "posts": post_out,
        }
        return app.response_class(
            response=json.dumps(payload, ensure_ascii=False, indent=2),
            status=200,
            mimetype="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="hanacompany-backup-{today_kst()}.json"'},
        )
    finally:
        conn.close()


@app.post("/api/admin/import-json")
def api_admin_import_json():
    if not is_owner():
        return jsonify(ok=False, error="대표자만 가져올 수 있습니다."), 403
    init_db()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="JSON 객체를 보내 주세요."), 400
    mode = str(data.get("mode", "merge")).strip().lower()
    if mode not in ("merge", "replace"):
        return jsonify(ok=False, error="mode는 merge 또는 replace만 가능합니다."), 400

    conn = get_conn()
    counts = {"staff": 0, "dailyCloses": 0, "payroll": 0, "pnl": 0, "paybacks": 0, "schedules": 0, "meetings": 0, "posts": 0, "skipped": 0}
    try:
        # ---- staff ----
        staff_list = data.get("staff")
        if isinstance(staff_list, list):
            if mode == "replace":
                conn.execute("DELETE FROM payroll")
                conn.execute("DELETE FROM staff")
            for i, s in enumerate(staff_list):
                if not isinstance(s, dict):
                    counts["skipped"] += 1
                    continue
                name = str(_pick(s, "name", "이름")).strip()
                if not name:
                    counts["skipped"] += 1
                    continue
                sid = str(_pick(s, "id")).strip()
                existing = conn.execute("SELECT * FROM staff WHERE id=?", (sid,)).fetchone() if sid else None
                if not existing:
                    existing = conn.execute("SELECT * FROM staff WHERE name=?", (name,)).fetchone()
                if existing:
                    sid = existing["id"]
                    code = existing["claim_code"]
                else:
                    sid = sid or ("st_" + secrets.token_hex(4))
                    code = make_code(conn)
                want_code = str(_pick(s, "claimCode", "claim_code", "code")).strip()
                if want_code and want_code.isdigit() and len(want_code) == 6:
                    clash = conn.execute("SELECT id FROM staff WHERE claim_code=? AND id<>?", (want_code, sid)).fetchone()
                    if not clash:
                        code = want_code
                role_val = str(_pick(s, "role", "직책", default="직원")).strip() or "직원"
                base = _to_int(_pick(s, "base", "기본급", default=0))
                inc_type = _norm_inc_type(_pick(s, "incType", "inc_type", default="none"))
                inc_rate = _to_float(_pick(s, "incRate", "inc_rate", default=0))
                inc_per_deal = _to_int(_pick(s, "incPerDeal", "inc_per_deal", default=0))
                tax_rate = _to_float(_pick(s, "taxRate", "tax_rate", default=3.3), 3.3)
                phone = str(_pick(s, "phone", "연락처")).strip()
                memo = str(_pick(s, "memo", "메모")).strip()
                if existing:
                    conn.execute(
                        """UPDATE staff SET name=?, role=?, base=?, inc_type=?, inc_rate=?, inc_per_deal=?,
                           tax_rate=?, phone=?, memo=?, claim_code=? WHERE id=?""",
                        (name, role_val, base, inc_type, inc_rate, inc_per_deal, tax_rate, phone, memo, code, sid),
                    )
                else:
                    max_ord = conn.execute("SELECT COALESCE(MAX(sort_order),0) FROM staff").fetchone()[0]
                    sort_order = _to_int(_pick(s, "sortOrder", "sort_order", default=max_ord + 1 + i), max_ord + 1)
                    conn.execute(
                        """INSERT INTO staff (id, name, role, base, inc_type, inc_rate, inc_per_deal, tax_rate, phone, memo, claim_code, bound_user, sort_order)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)""",
                        (sid, name, role_val, base, inc_type, inc_rate, inc_per_deal, tax_rate, phone, memo, code, sort_order),
                    )
                counts["staff"] += 1

        # ---- daily closes ----
        dc_list = data.get("dailyCloses")
        if dc_list is None:
            dc_list = data.get("daily_closes")
        if isinstance(dc_list, list):
            if mode == "replace":
                conn.execute("DELETE FROM daily_closes")
            for row in dc_list:
                if not isinstance(row, dict):
                    counts["skipped"] += 1
                    continue
                date_str = str(_pick(row, "date", "날짜", default=today_kst())).strip()[:10]
                if len(date_str) != 10:
                    counts["skipped"] += 1
                    continue
                month = date_str[:7]
                branch = str(_pick(row, "branch", "매장", default="본점")).strip()
                if branch not in BRANCHES:
                    branch = BRANCHES[0]
                branch = branch
                seller = str(_pick(row, "seller", "판매자", "담당")).strip()
                customer = str(_pick(row, "customer", "고객")).strip()
                vendor = str(_pick(row, "vendor", "거래처")).strip()
                contract_type = str(_pick(row, "contractType", "contract_type", default="공시")).strip() or "공시"
                carrier = str(_pick(row, "carrier", "통신사", default="SK")).strip() or "SK"
                model = str(_pick(row, "model", "기종", "모델")).strip()
                plan = str(_pick(row, "plan", "요금제")).strip()
                join_type = str(_pick(row, "joinType", "join_type", default="기기변경")).strip() or "기기변경"
                memo = str(_pick(row, "memo", "메모")).strip()
                payload = {
                    "usim": _pick(row, "usim", "유심", default=0),
                    "rb": _pick(row, "rb", default=0),
                    "extra": _pick(row, "extra", default=0),
                    "free": _pick(row, "free", default=0),
                    "addon": _pick(row, "addon", "부가", default=0),
                    "cash": _pick(row, "cash", "현금", default=0),
                    "usedPhone": _pick(row, "usedPhone", "used_phone", "중고폰", default=0),
                    "grade": _pick(row, "grade", "등급", default=0),
                    "quickFee": _pick(row, "quickFee", "quick_fee", "퀵", default=0),
                    "nextPay": _pick(row, "nextPay", "next_pay", "다음달", default=0),
                }
                usim, rb, extra, free, addon, cash, used_phone, grade, quick_fee, next_pay, gross, after_tax, final_sum = calc_daily_close(payload)
                dcid = str(_pick(row, "id")).strip()
                if not dcid:
                    dup = conn.execute(
                        """SELECT id FROM daily_closes WHERE date=? AND branch=? AND seller=? AND customer=? AND model=? AND gross=? AND final_sum=? LIMIT 1""",
                        (date_str, branch, seller, customer, model, gross, final_sum),
                    ).fetchone()
                    dcid = dup["id"] if dup else ("dc_" + secrets.token_hex(4))
                conn.execute(
                    """INSERT INTO daily_closes (
                         id, month, date, branch, seller, vendor, contract_type, customer, carrier,
                         model, plan, join_type, usim, rb, extra, free, addon, cash, used_phone,
                         grade, quick_fee, next_pay, gross, after_tax, final_sum, memo, created_by
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET
                         month=excluded.month, date=excluded.date, branch=excluded.branch,
                         seller=excluded.seller, vendor=excluded.vendor, contract_type=excluded.contract_type,
                         customer=excluded.customer, carrier=excluded.carrier, model=excluded.model,
                         plan=excluded.plan, join_type=excluded.join_type, usim=excluded.usim,
                         rb=excluded.rb, extra=excluded.extra, free=excluded.free, addon=excluded.addon,
                         cash=excluded.cash, used_phone=excluded.used_phone, grade=excluded.grade,
                         quick_fee=excluded.quick_fee, next_pay=excluded.next_pay, gross=excluded.gross,
                         after_tax=excluded.after_tax, final_sum=excluded.final_sum, memo=excluded.memo""",
                    (
                        dcid, month, date_str, branch, seller, vendor, contract_type, customer, carrier,
                        model, plan, join_type, usim, rb, extra, free, addon, cash, used_phone,
                        grade, quick_fee, next_pay, gross, after_tax, final_sum, memo, "import",
                    ),
                )
                counts["dailyCloses"] += 1

        # ---- payroll ----
        pay_list = data.get("payroll")
        if isinstance(pay_list, list):
            if mode == "replace":
                conn.execute("DELETE FROM payroll")
            for row in pay_list:
                if not isinstance(row, dict):
                    counts["skipped"] += 1
                    continue
                month = str(_pick(row, "month", "월")).strip()[:7]
                sid = str(_pick(row, "staffId", "staff_id")).strip()
                if not sid:
                    sname = str(_pick(row, "staffName", "name", "직원")).strip()
                    found = conn.execute("SELECT id FROM staff WHERE name=?", (sname,)).fetchone() if sname else None
                    sid = found["id"] if found else ""
                if len(month) != 7 or not sid:
                    counts["skipped"] += 1
                    continue
                if not conn.execute("SELECT 1 FROM staff WHERE id=?", (sid,)).fetchone():
                    counts["skipped"] += 1
                    continue
                conn.execute(
                    """INSERT INTO payroll (month, staff_id, sales, deals, bonus, deduct_extra, paid, memo)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(month, staff_id) DO UPDATE SET
                         sales=excluded.sales, deals=excluded.deals, bonus=excluded.bonus,
                         deduct_extra=excluded.deduct_extra, paid=excluded.paid, memo=excluded.memo""",
                    (
                        month, sid,
                        _to_int(_pick(row, "sales", "매출", default=0)),
                        _to_int(_pick(row, "deals", "건수", default=0)),
                        _to_int(_pick(row, "bonus", "보너스", default=0)),
                        _to_int(_pick(row, "deductExtra", "deduct_extra", "공제", default=0)),
                        1 if _pick(row, "paid", "지급", default=False) else 0,
                        str(_pick(row, "memo", "메모")).strip(),
                    ),
                )
                counts["payroll"] += 1

        # ---- P&L per branch ----
        pnl_list = data.get("pnl") or data.get("pnlBranches")
        if isinstance(pnl_list, dict):
            flat = []
            for br, v in pnl_list.items():
                if isinstance(v, dict):
                    item = dict(v)
                    item.setdefault("branch", br)
                    flat.append(item)
            pnl_list = flat
        if isinstance(pnl_list, list):
            if mode == "replace":
                conn.execute("DELETE FROM pnl_branch")
            for row in pnl_list:
                if not isinstance(row, dict):
                    counts["skipped"] += 1
                    continue
                month = str(_pick(row, "month", "월")).strip()[:7]
                branch = str(_pick(row, "branch", "매장")).strip()
                if len(month) != 7 or branch not in BRANCHES:
                    counts["skipped"] += 1
                    continue
                conn.execute(
                    """INSERT INTO pnl_branch (month, branch, revenue, labor, utilities, card, rent, internet, quick_delivery, mgmt_fee, printer, s1, tax, payback, etc, memo)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(month, branch) DO UPDATE SET
                         revenue=excluded.revenue, labor=excluded.labor, utilities=excluded.utilities,
                         card=excluded.card, rent=excluded.rent, internet=excluded.internet,
                         quick_delivery=excluded.quick_delivery, mgmt_fee=excluded.mgmt_fee,
                         printer=excluded.printer, s1=excluded.s1, tax=excluded.tax, payback=excluded.payback, etc=excluded.etc, memo=excluded.memo""",
                    (
                        month, branch,
                        _to_int(_pick(row, "revenue", "매출", default=0)),
                        _to_int(_pick(row, "labor", "인건비", default=0)),
                        _to_int(_pick(row, "utilities", "공과금", default=0)),
                        _to_int(_pick(row, "card", "카드", default=0)),
                        _to_int(_pick(row, "rent", "임대료", default=0)),
                        _to_int(_pick(row, "internet", "인터넷", default=0)),
                        _to_int(_pick(row, "quickDelivery", "quick_delivery", default=0)),
                        _to_int(_pick(row, "mgmtFee", "mgmt_fee", "관리비", default=0)),
                        _to_int(_pick(row, "printer", "프린터", default=0)),
                        _to_int(_pick(row, "s1", default=0)),
                        _to_int(_pick(row, "tax", "세금", "세금지출", default=0)),
                        _to_int(_pick(row, "payback", "페이백", "페이백지출", default=0)),
                        _to_int(_pick(row, "etc", "기타", default=0)),
                        str(_pick(row, "memo", "메모")).strip(),
                    ),
                )
                counts["pnl"] += 1

        # ---- paybacks (owner-only customer account payback ledger) ----
        pb_list = data.get("paybacks")
        if isinstance(pb_list, list):
            if mode == "replace":
                conn.execute("DELETE FROM paybacks")
            for row in pb_list:
                if not isinstance(row, dict):
                    counts["skipped"] += 1
                    continue
                date_str = str(_pick(row, "date", "날짜", default=today_kst())).strip()[:10]
                branch = str(_pick(row, "branch", "매장", default="본점")).strip()
                if len(date_str) != 10 or branch not in BRANCHES:
                    counts["skipped"] += 1
                    continue
                pbid = str(_pick(row, "id")).strip() or ("pb_" + secrets.token_hex(4))
                conn.execute(
                    """INSERT INTO paybacks (id, month, date, branch, customer, bank_account, amount, seller, paid, memo)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET
                         month=excluded.month, date=excluded.date, branch=excluded.branch,
                         customer=excluded.customer, bank_account=excluded.bank_account,
                         amount=excluded.amount, seller=excluded.seller, paid=excluded.paid, memo=excluded.memo""",
                    (
                        pbid,
                        date_str[:7],
                        date_str,
                        branch,
                        str(_pick(row, "customer", "고객")).strip(),
                        str(_pick(row, "bankAccount", "bank_account", "계좌")).strip(),
                        _to_int(_pick(row, "amount", "금액", default=0)),
                        str(_pick(row, "seller", "담당")).strip(),
                        1 if _pick(row, "paid", "지급완료", default=False) else 0,
                        str(_pick(row, "memo", "메모")).strip(),
                    ),
                )
                counts["paybacks"] += 1

        # ---- schedules ----
        sc_list = data.get("schedules")
        if isinstance(sc_list, list):
            if mode == "replace":
                conn.execute("DELETE FROM schedules")
            for row in sc_list:
                if not isinstance(row, dict):
                    counts["skipped"] += 1
                    continue
                title = str(_pick(row, "title", "제목")).strip()
                if not title:
                    counts["skipped"] += 1
                    continue
                scid = str(_pick(row, "id")).strip() or ("sc_" + secrets.token_hex(4))
                conn.execute(
                    """INSERT INTO schedules (id, date, time, type, staff_name, title, done)
                       VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET
                         date=excluded.date, time=excluded.time, type=excluded.type,
                         staff_name=excluded.staff_name, title=excluded.title, done=excluded.done""",
                    (
                        scid,
                        str(_pick(row, "date", "날짜", default=today_kst())).strip(),
                        str(_pick(row, "time", "시간")).strip(),
                        str(_pick(row, "type", "종류", default="work")).strip() or "work",
                        str(_pick(row, "staff", "staffName", "담당", default="전체")).strip() or "전체",
                        title,
                        1 if _pick(row, "done", "완료", default=False) else 0,
                    ),
                )
                counts["schedules"] += 1

        # ---- meetings ----
        mt_list = data.get("meetings")
        if isinstance(mt_list, list):
            if mode == "replace":
                conn.execute("DELETE FROM meetings")
            for row in mt_list:
                if not isinstance(row, dict):
                    counts["skipped"] += 1
                    continue
                title = str(_pick(row, "title", "제목")).strip()
                if not title:
                    counts["skipped"] += 1
                    continue
                mid = str(_pick(row, "id")).strip() or ("mt_" + secrets.token_hex(4))
                actions = row.get("actions", [])
                if not isinstance(actions, list):
                    actions = []
                clean_actions = [
                    {"text": str(a.get("text", "")).strip(), "done": bool(a.get("done"))}
                    for a in actions
                    if isinstance(a, dict) and str(a.get("text", "")).strip()
                ]
                conn.execute(
                    """INSERT INTO meetings (id, date, title, attendees, notes, actions_json)
                       VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET
                         date=excluded.date, title=excluded.title, attendees=excluded.attendees,
                         notes=excluded.notes, actions_json=excluded.actions_json""",
                    (
                        mid,
                        str(_pick(row, "date", "날짜", default=today_kst())).strip(),
                        title,
                        str(_pick(row, "attendees", "참석자")).strip(),
                        str(_pick(row, "notes", "내용")).strip(),
                        json.dumps(clean_actions, ensure_ascii=False),
                    ),
                )
                counts["meetings"] += 1

        # ---- posts ----
        ps_list = data.get("posts")
        if isinstance(ps_list, list):
            if mode == "replace":
                conn.execute("DELETE FROM posts")
            for row in ps_list:
                if not isinstance(row, dict):
                    counts["skipped"] += 1
                    continue
                title = str(_pick(row, "title", "제목")).strip()
                if not title:
                    counts["skipped"] += 1
                    continue
                pid = str(_pick(row, "id")).strip() or ("ps_" + secrets.token_hex(4))
                channel = str(_pick(row, "channel", default="meeting")).strip()
                if channel not in ("meeting", "suggestion"):
                    channel = "meeting"
                conn.execute(
                    """INSERT INTO posts (id, channel, author_name, author_user, is_anon, title, body, status, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET
                         channel=excluded.channel, title=excluded.title, body=excluded.body,
                         status=excluded.status""",
                    (
                        pid,
                        channel,
                        str(_pick(row, "authorName", "author_name", default="대표")).strip() or "대표",
                        str(_pick(row, "authorUser", "author_user", default="owner")).strip() or "owner",
                        1 if _pick(row, "isAnon", "is_anon", default=False) else 0,
                        title,
                        str(_pick(row, "body", "내용")).strip(),
                        str(_pick(row, "status", default="open")).strip() or "open",
                        str(_pick(row, "createdAt", "created_at", default=now_kst().strftime("%Y-%m-%d %H:%M"))).strip(),
                    ),
                )
                counts["posts"] += 1

        if counts["staff"] or counts["dailyCloses"] or counts["payroll"]:
            conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('is_sample', '0')")
        conn.commit()
        return jsonify(ok=True, mode=mode, imported=counts)
    except Exception as exc:  # keep error readable for the owner, nothing sensitive leaked
        conn.rollback()
        return jsonify(ok=False, error=f"가져오기 실패: {type(exc).__name__}: {exc}"), 400
    finally:
        conn.close()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
