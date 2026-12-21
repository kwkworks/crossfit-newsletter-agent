"""
인스타그램 카드뉴스 이미지 만들기 (발행 채널 추가용)

검수를 통과한 소식(newsletter.py의 item: category, source, evidence_source, draft)을
1080×1350(4:5) JPEG 카드로 그린다: 표지 1장 + 소식마다 1장.
인스타 API는 공개 URL의 JPEG만 받으므로 JPEG로 저장한다.
"""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H = 1080, 1350
PAD = 80
BG = (17, 19, 24)
PANEL = (30, 33, 41)
TEXT = (240, 242, 245)
SUB = (165, 172, 184)
CATEGORY_RGB = {"대회": (231, 76, 60), "훈련": (46, 204, 113),
                "영양·회복·연구": (52, 152, 219), "국내": (241, 196, 15)}
# 카드에는 컬러 이모지를 그릴 수 없어(폰트 한계) 글자 라벨만 쓴다
LABEL = {"훈련": "훈련 목적", "대회": "참가 포인트", "영양·회복·연구": "연구", "국내": "참여 포인트"}
WEEKDAY = "월화수목금토일"

# 한글 폰트 후보: 로컬 Windows → GitHub Actions(Ubuntu, fonts-noto-cjk) 순
FONT_CANDIDATES = {
    "regular": [os.getenv("CARD_FONT", ""), "C:/Windows/Fonts/malgun.ttf",
                "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"],
    "bold": [os.getenv("CARD_FONT_BOLD", ""), "C:/Windows/Fonts/malgunbd.ttf",
             "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"],
}


def font(weight: str, size: int) -> ImageFont.FreeTypeFont:
    for path in FONT_CANDIDATES[weight]:
        if path and Path(path).exists():
            return ImageFont.truetype(path, size)
    raise RuntimeError("한글 폰트를 찾지 못함: CARD_FONT / CARD_FONT_BOLD 환경 변수로 지정하세요")


def tidy(text: str) -> str:
    # 일부 폰트에 없는 기호를 글자로 바꾼다
    return (text or "").replace("♀", "여 ").replace("♂", "남 ").replace("\n", " ").strip()


def wrap(draw: ImageDraw.ImageDraw, text: str, f, width: int) -> list[str]:
    """띄어쓰기 기준으로 줄바꿈하고, 한 단어가 너무 길면 글자 단위로 자른다."""
    lines, line = [], ""
    for word in tidy(text).split(" "):
        trial = f"{line} {word}".strip()
        if draw.textlength(trial, font=f) <= width:
            line = trial
            continue
        if line:
            lines.append(line)
        line = ""
        for ch in word:
            if draw.textlength(line + ch, font=f) > width:
                lines.append(line)
                line = ""
            line += ch
    if line:
        lines.append(line)
    return lines


def text_block(draw, xy, text, f, width, fill, spacing=1.45) -> int:
    """여러 줄 글을 그리고 다음 y 좌표를 돌려준다."""
    x, y = xy
    step = int(f.size * spacing)
    for ln in wrap(draw, text, f, width):
        draw.text((x, y), ln, font=f, fill=fill)
        y += step
    return y


def block_height(draw, text, f, width, spacing=1.45) -> int:
    return len(wrap(draw, text, f, width)) * int(f.size * spacing)


def chip(draw, xy, label, rgb, f) -> int:
    x, y = xy
    w = draw.textlength(label, font=f) + 40
    draw.rounded_rectangle([x, y, x + w, y + f.size + 24], radius=(f.size + 24) // 2, fill=rgb)
    draw.text((x + 20, y + 10), label, font=f, fill=(255, 255, 255))
    return int(x + w)


def cover_card(items: list[dict], today: datetime) -> Image.Image:
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, W, 14], fill=(231, 76, 60))
    d.text((PAD, 120), "DAILY BRIEF", font=font("bold", 34), fill=SUB)
    d.text((PAD, 175), f"{today:%m.%d}", font=font("bold", 150), fill=TEXT)
    d.text((PAD, 350), f"{WEEKDAY[today.weekday()]}요일 · 오늘의 크로스핏 브리핑", font=font("bold", 44), fill=TEXT)
    d.text((PAD, 420), f"오늘 고른 소식 {len(items)}건", font=font("regular", 34), fill=SUB)

    # 소식 수에 맞춰 줄 높이를 정한다 (최대 5건이 하단 문구와 겹치지 않게)
    top, bottom = 500, H - 150
    row = min(152, (bottom - top) // max(len(items), 1))
    box = row - 16
    y = top
    f_chip, f_head = font("bold", 26), font("bold", 36)
    for i, it in enumerate(items, 1):
        d.rounded_rectangle([PAD, y, W - PAD, y + box], radius=22, fill=PANEL)
        cat = it["category"]
        d.rectangle([PAD, y, PAD + 10, y + box], fill=CATEGORY_RGB.get(cat, SUB))
        d.text((PAD + 40, y + box // 2 - 44), f"{i:02d}  {cat}", font=f_chip, fill=CATEGORY_RGB.get(cat, SUB))
        lines = wrap(d, it["draft"]["headline"], f_head, W - 2 * PAD - 80)
        head = lines[0] + ("…" if len(lines) > 1 else "")
        d.text((PAD + 40, y + box // 2 - 4), head, font=f_head, fill=TEXT)
        y += row
    d.text((PAD, H - 100), "모든 요약은 원문 근거와 자동 대조했어요 · AI 요약", font=font("regular", 28), fill=SUB)
    d.text((W - PAD - d.textlength("넘겨서 보기 →", font=font("bold", 30)), H - 102),
           "넘겨서 보기 →", font=font("bold", 30), fill=TEXT)
    return img


def item_card(it: dict, page: int, total: int) -> Image.Image:
    """내용이 넘치면 글자 크기를 줄여 가며 다시 그린다."""
    for scale in (1.0, 0.92, 0.85, 0.78, 0.72, 0.66):
        img = _item_card(it, page, total, scale)
        if img is not None:
            return img
    return _item_card(it, page, total, 0.6, force=True)


def _item_card(it, page, total, s, force=False):
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    cat, dr = it["category"], it["draft"]
    rgb = CATEGORY_RGB.get(cat, SUB)
    inner = W - 2 * PAD
    f_head, f_body = font("bold", int(54 * s)), font("regular", int(33 * s))
    f_label, f_fact_k = font("bold", int(30 * s)), font("bold", int(30 * s))
    f_fact = font("regular", int(30 * s))

    d.rectangle([0, 0, W, 14], fill=rgb)
    chip(d, (PAD, 70), cat, rgb, font("bold", 28))
    pg = f"{page}/{total}"
    d.text((W - PAD - d.textlength(pg, font=font("regular", 28)), 80), pg, font=font("regular", 28), fill=SUB)

    y = text_block(d, (PAD, 160), dr["headline"], f_head, inner, TEXT, 1.3) + 20
    y = text_block(d, (PAD, y), dr["summary"], f_body, inner, (215, 219, 226)) + 30

    # 인사이트 상자
    box_h = int(f_label.size * 1.9) + block_height(d, dr["insight"], f_body, inner - 70) + 40
    d.rounded_rectangle([PAD, y, W - PAD, y + box_h], radius=24, fill=PANEL)
    d.rectangle([PAD, y, PAD + 10, y + box_h], fill=rgb)
    d.text((PAD + 40, y + 26), LABEL.get(cat, "포인트"), font=f_label, fill=rgb)
    text_block(d, (PAD + 40, y + 26 + int(f_label.size * 1.7)), dr["insight"], f_body, inner - 70, TEXT)
    y += box_h + 36

    d.text((PAD, y), "핵심 정보", font=f_label, fill=SUB)
    y += int(f_label.size * 1.7)
    for fct in dr.get("key_facts", [])[:4]:
        k = f"{fct['label']}  "
        kw = d.textlength(k, font=f_fact_k)
        d.text((PAD, y), "•", font=f_fact, fill=rgb)
        d.text((PAD + 30, y), k, font=f_fact_k, fill=TEXT)
        lines = wrap(d, fct["value"], f_fact, inner - 30 - int(kw))
        first, rest = (lines[0] if lines else ""), " ".join(lines[1:])
        d.text((PAD + 30 + kw, y), first, font=f_fact, fill=(215, 219, 226))
        y += int(f_fact.size * 1.45)
        if rest:
            y = text_block(d, (PAD + 30, y), rest, f_fact, inner - 30, (215, 219, 226))
        y += 8

    foot = f"출처: {it['source']} · 근거: {it.get('evidence_source', '')} · 링크는 캡션에"
    if y > H - 120 and not force:
        return None
    d.line([PAD, H - 110, W - PAD, H - 110], fill=PANEL, width=2)
    d.text((PAD, H - 88), foot, font=font("regular", 26), fill=SUB)
    return img


def caption(items: list[dict], today: datetime) -> str:
    """인스타 캡션: 카드 안에는 링크를 넣을 수 없으므로 원문 링크를 여기에 모은다."""
    lines = [f"🏋️ 오늘의 크로스핏 브리핑 · {today.month}월 {today.day}일 ({WEEKDAY[today.weekday()]})", ""]
    for i, it in enumerate(items, 1):
        lines.append(f"{i:02d} [{it['category']}] {it['draft']['headline']}")
    lines += ["", "📎 원문"] + [f"{i:02d} {it['url']}" for i, it in enumerate(items, 1)]
    lines += ["", "요약은 AI가 쓰고, 원문 근거와 자동으로 대조해 검수했어요.",
              "", "#크로스핏 #crossfit #와드 #WOD #크로스핏대회 #운동연구 #크로스피터"]
    return "\n".join(lines)


# ── 오늘의 WOD 전용 카드 ────────────────────────────────────────────────────
# 박스 화이트보드처럼 "형식 → 동작 한 줄씩 → 남녀 기준"으로 보여 준다.
# 처방은 LLM 요약이 아니라 공식 페이지 원문에서 그대로 뽑는다 (숫자·동작이 바뀔 여지가 없음).
import re  # noqa: E402

SMALL_WORDS = {"of", "to", "or", "and", "the", "a", "in", "on", "with", "for", "at"}
OPTION_RE = re.compile(r"^(Intermediate|Beginner|Scaled|Masters?)\s+option:?$", re.I)
STOP_RE = re.compile(r"^(Post |Stimulus|Resources|Find a gym|Comments on|Compare to)", re.I)


def title_case(s: str) -> str:
    words = s.split(" ")
    return " ".join(w if (i and w.lower() in SMALL_WORDS) or any(c.isdigit() for c in w)
                    else "-".join(p if (j and p.lower() in SMALL_WORDS) else p[:1].upper() + p[1:]
                                  for j, p in enumerate(w.split("-")))
                    for i, w in enumerate(words))


def _parse_block(lines: list[str]) -> dict | None:
    if not lines:
        return None
    fmt = re.sub(r"\s*(of)?:\s*$", "", lines[0], flags=re.I)
    moves, std = [], []
    for ln in lines[1:]:
        if ln.startswith(("♀", "♂")):
            std.append(ln)
            continue
        m = re.match(r"^(\d+(?:[-/]\d+)*|\d+:\d+)\s+(.+)$", ln)
        moves.append((m.group(1), title_case(m.group(2))) if m else ("", title_case(ln)))
    return {"format": fmt.upper(), "moves": moves, "std": std}


def parse_wod(text: str) -> dict | None:
    """공식 WOD 본문 → {main, options:[(이름, 블록)], strategy}. 구조가 다르면 None (일반 카드로 대체)."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    blocks, cur, name, strategy, mode = [], [], "main", "", "wod"
    for ln in lines:
        if OPTION_RE.match(ln):
            if cur:
                blocks.append((name, cur))
            name, cur, mode = OPTION_RE.match(ln).group(1).capitalize(), [], "wod"
            continue
        if STOP_RE.match(ln):
            if cur:
                blocks.append((name, cur))
            cur = []
            mode = "strategy" if ln.lower().startswith("stimulus") else "skip"
            continue
        if mode == "wod":
            cur.append(ln)
        elif mode == "strategy":
            strategy += ln + " "
    if cur:
        blocks.append((name, cur))
    parsed = [(n, _parse_block(b)) for n, b in blocks]
    main = next((b for n, b in parsed if n == "main" and b), None)
    if not main or not main["moves"]:
        return None
    return {"main": main, "options": [(n, b) for n, b in parsed if n != "main" and b],
            "strategy": strategy.strip()}


def _moves(d, x, y, block, width, f_rep, f_move, rep_w, rgb, gap=1.35):
    for rep, name in block["moves"]:
        d.text((x + rep_w - d.textlength(rep, font=f_rep), y), rep, font=f_rep, fill=rgb)
        nx = x + rep_w + (18 if rep else -rep_w)
        lines = wrap(d, name, f_move, width - (nx - x))
        for ln in lines:
            d.text((nx, y), ln, font=f_move, fill=TEXT)
            y += int(f_move.size * gap)
    return y


def wod_board_card(it: dict, wod: dict, today: datetime, page: int, total: int) -> Image.Image:
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    rgb = CATEGORY_RGB["훈련"]
    d.rectangle([0, 0, W, 14], fill=rgb)
    chip(d, (PAD, 70), "오늘의 WOD", rgb, font("bold", 28))
    pg = f"{page}/{total}"
    d.text((W - PAD - d.textlength(pg, font=font("regular", 28)), 80), pg, font=font("regular", 28), fill=SUB)
    d.text((PAD, 150), f"{today:%y%m%d}", font=font("bold", 34), fill=SUB)

    # 본 WOD: 화이트보드처럼 크게
    m = wod["main"]
    y = 205
    for ln in wrap(d, m["format"], font("bold", 60), W - 2 * PAD):
        d.text((PAD, y), ln, font=font("bold", 60), fill=rgb)
        y += 80
    y += 10
    f_rep, f_move = font("bold", 52), font("bold", 52)
    rep_w = max([d.textlength(r, font=f_rep) for r, _ in m["moves"]] + [0])
    y = _moves(d, PAD, y, m, W - 2 * PAD, f_rep, f_move, rep_w, rgb)
    if m["std"]:
        y += 6
        d.text((PAD, y), "   ".join(m["std"]), font=font("regular", 36), fill=SUB)
        y += 60

    # 난이도별 옵션: 두 칸으로 나란히
    opts = wod["options"][:2]
    if opts:
        y += 30
        col_w = (W - 2 * PAD - 30) // len(opts)
        heights = []
        for i, (name, b) in enumerate(opts):
            x = PAD + i * (col_w + 30)
            yy = y + 28
            d.text((x + 28, yy), name.upper(), font=font("bold", 26), fill=rgb)
            yy += 46
            for ln in wrap(d, b["format"], font("bold", 30), col_w - 56):
                d.text((x + 28, yy), ln, font=font("bold", 30), fill=TEXT)
                yy += 42
            yy += 6
            rw = max([d.textlength(r, font=font("bold", 28)) for r, _ in b["moves"]] + [0])
            yy = _moves(d, x + 28, yy, b, col_w - 56, font("bold", 28), font("regular", 28), rw, rgb, 1.4)
            for s in b["std"]:
                d.text((x + 28, yy + 4), s, font=font("regular", 24), fill=SUB)
                yy += 36
            heights.append(yy - y + 24)
        hmax = max(heights)
        # 패널을 글 뒤에 깔기 위해 새 이미지에 다시 합성
        under = Image.new("RGB", (W, H), BG)
        ud = ImageDraw.Draw(under)
        for i in range(len(opts)):
            x = PAD + i * (col_w + 30)
            ud.rounded_rectangle([x, y, x + col_w, y + hmax], radius=22, fill=PANEL)
        mask = Image.new("L", (W, H), 0)
        ImageDraw.Draw(mask).rectangle([0, y, W, y + hmax], fill=255)
        img = Image.composite(Image.blend(under, img, 1.0) if False else _overlay(under, img, y, hmax), img, mask)
        d = ImageDraw.Draw(img)

    d.line([PAD, H - 110, W - PAD, H - 110], fill=PANEL, width=2)
    d.text((PAD, H - 88), "출처: CrossFit 공식 · 원문 처방 그대로 · 링크는 캡션에", font=font("regular", 26), fill=SUB)
    return img


def _overlay(under: Image.Image, img: Image.Image, y: int, h: int) -> Image.Image:
    """옵션 영역: 배경색이 아닌 픽셀(글자)만 패널 위에 올린다."""
    out = under.copy()
    region = img.crop((0, y, W, y + h))
    bg = Image.new("RGB", region.size, BG)
    from PIL import ImageChops
    diff = ImageChops.difference(region, bg).convert("L").point(lambda v: 255 if v > 8 else 0)
    out.paste(region, (0, y), diff)
    return out


def wod_purpose_card(it: dict, page: int, total: int) -> Image.Image:
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    rgb = CATEGORY_RGB["훈련"]
    d.rectangle([0, 0, W, 14], fill=rgb)
    chip(d, (PAD, 70), "오늘의 WOD", rgb, font("bold", 28))
    pg = f"{page}/{total}"
    d.text((W - PAD - d.textlength(pg, font=font("regular", 28)), 80), pg, font=font("regular", 28), fill=SUB)
    d.text((PAD, 170), "훈련 목적", font=font("bold", 64), fill=rgb)
    y = 280
    f = font("regular", 40)
    for s in re.split(r"(?<=[.!?다])\s+", it["draft"]["insight"].strip()):
        if not s:
            continue
        h = block_height(d, s, f, W - 2 * PAD - 70, 1.5) + 50
        if y + h > H - 140:
            break
        d.rounded_rectangle([PAD, y, W - PAD, y + h], radius=22, fill=PANEL)
        d.rectangle([PAD, y, PAD + 10, y + h], fill=rgb)
        text_block(d, (PAD + 40, y + 25), s, f, W - 2 * PAD - 70, TEXT, 1.5)
        y += h + 22
    d.line([PAD, H - 110, W - PAD, H - 110], fill=PANEL, width=2)
    d.text((PAD, H - 88), "출처: CrossFit 공식 Stimulus and Strategy · AI 요약", font=font("regular", 26), fill=SUB)
    return img


def is_official_wod(it: dict) -> bool:
    return it.get("source") == "CrossFit 공식" and it.get("category") == "훈련"


def render_cards(items: list[dict], today: datetime, out_dir: str | Path) -> tuple[list[Path], str]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    # 장 수를 먼저 정한다: 공식 WOD는 처방판 + 훈련 목적 2장, 나머지는 1장
    plan = []
    for it in items:
        wod = parse_wod(it.get("evidence") or it.get("summary", "")) if is_official_wod(it) else None
        plan += [("board", it, wod), ("purpose", it, wod)] if wod else [("item", it, None)]
    total = len(plan) + 1
    pages = [cover_card(items, today)]
    for n, (kind, it, wod) in enumerate(plan, 2):
        if kind == "board":
            pages.append(wod_board_card(it, wod, today, n, total))
        elif kind == "purpose":
            pages.append(wod_purpose_card(it, n, total))
        else:
            pages.append(item_card(it, n, total))
    paths = []
    for i, img in enumerate(pages, 1):
        p = out / f"card_{i:02d}.jpg"
        img.save(p, "JPEG", quality=92)
        paths.append(p)
    return paths, caption(items, today)
