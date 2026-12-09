# SETUP_GUIDE — 10分セットアップ

米国株オプション ディーラー需給 (GEX/DEX/Vanna/Charm/RND) + ダマシ排除パイプライン。
無料データ (CBOE遅延 / FRED / FINRA) のみで、GitHub Actions で1日2回自動配信します。

## ファイル構成 (納品5点 + 補助)
| ファイル | 役割 |
|---|---|
| `options_gmail_pipeline.py` | 本体: 収集・定量計算・ダマシ判定・AI要約・Gmail配信・検証ログ |
| `watchlist.json` | 銘柄設定 (core / swing / scan の3層)。書き換えるだけで即変更 |
| `daily_options_report.yml` | GitHub Actions ワークフロー (正本は `.github/workflows/daily_options_report.yml`、同内容のコピーがルートにもあります) |
| `evaluate_predictions.py` | 予測検証: レンジ的中率・Wall反発率・ランク別勝率差・Brier Score |
| `SETUP_GUIDE.md` | 本書 |
| `requirements.txt` / `test_synthetic.py` | 依存関係 / 合成データ単体テスト (補助) |

## 手順 (約10分)

### 1. GitHubにリポジトリを作成して push
```bash
gh repo create options-gmail-pipeline --private --source=. --push
# または GitHub で空リポジトリを作り git remote add origin ... && git push -u origin main
```

### 2. Gmail アプリパスワードを用意
1. 送信に使う Google アカウントで2段階認証を有効化
2. https://myaccount.google.com/apppasswords で「アプリパスワード」を発行 (16文字)
3. これが `GMAIL_APP_PASSWORD` です (通常のパスワードではありません)

### 3. GitHub Secrets を登録
リポジトリ → Settings → Secrets and variables → Actions → New repository secret

| Secret | 必須 | 内容 |
|---|---|---|
| `GMAIL_ADDRESS` | ✅ | 送信元 Gmail アドレス |
| `GMAIL_APP_PASSWORD` | ✅ | 上記のアプリパスワード |
| `RECIPIENT_EMAIL` | ✅ | 受信先アドレス (省略時は送信元と同一) |
| `GEMINI_API_KEY` | 任意 | Google AI Studio の無料キー。未設定でも内蔵フォールバックHTMLで配信されます |
| `RISK_FREE_RATE` | 任意 | 無リスク金利 (既定 0.043) |

Gemini キー (任意): https://aistudio.google.com/apikey で無料発行。

### 4. Actions を有効化して手動テスト
1. リポジトリの Actions タブ → 「Daily Options Report」→ Run workflow
2. 手動実行時は ET 時刻チェックをバイパスするので、すぐ配信されます
3. 数分後にメールが届けば完了です。届かない場合は Actions のログを確認
   (Secrets 未設定時は `latest_report.html` が生成され、ログにその旨が出ます)

### 5. 自動配信の仕組み
- cron は UTC で4本 (14:00 / 15:00 / 21:30 / 22:30 UTC、月〜金)
- Python 側が `America/New_York` で「09:45–10:25 ET (初動版)」「17:15–17:55 ET (引け後確定版)」の窓だけ実行し、それ以外は即終了します
- そのため夏時間/冬時間の切替メンテナンスは不要で、実質1日2回配信されます
- 毎回 `data/snapshots/{TICKER}_{日付}.csv.gz` と引け後版の予測ログ `data/logs/predictions.csv` が自動コミットされます (スナップショットは30日で自動削除)

## 銘柄の入れ替え
`watchlist.json` を編集して push するだけです。
- `core`: コア固定枠 (HYG, SOXX, SOXL, SOXS) — レジーム & 信用ストレス
- `swing`: スイング主力枠 — 常時メール掲載
- `scan`: 裏スキャン枠 — 本物度70点以上 or スクイーズ点灯の上位最大2銘柄のみ自動昇格

手動実行時に一時的に銘柄を変えたい場合は、Run workflow の `tickers` 入力に
`NVDA,SPY` のようにカンマ区切りで入れてください。

未上場・CBOE未対応ティッカー (例: ANT) が混ざっても全体は止まりません。
該当銘柄のみ「取得不可（未上場/ティッカー要確認）」としてログに残り、他銘柄が完走します。

## ローカルテスト
```bash
pip install -r requirements.txt
python3 -m py_compile options_gmail_pipeline.py evaluate_predictions.py
python3 test_synthetic.py        # 合成チェーンで6項目を検証 (Gamma Flip / 本物フローS / ダマシC / RND合計100% / 存在しないティッカー耐性 / 裏スキャン昇格)
python3 options_gmail_pipeline.py --manual   # ローカル手動実行 (Secrets未設定時は latest_report.html を出力)
```

## 予測精度の検証
```bash
# 満期時点の実価格を CSV (ticker,price) で用意して突合
python3 evaluate_predictions.py --prices prices.csv
# 簡易: 現在価格で評価
python3 evaluate_predictions.py --fetch-live
```
出力: 1σレンジ収束率、Wall反発率、Brier Score、ランク別 (S/A vs C) の的中率差。

## トラブルシュート
- メールが届かない: スパムフォルダ確認 → Secrets の綴り確認 → Actions ログで `[INFO] Sent to` の有無
- 全銘柄が取得不可: CBOE 側の一時障害の可能性。時間を置いて手動再実行
- 特定銘柄だけ取得不可: 未上場/ティッカー表記違いの可能性。`watchlist.json` の表記を確認
