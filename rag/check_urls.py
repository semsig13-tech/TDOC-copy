#!/usr/bin/env python3
"""
Проверка: все ссылки, которые бот может выдать, реально существуют на опубликованном портале.

  python rag/check_urls.py                 # сверка страниц с sitemap.xml портала
  python rag/check_urls.py --images        # + проверка каждой картинки (HEAD-запросы)

Запускайте ПОСЛЕ сборки корпуса (rag/out/manifest.json) и после публикации сайта.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, unquote


def fetch(url: str, method: str = "GET") -> tuple[int, bytes]:
    req = urllib.request.Request(quote(url, safe=":/%#?&=()+,;@!$*'~"), method=method,
                                 headers={"User-Agent": "tdoc-rag-check"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read() if method == "GET" else b""
    except urllib.error.HTTPError as e:
        return e.code, b""
    except Exception:  # noqa: BLE001
        return 0, b""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="rag/out")
    ap.add_argument("--images", action="store_true")
    a = ap.parse_args()

    manifest = json.loads((Path(a.out) / "manifest.json").read_text(encoding="utf-8"))
    base = manifest["base_url"]
    preview = (Path(a.out) / "preview.md").read_text(encoding="utf-8")

    urls = set(re.findall(r"^URL: (\S+)$", preview, flags=re.M))
    pages = {unquote(u.split("#")[0]) for u in urls}
    imgs = {unquote(u) for u in re.findall(r"^Ссылка на изображение: (\S+)$", preview, flags=re.M)}

    code, xml = fetch(base + "/sitemap.xml")
    if code != 200:
        print(f"Не удалось получить {base}/sitemap.xml (HTTP {code})")
        return 2
    site = {unquote(u).rstrip("/") for u in re.findall(r"<loc>([^<]+)</loc>", xml.decode("utf-8", "replace"))}
    missing = sorted(p for p in pages if p.rstrip("/") not in site and p.rstrip("/") != base)
    print(f"Страниц в ссылках бота: {len(pages)}; в sitemap портала: {len(site)}; не найдено: {len(missing)}")
    for m in missing:
        print("  ✗", m)

    bad_img: list[str] = []
    if a.images:
        with ThreadPoolExecutor(8) as ex:
            for u, (c, _) in zip(sorted(imgs), ex.map(lambda x: fetch(x, "HEAD"), sorted(imgs))):
                if c != 200:
                    bad_img.append(u)
        print(f"Картинок: {len(imgs)}; недоступно: {len(bad_img)}")
        for u in bad_img[:30]:
            print("  ✗", u)
    return 1 if missing or bad_img else 0


if __name__ == "__main__":
    sys.exit(main())
