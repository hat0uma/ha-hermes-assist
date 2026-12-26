# Hermes Assist 技術仕様

- **インテグレーションドメイン**: `hermes_assist` (`custom_components/hermes_assist/`)
- **対象環境**: Home Assistant Core `2026.12.0` 以上（`probatio` / `ChatLog` ストリーミング API / 統合 Marketplace 対応）、Hermes Agent `v1.1.1` 以上（または互換 `/v1/responses` バックエンド）
- **外部 Python 依存**: なし（`manifest.json` の `requirements: []`。HA 同梱の `aiohttp` を使用）

---

## 1. 目的と設計方針

日本語音声 Assist（Whisper STT + Piper TTS 等）向けに最適化した、軽量かつ保守しやすい Hermes Agent 会話インテグレーションを提供する。

- **標準 Hermes Agent `/v1/responses` との完全互換**: 標準の Hermes Agent API Server（例: `http://<hermes-host>:8642`）に対して設定変更なしでそのまま動作する。
- **日英両対応のストリーミング文分割**: 日本語句読点（`。！？`）と英語句読点（`.!?`）・改行で文単位に分割し、全文生成を待たずに TTS へ供給する。
- **読み上げ前サニタイズ**: コードフェンス・Markdown 装飾・URL・絵文字を除去し、音声読み上げに適したテキストのみを出力する。
- **ローカル意図との共存**: `ConversationEntityFeature.CONTROL` を宣言せず、Assist パイプラインの「ローカルでの取り扱いを優先」設定に家電制御を委譲する。
- **トークンレス権限分離**: 外部へ HA 長期トークン（`HASS_TOKEN` 等）を渡さず、通信先は設定されたサーバー URL のみに限定する。拡張バックエンドからの機器制御要求も HA ローカル側で許可リスト・公開設定・パラメータ範囲を検証した上で実行する。

---

## 2. ディレクトリ構成

```text
ha-hermes-assist/
├── hacs.json
├── custom_components/
│   └── hermes_assist/
│       ├── __init__.py          # ConfigEntry setup/unload, runtime_data・JobNotificationWatcher 管理
│       ├── const.py             # 定数・既定日本語プロンプト・固定メッセージ・リセット語
│       ├── api.py               # Hermes HTTP/SSE クライアント (/v1/models, /v1/responses, 拡張API)
│       ├── ha_control.py        # HA コンテキスト収集・ローカル安全機器制御・アイドル通知ウォッチャー
│       ├── text_processing.py   # ストリーミング文分割 + 読み上げ前サニタイザ（HA非依存）
│       ├── conversation.py      # ConversationEntity, セッション/排他/拡張SSE処理/エラー・通知制御
│       ├── config_flow.py       # ConfigFlow, reauth, reconfigure, OptionsFlowWithReload
│       ├── manifest.json        # Marketplace / HA マニフェスト
│       ├── strings.json         # UI・Repair Issue 文字列定義
│       └── translations/
│           ├── ja.json          # 日本語翻訳
│           └── en.json          # 英語翻訳
└── tests/
    ├── conftest.py
    ├── test_text_processing.py
    ├── test_api.py
    ├── test_conversation.py
    ├── test_config_flow.py
    └── test_ha_control.py
```

---

## 3. Hermes API 連携仕様 (`api.py`)

- **認証・通信**: `homeassistant.helpers.aiohttp_client.async_get_clientsession(hass)` を使用し、全リクエストに `Authorization: Bearer <api_key>` を付与。`allow_redirects=False` でリダイレクト先へのトークン送出を防止する。
- **接続テスト (`GET /v1/models`)**: タイムアウト 10 秒。`200` かつ `data` リスト確認で成功、`401`/`403` は認証エラー、接続不能・タイムアウト・5xx は接続エラーとする。
- **応答生成 (`POST /v1/responses`)**:
  - ボディに `model` (`"hermes-agent"`), `input`, `instructions`, `stream: true`, `store: true`, `conversation: "<session_key>:<device_id>:g<generation>"` を送信する。HA コンテキストが取得できた場合はオプションフィールド `ha_context` を付与する（標準 Hermes Agent サーバーでは未知フィールドとして安全に無視または省略可能）。
  - `resp.content.iter_any()` ＋ UTF-8 インクリメンタルデコーダによる自前ラインバッファで SSE を解析し、64KB 行長制限およびマルチバイト文字のチャンク跨ぎを安全に処理する。
  - `response.output_text.delta` を逐次出力し、`response.completed` / `response.incomplete` から `response.id` と `usage`（`input_tokens` / `output_tokens` / `total_tokens`）を記録する。非ストリーミング JSON 応答にも対応する。
  - **キャンセル処理**: `asyncio.CancelledError` を握りつぶさず、HTTP レスポンスを確実にクローズして再送出する（サーバー側は SSE 切断検知でエージェント実行を中断する）。
  - **上流エラー検知**: Hermes が HTTP `200` / `response.completed`（`usage.total_tokens == 0`）の本文として返す上流認証失敗・レート制限、および SSE `response.failed` を分類し、生英語エラーの読み上げを抑止する。
- **後方互換オプション拡張 SSE / HTTP プロトコル**:
  - `hermes_assist.filler` / `hermes_assist.speech_flush` SSE イベント: フィラーテキストと `tool_name` / `call_id`（既定 `"hermes_assist_filler"`）を通知する。
  - `hermes_assist.control_request` SSE イベント → `POST /v1/control_results`: ローカル機器制御リクエストを受信し、HA 内での実行結果配列を `request_id` 付きで返却する。
  - `hermes_assist.job_delegated` SSE イベント → `GET /v1/jobs/notifications` / `POST /v1/jobs/{job_id}/ack`: 非同期ジョブ委譲を検知して完了通知を取得し、読み上げ後に既読 ACK を送信する。

---

## 4. 会話エンティティ・セッション仕様 (`conversation.py`)

- `ConversationEntity` を継承し、`supported_languages = MATCH_ALL`、`_attr_supports_streaming = True`、`_attr_supported_features = ConversationEntityFeature(0)` を設定する。
- `chat_log.async_add_delta_content_stream(self.entity_id, delta_stream)` は AsyncGenerator として全消費し、`"role": "assistant"` は各アシスタントメッセージの初回チャンクのみに付与する。
- `FillerEvent` 受信時は蓄積中の文とフィラー文を出力した直後に HA 標準の `llm.ToolInput(id=..., tool_name=..., tool_args={}, external=True)` と `role: "tool_result"` デルタを送出し、後続の最終応答生成を待たずに TTS へフラッシュする。
- 最終応答は `conversation.async_get_result_from_chat_log(user_input, chat_log)` で生成する（HA の標準実装により文末 `?` / `？` で `continue_conversation` が有効化される）。
- **セッション管理・排他**:
  - `<session_key>:<device_id>`（`device_id` 未設定時は `default`）単位で状態を保持し、同一セッションへの同時発話は `asyncio.Lock` で直列化する。
  - 無操作時間が `idle_timeout_minutes`（既定 20 分、0 で無効）を超過した場合、世代番号をインクリメントして新規会話へ切り替える。
  - 明示リセットフレーズ（`最初から`, `新しい会話`, `会話をリセット`, `会話リセット`, `リセット`, `話題を変えて`）は前後空白・句読点除去後の**完全一致**で判定し、サーバーを呼ばず即リセットする。
  - HTTP `404`（セッション不整合）時は世代番号を進めて 1 回のみ自動リトライする。

---

## 5. ローカル HA コンテキスト・安全制御・ジョブ通知仕様 (`ha_control.py`)

- **HA コンテキスト収集 (`collect_ha_context`)**:
  - デバイスレジストリ・エリアレジストリ・エンティティレジストリから発話元 `area_name` と `satellite_entity_id` を解決する。
  - 有効な `weather.*` エンティティの要約、Assist（`conversation`）向けに公開（`exposed_entities`）された低リスクエンティティ一覧（安全な属性のみ抜粋）、および `chat_log.content` 上の未送信ローカル会話ターン（`extract_unsent_turns`）を収集する。
  - 高リスク 7 ドメイン（`lock`, `alarm_control_panel`, `siren`, `valve`, `camera`, `person`, `device_tracker`）および非公開エンティティは常に除外する。
- **トークンレスローカル機器制御 (`ControlExecutor`)**:
  - 実行可能ドメインを低リスク 10 ドメイン（`light`, `switch`, `climate`, `cover`, `fan`, `media_player`, `script`, `scene`, `button`, `input_boolean`）かつ `exposed_entities` 公開済みに厳格制限し、高リスクドメインや非公開エンティティは `status: "failed"` / `error: "not_allowed"` で拒否する。
  - `climate` 設定温度（16〜32℃ かつエンティティ `min_temp`〜`max_temp` 内）、`light` 明るさ（0〜100%）、`cover` 開度（0〜100%）の境界チェックを行う。
  - `request_id` 単位の冪等性キャッシュ（LRU 既定 64 件）により二重実行を防止する。
  - サービス呼び出し前後の状態および `state_changed` イベントを監視し、5 値ステータス（`confirmed` / `accepted` / `no_change` / `failed` / `unknown`）を返却する。
- **非同期ジョブ完了通知 (`JobNotificationWatcher` / `async_check_and_notify_jobs_once`)**:
  - `hermes_assist.job_delegated` 受信時にオンデマンドでバックグラウンドポーリング（タスク名 `hermes-assist-job-notifier`）を起動し、`async_unload_entry` 時にクリーン停止する。
  - JST 夜間静音時間帯（既定 `23:00〜07:00`）および対象サテライトが `idle` 継続 3 秒未満の間は読み上げを抑止し、条件成立時のみ `assist_satellite.announce` を実行して `POST /v1/jobs/{job_id}/ack` を送信する。

---

## 6. 文分割・読み上げ前サニタイズ仕様 (`text_processing.py`)

- **文分割**: `。！？｡` / `.!?` / 改行 `\n` を境界とする。小数点・バージョン番号・IP アドレス・URL・Markdown リンク内のピリオドでは分割せず、閉じ括弧直後の引用助詞（`と`/`っ`）による誤分割も防ぐ。句読点のない長文は上限到達時に読点 `、` または空白位置で強制フラッシュする。
- **サニタイズ**: チャンクを跨ぐコードフェンス (`` ```...``` ``) をブロック単位で除去し、インラインコードのバッククォート・Markdown リンク URL・画像・生 URL・見出し/箇条書き/引用/強調/打消し/表区切り・絵文字を除去する。応答全体が空になった場合はフォールバックメッセージを返す。

---

## 7. 設定 UI・オプション・エラー通知 (`config_flow.py`)

- HA Core 2026.12+ 標準の `probatio`（`probatio.Schema`, `probatio.Secret`）でスキーマを定義する。
- **初期設定 (`user`)**: URL / API キー入力、`GET /v1/models` 接続検証、正規化 URL による `unique_id` 重複登録防止。
- **再設定 (`reconfigure`) / 再認証 (`reauth`)**: `async_update_reload_and_abort` によりエントリ削除なしで URL・API キーを更新可能。
- **オプション (`OptionsFlowWithReload`)**: `prompt`（日本語既定プロンプト）、`timeout`（10〜300 秒、既定 60 秒）、`session_key`（既定 `"ha-assist"`）、`idle_timeout_minutes`（0〜1440 分、既定 20 分）。
- **障害・通知ポリシー**:
  - すべての障害で無言フリーズさせず短い日本語メッセージで応答する（`CancelledError` は再送出）。
  - HA ↔ サーバー間の `401`/`403` 時は `entry.async_start_reauth(hass)` で再認証通知を出す。
  - 上流 LLM 認証切れ・レート制限検知時は `issue_registry.async_create_issue` で Repair 通知を発行し、正常応答復帰時に自動削除する。

---

## 8. セキュリティ要件

- 通信先は設定されたサーバー URL のみ（外部送信・テレメトリなし）。
- API キーは HA `ConfigEntry.data` にのみ保存し、ログ・例外・音声応答・Repair 通知へ一切出力しない。
- HA 長期アクセストークンを外部サーバーへ渡さないトークンレス構成とし、機器制御は HA 内の公開設定と高リスクドメイン拒否リストで保護する。
- バックエンド API サーバーは LAN 内限定・インターネット非公開での運用を前提とする。

---

## 9. 今後の拡張候補

- `diagnostics.py`（API キーをマスクした診断情報ダウンロード）
- ゲートウェイヘルスセンサー（稼働状態・トークン使用量・上流認証状態）
- 自動化向けサービス (`hermes_assist.ask`)
