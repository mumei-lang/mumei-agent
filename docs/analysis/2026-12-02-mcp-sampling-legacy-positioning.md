# MCP Sample resolver 移行の設計評価 (2026-12-02)

## 決定的な発見: spec の公式 migration path は resolver ではない

SEP-2577 の deprecation registry (modelcontextprotocol.io/specification/draft/deprecated) の normative record:

| Feature | Deprecated in | **Migration path** | Earliest removal |
|---|---|---|---|
| Sampling | 2026-07-28 | **Integrate directly with LLM provider APIs** | First revision on/after **2027-07-28** |

つまり:
- `Sample` resolver は spec が意図する未来形では**ない** —— Python SDK が deprecation 期間中に sampling を era-portable にする**移行措置**にすぎない
- spec 自身が sampling を「新規実装は採用するな・既存実装は migrate せよ」とし、公式の migrate 先は **LLM provider API 直接統合** —— mumei-agent の OpenAI-compatible provider path は**既にその形**
- resolver への移行は「除去予定の機能へ向かう投資」になる——future-proof どころか逆方向

## アーキテクチャ適合性の分析 (仮に resolver を採るとしても破綻)

mcp 2.x resolver モデルの機構 (resolve.py 精読):
- tool parameter を `Annotated[T, Resolve(fn)]` で宣言、framework が tool body **実行前**に resolve
- resolver body は 1 回の実行で marker を最大 1 つ返せる —— 反復は static DAG の chain でのみ表現
- 2026-era では InputRequiredResult + client retry round で駆動し、resolver/tool body は毎 round 最初から再実行される (replay)

mumei-agent の使用実態:
- `fix_strategy.py:159` — `for iteration in range(1, max_iterations+1)` (max 10): sample → verify → error feedback → sample の**データ依存反復**
- mcp_server.py で 21 箇所が `_llm_client_for_context`/`_llm_provider_for_context` 経由 —— LLM 呼出は tool body 内の agentic logic に深く埋め込まれ、**one-shot upfront sampling は 1 件もない**

根本的ミスマッチ:
1. データ依存反復 (回数が結果次第) は static DAG では表現不能
2. replay 駆動に無理やり載せると heal loop が毎 round 最初から再実行 → O(n²) コスト + ファイル書込み等の副作用が replay 非対応
3. 仮に実現しても投向先は 2027-07-28 以降に除去適格の機能

## 推奨設計 (真正の future-proof 化)

**resolver 移行は行わず、spec の公式 path に沿って現行構造を正式化する:**

1. **OpenAI-compatible provider を正式な primary path と明文化** (現状は fallback 扱いだが実質それが spec 準拠形)
2. **MCP sampling は legacy-only capability として位置付け直し**:
   - pre-2026 client 接続時のみ有効なボーナス経路
   - 2026-era 接続では NoBackChannelError を例外駆動で catch する現行方式から、**接続時点で protocol version を見て sampling を試行しない** proactive skip へ (noise 削減・挙動の明確化)
   - deprecation timeline (removal eligible 2027-07-28) を docs に明記
3. **実装スコープは小さい**: protocol version detection + skip logic + docs 更新のみ。既存の fallback 設計が既に正しい形をしている

## 判断要求

親の前提 (「Sample resolver 形への移行で spec 準拠の未来 proof 化」) は、resolver が spec の意図する移行先であるという推定に基づくが、normative record はこれを否定する。**resolver 移行は実施せず、上記推奨設計 (legacy-only 位置付け + proactive skip + 文書化) で進めてよいか**確認を仰ぎたい。もし resolver の transition 価値 (deprecation 期間中に 2026-era client でも sampling を生かす) を重視する判断もあり得るが、その場合でも表現可能なのは one-shot use のみで、mumei-agent には該当箇所がない (全て反復) ことを踏まえる必要がある。
