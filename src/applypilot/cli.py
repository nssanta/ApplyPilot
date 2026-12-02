from __future__ import annotations

import argparse
import getpass
import io
import json
import logging
import os
import random
import sqlite3
import sys
import time
import uuid
from contextlib import ExitStack, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import __version__, letters
from .config import (
    AppConfig,
    ConfigError,
    aitunnel_api_key,
    application_limits,
    effective_search,
    ensure_data_dirs,
    search_groups,
    search_origins,
    validate_search,
)
from .cover_letters import letter_mode, load_letter_profile, render_template
from .forms import SCREENING_ANSWERS_FILE, load_screening_answers
from .llm import generate
from .pacing import next_delay
from .parser import (
    ScanSegment,
    enrich_items,
    load_items,
    save_snapshot,
    scan_many,
    stamp_first_seen,
)
from .presets import ROLE_PRESETS
from .quality import run_benchmark
from .review import write_review
from .scoring import (
    choose_resume,
    evaluate_search_filter,
    filter_candidates,
    prioritize_for_enrichment,
)
from .screen import (
    DEFAULT_BASE_URL,
    DEFAULT_CONCURRENCY,
    DEFAULT_MODEL,
    ScreenError,
    screen_vacancies,
)
from .session import check_session, login, save_state, validate_state
from .storage import AUTO_APPROVAL_REASON, Store
from .templates import create_template, list_templates

PRESET_CHOICES = tuple(ROLE_PRESETS)
LOGGER = logging.getLogger(__name__)


def _campaign_apply_summary(result: dict[str, Any]) -> dict[str, int | str]:
    """Normalize the legacy HH runner and source dispatcher for campaign output."""
    dispatch = result.get("dispatch")
    dispatch = dispatch if isinstance(dispatch, dict) else {}
    raw = dispatch.get("summary")
    if not isinstance(raw, dict):
        raw = result.get("summary")
    raw = raw if isinstance(raw, dict) else {}
    counts = raw.get("counts")
    counts = counts if isinstance(counts, dict) else raw
    confirmed = int(counts.get("success", 0) or 0)
    unknown = int(counts.get("unknown", 0) or 0)
    sent_value = dispatch.get("send_attempts", dispatch.get("executed"))
    sent = int(sent_value) if sent_value is not None else confirmed + unknown
    failure_count = sum(
        int(counts.get(key, 0) or 0) for key in ("failed", "failed_before_submit")
    )
    status = result.get("status") or dispatch.get("status")
    if not status and result.get("exit_code") is not None:
        status = "completed" if int(result["exit_code"]) == 0 else f"exit {result['exit_code']}"
    return {
        "sent": sent,
        "confirmed": confirmed,
        "needs_manual": int(counts.get("needs_manual", 0) or 0),
        "unknown": unknown,
        "failures": failure_count,
        "status": str(status or "unknown"),
    }


class _ExplicitValueAction(argparse.Action):
    """Store a value and mark that the operator actually supplied the flag."""

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        setattr(namespace, f"_{self.dest}_explicit", True)


def _common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--data-dir", help="каталог рабочих данных")
    parser.add_argument("--profile", help="приватный TOML-профиль")
    parser.add_argument("--search", help="TOML-конфигурация поиска")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="applypilot", description="Локальный процесс поиска вакансий и откликов на HH.ru")
    parser.add_argument("--version", action="version", version=__version__)
    _common(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    doctor = sub.add_parser("doctor", help="проверить локальную установку и качество базы")
    doctor.add_argument("--online", action="store_true",
                        help="выполнить небольшой публичный сетевой тест")
    doctor.add_argument("--json", action="store_true", help="вывести отчёт JSON")
    doctor.add_argument("--db", help="путь к SQLite (чтение только)")
    doctor.add_argument("--save", help="сохранить JSON-отчёт в файл")

    recalculate = sub.add_parser(
        "recalculate",
        help="пересчитать решения всей БД новым кодом Этапов 1–3 (с инвариантом APPROVED)",
    )
    recalculate.add_argument("--dry-run", action="store_true",
                             help="только посчитать дифф, ничего не записывать в БД")
    recalculate.add_argument("--json", action="store_true", help="вывести дифф JSON")
    recalculate.add_argument("--track", action="append",
                             help="трек; по умолчанию активные из operating-policy")
    recalculate.add_argument("--source", action="append",
                             help="ограничить источники (по умолчанию все)")

    sub.add_parser("login", help="открыть изолированный браузер для ручного входа")
    session = sub.add_parser("session", help="проверить сохранённую сессию")
    session.add_argument("action", choices=["check"])

    scan_cmd = sub.add_parser("scan", help="получить снимок вакансий")
    scan_cmd.add_argument("--track", help="трек для мультиплатформенного scan ID")
    scan_cmd.add_argument("--scan-id", help="продолжить сохранённый scan ID")
    scan_cmd.add_argument("--sources", help="все или список источников через запятую")
    scan_cmd.add_argument("--source", action="append", help="источник; можно повторить")
    scan_cmd.add_argument("--until-complete", action="store_true",
                          help="проходить оставшиеся страницы до завершения бюджета")
    scan_cmd.add_argument("--resume", action="store_true",
                          help="продолжить сохранённые курсоры страниц")
    scan_cmd.add_argument("--rescore-only", action="store_true",
                          help="пересчитать решения существующего scan ID без сети")
    # A plain scan always runs exactly one bounded pass; this upper bound only
    # takes effect with --until-complete/--resume, so a drain scans the whole
    # page window instead of silently stopping after the first pass.
    scan_cmd.add_argument("--max-passes", type=int, default=30)
    scan_cmd.add_argument("--limit", type=int, default=100)
    scan_cmd.add_argument("--json", action="store_true")
    scan_cmd.add_argument("--query", action="append",
                          help="поисковая фраза; можно повторить, заменяет запросы пресета")
    scan_cmd.add_argument("--add-query", action="append",
                          help="добавить запрос, не заменяя запросы пресета")
    scan_cmd.add_argument("--area", type=int, action="append")
    scan_cmd.add_argument("--page", type=int)
    scan_cmd.add_argument("--pages", type=int)
    scan_cmd.add_argument("--request-budget", type=int,
                          help="максимум поисковых HTTP-запросов; имеет приоритет над TOML")
    scan_cmd.add_argument(
        "--sort-mode",
        choices=("relevance", "newest", "balanced"),
        help="стратегия сортировки; по умолчанию из TOML (исторически relevance)",
    )
    scan_cmd.add_argument("--days", type=int)
    scan_cmd.add_argument("--remote", action=argparse.BooleanOptionalAction, default=None)
    scan_cmd.add_argument("--preset", choices=PRESET_CHOICES)
    scan_cmd.add_argument("--details-limit", type=int)
    scan_cmd.add_argument("--salary-from", type=int)
    scan_cmd.add_argument("--salary-currency")
    scan_cmd.add_argument("--salary-missing", choices=("include", "exclude", "only"))
    scan_cmd.add_argument("--experience", action="append")
    scan_cmd.add_argument("--work-format", action="append")

    run_cmd = sub.add_parser("run", help="запустить ручную операцию")
    run_sub = run_cmd.add_subparsers(dest="run_action", required=True)
    campaign = run_sub.add_parser("campaign", help="найти и подготовить вакансии; live apply включается явно")
    campaign.add_argument("--queue-only", action="store_true", help="обработать сохранённую очередь без повторного discovery")
    campaign.add_argument("--execution-id", default="", help=argparse.SUPPRESS)
    campaign.add_argument("--track", required=True, help="ключ трека из private/config/tracks.toml")
    campaign.add_argument("--source", action="append", help="источник; повторить для нескольких; без флага — прежний HH-only режим")
    campaign.add_argument("--query", action="append", help="поисковая фраза; можно указать несколько раз")
    campaign.add_argument("--area", type=int, action="append", help="регион HH; можно указать несколько раз")
    campaign.add_argument("--days", type=int, default=30)
    campaign.add_argument("--pages", type=int)
    campaign.add_argument("--request-budget", type=int)
    campaign.add_argument("--details-limit", type=int)
    campaign.add_argument("--limit", type=int, default=100, help="верхняя граница очереди")
    campaign.add_argument("--remote", action=argparse.BooleanOptionalAction, default=None)
    campaign.add_argument("--salary-from", type=int)
    campaign.add_argument("--salary-currency")
    campaign.add_argument("--sort-mode", choices=("newest", "relevance", "balanced"))
    campaign.add_argument("--preset", choices=PRESET_CHOICES)
    campaign.add_argument("--until-complete", action="store_true",
                          help="продолжать bounded passes до завершения или внешней остановки")
    campaign.add_argument("--until-exhausted", action="store_true",
                          help="повторять scan→decide→apply, пока цикл не перестанет отправлять")
    campaign.add_argument("--cycles", type=int, default=1,
                          help="число последовательных scan→decide→apply циклов")
    campaign.add_argument("--max-cycles", type=int, default=100,
                          help="страховочный предел для --until-exhausted")
    campaign.add_argument("--resume", action="store_true",
                          help="продолжить сохранённые страницы и sitemap cursors")
    campaign.add_argument("--max-passes", type=int, default=30)
    campaign.add_argument("--pass-seconds", type=float, default=0,
                          help="мягкий лимит времени одного прохода; 0 — без лимита")
    campaign.add_argument("--source-retries", type=int, default=2)
    campaign.add_argument("--retry-delay", type=float, default=5)
    campaign.add_argument("--apply", action="store_true", help="после сканирования выполнить live отправки")
    campaign.add_argument("--allow-live", action="store_true", help="обязательное явное подтверждение live режима")
    campaign_visibility = campaign.add_mutually_exclusive_group()
    campaign_visibility.add_argument("--visible", action="store_true",
                                     help="показывать окна авторизованных площадок")
    campaign_visibility.add_argument("--headless", action="store_true",
                                     help="запускать браузерные отклики без видимого окна")
    campaign.add_argument("--habr-min-interval", type=float, default=2.0)
    campaign.add_argument("--getmatch-min-interval", type=float, default=2.0)
    campaign.add_argument("--geekjob-min-interval", type=float, default=2.0)

    go = sub.add_parser(
        "go", help="одна команда: scan → decide → apply → verify по всем источникам",
    )
    go.add_argument("--track", default="", help="ключ трека или all; по умолчанию active_tracks")
    go.add_argument("--sources", default="all",
                    help="all или список источников через запятую")
    go.add_argument("--source", action="append", help="источник; можно повторить")
    go.add_argument("--days", type=int, default=30, action=_ExplicitValueAction,
                    help="окно поиска в днях; при продолжении меняет только окно поиска, не счётчик откликов")
    go.set_defaults(_days_explicit=False)
    go.add_argument("--limit", type=int, default=100)
    go.add_argument("--target", type=int, default=0,
                    help="желаемое число подтверждённых откликов; shortfall печатается")
    go.add_argument("--target-scope", choices=("total", "per-source"),
                    help="область цели: всего по кампании или на каждой площадке")
    go.add_argument("--campaign-id", default="", help="продолжить сохранённую кампанию")
    go.add_argument("--request-budget", type=int)
    go.add_argument("--query", action="append", help="поисковая фраза; можно повторить")
    go.add_argument("--area", type=int, action="append", help="регион HH")
    go.add_argument("--salary-from", type=int)
    go.add_argument("--remote", action=argparse.BooleanOptionalAction, default=None)
    go.add_argument("--preset", choices=PRESET_CHOICES)
    go.add_argument("--pages", type=int)
    go.add_argument("--details-limit", type=int)
    go.add_argument("--max-passes", type=int, default=1,
                    help="порций поиска перед отправкой; продолжение — в следующих циклах")
    go.add_argument("--pass-request-budget", type=int, default=40,
                    help="максимум HTTP-запросов на один короткий проход источника")
    go.add_argument("--pass-details-limit", type=int, default=20,
                    help="максимум описаний на один короткий проход источника")
    go.add_argument("--pass-seconds", type=float, default=240,
                    help="мягкий лимит времени одного прохода; проверяется между операциями")
    go.add_argument("--source-retries", type=int, default=2,
                    help="повторы только временных ошибок одного источника")
    go.add_argument("--retry-delay", type=float, default=5,
                    help="пауза между повторами временной ошибки источника")
    go.add_argument("--max-cycles", type=int, default=100)
    go.add_argument("--scan-only", action="store_true",
                    help="только scan/decide, без live-отправок")
    go.add_argument("--queue-only", action="store_true",
                    help="не сканировать заново; отправлять только уже проверенную READY-очередь")
    go.add_argument("--once", action="store_true",
                    help="один цикл вместо until-exhausted")
    go_visibility = go.add_mutually_exclusive_group()
    go_visibility.add_argument("--visible", action="store_true",
                               help="показывать окна браузера")
    go_visibility.add_argument("--headless", action="store_true",
                               help="без видимого окна (по умолчанию)")

    bundle = run_sub.add_parser("bundle", help="собрать до 100 кандидатов из нескольких треков")
    bundle.add_argument("--track", action="append", choices=("ai", "backend", "ml"),
                        help="направление, повторить при необходимости; default: все три")
    bundle.add_argument("--days", type=int, default=3)
    bundle.add_argument("--pages", type=int, default=1)
    bundle.add_argument("--request-budget", type=int, default=90,
                        help="число поисковых HTTP-запросов на каждый трек")
    bundle.add_argument("--details-limit", type=int, default=90,
                        help="число полных описаний на каждый трек")
    bundle.add_argument("--limit", type=int, default=100)
    bundle.add_argument("--remote", action=argparse.BooleanOptionalAction, default=True)
    bundle.add_argument("--salary-from", type=int, default=140000)
    bundle.add_argument("--sort-mode", choices=("newest", "relevance", "balanced"),
                        default="newest")
    bundle.add_argument("--wide-ai", action=argparse.BooleanOptionalAction, default=True,
                        help="использовать private/config/search-ai-broad.toml, если он есть")

    queue = sub.add_parser("queue", help="постоянная очередь вакансий")
    queue_sub = queue.add_subparsers(dest="queue_action", required=True)
    queue_list = queue_sub.add_parser("list", help="показать вакансии из SQLite")
    queue_list.add_argument("--track")
    queue_list.add_argument("--source", help="фильтр по источнику; без флага — все источники")
    queue_list.add_argument("--view", choices=(
        "all", "new", "top", "review", "deferred", "approved", "ready", "needs_letter", "needs_form",
        "external_ats", "unknown", "applied", "skip",
    ), default="all")
    queue_list.add_argument("--limit", type=int, default=100)
    queue_list.add_argument("--json", action="store_true")
    queue_shortlist = queue_sub.add_parser(
        "shortlist", help="компактный read-only пакет полных вакансий для проверки агентом",
    )
    queue_shortlist.add_argument("--track", action="append", choices=("ai", "backend", "ai_core"),
                                 help="можно повторить; по умолчанию ai и backend")
    queue_shortlist.add_argument("--source", action="append", help="источник; можно повторить")
    queue_shortlist.add_argument("--limit", type=int, default=100)
    queue_shortlist.add_argument("--min-score", type=int, default=45)
    queue_shortlist.add_argument("--description-chars", type=int, default=0,
                                 help="0 — только выдержка требований; >0 — полный текст до N символов")
    queue_shortlist.add_argument("--id", action="append", help="только эти ID; можно повторить")
    queue_shortlist.add_argument("--json", action="store_true")
    queue_set = queue_sub.add_parser("set", help="сохранить решение владельца по вакансии")
    queue_set.add_argument("--track", required=True)
    queue_set.add_argument("--source", default="hh.ru", help="источник вакансии")
    queue_set.add_argument("--id", required=True)
    queue_set.add_argument("--state", required=True,
                           choices=("FIT", "MAYBE", "SKIP", "APPROVED", "DEFERRED", "UNREVIEWED"))
    queue_set.add_argument("--reason", default="")
    queue_set.add_argument("--notes")
    queue_batch = queue_sub.add_parser("batch-set", help="атомарно пометить пакет вакансий")
    queue_batch.add_argument("--track", required=True)
    queue_batch.add_argument("--source", default="hh.ru", help="источник вакансий")
    queue_batch.add_argument("--id", action="append", required=True,
                             help="ID вакансии; повторить до 100 раз")
    queue_batch.add_argument("--state", required=True,
                             choices=("FIT", "MAYBE", "SKIP", "APPROVED", "DEFERRED", "UNREVIEWED"))
    queue_batch.add_argument("--reason", default="")
    queue_stats = queue_sub.add_parser("stats", help="показать funnel решений по треку")
    queue_stats.add_argument("--track", required=True)
    queue_stats.add_argument("--source", help="источник; без флага — все источники трека")
    queue_stats.add_argument("--json", action="store_true")
    queue_actions = queue_sub.add_parser(
        "actions", help="показать следующее действие и зависшие без прогресса вакансии",
    )
    queue_actions.add_argument("--track", required=True)
    queue_actions.add_argument("--source", help="источник; без флага — все источники трека")
    queue_actions.add_argument("--min-streak", type=int, default=2)
    queue_actions.add_argument("--limit", type=int, default=100)
    queue_actions.add_argument("--json", action="store_true")
    queue_links = queue_sub.add_parser(
        "links", help="одна вакансия → все источники/зеркала, отклик и ответ",
    )
    queue_links.add_argument("--track", required=True)
    queue_links.add_argument("--source", help="фильтр по источнику")
    queue_links.add_argument("--limit", type=int, default=100)
    queue_links.add_argument("--json", action="store_true")
    queue_sweep = queue_sub.add_parser(
        "sweep", help="пересчитать решение по всем незавершённым вакансиям трека",
    )
    queue_sweep.add_argument("--rescore", action="store_true", help="пересчитать сохранённые карточки по текущим фильтрам")
    queue_sweep.add_argument("--track", required=True)
    queue_sweep.add_argument("--source", help="источник; без флага — все источники трека")
    queue_sweep.add_argument("--dry-run", action="store_true",
                             help="только показать решения, не менять review/application state")
    queue_sweep.add_argument("--json", action="store_true")
    queue_today = queue_sub.add_parser("today", help="итог дня: уникальные исходы откликов по площадкам")
    queue_today.add_argument("--day", help="YYYY-MM-DD (UTC); по умолчанию сегодня")
    queue_today.add_argument("--json", action="store_true")
    queue_skip = queue_sub.add_parser("skip", help="отсеять вакансии сразу во всех треках")
    queue_skip.add_argument("--id", action="append", required=True)
    queue_skip.add_argument("--reason", required=True)
    queue_interviews = queue_sub.add_parser(
        "interviews", help="отклики HH в статусе «Собеседование»: читать их чаты",
    )
    queue_interviews.add_argument("--json", action="store_true")
    queue_board = queue_sub.add_parser(
        "board", help="сводка: новое, старое, скоры, готово и что требует внимания",
    )
    queue_board.add_argument("--track", action="append", default=[])
    queue_board.add_argument("--days", type=int, default=1, help="что считать новым")
    queue_board.add_argument("--json", action="store_true")
    queue_unknowns = queue_sub.add_parser(
        "unknowns", help="сверить UNKNOWN с последним sync истории HH",
    )
    queue_unknowns.add_argument("--release", action="store_true",
                                help="вернуть в очередь те, которых нет в свежей истории HH")
    queue_unknowns.add_argument("--json", action="store_true")
    queue_forms = queue_sub.add_parser(
        "forms", help="анкеты HH, на которых остановился кликер; возврат в очередь после ответов",
    )
    queue_forms.add_argument("--track", default="ai")
    queue_forms.add_argument("--limit", type=int, default=100)
    queue_forms.add_argument("--reopen", action="append", default=[],
                             help="ID с готовыми ответами в private/data/screening-answers.json")
    queue_forms.add_argument("--json", action="store_true")
    queue_history = queue_sub.add_parser("history", help="история запусков поиска")
    queue_history.add_argument("--track")
    queue_history.add_argument("--limit", type=int, default=20)
    queue_history.add_argument("--json", action="store_true")
    queue_apply = queue_sub.add_parser("apply", help="dry-run или явный запуск по APPROVED из очереди")
    queue_apply.add_argument("--track", required=True)
    queue_apply.add_argument("--source", default="hh.ru", help="источник очереди")
    queue_apply.add_argument("--limit", type=int, default=100)
    queue_apply.add_argument("--id", action="append", default=[],
                             help="точные ID ранее APPROVED вакансий HH для выборочного запуска")
    apply_mode = queue_apply.add_mutually_exclusive_group(required=True)
    apply_mode.add_argument("--dry-run", action="store_true")
    apply_mode.add_argument("--run", action="store_true")
    queue_apply.add_argument("--target-success", type=int)
    queue_mode = queue_apply.add_mutually_exclusive_group()
    queue_mode.add_argument("--visible", dest="visible", action="store_true",
                            help="открыть реальное окно Chrome (ручная CAPTCHA)")
    queue_mode.add_argument("--headless", dest="headless", action="store_true",
                            help="без окна; CAPTCHA нельзя пройти вручную")

    sources = sub.add_parser("sources", help="мультиплатформенные источники и их сессии")
    sources_sub = sources.add_subparsers(dest="sources_action", required=True)
    sources_list = sources_sub.add_parser("list", help="показать источники и их возможности")
    sources_list.add_argument("--json", action="store_true")
    sources_status = sources_sub.add_parser("status", help="показать очередь и состояние источников")
    sources_status.add_argument("--track", required=True)
    sources_status.add_argument("--json", action="store_true")
    sources_inbox = sources_sub.add_parser(
        "inbox-status", help="показать доступный способ и охват проверки входящих",
    )
    sources_inbox.add_argument("--track", required=True)
    sources_inbox.add_argument("--source", action="append",
                               help="повторить для выбора нескольких источников")
    sources_inbox.add_argument("--json", action="store_true")
    for action_name, action_help in (
        ("login", "открыть видимое окно ручной авторизации источника"),
        ("check", "проверить сохранённую сессию источника"),
    ):
        action = sources_sub.add_parser(action_name, help=action_help)
        action.add_argument("--source", required=True)
        action.add_argument("--account", default=None, help="по умолчанию из sources.toml")
        action.add_argument("--wait-seconds", type=int, default=300,
                            help="сколько ждать подтверждения входа; 0 — не ждать")
        action.add_argument("--no-interactive", action="store_true",
                            help="не читать stdin; только окно браузера и проверка маркера")
        action.add_argument("--json", action="store_true")
    sources_form_audit = sources_sub.add_parser(
        "form-audit", help="проверить реальные формы вакансий без нажатий и отправок",
    )
    sources_form_audit.add_argument("--track", required=True)
    sources_form_audit.add_argument("--source", required=True)
    sources_form_audit.add_argument(
        "--view", choices=("top", "review", "approved", "all"), default="review",
    )
    sources_form_audit.add_argument("--limit", type=int, default=100)
    sources_form_audit.add_argument("--delay-seconds", type=float, default=0.75)
    sources_form_audit.add_argument("--json", action="store_true")
    sources_geekjob_pilot = sources_sub.add_parser(
        "geekjob-pilot", help="один GeekJob native-form отклик; dry-run по умолчанию",
    )
    sources_geekjob_pilot.add_argument("--track", required=True)
    sources_geekjob_pilot.add_argument("--id", required=True)
    sources_geekjob_pilot.add_argument("--letter-file", default=None)
    sources_geekjob_pilot.add_argument("--allow-live", action="store_true")
    sources_geekjob_pilot.add_argument("--confirm-id", default="")
    sources_geekjob_pilot.add_argument("--visible", action="store_true")
    sources_geekjob_pilot.add_argument("--json", action="store_true")
    sources_scan = sources_sub.add_parser("scan", help="сканировать все или выбранные источники")
    sources_scan.add_argument("--track", required=True)
    sources_scan.add_argument("--source", action="append", help="повторить для выбора нескольких")
    sources_scan.add_argument("--pages", type=int)
    sources_scan.add_argument("--request-budget", type=int)
    sources_scan.add_argument("--details-limit", type=int)
    sources_scan.add_argument("--days", type=int, default=30)
    sources_scan.add_argument("--until-complete", action="store_true")
    sources_scan.add_argument("--resume", action="store_true")
    sources_scan.add_argument("--max-passes", type=int, default=30)
    sources_scan.add_argument("--limit", type=int, default=100)
    sources_scan.add_argument("--fixture-dir", help="офлайн-каталог публичных HTML-образцов")
    sources_scan.add_argument(
        "--telegram-hints", action="store_true",
        help="Getmatch: обогатить вакансии из уже сохранённых сообщений @g_jobbot",
    )
    sources_scan.add_argument("--json", action="store_true")
    sources_approve = sources_sub.add_parser("approve", help="source-scoped решение по вакансиям")
    sources_approve.add_argument("--track", required=True)
    sources_approve.add_argument("--source", required=True)
    sources_approve.add_argument("--id", action="append", required=True)
    sources_approve.add_argument("--state", default="APPROVED",
                                 choices=("FIT", "MAYBE", "SKIP", "APPROVED", "DEFERRED", "UNREVIEWED"))
    sources_approve.add_argument("--reason", default="")
    sources_plan = sources_sub.add_parser("plan", help="dry-run план очереди без отправки")
    sources_plan.add_argument("--track", required=True)
    sources_plan.add_argument("--source", required=True)
    sources_plan.add_argument("--limit", type=int, default=100)
    sources_plan.add_argument("--json", action="store_true")

    sources_dispatch_plan = sources_sub.add_parser(
        "dispatch-plan", help="общий dry-run план по всем или выбранным источникам",
    )
    sources_dispatch_plan.add_argument("--track", required=True)
    sources_dispatch_plan.add_argument("--source", action="append")
    sources_dispatch_plan.add_argument("--limit", type=int, default=100)
    sources_dispatch_plan.add_argument("--json", action="store_true")

    sources_dispatch_apply = sources_sub.add_parser(
        "dispatch-apply", help="общий диспетчер откликов; по умолчанию только dry-run",
    )
    sources_dispatch_apply.add_argument("--track", required=True)
    sources_dispatch_apply.add_argument("--source", action="append")
    sources_dispatch_apply.add_argument("--limit", type=int, default=100)
    sources_dispatch_apply.add_argument("--scan", help="ограничить точным scan ID")
    sources_dispatch_apply.add_argument("--id", action="append", default=[],
                                        help="точные ID или список через запятую")
    sources_dispatch_apply.add_argument("--execution-id", default="", help=argparse.SUPPRESS)
    sources_dispatch_apply.add_argument("--allow-live", action="store_true",
                                        help="разрешить live-драйверы; без драйвера источник пропускается")
    sources_dispatch_apply.add_argument(
        "--enable-habr", action="store_true",
        help="включить проверенный нативный Habr-драйвер (требует --allow-live и APPROVED)",
    )
    sources_dispatch_apply.add_argument(
        "--visible", action="store_true",
        help="Habr: использовать видимое окно Chrome для ручной проверки и CAPTCHA",
    )
    sources_dispatch_apply.add_argument(
        "--habr-min-interval", type=float, default=2.0,
        help="Habr: минимальные секунды между отправками в одной сессии (0..30)",
    )
    sources_dispatch_apply.add_argument(
        "--enable-getmatch", action="store_true",
        help="включить проверенный callback-драйвер @g_jobbot; требует --allow-live и APPLYPILOT_TELEGRAM_LIVE=1",
    )
    sources_dispatch_apply.add_argument(
        "--getmatch-min-interval", type=float, default=2.0,
        help="Getmatch: минимальные секунды между Telegram callback в одной сессии (0..30)",
    )
    sources_dispatch_apply.add_argument(
        "--enable-geekjob", action="store_true",
        help="включить native-form GeekJob driver; готовность анкеты и письма проверяется preflight",
    )
    sources_dispatch_apply.add_argument(
        "--geekjob-min-interval", type=float, default=2.0,
        help="GeekJob: минимальные секунды между отправками в одной сессии (0..30)",
    )
    sources_dispatch_apply.add_argument(
        "--enable-yandex", action="store_true",
        help="включить native-survey Yandex driver; требует --allow-live и APPROVED",
    )
    sources_dispatch_apply.add_argument(
        "--yandex-min-interval", type=float, default=2.0,
        help="Yandex: минимальные секунды между отправками в одной сессии (0..30)",
    )
    sources_dispatch_apply.add_argument("--json", action="store_true")

    sources_approve_batch = sources_sub.add_parser(
        "approve-batch", help="атомарное пакетное решение по вакансиям источника",
    )
    sources_approve_batch.add_argument("--track", required=True)
    sources_approve_batch.add_argument("--source", required=True)
    sources_approve_batch.add_argument("--id", action="append",
                                       help="ID или список ID через запятую; повторите флаг")
    sources_approve_batch.add_argument("--from-view", choices=("top", "review", "all"))
    sources_approve_batch.add_argument("--limit", type=int, default=100)
    sources_approve_batch.add_argument(
        "--state", default="APPROVED",
        choices=("FIT", "MAYBE", "SKIP", "APPROVED", "DEFERRED", "UNREVIEWED"),
    )
    sources_approve_batch.add_argument("--reason", default="")
    sources_approve_batch.add_argument("--json", action="store_true")

    sources_accounts = sources_sub.add_parser("accounts", help="показать source account mapping")
    sources_accounts.add_argument("--track", required=True)
    sources_accounts.add_argument("--json", action="store_true")
    sources_readiness = sources_sub.add_parser(
        "readiness", help="локальная карта готовности без сети и изменения SQLite",
    )
    sources_readiness.add_argument("--track", required=True)
    sources_readiness.add_argument("--json", action="store_true")
    sources_recover = sources_sub.add_parser("recover", help="карантинить прерванные submitting-попытки")
    sources_recover.add_argument("--account")
    sources_recover.add_argument("--max-age-seconds", type=int, default=900)
    sources_recover.add_argument("--json", action="store_true")
    sources_reconcile = sources_sub.add_parser("reconcile", help="подтвердить unknown только с evidence")
    sources_reconcile.add_argument("--track", required=True)
    sources_reconcile.add_argument("--source", required=True)
    sources_reconcile.add_argument("--id", required=True)
    sources_reconcile.add_argument("--channel", required=True)
    sources_reconcile.add_argument("--evidence", required=True)
    sources_reconcile.add_argument("--note", default="")
    sources_attempts = sources_sub.add_parser("attempts", help="история source-aware попыток")
    sources_attempts.add_argument("--source")
    sources_attempts.add_argument("--limit", type=int, default=200)
    sources_attempts.add_argument("--json", action="store_true")

    accounts = sub.add_parser("accounts", help="локальные аккаунты Telegram MTProto и HH OAuth")
    accounts_sub = accounts.add_subparsers(dest="accounts_action", required=True)

    accounts_list = accounts_sub.add_parser("list", help="показать локальные аккаунты и статусы")
    accounts_list.add_argument("--json", action="store_true")

    accounts_check = accounts_sub.add_parser("check", help="проверить статус; --online включает сеть")
    accounts_check.add_argument("--account", default=None)
    accounts_check.add_argument("--online", action="store_true")
    accounts_check.add_argument("--json", action="store_true")

    tg_setup = accounts_sub.add_parser("telegram-setup", help="сохранить API_ID/API_HASH локально")
    tg_setup.add_argument("--api-id", type=int)
    tg_setup.add_argument("--account", default=None)
    tg_setup.add_argument("--json", action="store_true")

    tg_login = accounts_sub.add_parser("telegram-login", help="локальный вход в Telegram")
    tg_login.add_argument("--account", default=None)
    tg_login.add_argument("--phone", default=None)
    tg_login.add_argument("--json", action="store_true")

    tg_status = accounts_sub.add_parser("telegram-status", help="статус Telegram-сессии")
    tg_status.add_argument("--account", default=None)
    tg_status.add_argument("--online", action="store_true")
    tg_status.add_argument("--json", action="store_true")

    tg_history = accounts_sub.add_parser("telegram-history", help="прочитать историю @g_jobbot")
    tg_history.add_argument("--account", default=None)
    tg_history.add_argument("--limit", type=int, default=50)
    tg_history.add_argument("--json", action="store_true")

    tg_sync = accounts_sub.add_parser("telegram-sync", help="сохранить историю и построить dry-run план")
    tg_sync.add_argument("--account", default=None)
    tg_sync.add_argument("--track", default=None)
    tg_sync.add_argument("--limit", type=int, default=50)
    tg_sync.add_argument("--json", action="store_true")

    tg_plan = accounts_sub.add_parser("telegram-plan", help="dry-run план из сохранённых сообщений")
    tg_plan.add_argument("--account", default=None)
    tg_plan.add_argument("--track", default=None)
    tg_plan.add_argument("--limit", type=int, default=50)
    tg_plan.add_argument("--json", action="store_true")

    tg_import = accounts_sub.add_parser(
        "telegram-import", help="связать сохранённые сообщения @g_jobbot с очередью Getmatch",
    )
    tg_import.add_argument("--account", default=None)
    tg_import.add_argument("--track", default=None)
    tg_import.add_argument("--source", default="getmatch.ru")
    tg_import.add_argument("--limit", type=int, default=200)
    tg_import.add_argument("--create-missing", action="store_true",
                           help="создать review-only placeholder для ещё не скачанной вакансии")
    tg_import.add_argument("--json", action="store_true")

    tg_reconcile = accounts_sub.add_parser(
        "telegram-reconcile",
        help="сверить подтверждённые отклики из входящих сообщений @g_jobbot",
    )
    tg_reconcile.add_argument("--account", default=None)
    tg_reconcile.add_argument("--track", default=None)
    tg_reconcile.add_argument("--limit", type=int, default=1000)
    tg_reconcile.add_argument("--json", action="store_true")

    tg_pilot = accounts_sub.add_parser(
        "telegram-pilot",
        help="одна конкретная Getmatch-вакансия: dry-run по умолчанию",
    )
    tg_pilot.add_argument("--id", required=True)
    tg_pilot.add_argument("--account", default=None)
    tg_pilot.add_argument("--track", default=None)
    tg_pilot.add_argument("--allow-live", action="store_true")
    tg_pilot.add_argument(
        "--probe-live", action="store_true",
        help="заново проверить кнопку на Telegram без нажатия и отправки",
    )
    tg_pilot.add_argument(
        "--confirm-id", default=None,
        help="дополнительное точное подтверждение ID перед callback",
    )
    tg_pilot.add_argument("--json", action="store_true")

    hh_setup = accounts_sub.add_parser("hh-oauth-setup", help="сохранить client_id/secret HH OAuth")
    hh_setup.add_argument("--client-id")
    hh_setup.add_argument("--redirect-uri", default=None)
    hh_setup.add_argument("--json", action="store_true")

    hh_auth = accounts_sub.add_parser("hh-oauth-authorize", help="локальная ссылка авторизации HH")
    hh_auth.add_argument("--account", default=None)
    hh_auth.add_argument("--json", action="store_true")

    hh_exchange = accounts_sub.add_parser(
        "hh-oauth-exchange",
        help="обменять redirect URL или code на токен (state проверяется обязательно)",
    )
    hh_exchange.add_argument("--account", default=None)
    hh_exchange.add_argument(
        "--state", default=None,
        help="state из redirect URL; не нужен, если вставлен полный redirect URL",
    )
    hh_exchange.add_argument("--json", action="store_true")

    hh_status = accounts_sub.add_parser("hh-oauth-status", help="статус токена HH")
    hh_status.add_argument("--account", default=None)
    hh_status.add_argument("--online", action="store_true")
    hh_status.add_argument("--json", action="store_true")

    hh_neg = accounts_sub.add_parser("hh-oauth-negotiations", help="прочитать отклики HH")
    hh_neg.add_argument("--account", default=None)
    hh_neg.add_argument("--limit", type=int, default=20)
    hh_neg.add_argument("--json", action="store_true")

    hh_msgs = accounts_sub.add_parser(
        "hh-oauth-messages", help="read-only: сообщения конкретного отклика HH",
    )
    hh_msgs.add_argument("--account", default=None)
    hh_msgs.add_argument("--negotiation-id", required=True)
    hh_msgs.add_argument("--limit", type=int, default=50)
    hh_msgs.add_argument("--json", action="store_true")

    hh_apply = accounts_sub.add_parser("hh-oauth-apply-plan", help="spec отклика HH без отправки")
    hh_apply.add_argument("--account", default=None)
    hh_apply.add_argument("--vacancy-id", required=True)
    hh_apply.add_argument("--resume-id", required=True)
    hh_apply.add_argument("--message", default="")
    hh_apply.add_argument("--json", action="store_true")

    workflow = sub.add_parser("workflow", help="сохранённые письма и ручные формы")
    workflow_sub = workflow.add_subparsers(dest="workflow_action", required=True)
    workflow_list = workflow_sub.add_parser("list", help="показать постоянные задачи")
    workflow_list.add_argument("--track")
    workflow_list.add_argument("--type", choices=("letter", "form"))
    workflow_list.add_argument("--json", action="store_true")
    workflow_show = workflow_sub.add_parser("show", help="открыть сохранённую задачу")
    workflow_show.add_argument("--track")
    workflow_show.add_argument("--id", required=True)
    letter_preview = workflow_sub.add_parser("letter-preview", help="создать постоянный черновик письма")
    letter_preview.add_argument("--track", required=True)
    letter_preview.add_argument("--id", required=True)
    workflow_edit = workflow_sub.add_parser("edit", help="заменить текст черновика")
    workflow_edit.add_argument("--track", required=True)
    workflow_edit.add_argument("--id", required=True, dest="task_id")
    workflow_edit.add_argument("--text", required=True)
    workflow_approve = workflow_sub.add_parser("approve", help="одобрить точный сохранённый текст")
    workflow_approve.add_argument("--track", required=True)
    workflow_approve.add_argument("--id", required=True, dest="task_id")
    workflow_sent = workflow_sub.add_parser("sent-confirmed", help="отметить ручную отправку письма")
    workflow_sent.add_argument("--track", required=True)
    workflow_sent.add_argument("--id", required=True, dest="task_id")

    inbox = sub.add_parser("inbox", help="только вручную запущенное чтение HH-переписок")
    inbox_sub = inbox.add_subparsers(dest="inbox_action", required=True)
    inbox_sync = inbox_sub.add_parser("sync", help="прочитать ограниченную порцию чатов HH")
    inbox_sync.add_argument("--max-chats", type=int, default=20)
    inbox_sync.add_argument("--messages-per-chat", type=int, default=20)
    inbox_list = inbox_sub.add_parser("list", help="показать сохранённые сообщения")
    inbox_list.add_argument("--thread")
    inbox_list.add_argument("--limit", type=int, default=100)
    inbox_list.add_argument("--json", action="store_true")

    for name, help_text in (("plan", "офлайн-отбор кандидатов"), ("apply", "подготовить или отправить отклики")):
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("--input", type=Path)
        cmd.add_argument("--limit", type=int, help="максимум выбранных вакансий")
        cmd.add_argument("--min-score", type=int)
        cmd.add_argument("--rescore", action="store_true",
                         help="пересчитать старые snapshots вместо сохранения исторического score")
        cmd.add_argument("--skip-security", action="store_true")
        if name == "apply":
            cmd.add_argument("--track", help="трек очереди для пакетного apply без --input")
            cmd.add_argument("--scan", help="точный scan ID утверждённого пакета")
            cmd.add_argument("--source", action="append",
                             help="источник; можно повторить; по умолчанию все нативные")
            cmd.add_argument("--id", action="append", default=[],
                             help="ID или список ID через запятую")
            cmd.add_argument("--json", action="store_true")
            cmd.add_argument("--dry-run", action="store_true")
            cmd.add_argument("--run", action="store_true")
            cmd.add_argument(
                "--target-success", type=int,
                help="остановиться после указанного числа подтверждённых откликов; --limit задаёт потолок кандидатов",
            )
            mode = cmd.add_mutually_exclusive_group()
            mode.add_argument("--visible", dest="visible", action="store_true",
                              help="открыть реальное окно Chrome (ручная CAPTCHA)")
            mode.add_argument("--headless", dest="headless", action="store_true",
                              help="без окна; CAPTCHA нельзя пройти вручную")
        else:
            cmd.add_argument("--output", type=Path, help="путь к приватному JSON-плану")
        cmd.add_argument("--preset", choices=PRESET_CHOICES)

    inspect_cmd = sub.add_parser("inspect", help="читать страницы вакансий без действий")
    inspect_cmd.add_argument("--input", type=Path)
    inspect_cmd.add_argument("--limit", type=int, default=3)
    inspect_cmd.add_argument("--page-timeout", type=float, default=10.0,
                             help="read-only таймаут одной страницы в секундах")
    inspect_cmd.add_argument("--selected", action="store_true", help="проверить только верхние подтверждённые кандидаты")
    inspect_cmd.add_argument("--resumes", action="store_true", help="прочитать только доступные названия резюме HH")
    inspect_cmd.add_argument("--preset", choices=PRESET_CHOICES)
    inspect_cmd.add_argument("--min-score", type=int)

    llm = sub.add_parser("llm", help="LLM-инструменты")
    llm_sub = llm.add_subparsers(dest="llm_action", required=True)
    preview = llm_sub.add_parser("preview")
    preview.add_argument("--input", required=True, type=Path)
    preview.add_argument("--id", required=True)
    letter = sub.add_parser("letter", help="предпросмотр шаблонного или LLM-письма")
    letter_sub = letter.add_subparsers(dest="letter_action", required=True)
    letter_preview = letter_sub.add_parser("preview")
    letter_preview.add_argument("--input", required=True, type=Path)
    letter_preview.add_argument("--id", required=True)
    rerank = llm_sub.add_parser("rerank", help="явно запустить ограниченный необязательный LLM-rerank")
    rerank.add_argument("--input", required=True, type=Path)
    rerank.add_argument("--model", required=True)
    rerank.add_argument("--limit", type=int, default=20)
    rerank.add_argument("--enable", action="store_true", help="подтвердить внешний LLM-запрос")

    history = sub.add_parser("history", help="инструменты совместимости со старой историей")
    history_sub = history.add_subparsers(dest="history_action", required=True)
    imp = history_sub.add_parser("import")
    imp.add_argument("--source", required=True, type=Path)
    history_sub.add_parser("reconcile").add_argument("--input", required=True, type=Path)
    run_cmd = sub.add_parser(
        "cycle", help="один запуск: sync, возврат ложных UNKNOWN, sweep, отправка, итог",
    )
    run_cmd.add_argument("--limit", type=int, required=True, help="сколько откликов отправить")
    run_cmd.add_argument("--track", action="append", default=[],
                         help="по умолчанию active_tracks из operating-policy, backend первым")
    run_cmd.add_argument("--source", action="append", default=[],
                         help="по умолчанию все площадки")
    run_cmd.add_argument("--scan", action="store_true", help="сначала просканировать")
    run_cmd.add_argument("--dry-run", action="store_true", help="всё, кроме отправки: sync, возврат UNKNOWN, sweep, точный план")
    maint = sub.add_parser(
        "maintenance", help="сжать базу, удалить старые снимки; сессии и куки не трогает",
    )
    maint.add_argument("--days", type=int, default=7, help="удалять снимки старше N дней")
    maint.add_argument("--dry-run", action="store_true", help="только показать, что будет удалено")
    sync_cmd = sub.add_parser("sync", help="прочитать статусы откликов без сообщений")
    sync_cmd.add_argument("--track", help="использовать профиль и SQLite-контекст трека")
    sync_cmd.add_argument("--pages", type=int,
                          help="максимум страниц откликов; без значения читаются страницы до пустого ответа HH")
    sync_cmd.add_argument("--output", type=Path, help="приватный JSON-отчёт синхронизации")
    analytics_cmd = sub.add_parser("analytics", help="показать локальную статистику откликов")
    analytics_cmd.add_argument("--output", type=Path, help="приватный аналитический отчёт")
    benchmark = sub.add_parser("benchmark", help="запустить офлайн benchmark качества сканера")
    benchmark.add_argument("--suite", default="tech-roles")
    benchmark.add_argument("--control-only", action="store_true")
    review = sub.add_parser("review", help="обзор очереди или локальный HTML-обзор snapshot")
    review.add_argument("--input", type=Path, help="legacy: JSON snapshot для HTML-обзора")
    review.add_argument("--top", type=int, default=20)
    review.add_argument("--output", type=Path)
    review.add_argument("--preset", choices=PRESET_CHOICES)
    review.add_argument("--track")
    review.add_argument("--scan", help="показать вакансии конкретного scan ID")
    review.add_argument("--source", action="append", help="источник; можно повторить")
    review.add_argument("--view", choices=(
        "all", "new", "top", "review", "deferred", "approved", "ready",
        "needs_letter", "needs_form", "unknown", "applied", "skip",
    ), default="review")
    review.add_argument("--limit", type=int, default=50,
                        help="топ-N для показа: 50/100/300 или любое число")
    review.add_argument("--json", action="store_true")
    review.add_argument("--full-description", action="store_true")
    review.add_argument("--approve", action="append", default=[],
                        help="ID или список ID через запятую для APPROVED")
    review.add_argument("--skip", action="append", default=[],
                        help="ID или список ID для SKIP")
    review.add_argument("--manual", action="append", default=[],
                        help="ID или список ID для MAYBE/ручной проверки")
    review.add_argument("--defer", action="append", default=[],
                        help="ID или список ID для DEFERRED")
    review.add_argument("--reset", action="append", default=[],
                        help="ID или список ID обратно в UNREVIEWED")
    review.add_argument("--reason", default="", help="причина решения оператора")
    review.add_argument("--resume", help="назначить это точное резюме выбранным ID")

    status_cmd = sub.add_parser("status", help="компактный статус scan/очереди/входящих")
    status_cmd.add_argument("--track")
    status_cmd.add_argument("--scan", help="scan/execution ID")
    status_cmd.add_argument("--source", action="append")
    status_cmd.add_argument("--json", action="store_true")

    screen = sub.add_parser("screen", help="LLM-скрининг отфильтрованных вакансий (opt-in)")
    screen.add_argument("--input", required=True, type=Path)
    screen.add_argument("--preset", choices=PRESET_CHOICES)
    screen.add_argument("--limit", type=int, default=200)
    screen.add_argument("--min-score", type=int, default=None)
    screen.add_argument("--track", choices=["ai", "infra", "general"], default="general")
    screen.add_argument("--accept", choices=["fit", "fit+maybe"], default="fit+maybe",
                        help="какие вердикты записывать в выходной snapshot")
    screen.add_argument("--model", default=None)
    screen.add_argument("--base-url", default=None,
                        help="OpenAI-compatible endpoint chat-completions")
    screen.add_argument("--concurrency", type=int, default=None)
    screen.add_argument("--criteria", default=None, help="переопределить критерии скрининга в prompt")
    screen.add_argument("--constraints", default=None, help="переопределить ограничения кандидата")
    screen.add_argument("--salary-expectation", default=None, help="переопределить зарплатное ожидание")
    screen.add_argument("--output", type=Path, help="приватный JSON-отчёт вердиктов")
    screen.add_argument("--emit-snapshot", type=Path,
                        help="записать snapshot принятых вакансий для `apply`")
    screen.add_argument("--retry-errors", action="store_true",
                        help="повторить только ERROR-строки и объединить результат с существующим отчётом")
    config_cmd = sub.add_parser("config", help="показать эффективную конфигурацию")
    config_sub = config_cmd.add_subparsers(dest="config_action", required=True)
    config_show = config_sub.add_parser("show", help="показать эффективные настройки поиска")
    config_show.add_argument("--preset", choices=PRESET_CHOICES)
    templates = sub.add_parser("templates", help="показать или создать публичные поисковые шаблоны")
    templates_sub = templates.add_subparsers(dest="templates_action", required=True)
    templates_sub.add_parser("list", help="показать доступные шаблоны")
    template_init = templates_sub.add_parser("init", help="создать новый шаблон без перезаписи")
    template_init.add_argument("--name", required=True, choices=list_templates())
    template_init.add_argument("--output", required=True, type=Path)

    admin = sub.add_parser("admin", help="запустить локальную веб-панель")
    admin.add_argument("--host", default="127.0.0.1")
    admin.add_argument("--port", type=int, default=8765)
    admin.add_argument("--open", action="store_true", help="открыть веб-панель в браузере")
    return parser


def _config(args: argparse.Namespace) -> AppConfig:
    config = AppConfig.discover(data_dir=args.data_dir, profile=args.profile, search=args.search)
    ensure_data_dirs(config)
    # По умолчанию держим браузеры Playwright в private/ и используем уже установленную локальную копию.
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(config.root / "private" / "browsers"))
    return config


def _profile(config: AppConfig, search: dict | None = None) -> dict:
    profile = config.load_profile()
    if search:
        profile = {**profile, "search": search}
        for key in ("role_terms", "required_role_terms", "title_role_terms", "exclude_titles", "salary", "experience",
                    "only_remote", "work_formats"):
            if key in search:
                profile[key] = search[key]
        resume_key = str(search.get("resume_key") or "").strip()
        if resume_key:
            resumes = profile.get("resumes", {}) or {}
            selected_resume = str(resumes.get(resume_key) or "").strip()
            profile["resume"] = selected_resume
    return profile


def _permitted_hh_resumes(profile: dict, track_resume: str) -> set[str]:
    """Allow reviewed per-role resumes only when the profile explicitly opts in."""
    primary = str(profile.get("resume") or track_resume or "").strip()
    if not primary:
        return set()
    permitted = {primary}
    apply_policy = profile.get("apply") or {}
    if profile.get("reviewed") is True and apply_policy.get("allow_profile_resumes") is True:
        configured = profile.get("resumes") or {}
        if isinstance(configured, dict):
            permitted.update(
                str(title).strip() for title in configured.values() if str(title).strip()
            )
    return permitted


def _track_config(config: AppConfig, track: str, *, profile_override: bool = False,
                  search_override: bool = False) -> tuple[AppConfig, dict[str, Any]]:
    """Возвращает конфигурацию выбранного трека с путями, ограниченными tracks.py."""
    from .tracks import load_tracks

    tracks = load_tracks(config.root)
    if track not in tracks:
        raise ConfigError(f"unknown track: {track}")
    item = tracks[track]
    if item.get("enabled") is False:
        raise ConfigError(f"track is disabled by tracks.toml: {track}")
    profile_path = config.profile_path if profile_override else config.root / item["profile"]
    search_path = config.search_path if search_override else config.root / item["search"]
    return replace(config, profile_path=profile_path.resolve(), search_path=search_path.resolve()), item


def _campaign_view(config: AppConfig, track: str | None, *, profile_override: bool,
                   search_override: bool) -> tuple[Store, str, str | None]:
    if track:
        selected, _ = _track_config(config, track, profile_override=profile_override,
                                    search_override=search_override)
        profile = _profile(selected, effective_search(selected.load_search()))
        account = _account(profile)
        return Store(selected.db_path), account, track
    profile = _profile(config)
    return Store(config.db_path), _account(profile), None


def _default_track(config: AppConfig) -> str:
    from .tracks import load_tracks
    tracks = load_tracks(config.root)
    return "ai_core" if "ai_core" in tracks else (next(iter(tracks), "") if tracks else "")


def _account(profile: dict) -> str:
    """Использует явный приватный ключ аккаунта с сохранением обратной совместимости."""
    return str(profile.get("account") or "default").strip() or "default"


def _operator_excluded_ids(data_dir: Path) -> set[str]:
    """Возвращает ID, вручную обработанные в UI и не допускаемые до apply."""
    ids: set[str] = set()
    for filename in ("viewed.json", "bad.json", "manual-applied.json"):
        try:
            data = json.loads((data_dir / filename).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, list):
            ids.update(str(value) for value in data if value is not None and str(value).strip())
    return ids


def _default_limit(profile: dict) -> int:
    return int((profile.get("limits") or {}).get("per_run", 100))


def _write_private_json(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)
    return path


def _default_artifact(config: AppConfig, category: str, suffix: str) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return config.data_dir / category / f"{category}-{stamp}-{uuid.uuid4().hex[:8]}.{suffix}"


def _print_run_summary(store: Store, run_id: str) -> None:
    summary = store.run_summary(run_id)
    if summary is None:
        return
    run = summary["run"]
    counts = summary["counts"]
    print(f"run_id: {run_id}; run_status: {run['status']}")
    for status in ("success", "already_applied", "needs_manual", "unknown", "failed_before_submit",
                   "skipped", "prepared"):
        print(f"{status}: {counts.get(status, 0)}")
    if run["stop_reason"]:
        print(f"stop_reason: {run['stop_reason']}")


def _print_candidates(items: list[dict], profile: dict, limit: int, min_score: int,
                      skip_security: bool, blocked_ids: set[str] | None = None,
                      rescore: bool = False) -> list[dict]:
    candidates = filter_candidates(items, profile, limit, min_score, skip_security, blocked_ids, rescore)
    for index, candidate in enumerate(candidates, 1):
        print(f"{index:>2}. [{candidate.score:>3}] {candidate.name} — {candidate.company}")
        print(f"    id={candidate.id} resume={candidate.resume or '(профиль не настроен)'}")
        if candidate.reasons:
            print(f"    reasons={', '.join(candidate.reasons)}")
    return [candidate.to_dict() for candidate in candidates]


def _accounts_command(config: AppConfig, args: argparse.Namespace) -> int:
    """Local account management for Telegram MTProto and HH OAuth."""
    from .accounts import (
        DEFAULT_HH_ACCOUNT,
        DEFAULT_TELEGRAM_ACCOUNT,
        telegram_queue_plan,
        unified_accounts,
    )
    from .hh_oauth import (
        HhOAuthAccount,
        HhOAuthError,
        hh_oauth_status,
    )
    from .hh_oauth import (
        save_credentials as save_hh_credentials,
    )
    from .storage import Store
    from .telegram_client import (
        TelegramAccount,
        TelegramNotConfigured,
        TelegramUnavailable,
        telegram_status,
    )
    from .telegram_client import (
        save_credentials as save_tg_credentials,
    )

    root = config.root
    store = Store(config.db_path)
    telegram_account = str(getattr(args, "account", None) or DEFAULT_TELEGRAM_ACCOUNT).strip() or DEFAULT_TELEGRAM_ACCOUNT
    hh_account = str(getattr(args, "account", None) or DEFAULT_HH_ACCOUNT).strip() or DEFAULT_HH_ACCOUNT
    track = str(getattr(args, "track", None) or _default_track(config)).strip()

    def emit(payload: object) -> None:
        print(json.dumps(payload, ensure_ascii=False, indent=2))

    try:
        if args.accounts_action == "list":
            payload = unified_accounts(root, telegram_account=telegram_account, hh_account=hh_account)
            payload["last_checks"] = store.external_accounts()
            if args.json:
                emit(payload)
            else:
                for provider in ("telegram", "hh_oauth"):
                    item = payload[provider]
                    print(f"{provider}: {item.get('status')} · account={item.get('account')} · "
                          f"apply={item.get('apply_status', '')}")
            return 0

        if args.accounts_action == "check":
            payload = unified_accounts(root, telegram_account=telegram_account, hh_account=hh_account)
            if args.online:
                payload["telegram"] = TelegramAccount(root, telegram_account).status()
                payload["hh_oauth"] = HhOAuthAccount(root, hh_account).status(check_remote=True)
                for provider, item in (("telegram", payload["telegram"]), ("hh_oauth", payload["hh_oauth"])):
                    store.save_external_account(
                        provider, item.get("account", ""), str(item.get("status", "")),
                        str(item.get("detail", "")), {"source": "accounts check"},
                    )
            if args.json:
                emit(payload)
            else:
                for provider in ("telegram", "hh_oauth"):
                    item = payload[provider]
                    print(f"{provider}: {item.get('status')} · account={item.get('account')} · "
                          f"detail={item.get('detail', '')}")
            return 0

        if args.accounts_action == "telegram-setup":
            api_id = args.api_id
            if api_id is None:
                api_id = int(input("Telegram API_ID (my.telegram.org): ").strip())
            api_hash = getpass.getpass("Telegram API_HASH (hidden): ").strip()
            path = save_tg_credentials(root, api_id, api_hash)
            payload = {
                "status": "configured",
                "path": str(path),
                "api_id": api_id,
                "api_hash": "***",
                "next": "applypilot accounts telegram-login --phone +<your number>",
            }
            if args.json:
                emit(payload)
            else:
                print(f"Telegram credentials saved to {path} (0600). Next: "
                      "applypilot accounts telegram-login --phone +<your number>")
            return 0

        if args.accounts_action == "telegram-login":
            phone = args.phone or input("Telegram phone (+...): ").strip()
            result = TelegramAccount(root, telegram_account).login(
                phone,
                code_callback=lambda: getpass.getpass("Telegram code (hidden): ").strip(),
                password_callback=lambda: getpass.getpass("Telegram 2FA password (hidden): ").strip(),
            )
            store.save_external_account(
                "telegram", telegram_account, str(result.get("status", "")),
                str(result.get("detail", "")), {"source": "telegram-login"},
            )
            if args.json:
                emit(result)
            else:
                print(f"telegram: {result.get('status')} · account={telegram_account} · "
                      f"session={result.get('session')}")
            return 0 if result.get("status") == "confirmed" else 2

        if args.accounts_action == "telegram-status":
            result = (
                TelegramAccount(root, telegram_account).status()
                if args.online else telegram_status(root, telegram_account)
            )
            store.save_external_account(
                "telegram", telegram_account, str(result.get("status", "")),
                str(result.get("detail", "")), {"source": "telegram-status"},
            )
            if args.json:
                emit(result)
            else:
                print(f"telegram: {result.get('status')} · account={telegram_account} · "
                      f"session_present={result.get('session_present')}")
            return 0

        if args.accounts_action == "telegram-history":
            messages = TelegramAccount(root, telegram_account).history(args.limit)
            public = [
                {
                    "message_id": item.get("message_id"),
                    "sent_at": item.get("sent_at"),
                    "text": item.get("text"),
                    "buttons": [
                        {key: value for key, value in button.items() if key != "callback_sha256"}
                        for button in item.get("buttons", [])
                    ],
                    "vacancy_refs": item.get("vacancy_refs", []),
                    "application_likely": item.get("application_likely"),
                }
                for item in messages
            ]
            if args.json:
                emit(public)
            else:
                for item in public:
                    print(f"{item['message_id']} · {item['sent_at']} · {item['text'][:120]!r} · "
                          f"buttons={len(item['buttons'])}")
            return 0

        if args.accounts_action == "telegram-sync":
            from .getmatch_receipts import reconcile_getmatch_receipts
            from .multisource import resolve_source_account

            ledger_account = resolve_source_account(
                config, config.load_profile(), "getmatch.ru",
            )
            result = TelegramAccount(root, telegram_account).sync(store, args.limit)
            result["receipts"] = reconcile_getmatch_receipts(
                store, telegram_account, ledger_account=ledger_account,
                track=track, limit=args.limit,
            )
            result["plan"] = telegram_queue_plan(
                store, telegram_account, track, args.limit,
                ledger_account=ledger_account,
            )
            store.save_external_account(
                "telegram", telegram_account, "ok", "history synced",
                {"messages": result.get("messages"), "saved": result.get("saved")},
            )
            if args.json:
                emit(result)
            else:
                print(f"telegram: synced {result.get('messages')} message(s), saved {result.get('saved')}; "
                      f"planned {result['plan'].get('planned_count')} dry-run item(s)")
            return 0

        if args.accounts_action == "telegram-plan":
            from .multisource import resolve_source_account

            ledger_account = resolve_source_account(
                config, config.load_profile(), "getmatch.ru",
            )
            result = telegram_queue_plan(
                store, telegram_account, track, args.limit,
                ledger_account=ledger_account,
            )
            if args.json:
                emit(result)
            else:
                print(f"telegram plan: {result.get('planned_count')} item(s), "
                      f"{result.get('unmatched_count')} unmatched · mode=dry_run")
            return 0

        if args.accounts_action == "telegram-import":
            from .multisource import resolve_source_account
            from .telegram_import import import_telegram_vacancies

            ledger_account = resolve_source_account(config, config.load_profile(), args.source)
            result = import_telegram_vacancies(
                store, account=telegram_account, source=args.source, track=track,
                limit=args.limit, create_missing=bool(args.create_missing),
                ledger_account=ledger_account,
            )
            if args.json:
                emit(result)
            else:
                print(
                    f"telegram import: linked={result['linked_count']} "
                    f"created={result['created_count']} missing={result['missing_count']}"
                )
            return 0

        if args.accounts_action == "telegram-reconcile":
            from .getmatch_receipts import reconcile_getmatch_receipts
            from .multisource import resolve_source_account

            if not 1 <= args.limit <= 1000:
                print("telegram-reconcile: limit must be 1..1000", file=sys.stderr)
                return 2
            ledger_account = resolve_source_account(
                config, config.load_profile(), "getmatch.ru",
            )
            result = reconcile_getmatch_receipts(
                store, telegram_account, track=track, limit=args.limit,
                ledger_account=ledger_account,
            )
            if args.json:
                emit(result)
            else:
                print(
                    f"Getmatch bot receipts: confirmed={result['confirmed_count']} "
                    f"checked={result['checked_messages']} "
                    f"skipped={len(result['skipped'])}"
                )
                for receipt in result["receipts"]:
                    print(f"  {receipt['vacancy_id']}: {receipt['status']}")
            return 0

        if args.accounts_action == "telegram-pilot":
            from .getmatch_apply import (
                execute_getmatch_pilot,
                plan_getmatch_pilot,
                probe_getmatch_callback,
            )
            from .multisource import resolve_source_account

            selected_config, _track_info = _track_config(
                config, track, profile_override=bool(args.profile),
                search_override=bool(args.search),
            )
            selected_search = effective_search(selected_config.load_search())
            profile = _profile(selected_config, selected_search)
            ledger_account = resolve_source_account(
                selected_config, profile, "getmatch.ru",
            )
            limits = application_limits(profile, "getmatch.ru")
            per_run = limits["per_run"]
            per_day = limits["per_day"]
            if args.allow_live and args.probe_live:
                print("telegram-pilot: choose --probe-live OR --allow-live", file=sys.stderr)
                return 2
            if args.allow_live:
                if str(args.confirm_id or "") != str(args.id):
                    print(
                        "telegram-pilot: live mode requires --confirm-id matching --id",
                        file=sys.stderr,
                    )
                    return 2
                session = TelegramAccount(root, telegram_account).status()
                if session.get("status") != "confirmed":
                    print(
                        "telegram-pilot: Telegram session not confirmed; check login",
                        file=sys.stderr,
                    )
                    return 2
            if args.probe_live:
                plan = plan_getmatch_pilot(
                    store, str(args.id), account=ledger_account,
                    telegram_account=telegram_account, track=track,
                )
                result = (
                    {**plan, "probe": probe_getmatch_callback(root, telegram_account, plan)}
                    if plan.get("message_id") is not None else plan
                )
            else:
                result = execute_getmatch_pilot(
                    store, root, str(args.id), account=ledger_account,
                    telegram_account=telegram_account, track=track,
                    allow_live=bool(args.allow_live), per_run=per_run, per_day=per_day,
                )
            if args.json:
                emit(result)
            else:
                print(
                    f"Getmatch {args.id}: {result['status']} "
                    f"mode={result['mode']} {result.get('reason', '')}"
                )
            return 0 if result["status"] not in {"unknown", "channel_conflict"} else 2

        if args.accounts_action == "hh-oauth-setup":
            client_id = args.client_id or input("HH OAuth client_id: ").strip()
            client_secret = getpass.getpass("HH OAuth client_secret (hidden): ").strip()
            redirect_uri = args.redirect_uri or input(
                "HH OAuth redirect_uri [http://localhost:8765/callback]: "
            ).strip() or "http://localhost:8765/callback"
            path = save_hh_credentials(root, client_id, client_secret, redirect_uri)
            payload = {
                "status": "configured", "path": str(path), "client_id": client_id,
                "client_secret": "***", "redirect_uri": redirect_uri,
                "next": "applypilot accounts hh-oauth-authorize",
            }
            if args.json:
                emit(payload)
            else:
                print(f"HH OAuth credentials saved to {path} (0600). Next: "
                      "applypilot accounts hh-oauth-authorize")
            return 0

        if args.accounts_action == "hh-oauth-authorize":
            result = HhOAuthAccount(root, hh_account).authorize_url()
            store.save_external_account(
                "hh_oauth", hh_account, "authorization_required", "local authorize URL issued",
                {"redirect_uri": result.get("redirect_uri")},
            )
            if args.json:
                emit(result)
            else:
                print(f"Open locally:\n{result.get('url')}\nstate={result.get('state')}")
            return 0

        if args.accounts_action == "hh-oauth-exchange":
            code = getpass.getpass(
                "HH redirect URL or authorization code (hidden): "
            ).strip()
            result = HhOAuthAccount(root, hh_account).exchange_code(code, args.state)
            store.save_external_account(
                "hh_oauth", hh_account, "authorized", "token saved",
                {"expires_at": result.get("expires_at")},
            )
            if args.json:
                emit(result)
            else:
                print(f"hh_oauth: authorized · account={hh_account} · expires_at={result.get('expires_at')}")
            return 0

        if args.accounts_action == "hh-oauth-status":
            result = (
                HhOAuthAccount(root, hh_account).status(check_remote=True)
                if args.online else hh_oauth_status(root, hh_account)
            )
            store.save_external_account(
                "hh_oauth", hh_account, str(result.get("status", "")),
                str(result.get("detail", "")), {"source": "hh-oauth-status"},
            )
            if args.json:
                emit(result)
            else:
                print(f"hh_oauth: {result.get('status')} · account={hh_account} · "
                      f"token_present={result.get('token_present', False)}")
            return 0

        if args.accounts_action == "hh-oauth-negotiations":
            rows = HhOAuthAccount(root, hh_account).negotiations(args.limit)
            if args.json:
                emit(rows)
            else:
                print(f"hh_oauth negotiations: {len(rows)}")
            return 0

        if args.accounts_action == "hh-oauth-messages":
            rows = HhOAuthAccount(root, hh_account).messages(
                args.negotiation_id, args.limit,
            )
            if args.json:
                emit(rows)
            else:
                print(f"hh_oauth messages: {len(rows)} · negotiation={args.negotiation_id}")
                for row in rows:
                    print(f"{row.get('created_at', '')} · {row.get('author', '')} · "
                          f"{row.get('text', '')}")
            return 0

        if args.accounts_action == "hh-oauth-apply-plan":
            spec = HhOAuthAccount.apply_spec(args.vacancy_id, args.resume_id, args.message)
            if args.json:
                emit(spec)
            else:
                print(json.dumps(spec, ensure_ascii=False, indent=2))
            return 0
    except (ConfigError, ValueError, OSError, HhOAuthError, TelegramNotConfigured, TelegramUnavailable) as exc:
        print(f"accounts: error ({str(exc)[:240]})", file=sys.stderr)
        return 2
    print(f"accounts: unknown action {args.accounts_action}", file=sys.stderr)
    return 2


def _campaign_cycle_argv(raw_argv: list[str]) -> list[str]:
    """Strip cycle controls so a child campaign runs exactly one cycle."""
    result: list[str] = []
    skip_next = False
    for token in raw_argv:
        if skip_next:
            skip_next = False
            continue
        if token in {"--until-exhausted", "--cycles", "--max-cycles"}:
            skip_next = token in {"--cycles", "--max-cycles"}
            continue
        if token.startswith(("--cycles=", "--max-cycles=")):
            continue
        result.append(token)
    return result


def _campaign_report_attempts(report: dict[str, Any]) -> dict[str, int]:
    attempted = confirmed = manual = unknown = 0
    live = report.get("live")
    if isinstance(live, dict):
        for result in live.values():
            if not isinstance(result, dict):
                continue
            counts = _campaign_apply_summary(result)
            confirmed_count = int(counts.get("confirmed", 0) or 0)
            manual_count = int(counts.get("needs_manual", 0) or 0)
            unknown_count = int(counts.get("unknown", 0) or 0)
            failure_count = int(counts.get("failures", 0) or 0)
            attempted += max(
                int(counts.get("sent", 0) or 0),
                confirmed_count + manual_count + unknown_count + failure_count,
            )
            confirmed += confirmed_count
            manual += manual_count
            unknown += unknown_count
    return {
        "attempted": attempted, "confirmed": confirmed,
        "needs_manual": manual, "unknown": unknown,
    }


def _run_campaign_cycles(_config, args, raw_argv: list[str]) -> int:
    """Continue unfinished search/enrichment/queue work, isolating source stops.

    Every cycle owns its normal browser/session lifecycle. A zero-confirmation
    round is not terminal while the report still proves useful work remains.
    """
    if not args.apply:
        print("campaign: --until-exhausted/--cycles requires --apply", file=sys.stderr)
        return 2
    max_cycles = args.max_cycles if args.until_exhausted else args.cycles
    if not 1 <= int(max_cycles) <= 1000:
        print("campaign: cycles must be between 1 and 1000", file=sys.stderr)
        return 2
    child_argv = _campaign_cycle_argv(raw_argv)
    last_code = 0
    for cycle in range(1, int(max_cycles) + 1):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = main(child_argv)
        output = buffer.getvalue()
        last_code = code
        report_path = ""
        for line in output.splitlines():
            if line.startswith("private_report: "):
                report_path = line.split("private_report: ", 1)[1].strip()
        report: dict[str, Any] = {}
        if report_path:
            try:
                report = json.loads(Path(report_path).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                report = {}
        stats = _campaign_report_attempts(report)
        print(
            f"campaign cycle {cycle}/{max_cycles}: attempted={stats['attempted']} "
            f"confirmed={stats['confirmed']} needs_manual={stats['needs_manual']} "
            f"unknown={stats['unknown']} exit={code}"
        )
        if not report:
            print(output[-1600:], file=sys.stderr)
            print("campaign: cycle report is unavailable; stopping", file=sys.stderr)
            return code or 2
        from .execution import cycle_state

        states = {source: cycle_state(report, source) for source in report.get("sources", [])}
        if not any(state.startswith("pending_") for state in states.values()):
            print(f"campaign stop: {states}")
            return 0 if states and all(state == "exhausted" for state in states.values()) else 2
        # The next cycle visits only unfinished sources; a CAPTCHA or auth
        # failure must not be retried because another source still has work.
        filtered = []
        skip = False
        for token in child_argv:
            if skip:
                skip = False
            elif token == "--source":
                skip = True
            elif not token.startswith("--source="):
                filtered.append(token)
        for source, state in states.items():
            if state.startswith("pending_"):
                filtered.extend(("--source", source))
        child_argv = filtered
    print(f"campaign: reached safety limit of {max_cycles} cycles; run again to continue")
    return 2 if args.until_exhausted else last_code


def _split_action_ids(values: list[str] | None) -> list[str]:
    result: list[str] = []
    for chunk in values or []:
        result.extend(value.strip() for value in str(chunk).split(",") if value.strip())
    return list(dict.fromkeys(result))


def _scan_source_list(args: argparse.Namespace, registry: Any) -> list[str]:
    from .multisource import DEFAULT_SOURCES

    available = set(registry.sources())
    if args.source:
        selected = list(dict.fromkeys(args.source))
    elif getattr(args, "sources", None) and args.sources != "all":
        selected = [value.strip() for value in args.sources.split(",") if value.strip()]
    else:
        # Match the multi-source default: dead/unavailable sources stay out of
        # the implicit scan but remain reachable with an explicit --source.
        selected = [source for source in DEFAULT_SOURCES if source in available]
    unknown = [source for source in selected if source not in available]
    if unknown:
        raise ValueError(f"unknown source(s): {', '.join(unknown)}")
    return selected


def _apply_scan_overrides(search: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    search = dict(search)
    if getattr(args, "query", None):
        if isinstance(search.get("groups"), list):
            for group in search["groups"]:
                if isinstance(group, dict):
                    group["queries"] = list(args.query)
        else:
            search["queries"] = list(args.query)
    if getattr(args, "area", None):
        search["areas"] = list(args.area)
        for group in search.get("groups", []):
            if isinstance(group, dict):
                group["areas"] = list(args.area)
    if getattr(args, "days", None) is not None:
        search["days"] = int(args.days)
        for group in search.get("groups", []):
            if isinstance(group, dict):
                group["days"] = int(args.days)
    if getattr(args, "remote", None) is not None:
        search["only_remote"] = bool(args.remote)
        for group in search.get("groups", []):
            if isinstance(group, dict):
                group["only_remote"] = bool(args.remote)
    if getattr(args, "sort_mode", None):
        search["sort_mode"] = args.sort_mode
    if getattr(args, "salary_from", None) is not None or getattr(args, "salary_currency", None):
        salary = dict(search.get("salary") or {})
        if args.salary_from is not None:
            salary["from"] = args.salary_from
        if args.salary_currency:
            salary["currency"] = args.salary_currency
        search["salary"] = salary
        for group in search.get("groups", []):
            if isinstance(group, dict):
                group["salary"] = {**group.get("salary", {}), **salary}
    for flag, field in (("pages", "max_pages"), ("request_budget", "request_budget"),
                        ("details_limit", "details_limit")):
        value = getattr(args, flag, None)
        if value is not None:
            search[field] = value
            for group in search.get("groups", []):
                if isinstance(group, dict):
                    group[field] = value
    return search


def _rescore_scan(
    selected_config: AppConfig, args: argparse.Namespace, store: Store,
    profile: dict[str, Any], search: dict[str, Any], selected: list[str],
    existing: dict[str, Any], scan_id: str,
) -> int:
    from .decision import sweep_track_decisions
    from .multisource import DESCRIPTION_RETRY_STATUSES, refresh_queue, resolve_source_account

    previous_progress = existing.get("progress") or {}
    previous_coverage = previous_progress.get("coverage") or {}
    scan_keys = store.scan_vacancy_keys(scan_id)
    coverage: dict[str, Any] = {}
    counts: dict[str, int] = {}
    detail_limit = (args.details_limit if args.details_limit is not None
                    else int(search.get("details_limit", 100)))
    for source in selected:
        account = resolve_source_account(selected_config, profile, source)
        wanted = sorted(
            vacancy_id for key_account, key_source, vacancy_id in scan_keys
            if key_source == source and key_account == account
        )
        if not wanted:
            continue
        rows = store.list_campaign_vacancies(
            account, args.track, "all", None, source=source,
        )
        missing = [
            item for item in rows if str(item.get("id") or "") in set(wanted)
            and (not item.get("description")
                 or item.get("description_status") in DESCRIPTION_RETRY_STATUSES)
        ]
        refreshed = refresh_queue(
            selected_config, args.track, profile, search, source,
            details_limit=(min(int(detail_limit), len(missing))
                           if missing and int(detail_limit or 0) > 0 else 0),
            vacancy_ids=wanted,
        )
        sweep_track_decisions(
            store, account, args.track, source, search=search, profile=profile,
            policy=selected_config.load_policy(), vacancy_ids=wanted,
            approve_clean=False,
        )
        rows = [item for item in store.list_campaign_vacancies(
            account, args.track, "all", None, source=source,
        ) if str(item.get("id") or "") in set(wanted)]
        store.observe_execution(scan_id, account, source, args.track, rows)
        counts[source] = len(rows)
        previous = previous_coverage.get(source, {}) if isinstance(
            previous_coverage.get(source, {}), dict,
        ) else {}
        coverage[source] = {
            **previous,
            "status": previous.get("status", "ok"),
            "found": len(rows),
            "new_now": 0,
            "refreshed": refreshed,
        }
    result = {
        "scan_id": scan_id, "track": args.track,
        "status": existing.get("status", "scan_partial"),
        "mode": "rescore_only", "sources": coverage, "counts": counts,
        "total": sum(counts.values()),
    }
    store.update_execution(
        scan_id, str(existing.get("status") or "scan_partial"),
        str(existing.get("reason") or "rescore_only"),
        {
            **previous_progress,
            "scan_id": scan_id, "track": args.track,
            "coverage": coverage, "counts": counts,
            "rescored_at": datetime.now(UTC).isoformat(),
        },
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"scan rescore: {scan_id} · status={result['status']} "
              f"· total={result['total']}")
        for source, info in coverage.items():
            print(f"  {source}: found={info['found']} status={info['status']}")
    return 0 if result["status"] == "scan_complete" else 2


def _run_unified_scan(config: AppConfig, args: argparse.Namespace) -> int:
    from .decision import sweep_track_decisions
    from .multisource import (
        DESCRIPTION_RETRY_STATUSES,
        refresh_queue,
        resolve_source_account,
        scan_sources,
    )
    from .providers import default_registry

    registry = default_registry()
    selected_config, track_info = _track_config(
        config, args.track, profile_override=bool(args.profile),
        search_override=bool(args.search),
    )
    search = effective_search(selected_config.load_search(), args.preset)
    search = _apply_scan_overrides(search, args)
    validate_search(search)
    profile = _profile(selected_config, search)
    if not search.get("resume_key"):
        profile["resume"] = str(track_info.get("resume") or profile.get("resume") or "")
    selected = _scan_source_list(args, registry)
    if not selected:
        raise ValueError("no sources selected")
    if not 1 <= int(args.limit) <= 100:
        raise ValueError("--limit must be between 1 and 100")
    if not 1 <= int(args.max_passes) <= 100:
        raise ValueError("--max-passes must be between 1 and 100")
    scan_id = str(args.scan_id or uuid.uuid4().hex)
    store = Store(selected_config.db_path)
    existing = store.execution(scan_id) if args.scan_id else None
    if existing and str(existing.get("spec", {}).get("track") or "") not in {"", args.track}:
        raise ValueError("scan ID belongs to a different track")
    if args.rescore_only:
        if not existing:
            raise ValueError("--rescore-only requires an existing --scan-id")
        return _rescore_scan(
            selected_config, args, store, profile, search, selected, existing, scan_id,
        )
    if (existing and args.resume
            and str(existing.get("status") or "") == "scan_complete"):
        raise ValueError(
            "this scan is already complete; start a new scan ID, or use "
            "--rescore-only to recalculate decisions without network access"
        )
    spec = {
        "mode": "scan", "track": args.track, "sources": selected,
        "args": json.loads(json.dumps(vars(args), default=str)),
        "search": search,
    }
    if existing:
        store.update_execution_spec(scan_id, spec)
    else:
        store.create_execution(scan_id, spec)
    store.update_execution(scan_id, "running", "scan", {"scan_id": scan_id})
    print(f"scan_id: {scan_id}", file=sys.stderr if args.json else sys.stdout, flush=True)
    scan_search = dict(search)
    scan_search["scan_scope"] = scan_id
    scanned = scan_sources(
        selected_config, args.track, profile, scan_search, sources=selected,
        until_complete=bool(args.until_complete), resume=bool(args.resume),
        max_passes=int(args.max_passes), pages=args.pages,
        request_budget=args.request_budget, details_limit=args.details_limit,
        limit=int(args.limit),
    )
    coverage: dict[str, Any] = {}
    counts: dict[str, int] = {}
    problems: dict[str, str] = {}
    existing_scan_keys = store.scan_vacancy_keys(scan_id)
    previous_coverage = (
        (existing or {}).get("progress", {}).get("coverage", {})
        if isinstance((existing or {}).get("progress", {}).get("coverage", {}), dict)
        else {}
    )
    configured_queries = {
        str(value).strip() for value in search.get("queries", []) if str(value).strip()
    }
    detail_limit = (args.details_limit if args.details_limit is not None
                    else int(search.get("details_limit", 100)))
    for row in scanned.get("sources", []):
        source = str(row.get("source") or "")
        account = resolve_source_account(selected_config, profile, source)
        candidate_ids = [str(value) for value in row.get("candidate_ids", []) if str(value)]
        wanted = set(candidate_ids) | {
            vacancy_id for key_account, key_source, vacancy_id in existing_scan_keys
            if key_source == source and key_account == account
        }
        rows = store.list_campaign_vacancies(
            account, args.track, "all", None, source=source,
        )
        missing = [
            item for item in rows
            if str(item.get("id") or "") in wanted
            and (not item.get("description")
                 or item.get("description_status") in DESCRIPTION_RETRY_STATUSES)
        ]
        enrichment = {}
        if wanted:
            # Rescore the whole selected scan with the current private guard
            # configuration; only missing descriptions spend network budget.
            enrichment = refresh_queue(
                selected_config, args.track, profile, search, source,
                details_limit=(min(int(detail_limit), len(missing))
                               if missing and int(detail_limit or 0) > 0 else 0),
                vacancy_ids=sorted(wanted),
            )
            sweep_track_decisions(
                store, account, args.track, source, search=search, profile=profile,
                policy=selected_config.load_policy(), vacancy_ids=sorted(wanted),
                approve_clean=False,
            )
        rows = store.list_campaign_vacancies(
            account, args.track, "all", None, source=source,
        )
        rows = [item for item in rows if str(item.get("id") or "") in wanted]
        store.observe_execution(scan_id, account, source, args.track, rows)
        counts[source] = len(rows)
        if not row.get("coverage_complete") and row.get("status") in {
            "partial", "truncated", "failed", "blocked",
        }:
            problems[source] = (
                f"status={row.get('status')}; uncovered={row.get('uncovered_queries') or []}; "
                f"errors={row.get('errors') or []}"
            )[:1000]
        coverage[source] = {
            "status": row.get("status"),
            "found": len(rows),
            "new_now": len(candidate_ids),
            "enrichment": enrichment,
            "descriptions_ready": sum(bool(item.get("description")) and item.get("description_status") == "ok" for item in rows),
            "descriptions_pending": sum(not item.get("description") or item.get("description_status") != "ok" for item in rows),
            "passes": int(row.get("passes", 1) or 1),
            "query_count": int(row.get("query_count", 0) or 0),
            "covered_query_count": int(row.get("covered_query_count", 0) or 0),
            "coverage_complete": bool(row.get("coverage_complete")),
            "uncovered_queries": list(row.get("uncovered_queries") or []),
            "remaining_pages": list(row.get("remaining_pages") or []),
            "errors": list(row.get("errors") or []),
            "campaign_ids": list(row.get("campaign_ids") or []),
            "covered_queries": [],
        }
        if source == "hh.ru" and configured_queries:
            previous = previous_coverage.get(source, {}) if isinstance(
                previous_coverage.get(source, {}), dict,
            ) else {}
            previous_covered = {
                str(value) for value in previous.get("covered_queries", []) if str(value)
            }
            # A cursor at page > 0 proves the query was already requested; a
            # cursor at page 0 is the only proof that it was never covered.
            zero_page_queries = {
                str(page.get("query") or "")
                for page in coverage[source]["remaining_pages"]
                if int(page.get("page") or 0) == 0 and str(page.get("query") or "")
            }
            cursor_known = bool(coverage[source]["remaining_pages"]) or bool(
                previous.get("remaining_pages")
            )
            cumulative = set(previous_covered)
            if coverage[source]["coverage_complete"]:
                cumulative = set(configured_queries)
            elif cursor_known:
                cumulative |= configured_queries - zero_page_queries
            else:
                cumulative |= configured_queries - {
                    str(value) for value in coverage[source]["uncovered_queries"]
                    if str(value)
                }
            coverage[source]["covered_queries"] = sorted(cumulative)
            coverage[source]["covered_query_count"] = len(cumulative)
            coverage[source]["uncovered_queries"] = sorted(
                configured_queries - cumulative
            )
    from collections import Counter

    scan_keys = store.scan_vacancy_keys(scan_id)
    counts = dict(Counter(key[1] for key in scan_keys))
    for source, info in coverage.items():
        info["scan_total"] = int(counts.get(source, 0))
    partial = list(scanned.get("partial_sources") or [])
    successful = [source for source, info in coverage.items()
                  if info.get("status") not in {"failed", "blocked"}]
    status = "scan_complete" if successful and not partial else (
        "scan_partial" if successful else "scan_failed"
    )
    result = {
        "scan_id": scan_id, "track": args.track, "status": status,
        "days": search.get("days"), "sources": coverage,
        "counts": counts, "total": sum(counts.values()),
        "partial_sources": partial, "problems": problems,
        "resume": (
            f"applypilot scan --track {args.track} --scan-id {scan_id} "
            f"--sources {','.join(selected)} --days {search.get('days')} "
            "--resume --until-complete --json"
        ) if partial else "",
    }
    store.update_execution(
        scan_id, status, "; ".join(f"{key}: {value}" for key, value in problems.items()),
        {
            "scan_id": scan_id, "track": args.track, "status": status,
            "coverage": coverage, "counts": counts, "partial_sources": partial,
            "problems": problems, "days": search.get("days"),
        },
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"scan: {scan_id} · track={args.track} · status={status} · days={search.get('days')}")
        for source, info in coverage.items():
            print(
                f"  {source}: status={info['status']} found={info['found']} "
                f"new_now={info.get('new_now', 0)} "
                f"passes={info['passes']} coverage="
                f"{'complete' if info['coverage_complete'] else 'partial'} "
                f"queries={info['covered_query_count']}/{info['query_count']}"
            )
            for error in info["errors"][:4]:
                print(f"    note: {str(error)[:240]}")
            if info["uncovered_queries"]:
                print(f"    remaining queries: {', '.join(info['uncovered_queries'][:8])}")
            if info["remaining_pages"]:
                sample = ", ".join(
                    f"{page['query']}@{page['page']}" for page in info["remaining_pages"][:8]
                )
                print(f"    remaining pages: {sample}")
        if result["resume"]:
            print(f"  continue: {result['resume']}")
        print(f"  review: applypilot review --track {args.track} --scan {scan_id} --limit 100 --json")
    return 0 if status == "scan_complete" else 2


def _review_rows(
    config: AppConfig, args: argparse.Namespace,
) -> tuple[AppConfig, dict[str, Any], dict[str, dict[str, Any]], Store, list[dict[str, Any]],
           dict[tuple[str, str], dict[str, Any]]]:
    from .multisource import resolve_source_account
    from .providers import default_registry

    registry = default_registry()
    selected_config, _track_info = _track_config(
        config, args.track, profile_override=bool(args.profile),
        search_override=bool(args.search),
    )
    search = effective_search(selected_config.load_search(), args.preset)
    profile = _profile(selected_config, search)
    store = Store(selected_config.db_path)
    sources = args.source or [source for source in registry.sources() if source != "dreamjob.ru"]
    accounts = {
        source: resolve_source_account(selected_config, profile, source)
        for source in sources
    }
    rows: list[dict[str, Any]] = []
    for source in sources:
        rows.extend(store.list_campaign_vacancies(
            accounts[source], args.track, args.view, args.limit,
            source=source, scan_id=args.scan,
        ))
    rows.sort(key=lambda row: (-int(row.get("score") or 0), str(row.get("id") or "")))
    rows = rows[:max(1, int(args.limit))]
    by_key = {(str(row.get("source") or ""), str(row.get("id") or "")): row
              for row in rows}
    return selected_config, search, profile, store, rows, by_key


def _run_review(config: AppConfig, args: argparse.Namespace) -> int:
    from .decision import owner_hard_blockers
    from .operator_review import review_counts, review_item
    from .providers import default_registry

    if not args.track:
        args.track = _default_track(config)
    selected_config, search, profile, store, rows, _by_key = _review_rows(config, args)
    policy = selected_config.load_policy()
    items = [
        review_item(row, search=search, profile=profile, policy=policy,
                    full_description=bool(args.full_description))
        for row in rows
    ]
    actions = {
        "APPROVED": _split_action_ids(args.approve),
        "SKIP": _split_action_ids(args.skip),
        "MAYBE": _split_action_ids(args.manual),
        "DEFERRED": _split_action_ids(args.defer),
        "UNREVIEWED": _split_action_ids(args.reset),
    }
    action_result: dict[str, Any] = {"requested": 0, "updated": {}, "blocked": {}}
    if any(actions.values()) or args.resume:
        from .multisource import resolve_source_account
        from .providers import default_registry

        registry = default_registry()
        all_rows: dict[tuple[str, str], dict[str, Any]] = {}
        # Action lookups must not be limited by the display window.
        sources = args.source or [source for source in registry.sources() if source != "dreamjob.ru"]
        for source in sources:
            account = resolve_source_account(selected_config, profile, source)
            for row in store.list_campaign_vacancies(
                account, args.track, "all", 5000, source=source, scan_id=args.scan,
            ):
                all_rows[(source, str(row.get("id") or ""))] = row
        accounts = {
            source: resolve_source_account(selected_config, profile, source)
            for source in sources
        }
        for state, tokens in actions.items():
            for token in tokens:
                action_result["requested"] += 1
                if ":" in token and token.split(":", 1)[0] in registry.sources():
                    source, vacancy_id = token.split(":", 1)
                    matches = [(source, vacancy_id)] if (source, vacancy_id) in all_rows else []
                else:
                    vacancy_id = token
                    matches = [key for key in all_rows if key[1] == vacancy_id]
                if not matches:
                    action_result["blocked"][token] = "not found in this scan/track"
                    continue
                if len(matches) > 1 and not args.source:
                    action_result["blocked"][token] = (
                        "ambiguous across sources; use source:id: "
                        + ", ".join(f"{src}:{vid}" for src, vid in matches)
                    )
                    continue
                for source, vacancy_id in matches:
                    row = all_rows[(source, vacancy_id)]
                    if state == "APPROVED":
                        hard = owner_hard_blockers(row, search=search, profile=profile)
                        if hard:
                            action_result["blocked"][f"{source}:{vacancy_id}"] = (
                                "hard requirement: " + "; ".join(hard)
                            )[:500]
                            continue
                    try:
                        if args.resume:
                            store.update_track_resume(
                                accounts[source], source, vacancy_id, args.track, args.resume,
                            )
                        store.set_review_state(
                            accounts[source], source, vacancy_id, state,
                            reason=args.reason or (
                                "Operator approved after manual review"
                                if state == "APPROVED" else f"Operator marked {state}"
                            ),
                            track=args.track,
                            allow_relevance_override=(state == "APPROVED"),
                        )
                        action_result["updated"][f"{source}:{vacancy_id}"] = state
                    except ValueError as exc:
                        action_result["blocked"][f"{source}:{vacancy_id}"] = str(exc)[:500]
        action_result["counts"] = {}
        for state in action_result["updated"].values():
            action_result["counts"][state] = action_result["counts"].get(state, 0) + 1
    result = {
        "track": args.track, "scan": args.scan or "", "view": args.view,
        "count": len(items), "counts": review_counts(items),
        "items": items, "actions": action_result,
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"review: track={args.track} scan={args.scan or 'latest queue'} items={len(items)} "
              f"counts={result['counts']}")
        for index, item in enumerate(items, 1):
            print(
                f"{index:>3}. {item['source']}:{item['id']} · score={item['score']} · "
                f"{item['suggested_action']} · {item['name']} — {item['company']} "
                f"· {item['salary']} · resume={item['resume'] or '—'}"
            )
            if item["admit_reasons"]:
                print(f"     за: {', '.join(item['admit_reasons'][:8])[:260]}")
            if item["warnings"]:
                print(f"     проверить: {', '.join(item['warnings'][:8])[:260]}")
            if item["hard_blockers"]:
                print(f"     hard: {'; '.join(item['hard_blockers'])[:260]}")
            print(f"     {item['url']}")
        if action_result["requested"]:
            print(f"actions: requested={action_result['requested']} "
                  f"updated={action_result['counts']} blocked={len(action_result['blocked'])}")
            for key, reason in action_result["blocked"].items():
                print(f"  BLOCKED {key}: {reason}")
    return 0 if not action_result["blocked"] else 2


def _approved_package(
    store: Store, track: str, sources: list[str], accounts: dict[str, str],
    *, scan_id: str | None, ids: set[str], limit: int,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for source in sources:
        rows.extend(store.approved_campaign_items(
            accounts[source], track, 100, source=source, scan_id=scan_id,
            vacancy_ids=ids or None,
        ))
    rows.sort(key=lambda row: (-int(row.get("score") or 0), str(row.get("source") or ""),
                               str(row.get("id") or "")))
    return rows[:max(1, min(100, int(limit)))]


def _dispatch_status_counts(summary: dict[str, Any]) -> dict[str, int]:
    result = {
        "confirmed": 0, "already_applied": 0, "unknown": 0,
        "needs_manual": 0, "failed_before_submit": 0, "skipped": 0,
    }
    mapping = {
        "success": "confirmed", "already_applied": "already_applied",
        "unknown": "unknown", "needs_manual": "needs_manual",
        "failed": "failed_before_submit",
        "failed_before_submit": "failed_before_submit",
        "needs_live_validation": "skipped", "skipped": "skipped",
        "channel_conflict": "skipped", "limit_reached": "skipped",
    }
    for status, count in (summary or {}).items():
        key = mapping.get(str(status), "skipped")
        result[key] += int(count or 0)
    return result


def _active_tracks(config: AppConfig) -> list[str]:
    """Active tracks from operating-policy, falling back to all enabled tracks."""
    from .tracks import load_tracks

    policy = config.load_policy()
    active = policy.get("active_tracks") if isinstance(policy, dict) else None
    enabled = [key for key, item in load_tracks(config.root).items()
               if item.get("enabled") is not False]
    if isinstance(active, list) and active:
        wanted = [str(value) for value in active if str(value) in enabled]
        if wanted:
            return wanted
    return enabled


def _stuck_approved_counts(store: Store) -> dict[str, int]:
    """Read-only doctor-style stuck counters for the post-recalculate check."""
    with store.connect() as conn:
        approved_non_apply = conn.execute(
            "SELECT COUNT(*) FROM vacancy_track_scores "
            "WHERE review_state='APPROVED' AND decision IN ('REJECT','BLOCKED','REVIEW')"
        ).fetchone()[0]
        ready_reject = conn.execute(
            """
            SELECT COUNT(*) FROM vacancy_track_scores AS scores
            JOIN vacancies AS vacancies
              ON vacancies.account=scores.account AND vacancies.source=scores.source
             AND vacancies.vacancy_id=scores.vacancy_id
            WHERE scores.review_state='APPROVED' AND scores.decision='REJECT'
              AND vacancies.application_state='READY_TO_APPLY'
              AND NOT EXISTS (
                SELECT 1 FROM attempts
                WHERE attempts.account=scores.account
                  AND attempts.vacancy_id=scores.vacancy_id)
            """
        ).fetchone()[0]
        needs_manual = conn.execute(
            """
            SELECT COUNT(*) FROM vacancy_track_scores AS scores
            JOIN vacancies AS vacancies
              ON vacancies.account=scores.account AND vacancies.source=scores.source
             AND vacancies.vacancy_id=scores.vacancy_id
            WHERE scores.review_state='APPROVED' AND scores.review_reason=?
              AND COALESCE(json_extract(vacancies.payload_json, '$.auto_apply_eligible'), 0) != 1
              AND UPPER(scores.decision) != 'APPLY'
            """,
            (AUTO_APPROVAL_REASON,),
        ).fetchone()[0]
    return {
        "approved_with_non_apply_decision": int(approved_non_apply or 0),
        "approved_ready_reject_without_attempts": int(ready_reject or 0),
        "needs_manual_reapproval": int(needs_manual or 0),
    }


def _run_recalculate(config: AppConfig, args: argparse.Namespace) -> int:
    from .multisource import recalculate_track, resolve_source_account
    from .providers import default_registry

    dry_run = bool(args.dry_run)
    tracks = args.track or _active_tracks(config)
    if not tracks:
        raise ValueError("no active tracks; pass --track")
    sources_filter = args.source or None
    result: dict[str, Any] = {"dry_run": dry_run, "tracks": {}, "sources": sources_filter}
    total_updates = 0
    all_rows = 0
    combined_metrics = {
        "stuck_approved_ready_reject": {"total": 0, "unblocked": 0, "moved_to_review": 0},
        "stale_salary_possible_below": {"total": 0, "opened": 0},
        "needs_manual_reapproval": {"total": 0, "resolved": 0},
    }
    examples_apply: list[dict[str, Any]] = []
    examples_review: list[dict[str, Any]] = []
    registry = default_registry()
    for track in tracks:
        selected_config, _track_info = _track_config(
            config, track, profile_override=bool(args.profile),
            search_override=bool(args.search),
        )
        search = effective_search(selected_config.load_search())
        profile = _profile(selected_config, search)
        policy = selected_config.load_policy()
        store = Store(selected_config.db_path)
        selected_sources = sources_filter or registry.sources()
        accounts = {
            source: resolve_source_account(selected_config, profile, source)
            for source in selected_sources
        }
        track_result = recalculate_track(
            store, track, search=search, profile=profile, policy=policy,
            sources=selected_sources, accounts=accounts, apply_changes=not dry_run,
        )
        for group, values in combined_metrics.items():
            for key in values:
                values[key] += track_result["metrics"][group][key]
        all_rows += track_result["rows"]
        total_updates += (track_result["written"] if not dry_run
                          else len(track_result["updates"]))
        examples_apply.extend(track_result["examples_reject_to_apply"])
        examples_review.extend(track_result["examples_reject_to_review"])
        result["tracks"][track] = {
            "rows": track_result["rows"],
            "written": track_result["written"],
            "transitions": track_result["transitions"],
            "metrics": track_result["metrics"],
        }
    post = _stuck_approved_counts(Store(config.db_path)) if not dry_run else None
    result.update({
        "rows": all_rows,
        "planned_updates": total_updates,
        "metrics": combined_metrics,
        "examples_reject_to_apply": examples_apply[:10],
        "examples_reject_to_review": examples_review[:10],
        "stuck_after": post,
    })
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        mode = "DRY-RUN (read-only)" if dry_run else "APPLIED"
        print(f"recalculate: {mode}; tracks={','.join(tracks)}; rows={all_rows}; "
              f"updates={total_updates}")
        for track, info in result["tracks"].items():
            print(f"  [{track}] rows={info['rows']} written={info['written']}")
            for transition, count in list(info["transitions"].items())[:12]:
                print(f"     {transition}: {count}")
        metrics = combined_metrics
        stuck = metrics["stuck_approved_ready_reject"]
        print(f"  застрявших APPROVED+READY+REJECT: {stuck['total']} → "
              f"разблокировано {stuck['unblocked']}, в review {stuck['moved_to_review']}")
        salary = metrics["stale_salary_possible_below"]
        print(f"  устаревших salary:possible_below_threshold (≥80k): "
              f"{salary['total']} → открыто {salary['opened']}")
        needs = metrics["needs_manual_reapproval"]
        print(f"  needs_manual_reapproval: {needs['total']} → разобрано {needs['resolved']}")
        if post:
            print(f"  doctor после: {post}")
        for heading, examples in (
            ("REJECT -> APPLY", result["examples_reject_to_apply"]),
            ("REJECT -> REVIEW", result["examples_reject_to_review"]),
        ):
            if not examples:
                continue
            print(f"  примеры {heading}:")
            for item in examples:
                print(f"    {item['source']}:{item['id']} {item['title']} "
                      f"({item['old_decision']}→{item['new_decision']}) — {item['reason']}")
    return 0


def _run_apply_package(config: AppConfig, args: argparse.Namespace) -> int:
    from .multisource import resolve_source_account
    from .providers import default_registry
    if not args.track:
        raise ValueError("apply --track is required without --input")
    if bool(args.run) == bool(args.dry_run):
        raise ValueError("choose exactly one: --run or --dry-run")
    if args.limit is None:
        args.limit = 100
    if not 1 <= int(args.limit) <= 100:
        raise ValueError("--limit must be between 1 and 100")
    registry = default_registry()
    selected_config, track_info = _track_config(
        config, args.track, profile_override=bool(args.profile),
        search_override=bool(args.search),
    )
    search = effective_search(selected_config.load_search(), args.preset)
    profile = _profile(selected_config, search)
    store = Store(selected_config.db_path)
    sources = args.source or [source for source in registry.sources()
                              if source != "dreamjob.ru"]
    unknown = [source for source in sources if source not in registry.sources()]
    if unknown:
        raise ValueError(f"unknown source(s): {', '.join(unknown)}")
    accounts = {
        source: resolve_source_account(selected_config, profile, source)
        for source in sources
    }
    requested_ids = set(_split_action_ids(args.id))
    package = _approved_package(
        store, args.track, sources, accounts,
        scan_id=args.scan, ids=requested_ids, limit=int(args.limit),
    )
    package_by_source: dict[str, list[dict[str, Any]]] = {}
    for row in package:
        package_by_source.setdefault(str(row.get("source") or ""), []).append(row)
    if args.dry_run:
        plans = {}
        for source in sources:
            from .multisource import queue_plan
            package_ids = {
                str(row.get("id") or "") for row in package_by_source.get(source, [])
            }
            plan = queue_plan(
                store, accounts[source], args.track, source,
                max(1, len(package_ids) or int(args.limit)),
                scan_id=args.scan,
                vacancy_ids=package_ids,
                verified_driver=source in {
                    "career.habr.com", "getmatch.ru", "geekjob.ru", "yandex.ru/jobs",
                },
            )
            plans[source] = plan
        result = {
            "mode": "dry_run", "track": args.track, "scan": args.scan or "",
            "excluded_ids": [
                {"id": vacancy_id, "reason": "not in approved package for the selected track, source and scan, or beyond limit"}
                for vacancy_id in sorted(requested_ids - {str(row.get("id") or "") for row in package})
            ],
            "package_count": len(package), "sources": {
                source: {
                    "package": [
                        {"id": row.get("id"), "name": row.get("name"),
                         "resume": row.get("resume"), "score": row.get("score")}
                        for row in package_by_source.get(source, [])
                    ],
                    "planned": plan.get("planned_count", 0),
                    "blocked": plan.get("blocked", []),
                    "planned_rows": plan.get("planned", []),
                }
                for source, plan in plans.items()
            },
        }
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(f"apply dry-run: package={len(package)} scan={args.scan or 'approved queue'}")
            for source, info in result["sources"].items():
                print(f"  {source}: package={len(info['package'])} planned={info['planned']} "
                      f"blocked={len(info['blocked'])}")
                for row in info["blocked"][:10]:
                    print(f"    BLOCKED {row.get('id')}: {row.get('reason')}")
        return 0
    if profile.get("reviewed") is not True:
        raise ValueError("live sends require reviewed = true in the selected private profile")
    policy = selected_config.load_policy()
    if policy.get("live_apply") is not True:
        raise ValueError("operating policy does not grant live_apply")
    if not package:
        print("apply: approved package is empty for this scan/IDs", file=sys.stderr)
        return 2
    summaries: dict[str, Any] = {}
    run_ids: dict[str, str] = {}
    overall = {"confirmed": 0, "already_applied": 0, "unknown": 0,
               "needs_manual": 0, "failed_before_submit": 0, "skipped": 0}
    for source in sources:
        rows = package_by_source.get(source, [])
        if not rows:
            summaries[source] = {"status": "empty", **{key: 0 for key in overall}}
            continue
        try:
            if source == "hh.ru":
                from .campaigns import write_approved_input

                account = accounts[source]
                sync = store.latest_sync(account)
                max_age_hours = max(1, int((profile.get("apply") or {}).get(
                    "sync_max_age_hours", 24,
                )))
                fresh = False
                if sync and sync.get("status") == "ok":
                    try:
                        fetched_at = datetime.fromisoformat(str(sync["created_at"]))
                        if fetched_at.tzinfo is None:
                            fetched_at = fetched_at.replace(tzinfo=UTC)
                        fresh = (datetime.now(UTC) - fetched_at.astimezone(UTC)
                                 <= timedelta(hours=max_age_hours))
                    except (KeyError, ValueError):
                        fresh = False
                if not fresh:
                    summaries[source] = {
                        "status": "blocked_stale_sync",
                        "reason": f"run `applypilot sync --track {args.track}` "
                                  f"successfully first (max age {max_age_hours}h)",
                        **{key: 0 for key in overall},
                    }
                    continue
                permitted = _permitted_hh_resumes(
                    profile, str(track_info.get("resume") or ""),
                )
                mismatches = [
                    str(row.get("id")) for row in rows
                    if str(row.get("resume") or "").strip() not in permitted
                ]
                if not permitted or mismatches:
                    summaries[source] = {
                        "status": "blocked_resume",
                        "reason": f"resume mismatch; allowed {sorted(permitted)}; "
                                  f"IDs {mismatches}",
                        **{key: 0 for key in overall},
                    }
                    continue
                input_path, selected = write_approved_input(
                    selected_config, args.track, account, 100,
                    vacancy_ids={str(row.get("id") or "") for row in rows},
                    scan_id=args.scan,
                )
                if input_path is None or not selected:
                    summaries[source] = {"status": "empty", **{key: 0 for key in overall}}
                    continue
                run_id = uuid.uuid4().hex
                run_ids[source] = run_id
                if args.scan:
                    store.execution_run(args.scan, run_id, source, args.track)
                code = _run_apply(
                    selected_config, store, selected, run_id, account,
                    input_path, len(selected), args.target_success,
                    headless_override=(True if args.headless else
                                       (False if args.visible else None)),
                    search_override=search,
                )
                run_summary = store.run_summary(run_id) or {}
                counts = run_summary.get("counts") or {}
                mapped = {
                    "confirmed": int(counts.get("success", 0)),
                    "already_applied": int(counts.get("already_applied", 0)),
                    "unknown": int(counts.get("unknown", 0)),
                    "needs_manual": int(counts.get("needs_manual", 0)),
                    "failed_before_submit": int(counts.get("failed_before_submit", 0)),
                    "skipped": sum(int(counts.get(key, 0)) for key in (
                        "skipped", "prepared",
                    )),
                }
                summaries[source] = {
                    "status": "completed" if code == 0 else f"exit_{code}",
                    "run_id": run_id, "selected": len(selected), **mapped,
                    "stop_reason": (run_summary.get("run") or {}).get("stop_reason", ""),
                }
            else:
                cmd = [
                    "--data-dir", str(selected_config.data_dir),
                    "--profile", str(selected_config.profile_path),
                    "--search", str(selected_config.search_path),
                    "sources", "dispatch-apply", "--track", args.track,
                    "--source", source, "--limit", str(max(1, len(rows))),
                    "--allow-live", "--json",
                ]
                if args.scan:
                    cmd.extend(("--scan", args.scan, "--execution-id", args.scan))
                for row in rows:
                    cmd.extend(("--id", str(row.get("id") or "")))
                if args.visible:
                    cmd.append("--visible")
                if source == "career.habr.com":
                    cmd.extend(("--enable-habr", "--habr-min-interval", "2.0"))
                elif source == "getmatch.ru":
                    cmd.extend(("--enable-getmatch", "--getmatch-min-interval", "2.0"))
                elif source == "geekjob.ru":
                    cmd.extend(("--enable-geekjob", "--geekjob-min-interval", "2.0"))
                elif source == "yandex.ru/jobs":
                    cmd.extend(("--enable-yandex", "--yandex-min-interval", "2.0"))
                capture = io.StringIO()
                previous_telegram_live = os.environ.get("APPLYPILOT_TELEGRAM_LIVE")
                if source == "getmatch.ru":
                    os.environ["APPLYPILOT_TELEGRAM_LIVE"] = "1"
                try:
                    with redirect_stdout(capture):
                        code = main(cmd)
                finally:
                    if source == "getmatch.ru":
                        if previous_telegram_live is None:
                            os.environ.pop("APPLYPILOT_TELEGRAM_LIVE", None)
                        else:
                            os.environ["APPLYPILOT_TELEGRAM_LIVE"] = previous_telegram_live
                try:
                    dispatch_result = json.loads(capture.getvalue())
                except json.JSONDecodeError:
                    dispatch_result = {"status": "non_json", "output": capture.getvalue()[-2000:]}
                mapped = _dispatch_status_counts(dispatch_result.get("summary") or {})
                summaries[source] = {
                    "status": dispatch_result.get("mode", "unknown"),
                    "exit_code": code, **mapped,
                    "executed": int(dispatch_result.get("executed", 0) or 0),
                    "send_attempts": int(dispatch_result.get("send_attempts", 0) or 0),
                    "problems": [
                        {"id": row.get("id"), "status": row.get("status"),
                         "reason": row.get("reason", row.get("note", ""))}
                        for row in dispatch_result.get("results", [])
                        if row.get("status") not in {"success", "already_applied"}
                    ][:20],
                }
        except Exception as exc:  # noqa: BLE001 - one source must not stop the rest
            summaries[source] = {
                "status": "source_error", "reason": f"{type(exc).__name__}: {str(exc)[:300]}",
                **{key: 0 for key in overall},
            }
        for key in overall:
            overall[key] += int(summaries[source].get(key, 0) or 0)
    result = {
        "mode": "live", "track": args.track, "scan": args.scan or "",
        "limit": int(args.limit), "package_count": len(package),
        "requested_ids": sorted(requested_ids), "sources": summaries,
        "counts": overall, "run_ids": run_ids,
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"apply: package={len(package)} scan={args.scan or 'approved queue'} "
              f"confirmed={overall['confirmed']} unknown={overall['unknown']} "
              f"needs_manual={overall['needs_manual']} "
              f"failed={overall['failed_before_submit']}")
        for source, info in summaries.items():
            print(f"  {source}: {info.get('status')} {info}")
    return 0 if overall["confirmed"] or all(
        info.get("status") == "empty" for info in summaries.values()
    ) else 2


def _run_status(config: AppConfig, args: argparse.Namespace) -> int:
    from collections import Counter

    from .multisource import resolve_source_account
    from .providers import default_registry

    track = args.track or _default_track(config)
    selected_config, _track_info = _track_config(
        config, track, profile_override=bool(args.profile),
        search_override=bool(args.search),
    )
    profile = _profile(selected_config, effective_search(selected_config.load_search()))
    store = Store(selected_config.db_path)
    registry = default_registry()
    sources = args.source or [source for source in registry.sources() if source != "dreamjob.ru"]
    response: dict[str, Any] = {"track": track, "scan": args.scan or "", "sources": {}}
    scan_counts: dict[str, dict[str, int]] = {}
    if args.scan:
        execution = store.execution(args.scan)
        scan_counts = store.execution_counts(args.scan) if execution else {}
        response["scan_status"] = {
            "status": execution.get("status") if execution else "missing",
            "reason": execution.get("reason") if execution else "",
            "progress": execution.get("progress") if execution else {},
            "confirmed": scan_counts,
        }
    for source in sources:
        account = resolve_source_account(selected_config, profile, source)
        rows = store.list_campaign_vacancies(
            account, track, "all", 5000, source=source, scan_id=args.scan,
        )
        app_states = Counter(str(row.get("application_state") or "NOT_STARTED") for row in rows)
        decisions = Counter(str(row.get("decision") or "UNDECIDED") for row in rows)
        inbox = store.latest_sync(account, "hh.ru/messages" if source == "hh.ru" else source)
        response["sources"][source] = {
            "account": account,
            "total": len(rows),
            "approved": sum(row.get("review_state") == "APPROVED" for row in rows),
            "ready": sum(
                row.get("review_state") == "APPROVED"
                and str(row.get("decision") or "").upper() == "APPLY"
                and str(row.get("application_state") or "") == "READY_TO_APPLY"
                for row in rows
            ),
            "review": sum(str(row.get("decision") or "").upper() == "REVIEW" for row in rows),
            "decisions": dict(decisions),
            "application_states": dict(app_states),
            "confirmed": int(app_states.get("APPLIED_CONFIRMED", 0)
                             + app_states.get("ALREADY_APPLIED", 0)),
            "scan_confirmed": int((scan_counts.get(source) or {}).get("success", 0)),
            "scan_unknown": int((scan_counts.get(source) or {}).get("unknown", 0)),
            "unknown": int(app_states.get("UNKNOWN", 0)),
            "needs_manual": sum(int(app_states.get(key, 0)) for key in (
                "NEEDS_MANUAL", "NEEDS_FORM", "NEEDS_LETTER",
            )),
            "inbox": {
                "status": (inbox or {}).get("status", "not_checked"),
                "checked_at": (inbox or {}).get("created_at", ""),
                "coverage": ("official HH read-only API; browser check may be needed"
                             if source == "hh.ru" else
                             "SQLite application history; incoming chats are not automated"),
            },
        }
    if args.json:
        print(json.dumps(response, ensure_ascii=False, indent=2))
    else:
        print(f"status: track={track} scan={args.scan or 'all queue'}")
        if args.scan:
            scan = response["scan_status"]
            print(f"  scan: {scan['status']} · {scan['reason']}")
        for source, info in response["sources"].items():
            print(
                f"  {source}: total={info['total']} approved={info['approved']} "
                f"ready={info['ready']} review={info['review']} "
                f"confirmed={info['confirmed']} unknown={info['unknown']} "
                f"scan_confirmed={info.get('scan_confirmed', 0)} "
                f"scan_unknown={info.get('scan_unknown', 0)} "
                f"manual={info['needs_manual']} inbox={info['inbox']['status']}"
            )
    return 0


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    args = build_parser().parse_args(raw_argv)
    # ``go`` has a documented default window, but a resume without an
    # explicit --days must keep the campaign's saved window.
    args._days_explicit = any(
        token == "--days" or token.startswith("--days=") for token in raw_argv
    )
    config = _config(args)

    if args.command == "maintenance":
        from .maintenance import run_maintenance

        report = run_maintenance(config, days=args.days, dry_run=args.dry_run)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1 if report.get("error") else 0
    if args.command == "cycle":
        from .daily_run import run_cycle

        # Nested stages must see the same data dir, profile and search.
        scope = [item for flag, value in (
            ("--data-dir", args.data_dir), ("--profile", args.profile), ("--search", args.search),
        ) if value for item in (flag, value)]
        return run_cycle(config, args, lambda argv: main([*scope, *argv]))
    if args.command == "go":
        try:
            from .execution import run_go

            return run_go(config, args, main)
        except (ConfigError, ValueError, OSError) as exc:
            print(f"go: error ({str(exc)[:240]})", file=sys.stderr)
            return 2

    if args.command == "doctor":
        from .doctor import run_doctor

        info_stream = sys.stderr if args.json else sys.stdout
        print(f"root: {config.root}", file=info_stream)
        print(f"data: {config.data_dir}", file=info_stream)
        print(f"profile: {'present' if config.profile_path.exists() else 'missing'}",
              file=info_stream)
        print("playwright: lazy (install optional browser extra)", file=info_stream)
        db_path = Path(args.db) if args.db else config.db_path
        save_path = Path(args.save) if args.save else None
        return run_doctor(
            db_path,
            as_json=bool(args.json),
            save_path=save_path,
            online=bool(args.online),
        )

    if args.command == "recalculate":
        try:
            return _run_recalculate(config, args)
        except (ConfigError, ValueError, OSError) as exc:
            print(f"recalculate: error ({str(exc)[:240]})", file=sys.stderr)
            return 2
        except Exception as exc:  # noqa: BLE001 - CLI reports the exact failure type
            print(f"recalculate: error ({type(exc).__name__}: {str(exc)[:240]})",
                  file=sys.stderr)
            return 3

    if args.command == "admin":
        # Сохраняем CLI/headless-путь независимым от необязательной веб-панели.
        from .admin import serve as admin_serve

        try:
            admin_serve(config, host=args.host, port=args.port, open_browser=args.open)
        except (ConfigError, ValueError) as exc:
            print(f"admin: {exc}", file=sys.stderr)
            return 2
        return 0

    session_path = config.data_dir / "hh_session.json"
    if args.command == "login":
        login(session_path, data_dir=config.data_dir, profile=config.load_profile())
        print(f"saved: {session_path}")
        return 0
    if args.command == "session":
        from .session import check_session
        result = check_session(session_path, data_dir=config.data_dir,
                               profile=config.load_profile())
        print(f"session: {result.status} ({result.detail})")
        return 0 if result.status in {"confirmed", "valid-format"} else 1
    if args.command == "status":
        try:
            return _run_status(config, args)
        except (ConfigError, ValueError, OSError) as exc:
            print(f"status: error ({str(exc)[:240]})", file=sys.stderr)
            return 2
    if args.command == "scan" and args.track:
        try:
            return _run_unified_scan(config, args)
        except (ConfigError, ValueError, OSError) as exc:
            print(f"scan: error ({str(exc)[:240]})", file=sys.stderr)
            return 2
        except Exception as exc:  # noqa: BLE001 - CLI reports the exact failure type
            print(f"scan: error ({type(exc).__name__}: {str(exc)[:240]})", file=sys.stderr)
            return 3
    if args.command == "review" and not args.input:
        try:
            return _run_review(config, args)
        except (ConfigError, ValueError, OSError) as exc:
            print(f"review: error ({str(exc)[:240]})", file=sys.stderr)
            return 2
        except Exception as exc:  # noqa: BLE001
            print(f"review: error ({type(exc).__name__}: {str(exc)[:240]})", file=sys.stderr)
            return 3
    if args.command == "apply" and args.track and not args.input:
        try:
            return _run_apply_package(config, args)
        except (ConfigError, ValueError, OSError) as exc:
            print(f"apply: error ({str(exc)[:240]})", file=sys.stderr)
            return 2
        except Exception as exc:  # noqa: BLE001
            print(f"apply: error ({type(exc).__name__}: {str(exc)[:240]})", file=sys.stderr)
            return 3
    if args.command == "sources":
        from .multisource import queue_plan, scan_sources, source_status
        from .providers import default_registry

        registry = default_registry()
        if args.sources_action == "list":
            rows = registry.catalogue()
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            else:
                for row in rows:
                    caps = row["capabilities"]
                    enabled = "scan" if caps["discover"] else "read-only"
                    print(f"{row['source']} · {row['label']} · {enabled} · "
                          f"login={'yes' if caps['login'] else 'no'} · "
                          f"apply={caps['apply_status']}")
            return 0
        if args.sources_action == "status":
            selected_config, _track_info = _track_config(
                config, args.track, profile_override=bool(args.profile),
                search_override=bool(args.search),
            )
            search = effective_search(selected_config.load_search())
            result = source_status(selected_config, args.track, None, registry=registry)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(f"sources: track={args.track}; account={result['account']}")
                for row in result["sources"]:
                    print(f"  {row['source']}: account={row['account']} queue={row['queue']} "
                          f"reviewable={row.get('reviewable', 0)} approved={row['approved']} "
                          f"apply={row['capabilities']['apply_status']}")
            return 0
        if args.sources_action == "inbox-status":
            from collections import Counter

            from .multisource import resolve_source_account

            selected_config, _track_info = _track_config(
                config, args.track, profile_override=bool(args.profile),
                search_override=bool(args.search),
            )
            profile = _profile(selected_config, effective_search(selected_config.load_search()))
            store = Store(selected_config.db_path)
            sources = args.source or list(registry.sources())
            rows = []
            for source in sources:
                account = resolve_source_account(selected_config, profile, source)
                if source == "hh.ru":
                    messages_sync = store.latest_sync(account, "hh.ru/messages")
                    status_sync = store.latest_sync(account, "hh.ru")
                    messages = store.inbox_messages(account)
                    incoming = [m for m in messages
                                if str(m.get("sender_type") or "") in {"recruiter", "bot"}]
                    negotiations = store.negotiation_details(account)
                    rows.append({
                        "source": source,
                        "account": account,
                        "checked": bool(messages_sync and messages_sync.get("status") in {"ok", "partial"}),
                        "checked_at": messages_sync.get("created_at") if messages_sync else "",
                        "status": messages_sync.get("status") if messages_sync else "not_checked",
                        "coverage": "official HH read-only API; one bounded page/chat window",
                        "stored_incoming": len(incoming),
                        "read_state_verified": False,
                        "negotiation_statuses": dict(Counter(
                            str(row.get("status") or "unknown") for row in negotiations.values()
                        )),
                        "negotiations_sync": status_sync,
                    })
                else:
                    attempts = store.source_attempts(account, source, 500)
                    rows.append({
                        "source": source,
                        "account": account,
                        "checked": False,
                        "checked_at": "",
                        "status": "not_checked",
                        "coverage": ("application history in SQLite is readable; "
                                     "incoming chats require an authorized browser check"),
                        "stored_attempts": len(attempts),
                        "attempt_statuses": dict(Counter(
                            str(row.get("status") or "unknown") for row in attempts
                        )),
                        "latest_attempt_at": max(
                            (str(row.get("updated_at") or "") for row in attempts), default="",
                        ),
                    })
            result = {"track": args.track, "sources": rows}
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                for row in rows:
                    print(
                        f"{row['source']}: checked={row['checked']} status={row['status']} "
                        f"at={row['checked_at'] or '—'} · {row['coverage']}"
                    )
                    if row["source"] == "hh.ru":
                        print(f"  incoming_stored={row['stored_incoming']} "
                              f"unread_verified=false negotiations={row['negotiation_statuses']}")
                    else:
                        print(f"  attempts={row['stored_attempts']} "
                              f"statuses={row['attempt_statuses']}")
            return 0
        if args.sources_action in {"login", "check"}:
            from .multisource import resolve_source_account
            from .provider_sessions import ProviderSessionManager
            selected_config, _track_info = _track_config(
                config, args.track if getattr(args, "track", None) else _default_track(config),
                profile_override=bool(args.profile), search_override=bool(args.search),
            )
            profile = _profile(selected_config, effective_search(selected_config.load_search()))
            account = args.account or resolve_source_account(selected_config, profile, args.source)
            manager = ProviderSessionManager(config.data_dir / "providers")
            if args.sources_action == "login":
                result = manager.login(
                    args.source, account,
                    wait_seconds=args.wait_seconds,
                    interactive=not args.no_interactive,
                )
            else:
                result = manager.check(args.source, account)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(f"{args.source}/{account}: {result.get('status')} — {result.get('detail','')}")
            return 0 if result.get("status") in {"confirmed", "valid-format", "saved"} else 1
        if args.sources_action == "geekjob-pilot":
            from .geekjob_apply import apply_geekjob_page
            from .geekjob_apply import vacancy_id as geekjob_vacancy_id
            from .multisource import resolve_source_account
            from .provider_sessions import ProviderSessionManager, _exclusive_profile_lock

            selected_config, _ = _track_config(
                config, args.track, profile_override=bool(args.profile),
                search_override=bool(args.search),
            )
            source = "geekjob.ru"
            profile = _profile(
                selected_config, effective_search(selected_config.load_search()),
            )
            limits = application_limits(profile, "geekjob.ru")
            per_run = limits["per_run"]
            per_day = limits["per_day"]
            account = resolve_source_account(selected_config, profile, source)
            store = Store(selected_config.db_path)
            rows = [x for x in store.list_campaign_vacancies(
                account, args.track, "all", 5000, source=source,
            ) if str(x.get("id")) == str(args.id)]
            if len(rows) != 1 or geekjob_vacancy_id(str(rows[0].get("url") or "")) != str(args.id):
                print("geekjob-pilot: exact canonical job not found", file=sys.stderr)
                return 2
            row = rows[0]
            def output(obj: dict[str, Any]) -> None:
                if args.json:
                    print(json.dumps(obj, ensure_ascii=False, indent=2))
                else:
                    print(f"GeekJob {args.id}: {obj['status']} {obj.get('note','')}")

            if not args.allow_live:
                output({"mode": "dry_run", "submitted": False, "id": args.id,
                        "status": "requires_explicit_live_optin",
                        "name": row["name"], "review_state": row["review_state"],
                        "application_state": row["application_state"]})
                return 0
            if str(args.id) != args.confirm_id:
                print("geekjob-pilot: --confirm-id must exactly match --id", file=sys.stderr)
                return 2
            if (row.get("review_state") != "APPROVED"
                    or row.get("application_state") != "READY_TO_APPLY"
                    or row.get("score_decision") != "pass"
                    or row.get("filter_status") == "reject"):
                print("geekjob-pilot: vacancy is not approved / ready / eligible", file=sys.stderr)
                return 2
            letter_root = (selected_config.data_dir / "providers" / "geekjob" / account)
            expected = letter_root / "letters" / f"{args.id}.txt"
            letter_path = Path(args.letter_file or "").resolve() if args.letter_file else expected
            if (letter_path != expected.resolve() or letter_path.is_symlink()
                    or not letter_path.is_file()):
                print("geekjob-pilot: exact private per-vacancy letter missing", file=sys.stderr)
                return 2
            letter = letter_path.read_text(encoding="utf-8")
            if not 50 <= len(letter.strip()) <= 2500:
                print("geekjob-pilot: cover letter length must be 50..2500", file=sys.stderr)
                return 2
            manager = ProviderSessionManager(selected_config.data_dir / "providers")
            session_check = manager.check(source, account)
            if session_check.get("status") != "confirmed":
                print("geekjob-pilot: account login not confirmed", file=sys.stderr)
                return 2
            run_id = f"geekjob-pilot-{uuid.uuid4().hex[:12]}"
            channel = str(row.get("channel_key") or f"{source}:{args.id}")
            reserved, reason = store.reserve_source_application(
                account, source, str(args.id), args.track, channel, run_id,
                per_run=per_run, per_day=per_day,
            )
            if not reserved:
                output({"status": "channel_conflict", "id": args.id, "note": reason})
                return 2
            if not store.record_source_application(
                account, source, str(args.id), args.track, channel, "submitting",
                note="One explicitly authorized GeekJob test", run_id=run_id,
            ):
                output({"status": "ledger_rejected", "id": args.id})
                return 2
            from playwright.sync_api import sync_playwright

            browser_dir = manager.profile_dir(source, account)
            try:
                with _exclusive_profile_lock(browser_dir.parent), sync_playwright() as pw:
                    context = manager._context_factory(pw, browser_dir, not args.visible)
                    try:
                        page = context.new_page()
                        try:
                            outcome = apply_geekjob_page(page, row, letter)
                        finally:
                            page.close()
                    finally:
                        context.close()
            except Exception as exc:  # noqa: BLE001 - after reservation outcome is uncertain
                from .dispatch import ApplyOutcome
                outcome = ApplyOutcome("unknown", f"pilot runtime exception: {type(exc).__name__}")
            status = outcome.status if outcome.status in {
                "success", "unknown", "needs_manual", "already_applied", "failed_before_submit"
            } else "unknown"
            note = outcome.note
            if outcome.receipt:
                note += f" | receipt={dict(outcome.receipt)}"
            recorded = store.record_source_application(
                account, source, str(args.id), args.track, channel, status,
                note=note[:500], run_id=run_id, mode="run",
            )
            output({"id": args.id, "mode": "single_live_pilot", "status": status,
                    "recorded": bool(recorded), "note": outcome.note,
                    "receipt": dict(outcome.receipt) if status == "success" else {}})
            return 0 if recorded and status in {"success", "already_applied"} else 2
        if args.sources_action == "form-audit":
            if args.source not in {"career.habr.com", "geekjob.ru", "yandex.ru/jobs"}:
                print("form-audit: this source has no verified read-only form inspector", file=sys.stderr)
                return 2
            if not 1 <= args.limit <= 100 or not 0 <= args.delay_seconds <= 20:
                print("form-audit: limit must be 1..100 and delay 0..20 seconds", file=sys.stderr)
                return 2
            from .geekjob_apply import inspect_geekjob_page
            from .habr_apply import inspect_habr_page
            from .multisource import resolve_source_account
            from .provider_sessions import ProviderSessionManager, _exclusive_profile_lock
            from .yandex_apply import inspect_yandex_page, is_survey_read_request

            selected_config, _ = _track_config(
                config, args.track, profile_override=bool(args.profile),
                search_override=bool(args.search),
            )
            profile = _profile(
                selected_config, effective_search(selected_config.load_search()),
            )
            account = resolve_source_account(
                selected_config, profile, args.source,
            )
            manager = ProviderSessionManager(selected_config.data_dir / "providers")
            auth = manager.check(args.source, account)
            if auth.get("status") != "confirmed":
                print(
                    f"form-audit: {args.source} session is not confirmed; run sources login/check",
                    file=sys.stderr,
                )
                return 2
            rows = Store(selected_config.db_path).list_campaign_vacancies(
                account, args.track, args.view, args.limit, source=args.source,
            )
            from playwright.sync_api import sync_playwright

            results: list[dict[str, Any]] = []
            profile_dir = manager.profile_dir(args.source, account)
            with _exclusive_profile_lock(profile_dir.parent), sync_playwright() as playwright:
                context = manager._context_factory(playwright, profile_dir, True)
                try:
                    # Yandex Forms loads a questionnaire using POST getSurvey;
                    # this is an explicitly read-only endpoint. Every other
                    # mutating request, including any submit, stays denied.
                    context.route(
                        "**/*",
                        lambda route: (
                            route.continue_()
                            if (route.request.method.upper() in {"GET", "HEAD", "OPTIONS"}
                                or (args.source == "yandex.ru/jobs"
                                    and is_survey_read_request(route.request)))
                            else route.abort()
                        ),
                    )
                    for index, row in enumerate(rows):
                        if index and args.delay_seconds:
                            time.sleep(args.delay_seconds)
                        page = context.new_page()
                        try:
                            audit = {
                                "career.habr.com": inspect_habr_page,
                                "geekjob.ru": inspect_geekjob_page,
                                "yandex.ru/jobs": inspect_yandex_page,
                            }[args.source]
                            results.append(audit(page, row))
                        finally:
                            page.close()
                finally:
                    context.close()
            counts: dict[str, int] = {}
            for item in results:
                state = str(item["status"])
                counts[state] = counts.get(state, 0) + 1
            summary = {
                "mode": "read_only", "source": args.source, "track": args.track,
                "account": account, "view": args.view, "inspected": len(results),
                "counts": counts, "results": results, "submitted": False,
            }
            if args.json:
                print(json.dumps(summary, ensure_ascii=False, indent=2))
            else:
                print(f"{args.source} read-only form audit: {len(results)} vacancies; {counts}")
                for item in results:
                    print(f"  {item['id']} score={item['score']} status={item['status']}")
            return 0
        if args.sources_action == "scan":
            selected_config, _track_info = _track_config(
                config, args.track, profile_override=bool(args.profile),
                search_override=bool(args.search),
            )
            search = effective_search(selected_config.load_search())
            search["days"] = args.days
            profile = _profile(selected_config, search)
            sources = args.source or None
            result = scan_sources(
                selected_config, args.track, profile, search, sources=sources,
                pages=args.pages, request_budget=args.request_budget,
                details_limit=args.details_limit, limit=args.limit,
                until_complete=args.until_complete, resume=args.resume,
                max_passes=args.max_passes,
                fixture_dir=args.fixture_dir, telegram_hints=args.telegram_hints,
                registry=registry,
            )
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(f"multi-source scan: track={args.track}; sources={len(result['sources'])}; "
                      f"complete={not bool(result['partial_sources'])}; passes="
                      f"{sum(int(row.get('passes', 1)) for row in result['sources'])}")
                for row in result["sources"]:
                    print(f"  {row['source']}: {row['status']} · unique={row.get('items', 0)} · "
                          f"groups={row.get('groups', 1)} · passes={row.get('passes', 1)}")
                    for error in row.get("errors", [])[:4]:
                        print(f"    note: {error[:220]}")
            return 0 if not result["partial_sources"] else 2
        if args.sources_action == "approve":
            selected_config, _track_info = _track_config(
                config, args.track, profile_override=bool(args.profile),
                search_override=bool(args.search),
            )
            search = effective_search(selected_config.load_search())
            from .multisource import resolve_source_account
            account = resolve_source_account(
                selected_config, _profile(selected_config, search), args.source,
            )
            changed = Store(selected_config.db_path).set_review_state_batch(
                account, args.source, args.id, args.state, reason=args.reason, track=args.track,
            )
            print(f"sources: {changed} -> {args.state.upper()} ({args.source}, track={args.track})")
            return 0
        if args.sources_action == "plan":
            selected_config, _track_info = _track_config(
                config, args.track, profile_override=bool(args.profile),
                search_override=bool(args.search),
            )
            search = effective_search(selected_config.load_search())
            from .multisource import resolve_source_account
            account = resolve_source_account(
                selected_config, _profile(selected_config, search), args.source,
            )
            plan = queue_plan(Store(selected_config.db_path), account, args.track,
                              args.source, args.limit, registry=registry)
            if args.json:
                print(json.dumps(plan, ensure_ascii=False, indent=2))
            else:
                print(f"source dry-run: {args.source}; planned={plan['planned_count']} "
                      f"blocked={plan['blocked_count']} · apply={plan['apply_status']}")
                for row in plan["planned"]:
                    print(f"  PLAN {row['id']} · {row['name']} — {row['company']} "
                          f"· next={row.get('next_action', 'send')}")
                for row in plan["blocked"]:
                    print(f"  BLOCKED {row['id']} · {row['reason']} "
                          f"· next={row.get('next_action', 'review')}")
            return 0
        if args.sources_action in {"dispatch-plan", "dispatch-apply"}:
            selected_config, _track_info = _track_config(
                config, args.track, profile_override=bool(args.profile),
                search_override=bool(args.search),
            )
            from .dispatch import dispatch_apply, dispatch_plan
            from .multisource import resolve_source_account

            profile = _profile(selected_config, effective_search(selected_config.load_search()))
            selected = args.source or [row["source"] for row in registry.catalogue()]
            accounts = {
                source: resolve_source_account(selected_config, profile, source)
                for source in selected
            }
            source_limits = {
                source: application_limits(profile, source)
                for source in selected
            }
            store = Store(selected_config.db_path)
            if args.sources_action == "dispatch-plan":
                result = dispatch_plan(
                    store, "default", args.track, selected, args.limit,
                    accounts=accounts, registry=registry,
                )
            else:
                if args.allow_live and profile.get("reviewed") is not True:
                    print("dispatch: live sends require reviewed = true in the selected private profile",
                          file=sys.stderr)
                    return 2
                if (args.enable_habr or args.enable_getmatch or args.enable_geekjob
                        or args.enable_yandex) and not args.allow_live:
                    print("dispatch: source drivers require --allow-live",
                          file=sys.stderr)
                    return 2
                if not 0 <= args.habr_min_interval <= 30:
                    print("dispatch: --habr-min-interval must be 0..30", file=sys.stderr)
                    return 2
                if not 0 <= args.getmatch_min_interval <= 30:
                    print("dispatch: --getmatch-min-interval must be 0..30", file=sys.stderr)
                    return 2
                if not 0 <= args.geekjob_min_interval <= 30:
                    print("dispatch: --geekjob-min-interval must be 0..30", file=sys.stderr)
                    return 2
                if not 0 <= args.yandex_min_interval <= 30:
                    print("dispatch: --yandex-min-interval must be 0..30", file=sys.stderr)
                    return 2
                drivers: dict[str, Any] = {}
                with ExitStack() as cleanup:
                    if args.allow_live and args.enable_habr and "career.habr.com" in selected:
                        try:
                            from .habr_apply import HabrPageDriver
                            from .provider_sessions import (
                                ProviderSessionManager,
                                _exclusive_profile_lock,
                            )

                            manager = ProviderSessionManager(selected_config.data_dir / "providers")
                            habr_account = accounts["career.habr.com"]
                            auth = manager.check("career.habr.com", habr_account)
                            if auth.get("status") == "confirmed":
                                from playwright.sync_api import sync_playwright

                                profile_dir = manager.profile_dir("career.habr.com", habr_account)
                                cleanup.enter_context(_exclusive_profile_lock(profile_dir.parent))
                                playwright = cleanup.enter_context(sync_playwright())
                                context = manager._context_factory(playwright, profile_dir, not args.visible)
                                cleanup.callback(context.close)
                                drivers["career.habr.com"] = HabrPageDriver(
                                    context.new_page, min_interval_seconds=args.habr_min_interval,
                                )
                            else:
                                print(
                                    f"Habr driver unavailable: login={auth.get('status', 'unknown')}; "
                                    "run sources login/check first",
                                    file=sys.stderr,
                                )
                        except Exception as exc:  # noqa: BLE001 - isolate one source setup failure
                            print(
                                f"Habr driver initialization failed: {type(exc).__name__}: {str(exc)[:160]}",
                                file=sys.stderr,
                            )
                    if args.allow_live and args.enable_getmatch and "getmatch.ru" in selected:
                        try:
                            from .getmatch_web import GetmatchHybridDriver
                            from .provider_sessions import (
                                ProviderSessionManager,
                                _exclusive_profile_lock,
                            )
                            from .telegram_client import TelegramAccount

                            source_account = accounts["getmatch.ru"]
                            telegram_account = "getmatch-primary"
                            auth = TelegramAccount(config.root, telegram_account).status()
                            page_factory = None
                            manager = ProviderSessionManager(selected_config.data_dir / "providers")
                            web_auth = manager.check("getmatch.ru", source_account)
                            if web_auth.get("status") == "confirmed":
                                from playwright.sync_api import sync_playwright

                                profile_dir = manager.profile_dir("getmatch.ru", source_account)
                                cleanup.enter_context(_exclusive_profile_lock(profile_dir.parent))
                                playwright = cleanup.enter_context(sync_playwright())
                                context = manager._context_factory(
                                    playwright, profile_dir, not args.visible,
                                )
                                cleanup.callback(context.close)
                                page_factory = context.new_page
                            if auth.get("status") != "confirmed" and page_factory is None:
                                print(
                                    f"Getmatch driver unavailable: Telegram={auth.get('status', 'unknown')}, "
                                    f"web={web_auth.get('status', 'unknown')}",
                                    file=sys.stderr,
                                )
                            else:
                                def _getmatch_letter(row: dict[str, Any]) -> str:
                                    approved = str(row.get("approved_cover_letter") or "").strip()
                                    if approved:
                                        return approved
                                    try:
                                        return render_template(dict(row), profile)
                                    except (ConfigError, ValueError, KeyError):
                                        return ""

                                drivers["getmatch.ru"] = GetmatchHybridDriver(
                                    config.root, store, account=source_account,
                                    telegram_account=telegram_account, track=args.track,
                                    page_factory=page_factory, letter_factory=_getmatch_letter,
                                    min_interval_seconds=args.getmatch_min_interval,
                                )
                        except Exception as exc:  # noqa: BLE001 - isolate one source setup failure
                            print(
                                f"Getmatch driver initialization failed: {type(exc).__name__}: {str(exc)[:160]}",
                                file=sys.stderr,
                            )
                    if args.allow_live and args.enable_geekjob and "geekjob.ru" in selected:
                        try:
                            from .geekjob_apply import GeekJobPageDriver
                            from .provider_sessions import (
                                ProviderSessionManager,
                                _exclusive_profile_lock,
                            )

                            manager = ProviderSessionManager(selected_config.data_dir / "providers")
                            geekjob_account = accounts["geekjob.ru"]
                            auth = manager.check("geekjob.ru", geekjob_account)
                            if auth.get("status") == "confirmed":
                                from playwright.sync_api import sync_playwright

                                profile_dir = manager.profile_dir("geekjob.ru", geekjob_account)
                                cleanup.enter_context(_exclusive_profile_lock(profile_dir.parent))
                                playwright = cleanup.enter_context(sync_playwright())
                                context = manager._context_factory(
                                    playwright, profile_dir, not args.visible,
                                )
                                cleanup.callback(context.close)
                                def _geekjob_letter(row: Any) -> str:
                                    approved = str(row.get("approved_cover_letter") or "").strip()
                                    if approved:
                                        return approved
                                    try:
                                        return render_template(dict(row), profile)
                                    except (ConfigError, ValueError, KeyError):
                                        return ""

                                drivers["geekjob.ru"] = GeekJobPageDriver(
                                    context.new_page,
                                    selected_config.data_dir / "providers" / "geekjob"
                                    / geekjob_account / "letters",
                                    min_interval_seconds=args.geekjob_min_interval,
                                    letter_factory=_geekjob_letter,
                                )
                            else:
                                print(
                                    f"GeekJob driver unavailable: login={auth.get('status', 'unknown')}; "
                                    "run sources login/check first",
                                    file=sys.stderr,
                                )
                        except Exception as exc:  # noqa: BLE001 - isolate one source setup failure
                            print(
                                f"GeekJob driver initialization failed: {type(exc).__name__}: {str(exc)[:160]}",
                                file=sys.stderr,
                            )
                    if args.allow_live and args.enable_yandex and "yandex.ru/jobs" in selected:
                        try:
                            from .provider_sessions import (
                                ProviderSessionManager,
                                _exclusive_profile_lock,
                            )
                            from .yandex_apply import YandexPageDriver

                            manager = ProviderSessionManager(selected_config.data_dir / "providers")
                            yandex_account = accounts["yandex.ru/jobs"]
                            auth = manager.check("yandex.ru/jobs", yandex_account)
                            if auth.get("status") == "confirmed":
                                from playwright.sync_api import sync_playwright

                                profile_dir = manager.profile_dir("yandex.ru/jobs", yandex_account)
                                cleanup.enter_context(_exclusive_profile_lock(profile_dir.parent))
                                playwright = cleanup.enter_context(sync_playwright())
                                context = manager._context_factory(
                                    playwright, profile_dir, not args.visible,
                                )
                                cleanup.callback(context.close)

                                def _yandex_letter(row: dict[str, Any]) -> str:
                                    approved = str(row.get("approved_cover_letter") or "").strip()
                                    if approved:
                                        return approved
                                    try:
                                        return render_template(dict(row), profile)
                                    except (ConfigError, ValueError, KeyError):
                                        return ""

                                drivers["yandex.ru/jobs"] = YandexPageDriver(
                                    context.new_page, _yandex_letter,
                                    min_interval_seconds=args.yandex_min_interval,
                                )
                            else:
                                print(
                                    f"Yandex driver unavailable: login={auth.get('status', 'unknown')}; "
                                    "run sources login/check first",
                                    file=sys.stderr,
                                )
                        except Exception as exc:  # noqa: BLE001 - isolate one source setup failure
                            print(
                                f"Yandex driver initialization failed: {type(exc).__name__}: {str(exc)[:160]}",
                                file=sys.stderr,
                            )
                    dispatch_run_id = uuid.uuid4().hex
                    if args.execution_id:
                        for source in selected:
                            store.execution_run(args.execution_id, dispatch_run_id, source, args.track)
                    result = dispatch_apply(
                        store, "default", args.track, selected, args.limit, run_id=dispatch_run_id,
                        allow_live=bool(args.allow_live), drivers=drivers,
                        accounts=accounts, source_limits=source_limits, registry=registry,
                        scan_id=getattr(args, "scan", None),
                        vacancy_ids=(_split_action_ids(getattr(args, "id", [])) or None),
                    )
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(
                    f"dispatch {result['mode']}: sources={len(result['sources'])} "
                    f"planned={result['planned_count']} blocked={result['blocked_count']} "
                    f"executed={result.get('executed', 0)}"
                )
                for row in result["planned"]:
                    print(f"  PLAN {row['source']}:{row['id']} · {row['name']} — {row['company']}")
                for row in result["blocked"]:
                    print(f"  BLOCKED {row['source']}:{row['id']} · {row['reason']}")
                for row in result.get("results", []):
                    print(f"  RESULT {row['source']}:{row['id']} · {row['status']} · {row.get('reason', '')}")
            return 0
        if args.sources_action == "approve-batch":
            selected_config, _track_info = _track_config(
                config, args.track, profile_override=bool(args.profile),
                search_override=bool(args.search),
            )
            from .dispatch import approve_batch
            from .multisource import resolve_source_account

            profile = _profile(selected_config, effective_search(selected_config.load_search()))
            account = resolve_source_account(selected_config, profile, args.source)
            store = Store(selected_config.db_path)
            ids: list[str] = []
            for chunk in (args.id or []):
                ids.extend(value.strip() for value in chunk.split(",") if value.strip())
            if not ids and args.from_view:
                rows = store.list_campaign_vacancies(
                    account, args.track, args.from_view, args.limit, source=args.source,
                )
                ids = [str(row["id"]) for row in rows]
            result = approve_batch(
                store, account, args.track, args.source, ids,
                state=args.state, reason=args.reason,
            )
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(
                    f"approve-batch {result['source']}: requested={result['requested']} "
                    f"updated={result['updated']} state={result['state']}"
                )
            return 0
        if args.sources_action == "readiness":
            from .multisource import resolve_source_account
            from .readiness import CHANNELS, readiness_snapshot

            selected_config, _track_info = _track_config(
                config, args.track, profile_override=bool(args.profile),
                search_override=bool(args.search),
            )
            profile = selected_config.load_profile()
            accounts = {source: resolve_source_account(selected_config, profile, source)
                        for source in CHANNELS}
            result = readiness_snapshot(
                selected_config.db_path, args.track, accounts,
                max_sync_age_hours=max(1, int((profile.get("apply") or {}).get("sync_max_age_hours", 24))),
            )
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(f"readiness: {result['status']} (local only; session/preflight still required)")
                for row in result["sources"]:
                    print(f"{row['source']}: {row['channel']} · {row['queue']} · {', '.join(row['gates'])}")
            return 2 if result["status"] == "database_missing" else 0
        if args.sources_action == "accounts":
            selected_config, _track_info = _track_config(
                config, args.track, profile_override=bool(args.profile),
                search_override=bool(args.search),
            )
            from .multisource import resolve_source_account
            profile = _profile(selected_config, effective_search(selected_config.load_search()))
            rows = [
                {"source": row["source"], "label": row["label"],
                 "account": resolve_source_account(selected_config, profile, row["source"]),
                 "capabilities": row["capabilities"]}
                for row in registry.catalogue()
            ]
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            else:
                for row in rows:
                    print(f"{row['source']} -> {row['account']} · apply={row['capabilities']['apply_status']}")
            return 0
        if args.sources_action == "recover":
            store = Store(config.db_path)
            rows = store.recover_stale_source_reservations(
                max_age_seconds=args.max_age_seconds, account=args.account,
            )
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            else:
                print(f"recovered/quarantined: {len(rows)}")
                for row in rows:
                    print(f"  {row['source']}:{row['vacancy_id']} · {row['status']} · {row['run_id']}")
            return 0
        if args.sources_action == "reconcile":
            selected_config, _track_info = _track_config(
                config, args.track, profile_override=bool(args.profile),
                search_override=bool(args.search),
            )
            from .multisource import resolve_source_account
            profile = _profile(selected_config, effective_search(selected_config.load_search()))
            account = resolve_source_account(selected_config, profile, args.source)
            ok = Store(selected_config.db_path).reconcile_source_application(
                account, args.source, args.id, args.track, args.channel,
                args.evidence, note=args.note,
            )
            print(f"reconcile {args.source}:{args.id}: {'confirmed' if ok else 'rejected'}")
            return 0 if ok else 2
        if args.sources_action == "attempts":
            store = Store(config.db_path)
            if args.source:
                rows = store.source_attempts("default", args.source, args.limit)
            else:
                rows = []
                for source in registry.sources():
                    rows.extend(store.source_attempts("default", source, args.limit))
            rows.sort(key=lambda row: str(row.get("updated_at") or ""), reverse=True)
            if args.json:
                print(json.dumps(rows[:args.limit], ensure_ascii=False, indent=2))
            else:
                for row in rows[:args.limit]:
                    print(f"{row['updated_at']} {row['source']}:{row['vacancy_id']} "
                          f"{row['status']} {row.get('note','')}")
            return 0
        return 2
    if args.command == "run" and args.run_action == "bundle":
        from .bundles import compile_bundle
        from .campaigns import run_campaign

        if not 1 <= args.limit <= 100 or not 1 <= args.days <= 365:
            print("bundle: --limit must be 1-100 and --days 1-365", file=sys.stderr)
            return 2
        tracks = list(dict.fromkeys(args.track or ["ai", "backend", "ml"]))
        reports: dict[str, dict[str, Any]] = {}
        failures: dict[str, str] = {}
        account = ""
        for track in tracks:
            try:
                selected_config, track_info = _track_config(
                    config, track, profile_override=bool(args.profile),
                    search_override=bool(args.search),
                )
                if track == "ai" and args.wide_ai and not args.search:
                    broad = config.root / "private" / "config" / "search-ai-broad.toml"
                    if broad.is_file():
                        selected_config = replace(selected_config, search_path=broad.resolve())
                search = effective_search(selected_config.load_search())
                profile = _profile(selected_config, search)
                current_account = _account(profile)
                if account and current_account != account:
                    raise ValueError("all tracks must share the same HH account")
                account = current_account
                print(f"bundle: scanning {track}", flush=True)
                reports[track] = run_campaign(
                    selected_config, track, profile, search,
                    days=args.days, pages=args.pages,
                    request_budget=args.request_budget, details_limit=args.details_limit,
                    limit=args.limit, only_remote=args.remote,
                    salary_from=args.salary_from, salary_currency="RUR",
                    sort_mode=args.sort_mode, track_resume=str(track_info.get("resume") or ""),
                )
                print(f"bundle: {track} found={reports[track]['summary']['items']}"
                      f" queries={reports[track]['covered_query_count']}/{reports[track]['query_count']}"
                      f" cached={reports[track]['cached_descriptions']}"
                      f" fetched={reports[track]['detail_fetch_attempts']}"
                      f" status={reports[track]['status']}", flush=True)
            except (Exception, KeyboardInterrupt) as exc:
                if isinstance(exc, KeyboardInterrupt):
                    raise
                failures[track] = f"{type(exc).__name__}: {str(exc)[:180]}"
                print(f"bundle: {track} FAILED ({failures[track]})", file=sys.stderr, flush=True)
        if not reports:
            print("bundle: no tracks completed", file=sys.stderr)
            return 3
        result = compile_bundle(Store(config.db_path), account, reports, limit=args.limit)
        result["failed_tracks"] = failures
        result["created_utc"] = datetime.now(UTC).isoformat()
        output_dir = config.data_dir / "bundles"
        output_dir.mkdir(parents=True, exist_ok=True)
        output = output_dir / f"bundle-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}.json"
        output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"bundle: raw_rows={result['raw_rows_by_track']}"
              f" unique_raw={result['unique_raw_vacancies']}"
              f" new_to_sqlite={result['first_seen_sqlite_unique']}"
              f" new_since_previous={result['new_since_previous_unique']}"
              f" published_last24h={result['published_last_24h_unique']}")
        print(f"bundle: unique_candidates={result['unique_candidates']}"
              f" fit={result['fit_candidates']}"
              f" needs_enrichment={result['needs_enrichment_candidates']}"
              f" duplicates={result['duplicate_postings_suppressed']}"
              f" review={result['review_count']} failures={len(failures)}")
        print(f"bundle_report: {output}")
        for index, item in enumerate(result["items"][:20], 1):
            print(f"{index:>2}. [{item['track']}] {item['id']} score={item['score']}"
                  f" rank={item['review_rank']} {item['name'][:85]} · {item['company'][:32]}")
        print("No applications submitted. Use batch-set and queue apply after selecting good fits.")
        return 2 if failures else 0
    if args.command == "run" and args.run_action == "campaign":
        if args.until_exhausted or args.cycles > 1:
            return _run_campaign_cycles(config, args, raw_argv)
        if (args.source is not None or args.until_complete or args.resume or args.apply):
            if args.apply and not args.allow_live:
                print("campaign: --apply requires explicit --allow-live", file=sys.stderr)
                return 2
            if args.allow_live and not args.apply:
                print("campaign: --allow-live is meaningful only with --apply", file=sys.stderr)
                return 2
            try:
                selected_config, track_info = _track_config(
                    config, args.track, profile_override=bool(args.profile),
                    search_override=bool(args.search),
                )
                search = effective_search(selected_config.load_search(), args.preset)
                operating_policy = selected_config.load_policy()
                search["days"] = args.days
                if args.query:
                    if isinstance(search.get("groups"), list):
                        for group in search["groups"]:
                            if isinstance(group, dict):
                                group["queries"] = list(args.query)
                    else:
                        search["queries"] = list(args.query)
                if args.area:
                    search["areas"] = list(args.area)
                    for group in search.get("groups", []):
                        if isinstance(group, dict):
                            group["areas"] = list(args.area)
                if args.remote is not None:
                    search["only_remote"] = args.remote
                    for group in search.get("groups", []):
                        if isinstance(group, dict):
                            group["only_remote"] = args.remote
                if args.sort_mode is not None:
                    search["sort_mode"] = args.sort_mode
                if args.salary_from is not None or args.salary_currency:
                    salary = dict(search.get("salary") or {})
                    if args.salary_from is not None:
                        salary["from"] = args.salary_from
                    if args.salary_currency:
                        salary["currency"] = args.salary_currency
                    search["salary"] = salary
                    for group in search.get("groups", []):
                        if isinstance(group, dict):
                            group["salary"] = {**group.get("salary", {}), **salary}
                for flag, field in (("pages", "max_pages"), ("request_budget", "request_budget"),
                                    ("details_limit", "details_limit")):
                    value = getattr(args, flag, None)
                    if value is not None:
                        search[field] = value
                        for group in search.get("groups", []):
                            if isinstance(group, dict):
                                group[field] = value
                for group in search.get("groups", []):
                    if isinstance(group, dict):
                        group["days"] = args.days
                validate_search(search)
                origins = search_origins(selected_config.load_search(), args.preset)
                for flag, field in (("query", "queries"), ("area", "areas"),
                                    ("remote", "only_remote"), ("salary_from", "salary.from"),
                                    ("salary_currency", "salary.currency"), ("days", "days"),
                                    ("pages", "max_pages"), ("request_budget", "request_budget"),
                                    ("details_limit", "details_limit")):
                    if getattr(args, flag, None) is not None:
                        origins[field] = "cli"
                profile = _profile(selected_config, search)
                if not search.get("resume_key"):
                    profile["resume"] = str(track_info.get("resume") or profile.get("resume") or "")
                from .decision import sweep_track_decisions
                from .multisource import approve_scanned_fits, resolve_source_account, scan_sources
                from .providers import default_registry

                registry = default_registry()
                selected = list(dict.fromkeys(args.source or ["hh.ru"]))
                unknown_sources = [source for source in selected if source not in registry.sources()]
                if unknown_sources:
                    raise ValueError(f"unknown source(s): {', '.join(unknown_sources)}")
                if not 1 <= args.limit <= 100 or not 1 <= args.max_passes <= 100:
                    raise ValueError("limit must be 1..100 and max-passes must be 1..100")
                order = ["hh.ru", "career.habr.com", "getmatch.ru", "geekjob.ru",
                         "dreamjob.ru", "yandex.ru/jobs"]
                selected.sort(key=lambda value: order.index(value) if value in order else len(order))
                store = Store(selected_config.db_path)
                stops: dict[str, str] = {}
                hh_sync_ok = False
                telegram_sync: dict[str, Any] = {"status": "not_selected"}
                if "getmatch.ru" in selected:
                    from .getmatch_receipts import reconcile_getmatch_receipts
                    from .telegram_client import TelegramAccount

                    telegram_account = "getmatch-primary"
                    telegram = TelegramAccount(selected_config.root, telegram_account)
                    telegram_sync = {"session": telegram.status()}
                    try:
                        if telegram_sync["session"].get("status") == "confirmed":
                            telegram_sync["history"] = telegram.sync(store, 1000)
                            ledger_account = resolve_source_account(
                                selected_config, profile, "getmatch.ru",
                            )
                            telegram_sync["receipts_before_scan"] = reconcile_getmatch_receipts(
                                store, telegram_account,
                                ledger_account=ledger_account, track=args.track, limit=1000,
                            )
                        else:
                            telegram_sync["history"] = {
                                "status": "not_synced",
                                "reason": "Telegram session is not confirmed; sitemap scan remains available",
                            }
                    except Exception as exc:  # noqa: BLE001 - isolate Telegram from other sources
                        telegram_sync["history"] = {
                            "status": "error",
                            "reason": f"{type(exc).__name__}: {str(exc)[:180]}",
                        }
                if args.apply and "hh.ru" in selected:
                    from .negotiations import SyncError, sync_statuses

                    session_path = selected_config.data_dir / "hh_session.json"
                    valid, detail = validate_state(session_path)
                    if not valid:
                        stops["hh.ru"] = f"sync blocked: {detail}"
                    else:
                        try:
                            with store.run_lock():
                                store.recover_interrupted_runs(_account(profile))
                                sync_statuses(session_path, store, account=_account(profile))
                                store.reconcile_unknowns_from_negotiations(_account(profile))
                            hh_sync_ok = bool((store.latest_sync(_account(profile)) or {}).get("status") == "ok")
                            if not hh_sync_ok:
                                stops["hh.ru"] = "fresh HH negotiation sync did not complete"
                        except (SyncError, OSError, ValueError) as exc:
                            stops["hh.ru"] = f"sync blocked: {type(exc).__name__}: {str(exc)[:180]}"
                scan_search = dict(search)
                scan_search["days"] = args.days
                scan_search["scan_scope"] = args.execution_id
                print(f"campaign phase: discovery; track={args.track}; sources={','.join(selected)}; "
                      f"queue_only={args.queue_only}", flush=True)
                scanned = scan_sources(
                    selected_config, args.track, profile, scan_search, sources=selected,
                    until_complete=args.until_complete, resume=args.resume,
                    max_passes=args.max_passes, pages=args.pages,
                    request_budget=args.request_budget, details_limit=args.details_limit,
                    limit=args.limit,
                    pass_seconds=float(getattr(args, "pass_seconds", 0) or 0),
                    source_retries=int(getattr(args, "source_retries", 2) or 0),
                    retry_delay=float(getattr(args, "retry_delay", 5) or 0),
                    telegram_hints=("getmatch.ru" in selected), registry=registry,
                ) if not args.queue_only else {
                    "sources": [{"source": source, "status": "ok", "items": 0,
                                 "candidate_ids": [], "coverage_complete": True} for source in selected],
                    "partial_sources": [], "failed_sources": [],
                }
                if "getmatch.ru" in selected and telegram_sync.get("history", {}).get("status") == "ok":
                    try:
                        ledger_account = resolve_source_account(
                            selected_config, profile, "getmatch.ru",
                        )
                        telegram_sync["receipts_after_scan"] = reconcile_getmatch_receipts(
                            store, "getmatch-primary", ledger_account=ledger_account,
                            track=args.track, limit=1000,
                        )
                    except Exception as exc:  # noqa: BLE001 - scanner result remains usable
                        telegram_sync["receipt_reconcile_error"] = (
                            f"{type(exc).__name__}: {str(exc)[:180]}"
                        )
                from .multisource import refresh_queue

                refreshed = {}
                approvals: dict[str, dict[str, Any]] = {}

                def _refresh_one(row: dict[str, Any]) -> None:
                    source = row["source"]
                    account = resolve_source_account(selected_config, profile, source)
                    print(f"campaign phase: rescore/enrich; source={source}", flush=True)
                    # Daily discovery must not rescore/enrich thousands of old
                    # vacancies on every small scan. Historical manual tasks
                    # remain in SQLite for separate operator review.
                    daily_ids = row.get("candidate_ids", []) if args.days == 1 else None
                    if args.queue_only:
                        # A frozen approved shortlist must not spend minutes
                        # enriching the entire historical queue or promote new
                        # candidates before this dedicated send.
                        refreshed[source] = {"rescored": 0, "needs_description": 0,
                                             "detail_attempts": 0, "queue_only": True}
                    else:
                        refreshed[source] = refresh_queue(
                            selected_config, args.track, profile, search, source,
                            details_limit=(args.details_limit if args.details_limit is not None else
                                           int(search.get("details_limit", 100))),
                            vacancy_ids=daily_ids,
                        )
                    if operating_policy.get("auto_approve", True):
                        approvals[source] = approve_scanned_fits(
                            store, account, args.track, source, row.get("candidate_ids", []),
                            search=search,
                        )
                    else:
                        approvals[source] = {
                            "source": source,
                            "requested": len(row.get("candidate_ids", [])),
                            "eligible": 0,
                            "approved": 0,
                            "blocked": {},
                            "auto_approve": False,
                        }
                    # Re-evaluate the whole non-terminal track, not only IDs
                    # from this scan window.  Old READY/NOT_STARTED rows must
                    # not stay undecided for weeks.
                    approvals[source]["sweep"] = (
                        {"scanned": 0, "queue_only": True}
                        if args.queue_only else sweep_track_decisions(
                            store, account, args.track, source,
                            search=search, profile=profile, policy=operating_policy,
                            vacancy_ids=daily_ids,
                        )
                    )

                for row in scanned["sources"]:
                    source = str(row.get("source") or "")
                    try:
                        _refresh_one(row)
                    except KeyboardInterrupt:
                        raise
                    except sqlite3.Error as exc:
                        from .multisource import CampaignFatalError

                        raise CampaignFatalError(
                            f"database failure while preparing {source}: "
                            f"{type(exc).__name__}: {exc}"
                        ) from exc
                    except Exception as exc:  # noqa: BLE001 - isolate source post-processing
                        from .multisource import classify_source_error

                        detail = f"{type(exc).__name__}: {str(exc)[:180]}"
                        if classify_source_error(detail) == "blocked":
                            stops[source] = f"source preparation failed: {detail}"
                        else:
                            refreshed.setdefault(source, {})
                            refreshed[source].setdefault("errors", []).append(
                                f"source preparation failed: {detail}"
                            )
                        approvals[source] = {
                            "source": source, "requested": 0, "eligible": 0,
                            "approved": 0, "blocked": {}, "error": detail,
                        }
                        print(f"campaign source preparation error: {source}: {detail}",
                              file=sys.stderr)
                live: dict[str, Any] = {}
                if args.apply:
                    print(f"campaign phase: apply/verify; batch={args.limit}", flush=True)
                    if profile.get("reviewed") is not True:
                        stops["campaign"] = "live sends blocked: selected private profile is not reviewed"
                    for source in selected:
                        if profile.get("reviewed") is not True:
                            live[source] = {"status": "blocked: private profile is not reviewed"}
                            continue
                        if source == "hh.ru":
                            if not hh_sync_ok:
                                continue
                            from .campaigns import write_approved_input

                            account = _account(profile)
                            input_path, prepared = write_approved_input(
                                selected_config, args.track, account, args.limit,
                            )
                            if not prepared or input_path is None:
                                live[source] = {"status": "no READY approved HH vacancies", "sent": 0}
                                continue
                            permitted_resumes = _permitted_hh_resumes(
                                profile, str(track_info.get("resume") or "")
                            )
                            if not permitted_resumes or any(
                                str(item.get("resume") or "").strip() not in permitted_resumes
                                for item in prepared
                            ):
                                stops[source] = "live send blocked: resume not approved in reviewed profile"
                                continue
                            run_id = uuid.uuid4().hex
                            store.execution_run(args.execution_id, run_id, source, args.track)
                            code = _run_apply(
                                selected_config, store, prepared, run_id, account,
                                input_path, args.limit, search_override=search,
                                headless_override=(True if args.headless else
                                                   (False if args.visible else None)),
                            )
                            live[source] = {
                                "exit_code": code, "run_id": run_id,
                                "summary": store.run_summary(run_id),
                            }
                            continue
                        if source == "dreamjob.ru":
                            live[source] = {"status": "mirror of HH; no independent submission"}
                            continue
                        account = resolve_source_account(selected_config, profile, source)
                        cmd = [
                            "--data-dir", str(selected_config.data_dir),
                            "--profile", str(selected_config.profile_path),
                            "--search", str(selected_config.search_path),
                            "sources", "dispatch-apply", "--track", args.track,
                            "--source", source, "--limit", str(args.limit),
                            "--allow-live", "--json", "--execution-id", args.execution_id,
                        ]
                        if args.visible:
                            cmd.append("--visible")
                        if source == "career.habr.com":
                            cmd.extend(("--enable-habr", "--habr-min-interval", str(args.habr_min_interval)))
                        elif source == "getmatch.ru":
                            cmd.extend(("--enable-getmatch", "--getmatch-min-interval",
                                        str(args.getmatch_min_interval)))
                        elif source == "geekjob.ru":
                            cmd.extend(("--enable-geekjob", "--geekjob-min-interval",
                                        str(args.geekjob_min_interval)))
                        elif source == "yandex.ru/jobs":
                            cmd.extend(("--enable-yandex", "--yandex-min-interval", "2"))
                        capture = io.StringIO()
                        previous_telegram_live = os.environ.get("APPLYPILOT_TELEGRAM_LIVE")
                        if source == "getmatch.ru":
                            # The unified command's explicit --apply --allow-live
                            # is the operator opt-in for the existing callback
                            # gate as well; restore the caller's environment
                            # immediately after this isolated source dispatch.
                            os.environ["APPLYPILOT_TELEGRAM_LIVE"] = "1"
                        dispatch_error = ""
                        try:
                            with redirect_stdout(capture):
                                code = main(cmd)
                        except KeyboardInterrupt:
                            raise
                        except Exception as exc:  # noqa: BLE001 - isolate one source driver
                            dispatch_error = f"{type(exc).__name__}: {str(exc)[:180]}"
                            code = 3
                        finally:
                            if source == "getmatch.ru":
                                if previous_telegram_live is None:
                                    os.environ.pop("APPLYPILOT_TELEGRAM_LIVE", None)
                                else:
                                    os.environ["APPLYPILOT_TELEGRAM_LIVE"] = previous_telegram_live
                        if dispatch_error:
                            live[source] = {
                                "exit_code": code, "account": account,
                                "dispatch": {"status": "source dispatch exception",
                                             "error": dispatch_error},
                            }
                            continue
                        try:
                            dispatch_result = json.loads(capture.getvalue())
                        except json.JSONDecodeError:
                            dispatch_result = {"status": "dispatch did not return JSON",
                                               "output": capture.getvalue()[-2000:]}
                        live[source] = {"exit_code": code, "account": account,
                                        "dispatch": dispatch_result}
                queue = {}
                rows_by_source: dict[str, list[dict[str, Any]]] = {}
                for source in selected:
                    account = resolve_source_account(selected_config, profile, source)
                    rows = store.list_campaign_vacancies(account, args.track, "all", None, source=source)
                    rows_by_source[source] = rows
                    store.observe_execution(args.execution_id, account, source, args.track, rows)
                    queue[source] = {
                        "unique": len(rows),
                        "ready": sum(row.get("decision") == "APPLY"
                                     and row.get("application_state") == "READY_TO_APPLY"
                                     for row in rows),
                        "needs_description": refreshed.get(source, {}).get("needs_description", 0),
                        "enrichment_errors": refreshed.get(source, {}).get("errors", []),
                        "description_deferred": refreshed.get(source, {}).get("description_deferred", 0),
                        "review": sum(row.get("decision") == "REVIEW" for row in rows),
                        "rejected": sum(row.get("decision") == "REJECT" for row in rows),
                        "blocked": sum(row.get("decision") == "BLOCKED" for row in rows),
                        "requires_user": sum(row.get("global_application_state") in {
                            "UNKNOWN", "NEEDS_FORM", "NEEDS_LETTER", "NEEDS_MANUAL"} for row in rows),
                    }
                report = {
                    "execution_id": args.execution_id,
                    "effective_search": search, "search_origins": origins, "queue": queue,
                    "refresh": refreshed,
                    "track": args.track, "sources": selected,
                    "search_days": args.days, "until_complete": bool(args.until_complete or args.resume),
                    "scan": scanned, "approvals": approvals, "live": live, "stops": stops,
                    "telegram_sync": telegram_sync,
                    "created_at": datetime.now(UTC).isoformat(),
                }
                from .execution import cycle_state
                from .reporting import management_report

                source_states = {
                    source: cycle_state(report, source,
                                        scan_only=bool(getattr(args, "scan_only", False)))
                    for source in selected
                }
                report["source_states"] = source_states
                execution_row = store.execution(args.execution_id) if args.execution_id else None
                campaign_started_at = (
                    execution_row.get("created_at") if execution_row else report["created_at"]
                )
                source_accounts = {
                    source: resolve_source_account(selected_config, profile, source)
                    for source in selected
                }
                report["management"] = management_report(
                    store, track=args.track, sources=selected, accounts=source_accounts,
                    execution_id=args.execution_id,
                    campaign_started_at=str(campaign_started_at),
                    states=source_states, scan=scanned, live=live, stops=stops,
                    queue=queue, rows_by_source=rows_by_source,
                )
                report_path = _default_artifact(selected_config, "reports", "json")
                _write_private_json(report_path, report)
                os.chmod(report_path, 0o600)
                print(f"campaign: track={args.track}; sources={len(selected)}; "
                      f"scan={'complete' if not scanned['partial_sources'] else 'partial'}; "
                      f"live={'enabled' if args.apply else 'off'}")
                for row in scanned["sources"]:
                    approval = approvals.get(row["source"], {})
                    sweep = approval.get("sweep") if isinstance(approval, dict) else {}
                    sweep = sweep if isinstance(sweep, dict) else {}
                    print(f"  SCAN {row['source']}: {row['status']} · unique={row.get('items', 0)} "
                          f"· groups={row.get('groups', 1)} · passes={row.get('passes', 1)} "
                          f"· FIT approved={approval.get('approved', 0)} "
                          f"· sweep_approved={sweep.get('approved', 0)} "
                          f"· decisions={sweep.get('counts', {})}")
                for source, result in live.items():
                    counts = _campaign_apply_summary(result)
                    print(
                        f"  APPLY {source}: sent={counts['sent']} confirmed={counts['confirmed']} "
                        f"needs_manual={counts['needs_manual']} unknown={counts['unknown']} "
                        f"failures={counts['failures']} status={counts['status']}"
                    )
                for source, reason in stops.items():
                    print(f"  STOP {source}: {reason}")
                management = report.get("management") or {}
                print(
                    "  MANAGEMENT "
                    f"new_confirmed={management.get('new_confirmed', 0)} "
                    f"found={management.get('found_cards', 0)} "
                    f"checked={management.get('descriptions_checked', 0)} "
                    f"ready={management.get('ready_queue', 0)} "
                    f"refusals_new={management.get('refusals', {}).get('new', 0)} "
                    f"invitations_new={management.get('invitations', {}).get('new', 0)} "
                    f"inbox_new={management.get('inbox', {}).get('new_incoming', 0)} "
                    f"unknown={management.get('unknown_quarantine', 0)}"
                )
                for problem_source, count in (management.get("problems", {}).get("counts") or {}).items():
                    print(f"  PROBLEM {problem_source}={count}")
                print(f"private_report: {report_path}")
                return 2 if scanned["partial_sources"] or stops else 0
            except (ConfigError, ValueError, OSError) as exc:
                print(f"campaign: error ({str(exc)[:240]})", file=sys.stderr)
                return 2
            except Exception as exc:
                LOGGER.exception("Multi-source campaign failed")
                print(f"campaign: error ({type(exc).__name__}: {str(exc)[:200]})", file=sys.stderr)
                return 3
        try:
            selected_config, track_info = _track_config(
                config, args.track, profile_override=bool(args.profile),
                search_override=bool(args.search),
            )
            search = effective_search(selected_config.load_search(), args.preset)
            profile = _profile(selected_config, search)
            if not search.get("resume_key"):
                profile["resume"] = str(track_info.get("resume") or profile.get("resume") or "")
            from .campaigns import run_campaign

            result = run_campaign(
                selected_config, args.track, profile, search, queries=args.query, areas=args.area,
                days=args.days, pages=args.pages, request_budget=args.request_budget,
                details_limit=args.details_limit, limit=args.limit, only_remote=args.remote,
                salary_from=args.salary_from, salary_currency=args.salary_currency,
                sort_mode=args.sort_mode or str(search.get("sort_mode") or "newest"),
                track_resume=str(profile.get("resume") or track_info.get("resume") or ""),
                preset=args.preset,
            )
        except (ConfigError, ValueError, OSError) as exc:
            print(f"campaign: error ({str(exc)[:240]})", file=sys.stderr)
            return 2
        except Exception as exc:
            LOGGER.exception("Manual campaign failed")
            print(f"campaign: error ({type(exc).__name__}: {str(exc)[:200]})", file=sys.stderr)
            return 3
        counts = result["summary"]
        print(f"campaign: {result['campaign_id']} · track={result['track']} · status={result['status']}")
        print(f"Найдено: {counts['items']} · впервые: {counts['first_seen']} · "
              f"новые после предыдущего scan: {counts['new_since_previous']} · "
              f"обновлены: {counts['updated']} · уже известны: {counts['known']}")
        print(f"FIT: {result['score_counts']['fit']} · MAYBE/не хватает данных: {result['score_counts']['maybe']} · "
              f"SKIP по критериям: {result['score_counts']['skip']} · "
              f"уже есть в истории откликов/HH: {counts['applied_before']} · ошибки/неполнота: {counts['errors']}")
        print(f"snapshot: {result['snapshot']}")
        if result["segment_errors"]:
            print("scan_notes:")
            for error in result["segment_errors"][:12]:
                print(f"  - {error[:240]}")
        print(f"\nТоп очереди (эвристическая сортировка; это не вероятность оффера): {len(result['top'])}")
        for index, item in enumerate(result["top"], 1):
            problems = ", ".join(item.get("problems") or [])
            reasons = ", ".join(item.get("reasons") or [])
            print(f"{index:>3}. [{item.get('score_decision','?')}/{item.get('filter_status','?')}] "
                  f"{item.get('score',0):>3} · {item.get('id')} · {item.get('name','')}")
            print(f"     {item.get('company','')} · зарплата: {item.get('salary') or 'не опубликована'} · "
                  f"решение: {item.get('review_state','UNREVIEWED')} · "
                  f"отклик: {item.get('application_state','NOT_STARTED')}")
            if reasons:
                print(f"     за: {reasons[:260]}")
            if problems or item.get("filter_reasons"):
                print(f"     проверить: {', '.join([*item.get('filter_reasons', []), *item.get('problems', [])])[:300]}")
            if item.get("url"):
                print(f"     {item['url']}")
        return 2 if result["status"] == "partial" else 0
    if args.command == "queue":
        try:
            if args.queue_action == "links":
                selected_config, _track_info = _track_config(
                    config, args.track, profile_override=bool(args.profile),
                    search_override=bool(args.search),
                )
                profile = _profile(
                    selected_config, effective_search(selected_config.load_search()),
                )
                from .multisource import resolve_source_account
                from .providers import default_registry

                store = Store(selected_config.db_path)
                sources = [args.source] if args.source else default_registry().sources()
                merged: dict[str, dict[str, Any]] = {}
                for source_name in sources:
                    account = resolve_source_account(selected_config, profile, source_name)
                    for group in store.application_groups(
                        account, args.track, source=source_name, limit=args.limit,
                    ):
                        key = group["group_key"]
                        if key not in merged:
                            merged[key] = group
                        else:
                            existing = {
                                item["source"]: item for item in merged[key]["sources"]
                            }
                            for item in group["sources"]:
                                existing[item["source"]] = item
                            merged[key]["sources"] = list(existing.values())
                            merged[key]["applied_via"] = (
                                group["applied_via"] if group["applied_via"] != "none"
                                else merged[key]["applied_via"]
                            )
                            merged[key]["response_state"] = (
                                group["response_state"] or merged[key]["response_state"]
                            )
                groups = list(merged.values())[:max(1, int(args.limit))]
                if args.json:
                    print(json.dumps(groups, ensure_ascii=False, indent=2))
                else:
                    print(f"queue links: track={args.track}; groups={len(groups)}")
                    for group in groups:
                        print(
                            f"  {group['title'][:80]} — {group['company'][:40]} "
                            f"· applied_via={group['applied_via']} "
                            f"· response={group['response_state'] or '—'}"
                        )
                        for item in group["sources"]:
                            note = f" · receipt={item['receipt'][:180]}" if item["receipt"] else ""
                            print(
                                f"    {item['source']}:{item['vacancy_id']} "
                                f"{item['application_state']} ({item['decision']})"
                                f"{' mirror=' + item['mirror_source'] if item['mirror_source'] else ''}"
                                f"{note}"
                            )
                return 0
            if args.queue_action == "actions":
                from .multisource import resolve_source_account
                from .providers import default_registry
                from .queue_actions import next_action

                selected_config, _track_info = _track_config(
                    config, args.track, profile_override=bool(args.profile),
                    search_override=bool(args.search),
                )
                profile = _profile(selected_config, effective_search(selected_config.load_search()))
                store = Store(selected_config.db_path)
                sources = [args.source] if args.source else default_registry().sources()
                rows: list[dict[str, Any]] = []
                for source in sources:
                    account = resolve_source_account(selected_config, profile, source)
                    rows.extend(store.list_campaign_vacancies(
                        account, args.track, "all", 5000, source=source,
                    ))
                items = []
                for row in rows:
                    action = next_action(row)
                    if action["next_action"] in {"send", "reject"}:
                        continue
                    items.append({
                        "source": row.get("source"), "id": row.get("id"),
                        "name": row.get("name"), "company": row.get("company"),
                        "score": row.get("score"), "decision": row.get("decision"),
                        "application_state": row.get("global_application_state"),
                        "decision_streak": row.get("decision_streak", 0),
                        **action,
                    })
                items.sort(key=lambda item: (
                    -int(item.get("decision_streak") or 0), -int(item.get("score") or 0),
                ))
                items = items[:max(1, int(args.limit))]
                stagnant = []
                for source in sources:
                    account = resolve_source_account(selected_config, profile, source)
                    stagnant.extend(store.stagnant_vacancies(
                        account, args.track, source=source,
                        min_streak=max(1, int(args.min_streak)), limit=args.limit,
                    ))
                stagnant.sort(key=lambda row: (-int(row.get("decision_streak") or 0),
                                               -int(row.get("score") or 0)))
                stagnant = stagnant[:max(1, int(args.limit))]
                payload = {"track": args.track, "items": items, "stagnant": stagnant}
                if args.json:
                    print(json.dumps(payload, ensure_ascii=False, indent=2))
                else:
                    print(f"queue actions: track={args.track}; unresolved={len(items)}")
                    for item in items:
                        print(
                            f"  {item['source']}:{item['id']} · {item['next_action']} "
                            f"· score={item['score']} · {item['action_reason'][:180]}"
                        )
                    if stagnant:
                        print(f"  stagnant={len(stagnant)} (same decision for >= {args.min_streak} passes)")
                return 0
            if args.queue_action == "today":
                day = args.day or datetime.now(UTC).date().isoformat()
                outcomes = Store(config.db_path).day_outcomes(day)
                confirmed = sum(values.get("success", 0) for values in outcomes.values())
                payload = {"day_utc": day, "confirmed_success": confirmed, "by_source": outcomes}
                if args.json:
                    print(json.dumps(payload, ensure_ascii=False, indent=1))
                else:
                    print(f"{day} UTC: confirmed success = {confirmed}")
                    for source, values in outcomes.items():
                        print(f"  {source}: " + ", ".join(f"{k}={v}" for k, v in sorted(values.items())))
                return 0
            if args.queue_action == "skip":
                changed = Store(config.db_path).skip_everywhere(args.id, args.reason)
                print(f"queue: skipped rows={changed} ids={len(args.id)}")
                return 0
            if args.queue_action == "interviews":
                rows = Store(config.db_path).interview_statuses(_account(_profile(config)))
                if args.json:
                    print(json.dumps(rows, ensure_ascii=False, indent=1))
                else:
                    print(f"interviews: {len(rows)}")
                    for row in rows:
                        print(f"  {row['vacancy_id']} · {row['detected_at'][:10]} · "
                              f"{row['title']} — {row['company']}")
                return 0
            if args.queue_action == "board":
                from .daily_run import active_tracks, print_board

                return print_board(config, args.track or active_tracks(config), args.days, args.json)
            if args.queue_action == "unknowns":
                store = Store(config.db_path)
                account = _account(_profile(config))
                released: list[str] = []
                if args.release:
                    try:
                        released = store.release_unknowns_absent_from_history(account)
                    except ValueError as exc:
                        print(f"unknowns: {exc}", file=sys.stderr)
                        return 2
                review = store.unknown_review(account)
                if args.json:
                    print(json.dumps({**review, "released": released}, ensure_ascii=False, indent=2))
                    return 0
                from collections import Counter

                verdicts = Counter(item["verdict"] for item in review["items"])
                print(f"unknowns: {dict(verdicts)} synced_at={review['synced_at'] or 'never'} "
                      f"released={len(released)}")
                for item in review["items"]:
                    print(f"  {item['vacancy_id']} · {item['verdict']} · {item['name']} — "
                          f"{item['company']} · {str(item['note'])[:60]}")
                return 0
            if args.queue_action == "forms":
                selected_config, _ = _track_config(
                    config, args.track, profile_override=bool(args.profile),
                    search_override=bool(args.search),
                )
                profile = _profile(selected_config, effective_search(selected_config.load_search()))
                account = _account(profile)
                store = Store(selected_config.db_path)
                answers = load_screening_answers(selected_config.data_dir)
                reopened: dict[str, str] = {}
                for vacancy_id in _split_action_ids(args.reopen):
                    if not answers.get(vacancy_id):
                        reopened[vacancy_id] = f"no answers in {SCREENING_ANSWERS_FILE}"
                    elif store.reopen_form(account, vacancy_id):
                        reopened[vacancy_id] = "reopened"
                    else:
                        reopened[vacancy_id] = "not a never-submitted NEEDS_FORM vacancy"
                forms = store.pending_forms(account, args.limit)
                for form in forms:
                    form["answers_ready"] = bool(answers.get(str(form["id"])))
                payload = {"answers_file": str(selected_config.data_dir / SCREENING_ANSWERS_FILE),
                           "pending": forms, "reopened": reopened}
                if args.json:
                    print(json.dumps(payload, ensure_ascii=False, indent=1))
                else:
                    for vacancy_id, outcome in reopened.items():
                        print(f"reopen {vacancy_id}: {outcome}")
                    print(f"pending forms: {len(forms)} · answers file: {payload['answers_file']}")
                    for form in forms:
                        print(f"  {form['id']} · {form['title'][:60]} — {form['company'][:30]}"
                              f" · answers={'yes' if form['answers_ready'] else 'no'}")
                        for question in form["questions"] or [form["note"]]:
                            print(f"      ? {question[:200]}")
                return 0
            if args.queue_action == "shortlist":
                from .multisource import resolve_source_account
                from .providers import default_registry
                from .shortlist import build_review_shortlist

                chosen_tracks = list(dict.fromkeys(args.track or ["ai", "backend"]))
                chosen_sources = list(dict.fromkeys(args.source or default_registry().sources()))
                store = Store(config.db_path)
                review_rows = []
                for chosen_track in chosen_tracks:
                    selected_config, _ = _track_config(
                        config, chosen_track, profile_override=bool(args.profile),
                        search_override=bool(args.search),
                    )
                    profile = _profile(selected_config, effective_search(selected_config.load_search()))
                    for source in chosen_sources:
                        account = resolve_source_account(selected_config, profile, source)
                        review_rows.extend(store.list_campaign_vacancies(
                            account, chosen_track, "all", None, source=source,
                        ))
                payload = build_review_shortlist(
                    review_rows, limit=args.limit, min_score=args.min_score,
                    description_chars=args.description_chars,
                    vacancy_ids=[part for value in (args.id or []) for part in str(value).split(",") if part],
                )
                if args.json:
                    # One card per line keeps a 100-card review pass small for an agent.
                    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                          .replace('},{"source"', '},\n{"source"'))
                else:
                    print(f"shortlist: reviewable={payload['counts']['unique_reviewable']} "
                          f"returned={payload['counts']['returned']} "
                          f"ready_to_recheck={payload['counts']['unique_pre_send_recheck']}")
                    for row in payload["ready_items"]:
                        print(f"  RECHECK {row['track']}:{row['source']}:{row['id']} "
                              f"score={row['score']} {row['title'][:80]} "
                              f"— {row['company'][:35]}")
                    for row in payload["items"]:
                        print(f"  {row['track']}:{row['source']}:{row['id']} "
                              f"score={row['score']} {row['title'][:80]} "
                              f"— {row['company'][:35]} · {row['reason'][:125]}")
                return 0
            if args.queue_action == "stats":
                from collections import Counter

                from .multisource import resolve_source_account
                from .providers import default_registry
                from .queue_actions import next_action

                selected_config, _track_info = _track_config(
                    config, args.track, profile_override=bool(args.profile),
                    search_override=bool(args.search),
                )
                search = effective_search(selected_config.load_search())
                profile = _profile(selected_config, search)
                store = Store(selected_config.db_path)
                sources = [args.source] if args.source else default_registry().sources()
                report: dict[str, Any] = {"track": args.track, "sources": {}}
                for source in sources:
                    account = resolve_source_account(selected_config, profile, source)
                    rows = store.list_campaign_vacancies(
                        account, args.track, "all", 5000, source=source,
                    )
                    decisions: dict[str, int] = {}
                    reviews: dict[str, int] = {}
                    applications: dict[str, int] = {}
                    review = 0
                    # The same selector the clicker uses: mirrors of sent or
                    # UNKNOWN vacancies are not sendable and must not look ready.
                    sendable = {str(item.get("id")) for item in store.approved_campaign_items(
                        account, args.track, 100, source=source,
                    )}
                    ready = len(sendable)
                    actions: Counter[str] = Counter()
                    for row in rows:
                        decision = str(row.get("decision") or "UNDECIDED").upper()
                        decisions[decision] = decisions.get(decision, 0) + 1
                        state = str(row.get("review_state") or "UNREVIEWED").upper()
                        reviews[state] = reviews.get(state, 0) + 1
                        app_state = str(row.get("application_state") or "NOT_STARTED").upper()
                        applications[app_state] = applications.get(app_state, 0) + 1
                        if decision == "REVIEW":
                            review += 1
                        action = next_action(row)["next_action"]
                        if action == "send" and str(row.get("id")) not in sendable:
                            action = "blocked_duplicate"
                        actions[action] += 1
                    report["sources"][source] = {
                        "account": account,
                        "total": len(rows),
                        "decisions": decisions,
                        "review_states": reviews,
                        "application_states": applications,
                        "ready": ready,
                        "review": review,
                        "next_actions": dict(actions),
                        "stagnant": sum(
                            int(row.get("decision_streak") or 0) >= 2 for row in rows
                        ),
                    }
                if args.json:
                    print(json.dumps(report, ensure_ascii=False, indent=2))
                else:
                    print(f"queue stats: track={args.track}")
                    for source, values in report["sources"].items():
                        print(
                            f"  {source}: total={values['total']} ready={values['ready']} "
                            f"review={values['review']} decisions={values['decisions']} "
                            f"next={values.get('next_actions', {})} stagnant={values.get('stagnant', 0)}"
                        )
                return 0
            if args.queue_action == "sweep":
                from .decision import sweep_track_decisions
                from .multisource import resolve_source_account
                from .providers import default_registry

                selected_config, _track_info = _track_config(
                    config, args.track, profile_override=bool(args.profile),
                    search_override=bool(args.search),
                )
                search = effective_search(selected_config.load_search())
                profile = _profile(selected_config, search)
                policy = selected_config.load_policy()
                store = Store(selected_config.db_path)
                sources = [args.source] if args.source else default_registry().sources()
                result: dict[str, Any] = {"track": args.track, "sources": {}, "dry_run": bool(args.dry_run)}
                for source in sources:
                    account = resolve_source_account(selected_config, profile, source)
                    if args.rescore:
                        from .multisource import refresh_queue

                        refresh_queue(selected_config, args.track, profile, search, source,
                                      persist=not args.dry_run)
                    result["sources"][source] = sweep_track_decisions(
                        store, account, args.track, source,
                        search=search, profile=profile, policy=policy,
                        persist=not args.dry_run,
                    )
                if args.json:
                    print(json.dumps(result, ensure_ascii=False, indent=2))
                else:
                    print(f"queue sweep: track={args.track}; dry_run={bool(args.dry_run)}")
                    for source, counts in result["sources"].items():
                        print(f"  {source}: scanned={counts['scanned']} counts={counts['counts']} "
                              f"approved={counts['approved']} review={len(counts['review_ids'])}")
                return 0
            if args.queue_action == "list":
                from .multisource import resolve_source_account
                from .providers import default_registry

                store, account, track = _campaign_view(
                    config, args.track, profile_override=bool(args.profile),
                    search_override=bool(args.search),
                )
                selected_config, _ = _track_config(
                    config, args.track, profile_override=bool(args.profile),
                    search_override=bool(args.search),
                ) if args.track else (config, {})
                profile = selected_config.load_profile()
                sources = [args.source] if args.source else default_registry().sources()
                accounts = {src: resolve_source_account(selected_config, profile, src)
                            for src in sources}
                rows = []
                for src, source_account in accounts.items():
                    rows.extend(store.list_campaign_vacancies(
                        source_account, track, args.view, args.limit, source=src,
                    ))
                lane_rank = {"FIT": 0, "GOOD_UNKNOWN": 1, "NEEDS_ENRICHMENT": 2,
                             "MANUAL_REVIEW": 3, "SKIP": 4, "APPLIED": 5}
                rows.sort(key=lambda row: (lane_rank.get(str(row.get("review_lane")), 4),
                                           -int(row.get("score") or 0)))
                rows = rows[:args.limit]
                if args.source:
                    account = accounts[args.source]
                if args.json:
                    print(json.dumps({"account": account, "track": track, "view": args.view,
                                      "accounts": accounts,
                                      "count": len(rows), "items": rows}, ensure_ascii=False, indent=2))
                    return 0
                print(f"queue: {args.view}; track={track or 'all'}; items={len(rows)}")
                for index, item in enumerate(rows, 1):
                    print(f"{index:>3}. {item.get('id')} · {item.get('review_state')} · "
                          f"{item.get('application_state')} · "
                          f"decision={item.get('decision') or 'UNDECIDED'} · "
                          f"score={item.get('score')} · "
                          f"{item.get('name','')} — {item.get('company','')}")
                    if item.get("decision_reason"):
                        print(f"     decision: {item['decision_reason'][:260]}")
                    print(f"     обнаружена: {item.get('discovery_status')} · "
                          f"фильтр: {item.get('filter_status')} · причины: "
                          f"{', '.join(item.get('reasons') or [])[:220]}")
                    if item.get("problems") or item.get("filter_reasons"):
                        print(f"     проверить: {', '.join([*item.get('filter_reasons', []), *item.get('problems', [])])[:260]}")
                    if item.get("url"):
                        print(f"     {item['url']}")
                return 0
            if args.queue_action == "history":
                store, account, track = _campaign_view(
                    config, args.track, profile_override=bool(args.profile),
                    search_override=bool(args.search),
                )
                rows = store.campaign_history(account, track, args.limit)
                if args.json:
                    print(json.dumps(rows, ensure_ascii=False, indent=2))
                else:
                    for row in rows:
                        print(f"{row['campaign_id']} · {row['track']} · {row['status']} · "
                              f"{row['started_at']} · items={row['item_count']} · "
                              f"new={row['first_seen_count'] + row['new_count']} · "
                              f"updated={row['updated_count']} · errors={row['error_count']}")
                        print(f"     {row['snapshot_path']}")
                return 0
            if args.queue_action == "set":
                selected_config, _track_info = _track_config(
                    config, args.track, profile_override=bool(args.profile),
                    search_override=bool(args.search),
                )
                search = effective_search(selected_config.load_search())
                from .multisource import resolve_source_account
                account = resolve_source_account(
                    selected_config, _profile(selected_config, search), args.source,
                )
                Store(selected_config.db_path).set_review_state(
                    account, args.source, args.id, args.state, reason=args.reason, notes=args.notes,
                    track=args.track,
                )
                print(f"queue: {args.id} -> {args.state.upper()} (track={args.track})")
                return 0
            if args.queue_action == "batch-set":
                selected_config, _track_info = _track_config(
                    config, args.track, profile_override=bool(args.profile),
                    search_override=bool(args.search),
                )
                search = effective_search(selected_config.load_search())
                from .multisource import resolve_source_account
                account = resolve_source_account(
                    selected_config, _profile(selected_config, search), args.source,
                )
                changed = Store(selected_config.db_path).set_review_state_batch(
                    account, args.source, args.id, args.state, reason=args.reason, track=args.track,
                )
                print(f"queue: batch={changed} -> {args.state.upper()} (track={args.track})")
                return 0
            if args.queue_action == "apply":
                if args.limit < 1 or args.limit > 100:
                    print("--limit must be between 1 and 100", file=sys.stderr)
                    return 2
                if args.id and args.source != "hh.ru":
                    print("--id is currently supported only for the HH queue", file=sys.stderr)
                    return 2
                if args.target_success is not None and (args.target_success < 1 or args.target_success > args.limit):
                    print("--target-success must be positive and no greater than --limit", file=sys.stderr)
                    return 2
                selected_config, track_info = _track_config(
                    config, args.track, profile_override=bool(args.profile),
                    search_override=bool(args.search),
                )
                search = effective_search(selected_config.load_search())
                profile = _profile(selected_config, search)
                account = _account(profile)
                store = Store(selected_config.db_path)
                if args.source != "hh.ru":
                    from .multisource import queue_plan, resolve_source_account
                    account = resolve_source_account(selected_config, profile, args.source)
                    plan = queue_plan(store, account, args.track, args.source, args.limit)
                    print(f"source dry-run: {args.source}; planned={plan['planned_count']} "
                          f"blocked={plan['blocked_count']} · apply={plan['apply_status']}")
                    for row in plan["planned"]:
                        print(f"  PLAN {row['id']} · {row['name']} — {row['company']}")
                    for row in plan["blocked"]:
                        print(f"  BLOCKED {row['id']} · {row['reason']}")
                    if args.run:
                        print(
                            "queue apply is HH-specific; use "
                            f"`sources dispatch-apply --track {args.track} --source {args.source} "
                            "--allow-live --enable-habr` (or the matching source driver)",
                            file=sys.stderr,
                        )
                        return 2
                    return 0
                from .campaigns import write_approved_input

                requested_ids = {str(value).strip() for value in args.id if str(value).strip()}
                if args.id and (not requested_ids or any(not value.isdecimal() for value in requested_ids)):
                    print("--id must be a nonempty HH numeric vacancy ID", file=sys.stderr)
                    return 2
                if len(requested_ids) > args.limit:
                    print("--limit must cover every requested --id", file=sys.stderr)
                    return 2
                input_path, selected = write_approved_input(
                    selected_config, args.track, account,
                    100 if requested_ids else args.limit,
                    vacancy_ids=requested_ids if requested_ids else None,
                )
                missing = requested_ids - {str(item.get("id") or "") for item in selected}
                if missing:
                    print(f"requested IDs are not approved and ready: {', '.join(sorted(missing))}",
                          file=sys.stderr)
                    return 2
                if input_path is None or not selected:
                    print("approved queue is empty or every approved vacancy is blocked", file=sys.stderr)
                    return 2
                permitted_resumes = _permitted_hh_resumes(
                    profile, str(track_info.get("resume") or "")
                )
                if not permitted_resumes:
                    print("track has no exact HH resume configured; apply is blocked", file=sys.stderr)
                    return 2
                mismatches = [str(item.get("id")) for item in selected
                              if str(item.get("resume") or "").strip() not in permitted_resumes]
                if mismatches and requested_ids:
                    print(f"resume mismatch; allowed {sorted(permitted_resumes)!r}; blocked IDs: {', '.join(mismatches)}",
                          file=sys.stderr)
                    return 2
                if mismatches:
                    # One foreign-resume row must not stop the batch; the track
                    # that owns that resume sends it.
                    print(f"skipped, resume of another track: {', '.join(mismatches)}", file=sys.stderr)
                    selected = [item for item in selected if str(item.get("id")) not in set(mismatches)]
                    if not selected:
                        print("approved queue is empty or every approved vacancy is blocked", file=sys.stderr)
                        return 2
                run_id = uuid.uuid4().hex
                if args.dry_run:
                    print(f"approved items: {len(selected)}; sync_status="
                          f"{(store.latest_sync(account) or {}).get('status','missing')} (dry-run)")
                    return _run_dry(store, selected, run_id, account, input_path, args.limit)
                sync = store.latest_sync(account)
                max_age_hours = max(1, int((profile.get("apply") or {}).get("sync_max_age_hours", 24)))
                fresh = False
                if sync and sync.get("status") == "ok":
                    try:
                        fetched_at = datetime.fromisoformat(str(sync["created_at"]))
                        if fetched_at.tzinfo is None:
                            fetched_at = fetched_at.replace(tzinfo=UTC)
                        fresh = datetime.now(UTC) - fetched_at.astimezone(UTC) <= timedelta(hours=max_age_hours)
                    except (KeyError, ValueError):
                        fresh = False
                if not fresh:
                    print(f"sync_stale: run `applypilot sync --track {args.track}` successfully before --run "
                          f"(max age {max_age_hours}h)", file=sys.stderr)
                    return 2
                print(f"explicit apply run: {len(selected)} approved vacancy/vacancies; sync age <= {max_age_hours}h")
                return _run_apply(
                    selected_config, store, selected, run_id, account,
                    input_path, args.limit, args.target_success,
                    headless_override=(True if args.headless else (False if args.visible else None)),
                )
        except (ConfigError, ValueError, OSError) as exc:
            print(f"queue: error ({str(exc)[:240]})", file=sys.stderr)
            return 2
    if args.command == "accounts":
        return _accounts_command(config, args)
    if args.command == "workflow":
        try:
            if args.workflow_action == "list":
                store, account, track = _campaign_view(
                    config, args.track, profile_override=bool(args.profile),
                    search_override=bool(args.search),
                )
                tasks = store.workflow_tasks(account, args.type)
                if track:
                    tasks = [task for task in tasks if task.get("track") == track]
                if args.json:
                    print(json.dumps(tasks, ensure_ascii=False, indent=2))
                else:
                    for task in tasks:
                        print(f"{task['task_id']} · {task['task_type']} · {task['status']} · "
                              f"track={task['track']} vacancy={task['vacancy_id']} · {task['updated_at']}")
                        reason = str((task.get("payload") or {}).get("reason") or "")
                        if reason:
                            print(f"     причина: {reason[:240]}")
                return 0
            if args.workflow_action == "show":
                store, account, track = _campaign_view(
                    config, args.track, profile_override=bool(args.profile),
                    search_override=bool(args.search),
                )
                task = store.workflow_task(args.id, account)
                if task is None or (track and task.get("track") != track):
                    print(f"workflow task not found: {args.id}", file=sys.stderr)
                    return 1
                print(json.dumps(task, ensure_ascii=False, indent=2))
                return 0
            selected_config, track_info = _track_config(
                config, args.track, profile_override=bool(args.profile),
                search_override=bool(args.search),
            )
            search = effective_search(selected_config.load_search())
            profile = _profile(selected_config, search)
            account = _account(profile)
            store = Store(selected_config.db_path)
            if args.workflow_action == "letter-preview":
                item = next((row for row in store.list_campaign_vacancies(
                    account, args.track, "all", limit=1000, source="hh.ru"
                ) if str(row.get("id")) == str(args.id)), None)
                if item is None:
                    print(f"vacancy not found in persistent queue: {args.id}", file=sys.stderr)
                    return 1
                existing = next((task for task in store.workflow_tasks(account, "letter")
                                 if task.get("track") == args.track
                                 and str(task.get("vacancy_id")) == str(args.id)), None)
                if existing and str(existing.get("draft_text") or "").strip():
                    print(f"task_id: {existing['task_id']}; status: {existing['status']}; source: saved")
                    print(existing["draft_text"])
                    return 0
                try:
                    draft, source = _prepare_cover_letter(selected_config, item, profile)
                except (ConfigError, RuntimeError) as exc:
                    print(f"cover letter unavailable: {exc}", file=sys.stderr)
                    return 2 if isinstance(exc, ConfigError) else 3
                if not draft.strip():
                    print("cover letter mode is off or returned an empty draft", file=sys.stderr)
                    return 2
                task_id = store.create_workflow_task(
                    account, "hh.ru", str(args.id), args.track, "letter", "DRAFT",
                    payload={"source": source, "resume": str(item.get("resume") or track_info.get("resume") or ""),
                             "manual_send_required": True},
                    draft_text=draft,
                )
                task = store.workflow_task(task_id, account) or {}
                print(f"task_id: {task_id}; status: {task.get('status', 'DRAFT')}; source: {source}")
                print(task.get("draft_text", draft))
                return 0
            existing = store.workflow_task(args.task_id, account)
            if existing is None or existing.get("track") != args.track:
                print("workflow task not found for this track", file=sys.stderr)
                return 1
            try:
                task = store.update_workflow_task(
                    args.task_id, account,
                    draft_text=args.text if args.workflow_action == "edit" else None,
                    action="edit" if args.workflow_action == "edit" else
                    "approve" if args.workflow_action == "approve" else "sent_confirmed",
                )
            except ValueError as exc:
                print(f"workflow: error ({exc})", file=sys.stderr)
                return 2
            if task.get("track") != args.track:
                print("workflow task belongs to a different track", file=sys.stderr)
                return 2
            print(f"workflow: {task['task_id']} · {task['status']}")
            return 0
        except (ConfigError, ValueError, OSError) as exc:
            print(f"workflow: error ({str(exc)[:240]})", file=sys.stderr)
            return 2
    if args.command == "inbox":
        try:
            profile = _profile(config, effective_search(config.load_search()))
            account = _account(profile)
            store = Store(config.db_path)
            if args.inbox_action == "sync":
                from .inbox import InboxSyncError, sync_hh_inbox

                token = os.getenv("HH_ACCESS_TOKEN", "")
                try:
                    result = sync_hh_inbox(
                        store, token, account, max_chats=args.max_chats,
                        messages_per_chat=args.messages_per_chat,
                    )
                except InboxSyncError as exc:
                    print(f"inbox sync: {exc}", file=sys.stderr)
                    return 2
                print(f"inbox sync: {result['status']}; chats={result['chats_checked']} · "
                      f"received={result['messages_received']} · new={result['messages_saved']} · "
                      f"truncated={result['truncated']}")
                for error in result["errors"][:10]:
                    print(f"  note: {error}")
                return 2 if result["status"] == "partial" else 0
            if not 1 <= args.limit <= 1000:
                print("--limit must be between 1 and 1000", file=sys.stderr)
                return 2
            messages = store.inbox_messages(account, args.thread)[-args.limit:]
            if args.json:
                print(json.dumps(messages, ensure_ascii=False, indent=2))
            else:
                for message in messages:
                    print(f"{message['sent_at']} · {message['sender_type']} · "
                          f"{message['sender_name']} · thread={message['thread_id']} "
                          f"vacancy={message['vacancy_id']}")
                    if message["body"]:
                        print(f"     {message['body']}")
            return 0
        except (ConfigError, ValueError, OSError) as exc:
            print(f"inbox: error ({str(exc)[:240]})", file=sys.stderr)
            return 2
    if args.command == "scan":
        raw_search = config.load_search()
        try:
            search = effective_search(raw_search, args.preset)
        except ConfigError as exc:
            print(f"invalid search configuration: {exc}", file=sys.stderr)
            return 2
        if args.salary_from is not None or args.salary_currency or args.salary_missing:
            search["salary"] = {**search.get("salary", {})}
            if args.salary_from is not None:
                search["salary"]["from"] = args.salary_from
            if args.salary_currency:
                search["salary"]["currency"] = args.salary_currency
            if args.salary_missing:
                search["salary"]["missing"] = args.salary_missing
        if args.experience is not None:
            search["experience"] = {**search.get("experience", {}), "allowed": args.experience}
        if args.work_format is not None:
            search["work_formats"] = args.work_format
        if args.request_budget is not None:
            search["request_budget"] = args.request_budget
        if args.sort_mode is not None:
            search["sort_mode"] = args.sort_mode
        if args.add_query:
            additions = [value.strip() for value in args.add_query if value.strip()]
            if not additions:
                print("at least one --add-query value must be non-empty", file=sys.stderr)
                return 2
            search["additional_queries"] = list(dict.fromkeys([
                *search.get("additional_queries", []), *additions,
            ]))
        try:
            search = validate_search(search)
        except ConfigError as exc:
            print(f"invalid search configuration: {exc}", file=sys.stderr)
            return 2
        try:
            groups = search_groups(search)
        except ConfigError as exc:
            print(f"invalid search group configuration: {exc}", file=sys.stderr)
            return 2
        all_items: list[dict] = []
        segments = []
        group_queries: list[str] = []
        if args.pages is not None and args.pages < 1:
            print("--pages must be positive", file=sys.stderr)
            return 2
        if args.request_budget is not None and args.request_budget < 1:
            print("--request-budget must be positive", file=sys.stderr)
            return 2
        request_budget = int(search["request_budget"])
        page = args.page if args.page is not None else 0
        group_specs = []
        for group in groups:
            queries = list(dict.fromkeys(args.query)) if args.query else list(group.get("queries", []))
            if args.add_query and not args.query:
                queries = list(dict.fromkeys([*queries, *search["additional_queries"]]))
            group_queries.extend(queries)
            if not queries:
                continue
            areas = args.area if args.area is not None else [int(value) for value in (group.get("areas") or [113])]
            pages = args.pages if args.pages is not None else int(group["max_pages"])
            remote = args.remote if args.remote is not None else bool(group.get("only_remote", False))
            days = args.days if args.days is not None else group.get("days")
            date_from = (datetime.now(UTC) - timedelta(days=int(days))).date().isoformat() if days else None
            group_specs.append({"queries": queries, "areas": areas, "pages": pages,
                                "remote": remote, "date_from": date_from,
                                "name": str(group.get("group_name") or "default")})
        if not group_queries:
            print("search query is required (or configure private/config/search.toml)", file=sys.stderr)
            return 2
        # Сохраняем историческое поведение CLI, пока пользователь явно
        # не запросит свежесть или двухпроходную стратегию. UI/watch могут выбрать
        # эти режимы, не уменьшая скрытно старый relevance-бюджет CLI.
        sort_mode = str(search.get("sort_mode", "relevance"))
        if sort_mode == "relevance":
            sort_budgets = (("relevance", request_budget),)
        elif sort_mode == "newest":
            sort_budgets = (("publication_time", request_budget),)
        else:
            newest_budget = (request_budget + 1) // 2
            sort_budgets = (
                ("publication_time", newest_budget),
                ("relevance", request_budget - newest_budget),
            )
        for order_by, allocated_budget in sort_budgets:
            mode_remaining = allocated_budget
            for spec in group_specs:
                if mode_remaining <= 0:
                    segments.append(ScanSegment(
                        spec["queries"][0], spec["areas"][0], 0, "truncated", 0,
                        "search request budget reached", order_by=order_by))
                    break
                group_items, group_segments = scan_many(
                    spec["queries"], spec["areas"], spec["pages"], spec["remote"],
                    date_from=spec["date_from"], start_page=page, pause_seconds=1.0,
                    request_budget=mode_remaining, order_by=order_by,
                )
                mode_remaining -= sum(segment.requests for segment in group_segments)
                for item in group_items:
                    item["search_group"] = spec["name"]
                all_items.extend(group_items)
                segments.extend(group_segments)
        deduplicated: dict[str, dict] = {}
        for item in all_items:
            vacancy_id = str(item.get("id", ""))
            if not vacancy_id or vacancy_id not in deduplicated:
                deduplicated[vacancy_id] = item
                continue
            existing = deduplicated[vacancy_id]
            existing["query_sources"] = sorted(set(existing.get("query_sources", []))
                                                 | set(item.get("query_sources", [])))
            existing["area_sources"] = sorted(set(existing.get("area_sources", []))
                                                | set(item.get("area_sources", [])))
            existing["search_groups"] = sorted(set(existing.get("search_groups", [existing.get("search_group", "")]))
                                               | {item.get("search_group", "")})
            existing["sort_sources"] = sorted(set(existing.get("sort_sources", []))
                                               | set(item.get("sort_sources", [])))
        all_items = list(deduplicated.values())
        group_by_name = {str(group.get("group_name") or "default"): group for group in groups}
        details_limit = (args.details_limit if args.details_limit is not None
                         else int(search.get("details_limit", 100)))
        ranking_profile = _profile(config, search)
        enrichment_candidates = prioritize_for_enrichment(all_items, ranking_profile, details_limit)
        candidate_ids = {candidate.id for candidate in enrichment_candidates}
        enrichment_items = [item for item in all_items if str(item.get("id", "")) in candidate_ids]
        for item in all_items:
            if str(item.get("id", "")) not in candidate_ids:
                item["description_status"] = "provisional"
        enriched, detail_errors = enrich_items(enrichment_items, details_limit, pause_seconds=1.0)
        # Сохраняем полный результат поиска в snapshot, даже если detail-запрос
        # завершился ошибкой или кандидат provisional. Enrichment только дополняет строки;
        # он не решает, останется ли вакансия доступной для дальнейшего отбора.
        enriched_by_id = {str(item.get("id", "")): item for item in enriched}
        for item in all_items:
            enriched_item = enriched_by_id.get(str(item.get("id", "")))
            if enriched_item is not None:
                item.update(enriched_item)
        for item in all_items:
            group_search = group_by_name.get(str(item.get("search_group", "default")), search)
            decision = evaluate_search_filter(item, group_search)
            item["filter_status"] = decision.status
            item["filter_reasons"] = list(decision.reasons)
            item["filter_fields"] = list(decision.fields)
        errors = [f"{segment.query} area {segment.area}: {segment.error}"
                  for segment in segments if segment.error]
        errors.extend(detail_errors)
        failed = [segment for segment in segments if segment.status in {"failed", "captcha"}]
        truncated = any(segment.status == "truncated" for segment in segments)
        if failed:
            status = "partial"
        elif truncated:
            status = "truncated"
        else:
            status = "ok" if all_items else "empty"
        # Фиксируем первое обнаружение вакансии, чтобы UI отличал
        # новую вакансию от уже найденной в предыдущем scan.
        stamp_first_seen(all_items, config.data_dir / "seen.json")
        path = save_snapshot(all_items, config.snapshots_dir, " | ".join(queries), status,
                             "\n".join(errors), segments, args.preset or search.get("preset"))
        print(f"status: {status}; items: {len(all_items)}; segments: {len(segments)}; snapshot: {path}")
        for segment in segments:
            print(f"segment: query={segment.query!r} area={segment.area} pages={segment.pages} "
                  f"requests={segment.requests} order_by={segment.order_by} "
                  f"status={segment.status} items={segment.items}")
        return 0 if status in {"ok", "empty", "truncated"} else 2
    if args.command in {"plan", "apply"}:
        if args.input is None:
            print(f"{args.command}: --input is required in the legacy snapshot mode",
                  file=sys.stderr)
            return 2
        items = load_items(args.input)
        try:
            search = effective_search(config.load_search(), args.preset)
        except ConfigError as exc:
            print(f"invalid search configuration: {exc}", file=sys.stderr)
            return 2
        store = Store(config.db_path)
        profile = _profile(config, search)
        account = _account(profile)
        limit = args.limit if args.limit is not None else _default_limit(profile)
        if limit < 1:
            print("--limit must be positive", file=sys.stderr)
            return 2
        min_score = args.min_score if args.min_score is not None else int(search.get("min_score", 0))
        blocked_ids = store.blocked_ids(account) | _operator_excluded_ids(config.data_dir)
        selected = _print_candidates(items, profile, limit, min_score,
                                      args.skip_security, blocked_ids, args.rescore)
        if args.command == "plan":
            output = args.output or _default_artifact(config, "plans", "json")
            _write_private_json(output, {
                "schema_version": 1,
                "created_at": datetime.now(UTC).isoformat(),
                "account": account,
                "input": str(args.input.resolve()),
                "requested_limit": limit,
                "selected": selected,
            })
            print(f"plan: {output}")
            return 0
        if not args.dry_run and not args.run:
            print("Choose --dry-run or --run", file=sys.stderr)
            return 2
        if args.target_success is not None:
            if args.dry_run:
                print("--target-success requires --run", file=sys.stderr)
                return 2
            if args.target_success < 1 or args.target_success > limit:
                print("--target-success must be positive and no greater than --limit", file=sys.stderr)
                return 2
        run_id = uuid.uuid4().hex
        if args.dry_run:
            return _run_dry(store, selected, run_id, account, args.input, limit)
        return _run_apply(
            config, store, selected, run_id, account, args.input, limit, args.target_success,
            headless_override=(True if args.headless else (False if args.visible else None)),
        )
    if args.command == "inspect":
        ok, detail = validate_state(session_path)
        if not ok:
            print(f"session unavailable: {detail}; run `applypilot login` first", file=sys.stderr)
            return 2
        from .inspection import inspect_items, inspect_resumes
        try:
            if args.resumes:
                if args.page_timeout <= 0:
                    print("--page-timeout must be positive", file=sys.stderr)
                    return 2
                print(json.dumps(inspect_resumes(
                    session_path, timeout_ms=round(args.page_timeout * 1000),
                    data_dir=config.data_dir, profile=config.load_profile(),
                ), ensure_ascii=False, sort_keys=True))
                if args.input is None:
                    return 0
            if args.input is None:
                print("--input is required unless --resumes is used", file=sys.stderr)
                return 2
            if args.limit < 1:
                print("--limit must be positive", file=sys.stderr)
                return 2
            items = load_items(args.input)
            if args.selected:
                try:
                    search = effective_search(config.load_search(), args.preset)
                except ConfigError as exc:
                    print(f"invalid search configuration: {exc}", file=sys.stderr)
                    return 2
                min_score = args.min_score if args.min_score is not None else int(search.get("min_score", 0))
                profile = _profile(config, search)
                items = [candidate.to_dict() for candidate in filter_candidates(
                    items, profile, args.limit, min_score,
                    blocked_ids=Store(config.db_path).blocked_ids(_account(profile)),
                )]
            results = inspect_items(
                session_path, items, args.limit, round(args.page_timeout * 1000),
                data_dir=config.data_dir, profile=config.load_profile(),
            )
        except Exception as exc:  # noqa: BLE001 — read-only ошибка браузера отображается, но не повторяется автоматически
            print(f"inspect: error ({str(exc)[:240]})", file=sys.stderr)
            return 3
        for result in results:
            print(result)
        return 0
    if args.command in {"llm", "letter"}:
        items = load_items(args.input)
        if getattr(args, "llm_action", None) == "rerank":
            if not args.enable:
                print("rerank is disabled by default; pass --enable explicitly", file=sys.stderr)
                return 2
            from .llm import rerank
            try:
                search = effective_search(config.load_search(), None)
            except ConfigError as exc:
                print(f"invalid search configuration: {exc}", file=sys.stderr)
                return 2
            try:
                profile = _profile(config, search)
            except ConfigError as exc:
                print(f"invalid profile: {exc}", file=sys.stderr)
                return 2
            ranked = filter_candidates(items, profile, min(args.limit, 20), int(search.get("min_score", 0)))
            try:
                result, source = rerank([item.to_dict() for item in ranked], profile,
                                        config.data_dir / "llm-cache", args.model,
                                        enabled=True, limit=min(args.limit, 20))
            except RuntimeError as exc:
                print(str(exc), file=sys.stderr)
                return 3
            print(json.dumps({"source": source, "model": args.model, "items": result},
                             ensure_ascii=False, indent=2))
            return 0
        item = next((x for x in items if str(x.get("id", "")) == args.id), None)
        if not item:
            print(f"vacancy id not found: {args.id}", file=sys.stderr)
            return 1
        try:
            text, source = _prepare_cover_letter(config, item, _profile(config))
        except (ConfigError, RuntimeError) as exc:
            print(f"cover letter unavailable: {exc}", file=sys.stderr)
            return 2 if isinstance(exc, ConfigError) else 3
        print(f"source: {source}\n{text}")
        return 0
    if args.command == "history":
        store = Store(config.db_path)
        account = _account(_profile(config))
        if args.history_action == "import":
            paths = [args.source] if args.source.is_file() else sorted(args.source.rglob("apply_log.csv"))
            reports = [store.import_csv(path, account) for path in paths]
            for source, result in zip(paths, reports, strict=True):
                print(
                    f"import: {source}; logical_rows={result.logical_rows}; "
                    f"physical_data_lines={result.physical_data_lines}; events_added={result.events_added}; "
                    f"already_imported={result.already_imported}; sha256={result.source_sha256}"
                )
        else:
            changed = store.reconcile(args.input, account)
            print(f"reconciled: {changed}; unknown attempts were not retried")
        return 0
    if args.command == "sync":
        sync_config = config
        try:
            if args.track:
                sync_config, _track_info = _track_config(
                    config, args.track, profile_override=bool(args.profile),
                    search_override=bool(args.search),
                )
            sync_search = effective_search(sync_config.load_search())
            sync_profile = _profile(sync_config, sync_search)
        except (ConfigError, ValueError) as exc:
            print(f"sync: error ({str(exc)[:240]})", file=sys.stderr)
            return 2
        sync_session_path = sync_config.data_dir / "hh_session.json"
        ok, detail = validate_state(sync_session_path)
        if not ok:
            print(f"session unavailable: {detail}; run `applypilot login` first", file=sys.stderr)
            return 2
        from .negotiations import SyncError, sync_statuses
        try:
            account = _account(sync_profile)
            if args.pages is not None and args.pages < 1:
                print("--pages must be positive", file=sys.stderr)
                return 2
            sync_store = Store(sync_config.db_path)
            with sync_store.run_lock():
                sync_store.recover_interrupted_runs(account)
                rows = sync_statuses(sync_session_path, sync_store, account=account, max_pages=args.pages)
                reconciled = sync_store.reconcile_unknowns_from_negotiations(account)
                snapshot = sync_store.latest_sync(account)
        except SyncError as exc:
            print(f"sync: error ({exc})", file=sys.stderr)
            return 3
        output = args.output or _default_artifact(sync_config, "reports", "json")
        status = snapshot["status"] if snapshot else "unknown"
        _write_private_json(output, {"account": account, "status": status, "rows": rows,
                                    "reconciled_unknown": reconciled})
        print(f"sync: {status}; {len(rows)} statuses; messages=disabled")
        print(f"reconciled_unknown: {len(reconciled)}"
              + (f" ({','.join(reconciled)})" if reconciled else ""))
        print(f"sync_report: {output}")
        return 0
    if args.command == "analytics":
        from .analytics import report as render_analytics_report

        account = _account(_profile(config))
        result = render_analytics_report(Store(config.db_path), account)
        output = args.output or _default_artifact(config, "reports", "txt")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(result + "\n", encoding="utf-8")
        print(result)
        print(f"analytics_report: {output}")
        return 0
    if args.command == "benchmark":
        try:
            result = run_benchmark(args.suite, args.control_only)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["precision"] >= 0.9 and result["recall"] >= 0.85 else 1
    if args.command == "review":
        search = effective_search(config.load_search(), args.preset)
        output = args.output or config.data_dir / "reports" / "review.html"
        print(f"review: {write_review(load_items(args.input), _profile(config, search), output, args.top)}")
        return 0
    if args.command == "screen":
        raw_items = load_items(args.input)
        retry_previous: dict[str, Any] = {}
        retry_accepted: list[dict[str, Any]] = []
        if args.retry_errors:
            try:
                retry_previous = json.loads(args.output.read_text(encoding="utf-8")) if args.output and args.output.exists() else {}
            except (OSError, json.JSONDecodeError):
                retry_previous = {}
            previous_rows = retry_previous.get("results", []) if isinstance(retry_previous, dict) else []
            failed_ids = {str(row.get("id", "")) for row in previous_rows
                          if isinstance(row, dict) and row.get("verdict") == "ERROR"}
            raw_items = [item for item in raw_items if str(item.get("id", "")) in failed_ids]
            retry_ids = {str(item.get("id", "")) for item in raw_items}
            if not raw_items:
                print("screen: no retryable ERROR rows found in the input", file=sys.stderr)
                return 2
            if args.emit_snapshot and args.emit_snapshot.exists():
                try:
                    previous_snapshot = json.loads(args.emit_snapshot.read_text(encoding="utf-8"))
                    retry_accepted = [item for item in previous_snapshot.get("items", [])
                                      if isinstance(item, dict)
                                      and str(item.get("id", "")) not in retry_ids]
                except (OSError, json.JSONDecodeError):
                    retry_accepted = []
        try:
            search = effective_search(config.load_search(), args.preset)
        except ConfigError as exc:
            print(f"invalid search configuration: {exc}", file=sys.stderr)
            return 2
        profile = _profile(config, search)
        # Переопределения prompt из админки дополняют screen-конфиг кандидата/критериев/зарплаты.
        screen_over = dict(profile.get("screen", {}) or {})
        if args.criteria:
            screen_over["criteria"] = args.criteria
        if args.constraints:
            screen_over["constraints"] = args.constraints
        if args.salary_expectation:
            screen_over["salary_expectation"] = args.salary_expectation
        profile = {**profile, "screen": screen_over}
        account = _account(profile)
        min_score = args.min_score if args.min_score is not None else int(search.get("min_score", 0))
        candidates = filter_candidates(
            raw_items, profile, args.limit, min_score,
            blocked_ids=Store(config.db_path).blocked_ids(account),
        )
        by_id = {str(item.get("id", "")): item for item in raw_items}
        to_screen: list[dict] = []
        for candidate in candidates:
            item = dict(by_id.get(candidate.id, {}))
            item["score"] = candidate.score
            to_screen.append(item)
        screen_cfg = profile.get("screen", {}) or {}
        model = args.model or screen_cfg.get("model") or DEFAULT_MODEL
        base_url = args.base_url or screen_cfg.get("base_url") or DEFAULT_BASE_URL
        concurrency = args.concurrency or int(screen_cfg.get("concurrency", DEFAULT_CONCURRENCY))
        report_path = args.output or _default_artifact(config, "reports", "json")

        def _counts(rows: list[dict]) -> dict[str, int]:
            return {verdict: sum(1 for row in rows if row.get("verdict") == verdict)
                    for verdict in ("FIT", "MAYBE", "SKIP", "ERROR")}

        streamed: list[dict] = []

        def _merge_retry_rows(new_rows: list[dict]) -> list[dict]:
            merged = {str(row.get("id", "")): row for row in
                      (retry_previous.get("results", []) if args.retry_errors else [])
                      if isinstance(row, dict) and row.get("id")}
            merged.update({str(row.get("id", "")): row for row in new_rows if row.get("id")})
            return list(merged.values())

        def _on_result(row: dict, done: int, total: int) -> None:
            streamed.append(row)
            # Строка live-прогресса для admin log и инкрементальная запись отчёта.
            print(f"[{done}/{total}] {row.get('verdict', '?'):5} "
                  f"fit={row.get('fit_score', 0):>3} {row.get('name', '')[:70]}", flush=True)
            report_rows = _merge_retry_rows(streamed)
            _write_private_json(report_path, {"model": model, "track": args.track,
                                              "counts": _counts(report_rows), "results": report_rows,
                                              "progress": {"done": done, "total": total}})

        try:
            results = screen_vacancies(
                to_screen, profile, config.data_dir / "screen-cache",
                model=model, base_url=base_url, track=args.track, concurrency=concurrency,
                api_key=aitunnel_api_key(config.root),
                on_result=_on_result, ledger_path=config.data_dir / "spend.jsonl",
            )
        except ScreenError as exc:
            print(f"screen: error ({exc})", file=sys.stderr)
            return 3
        report_rows = _merge_retry_rows(results)
        counts = _counts(report_rows)
        _write_private_json(report_path, {"model": model, "track": args.track,
                                          "counts": counts, "results": report_rows})
        accepted = {"FIT"} if args.accept == "fit" else {"FIT", "MAYBE"}
        accepted_ids = [row["id"] for row in results if row.get("verdict") in accepted]
        for verdict in ("FIT", "MAYBE", "SKIP", "ERROR"):
            print(f"{verdict}: {counts[verdict]}")
        print(f"screened: {len(results)}; model={model}; track={args.track}")
        print(f"screen_report: {report_path}")
        if args.emit_snapshot:
            accepted_items = [by_id[i] for i in accepted_ids if i in by_id]
            if args.retry_errors:
                accepted_items = retry_accepted + accepted_items
            _write_private_json(args.emit_snapshot, {
                "schema_version": 3, "source": "hh.ru", "status": "ok",
                "query": f"screen:{args.track}", "items": accepted_items,
            })
            print(f"accepted ({args.accept}): {len(accepted_items)} -> {args.emit_snapshot}")
        return 0
    if args.command == "config" and args.config_action == "show":
        raw = config.load_search()
        values = effective_search(raw, args.preset)
        values.pop("profile", None)
        print(json.dumps({"values": values, "origins": search_origins(raw, args.preset)},
                         ensure_ascii=False, indent=2))
        return 0
    if args.command == "templates":
        if args.templates_action == "list":
            print("\n".join(list_templates()))
            return 0
        try:
            print(f"created: {create_template(args.name, args.output)}")
        except (FileExistsError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        return 0
    return 2


def _run_dry(store: Store, selected: list[dict], run_id: str, account: str,
             input_path: Path, requested_limit: int) -> int:
    """Фиксирует офлайн неизменяемый список кандидатов без создания попыток отправки."""
    with store.run_lock():
        store.start_run(run_id, account, "dry-run", input_path, requested_limit, selected)
        for item in selected:
            note = f"would apply with resume={item.get('resume', '')}"
            store.mark_run_item(run_id, str(item.get("id", "")), "prepared", note)
            print(f"{item.get('id')}: prepared — {note}")
        store.finish_run(run_id, "completed")
    _print_run_summary(store, run_id)
    return 0


def _browser_context_lost(note: str) -> bool:
    """A closed Playwright context is a source-wide stop, never another retry."""
    lowered = str(note).casefold()
    return any(marker in lowered for marker in (
        "target page, context or browser has been closed",
        "browser has been closed",
        "context has been closed",
        "target closed",
    ))


def _requeue_captcha_vacancy(store: Store, account: str, vacancy_id: str) -> bool:
    """Returns a CAPTCHA-interrupted vacancy to the queue when HH has no record of it."""
    try:
        return bool(store.release_unknowns_absent_from_history(
            account, vacancy_ids={vacancy_id},
        ))
    except ValueError as exc:
        LOGGER.warning("CAPTCHA vacancy %s stays UNKNOWN: %s", vacancy_id, exc)
        return False


def _allow_manual_captcha(*, run_headless: bool, visible_requested: bool,
                          has_tty: bool, env_interactive: bool) -> bool:
    """Explicit visible background jobs must not lose the manual CAPTCHA wait."""
    return not run_headless and (visible_requested or has_tty or env_interactive)


def _run_apply(config: AppConfig, store: Store, selected: list[dict], run_id: str,
               account: str, input_path: Path, requested_limit: int,
               target_success: int | None = None,
               headless_override: bool | None = None,
               search_override: dict[str, Any] | None = None) -> int:
    """Keep the optional macOS interface proxy active for the whole HH run."""
    from .direct_network import hh_proxy

    with hh_proxy() as proxy_url:
        return _run_apply_impl(
            config, store, selected, run_id, account, input_path, requested_limit,
            target_success, headless_override, search_override, proxy_url=proxy_url,
        )


def _run_apply_impl(config: AppConfig, store: Store, selected: list[dict], run_id: str,
                    account: str, input_path: Path, requested_limit: int,
                    target_success: int | None = None,
                    headless_override: bool | None = None,
                    search_override: dict[str, Any] | None = None,
                    proxy_url: str | None = None) -> int:
    """Выполняет явно запрошенные браузерные отклики с аудируемыми условиями остановки."""
    try:
        profile = _profile(config, search_override or effective_search(config.load_search(), None))
        letter_mode_value = letter_mode(profile)
        letter_enabled = letter_mode_value != "off"
    except ConfigError as exc:
        print(f"invalid search configuration: {exc}", file=sys.stderr)
        return 2
    if profile.get("reviewed") is not True:
        print("profile is not reviewed; real submissions require reviewed = true", file=sys.stderr)
        return 2
    if _account(profile) != account:
        print("profile account changed after candidate selection; rerun dry-run", file=sys.stderr)
        return 2
    state_path = config.data_dir / "hh_session.json"
    session = check_session(
        state_path, data_dir=config.data_dir, profile=profile, proxy_url=proxy_url,
    )
    if session.status != "confirmed":
        print(f"session unavailable: {session.status} ({session.detail}); run `applypilot login` first",
              file=sys.stderr)
        return 2
    try:
        from playwright.sync_api import sync_playwright

        from .autoapply import (
            CAPTCHA_NOTE_PREFIX,
            _captcha_page,
            apply_one,
            verify_resume_visibility,
        )
        from .browser import browser_settings, launch_context
        from .negotiations import SyncError, sync_statuses
    except ImportError:
        print("browser support missing; install with: pip install -e '.[browser]'", file=sys.stderr)
        return 2
    limits = profile.get("limits", {})
    per_run = int(limits.get("per_run", 100))
    per_day = int(limits.get("per_day", 0))
    if per_run < 1 or per_day < 0:
        print("profile limits require per_run > 0 and per_day >= 0", file=sys.stderr)
        return 2
    timing = profile.get("apply", {}) or {}
    visibility_resume_id = str(timing.get("visibility_resume_id") or "").strip()
    visibility_resume_title = str(timing.get("visibility_resume_title") or "").strip()
    if visibility_resume_id and (
        not visibility_resume_title
        or any(str(item.get("resume", "")).strip() != visibility_resume_title for item in selected)
    ):
        print("visibility verification configuration does not match selected resume", file=sys.stderr)
        return 2
    delay_min = max(0.0, float(timing.get("delay_min_seconds", 1)))
    delay_max = max(delay_min, float(timing.get("delay_max_seconds", delay_min)))
    # Плавный темп: иногда добавляем длинные паузы, чтобы не создавать чрезмерную частоту действий.
    long_pause_every = int(timing.get("long_pause_every", 0))
    long_pause_min = max(0.0, float(timing.get("long_pause_min_seconds", 0)))
    long_pause_max = max(long_pause_min, float(timing.get("long_pause_max_seconds", long_pause_min)))
    pacing_rng = random.Random()
    confirmation_timeout = max(0.0, float(timing.get("confirmation_timeout_seconds", 15)))
    browser_options = browser_settings(profile)
    if headless_override is not None:
        browser_options["headless"] = headless_override
    run_headless = bool(browser_options["headless"])
    manual_captcha_timeout = float(browser_options["manual_captcha_timeout_seconds"])
    # A visible job launched through the command executor has no stdin TTY.
    # The explicit --visible flag itself grants time for the owner to solve CAPTCHA.
    interactive_captcha = _allow_manual_captcha(
        run_headless=run_headless, visible_requested=(headless_override is False),
        has_tty=sys.stdin.isatty(),
        env_interactive=(os.getenv("APPLYPILOT_INTERACTIVE", "") == "1"),
    )
    run_status = "completed"
    stop_reason = ""
    exit_code = 0
    confirmed_successes = 0
    unknown_ids: list[str] = []
    letter_failures = 0
    manual_questions: list[dict[str, str]] = []
    vacancy_answers = load_screening_answers(config.data_dir)
    with store.run_lock():
        store.recover_interrupted_runs(account)
        store.start_run(run_id, account, "apply", input_path, requested_limit, selected)
        browser_session = None
        context = None
        playwright = None
        try:
            playwright = sync_playwright().start()
            browser_session = launch_context(
                playwright,
                data_dir=config.data_dir,
                state_path=state_path,
                profile=profile,
                headless=run_headless,
                proxy_url=proxy_url,
            )
            context = browser_session.context
            page = context.new_page()
            # Some HH popups retain a visibility warning even while the exact
            # resume page confirms public access. Verify it again in this same
            # browser context before allowing any attempt past the banner.
            visibility_verified = False
            if visibility_resume_id:
                visibility_verified = verify_resume_visibility(
                    context, visibility_resume_id, visibility_resume_title
                )
                if not visibility_verified:
                    raise RuntimeError("HH resume visibility could not be independently verified")
            for index, item in enumerate(selected, 1):
                vacancy_id = str(item.get("id", ""))
                if vacancy_id in _operator_excluded_ids(config.data_dir):
                    reason = "manually marked viewed, bad, or applied in admin"
                    store.mark_run_item(run_id, vacancy_id, "skipped", reason)
                    print(f"{vacancy_id}: skipped — {reason}")
                    continue
                approved_letter = str(item.get("approved_cover_letter") or "").strip()
                campaign_queue_item = bool(item.get("track"))
                template_letter_available = (
                    campaign_queue_item and letter_mode_value == "template" and not approved_letter
                )
                requires_letter = any(item.get(key) for key in (
                    "cover_letter_required", "requires_cover_letter", "letter_required",
                ))
                if campaign_queue_item and requires_letter and not approved_letter and not template_letter_available:
                    note = "required cover letter needs an owner-approved saved draft"
                    store.record(item, "needs_manual", note, run_id, account)
                    print(f"{item.get('id')}: needs_manual — {note}")
                    continue
                item_letter_enabled = (bool(approved_letter) or template_letter_available
                                       if campaign_queue_item
                                       else letter_enabled or bool(approved_letter))
                preflight_error = _submission_preflight(item, item_letter_enabled)
                if preflight_error:
                    store.record(item, "needs_manual", preflight_error, run_id, account)
                    print(f"{item.get('id')}: needs_manual — {preflight_error}")
                    continue
                allowed, reason = store.reserve(item, run_id, per_run, per_day, account)
                if not allowed:
                    store.mark_run_item(run_id, str(item.get("id", "")), "skipped", reason)
                    print(f"{item.get('id')}: skipped — {reason}")
                    if reason.startswith(("run budget", "daily budget")):
                        run_status = "budget_exhausted"
                        stop_reason = reason
                        break
                    continue
                cover_letter = approved_letter
                if approved_letter:
                    item["cover_letter_source"] = "owner_approved"
                elif template_letter_available or (letter_enabled and not campaign_queue_item):
                    try:
                        cover_letter, source = _prepare_cover_letter(config, item, profile)
                    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - isolate one letter
                        letter_failures += 1
                        store.record(item, "failed_before_submit", "cover letter generation failed",
                                     run_id, account)
                        print(f"{item.get('id')}: failed_before_submit — cover letter generation failed")
                        continue
                    item["cover_letter_source"] = source
                    if source in {"generated", "cache"}:
                        item["llm_source"] = source
                if cover_letter:
                    # Store.record не сохраняет тело письма в журнал попыток; оно уже
                    # хранится в приватной workflow_tasks вместе с версией/одобрением.
                    item["cover_letter"] = cover_letter
                result = apply_one(
                    page, item, str(item.get("resume", "")).strip(), cover_letter,
                    confirmation_timeout_seconds=confirmation_timeout,
                    visibility_verified=visibility_verified,
                    manual_captcha_timeout=manual_captcha_timeout,
                    interactive=interactive_captcha,
                    screening_answers={
                        **profile.get("answers", {}),
                        "_by_question": vacancy_answers.get(vacancy_id, {}),
                    },
                    screening_facts=profile.get("facts", {}),
                )
                if (result.status == "needs_manual"
                        and result.note.startswith("unanswered screening questions:")):
                    manual_questions.append({
                        "id": vacancy_id, "url": str(item.get("url") or ""),
                        "questions": result.note.removeprefix(
                            "unanswered screening questions: "
                        ),
                    })
                if result.status == "unknown":
                    store.record(item, result.status, result.note, run_id, account)
                    if _browser_context_lost(result.note):
                        print(f"{vacancy_id}: unknown — browser context lost; stopping HH batch")
                        unknown_ids.append(vacancy_id)
                        run_status = "session_unavailable"
                        stop_reason = "Chrome/Playwright context closed; reconcile HH before resuming"
                        exit_code = 5
                        break
                    if run_headless and "CAPTCHA" in result.note:
                        print(
                            "CAPTCHA in headless mode: solve it in visible Chrome, then run "
                            "`sync`; do not repeat this vacancy automatically",
                            file=sys.stderr,
                        )
                    try:
                        save_state(state_path, context.storage_state())
                        sync_statuses(state_path, store, account=account, proxy_url=proxy_url)
                        reconciled = store.reconcile_unknowns_from_negotiations(account)
                    except SyncError as exc:
                        LOGGER.warning("Could not confirm vacancy %s through sync: %s", item.get("id"), exc)
                        reconciled = []
                    vacancy_id = str(item.get("id", ""))
                    if vacancy_id in reconciled:
                        print(f"{vacancy_id}: success — confirmed by HH negotiations")
                        confirmed_successes += 1
                    else:
                        is_captcha = "CAPTCHA" in result.note.upper() or "КАПЧ" in result.note.upper()
                        # A challenge usually interrupts the request. A fresh
                        # history without this vacancy returns it to the queue;
                        # a repeat is safe, HH reports the existing application.
                        requeued = is_captcha and _requeue_captcha_vacancy(
                            store, account, vacancy_id,
                        )
                        if requeued:
                            print(f"{vacancy_id}: captcha_requeued — {result.note}; "
                                  "absent from HH history")
                        else:
                            print(f"{vacancy_id}: unknown — {result.note}")
                            unknown_ids.append(vacancy_id)
                        # A CAPTCHA can invalidate the whole browser session, so
                        # stop the source until it is solved.  An ambiguous
                        # submit without CAPTCHA is quarantined per vacancy and
                        # the rest of the independent batch continues.
                        if requeued and not run_headless and not _captcha_page(page):
                            continue
                        if is_captcha:
                            run_status = "stopped_captcha"
                            stop_reason = f"CAPTCHA while submitting vacancy {vacancy_id}"
                            exit_code = 5
                            break
                        run_status = "completed_with_unknown"
                        stop_reason = f"unknown result for vacancy {vacancy_id}; quarantined"
                        exit_code = 3
                else:
                    store.record(item, result.status, result.note, run_id, account)
                    print(f"{item.get('id')}: {result.status} — {result.note}")
                    if result.status == "success":
                        confirmed_successes += 1
                    if result.status == "needs_manual" and result.note.startswith(CAPTCHA_NOTE_PREFIX):
                        run_status = "stopped_captcha"
                        stop_reason = (
                            f"manual HH CAPTCHA required before submission for {item.get('id')}; "
                            "queue preserved"
                        )
                        if run_headless:
                            stop_reason += "; rerun with --visible to solve it in Chrome"
                        exit_code = 5
                        break
                if target_success is not None and confirmed_successes >= target_success:
                    run_status = "target_reached"
                    stop_reason = f"confirmed success target reached ({confirmed_successes})"
                    break
                if index < len(selected) and delay_max:
                    time.sleep(next_delay(
                        pacing_rng, min_seconds=delay_min, max_seconds=delay_max, index=index,
                        long_pause_every=long_pause_every,
                        long_pause_min=long_pause_min, long_pause_max=long_pause_max,
                    ))
            if confirmed_successes and any(item.get("track") for item in selected):
                try:
                    save_state(state_path, context.storage_state())
                    synced = sync_statuses(state_path, store, account=account, proxy_url=proxy_url)
                    selected_ids = {str(item.get("id") or "") for item in selected}
                    negotiation_ids = {
                        str(row.get("vacancy_id") or row.get("id") or "") for row in synced
                    } & selected_ids
                    print(f"post-apply HH negotiation sync: {len(negotiation_ids)} of "
                          f"{confirmed_successes} confirmed success(es) found")
                except Exception as exc:  # noqa: BLE001 — UI confirmation remains auditable if sync is unavailable
                    LOGGER.warning("Post-apply HH negotiation sync failed (%s)", type(exc).__name__)
                    print(f"post-apply HH negotiation sync unavailable ({type(exc).__name__})",
                          file=sys.stderr)
        except KeyboardInterrupt:
            run_status = "interrupted"
            stop_reason = "run interrupted"
            exit_code = 130
        except Exception as exc:  # noqa: BLE001 — журнал запуска должен закрыться даже при ошибке настройки браузера
            run_status = "failed"
            stop_reason = f"runner error: {str(exc)[:160]}"
            exit_code = 3
            print(stop_reason, file=sys.stderr)
        finally:
            try:
                if context is not None:
                    save_state(state_path, context.storage_state())
            except Exception as exc:  # noqa: BLE001 — сохранение сессии не должно оставлять run незавершённым
                if run_status == "completed":
                    run_status = "failed"
                    stop_reason = f"session persistence error: {str(exc)[:160]}"
                    exit_code = 3
                    print(stop_reason, file=sys.stderr)
            finally:
                if browser_session is not None:
                    try:
                        browser_session.close()
                    except Exception:
                        LOGGER.debug("Could not close browser session", exc_info=True)
                elif context is not None:
                    try:
                        context.close()
                    except Exception:
                        LOGGER.debug("Could not close browser context", exc_info=True)
                if playwright is not None:
                    try:
                        playwright.stop()
                    except Exception:
                        LOGGER.debug("Could not stop Playwright", exc_info=True)
            if letter_failures and run_status == "completed":
                run_status = "completed_with_failures"
                stop_reason = f"{letter_failures} cover-letter generation failure(s); batch continued"
                exit_code = 3
            if unknown_ids and run_status in {"completed", "completed_with_failures"}:
                run_status = "completed_with_unknown"
                stop_reason = (
                    f"{len(unknown_ids)} ambiguous submit(s) quarantined; batch continued"
                )
                exit_code = 3
            if target_success is not None and run_status == "completed":
                run_status = "completed_shortfall"
                stop_reason = (
                    f"confirmed success target not reached ({confirmed_successes}/{target_success})"
                )
                exit_code = 4
            store.finish_run(run_id, run_status, stop_reason)
            store.recover_interrupted_runs(account)
    if manual_questions:
        print("manual screening questions (saved with each attempt):")
        for task in manual_questions:
            print(f"  {task['id']} · {task['url']} · {task['questions']}")
    if unknown_ids:
        print("quarantined ambiguous submits (not retried): " + ", ".join(unknown_ids))
    _print_run_summary(store, run_id)
    return exit_code


def _prepare_cover_letter(config: AppConfig, item: dict, profile: dict) -> tuple[str, str]:
    """Готовит одно и то же письмо для preview и apply без скрытого включения fallback."""
    mode = letter_mode(profile)
    if mode == "off":
        return "", "disabled"
    prepared = load_letter_profile(profile, config.profile_path)
    vacancy = dict(item)
    if not vacancy.get("resume"):
        vacancy["resume"] = choose_resume(str(vacancy.get("name", "")), prepared)
    if mode == "template":
        return render_template(vacancy, prepared), "template"
    settings = prepared.get("cover_letter", {})
    fallback = render_template(vacancy, prepared) if settings.get("fallback_to_template", False) else None
    provider = str(settings.get("provider", "openrouter") or "openrouter").strip()
    if provider not in ("openrouter", "aitunnel"):
        raise ConfigError("cover_letter.provider must be openrouter or aitunnel")
    try:
        if provider == "aitunnel":
            # Используем тот же генератор и prompt для вакансии, что и web-admin (letters.py),
            # поэтому отправляется именно тот тип письма, который пользователь предварительно проверял.
            screen = prepared.get("screen", {}) if isinstance(prepared.get("screen"), dict) else {}
            model = str(settings.get("model") or screen.get("model") or letters.DEFAULT_MODEL).strip()
            base_url = str(settings.get("base_url") or screen.get("base_url")
                           or letters.DEFAULT_BASE_URL).strip()
            result = letters.generate_letter(
                vacancy,
                prepared,
                config.data_dir / "letter-cache",
                model=model,
                base_url=base_url,
                api_key=aitunnel_api_key(config.root),
            )
            text, source = str(result.get("text", "")), str(result.get("source", "generated"))
        else:
            llm = prepared.get("llm", {})
            if not isinstance(llm, dict) or not isinstance(llm.get("model", ""), str):
                raise ConfigError("llm.model must be a string")
            text, source = generate(vacancy, prepared, config.data_dir / "llm-cache",
                                    str(llm.get("model", "")), enabled=True, required=True)
        if not text.strip():
            raise RuntimeError("provider returned an empty cover letter")
        return text, source
    except RuntimeError:
        if fallback is not None:
            return fallback, "template_fallback"
        raise


def _submission_preflight(item: dict, letter_enabled: bool) -> str:
    """Возвращает причину ручной проверки до создания apply-reservation."""
    from .autoapply import allowed_hh_url

    if not str(item.get("resume", "")).strip():
        return "resume is not selected"
    if not allowed_hh_url(str(item.get("url", ""))):
        return "URL is not an allowed HH hostname"
    requires_letter = any(item.get(key) for key in (
        "cover_letter_required", "requires_cover_letter", "letter_required",
    ))
    if requires_letter and not letter_enabled:
        return "required cover letter is missing"
    return ""
