"""Japanese/English streaming sentence splitter and speech sanitizer."""

from __future__ import annotations

import re

_CJK_ENDERS = frozenset("。！？｡")
_ASCII_ENDERS = frozenset(".!?")
_ALL_ENDERS = _CJK_ENDERS | _ASCII_ENDERS
_CLOSERS = frozenset("」』）)】〕〉》\"'”’")
_QUOTATIVE_NEXT = frozenset("とっ")
_OPEN_QUOTES = {"「": "」", "『": "』", "（": "）"}

_RESET_TRIM_RE = re.compile(r"^[\s。！？、.,!?]+|[\s。！？、.,!?]+$")
_CODE_FENCE_COMPLETE_RE = re.compile(r"```.*?```", re.DOTALL)
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_BARE_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_HR_RE = re.compile(r"(?m)^\s*[-*_]{3,}\s*$")
_LINE_PREFIX_RE = re.compile(r"(?m)^\s*(?:#{1,6}\s+|>\s*|[-*+•・]\s+|\d+[.)]\s+)")
_DOUBLE_EMPH_RE = re.compile(r"(\*\*|__|~~)(.*?)\1")
_SINGLE_ASTERISK_RE = re.compile(
    r"(?<![0-9A-Za-z*])\*([^\s*](?:[^*]*[^\s*])?)\*(?![0-9A-Za-z*])"
)
_EMOJI_RE = re.compile(
    "["
    "\U0001f1e0-\U0001f1ff"
    "\U0001f300-\U0001f5ff"
    "\U0001f600-\U0001f64f"
    "\U0001f680-\U0001f6ff"
    "\U0001f700-\U0001f77f"
    "\U0001f780-\U0001f7ff"
    "\U0001f800-\U0001f8ff"
    "\U0001f900-\U0001f9ff"
    "\U0001fa00-\U0001fa6f"
    "\U0001fa70-\U0001faff"
    "\U00002600-\U000027bf"
    "\U0000fe0f"
    "\U0000200d"
    "\U000020e3"
    "]+"
)
_WHITESPACE_RE = re.compile(r"\s+")
_UNFINISHED_URL_RE = re.compile(r"(?:https?://|www\.)\S+$", re.IGNORECASE)
_UNFINISHED_LINK_RE = re.compile(r"!?\[[^\]]*\](?:\([^)]*)?$")
_URL_SPAN_RE = re.compile(r"(?:https?://|www\.)\S+|!?\[[^\]]*\]\([^)]*\)", re.IGNORECASE)


def normalize_reset_input(text: str) -> str:
    """Normalize user utterance for exact reset-phrase matching."""
    return _RESET_TRIM_RE.sub("", text).lower()


def sanitize_for_speech(text: str) -> str:
    """Strip Markdown, code fences, URLs, and emojis for clean TTS output."""
    text = _CODE_FENCE_COMPLETE_RE.sub(" ", text)
    text = _MD_IMAGE_RE.sub("", text)
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _BARE_URL_RE.sub("", text)
    text = _INLINE_CODE_RE.sub(r"\1", text)
    text = _HR_RE.sub("", text)
    text = _LINE_PREFIX_RE.sub("", text)
    text = _DOUBLE_EMPH_RE.sub(r"\2", text)
    text = _SINGLE_ASTERISK_RE.sub(r"\1", text)
    text = text.replace("|", " ")
    text = _EMOJI_RE.sub("", text)
    return _WHITESPACE_RE.sub(" ", text).strip()


def _in_protected_span(spans: list[tuple[int, int]], pos: int) -> bool:
    return any(start <= pos < end for start, end in spans)


def _has_unclosed_quote(text: str) -> bool:
    return any(text.count(op) > text.count(cl) for op, cl in _OPEN_QUOTES.items())


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x3000 <= code <= 0x30FF
        or 0x4E00 <= code <= 0x9FFF
        or 0xFF00 <= code <= 0xFFEF
    )


def _find_sentence_end(text: str, *, eof: bool) -> int | None:
    """Return index right after the first complete sentence boundary, or None."""
    n = len(text)
    if n == 0:
        return None
    spans = [(m.start(), m.end()) for m in _URL_SPAN_RE.finditer(text)]
    i = 0
    while i < n:
        ch = text[i]
        if ch == "\n":
            if not _in_protected_span(spans, i):
                end = i + 1
                while end < n and text[end] == "\n":
                    end += 1
                return end
            i += 1
            continue

        if ch in _CJK_ENDERS:
            end = i + 1
            while end < n and text[end] in _ALL_ENDERS:
                end += 1
            has_closer = False
            while end < n and text[end] in _CLOSERS:
                has_closer = True
                end += 1
            if not eof:
                if end == n and (has_closer or _has_unclosed_quote(text[:end])):
                    return None
                if has_closer and end < n and text[end] in _QUOTATIVE_NEXT:
                    i = end
                    continue
            return end

        if ch in _ASCII_ENDERS:
            if _in_protected_span(spans, i):
                i += 1
                continue
            prev_ch = text[i - 1] if i > 0 else ""
            if ch == "." and prev_ch.isalnum():
                if i + 1 >= n:
                    return n if eof else None
                if text[i + 1].isalnum():
                    i += 1
                    continue
            end = i + 1
            while end < n and text[end] in _ALL_ENDERS:
                end += 1
            while end < n and text[end] in _CLOSERS:
                end += 1
            if end == n:
                return n if eof else None
            nxt = text[end]
            if nxt.isspace() or _is_cjk(nxt):
                return end
            i = end
            continue

        i += 1
    return None


class SentenceStreamProcessor:
    """Incremental sentence splitter and TTS sanitizer for Japanese/English streams."""

    def __init__(self, max_buffer_chars: int = 150) -> None:
        """Initialize the processor."""
        self._buf = ""
        self._in_code_fence = False
        self._max_buffer_chars = max_buffer_chars

    def feed(self, chunk: str) -> list[str]:
        """Feed an incremental text delta and return completed, sanitized sentences."""
        if not chunk:
            return []
        self._buf += chunk
        return self._drain(eof=False)

    def flush(self) -> list[str]:
        """Flush any remaining buffered text at end of stream."""
        return self._drain(eof=True)

    def _drain(self, *, eof: bool) -> list[str]:
        out: list[str] = []
        while self._buf:
            if self._in_code_fence:
                fence_idx = self._buf.find("```")
                if fence_idx == -1:
                    self._buf = "" if eof else self._buf[-2:]
                    break
                self._buf = self._buf[fence_idx + 3 :]
                self._in_code_fence = False
                continue

            fence_idx = self._buf.find("```")
            if fence_idx != -1:
                prefix = self._buf[:fence_idx]
                self._buf = self._buf[fence_idx + 3 :]
                self._in_code_fence = True
                self._emit_all(prefix, out)
                continue

            if not eof:
                # Hold trailing 1-2 backticks in case a code fence spans chunks.
                hold = 0
                if self._buf.endswith("``"):
                    hold = 2
                elif self._buf.endswith("`"):
                    hold = 1
                working = self._buf[:-hold] if hold else self._buf

                if _UNFINISHED_URL_RE.search(working) or _UNFINISHED_LINK_RE.search(
                    working
                ):
                    m = _UNFINISHED_URL_RE.search(working) or _UNFINISHED_LINK_RE.search(
                        working
                    )
                    assert m is not None
                    working = working[: m.start()]

                split_at = _find_sentence_end(working, eof=False)
                if split_at is not None:
                    segment = self._buf[:split_at]
                    self._buf = self._buf[split_at:]
                    if cleaned := sanitize_for_speech(segment):
                        out.append(cleaned)
                    continue

                if len(working) >= self._max_buffer_chars:
                    forced = self._find_forced_split(working)
                    if forced is not None:
                        segment = self._buf[:forced]
                        self._buf = self._buf[forced:]
                        if cleaned := sanitize_for_speech(segment):
                            out.append(cleaned)
                        continue
                break

            self._emit_all(self._buf, out)
            self._buf = ""
        return out

    def _emit_all(self, text: str, out: list[str]) -> None:
        while text:
            split_at = _find_sentence_end(text, eof=True)
            if split_at is None:
                if cleaned := sanitize_for_speech(text):
                    out.append(cleaned)
                break
            segment = text[:split_at]
            text = text[split_at:]
            if cleaned := sanitize_for_speech(segment):
                out.append(cleaned)

    def _find_forced_split(self, text: str) -> int | None:
        spans = [(m.start(), m.end()) for m in _URL_SPAN_RE.finditer(text)]
        min_idx = min(20, len(text) // 4)
        for idx in range(len(text) - 1, min_idx - 1, -1):
            if text[idx] in ("、", " ", "\t") and not _in_protected_span(spans, idx):
                return idx + 1
        return self._max_buffer_chars if len(text) >= self._max_buffer_chars else None
