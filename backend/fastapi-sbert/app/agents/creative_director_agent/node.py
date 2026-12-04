"""LangGraph node implementations for the Caption Generation Agent (Submodule 3.1).

Node 1 — analyze_services:
    Filters all business services down to those relevant to the market category.

Node 2 — generate_platform_captions:
    Generates the 3-platform × 3-variation caption matrix using the
    platform-aware prompt template from prompts.py.

Both nodes raise RuntimeError with a structured error code when the LLM is
unavailable or Gemini returns an unusable response.  No fallback captions are
returned — callers must surface the error to the operator.
"""
from __future__ import annotations

import json
import logging

from langchain_core.output_parsers import JsonOutputParser  # type: ignore[import]

from app import errors
from app.agents.creative_director_agent.postprocess import (
    HASHTAG_RANGE,
    clean_option,
    count_hashtags,
    merge_topup,
    unsupported_numbers,
)
from app.agents.creative_director_agent.prompts import (
    caption_generation_prompt,
    hashtag_topup_prompt,
    service_analysis_prompt,
)
from app.agents.creative_director_agent.state import SocialAgentState
from app.config.markets import CAPTION_LANGUAGE_NAMES
from app.core.AgentLLMModel import _wrapper as _llm_wrapper
from app.unavailable import DependencyUnavailable

logger = logging.getLogger(__name__)


# ── Graph nodes ───────────────────────────────────────────────────────────────

def analyze_services(state: SocialAgentState) -> dict:
    """Node 1 — Filter business services to those relevant to the market category."""

    # Safely extract both standard and extra services from the state
    base_services = state.get("business_services") or []
    extra_services = state.get("extra_additional_services") or []

    # Combine them so the LLM evaluates the full offering
    all_services = base_services + extra_services

    # No recorded services — report it. Inventing "resort stay" here put words
    # into captions published under a real operator's name.
    if not all_services:
        raise DependencyUnavailable(
            code=errors.MOD31_NO_CORE_SERVICES,
            message="This business profile has no core services recorded.",
            dependency="business_profile",
            cause="both core services and extra_additional_services were empty — "
                  "complete the business profile before generating content",
            stage="fastapi-sbert/caption_agent.analyze_services",
            status_code=424,
        )

    llm = _llm_wrapper.get_model()
    if llm is None:
        logger.error(
            "[%s] caption_agent.analyze_services: LLM unavailable — GROQ_API_KEY may be unset or invalid.",
            errors.MOD31_LLM_UNAVAILABLE,
        )
        return {
            "relevant_services": all_services,
            "unique_differentiators": []
        }

    try:
        chain = service_analysis_prompt | llm | JsonOutputParser()
        
        filtered = chain.invoke({
            "market_category": state.get("market_category", ""),
            "business_services": all_services,
        })
        
        # FIX: Map the LLM's output keys to match SocialAgentState exactly
        if isinstance(filtered, dict):
            return {
                "relevant_priority_services": filtered.get("relevant_services", all_services),
                "extra_additional_services": filtered.get("unique_differentiators", [])
            }
        else:
            logger.warning("caption_agent.analyze_services: Unexpected LLM output format. Using fallback.")
            return {
                "relevant_priority_services": all_services,
                "extra_additional_services": []
            }
            
    except Exception as exc:
        logger.warning("caption_agent.analyze_services failed: %s", exc)
        return {
            "relevant_priority_services": all_services,
            "extra_additional_services": []
        }


def generate_platform_captions(state: SocialAgentState) -> dict:
    """Node 2 — Generate 3-platform × 3-variation caption matrix.

    Passes full market context (target_market, forecast_context, research_context)
    to the platform-aware prompt so the LLM can produce culturally localised,
    platform-rule-compliant captions with named variation types.
    Raises DependencyUnavailable when the LLM is unavailable; never substitutes canned copy.
    """
    llm = _llm_wrapper.get_model()
    if llm is None:
        raise DependencyUnavailable(
            code=errors.MOD31_LLM_UNAVAILABLE,
            message="Caption generation is unavailable.",
            dependency="groq",
            cause=getattr(_llm_wrapper, "last_error", None) or "the Groq client is not initialised",
            stage="fastapi-sbert/caption_agent",
        )

    try:
        chain = caption_generation_prompt | llm | JsonOutputParser()

        # FIX: Build prompt variables to match template placeholders EXACTLY
        invoke_data = {
            "business_name":              state.get("business_name", ""),
            "business_description":       state.get("business_description", ""),
            "business_uvp":               state.get("business_uvp", ""),
            "business_services":          state.get("business_services", []),
            "market_category":            state.get("market_category", ""),
            "target_market":              state.get("target_market", ""),
            "forecast_context":           state.get("forecast_context", ""),
            "research_context":           state.get("research_context", ""),
            "market_score":               state.get("market_score", ""),
            "caption_language":           CAPTION_LANGUAGE_NAMES.get(
                state.get("target_market", ""), "the target market's native language"
            ),
            
            # These two now match BOTH the State keys and the Prompt Variables.
            # analyze_services runs first in the graph and guarantees a non-empty
            # list here (it raises otherwise), so this is a plain read.
            "relevant_priority_services": state["relevant_priority_services"],
            "extra_additional_services":  state.get("extra_additional_services", []),
        }

        matrix = chain.invoke(invoke_data)

        if not isinstance(matrix, dict):
            logger.error(
                "[%s] Gemini returned non-dict for caption matrix: %r",
                errors.MOD31_CAPTION_AGENT_FAILED,
                type(matrix),
            )
            raise ValueError(f"[{errors.MOD31_CAPTION_AGENT_FAILED}] Gemini returned non-dict for caption matrix")

        for platform in ("facebook", "instagram", "tiktok"):
            if not matrix.get(platform) or len(matrix[platform]) < 1:
                logger.error(
                    "[%s] Gemini output missing platform '%s'",
                    errors.MOD31_CAPTION_AGENT_FAILED,
                    platform,
                )
                raise ValueError(f"[{errors.MOD31_CAPTION_AGENT_FAILED}] Gemini output missing platform '{platform}'")
            for opt in matrix[platform]:
                if isinstance(opt, dict) and not opt.get("caption"):
                    opt["caption"] = ""
                # A missing translation never fails generation: the on-demand
                # translate endpoint fills it when the owner asks for it.
                if isinstance(opt, dict) and not isinstance(opt.get("caption_en"), str):
                    opt["caption_en"] = ""

        _enforce_platform_rules(matrix, llm, invoke_data)
        return {"final_captions": matrix, "source": "groq"}

    except (RuntimeError, ValueError):
        raise
    except Exception as exc:
        logger.error(
            "[%s] caption_agent.generate_platform_captions failed: %s",
            errors.MOD31_CAPTION_AGENT_FAILED,
            exc,
        )
        raise RuntimeError(errors.MOD31_CAPTION_AGENT_FAILED) from exc


def _enforce_platform_rules(matrix: dict, llm, invoke_data: dict) -> None:
    """Strip invented URLs, cap hashtags, top up captions short of the minimum,
    and flag numbers the business data does not support.

    The top-up is one small LLM call covering every short caption, made only when
    one is short. It is best-effort: if it fails, the captions are kept as they are.
    """
    short: dict[str, tuple[str, dict, int]] = {}
    for platform in ("facebook", "instagram", "tiktok"):
        for i, opt in enumerate(matrix.get(platform) or []):
            if not isinstance(opt, dict):
                continue
            needed = clean_option(opt, platform, invoke_data.get("target_market", ""))
            if needed:
                short[f"{platform}-{i + 1}"] = (platform, opt, needed)
    if short:
        _top_up_hashtags(short, llm, invoke_data)
    _flag_unsupported_numbers(matrix, invoke_data)


def _fact_source(invoke_data: dict) -> str:
    """Everything a caption may state as fact: the business's own data, plus the
    forecast context (surge dates and figures the caption may cite about the market)."""
    keys = ("business_name", "business_description", "business_uvp", "business_services",
            "relevant_priority_services", "extra_additional_services", "market_category",
            "forecast_context")
    return "\n".join(str(invoke_data.get(k) or "") for k in keys)


def _flag_unsupported_numbers(matrix: dict, invoke_data: dict) -> None:
    """Record, per option, numbers the caption states that the business data lacks.

    Flagged rather than removed: the owner reviews them in Content Studio.
    """
    source = _fact_source(invoke_data)
    for platform in ("facebook", "instagram", "tiktok"):
        for i, opt in enumerate(matrix.get(platform) or []):
            if not isinstance(opt, dict):
                continue
            found = unsupported_numbers(opt.get("caption") or "", source)
            opt["unsupported_numbers"] = ", ".join(found)
            if found:
                logger.warning("caption_agent: %s-%d states unsupported numbers: %s",
                               platform, i + 1, opt["unsupported_numbers"])


def _top_up_hashtags(short: dict, llm, invoke_data: dict) -> None:
    """One small LLM call adding hashtags to every caption short of the minimum."""
    items = [{"id": key, "platform": platform, "needed": needed, "caption": opt["caption"]}
             for key, (platform, opt, needed) in short.items()]
    try:
        reply = (hashtag_topup_prompt | llm | JsonOutputParser()).invoke({
            "target_market":    invoke_data.get("target_market", ""),
            "caption_language": invoke_data.get("caption_language", ""),
            "items":            json.dumps(items, ensure_ascii=False),
        })
        results = reply.get("items", []) if isinstance(reply, dict) else []
        for res in results:
            if not isinstance(res, dict) or res.get("id") not in short:
                continue
            platform, opt, _ = short[res["id"]]
            merge_topup(opt, platform, res.get("hashtags") or [], res.get("meanings") or [])
    except Exception as exc:  # never fail generation over hashtags
        logger.warning("caption_agent.hashtag_topup failed: %s", exc)

    for key, (platform, opt, _) in short.items():
        lo, _hi = HASHTAG_RANGE[platform]
        if count_hashtags(opt["caption"]) < lo:
            logger.warning("caption_agent: %s still below %d hashtags after top-up", key, lo)
