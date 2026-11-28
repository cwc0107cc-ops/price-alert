#!/usr/bin/env python3
"""에누리 가격비교(네이버·쿠팡·11번가·백화점 등 여러 쇼핑몰 통합) 최저가를 확인하고,
조건이 맞으면 카카오톡 '나에게 보내기'로 알림을 보냅니다.
(네이버 쇼핑 검색 API는 2026년 7월 종료되어 사용하지 않음)

알림 조건 (상품마다):
  1) 지금까지 기록된 가격보다 더 싼 가격이 나옴 (역대 최저가 갱신)
  2) target_price 이하로 떨어짐 (같은 가격으로 반복 알림하지 않음)

환경 변수 (GitHub Secrets):
  KAKAO_REST_API_KEY, KAKAO_REFRESH_TOKEN       (필수)
  KAKAO_CLIENT_SECRET                           (카카오 앱에서 Client Secret을 켰을 때만)
  COUPANG_ACCESS_KEY, COUPANG_SECRET_KEY        (선택: 쿠팡 파트너스 API 승인 후)

사용법: python3 price_alert.py [--dry-run] [--test]
  --dry-run : 카카오톡을 보내지 않고, state.json도 저장하지 않음
  --test    : 가격 변동이 없어도 현재 최저가로 카톡을 한 번 보냄 (연결·링크 확인용)
"""
import copy
import datetime
import hashlib
import hmac
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.abspath(__file__))
ITEMS_PATH = os.path.join(ROOT, "items.json")
STATE_PATH = os.path.join(ROOT, "state.json")
HOTDEAL_PATH = os.path.join(ROOT, "hotdeal.json")
README_PATH = os.path.join(ROOT, "README.md")
REPO = os.environ.get("GITHUB_REPOSITORY", "cwc0107cc-ops/price-alert")
PRICE_INTERVAL_MIN = 50   # 핫딜은 10분마다, 가격 확인은 약 1시간마다
HOTDEAL_FEEDS = [          # 공식 RSS (아카라이브는 자동 접속을 막아서 제외)
    ("뽐뿌", "https://www.ppomppu.co.kr/rss.php?id=ppomppu"),
    ("뽐뿌 해외", "https://www.ppomppu.co.kr/rss.php?id=ppomppu4"),
    ("루리웹", "https://bbs.ruliweb.com/market/board/1020/rss"),
]
MAX_HOTDEAL_ALERTS = 5
KST = datetime.timezone(datetime.timedelta(hours=9))


# ---------------------------------------------------------------- HTTP

def http_json(method, url, headers=None, form=None, timeout=20):
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    hdrs = dict(headers or {})
    if data is not None:
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded;charset=utf-8")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"HTTP {e.code} {url.split('?')[0]}: {body}") from None


# ---------------------------------------------------------------- 상품 매칭

def normalize(s):
    return re.sub(r"[^0-9A-Z가-힣]", "", s.upper())


def clean_title(t):
    return html.unescape(re.sub(r"<[^>]+>", "", t)).strip()


def matches(title, item):
    nt = normalize(title)
    if not all(normalize(k) in nt for k in item.get("must_include", [])):
        return False
    return not any(normalize(k) in nt for k in item.get("exclude", []))


# ---------------------------------------------------------------- 가격 소스

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/130.0 Safari/537.36",
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Accept": "text/html,application/xhtml+xml",
}


def enuri_search(query):
    """에누리 가격비교 검색 결과 페이지의 구조화 데이터(JSON-LD)에서 상품/최저가를 읽음."""
    url = "https://www.enuri.com/search.jsp?" + urllib.parse.urlencode({"keyword": query})
    req = urllib.request.Request(url, headers=BROWSER_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            page = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"에누리 HTTP {e.code}") from None
    m = re.search(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', page, re.S)
    if not m:
        raise RuntimeError("에누리 페이지에서 상품 데이터를 찾지 못했습니다 (사이트 구조 변경 또는 차단).")
    data = json.loads(m.group(1))
    out = []
    for el in data.get("itemListElement", []):
        it = el.get("item") or {}
        offers = it.get("offers") or {}
        price = offers.get("lowPrice", offers.get("price"))
        try:
            price = int(price)
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        is_catalog = "/catalog/" in it.get("url", "")
        out.append({
            "source": "에누리",
            "title": html.unescape(it.get("name", "")),
            "price": price,
            "mall": f"가격비교 {offers.get('offerCount', '')}곳" if is_catalog else "개별 판매처",
            "link": it.get("url", ""),
        })
    return out


def coupang_search(query):
    """쿠팡 파트너스 Open API. 키가 없으면 None (건너뜀)."""
    ak, sk = os.environ.get("COUPANG_ACCESS_KEY"), os.environ.get("COUPANG_SECRET_KEY")
    if not ak or not sk:
        return None
    path = "/v2/providers/affiliate_open_api/apis/openapi/products/search"
    qs = urllib.parse.urlencode({"keyword": query, "limit": 10})
    signed_date = time.strftime("%y%m%dT%H%M%SZ", time.gmtime())
    sig = hmac.new(sk.encode(), (signed_date + "GET" + path + qs).encode(), hashlib.sha256).hexdigest()
    auth = f"CEA algorithm=HmacSHA256, access-key={ak}, signed-date={signed_date}, signature={sig}"
    r = http_json("GET", "https://api-gateway.coupang.com" + path + "?" + qs,
                  headers={"Authorization": auth, "Content-Type": "application/json;charset=UTF-8"})
    if str(r.get("rCode")) != "0":
        raise RuntimeError(f"쿠팡 API 오류: {r.get('rMessage')}")
    out = []
    for it in (r.get("data") or {}).get("productData", []):
        try:
            price = int(it.get("productPrice"))
        except (TypeError, ValueError):
            continue
        out.append({
            "source": "쿠팡",
            "title": it.get("productName", ""),
            "price": price,
            "mall": "쿠팡",
            "link": it.get("productUrl", ""),
        })
    return out


# ---------------------------------------------------------------- 핫딜 (RSS)

def fetch_feed(url):
    req = urllib.request.Request(url, headers=BROWSER_HEADERS)
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read()
    m = re.match(rb'\s*<\?xml[^>]*encoding=["\']([\w-]+)', raw)
    text = raw.decode(m.group(1).decode() if m else "utf-8", "replace")
    text = re.sub(r'^\s*<\?xml[^>]*\?>', "", text)
    out = []
    for it in ET.fromstring(text).iter("item"):
        title = (it.findtext("title") or "").strip()
        link = re.sub(r"^http://", "https://", (it.findtext("link") or "").strip())
        if title and link:
            out.append({"title": html.unescape(title), "link": link,
                        "id": (it.findtext("guid") or link).strip()})
    return out


def check_hotdeals(cfg, state, alerts, errors):
    kws = [k for k in cfg.get("keywords", []) if normalize(k)]
    if not kws:
        return
    excl = [x for x in cfg.get("exclude", []) if normalize(x)]
    hs = state.setdefault("hotdeal", {})
    first = "seen" not in hs   # 처음 실행 때는 기존 글을 '본 것'으로만 표시 (알림 폭탄 방지)
    seen = list(hs.get("seen", []))
    seen_set = set(seen)
    found = []
    for src, url in HOTDEAL_FEEDS:
        try:
            posts = fetch_feed(url)
        except Exception as e:
            errors.append(f"[핫딜] {src}: {e}")
            continue
        new = 0
        for p in posts:
            key = f"{src}|{p['id']}"
            if key in seen_set:
                continue
            seen_set.add(key)
            seen.append(key)
            new += 1
            if first:
                continue
            nt = normalize(p["title"])
            if any(normalize(x) in nt for x in excl):
                continue
            hit = next((k for k in kws if all(normalize(w) in nt for w in k.split())), None)
            if hit:
                found.append((src, p, hit))
        print(f"[핫딜] {src}: 글 {len(posts)}개, 새 글 {new}개")
    hs["seen"] = seen[-1500:]
    for src, p, hit in found[:MAX_HOTDEAL_ALERTS]:
        print(f"   키워드 [{hit}] {p['title'][:60]}")
        alerts.append((f"🔥 핫딜 [{hit}]\n{p['title']}\n\n출처: {src}", p["link"]))
    if len(found) > MAX_HOTDEAL_ALERTS:
        print(f"   (외 {len(found) - MAX_HOTDEAL_ALERTS}건은 생략)")


# ---------------------------------------------------------------- 현황 페이지

def write_readme(items, state, cfg):
    base = f"https://github.com/{REPO}"
    new = f"{base}/issues/new?template="
    st = state.get("items", {})
    lines = [
        "# 🔔 최저가 · 핫딜 알림", "",
        f"[➕ 상품 추가/목표가 변경]({new}1-add-item.yml) · "
        f"[➖ 상품 삭제]({new}2-remove-item.yml) · "
        f"[🔥 핫딜 키워드 추가/삭제]({new}3-hotdeal.yml)", "",
        f"마지막 가격 확인: {state.get('last_price_check', '-')} (약 1시간마다) · 핫딜은 10분마다 확인", "",
        "## 추적 중인 상품 (에누리 가격비교)", "",
        "| 상품 | 현재 최저가 | 역대 최저가 | 목표가 |", "|---|---:|---:|---:|",
    ]
    for it in items:
        s = st.get(it["name"], {})
        cur = s.get("current")
        cur_txt = f"[{won(cur['price'])}]({cur['link']})" if cur else "확인 전"
        low = f"{won(s['lowest_ever'])} ({s.get('lowest_ever_at', '')})" if s.get("lowest_ever") else "-"
        tgt = won(it["target_price"]) if it.get("target_price") else "-"
        lines.append(f"| {it['name']} | {cur_txt} | {low} | {tgt} |")
    lines += ["", "## 핫딜 키워드 (뽐뿌 · 뽐뿌 해외 · 루리웹)", ""]
    kws = cfg.get("keywords", [])
    lines += [f"- {k}" for k in kws] if kws else ["- (없음)"]
    if cfg.get("exclude"):
        lines += ["", "제외 단어: " + ", ".join(cfg["exclude"])]
    lines += ["", "자세한 사용법은 [설치방법.md](설치방법.md)를 보세요.", ""]
    with open(README_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


# ---------------------------------------------------------------- 카카오톡

def kakao_access_token(state):
    rest = os.environ.get("KAKAO_REST_API_KEY")
    seed = os.environ.get("KAKAO_REFRESH_TOKEN")
    if not rest or not seed:
        raise RuntimeError("KAKAO_REST_API_KEY / KAKAO_REFRESH_TOKEN 이 설정되지 않았습니다.")
    k = state.setdefault("kakao", {})
    seed_hash = hashlib.sha256(seed.encode()).hexdigest()[:16]
    # 사용자가 Secret을 새로 넣었으면(재인증) 그걸 쓰고, 아니면 자동 갱신된 토큰을 씀
    if k.get("seed_hash") != seed_hash:
        k.clear()
        k["seed_hash"] = seed_hash
    form = {"grant_type": "refresh_token", "client_id": rest,
            "refresh_token": k.get("refresh_token") or seed}
    if os.environ.get("KAKAO_CLIENT_SECRET"):
        form["client_secret"] = os.environ["KAKAO_CLIENT_SECRET"]
    r = http_json("POST", "https://kauth.kakao.com/oauth/token", form=form)
    if r.get("refresh_token"):  # 만료 1개월 전부터 새 refresh token이 발급됨
        k["refresh_token"] = r["refresh_token"]
    return r["access_token"]


def kakao_send(token, text, url):
    template = {"object_type": "text", "text": text[:200], "button_title": "상품 보기",
                "link": {"web_url": url, "mobile_web_url": url}}
    r = http_json("POST", "https://kapi.kakao.com/v2/api/talk/memo/default/send",
                  headers={"Authorization": f"Bearer {token}"},
                  form={"template_object": json.dumps(template, ensure_ascii=False)})
    if r.get("result_code") != 0:
        raise RuntimeError(f"카카오톡 전송 실패: {r}")


# ---------------------------------------------------------------- 메인 로직

def won(n):
    return f"{n:,}원"


def evaluate(item, best, s, today):
    """상품 상태 s를 갱신하고, 알림 사유 목록을 반환."""
    reasons = []
    price = best["price"]
    prev_low = s.get("lowest_ever")
    if prev_low is None:
        reasons.append("추적 시작")
    elif price < prev_low:
        reasons.append(f"역대 최저가 갱신 (이전 {won(prev_low)})")

    target = item.get("target_price")
    if target:
        if price <= target:
            last = s.get("last_target_alert")
            if last is None or price < last:
                reasons.append(f"목표가 {won(target)} 도달")
                s["last_target_alert"] = price
        else:
            s["last_target_alert"] = None  # 다시 목표가 아래로 내려오면 또 알림

    if prev_low is None or price < prev_low:
        s["lowest_ever"] = price
        s["lowest_ever_at"] = today
        s["lowest_ever_link"] = best["link"]
    s["current"] = {k: best[k] for k in ("price", "mall", "source", "link", "title")}
    s["checked_at"] = datetime.datetime.now(KST).isoformat(timespec="minutes")
    hist = s.setdefault("daily_low", {})
    hist[today] = min(price, hist.get(today, price))
    for d in sorted(hist)[:-365]:
        del hist[d]
    return reasons


def load_json(path, default):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default


def price_due(state, now):
    last = state.get("last_price_check")
    if not last:
        return True
    try:
        prev = datetime.datetime.fromisoformat(last)
    except ValueError:
        return True
    return (now - prev).total_seconds() >= PRICE_INTERVAL_MIN * 60


def main():
    dry = "--dry-run" in sys.argv
    test = "--test" in sys.argv  # 가격 변동이 없어도 현재 최저가로 카톡을 한 번 보냄
    items = load_json(ITEMS_PATH, [])
    cfg = load_json(HOTDEAL_PATH, {})
    state = load_json(STATE_PATH, {})
    before = copy.deepcopy({k: state.get(k) for k in ("items", "hotdeal")})
    now = datetime.datetime.now(KST)
    # 예약 실행(10분마다)일 때는 약 1시간에 한 번만 가격 확인, 수동 실행이면 항상 확인
    scheduled = os.environ.get("GITHUB_EVENT_NAME") == "schedule"
    do_prices = test or "--prices" in sys.argv or not scheduled or price_due(state, now)
    alerts, errors, price_errors = [], [], []

    check_hotdeals(cfg, state, alerts, errors)
    checked = check_prices(items, state, now, test, alerts, price_errors) if do_prices else None
    errors += price_errors

    for e in errors:
        print("오류:", e)

    if dry:
        for text, url in alerts:
            print("\n--- [dry-run] 보낼 메시지 ---\n" + text + "\n" + url)
        return 1 if checked == 0 and price_errors else 0

    send_failed = None
    if alerts:
        try:
            token = kakao_access_token(state)
            for text, url in alerts:
                kakao_send(token, text, url)
            print(f"카카오톡 {len(alerts)}건 전송 완료")
        except Exception as e:
            send_failed = e
            # 알림이 안 갔으면 기록도 되돌려서 다음 실행 때 다시 시도
            for k, v in before.items():
                if v is None:
                    state.pop(k, None)
                else:
                    state[k] = v

    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    write_readme(items, state, cfg)

    if send_failed:
        print("오류:", send_failed)
        return 1
    # 가격 소스가 모두 실패했으면 실패로 표시 → GitHub가 실패 메일을 보내줌
    return 1 if checked == 0 and price_errors else 0


def check_prices(items, state, now, test, alerts, errors):
    st_items = state.setdefault("items", {})
    for name in [n for n in st_items if n not in {i["name"] for i in items}]:
        del st_items[name]  # 목록에서 삭제된 상품 기록 정리
    today = now.date().isoformat()
    checked = 0
    enuri_cache = {}  # 같은 검색어는 한 번만 요청

    for item in items:
        name = item["name"]
        results, coupang_used = [], False
        for q in item.get("queries") or [name]:
            try:
                if q not in enuri_cache:
                    enuri_cache[q] = enuri_search(q)
                results += enuri_cache[q]
            except Exception as e:
                errors.append(f"[{name}] 에누리: {e}")
            try:
                c = coupang_search(q)
                if c is not None:
                    coupang_used = True
                    results += c
            except Exception as e:
                errors.append(f"[{name}] 쿠팡: {e}")

        seen, matched = set(), []
        for r in results:
            key = r["link"] or (r["title"], r["price"])
            if key in seen or not matches(r["title"], item):
                continue
            seen.add(key)
            matched.append(r)
        print(f"[{name}] 검색 결과 {len(results)}개, 일치 {len(matched)}개"
              + ("" if coupang_used else " (쿠팡 API 키 없음 → 에누리만)"))
        if not matched:
            continue

        checked += 1
        matched.sort(key=lambda r: r["price"])
        for r in matched[:5]:
            print(f"   {won(r['price']):>12}  {r['source']}/{r['mall']}  {r['title'][:60]}")
        best = matched[0]
        s = st_items.setdefault(name, {})
        reasons = evaluate(item, best, s, today)
        if test and not reasons:
            reasons = ["테스트 알림 (가격 변동 없음)"]
        if reasons:
            text = (f"🔔 {name}\n" + "\n".join("· " + x for x in reasons)
                    + f"\n\n현재 최저가: {won(best['price'])}\n판매처: {best['source']} / {best['mall']}"
                    + f"\n역대 최저가: {won(s['lowest_ever'])} ({s['lowest_ever_at']})")
            alerts.append((text, best["link"]))

    if items:
        state["last_price_check"] = now.isoformat(timespec="minutes")
    return checked


if __name__ == "__main__":
    sys.exit(main())
