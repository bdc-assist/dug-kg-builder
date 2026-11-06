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


def pooled_spans(concept: dict) -> set[str]:
    return {
        span
        for identifier in (concept.get("identifiers") or {}).values()
        for span in (identifier.get("search_text") or [])
        if span
    }


def _is_word_char(char: str) -> bool:
    return char.isalnum()


def locate_spans(text: str, spans: set[str], prefix_len: int) -> dict:
    """Find which pooled spans occur in ``text`` (case-sensitive, as Dug emits them).

    Returns edge properties: matched spans, the subset that only ever occurs
    inside a longer word (e.g. "interleukin-1" in "interleukin-18"), and which
    part of the input (name/description) the matches came from.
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
            fields.add("name" if start < prefix_len else "description")
            start = text.find(span, start + 1)
        if not whole_word:
            within_word.add(span)
    return {
        "matched_spans": sorted(matched),
        "within_word_spans": sorted(within_word),
        "span_fields": sorted(fields),
    }
