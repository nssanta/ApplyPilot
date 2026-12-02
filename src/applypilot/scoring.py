from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

DEFAULT_SCORING = {
    "hot": ("voice", "голос", "multi-agent", "мульти-агент", "нейросет"),
    "high": (
        "python", "llm", "rag", "langchain", "langgraph", "ai agent", "prompt engineer",
        "gpt", "claude", "gemini", "openai", "ai-агент", "искусственный интеллект",
        "chatbot", "чат-бот", "nats", "grpc", "docker", "fastapi", "typescript", "golang",
        "tts", "stt", "vector", "embedding", "chromadb", "pinecone", "qdrant", "crewai",
        "autogen", "n8n", "flowise", "llamaindex", "huggingface", "оркестр", "cursor",
        "windsurf", "claude code", "github copilot", "ai-first", "ai-native", "vibe cod",
        "copilot", "codex", "mcp", "model context protocol", "make.com", "zapier", "langflow",
        "genai", "vibe coding", "vibecoder",
    ),
    "medium": (
        "backend", "api", "rest", "microservic", "redis", "postgresql", "mongodb", "celery",
        "rabbitmq", "kubernetes", "k8s", "ci/cd", "git", "linux", "node.js", "react",
        "next.js", "vue", "pandas", "numpy",
    ),
    "hard_killers": (),
    "noise_titles": (),
}


@dataclass(frozen=True)
class Candidate:
    id: str
    name: str
    company: str = ""
    url: str = ""
    description: str = ""
    score: int = 0
    reasons: tuple[str, ...] = ()
    resume: str = ""
    salary: dict[str, Any] | None = None
    experience: Any = ""
    area: str = ""
    schedule: str = ""
    is_remote: bool = False
    work_format: tuple[str, ...] = ()
    source: str = ""
    hard_killers: tuple[str, ...] = ()
    soft_killers: tuple[str, ...] = ()
    sb_risk: str = "LOW"
    score_source: str = "calculated"
    scorer_version: str = "2"
    components: dict[str, int] = field(default_factory=dict)
    component_evidence: dict[str, tuple[str, ...]] = field(default_factory=dict)
    decision: str = "pass"
    legacy_score: int | None = None

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["reasons"] = list(self.reasons)
        return value


@dataclass(frozen=True)
class FilterDecision:
    """Описывает результат одного чистого прохода search-фильтра."""

    status: Literal["pass", "reject", "unknown"]
    reasons: tuple[str, ...] = ()
    fields: tuple[str, ...] = ()


# Evidence a search card proves by itself and that a missing body cannot soften:
# an explicit lead title or a role family from the neutral non-IT dictionary.
# Calibrated ``preset_noise`` substrings are deliberately absent: they contain
# terms like "обучению" that also match real ML titles, so without a body they
# cannot justify a rejection.  ``stack:title_incompatible`` is also softened,
# because the Stage-2 rule only allows non-IT junk and lead titles to reject an
# unenriched card.
_EXPLICIT_TITLE_EVIDENCE = (
    "hard:lead_title",
    "hard:non_it_title",
    "noise:",
)
# A technical role can name a non-IT word in a parenthetical ("Python Developer
# (php)", "Backend Developer (1С)") without becoming a sales/QA posting.  The
# parenthetical is ignored for the neutral-dictionary check; the role word
# outside it still decides.
_PARENTHETICAL = re.compile(r"\([^)]*\)|\[[^\]]*\]|\{[^}]*\}")
# Explicit leadership titles are outside the owner's track.  ``\w`` boundaries
# keep "leading" ("AI Engineer, leading model evaluation", "a leading bank")
# from being caught, while "Lead", "Team Lead", "Tech Lead", "Head of",
# "Principal", "Architect", "Ведущий разработчик", "Тимлид" are blocked.
_LEAD_TITLE = re.compile(
    r"(?<!\w)(?:lead|head\s+of|principal|architect)(?!\w)"
    r"|(?<!\w)(?:ведущ\w*|архитектор\w*|тимлид\w*|техлид\w*|руководител\w*)",
    re.IGNORECASE,
)


def _description_incomplete(raw: dict[str, Any]) -> bool:
    """True when only a search card, not the vacancy body, was observed.

    Stage 2 is explicit: ``description_status != "ok"`` means the role was never
    read in full (``missing``, ``provisional``, ``snippet``, ``http_403`` ...).
    ``telegram`` carries a real body; older payloads without the field but with
    text are treated as complete.
    """
    status = str(raw.get("description_status") or "").strip().casefold()
    if status in {"ok", "telegram"}:
        return False
    if not status:
        return not str(raw.get("description") or "").strip()
    return True


def _split_provisional_killers(hard_killers: list[str]) -> tuple[list[str], list[str]]:
    """Without a description, title-only negative evidence is not a rejection.

    Stage 2: a missing keyword in a short provisional snippet only proves that
    the description was not read.  Explicit facts (an explicitly non-IT role
    family, an incompatible stack, a lead/head/architect title) still reject.
    """
    explicit = [killer for killer in hard_killers
                if killer.startswith(_EXPLICIT_TITLE_EVIDENCE)]
    soft = [killer for killer in hard_killers if killer not in explicit]
    return explicit, [f"title_only:{killer}" for killer in soft]


def normalize_vacancy(raw: dict[str, Any]) -> Candidate:
    vid = str(raw.get("id") or raw.get("vacancyId") or raw.get("vacancy_id") or "")
    name = str(raw.get("name") or raw.get("title") or raw.get("profession") or "")
    company = raw.get("company") or raw.get("employer") or ""
    if isinstance(company, dict):
        company = company.get("visibleName") or company.get("name", "")
    snippet = raw.get("snippet") or {}
    description = raw.get("description") or raw.get("requirement") or ""
    if isinstance(snippet, dict):
        description = " ".join(str(value) for value in (description, snippet.get("requirement", ""),
                                                         snippet.get("responsibility", "")) if value)
    salary = raw.get("salary") or raw.get("compensation")
    experience = raw.get("experience") or raw.get("workExperience") or ""
    if isinstance(experience, dict):
        experience = experience.get("id") or experience.get("name") or ""
    area = raw.get("area") or ""
    if isinstance(area, dict):
        area = area.get("name", "")
    schedule = raw.get("schedule") or raw.get("@workSchedule") or ""
    if isinstance(schedule, dict):
        schedule = schedule.get("id") or schedule.get("name") or ""
    formats: list[str] = []
    for value in raw.get("work_format") or raw.get("workFormats") or raw.get("work_formats") or []:
        if isinstance(value, dict):
            elements = value.get("workFormatsElement") or [value.get("id", "")]
            formats.extend(str(element).lower() for element in elements if element)
        elif value:
            formats.append(str(value).lower())
    # Source vocabularies disagree on the on-site name (HH uses ``on_site``);
    # canonicalize so the search filter can tell an explicit office from an
    # unverified format instead of treating both as "not remote".
    canonical = {"on_site": "office", "onsite": "office", "on-site": "office",
                 "full_time": "", "full-time": "", "": ""}
    formats = list(dict.fromkeys(
        canonical.get(value, value) for value in formats if canonical.get(value, value)
    ))
    is_remote = bool(raw.get("is_remote")) or str(schedule).lower() == "remote" or "remote" in formats
    url = raw.get("url") or raw.get("alternate_url")
    if not url and vid:
        url = f"https://hh.ru/vacancy/{vid}"
    return Candidate(
        id=vid,
        name=name,
        company=str(company),
        url=str(url or ""),
        description=str(description),
        score=int(raw.get("score") or 0),
        reasons=tuple(str(x) for x in (raw.get("reasons") or raw.get("score_reasons") or []) if x),
        resume=str(raw.get("resume") or ""),
        salary=salary if isinstance(salary, dict) else None,
        experience=experience,
        area=str(area),
        schedule=str(schedule),
        is_remote=is_remote,
        work_format=tuple(dict.fromkeys(formats)),
        source=str(raw.get("source") or ""),
        hard_killers=tuple(str(x) for x in raw.get("hard_killers", []) if x),
        soft_killers=tuple(str(x) for x in raw.get("soft_killers", []) if x),
        sb_risk=str(raw.get("sb_risk") or "LOW"),
        score_source="legacy" if "score" in raw else "calculated",
    )


def _title_excluded(term: str, title: str) -> bool:
    if str(term).casefold() == "qa":
        return bool(re.search(
            r"(?<![\w])(?:a?qa|sdet|quality\s+assurance|"
            r"(?:software\s+development\s+)?engineer\s+in\s+test|"
            r"test(?:ing)?\s+(?:automation|engineer)|тестировщик)(?![\w])",
            title,
        ))
    normalized = re.sub(r"\s+", " ", re.sub(r"[^\w]+", " ", str(term).casefold())).strip()
    if not normalized:
        return False
    if re.fullmatch(r"[a-z0-9а-яё]+", normalized) and len(normalized) <= 4:
        return bool(re.search(rf"(?<![\w]){re.escape(normalized)}(?![\w])", title))
    return normalized in title


def _title_term_present(term: str, title: str) -> bool:
    normalized = re.sub(r"\s+", " ", re.sub(r"[^\w]+", " ", str(term).casefold())).strip()
    if not normalized:
        return False
    if re.fullmatch(r"[a-z0-9а-яё]+", normalized) and len(normalized) <= 4:
        return bool(re.search(rf"(?<![\w]){re.escape(normalized)}(?![\w])", title))
    return f" {normalized} " in f" {title} "


def _configured_review_pattern_hit(patterns: Iterable[str], value: str) -> bool:
    """A broken private guard must never silently authorize an automatic send."""
    for pattern in patterns:
        if not str(pattern).strip():
            continue
        try:
            if re.search(str(pattern), value, re.IGNORECASE):
                return True
        except re.error:
            return True
    return False


def auto_apply_title_eligible(item: dict[str, Any], search: dict[str, Any],
                              skills: Iterable[str] | None = None) -> bool:
    """Apply an optional private title gate before automatically approving a FIT.

    The explicit ``auto_apply_title_terms`` phrases win.  When a private
    campaign uses a narrow phrase list, a structurally valid role title can
    still be auto-eligible if it contains both a primary role term and a
    required engineering title term and does not contain an excluded title.
    This keeps the gate generic across source vocabularies instead of forcing
    every new source to extend one hand-maintained phrase list.
    """
    terms = [
        re.sub(r"\s+", " ", re.sub(r"[^\w]+", " ", str(value).casefold())).strip()
        for value in search.get("auto_apply_title_terms", [])
        if str(value).strip()
    ]
    raw_title = str(item.get("name") or "").casefold()
    title = re.sub(
        r"\s+", " ", re.sub(r"[^\w]+", " ", raw_title),
    ).strip()
    if _configured_review_pattern_hit(search.get("auto_apply_review_title_patterns", []), raw_title):
        return False
    # HH descriptions may be HTML; evaluate requirements on visible text.
    description = re.sub(r"<[^>]+>", " ", str(item.get("description") or ""))
    description = re.sub(r"\s+", " ", description)
    if _configured_review_pattern_hit(
        search.get("auto_apply_review_description_patterns", []), description,
    ):
        return False
    if not terms:
        return True

    primary = [str(value) for value in search.get("primary_role_terms", []) if str(value).strip()]
    required = [str(value) for value in search.get("required_role_terms", []) if str(value).strip()]
    excluded = [str(value) for value in search.get("exclude_titles", []) if str(value).strip()]
    excluded_match = any(_title_excluded(term, title) for term in excluded if str(term).strip())
    if excluded_match:
        return False
    if any(_title_term_present(term, title) for term in terms):
        return True
    if not primary or not required:
        return False
    if not any(_title_term_present(term, title) for term in required):
        return False

    # If the AI/role term is only a parenthetical suffix, the leading role is
    # the real domain.  Accept it only when that leading role is a known
    # private skill (e.g. "Python (AI-native) developer"), not a mobile,
    # platform or support role that merely mentions AI.
    open_index = raw_title.find("(")
    close_index = raw_title.find(")", open_index + 1)
    if open_index > 0 and close_index > open_index:
        outside = re.sub(r"\s+", " ", re.sub(r"[^\w]+", " ", raw_title[:open_index])).strip()
        inside = re.sub(
            r"\s+", " ", re.sub(r"[^\w]+", " ", raw_title[open_index + 1:close_index]),
        ).strip()
        inside_primary = any(_title_term_present(term, inside) for term in primary)
        if inside_primary:
            known_skills = [str(value) for value in (skills or []) if str(value).strip()]
            return any(_title_term_present(skill, outside) for skill in known_skills)
    return any(_title_term_present(term, title) for term in primary) or (
        bool(search.get("allow_description_role_match"))
        and any(_title_term_present(term, str(item.get("description") or "").casefold()) for term in primary)
    )


def normalize_salary(salary: Any, salary_cfg: dict[str, Any]) -> Any:
    """Convert a foreign-currency range to the target currency with ``salary.fx``.

    ``fx = {USD = 80, EUR = 90}`` turns 3000-5000 USD into 240000-400000 RUR so
    the floor and priority checks compare like with like. The original numbers
    stay under ``original``. Without a rate the salary is returned unchanged.
    """
    if not isinstance(salary, dict) or not salary:
        return salary
    wanted = str(salary_cfg.get("currency") or "").upper()
    currency = str(salary.get("currency") or "").upper()
    rates = salary_cfg.get("fx") or {}
    if not wanted or not currency or currency == wanted or "original" in salary:
        return salary
    try:
        rate = float(rates.get(currency) or rates.get(currency.lower()) or 0)
    except (TypeError, ValueError):
        rate = 0.0
    if rate <= 0:
        return salary
    converted = dict(salary)
    for key in ("from", "to"):
        if salary.get(key) is not None:
            try:
                converted[key] = round(float(salary[key]) * rate)
            except (TypeError, ValueError):
                return salary
    converted["currency"] = wanted
    converted["original"] = {"from": salary.get("from"), "to": salary.get("to"), "currency": currency}
    return converted


def _salary_reaches(salary: dict[str, Any] | None, salary_cfg: dict[str, Any]) -> bool:
    """True when the published range reaches ``salary.priority_from`` in its currency."""
    try:
        target = int(salary_cfg.get("priority_from", 0) or 0)
    except (TypeError, ValueError):
        return False
    if not salary or target <= 0:
        return False
    wanted = str(salary_cfg.get("currency", "RUR")).upper()
    if str(salary.get("currency") or wanted).upper() != wanted:
        return False
    try:
        top = max(int(salary.get("to") or 0), int(salary.get("from") or 0))
    except (TypeError, ValueError):
        return False
    return top >= target


def route_resume(track_resume: str, candidate_resume: str, profile: dict[str, Any]) -> str:
    """Pick the HH resume for one vacancy.

    A reviewed profile that opts into per-role resumes routes by vacancy title
    (``choose_resume``); otherwise the track resume stays fixed.
    """
    apply_policy = profile.get("apply") or {}
    per_role = profile.get("reviewed") is True and apply_policy.get("allow_profile_resumes") is True
    if per_role and str(candidate_resume or "").strip():
        return str(candidate_resume).strip()
    return track_resume or candidate_resume


def choose_resume(title: str, profile: dict[str, Any]) -> str:
    resumes = profile.get("resumes", {})
    low = title.lower()
    if re.search(r"(?<![\w])(go|golang|го-разработчик)(?![\w])", low):
        return str(resumes.get("go", ""))
    if re.search(r"(?<![\w])(ml|machine learning|data scientist|nlp)(?![\w])", low):
        return str(resumes.get("ml", resumes.get("default", "")))
    # An AI/LLM title keeps the AI resume even when it also names Python;
    # only plain Python/backend titles go to the backend resume.
    if re.search(r"(?<![\w])(ai|ии|llm|genai|rag|mcp|agents?|агент\w*|нейросет\w*|gpt)(?![\w])", low):
        return str(resumes.get("ai_agent", resumes.get("default", "")))
    if any(x in low for x in ("python", "backend", "fastapi", "django", "бэкенд", "бекенд")):
        return str(resumes.get("python", resumes.get("default", "")))
    return str(resumes.get("ai_agent", resumes.get("default", "")))


def score_vacancy(raw: dict[str, Any], profile: dict[str, Any]) -> Candidate:
    candidate = normalize_vacancy(raw)
    historical_score = int(raw.get("score") or 0) if "score" in raw else None
    # Старые snapshots уже содержат score. Считаем его
    # авторитетным историческим значением: добавление новых keyword-баллов изменило бы
    # старые результаты при каждом чтении.
    if "score" in raw and not profile.get("rescore", False):
        resume = choose_resume(candidate.name, profile)
        return Candidate(**{**candidate.__dict__, "resume": resume, "score": historical_score,
                            "score_source": "legacy", "scorer_version": "legacy",
                            "legacy_score": historical_score, "decision": "pass"})

    text = f"{candidate.name} {candidate.description}".lower()
    rules = {**DEFAULT_SCORING, **profile.get("scoring", {})}
    search_rules = profile.get("search", {})
    role_terms = tuple(str(term).lower() for term in profile.get("role_terms", search_rules.get("role_terms", [])))
    required_role_terms = tuple(str(term).lower() for term in profile.get(
        "required_role_terms", search_rules.get("required_role_terms", [])))
    title_role_terms = tuple(str(term).lower() for term in profile.get(
        "title_role_terms", search_rules.get("title_role_terms", [])))
    primary_role_terms = tuple(str(term).lower() for term in profile.get(
        "primary_role_terms", search_rules.get("primary_role_terms", role_terms)))
    include_terms = tuple(str(term).lower() for term in profile.get(
        "include_terms", search_rules.get("include_terms", [])))
    title_excludes = tuple(str(term).lower() for term in profile.get(
        "exclude_titles", search_rules.get("exclude_titles", [])))
    incompatible_title_terms = tuple(str(term).lower() for term in profile.get(
        "incompatible_title_terms", search_rules.get("incompatible_title_terms", [])))
    title = candidate.name.lower()
    # Scores and rejection reasons in cached payloads belong to the previous
    # criteria. Carrying them into a rescore makes old exclusions permanent.
    reasons = [] if profile.get("rescore") else list(candidate.reasons)
    hard_killers = [] if profile.get("rescore") else list(candidate.hard_killers)
    soft_killers = [] if profile.get("rescore") else list(candidate.soft_killers)
    def matches(term: str, value: str) -> bool:
        escaped = re.escape(term.lower().strip())
        if not escaped:
            return False
        if re.fullmatch(r"[a-z0-9а-яё]+", term.lower().strip()) and len(term.strip()) <= 4:
            return bool(re.search(rf"(?<![\w]){escaped}(?![\w])", value))
        return term.lower() in value

    for term in rules["hard_killers"]:
        if matches(str(term), text):
            hard_killers.append(f"hard:{term}")
    for term in rules["noise_titles"]:
        if matches(str(term), title):
            hard_killers.append(f"noise:{term}")
    for term in title_excludes:
        if term and _title_excluded(term, title):
            # A job that actually builds agents and writes code can have DevOps
            # duties; pure DevOps vacancies are still outside the AI track.
            if term == "devops" and "разработ" in title and any(
                matches(signal, title) for signal in ("ai", "ии", "agent", "агент", "llm")
            ):
                continue
            hard_killers.append(f"preset_noise:{term}")
    if (any(matches(term, title) for term in incompatible_title_terms)
            and not any(matches(term, title) for term in primary_role_terms)):
        hard_killers.append("stack:title_incompatible")
    if required_role_terms and not any(matches(term, title) for term in required_role_terms):
        hard_killers.append("role:title_not_technical")
    description_role = (
        bool(search_rules.get("allow_description_role_match"))
        and any(matches(term, candidate.description.lower()) for term in primary_role_terms)
        and any(matches(term, title) for term in required_role_terms)
    )
    if title_role_terms and not any(matches(term, title) for term in title_role_terms) and not description_role:
        hard_killers.append("role:title_not_target")
    if role_terms and not any(matches(term, text) for term in role_terms):
        hard_killers.append("role:no_match")
    # An explicit leadership title is a hard-block regardless of the preset:
    # private campaign configs (including preset-based ones) may not carry a
    # lead pattern, and the owner's rule is that Lead/Head/Architect is out.
    if _LEAD_TITLE.search(candidate.name):
        hard_killers.append("hard:lead_title")
    if _description_incomplete(raw):
        # Without the vacancy body, only an explicit fact may reject: a
        # non-IT role family from the neutral dictionary, a lead title or an
        # incompatible stack.  Missing keywords prove nothing yet.
        outside_parentheticals = _PARENTHETICAL.sub(" ", candidate.name)
        if _coarse_title_noise(outside_parentheticals, search_rules):
            hard_killers.append("hard:non_it_title")
        hard_killers, title_only = _split_provisional_killers(hard_killers)
        soft_killers.extend(title_only)
    hot = [str(term) for term in rules["hot"] if matches(str(term), text)]
    high = [str(term) for term in rules["high"] if matches(str(term), text)]
    medium = [str(term) for term in rules["medium"] if matches(str(term), text)]
    preset_matches = [term for term in include_terms if matches(term, text)]
    for term in hot + high + medium + preset_matches:
        reasons.append(f"keyword:{term}")
    if candidate.is_remote:
        reasons.append("format:remote")
    if candidate.sb_risk in {"HIGH", "DEFENSE", "FINREG"}:
        soft_killers.append(f"security:{candidate.sb_risk.lower()}")
    if hard_killers:
        score = 0
        components = {"role": 0, "stack": 0, "duties": 0, "experience": 0, "salary": 0, "format": 0}
        component_evidence: dict[str, tuple[str, ...]] = {key: () for key in components}
        decision = "reject"
    else:
        role_component = 35 if any(matches(term, title) for term in primary_role_terms) else 20 if role_terms else 0
        stack_component = min(25, len(set(hot)) * 8 + len(set(high)) * 4 +
                             len(set(preset_matches) - set(hot) - set(high) - set(medium)) * 5)
        duties_component = min(15, len(set(medium)) * 2)
        experience_component = 8 if str(candidate.experience).lower() in {
            "noexperience", "between1and3", "нет опыта", "от 1 года до 3 лет"} else 0
        salary_component = 10 if candidate.salary else 0
        if salary_component and _salary_reaches(candidate.salary, search_rules.get("salary") or {}):
            # Published pay at or above the owner's priority level ranks first.
            salary_component += 5
        format_component = 5 if candidate.is_remote else 0
        components = {"role": role_component, "stack": stack_component, "duties": duties_component,
                      "experience": experience_component, "salary": salary_component, "format": format_component}
        component_evidence = {
            "role": tuple(dict.fromkeys(term for term in primary_role_terms + role_terms + title_role_terms
                                          if matches(term, title))),
            "stack": tuple(dict.fromkeys(hot + high + preset_matches)),
            "duties": tuple(dict.fromkeys(medium)),
            "experience": (str(candidate.experience),) if experience_component else (),
            "salary": (str(candidate.salary),) if salary_component else (),
            "format": ("remote",) if format_component else (),
        }
        score = sum(components.values())
        if candidate.sb_risk in {"HIGH", "DEFENSE", "FINREG"}:
            score = max(0, score - (15 if candidate.sb_risk == "HIGH" else 20))
            components["stack"] = max(0, components["stack"] - (15 if candidate.sb_risk == "HIGH" else 20))
            score = sum(components.values())
        description_text = candidate.description.lower()
        description_evidence = {term for term in hot + high + medium + preset_matches
                                if matches(term, description_text)}
        if not candidate.description.strip() or not description_evidence:
            score = min(score, 29)
            decision = "unknown"
            reasons.append("unknown:insufficient_description_evidence")
        duty_terms = search_rules.get("description_role_terms", [])
        if duty_terms and not any(matches(str(term), description_text) for term in duty_terms):
            score = min(score, 29)
            reasons.append("unknown:role_duties_not_verified")
        if any(matches(term, text) for term in ("cursor", "windsurf", "claude code", "vibe coding", "ai-native", "agentic")):
            reasons.append("signal:ai-assisted-workflow")
        if matches("ai", title):
            reasons.append("signal:title-ai")
        if matches("go", title):
            reasons.append("signal:title-go")
        decision = "pass" if score >= 30 else "unknown"
    return Candidate(**{**candidate.__dict__, "score": score,
                        "reasons": tuple(dict.fromkeys(reasons)), "resume": choose_resume(candidate.name, profile),
                        "hard_killers": tuple(dict.fromkeys(hard_killers)),
                        "soft_killers": tuple(dict.fromkeys(soft_killers)), "score_source": "calculated",
                        "components": components, "component_evidence": component_evidence,
                        "decision": decision, "scorer_version": "2", "legacy_score": historical_score})


def filter_candidates(raw_items: Iterable[dict[str, Any]], profile: dict[str, Any],
                      limit: int = 5, min_score: int = 0,
                      skip_high_security: bool = False,
                      blocked_ids: set[str] | None = None,
                      rescore: bool = False) -> list[Candidate]:
    result: list[Candidate] = []
    seen: set[str] = set()
    for raw in raw_items:
        scoring_profile = {**profile, "rescore": rescore}
        candidate = score_vacancy(raw, scoring_profile)
        if candidate.id in (blocked_ids or set()):
            continue
        if not candidate.id or candidate.id in seen:
            continue
        seen.add(candidate.id)
        text = f"{candidate.name} {candidate.description} {candidate.company}".lower()
        filter_decision = evaluate_search_filter(raw, profile.get("search", profile))
        if filter_decision.status != "pass":
            continue
        if candidate.decision != "pass" or candidate.score < min_score:
            continue
        if candidate.hard_killers:
            continue
        if skip_high_security and (candidate.sb_risk == "HIGH" or re.search(r"служба безопасности|security check", text)):
            continue
        result.append(candidate)
    result.sort(key=lambda x: (-x.score, x.id))
    return result[:max(0, limit)]


def prioritize_for_enrichment(raw_items: Iterable[dict[str, Any]], profile: dict[str, Any],
                              limit: int = 100) -> list[Candidate]:
    """Выбирает карточки, которым нужно дочитать полное описание.

    Для карточек без полного текста решает только грубый title-префильтр:
    явный не-IT мусор (продажи, маркетинг, курьер, HR, QA, 1С, Java-only и т.п.)
    отбрасывается, а всё остальное ставится в очередь. Полный скоринг и
    зарплатные ограничения намеренно не применяются: пока нет описания, они
    опираются на неполный сниппет и выкидывают настоящих технических
    кандидатов. Финальное решение всё равно принимает :func:`filter_candidates`.
    """
    result: list[Candidate] = []
    seen: set[str] = set()
    for raw in raw_items:
        candidate = score_vacancy(raw, profile)
        search = profile.get("search", profile)
        if not candidate.id or candidate.id in seen:
            continue
        if _coarse_title_noise(candidate.name, search):
            continue
        if not _has_full_description(raw):
            # No body yet: title-only role/stack killers are not evidence and
            # must not starve the enrichment queue. The coarse prefilter above
            # already dropped obvious junk; everything else is worth a detail
            # fetch. The final decision still comes from filter_candidates once
            # the full description exists.
            seen.add(candidate.id)
            result.append(candidate)
            continue
        if candidate.hard_killers:
            continue
        decision = evaluate_search_filter(raw, search)
        if decision.status == "reject":
            continue
        seen.add(candidate.id)
        result.append(candidate)
    # Provisional HH snippets often cap scores at 29 before full enrichment.
    # Rank by underlying role/stack evidence instead of treating every
    # provisional candidate as equally valuable and sorting by old ID.
    def enrichment_rank(candidate: Candidate) -> tuple[int, int, int, str]:
        evidence = candidate.components
        preliminary = sum(int(value) for value in evidence.values())
        role = int(evidence.get("role", 0))
        salary = int(evidence.get("salary", 0))
        return (-preliminary, -role, -salary, candidate.id)

    result.sort(key=enrichment_rank)
    return result[:max(0, limit)]


def _has_full_description(raw: dict[str, Any]) -> bool:
    return (str(raw.get("description_status") or "") == "ok"
            and bool(str(raw.get("description") or "").strip()))


_ENRICHMENT_NOISE_TITLE = re.compile(
    r"(?i)(?<![a-zа-яё0-9])(?:"
    r"курьер|courier|водител|driver|недвижим|риэлтор|real estate|"
    r"hr|hrbp|рекрут|recruit|talent|sourcer|подбор\w* персонал|кадр|"
    r"sales|продаж|продавец|sdr|bdr|business development|развити\w* бизнес|"
    r"привлечени|account manager|аккаунт[- ]?менеджер|manager|менеджер|"
    r"cmo|cpo|маркетолог|маркетинг|marketing|smm|seo|link builder|линкбилдер|"
    r"директ|ppc|таргет|performance|growth|media.?buyer|медиабайер|медиабаинг|"
    r"бренд|реклам|арт-?директор|"
    r"support|поддержк|техподдержк|call.?center|колл[- ]?центр|оператор|"
    r"юрист|lawyer|legal|договорн|бухгалтер|accountant|экономист|финанс|контролер|"
    r"дизайнер|designer|artist|художник|видеомонтаж|монтажер|"
    r"копирайтер|copywriter|редактор|\bwriter|писател|переводчик|translator|"
    r"ассистент|assistant|секретар|помощник|амбассадор|ambassador|"
    r"продюсер|producer|сценарист|content creator|контент-?менеджер|"
    r"контент-?креатор|креатор|креатив|"
    r"логист(?![a-zа-яё0-9])|закупк|снабжен|координатор|coordinator|"
    r"преподавател|учител|тренер|mentor|ментор|наставник|методист|методолог|"
    r"product owner(?![a-zа-яё0-9])|product builder|product manager|"
    r"владелец продукт|продакт|"
    r"продуктолог|product lead(?![a-zа-яё0-9])|"
    r"project manager|проектн\w* менедж|delivery manager|"
    r"аналитик(?![a-zа-яё0-9])|анализ(?![a-zа-яё0-9])|analyst|"
    r"devops|девопс|sre|site reliability|security|безопасн|пентест|pentest|"
    r"appsec|администратор|"
    r"qa|тестиров|quality assurance|sdet|автотест|aso|"
    r"1с|1c|bitrix|битрикс|"
    r"руководител|начальник|лидер|тимлид|team lead(?![a-zа-яё0-9])|"
    r"tech lead(?![a-zа-яё0-9])|lead(?![a-zа-яё0-9])|head of|"
    r"architect(?![a-zа-яё0-9])|архитектор|технический директор|\bcto\b|principal|"
    r"director(?![a-zа-яё0-9])|"
    r"директор(?![a-zа-яё0-9])|chief|owner(?![a-zа-яё0-9])|владелец|"
    r"trader|трейдер|технолог|мониторинг|клиническ|трафик|"
    r"биолог|ботаник|миколог|зоолог|палеонтолог|эколог|медицин|врач|"
    r"geo[- ]?специалист|партн|консультант|эксперт(?![a-zа-яё0-9])|"
    r"доступ(?![a-zа-яё0-9])"
    r")"
)
_LANGUAGE_ONLY_TITLE = re.compile(
    r"(?i)(?<![a-z0-9])"
    r"(?:java|javascript|php|\.net|c#|c\+\+|с\+\+|rust|kotlin|scala|swift|delphi|dart|elixir)"
    r"(?![a-z0-9])"
)
_AI_PYTHON_SIGNAL = re.compile(
    r"(?i)(?:python|fastapi|django|flask|asyncio|\bai\b|\bии\b|llm|rag|agent|агент|"
    r"genai|mcp|нейросет|mlops|\bml\b|nlp|вайб|vibe|data scien|машинн)"
)


def _coarse_title_noise(title: str, search: dict[str, Any]) -> bool:
    """Грубый title-префильтр: явный не-IT мусор не тратит detail-бюджет.

    Намеренно НЕ применяет полные приватные ``exclude_titles`` /
    ``exclude_title_patterns`` из search-конфига. Те правила выкалиброваны под
    полный скоринг и на коротком provisional-сниппете дают ложные срабатывания
    (например, HR-термин «обучению» выкидывал «разработчик по машинному
    обучению»). Здесь решает только нейтральный словарь очевидно не-инженерных
    ролей плюс недешёвый язык/стек без AI/Python-сигнала. Цель — не пропустить
    технического кандидата, а не отсечь всё нецелевое точно: финальный отбор
    всё равно делает :func:`filter_candidates` по полному описанию.
    """
    raw_title = str(title or "")
    text = raw_title.casefold()
    if _ENRICHMENT_NOISE_TITLE.search(raw_title):
        return True
    incompatible = [str(term) for term in search.get("incompatible_title_terms", []) or []
                    if str(term).strip()]
    primary = [str(term) for term in search.get("primary_role_terms", []) or []
               if str(term).strip()]
    if (incompatible and any(_title_term_present(term, text) for term in incompatible)
            and not any(_title_term_present(term, text) for term in primary)):
        return True
    return bool(_LANGUAGE_ONLY_TITLE.search(raw_title)
                and not _AI_PYTHON_SIGNAL.search(raw_title))


def matches_search_filters(raw: dict[str, Any], search: dict[str, Any]) -> bool:
    """Совместимое булево представление :func:`evaluate_search_filter`."""
    return evaluate_search_filter(raw, search).status == "pass"


def evaluate_search_filter(raw: dict[str, Any], search: dict[str, Any]) -> FilterDecision:
    """Применяет неранговые ограничения без изменения вакансии.

    ``unknown`` возвращается, когда строгому условию нужно поле, отсутствующее
    в snapshot. Такие строки можно оставить для ручной проверки, но нельзя
    показывать как подтверждённое совпадение.
    """
    candidate = normalize_vacancy(raw)
    reasons: list[str] = []
    fields: list[str] = []
    if search.get("only_remote") and not candidate.is_remote:
        # Stage 2: only an explicit office format rejects.  A missing format, a
        # hybrid schedule or a passing office mention is an unverified fact, so
        # it goes to review instead of being discarded.
        if "office" in candidate.work_format:
            return FilterDecision("reject", ("remote:not_matching",), ("work_format", "schedule"))
        return FilterDecision("unknown", ("remote:not_verified",), ("work_format", "schedule"))
    if search.get("only_remote"):
        reasons.append("remote:verified")
        fields.extend(("work_format", "schedule"))
    allowed_formats = {str(value).lower() for value in search.get("work_formats", [])}
    if allowed_formats:
        fields.append("work_format")
        if not candidate.work_format:
            return FilterDecision("unknown", ("work_format:not_provided",), tuple(fields))
        if not set(candidate.work_format) & allowed_formats:
            return FilterDecision("reject", ("work_format:not_matching",), tuple(fields))
        reasons.append("work_format:matching")
    allowed_experience = {str(value).lower() for value in search.get("experience", {}).get("allowed", [])}
    if allowed_experience:
        fields.append("experience")
        if not candidate.experience:
            return FilterDecision("unknown", ("experience:not_provided",), tuple(fields))
        if str(candidate.experience).lower() not in allowed_experience:
            return FilterDecision("reject", ("experience:not_matching",), tuple(fields))
        reasons.append("experience:matching")
    salary_cfg = search.get("salary", {})
    if salary_cfg:
        fields.append("salary")
        salary = candidate.salary or {}
        missing = str(salary_cfg.get("missing", "include"))
        if not salary:
            if missing == "exclude":
                return FilterDecision("reject", ("salary:missing_excluded",), tuple(fields))
            if missing == "only":
                return FilterDecision("pass", ("salary:missing_only",), tuple(fields))
            return FilterDecision("pass", ("salary:missing_allowed",), tuple(fields))
        if missing == "only":
            return FilterDecision("reject", ("salary:known_excluded_by_only",), tuple(fields))
        wanted_currency = str(salary_cfg.get("currency", "")).upper()
        currency = str(salary.get("currency", "")).upper()
        if wanted_currency and not currency:
            return FilterDecision("unknown", ("salary:currency_unknown",), tuple(fields))
        if wanted_currency and currency != wanted_currency:
            # E.g. USD listings in the Russian HH feed: do not compare
            # 3000 USD numerically with 120000 RUR or discard a good AI role.
            return FilterDecision("unknown", ("salary:currency_mismatch_check",), tuple(fields))
        minimum = int(salary_cfg.get("from", 0) or 0)
        if minimum:
            lower = salary.get("from")
            upper = salary.get("to")
            policy = str(salary_cfg.get("policy", "possible"))
            if policy == "guaranteed":
                if lower is None:
                    return FilterDecision("unknown", ("salary:lower_bound_unknown",), tuple(fields))
                if int(lower) < minimum:
                    return FilterDecision("reject", ("salary:guaranteed_below_threshold",), tuple(fields))
            else:
                if lower is None and upper is None:
                    return FilterDecision("unknown", ("salary:range_unknown",), tuple(fields))
                if upper is None and lower is not None and int(lower) < minimum:
                    # "from 100k" has no ceiling: it may still overlap a 120k
                    # target, but cannot be advertised as verified salary.
                    # ``open_range_min`` is the owner's accepted open floor.
                    open_min = int(salary_cfg.get("open_range_min", 0) or 0)
                    if open_min and int(lower) >= open_min:
                        return FilterDecision("pass", ("salary:open_range_accepted",), tuple(fields))
                    # "from 60k" with no ceiling is not a real chance at the target.
                    reject_below = int(salary_cfg.get("open_range_reject_below", 0) or 0)
                    if reject_below and int(lower) < reject_below:
                        return FilterDecision("reject", ("salary:open_range_too_low",), tuple(fields))
                    return FilterDecision("unknown", ("salary:open_range_below_target",), tuple(fields))
                if max(int(lower or 0), int(upper or 0)) < minimum:
                    return FilterDecision("reject", ("salary:possible_below_threshold",), tuple(fields))
        if salary.get("gross") is None and "gross" in salary:
            reasons.append("salary:gross_net_unknown")
        reasons.append("salary:matching")
    return FilterDecision("pass", tuple(reasons), tuple(dict.fromkeys(fields)))
