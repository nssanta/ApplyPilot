"""Stage 2: education and English must never hard-reject on a vague mention.

Every text below is a verbatim, de-identified excerpt from the private vacancy
store (``private/data/applypilot.sqlite3``, read-only SELECT).  The rule from
the owner: a ``REJECT`` needs an explicit fact; "желательно", "будет плюсом",
doubtful English or documentation reading means REVIEW or no signal at all.
"""

from __future__ import annotations

from applypilot.campaigns import _review_problems
from applypilot.decision import (
    decide_row,
    education_requirement,
    english_requirement,
    resolve_problem,
)

PROFILE = {
    "english_level": "A2",
    "has_degree": False,
    "experience_years": 6,
}
SEARCH = {
    "days": 30,
    "only_remote": True,
    "salary": {"from": 100000, "missing": "include"},
}

# 139639071 «AI Automation Engineer / Скайтек», score 87.
SKAYTECH_REQUIREMENTS = (
    "Требования: Высшее образование в области информатики и вычислительной техники "
    "Знание ООП, структур данных и алгоритмов Понимание принципов работы сетей, HTTP и API "
    "Уверенное знание одного или нескольких языков программирования "
    "Опыт использования LLM, AI-инструментов Claude Code, Codex и других "
    "Умение быстро и качественно решать поставленные задачи "
    "Умение четко формулировать и выражать свои мысли Высшее образование "
    "Желание решать интересные задачи современными инструментами"
)

# 32727 / 36346: "Advanced expertise in Python" is a skill, not an English level.
ADVANCED_PYTHON = (
    "We’re looking for candidates with: 3+ years of hands-on experience in ML. "
    "Advanced expertise in Python and its ML ecosystem (NumPy, pandas, scikit-learn, "
    "XGBoost, CatBoost, Seaborn, etc.). Strong skills in SQL and Spark, including "
    "advanced features like complex joins, subqueries, CTEs, and window functions."
)
UPPER_INTERMEDIATE_ENGLISH = (
    "Proficiency in writing clean, efficient, and scalable Python code. "
    "Verbal and written English at Upper-Intermediate level or above."
)

# 26676: "Linux advanced user" and "Gitlab/Git advanced user".
LINUX_ADVANCED = (
    "Multi-threaded programming experience. Linux advanced user. "
    "Hands-on Docker+Kubernetes experience. Gitlab/Git advanced user. "
    "Good written and spoken English to communicate efficiently with other teams."
)

# 32301: "other advanced initiatives" and a degree in a requirements list.
ADVANCED_INITIATIVES = (
    "As an experienced Data Engineer, you will take on challenging projects that drive "
    "the evolution of our data platform, including complex dataset assembly, data "
    "warehousing, and other advanced initiatives. The role is based in Kuala Lumpur."
)


def _item(vacancy_id: str, **overrides):
    item = {
        "id": vacancy_id,
        "name": "AI Automation Engineer",
        "description": "Build LLM agents and RAG services with Python. Remote.",
        "description_status": "ok",
        "score": 87,
        "score_decision": "pass",
        "filter_status": "pass",
        "filter_reasons": [],
        "problems": [],
        "review_lane": "FIT",
        "auto_apply_eligible": True,
        "review_state": "UNREVIEWED",
        "application_state": "NOT_STARTED",
    }
    item.update(overrides)
    return item


# ---------------------------------------------------------------------------
# Education: optional wording creates no problem at all
# ---------------------------------------------------------------------------


def test_degree_will_be_a_plus_creates_no_education_problem() -> None:
    # 138558007, real wording: "Высшее образование (... будет плюсом)".
    text = (
        "Высшее образование (образование по профильным специальностям будет плюсом) "
        "или эквивалентный практический опыт"
    )
    assert education_requirement(text) is None
    assert "education:requirement_check" not in _review_problems(
        {"name": "Инженер по автоматизации AI-агентов", "description": text}, {},
    )


def test_degree_desirable_in_a_field_is_optional() -> None:
    # 1000169469 and 6abe4e3cde1118e3130f9d3f.
    assert education_requirement(
        "Высшее образование (желательно законченное техническое)"
    ) is None
    assert education_requirement(
        "Высшее образование, желательно в области сельского хозяйства или IT-направления."
    ) is None


def test_degree_mentioned_with_preferred_word_is_optional() -> None:
    # 12127 and 22852, real English wording.
    assert education_requirement(
        "Bachelor’s/University degree, Master’s degree preferred."
    ) is None
    assert education_requirement(
        "Bachelor’s degree in Economics, Finance, Statistics (preferred)."
    ) is None
    assert education_requirement(
        "Nice to have Bachelor of Science in Mechanical, Electrical, Computer Engineering."
    ) is None


def test_degree_mandatory_is_detected_as_a_signal() -> None:
    # 1000169533 and 6ae19771a101cadd7807c45a, real wording.
    assert education_requirement("Высшее образование - обязательно!") is not None
    assert education_requirement(
        "Обязательные требования: - Высшее образование — обязательно."
    ) is not None
    assert "education:requirement_check" in _review_problems(
        {"name": "Data Scientist", "description": "Высшее образование - обязательно!"}, {},
    )


def test_missing_degree_is_review_never_a_hard_block() -> None:
    status, reason = resolve_problem(
        "education:requirement_check",
        _item("skaytech", name="AI Automation Engineer", description=SKAYTECH_REQUIREMENTS),
        profile=PROFILE,
    )
    assert status == "review"
    assert "degree" in reason


def test_degree_requirement_is_resolved_when_the_profile_has_one() -> None:
    status, _ = resolve_problem(
        "education:requirement_check",
        _item("with-degree", description=SKAYTECH_REQUIREMENTS),
        profile={**PROFILE, "has_degree": True},
    )
    assert status == "resolved"


def test_optional_degree_problem_from_an_old_row_resolves_instead_of_blocking() -> None:
    # Rows stored before this fix still carry the problem; the resolver must
    # treat the optional wording as resolved rather than forcing a human stop.
    status, _ = resolve_problem(
        "education:requirement_check",
        _item(
            "legacy-optional",
            description=(
                "Высшее образование (образование по профильным специальностям "
                "будет плюсом) или эквивалентный практический опыт"
            ),
        ),
        profile=PROFILE,
    )
    assert status == "resolved"


# ---------------------------------------------------------------------------
# Education: the real strong vacancy must not be hard-rejected
# ---------------------------------------------------------------------------


def test_skaytech_139639071_is_not_hard_rejected_by_education() -> None:
    decision = decide_row(
        _item("139639071", name="AI Automation Engineer", description=SKAYTECH_REQUIREMENTS,
              problems=["education:requirement_check"]),
        search=SEARCH,
        profile=PROFILE,
    )
    assert decision.action != "REJECT"
    assert decision.action == "REVIEW"
    assert "education:requirement_check" in decision.reason


def test_skaytech_139639071_can_still_apply_when_the_owner_approves() -> None:
    decision = decide_row(
        _item("139639071", name="AI Automation Engineer", description=SKAYTECH_REQUIREMENTS,
              problems=["education:requirement_check"], review_state="UNREVIEWED"),
        search=SEARCH,
        profile=PROFILE,
    )
    assert decision.blockers == (
        "education:requirement_check: vacancy mentions a degree; confirm the practical equivalent",
    )


def test_skaytech_139639071_owner_approval_is_not_blocked_by_education() -> None:
    from applypilot.decision import is_owner_approval, owner_hard_blockers

    # The live row is APPROVED with READY_TO_APPLY in the ai track.
    row = _item(
        "139639071", name="AI Automation Engineer", description=SKAYTECH_REQUIREMENTS,
        problems=["education:requirement_check"], review_state="APPROVED",
        review_reason="owner approved", application_state="READY_TO_APPLY",
        global_application_state="READY_TO_APPLY",
    )
    assert is_owner_approval(row) is True
    assert owner_hard_blockers(row, search=SEARCH, profile=PROFILE) == []
    decision = decide_row(row, search=SEARCH, profile=PROFILE)
    assert decision.action == "APPLY"
    assert decision.reason_code == "owner_approved"


# ---------------------------------------------------------------------------
# English: a level only counts next to English / английский
# ---------------------------------------------------------------------------


def test_advanced_python_is_not_an_english_requirement() -> None:
    # 32727 and 36346.
    assert english_requirement(ADVANCED_PYTHON) is None
    assert "language:english_requirement_check" not in _review_problems(
        {"name": "ML Engineer / Data Scientist", "description": ADVANCED_PYTHON}, {},
    )


def test_linux_and_git_advanced_are_not_an_english_requirement() -> None:
    # 26676: the only English sentence has no level token at all.
    requirement = english_requirement(LINUX_ADVANCED)
    assert requirement is None
    assert "language:english_requirement_check" not in _review_problems(
        {"name": "Engineering Lead (Full-stack / Backend)", "description": LINUX_ADVANCED}, {},
    )


def test_other_advanced_initiatives_is_not_an_english_requirement() -> None:
    # 32301.
    assert english_requirement(ADVANCED_INITIATIVES) is None


def test_english_level_from_a_title_and_description_pair_is_detected() -> None:
    requirement = english_requirement(UPPER_INTERMEDIATE_ENGLISH)
    assert requirement is not None
    assert requirement.token.casefold().replace("-", " ") == "upper intermediate"
    assert requirement.level == 4
    # "Upper-Intermediate level or above" has no must-have wording, so it is a
    # REVIEW signal, not a hard block.
    assert requirement.binding is False


def test_advanced_python_alone_does_not_block_a_real_vacancy() -> None:
    decision = decide_row(
        _item(
            "32727-like", name="ML Engineer / Data Scientist",
            description=ADVANCED_PYTHON,
            problems=["language:english_requirement_check"],
            score=86,
        ),
        search=SEARCH,
        profile=PROFILE,
    )
    assert decision.action == "APPLY"


def test_upper_intermediate_without_must_have_is_review_not_reject() -> None:
    decision = decide_row(
        _item(
            "32727", name="ML Engineer / Data Scientist",
            description=f"{ADVANCED_PYTHON} {UPPER_INTERMEDIATE_ENGLISH}",
            problems=["language:english_requirement_check"],
            score=86,
        ),
        search=SEARCH,
        profile=PROFILE,
    )
    # "English at Upper-Intermediate level or above" has no explicit must-have,
    # so a human confirms it instead of an automatic hard reject.
    assert decision.action == "REVIEW"
    assert decision.action != "REJECT"
    assert "Upper-Intermediate" in decision.reason
    assert "Python" not in decision.reason


def test_bare_advanced_word_without_english_word_never_blocks() -> None:
    for text in (
        "Advanced expertise in Python and its ML ecosystem.",
        "Linux advanced user.",
        "other advanced initiatives",
    ):
        status, _ = resolve_problem(
            "language:english_requirement_check",
            _item("noise", description=text),
            profile=PROFILE,
        )
        assert status == "resolved"


def test_explicit_english_requirement_blocks_a_lower_candidate() -> None:
    # 138009120: "Fluent ... English (B2+ level)" carries an explicit C-level
    # label, so it blocks; a bare "English — B2+" (6abb...) stays in review.
    requirement = english_requirement("Fluent or proficient technical English (B2+ level).")
    assert requirement is not None and requirement.binding is True
    status, _ = resolve_problem(
        "language:english_requirement_check",
        _item("hard-english", description="Fluent or proficient technical English (B2+ level)."),
        profile=PROFILE,
    )
    assert status == "block"
    bare_b2 = english_requirement(
        "A portfolio with relevant case studies; English — B2+ ."
    )
    assert bare_b2 is not None and bare_b2.binding is False
    assert resolve_problem(
        "language:english_requirement_check",
        _item("bare-b2", description="A portfolio with relevant case studies; English — B2+ ."),
        profile=PROFILE,
    )[0] == "review"


def test_english_as_a_plus_is_never_a_hard_block() -> None:
    # 138715835 / 138672281 real wording.
    for text in (
        "Английский Английский на уровне C1 БУДЕТ ПЛЮСОМ",
        "Разговорный английский на уровне B2 и выше БУДЕТ ПЛЮСОМ",
    ):
        assert english_requirement(text) is None
        status, _ = resolve_problem(
            "language:english_requirement_check",
            _item("plus", description=text),
            profile=PROFILE,
        )
        assert status == "resolved"


def test_documentation_reading_english_is_not_a_required_level() -> None:
    # 138705920, 138232276 and 138559857, real wording.
    for text in (
        "Английский — чтение технической документации по моделям (в т.ч. Hugging Face).",
        "Английский — на уровне чтения технической документации.",
        "Английский, достаточный для свободного чтения документации и письменного общения.",
    ):
        requirement = english_requirement(text)
        if requirement is not None:
            assert requirement.binding is False
        assert "language:english_requirement_check" not in _review_problems(
            {"name": "AI-инженер", "description": text}, {},
        )


def test_a_vague_level_keeps_the_candidate_in_review() -> None:
    status, reason = resolve_problem(
        "language:english_requirement_check",
        _item("needs-human", description="Good written and spoken English (advanced)."),
        profile=PROFILE,
    )
    assert status == "review"
    assert "must-have" in reason


def test_vague_english_without_a_level_never_produces_a_problem() -> None:
    # 26676's "Good written and spoken English ..." has no level token.
    assert english_requirement("Good written and spoken English.") is None


# ---------------------------------------------------------------------------
# Remote: an unverified format is REVIEW, not REJECT
# ---------------------------------------------------------------------------


def test_unverified_remote_with_filter_unknown_is_review() -> None:
    decision = decide_row(
        _item(
            "remote-unknown",
            description="Build LLM agents. Work format is discussed during the interview.",
            filter_status="unknown",
            filter_reasons=["remote:not_verified", "publication:time_not_verified"],
            problems=["geo:remote_not_verified"],
        ),
        search=SEARCH,
        profile=PROFILE,
    )
    assert decision.action == "REVIEW"
    assert decision.action != "REJECT"


def test_unverified_remote_in_a_reject_filter_status_is_review() -> None:
    decision = decide_row(
        _item(
            "remote-reject",
            description="Build LLM agents. Details are discussed during the interview.",
            filter_status="reject",
            filter_reasons=["remote:not_verified"],
            problems=["geo:remote_not_verified"],
        ),
        search=SEARCH,
        profile=PROFILE,
    )
    assert decision.action == "REVIEW"


def test_remote_mismatch_still_rejects() -> None:
    decision = decide_row(
        _item(
            "remote-mismatch",
            filter_status="reject",
            filter_reasons=["remote:not_matching"],
            problems=[],
        ),
        search=SEARCH,
        profile=PROFILE,
    )
    assert decision.action == "REJECT"


def test_remote_verified_listing_resolves_the_problem() -> None:
    decision = decide_row(
        _item(
            "remote-ok",
            description="Fully remote AI team building LLM agents.",
            filter_status="unknown",
            filter_reasons=["remote:not_verified"],
            problems=["geo:remote_not_verified"],
        ),
        search=SEARCH,
        profile=PROFILE,
    )
    assert decision.action == "APPLY"
    assert any(value.startswith("geo:remote_not_verified") for value in decision.resolved)


# ---------------------------------------------------------------------------
# Synthetic core-text cases (no private data needed)
# ---------------------------------------------------------------------------


def test_synthetic_education_optionality_markers() -> None:
    for text in (
        "Высшее образование будет плюсом.",
        "Высшее образование приветствуется.",
        "Высшее образование преимуществом будет.",
        "Bachelor degree is a plus.",
        "Bachelor degree is nice to have.",
        "Bachelor degree is preferred.",
    ):
        assert education_requirement(text) is None, text


def test_synthetic_education_mandatory_markers() -> None:
    for text in (
        "Высшее образование обязательно.",
        "Требуется высшее образование.",
        "Bachelor degree required.",
        "Master's degree is required for this role.",
    ):
        assert education_requirement(text) is not None, text


def test_synthetic_english_levels_need_the_english_word() -> None:
    assert english_requirement("Advanced Python skills.") is None
    assert english_requirement("Upper-Intermediate is expected from the team lead.") is None
    assert english_requirement("English B2 required.") is not None
    assert english_requirement("Английский язык на уровне B2.") is not None


# ---------------------------------------------------------------------------
# Fix 1: an optional section ("Будет преимуществом ... Мы предлагаем") makes
# every mention inside it optional, even when the marker is far away.
# ---------------------------------------------------------------------------

# 138071875, real wording: the English level sits ~350 chars after the
# "Будет преимуществом" heading, so the local +-90 window cannot see it.
BENEFITS_BLOCK = (
    "Требования Опыт коммерческой разработки: от 4 лет. Уверенный Python: async, "
    "FastAPI, Django, Flask. Опыт с Docker, Git, Linux, CI/CD. "
    "Технический английский — чтение документации, переписка, созвоны. "
    "Будет преимуществом Стеки на проектах разные, откликайтесь! "
    "Опыт в высоконагруженных системах. Kubernetes, Helm, Terraform, Ansible. "
    "Kafka, RabbitMQ, NATS. Опыт миграций, работы с легаси, монорепозиториями. "
    "Cloud: AWS / GCP / Azure / Yandex Cloud. Опыт в финтехе, e-commerce, SaaS, ML. "
    "Вклад в open source. Опыт менторства, техлидства, архитектурных ревью. "
    "Английский B2+. Опыт работы в продуктовых командах и/или стартапах. "
    "Мы предлагаем: Удалённый формат работы. Оформление по Самозанятости или ИП."
)


def test_english_inside_a_benefits_block_is_a_preference_not_a_block() -> None:
    requirement = english_requirement(BENEFITS_BLOCK, "Python + JS/TS + Go-разработчик")
    assert requirement is not None
    assert requirement.preference is True
    assert requirement.binding is False
    # A preference must never hard-block even a lower-level candidate.
    assert resolve_problem(
        "language:english_requirement_check",
        _item("138071875", description=BENEFITS_BLOCK),
        profile=PROFILE,
    ) == ("resolved", "English is a preference in the listing, not a requirement")
    assert english_requirement("Требования: Английский B2+.") is not None


def test_english_after_the_mandatory_heading_closes_the_benefits_block() -> None:
    # The optional block ends at "Требования", so a level after it is binding.
    text = "Будет преимуществом: Kubernetes. Требования: Английский B2 required."
    requirement = english_requirement(text)
    assert requirement is not None
    assert requirement.preference is False
    assert requirement.binding is True


def test_education_inside_a_benefits_block_is_optional() -> None:
    text = (
        "Требования: Python, FastAPI. Будет преимуществом Высшее профильное "
        "образование, опыт менторства, вклад в open source, знания Kubernetes."
    )
    assert education_requirement(text) is None


# ---------------------------------------------------------------------------
# Fix 1b: Upper-Intermediate / B2 without a must-have wording is REVIEW.
# ---------------------------------------------------------------------------


def test_upper_intermediate_and_bare_b2_need_a_must_have_to_bind() -> None:
    for text in (
        "Verbal and written English at Upper-Intermediate level or above.",
        "Английский на уровне Upper-Intermediate.",
        "English — B2+ .",
        "A portfolio with relevant case studies; English — B2+ .",
    ):
        requirement = english_requirement(text)
        assert requirement is not None, text
        assert requirement.binding is False, text
        assert resolve_problem(
            "language:english_requirement_check",
            _item("soft", description=text),
            profile=PROFILE,
        )[0] == "review", text


def test_explicit_must_have_and_c_level_labels_still_bind() -> None:
    for text in (
        "English B2 required.",
        "English at B2 level is mandatory.",
        "Английский не ниже B2.",
        "Английский от B2 и выше.",
        "Свободный английский.",
        "English C1.",
        "Fluent or proficient technical English (B2+ level).",
    ):
        requirement = english_requirement(text)
        assert requirement is not None, text
        assert requirement.binding is True, text


# ---------------------------------------------------------------------------
# Fix 2: a calendar year is a date, not a minimum years-of-experience.
# ---------------------------------------------------------------------------


def test_calendar_years_are_not_minimum_experience() -> None:
    from applypilot.decision import _minimum_experience

    for text in (
        "Опыт работы с 2022 года.",
        "Опыт в Python с 2022 года.",
        "Начинал в 2019 году, опыт большой.",
        "Founded in 2015. We are hiring engineers.",
    ):
        assert _minimum_experience({"description": text}) is None, text


def test_real_years_of_experience_are_still_read() -> None:
    from applypilot.decision import _minimum_experience

    assert _minimum_experience(
        {"description": "Опыт коммерческой разработки: от 4 лет."}
    ) == 4.0
    assert _minimum_experience(
        {"description": "Required experience: 5 years in Python."}
    ) == 5.0


# ---------------------------------------------------------------------------
# Fix 3: remote *access/support* infrastructure is not a remote work format.
# ---------------------------------------------------------------------------


def test_remote_access_infrastructure_is_not_a_remote_work_format() -> None:
    from applypilot.decision import _remote_is_explicit

    for text in (
        "Протоколы маршрутизации, безопасности и удаленного доступа (OSPF, BGP, IPsec).",
        "с использованием средств удаленного доступа (Terminal Server, RDP).",
        "VPN, компьютерных сетей и технологий удаленного доступа.",
        "Обслуживание удалённых серверов и инфраструктуры.",
        "Удалённое подключение к рабочему месту клиента.",
        "Удаление аккаунта по запросу.",
    ):
        assert _remote_is_explicit({"description": text}) is False, text


def test_real_remote_wording_is_still_explicit() -> None:
    from applypilot.decision import _remote_is_explicit

    for text in (
        "Удалённая работа, гибкий график.",
        "Работа удалённо, полный день.",
        "Удалённый формат работы.",
        "Ищем инженера в удалённую команду.",
        "Remote-first team, work from home.",
        "Удалёнка.",
    ):
        assert _remote_is_explicit({"description": text}) is True, text
