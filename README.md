# Batch QA & Payout Verification Gate (`batch_qa`)

Гнучкий інструмент автоматичного контролю якості (QA), виявлення аномалій SAM 3 / геометрії та фіксації виплат анотаторам для проєктів **Label Studio** (відео та зображення).

---

## 1. Як працюють дані та конфігурація

### Джерело даних (Parquet-снапшот)
За замовчуванням `batch_qa` читає вивантажений снапшот Label Studio (`tasks.parquet`, `users.parquet`, `projects.parquet`, `metadata.parquet`) із:
* `--data-dir`: `~/projects/annotators_report/data`
* `--env-file`: `~/projects/annotators_report/.env` (змінні `LABEL_STUDIO_URL` та `LABEL_STUDIO_API_KEY` для посилань у звітах і `--list-live-projects`)

> **Важливо:** завжди перевіряйте рядок `Snapshot:` у виводі запуску або в `qa_summary.md`. Якщо ви щойно виправили помилки в Label Studio (наприклад, видалили дублікати `BLK-02`), спершу оновіть Parquet-снапшот у `~/projects/annotators_report`, і лише потім перезапускайте `batch_qa`.

### Ієрархія налаштувань (від базових до точкових)
Кожен наступний шар перевизначає лише вказані в ньому параметри (deep-merge):

1. `config.yaml` — базові тарифи, адмін-акаунти (`exclude_user_ids`) та стандартні пороги QA.
2. `--profile <name>` (`configs/profiles/*.yaml`) — готовий сценарій (відео SAM 3, ручне відео, OSINT дрібні цілі, зображення, WIP).
3. `--preset <name>` (`configs/projects.yaml`) — паспорт конкретного проєкту (`project_ids`, `profile`, `allowed_labels`, `approve_anomalies`, `overrides`).
4. `--set section.key=value` — разовий оверрайд будь-якого параметра з терміналу (можна вказувати кілька разів).

---

## 2. Швидкий старт (перегляд проєктів і профілів)

```bash
cd ~/projects/batch_qa

# 1. Подивитися доступні профілі та пресети
uv run python -m batch_qa --list-profiles

# 2. Подивитися проєкти та дату оновлення локального снапшоту
uv run python -m batch_qa --list-projects

# 3. Подивитися актуальні проєкти напряму з API Label Studio
uv run python -m batch_qa --list-live-projects

# 4. Перевірити підсумковий конфіг без запуску аудиту
uv run python -m batch_qa --preset p101_snow --show-config
```

---


## 2.1 Автоматичне оновлення снапшоту (`--sync`)

Додайте прапорець `--sync`, щоб перед аудитом автоматично запустити `update_data.py` у директорії `annotators_report` і підтягнути свіжі правки з Label Studio:

```bash
# Оновити снапшот і подивитися актуальний список проєктів
uv run python -m batch_qa --sync --list-projects

# Оновити снапшот і одразу прогнати аудит P101
uv run python -m batch_qa --preset p101_snow --sync

# Кастомна команда або папка синхронізації
uv run python -m batch_qa --project-id 101 --sync --sync-dir ~/projects/annotators_report --sync-cmd "uv run python update_data.py"
```

---

## 3. Готові сценарії запуску

### Сценарій А — Швидка перевірка зареєстрованого проєкту (`--preset`)
```bash
uv run python -m batch_qa --preset p101_snow
```

### Сценарій Б — Новий відеопроєкт із SAM 3 (без додавання в `projects.yaml`)
```bash
uv run python -m batch_qa \
  --project-id 105 \
  --profile video_sam3_dense
```

### Сценарій В — Проміжна перевірка незавершеного проєкту (WIP, менше 100% задач)
```bash
uv run python -m batch_qa \
  --project-id 105 \
  --profile wip_quick_check
```

### Сценарій Г — OSINT-відео Shahed / Geran із перевіркою дозволених класів і ліміту кейфреймів
```bash
uv run python -m batch_qa \
  --project-id 112 \
  --profile video_osint_shahed \
  --set qa.allowed_labels=shahed,geran_jet,gerbera \
  --set qa.max_kf_per_clip_hold=2000
```

### Сценарій Д — Статичні зображення (bbox / OBB) або зміна білінгу
```bash
# Оплата за task
uv run python -m batch_qa --project-id 120 --profile image_detect

# Оплата за object + фільтр за датою створення анотацій
uv run python -m batch_qa \
  --project-id 120 \
  --profile image_detect \
  --set tariffs.img_billing_unit=object \
  --date-from 2026-12-01 \
  --date-to 2026-12-18
```

### Сценарій Е — Підтвердження перевірених аномалій та фіксація виплат у `ledger.db`
1. Спочатку проженіть аудит **без** `--commit-payout`, щоб переконатися, що `Gate Status: PASS` (0 блокерів):
```bash
uv run python -m batch_qa \
  --preset p101_snow \
  --approve-anomalies 1203439
```
2. Після підтвердження статусу `PASS` зафіксуйте виплати в SQLite-реєстрі (`ledger.db` захищає від повторної оплати тих самих `annotation_id`):
```bash
uv run python -m batch_qa \
  --preset p101_snow \
  --approve-anomalies 1203439 \
  --commit-payout \
  --notes "P101 ML-79_snow_24_11: resolved BLK-02, approved WRN-01 on 1203439"
```
3. Для зовнішніх звітів (без email анотаторів і назв проєктів) додайте прапорець `--anonymize`.

### Сценарій Ж — Спільний аудит кількох проєктів в одному звіті
```bash
uv run python -m batch_qa \
  --project-id 90 \
  --project-id 101 \
  --profile video_sam3_dense
```

---

## 4. Як підключити новий проєкт за 30 секунд

1. Дізнайтеся `ID` проєкту через `uv run python -m batch_qa --list-projects` (або `--list-live-projects`).
2. Додайте блок у `configs/projects.yaml`:
```yaml
presets:
  ml97_osint_shahed:
    description: "ML-97 OSINT Shahed/Geran video batch"
    project_ids: [115]
    profile: video_osint_shahed
    allow_partial: true
    overrides:
      qa:
        allowed_labels: ["shahed", "geran_jet", "gerbera"]
        exclude_user_ids: [1]
```
3. Перевірте конфіг і запустіть аудит:
```bash
uv run python -m batch_qa --preset ml97_osint_shahed --show-config
uv run python -m batch_qa --preset ml97_osint_shahed
```

---

## 5. Довідник профілів (`configs/profiles/`)

| Профіль | Призначення | Ключові відмінності |
| :--- | :--- | :--- |
| `video_sam3_dense` | Відео з авто-трекінгом SAM 3 | `sam_dense_max_stride: 2`, ліміт `1500 KF`, `min_video_lead_time_sec: 15`, 100% gate |
| `video_manual_sparse` | Ручний трекінг відео без SAM 3 | Ліміт `600 KF`, `min_video_lead_time_sec: 20`, м'якший множник медіани `4.0` |
| `video_osint_shahed` | OSINT-кліпи <=60 с із дрібними БпЛА | `min_box_dim_pct: 0.08`, `max_kf_per_clip_hold: 1800`, `spot_check_sample_rate: 0.20` |
| `image_detect` | Статичні зображення (bbox / OBB) | `img_billing_unit: task`, вимкнений `min_video_lead_time_sec` |
| `wip_quick_check` | Проміжна перевірка в процесі роботи | `require_100pct_completion: false` (не блокує по `BLK-05`), `spot_check: 0.10` |

---

## 6. Артефакти звіту (`reports/<RUN_ID>/`)

Кожен запуск створює окрему папку `reports/P<ID>_YYYYMMDD_HHMMSS/`:

* **`qa_summary.md`** — зведений Markdown-звіт (статус гейту `PASS` / `BLOCKED`, завершеність проєкту, перелік правил `BLK`/`WRN`, таблиця виплат по анотаторах).
* **`issues_detail.csv`** — деталізація кожного порушення з `task_id`, `annotation_id`, текстом діагностики та прямим посиланням `ls_url` у Label Studio.
* **`spot_check_queue.csv`** — черга на ручний QC (`HIGH_FLAGGED` + випадкова вибірка по кожному анотатору) з колонками `qc_verdict` та `qc_notes`.
* **`payout_sheet.csv`** — таблиця нарахувань (`Approved`, `Held`, `Blocked`, `QC Bonus`, `Total Ready`).
* **`manifest.json`** — машинозчитувані метадані запуску (хеш конфігу, статус гейту, timestamp снапшоту).

---

## 7. Основні правила QA та типові дії

| Код | Рівень | Значення | Як виправити |
| :--- | :--- | :--- | :--- |
| `BLK-02` | BLOCKER | Дублікат активних анотацій на одній задачі (`Anns > 1`) | Відкрити `ls_url` із `issues_detail.csv`, видалити/скасувати зайву копію, оновити снапшот |
| `BLK-04` | BLOCKER | Критична геометрія бокса (`w <= 0`, `h <= 0` або вихід за межі кадру > 10%) | Виправити бокс у Label Studio й натиснути *Update* |
| `BLK-05` | BLOCKER | Завершено менше 100% задач проєкту | Дорозмітити батч або використати `--allow-partial` / `--profile wip_quick_check` |
| `WRN-01` | WARNING | Аномалія кількості кейфреймів SAM 3 (виплата на холді) | Перевірити трек у LS; якщо коректно — додати `task_id` у `--approve-anomalies` |
| `WRN-08` | WARNING | Легкий вихід бокса за межі 0..100% (`geom_warn_tolerance`) | Вибіркова перевірка під час spot-check |
| `WRN-09` | WARNING | Службовий / адмін-акаунт (`exclude_user_ids`) | Автоматично виключено з виплат |

---

## 8. Розробка та тести

```bash
cd ~/projects/batch_qa
uv run pytest -q
```
