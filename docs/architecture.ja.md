# Factorist 全体アーキテクチャと開発ワークスペースの設計案

2026年12月14日（JST）｜技術判断用の調査報告書｜未採択

## 1. Executive Summary — 共同開発の単位を「検証済みの組み合わせ」にする

**4つのリポジトリを独立させたまま、Factoristに組み合わせの記録、設計判断、境界をまたぐ検証を置く。** 開発者は作業ごとに必要なコミットだけを同じディレクトリの下に展開する。各プロジェクトは単独でビルドし、リリースできる。

実行時には、人または既存の自動化環境がホストを務める。ホストは実行許可、資源の確保、実行結果の照合、独立した受入判定に責任を持つ。Factoristの常駐サービスは当面不要と判断した。既存の3製品にはこの一連の処理を引き受ける主体がないため、**ホストを定めない構成では自動実行を許さない**。

今回、3製品のRustテストは計144件が合格した。3製品をつないだ試験は未実施である。

最初の実験では3製品の実バイナリと模擬エージェント（Agent Client Protocol、以下ACPに対応）を使う。意図的に誤った成果物を返し、実行が完了しても受入に失敗することを確かめる。次に応答を失わせ、担当を交代しても二重に起動しないことを確かめる。ここまで既存の公開インターフェースを変える理由はない。

## 2. Current State Analysis — 単体で確認できた機能と統合上の空白

### 調査基準

GitHub APIの既定ブランチ、コミット、Issues、PR、タグ、Releases、Actionsを照合した。リンク先のコミットを各節のファイルパスの基準とする。以下は調査時の候補一式で、組み合わせとしての合格記録はまだない。

|対象|mainの完全なオブジェクトID|公開状況と検証記録|
|---|---|---|
|[Factorist][F]|`223cb35c7c6e429fe61eb0d361af3d3be7ff947e`|READMEのみ。公開Issue、タグ、mainのCI実行は見当たらない|
|[Delegist][D]|`fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a`|[Checks](https://github.com/kousukekikuchi1984/Delegist/actions/runs/49062473759)・[形式検証](https://github.com/kousukekikuchi1984/Delegist/actions/runs/49062473755)成功。[タグ](https://github.com/kousukekikuchi1984/Delegist/tags)はv0.1.0-alpha.1とalpha.2|
|[Allocist][A]|`891abe31e53b21dc17904e3a9c2707d5ab9d2d12`|[CI](https://github.com/kousukekikuchi1984/Allocist/actions/runs/49175160854)成功。Issue #2〜11は閉鎖済み。タグなし|
|[Contextist][C]|`9f16babe48b06df74608a25d75dcba05d53d1bf5`|タグなし。PR側の `d7d6358` で[PROV-O](https://github.com/kousukekikuchi1984/Contextist/actions/runs/49032511244)・[形式検証](https://github.com/kousukekikuchi1984/Contextist/actions/runs/49032510981)成功。両workflowはパス指定のPR起動で、当該mainの成功記録は確認できない|

4件とも公開リポジトリで、公開GitHub Releaseは取得結果にない。パッケージレジストリの流通状況は判定していない。

**今回の再検証**　macOS arm64、Rust 1.90.0、Git 2.54.0。一時領域にAllocistは対象commitのarchive、他2件はmainの浅いcloneを用意した。各ルートで `cargo test --locked --offline --all-features` を実行し、Allocist 85件（doctest含む）、Delegist 31件、Contextist 28件、計144件が合格した。標準のXcode設定ではライセンス未同意でリンクできず、プロセス単位でCommand Line Toolsを指定した。Contextistのサービス4件はサンドボックスが待ち受けを拒否したため、ローカル通信可能な環境で全件を再実行した。Lean・Veilの再実行、実プロバイダーへの送信、3製品の結合試験は行っていない。

### FactoristのREADMEが定める範囲

[README][F] は推論、文脈、割当、委譲、検証の分離と独立リリースを掲げる。実行管理、共有契約、横断CIは今後の設計対象である。特に「割当」には候補の選定と、実際に利用枠を押さえる操作が含まれ得る。現在のAllocistが担うのは前者に限られる。

### Allocistは単一タスクの推薦までを実装

README冒頭と `src/lib.rs` の説明には未実装との記述が残る。一方、[CLI本体](https://github.com/kousukekikuchi1984/Allocist/blob/891abe31e53b21dc17904e3a9c2707d5ab9d2d12/src/main.rs) は入力検証から [route](https://github.com/kousukekikuchi1984/Allocist/blob/891abe31e53b21dc17904e3a9c2707d5ab9d2d12/src/routing.rs) まで呼び出す。Rust 1.70以上、外部crate依存なし。Rust APIは `validate_input` と `route`、CLIは引数なしで標準入力から最大1 MiBのJSONを読み、標準出力に1文書を返す。[契約](https://github.com/kousukekikuchi1984/Allocist/blob/891abe31e53b21dc17904e3a9c2707d5ab9d2d12/contracts/v0.1/README.md) はschema 0.1、algorithm 1。終了値0にはSelected、Deferred、Rejectedの全てが含まれる。2は入力不正、1は入出力障害。

`src/validate.rs`、`compose.rs`、`eligibility.rs`、`routing.rs` が順に入力、組織・プロジェクト・タスク・口座契約の合成、制約判定、適格候補の順位を扱う。評価時刻も入力に含む。禁止条件は価格より優先し、同順位なら資源IDで決める。ホストが出所、必須ポリシーの網羅、時刻、残量を保証し、入力と判定を対で保管する。内部に時計、予約、永続キュー、再試行はない。

[経路テスト](https://github.com/kousukekikuchi1984/Allocist/blob/891abe31e53b21dc17904e3a9c2707d5ab9d2d12/tests/routing.rs) は順序変更、空カタログ、一時停止、再評価時刻を検査する。今回 `python3 verification/oracle/run_tests.py` 31件と `python3 verification/host-handoff/run_tests.py` 6件も合格した。独立判定器の対象は最大3資源。[引き渡し試験](https://github.com/kousukekikuchi1984/Allocist/blob/891abe31e53b21dc17904e3a9c2707d5ab9d2d12/verification/host-handoff/README.md) は上記Delegistを参照するが、受領票は合成データである。[#11](https://github.com/kousukekikuchi1984/Allocist/issues/11) は閉じている一方、[公開準備記録](https://github.com/kousukekikuchi1984/Allocist/blob/891abe31e53b21dc17904e3a9c2707d5ab9d2d12/docs/release-readiness.md) は独立レビュー待ちで、[PR #21](https://github.com/kousukekikuchi1984/Allocist/pull/21) のレビュー一覧も空だった。別経路の承認有無は未確認。

### Delegistは1回の委譲に対する証拠を返す

[CLI](https://github.com/kousukekikuchi1984/Delegist/blob/fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a/src/main.rs) の `run` はagent、task、cwd、prompt-fileを要求する。`models` で候補を調べ、`run` の `--model` で使用するモデルを指定できる。[ACP実装](https://github.com/kousukekikuchi1984/Delegist/blob/fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a/src/acp.rs) は標準入出力のACP v1 JSON-RPCで初期化、新規セッション、最大1回のプロンプト送信を行う。Rust 2024、serde系、rustix、tempfileを使用。[対象ランチャー](https://github.com/kousukekikuchi1984/Delegist/blob/fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a/src/doctor.rs) はCodex ACP 2.13.0、Claude Agent ACP 0.116.0、OpenCode 1.19.6。信頼できるPATH、専用HOME、認証済みの外部ランタイムをホストが用意する。

[実行契約](https://github.com/kousukekikuchi1984/Delegist/blob/fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a/docs/architecture.md) は改行込み384バイト以内のJSON受領票とプロセス終了値を組にする。completed/0、failed/1、unknown/2。内部のexit_codeはアダプター側の値。ローカルの非公開レポートは最大8 KiBで `task_verified=false`。IDとパスは省略され得る。タスク名の再使用で新しい実行が始まる。権限要求の取消しだけではネイティブツールや子孫プロセスを制限できない。

[契約テスト](https://github.com/kousukekikuchi1984/Delegist/blob/fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a/tests/contract.rs) は異常フレーム、モデル指定失敗時の送信抑止、親終了後の子孫、使用量の範囲を検査する。[LeanとVeil](https://github.com/kousukekikuchi1984/Delegist/blob/fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a/docs/formal-verification.md) の対象は分類とライフサイクル。[alpha.2記録](https://github.com/kousukekikuchi1984/Delegist/blob/fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a/docs/releases/v0.1.0-alpha.2.md) にはGrok BotからCodexへの実試行1件と独立判定7項目の合格がある。[タグとの差分](https://github.com/kousukekikuchi1984/Delegist/compare/v0.1.0-alpha.2...fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a) は21コミットあり、`src/models.rs` と `src/usage.rs` はタグ以後の追加。Cargoの版は同じである。

[未解決Issue](https://github.com/kousukekikuchi1984/Delegist/issues) は障害復旧 #25、効率比較 #26、モデル別使用量 #28、[OpenCodeでのモデル置換 #30](https://github.com/kousukekikuchi1984/Delegist/issues/30)。選択機能 #31 は完了したが、[同一セッションでの確認](https://github.com/kousukekikuchi1984/Delegist/blob/fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a/docs/models.md) から実際の推論先や請求口座までは証明できない。

### Contextistは作業の履歴と権限を管理

[agent protocol 1](https://github.com/kousukekikuchi1984/Contextist/blob/9f16babe48b06df74608a25d75dcba05d53d1bf5/docs/agent-operations.md) は標準入出力のJSONでlist_work、initialize、read、read_evidence、commitを提供する。[権限検査](https://github.com/kousukekikuchi1984/Contextist/blob/9f16babe48b06df74608a25d75dcba05d53d1bf5/src/agent.rs) を経て [SQLite](https://github.com/kousukekikuchi1984/Contextist/blob/9f16babe48b06df74608a25d75dcba05d53d1bf5/src/store.rs) に履歴、先頭位置、コマンド受領記録を保存する。書込みには期待revisionとgenerationを渡す。同一主体・同一要求の再送と、同一作業でのcommand_idの不正な再利用を区別する。判断の承認やオントロジーの有効化は管理者に残る。

Rust 1.90、rusqlite同梱SQLite、serde系を使う。graph機能はOxigraphによる読取り用投影、service機能はTokio・axum・rmcpなどを加える。[非公開MCP](https://github.com/kousukekikuchi1984/Contextist/blob/9f16babe48b06df74608a25d75dcba05d53d1bf5/docs/private-agent-mcp.md) はStreamable HTTPで個別Bearer資格情報と作業別権限を照合する。`src/service/auth.rs` と `mcp.rs` が認証とツール公開を分担し、書込みには専用設定が要る。SQLite本体やポリシーファイルに直接触れられる環境では権限分離が崩れる。

[サービス試験](https://github.com/kousukekikuchi1984/Contextist/blob/9f16babe48b06df74608a25d75dcba05d53d1bf5/tests/service.rs) はSQLiteとRDFの読取り比較、再起動後の引継ぎ、無権限更新の拒否を扱う。[引継ぎ実験](https://github.com/kousukekikuchi1984/Contextist/blob/9f16babe48b06df74608a25d75dcba05d53d1bf5/poc/delegist-dogfood/README.md) は実CLIと一時DBを使うが、対象は旧Delegist `a4bec13f…` の文書と模擬判断。実委譲は含まない。[Dot接続 #16](https://github.com/kousukekikuchi1984/Contextist/issues/16) は未解決。[設計書](https://github.com/kousukekikuchi1984/Contextist/blob/9f16babe48b06df74608a25d75dcba05d53d1bf5/docs/architecture.md) のscopeとworkの複合アドレスは構想段階で、現行CLIのworkだけにテナント分離を期待できない。ホスト側で保管先を分け、証拠の実体と完全性を別途管理する。

## 3. Recommended System Architecture — 実行権限をホストに集める

以下は提案である。開発時にはFactoristの検証環境がホストの役割を模擬する。運用時には既存CIの保護されたジョブや運用者がこの役割を引き受ける。計画と例外の検討は、作業全体を見て次の行動を決めるエージェント（Outer Loop）に任せる。版照合、資源選択、許可、証拠照合に追加のLLM呼出しは要らない。

```mermaid
flowchart TB
  U[人間・承認者] -->|目的と受入条件| O[交換可能なOuter Loop]
  U -->|承認済み制約| P[ポリシー管理者]
  O -->|作業案| H
  subgraph Trusted[ホスト管理領域]
    H[既存CIまたは運用者] -->|条件付き更新と読取| C[Contextist]
    H -->|固定した入力| A[Allocist]
    A -->|推薦| H
    P --> H
    H --> L[(試行記録と利用枠)]
    H -->|固定した成果物| V[独立検証環境]
    H --> E[(証拠保管先)]
    V --> E
  end
  H -->|許可済みの一試行| D[Delegist]
  subgraph Isolated[試行ごとの隔離領域]
    D -->|ACP| W[Workerとランタイム]
    W --> G[作業コピー]
  end
  W -->|許可済み経路| B[AI提供者]
  D -->|受領票| H
  G -->|差分を回収| H
  H -->|必要な文脈と判定| O
```

## 4. Component Responsibility Matrix — 事実ごとに正本を決める

|主体|決めること・管理する正本|越えてはいけない境界|
|---|---|---|
|人間・管理者|製品の目的、契約、承認済み方針と受入条件の版|会話内の指示だけで権限を広げない|
|Outer Loop|分解、提案、次の判断。採用した判断はContextistへ|セッションに唯一の記録を残さない|
|Contextist|作業別の目的、制約、決定、未解決事項、証拠参照、再開地点|実行ロックや残高を管理しない|
|Allocist|固定入力から導いた推薦と理由。ホストが原本を保存|枠の確保や再送をしない|
|ホスト・利用枠管理者|試行、許可、予約、照合結果。実残高は提供者または契約管理元|推論エージェントに権限付与を委ねない|
|Delegist|1回の通信結果と非公開レポート|完了を品質保証に使わない|
|ランタイム|プロセス、隔離、通信、認証。提供者側の記録が課金の根拠|作業ディレクトリ外の変更権を与えない|
|独立検証者|保護した基準と成果物ダイジェストに結び付く判定原本|作業者の自己申告や差し替え可能な試験だけに頼らない|
|Factorist|横断要件、検証手順、検証済み構成への参照|稼働中の作業履歴や秘密をGitに持ち込まない|

監査ではホストが試行IDを軸に各正本を結ぶ。収集する値は、判断理由、時刻、版、予約の遷移、実行結果、使用量の出所と対象範囲、方針適合、受入、証拠の要約値。未観測の使用量は欠測として扱い、残高へ換算しない。

## 5. Dependency Graph — 製品間にビルド依存を増やさない

矢印は利用者から依存先へ向く。破線は開発・検証時だけの参照である。

```mermaid
flowchart LR
  F[Factoristの検証ジョブ] -.-> T[固定した版と横断試験]
  T -.-> H[ホストの接続処理]
  O[任意の計画担当] --> H
  H --> C[Contextist CLI または MCP]
  H --> A[Allocist CLI]
  H --> D[Delegist CLI]
  H --> V[検証器と保管先]
  D --> R[ACPランチャー]
  R --> P[許可された提供者]
  C --> S[SQLite]
```

これで単体利用者はFactoristをインストールせずに済む。引き換えに、型の不一致はビルド時に見つからない。第10節の境界試験を、組み合わせの更新条件とする。

## 6. Data Flow and Control Flow — 推薦から受入までを分けて記録する

### 正常経路

```mermaid
sequenceDiagram
  participant O as Outer Loop
  participant H as ホスト
  participant C as Contextist
  participant A as Allocist
  participant D as Delegist
  participant W as ACP Worker
  participant V as 独立検証者
  O->>H: 作業IDと作業案
  H->>C: 必須文脈を読む
  C-->>H: revision・generation・制約・証拠
  H->>A: 時刻と方針を固定した入力
  A-->>H: 判定と理由
  alt Selectedかつ再検査と予約に成功
    H->>H: 試行と送信予定を永続化
    H->>D: 確定した引数で一度だけrun
    D->>W: セッション作成・モデル確認・送信
    W-->>D: 応答
    D-->>H: 受領票と終了値
    H->>H: 実行と適合性を記録し成果物を固定
    alt completedかつ方針適合
      H->>V: 成果物と事前の受入条件
      V-->>H: 独立判定と証拠参照
    else failedまたは方針違反
      H->>H: 成果物を隔離し副作用を確認
    else unknown・受領票欠落・適合性不明
      H->>H: 再送を止めて照合に移る
    end
  else 延期・拒否・不正入力・予約失敗
    H->>H: 起動せず理由を保存
  end
  H->>C: 証拠参照・観察・次の手順を順次commit
  H-->>O: 判定または保留理由
```

**接続規則**　ホストは作業の保管先、work、対象revision、基準commit、受入条件の版、作業項目を一つの論理依頼に結び付け、再開時にも同じ依頼IDを使う。実行ごとの試行IDは別に発行する。Delegistのtaskには64文字以内の安全な別名を割り当て、対応表を保存する。Contextistのcommand_idは書込み1件ごとに割り当てる。

[Selectedの例](https://github.com/kousukekikuchi1984/Allocist/blob/891abe31e53b21dc17904e3a9c2707d5ab9d2d12/contracts/v0.1/examples/selected.decision.json) の `agent1` をそのままDelegistに渡せない。信頼する同一catalog_revisionでagentを対応ランチャーに解決し、modelとselectorの組を検査して正確なselectorを `--model` に渡す。provider、account、profileはホストが隔離設定で固定する。対応表の欠落、期限切れ、方針変更、強制不能なら起動しない。探索自体も外部プログラムを動かすため、事前に許可した環境でだけ行う。

### 応答消失と担当交代

```mermaid
sequenceDiagram
  participant N as 後任
  participant C as Contextist
  participant H as ホスト
  participant L as 試行記録
  participant R as ランタイムと外部記録
  N->>C: 作業IDから必須文脈と未解決事項を取得
  N->>H: 同じ論理依頼を照会
  H->>L: 送信予定以降の記録と予約を照合
  H->>R: 子孫・Git差分・レポート・外部作用を照会
  alt 成果物と実行の対応が確定
    H->>H: 再送せず独立検証へ
  else 未実行と枠の解放を確認
    H->>L: 旧試行を閉じる
    H-->>N: 新しい推薦と許可を要求
  else 影響不明または記録が矛盾
    H->>L: 保留を維持し運用者へ
  end
  H->>C: 最新の期待版で照合結果を追記
```

送信予定の記録直後に停止すると、起動前と起動後を区別できない。外部副作用を含む一度限りの実行は保証しない。不明のままなら停止する。復旧した成果物が試験を通っても、元のunknownは履歴に残す。

## 7. Repository and Workspace Strategy — 独立リポジトリをマニフェストで束ねる

|方式|LLMの参照範囲と横断変更|独立性・並列作業・権限|版管理、CI、Issue・PR|移行と追加|
|---|---|---|---|---|
|現状の独立clone|手元の配置で検索可能。読む順序と版が人に依存|各自で完結。共有checkoutで汚染|個別CIとPR。組合せ再現は手作業|移行不要。追加のたびに設定が分散|
|モノレポ|一括検索と原子的変更が容易。無差別読込みは高コスト|権限の分割や独立配布に追加設計。共通設定が競合|単一commit・PR。影響範囲別CIが必要|履歴・権限・ツール移行が大きい|
|親とsubmodule|親から辿れる。初期化漏れに弱い|子の権限とリリースを維持。親の参照更新が競合|親で版固定。子PR後に親更新、再帰取得が必要|混在するGit形式と各クライアントの試験が先決|
|**マニフェスト＋独立clone**|索引から必要な部分だけ展開。横断差分は複数PR|対象別の権限と隔離を維持。固定表の編集は直列化|完全IDで再現。製品別CIに横断CIを追加|文書1枚から開始。追加時は参照と適合試験を増やす|
|IDEの複数ルート設定だけ|検索に便利。ツール間で索引設定が異なる|独立性を維持。書込み制限は別途必要|版を固定できず、CIの再現手段が別に要る|軽い。選定案の任意の表示方法に適する|

DelegistはSHA-256、他3件はSHA-1。各リポジトリの取得条件をまとめた構成表（マニフェスト）には、行ごとに取得元、オブジェクト形式、完全ID、契約の場所、必要な機能とツール版を記す。Gitの形式変換を前提にしない。[Gitの移行設計](https://git-scm.com/docs/hash-function-transition) ではsubmodule参照の変換に子側の対応情報も要る。今回の比較は混在形式での全クライアントの動作保証を含まない。

**ツール別の扱い**　Codex Localではタスクの親を開き、書込み可能なルートを個別に確認する。Codex Cloudでは接続先が1件でも、許可された準備工程で必要な固定版だけを取得できるか、Git形式、Cargo、実行権限、キャッシュ復元後のHEADを試す。[従来のCloud環境の説明](https://developers.openai.com/codex/cloud/environments) には準備時と作業時の通信条件の差がある。取得できない場合は単体作業に限定し、横断検証をCIへ渡す。

Cursorは親または複数ルート、Claude CodeとOpenCodeは対象ルートから開始し、共通の短い索引を明示的に渡す運用を提案する。指示ファイルの探索順や外部ディレクトリへのアクセスは各版で実測する。全方式で「固定版を読める、対象だけ書ける、隣の未コミット内容を読めない、対象別に差分を返せる」を導入試験とする。今回は各クライアントの実機試験をしていない。

## 8. Proposed Directory Structure — 追跡する設計と一時作業を分ける

```text
task-<id>/                       作業ごとの親。Git管理外
  Factorist/                     以下は将来の追跡候補
    README.md
    AGENTS.md                    共通の入口
    workspace/                   構成表、検証済みの版への参照
    docs/                        責務図、判断記録、契約の索引
    verification/                境界のシナリオと匿名化した入力
  sources/                       必要なものだけ展開
    Allocist/
    Delegist/
    Contextist/
  scratch/                       当該試行だけのビルド出力など
```

ホストの記録、認証情報、検証器、証拠原本はこのツリーの外に置く。親の全体表示は開発者向けとし、実行workerには必要な部分のみマウントする。初期は構成表と索引だけで足りる。共通Cargo workspaceや全員必須のIDE設定は設けない。

## 9. Knowledge Management Strategy — 正本を移さず、必要な箇所へ案内する

|知識|正本|Factoristに残すもの|
|---|---|---|
|製品の意図、全体設計、横断制約、仮定|FactoristのMarkdownとADR|決定者、理由、却下案、見直す条件、関係する試験|
|ドメイン用語、オントロジー、検索規則|各製品。作業文脈の意味と有効なリリースはContextist|意味が異なる語の対応。例としてタスク、試行、コマンドの区別|
|公開契約と実装|提供側Gitのschema、CLI契約、契約テスト|利用する項目と変換規則、参照commit、消費側の検査|
|形式仕様|性質を保証する製品のformalと対応テスト|横断条件から定理・試験へのリンク|
|運用時の目的・判断・引継ぎ|Contextistの対象workとrevision|再利用可能な教訓だけを承認後にADRへ反映|
|検証証拠|保護されたCI・成果物保管先|検証対象、判定者、日時、digest、保管期限と参照先|

構成表を含むFactoristのcommitと各製品の完全IDを検証記録に残す。契約ファイルのdigest、検証器の版、fixtureの版を添える。対象が変われば旧合格を引き継がず、差分がある境界を再検証する。記録自身を含むcommitを自己参照させず、後続の記録から試験時のcommitを指す。リンク切れ、欠けた必須項目、期待値の差をCIで検出する。READMEと実装の意味のずれは、掲載例の実行と担当者レビューを併用する。

**技術選択**　判断理由にはMarkdown、Allocistの入出力には既存JSON Schemaを使う。独自HTTP APIを持たない段階でOpenAPIを増やさない。Leanは分類や状態遷移の性質、Veilは並行動作と障害の到達可能性について既存資産を優先する。[ContextistのAEL実験](https://github.com/kousukekikuchi1984/Contextist/blob/9f16babe48b06df74608a25d75dcba05d53d1bf5/docs/research/ael-lean.md) はファイル検査だけでは定理の改名を見逃した。AELは追跡漏れが継続するときに1条件で再評価する。Dafnyは別の抽象モデルとの同期、VerusはRust実装の対象範囲と保守費を見積もり、既存試験で防げない具体的な不具合が出るまで保留する。

**取得順**　最初に共通AGENTS.mdから目的、禁止事項、対象版、検証入口を読む。次に対象製品の指示、該当する契約、テスト、実装へ進む。兄弟ディレクトリへの自動継承は仮定しない。共通Skillは横断再現手順、製品Skillは製品固有操作だけに絞り、権限や仕様のコピーを作らない。指示が衝突したら実行を止め、権限者へ返す。

運用時はContextistで `supplemental_limit=0` から始め、必須条件と参照先を確認する。不足した証拠を同じrevisionで追加取得する。必須情報が収まらないときは作業を分割する。全文履歴の要約を毎回作らず、読み込んだ量、追加取得回数、見落とした条件を測る。

## 10. Integration and Verification Strategy — 誤った成功を検出する

第14節の段階2の合格条件は、実際の各CLIを使い、外部課金なしで下表の判定を再現できること。既存の [Allocistの引き渡し例](https://github.com/kousukekikuchi1984/Allocist/blob/891abe31e53b21dc17904e3a9c2707d5ab9d2d12/verification/host-handoff/README.md) と [Contextistの引継ぎ例](https://github.com/kousukekikuchi1984/Contextist/blob/9f16babe48b06df74608a25d75dcba05d53d1bf5/poc/delegist-dogfood/README.md) を入力設計に使い、Delegistの模擬ACP相手とのやりとりを含める。判定器は期待値を事前に固定する。

|シナリオ・注入する障害|合格とする観測結果|
|---|---|
|Outer Loop Aのセッションを破棄しBへ交代|会話履歴なしで同じ目的・制約・未解決の試行を復元。権限はBのものを使用|
|模擬提供者を切り替えて同じ課題を実行|新しい方針とカタログで再判定。同じ受入条件を適用し、使用量の対象範囲は個別に保持|
|全枠消費、一時的に利用不能、空カタログ|一時的な阻害だけならDeferred、空ならRejected。どちらも起動0。時刻の根拠がない再試行をしない|
|安価な禁止先、方針欠落、古い残量、モデル置換|禁止先の選択0。必須入力の欠落をホストで拒否。実行後にモデルの置換が判明した場合は、成果物を隔離し、公開を止める|
|2作業が最後の1枠を競合、同一依頼を同時送信|前者は予約成功が最大1件。後者は未解決の試行が最大1件。起動数を外側で計測|
|応答の破損、親の強制終了、受領票消失|unknownを保存し再送0。残存プロセスと外部作用を確認するまで保留|
|failedだが差分が残る|変更を隔離し自動適用しない。差分と副作用を照合|
|completedだが必要な編集がない|実行完了を維持し、独立試験は不合格。成功と判定したら検証系の失敗|
|証拠差替え、古いgeneration、他作業の参照|digest不一致や権限違反を検出。古い更新は拒否し、新しいheadから再評価|
|契約の必須項目削除、未知の状態値、旧版との混在|解釈不能な入力で起動・受入をしない。互換性表に対象機能別の結果を残す|

**検証の分担**

1. 製品CIは単体試験と形式検証を維持する。横断モデルは予約や再送の競合が複雑になった時点で検討する。モデル上の証明から外部サービスの挙動は推定しない。
2. 契約試験では実CLIのバイト列、終了値、任意項目の欠落を検査する。例としてAllocistの終了値2とDelegistの終了値2では復旧手順が異なる。
3. 差分試験では独立oracleとAllocist、SQLiteとRDFの同一版読取り、新旧受領票の解釈を比較する。結果が変わる仕様変更には理由と承認済み期待値を要求する。
4. 結合試験は実CLI、使い捨てDB、模擬ACP、保護した検証器で行う。段階4の実環境E2Eは費用・送信先の承認後、隔離した1試行から始める。提供者固有の認証、実モデル、課金、障害復旧を模擬試験の合格範囲に含めない。

## 11. Security and Failure Model — 不明な結果から勝手に再開しない

**実行前**　信頼する管理者が送信可能なデータ区分、地域、提供者、モデル、口座、費用上限を定める。作業者が編集できる設定、モデルの表示名、取得した文書を実行許可に使わない。指定先を強制する必要がある作業では、事後の観測しかできない経路を候補から除外する。

**実行中**　専用ユーザーまたは隔離環境、通信先制限、短命の資格情報、書込み範囲、時間と資源の上限をホストが設定する。検証者は基準commitから取り出した検査を別環境で走らせ、信頼できないビルドにも本番秘密を渡さない。受領票のパスは保管先内に限定し、プレビューを指示として実行しない。

**障害の切り分け**

|停止点|復旧方法と再開条件|
|---|---|
|Contextistの読取り不可|制約を確認できない新規起動は停止。進行中の証拠はホストが先に保全|
|判定後に枠が消失|予約失敗を記録し入力を更新。次順位への自動切替は禁止|
|予約後にホストが停止|依頼IDの占有を残す。時刻の経過だけで再割当しない。旧実行の停止か旧権限の無効化を確認|
|受領票・終了値が矛盾|unknownへ。Gitの追跡外ファイル、子孫、外部API、課金を含めて照合。不確定なら運用者判断を待つ|
|検証器が停止|未判定を保存し同一digestの検証のみ再開。workerを再起動しない|
|Contextistへの追記だけ失敗|保留中の書込みをホストに残す。同一要求は同じcommand_idで再送。競合なら再読し、内容変更時は新IDを使う|

当初はホストを一つに限定し、起動の記録を直列化する。共有枠を使う複数ホストには、全起動経路が従う原子的な予約と旧所有者からの操作を拒む仕組みが必要になる。用意できるまで共有枠の並列利用を止める。

公開への進行条件は、実行完了、方針適合、対象digestの独立合格、必要な承認と証拠の保存がすべて確認できること。生ログ、プロンプト、秘密、レポート本文は共有索引に載せない。未照合件数、最古の保留時間、予約競合、判定不能率を運用者が追う。

## 12. Development and Release Workflow — 変更と検証を別々に進める

1. **割当**　単体の変更は対象製品のIssueとPRで完結する。横断変更だけに共通の作業IDを振り、担当、読取先、書込先、基準版、契約への影響、受入条件を記録する。並列担当で同じ変更範囲を二重に所有しない。
2. **隔離**　信頼境界が同じ場合は製品ごと・担当ごとに固定commitから別ブランチとworktreeを用意する。既存の未コミット差分や未追跡ファイルをコピーしない。[Git worktree](https://git-scm.com/docs/git-worktree) は参照の一部を共有する。相互不信の担当には個別cloneと別の隔離環境を使う。HOME、DB、target、可変キャッシュ、レポート、会話、認証を分ける。
3. **契約変更**　提供側で旧入力を残す追加変更を先行し、利用側の対応後に固定表を更新する。破壊的変更には並存期間か明示的な非互換版を設ける。各PRは1論点に絞る。
4. **統合**　候補PRの完全IDを検証用に一時指定し、清潔な環境で再取得する。各PRの最新headのCIと横断結果を照合し、マージ後の実commitにも再実行する。古い合格記録の流用を防ぐ。
5. **配布**　各製品のメンテナーが独立にリリースする。Factoristは合格した組み合わせのみ推奨する。単独の新リリースが失敗しても既存の推奨構成を維持できる。

|互換性試験の行|対象と目的|
|---|---|
|基準|最後に合格した全IDを固定して回帰を確認。初回は基準未成立|
|単独更新|1製品だけ候補に変更し、どの境界で壊れたかを特定|
|連携更新|変更に関係する複数候補を同時に試し、移行順を確認|
|旧版・最低機能|例としてDelegist alpha.2と現mainを別行にし、モデル指定必須の構成で機能欠落時の拒否を確認|
|追跡用|定期的に各mainを取得し差を検知。合格しても自動で推奨版に昇格させない|

全直積の検証は避ける。状態は「合格・不合格・未検証・対象外」に分け、機能、OS、ランチャー、試験種別ごとに判定する。未検証の組み合わせを利用可能と表示しない。

## 13. Alternative Architectures and Tradeoffs — 常駐化の判断を保留する

|候補|得られるもの|負担と再検討条件|
|---|---|---|
|既存ホストと薄い接続処理（推奨）|製品ごとの交換、最小の移行、既存CIの再利用|ホスト間で処理がずれ得る。同じ境界試験を各ホストに課す|
|Factorist常駐オーケストレーター|全体の待ち行列、予約、再開の一元管理|高権限サービスの運用と障害集中。複数ホスト間の競合が継続し既存基盤で解けない場合に比較|
|既存の外部ワークフロー製品|耐障害性や監査の再利用|再試行の既定動作、状態移出、費用を評価。送信後の自動再実行を止められることが条件|
|エージェントが直接3製品を操作|手動実験が速い|担当交代時の排他と強制力が弱い。副作用のない試験に限る|

モノレポの再検討条件は、同時変更が頻発し、複数PRの調整費が権限分離と独立配布の利益を継続的に上回ること。横断変更の所要時間、互換性の失敗件数、取得した文脈量を先に測る。

## 14. Incremental Migration Plan — 既存3製品を変えずに開始する

|段階|実施案と終了条件|戻し方|
|---|---|---|
|0 現状記録|本報告の固定版、既知の制約、未検証事項を確認。製品変更なし|候補を採用しない|
|1 文書のみ|Factoristに構成表と索引を提案。別の担当が同じ版を再取得し、単体試験を再現|文書の変更だけを戻す|
|2 オフライン結合|既存CLIと模擬ACPで誤完了、応答消失、交代、禁止先、競合を検査。最初の合格構成を記録|任意の検証ジョブを外し単体CIを維持|
|3 継続検証|単独更新と連携更新をCIで比較。意図的な契約破壊を検出してから推奨版の更新条件にする|直前の検証済み構成を再指定|
|4 限定運用|運用責任者、予算、強制可能な経路を定め、承認した1試行を独立検証。担当交代を実演|新規起動を止め、残存作用を照合し資格情報を失効|
|将来|必要性を測定した上で分散予約、常駐化、横断形式モデルを個別判断|実験経路を切り離す|

版を戻しても、既に発生した課金、外部更新、DBの移行は戻らない。試験DBは分離し、永続データの移行には別途復旧試験を要求する。今回の作業範囲は段階0までである。

## 15. Open Questions and Required Decisions — 次に決めること

|決定の時期|判断者と論点|推奨する初期値|
|---|---|---|
|最初の結合試験前|メンテナーが検証対象をどこに置くか|第2節の3つのmainを候補にし、旧タグを別行で試す|
|自動実行前|運用者が試行記録と予約をどこで直列化するか|単一の保護されたホスト。復旧責任者が未定なら手動試験に限定|
|実データ投入前|管理者が提供者、地域、口座、モデルについてどの証拠を必須とするか|強制手段を示せない経路は機密作業から除外|
|運用引継ぎ前|データ管理者が作業の分離単位、証拠の保存期限、削除権限を決める|信頼領域ごとに保管先を分け、期限切れ証拠を未確認扱いにする|
|推奨構成の公表前|各メンテナーがサポート範囲と独立レビューの証跡を確定する|Allocistの審査記録、Contextistの対象クライアント、Delegistの置換リスクを個別に確認|

最初の判断は、**固定した3つのCLIで、誤った成功と再送を検出する試験をFactoristの最初の成果物にするか**である。これを先に試せば、既存契約のどこに変更が必要かを失敗例に基づいて判断できる。


[F]: https://github.com/kousukekikuchi1984/Factorist/tree/223cb35c7c6e429fe61eb0d361af3d3be7ff947e

[A]: https://github.com/kousukekikuchi1984/Allocist/tree/891abe31e53b21dc17904e3a9c2707d5ab9d2d12

[D]: https://github.com/kousukekikuchi1984/Delegist/tree/fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a

[C]: https://github.com/kousukekikuchi1984/Contextist/tree/9f16babe48b06df74608a25d75dcba05d53d1bf5
