from __future__ import annotations

import argparse
import json
import sys

from .config import get_settings


def _session():
    from .db import init_db, make_engine, make_session_factory

    cfg = get_settings()
    engine = make_engine(cfg.database_url)
    init_db(engine)
    return cfg, make_session_factory(engine)()


def cmd_serve(a):
    import uvicorn

    uvicorn.run("warehouse.api.app:create_app", factory=True, host=a.host, port=a.port, reload=a.reload)


def cmd_bot(a):
    from .bot.telegram_bot import run_bot

    run_bot()


def cmd_init_db(a):
    _session()
    print("Базу ініціалізовано.")


def cmd_seed_demo(a):
    from .seed import seed_demo

    _, s = _session()
    print(json.dumps(seed_demo(s), ensure_ascii=False))


def cmd_sync_catalog(a):
    from .backends import build_backend, sync_catalog

    cfg, s = _session()
    backend = build_backend(cfg, s)
    print(json.dumps(sync_catalog(s, backend), ensure_ascii=False) if backend.catalog_is_external
          else "BACKEND=native: каталог ведеться локально, синхронізація не потрібна.")


def cmd_onec_discover(a):
    """Допомагає з'ясувати, яка в клієнта конфігурація 1С і які в ній імена об'єктів."""
    from .backends import BackendError, OneCODataBackend
    from .backends.onec_odata import load_mapping

    cfg = get_settings()
    try:
        b = OneCODataBackend(cfg.onec_base_url, cfg.onec_user, cfg.onec_password, mapping=load_mapping(cfg.onec_mapping_file),
                             verify_ssl=cfg.onec_verify_ssl)
        b.ping()
        print(f"✓ З'єднання з {cfg.onec_base_url} працює, автентифікація пройшла")
        entities = b.parse_metadata(b.metadata())
    except BackendError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        sys.exit(1)
    print(f"  Знайдено сутностей: {len(entities)}\n")
    for label, names in b.suggest_mapping(entities).items():
        print(f"{label}:")
        for n in names[:12] or ["— не знайдено (шукайте вручну за $metadata)"]:
            print(f"    {n}")
    if a.entity:
        print(f"\nРеквізити {a.entity}:")
        print("    " + ", ".join(entities.get(a.entity, ["— сутності немає"])))
    print("\nСкопіюйте warehouse/data/onec_mapping.default.yaml, підставте знайдені імена й задайте ONEC_MAPPING_FILE.")


def cmd_eval_matching(a):
    from .evaluation import evaluate_matching

    rep = evaluate_matching()
    print(json.dumps(rep.summary(), ensure_ascii=False, indent=2))
    if a.failures:
        for f in rep.failures:
            print(json.dumps(f, ensure_ascii=False))


def cmd_eval_extraction(a):
    from .evaluation import evaluate_extraction
    from .extraction.claude import build_extractor

    print(json.dumps(evaluate_extraction(build_extractor(get_settings()), a.folder), ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="warehouse", description="Склад · розпізнавання накладних")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="запустити API + веб-панель")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--reload", action="store_true")
    s.set_defaults(fn=cmd_serve)

    sub.add_parser("bot", help="запустити Telegram-бота").set_defaults(fn=cmd_bot)
    sub.add_parser("init-db", help="створити таблиці").set_defaults(fn=cmd_init_db)
    sub.add_parser("seed-demo", help="завантажити демо-каталог та історію руху").set_defaults(fn=cmd_seed_demo)
    sub.add_parser("sync-catalog", help="підтягнути каталог з 1С").set_defaults(fn=cmd_sync_catalog)

    d = sub.add_parser("onec-discover", help="діагностика підключення до 1С і підказка імен об'єктів")
    d.add_argument("--entity", help="показати реквізити сутності, напр. Catalog_Номенклатура")
    d.set_defaults(fn=cmd_onec_discover)

    e = sub.add_parser("eval-matching", help="виміряти точність зіставлення на тестовому наборі")
    e.add_argument("--failures", action="store_true", help="показати помилкові випадки")
    e.set_defaults(fn=cmd_eval_matching)

    x = sub.add_parser("eval-extraction", help="виміряти точність розпізнавання на папці зразків (фото + еталонний .json)")
    x.add_argument("folder")
    x.set_defaults(fn=cmd_eval_extraction)

    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
