#!/usr/bin/env python3
"""네이버 쇼핑 / 쿠팡 최저가를 확인하고, 조건이 맞으면 카카오톡 '나에게 보내기'로 알림을 보냅니다.

알림 조건 (상품마다):
  1) 지금까지 기록된 가격보다 더 싼 가격이 나옴 (역대 최저가 갱신)
  2) target_price 이하로 떨어짐 (같은 가격으로 반복 알림하지 않음)

환경 변수 (GitHub Secrets):
  NAVER_CLIENT_ID, NAVER_CLIENT_SECRET          (필수)
  KAKAO_REST_API_KEY, KAKAO_REFRESH_TOKEN       (필수)
  KAKAO_CLIENT_SECRET                           (카카오 앱에서 Client Secret을 켰을 때만)
  COUPANG_ACCESS_KEY, COUPANG_SECRET_KEY        (선택: 쿠팡 파트너스 API 승인 후)

사용법: python3 price_alert.py [--dry-run]
  --dry-run : 카카오톡을 보내지 않고, state.json도 저장하지 않음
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

ROOT = os.path.dirname(os.path.abspath(__file__))
ITEMS_PATH = os.path.join(ROOT, "items.json")
STATE_PATH = os.path.join(ROOT, "state.json")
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

def naver_search(query):
    cid, secret = os.environ.get("NAVER_CLIENT_ID"), os.environ.get("NAVER_CLIENT_SECRET")
    if not cid or not secret:
        raise RuntimeError("NAVER_CLIENT_ID / NAVER_CLIENT_SECRET 가 설정되지 않았습니다.")
    out = []
    for sort in ("sim", "asc"):  # 정확도순 + 낮은가격순 둘 다 확인
        qs = urllib.parse.urlencode({"query": query, "display": 100, "sort": sort})
        r = http_json("GET", "https://openapi.naver.com/v1/search/shop.json?" + qs,
                      headers={"X-Naver-Client-Id": cid, "X-Naver-Client-Secret": secret})
        for it in r.get("items", []):
            price = str(it.get("lprice", "")).strip()
            if not price.isdigit() or int(price) <= 0:
                continue
            out.append({
                "source": "네이버",
                "title": clean_title(it.get("title", "")),
                "price": int(price),
                "mall": it.get("mallName") or "네이버",
                "link": it.get("link", ""),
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


def main():
    dry = "--dry-run" in sys.argv
    with open(ITEMS_PATH, encoding="utf-8") as f:
        items = json.load(f)
    state = {}
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH, encoding="utf-8") as f:
            state = json.load(f)
    before = copy.deepcopy(state.get("items", {}))
    st_items = state.setdefault("items", {})
    today = datetime.datetime.now(KST).date().isoformat()
    alerts, errors, checked = [], [], 0

    for item in items:
        name = item["name"]
        results, coupang_used = [], False
        for q in item.get("queries") or [name]:
            try:
                results += naver_search(q)
            except Exception as e:
                errors.append(f"[{name}] 네이버: {e}")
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
              + ("" if coupang_used else " (쿠팡 API 키 없음 → 네이버만)"))
        if not matched:
            continue

        checked += 1
        matched.sort(key=lambda r: r["price"])
        for r in matched[:5]:
            print(f"   {won(r['price']):>12}  {r['source']}/{r['mall']}  {r['title'][:60]}")
        best = matched[0]
        s = st_items.setdefault(name, {})
        reasons = evaluate(item, best, s, today)
        if reasons:
            text = (f"🔔 {name}\n" + "\n".join("· " + x for x in reasons)
                    + f"\n\n현재 최저가: {won(best['price'])}\n판매처: {best['source']} / {best['mall']}"
                    + f"\n역대 최저가: {won(s['lowest_ever'])} ({s['lowest_ever_at']})")
            alerts.append((text, best["link"]))

    for e in errors:
        print("오류:", e)

    if dry:
        for text, url in alerts:
            print("\n--- [dry-run] 보낼 메시지 ---\n" + text + "\n" + url)
        return 1 if errors and checked == 0 else 0

    send_failed = None
    if alerts:
        try:
            token = kakao_access_token(state)
            for text, url in alerts:
                kakao_send(token, text, url)
            print(f"카카오톡 {len(alerts)}건 전송 완료")
        except Exception as e:
            send_failed = e
            state["items"] = before  # 알림이 안 갔으면 가격 기록도 되돌려서 다음 실행 때 다시 시도

    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")

    if send_failed:
        print("오류:", send_failed)
        return 1
    # 모든 소스가 실패했으면 실패로 표시 → GitHub가 실패 메일을 보내줌
    return 1 if errors and checked == 0 else 0


if __name__ == "__main__":
    sys.exit(main())
