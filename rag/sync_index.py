#!/usr/bin/env python3
"""
Синхронизация поискового индекса Yandex AI Studio с собранным корпусом (rag/out).

Принцип: в индексе — по одному файлу на страницу портала. Скрипт сравнивает sha256 из
rag/out/manifest.json с сохранённым состоянием (rag/state/index_state.json) и
  • загружает и добавляет в индекс только новые/изменённые страницы,
  • после успешной индексации удаляет из индекса старые версии и страницы, которых больше нет.
Так ID индекса не меняется, и агента в Agent Atelier перенастраивать не нужно.

Режимы:
  python rag/sync_index.py --init      # первый запуск: создать индекс и загрузить всё
  python rag/sync_index.py             # обычная синхронизация (после изменений в content/)
  python rag/sync_index.py --rebuild   # создать НОВЫЙ индекс с нуля (ID изменится! агента переподключить)
  python rag/sync_index.py --dry-run   # только показать, что будет сделано

Переменные окружения: YC_API_KEY, YC_FOLDER_ID  (+ необязательно VECTOR_STORE_ID, INDEX_NAME)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

BASE_URL = "https://ai.api.cloud.yandex.net/v1"
INDEX_NAME_DEFAULT = "tdoc-copy"


def make_client():
    from openai import OpenAI  # type: ignore

    key, folder = os.environ.get("YC_API_KEY"), os.environ.get("YC_FOLDER_ID")
    if not key or not folder:
        sys.exit("Не заданы переменные окружения YC_API_KEY и YC_FOLDER_ID")
    return OpenAI(api_key=key, base_url=BASE_URL, project=folder, max_retries=3, timeout=120)


def retry(fn, what: str, tries: int = 4):
    delay = 3
    for i in range(tries):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            if i == tries - 1:
                raise
            print(f"  … повтор ({what}): {type(e).__name__}: {str(e)[:150]}")
            time.sleep(delay)
            delay *= 2


def wait_file(client, store_id: str, file_id: str, timeout: int = 1800) -> None:
    t0 = time.time()
    while True:
        vf = client.vector_stores.files.retrieve(file_id, vector_store_id=store_id)
        status = getattr(vf, "status", "")
        if status == "completed":
            return
        if status in ("failed", "cancelled"):
            err = getattr(vf, "last_error", None)
            raise RuntimeError(f"индексация файла {file_id} завершилась статусом {status}: {err}")
        if time.time() - t0 > timeout:
            raise TimeoutError(f"индексация файла {file_id} не завершилась за {timeout} с")
        time.sleep(3)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="rag/out")
    ap.add_argument("--state", default="rag/state/index_state.json")
    ap.add_argument("--init", action="store_true", help="создать индекс, если его ещё нет")
    ap.add_argument("--rebuild", action="store_true", help="создать новый индекс (старый останется, удалите вручную)")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    out, state_path = Path(a.out), Path(a.state)
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    fmt = manifest["format"]
    state: dict = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    files_state: dict = state.get("files", {})

    store_id = os.environ.get("VECTOR_STORE_ID") or state.get("vector_store_id")
    if a.rebuild:
        store_id, files_state = None, {}
    if not store_id and not (a.init or a.rebuild):
        sys.exit("Индекс ещё не создан. Запустите с --init (первый раз) или задайте VECTOR_STORE_ID.")

    wanted = manifest["files"]
    to_add = [k for k, v in wanted.items() if files_state.get(k, {}).get("sha256") != v["sha256"]]
    to_remove = [k for k in files_state if k not in wanted]
    print(f"В корпусе файлов: {len(wanted)}; новых/изменённых: {len(to_add)}; удалённых: {len(to_remove)}; "
          f"индекс: {store_id or '(будет создан)'}")
    if a.dry_run:
        for k in to_add:
            print("  + ", wanted[k]["source"])
        for k in to_remove:
            print("  - ", k)
        return 0
    if not to_add and not to_remove and store_id:
        print("Индекс актуален — делать нечего.")
        return 0

    client = make_client()

    if not store_id:
        name = os.environ.get("INDEX_NAME") or INDEX_NAME_DEFAULT
        vs = client.vector_stores.create(
            name=name,
            metadata={"project": "tdoc", "source": "github"},
            chunking_strategy={"type": "static", "static": {"max_chunk_size_tokens": 1500, "chunk_overlap_tokens": 150}},
        )
        store_id = vs.id
        state = {"vector_store_id": store_id, "name": name, "files": {}}
        files_state = state["files"]
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"Создан индекс «{name}», ID: {store_id}")
    state["vector_store_id"] = store_id
    state["files"] = files_state

    def save() -> None:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")

    old_ids: list[str] = []
    failed: list[str] = []
    for n, key in enumerate(to_add, 1):
        meta = wanted[key]
        print(f"[{n}/{len(to_add)}] {meta['source']}  ({meta['chunks']} фрагм.)", flush=True)
        t0 = time.time()
        try:
            data = (out / meta["file"]).read_bytes()
            fname = Path(meta["file"]).name
            kwargs = {"extra_body": {"format": "chunks"}} if fmt == "chunks" else {}
            # API Яндекса проверяет MIME-тип: для формата chunks нужен application/jsonlines
            # (по расширению .jsonl SDK подставляет другой тип — и сервер отвечает 400).
            mime = "application/jsonlines" if fmt == "chunks" else "text/markdown"
            f = retry(lambda: client.files.create(file=(fname, data, mime), purpose="assistants", **kwargs), "upload")
            retry(lambda: client.vector_stores.files.create(vector_store_id=store_id, file_id=f.id), "attach")
            print("  … загружен, жду индексации", flush=True)
            wait_file(client, store_id, f.id)
            print(f"  ✓ проиндексирован за {time.time() - t0:.0f} с", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ ошибка: {type(e).__name__}: {e}", flush=True)
            failed.append(meta["source"])
            continue
        prev = files_state.get(key)
        if prev and prev.get("file_id"):
            old_ids.append(prev["file_id"])
        files_state[key] = {"sha256": meta["sha256"], "file_id": f.id, "source": meta["source"]}
        save()

    for key in to_remove:
        fid = files_state[key].get("file_id")
        if fid:
            old_ids.append(fid)
        del files_state[key]
    save()

    for fid in old_ids:       # старые версии удаляем только после того, как новые проиндексированы
        try:
            client.vector_stores.files.delete(fid, vector_store_id=store_id)
        except Exception as e:  # noqa: BLE001
            print(f"  ⚠ не удалось убрать {fid} из индекса: {e}")
        try:
            client.files.delete(fid)
        except Exception as e:  # noqa: BLE001
            print(f"  ⚠ не удалось удалить файл {fid}: {e}")

    print(f"Готово. Индекс: {store_id}; файлов в индексе: {len(files_state)}; обновлено: {len(to_add) - len(failed)}; "
          f"удалено: {len(to_remove)}; ошибок: {len(failed)}")
    if failed:
        print("Не загружены:", *failed, sep="\n  ")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
