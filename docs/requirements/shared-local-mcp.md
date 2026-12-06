# 共有ローカル MCP サービスの要求仕様

## 目的

同じ PC の複数の AI クライアントが、一つのローカルサービスを通じて同じ NTL データベースを利用できるようにする。

## 要求

- **R-1** HTTP サービスを起動するときは、ループバックにのみ公開し、ローカルの MCP 要求を共有の秘密で認証する。
- **R-2** クライアントが `--shared` で接続するときは、対象ポートで使える共有サービスを起動または再利用し、そのサービスへ MCP を中継する。複数クライアントのセッションは独立させ、DB 接続と有効化済みの CUDA retriever はサービス内で共有する。
- **R-3** 利用者が共有サービスを停止するときは、DB 接続と CUDA retriever を閉じる。Windows のトレイで停止を選んだときは、再接続しても停止状態を保つ。
- **R-4** 共有 HTTP サービスを起動するときは、中央設定で明示的に選んだ feedback policy を適用し、利用者が実効値を確認できるようにする。
- **R-5** クライアントが HTTP または `--shared` 経由で明示的に CUDA shortlist の tool を呼ぶときは、利用者が配置したモデルと明示的に更新したキャッシュを使う。通常の `search` は従来の feedback trace を返す。

## 適用範囲

- MCP extra を導入した同一 PC の同一 OS ユーザーによる利用を想定する。HTTP は Bearer token を照合する。OS ユーザー自体の認証は行わない。
- 手動 `--http` と `--shared` の HTTP 本体が対象。接続時起動と stdio からの中継は `--shared` の機能。直接 stdio は token なしで引き続き利用できる。
- トレイは Windows の対話型セッションで `--shared` を使う場合に限る。Windows での接続時起動には Windows PowerShell と WMI が必要。
- CUDA は別途用意した実行環境、キャッシュパス、固定 E5・v2-m3 スナップショットを使う opt-in 機能。外部ネットワークへの公開、remote 配置、複数 worker、インストーラー自体は対象外。
- [接続・運用ガイド](../guides/shared-local-mcp.md)と[既存のサービス仕様](../specifications/shared-local-mcp.md)を参照。DB パスの優先順位と旧 DB 移行は[共通ホーム仕様](../specifications/shared-home.md)を参照。

## 合格条件

- **R-1** 既定の接続先は `http://127.0.0.1:8765/mcp/`。ポート変更後も bind 先は `127.0.0.1`。環境変数 `NTL_MCP_HTTP_BEARER_TOKEN` が欠落または不正なら DB を開く前に起動を拒否する。`/mcp/` への認証ヘッダーが欠落・不一致・重複なら `401`。認証済みでも MCP の Host / Origin 制限を適用する。token は URL、起動引数、ログに含めない。
- **R-2** 同時に接続したクライアントは同じ PID と DB を共有し、一方の切断後もサービスを使える。中継した tool 一覧と呼び出し結果は HTTP 側と一致する。別サービスがポートを占有している場合や token、DB、CUDA 設定、feedback policy が合わない場合は診断を返し、中継しない。
- **R-3** `--stop` は認証と DB の一致を確認して停止を要求し、プロセス終了を待つ。次の接続で起動できる。トレイの停止操作後は `--shared` が再開を求めるエラーを返す。`Resume` で本体を起動し、失敗すれば停止状態へ戻す。`Exit` は本体とトレイを終了して停止状態を解除する。停止前の MCP セッションを使っていたクライアントは再接続する。
- **R-4** 指定元は `~/.ntl/config.json`。既定は無効。不正な型・範囲・組合せは DB を開く前に拒否する。有効な設定は `search` の `effective_config_provenance` と認証済みサービス identity の `config.feedback` で確認できる。設定の検証規則は[既存要件 95](../requirements.md#3-functional-requirements)を参照。
- **R-5** CUDA tool を使う場合は corpus 更新後に `update_cuda_shortlist_cache` を実行する。キャッシュが古い場合は検索が失敗する。CUDA 未設定時は `cuda_unavailable` を返し、CUDA 利用不能・モデル欠落・実行時失敗でもモデルの自動取得や CPU への切り替えを行わない。`search_cuda_shortlist` は shortlist の順位を返し、feedback trace を発行せずグラフを強化しない。

## 確認方法

- **R-1** [`MCPHttpTest`](../../tests/test_mcp_adapter.py) の `test_two_clients_share_one_database_and_reject_foreign_host_origin` と `test_http_requires_token_before_opening_db_and_stdio_stays_available` で HTTP の認証・Host / Origin と起動時の拒否を確認する。
- **R-2** [`MCPSharedProxyTest`](../../tests/test_mcp_adapter.py) の `test_two_stdio_clients_start_one_service_and_survive_first_exit` と `test_missing_token_and_foreign_port_fail_before_database_open` で共有起動、切断後の継続、異なる token・DB とポート占有への拒否を確認する。
- **R-3** [`test_two_stdio_clients_start_one_service_and_survive_first_exit` と `test_tray_stop_latches_until_resume`](../../tests/test_mcp_adapter.py) で CLI 停止および Windows の停止・再開を確認する。Windows 通知領域での手動操作と実機の GPU メモリ解放は未確認。
- **R-4** [共有ホーム MCP テスト](../../tests/test_shared_home_mcp.py)の `test_proxy_identity_carries_config_feedback_policy` と `test_http_service_builds_engine_config_and_identity_from_config` で identity と実効設定を確認し、[`test_invalid_feedback_policy_is_rejected_like_the_stdio_cli`](../../tests/test_shared_home.py) で中央設定の拒否条件を確認する。
- **R-5** [`test_cuda_tool_uses_one_retriever_and_keeps_default_search`](../../tests/test_mcp_adapter.py) は代替 retriever で tool と通常検索の分離を確認する。[CUDA の単体テスト](../../tests/test_cuda_shortlist_retrieval.py)は CUDA 不可とローカルモデル欠落時の失敗を確認する。実 GPU とモデルを使った検索および古いキャッシュからの復旧は、[CUDA 運用手順](../guides/shared-local-mcp.md#cuda-shortlist-を明示的に使う)に沿った実機確認が未実施。

## 実現

- [HTTP 起動・認証・サービス終了](../../src/neuron_tickets_library_mcp/http_server.py)
- [接続時起動・identity 照合・stdio 中継](../../src/neuron_tickets_library_mcp/shared_proxy.py)
- [Windows トレイ制御](../../src/neuron_tickets_library_mcp/tray_controller.py)
- [中央設定](../../src/neuron_tickets_library/user_config.py)
- [MCP tool 契約と処理](../../src/neuron_tickets_library_mcp/server.py)
- [CUDA shortlist 検索とキャッシュ](../../src/neuron_tickets_library/cuda_shortlist_retrieval.py)
