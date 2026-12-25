"""Constants for the Hermes Assist integration."""

from __future__ import annotations

DOMAIN = "hermes_assist"
DEFAULT_NAME = "Hermes Assist"

# Options keys
CONF_PROMPT = "prompt"
CONF_TIMEOUT = "timeout"
CONF_SESSION_KEY = "session_key"
CONF_IDLE_TIMEOUT_MINUTES = "idle_timeout_minutes"

# Defaults
DEFAULT_MODEL = "hermes-agent"
DEFAULT_TIMEOUT = 60
CONNECT_TIMEOUT = 10
DEFAULT_SESSION_KEY = "ha-assist"
DEFAULT_IDLE_TIMEOUT_MINUTES = 20

DEFAULT_PROMPT = (
    "あなたは音声アシスタントです。返答は音声で読み上げられるため、"
    "日本語で1〜3文に簡潔にまとめてください。"
    "Markdown記法、箇条書き、URL、コードブロック、絵文字は使わないでください。"
    "ユーザーに確認や追加の質問が必要な場合のみ、文末を「？」で終えてください"
    "（疑問符の後ろに括弧等は付けないでください。疑問符で終わるとマイクが開き続けて聞き取りが継続されます）。"
)

# Explicit reset phrases (matched after normalizing whitespace and punctuation)
RESET_PHRASES: frozenset[str] = frozenset(
    {
        "最初から",
        "新しい会話",
        "会話をリセット",
        "会話リセット",
        "リセット",
        "話題を変えて",
    }
)

# Fixed Japanese speech messages
MSG_RESET_DONE = "会話をリセットしました。"
MSG_CANNOT_CONNECT = "ハーメスに接続できませんでした。"
MSG_TIMEOUT = "応答がタイムアウトしました。もう一度お試しください。"
MSG_AUTH_ERROR = (
    "ハーメスの認証エラーが発生しました。ホームアシスタントの設定を確認してください。"
)
MSG_UPSTREAM_AUTH_ERROR = (
    "ハーメス側のAI認証が切れている可能性があります。サーバーを確認してください。"
)
MSG_RATE_LIMIT = (
    "AIの利用枠の上限に達した可能性があります。しばらく待ってから試してください。"
)
MSG_STREAM_INTERRUPTED = "応答の途中で接続が切れました。"
MSG_GENERIC_ERROR = "ハーメスでエラーが発生しました。"
MSG_EMPTY_RESPONSE = "音声で読み上げられる内容がありませんでした。"

# Repair issue IDs
ISSUE_UPSTREAM_AUTH = "upstream_auth_failed"
ISSUE_RATE_LIMIT = "upstream_rate_limited"
