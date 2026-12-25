# Hermes Assist for Home Assistant

日本語音声 Assist に最適化した、軽量・外部依存ゼロの **Hermes Agent × Home Assistant** 会話インテグレーション（`hermes_assist`）です。

## 主な機能

- **Assist 会話エージェント登録**（`conversation.hermes_assist`、ストリーミング対応）
- **Hermes `/v1/responses` SSE ストリーミング連携**（日本語句読点 `。！？`・英語 `.!?` 両対応の文単位ストリーミング）
- **読み上げ前サニタイズ**（コードフェンス・Markdown 装飾・URL・絵文字を除去）
- **セッション継続・リセット**（`session_key + device_id` 単位、アイドルタイムアウト既定 20 分、「最初から」「新しい会話」等の完全一致リセット、同一セッションの `asyncio.Lock` 排他制御）
- **ローカル意図との共存**（`ConversationEntityFeature.CONTROL` 非宣言。Assist パイプラインの「ローカルでの取り扱いを優先」オンで家電制御は HA ローカルに委譲）
- **障害・認証エラー対策**（`CancelledError` 即時切断、401 時の HA `reauth` 通知、上流 LLM 認証切れ / レート制限時の Repair Issue 自動発行・復帰時自動消去）
- **完全日本語 UI**（設定画面・オプション・再認証・再設定・Repair 通知）

## 動作要件

- Home Assistant Core `2026.12.0` 以上（`probatio`・`ChatLog` ストリーミング API・統合 Marketplace 対応）
- Hermes Agent `v1.1.1` 以上（API Server 稼働・Bearer 認証推奨）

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
