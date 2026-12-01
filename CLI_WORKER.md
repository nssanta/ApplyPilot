# CLI_WORKER.md — работа с CLI-воркерами (`cmd` и резервный `opencode`)

Универсальная инструкция для ведущего агента (**Claude / Codex / Antigravity / Gemini**). Работает одинаково на ПК и на headless VPS.

> **STOP для самого воркера:** если ты сам запущен внутри `cmd` (Command Code) или `opencode`, **НЕ применяй этот файл** и **НЕ запускай `cmd` / `opencode` через bash рекурсивно**. Для делегирования используй только своих встроенных субагентов.

---

## 0. Кого и как запускаем — спроси перед стартом

Если владелец в начале задачи явно не указал воркера и режим, **спроси коротко в 2–3 строки перед началом**:

1. **Какого воркера берём:**
   - **`cmd` (Command Code)** — **основной по умолчанию** (`deepseek/deepseek-v4.1-flash`, `--effort max`, режим `bypass`/`--yolo`).
   - **`opencode` (резерв / по запросу)** — бесплатные модели `iceman` / `beam` (редко, бывают лимиты) или бесплатные модели **OpenRouter** (например `openrouter/baidu/ernie-5.5-flash-preview:free`).
   - **Без воркера** — всё делаешь сам.
2. **В каком режиме работаем:**
   - **Архитектор + Исполнитель** — ты анализируешь код и ставишь точное ТЗ → воркер пишет код и гоняет тесты → ты проверяешь `diff` и результат.
   - **Полный делегат под надзором** — воркер сам читает, правит и тестит → ты ставишь задачу, следишь за логами/выводом и принимаешь итог.
   - **Read-only разведчик** — воркер в режиме `--plan` (или `--agent plan` у `opencode`) быстро читает код/логи и делает выжимку → правки делаешь ты.

---

## 1. Основной воркер: `cmd` (Command Code)

### Штатные параметры по умолчанию

- **Права (всегда bypass):** `--yolo` (алиас `--dangerously-skip-permissions`; в headless `-p` также добавляй `--tools-all` и `--skip-onboarding`).
- **Модель по умолчанию:** `deepseek/deepseek-v4.1-flash` (DeepSeek V4.1 Flash latest).
- **Reasoning effort:** `--effort max` по умолчанию (минимум `--effort high`; можно менять по задаче или указанию владельца).
- **Read-only разведка:** добавляй `--plan` (вместо правок).
- **Изоляция при параллельных правках:** `-w [name]` (`--worktree [name]`) или явно разводи воркеров по разным файлам в промпте.

### Preflight (2 сек)

```bash
cmd --version
cmd status
cmd --list-models | grep -i deepseek
```

### Запуск в headless-режиме (`-p`)

**Обычный запуск (ждём результат в stdout):**

```bash
cmd -p 'Текст задания...' \
  --model deepseek/deepseek-v4.1-flash \
  --effort max \
  --yolo \
  --tools-all \
  --skip-onboarding \
  --output-format text
```

**Запуск в фоне с NDJSON-логами (без блокировки чата):**

```bash
cmd -p 'Текст задания...' \
  --model deepseek/deepseek-v4.1-flash \
  --effort max \
  --yolo \
  --tools-all \
  --skip-onboarding \
  --output-format json \
  --max-turns 100 > /tmp/cmd_worker.jsonl 2>&1 &
echo "PID=$!"
```

- Прогресс в stderr при необходимости: `--verbose`.
- Для read-only разведки: замени `--yolo --tools-all` на `--plan` (или добавь `--plan`).
- Последняя строка `--output-format json` содержит `{"type":"result","subtype":"success","sessionId":"...","finalText":"..."}`.

### Продолжение, проверка и отладка `cmd`

```bash
# Продолжить конкретную сессию в -p режиме:
cmd -p 'Следующий шаг...' \
  --resume "$SID" \
  --model deepseek/deepseek-v4.1-flash \
  --effort max \
  --yolo \
  --tools-all \
  --skip-onboarding

# Продолжить последнюю сессию:
cmd -p 'Следующий шаг...' -c --yolo --tools-all --skip-onboarding

# Ответвиться от сессии, не меняя оригинал:
cmd -p 'Альтернативный вариант...' --resume "$SID" --fork-session --yolo --tools-all
```

Если что-то не работает или обновилась версия:

```bash
cmd --help
cmd config list
```

Документация: https://commandcode.ai/docs

---

## 2. Резервный воркер: `opencode` (только по запросу / как резерв)

Используется, если владелец явно попросил запустить OpenCode, бесплатные модели или OpenRouter.

### Модели резерва

- **Бесплатные модели OpenCode** *(использовать редко, бывают жёсткие лимиты и сбои)*:
  - `opencode/iceman-free` (или `opencode-go/iceman-contributor-free`) — `iceman`
  - `opencode/beam-free` (или `opencode-go/beam-free`) — `beam`
- **Бесплатные модели через OpenRouter** *(по запросу владельца)*:
  - Например: `openrouter/baidu/ernie-5.5-flash-preview:free` (`ERNIE-5.5-Flash-Preview (free)`)
  - Полный список актуальных бесплатных моделей на машине:
    ```bash
    opencode models | grep -iE "iceman|beam|openrouter.*:free"
    ```

### Команды управления `opencode`

```bash
# Проверка окружения:
opencode --version
opencode auth list
opencode api GET /api/session/active

# Запуск в фоне:
opencode run \
  --model 'openrouter/baidu/ernie-5.5-flash-preview:free' \
  --agent build \
  --auto \
  --format json \
  --title 'TASK-ID короткое описание' \
  'Текст задания...' > /tmp/oc_worker.jsonl 2>&1 &
echo "PID=$!"
```

- Для read-only разведки: `--agent plan`.
- Список/инспекция сессий:
  ```bash
  opencode api GET /api/session/active
  opencode api GET "/api/session/$SID"
  opencode api GET "/api/session/$SID/message"
  opencode api GET "/api/session/$SID/diff"
  ```
- Продолжение (`idle`):
  ```bash
  opencode run --session "$SID" --model '<model>' --auto 'Следующий шаг...'
  ```
- Корректировка на лету (`running`):
  ```bash
  opencode api POST "/api/session/$SID/prompt" \
    --data '{"text":"Поправка...","delivery":"steer","resume":true}'
  ```
- Остановка и удаление:
  ```bash
  opencode api POST "/api/session/$SID/interrupt"
  opencode session delete "$SID"
  ```
