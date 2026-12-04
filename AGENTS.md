# News Crawler (news_crawler) — AGENTS.md

ニュース最新動向を定期的に自動収集・翻訳・要約・レポート化するスクレイピングシステム。

- **リポジトリ**: `https://github.com/norizou/news_crawler`（作業ブランチ `mac-local`。競馬ニュース用の macOS 向け）
- **ローカルパス**: `~/Projects/Dev/news_crawler/`
- **出力先**: レポート・日付別ダイジェストは Obsidian Vault `10_KEIBA/10_News_crawl/`（`config/crawler.yaml` の `report.output_dir`。Vault 側の手順書 `SKILL/news_crawler.md` が正本）
- **言語**: Python 3.13+ (uv) + Node.js (Markdown Lint)
- **仮想環境**: `~/.virtualenvs/news_crawler`（プロジェクト直下に `.venv` を作らない）

---

## 技術スタック

| 項目 | 値 |
| --- | --- |
| 言語 | Python 3.13+ |
| パッケージマネージャ | `uv` (`pyproject.toml`, `uv.lock`) |
| スクレイピング | httpx + beautifulsoup4（HTML）, feedparser（RSS）, Playwright（動的サイト） |
| データベース | SQLite 3 (WAL モード, FTS5 全文検索) |
| 設定管理 | PyYAML, Pydantic v2 |
| ドキュメント Lint | markdownlint-cli, textlint (preset-ja-technical-writing) |
| CI | GitLab CI (`.gitlab-ci.yml`)（GitHub 移行前の設定が残っている） |
| AI 要約 | OpenAI 互換 API（LM Studio の gemma-4 を既定、Gemini を任意）。`ai.endpoints` / `endpoint_order` で自動フォールバック |
| ライセンス | MIT License |

---

## 主な実行コマンド

### 開発・実行

```bash
cd ~/Projects/Dev/news_crawler

# クロール実行 (全ソース。完了時に当週の週次ダイジェスト・ワードクラウドSVGを自動更新)
uv run news-crawler crawl

# ダイジェスト自動更新をスキップしてクロールのみ実行
uv run news-crawler crawl --no-update-digest

# 特定ソースのみクロール
uv run news-crawler crawl --source netkeiba

# dry-run (DB保存なし・ダイジェスト更新なし)
uv run news-crawler crawl --dry-run

# AI翻訳・要約 (config/crawler.yamlでai.enabled: true。
# 成功時は --days 範囲を含む週のダイジェスト・ワードクラウドSVGも自動更新。--no-update-digest で無効化)
uv run news-crawler enrich --days 7 --limit 50

# 失敗した記事を再試行
uv run news-crawler enrich --days 7 --retry-failed

# LLM を1つに固定（既定は ai.endpoint_order の先頭から自動選択）
uv run news-crawler enrich --llm gemini --no-batch   # 即時実行（要 .env の LITELLM_API_KEY、LiteLLM経由）

# 週を指定して enrich（ISO週、複数可。--days より優先）
uv run news-crawler enrich --llm gemini --week 2026-W45 [--week 2026-W44]

# --llm gemini は既定で Gemini Batch API（半額・非同期。Google 直結で要 .env の GEMINI_API_KEY）。投入→回収の2段
uv run news-crawler enrich --llm gemini [--wait]
uv run news-crawler enrich-collect [--wait]

# レポート生成（sources.yaml で enabled: false のソースは既定で自動除外。
# タイトル・タグは sources.yaml または --title, --tags で柔軟に指定可。
# 別のソース定義を使う場合は --sources-file / -f で切り替え可能）
uv run news-crawler report
uv run news-crawler report --title "競馬ニュース週報" --tags keiba,weekly
uv run news-crawler report --sources-file config/sources.ai.yaml --title "AI Trend Report"

# クロスソース重複記事の検出（既定はdry-run。--applyでDB反映）
uv run news-crawler dedupe --period month --apply

# 【正本】週次ダイジェスト（収集サマリー表＋ワードクラウドSVG(原文＋AI要約)＋AI要約統合版）→ <report.output_dir>/<YYYY>/digest_<YYYY>-W<ww>.md（月曜始まり・冪等上書き）
uv run news-crawler digest --start-date 2026-09-18 --end-date 2026-09-18
uv run news-crawler digest --days 7 --only-summarized

# 検索 (FTS5、英文・日本語対応)
uv run news-crawler search "キーワード"

# 馬名・騎手名・調教師名の名前辞書（PC-KEIBA から data/name_dict.tsv へ。月1回程度・新馬が出ないときに更新。パスワードは PGPASSWORD / ~/.pgpass）
uv run news-crawler names-sync [--dsn postgresql://...]
# 表記ゆれ候補を調べる。search/topic/search-comments が 0 件のときは自動で「もしかして」を表示する（クエリは書き換えない）
uv run news-crawler suggest-name デビッドバローズ 岩田望來 上村師

# キーワードを含む記事を全件・古い順の時系列 Markdown に（複数語は OR。要約づくり用。--out でファイルへ）
uv run news-crawler topic ジュウリョクピエロ ピエちゃん --since 2026-09-01 [--until ...] [--in-content] [--out PATH]
uv run news-crawler topic 鳴尾記念 デビットバローズ --match-all --in-content --since 2026-11-01   # 全語を含む記事だけ（レース名×馬名）。--match-all で AND 条件。馬名は DB の表記で指定し、不明なら先に search（FTS5/BM25）で候補を確認

# 統計確認 (AI処理ステータス含む)
uv run news-crawler stats

# レースコメント出力 (TARGET frontier JV 向け一括インポート用 CSV、FAQ 612 準拠)
uv run news-crawler export-comments
uv run news-crawler export-comments --race ながつき
uv run news-crawler export-comments --date 2026-09-19 --venue 中山

# 出走馬の短評・関係者談話（極ウマ）の取込と検索。専用テーブル horse_comments（articles とは別・AI要約の対象外）
# CSV は Vault 側 goku_uma_fetch.py が 10_KEIBA/30_日刊極ウマ/短評談話/YYYYMMDD.csv に出力する
uv run news-crawler import-goku-comments [-d 20261129] [--dry-run]
uv run news-crawler search-comments "馬名や言葉" [--speaker 黒岩師] [--from 2026-11-01] [--venue 東京]

# 競馬用 Sudachi ユーザー辞書のビルド (dict/keiba_user_*.dic を生成)
uv run python scripts/build_keiba_dict.py dict/keiba_dict.csv --pckeiba
```

### Sudachi 辞書の共有 (アカウント全体)

ビルドは `config/sudachi.json` と **共有 config `~/.local/share/sudachi/sudachi.json`**（絶対パス）の両方を更新する。
他プロジェクトからは後者を指定すれば、この辞書を cwd 非依存で使える。

```python
from sudachipy import Dictionary
Dictionary(config_path="~/.local/share/sudachi/sudachi.json")  # Path.expanduser() 推奨
```

> **プロジェクト直下の `.venv` は `~/.virtualenvs/news_crawler` へのシンボリックリンク**（実体ではない）。
> `uv` は標準の探索パスでこれを見つけるため、環境変数なしで `uv run` が中央 venv を使う。
> リンクが消えた場合は `ln -s ~/.virtualenvs/news_crawler .venv` で戻す。
>
> エージェントのシェルは `~/.zshrc` の venv 自動切替フックを読まないため、リンクも無い状態で
> `uv run` すると直下に `.venv` の実体を作り直してしまう（規約違反・500MB 超）。Claude Code は
> `.claude/settings.local.json` でも設定済み。**リンクに頼れない場合は毎回こう書く**:
>
> ```bash
> cd ~/Projects/Dev/news_crawler
> UV_PROJECT_ENVIRONMENT=~/.virtualenvs/news_crawler uv run pytest
> ```

### 静的解析・テスト

```bash
# Python テスト実行
uv run pytest

# Python 静的解析 (Ruff)
uv run ruff check .

# Python 型チェック (Mypy)
uv run mypy src

# ドキュメント Lint (Markdown & textlint)
npm run lint
npm run lint:fix
```

---

## 設計上の重要な決定事項

1. **取得方式の優先順位**:
   - `RSS / API` を最優先（低負荷・高安定性）
   - RSS がない場合は `httpx + BeautifulSoup`（静的 HTML）
   - JS レンダリングが不可欠な場合のみ `Playwright` を使用

2. **データ永続化 (SQLite + FTS5)**:
   - 埋め込み・pgvector は初期スコープ外とし、SQLite FTS5 による高速キーワード検索を採用。
   - `data/articles.db` は gitignore 対象。

3. **公開リポジトリのセキュリティ & クリーン性**:
   - 秘密情報（API キー、Webhook URL 等）や取得データ本体は Git にコミットしない。
   - `config/sources.example.yaml` をテンプレートとして公開し、実運用設定は `config/sources.yaml` で管理。
   - 本ブランチ（`mac-local`）は macOS ネイティブ環境で完結させる（Windows / WSL2 は前提にしない）。

4. **AI 要約（`enrich`）の LLM 選択**:
   - `ai.endpoint_order`（既定: `lmstudio_12b` → `lmstudio_local` → `lmstudio_12b_full`）を先頭から試し、`/models` に応答し対象モデルがロード済みの最初のエンドポイントを使う。`--llm NAME` はその1つだけを使う。
   - `lmstudio_12b`（`gemma-4-12b-qat`）は LM Link 経由のリモート機モデルで、`/models` に出たり消えたりすることがある。不在時はローカル常駐の `lmstudio_12b_full`（`gemma-4-12b`、フル精度）へ自動フォールバックする（2026/10/14 追加）。
   - `gemini` は外部送信・従量課金のため既定の順序に入れない。**正規経路は LiteLLM プロキシ（`localhost:4000`、open-webui-stack）経由**で、本物の `GEMINI_API_KEY` は `open-webui-stack/litellm.env` が保持する。news_crawler 側は `.env` の `LITELLM_API_KEY`（LiteLLM マスター/仮想キー、Git に入れない）で認証する。
   - **Gemini のモデルは `gemini-2.5-flash-lite` だけ**（2026/11/01 追加）。`config.py` の `ALLOWED_GEMINI_MODELS` 以外の `gemini*` モデルを設定すると読み込み時にエラーになる（`ai.model`・各エンドポイント・`batch_api.model` が対象）。2.5-flash-lite が廃止されたら `gemini-3.5-flash-lite` に差し替える。
   - **思考モデルは `max_tokens` を大きくする**（gemma-4 は思考トークンも消費する。500 だと `content` が空になり全件 `Invalid AI response format` で失敗）。**思考を無効化するには `ai.reasoning_effort: "none"`**（2026/10/25 追加。要約用途ではこれで十分速い。エンドポイント別に `reasoning_effort` を上書き可能で、`""` 指定はパラメータ自体を送らない＝gemini 用）。
   - **`pack_size`（2026/10/31 追加）**: エンドポイント別に N 件を1リクエストにまとめる（`gemini` は 10）。応答は `{"articles":[{id,title_ja,summary_ja}]}` を json_schema で強制。欠けた id・不正要素はその記事だけ failed。`pack_size` 未設定（LM Studio 系）は1件1リクエストのまま。
   - **`--llm gemini` は既定で Batch、`--week` で週指定（2026/11/02 追加）**: `--batch/--no-batch` の既定は「`--llm gemini` なら Batch、それ以外は即時」。即時で回したいときだけ `--no-batch`（この場合のみ LiteLLM 経由）。`--week 2026-W44`（`2026-44` 可・複数可）は月曜0時〜翌月曜0時の `[start,end)` で抽出し、`--days` を無視する（`get_pending_articles(date_ranges=...)`）。週指定時のダイジェスト更新は指定週だけ。
   - **`--batch` / `enrich-collect`（2026/10/31 追加）**: `batch_api` を持つエンドポイントだけ。LiteLLM 1.106 は Gemini(AI Studio) の batch を中継できないため `gemini_batch.py` が `generativelanguage.googleapis.com` を直接叩く（`GEMINI_API_KEY`）。Batch では LiteLLM の `/models` 疎通確認をしない。投入中の記事は `ai_batch_jobs`/`ai_batch_items` で管理し `get_pending_articles` から除外。実 API は Operation 包みで `metadata.state = BATCH_STATE_*` を返す（`JOB_STATE_*` に正規化して保存。結果保存後は `COLLECTED`）。
   - **トークン・料金の記録（2026/10/31 追加）**: リクエスト単位の実数を `ai_usage`、記事ごとの按分（最大剰余法で合計一致）を `articles.ai_input_tokens/ai_output_tokens/ai_cost_usd` に保存。単価はエンドポイントの `pricing`（Batch は `batch_discount` 倍）。digest の front matter に `llm_input_tokens`・`llm_output_tokens`・`llm_cost_usd`・`llm_cost_jpy`（`report.usd_jpy_rate`）・`llm_usage`（モデル別）を出す。本文には書かない。
   - 記録される `ai_model` は実際に使ったモデル。
   - **`ai.prompt_version` を上げると、旧バージョンで処理済みの記事も次回 `enrich` の対象になる**（`get_pending_articles` が `ai_prompt_version` の不一致を拾う）。`system_prompt` を変えたら必ず上げる。`--limit` 省略時は `ai.max_articles_per_run`。
   - LM Studio が一時的に応答しないと `400 Bad Request` で失敗することがある。`--retry-failed` で再試行する。

5. **日時は naive JST で保存する**:
   - `normalizer.parse_datetime()` がオフセット付き（`Z` / `+00:00` / `+09:00`）を JST に変換してオフセットを外す。SQLite 上の範囲検索は文字列比較のため、表記を統一しないと日付境界がずれる。
   - 旧データ（オフセット付き混在）は `scripts/normalize_published_at.py --apply` で一括変換済み（冪等。バックアップを自動作成）。

6. **クロールのみのソース（`digest: false`、2026/11/15 追加）**:
   - `enabled` は「クロールするか」、`digest` は「ダイジェストに載せるか」。`digest: false` のソースは DB に貯めて `topic`・`search`・`export-comments` で使うが、digest・ワードクラウド・legacy `report` からは外す（`AppConfig.digest_excluded_sources()`）。
   - `dedupe` は `digest: false` のソースを正本に選ばない（`secondary_sources`）。公開が早いだけで正本になると、digest がそのソースを隠したときに話題ごと消えるため。
   - `enrich` は既定で `digest: false` のソースも要約する（2026/11/18〜。外すときは `--exclude-crawl-only`）。`topic` は AI 要約がなければ原文の要約を出す。
   - 現在の対象はスポニチ（`sponichi`）・サンスポ（`sanspo`）。

7. **週次ダイジェスト（`digest`）は月曜始まりの1週間単位で丸ごと書く冪等な出力**:
   - 出力先は `<report.output_dir>/<YYYY>/digest_<YYYY>-W<ww>.md`（ISO週番号）。同じ週に何度実行しても該当週の1ファイルに上書きアップデートされ、ファイルは増えない。
   - 指定期間は自動的に月曜 00:00 〜 日曜 23:59 の週境界へ拡張して取得するため、週の途中実行でも週前半の記事が消えることはない。
   - ワードクラウドは原文＋AI要約テキストから1枚（`svg/digest_<YYYY>-W<ww>_wordcloud.svg`）を生成して Markdown からリンク参照する。`crawl` と `enrich`（成功時）の両方で対象週が自動再生成される。
   - ワードクラウドは `report.wordcloud_mask_path`（`config/wordcloud_mask_keiba.png`＝漢字の「馬」を 16:9 に引き伸ばしたもの。キャンバスは 1280×720）の内側に単語を詰め、後ろに同じ形を薄く敷く。空にすると長方形に戻る。詰め方の定数は `visualization.py` の `_MASK_*`、型の作り直しは `scripts/make_wordcloud_mask.py --aspect 16:9`。
   - 範囲の外の週に振り分けられた記事は書き出さない（既存の完全版ファイルを断片で上書きしないため）。試すときは `-o /tmp/...` で別の場所に出す。
   - **既知の不具合**: 公開日が未来になった記事（例: id 311・競馬ラボ・2028-08-09）はどの週にも入らない。原因未調査。

---

## テスト時の注意

- `uv run pytest` は環境の `FORCE_COLOR`（一部の CI・エージェントのシェルが設定）に依存しないよう、`tests/conftest.py` の autouse フィクスチャで `cli.console` / `coordinator.console` を色なしに差し替えている。これが無いと出力に ANSI コードが混ざり、`"Total New: 2"` のような文字列比較が失敗する。**新しいモジュールに module-level の `Console()` を足したら、同フィクスチャにも追加する。**
- `enrich` / `digest` を実データで試すときは、`data/articles.db` と Vault の `10_News_crawl/` を書き換える。ダイジェストは `-o` で別の場所へ出すこと。
