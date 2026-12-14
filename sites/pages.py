"""General page search: several keyword variants in one call, merged, with readable excerpts."""

import html
import re
from collections.abc import Callable

Search = Callable[[dict], dict]

MAX_QUERIES = 5
HITS_PER_QUERY = 5
DEFAULT_RESULTS = 5
EXCERPT_CHARS = 1500
RRF_K = 60  # reciprocal rank fusion constant

_DROP_BLOCKS = re.compile(r"<(script|style|noscript|svg)\b.*?</\1\s*>", re.I | re.S)
_LINE_BREAKS = re.compile(
    r"<br\s*/?>|</?(p|div|li|ul|ol|h[1-6]|tr|table|section|article|header|footer|dd|dt)\b[^>]*>",
    re.I,
)
_TAGS = re.compile(r"<[^>]+>")
_WORDS = re.compile(r"\w+", re.U)


def html_to_text(content: str) -> str:
    """Strip HTML to plain text, keeping one line per block element."""
    text = _DROP_BLOCKS.sub(" ", content or "")
    text = _LINE_BREAKS.sub("\n", text)
    text = html.unescape(_TAGS.sub(" ", text))
    lines = (" ".join(line.split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def query_stems(queries: list[str]) -> set[str]:
    """Lower-case word stems from the queries, so 'parkera' also matches 'parkering'."""
    stems = set()
    for word in _WORDS.findall(" ".join(queries).lower()):
        if len(word) < 3:
            continue
        stems.add(word if len(word) <= 5 else word[: max(5, len(word) - 3)])
    return stems


def excerpt(text: str, stems: set[str], max_chars: int = EXCERPT_CHARS) -> str:
    """The part of a page that matches the query, plus a few lines of context.

    Opening hours and similar are usually a heading followed by short lines, so a
    match pulls in the line before and the three lines after it.
    """
    lines = text.splitlines()
    if len(text) <= max_chars:
        return text

    scores = [sum(stem in line.lower() for stem in stems) for line in lines]
    ranked = sorted((i for i, score in enumerate(scores) if score), key=lambda i: -scores[i])
    if not ranked:
        return text[:max_chars].rstrip() + " …"

    chosen: set[int] = set()
    used = 0
    for index in ranked:
        for neighbour in range(max(0, index - 1), min(len(lines), index + 4)):
            if neighbour in chosen:
                continue
            if used + len(lines[neighbour]) > max_chars and chosen:
                break
            chosen.add(neighbour)
            used += len(lines[neighbour]) + 1
        if used >= max_chars:
            break

    parts, previous = [], None
    for index in sorted(chosen):
        if previous is not None and index != previous + 1:
            parts.append("…")
        parts.append(lines[index])
        previous = index
    if previous is not None and previous < len(lines) - 1:
        parts.append("…")
    return "\n".join(parts)


def normalize_queries(queries: str | list[str]) -> list[str]:
    """Accept a string or a list, drop blanks and duplicates, cap the count."""
    if isinstance(queries, str):
        queries = [queries]
    seen, cleaned = set(), []
    for query in queries:
        query = " ".join(str(query).split())
        if query and query.lower() not in seen:
            seen.add(query.lower())
            cleaned.append(query)
    if not cleaned:
        raise ValueError("Give at least one search query.")
    return cleaned[:MAX_QUERIES]


def search_pages(search: Search, queries: str | list[str], limit: int = DEFAULT_RESULTS) -> dict:
    """Run every query variant, merge the hits with reciprocal rank fusion, return excerpts."""
    queries = normalize_queries(queries)
    limit = max(1, min(limit, 10))

    scores: dict[str, float] = {}
    documents: dict[str, dict] = {}
    for query in queries:
        response = search({
            "q": query,
            "query_by": "post_title,content",
            "query_by_weights": "3,1",
            "include_fields": "id,post_title,permalink,content",
            "per_page": HITS_PER_QUERY,
        })
        for rank, hit in enumerate(response.get("hits", [])):
            document = hit.get("document", {})
            key = str(document.get("id") or document.get("permalink") or id(document))
            documents.setdefault(key, document)
            scores[key] = scores.get(key, 0.0) + 1.0 / (RRF_K + rank + 1)

    stems = query_stems(queries)
    best = sorted(scores, key=lambda key: -scores[key])[:limit]
    results = [
        {
            "title": documents[key].get("post_title", ""),
            "url": documents[key].get("permalink", ""),
            "excerpt": excerpt(html_to_text(documents[key].get("content", "")), stems),
        }
        for key in best
    ]
    return {"queries": queries, "results": results}
