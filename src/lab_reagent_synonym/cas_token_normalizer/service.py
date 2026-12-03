"""Normalization engine preserving leading-zero CAS/SKU strings and exact char offsets."""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable

from .contracts import (
    CasIdentifierMatch,
    NormalizedTokenSpan,
    QueryNormalizationResult,
    SkuCodeMatch,
)

SUBSCRIPT_MAP = str.maketrans(
    "₀₁₂₃₄₅₆₇₈₉₊₋⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻",
    "0123456789+-0123456789+-",
)

DASH_VARIANTS = {"－", "—", "–", "−", "‐", "‑"}

CAS_PATTERN = re.compile(r"(?<![0-9])(\d{2,7}-\d{2}-\d)(?![0-9])")
SKU_PATTERN = re.compile(r"(?:货号|SKU|编号)?[:：#\s]*(?<![0-9])(0\d{5})(?![0-9])", re.IGNORECASE)
VOLUME_PATTERN = re.compile(r"(?i)(?<![a-z0-9])(\d+(?:\.\d+)?)\s*(ml|l)(?![a-z0-9])")

GRADE_ALIASES = {
    "lc-ms": "LC-MS",
    "lcms": "LC-MS",
    "质谱纯": "LC-MS",
    "hplc": "HPLC",
    "色谱纯": "HPLC",
    "液相色谱纯": "HPLC",
    "gr": "GR",
    "优级纯": "GR",
    "保证试剂": "GR",
    "acs": "ACS",
    "ar": "AR",
    "分析纯": "AR",
    "cp": "CP",
    "化学纯": "CP",
    "lr": "LR",
    "实验纯": "LR",
    "tech": "TECH",
    "工业纯": "TECH",
}

BOUNDARY_DELIMITERS = set(" \t\r\n,.;:!?()[]{}<>\"'，。；：！？（）【】《》、/|\\")


def verify_cas_checksum(cas_string: str) -> bool:
    """Validate standard CAS Registry Number modulo-10 check digit without stripping zeros."""
    parts = cas_string.split("-")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        return False
    digits = parts[0] + parts[1]
    check_digit = int(parts[2])
    total = 0
    for idx, ch in enumerate(reversed(digits), start=1):
        total += idx * int(ch)
    return (total % 10) == check_digit


def canonicalize_cas_string(raw_cas: str) -> str:
    """Preserve exact leading zeros in CAS string while normalizing fullwidth digits/dashes."""
    chars: list[str] = []
    for ch in raw_cas.strip():
        if ch in DASH_VARIANTS:
            chars.append("-")
        else:
            norm = unicodedata.normalize("NFKC", ch.translate(SUBSCRIPT_MAP))
            chars.append(norm)
    return "".join(chars)


def _normalize_single_char(ch: str) -> str:
    if ch in DASH_VARIANTS:
        return "-"
    translated = ch.translate(SUBSCRIPT_MAP)
    nfkc = unicodedata.normalize("NFKC", translated)
    cleaned_parts: list[str] = []
    for unit in nfkc:
        if unicodedata.combining(unit):
            continue
        cleaned_parts.append(unit)
    return "".join(cleaned_parts)


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0xF900 <= code <= 0xFAFF
    )


def _is_ascii_word(ch: str) -> bool:
    return ch.isascii() and (ch.isalnum() or ch in {"-", "_"})


def _is_ignored_symbol(ch: str) -> bool:
    if ch in BOUNDARY_DELIMITERS:
        return True
    cat = unicodedata.category(ch)
    if cat.startswith(("C", "Z", "P", "S")):
        return ch not in {"-", "_", "+", "."}
    return False


class CasTokenNormalizerService:
    """Normalizes laboratory reagent queries while maintaining strict source char spans."""

    def __init__(self, extra_grade_aliases: dict[str, str] | None = None) -> None:
        self._grade_aliases = dict(GRADE_ALIASES)
        if extra_grade_aliases:
            for key, val in extra_grade_aliases.items():
                self._grade_aliases[key.strip().lower()] = val.strip().upper()

    def build_char_alignment(self, original_text: str) -> tuple[str, list[tuple[int, int]]]:
        """Return normalized string plus per-character original [start, end) span table."""
        norm_chars: list[str] = []
        char_spans: list[tuple[int, int]] = []
        idx = 0
        text_len = len(original_text)
        while idx < text_len:
            cluster_start = idx
            cluster_end = idx + 1
            while cluster_end < text_len and unicodedata.combining(original_text[cluster_end]):
                cluster_end += 1
            cluster = original_text[cluster_start:cluster_end]
            mapped = _normalize_single_char(cluster)
            if not mapped:
                idx = cluster_end
                continue
            for out_ch in mapped:
                norm_chars.append(out_ch)
                char_spans.append((cluster_start, cluster_end))
            idx = cluster_end
        return "".join(norm_chars), char_spans

    def normalize_query(self, raw_text: str) -> QueryNormalizationResult:
        """Normalize raw reagent query, extract CAS/SKU/grades, and preserve exact offsets."""
        if not isinstance(raw_text, str):
            raise TypeError("Query text must be a string")

        normalized_text, char_spans = self.build_char_alignment(raw_text)
        diagnostics: list[str] = []
        if not normalized_text.strip():
            diagnostics.append("EMPTY_QUERY")
            return QueryNormalizationResult(
                original_text=raw_text,
                normalized_text="",
                diagnostics=tuple(diagnostics),
            )

        cas_matches: list[CasIdentifierMatch] = []
        cas_norm_intervals: list[tuple[int, int]] = []
        for match in CAS_PATTERN.finditer(normalized_text):
            n_start, n_end = match.span(1)
            cas_str = match.group(1)
            orig_start = char_spans[n_start][0]
            orig_end = char_spans[n_end - 1][1]
            valid = verify_cas_checksum(cas_str)
            if not valid:
                diagnostics.append(f"CAS_CHECKSUM_MISMATCH:{cas_str}")
            cas_matches.append(
                CasIdentifierMatch(
                    cas_string=cas_str,
                    raw_slice=raw_text[orig_start:orig_end],
                    start_offset=orig_start,
                    end_offset=orig_end,
                    checksum_valid=valid,
                )
            )
            cas_norm_intervals.append((n_start, n_end))

        sku_matches: list[SkuCodeMatch] = []
        for match in SKU_PATTERN.finditer(normalized_text):
            n_start, n_end = match.span(1)
            if any(not (n_end <= cs or n_start >= ce) for cs, ce in cas_norm_intervals):
                continue
            sku_code = match.group(1)
            orig_start = char_spans[n_start][0]
            orig_end = char_spans[n_end - 1][1]
            sku_matches.append(
                SkuCodeMatch(
                    sku_code=sku_code,
                    raw_slice=raw_text[orig_start:orig_end],
                    start_offset=orig_start,
                    end_offset=orig_end,
                )
            )

        detected_volume_ml = self._extract_volume_ml(normalized_text)
        tokens = self._segment_with_offsets(raw_text, normalized_text, char_spans, cas_norm_intervals)
        detected_grades = self._detect_grades(tokens)

        return QueryNormalizationResult(
            original_text=raw_text,
            normalized_text=normalized_text,
            tokens=tuple(tokens),
            cas_matches=tuple(cas_matches),
            sku_matches=tuple(sku_matches),
            detected_grades=tuple(detected_grades),
            detected_volume_ml=detected_volume_ml,
            diagnostics=tuple(diagnostics),
        )

    def _extract_volume_ml(self, normalized_text: str) -> int | None:
        match = VOLUME_PATTERN.search(normalized_text)
        if not match:
            return None
        amount = float(match.group(1))
        unit = match.group(2).lower()
        return int(round(amount * 1000.0)) if unit == "l" else int(round(amount))

    def _segment_with_offsets(
        self,
        original_text: str,
        normalized_text: str,
        char_spans: list[tuple[int, int]],
        cas_norm_intervals: list[tuple[int, int]],
    ) -> list[NormalizedTokenSpan]:
        tokens: list[NormalizedTokenSpan] = []
        length = len(normalized_text)
        pos = 0
        cas_lookup = {start: end for start, end in cas_norm_intervals}

        while pos < length:
            if pos in cas_lookup:
                end = cas_lookup[pos]
                orig_start = char_spans[pos][0]
                orig_end = char_spans[end - 1][1]
                tokens.append(
                    NormalizedTokenSpan(
                        normalized=normalized_text[pos:end],
                        raw_slice=original_text[orig_start:orig_end],
                        start_offset=orig_start,
                        end_offset=orig_end,
                        token_kind="CAS",
                    )
                )
                pos = end
                continue

            ch = normalized_text[pos]
            if _is_ignored_symbol(ch):
                pos += 1
                continue

            if _is_cjk(ch):
                end = pos + 1
                while end < length and _is_cjk(normalized_text[end]) and end not in cas_lookup:
                    end += 1
                orig_start = char_spans[pos][0]
                orig_end = char_spans[end - 1][1]
                norm_val = normalized_text[pos:end]
                tokens.append(
                    NormalizedTokenSpan(
                        normalized=norm_val,
                        raw_slice=original_text[orig_start:orig_end],
                        start_offset=orig_start,
                        end_offset=orig_end,
                        token_kind="CJK_TERM",
                    )
                )
                pos = end
                continue

            if _is_ascii_word(ch):
                end = pos + 1
                while end < length and _is_ascii_word(normalized_text[end]) and end not in cas_lookup:
                    end += 1
                orig_start = char_spans[pos][0]
                orig_end = char_spans[end - 1][1]
                norm_val = normalized_text[pos:end]
                kind = self._classify_ascii_token(norm_val)
                canonical = norm_val.upper() if kind in {"GRADE", "FORMULA", "SKU"} else norm_val
                tokens.append(
                    NormalizedTokenSpan(
                        normalized=canonical,
                        raw_slice=original_text[orig_start:orig_end],
                        start_offset=orig_start,
                        end_offset=orig_end,
                        token_kind=kind,
                    )
                )
                pos = end
                continue

            pos += 1

        return tokens

    def _classify_ascii_token(self, token: str) -> str:
        low = token.lower()
        if low in self._grade_aliases:
            return "GRADE"
        if token.isdigit() and len(token) == 6 and token.startswith("0"):
            return "SKU"
        if any(c.isdigit() for c in token) and any(c.isalpha() for c in token):
            return "FORMULA"
        return "ASCII_TERM"

    def _detect_grades(self, tokens: Iterable[NormalizedTokenSpan]) -> list[str]:
        found: list[str] = []
        seen: set[str] = set()
        for tok in tokens:
            mapped = self._grade_aliases.get(tok.normalized.lower())
            if mapped and mapped not in seen:
                seen.add(mapped)
                found.append(mapped)
        return found
