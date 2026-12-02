"""Stage 2: remote format, provisional cards and lead titles.

Every text below is a verbatim, de-identified excerpt from the private vacancy
store (``private/data/applypilot.sqlite3``, read-only SELECT).  The owner's rule
for this stage: a ``REJECT`` needs an explicit fact.  A missing description, an
ambiguous office mention or a hybrid schedule is ``REVIEW``/``unknown``; only a
published salary below the floor, an explicit office in another city or an
explicit Lead/Head/Architect title may hard-block.
"""

from __future__ import annotations

from pathlib import Path

from applypilot.config import effective_search
from applypilot.providers.base import parse_salary, remote_info
from applypilot.scoring import evaluate_search_filter, score_vacancy

ROOT = Path(__file__).resolve().parents[1]
AI_SEARCH = ROOT / "private/config/search-ai-hh-calibrated.toml"
BACKEND_SEARCH = ROOT / "private/config/search-backend.toml"

ONLY_REMOTE = {"only_remote": True}

# --------------------------------------------------------------------------
# Task 1: remote_info — an office mention alone is never an office vacancy
# --------------------------------------------------------------------------

# career.habr.com «MLOps» (СОГАЗ).  It names an office but never says the work
# format, so the old regex produced `office` and the vacancy was rejected.
HABR_MLOPS_OFFICE_BENEFIT = (
    "Проект: Мы — команда центра внедрения ИИ. Мы не просто автоматизируем рутину, "
    "а строим продуктовую ML-платформу. В фокусе: генеративные AI-ассистенты и "
    "классические модели машинного обучения. Формат работы - у нас полный офис в "
    "комфортабельном бизнес-центре м. Курская."
)
# career.habr.com «NLP-разработчик в Браузер» (Яндекс).  A DMS benefit line.
HABR_PSYCHOTHERAPY_OFFICE = (
    "А также: психотерапия в офисе или онлайн-сервисах; лазерная коррекция зрения "
    "через год работы; ведение беременности и роды — через два года."
)
# career.habr.com «Product Analyst».  Hybrid plus an explicit "полностью удаленно".
HABR_PRODUCT_ANALYST_REMOTE = (
    "График 5/2 с гибким началом рабочего дня. Работать можешь как гибридно , так и "
    "полностью удаленно ; Обучение за счёт компании: оплачиваем курсы, конференции."
)
# career.habr.com «Архитектор решений (AI)».  Named remote schedule.
HABR_ARCHITECT_REMOTE_FORMAT = (
    "Полное соблюдение норм Трудового Кодекса РФ; Полностью \"белая\" заработная "
    "плата, своевременные выплаты; График работы 5/2 (удаленный формат работы)."
)
# career.habr.com «Старший менеджер по развитию облачных продуктов (SME)».
HABR_CLOUD_MANAGER_OFFICE_ONLY = (
    "Готовность работать в офисе в г. Москва 5\\2 (удаленного формата и гибридного нет)"
)
# geekjob.ru «Product Manager».  Explicit remote negation.
GEEKJOB_PM_OFFICE_ONLY = "Формат: офис в Санкт-Петербурге, без удалёнки"
# geekjob.ru «Senior DevOps Engineer (гибрид)».
GEEKJOB_DEVOPS_HYBRID = (
    "Предлагаем • гибридный формат, офис на Нагатинской: 2 дня удаленно, 3 дня в офисе;"
)
# career.habr.com «Главный дата-инженер».
HABR_DATA_ENGINEER_HYBRID = "Формат работы - гибрид (4 дня в офисе);"
# Habr card badges.
HABR_CARD_BADGE = "Можно удалённо Москва"


def test_explicit_remote_phrases_are_confirmed():
    for text in (
        "возможна удалёнка в уютном офисе в центре",
        "команда в офисе и удалённо",
        HABR_ARCHITECT_REMOTE_FORMAT,
        HABR_PRODUCT_ANALYST_REMOTE,
        "Формат работы на выбор: офис/гибрид/удаленка",
        "Полностью удалённую работу с полной занятостью",
        "Work from home, remote-first team",
    ):
        info = remote_info(text)
        assert info["is_remote"] is True, text
        assert info["remote_confidence"] == "confirmed", text
        assert "remote" in info["work_format"], text


def test_remote_badge_keeps_the_listed_tier_used_by_providers():
    # A Habr/GeekJob card badge is explicit, but list-level: the established
    # provider contract expects `listed` for it.
    for text in (HABR_CARD_BADGE, "Удалённо", "Можно удалённо Череповец", "remote"):
        info = remote_info(text)
        assert info["is_remote"] is True, text
        assert info["remote_confidence"] == "listed", text
        assert info["work_format"] == ["remote"], text


def test_office_mention_without_a_format_stays_unknown():
    for text in (HABR_MLOPS_OFFICE_BENEFIT, HABR_PSYCHOTHERAPY_OFFICE, "Руководитель группы, офис в центре"):
        info = remote_info(text)
        assert info["is_remote"] is False, text
        assert info["remote_confidence"] == "unknown", text
        assert info["work_format"] == [], text


def test_hybrid_is_unknown_not_an_office_rejection():
    for text in (GEEKJOB_DEVOPS_HYBRID, HABR_DATA_ENGINEER_HYBRID, "Гибрид"):
        info = remote_info(text)
        assert info["is_remote"] is False, text
        assert info["remote_confidence"] == "unknown", text
        assert info["work_format"] == [], text


def test_explicit_office_only_is_an_office_fact():
    for text in (
        HABR_CLOUD_MANAGER_OFFICE_ONLY,
        GEEKJOB_PM_OFFICE_ONLY,
        "только офис, Москва",
        "Работа в офисе 5/2 с 9 до 18-00 (без удаленного и гибридного формата)",
    ):
        info = remote_info(text)
        assert info["is_remote"] is False, text
        assert info["remote_confidence"] == "office", text
        assert info["work_format"] == ["office"], text


def test_office_premises_wording_is_not_a_format_fact():
    # «полный офис в бизнес-центре» describes the premises, not the schedule.
    info = remote_info(
        "Формат работы - у нас полный офис в комфортабельном бизнес-центре м. Курская."
    )
    assert info["is_remote"] is False
    assert info["remote_confidence"] == "unknown"
    assert info["work_format"] == []


def test_remote_except_russia_stays_ineligible():
    info = remote_info("Удалённо, кроме РФ")
    assert info["is_remote"] is False
    assert info["remote_confidence"] == "ineligible"
    assert info["remote_reason"] == "remote_except_russia"


def test_remote_access_infrastructure_is_not_a_remote_work_format():
    # Real skill lines from network/sysadmin vacancies: remote *access*, not a
    # remote job.
    for text in (
        "Протоколы маршрутизации, безопасности и удаленного доступа (OSPF, BGP, IPsec)",
        "с использованием средств удаленного доступа (Terminal Server, RDP)",
        "VPN, компьютерных сетей и технологий удаленного доступа",
    ):
        info = remote_info(text)
        assert info["is_remote"] is False, text
        assert info["remote_confidence"] == "unknown", text


def test_search_filter_sends_unverified_remote_to_review_but_rejects_explicit_office():
    unverified = evaluate_search_filter({"id": "1", "name": "MLOps", "work_format": []}, ONLY_REMOTE)
    assert (unverified.status, unverified.reasons) == ("unknown", ("remote:not_verified",))

    office = evaluate_search_filter(
        {"id": "2", "name": "MLOps", "work_format": ["office"]}, ONLY_REMOTE,
    )
    assert (office.status, office.reasons) == ("reject", ("remote:not_matching",))


def test_hh_on_site_schedule_is_canonicalized_to_explicit_office():
    # HH emits ``on_site``; without canonicalization the filter could not tell
    # an explicit office from an unverified format.
    assert evaluate_search_filter(
        {"id": "hh", "name": "Python Backend Developer", "schedule": "on_site",
         "work_formats": ["on_site"]},
        ONLY_REMOTE,
    ).status == "reject"


# --------------------------------------------------------------------------
# Task 2: provisional cards without a description keep technical roles open
# --------------------------------------------------------------------------

PROVISIONAL_TECH = [
    "Python Backend Engineer Senior",
    "Разработчик AI-автоматизации (Python, LLM), разработчик чат-ботов",
    "AI Automation Engineer / AI-оркестратор/ Инженер по AI - автоматизации",
    "Junior Python-разработчик",
    "Старший разработчик по машинному обучению [xOps, МТС Веб Сервисы]",
    "Специалист по автоматизации",
    "Python Developer (PHP)",
]

PROVISIONAL_JUNK = [
    "Технический лидер команды (php)",
    "Senior QA Automation Engineer",
    "Программист 1С",
    "Тестировщик ПО (QA Engineer)",
    "Менеджер по продажам",
    "Senior IT Sourcer",
    "IT-копирайтер (B2B SaaS)",
    "Агент по недвижимости (новостройки бизнес - премиум класса)",
    "Специалист по договорной работе",
]

PROFILE = {"english_level": "A2", "has_degree": False, "experience_years": 6}


def _provisional(title: str) -> dict:
    return {"id": title, "name": title, "description": "", "description_status": "provisional"}


def test_provisional_technical_title_is_not_rejected_without_a_description():
    for title in PROVISIONAL_TECH:
        candidate = score_vacancy(_provisional(title), {**PROFILE, "rescore": True})
        assert candidate.decision == "unknown", (title, candidate.hard_killers)
        assert not candidate.hard_killers, (title, candidate.hard_killers)


def test_provisional_explicit_non_it_title_still_rejects():
    for title in PROVISIONAL_JUNK:
        candidate = score_vacancy(_provisional(title), {**PROFILE, "rescore": True})
        assert candidate.decision == "reject", (title, candidate.hard_killers)


def test_any_non_ok_description_status_keeps_a_technical_title_unverified():
    # Stage 2 says ``description_status != "ok"``; a blocked detail fetch
    # (``http_403``) must not become a final rejection either.
    for status in ("missing", "provisional", "snippet", "http_403", "network_error"):
        candidate = score_vacancy(
            {"id": status, "name": "Python Backend Engineer", "description": "",
             "description_status": status},
            {"rescore": True},
        )
        assert candidate.decision == "unknown", status
        assert not candidate.hard_killers, (status, candidate.hard_killers)


def test_a_full_description_restores_the_normal_scoring_rules():
    # The same technical title with a real body is scored normally again, so the
    # provisional relaxation cannot hide a genuine mismatch once the body exists.
    item = {
        "id": "full", "name": "Python Developer (PHP)", "description_status": "ok",
        "description": "Maintain legacy PHP and Bitrix24 integrations only.",
    }
    candidate = score_vacancy(item, {"search": {"incompatible_title_terms": ["php"]},
                                     "rescore": True})
    assert candidate.decision == "reject"
    assert "stack:title_incompatible" in candidate.hard_killers
    # The same title on a provisional card is not rejected by that stack rule
    # alone: without the body it is still unverified.
    provisional = {**item, "description": "", "description_status": "provisional"}
    kept = score_vacancy(provisional, {"search": {"incompatible_title_terms": ["php"]},
                                       "rescore": True})
    assert kept.decision == "unknown"
    assert "stack:title_incompatible" not in kept.hard_killers


# --------------------------------------------------------------------------
# Task 3: Lead / Head / Principal / Architect is a hard-block, "leading" is not
# --------------------------------------------------------------------------

LEAD_TITLES = [
    "Lead Python Developer",
    "Lead AI Engineer",
    "Ведущий разработчик ИИ",
    "Ведущий Python-разработчик",
    "Tech Lead MLOps (LLMOps)",
    "Team Lead Python (AI-Augmented)",
    "Head of ML-SEO / SEO Lead (Senior+)",
    "Principal Engineer",
    "Архитектор решений (AI)",
    "Staff Platform Architect",
    "Тимлид Python",
    "Ведущий AI-инженер / AI Tech Lead (Python, LLM, AI Agents)",
]

LEADING_TITLES = [
    "AI Engineer, leading model evaluation",
    "Senior Node.js Software Engineer for a Leading Banking Company",
]

LEAD_GATE = {
    "search": {
        "role_terms": ["python", "ai", "llm"],
        "primary_role_terms": ["python", "ai", "llm"],
        "title_role_terms": ["python", "ai", "llm"],
        "required_role_terms": ["developer", "engineer", "разработчик", "инженер"],
    },
    "rescore": True,
}
AI_DESCRIPTION = "Python LLM agents, FastAPI, MCP, RAG and API integrations."


def test_lead_titles_are_hard_blocked_without_any_private_config():
    for title in LEAD_TITLES:
        candidate = score_vacancy(
            {"id": title, "name": title, "description": AI_DESCRIPTION,
             "description_status": "ok"},
            LEAD_GATE,
        )
        assert candidate.decision == "reject", title
        assert "hard:lead_title" in candidate.hard_killers, (title, candidate.hard_killers)


def test_leading_participle_is_not_a_lead_title():
    for title in LEADING_TITLES:
        candidate = score_vacancy(
            {"id": title, "name": title, "description": AI_DESCRIPTION,
             "description_status": "ok"},
            {"search": {**LEAD_GATE["search"],
                        "incompatible_title_terms": []},
             "rescore": True},
        )
        assert "hard:lead_title" not in candidate.hard_killers, title


def test_lead_title_blocks_a_provisional_card_as_well():
    candidate = score_vacancy(_provisional("Lead Backend Developer (Python + .Net)"),
                              {**PROFILE, "rescore": True})
    assert candidate.decision == "reject"
    assert "hard:lead_title" in candidate.hard_killers


def test_private_search_configs_carry_the_lead_pattern():
    import re
    import tomllib

    for path in (AI_SEARCH, BACKEND_SEARCH):
        if not path.is_file():
            continue
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        patterns = raw.get("exclude_title_patterns") or []
        # ``search-backend.toml`` uses a preset, and the preset merge replaces
        # this list, so inspect the file's own patterns here; the scoring guard
        # covers the merged case (see the tests above).
        joined = "\n".join(patterns)
        assert "lead" in joined and "ведущ" in joined, path
        for title in LEAD_TITLES:
            assert any(re.search(p, title, re.IGNORECASE) for p in patterns), (path, title)
        # Only the lead pattern itself must abstain; this config also excludes
        # Node.js-only roles for unrelated reasons.
        lead_patterns = [p for p in patterns if "(?:lead|" in p]
        assert lead_patterns
        for title in LEADING_TITLES:
            assert not any(re.search(p, title, re.IGNORECASE) for p in lead_patterns), title


def test_private_search_configs_are_still_valid_after_the_added_pattern():
    import tomllib

    from applypilot.config import validate_search

    for path in (AI_SEARCH, BACKEND_SEARCH):
        if path.is_file():
            validate_search(effective_search(tomllib.loads(path.read_text(encoding="utf-8"))))


# --------------------------------------------------------------------------
# Task 4: a bare small salary is not a ruble salary
# --------------------------------------------------------------------------

# Mirrors the owner's salary policy in operating-policy.toml.
SALARY_FLOOR = {
    "salary": {
        "currency": "RUR", "from": 80000, "open_range_min": 75000,
        "open_range_reject_below": 65000, "policy": "possible",
    },
}

# geekjob.ru «Applied AI / LLM Engineer (Python)» (Mad Devs) publishes
# "2300–2800" without a currency symbol.  Defaulting that to RUR invented a
# monthly salary of 2 300 rubles and hard-rejected the vacancy.
BARE_SMALL_SALARY = "2300–2800"


def test_bare_small_salary_is_unknown_currency_not_a_ruble_rejection():
    salary = parse_salary(BARE_SMALL_SALARY)
    assert (salary["from"], salary["to"]) == (2300, 2800)
    assert salary["currency"] == ""
    decision = evaluate_search_filter(
        {"id": "applied-ai", "name": "Applied AI / LLM Engineer (Python)",
         "salary": salary},
        SALARY_FLOOR,
    )
    assert decision.status == "unknown", decision.reasons
    assert "salary:currency_unknown" in decision.reasons


def test_explicit_ruble_salary_below_the_floor_still_rejects():
    salary = parse_salary("от 50 000 ₽")
    assert salary["currency"] == "RUR"
    decision = evaluate_search_filter(
        {"id": "low-rur", "name": "Python Developer", "salary": salary},
        SALARY_FLOOR,
    )
    assert decision.status == "reject", decision.reasons
    assert "salary:open_range_too_low" in decision.reasons
