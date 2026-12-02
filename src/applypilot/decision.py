"""Generic per-vacancy decision engine.

The scanner produces evidence (score, filters, problems, description).  This
module turns that evidence into one explicit action per vacancy/track:

``APPLY``   - send or prepare to send now;
``REVIEW``  - a human must confirm a missing fact;
``REJECT``  - a hard criterion is not met;
``APPLIED`` - the channel already has a confirmed/ambiguous application;
``BLOCKED`` - the channel cannot be automated safely.

Only policy-approved soft unknowns are auto-approved.  Personal claims are
never invented: an unknown language level, degree or skill becomes ``REVIEW``
unless the private profile contains an explicit fact that resolves it.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from .scoring import auto_apply_title_eligible
from .storage import AUTO_APPROVAL_REASON, Store

DECISION_ACTIONS = {"APPLY", "REVIEW", "REJECT", "APPLIED", "BLOCKED"}
TERMINAL_APPLICATION_STATES = {"APPLIED_CONFIRMED", "ALREADY_APPLIED", "UNKNOWN"}
WORKFLOW_STATES = {"NEEDS_FORM", "NEEDS_LETTER", "NEEDS_MANUAL"}
# Reasons that may legitimately stand on an ``APPROVED`` row.  Everything else
# is a relevance demotion that a rescan/sweep must never apply to a row a human
# already approved: the operator inspected the card and the vacancy is still
# sendable.  Terminal facts (an existing application, an archived/closed
# listing, an explicit owner veto, or a workflow stop) are the only exceptions.
APPROVED_STANDING_REASONS = frozenset({
    "already_attempted",
    "unknown_quarantine",
    "channel_already_used",
    "external_ats",
    "owner_skip",
    "workflow_needs_form",
    "workflow_needs_letter",
    "workflow_needs_manual",
    "duplicate_job_group",
})
PRESERVED_APPROVAL_REASON = "owner_approved_preserved"

DEFAULT_DECISION_POLICY: dict[str, Any] = {
    "auto_approve": True,
    "allow_missing_salary": True,
    "allow_unknown_publication": True,
    "allow_stretch_grade": False,
    "soft_unknowns": (
        "salary:unpublished",
        "salary:missing_allowed",
        "salary:unpublished_not_verified",
        "publication:time_not_verified",
        "publication:outside_requested_window",
    ),
    # A listing older than the scan window is still open while search keeps
    # returning it.  Only rows unseen for longer than this stay rejected.
    "window_reject_max_unseen_days": 14,
}


@dataclass(frozen=True)
class Decision:
    action: str
    reason_code: str
    reason: str = ""
    auto_approve: bool = False
    resolved: tuple[str, ...] = ()
    blockers: tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "auto_approve": self.auto_approve,
            "resolved": list(self.resolved),
            "blockers": list(self.blockers),
        }


@dataclass(frozen=True)
class EnglishRequirement:
    """One English level mention that is tied to the word English/англ.

    ``binding`` is true only for an explicit must-have wording or an exact level
    label ("English B2+ required", "Свободный английский"); that is the only
    shape allowed to hard-block a candidate whose level is lower.

    ``preference`` marks a mention that is not a requirement for the vacancy at
    all: an optional block ("Будет преимуществом ... Английский B2+"), a
    documentation-reading task or a project-conditional level.
    """

    level: int
    token: str
    binding: bool = False
    preference: bool = False


def _text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").casefold()).strip()


def _body_text(value: Any) -> str:
    """Plain readable text with tags, zero-width fillers and line noise removed."""
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    text = re.sub(r"[\u200b\u200c\u200d\u2060\ufeff]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


# A requirement lives in one sentence/markup item: a level number, a degree
# mention and an optionality marker only count when they share that item.
_CLAUSE_BOUNDARY = re.compile(r"[.!?;:•·\n]")

_OPTIONALITY_MARKER = re.compile(
    r"желательн\w*"
    r"|предпочтительн\w*"
    r"|будет\s+плюсом|плюсом\s+будет|является\s+плюсом"
    r"|будет\s+преимуществом|преимуществом\s+будет|как\s+преимуществ"
    r"|приветству\w*"
    r"|не\s+обязательн\w*"
    r"|nice[\s-]*to[\s-]*have"
    r"|\bpreferred\b|\boptional\b|\bbeneficial\b"
    r"|\b(?:is|are|will\s+be)\s+(?:a\s+)?(?:big\s+)?plus\b|\ba\s+plus\b",
    re.IGNORECASE,
)
# How close an optionality marker must be to the degree it qualifies.  A
# marker in the same sentence is not enough in Russian lists without
# punctuation ("...конкурентными преимуществами Что нужно Высшее образование").
_OPTIONAL_AFTER = 90
_OPTIONAL_BEFORE = 18

# A whole block can be optional: "Будет преимуществом ... Английский B2+ ...
# Мы предлагаем".  The marker sits hundreds of characters before the mention, so
# the local window above cannot see it.  These headings open such a block; the
# first mandatory heading closes it.
_OPTIONAL_SECTION_HEADING = re.compile(
    r"будет\s+(?:большим\s+|явным\s+)?(?:преимуществом|плюсом)"
    r"|преимуществом\s+будет|плюсом\s+будет"
    r"|(?:^|[.;:•·|])\s*желательн\w*\s*[.:;]"
    r"|(?:^|[.;:•·|])\s*nice[\s-]*to[\s-]*have\b"
    r"|(?:^|[.;:•·|])\s*preferred\s*[.:;]"
    r"|\bwill\s+be\s+(?:a\s+)?(?:big\s+)?plus\b"
    r"|\b(?:is|are)\s+(?:a\s+)?(?:big\s+)?plus\b"
    r"|(?:^|[.;:•·|])\s*plus\s*[.:;]"
    r"|(?:^|[.;:•·|])\s*optional\s*[.:;]",
    re.IGNORECASE,
)
_MANDATORY_SECTION_HEADING = re.compile(
    r"\bтребовани\w*|\bобязанност\w*|\bуслови\w*|\bмы\s+предлагаем\b"
    r"|\brequirements?\b|\bresponsibilities\b|\bqualifications?\b"
    r"|\bwhat\s+you(?:'|’)?ll\s+do\b|\bwhat\s+we(?:'|’)?re\s+looking\s+for\b"
    r"|\bчто\s+нужно\b|\bдля\s+нас\s+важно\b",
    re.IGNORECASE,
)


def _is_optional(text: str, start: int, end: int) -> bool:
    if _OPTIONALITY_MARKER.search(text[end:end + _OPTIONAL_AFTER]):
        return True
    return bool(_OPTIONALITY_MARKER.search(text[max(0, start - _OPTIONAL_BEFORE):start]))


def _in_optional_section(text: str, position: int) -> bool:
    """True when ``position`` sits in an optional-preference block.

    The block starts after the last optionality heading before ``position`` and
    ends at the next mandatory heading ("Требования", "Мы предлагаем", ...) or
    the end of the text.
    """
    heading = None
    for match in _OPTIONAL_SECTION_HEADING.finditer(text):
        if match.start() >= position:
            break
        heading = match
    if heading is None:
        return False
    closing = _MANDATORY_SECTION_HEADING.search(text, heading.end())
    return closing is None or closing.start() >= position


_EDUCATION_MENTION = re.compile(
    r"высш\w*\s+образован\w*"
    r"|бакалавр\w*"
    r"|магистр\w*"
    r"|bachelor(?:['’]?s)?(?:\s+degree)?"
    r"|master(?:['’]?s)?\s+degree"
    r"|university\s+degree",
    re.IGNORECASE,
)

_ENGLISH_WORD = re.compile(r"english\w*|англ\w*", re.IGNORECASE)
_ENGLISH_LEVEL = re.compile(
    r"(?<![a-z])(b2|c1|c2)(?![a-z])"
    r"|upper[\s-]*intermediate"
    r"|advanced"
    r"|fluent"
    r"|свободн\w*"
    r"|разговорн\w*"
    r"|продвинут\w*",
    re.IGNORECASE,
)
# Wording that turns a level mention into an explicit mandatory requirement.
# "or above"/"at least" alone describe a range, not a must-have, so they are
# deliberately absent: "Upper-Intermediate or above" stays a human review.
_ENGLISH_BINDING = re.compile(
    r"required|mandatory|требу\w*|обязательн\w*|обязателен|строго|не\s+ниже"
    r"|(?:\bот|\bfrom)\s*(?:b2|c1|c2)\b|\bmust\b",
    re.IGNORECASE,
)
# Level labels that are a requirement on their own.  "Advanced" and
# "разговорный" are vague modifiers ("advanced English for business"), so they
# need explicit must-have wording before they may block.  Upper-Intermediate and
# B2 are also held back: they are the owner's own level band, so a bare mention
# is REVIEW, not a hard block.
_ENGLISH_EXPLICIT_LEVELS = ("c1", "c2", "fluent", "свободн", "продвинут")
# "Reading documentation" is a task the candidate already performs, not a level.
_ENGLISH_DOCS_ONLY = re.compile(
    r"чтени\w*|чита\w*|документац\w*|documentation|reading|перевод|translate",
    re.IGNORECASE,
)
# A level that depends on the project is not a fixed requirement for the role.
_ENGLISH_CONDITIONAL = re.compile(
    r"для\s+(?:европейских|американских|зарубежных|некоторых|отдельных)\w*\s+проект"
    r"|for\s+(?:some|european|american|international)\s+projects?"
    r"|если\s+проект|when\s+needed|по\s+проекту|в\s+зависимости\s+от\s+проект",
    re.IGNORECASE,
)
# Only these words may sit between "English/англ" and its level token; anything
# else means the level belongs to another skill in the same sentence.
_ENGLISH_LINK = re.compile(
    r"\b(?:at|on|the|level|levels|of|in|to|is|are|and|or|with|for|as|a|an|"
    r"written|verbal|spoken|speaking|reading|reading\s+comprehension|"
    r"communication|communicate|comprehension|proficiency|proficient|fluency|"
    r"good|strong|excellent|fluent|advanced|upper|intermediate|minimum|"
    r"required|require|requirements?|must|have|has|be|use|using|"
    r"на|уровне|уровень|уровня|язык[а-я]*|от|до|и|или|с|со|не|ниже|выше|"
    r"владени[а-я]*|владе[а-я]*|знани[а-я]*|общени[а-я]*|коммуникац[а-я]*|"
    r"разговорн[а-я]*|свободн[а-я]*|техническ[а-я]*|достаточн[а-я]*|"
    r"использ[а-я]*|для|в|по|также|это|будет|требуется|требуемый|"
    r"обязательно|минимум|technical|технич\w*)\b",
    re.IGNORECASE,
)


def _clause_bounds(text: str, start: int, end: int, radius: int) -> tuple[int, int]:
    """Bounds of the sentence/item around a match, capped at ``radius`` chars."""
    left = max(0, start - radius)
    cuts = list(_CLAUSE_BOUNDARY.finditer(text[left:start]))
    if cuts:
        left += cuts[-1].end()
    right = min(len(text), end + radius)
    tail = _CLAUSE_BOUNDARY.search(text[end:right])
    if tail:
        right = end + tail.start()
    return left, right


def education_requirement(description: str) -> str | None:
    """Return the degree-requirement clause, or ``None`` when it is optional/absent.

    The owner's rule: a degree mention that shares its sentence/item with an
    optionality marker ("желательно", "будет плюсом", "nice to have", ...) is a
    preference, not a requirement, so it must not create a review problem at all.
    """
    text = _body_text(description)
    for match in _EDUCATION_MENTION.finditer(text):
        left, right = _clause_bounds(text, match.start(), match.end(), 120)
        if _is_optional(text, match.start(), match.end()):
            continue
        if _in_optional_section(text, match.start()):
            # A degree listed under "Будет преимуществом / Nice to have" is a
            # preference for the whole block, not a requirement.
            continue
        return text[left:right]
    return None


def _english_level_rank(token: str) -> int:
    value = re.sub(r"\s+", " ", token.casefold()).strip()
    if value in {"upper-intermediate", "upper intermediate"}:
        return 4
    if value in {"advanced", "fluent"}:
        return 4
    if value.startswith(("свободн", "разговорн", "продвинут")):
        return 4
    return {"b2": 4, "c1": 5, "c2": 6}.get(value, 0)


def _linked_span(text: str, start: int, end: int) -> str | None:
    """Return the gap between two tokens, or ``None`` when they are unrelated.

    Only filler/linking words may appear between "English" and its level; any
    other noun or skill word means the level belongs to a different requirement
    ("English ... Advanced expertise in Python").
    """
    gap = text[start:end]
    words = re.findall(r"[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё-]*", gap)
    if all(_ENGLISH_LINK.fullmatch(word) for word in words):
        return gap
    return None


def english_requirement(description: str, title: str = "") -> EnglishRequirement | None:
    """Detect an English level only when it is tied to the word English/англ.

    The mention and the level token must share a sentence/item and sit within
    the +-80 character window around the English word.  A level that belongs to
    another skill ("Advanced expertise in Python", "Linux advanced user") is
    therefore never treated as an English requirement.
    """
    text = f"{_body_text(title)}\n{_body_text(description)}"
    found: list[EnglishRequirement] = []
    for anchor in _ENGLISH_WORD.finditer(text):
        left, right = _clause_bounds(text, anchor.start(), anchor.end(), 80)
        window = text[left:right]
        if _OPTIONALITY_MARKER.search(window):
            continue
        # "Будет преимуществом ... Английский B2+": the whole block is a
        # preference, not a requirement, even though the marker sits far from
        # the level mention.
        optional_section = _in_optional_section(text, anchor.start())
        candidates: list[tuple[int, int, int, str, bool]] = []
        for match in _ENGLISH_LEVEL.finditer(window):
            token = re.sub(r"\s+", " ", match.group(0)).strip()
            rank = _english_level_rank(token)
            if not rank:
                continue
            start = left + match.start()
            end = left + match.end()
            gap = (_linked_span(text, anchor.end(), start) if start >= anchor.end()
                   else _linked_span(text, end, anchor.start()))
            if gap is None:
                continue
            exact_label = re.sub(r"\s+", " ", token.casefold()).startswith(
                _ENGLISH_EXPLICIT_LEVELS
            )
            candidates.append((abs(start - anchor.start()), start, rank, token, exact_label))
        if not candidates:
            continue
        _, start, rank, token, _ = min(candidates)
        # A linked C1/C2/Fluent/свободный mention binds on its own even when the
        # nearest token is another label ("Fluent ... English (B2+ level)").
        explicit_label = any(candidate[4] for candidate in candidates)
        # The must-have wording may follow the level in the same item
        # ("Разговорный английский обязателен"), so look at the whole clause.
        level_left, level_right = _clause_bounds(text, start, start + len(token), 80)
        clause = text[level_left:level_right]
        binding = bool(_ENGLISH_BINDING.search(clause))
        # "for reading documentation" describes a task and a project-conditional
        # level applies only to some projects; neither is a must-have for this
        # role unless the text says so explicitly.
        soft = bool(_ENGLISH_DOCS_ONLY.search(clause)) or bool(
            _ENGLISH_CONDITIONAL.search(clause)
        )
        found.append(EnglishRequirement(
            level=rank, token=token,
            binding=(binding or explicit_label) and not soft and not optional_section,
            preference=optional_section,
        ))
    if not found:
        return None
    # An explicit mandatory mention outranks a vague one, and both outrank a
    # preference-block mention, for the same vacancy.
    return max(found, key=lambda item: (item.binding, not item.preference, item.level))


def _contains(term: Any, text: str) -> bool:
    value = _text(term)
    if not value:
        return False
    if re.fullmatch(r"[a-z0-9а-яё]+", value) and len(value) <= 4:
        return bool(re.search(rf"(?<![\w]){re.escape(value)}(?![\w])", text))
    return value in text


def _profile_skills(profile: Mapping[str, Any] | None) -> set[str]:
    profile = profile or {}
    skills: set[str] = set()
    professional = profile.get("professional")
    if isinstance(professional, Mapping):
        skills.update(_text(value) for value in professional.get("skills", []) if _text(value))
    skills.update(_text(value) for value in profile.get("skills", []) if _text(value))
    return skills


def _english_rank(value: Any) -> int:
    match = re.search(r"(?<![a-z])(a1|a2|b1|b2|c1|c2)(?![a-z])", _text(value))
    if not match:
        return 0
    return {"a1": 1, "a2": 2, "b1": 3, "b2": 4, "c1": 5, "c2": 6}[match.group(1)]


def _salary_floor(search: Mapping[str, Any] | None) -> int:
    salary = (search or {}).get("salary") or {}
    try:
        return int(salary.get("from", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _salary_can_overlap(row: Mapping[str, Any], search: Mapping[str, Any] | None) -> bool:
    salary = row.get("salary")
    if not isinstance(salary, Mapping) or not salary:
        return False
    floor = _salary_floor(search)
    if floor <= 0:
        return True
    try:
        upper = int(salary.get("to")) if salary.get("to") is not None else None
        lower = int(salary.get("from")) if salary.get("from") is not None else None
    except (TypeError, ValueError):
        return False
    if upper is not None:
        return upper >= floor
    # An open "from X" range can reach the target when X is close enough;
    # ``open_range_min`` is the owner's lowest acceptable open floor.
    try:
        open_min = int(((search or {}).get("salary") or {}).get("open_range_min", 0) or 0)
    except (TypeError, ValueError):
        open_min = 0
    return lower is not None and open_min > 0 and lower >= open_min


# Salary codes that the listing card alone proves; no description can change them.
_SALARY_REJECT_CODES = (
    "salary:possible_below_threshold", "salary:guaranteed_below_threshold", "salary:open_range_too_low",
)


_LEAD_TITLE = re.compile(
    r"(?:\blead\b|\bhead\b|principal|architect|director|\bcto\b|"
    r"руководител|тимлид|лидер|архитектор|директор)",
    re.IGNORECASE,
)


def resolve_problem(
    problem: str,
    row: Mapping[str, Any],
    *,
    search: Mapping[str, Any] | None = None,
    profile: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    """Resolve one review problem using only explicit private facts.

    Returns ``("resolved", reason)``, ``("block", reason)`` or
    ``("review", reason)``.  The caller must not turn ``review`` into an
    application.
    """
    code = str(problem or "").strip()
    search = search or {}
    profile = profile or {}
    description = str(row.get("description") or "")
    title = str(row.get("name") or "")

    if code.startswith("salary:unpublished") or code == "salary:missing_allowed":
        salary_cfg = search.get("salary") or {}
        if str(salary_cfg.get("missing", "include")) == "include":
            return "resolved", "unpublished salary is allowed by search policy"
        return "block", "salary is required by search policy"
    if code == "salary:below_or_unverified":
        if _salary_can_overlap(row, search) and str((search.get("salary") or {}).get("policy", "possible")) == "possible":
            return "resolved", "salary range overlaps the configured target"
        return "review", "salary floor is below target or has no upper bound"
    if code.startswith("salary:currency") or code in {"salary:malformed", "salary:range_unknown"}:
        return "review", "salary currency/range needs a human check"
    if code.startswith("publication:time_not_verified"):
        if int(search.get("days", 0) or 0) > 0:
            return "resolved", "active scan already observed the listing"
        return "review", "publication date is unknown"
    if code == "language:english_requirement_check":
        requirement = english_requirement(description, title)
        if requirement is None:
            # No level tied to the word English: the signal was noise.
            return "resolved", "no explicit English level requirement in the text"
        if requirement.preference:
            # "Будет преимуществом ... Английский B2+": optional, not a must-have.
            return "resolved", "English is a preference in the listing, not a requirement"
        candidate = _english_rank(profile.get("english_level"))
        if not requirement.binding:
            # "English will be a plus", documentation reading or a vague level
            # is not a must-have: a human may confirm it, never a hard reject.
            return "review", (
                f"English {requirement.token} is mentioned without a must-have wording"
            )
        if candidate and candidate >= requirement.level:
            return "resolved", f"English {profile.get('english_level')} meets {requirement.token}"
        if candidate:
            return "block", (
                f"English {profile.get('english_level')} is below required {requirement.token}"
            )
        return "review", "English requirement needs an explicit owner decision"
    if code == "education:requirement_check":
        if profile.get("has_degree") is True or str(profile.get("education") or "").strip():
            return "resolved", "degree/education is present in the private profile"
        clause = education_requirement(description)
        if clause is None:
            # Degree is optional or absent: nothing to resolve.
            return "resolved", "degree mention is a preference, not a requirement"
        # Owner rule: a missing degree never hard-rejects on its own.  The
        # vacancy may still be a strong fit, so a human checks it.
        return "review", "vacancy mentions a degree; confirm the practical equivalent"
    if code == "stack:title_needs_review":
        skills = _profile_skills(profile)
        title_terms = [
            term for term in ("java", "rust", "php", ".net", "c++", "go", "golang")
            if _contains(term, _text(title))
        ]
        if title_terms and all(
            any(_contains(term, _text(skill)) for skill in skills)
            for term in title_terms
        ):
            return "resolved", "title stack is present in the private skills"
        return "block", "title stack is not confirmed in the private skills"
    if code == "geo:remote_not_verified":
        if _remote_is_explicit(row):
            return "resolved", "remote format is explicit on the listing"
        return "review", "remote format is not verified"
    if code == "grade:seniority_check":
        if str(profile.get("max_grade") or "").casefold() in {"junior", "middle"}:
            return "block", "vacancy grade is above the configured maximum"
        years = profile.get("experience_years")
        try:
            years_value = float(years) if years is not None else 0
        except (TypeError, ValueError):
            years_value = 0
        minimum = _minimum_experience(row)
        if years_value > 0 and minimum is not None:
            if years_value >= minimum:
                return "resolved", "experience meets the listing's explicit minimum"
            stretch = search.get("decision") or {}
            if (stretch.get("allow_stretch_grade") is True
                    and minimum <= float(stretch.get("stretch_max_required_years", 0))):
                if stretch.get("stretch_auto_approve") is True and not _LEAD_TITLE.search(title):
                    return "resolved", "owner auto-approves this experience shortfall"
                return "review", "owner permits experience shortfall; verify exact role before approval"
            return "block", "experience is below the listing's explicit minimum"
        if years_value >= 5:
            return "review", "seniority title has no verified minimum requirement"
        stretch = search.get("decision") or {}
        if bool(stretch.get("allow_stretch_grade", False)):
            if stretch.get("stretch_auto_approve") is True and not _LEAD_TITLE.search(title):
                return "resolved", "owner auto-approves a stretch grade without explicit minimum"
            return "review", "stretch grade is allowed but needs an explicit confirmation"
        return "review", "seniority needs an explicit owner decision"
    if code.startswith(("role:", "hard:", "preset_noise:", "stack:title_incompatible")):
        return "block", "hard role/stack mismatch"
    if code.startswith(("description:", "channel:", "application:")):
        return "review", "listing/channel needs a human check"
    return "review", "unclassified review problem"


# "удалённый доступ", "удалённое подключение", "удалённый сервер" describe
# infrastructure or support tooling, not the work format.
_REMOTE_INFRA_PHRASE = re.compile(
    r"удал[её]нн?\w*\s+(?:доступ\w*|подключен\w*|сервер\w*)",
    re.IGNORECASE,
)
# "удалённая работа", "удалённо", "удалёнка"; "удаление" (deletion) stays out.
_REMOTE_WORK_WORD = re.compile(r"удал[её]н(?:н|к)", re.IGNORECASE)


def _remote_is_explicit(row: Mapping[str, Any]) -> bool:
    """True when the listing itself states the remote format."""
    if row.get("is_remote") is True:
        return True
    description = _REMOTE_INFRA_PHRASE.sub(" ", _text(row.get("description")))
    return bool(_REMOTE_WORK_WORD.search(description)) or _contains("remote", description)


def _minimum_experience(row: Mapping[str, Any]) -> float | None:
    structured = str(row.get("experience") or "").casefold()
    floor = {"noexperience": 0, "between1and3": 1, "between3and6": 3,
             "morethan6": 6.01}.get(structured)
    description = re.sub(r"<[^>]*>", " ", str(row.get("description") or "")).casefold()
    required = []
    pattern = r"(?<!\d)(\d+)(?:\s*[-–—]\s*\d+)?\s*\+?\s*(?:лет|года?|years?)"
    for match in re.finditer(pattern, description):
        value = int(match.group(1))
        # A calendar year ("с 2022 года", "января 2027 года") is a date, not a
        # number of years of experience.
        if value >= 1900:
            continue
        context = description[max(0, match.start() - 80):match.end() + 35]
        if not re.search(r"опыт|стаж|experience", context):
            continue
        if re.search(r"желатель|будет плюсом|nice.to.have|preferred", context):
            continue
        required.append(float(value))
    values = ([floor] if floor is not None else []) + required
    return max(values) if values else None


# Title-level verdicts the scanner reaches from the search card alone.  They
# do not need a full description, so a provisional card can be rejected now
# instead of lingering in the enrichment queue.
_TITLE_REJECT_CODES = (
    "preset_noise:",
    "role:title_not_technical",
    "role:title_not_target",
    "role:configured_title_exclusion",
    "stack:title_incompatible",
    "hard:",
)

_OWNER_SOFT_PROBLEMS = {"role:title_not_target", "role:no_match"}
_OWNER_SOFT_FILTER_PREFIXES = (
    "salary:",
    "publication:",
    "role:title_not_target",
    "role:no_match",
)
# Filter reasons that only mean "a fact is unverified", never a mismatch.  A
# row rejected solely for one of them is a REVIEW candidate, not a REJECT.
_UNVERIFIED_FACT_REASONS = frozenset({"remote:not_verified"})

_OWNER_HARD_FILTER_PREFIXES = (
    "geo:configured_exclusion",
    "description:configured_exclusion",
    "role:configured_title_exclusion",
    "remote:not_matching",
    "work_format:not_matching",
    "experience:not_matching",
    "hard:",
    "preset_noise:",
    "stack:title_incompatible",
    "role:title_not_technical",
)


def _superseded_bulk_approval(
    row: Mapping[str, Any], search: Mapping[str, Any] | None,
) -> bool:
    review_reason = str(row.get("review_reason") or "")
    for pattern in (search or {}).get("superseded_bulk_approval_patterns", []):
        try:
            if re.search(str(pattern), review_reason, re.IGNORECASE):
                return True
        except re.error:
            # A malformed guard cannot silently preserve stale blanket consent.
            return True
    return False


def is_owner_approval(
    row: Mapping[str, Any], search: Mapping[str, Any] | None = None,
) -> bool:
    """True only for an explicit human approval, not an automatic/bulk one."""
    if str(row.get("review_state") or "").upper() != "APPROVED":
        return False
    if str(row.get("review_reason") or "") == AUTO_APPROVAL_REASON:
        return False
    return not _superseded_bulk_approval(row, search)


def owner_hard_blockers(
    row: Mapping[str, Any],
    *,
    search: Mapping[str, Any] | None = None,
    profile: Mapping[str, Any] | None = None,
) -> list[str]:
    """Concrete profile/channel contradictions that survive owner approval.

    Relevance gates (narrow titles, stale score, missing salary/publication)
    are deliberately absent: an operator has already inspected those cards.
    Explicit private exclusions and known personal-fact conflicts remain.
    """
    search = search or {}
    profile = profile or {}
    blockers: list[str] = []
    for problem in (str(value) for value in row.get("problems", []) if str(value).strip()):
        if problem in _OWNER_SOFT_PROBLEMS:
            continue
        status, reason = resolve_problem(
            problem, row, search=search, profile=profile,
        )
        if status == "block":
            blockers.append(f"{problem}: {reason}")
    for code in (str(value) for value in row.get("filter_reasons", []) if str(value).strip()):
        if code.startswith(_OWNER_SOFT_FILTER_PREFIXES):
            continue
        if code.startswith(_OWNER_HARD_FILTER_PREFIXES):
            blockers.append(code)
    return list(dict.fromkeys(blockers))


def _soft_unknown_reasons(
    row: Mapping[str, Any],
    *,
    search: Mapping[str, Any] | None,
    policy: Mapping[str, Any],
) -> tuple[bool, list[str]]:
    reasons = {str(value) for value in row.get("filter_reasons", []) if str(value).strip()}
    if not reasons:
        return True, []
    allowed = set(policy.get("soft_unknowns", ())) | {
        "remote:verified", "work_format:matching", "experience:matching",
        "salary:matching", "salary:gross_net_unknown",
    }
    if not policy.get("allow_missing_salary", True):
        allowed.discard("salary:unpublished")
        allowed.discard("salary:missing_allowed")
        allowed.discard("salary:unpublished_not_verified")
    if not policy.get("allow_unknown_publication", True):
        allowed.discard("publication:time_not_verified")
    if _salary_can_overlap(row, search):
        allowed |= {"salary:open_range_below_target", "salary:open_range_accepted"}
    if _remote_is_explicit(row):
        # The listing itself proves the format, so the filter's "unknown" is
        # already explained; it must not keep the row in review forever.
        allowed.add("remote:not_verified")
    unknown = sorted(reason for reason in reasons if reason not in allowed and not reason.endswith(":matching"))
    return not unknown, unknown


def _only_aged_out(row: Mapping[str, Any], policy: Mapping[str, Any]) -> bool:
    """True when the window is the reject reason and search still returns the row."""
    if "publication:outside_requested_window" not in row.get("filter_reasons", []):
        return False
    try:
        seen = datetime.fromisoformat(str(row.get("last_seen_at") or ""))
    except ValueError:
        return False
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=UTC)
    max_days = float(policy.get("window_reject_max_unseen_days", 14))
    return datetime.now(UTC) - seen <= timedelta(days=max_days)


def decide_row(
    row: Mapping[str, Any],
    *,
    search: Mapping[str, Any] | None = None,
    profile: Mapping[str, Any] | None = None,
    policy: Mapping[str, Any] | None = None,
) -> Decision:
    """Return one explicit action for a vacancy/track row."""
    search = search or {}
    profile = profile or {}
    merged_policy = {**DEFAULT_DECISION_POLICY, **dict(policy or {})}
    # ``list_campaign_vacancies`` exposes the track-effective state in
    # ``application_state``.  Decisions must use the raw channel state,
    # otherwise a previous REVIEW/REJECT decision can feed back into the next
    # sweep and hide an approved READY vacancy forever.
    state = str(
        row.get("global_application_state") or row.get("application_state") or "NOT_STARTED"
    ).upper()
    review_state = str(row.get("review_state") or "UNREVIEWED").upper()
    score_decision = str(row.get("score_decision") or "unknown")
    filter_status = str(row.get("filter_status") or "unknown")

    if state in TERMINAL_APPLICATION_STATES:
        return Decision("APPLIED" if state != "UNKNOWN" else "BLOCKED",
                        "already_attempted" if state != "UNKNOWN" else "unknown_quarantine",
                        "channel already used" if state != "UNKNOWN" else "ambiguous submit is quarantined")
    if row.get("applied_before") or row.get("channel_duplicate"):
        return Decision("BLOCKED", "channel_already_used", "application channel already used")
    channel_type = str(row.get("channel_type") or row.get("application_channel_type") or "").lower()
    if channel_type == "external_ats":
        return Decision("BLOCKED", "external_ats", "external ATS requires a separate verified driver")
    if review_state == "SKIP":
        return Decision("REJECT", "owner_skip", str(row.get("review_reason") or "owner skipped"))
    if review_state in {"DEFERRED", "MAYBE"}:
        return Decision("REVIEW", f"owner_{review_state.casefold()}",
                        str(row.get("review_reason") or f"owner marked {review_state}"))
    if state in WORKFLOW_STATES:
        return Decision("BLOCKED", f"workflow_{state.casefold()}",
                        f"vacancy is in {state}; resolve the workflow first")
    # An exact owner approval is a new input, not another scoring pass.  It
    # overrides stale title/score/window gates but never a verified personal
    # contradiction or an already-used channel.
    if is_owner_approval(row, search):
        hard = owner_hard_blockers(row, search=search, profile=profile)
        if hard:
            return Decision(
                "REJECT", "owner_approval_hard_blocker", "; ".join(hard)[:500],
                blockers=tuple(hard),
            )
        if state == "READY_TO_APPLY":
            return Decision("APPLY", "owner_approved",
                            "operator approved this exact vacancy after review")
        return Decision("REVIEW", "approved_without_ready",
                        f"approved vacancy is in {state}; re-check preflight")
    description_status_value = str(row.get("description_status") or "")
    description_missing = description_status_value != "telegram" and (
        description_status_value in {"missing", "provisional"}
        or not str(row.get("description") or "").strip()
    )
    if description_missing:
        codes = [str(value) for value in (*row.get("problems", []), *row.get("filter_reasons", []))]
        title_codes = [code for code in codes if code.startswith(_TITLE_REJECT_CODES)]
        if title_codes:
            return Decision("REJECT", "title_excluded",
                            "title alone rules the role out: " + ", ".join(title_codes[:3]))
        salary_codes = [code for code in codes if code.startswith(_SALARY_REJECT_CODES)]
        if salary_codes:
            return Decision("REJECT", "salary_below_floor",
                            "published salary is below the floor: " + ", ".join(salary_codes[:2]))
    if score_decision == "maybe" and str(row.get("description_status") or "") in {
        "telegram", "missing", "provisional",
    }:
        # Telegram-only or not-yet-enriched cards must stay visible in review,
        # not disappear as rejects with score 0.
        return Decision("REVIEW", "needs_description",
                        "full description/score is missing; enrich before deciding")
    if (str(row.get("description_status") or "") in {"missing", "provisional"}
            or not str(row.get("description") or "").strip()):
        return Decision("REVIEW", "needs_description", "full description is missing")
    if score_decision not in {"pass", "reject"}:
        return Decision("REVIEW", "insufficient_role_evidence", "role duties need verification")
    if score_decision == "reject":
        return Decision("REJECT", "score_or_filter_reject",
                        "vacancy did not pass scoring/search rules")
    if filter_status == "reject":
        # The scan window limits what search looks for, it does not close a
        # vacancy: age alone must not reject a listing that is still being
        # seen.  Any other reject reason keeps the ordinary reject path.
        soft_ok, unknown_reasons = _soft_unknown_reasons(
            row, search=search, policy=merged_policy,
        )
        # An unconfirmed remote format is a missing fact, not a rejection:
        # it must surface as REVIEW so a human can check the listing.
        if set(unknown_reasons) <= _UNVERIFIED_FACT_REASONS and unknown_reasons:
            filter_status = "unknown"
        elif not soft_ok or (review_state != "APPROVED"
                             and not _only_aged_out(row, merged_policy)):
            return Decision("REJECT", "score_or_filter_reject",
                            "vacancy did not pass scoring/search rules")
        else:
            filter_status = "unknown"
    description_status = str(row.get("description_status") or "")
    if description_status in {"missing", "provisional"} or not str(row.get("description") or "").strip():
        return Decision("REVIEW", "needs_description", "full description is missing")

    if search:
        title_eligible = auto_apply_title_eligible(
            dict(row), dict(search), _profile_skills(profile),
        )
    else:
        title_eligible = row.get("auto_apply_eligible") is not False
    if not title_eligible:
        return Decision("REVIEW", "title_requires_manual_role_review",
                        "title gate did not accept this role automatically")

    # Discovery stays broad while automatic sends need stronger evidence.
    minimum = int(search.get("auto_apply_min_score") or 0)
    if minimum and int(row.get("score") or 0) < minimum:
        return Decision("REVIEW", "score_requires_manual_review",
                        f"score below automatic threshold ({minimum})")

    problems = [str(value) for value in row.get("problems", []) if str(value).strip()]
    resolved: list[str] = []
    blockers: list[str] = []
    review: list[str] = []
    for problem in problems:
        status, reason = resolve_problem(problem, row, search=search, profile=profile)
        if status == "resolved":
            resolved.append(f"{problem}: {reason}")
        elif status == "block":
            blockers.append(f"{problem}: {reason}")
        else:
            review.append(f"{problem}: {reason}")
    if blockers:
        return Decision("REJECT", "hard_requirement_missing",
                        "; ".join(blockers)[:500], resolved=tuple(resolved),
                        blockers=tuple(blockers))
    if review:
        return Decision("REVIEW", "needs_evidence", "; ".join(review)[:500],
                        resolved=tuple(resolved), blockers=tuple(review))

    soft_ok, unknown_reasons = _soft_unknown_reasons(row, search=search, policy=merged_policy)
    if filter_status == "unknown" and not soft_ok:
        return Decision("REVIEW", "unknown_filter",
                        "unresolved filters: " + ", ".join(unknown_reasons),
                        resolved=tuple(resolved))
    if filter_status not in {"pass", "unknown"}:
        return Decision("REVIEW", "filter_unknown", f"filter status is {filter_status}")
    if not merged_policy.get("auto_approve", True):
        return Decision("REVIEW", "auto_approve_disabled", "policy requires owner review",
                        resolved=tuple(resolved))
    return Decision("APPLY", "fit_and_conditions_verified",
                    "all search conditions are verified or allowed by policy",
                    auto_approve=True, resolved=tuple(resolved))


def enforce_approved_invariant(
    decision: Decision,
    row: Mapping[str, Any],
    *,
    search: Mapping[str, Any] | None = None,
) -> Decision:
    """Never let a rescan/sweep bury an already-approved vacancy.

    A rescan re-derives *relevance* from the current criteria.  That must never
    turn an ``APPROVED`` row into a softer ``REVIEW`` or a ``REJECT``: a human
    (or the engine, at approval time) already vetted the card, and burying it
    is exactly the bug where approved vacancies got stuck invisible.

    The only decisions this function may *write* over an approval are the
    terminal ones the owner allows --- ``APPLIED`` once the channel confirms a
    response, ``BLOCKED`` when the channel was already used / is quarantined /
    the listing is archived or in a workflow stop, or ``SKIP`` by owner veto.
    Everything else is either kept as ``APPLY`` (clean fit) or, for a stale
    automatic approval whose fresh relevance verdict is negative, left at the
    row's existing decision so it is neither silently sent nor newly rejected.
    ``recalculate`` is the explicit re-vetting step that resolves those.
    """
    if str(row.get("review_state") or "").upper() != "APPROVED":
        return decision
    app_state = str(
        row.get("global_application_state") or row.get("application_state") or ""
    ).upper()
    if app_state in {"APPLIED_CONFIRMED", "ALREADY_APPLIED"}:
        return Decision("APPLIED", "already_attempted", "channel already used")
    if app_state == "UNKNOWN":
        return Decision("BLOCKED", "unknown_quarantine",
                        "ambiguous submit is quarantined")
    reason = str(decision.reason_code or "")
    if decision.action in {"APPLIED", "APPLY"}:
        return decision
    if reason in APPROVED_STANDING_REASONS or decision.action == "BLOCKED":
        # Archived/closed listings, workflow stops and channel guards stand.
        return decision
    # A genuine owner approval outranks a later relevance demotion.
    if is_owner_approval(row, search):
        return Decision("APPLY", "owner_approved",
                        "operator approval preserved across rescan",
                        auto_approve=False)
    # A stale automatic approval: keep the row's existing decision.  Promoting
    # a still-off-target role would auto-send junk; overwriting with the new
    # REJECT/REVIEW is the demotion we forbid.  `recalculate` re-vets it.
    existing = str(row.get("decision") or "").upper()
    if existing in {"APPLY", "APPLIED"}:
        return Decision("APPLY", PRESERVED_APPROVAL_REASON,
                        "approved row kept sendable across rescan",
                        auto_approve=False)
    if existing in {"REVIEW", "REJECT", "BLOCKED"}:
        return Decision(existing, "approved_awaiting_recalculate",
                        "approved row unchanged; run recalculate to re-vet",
                        auto_approve=False)
    return Decision("REVIEW", PRESERVED_APPROVAL_REASON,
                    "approved row without a decision; re-check preflight",
                    auto_approve=False)


def recalculate_decision(
    row: Mapping[str, Any],
    fresh: Mapping[str, Any],
    *,
    search: Mapping[str, Any] | None = None,
    profile: Mapping[str, Any] | None = None,
    policy: Mapping[str, Any] | None = None,
) -> Decision:
    """Re-vet one row from freshly recomputed evidence and an old verdict.

    ``fresh`` is the row rebuilt by the scanner pipeline (``remote_info``,
    ``score_vacancy``, ``evaluate_search_filter``, ``_review_problems``) with
    the current code.  The decision honours the ``APPROVED`` invariant:

    * a confirmed/already-attempted channel always wins (``APPLIED``);
    * a genuine owner approval is never demoted --- except by a terminal
      channel/workflow/archive block (``BLOCKED``) --- so an operator's vetted
      approval survives a stricter rescan and stays sendable;
    * a *stale automatic* approval is explicitly re-vetted here: this is the
      step that clears a ``needs_manual_reapproval`` row instead of leaving it
      invisible forever.  A still-fitting card stays ``APPLY``; a card the
      current criteria reject returns to honest ``REVIEW``/``REJECT``.
    """
    candidate = {
        **dict(fresh),
        "review_state": row.get("review_state"),
        "review_reason": row.get("review_reason"),
        "application_state": row.get("application_state"),
        "global_application_state": row.get("global_application_state"),
        "decision": "",
        "decision_reason": "",
    }
    verdict = decide_row(candidate, search=search, profile=profile, policy=policy)
    if str(row.get("review_state") or "").upper() != "APPROVED":
        return verdict
    app_state = str(
        row.get("global_application_state") or row.get("application_state") or ""
    ).upper()
    if app_state in {"APPLIED_CONFIRMED", "ALREADY_APPLIED"}:
        return Decision("APPLIED", "already_attempted", "channel already used")
    if app_state == "UNKNOWN":
        return Decision("BLOCKED", "unknown_quarantine",
                        "ambiguous submit is quarantined")
    # A genuine operator approval outranks a relevance demotion and even a
    # personal-fact contradiction the operator already accepted by hand.  Only
    # a terminal channel/workflow/archive block may stand against it.
    if is_owner_approval(row, search):
        if verdict.action == "BLOCKED":
            return verdict
        return Decision("APPLY", "owner_approved",
                        "operator approval preserved across recalculate",
                        auto_approve=False)
    # Stale automatic approval: re-vet against the current criteria.
    return verdict


def sweep_track_decisions(
    store: Store,
    account: str,
    track: str,
    source: str,
    *,
    search: Mapping[str, Any] | None = None,
    profile: Mapping[str, Any] | None = None,
    policy: Mapping[str, Any] | None = None,
    limit: int | None = None,
    persist: bool = True,
    vacancy_ids: Iterable[str] | None = None,
    approve_clean: bool = True,
) -> dict[str, Any]:
    """Evaluate selected or all non-terminal rows and auto-approve clean FITs.

    This is deliberately broader than ``approve_scanned_fits``: it revisits
    historical ``NOT_STARTED``/``READY`` rows that fell out of the latest scan
    window.  Human decisions are never overwritten.
    """
    rows = store.list_campaign_vacancies(account, track, "all", limit, source=source)
    if vacancy_ids is not None:
        wanted = {str(value) for value in vacancy_ids}
        rows = [row for row in rows if str(row.get("id")) in wanted]
    counts: Counter[str] = Counter()
    approved: list[str] = []
    blocked: dict[str, str] = {}
    decisions: list[tuple[dict[str, Any], str, Decision]] = []
    for row in rows:
        vacancy_id = str(row.get("id") or "")
        if not vacancy_id:
            continue
        decision = enforce_approved_invariant(
            decide_row(row, search=search, profile=profile, policy=policy),
            row, search=search,
        )
        decisions.append((row, vacancy_id, decision))

    # Collapse repeated employer+title postings only among rows that would
    # actually be sent.  A terminal attempt or an owner veto must not consume
    # the group slot and hide a clean sibling.
    seen_groups: dict[str, str] = {}
    resolved: list[tuple[dict[str, Any], str, Decision]] = []
    for row, vacancy_id, decision in decisions:
        group_key = str(row.get("job_group_key") or "")
        if decision.action == "APPLY" and group_key:
            if group_key in seen_groups:
                decision = Decision(
                    "BLOCKED", "duplicate_job_group",
                    f"same employer/title as {seen_groups[group_key]}",
                )
            else:
                seen_groups[group_key] = vacancy_id
        resolved.append((row, vacancy_id, decision))

    for row, vacancy_id, decision in resolved:
        if persist:
            store.set_track_decision(
                account, source, vacancy_id, track, decision.action,
                decision.reason_code + (f": {decision.reason}" if decision.reason else ""),
            )
        counts[decision.action] += 1
        if decision.action == "APPLY" and row.get("review_state") == "UNREVIEWED":
            if decision.auto_approve and approve_clean:
                approved.append(vacancy_id)
            else:
                blocked[vacancy_id] = decision.reason_code
        elif decision.action == "REVIEW":
            blocked[vacancy_id] = decision.reason_code
    updated = 0
    if approved and persist:
        # decide_row already accepted these rows, including an aged-out listing
        # whose stored filter status stays "reject" until the next scan.
        # Batch approval is atomic.  Fall back to per-row approval so one bad
        # row can never hide all the clean rows in the sweep.
        try:
            updated = store.set_review_state_batch(
                account, source, approved, "APPROVED",
                reason=AUTO_APPROVAL_REASON, track=track,
                allow_relevance_override=True,
            )
        except ValueError:
            for vacancy_id in approved:
                try:
                    updated += store.set_review_state_batch(
                        account, source, [vacancy_id], "APPROVED",
                        reason=AUTO_APPROVAL_REASON, track=track,
                        allow_relevance_override=True,
                    )
                except ValueError as exc:
                    blocked[vacancy_id] = f"approval_rejected: {str(exc)[:180]}"
    return {
        "source": source,
        "track": track,
        "scanned": len(rows),
        "counts": dict(counts),
        "approved": updated,
        "review_ids": blocked,
    }


def decision_summary(rows: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """Small helper for reports and the CLI queue summary."""
    counts: Counter[str] = Counter()
    for row in rows:
        counts[str(row.get("decision") or "UNDECIDED").upper()] += 1
    return dict(counts)
