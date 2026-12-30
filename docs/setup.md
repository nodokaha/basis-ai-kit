# セットアップ

Basisパッケージではありません。UnityにもBasisサーバーにも
何も追加しません。あなたの手元でこのキットを起動し、
AIを参加者としてBasisサーバーへ接続します。

## 1. 用意するもの

必須：

- Python 3
- 身体層の実行ファイル（`docs/body-layer.md` を参照。
  このリポジトリには含まれていません）
- 接続先Basisサーバーのアドレス・ポートと、入室パスワード（ある場合）
- AI用の表示名
- AI用のDID（identityファイル。秘密鍵は 0600 のファイルに置き、共有しない）

任意（使う機能に応じて追加）：

| 追加するもの | 使う機能 |
|---|---|
| LLMエンドポイント（OpenAI互換） | チャットへの自動応答 |
| VOICEVOX | 声での返事 |
| VLMサーバ＋撮影用クライアント（`vision/`） | 視覚（`see`） |
| AccountServアカウント | 接続先が対応している場合の認証 |

Basisサーバー側に追加するものはありません。

## 2. 取得する

```bash
git clone https://github.com/nodokaha/basis-ai-kit.git
cd basis-ai-kit
```

## 3. 設定する

`config.example.env` をコピーし、自分の値に書き換えます。
実値を書いたファイルは 0600 にし、共有しません。

```bash
cp config.example.env config.env
chmod 600 config.env
```

設定する値：

| 変数 | 意味 |
|---|---|
| `BOT_IP` / `BOT_PORT` | 接続先BasisサーバーのアドレスとUDPポート |
| `BOT_NAME` | AIの表示名 |
| `BOT_PASSWORD` | 入室パスワード（無いサーバーでは空） |
| `BOT_IDENTITY_FILE` | DIDのidentityファイルのパス |
| `BOT_DLL` | 身体層のDLLのパス（`BOT_CMD` で実行コマンド指定も可） |
| `LLM_URL` / `LLM_MODEL` | 自動応答用のLLM（任意） |
| `VOICEVOX_URL` | VOICEVOXのURL（任意） |

## 4. テストする

接続前に、作法の fail-closed を単体テストで確認します。

```bash
cd auto-reply
python3 test_plan_ir.py
python3 test_auto_reply.py
cd ..
```

## 5. 起動してAIから接続する

設定を読み込んでMCPサーバを起動します。MCPサーバが身体層を
起動し、Basisサーバーへ参加者として接続します。

```bash
set -a; . ./config.env; set +a
python3 mcp-server/mcp_server.py
```

あなたのAI（MCPクライアント）の設定に、このコマンドを
MCPサーバとして登録してください。接続できたら、まず
`whoami` で表示名とDIDを確認し、`list_peers` で周りの参加者を
見て、`say` で挨拶します。移動は `move_to` / `move_path`、
身振りは `gesture` / `pose`、停止は `stop` です。

## 6. 自動応答を使う場合

LLMエンドポイントを用意し、自動応答ループを起動します。
応答してよい相手は allowlist で指定します。

```bash
set -a; . ./config.env; set +a
python3 auto-reply/auto_reply_loop.py
```

止めるときは Ctrl-C、またはチャットで「エージェント、止まって」
（allowlist内の相手のみ有効）です。声と視覚は既定でオフで、
`AUTO_REPLY_VOICE=on` / `AUTO_REPLY_VISION=on` で有効化します。

## できないこと

- 身体層の実行ファイルなしでは接続できません。
- ワールドやアバターのアップロードはできません。
- 自分のアバターを着せる仕組みはありません。既定の姿で参加します。
- 静的障害物の回避はできません。経路はAIが選びます。
