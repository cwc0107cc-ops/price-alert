#!/usr/bin/env python3
"""GitHub 이슈 양식(상품 추가/삭제, 핫딜 키워드)으로 들어온 요청을 items.json / hotdeal.json에 반영.
이슈 본문은 환경 변수 ISSUE_BODY로 받고, 결과 메시지는 result.txt에 씀 (이슈 댓글로 달림)."""
import json
import os
import re

ROOT = os.path.dirname(os.path.abspath(__file__))
ITEMS_PATH = os.path.join(ROOT, "items.json")
HOTDEAL_PATH = os.path.join(ROOT, "hotdeal.json")
DEFAULT_EXCLUDE = ["중고", "리퍼", "케이스만", "렌즈만", "코받침"]


def normalize(s):
    return re.sub(r"[^0-9A-Z가-힣]", "", s.upper())


def parse_form(body):
    """이슈 양식 본문('### 제목\n\n값')을 {제목: 값}으로."""
    out = {}
    for block in re.split(r"^### ", body or "", flags=re.M)[1:]:
        head, _, val = block.partition("\n")
        val = val.strip()
        out[head.strip()] = "" if val == "_No response_" else val
    return out


def field(form, prefix):
    for k, v in form.items():
        if k.startswith(prefix):
            return v
    return ""


def split_words(s):
    return [w.strip() for w in re.split(r"[,\n]", s) if w.strip()]


def load(path, default):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default


def save(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def won(n):
    return f"{n:,}원"


def add_item(form):
    name = re.sub(r"\s+", " ", field(form, "상품 이름")).strip()
    if not name:
        return "상품 이름이 비어 있어서 아무것도 하지 않았습니다."
    tokens = name.split()
    model = [t for t in tokens if re.search(r"\d", t)]  # 모델명·색상코드처럼 숫자가 든 단어
    must = split_words(field(form, "꼭 들어가야")) or model or tokens
    exclude = DEFAULT_EXCLUDE + [w for w in split_words(field(form, "제외할")) if w not in DEFAULT_EXCLUDE]
    digits = re.sub(r"[^\d]", "", field(form, "목표가"))
    target = int(digits) if digits else None
    queries = [name]
    if model and len(model) < len(tokens):
        queries.append(" ".join(model))
    extra = split_words(field(form, "추가 검색어"))
    queries += [q for q in extra if q not in queries]

    items = load(ITEMS_PATH, [])
    entry = {"name": name, "queries": queries, "must_include": must,
             "exclude": exclude, "target_price": target}
    for i, it in enumerate(items):
        if normalize(it["name"]) == normalize(name):
            # 이미 있는 상품이면 목표가만 바꾸고 나머지 설정은 유지
            it["target_price"] = target
            save(ITEMS_PATH, items)
            return (f"이미 추적 중인 **{it['name']}**의 목표가를 "
                    f"{won(target) if target else '없음'}으로 바꿨습니다.")
    items.append(entry)
    save(ITEMS_PATH, items)
    return (f"**{name}** 추적을 시작합니다.\n\n"
            f"- 검색어: {', '.join(queries)}\n- 상품명에 꼭 들어갈 단어: {', '.join(must)}\n"
            f"- 목표가: {won(target) if target else '없음 (역대 최저가 알림만)'}\n\n"
            "곧 카톡으로 현재 최저가가 옵니다. 다른 상품이 섞이면 '꼭 들어가야 하는 단어'를 넣어 다시 추가해주세요.")


def remove_item(form):
    name = field(form, "삭제할 상품")
    items = load(ITEMS_PATH, [])
    q = normalize(name)
    hits = [it for it in items if normalize(it["name"]) == q] or \
           [it for it in items if q and q in normalize(it["name"])]
    names = "\n".join(f"- {it['name']}" for it in items) or "- (없음)"
    if len(hits) != 1:
        why = "일치하는 상품이 없습니다" if not hits else "여러 상품이 일치합니다"
        return f"{why}. 아래 이름 중 하나를 그대로 적어주세요.\n\n{names}"
    items.remove(hits[0])
    save(ITEMS_PATH, items)
    return f"**{hits[0]['name']}** 추적을 그만뒀습니다."


def hotdeal(form):
    kw = re.sub(r"\s+", " ", field(form, "핫딜 키워드")).strip()
    action = field(form, "추가/삭제") or "추가"
    cfg = load(HOTDEAL_PATH, {"keywords": [], "exclude": []})
    kws = cfg.setdefault("keywords", [])
    if not normalize(kw):
        return "키워드가 비어 있어서 아무것도 하지 않았습니다."
    same = [k for k in kws if normalize(k) == normalize(kw)]
    if action.startswith("삭제"):
        if not same:
            return f"'{kw}' 키워드가 없습니다. 지금 키워드: {', '.join(kws) or '없음'}"
        for k in same:
            kws.remove(k)
        save(HOTDEAL_PATH, cfg)
        return f"핫딜 키워드 '{kw}'를 삭제했습니다. 남은 키워드: {', '.join(kws) or '없음'}"
    if same:
        return f"'{kw}'는 이미 등록돼 있습니다."
    kws.append(kw)
    save(HOTDEAL_PATH, cfg)
    return (f"핫딜 키워드 '{kw}'를 추가했습니다. 뽐뿌·루리웹 핫딜에 제목에 이 단어가 든 새 글이 "
            f"올라오면 카톡으로 알려드립니다. (띄어 쓴 여러 단어는 모두 들어가야 알림)")


def main():
    form = parse_form(os.environ.get("ISSUE_BODY", ""))
    if any(k.startswith("상품 이름") for k in form):
        msg = add_item(form)
    elif any(k.startswith("삭제할 상품") for k in form):
        msg = remove_item(form)
    elif any(k.startswith("핫딜 키워드") for k in form):
        msg = hotdeal(form)
    else:
        msg = "양식을 알아보지 못했습니다. 저장소 첫 화면의 링크로 양식을 열어 작성해주세요."
    print(msg)
    with open(os.path.join(ROOT, "result.txt"), "w", encoding="utf-8") as f:
        f.write(msg + "\n")


if __name__ == "__main__":
    main()
