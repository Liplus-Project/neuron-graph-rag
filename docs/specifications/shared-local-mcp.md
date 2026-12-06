# 共有ローカル MCP サービス

## Windows トレイ制御（Issue #263）

Windows の `--shared` は最初の接続時に、同じ OS ユーザーの通知領域へポート単位で一つのコントローラーを起動する。複数の stdio クライアントは一つのコントローラーと共有 HTTP 本体を使う。コントローラーも WMI 経由で MCP クライアントの Job Object の外に起動し、クライアント切断で消えない。ログイン時自動起動、Windows Service、管理者権限、追加の GUI 依存は要求しない。トレイは Windows の通常の対話型ユーザーセッションでのみ表示する。非 Windows 環境と直接 stdio・手動 `--http` は従来のままである。

トレイは稼働中・停止中・利用不能を示し、停止、再開、終了を提供する。停止はポート単位の停止状態をユーザー領域に記録してから認証済み HTTP 停止を送り、共有本体のプロセス終了まで待つ。これにより adapter、SQLite connection、CUDA retriever を閉じ、GPU memory を保持する本体プロセスを残さない。停止中の `--shared` は再起動せず、トレイでの再開を求める診断エラーを返す。接続済みクライアントのセッションは停止時に切れるので再接続が必要である。再開は停止状態を解除して共有本体を起動する。失敗した再開は停止状態へ戻す。終了は本体を止めてコントローラーを閉じ、停止状態を解除する。終了後の新たな接続では一組を再起動できる。

停止状態はコントローラーの異常終了後も残り、次の `--shared` 接続はコントローラーを再起動して停止状態を守る。コントローラーは port・絶対 DB path・CUDA 設定・feedback policy・token の fingerprint を照合し、異なる設定の二重起動を拒否する。token とモデル path はトレイ表示やログに出さない。`--stop` は従来どおり一回の明示停止で、トレイの停止状態は設定しない。

トレイ子プロセスがアイコン登録前に終了した場合、共有入口はタイムアウトを待たずに失敗を返す。子プロセスは例外の種類とソース位置、該当する OS エラー番号だけをユーザー領域の port 別診断ログへ記録し、token、DB path、モデル path は記録しない。

## 接続時起動（Issue #259）

`neuron-tickets-library-mcp --shared` は stdio MCP の入口であり、接続開始時に認証済みのローカル HTTP サービスを確認する。サービスが停止中なら一つのクライアントが起動し、同時接続の後続クライアントは同じプロセスに接続する。プロセス間の起動ロックは port 単位で、lock file に token を保存しない。認証済み identity は NTL のサービス種別、絶対 DB path、CUDA 設定、`~/.ntl/config.json` で有効化した feedback policy（`config.feedback`、既定では省略）と PID を返す。不一致、認証失敗、他サービスによる port 占有は中継を開始せず診断可能なエラーにする。

stdio 入口は HTTP に tool 一覧と tool 呼び出しを中継し、既存 tool の公開内容と戻り値を変えない。接続ごとに stdio プロキシと HTTP MCP session は作るが、HTTP サービスの `FeedbackMCPAdapter`、SQLite connection と opt-in CUDA retriever は一つのまま。stdio プロキシの終了は共有サービスを停止しない。共有サービスの寿命は明示的な `--stop` または OS ログアウト／終了までである。`--stop` は token と DB path の一致を確認した後にサービスへ認証済み停止要求を送り、プロセス終了まで待つ。停止後、次の `--shared` 接続は再起動する。

Windows では MCP クライアントが stdio プロキシを終了時に子プロセスごと強制終了する Job Object に入れる場合がある。共有サービスは Windows 標準の PowerShell と WMI から、その Job Object の外に起動する。追加の Python 依存は要求しない。サービスの起動時に token をコマンド引数へ展開せず、環境変数として引き渡す。

token 未設定・不正値ならサービス起動前に拒否する。token は環境変数 `NTL_MCP_HTTP_BEARER_TOKEN` のみから渡し、設定本文、起動引数、ログには書かない。手動 `--http` と従来の token 不要 stdio は継続する。`--shared` の CUDA path 一式と中央設定の feedback policy は opt-in で、稼働中のサービスと不一致なら接続を拒否する。

## 手動 HTTP（Issue #257）

Issue #257 の実装契約。`neuron-tickets-library-mcp --http` は、利用者端末で一つの NTL プロセスを起動し、固定ループバック URL `http://127.0.0.1:8765/mcp/` で Streamable HTTP を公開する。ポートは明示変更できるが bind 先は `127.0.0.1` に固定する。MCP SDK の Host / Origin 検査はそのポートの `127.0.0.1` だけを許可する。

HTTP 起動には専用環境変数 `NTL_MCP_HTTP_BEARER_TOKEN` に 32 文字以上の非公開 base64url token を要求し、未設定・不正な値なら DB を開く前に起動を拒否する。すべての `/mcp/` HTTP 要求は MCP session manager より前に `Authorization: Bearer <token>` の一致を検査し、欠落・不一致・重複した認証 header は `401` を返す。token は URL、ログ、起動メッセージに出さない。認証済み要求にも Host / Origin 制限を適用する。従来の直接 stdio 入口に token 要件は追加しない。

同一 OS ユーザーのクライアントが秘密を共有する運用を想定するが、HTTP は OS アカウント自体を照合しない。端末内の別ユーザーやプロセスでも token を入手すれば書き込み tool を呼べるため、token の配布・保管・更新は利用者が管理する。ループバック bind だけを同一ユーザーの認証とみなさない。

HTTP 接続ごとに MCP session を作るが、server、`FeedbackMCPAdapter`、NTL engine、SQLite connection はプロセス内で一つを共有する。同期的な DB と CUDA 操作は一つのイベントループ上で逐次実行する。プロセスを止めると session manager を終了し、CUDA retriever と DB を閉じる。複数 worker・別スレッドで同一 connection を共有する運用はサポートしない。

既存 `neuron-tickets-library-mcp` の stdio 起動と九つの既存 tool、通常の `search` と `engine.search()` の意味は維持する。HTTP ではこの九つに `update_cuda_shortlist_cache` と `search_cuda_shortlist` を追加する。後者は明示的な CUDA shortlist 順位を返す読み取り操作であり、feedback trace を発行せずグラフを強化しない。返す hit は node ID、本文、metadata、score、stage 1 順位、選択 chunk、diagnostics を含む。feedback を必要とする利用者は既存 `search` を使う。

CUDA の三つの path は cache、固定 E5 snapshot、固定 v2-m3 snapshot を一緒に指定する。モデルの自動取得と CPU fallback はしない。CUDA が未設定なら GPU tool は `cuda_unavailable` を返し、利用不能・モデル欠落・実行時失敗も明示的に失敗する。E5 cache は corpus に対して明示的に更新し、古い cache での検索は失敗する。一つの retriever がモデルを保持し、連続する tool 呼び出しで再利用する。

通常 wheel の必須依存は増やさない。HTTP は既存の `mcp` extra に含まれる SDK、Starlette、Uvicorn を使う。ONNX E5、transformers、CUDA 対応 PyTorch、モデル weight は別途利用者が用意する。外部ネットワーク公開、認証付き remote 配置、インストーラー、複数 worker は対象外。
