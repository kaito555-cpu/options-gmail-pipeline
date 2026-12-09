# options-gmail-pipeline

米国株オプションのディーラー需給 (GEX/DEX/Vanna/Charm) + RND確率分布 + ダマシ排除スコアを、
無料データ (CBOE遅延 / FRED / FINRA) のみで計算し、GitHub Actions で1日2回 Gmail へ自動配信するパイプライン。

セットアップは [SETUP_GUIDE.md](SETUP_GUIDE.md) を参照 (約10分)。
銘柄の変更は `watchlist.json` の編集のみで完了します。
