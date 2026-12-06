# Windows インストーラーの配布契約

## 目的

Windows x64 の利用者が checkout と開発用 Python を用意せず、共有 MCP と通知領域の操作を使えるようにする。通常 wheel の境界は [runtime-wheel.md](runtime-wheel.md)、共有 MCP の意味は [shared-local-mcp.md](shared-local-mcp.md) に従う。この配布は検索と feedback の既定動作を変更しない。

## 成果物とバージョン

- `NTL-<version>-windows-x64-cpu-setup.exe` と `NTL-<version>-windows-x64-cuda-setup.exe`。`version` は `packaging/windows/release-version.txt` から読み取り、隔離した配布用 source の package metadata に反映する。ハッシュ登録済みの原本 `pyproject.toml` は変更しない。各 EXE に `*.exe.sha256` を添える。ハッシュ行は SHA-256 とファイル名を記す。
- 配布出力 `package-manifest.json` は `schema: ntl.windows-package/v1`, `version`, `flavor`, `setup_file`, `sha256`, `size`（bytes）、`bundle_size_bytes`（onedir の総 bytes）を持つ。配布許諾のゲートを通過した場合だけ CI artifact として upload する。インストール先の `NTL.exe` と同じディレクトリには `schema`, `version`, `flavor` を持つ manifest を置く。セットアップ自身の digest をセットアップ内 manifest に含める循環はしない。
- 名前の変更（#361）の移行期間は、同じバイトのセットアップを旧名 `NGR-<version>-windows-x64-<flavor>-setup.exe` と `.sha256` でも出力し、manifest の `legacy_setup_file` に記す。`verify_artifacts.py` は旧名の資産が新名と同じ digest であることを確認する。
- `NTL.exe --version` と MCP 初期化時の server version は、実行形式に含めた配布 metadata の version を表示する。公開 GitHub Release への asset 添付と Latest の変更はこの workflow の範囲外。

同じ導入先への更新では、インストーラーが所有する `{app}\_internal\neuron_tickets_library-*.dist-info` だけを `[InstallDelete]` でファイル配置前に除去する。現在版の metadata も含めて除去し、続く `[Files]` で新しい bundle の metadata を配置する。他 distribution の metadata、runtime、ユーザー DB、`.ntl`、モデル、token、native client 設定は削除対象に含めない。`_internal` 全体や `*.dist-info` 全般へ削除範囲を広げない。

AppId は Neuron Graph RAG と同じ値を保ち、旧版を上書きで更新する。`UsePreviousAppDir=no` で導入先を `{localappdata}\Programs\Neuron Tickets Library` に固定し、旧導入先 `{localappdata}\Programs\Neuron Graph RAG` と旧 Start メニュー項目を `[InstallDelete]` で除去する。旧導入先に `NGR.exe` があった場合は、完了画面で MCP クライアントの登録し直しを既定で選ぶ。

## ビルドと実行境界

通知領域と `NTL.exe` は、Issue #293 で指定された透過 PNG の同じ絵柄を使う。元 PNG はバイトを変更せず `neuron_tickets_library_mcp/assets/ntl.png` に保存し、Windows 用の `ntl.ico` は 16 / 20 / 24 / 32 / 40 / 48 / 64 / 128 / 256 px の透過画像を収める。両資産は wheel と PyInstaller に同梱する。PyInstaller はこの ICO を EXE アイコンにも指定する。トレイは通知領域の小アイコン寸法で ICO を読み込み、ポインター幅の HICON を保持する。共有ハンドルとして読み込まず、通知領域から削除した後に DestroyIcon で解放する。起動途中の失敗時にも解放し、読み込み失敗を既存の診断経路へ渡す。画像ライブラリを実行時依存へ追加しない。

GitHub Actions の `windows-2022` runner に Visual Studio Community 2022 の署名済み bootstrapper で C++ コンポーネントを別途導入してから PyInstaller onedir をビルドし、Inno Setup が各 onedir を一つの per-user セットアップ EXE にまとめる。Enterprise のプリインストールから DLL を選ばない。Inno Setup の `PrivilegesRequired=lowest` と `{localappdata}\Programs\Neuron Tickets Library` により昇格を要求しない。セットアップの LicenseFile は NTL と Microsoft runtime の両条件を一つの画面で提示し、通常の画面操作では同意を要求する。無人セットアップは `/ACCEPTVCRUNTIME=yes` を明示しなければ開始しない。Service 登録、ログイン時自動起動、更新時のデータ削除は行わない。初回 MCP stdio 接続が共有 HTTP 本体と通知領域のコントローラーを起動する。frozen 版の子プロセスは同じ `NTL.exe` に `--http` / `--tray-controller` を渡す。

CPU 版は `mcp`, `httpx2`, `uvicorn`, `starlette`, `numpy`, `onnxruntime`, `tokenizers` を含み、PyTorch と CUDA 実行依存を含めない。CUDA 版はこれに CUDA 対応 PyTorch、`transformers`, `safetensors` を追加する。固定 revision の E5 ONNX と v2-m3 model snapshot はサイズとライセンス確認のため両版とも含めず、利用者が明示的に別途配置する。CUDA 版でもモデル path の指定がない通常検索は CPU の既定経路に従う。

CUDA 版では Transformers の遅延読み込みがモデル種別の一覧からモジュールを動的に import するため、PyInstaller に `transformers.models` の全サブモジュールを収集させる。インストール済み EXE の archive に、ビルド環境の固定 Transformers 版にあるモデルモジュールがすべて含まれることを package smoke で照合する。これは GPU のない CI で確認できる配布内容の検査であり、実際の v2-m3 推論は GPU 実機で別途確認する。

## ライセンス表示

インストール先の `licenses/` に NTL の `LICENSE` と `NOTICE`、ビルドに使った CPython 配布物の `LICENSE.txt`、Inno Setup のライセンス、PyInstaller が実際に収録した第三者 Python 配布物のライセンス・NOTICE 本文を置く。スタートメニューの「Licenses and notices」から一覧を開ける。Inno Setup のセットアップ画面にも NTL ライセンスを表示する。`licenses/manifest.json` は各文書の SHA-256 と、PyInstaller の Analysis TOC とインストール済み wheel の RECORD から特定した配布物名・version を記録する。TOC に現れた site-packages のファイルを配布物へ帰属できない場合、または帰属した配布物のライセンス本文を wheel または固定 tag の upstream 原文から得られない場合はビルドを失敗させる。tokenizers 0.22.1 の Windows wheel はライセンス本文を含まないため固定 tag の `LICENSE` を補い、同じ tag の Cargo.lock にある Windows 向け通常依存をたどって crates.io のチェックサム付き archive から集めた Rust ライセンス・NOTICE も加える。これは保守的な source 依存範囲で、実際にリンクされた crate の厳密な証明ではない。ONNX Runtime と PyTorch の upstream NOTICE も固定 tag の原文を wheel の文書に追加する。

PyInstaller の DLL 探索 PATH は選択した Python と Windows の標準ディレクトリに限定する。Windows 配布専用の NumPy は公式 `1.26.4` cp311-win_amd64 wheel に固定し、通常の `pyproject.toml` は変更しない。PyInstaller が自動収集した `msvcp140.dll` / `msvcp140_1.dll` / `vcruntime140.dll` / `vcruntime140_1.dll` の出自は採用しない。正式版 Visual Studio Community 2022 の `VC\Redist\MSVC\<version>\x64\Microsoft.VC143.CRT` にある 4 ファイルで上書きする。`preview` と `debug_nonredist` は除外し、4 ファイルがそろわない、x64 PE でない、コピー後の SHA-256 が違う場合はビルドを失敗させる。`licenses/manifest.json` の `vc_runtime` に VS 年版と edition、その edition の EULA URL、REDIST list、元のディレクトリ、各 DLL の元ファイル path・file version・SHA-256 を記録する。最終 onedir の DLL を再計算し、この 4 ファイル以外の Visual C++ runtime DLL があれば失敗させる。セットアップは System32 の VC++ ランタイムを要求しない。それ以外の TOC ファイルが NTL source、CPython 配布物、wheel RECORD のどれにも帰属しない場合もビルドを失敗させる。

[Visual Studio 2022 REDIST list](https://learn.microsoft.com/en-us/visualstudio/releases/2022/redistribution) は、Enterprise・Professional・Community の対象ファイルを未改変でアプリと配布できる範囲を示す。このビルドは Community だけを採用し、runner の Enterprise と Build Tools を候補にしない。マスターは現時点の公開主体を個人と確認したが、これは技術的な出自監査の代わりではない。`Setup-LICENSE.txt` は NTL と [Microsoft の runtime terms](https://visualstudio.microsoft.com/license-terms/vs2022-cruntime/) の原文を利用者へ提示する。配布者向けの Community EULA URL と REDIST list は `licenses/manifest.json` と `licenses/README.txt` に記録する。Runtime terms の受領者による再配布制限は、NTL 配布者が別の Visual Studio ライセンスで得る Distributable Code の配布許諾と役割が異なる。利用者のセットアップでの同意は、配布者自身の権利を証明しない。Visual Studio 2022 の Distributable Code 条項は、外部利用者との契約が Microsoft を保護する条件も課すため、提示した文面がその水準を満たすかという契約判断は公開前に別途必要である。NTL の機能が主であること、個人利用の Community 条件、外部利用者への条項の十分性を確認する。VC DLL の更新は NTL の次のリリースで行い、manifest の出自と条件を再監査する。Visual Studio 2026 へ切り替える場合はその年版の条項と同意文面を先に更新する。

NumPy の `numpy.libs/libopenblas*.dll` はインストール済み wheel RECORD の SHA-256 と実 onedir の SHA-256 を照合し、NumPy wheel の `LICENSE.txt` が OpenBLAS、LAPACK、静的リンクされた GCC runtime（libgfortran）と libquadmath の各条項を含むことを確認する。監査結果は `licenses/manifest.json` に実ファイルの相対 path、digest、RECORD path と対応するライセンス path を記録する。これは wheel の記述と実バンドルの一致検査であり、将来 wheel の構成が変わった場合は再監査してから更新する。

CPython の Windows EXE / DLL / PYD にリンクされた Microsoft Distributable Code の条件は、その配布物の `LICENSE.txt` に従う。standalone runtime DLL の除外と文書の同梱は、配布物全体の包括的な法的確認に代わるものではない。モデル weight は両版に含めない。別途取得する [E5 の固定 revision](https://huggingface.co/intfloat/multilingual-e5-small/tree/614241f622f53c4eeff9890bdc4f31cfecc418b3) の model card は MIT、[v2-m3 の固定 revision](https://huggingface.co/BAAI/bge-reranker-v2-m3/tree/953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e) は Apache-2.0 と表示する。これはモデルをインストーラーで再配布しているという意味ではない。

ビルド依存の version と取得元は [`packaging/windows/build.ps1`](../../packaging/windows/build.ps1) に固定する。Python package は PyPI、CUDA PyTorch は PyTorch の `cu128` wheel index、Inno Setup 6.7.3 は開発元の GitHub release から取得して SHA-256 を照合する。ユーザー配布の EXE にはコード署名を施していない。出力 digest は破損・取り違えの検査用で、発行元認証にはならない。

## 状態と登録

v0.3.0 の共通ホーム・設定解決・明示移行・native 登録は [共通ホーム仕様](shared-home.md) を正本とする。操作は [Windows 導入ガイド](../guides/windows-installation.md) に記す。DB、管理ファイル、更新取得物、退避をユーザーの `.ntl` に集約する。インストーラーは DB、token、モデル、native 設定を自動移行・削除しない。

## CI 受け入れ

CPU/CUDA 両方の package smoke は、クリーン導入の検査後に有効な Name/Version を持つ 0.1.0 と 0.2.1 の旧 NTL metadata を一時導入先に追加し、同じ setup を同じパスへ再導入する。更新後は installed manifest の schema/version/flavor、`--version`、現在版一件だけの NTL metadata の Name/Version を照合する。別 distribution と紛らわしい近接 prefix の metadata、ユーザー DB、中央 config、モデル、仮 client 設定はバイト比較で保持を確認する。実ユーザーの token や環境変数はこの検証で変更しない。

PR と main の両方で CPU / CUDA を別 job でビルドし、インストールした `NTL.exe` に Python のない PATH を渡して version、中央 JSON の port・既定 `.ntl/db`、引数なしの初回 stdio MCP 接続、共有 identity、tool 一覧、トレイ状態、停止・再開、アンインストール後の DB 残存を検査する。CUDA 版では固定 Transformers 版のモデルモジュール一覧と EXE の収録内容も照合する。GPU を持たない runner では CUDA wheel の同梱と起動入口・モジュール収録まで確認し、実機 NVIDIA GPU の推論成功は検証範囲に含まれない。

同じ smoke test は、インストール先の全ライセンス文書の存在・ハッシュ・非空本文、NumPy OpenBLAS DLL と wheel RECORD 由来の digest、Community の VC\Redist 由来の 4 DLL の実 digest、主要 runtime 配布物の掲載、CPU/CUDA の区別、モデル weight の非同梱を検査する。CPU shortlist と CUDA shortlist の既存 unit test も NumPy 1.26.4 を導入した環境で実行する。GitHub の Windows runner 自体には VC runtime があるため、CI の起動成功だけで runtime 未導入の Windows 上での起動は証明できない。同梱 4 DLL の出自・digest と最終バンドルは監査するが、完全に runtime のない Windows 実機での導入検証はこの CI の範囲外である。通常の PR と `main` push は EXE をビルド・テストするだけで Actions artifact に upload しない。公開を承認された版は、`main` の `workflow_dispatch` を `publish_artifacts=true` として明示実行した場合に限り、CPU/CUDA の各成功 job が Actions artifact を upload する。入力の既定値は `false` とし、他の ref での手動実行は package job 自体を行わない。続く検証 job は同一 run の両 artifact を取得し、`release-version.txt`、両 manifest、EXE の実 SHA-256・size、`.sha256` を照合する。両 job と検証 job が成功した run の成果物だけを公開 GitHub Release への asset 添付候補とする。asset 添付は別の確認手順で行う。
