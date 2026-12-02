from __future__ import annotations

import os
import re
import tomllib
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .presets import ROLE_PRESETS, resolve_search

VALID_MISSING_SALARY = {"include", "exclude", "only"}
VALID_SALARY_POLICY = {"possible", "guaranteed"}
VALID_SORT_MODES = {"relevance", "newest", "balanced"}
DEFAULT_SALARY: dict[str, Any] = {
    "currency": "RUR", "from": 0, "missing": "include", "policy": "possible",
}
DEFAULT_SEARCH: dict[str, Any] = {
    "areas": [113], "max_pages": 20, "request_budget": 500, "details_limit": 500,
    "days": 7, "only_remote": False, "min_score": 0, "sort_mode": "relevance",
    "salary": dict(DEFAULT_SALARY),
}


def merge_policy_salary(search: dict[str, Any], policy_salary: dict[str, Any] | None) -> dict[str, Any]:
    """Наследует поля ``[salary]`` из operating policy, не перекрывая явный search.toml.

    ``operating-policy.toml`` — единственный источник чисел зарплаты. Явное
    значение в search-конфиге (например, в тестовом search.toml) приоритетно
    поле за полем; политика заполняет только пропуски.
    """
    if not policy_salary:
        return dict(search)
    values = dict(search)
    explicit = values.get("salary")
    if explicit is not None and not isinstance(explicit, dict):
        # validate_search later reports the malformed table; do not guess.
        return values
    values["salary"] = {**DEFAULT_SALARY, **policy_salary, **(explicit or {})}
    return values


class ConfigError(ValueError):
    pass


def aitunnel_api_key(root: Path, explicit: str | None = None) -> str:
    """Возвращает локальный API-ключ aitunnel без вывода секрета в логи.

    Приоритет: переменная окружения AITUNNEL_API_KEY, явно переданное
    локальное значение, затем private/config/aitunnel.key.
    """
    env_key = os.getenv("AITUNNEL_API_KEY", "").strip()
    if env_key:
        return env_key
    if explicit is not None and str(explicit).strip():
        return str(explicit).strip()
    path = root / "private/config/aitunnel.key"
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def professional_context(profile: dict[str, Any]) -> dict[str, Any]:
    """Возвращает проверенный профессиональный контекст профиля из разрешённого списка полей."""
    if not isinstance(profile, dict):
        raise ConfigError("profile must be a table")
    raw = profile.get("professional")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError("professional must be a table")

    context: dict[str, Any] = {}
    for field in ("summary", "resume_text"):
        value = raw.get(field)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ConfigError(f"professional.{field} must be a string")
        value = value.strip()
        if value:
            context[field] = value

    for field in ("skills",):
        value = raw.get(field)
        if value is None:
            continue
        context[field] = _professional_string_list(value, f"professional.{field}")
        if not context[field]:
            del context[field]

    for field, allowed in (
        ("experience", ("company", "role", "period", "description", "achievements")),
        ("projects", ("name", "role", "description", "technologies", "achievements")),
    ):
        value = raw.get(field)
        if value is None:
            continue
        if not isinstance(value, list):
            raise ConfigError(f"professional.{field} must be an array")
        records: list[dict[str, Any]] = []
        for index, record in enumerate(value):
            path = f"professional.{field}[{index}]"
            if not isinstance(record, dict):
                raise ConfigError(f"{path} must be a table")
            cleaned: dict[str, Any] = {}
            for key in allowed:
                item = record.get(key)
                if item is None:
                    continue
                item_path = f"{path}.{key}"
                if key in ("achievements", "technologies"):
                    cleaned[key] = _professional_string_list(item, item_path)
                    if not cleaned[key]:
                        del cleaned[key]
                else:
                    if not isinstance(item, str):
                        raise ConfigError(f"{item_path} must be a string")
                    item = item.strip()
                    if item:
                        cleaned[key] = item
            if cleaned:
                records.append(cleaned)
        if records:
            context[field] = records
    return context


def _professional_string_list(value: Any, path: str) -> list[str]:
    if not isinstance(value, list):
        raise ConfigError(f"{path} must be an array")
    result: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise ConfigError(f"{path}[{index}] must be a string")
        item = item.strip()
        if item:
            result.append(item)
    return result


@dataclass(frozen=True)
class AppConfig:
    root: Path
    data_dir: Path
    profile_path: Path
    search_path: Path | None = None

    @classmethod
    def discover(cls, root: Path | None = None, data_dir: str | None = None,
                 profile: str | None = None, search: str | None = None) -> AppConfig:
        root = (root or Path.cwd()).resolve()
        data = Path(data_dir or os.getenv("APPLYPILOT_DATA_DIR", "private/data"))
        if not data.is_absolute():
            data = root / data
        profile_path = Path(profile or os.getenv("APPLYPILOT_PROFILE", "private/config/profile.toml"))
        if not profile_path.is_absolute():
            profile_path = root / profile_path
        search_path = Path(search) if search else root / "private/config/search.toml"
        if search_path and not search_path.is_absolute():
            search_path = root / search_path
        return cls(root, data.resolve(), profile_path.resolve(), search_path.resolve())

    def load_profile(self) -> dict[str, Any]:
        if not self.profile_path.exists():
            return {}
        with self.profile_path.open("rb") as fh:
            return tomllib.load(fh)

    def load_search(self) -> dict[str, Any]:
        if not self.search_path or not self.search_path.exists():
            return {}
        with self.search_path.open("rb") as fh:
            raw = tomllib.load(fh)
        return merge_policy_salary(raw, self.salary_policy())

    @property
    def policy_path(self) -> Path:
        return self.root / "private/config/operating-policy.toml"

    def salary_policy(self) -> dict[str, Any]:
        """Возвращает секцию ``[salary]`` из operating-policy, если она есть.

        Числа зарплаты живут только в ``operating-policy.toml``; search-конфиги
        наследуют эту секцию через :func:`merge_policy_salary`. Ошибку чтения
        политики не скрываем от поиска: неверный источник правды должен быть
        заметен, а не превращаться в нулевую планку.
        """
        if not self.policy_path.exists():
            return {}
        try:
            with self.policy_path.open("rb") as fh:
                data = tomllib.load(fh)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ConfigError(f"invalid operating policy: {exc}") from exc
        salary = data.get("salary")
        return dict(salary) if isinstance(salary, dict) else {}

    def load_policy(self) -> dict[str, Any]:
        """Load the optional machine-readable operating policy.

        The policy is intentionally separate from STATUS/history documents.
        It contains only permissions, hard stops and decision thresholds; the
        code never depends on prose being interpreted by a model.
        """
        if not self.policy_path.exists():
            return {}
        try:
            with self.policy_path.open("rb") as fh:
                data = tomllib.load(fh)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ConfigError(f"invalid operating policy: {exc}") from exc
        policy = data.get("policy", data)
        if not isinstance(policy, dict):
            raise ConfigError("operating policy must be a TOML table")
        return policy

    @property
    def db_path(self) -> Path:
        return self.data_dir / "applypilot.sqlite3"

    @property
    def snapshots_dir(self) -> Path:
        return self.data_dir / "snapshots"


def ensure_data_dirs(config: AppConfig) -> None:
    config.data_dir.mkdir(parents=True, exist_ok=True)
    config.snapshots_dir.mkdir(parents=True, exist_ok=True)


def validate_search(search: dict[str, Any]) -> dict[str, Any]:
    values = dict(search)
    for key in ("max_pages", "max_queries", "request_budget", "details_limit", "days"):
        if values.get(key) is not None and int(values[key]) < 0:
            raise ConfigError(f"{key} must be non-negative")
    if "max_pages" in values and int(values["max_pages"]) == 0:
        raise ConfigError("max_pages must be positive")
    if "request_budget" in values and int(values["request_budget"]) == 0:
        raise ConfigError("request_budget must be positive")
    if "max_queries" in values and int(values["max_queries"]) == 0:
        raise ConfigError("max_queries must be positive")
    if str(values.get("sort_mode", "relevance")) not in VALID_SORT_MODES:
        raise ConfigError("sort_mode must be relevance, newest or balanced")
    salary = values.get("salary", {}) or {}
    if str(salary.get("missing", "include")) not in VALID_MISSING_SALARY:
        raise ConfigError("salary.missing must be include, exclude or only")
    if str(salary.get("policy", "possible")) not in VALID_SALARY_POLICY:
        raise ConfigError("salary.policy must be possible or guaranteed")
    if int(salary.get("from", 0) or 0) < 0:
        raise ConfigError("salary.from must be non-negative")
    for key in ("exclude_title_patterns", "exclude_description_patterns", "exclude_location_patterns"):
        patterns = values.get(key, []) or []
        if not isinstance(patterns, list) or any(not isinstance(pattern, str) for pattern in patterns):
            raise ConfigError(f"{key} must be an array of regular-expression strings")
        for pattern in patterns:
            try:
                re.compile(pattern, re.IGNORECASE)
            except re.error as exc:
                raise ConfigError(f"invalid {key} expression: {exc}") from exc
    groups = values.get("groups")
    if groups is not None:
        if not isinstance(groups, list) or not groups:
            raise ConfigError("groups must be a non-empty array")
        if any(not isinstance(group, dict) for group in groups):
            raise ConfigError("each search group must be a TOML table")
    return values


def search_groups(search: dict[str, Any]) -> list[dict[str, Any]]:
    """Разворачивает необязательные региональные группы поиска без изменения входного объекта."""
    groups = search.get("groups")
    if not groups:
        return [deepcopy(search)]
    base = deepcopy(DEFAULT_SEARCH)
    base.update({key: value for key, value in search.items() if key != "groups"})
    base["salary"] = {**DEFAULT_SEARCH["salary"], **(base.get("salary", {}) or {})}
    result: list[dict[str, Any]] = []
    for index, group in enumerate(groups, 1):
        merged = deepcopy(base)
        for key, value in group.items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key] = {**deepcopy(merged[key]), **deepcopy(value)}
            else:
                merged[key] = deepcopy(value)
        merged["group_name"] = str(group.get("name") or f"group-{index}")
        result.append(validate_search(merged))
    return result


def effective_search(raw: dict[str, Any], preset_name: str | None = None,
                     overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    requested = preset_name or raw.get("preset")
    if requested and requested not in ROLE_PRESETS:
        raise ConfigError(f"unknown preset: {requested}")
    resolved = resolve_search(raw, requested)
    if "request_budget" not in resolved and "max_queries" in resolved:
        resolved["request_budget"] = resolved["max_queries"]
    values = dict(DEFAULT_SEARCH)
    values.update(resolved)
    for key, value in (overrides or {}).items():
        if value is not None:
            values[key] = value
    values["areas"] = [int(area) for area in values.get("areas", [113])]
    # ``max_queries`` — старое имя общего бюджета HTTP-запросов.
    # Сохраняем его как совместимый TOML-алиас и не ограничиваем значения скрыто.
    values["max_pages"] = int(values["max_pages"])
    values["request_budget"] = int(values["request_budget"])
    values["details_limit"] = int(values["details_limit"])
    values["salary"] = {**DEFAULT_SEARCH["salary"], **(values.get("salary", {}) or {})}
    return validate_search(values)


def application_limits(profile: dict[str, Any], source: str) -> dict[str, int]:
    """Explicit daily budgets only; zero means no local daily ceiling."""
    limits = profile.get("limits", {}) or {}
    configured = profile.get("source_limits", {}) or {}
    override = configured.get(source, {}) if isinstance(configured, dict) else {}
    if not isinstance(override, dict):
        raise ConfigError(f"source_limits.{source} must be a table")
    try:
        per_run = int(override.get("per_run", limits.get("per_run", 100)))
        default_daily = limits.get("per_day", 0) if source == "hh.ru" else 0
        per_day = int(override.get("per_day", default_daily))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"invalid application limit for {source}") from exc
    if per_run < 1 or per_day < 0:
        raise ConfigError(f"application limits for {source} must have per_run > 0 and per_day >= 0")
    return {"per_run": per_run, "per_day": per_day}


def search_origins(raw: dict[str, Any], preset_name: str | None = None) -> dict[str, str]:
    preset = preset_name or raw.get("preset")
    origins = {key: "default" for key in DEFAULT_SEARCH}
    origins.update({key: "preset" for key in ROLE_PRESETS.get(str(preset), {})})
    origins.update({key: "toml" for key in raw if key != "preset"})
    if preset_name:
        for key in ("queries", "include_terms", "exclude_titles", "role_terms", "required_role_terms",
                    "title_role_terms", "incompatible_title_terms", "resume_key",
                    "exclude_title_patterns", "exclude_description_patterns",
                    "exclude_location_patterns"):
            if key in ROLE_PRESETS.get(preset_name, {}):
                origins[key] = "cli preset"
    return origins
