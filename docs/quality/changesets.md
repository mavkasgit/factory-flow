# Чек-лист изменения прод-данных: до / после / сравнение / откат

Правило и границы — раздел
[«Изменения прод-данных: версии до/после»](../deployment.md#изменения-прод-данных-версии-допосле)
в [`docs/deployment.md`](../deployment.md); источник правила —
[`docs/stock-import-1c-spec.md`](../stock-import-1c-spec.md) §15. Здесь
исполняемая часть: что снять, куда положить, что приложить к тикету и как
откатиться.

Чек-лист заполняет автор изменения; «ок» или «откатываем» ставит заказчик.
`changeset` здесь — каталог артефактов приёмки (`changesets/<label>`), это не
`plan_change_sets` импорта плана.

**Почему restore point лежит снаружи.** 2026-12-10 `git worktree remove --force`
прошёл через junction и удалил `data` целиком: БД, `data/storage-prod` и
`data/backups/{snapshots,changesets}` исчезли одним движением. Предохранитель
внутри зоны поражения не предохранитель, поэтому артефакты приёмки и слепки
живут в `<KTM_BACKUP_ROOT>` — вне репозитория и вне `data/`.

## 0. Метка и каталог

1. `<label> = #<тикет>-<slug>` — номер тикета и короткий латинский slug:
   `#461-aliases-1c`, `#462-changesets`. `<label>` одинаков для каталога, имён
   снимков и `meta.json`.
2. Каталог артефактов — `<KTM_BACKUP_ROOT>/changesets/<label>/` и для dev, и
   для prod. Дефолт корня — в [`docs/deployment.md`](../deployment.md); путь
   переопределяется переменной окружения. `data/backups/` — легаси: старые
   артефакты оттуда читаются, новые туда не пишутся.
3. В shell метку берите в кавычки: `#` иначе начинает комментарий —
   PowerShell `mkdir "$env:KTM_BACKUP_ROOT\changesets\#462-changesets"`,
   bash `mkdir -p "$KTM_BACKUP_ROOT/changesets/#462-changesets"`.

## 1. До изменения

- [ ] Каталог `<label>` создан, в нём заведён `meta.json` со
      `"status": "before"`.
- [ ] **БД prod:** ручной бэкап в разделе «Бэкапы» → «Создать»
      (`POST /api/backups`, тип `manual`, ротацией не удаляется). Имя архива и
      `sha256` записаны в `meta.json`. Приложение кладёт архив в
      `<STORAGE_ROOT>/backups`; restore point — копия архива в
      `<KTM_BACKUP_ROOT>/changesets/<label>/` (там же `sha256`). Рабочая копия
      под bind-mount не переживает `git worktree remove` и восстановлением не
      считается.
- [ ] **БД dev:** `npm run db:snapshot -- dump "#<тикет>-<slug>-before"`.
      Дамп ляжет в `<KTM_BACKUP_ROOT>/snapshots/<label>-before-<stamp>.sql`
      (туда пишет скрипт); имя файла записано в `meta.json` — `restore` берёт
      имя именно из `snapshots/`.
- [ ] **Каталог** (если меняется): «Справочник сырья» → «Операции» →
      «Экспорт: скачать справочник (Excel)»
      (`GET /api/catalog-import/export-excel`) → `final_catalog_before.xlsx`
      в каталог метки.
- [ ] **Массовый импорт** (если меняются остатки/план): ответ preview сохранён
      как `preview_before.json` (`POST /api/stock/import/remainders/preview`
      либо соответствующая ручка импорта).
- [ ] **Миграция/бэкфилл:** тот же файл миграции и вывод dry-run/предпросмотра
      сохранены рядом (`migration.sql`, `dry-run.txt`).
- [ ] Отпечатки сняты: `sha256` каждого файла «до» (Windows —
      `Get-FileHash <файл> -Algorithm SHA256`, Linux —
      `sha256sum <файл>`), отпечаток БД — имя дампа/архива и его `sha256`.

## 2. Изменение

- [ ] Изменение применено штатным путём: миграция `npm run db:migrate`, импорт
      через UI/ручку, каталог — `apply-excel`.
- [ ] В `meta.json` записаны команды/нажатия и время — дословно, чтобы их можно
      было повторить.
- [ ] При ошибке «после» не снимается: сначала откат по разделу 5, потом
      разбор. Половина пары не прикладывается к тикету.

## 3. После изменения

- [ ] **БД prod:** второй ручной бэкап тем же способом; имя и `sha256` — в
      `meta.json`.
- [ ] **БД dev:** `npm run db:snapshot -- dump "#<тикет>-<slug>-after"`.
- [ ] **Каталог:** повторный экспорт → `final_catalog_after.xlsx`.
- [ ] **Импорт:** id батча истории и ссылка на него записаны в `meta.json`
      (`"batch": { "import": "…", "batch_id": …, "history_url": … }`), preview
      сохранён как `preview_after.json`.
- [ ] **Отчёт изменений** `report.md`: строки `create/update/skip`, поля
      «было → стало», счётчики. Для каталога — diff двух xlsx, для импорта —
      детализация батча.
- [ ] `meta.json` переведён в `"status": "applied"`, заполнен `finished_at`.

## 4. Сравнение и приёмка

- [ ] Контрольная выборка (10–20 строк импорта или артикулов каталога) сверена
      глазами с источником.
- [ ] Счётчики сходятся с ожиданием: число `create/update/skip` объяснимо.
- [ ] Чего не касались — не изменилось: в diff нет посторонних строк.
- [ ] Пути к артефактам и `meta.json` приложены к тикету.
- [ ] Заказчик сравнил пару и вынес вердикт; в `meta.json` —
      `"comparison": { "reviewed_by": …, "verdict": "ok" | "rollback", … }`
      и `"status": "accepted"` либо откат по разделу 5.

## 5. Откат

| Что меняли | Как откатывать |
|---|---|
| Прод-БД (миграция, бэкфилл, массовая правка) | Восстановить ручной бэкап «до»: «Бэкапы» → «Восстановить» (`POST /api/backups/{filename}/restore`). Перед восстановлением снять ещё один бэкап текущего состояния — диагностику не теряем. |
| Dev БД | `npm run db:snapshot -- restore "<label>-before-<stamp>"` (имя без `.sql`, файл ищется в `<KTM_BACKUP_ROOT>/snapshots/`). |
| Импорт остатков | «История импортов остатков» → «Откатить». LIFO **по складу**: откатывается только последний импорт на этом складе, у остальных кнопка заблокирована с причиной. Ручка — `POST /api/stock/import/remainders/batches/{batch_id}/rollback` с `plan_token` из preview-отката. |
| Каталог | Повторно применить `final_catalog_before.xlsx` через `apply-excel` либо точечно поправить артикулы; `final_catalog_after.xlsx` остаётся для сверки. |
| Миграция схемы | Восстановление бэкапа «до» (данные гарантирует бэкап, не `downgrade`); `alembic downgrade` — только когда он детерминированно возвращает и данные. |

- [ ] Откат выполнен по строке своей категории, в `meta.json` —
      `"status": "rolled-back"`, причина и время.
- [ ] После отката снят артефакт фактического состояния и приложен к тикету:
      пара «до/после» не заменяется одним файлом — иначе непонятно, что
      осталось в базе.
- [ ] `db:snapshot` против prod не запускался (скрипт сам откажется при
      `ENV=prod`); на проде — только ручной бэкап приложения.

## 6. Реестр профилей — артефакт восстановления

`docs/catalog/ktm-profile-register.json` — не отчёт «как выглядел каталог», а
логический дамп каталога в git. Из него восстанавливаются артикулы, длины,
размеры, атрибуты, флаги обработки, пары, состав и слоты изображений
(`drawing_full`/`visual_origin` входят в отпечаток) — таблицы `products`,
`product_lengths`, `product_dimensions`, `product_processing_flags`,
`product_pairs`, `product_compositions`; планы, задания и остатки он не
трогает. Это важно после сноса `data/`: реестр остаётся единственным полным
источником каталога, а не отчётом о нём.

```bash
python scripts/restore-catalog-from-register.py --dry-run
python scripts/restore-catalog-from-register.py --apply --env .env.dev
python scripts/restore-catalog-from-register.py --emit-sql catalog-restore.sql
```

`--dry-run` сверяет пересчёт реестра с его `db_fingerprint` и ничего не пишет.
`--apply` восстанавливает БД из env-файла и падает, если отпечаток не совпал.
`--emit-sql` пишет временный SQL; в git едет реестр, а не SQL.

Доказательство, что путь рабочий, — round-trip тест
[`backend/tests/test_restore_catalog_from_register.py`](../../backend/tests/test_restore_catalog_from_register.py):
он поднимает одноразовую Postgres, вливает SQL из реестра, сверяет счётчики
из самого реестра (сейчас 219 артикулов, 412 длин, 218 размеров, 5 пар) и
требует от `scripts/build-profile-register.py --check` тот же отпечаток, что
записан в реестре (`db_fingerprint`). Сам `--check` доказывает только «БД не
отстала от реестра»; round-trip доказывает обратное направление — реестр
поднимает БД.

Фото — проверяемый инвариант: каждое фото реестра обязано лежать в
`assets/catalog-photos/` (единственная копия в git; `data/` переживает не всё).
Шаг гейта `catalog-photos` краснеет на нехватке; вручную —

```bash
node scripts/check-catalog-photos.mjs --strict
```

## Шаблон `meta.json`

Поля обязательные; лишние можно добавлять, переименовывать — нет: по ним
ищут пару и откат.

```json
{
  "label": "#462-changesets",
  "ticket": "https://github.com/mavkasgit/ktm2000/issues/462",
  "author": "<имя>",
  "environment": "prod",
  "started_at": "2026-11-25T10:00:00+03:00",
  "finished_at": "2026-11-25T10:40:00+03:00",
  "status": "before",
  "commands": [
    "POST /api/backups",
    "POST /api/stock/import/remainders/preview",
    "POST /api/stock/import/remainders"
  ],
  "db": {
    "database": "ktm2000_prod",
    "before": {
      "ref": "backup_2026-11-25_07-00-00.zip",
      "sha256": "<hex>"
    },
    "after": {
      "ref": "backup_2026-11-25_07-40-00.zip",
      "sha256": "<hex>"
    }
  },
  "artifacts": {
    "before": [
      { "file": "final_catalog_before.xlsx", "sha256": "<hex>" },
      { "file": "preview_before.json", "sha256": "<hex>" }
    ],
    "after": [
      { "file": "final_catalog_after.xlsx", "sha256": "<hex>" },
      { "file": "preview_after.json", "sha256": "<hex>" },
      { "file": "report.md", "sha256": "<hex>" }
    ]
  },
  "batch": {
    "import": "остатки",
    "batch_id": 123,
    "history_url": "/spg/import-history"
  },
  "rollback": "restore before-бэкапа backup_2026-11-25_07-00-00.zip",
  "comparison": {
    "reviewed_by": "<заказчик>",
    "reviewed_at": "2026-11-25T12:00:00+03:00",
    "verdict": "ok",
    "notes": ""
  }
}
```

`status`: `before` → `applied` → `accepted` | `rolled-back`. Пару «до/после»
не удаляют после приёмки: это аудит изменения, а не временные файлы.
