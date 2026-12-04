"""Deterministic clean-up of the caption matrix (Submodule 3.1).

The model does not reliably follow two prompt rules, so they are enforced here:

  * URLs — the agent is never given the business's website, so any URL, bare
    domain or email address in a caption was invented (example.com, made-up
    shop domains). They are removed. Spring appends the real tracked link to
    Facebook captions (AttributionCodeCaptions), and an invented one would
    otherwise sit next to it.
  * Hashtag counts — extras above the platform maximum are dropped from the end.
    A shortfall below the minimum is reported so the node can top it up.

It also flags numbers a caption states that the business data does not contain
(``unsupported_numbers``). These are flagged, not removed: the owner reviews
them before publishing, since rewriting a claim needs judgement.

The ranges match the prompt's MANDATORY PLATFORM RULES.
"""
from __future__ import annotations

import re
import unicodedata

HASHTAG_RANGE: dict[str, tuple[int, int]] = {
    "instagram": (10, 30),
    "tiktok": (3, 5),
    "facebook": (1, 3),
}

_TLDS = (
    "com|net|org|ph|io|co|jp|kr|us|info|biz|me|travel|shop|store|cafe|online|site|app|asia|tv|"
    "xyz|page|link"
)
_URL = re.compile(
    r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"                                  # email address
    r"|(?:https?://|www\.)[^\s<>()\"']+"                             # scheme or www URL
    rf"|(?<![\w@#/.-])(?:[a-z0-9-]+\.)+(?:{_TLDS})\b(?:/[^\s<>()\"']*)?",  # bare domain
    re.IGNORECASE,
)
_HASHTAG = re.compile(r"#[^\s#]+")
_KANA_KANJI = re.compile(r"[぀-ヿ一-鿿]")
_CJK = re.compile(r"[぀-ヿ一-鿿가-힣]")
# In caption_en a hashtag may carry its meaning: "#세부여행 (Cebu trip)".
_HASHTAG_EN = re.compile(r"#[^\s#]+(?:[ \t]*\([^)\n]*\))?")


def _tidy(text: str) -> str:
    """Collapse whitespace left behind by removals, keeping paragraph breaks."""
    text = re.sub(r"\(\s*\)", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    lines = [ln.strip() for ln in text.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# What an invented URL becomes, so the sentence around it still reads:
# "詳しくは https://example.com をご覧ください" → "詳しくは 下のリンク をご覧ください".
# Facebook points at the tracked link Spring appends below the post; Instagram
# and TikTok captions cannot hold a tappable link, so they point at the bio.
_LINK_PHRASES = {
    "korea": {"facebook": "아래 링크", "other": "프로필 링크"},
    "japan": {"facebook": "下のリンク", "other": "プロフィールのリンク"},
    "english": {"facebook": "the link below", "other": "the link in bio"},
}


def link_phrase(target_market: str, platform: str) -> str:
    market = (target_market or "").lower()
    lang = "korea" if "korea" in market else "japan" if "japan" in market else "english"
    return _LINK_PHRASES[lang]["facebook" if platform == "facebook" else "other"]


def strip_urls(text: str, replacement: str = "") -> str:
    """Replace URLs and bare web domains with ``replacement``; drop email addresses."""
    if not text or not _URL.search(text):
        return text

    def _sub(m: re.Match) -> str:
        url = m.group(0)
        tail = url[len(url.rstrip(".,!?;:")):]   # keep the sentence's own punctuation
        return ("" if "@" in url else replacement) + tail

    text = _tidy(_URL.sub(_sub, text))
    if replacement and _CJK.search(replacement):
        # The model spaced the URL off; Korean particles attach to the word before
        # them (링크에서), and Japanese uses no spaces at all (下のリンクをご覧ください).
        phrase = re.escape(replacement)
        text = re.sub(phrase + r" (?=" + _CJK.pattern + ")", replacement, text)
        if _KANA_KANJI.search(replacement):
            text = re.sub(r"(?<=" + _KANA_KANJI.pattern + ") " + phrase, replacement, text)
    return text


def count_hashtags(text: str) -> int:
    return len(_HASHTAG.findall(text or ""))


def trim_hashtags(text: str, limit: int, *, with_meanings: bool = False) -> str:
    """Keep the first ``limit`` hashtags and drop the rest."""
    pattern = _HASHTAG_EN if with_meanings else _HASHTAG
    matches = list(pattern.finditer(text or ""))
    if len(matches) <= limit:
        return text
    for m in reversed(matches[limit:]):
        text = text[:m.start()] + text[m.end():]
    return _tidy(text)


def append_hashtags(text: str, tags: list[str], platform: str) -> str:
    """Append hashtags at the bottom: one per line on Instagram, space-separated elsewhere."""
    if not tags:
        return text
    sep = "\n" if platform == "instagram" else " "
    text = text.rstrip()
    last_line = text.rsplit("\n", 1)[-1]
    # Continue an existing hashtag block at the bottom; otherwise start one.
    ends_with_tags = bool(last_line) and not _HASHTAG_EN.sub("", last_line).strip()
    return text + (sep if ends_with_tags else "\n\n") + sep.join(tags)


def clean_option(option: dict, platform: str, target_market: str = "") -> int:
    """Clean one caption option in place. Returns how many hashtags it is short by."""
    lo, hi = HASHTAG_RANGE[platform]
    caption = strip_urls(option.get("caption") or "", link_phrase(target_market, platform))
    caption = trim_hashtags(caption, hi)
    option["caption"] = caption
    caption_en = option.get("caption_en")
    if isinstance(caption_en, str) and caption_en:
        caption_en = strip_urls(caption_en, link_phrase("", platform))
        option["caption_en"] = trim_hashtags(caption_en, hi, with_meanings=True)
    if not caption:
        return 0
    return max(0, lo - count_hashtags(caption))


# ── Unsupported numbers ───────────────────────────────────────────────────────
# A number in a caption is a factual claim (a price, a count, an opening hour, a
# "5K+ fans"). Every one must appear in the business's own data; one that does
# not was most likely invented. Hashtags, list markers and keycap emojis are not
# claims and are skipped. Full-width digits (Japanese) are normalised first.

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_NUMBER_SHOWN = re.compile(r"\d+(?:[.,]\d+)*(?:\s?[kK](?![a-zA-Z])|\+|%)?")
_NOT_CLAIMS = re.compile(
    r"#[^\s#]+"                    # hashtags (#Cebu2026)
    r"|\d️?⃣"            # keycap emojis (1️⃣)
    r"|^[ \t]*\d+[.)][ \t]",       # list markers at the start of a line
    re.MULTILINE,
)


def _value(token: str) -> str:
    """'2,200' → '2200', '3.50' → '3.5', '07' → '7'."""
    digits = token.replace(",", "")
    if "." in digits:
        digits = digits.rstrip("0").rstrip(".")
    return digits.lstrip("0") or "0"


def _claims(text: str) -> str:
    return _NOT_CLAIMS.sub(" ", unicodedata.normalize("NFKC", text or ""))


def unsupported_numbers(caption: str, source: str) -> list[str]:
    """Numbers in ``caption`` that do not appear anywhere in ``source``.

    Returned as written in the caption (with a K, + or % suffix), in order, without repeats.
    """
    known = {_value(n) for n in _NUMBER.findall(unicodedata.normalize("NFKC", source or ""))}
    found: list[str] = []
    for m in _NUMBER_SHOWN.finditer(_claims(caption)):
        shown = m.group(0).strip()
        values = [_value(n) for n in _NUMBER.findall(shown)]
        if any(v not in known for v in values) and shown not in found:
            found.append(shown)
    return found


def merge_topup(option: dict, platform: str, tags: list, meanings: list) -> int:
    """Append top-up hashtags that are new and well formed, up to the platform maximum.

    Returns how many were added. ``meanings`` feed the English reading aid.
    """
    _, hi = HASHTAG_RANGE[platform]
    caption = option.get("caption") or ""
    seen = {t.lower() for t in _HASHTAG.findall(caption)}
    room = hi - len(seen)
    added: list[tuple[str, str]] = []
    for i, tag in enumerate(tags or []):
        if len(added) >= room:
            break
        if not isinstance(tag, str):
            continue
        tag = tag.strip()
        if not tag.startswith("#"):
            tag = "#" + tag
        if not _HASHTAG.fullmatch(tag) or tag.lower() in seen:
            continue
        seen.add(tag.lower())
        meaning = meanings[i] if isinstance(meanings, list) and i < len(meanings) else ""
        added.append((tag, meaning if isinstance(meaning, str) else ""))
    if not added:
        return 0
    option["caption"] = append_hashtags(caption, [t for t, _ in added], platform)
    caption_en = option.get("caption_en")
    if isinstance(caption_en, str) and caption_en:
        en_tags = [f"{t} ({m.strip()})" if m.strip() else t for t, m in added]
        option["caption_en"] = append_hashtags(caption_en, en_tags, platform)
    return len(added)
