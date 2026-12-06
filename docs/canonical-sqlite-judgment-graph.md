# Canonical SQLite judgment graph

## 正本境界

judgment store の新規 judgment は SQLite の `judgments`、`judgment_revisions`、`judgment_relations` を machine-readable 正本とする。これは store 内の正本境界であり、NTL 自身の Decision Structure の正本は GitHub Wiki である（[Decision Structure](Decision-Structure.md) の Source-of-truth boundary）。store へ取り込んだ NTL 自身の判断は Wiki の写しとして扱う。relation label の意味は `judgment_relation_types` と `judgment_relation_type_revisions` を正本とする。`nodes` と `edges` は既存 retrieval contract を保つ検索 projection であり、判断の lifecycle や provenance の正本ではない。既存 Wiki entry の本番移行は fixture による import / export 検証後の別操作とし、この実装は自動移行しない。

## Domain API

`NeuronTicketsLibrary.judgments` は add、update、supersede、archive、restore、hard delete を transaction 単位で提供する。update、supersede、archive、restore、hard delete は `expected_revision` による楽観的 concurrency check を要求する。relation target 不在、部分更新、stale revision、同一 predecessor の再 supersede は transaction 全体を失敗させる。

archive 済み judgment の再 archive と active judgment の再 restore は no-op として成功させず、fail closed にする。同一 revision の反復操作によって `updated_at` を暗黙更新しない。

supersede は新しい stable identity を作り、旧判断を archive し、successor から predecessor への `supersedes` relation と predecessor の `superseded_by` を保持する。1 つの successor は `additional_predecessors`（identity → `expected_revision`）で複数の active な predecessor を同じ transaction で置き換えられる。各 predecessor の `superseded_by` はその successor 1 件で、predecessor ごとに `supersedes` relation を 1 本持つ。predecessor のどれかが active でない、既に置き換え済み、または revision が古ければ全体を失敗させる。superseded judgment は restore できない。

`superseded_by` に UNIQUE 制約を持つ既存 database は、起動時に foreign key を外した 1 transaction で `judgments` を作り直して制約を外す。revision と relation はそのまま残る。

既に保存済みの active な successor には `reconcile_supersedes(successor_id, predecessors, expected_revision=...)` で後から取り込んだ active predecessor を接続する。`predecessors` は `(identity, expected_revision)` の列で、後継と全前任の版、active 状態、自己参照、重複、supersedes 循環、別の後継による claim を同じ transaction で検査する。後継の現在の本文と provenance を新 revision に写し、足りない supersedes relation と projection edge だけを追加し、前任の lifecycle と superseded_by を更新する。既存の relation binding / 作成時刻、node confidence、edge weight / factuality、全 revision、使用 / feedback を保持する。既に同じ後継へ完全に接続された前任だけなら、版検査後に書き込み無しで成功する。archive や relation 追加だけではこの置換を代用できない。schema、export format、公開 MCP schema は変えない。

archive は通常 retrieval から外す論理的忘却であり、revision、provenance、relation は監査 API から取得できる。hard delete は明示操作で、archived、revision 一致、inbound relation と successor history がない候補にだけ許可する。

MCP の `write_judgment` は同じ domain API へ写像し、model に raw SQL を公開しない。既存 `search`、`record_source_use`、`record_outcome` の contract と既定値は変更しない。

## Relation semantics registry

`NeuronTicketsLibrary.judgments` の relation type registry API は `register_relation_type`、`get_relation_type`、`list_relation_types`、`validate_relation_type` を提供する。write は `expected_revision=0` を新規登録、現在 revision の完全一致を更新条件とし、definition、namespace、provenance、active / deprecated lifecycle を一つの transaction で新 revision として保存する。duplicate retry と stale revision は部分更新せず fail closed にする。

startup は `depends_on`、`refines`、`supersedes`、`conflicts_with`、`informs` を `docs/Decision-Structure.md` の Edge vocabulary と一致する revision 1 として決定的かつ冪等に登録する。既存 schema の relation row は source、target、type、作成時刻を保持したまま `relation_type_revision=1`、`assertion_kind=explicit` へ移行する。新規 assertion は登録済み type の current revision を束縛する。未知 type は revision を `null` とした explicit assertion として保存し、後日の registry 登録によって過去 assertion の適用時点を遡及変更しない。

active な既知 type は warning を返さない。未知 type は `unknown_relation_type`、deprecated type は `deprecated_relation_type` の structured advisory warning を返す。warning は relation write を拒否せず、既存の自由な relation label contract を維持する。registry の get / list / validate と judgment read は成功・失敗とも persistent table を変更しない。

canonical `judgment_relations` は `assertion_kind=explicit` だけを受け入れる。将来の inferred assertion は別の正本と API を必要とし、この table へ混在させない。v0 は reasoner、推論 rule、taxonomy、一般 document graph ontology、OWL / RDF / JSON-LD、query expansion を実装せず、relation semantics を retrieval score、edge weight、feedback reinforcement、activation に接続しない。

## Read-only API

`NeuronTicketsLibrary.judgments` は `search_judgments`、`get_judgment`、`traverse_judgments` も提供する。三操作は current judgment state を SQLite 正本から読み、judgment、revision、relation、retrieval trace、feedback、node、edge、activation を成功時・失敗時とも変更しない。

`search_judgments(query, limit=5, include_archived=False, repository=None)` は judgment の `nodes` projection に既存 NTL と同じ lexical / dense scorer と process の有効 weight を適用する。結果は stable identity、current revision、lifecycle、statement、rationale、provenance、outgoing typed relation、score と lexical / dense の説明内訳を返す。既定候補は active のみで、archived は `include_archived=True` の時だけ候補に入る。`repository` は provenance の full repository または stable identity に使う basename namespace の完全一致で絞り込む。この検索は通常 `search` と異なり trace と動的 activation を保存せず、feedback の入力にもならない。

`get_judgment(judgment_id)` は stable identity の完全一致で lifecycle を問わず current state を返す。`traverse_judgments(judgment_id, direction="outgoing", relation_type=None, max_hops=1, include_archived=False)` は relation type と `incoming` / `outgoing` / `both` を指定できる。探索は root を再訪しない cycle-safe BFS とし、hop、到達した judgment の stable identity、source identity、target identity、relation type、direction の順で決定的に返す。archived node は明示指定時だけ traversal result に含める。

optional MCP adapter は同名の三 tool をこの domain API へ写像し、`readOnlyHint=true`、`destructiveHint=false`、`idempotentHint=true`、`openWorldHint=false` を宣言する。input / output schema は未知 field を拒否し、失敗は既存 `{code, message, retryable}` envelope を使う。

この実装範囲は local SQLite core と optional local stdio MCP adapter の読み取り surface までである。SQLite からの Wiki 自動生成、共有フォルダ同期、remote / on-prem deployment は実装しておらず、将来の配置判断とする。

## Portability and recovery

`tools/judgment_graph.py` は次を提供する。

- `export SOURCE_DB OUTPUT_JSON`: key、relation type / definition revision、judgment / relation 順序を固定した UTF-8 LF JSON を出力する。
- `import INPUT_JSON DESTINATION_DB`: 全 identity、relation type revision binding、relation target を事前検証し、一つの transaction で再構築する。旧 `ntl-judgment-graph/v1` も受け入れ、次回 export は v2 とする。
- `backup SOURCE_DB BACKUP_DB`: SQLite backup API で transaction-consistent copy を作る。既存出力は上書きしない。
- `restore BACKUP_DB DESTINATION_DB`: integrity check 後に新規 destination へ復元する。既存 database は上書きしない。
- `integrity DATABASE`: SQLite integrity、foreign key、dangling relation、registry current revision / lifecycle、relation revision binding / explicit assertion、および `superseded_by` と archived lifecycle / successor の明示的 `supersedes` relation の双方向整合を fail closed に検査する。双方向整合により、1 つの predecessor に複数の successor がある状態は拒否する。1 つの successor が複数の predecessor を持つことは許す。

backup は export より多くの revision history と retrieval / feedback state を保持するため、完全復旧の正本である。export は current judgment graph の決定論的 portability surface である。
