# テスト選択の要件と実行方法

## 範囲と制約

Issue #210 のローカル開発用実行経路。凍結済み protocol、manifest、既存テスト、fixtures、実験証拠の bytes を維持する。歴代版の物理的共通化、実クエリ観測、共有 DB 変更は行わない。

既存 CI の全件 discover を維持する。**今回、通常 CI の高速化は未実施**。追加 workflow や環境変数で既存 discover を迂回しない。成果は明示的な局所選択と分類漏れ検出であり、CI 実行時間削減ではない。

## 実行

repository root で CI と同じ Python 3.11 を使用し、先に `python -m pip install -e .` を実行する。パッケージ自体の対応範囲と凍結結果の再現条件は異なり、他版での float 比較は #193 の既知制約がある。optional MCP の検証には `python -m pip install -e '.[mcp]'` が必要。未インストール時の skip は合格した MCP 検証件数ではない。

```bash
python tools/run_tests.py normal
python tools/run_tests.py experiments
python tools/run_tests.py all
```

`-v` は各テスト名を表示する。`--list` は import/実行せず分類検証と選択モジュール一覧のみを表示する。実行時の最終 JSON は選択数、実行数、skip、失敗、エラーと import を含む経過秒数を示す。件数は AST のメソッド数ではなく unittest がロードした件数。

`all` は従来の `python -m unittest discover -s tests -v` と同じfull discoverを使う。product / shared のテストはdiscover結果から除外しない。手動全件監査にはさらに CI と同じ `python -m neuron_tickets_library eval` を実行する。現行 CI が PR ごとにこの全件経路を実行し続ける。

## 分類と変更時の選択

分類の単一の定義は `tools/test_suites.py`。各モジュールを一度だけ登録し、分類理由を併記する。名前のパターンで追加テストを自動除外しない。

| 役割 | 内容と理由 | 経路 |
| --- | --- | --- |
| product | 公開API、永続化、検索、feedback、CLI/MCPの直接回帰 | normal、all |
| shared | 製品のD1 fixture・benchmark経路、分類自身、docs→Wiki 同期の source 側検証。通常実行にも残す | normal、experiments、all |

通常の局所確認は `normal`。`experiments` は shared だけを選ぶ。engine、検索、共有runtime、fixture、依存関係、runner/分類自身の変更や影響範囲が不明な変更では `all` を使う。CI の全件検証は引き続き必要。凍結済みの実験・観測テストは #309 で削除した。

起動時、`tests/` 以下の `test*.py` を再帰列挙し、未分類・削除後の古い登録・重複登録を検出したら終了コード 2 で停止する。新規テストは分類理由を確認して明示登録する。検証自体を `tests/test_suite_selection.py` に置くため、既存 CI の discover も分類漏れを失敗として扱う。分類によるファイル移動や既存テストの編集は不要。

## 計測

ローカル単発の経過時間は環境・キャッシュで変動する。CI 高速化や関数集約による高速化の証拠にはしない。

2026-09-06、Windows、Python 3.11.15、既存 `.venv` (MCP extra 有効)、逐次実行。起動時の import を含む runner の経過秒数。

| 経路 | モジュール | ロード件数 | 実行件数 | skip | 経過秒 | 結果 |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| normal | 50 | 371 | 371 | 0 | 117.402 | 成功 |
| all | 81 | 767 | 767 | 0 | 304.200 | 成功 |
| experiments | 68 | 677 | 未実行 | — | 未計測 | 一覧・ロードのみ。all 内で対象テストを検証 |

この単発比較では normal は all より 186.798 秒短い。選択しない歴代テスト 396 件分の局所実行時間差であり、テスト自体や CI が高速化したという意味ではない。既存 tracked ファイルの差分はなく、追加は runner・分類・検証・本書の 4 ファイルのみ。

先行する Python 3.14.5 (MCP extra なし) の normal 実行は 371 件、skip 21、86.495 秒、`test_real_corpus_benchmark.test_checked_result_matches_frozen_inputs` が 1 件失敗した。これは成功値から除外し、再現条件の証拠として残す。同テストを Python 3.11 で単独実行すると成功し、上記 normal 全体も成功した。凍結期待値を変更して解消していない。

Issue #290 の `test_shared_home`、`test_native_registration`、`test_shared_home_mcp` は product に分類する。任意 cwd の解決、移行の再開と非上書き、native 設定の保持、二クライアント共有と中央設定からの停止を検証する。Windows package smoke は引数なしの共通設定起動・トレイ停止・再開と新既定 DB を確認する。

Issue #361 の `test_rename_transition` は product に分類する。旧名 NGR からの移行（`~/.ngr` の移動、`NGR_*` の読み替え、`NGR-<n>` の受け付けと書き換え、旧契約文字列、旧 `ngr-shared` 登録の置き換え）を検証する。
