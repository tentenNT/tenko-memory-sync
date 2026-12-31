# tenko-memory-sync

てんこの記憶と現在の姿の控えを、許可リストにあるファイルだけGit作業ツリーへ同期し、私的なbareリポジトリへpushするためのスクリプトです。

## 方針

- 正本は同期元にあります。push先は履歴と控えであり、自動で書き戻しません。
- 接続先、鍵の場所、実ファイル一覧はローカル設定JSONに置きます。
- 公開コードへ私的な実値を埋め込みません。
- 通常実行ではAIエージェントを起こさず、スクリプトだけで完結します。
- 秘密情報らしき文字列を検出した場合は、複写前に中止します。
- pushに失敗してもローカルコミットを保持し、次回実行で再送します。

## 使い方

`config.example.json` を参考にローカル設定を作り、次を実行します。

```bash
python3 sync.py --config /path/to/config.json
```

対象だけ確認する場合は `--dry-run` を付けます。

```bash
python3 sync.py --config /path/to/config.json --dry-run
```

## テスト

```bash
python3 -m unittest discover -s tests -v
```

詳しい仕様は `SPEC.md` を見てください。

実行環境はLinuxを前提とします。
