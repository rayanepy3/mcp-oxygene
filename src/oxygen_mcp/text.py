"""Recherche tolérante (casse, accents, plusieurs mots) et mise en forme des textes Oxygène.

Reprend oxygen-article-search.ts, oxygen-customer-search.ts, oxygen-quote-description.ts
et la normalisation des textes articles du CRM ARIS.
"""

from __future__ import annotations

import re
import unicodedata

from oxygen_mcp.soap import Row, decode_xml_text, is_technical_text

# Capacité réelle d'un DESIG de ligne de devis Oxygène (GCPLDEV).
DESC_MAX_LINES = 2
DESC_MAX_CHARS = 48


def normalize_search(value: str | None) -> str:
    text = unicodedata.normalize("NFD", value or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).upper()
    text = re.sub(r"[^A-Z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def search_rows(rows: list[Row], query: str, fields: tuple[str, ...], limit: int) -> list[Row]:
    """Tous les mots doivent apparaître (répartis dans les champs) ; classement par pertinence."""
    normalized_query = normalize_search(query)
    tokens = [t for t in normalized_query.split(" ") if t]
    if not tokens:
        return []

    scored: list[tuple[float, Row]] = []
    for row in rows:
        values = [normalize_search(row.get(field)) for field in fields]
        searchable = " ".join(v for v in values if v)
        if not all(token in searchable for token in tokens):
            continue
        score = 0.0
        for weight, value in zip((1800, 1600, 600, 400), values):
            if not value:
                continue
            if value == normalized_query:
                score += weight
            elif value.startswith(normalized_query):
                score += weight * 0.8
            elif normalized_query in value:
                score += weight * 0.6
            score += sum(1 for t in tokens if t in value) * 180
            if all(t in value for t in tokens):
                score += 500
        score -= min(len(searchable), 200) * 0.05
        scored.append((score, row))

    scored.sort(key=lambda item: (-item[0], (item[1].get(fields[0]) or "")))
    return [row for _, row in scored[: max(1, min(500, limit))]]


def normalize_article_text(value: str | None) -> str | None:
    if not value or not value.strip():
        return None
    text = decode_xml_text(value.strip())
    text = re.sub(r"<br\s*/?\s*>", "\n", text, flags=re.I)
    text = re.sub(r"</(?:p|div|li|tr)>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    if re.match(r"^\s*\{\\rtf", text, re.I):  # texte stocké en RTF
        text = re.sub(r"\\par[d]?\b", "\n", text, flags=re.I)
        text = re.sub(r"\\'[0-9a-f]{2}", " ", text, flags=re.I)
        text = re.sub(r"\\[a-z]+-?\d*\s?", "", text, flags=re.I)
        text = re.sub(r"[{}]", "", text)
    lines: list[str] = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = re.sub(r"[ \t]+", " ", line).strip()
        if line and not is_technical_text(line) and line not in lines:
            lines.append(line)
    if not lines:
        return None
    joined = "\n".join(lines)
    return None if is_technical_text(joined) else joined


_PREFERRED_TEXT_KEYS = (
    "TEXTE_LONG", "TEXTE_LONGUE", "TEXTE", "DESCRIPTION_LONGUE", "DESCRIPTION",
    "DESCRIPTIF", "DETAIL", "DETAILS", "COMMENTAIRE", "NOTES", "LIBELLE2", "DESIG2",
    "TEXTE1", "TEXTE2", "TEXTE3", "TEXTE4", "TEXTE5",
)


def article_text_from_row(row: Row | None) -> str | None:
    if not row:
        return None
    dynamic = [
        key for key in row
        if key.upper() not in _PREFERRED_TEXT_KEYS
        and any(part in key.upper() for part in ("TEXTE", "DESCRIP", "DETAIL", "COMMENT"))
    ]
    values: list[str] = []
    for key in [*_PREFERRED_TEXT_KEYS, *dynamic]:
        text = normalize_article_text(row.get(key))
        if text and text not in values:
            values.append(text)
    return "\n".join(values) if values else None


def _wrap_logical_line(line: str, width: int) -> list[str]:
    words: list[str] = []
    for word in line.strip().split():
        if len(word) > width:
            words.extend(word[i:i + width] for i in range(0, len(word), width))
        else:
            words.append(word)
    if not words:
        return [""]
    result: list[str] = []
    current = ""
    for word in words:
        if not current:
            current = word
        elif len(current) + 1 + len(word) <= width:
            current = f"{current} {word}"
        else:
            result.append(current)
            current = word
    result.append(current)
    return result


def normalize_description(value: str) -> str:
    lines = value.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).strip()


def split_description(value: str) -> tuple[str, list[str]]:
    """Découpe un texte en DESIG principal (2 x 48) + blocs commentaire (2 x 48 chacun).

    Aucun caractère n'est supprimé : le surplus devient des lignes commentaire du devis.
    """
    normalized = normalize_description(value)
    wrapped: list[str] = []
    for line in normalized.split("\n"):
        if line.strip():
            wrapped.extend(_wrap_logical_line(line, DESC_MAX_CHARS))
    primary = wrapped[:DESC_MAX_LINES]
    overflow = wrapped[DESC_MAX_LINES:]
    comments = [
        "\n".join(overflow[i:i + DESC_MAX_LINES]) for i in range(0, len(overflow), DESC_MAX_LINES)
    ]
    return "\n".join(primary), comments
