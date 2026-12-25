"""Unit tests for Japanese/English sentence splitting and speech sanitization."""

from __future__ import annotations

from custom_components.hermes_assist.text_processing import (
    SentenceStreamProcessor,
    normalize_reset_input,
    sanitize_for_speech,
)


def test_japanese_streaming_splits_immediately_on_period() -> None:
    proc = SentenceStreamProcessor()
    assert proc.feed("明日の東京は") == []
    assert proc.feed("晴れです。最高気温は") == ["明日の東京は晴れです。"]
    assert proc.feed("15度です！") == ["最高気温は15度です！"]
    assert proc.feed("傘はいりますか？") == ["傘はいりますか？"]
    assert proc.flush() == []


def test_english_and_mixed_streaming_sentences() -> None:
    proc = SentenceStreamProcessor()
    out: list[str] = []
    for ch in "Hello world. How are you? 日本語もOKです！":
        out.extend(proc.feed(ch))
    out.extend(proc.flush())
    assert out == ["Hello world.", "How are you?", "日本語もOKです！"]


def test_numeric_version_ip_and_url_periods_do_not_split() -> None:
    proc = SentenceStreamProcessor()
    text = (
        "Hermes v1.1.1 は 192.0.2.50 で動いています。"
        "円周率は3.14です。詳しくは https://example.com/docs/v1.2 を見てね。"
    )
    out = proc.feed(text) + proc.flush()
    assert out == [
        "Hermes v1.1.1 は 192.0.2.50 で動いています。",
        "円周率は3.14です。",
        "詳しくは を見てね。",
    ]


def test_japanese_quotes_and_quotative_particle_not_split() -> None:
    proc = SentenceStreamProcessor()
    out: list[str] = []
    for chunk in ["彼は「行こう！」", "と言った。", "次の文です。"]:
        out.extend(proc.feed(chunk))
    out.extend(proc.flush())
    assert out == ["彼は「行こう！」と言った。", "次の文です。"]


def test_closing_bracket_kept_with_sentence() -> None:
    proc = SentenceStreamProcessor()
    out = proc.feed("「了解しました。」次の案内です。") + proc.flush()
    assert out == ["「了解しました。」", "次の案内です。"]


def test_code_fence_removed_even_when_split_across_chunks() -> None:
    proc = SentenceStreamProcessor()
    chunks = [
        "コマンドはこれです。`",
        "``python\nprint('hello.')\n# 秘密のコード。\n`",
        "``\n実行してください。",
    ]
    out: list[str] = []
    for c in chunks:
        out.extend(proc.feed(c))
    out.extend(proc.flush())
    assert out == ["コマンドはこれです。", "実行してください。"]


def test_unclosed_code_fence_discarded_on_flush() -> None:
    proc = SentenceStreamProcessor()
    out = proc.feed("前置きです。\n```bash\necho hi") + proc.flush()
    assert out == ["前置きです。"]


def test_leading_newlines_trimmed() -> None:
    proc = SentenceStreamProcessor()
    out = proc.feed("\n\n分かりません") + proc.flush()
    assert out == ["分かりません"]


def test_sanitize_markdown_links_images_inline_code_and_emojis() -> None:
    raw = (
        "## 見出し\n"
        "- **重要**: [ホームアシスタント](https://www.home-assistant.io) の "
        "`light.living` を確認 😊🎉\n"
        "> ![icon](https://example.com/a.png) 2*3*4 = 24、*強調* と ~~削除~~ | 表 |\n"
        "---\n"
        "https://example.org/foo"
    )
    cleaned = sanitize_for_speech(raw)
    assert "ホームアシスタント" in cleaned
    assert "light.living" in cleaned
    assert "2*3*4 = 24" in cleaned
    assert "強調" in cleaned
    assert "削除" in cleaned
    for forbidden in ("https://", "**", "~~", "😊", "🎉", "##", "|", "`", "!["):
        assert forbidden not in cleaned


def test_long_sentence_without_punctuation_flushes_at_comma() -> None:
    proc = SentenceStreamProcessor(max_buffer_chars=45)
    long_text = (
        "これは句点がなかなか出てこないとても長い日本語の文章で、"
        "さらに続く長い説明文がどんどん追加されていきます"
    )
    out = proc.feed(long_text)
    assert len(out) >= 1
    assert out[0].endswith("、")
    rest = proc.flush()
    assert "".join(out + rest) == long_text


def test_normalize_reset_input() -> None:
    assert normalize_reset_input("  最初から。 ") == "最初から"
    assert normalize_reset_input("新しい会話！") == "新しい会話"
    assert normalize_reset_input("最初からやり直す方法は？") == "最初からやり直す方法は"
