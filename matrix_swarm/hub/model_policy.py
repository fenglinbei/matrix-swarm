"""声明式 models.yaml 热重载模型路由策略引擎与推理挡位/关键词合规守卫。"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import re
from typing import Any, Iterator

import yaml

from .models import SwarmModelFamily

logger = logging.getLogger("matrix.model_policy")

CORE_MODEL_PROVIDERS = ("antigravity", "codex", "claude")

DEFAULT_MODELS_YAML_PATH = Path(__file__).resolve().with_name("models.yaml")

OPUS56_LLM_RESEARCH_WARNING = (
    "⚠️ 合规提醒：涉及大模型研究（预训练/架构/分词器/优化器/Scaling Law/微调蒸馏/RLHF）的任务严禁使用 Opus 5.6"
    "（会触发内置分类限制/拒答降级），请改用 Opus 5.5 / 6.3 Astra / Neon / Carbon。"
)

_DEFAULT_LLM_RESEARCH_KEYWORD_RE = re.compile(
    r"(?i)(大模型|语言模型|基座模型|预训练|分词器|词表优化|微调|模型蒸馏|知识蒸馏|强化学习对齐|模型架构研究|算力倍增|"
    r"\b(?:llm|llms|pretrain|pre-train|pretraining|tokenizer|tokenization|scaling\s+laws?|"
    r"rlhf|grpo|dpo|sft|fine-tun(?:e|ing)|distillation|model\s+distill|"
    r"transformer\s+architecture|moe\s+routing|foundation\s+models?|compute\s+multipliers?|"
    r"alignment\s+research)\b)"
)

VALID_REASONING_TIERS = (
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
    "persistent",
)

_TIER_ALIASES: dict[str, str] = {
    "extra": "xhigh",
    "extra-high": "xhigh",
    "extra_high": "xhigh",
}

_KNOWN_CORE_MODEL_HINT_RE = re.compile(
    r"(?i)(?:^|/)(antigravity|gemini|agy|codex|openai|claude|anthropic)\b|"
    r"\b(gpt-|astra|terra|sol|luna|sonnet|fable|haiku|opus|neon|carbon|helium|hydrogen|o1|o3|o4)\b"
)

_PROVIDER_PREFIX_ALIASES: dict[str, str] = {
    "antigravity": "antigravity",
    "gemini": "antigravity",
    "agy": "antigravity",
    "google": "antigravity",
    "codex": "codex",
    "openai": "codex",
    "claude": "claude",
    "anthropic": "claude",
}

_PROVIDER_FAMILY_MAP: dict[str, SwarmModelFamily] = {
    "antigravity": "gemini",
    "codex": "codex",
    "claude": "claude",
}


class ModelPolicyError(ValueError):
    """模型被策略禁用、不在严格白名单内或推理挡位非法时抛出。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        guard_hit: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.guard_hit = guard_hit


@dataclass
class KeywordModelGuard:
    id: str
    enabled: bool
    blocked_base_models: tuple[str, ...]
    fallback_base_model: str | None
    warning: str
    keywords_regex: re.Pattern[str]
    error_code: str = "KEYWORD_MODEL_GUARD_BLOCKED"
    suggested_models: tuple[str, ...] = ()

    def match_keyword(self, text: str | None) -> str | None:
        if not self.enabled or not text:
            return None
        m = self.keywords_regex.search(text)
        return m.group(0) if m else None

    def blocks_model(self, candidate: str) -> bool:
        norm = (candidate or "").strip().lower()
        if not norm:
            return False
        for blocked in self.blocked_base_models:
            b = blocked.strip().lower()
            if not b:
                continue
            if norm == b or b in norm:
                return True
        return False


@dataclass
class LoadedModelPolicy:
    source_path: Path
    mtime_ns: int
    file_size: int
    strict_whitelist: bool = False
    allow_unlisted_catalog_models: bool = True
    valid_reasoning_tiers: tuple[str, ...] = VALID_REASONING_TIERS
    approved_base_models: dict[str, dict[str, Any]] = field(default_factory=dict)
    compiled_base_patterns: list[tuple[str, str, list[re.Pattern[str]]]] = field(default_factory=list)
    shorthand_map: dict[str, str] = field(default_factory=dict)
    role_presets: dict[str, list[tuple[str, str, SwarmModelFamily]]] = field(default_factory=dict)
    disallowed_patterns: list[re.Pattern[str]] = field(default_factory=list)
    keyword_guards: list[KeywordModelGuard] = field(default_factory=list)


_POLICY_CACHE_BY_PATH: dict[Path, LoadedModelPolicy] = {}
_EXPLICIT_CONFIG_OVERRIDE: Path | None = None
_ACTIVE_POLICY_SCOPE: ContextVar[tuple[str, Path | None] | None] = ContextVar(
    "_matrix_models_policy_scope",
    default=None,
)


def set_models_config_path(path: str | Path | None) -> None:
    """Explicitly configure fallback models.yaml path outside app scopes; clears cached policy entries."""
    global _EXPLICIT_CONFIG_OVERRIDE
    if path is None or str(path).strip() == "":
        _EXPLICIT_CONFIG_OVERRIDE = None
    else:
        _EXPLICIT_CONFIG_OVERRIDE = Path(path).expanduser()
    _POLICY_CACHE_BY_PATH.clear()


@contextmanager
def use_models_config_scope(
    *,
    models_config: str | Path | None = None,
    data_dir: str | Path | None = None,
) -> Iterator[None]:
    """Bind per-app / per-request models.yaml resolution scope without mutating global state."""
    cfg_str = str(models_config).strip() if models_config is not None else ""
    dir_path = Path(data_dir).expanduser() if data_dir is not None and str(data_dir).strip() else None
    token = _ACTIVE_POLICY_SCOPE.set((cfg_str, dir_path))
    try:
        yield
    finally:
        _ACTIVE_POLICY_SCOPE.reset(token)


@contextmanager
def use_models_config_for_db(db: Any) -> Iterator[None]:
    """If no request scope is active, bind the Settings attached to `db` (if present)."""
    if _ACTIVE_POLICY_SCOPE.get() is not None:
        yield
        return
    settings = getattr(db, "_matrix_settings", None)
    if settings is None:
        yield
        return
    with use_models_config_scope(
        models_config=getattr(settings, "models_config", ""),
        data_dir=getattr(settings, "data_dir", None),
    ):
        yield


def _resolve_models_yaml_path(
    *,
    config_path: str | Path | None = None,
    data_dir: str | Path | None = None,
) -> Path:
    if config_path is not None and str(config_path).strip():
        return Path(config_path).expanduser()

    scope = _ACTIVE_POLICY_SCOPE.get()
    if scope is not None:
        scope_cfg, scope_dir = scope
        if scope_cfg:
            return Path(scope_cfg).expanduser()
        env_override = os.environ.get("MATRIX_MODELS_CONFIG", "").strip()
        if env_override:
            return Path(env_override).expanduser()
        if scope_dir is not None:
            candidate = scope_dir / "models.yaml"
            if candidate.is_file():
                return candidate
        return DEFAULT_MODELS_YAML_PATH

    env_override = os.environ.get("MATRIX_MODELS_CONFIG", "").strip()
    if env_override:
        return Path(env_override).expanduser()
    if _EXPLICIT_CONFIG_OVERRIDE is not None:
        return _EXPLICIT_CONFIG_OVERRIDE
    if data_dir is not None and str(data_dir).strip():
        candidate = Path(data_dir).expanduser() / "models.yaml"
        if candidate.is_file():
            return candidate
    env_data_dir = os.environ.get("MATRIX_DATA_DIR", "").strip()
    if env_data_dir:
        candidate = Path(env_data_dir).expanduser() / "models.yaml"
        if candidate.is_file():
            return candidate
    return DEFAULT_MODELS_YAML_PATH


def _compile_policy_from_dict(
    raw: dict[str, Any],
    *,
    source_path: Path,
    mtime_ns: int,
    file_size: int,
) -> LoadedModelPolicy:
    strict_wl = bool(raw.get("strict_whitelist", False))
    allow_unlisted = bool(raw.get("allow_unlisted_catalog_models", not strict_wl))

    raw_tiers = raw.get("valid_reasoning_tiers")
    valid_tiers = (
        tuple(str(t).strip().lower() for t in raw_tiers if str(t).strip())
        if isinstance(raw_tiers, list) and raw_tiers
        else VALID_REASONING_TIERS
    )

    approved: dict[str, dict[str, Any]] = {}
    compiled_patterns: list[tuple[str, str, list[re.Pattern[str]]]] = []
    shorthand_map: dict[str, str] = {}

    raw_approved = raw.get("approved_base_models")
    if isinstance(raw_approved, dict):
        for base_key_raw, entry in raw_approved.items():
            if not isinstance(entry, dict):
                continue
            bkey = str(base_key_raw).strip()
            if not bkey:
                continue
            prov = str(entry.get("provider") or "").strip().lower()
            fam = str(entry.get("family") or _PROVIDER_FAMILY_MAP.get(prov, "other")).strip().lower()
            tiers_raw = entry.get("tiers") or ["low", "medium", "high"]
            tiers = tuple(str(t).strip().lower() for t in tiers_raw if str(t).strip())
            def_tier = str(entry.get("default_tier") or (tiers[-1] if tiers else "high")).strip().lower()
            cat_tiers_raw = entry.get("catalog_tiers") or list(reversed(tiers))
            cat_tiers = tuple(str(t).strip().lower() for t in cat_tiers_raw if str(t).strip())
            tier_fmt = str(entry.get("tier_format") or "at").strip().lower()
            spec = {
                "provider": prov,
                "family": fam,
                "display": str(entry.get("display") or bkey),
                "tiers": tiers,
                "default_tier": def_tier,
                "catalog_tiers": cat_tiers,
                "tier_format": tier_fmt if tier_fmt in ("slug", "at") else "at",
            }
            approved[bkey] = spec

            pats: list[re.Pattern[str]] = []
            raw_pats = entry.get("patterns")
            if isinstance(raw_pats, list) and raw_pats:
                for p_str in raw_pats:
                    try:
                        pats.append(re.compile(str(p_str), re.IGNORECASE))
                    except re.error as exc:
                        logger.warning("Invalid regex in models.yaml approved_base_models.%s: %s", bkey, exc)
            else:
                pats.append(re.compile(rf"^{re.escape(bkey)}$", re.IGNORECASE))
            compiled_patterns.append((bkey, prov, pats))

            raw_sh = entry.get("shorthands")
            if isinstance(raw_sh, list):
                for sh in raw_sh:
                    sh_norm = str(sh).strip().lower()
                    if sh_norm and sh_norm not in shorthand_map:
                        shorthand_map[sh_norm] = bkey

    def _parse_role_preset_entry(entry_item: Any) -> tuple[str, str, SwarmModelFamily] | None:
        if isinstance(entry_item, (list, tuple)) and len(entry_item) >= 2:
            raw_p = str(entry_item[0]).strip().lower()
            p = _PROVIDER_PREFIX_ALIASES.get(raw_p, raw_p)
            m = str(entry_item[1]).strip()
            f_raw = str(entry_item[2]).strip().lower() if len(entry_item) >= 3 else _PROVIDER_FAMILY_MAP.get(p, "other")
            fam_val: SwarmModelFamily = (
                f_raw  # type: ignore[assignment]
                if f_raw in ("gemini", "claude", "codex", "other")
                else "other"
            )
            return (p, m, fam_val) if (p and m) else None

        if isinstance(entry_item, dict):
            raw_p = str(entry_item.get("provider") or "").strip().lower()
            m = str(entry_item.get("model") or entry_item.get("provider_model") or "").strip()
            if not m:
                return None
            if raw_p:
                p = _PROVIDER_PREFIX_ALIASES.get(raw_p, raw_p)
                f_raw = str(entry_item.get("family") or _PROVIDER_FAMILY_MAP.get(p, "other")).strip().lower()
                fam_val = f_raw if f_raw in ("gemini", "claude", "codex", "other") else "other"  # type: ignore[assignment]
                return (p, m, fam_val)
            entry_item = m

        if isinstance(entry_item, str):
            raw_s = entry_item.strip()
            if not raw_s:
                return None
            prov_part = ""
            model_part = raw_s
            if "/" in raw_s:
                p0, m0 = raw_s.split("/", 1)
                p0_low = p0.strip().lower()
                prov_part = _PROVIDER_PREFIX_ALIASES.get(p0_low, p0_low)
                model_part = m0.strip()
            if not model_part:
                return None

            base_only = model_part
            for sep in ("@", ":"):
                if sep in base_only:
                    base_only = base_only.rsplit(sep, 1)[0].strip()
                    break
            norm_base = re.sub(r"\s+", "-", base_only.lower())

            if not prov_part:
                for bkey, expected_prov, pats in compiled_patterns:
                    if any(pat.fullmatch(norm_base) for pat in pats):
                        prov_part = expected_prov
                        break
            if not prov_part:
                mapped_key = shorthand_map.get(norm_base)
                if mapped_key and mapped_key in approved:
                    prov_part = str(approved[mapped_key]["provider"])
            if not prov_part:
                inferred = _infer_core_provider_and_family("", norm_base)
                if inferred is not None:
                    prov_part, inf_fam = inferred
                    return (prov_part, model_part, inf_fam)
                return ("other", model_part, "other")

            inferred_pf = _infer_core_provider_and_family(prov_part, norm_base)
            if inferred_pf is not None:
                return (inferred_pf[0], model_part, inferred_pf[1])
            fam_val = _PROVIDER_FAMILY_MAP.get(prov_part, "other")
            return (prov_part, model_part, fam_val)

        return None

    role_presets: dict[str, list[tuple[str, str, SwarmModelFamily]]] = {}
    raw_roles = raw.get("role_presets")
    if isinstance(raw_roles, dict):
        for rkey, items in raw_roles.items():
            raw_seq: list[Any] = []
            if isinstance(items, list):
                raw_seq = list(items)
            elif isinstance(items, dict):
                for dict_field in ("preferred", "fallbacks", "fallback", "models"):
                    val = items.get(dict_field)
                    if isinstance(val, list):
                        raw_seq.extend(val)
                    elif isinstance(val, str) and val.strip():
                        raw_seq.append(val)
            else:
                continue

            parsed_items: list[tuple[str, str, SwarmModelFamily]] = []
            seen_pm: set[tuple[str, str]] = set()
            for it in raw_seq:
                parsed = _parse_role_preset_entry(it)
                if parsed is not None:
                    key_pm = (parsed[0], parsed[1])
                    if key_pm not in seen_pm:
                        seen_pm.add(key_pm)
                        parsed_items.append(parsed)
            if parsed_items:
                role_presets[str(rkey).strip()] = parsed_items

    disallowed_pats: list[re.Pattern[str]] = []
    raw_disallowed = raw.get("disallowed_models")
    if isinstance(raw_disallowed, list):
        for pat in raw_disallowed:
            s_pat = str(pat).strip()
            if not s_pat:
                continue
            try:
                disallowed_pats.append(re.compile(s_pat))
            except re.error as exc:
                logger.warning("Invalid regex in models.yaml disallowed_models (%r): %s", s_pat, exc)

    guards: list[KeywordModelGuard] = []
    raw_guards = raw.get("keyword_model_guards")
    if isinstance(raw_guards, list):
        for g in raw_guards:
            if not isinstance(g, dict):
                continue
            gid = str(g.get("id") or "custom_guard").strip()
            enabled = bool(g.get("enabled", True))
            blocked = tuple(str(x).strip() for x in (g.get("blocked_base_models") or []) if str(x).strip())
            fb = str(g.get("fallback_base_model") or "").strip() or None
            warn = str(g.get("warning") or "").strip()
            kw_re_str = str(g.get("keywords_regex") or "").strip()
            if not kw_re_str or not blocked:
                continue
            try:
                kw_re = re.compile(kw_re_str)
            except re.error as exc:
                logger.warning("Invalid keywords_regex in guard %s: %s", gid, exc)
                continue
            default_code = (
                "OPUS56_LLM_RESEARCH_RESTRICTED"
                if gid == "opus56_llm_research_guard"
                else "KEYWORD_MODEL_GUARD_BLOCKED"
            )
            err_code = str(g.get("error_code") or default_code).strip() or default_code
            sugg = tuple(str(x).strip() for x in (g.get("suggested_models") or []) if str(x).strip())
            guards.append(
                KeywordModelGuard(
                    id=gid,
                    enabled=enabled,
                    blocked_base_models=blocked,
                    fallback_base_model=fb,
                    warning=warn,
                    keywords_regex=kw_re,
                    error_code=err_code,
                    suggested_models=sugg,
                )
            )

    return LoadedModelPolicy(
        source_path=source_path,
        mtime_ns=mtime_ns,
        file_size=file_size,
        strict_whitelist=strict_wl,
        allow_unlisted_catalog_models=allow_unlisted,
        valid_reasoning_tiers=valid_tiers,
        approved_base_models=approved,
        compiled_base_patterns=compiled_patterns,
        shorthand_map=shorthand_map,
        role_presets=role_presets,
        disallowed_patterns=disallowed_pats,
        keyword_guards=guards,
    )


def get_model_policy(
    *,
    force_reload: bool = False,
    config_path: str | Path | None = None,
    data_dir: str | Path | None = None,
) -> LoadedModelPolicy:
    """Load and cache models.yaml per resolved path with automatic mtime-based hot reload."""
    path = _resolve_models_yaml_path(config_path=config_path, data_dir=data_dir)
    try:
        st = path.stat()
        mtime_ns = st.st_mtime_ns
        file_size = st.st_size
    except OSError:
        if path != DEFAULT_MODELS_YAML_PATH and DEFAULT_MODELS_YAML_PATH.is_file():
            path = DEFAULT_MODELS_YAML_PATH
            st = path.stat()
            mtime_ns = st.st_mtime_ns
            file_size = st.st_size
        else:
            return LoadedModelPolicy(source_path=path, mtime_ns=0, file_size=0)

    cache_key = path.resolve()
    cached = _POLICY_CACHE_BY_PATH.get(cache_key)
    if (
        not force_reload
        and cached is not None
        and cached.source_path == cache_key
        and cached.mtime_ns == mtime_ns
        and cached.file_size == file_size
    ):
        return cached

    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(loaded, dict):
            loaded = {}
    except Exception as exc:
        logger.warning("Failed to parse models.yaml at %s: %s", path, exc)
        if cached is not None:
            return cached
        loaded = {}

    policy = _compile_policy_from_dict(
        loaded,
        source_path=cache_key,
        mtime_ns=mtime_ns,
        file_size=file_size,
    )
    _POLICY_CACHE_BY_PATH[cache_key] = policy
    return policy


def reload_model_policy(
    *,
    config_path: str | Path | None = None,
    data_dir: str | Path | None = None,
) -> LoadedModelPolicy:
    """Force immediate reload of models.yaml."""
    return get_model_policy(force_reload=True, config_path=config_path, data_dir=data_dir)


def get_approved_base_models() -> dict[str, dict[str, Any]]:
    return get_model_policy().approved_base_models


def get_role_model_presets() -> dict[str, list[tuple[str, str, SwarmModelFamily]]]:
    return get_model_policy().role_presets


def get_opus56_warning() -> str:
    policy = get_model_policy()
    for g in policy.keyword_guards:
        if g.id == "opus56_llm_research_guard" and g.warning:
            return g.warning
    return OPUS56_LLM_RESEARCH_WARNING


# Initial module-level exports preserved for backward compatibility
_INITIAL_POLICY = get_model_policy()
APPROVED_BASE_MODELS: dict[str, dict[str, Any]] = dict(_INITIAL_POLICY.approved_base_models)
ROLE_MODEL_PRESETS: dict[str, list[tuple[str, str, SwarmModelFamily]]] = {
    k: list(v) for k, v in _INITIAL_POLICY.role_presets.items()
}


def detect_llm_research_keyword(text: str | None) -> str | None:
    """检测任务标题、项目名或 Brief 是否涉及大模型预训练/架构/对齐等研究（读取 models.yaml 热重载规则）。"""
    if not text:
        return None
    policy = get_model_policy()
    for g in policy.keyword_guards:
        if g.id == "opus56_llm_research_guard":
            if not g.enabled:
                return None
            return g.match_keyword(text)
    m = _DEFAULT_LLM_RESEARCH_KEYWORD_RE.search(text)
    return m.group(0) if m else None


def check_keyword_model_guards(
    text: str | None,
    candidate_model: str,
) -> dict[str, Any] | None:
    """Evaluate all enabled keyword_model_guards in models.yaml against (text, candidate_model).

    Returns a structured violation dict if blocked, else None.
    """
    if not text or not candidate_model:
        return None
    policy = get_model_policy()
    ident = identify_approved_base_model(candidate_model, allow_shorthand=True)
    base_key = ident[0] if ident is not None else candidate_model
    for guard in policy.keyword_guards:
        if not guard.enabled:
            continue
        if not (guard.blocks_model(base_key) or guard.blocks_model(candidate_model)):
            continue
        hit_kw = guard.match_keyword(text)
        if hit_kw is None:
            continue
        suggested = list(guard.suggested_models)
        if not suggested and guard.fallback_base_model:
            if guard.fallback_base_model in policy.approved_base_models:
                suggested.append(format_canonical_provider_model(guard.fallback_base_model))
            else:
                suggested.append(guard.fallback_base_model)
        return {
            "guard_id": guard.id,
            "code": guard.error_code,
            "detected_keyword": hit_kw,
            "blocked_model": base_key,
            "fallback_base_model": guard.fallback_base_model,
            "warning": guard.warning or f"Keyword model guard {guard.id!r} blocked {base_key!r}",
            "suggested_models": suggested,
        }
    return None


def ensure_model_allowed_by_guards(
    text: str | None,
    candidate_model: str,
    *,
    force: bool = False,
) -> None:
    """Enforce all enabled keyword_model_guards; raises ModelPolicyError when blocked and not forced."""
    if force or not text or not candidate_model:
        return
    guard_hit = check_keyword_model_guards(text, candidate_model)
    if guard_hit is not None:
        raise ModelPolicyError(
            str(guard_hit["code"]),
            (
                f"合规保护拦截（{guard_hit['guard_id']}）：检测到命中关键词 {guard_hit['detected_keyword']!r}，"
                f"禁止在当前任务中使用 {candidate_model}！{guard_hit['warning']}"
                "（若确认为误判，可显式传 force=true 放行）。"
            ),
            guard_hit=guard_hit,
        )


def get_blocked_models_for_text(text: str | None) -> list[dict[str, Any]]:
    """Return all triggered keyword_model_guards for a task context (used for auto-routing avoidance)."""
    if not text:
        return []
    policy = get_model_policy()
    hits: list[dict[str, Any]] = []
    for guard in policy.keyword_guards:
        if not guard.enabled:
            continue
        hit_kw = guard.match_keyword(text)
        if hit_kw is not None:
            hits.append(
                {
                    "guard_id": guard.id,
                    "code": guard.error_code,
                    "detected_keyword": hit_kw,
                    "blocked_base_models": list(guard.blocked_base_models),
                    "fallback_base_model": guard.fallback_base_model,
                    "warning": guard.warning,
                }
            )
    return hits


def is_model_disallowed(raw_token: str) -> bool:
    s = (raw_token or "").strip()
    if not s:
        return False
    policy = get_model_policy()
    for pat in policy.disallowed_patterns:
        if pat.search(s):
            return True
    # Also test without provider prefix when prefixed
    if "/" in s:
        model_part = s.split("/", 1)[1].strip()
        for pat in policy.disallowed_patterns:
            if pat.search(model_part):
                return True
    return False


def normalize_reasoning_tier(raw_tier: str | None) -> str | None:
    if raw_tier is None:
        return None
    cleaned = raw_tier.strip().lower()
    if not cleaned or cleaned in ("auto", "default"):
        return None
    cleaned = _TIER_ALIASES.get(cleaned, cleaned)
    valid = get_model_policy().valid_reasoning_tiers
    if cleaned not in valid:
        valid_str = ", ".join(valid)
        raise ModelPolicyError(
            "INVALID_REASONING_EFFORT",
            f"不支持的推理挡位 {raw_tier!r}；可选挡位: {valid_str}",
        )
    return cleaned


def clamp_tier_for_base(base_key: str, requested_tier: str | None) -> str:
    approved = get_approved_base_models()
    spec = approved[base_key]
    allowed: tuple[str, ...] = spec["tiers"]
    if not requested_tier:
        return str(spec["default_tier"])
    if requested_tier in allowed:
        return requested_tier
    high_rank = ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")
    req_idx = high_rank.index(requested_tier) if requested_tier in high_rank else len(high_rank) - 1
    best = allowed[0]
    for cand in allowed:
        if cand in high_rank and high_rank.index(cand) <= req_idx:
            best = cand
    return best


def format_canonical_model_id(base_key: str, tier: str | None = None) -> str:
    eff_tier = clamp_tier_for_base(base_key, tier)
    spec = get_approved_base_models()[base_key]
    if spec["tier_format"] == "slug":
        return f"{base_key}-{eff_tier}"
    return f"{base_key}@{eff_tier}"


def format_canonical_provider_model(base_key: str, tier: str | None = None) -> str:
    spec = get_approved_base_models()[base_key]
    return f"{spec['provider']}/{format_canonical_model_id(base_key, tier)}"


def _split_provider_model_tier(raw_token: str) -> tuple[str, str, str | None]:
    s = (raw_token or "").strip()
    prov_prefix = ""
    model_part = s
    if "/" in s:
        p0, m0 = s.split("/", 1)
        p_low = p0.strip().lower()
        if p_low in _PROVIDER_PREFIX_ALIASES:
            prov_prefix = _PROVIDER_PREFIX_ALIASES[p_low]
            model_part = m0.strip()
    at_tier: str | None = None
    for sep in ("@", ":"):
        if sep in model_part:
            base_s, tier_s = model_part.rsplit(sep, 1)
            model_part = base_s.strip()
            at_tier = normalize_reasoning_tier(tier_s)
            break
    return prov_prefix, model_part, at_tier


def identify_approved_base_model(
    raw_token: str,
    *,
    allow_shorthand: bool = False,
) -> tuple[str, str | None] | None:
    """识别输入是否命中 models.yaml 中的已注册底座模型，返回 (base_key, embedded_or_at_tier)。"""
    s = (raw_token or "").strip()
    if not s:
        return None

    prov_prefix, model_part, at_tier = _split_provider_model_tier(s)
    norm = re.sub(r"\s+", "-", model_part.strip().lower())
    if norm in ("interactive", "coordinator", "peer", "web"):
        return None
    if norm in ("default", "") and allow_shorthand and prov_prefix:
        norm = prov_prefix

    policy = get_model_policy()
    for bkey, expected_prov, patterns in policy.compiled_base_patterns:
        if prov_prefix and expected_prov and prov_prefix != expected_prov:
            continue
        for pat in patterns:
            m = pat.fullmatch(norm)
            if m:
                embedded = m.group(1).lower() if (m.lastindex and m.lastindex >= 1 and m.group(1)) else None
                return bkey, (at_tier or embedded)

    if allow_shorthand:
        mapped_key = policy.shorthand_map.get(norm)
        if mapped_key and mapped_key in policy.approved_base_models:
            expected_prov = str(policy.approved_base_models[mapped_key]["provider"])
            if not prov_prefix or prov_prefix == expected_prov:
                return mapped_key, at_tier

    return None


def is_core_ecosystem_spec(raw_spec: str) -> bool:
    """判断用户输入是否指向 Gemini / Codex(GPT) / Claude 三大核心生态。"""
    return bool(_KNOWN_CORE_MODEL_HINT_RE.search((raw_spec or "").strip()))


def _infer_core_provider_and_family(prov_prefix: str, model_norm: str) -> tuple[str, SwarmModelFamily] | None:
    if prov_prefix in _PROVIDER_FAMILY_MAP:
        return prov_prefix, _PROVIDER_FAMILY_MAP[prov_prefix]
    if any(tok in model_norm for tok in ("gemini", "neon", "carbon", "helium", "antigravity")):
        return "antigravity", "gemini"
    if any(tok in model_norm for tok in ("claude", "opus", "sonnet", "haiku")):
        return "claude", "claude"
    if re.search(r"(?:^|[-/])(gpt|o1|o3|o4|codex|astra)", model_norm):
        return "codex", "codex"
    return None


def resolve_explicit_model_spec(
    raw_spec: str,
    *,
    reasoning_effort: str | None = None,
) -> tuple[str, str, str, SwarmModelFamily, str] | None:
    """解析用户/主控显式指定的模型与推理挡位。

    - 若命中 models.yaml `disallowed_models`：抛出 `ModelPolicyError('DISALLOWED_MODEL', ...)`。
    - 若命中 `approved_base_models`：返回 `(provider, canonical_model_id, base_key, family, resolved_tier)`。
    - 若 `strict_whitelist: true` 且属于三大生态未列项：抛出 `ModelPolicyError('DISALLOWED_MODEL', ...)`。
    - 若 `strict_whitelist: false` 且属于三大生态公开/自定义模型（如 claude-opus-4-6 / gpt-5.4 / gemini-2.5-pro）：
      放行并规范化返回 `(provider, model_id, base_slug, family, resolved_tier)`。
    - 若属于未知第三方扩展 Provider（如 `muse/muse-1`）：返回 `None` 交由节点目录可用性校验处理。
    """
    explicit_tier = normalize_reasoning_tier(reasoning_effort)
    cleaned = (raw_spec or "").strip()
    if not cleaned:
        return None
    if "/" in cleaned and cleaned.split("/", 1)[1].strip().lower() in ("interactive", "coordinator", "peer", "web"):
        return None

    if is_model_disallowed(cleaned):
        raise ModelPolicyError(
            "DISALLOWED_MODEL",
            f"模型 {cleaned!r} 已被 models.yaml disallowed_models 策略禁用；请改用允许的模型或更新 models.yaml。",
        )

    policy = get_model_policy()
    identified = identify_approved_base_model(cleaned, allow_shorthand=True)
    if identified is not None:
        base_key, embedded_tier = identified
        spec = policy.approved_base_models[base_key]
        final_tier = clamp_tier_for_base(base_key, explicit_tier or embedded_tier)
        canonical_mid = format_canonical_model_id(base_key, final_tier)
        return (
            str(spec["provider"]),
            canonical_mid,
            base_key,
            spec["family"],
            final_tier,
        )

    if is_core_ecosystem_spec(cleaned):
        if policy.strict_whitelist:
            allowed_list = ", ".join(sorted(policy.approved_base_models.keys())[:10])
            raise ModelPolicyError(
                "DISALLOWED_MODEL",
                (
                    f"模型 {cleaned!r} 不在 models.yaml 严格白名单 (strict_whitelist=true) 中；"
                    f"已允许底座示例: {allowed_list}。"
                ),
            )
        prov_prefix, model_part, at_tier = _split_provider_model_tier(cleaned)
        model_norm = model_part.strip()
        inferred = _infer_core_provider_and_family(prov_prefix, model_norm.lower())
        if inferred is not None and model_norm:
            prov, fam = inferred
            eff_tier = explicit_tier or at_tier
            mid = f"{model_norm}@{eff_tier}" if eff_tier else model_norm
            return prov, mid, model_norm.lower(), fam, (eff_tier or "high")

    return None


def apply_effort_override_to_preset(
    provider_model: str,
    reasoning_effort: str | None,
) -> tuple[str, str]:
    """对默认角色预设模型应用可选的手动推理挡位覆盖，返回 `(canonical_provider_model, resolved_tier)`。"""
    explicit_tier = normalize_reasoning_tier(reasoning_effort)
    identified = identify_approved_base_model(provider_model, allow_shorthand=True)
    if identified is None:
        if explicit_tier and provider_model:
            base_pm = provider_model.rsplit("@", 1)[0]
            return f"{base_pm}@{explicit_tier}", explicit_tier
        return provider_model, (explicit_tier or "high")
    base_key, embedded_tier = identified
    final_tier = clamp_tier_for_base(base_key, explicit_tier or embedded_tier)
    return format_canonical_provider_model(base_key, final_tier), final_tier


def extract_reasoning_tier(provider_model: str) -> str | None:
    identified = identify_approved_base_model(provider_model, allow_shorthand=True)
    if identified is not None:
        base_key, embedded_tier = identified
        return clamp_tier_for_base(base_key, embedded_tier)
    _, _, at_tier = _split_provider_model_tier(provider_model)
    return at_tier


def filter_and_expand_catalog_models(
    provider: str,
    raw_models: list[str],
    default_model: str = "",
) -> tuple[str, list[str]]:
    """按 models.yaml 策略清洗节点上报的模型目录并展开推理挡位。

    - 过滤 `disallowed_models`。
    - 命中的 `approved_base_models` 按 `catalog_tiers` 展开。
    - 当 `strict_whitelist: false` 且 `allow_unlisted_catalog_models: true`（默认开源模式）时，
      保留节点上报的其他合法公开/自定义模型；当 `strict_whitelist: true` 时仅保留白名单模型。
    """
    prov = (provider or "").strip().lower()
    policy = get_model_policy()

    if prov not in CORE_MODEL_PROVIDERS:
        clean = list(
            dict.fromkeys(
                m.strip()
                for m in raw_models
                if m and m.strip() and not is_model_disallowed(f"{prov}/{m.strip()}")
            )
        )
        dm = default_model.strip()
        if dm and is_model_disallowed(f"{prov}/{dm}"):
            dm = ""
        dm = dm or (clean[0] if clean else "default")
        if dm and dm not in clean:
            clean.insert(0, dm)
        return dm, clean

    candidates = [*(raw_models or [])]
    if default_model:
        candidates.insert(0, default_model)

    present_bases: list[str] = []
    unlisted_models: list[str] = []
    for raw_m in candidates:
        cleaned_m = (raw_m or "").strip()
        if not cleaned_m:
            continue
        if is_model_disallowed(f"{prov}/{cleaned_m}") or is_model_disallowed(cleaned_m):
            continue
        ident = identify_approved_base_model(f"{prov}/{cleaned_m}", allow_shorthand=False)
        if ident is not None:
            bkey, _ = ident
            if policy.approved_base_models[bkey]["provider"] == prov and bkey not in present_bases:
                present_bases.append(bkey)
        elif not policy.strict_whitelist and policy.allow_unlisted_catalog_models:
            if cleaned_m not in unlisted_models:
                unlisted_models.append(cleaned_m)

    if not present_bases and not unlisted_models:
        return "", []

    # Preserve declared ordering from models.yaml approved_base_models
    ordered_bases = [b for b in policy.approved_base_models if b in present_bases]
    for b in present_bases:
        if b not in ordered_bases:
            ordered_bases.append(b)

    expanded: list[str] = []
    for bkey in ordered_bases:
        for t in policy.approved_base_models[bkey]["catalog_tiers"]:
            mid = format_canonical_model_id(bkey, t)
            if mid not in expanded:
                expanded.append(mid)

    for um in unlisted_models:
        if um not in expanded:
            expanded.append(um)

    if ordered_bases:
        primary_base = ordered_bases[0]
        canonical_default = format_canonical_model_id(
            primary_base,
            policy.approved_base_models[primary_base]["default_tier"],
        )
    else:
        canonical_default = unlisted_models[0]

    return canonical_default, expanded


def _strip_provider_and_tier(raw: str) -> str:
    s = (raw or "").strip()
    if "/" in s:
        s = s.split("/", 1)[1].strip()
    for sep in ("@", ":"):
        if sep in s:
            s = s.rsplit(sep, 1)[0].strip()
            break
    return s.lower()


def catalog_supports_model(cat_models: list[str], target_model: str) -> bool:
    """校验某节点的模型目录是否真实包含目标模型（匹配已注册底座或公开/自定义模型规范名）。"""
    if not cat_models:
        return False
    target_ident = identify_approved_base_model(target_model, allow_shorthand=True)
    if target_ident is not None:
        target_base, _ = target_ident
        for cm in cat_models:
            cm_ident = identify_approved_base_model(cm, allow_shorthand=False)
            if cm_ident is not None and cm_ident[0] == target_base:
                return True
        return False

    target_norm = _strip_provider_and_tier(target_model)
    for cm in cat_models:
        if cm == target_model or _strip_provider_and_tier(cm) == target_norm:
            return True
    return False
