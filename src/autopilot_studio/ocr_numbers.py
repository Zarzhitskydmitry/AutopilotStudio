"""Strict, locale-explicit parsing of numeric OCR readings."""

import re
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from .capture import CaptureError, _contains
from .contracts import ErrorCode, LowConfidence, NoMatch, OcrResult, OcrSpan, Rect


class NumberKind(StrEnum):
    INTEGER = "integer"
    DECIMAL = "decimal"
    PERCENT = "percent"
    CURRENCY = "currency"


@dataclass(frozen=True, slots=True)
class NumberValue:
    kind: NumberKind
    value: int | Decimal
    currency: str | None = None


@dataclass(frozen=True, slots=True)
class NumberReading:
    number: NumberValue
    text: str
    area: Rect | None
    confidence: float | None


_LOCALES = {"en-US": (".", ","), "en-GB": (".", ","), "ru-RU": (",", " ")}
_SPACES = str.maketrans({"\u00a0": " ", "\u202f": " ", "\u2212": "-"})
_CURRENCIES = {
    "rub": "RUB",
    "руб.": "RUB",
    "руб": "RUB",
    "₽": "RUB",
    "usd": "USD",
    "us$": "USD",
    "$": "USD",
    "eur": "EUR",
    "€": "EUR",
    "gbp": "GBP",
    "£": "GBP",
}
_CURRENCY = "(?:" + "|".join(re.escape(symbol) for symbol in _CURRENCIES) + ")"
_PREFIX = re.compile(rf"\A({_CURRENCY}) *", re.IGNORECASE)
_SUFFIX = re.compile(rf" *({_CURRENCY}|%)\Z", re.IGNORECASE)


def _format(locale: str) -> tuple[str, str]:
    try:
        return _LOCALES[locale]
    except KeyError as error:
        raise CaptureError(
            ErrorCode.UNSUPPORTED, "Select an explicit locale: ru-RU, en-US or en-GB"
        ) from error


def parse_number(text: str, locale: str, *, expected: NumberKind | None = None) -> NumberValue:
    """Parse one complete value using explicit decimal and grouping rules."""
    decimal, grouping = _format(locale)
    if not 1 <= len(text) <= 256:
        raise CaptureError(
            ErrorCode.INVALID_REQUEST, "Expected one number of at most 256 characters"
        )
    literal = text.translate(_SPACES).strip(" ")
    accounting = literal.startswith("(") and literal.endswith(")")
    if accounting:
        literal = literal[1:-1].strip(" ")
    sign, literal = _sign(literal)
    prefix = _PREFIX.match(literal)
    if prefix:
        literal = literal[prefix.end() :]
        inner_sign, literal = _sign(literal)
        if sign and inner_sign:
            raise CaptureError(ErrorCode.INVALID_REQUEST, "Number has more than one sign")
        sign = sign or inner_sign
    suffix = _SUFFIX.search(literal)
    if suffix:
        literal = literal[: suffix.start()]
    if prefix and suffix:
        raise CaptureError(ErrorCode.INVALID_REQUEST, "Number has more than one unit")
    unit_match = prefix or suffix
    unit = unit_match.group(1).casefold() if unit_match is not None else ""
    currency = _CURRENCIES.get(unit)
    if (accounting and (sign or currency is None)) or (unit == "$" and locale != "en-US"):
        raise CaptureError(ErrorCode.INVALID_REQUEST, "Ambiguous sign or currency symbol")
    if accounting:
        sign = "-"
    decimal_mark, group_mark = re.escape(decimal), re.escape(grouping)
    integer = rf"(?:[0-9]+|[0-9]{{1,3}}(?:{group_mark}[0-9]{{3}})+)"
    if (
        re.fullmatch(rf"(?:{integer}(?:{decimal_mark}[0-9]+)?|{decimal_mark}[0-9]+)", literal)
        is None
    ):
        raise CaptureError(ErrorCode.INVALID_REQUEST, "Invalid number for the selected locale")
    normalized = sign + literal.replace(grouping, "").replace(decimal, ".")
    if currency:
        result = NumberValue(NumberKind.CURRENCY, Decimal(normalized), currency)
    elif unit == "%":
        parts = Decimal(normalized).as_tuple()
        assert isinstance(parts.exponent, int)
        result = NumberValue(
            NumberKind.PERCENT, Decimal((parts.sign, parts.digits, parts.exponent - 2))
        )
    elif decimal in literal:
        result = NumberValue(NumberKind.DECIMAL, Decimal(normalized))
    else:
        result = NumberValue(NumberKind.INTEGER, int(normalized))
    if expected is not None and result.kind != expected:
        raise CaptureError(ErrorCode.INVALID_REQUEST, "OCR number has an unexpected kind or unit")
    return result


def _sign(text: str) -> tuple[str, str]:
    return (text[0], text[1:].lstrip(" ")) if text.startswith(("+", "-")) else ("", text)


def extract_number(
    result: OcrResult,
    locale: str,
    *,
    label: str | None = None,
    min_confidence: float | None = 0.8,
    expected: NumberKind | None = None,
) -> NumberReading | NoMatch | LowConfidence:
    """Read one complete OCR line, optionally after an exact colon-delimited label."""
    _format(locale)
    if min_confidence is not None and not 0 <= min_confidence <= 1:
        raise CaptureError(ErrorCode.INVALID_REQUEST, "Expected minimum confidence from 0 to 1")
    label_key = _key(label.rstrip(":")) if label is not None else None
    if label is not None and not label_key:
        raise CaptureError(ErrorCode.INVALID_REQUEST, "Expected a nonempty OCR label")
    rows: list[tuple[str, OcrSpan | None]] = (
        [(line.text, line) for line in result.lines]
        if result.lines
        else [(text, None) for text in result.text.splitlines() if text.strip()]
    )
    readings = []
    for text, line in rows:
        text = text.strip()
        if not text:
            continue
        prefix, separator, suffix = text.partition(":")
        if label_key is not None and (not separator or _key(prefix) != label_key):
            continue
        reading = suffix.strip() if label_key is not None else text
        readings.append((reading, line, len(prefix) + 1 if label_key is not None else 0))
    if not readings:
        return NoMatch()
    if len(readings) != 1:
        raise CaptureError(
            ErrorCode.INVALID_REQUEST, "More than one OCR line matches the number request"
        )
    text, line, offset = readings[0]
    words = _line_words(result, line) if line is not None else result.spans
    confidence = _minimum(words) if words else (_confidence(line) if line is not None else None)
    if min_confidence is not None and (confidence is None or confidence < min_confidence):
        return LowConfidence(confidence)
    number = parse_number(text, locale, expected=expected)
    area = line.area if line is not None else None
    if words and (line is not None or len(rows) == 1):
        selected = words
        if offset and line is not None and line.text == " ".join(word.text for word in words):
            position, first = 0, 0
            for word in words:
                position += len(word.text)
                if position > offset:
                    break
                first += 1
                position += 1
            selected = words[first:]
        if selected:
            area = _cover(selected)
    return NumberReading(number, text, area, confidence)


def find_phrase(result: OcrResult, phrase: str) -> tuple[OcrSpan, ...]:
    """Find contiguous whole words within OCR lines, ignoring case and edge punctuation."""
    tokens = tuple(_word_key(token) for token in phrase.split())
    if not tokens or not all(tokens):
        raise CaptureError(ErrorCode.INVALID_REQUEST, "Expected a nonempty OCR phrase")
    hits = []
    groups = tuple(_line_words(result, line) for line in result.lines)
    if not groups and len(result.text.strip().splitlines()) == 1:
        groups = (result.spans,)
    for words in groups:
        keys = tuple(_word_key(word.text) for word in words)
        for start in range(len(words) - len(tokens) + 1):
            end = start + len(tokens)
            if keys[start:end] == tokens:
                group = words[start:end]
                hits.append(
                    OcrSpan(" ".join(word.text for word in group), _cover(group), _minimum(group))
                )
    return tuple(hits)


def _key(text: str) -> str:
    return " ".join(text.split()).casefold()


def _word_key(text: str) -> str:
    return text.strip(".,:;!?()[]{}«»\"'").casefold()


def _minimum(words: tuple[OcrSpan, ...]) -> float | None:
    scores = [score for word in words if (score := _confidence(word)) is not None]
    return min(scores) if scores and len(scores) == len(words) else None


def _confidence(span: OcrSpan) -> float | None:
    score = span.confidence
    return score if score is not None and 0 <= score <= 1 else None


def _line_words(result: OcrResult, line: OcrSpan) -> tuple[OcrSpan, ...]:
    return tuple(word for word in result.spans if _contains(line.area, word.area))


def _cover(words: tuple[OcrSpan, ...]) -> Rect:
    space = words[0].area.space
    if any(word.area.space != space for word in words):
        raise CaptureError(ErrorCode.INVALID_REQUEST, "OCR words use different coordinate spaces")
    left = min(word.area.left for word in words)
    top = min(word.area.top for word in words)
    right = max(word.area.left + word.area.width for word in words)
    bottom = max(word.area.top + word.area.height for word in words)
    return Rect(left, top, right - left, bottom - top, space)
