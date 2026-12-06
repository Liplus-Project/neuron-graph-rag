# 共有チケット型ナレッジベースの要求仕様

## 目的

同じ PC の複数の AI セッションが、NTL の共有データベースを通じて、一件ずつのチケットとして知識を作り、番号で指し、見直し、更新できるようにする。一件は一つの話題を扱い、本文はその時点の結論を持つ。

## 要求

- **R-1** セッションがチケットを作るときは、短い連番の番号を付け、題・本文・状態・見直し日・担当・リポジトリ・GitHub リンクを第1版として保存する。
- **R-2** 番号は一度付けたら振り直さず、`archived` にしたチケットの番号も再利用しない。
- **R-3** セッションがチケットを更新するときは、そのチケットの版番号を一つ増やし、それまでの版を変更せずに残す。
- **R-4** 更新（担当の取得と解放を含む）は、呼び出し側が読んだ版番号を条件とする一回の条件付き書き込みで行い、同じ版に対する同時更新は先に通った一つだけを成功させる。担当の取得は、別のセッションがすでに担当していれば版番号が一致していても失敗させる。最新版の更新と履歴の追加は一つのトランザクションで行う。
- **R-5** 状態は知識としての状態で、`active` と `archived` の二値とし、成熟度や作業の進み具合を別の欄に持たない。`active` は使われている知識を表し、正しさを主張しない（新しい仮説も `active` になれる）。`archived` はもう使わない知識（古い、誤り、置き換え済み）を表す。置き換えは状態でなく `supersedes` のつながりで表す。状態と本文は明示的な更新でだけ変わる。
- **R-6** 見直し日は任意の日付とする。日付が来ても状態・本文・担当を自動で変えず、一覧の絞り込みで拾えるだけにする。
- **R-7** セッションが一覧を求めるときは、本文を含まない目録を20件ずつ返し、残り件数を添える。絞り込みと並び順を選べ、何も指定しなければ `active` のチケットだけを返す。
- **R-8** セッションが番号を指定してチケットを開くときは、一件だけを本文つきで返す。版番号を指定すれば過去の版を返し、版の履歴を読める。
- **R-9** チケット同士の種類付きのつながりを同じ SQLite データベースに保存し、つながりをたどった結果を目録と経路で返す。
- **R-10** チケット機能は既存の MCP 入口から使え、既存の `search`、判断 tool、feedback、node expiry の結果と対象を変えない。
- **R-11** 容量は無限ではないため、セッションはもう使わない（`archived` の）チケットを削除して、その本文・履歴・そのチケットから出るつながりの領域を空けられる。番号は再利用せず、削除済みの番号には削除済みの印だけを残す。

## 適用範囲

- 初版の対象は作成・番号・一覧・一件の表示・履歴つき更新・つながりの保存と探索で、MCP から使えるところまで。`archived` のチケットの削除（R-11）を加える。
- 保存先は既存の NTL データベースで、グラフ用に別のデータベースを立てない。複数セッションでの共有は、[共通ホーム仕様](../specifications/shared-home.md)の DB 解決と[共有ローカル MCP](shared-local-mcp.md)の共有サービスを通じて行う。file-backed の接続は WAL と bounded busy timeout を使う（`src/neuron_tickets_library/storage.py:82-91`）。
- 同じ PC・同じ OS ユーザーのセッションを想定する。書き手と担当の名前は呼び出し側の自己申告で、認証済みの身元ではない。
- 作業そのものは GitHub issue で進める。チケットは関連する GitHub issue / PR の URL を持てるが、GitHub 側の存在確認・同期・状態の反映は行わない。
- 初版で行わないこと:
  - 見直し日の到来による状態や本文の自動変更
  - 見直し日の来たチケットをセッション開始時に知らせる仕組み（初版は一覧の絞り込みで拾える状態までを用意する）
  - 既存の memo issue、各セッションの memory、既存の判断（judgment）の引っ越しや番号付け
  - Li+ の規則の書き換え
  - `active` のチケットの削除、削除の取り消し、DB ファイル自体を縮める処理（VACUUM 等。削除で空いた領域は SQLite が次の書き込みに再利用し、ファイルを縮めるのは削除とは別のメンテナンス操作とする）
  - コメント欄、本文の差分表示
  - 担当していないセッションによる担当の強制的な解放や引き継ぎ
  - 既存の `search` や判断 tool の結果へのチケットの混入

## 合格条件

全体: あるセッションがチケットを作り、別のセッションが20件ずつの一覧から同じ番号で開き、更新後もその番号で最新版と履歴を読める。

- **R-1** 番号は `NTL-<正の整数>` の形で返す。入力では改名前の `NGR-<正の整数>` も同じ番号として受け付け、既存 database に記録された `NGR-<n>` の参照（本文・つながり・判断記録）は最初に開いたときに一度だけ `NTL-<n>` へ書き換える（#361）。題と本文は空でない文字列、状態の初期値は `active`、見直し日・担当・リポジトリ・GitHub リンクは省略できる。GitHub リンクは `https://github.com/{owner}/{repo}/issues/{n}` または `/pull/{n}` の形だけを受け付ける。第1版には書き手と作成時刻を記録する。不正な入力は何も保存せずに拒否する。
- **R-2** 番号は作成のたびに単調に増え、`archived` にした後も削除した後も同じ番号は別のチケットに付かない。採番と第1版の保存は一つのトランザクションで行い、失敗時は番号を消費した記録も版も残さない。
- **R-3** 各版は版番号、題、本文、状態、見直し日、担当、リポジトリ、GitHub リンク、つながり、書き手、時刻、任意の変更理由を持つ。過去の版は削除（R-11）でまとめて消す以外のどの経路でも書き換えず、消さない。文章では `NTL-42` を最新版、`NTL-42@3` を第3版として指す。
- **R-4** 更新は読んだ版番号を必須とする。版番号が現在と一致しなければ何も書かず、現在の版番号と担当を添えた stale エラーを返す。担当は担当の取得・解放の操作でだけ変わり、通常の更新では変わらない。取得は担当が空か自分自身のときだけ成功し、別のセッションが担当していれば版番号が一致していても何も書かず、現在の版番号と担当を添えた claimed エラーを返す。解放は現在の担当自身だけができる。同じ版番号から二つのセッションが同時に担当を取ろうとしても成功は一つだけで、負けた側が最新版を読み直してその版番号で取り直しても claimed エラーになる。版の追加に失敗したときは最新版も担当も変わらず、版番号は進まない。存在しない番号は not found エラーにする。
- **R-5** 状態は `active` / `archived` 以外を拒否する。`archived` から `active` への更新もできる。`archived` のチケットも、削除するまでは番号で開け、全項目と履歴を読める。
- **R-6** 見直し日は `YYYY-MM-DD` の暦日。一覧の「期限が来たもの」は、見直し日を持ち、その日付が指定日以前のチケットを指す。指定日を省略したときはサービスのローカル日付を使う。見直し日を過ぎても版は増えず、状態は `active` のままである。
- **R-7** 目録の各行は番号・題・状態・見直し日・担当だけを持つ。1ページは最大20件で、そのページより後に残る該当件数と、次のページの指定を返す。絞り込みは状態（`active` / `archived` / すべて）、「期限が来たもの」、「担当」、「リポジトリ」で、組み合わせると AND になる。状態を指定しなければ `active` だけを返し、`archived` のチケットは `archived` またはすべてを明示したときだけ現れる。削除したチケットはどの指定でも現れない。並び順は「新しい順」（番号の降順）、「更新順」（最終更新時刻の新しい順、同時刻は番号の降順）、「期限順」（見直し日の昇順、日付なしは後ろ、同日は番号の昇順）、「関連度順」（指定した語と題・本文の一致による順、同点は番号の昇順、一致しないものは含めない）。関連度順は語なしでは拒否し、語は関連度順でだけ受け付ける。不正な絞り込みや並び順は拒否する。
- **R-8** 開いたチケットは最新版（または指定した版）の全項目と本文、そのチケットから出るつながりと入ってくるつながり、版の履歴（版番号・時刻・書き手・変更理由。本文は含まない）を返す。出るつながりの先が削除済みなら、そのつながりに削除済みの印を付ける。存在しない番号や版は not found エラーにする。削除したチケットは版番号の指定にかかわらず削除済みの印だけを返す。
- **R-9** つながりは出元のチケットの版に含め、更新で置き換える。種類は `depends_on`、`supersedes`、`failed_approach`、`previously_solved`、`similar` の五つで、それ以外、存在しない番号、自分自身へのつながり、削除済みのチケットへの新しいつながりは拒否する（すでに持っている削除済みへのつながりは更新で残せる）。たどる操作は起点の番号、種類、向き（出る / 入る / 両方）、1以上の有限の hop 数を受け、循環しても止まる。結果は各チケットの目録の行と、起点からの経路（例: `NTL-57 depends_on NTL-42`）を返し、本文を含めない。削除済みのチケットは目録の行の代わりに番号と削除済みの印を返す。
- **R-10** stdio、手動 HTTP、`--shared` のいずれでも同じ tool として公開する。一覧・表示・探索の tool は read-only で、成功時も失敗時もデータベースを変更しない。書き込み tool は未知の項目を拒否する。チケットを作成・更新・削除しても既存の `search` と判断 tool の結果は変わらず、node expiry はチケットを削除しない。
- **R-11** 削除は `archived` のチケットだけに、読んだ版番号と理由を必須として行う。`active` のチケットには `ticket_not_archived`、版番号が現在と一致しなければ stale、別の書き手が担当していれば claimed のエラーを返し、どの失敗でも何も書かない。担当が空か自分自身なら削除できる。成功すると、一つのトランザクションでそのチケットの題・本文・見直し日・担当・リポジトリ・GitHub リンクを空にし、全ての版とそのチケットから出るつながりを物理的に消し、番号には削除日時・削除した書き手・理由だけを残す。別のチケットからこのチケットへのつながりは、その別チケットの版の一部なので変えない。削除済みのチケットの更新・担当の取得と解放・再度の削除は `ticket_deleted` エラーにする。削除で空いたページは SQLite の空きページとなり、次の書き込みで再利用されて DB ファイルが伸びない。

## 確認方法

- **R-1** [`CreateAndNumberTest`](../../tests/test_tickets.py) の `test_create_assigns_number_and_first_revision_defaults` と `test_invalid_input_is_rejected_without_writing` で採番・既定値・入力拒否を確認する。
- **R-2** [`CreateAndNumberTest`](../../tests/test_tickets.py) の `test_numbers_are_never_reused_after_archive_or_failed_create` で、`archived` にした後と作成失敗の後に番号が再利用されないこと、失敗で何も残らないことを確認する。
- **R-3** [`RevisionTest`](../../tests/test_tickets.py) の `test_update_appends_revision_and_keeps_past_revisions` と `test_update_requires_a_change_and_never_changes_owner` で版の追加、過去の版の不変、通常の更新で担当が変わらないことを確認する。
- **R-4** [`ConditionalUpdateTest`](../../tests/test_tickets.py) の `test_concurrent_claims_from_two_connections_let_exactly_one_win` で二つの接続からの同時取得のうち一つだけが成功し、負けた側が最新版で取り直しても claimed になることを確認する。`test_claim_fails_while_another_writer_owns_even_at_current_revision` で別の担当がいるときの取得と担当以外の解放の拒否、`test_stale_update_writes_nothing_and_reports_current_state` で stale と not found、`test_history_failure_leaves_latest_revision_unchanged` で履歴の書き込み失敗時に最新版が進まないことを確認する。MCP の error は [`TicketMCPTest`](../../tests/test_mcp_adapter.py) の `test_claim_conflict_and_stale_errors_carry_current_state` で確認する。
- **R-5** [`StateAndReviewDateTest`](../../tests/test_tickets.py) の `test_state_is_active_or_archived_and_restorable` で状態の値の拒否と `active` への戻しを、[`ListTest`](../../tests/test_tickets.py) の `test_default_lists_only_active_and_filters_combine` で `archived` のチケットを番号で開いて履歴を読めることを確認する。
- **R-6** [`StateAndReviewDateTest`](../../tests/test_tickets.py) の `test_due_filter_uses_given_date_or_today_and_never_writes` で指定日・省略時の期限絞り込みと、一覧で版が増えず期限の来たチケットが `active` のままであることを確認する。
- **R-7** [`ListTest`](../../tests/test_tickets.py) の `test_pages_of_twenty_with_remaining_count` で20件区切り・残り件数・目録の項目、`test_default_lists_only_active_and_filters_combine` で既定で `archived` が現れないことと絞り込みの組み合わせ、`test_sort_orders` で四つの並び順を確認する。
- **R-8** [`OpenTicketTest`](../../tests/test_tickets.py) の `test_open_returns_body_links_and_history_and_past_revisions` で最新版と過去の版、履歴、入ってくるつながり、not found を確認する。
- **R-9** [`LinkTest`](../../tests/test_tickets.py) の `test_link_rules_and_cycle_safe_traversal` でつながりの拒否条件、循環を含む探索、経路、向きと種類の絞り込みを確認する。
- **R-10** [`IsolationTest`](../../tests/test_tickets.py) の `test_tickets_do_not_change_search_or_node_expiry` で既存 `search` と node expiry への非干渉を、[`TicketMCPTest`](../../tests/test_mcp_adapter.py) の `test_read_tools_are_read_only_and_reject_unknown_fields` で tool の read-only 性と未知の項目の拒否を確認する。全体の合格条件は `test_one_seat_creates_and_another_lists_opens_and_updates_by_number` が同じ DB を開いた二つの adapter で確認する。別のセッションが実際に新しいチケットを拾って使えるかの運用での観測は未実施。
- **R-11** [`DeleteTest`](../../tests/test_tickets.py) の `test_delete_requires_archived_current_unowned_ticket_and_writes_nothing_on_failure` で削除の条件と失敗時に何も書かないことを、`test_delete_removes_content_history_and_outgoing_links_and_keeps_a_tombstone` で本文・版・出るつながりの消去、削除済みの印、一覧からの除外、入ってくるつながりの削除済み表示、削除済みへの操作の拒否、番号の非再利用を、`test_revisions_cannot_be_deleted_outside_ticket_deletion` で削除以外の経路から版を消せないことを、`test_deleted_space_is_reused_by_next_writes` で空いたページが次の書き込みに再利用され DB ファイルが伸びないことを、`test_existing_database_is_upgraded_for_deletion` で削除機能のない既存 DB の移行を確認する。MCP の `write_ticket` の `delete` と他の adapter からの見え方は [`TicketMCPTest`](../../tests/test_mcp_adapter.py) の `test_delete_archived_ticket_leaves_tombstone_for_other_seats` で確認する。

## 実現

- [チケットの domain API](../../src/neuron_tickets_library/tickets.py)
- [チケットの表定義](../../src/neuron_tickets_library/storage.py)
- [MCP tool 契約と処理](../../src/neuron_tickets_library_mcp/server.py)
