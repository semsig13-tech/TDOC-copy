#!/usr/bin/env python3
"""
Вставляет код виджета чат-бота (rag/widget-snippet.html) в каждую HTML-страницу собранного сайта
(папка public/ после `npx quartz build`). Менять исходники Quartz не нужно.
Повторный запуск безопасен: уже вставленный виджет второй раз не добавляется.

  python rag/inject_widget.py public rag/widget-snippet.html
"""
import sys
from pathlib import Path

MARK = "<!-- tdoc-ai-widget -->"


def main() -> int:
    site = Path(sys.argv[1] if len(sys.argv) > 1 else "public")
    snippet_file = Path(sys.argv[2] if len(sys.argv) > 2 else "rag/widget-snippet.html")
    snippet = snippet_file.read_text(encoding="utf-8").strip()
    if not snippet or "ВСТАВЬТЕ" in snippet:
        print("widget-snippet.html пуст или содержит заглушку — виджет не вставлен")
        return 0
    block = f"{MARK}\n{snippet}\n{MARK}\n"
    n = 0
    for p in site.rglob("*.html"):
        t = p.read_text(encoding="utf-8", errors="ignore")
        if MARK in t or "</body>" not in t:
            continue
        p.write_text(t.replace("</body>", block + "</body>", 1), encoding="utf-8")
        n += 1
    print(f"Виджет добавлен на страниц: {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
