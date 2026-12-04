"""Caption clean-up: invented URLs, hashtag ranges, and the hashtag top-up.

Examples are taken from real captions the agent produced in the RQ3 evaluation.
Run with: pytest tests/unit/test_caption_postprocess.py -v
"""
import json

from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda

from app.agents.creative_director_agent import node
from app.agents.creative_director_agent.postprocess import (
    clean_option,
    count_hashtags,
    merge_topup,
    strip_urls,
    trim_hashtags,
    unsupported_numbers,
)
from app.services.caption_formatting import transform_captions
from app.agents.creative_director_agent.prompts import caption_generation_prompt


# ── URLs ──────────────────────────────────────────────────────────────────────

def test_invented_urls_become_a_link_phrase():
    assert (strip_urls("詳しくは https://example.com をご覧ください。", "下のリンク")
            == "詳しくは下のリンクをご覧ください。")
    assert (strip_urls("Reserve your spot at https://goodcupph.com/book.", "the link below")
            == "Reserve your spot at the link below.")
    assert (strip_urls("자세히 보기: https://example.com\n\n#세부여행", "아래 링크")
            == "자세히 보기: 아래 링크\n\n#세부여행")
    assert (strip_urls("자세한 정보와 예약은 https://goodcup.ph/ko 에서 확인해 주세요.", "아래 링크")
            == "자세한 정보와 예약은 아래 링크에서 확인해 주세요.")


def test_bare_domains_www_and_emails_are_removed():
    assert strip_urls("Visit www.goodcup.ph today", "X") == "Visit X today"
    assert strip_urls("Plan your trip 👉 sugbomercado.com now", "X") == "Plan your trip 👉 X now"
    assert strip_urls("Email hello@goodcup.ph to book", "X") == "Email to book"


def test_text_without_urls_is_untouched():
    text = "Cebu's best coffee ☕\n\n#Cebu #CebuCafe #セブ島"
    assert strip_urls(text, "X") is text
    assert strip_urls("Open 8 a.m. daily, see you at St. Nino.", "X") == "Open 8 a.m. daily, see you at St. Nino."


# ── hashtags ──────────────────────────────────────────────────────────────────

def test_trim_keeps_the_first_hashtags():
    text = "Dive with us!\n\n#a #b #c #d #e #f #g"
    out = trim_hashtags(text, 5)
    assert out == "Dive with us!\n\n#a #b #c #d #e"


def test_trim_drops_meanings_in_english_reading_aid():
    text = "Healing trip\n#세부여행 (Cebu trip)\n#힐링 (healing)\n#Cebu"
    assert trim_hashtags(text, 1, with_meanings=True) == "Healing trip\n#세부여행 (Cebu trip)"


def test_clean_option_reports_shortfall_and_localises_link():
    opt = {"caption": "詳しくは https://example.com をご覧ください。\n#セブ島",
           "caption_en": "See https://example.com for details.\n#セブ島 (Cebu Island)"}
    assert clean_option(opt, "instagram", "Japan") == 9
    assert "プロフィールのリンク" in opt["caption"]
    assert "the link in bio" in opt["caption_en"]

    fb = {"caption": "Book now: https://x.com\n\n#Cebu #Food #Travel #Eat #More"}
    assert clean_option(fb, "facebook", "USA") == 0
    assert fb["caption"] == "Book now: the link below\n\n#Cebu #Food #Travel"


def test_merge_topup_appends_new_tags_only_up_to_the_maximum():
    opt = {"caption": "Coffee time\n\n#Cebu", "caption_en": "Coffee time\n\n#Cebu"}
    added = merge_topup(opt, "tiktok", ["#cebu", "CebuCafe", "#Coffee", "#bad tag", "#Food", "#More"],
                        ["", "", "", "", "", ""])
    assert added == 4                                   # #cebu duplicate, "#bad tag" malformed
    assert opt["caption"] == "Coffee time\n\n#Cebu #CebuCafe #Coffee #Food #More"
    assert count_hashtags(opt["caption"]) == 5


def test_merge_topup_instagram_one_per_line_with_meanings():
    opt = {"caption": "세부 힐링\n\n#세부", "caption_en": "Cebu healing\n\n#세부 (Cebu)"}
    merge_topup(opt, "instagram", ["#세부여행"], ["Cebu trip"])
    assert opt["caption"] == "세부 힐링\n\n#세부\n#세부여행"
    assert opt["caption_en"] == "Cebu healing\n\n#세부 (Cebu)\n#세부여행 (Cebu trip)"


# ── unsupported numbers ───────────────────────────────────────────────────────

PROFILE = ("Good Cup is a café in Cebu City. Offers: specialty coffee, 3 brewing classes. "
           "Open daily 7:00–21:00. Cups from ₱150, beans ₱1,200 per kg.")


def test_invented_numbers_are_flagged():
    caption = ("Only 200 bags available! Join 5K+ coffee fans — 30–50% cheaper than US cafés. "
               "Open Fri–Sun 5–10 PM.")
    assert unsupported_numbers(caption, PROFILE) == ["200", "5K", "30", "50%", "5", "10"]


def test_numbers_from_the_profile_are_not_flagged():
    caption = "Cups from ₱150, beans ₱1200/kg ☕ Open 7:00–21:00 daily. Book one of our 3 classes!"
    assert unsupported_numbers(caption, PROFILE) == []


def test_hashtags_list_markers_keycaps_and_full_width_digits():
    caption = "1. Pick your beans\n2) Brew 1️⃣ #Cebu2026 #Top10Cafe\n１５０ペソから"
    assert unsupported_numbers(caption, PROFILE) == []


def test_korean_and_japanese_counts_are_checked():
    assert unsupported_numbers("단 300개 한정 판매!", PROFILE) == ["300"]
    assert unsupported_numbers("創業100年以上の伝統", PROFILE) == ["100"]


# ── node integration ──────────────────────────────────────────────────────────

class _ScriptedLLM:
    """Replies with each scripted payload in turn and records the prompts."""

    def __init__(self, *payloads):
        self.payloads = list(payloads)
        self.prompts = []

    def get_model(self):
        def _reply(pv):
            self.prompts.append(pv.to_string())
            return AIMessage(content=json.dumps(self.payloads.pop(0)))
        return RunnableLambda(_reply)

    last_error = None


def _matrix(ig_caption):
    return {
        "instagram": [{"caption": ig_caption, "caption_en": ""}],
        "tiktok": [{"caption": "Go! #a #b #c", "caption_en": ""}],
        "facebook": [{"caption": "Book at https://example.com #Cebu", "caption_en": ""}],
    }


def test_node_cleans_urls_and_tops_up_short_captions(monkeypatch):
    topup = {"items": [{"id": "instagram-1", "hashtags": [f"#t{i}" for i in range(9)], "meanings": []}]}
    llm = _ScriptedLLM(_matrix("Hi #Cebu"), topup)
    monkeypatch.setattr(node, "_llm_wrapper", llm)

    out = node.generate_platform_captions({"target_market": "USA", "relevant_priority_services": ["x"]})
    caps = out["final_captions"]
    assert count_hashtags(caps["instagram"][0]["caption"]) == 10
    assert caps["facebook"][0]["caption"] == "Book at the link below #Cebu"
    assert len(llm.prompts) == 2 and "instagram-1" in llm.prompts[1]


def test_node_flags_unsupported_numbers_into_option_metadata(monkeypatch):
    ig = "Only 200 bags of our 3 blends!\n\n" + "\n".join(f"#t{i}" for i in range(12))
    llm = _ScriptedLLM(_matrix(ig))
    monkeypatch.setattr(node, "_llm_wrapper", llm)
    out = node.generate_platform_captions({
        "target_market": "USA", "relevant_priority_services": ["x"],
        "business_description": "A café with 3 house blends."})
    meta = transform_captions(out["final_captions"], {})
    assert meta["instagram"]["optionMetadata"][0]["unsupported_numbers"] == "200"
    assert meta["facebook"]["optionMetadata"][0]["unsupported_numbers"] == ""


def test_node_skips_topup_when_counts_are_fine(monkeypatch):
    ig = "Hi\n\n" + "\n".join(f"#t{i}" for i in range(12))
    llm = _ScriptedLLM(_matrix(ig))
    monkeypatch.setattr(node, "_llm_wrapper", llm)
    node.generate_platform_captions({"target_market": "USA", "relevant_priority_services": ["x"]})
    assert len(llm.prompts) == 1


def test_failed_topup_never_fails_generation(monkeypatch):
    llm = _ScriptedLLM(_matrix("Hi #Cebu"), "not json at all")
    monkeypatch.setattr(node, "_llm_wrapper", llm)
    out = node.generate_platform_captions({"target_market": "USA", "relevant_priority_services": ["x"]})
    assert out["final_captions"]["instagram"][0]["caption"] == "Hi #Cebu"


# ── prompt ────────────────────────────────────────────────────────────────────

def test_prompt_forbids_urls_and_invented_facts():
    text = caption_generation_prompt.format_messages(
        target_market="USA", business_name="B", market_category="c",
        relevant_priority_services=[], extra_additional_services=[], business_description="d",
        business_uvp="u", forecast_context="", research_context="", caption_language="English",
        market_score="")[0].content
    assert "FACT GROUNDING" in text
    assert "placeholder clickable URL" not in text
    assert "value-for-money comparisons" not in text
