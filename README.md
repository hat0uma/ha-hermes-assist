# Hermes Assist for Home Assistant

日本語音声 Assist に最適化した、軽量・外部依存ゼロの **Hermes Agent × Home Assistant** 会話インテグレーション（`hermes_assist`）です。  
標準の **Hermes Agent API Server（`/v1/responses`）** と完全な後方互換性を保ちつつ、対応バックエンド向けのオプション拡張機能（コンテキスト付与・即時フィラー送出・トークンレスローカル機器制御・非同期ジョブ通知）もサポートします。

## 主な機能

- **Assist 会話エージェント登録**（`conversation.hermes_assist`、ストリーミング対応）
- **Hermes `/v1/responses` SSE ストリーミング連携**（日本語句読点 `。！？`・英語 `.!?` 両対応の文単位ストリーミング）
- **読み上げ前サニタイズ**（コードフェンス・Markdown 装飾・URL・絵文字を除去）
- **セッション継続・リセット**（`session_key + device_id` 単位、アイドルタイムアウト既定 20 分、「最初から」「新しい会話」等の完全一致リセット、同一セッションの `asyncio.Lock` 排他制御）
- **ローカル意図との共存**（`ConversationEntityFeature.CONTROL` 非宣言。Assist パイプラインの「ローカルでの取り扱いを優先」オンで家電制御は HA ローカルに委譲）
- **障害・認証エラー対策**（`CancelledError` 即時切断、401 時の HA `reauth` 通知、上流 LLM 認証切れ / レート制限時の Repair Issue 自動発行・復帰時自動消去）
- **完全日本語 UI**（設定画面・オプション・再認証・再設定・Repair 通知）

## オプション拡張機能（後方互換）

標準の Hermes Agent API Server（`/v1/responses`）へそのまま接続できることに加え、拡張 SSE / HTTP プロトコルに対応するバックエンド接続時は以下が自動的に有効になります。

- **HA コンテキスト自動付与 (`ha_context`)**: `POST /v1/responses` リクエストに発話元のエリア名・サテライト ID・天気要約・公開済み低リスクエンティティ一覧・未送信ローカル会話ターンを添付します（標準サーバーでは無視されます）。
- **フィラー即時発話 (`hermes_assist.filler` / `hermes_assist.speech_flush`)**: 検索などの待機中に HA 公式の `llm.ToolInput(..., external=True)` ＋ `tool_result` デルタを送出し、後続応答を待たずにフィラー文を TTS へフラッシュします。
- **トークンレスローカル機器制御 (`hermes_assist.control_request` / `POST /v1/control_results`)**: 外部へ HA 長期トークン（`HASS_TOKEN`）を渡さず、HA 統合内で安全にサービス実行して 5 値ステータス（`confirmed` / `accepted` / `no_change` / `failed` / `unknown`）を返却します。`lock`・`alarm_control_panel`・`siren`・`valve`・`camera`・`person`・`device_tracker` の 7 高リスクドメインおよび非公開エンティティはコード側で常に拒否されます。
- **非同期ジョブ完了通知 (`hermes_assist.job_delegated` / `GET /v1/jobs/notifications` / `POST /v1/jobs/{id}/ack`)**: 長時間タスク委譲時に軽量ウォッチャーを起動し、夜間静音時間（JST 23:00〜07:00）外かつ対象サテライトが 3 秒以上 `idle` のタイミングで `assist_satellite.announce` 読み上げと ACK を行います。

## 動作要件

- Home Assistant Core `2026.12.0` 以上（`probatio`・`ChatLog` ストリーミング API・統合 Marketplace 対応）
- Hermes Agent `v1.1.1` 以上（API Server 稼働・Bearer 認証推奨）または互換 `/v1/responses` バックエンド

## インストール（Home Assistant Marketplace）

1. Home Assistant の **設定 → Marketplace** を開く
2. カスタムリポジトリに `https://github.com/hat0uma/ha-hermes-assist`（カテゴリ: Integration）を追加してインストール
3. **設定 → デバイスとサービス → 統合を追加** から **Hermes Assist** を追加し、Hermes URL（例: `http://<hermes-host>:8642`）と Bearer API キーを入力
4. **設定 → 音声アシスタント** のパイプラインで会話エージェントに **Hermes Assist** を選択（「ローカルでの取り扱いを優先」オン推奨）

## テスト実行

```bash
uv run --no-project --python 3.14 --with pytest --with pytest-asyncio --with aiohttp --with probatio pytest
```

詳細は [docs/requirements.md](docs/requirements.md) を参照してください。
