#!/usr/bin/env python3
"""
Сборка RAG-корпуса для чат-бота портала TDOC (Quartz + Obsidian-Markdown).

Что делает скрипт
-----------------
1. Читает Markdown-исходники из content/ (кроме private, templates, .obsidian, черновиков).
2. Разворачивает Obsidian-синтаксис: вставки страниц/разделов ![[Страница#Раздел]],
   вики-ссылки, экранирование, <br> и т.п.
3. Для каждой картинки (content/media/**) получает текстовое описание и распознанный текст
   (через мультимодальную модель Yandex AI Studio) и вставляет эту «карточку изображения»
   в текст на то место, где картинка стоит на странице. Описания кэшируются по sha256 файла.
4. Режет каждую страницу на самодостаточные фрагменты (чанки до ~3200 символов).
   В начале КАЖДОГО фрагмента стоит заголовок с URL раздела на САЙТЕ (а не файла в репозитории).
5. Пишет по одному файлу на страницу в out/pages/ (+ manifest.json со sha256),
   чтобы sync_index.py обновлял в индексе только изменившиеся страницы.

Запуск:  python rag/build_corpus.py --content content --out rag/out
Самопроверка правил URL:  python rag/build_corpus.py --selftest
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures as cf
import hashlib
import io
import json
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, unquote

# ----------------------------------------------------------------------------------------
# Настройки (можно переопределить аргументами командной строки / переменными окружения)
# ----------------------------------------------------------------------------------------
DEFAULT_BASE_URL = "https://semsig13-tech.github.io/TDOC-copy"
MAX_CHUNK_CHARS = 3200          # целиком фрагмент с заголовком; лимит Яндекса — 8000, но эмбеддинг читает ~2048 токенов
MIN_FLUSH_H2 = 1200             # новый заголовок H1/H2 начинает новый фрагмент, если накоплено >= N символов
MIN_FLUSH_H3 = 2200             # то же для H3+
OCR_MAX_CHARS = 1500            # сколько символов распознанного текста картинки класть в фрагмент
IGNORE_DIRS = {"private", "templates", ".obsidian", ".trash"}          # как ignorePatterns в quartz.config.yaml
SKIP_FLAGS = {"draft": True, "publish": False, "unlisted": True}       # frontmatter: значение -> пропустить страницу
SKIP_IF_KEY = {"password"}                                             # страницы, закрытые паролем (encrypted-pages)
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"}
VISION_EXTS = IMAGE_EXTS - {".svg"}
SCHEMA_VERSION = "1"            # увеличьте, если меняете формат фрагментов: тогда переиндексируются все страницы

# ----------------------------------------------------------------------------------------
# URL: повторяем правила Quartz (пакет @quartz-community/utils, функция slugifyPath)
# ----------------------------------------------------------------------------------------

def slugify_segment(seg: str) -> str:
    seg = unicodedata.normalize("NFC", seg)
    seg = re.sub(r"\s", "-", seg)
    seg = seg.replace("&", "-and-").replace("%", "-percent")
    seg = seg.replace("?", "").replace("#", "")
    seg = re.sub(r'[<>:"|*]', "", seg)
    return seg.lower()


def slugify_path(path: str) -> str:
    return "/".join(slugify_segment(s) for s in path.split("/")).rstrip("/")


def page_slug(rel_posix: str) -> str:
    """content/A/B.md -> 'a/b' (как slugifyFilePath в Quartz)."""
    no_ext = rel_posix[:-3] if rel_posix.lower().endswith(".md") else rel_posix
    slug = slugify_path(no_ext)
    if slug.endswith("_index"):
        slug = slug[: -len("_index")] + "index"
    segs = slug.split("/")
    if len(segs) >= 2 and segs[-1] == segs[-2]:      # папка/папка.md -> страница папки
        segs[-1] = "index"
        slug = "/".join(segs)
    return slug


def asset_slug(rel_posix: str) -> str:
    """media/A B/1.png -> 'media/a-b/1.png' (расширение сохраняется как есть)."""
    stem, ext = os.path.splitext(rel_posix)
    return slugify_path(stem) + ext


def enc(path: str) -> str:
    """Кириллицу оставляем читаемой (так проще и точнее копировать), кодируем только то,
    что ломает Markdown-ссылки: пробелы и скобки."""
    return path.replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def page_url(base: str, slug: str) -> str:
    if slug == "index":
        return base + "/"
    if slug.endswith("/index"):
        return f"{base}/{enc(slug[:-len('/index')])}/"
    return f"{base}/{enc(slug)}"


def asset_url(base: str, rel_posix: str) -> str:
    return f"{base}/{enc(asset_slug(rel_posix))}"


def heading_anchor(text: str, seen: dict[str, int]) -> str:
    """Якорь заголовка как у github-slugger (его использует Quartz)."""
    t = text.lower()
    t = "".join(ch for ch in t if ch.isalnum() or ch in "-_ ")
    t = t.replace(" ", "-")
    n = seen.get(t, 0)
    seen[t] = n + 1
    return t if n == 0 else f"{t}-{n}"


# ----------------------------------------------------------------------------------------
# Разбор Markdown
# ----------------------------------------------------------------------------------------
FM_RE = re.compile(r"\A\ufeff?---\s*\n(.*?)\n---\s*\n?", re.S)
FENCE_RE = re.compile(r"^\s*(```|~~~)")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
EMBED_RE = re.compile(r"!\[\[([^\]]+?)\]\]")
MDIMG_RE = re.compile(r'!\[([^\]]*)\]\(([^)\s]+)(?:\s+"[^"]*")?\)')
WIKI_RE = re.compile(r"\[\[([^\]]+?)\]\]")
MDLINK_RE = re.compile(r"(?<!!)\[([^\]]+)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
BLOCKID_RE = re.compile(r"\s+\^([A-Za-z0-9-]+)\s*$")


def parse_frontmatter(text: str) -> tuple[dict, str]:
    m = FM_RE.match(text)
    if not m:
        return {}, text
    meta: dict = {}
    try:
        import yaml  # type: ignore

        loaded = yaml.safe_load(m.group(1)) or {}
        if isinstance(loaded, dict):
            meta = loaded
    except Exception:
        for line in m.group(1).splitlines():
            mm = re.match(r"^([\w-]+):\s*(.*)$", line)
            if mm:
                meta[mm.group(1)] = mm.group(2).strip()
    return meta, text[m.end():]


def clean_heading(text: str) -> str:
    text = re.sub(r"\\([_*\[\]()#`~|])", r"\1", text)
    text = MDLINK_RE.sub(r"\1", text)
    text = re.sub(r"[*`]{1,3}", "", text)          # подчёркивания не трогаем: CM_15
    return text.strip()


@dataclass
class Block:
    kind: str                # 'h' | 'p'
    text: str
    level: int = 0
    block_id: str | None = None


def parse_blocks(body: str) -> list[Block]:
    body = re.sub(r"%%.*?%%", "", body, flags=re.S)           # комментарии Obsidian
    body = re.sub(r"<!--.*?-->", "", body, flags=re.S)
    blocks: list[Block] = []
    buf: list[str] = []
    in_fence = False

    def flush() -> None:
        if buf:
            txt = "\n".join(buf).strip("\n")
            if txt.strip():
                bid = None
                m = BLOCKID_RE.search(txt)
                if m:
                    bid = m.group(1)
                    txt = txt[: m.start()]
                blocks.append(Block("p", txt, block_id=bid))
            buf.clear()

    for line in body.splitlines():
        if FENCE_RE.match(line):
            in_fence = not in_fence
            buf.append(line)
            continue
        if in_fence:
            buf.append(line)
            continue
        hm = HEADING_RE.match(line)
        if hm:
            flush()
            blocks.append(Block("h", clean_heading(hm.group(2)), level=len(hm.group(1))))
        elif not line.strip():
            flush()
        else:
            buf.append(line)
    flush()
    return blocks


# ----------------------------------------------------------------------------------------
# Контекст сборки
# ----------------------------------------------------------------------------------------
@dataclass
class Page:
    rel: str                      # путь относительно content/, POSIX
    title: str
    slug: str
    url: str
    blocks: list[Block]
    meta: dict


@dataclass
class Ctx:
    root: Path
    base: str
    pages: dict[str, Page]                       # rel -> Page
    by_name: dict[str, list[str]]                # lower(stem) -> [rel]
    images_by_name: dict[str, list[str]]         # lower(basename) -> [rel]
    all_images: set[str]
    cache: dict[str, dict]                       # sha256 -> {type, description, ocr}
    sha_of: dict[str, str] = field(default_factory=dict)       # rel image -> sha256
    used_images: set[str] = field(default_factory=set)
    image_context: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    broken_embeds: dict[tuple[str, str], set[str]] = field(default_factory=dict)  # (страница, раздел) -> где используется
    cur_context: str = ""
    depth: int = 0
    stack: list[str] = field(default_factory=list)


def resolve_image(ctx: Ctx, target: str, from_rel: str | None = None) -> str | None:
    target = target.strip().split("|")[0].strip()
    target = unquote(target)
    cand = target.lstrip("/")
    if cand in ctx.all_images:
        return cand
    if from_rel:
        sib = (Path(from_rel).parent / cand).as_posix()
        if sib in ctx.all_images:
            return sib
    hits = ctx.images_by_name.get(Path(cand).name.lower())
    if hits:
        return hits[0]
    return None


def resolve_page(ctx: Ctx, name: str) -> str | None:
    name = name.strip()
    key = name.lower()
    for rel in ctx.pages:
        if rel.lower() == key + ".md" or rel.lower() == key:
            return rel
    hits = ctx.by_name.get(Path(name).name.lower())
    if hits:
        # предпочесть совпадение по хвосту пути
        for rel in hits:
            if rel.lower().endswith(key + ".md"):
                return rel
        return hits[0]
    return None


def image_card(ctx: Ctx, rel: str) -> str:
    ctx.used_images.add(rel)
    ctx.image_context.setdefault(rel, ctx.cur_context)
    url = asset_url(ctx.base, rel)
    info = ctx.cache.get(ctx.sha_of.get(rel, ""), {})
    lines = ["[ИЗОБРАЖЕНИЕ]", f"Файл: {Path(rel).name}", f"Ссылка на изображение: {url}"]
    if info.get("type"):
        lines.append(f"Тип: {info['type']}")
    if info.get("description"):
        lines.append(f"Описание: {info['description']}")
    else:
        lines.append(f"Описание: иллюстрация из раздела «{ctx.cur_context}»; автоматическое описание не получено.")
    ocr = (info.get("ocr") or "").strip()
    if ocr:
        if len(ocr) > OCR_MAX_CHARS:
            ocr = ocr[:OCR_MAX_CHARS].rsplit(" ", 1)[0] + " …"
        lines.append(f"Текст на изображении: {ocr}")
    lines.append("[/ИЗОБРАЖЕНИЕ]")
    return "\n".join(lines)


def blocks_to_text(ctx: Ctx, page: Page, blocks: list[Block]) -> str:
    parts = []
    for b in blocks:
        if b.kind == "h":
            parts.append(f"**{b.text}**")
        else:
            t = inline(ctx, b.text, page.rel)
            if t.strip():
                parts.append(t)
    return "\n\n".join(parts)


def extract_section(page: Page, anchor: str) -> list[Block] | None:
    anchor = anchor.strip()
    if anchor.startswith("^"):
        bid = anchor[1:]
        for b in page.blocks:
            if b.block_id == bid:
                return [b]
        return None
    want = clean_heading(anchor).lower()
    out: list[Block] = []
    level = 0
    for b in page.blocks:
        if not level:
            if b.kind == "h" and b.text.lower() == want:
                level = b.level
                out.append(b)
        else:
            if b.kind == "h" and b.level <= level:
                break
            out.append(b)
    return out or None


def transclude(ctx: Ctx, target: str, host: Page) -> str:
    name, _, anchor = target.partition("#")
    name = name.split("|")[0]
    anchor = anchor.split("|")[0]
    rel = resolve_page(ctx, name) if name.strip() else host.rel
    if not rel:
        ctx.broken_embeds.setdefault((name.strip(), ""), set()).add(host.rel)
        return ""
    page = ctx.pages[rel]
    key = f"{rel}#{anchor}"
    if ctx.depth >= 3 or key in ctx.stack:
        return ""
    blocks = page.blocks
    if anchor:
        sec = extract_section(page, anchor)
        if sec is None:
            ctx.broken_embeds.setdefault((rel, anchor), set()).add(host.rel)
            return ""
        blocks = sec
        # заголовок самого раздела уже виден как контекст — оставляем жирным
    ctx.stack.append(key)
    ctx.depth += 1
    try:
        return blocks_to_text(ctx, page, blocks)
    finally:
        ctx.depth -= 1
        ctx.stack.pop()


TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")


def table_mode(ctx: Ctx, text: str, from_rel: str) -> str:
    """Блок содержит таблицу. В портале картинки часто «обёрнуты» в таблицу ради подписи «Рис. N».
    Картинки выносим в карточки, одноколоночные таблицы разворачиваем в обычный текст,
    многоколоночные оставляем таблицей (карточки — после неё)."""
    cards: list[str] = []

    def grab_embed(m: re.Match) -> str:
        target = m.group(1)
        ext = os.path.splitext(target.split("|")[0].split("#")[0].strip())[1].lower()
        if ext in IMAGE_EXTS:
            rel = resolve_image(ctx, target, from_rel)
            if rel:
                cards.append(image_card(ctx, rel))
            else:
                ctx.warnings.append(f"{from_rel}: картинка не найдена: {target}")
            return ""
        return m.group(0)

    def grab_md(m: re.Match) -> str:
        src = m.group(2)
        if re.match(r"^[a-z]+://", src):
            return m.group(0)
        rel = resolve_image(ctx, src, from_rel)
        if rel:
            cards.append(image_card(ctx, rel))
            return ""
        return m.group(0)

    text = EMBED_RE.sub(grab_embed, text)
    text = MDIMG_RE.sub(grab_md, text)
    lines = [l for l in text.split("\n") if l.strip() and not set(l.strip()) <= set("| ")]
    rows = [l for l in lines if l.strip().startswith("|")]
    if rows and all(len(l.strip().strip("|").split("|")) <= 1 for l in rows):
        out = []
        for l in lines:
            if l.strip().startswith("|"):
                if TABLE_SEP_RE.match(l):
                    continue
                l = l.strip().strip("|").strip()
            if l:
                out.append(l)
        return "\n\n".join(cards + (["\n".join(out)] if out else []))
    body = "\n".join(lines)
    return body + ("\n\n" + "\n\n".join(cards) if cards else "")


def inline(ctx: Ctx, text: str, from_rel: str) -> str:
    host = ctx.pages.get(from_rel)
    text = text.replace("\\|", "|")          # в таблицах Obsidian пишет ![[img.png\|682]]
    if any(l.strip().startswith("|") for l in text.split("\n")):
        text = table_mode(ctx, text, from_rel)

    # --- встраивания ![[...]]: картинки и вставки страниц
    def embed(m: re.Match) -> str:
        target = m.group(1)
        ext = os.path.splitext(target.split("|")[0].split("#")[0].strip())[1].lower()
        if ext in IMAGE_EXTS:
            rel = resolve_image(ctx, target, from_rel)
            if rel:
                return "\n" + image_card(ctx, rel) + "\n"
            ctx.warnings.append(f"{from_rel}: картинка не найдена: {target}")
            return ""
        if host is None:
            return ""
        return "\n\n" + transclude(ctx, target, host) + "\n\n"

    text = EMBED_RE.sub(embed, text)

    # --- обычные картинки ![alt](path)
    def mdimg(m: re.Match) -> str:
        alt, src = m.group(1), m.group(2)
        if re.match(r"^[a-z]+://", src):
            return f"(изображение «{alt}»: {src})" if alt else f"(изображение: {src})"
        rel = resolve_image(ctx, src, from_rel)
        if rel:
            return "\n" + image_card(ctx, rel) + "\n"
        return ""

    text = MDIMG_RE.sub(mdimg, text)

    # --- вики-ссылки [[Страница#Раздел|Текст]] -> простой текст
    def wiki(m: re.Match) -> str:
        inner = m.group(1)
        if "|" in inner:
            return inner.split("|", 1)[1]
        name, _, anchor = inner.partition("#")
        if anchor.startswith("^"):
            return name
        return f"{name} › {anchor}" if anchor and name else (anchor or name)

    text = WIKI_RE.sub(wiki, text)

    # --- HTML и прочий шум
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.I)
    text = re.sub(r'<a\s+[^>]*href="([^"]+)"[^>]*>(.*?)</a>', r"\2 (\1)", text, flags=re.I | re.S)
    text = re.sub(r"</?(span|b|i|u|strong|em|div|p|sup|sub|font|mark|center)[^>]*>", "", text, flags=re.I)
    text = re.sub(r"==(.+?)==", r"\1", text)
    text = re.sub(r"^(\s*>\s*)\[!(\w+)\][+-]?\s*", lambda m: f"{m.group(1)}{m.group(2).capitalize()}: ", text, flags=re.M)

    # внутренние относительные ссылки на .md -> просто текст; внешние оставляем
    def mdlink(m: re.Match) -> str:
        label, href = m.group(1), m.group(2)
        if re.match(r"^[a-z]+://", href) or href.startswith("mailto:"):
            return f"{label} ({href})" if label != href else href
        return label

    text = MDLINK_RE.sub(mdlink, text)
    text = re.sub(r"\\([_*\[\]()#`~|<>])", r"\1", text)      # CM\_15 -> CM_15
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ----------------------------------------------------------------------------------------
# Нарезка на фрагменты
# ----------------------------------------------------------------------------------------

def split_long(text: str, limit: int) -> list[str]:
    if len(text) <= limit:
        return [text]
    out: list[str] = []
    for sep in ("\n\n", "\n", ". "):
        if sep in text:
            parts = text.split(sep)
            cur = ""
            for p in parts:
                piece = p if not cur else cur + sep + p
                if len(piece) <= limit:
                    cur = piece
                else:
                    if cur:
                        out.append(cur)
                    if len(p) > limit:
                        out.extend(split_long(p, limit) if sep != ". " else [p[i:i + limit] for i in range(0, len(p), limit)])
                        cur = ""
                    else:
                        cur = p
            if cur:
                out.append(cur)
            return out
    return [text[i:i + limit] for i in range(0, len(text), limit)]


def make_header(page_title: str, url: str, path: str, section: str) -> str:
    lines = [f"СТРАНИЦА: {page_title}", f"URL: {url}", f"ПУТЬ: {path}"]
    if section:
        lines.append(f"РАЗДЕЛ: {section}")
    return "\n".join(lines)


def chunk_page(ctx: Ctx, page: Page) -> list[str]:
    ctx.cur_context = page.title
    path = " › ".join(Path(page.rel).with_suffix("").parts[:-1] + (page.title,)) if page.slug != "index" else page.title
    chunks: list[str] = []
    seen: dict[str, int] = {}
    hpath: list[tuple[int, str]] = []
    cur_anchor = ""
    buf: list[str] = []
    buf_meta: tuple[str, str] | None = None
    buf_len = 0

    def section_label() -> str:
        return " › ".join(t for _, t in hpath)

    def emit() -> None:
        nonlocal buf, buf_len, buf_meta
        if not buf:
            return
        anchor, sect = buf_meta or ("", "")
        url = page.url + (f"#{anchor}" if anchor else "")
        header = make_header(page.title, url, path, sect)
        chunks.append(header + "\n\n" + "\n\n".join(buf))
        buf, buf_len, buf_meta = [], 0, None

    for b in page.blocks:
        if b.kind == "h":
            while hpath and hpath[-1][0] >= b.level:
                hpath.pop()
            hpath.append((b.level, b.text))
            cur_anchor = heading_anchor(b.text, seen)
            ctx.cur_context = " › ".join([page.title] + [t for _, t in hpath])
            thr = MIN_FLUSH_H2 if b.level <= 2 else MIN_FLUSH_H3
            if buf_len >= thr:
                emit()
            text = "#" * min(b.level, 4) + " " + b.text
        else:
            text = inline(ctx, b.text, page.rel)
            if not text.strip():
                continue
        if buf_meta is None:
            buf_meta = (cur_anchor, section_label())
        header_len = len(make_header(page.title, page.url + "#" + cur_anchor, path, section_label())) + 2
        limit = MAX_CHUNK_CHARS - header_len
        for piece in split_long(text, max(limit, 800)):
            if buf and buf_len + len(piece) + 2 > limit:
                emit()
                buf_meta = (cur_anchor, section_label())
            buf.append(piece)
            buf_len += len(piece) + 2
    emit()
    return chunks


def structure_chunks(ctx: Ctx) -> list[str]:
    """Оглавление портала: помогает отвечать на «где найти…» и даёт ссылки на папки-разделы."""
    tree: dict[str, list[str]] = {}
    folders: set[str] = set()
    for rel, p in sorted(ctx.pages.items()):
        parent = "/".join(Path(rel).parts[:-1])
        tree.setdefault(parent, []).append(f"- {p.title} — {p.url}")
        parts = Path(rel).parts[:-1]
        for i in range(1, len(parts) + 1):
            folders.add("/".join(parts[:i]))
    lines = []
    for f in sorted(folders | set(tree)):
        if f:
            lines.append(f"\nПАПКА-РАЗДЕЛ: {f.replace('/', ' › ')} — {ctx.base}/{enc(slugify_path(f))}/")
        for item in tree.get(f, []):
            lines.append(item)
    text = "\n".join(lines).strip()
    header = make_header("Структура портала TDOC (оглавление разделов)", ctx.base + "/", "Портал TDOC", "")
    out = []
    for piece in split_long(text, MAX_CHUNK_CHARS - len(header) - 2):
        out.append(header + "\n\n" + piece)
    return out


def orphan_chunks(ctx: Ctx) -> list[str]:
    rels = sorted(ctx.all_images - ctx.used_images)
    if not rels:
        return []
    cards = []
    for rel in rels:
        ctx.cur_context = f"Иллюстрации: {Path(rel).parent.name}"
        cards.append(image_card(ctx, rel))
    header = make_header("Дополнительные иллюстрации портала", ctx.base + "/", "Портал TDOC", "Иллюстрации без привязки к тексту")
    out: list[str] = []
    cur: list[str] = []
    n = 0
    lim = MAX_CHUNK_CHARS - len(header) - 2
    for c in cards:
        if cur and n + len(c) > lim:
            out.append(header + "\n\n" + "\n\n".join(cur))
            cur, n = [], 0
        cur.append(c)
        n += len(c) + 2
    if cur:
        out.append(header + "\n\n" + "\n\n".join(cur))
    return out


# ----------------------------------------------------------------------------------------
# Загрузка репозитория
# ----------------------------------------------------------------------------------------

def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for blk in iter(lambda: f.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


def load_repo(content: Path, base: str, cache: dict) -> Ctx:
    pages: dict[str, Page] = {}
    by_name: dict[str, list[str]] = {}
    all_images: set[str] = set()
    images_by_name: dict[str, list[str]] = {}
    skipped: list[str] = []
    for p in sorted(content.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(content).as_posix()
        if any(part in IGNORE_DIRS or part.endswith(".trash") for part in Path(rel).parts):
            continue
        ext = p.suffix.lower()
        if ext in IMAGE_EXTS:
            all_images.add(rel)
            images_by_name.setdefault(p.name.lower(), []).append(rel)
        elif ext == ".md":
            raw = p.read_text(encoding="utf-8", errors="replace")
            meta, body = parse_frontmatter(raw)
            if any(k in meta for k in SKIP_IF_KEY) or any(meta.get(k) == v for k, v in SKIP_FLAGS.items()):
                skipped.append(rel)
                continue
            title = str(meta.get("title") or p.stem)
            slug = page_slug(rel)
            pages[rel] = Page(rel, title, slug, page_url(base, slug), parse_blocks(body), meta)
            by_name.setdefault(p.stem.lower(), []).append(rel)
    ctx = Ctx(content, base, pages, by_name, images_by_name, all_images, cache)
    for rel in all_images:
        ctx.sha_of[rel] = sha256_file(content / rel)
    if skipped:
        print(f"Пропущено страниц (draft/publish:false/пароль): {len(skipped)}")
    return ctx


# ----------------------------------------------------------------------------------------
# Описание картинок мультимодальной моделью
# ----------------------------------------------------------------------------------------
VISION_PROMPT = (
    "Ты помогаешь построить поисковый индекс технической документации «Таврида Электрик» "
    "(модули управления СМ_15, панель MMI, ПО Telarm Lite, релейная защита и автоматика, "
    "датчики VCS_Smart, модуль ArcNet-2, оптическая дуговая защита). "
    "Изображение взято из раздела «{ctx}». Верни ТОЛЬКО JSON без пояснений и без markdown-обёртки:\n"
    '{{"type": "скриншот интерфейса | схема | фото устройства | таблица | график | иное",'
    ' "description": "2-4 предложения по-русски: что изображено, какие окна/вкладки/элементы/устройства видны, '
    'что с чем соединено на схеме, на что следует обратить внимание",'
    ' "ocr": "ВЕСЬ читаемый текст дословно: названия окон, вкладок, кнопок, полей, параметры и их значения, '
    "подписи выводов и клемм; строки разделяй символом ' | '. Если текста нет — пустая строка.\"}}\n"
    "Ничего не выдумывай: если значение не читается, пропусти его."
)


def prepare_image(path: Path, max_side: int = 1600) -> str:
    from PIL import Image  # type: ignore

    im = Image.open(path)
    im.load()
    if im.mode in ("RGBA", "LA", "P"):
        bg = Image.new("RGB", im.size, "white")
        im = im.convert("RGBA")
        bg.paste(im, mask=im.split()[-1])
        im = bg
    else:
        im = im.convert("RGB")
    if max(im.size) > max_side:
        im.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    im.save(buf, "PNG", optimize=True)
    data, mime = buf.getvalue(), "image/png"
    if len(data) > 3_500_000:
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=88)
        data, mime = buf.getvalue(), "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def parse_vision_json(raw: str) -> dict:
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S).strip()
    m = re.search(r"\{.*\}", raw, re.S)
    if m:
        try:
            d = json.loads(m.group(0))
            return {
                "type": str(d.get("type", "")).strip(),
                "description": str(d.get("description", "")).strip(),
                "ocr": str(d.get("ocr", "")).strip(),
            }
        except json.JSONDecodeError:
            pass
    return {"type": "", "description": raw[:600].strip(), "ocr": ""}


def describe_images(ctx: Ctx, cache_path: Path, limit: int | None) -> None:
    api_key, folder = os.environ.get("YC_API_KEY"), os.environ.get("YC_FOLDER_ID")
    todo: dict[str, str] = {}              # sha -> rel
    for rel in sorted(ctx.all_images):
        sha = ctx.sha_of[rel]
        if sha not in ctx.cache and Path(rel).suffix.lower() in VISION_EXTS and sha not in todo:
            todo[sha] = rel
    if not todo:
        print("Все изображения уже описаны (кэш актуален).")
        return
    if not (api_key and folder):
        print(f"⚠ Не заданы YC_API_KEY/YC_FOLDER_ID — {len(todo)} изображений остаются без описания.")
        return
    from openai import OpenAI  # type: ignore

    client = OpenAI(api_key=api_key, base_url="https://ai.api.cloud.yandex.net/v1", project=folder, max_retries=2)
    model = (os.environ.get("YC_VISION_MODEL") or "").strip() or "qwen3.6-35b-a3b"
    model_uri = model if "://" in model else f"gpt://{folder}/{model}"
    items = list(todo.items())[:limit] if limit else list(todo.items())
    print(f"Описываю изображений: {len(items)} (модель {model})")
    stop = {"msg": ""}   # ошибка настроек (ключ, модель, права) — дальше пробовать бессмысленно

    def work(item: tuple[str, str]) -> tuple[str, dict | None]:
        sha, rel = item
        if stop["msg"]:
            return sha, None
        err = ""
        for attempt in range(3):
            try:
                url = prepare_image(ctx.root / rel)
                prompt = VISION_PROMPT.format(ctx=ctx.image_context.get(rel) or Path(rel).parent.name)
                r = client.chat.completions.create(
                    model=model_uri,
                    temperature=0.1,
                    max_tokens=1200,
                    messages=[{"role": "user", "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": url}},
                    ]}],
                )
                d = parse_vision_json(r.choices[0].message.content or "")
                d["model"] = model
                return sha, d
            except Exception as e:  # noqa: BLE001
                err = f"{type(e).__name__}: {str(e)[:200]}"
                if getattr(e, "status_code", None) in (400, 401, 403, 404):
                    # повтор не поможет: неверная модель, ключ или права
                    if not stop["msg"]:
                        stop["msg"] = err
                    break
                time.sleep(2 * (attempt + 1))
        if not stop["msg"] or err == stop["msg"]:
            print(f"  ✗ {rel}: {err}")
        return sha, None

    done = 0
    with cf.ThreadPoolExecutor(max_workers=int(os.environ.get("VISION_WORKERS", "4"))) as ex:
        for sha, d in ex.map(work, items):
            if d:
                ctx.cache[sha] = d
            done += 1
            if done % 20 == 0:
                cache_path.write_text(json.dumps(ctx.cache, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
                print(f"  {done}/{len(items)}")
    cache_path.write_text(json.dumps(ctx.cache, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    if stop["msg"]:
        print(f"\n⚠ Описание картинок остановлено из-за ошибки настроек: {stop['msg']}\n"
              f"  Проверьте: модель «{model}» доступна в каталоге; у API-ключа есть право yc.ai.foundationModels.execute; "
              "переменная репозитория YC_VISION_MODEL либо не задана, либо содержит имя модели (например qwen3.6-35b-a3b) "
              "или полный адрес gpt://<каталог>/<модель>.")


# ----------------------------------------------------------------------------------------
# Самопроверка: URL, которые портал реально отдаёт (наблюдались на живом сайте)
# ----------------------------------------------------------------------------------------

def selftest() -> None:
    b = DEFAULT_BASE_URL
    cases = {
        "Параметрирование CM_15/Настройка CM_15 при помощи Telarm Lite/Создание конфигураций КРУ и реклоузеров.md":
            f"{b}/параметрирование-cm_15/настройка-cm_15-при-помощи-telarm-lite/создание-конфигураций-кру-и-реклоузеров",
        "Параметрирование CM_15/Настройка CM_15 при помощи MMI.md":
            f"{b}/параметрирование-cm_15/настройка-cm_15-при-помощи-mmi",
        "Компоненты Smart-платформы/Модуль управления серии СМ_15.md":
            f"{b}/компоненты-smart-платформы/модуль-управления-серии-см_15",
        "Компоненты Smart-платформы/Панель MMI.md": f"{b}/компоненты-smart-платформы/панель-mmi",
        "Компоненты Smart-платформы/Модуль ArcNet-2.md": f"{b}/компоненты-smart-платформы/модуль-arcnet-2",
        "Параметрирование CM_15/Описание и настройка релейной защиты и автоматики/Основные защиты/Максимальная токовая защита (МТЗ).md":
            f"{b}/параметрирование-cm_15/описание-и-настройка-релейной-защиты-и-автоматики/основные-защиты/максимальная-токовая-защита-%28мтз%29",
        "Smart-платформа.md": f"{b}/smart-платформа",
        "Log of change.md": f"{b}/log-of-change",
        "index.md": f"{b}/",
    }
    for rel, want in cases.items():
        got = page_url(b, page_slug(rel))
        assert got == want, f"\n  {rel}\n  получено: {got}\n  ожидалось: {want}"
    seen: dict[str, int] = {}
    assert heading_anchor("Релиз от 03.11.2026 - TDOC v1.1", seen) == "релиз-от-03112026---tdoc-v11"
    assert heading_anchor("Исправлено/обновлено", {}) == "исправленообновлено"
    assert heading_anchor("Добавлено", {}) == "добавлено"
    s: dict[str, int] = {}
    assert heading_anchor("Тест", s) == "тест" and heading_anchor("Тест", s) == "тест-1"
    assert asset_url(b, "media/Компоненты Smart-платформы/Панель MMI/4(1).png") == \
        f"{b}/media/компоненты-smart-платформы/панель-mmi/4%281%29.png"
    print("selftest OK: правила URL и якорей совпадают с наблюдаемыми на портале")


# ----------------------------------------------------------------------------------------
# main
# ----------------------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--content", default="content", help="папка с Markdown-исходниками")
    ap.add_argument("--out", default="rag/out", help="куда писать результат")
    ap.add_argument("--cache", default="rag/state/image_cache.json", help="кэш описаний картинок")
    ap.add_argument("--base-url", default=os.environ.get("PORTAL_BASE_URL") or DEFAULT_BASE_URL)
    ap.add_argument("--format", choices=["chunks", "md"], default="chunks",
                    help="chunks: готовые фрагменты (.jsonl, рекомендуется); md: обычные .md (запасной вариант)")
    ap.add_argument("--no-vision", action="store_true", help="не описывать картинки (быстрая проверка без API)")
    ap.add_argument("--vision-limit", type=int, default=None, help="описать не более N новых картинок (для теста)")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()

    selftest()
    if a.selftest:
        return 0

    base = a.base_url.rstrip("/")
    content, out = Path(a.content), Path(a.out)
    cache_path = Path(a.cache)
    cache: dict = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    ctx = load_repo(content, base, cache)
    print(f"Страниц: {len(ctx.pages)}, изображений: {len(ctx.all_images)}")

    # проход 1: собрать контекст каждой картинки (в каком разделе стоит)
    for page in ctx.pages.values():
        chunk_page(ctx, page)
    if not a.no_vision:
        describe_images(ctx, cache_path, a.vision_limit)
    ctx.used_images.clear()
    ctx.warnings.clear()

    # проход 2: итоговая сборка
    out.mkdir(parents=True, exist_ok=True)
    pages_dir = out / "pages"
    if pages_dir.exists():
        for old in pages_dir.iterdir():
            old.unlink()
    pages_dir.mkdir(exist_ok=True)

    manifest: dict = {"schema": SCHEMA_VERSION, "format": a.format, "base_url": base, "files": {}}
    preview: list[str] = []
    total_chunks = 0

    def write(key: str, label: str, url: str, chunks: list[str]) -> None:
        nonlocal total_chunks
        if not chunks:
            return
        if a.format == "chunks":
            data = "".join(json.dumps({"body": c}, ensure_ascii=False) + "\n" for c in chunks)
            fname = f"{key}.jsonl"
        else:
            data = "\n\n---\n\n".join(chunks) + "\n"
            fname = f"{key}.md"
        raw = data.encode("utf-8")
        (pages_dir / fname).write_bytes(raw)
        manifest["files"][key] = {
            "file": f"pages/{fname}", "sha256": hashlib.sha256(raw + SCHEMA_VERSION.encode()).hexdigest(),
            "source": label, "url": url, "chunks": len(chunks), "bytes": len(raw),
        }
        total_chunks += len(chunks)
        preview.append(f"\n\n######## {label}  ({len(chunks)} фрагм.)\n")
        preview.extend(f"\n----- фрагмент {i + 1} ({len(c)} симв.) -----\n{c}\n" for i, c in enumerate(chunks))

    for rel, page in sorted(ctx.pages.items()):
        key = "p_" + hashlib.sha1(rel.encode()).hexdigest()[:10]
        write(key, rel, page.url, chunk_page(ctx, page))
    write("s_structure", "(оглавление портала)", base + "/", structure_chunks(ctx))
    write("s_orphan_images", "(картинки без привязки к тексту)", base + "/", orphan_chunks(ctx))

    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / "preview.md").write_text("".join(preview), encoding="utf-8")

    big = [(k, v["chunks"]) for k, v in manifest["files"].items() if v["bytes"] > 100 * 1024 * 1024]
    nodesc = sum(1 for rel in ctx.all_images if Path(rel).suffix.lower() in VISION_EXTS and ctx.sha_of[rel] not in ctx.cache)
    print(f"Готово: файлов {len(manifest['files'])}, фрагментов {total_chunks}, "
          f"использовано картинок {len(ctx.used_images)}/{len(ctx.all_images)}, без описания {nodesc}")
    for w in sorted(set(ctx.warnings)):
        print("  ⚠", w)
    print_broken_embeds(ctx)
    return 0


def print_broken_embeds(ctx: Ctx) -> None:
    """Битые вставки ![[страница#раздел]] — группируем: одна строка на причину, а не на каждое место."""
    if not ctx.broken_embeds:
        return
    import difflib

    names = {Path(r).stem: r for r in ctx.pages}
    total = sum(len(v) for v in ctx.broken_embeds.values())
    print(f"\n⚠ Битые вставки Obsidian: {len(ctx.broken_embeds)} цели, {total} мест в страницах. "
          "Это ошибка содержимого репозитория: Quartz на портале тоже не покажет такой текст, "
          "поэтому в базу бота он не попадает. Исправьте вставки в Markdown (или верните страницу/раздел).")
    for (page, anchor), hosts in sorted(ctx.broken_embeds.items()):
        if anchor:
            print(f"  • в странице «{page}» нет раздела «{anchor}»")
        else:
            close = difflib.get_close_matches(page, list(names), n=2, cutoff=0.5)
            hint = f"; похожие страницы: {', '.join('«' + c + '»' for c in close)}" if close else ""
            print(f"  • нет страницы «{page}»{hint}")
        shown = sorted(hosts)[:5]
        print(f"    используется в {len(hosts)} стр.: " + "; ".join(Path(h).stem for h in shown) + (" …" if len(hosts) > 5 else ""))


if __name__ == "__main__":
    sys.exit(main())
