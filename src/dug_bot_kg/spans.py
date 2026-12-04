"""Recover which matched spans belong to which element.

Dug's crawler annotates ``element.ml_ready_desc`` and pools every matched span
on one crawl-wide concept object (``identifier.search_text``), so the files
don't say which span produced a given element -> concept link. We rebuild the
annotator's input text and look for each pooled span in it.
"""

import re

SPAN_PROVENANCE = "reconstructed_from_pooled_search_text"

# Copied from dug_data_model.v2.variable.DugVariable.ml_ready_desc.
_NAME_SPLIT_RE = re.compile(
    r'''
    (?<=[a-z])(?=[A-Z0-9])      |  # end lowercase -> start uppercase OR number
    (?<=[A-Z])(?=[A-Z][a-z0-9]) |  # acronym -> regular word/number
    (?<=[0-9])(?=[A-Za-z])         # number -> letter
    ''',
    re.VERBOSE,
)


def ml_ready_desc(element: dict) -> tuple[str, int]:
    """Rebuild the text Dug sent to the annotator.

    Returns the text and the length of its variable-name prefix (0 for studies),
    so a span's position tells us whether it came from the name or the description.
    """
    description = element.get("description") or ""
    if element.get("type") != "variable":
        return description, 0
    name = element["name"]
    cleaned = re.sub(r"_+", " ", _NAME_SPLIT_RE.sub(" ", name))
    prefix = f"{name} ({cleaned}): " if cleaned != name else f"{name}: "
    return prefix + description, len(prefix)


_LEAD = r"""^(?:\s|<[^>]+>|")*"""
# Study-description boilerplate, matched at the start of the raw description (HTML allowed).
# Measured on the 345 bdc-roger-v2 studies: 43 placeholders, 129 "Data Access NOTE" / 6 "Accessing
# Data" openers (one sentence), 76 TOPMed program paragraphs ending at the methods-document sentence.
BOILERPLATE_RES = (
    re.compile(_LEAD + r"No Study Description Available\.?(?:\s|<[^>]+>|\")*$"),
    # Bounded lazy gaps, so a missing end phrase can't swallow the real description. Some openers
    # have no separator at all ("Data Access NOTEPlease refer ...").
    re.compile(_LEAD + r"(?:Data Access NOTE|Accessing Data).{0,400}?"
               r"(?:differs from many other dbGaP accessions|not available for download through dbGaP)\.", re.DOTALL),
    re.compile(_LEAD + r"This study is part of the NHLBI Trans-Omics for Precision Medicine \(TOPMed\)"
               r".{0,3000}?applies to this study accession\.", re.DOTALL),
)


def boilerplate_length(description: str) -> int:
    """Length of the boilerplate at the start of a study description (0 if none)."""
    end = 0
    while True:
        for pattern in BOILERPLATE_RES:
            if match := pattern.match(description, end):
                end = match.end()
                break
        else:
            return end


def annotator_text(element: dict) -> tuple[str, int, str]:
    """The annotator's input, the length of its leading part and what that part is called:
    the variable name for variables, boilerplate for studies."""
    if element.get("type") == "variable":
        return *ml_ready_desc(element), "name"
    description = element.get("description") or ""
    return description, boilerplate_length(description), "boilerplate"


def candidate_ranks(span_keys: list[tuple[str, ...]]) -> list[dict]:
    """Rank each concept among the element's concepts that matched the same spans.

    The annotator returns several candidate concepts per text span and Dug keeps them in
    order; when a group holds a concept named exactly like the span, it comes first in 98%
    of sampled groups (6,384 of 6,504), so the position stands in for the discarded score.
    """
    sizes: dict[tuple[str, ...], int] = {}
    for key in span_keys:
        if key:
            sizes[key] = sizes.get(key, 0) + 1
    seen: dict[tuple[str, ...], int] = {}
    ranks = []
    for key in span_keys:
        if not key:
            ranks.append({})
            continue
        seen[key] = seen.get(key, 0) + 1
        ranks.append({"candidate_rank": seen[key], "candidate_count": sizes[key]})
    return ranks


LEXICAL_ORDER = ("none", "token", "exact")
STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "not", "are", "was", "were", "has", "have", "had",
    "per", "any", "all", "other", "than", "into", "its", "their", "your", "you", "who", "what", "when", "how",
})
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def tokens(text: str) -> set[str]:
    return {t for t in _TOKEN_RE.findall(text.lower()) if len(t) >= 3 and t not in STOPWORDS}


def _has_phrase(text: str, phrase: str) -> bool:
    start = text.find(phrase)
    while start != -1:
        end = start + len(phrase)
        if (start == 0 or not _is_word_char(text[start - 1])) and (end == len(text) or not _is_word_char(text[end])):
            return True
        start = text.find(phrase, start + 1)
    return False


def lexical_support(text_lower: str, text_tokens: set[str], terms_lower: list[str], term_tokens: set[str]) -> str:
    """How a concept's name and synonyms relate to the element text: "exact" if one occurs in it as a
    whole-word phrase (case-insensitive), "token" if they share a word (``tokens``), else "none".

    Callers pass the text and terms lower-cased and tokenized once, since both repeat across edges.
    """
    if any(_has_phrase(text_lower, term) for term in terms_lower):
        return "exact"
    return "none" if text_tokens.isdisjoint(term_tokens) else "token"


def pooled_spans(concept: dict) -> set[str]:
    return {
        span
        for identifier in (concept.get("identifiers") or {}).values()
        for span in (identifier.get("search_text") or [])
        if span
    }


def _is_word_char(char: str) -> bool:
    return char.isalnum()


def locate_spans(text: str, spans: set[str], prefix_len: int, prefix_field: str = "name") -> dict:
    """Find which pooled spans occur in ``text`` (case-sensitive, as Dug emits them).

    Returns edge properties: matched spans, the subset that only ever occurs
    inside a longer word (e.g. "interleukin-1" in "interleukin-18"), and which
    part of the input the matches came from: ``prefix_field`` (the variable name,
    or a study's boilerplate) for the first ``prefix_len`` characters, else description.
    """
    matched, within_word, fields = set(), set(), set()
    for span in spans:
        start = text.find(span)
        if start == -1:
            continue
        matched.add(span)
        whole_word = False
        while start != -1:
            end = start + len(span)
            left_ok = start == 0 or not _is_word_char(text[start - 1]) or not _is_word_char(span[0])
            right_ok = end == len(text) or not _is_word_char(text[end]) or not _is_word_char(span[-1])
            whole_word = whole_word or (left_ok and right_ok)
            fields.add(prefix_field if start < prefix_len else "description")
            start = text.find(span, start + 1)
        if not whole_word:
            within_word.add(span)
    return {
        "matched_spans": sorted(matched),
        "within_word_spans": sorted(within_word),
        "span_fields": sorted(fields),
    }
