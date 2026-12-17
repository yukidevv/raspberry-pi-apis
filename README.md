# Raspberry Pi APIs — セットアップ手順

自宅の Raspberry Pi で動かす、Muse 専用の小規模 API サーバ。サーバ
本体は Python 3 標準ライブラリのみで、入口の `subtitle_api.py` と
config / subtitles / youtube / fx / garmin / wol / monitor の
各モジュールからなる。字幕の取得には
yt-dlp を使う。単一目的のエンドポイントを同じポートに同居させる
構成で、各エンドポイントは自分の仕事しかしない。字幕取得は YouTube の
動画 URL だけを受け付け、字幕テキストを整形して JSON で返す。FxEmbed
中継は読み取り専用で、中継先は固定したパスの形状だけに限る。ファイル
参照のエンドポイントは持たない。

## 構成（venv）

可搬性を重視し、実行環境は venv に閉じる。サーバの実行も yt-dlp も
venv 側でまかない、ホストの Python は venv を作る初回だけ使う。
サーバ本体は標準ライブラリのみで、追加パッケージは yt-dlp だけ。
Raspberry Pi OS（Debian 系）は PEP 668 でシステムへの pip install が
制限されている点でも、この形が無難。

```
/srv/app/raspberry-pi-apis/
├── subtitle_api.py    （入口: 起動とルーティング）
├── config.py          （.env 読み込みと共通設定）
├── subtitles.py       （字幕取得）
├── youtube.py         （YouTube メタデータ取得）
├── fx.py              （FxEmbed 中継）
├── garmin.py          （Garmin 中継）
├── wol.py             （Wake-on-LAN 送信）
├── monitor.py         （外形監視。MONITOR_URLS 設定時のみ動作）
├── systemd/           （常駐化用の unit）
├── .env               （任意の設定。repo には入れない）
├── cookies.txt        （必要な場合のみ）
└── .venv/             （実行用の Python と yt-dlp）
```

## Pi でのセットアップ

1. 8つの `.py` ファイルと `systemd/` を Pi の
   `/srv/app/raspberry-pi-apis/` に置く
   （モジュール同士が import するため、同じフォルダに揃える）。
2. venv を作って yt-dlp を入れる:

   ```
   cd /srv/app/raspberry-pi-apis
   python3 -m venv .venv
   .venv/bin/pip install -U yt-dlp
   ```

   yt-dlp の更新は `.venv/bin/pip install -U yt-dlp` を再実行するだけ。
3. 設定が必要な場合は `.env` に書く（スクリプトと同じフォルダに
   置くと起動時に自動で読まれる）。待ち受けホストやポートを変える
   場合のみで、必須の設定はない:

   ```
   # .env の中身（例）
   SUBTITLE_API_PORT=8787
   # 外形監視を使う場合のみ（カンマ区切り）。未設定なら監視は動かない
   MONITOR_URLS=https://example.com/,https://example.com/feed
   MONITOR_INTERVAL=300
   ```

   環境変数で直接渡してもよく、その場合は環境変数が優先される。
4. venv の Python でサーバを起動する:

   ```
   .venv/bin/python subtitle_api.py
   ```

   yt-dlp は、起動した Python と同じ venv 内のものが自動で使われる
   （別の場所の yt-dlp を使いたい場合だけ `YTDLP_BIN` で明示する）。
   ポートは既定 8787（`SUBTITLE_API_PORT` で変更可）。
   Apache からは host.docker.internal 経由で届くため、待ち受けは
   既定（0.0.0.0）のままにする。127.0.0.1 に絞るとコンテナから
   届かなくなる。
5. 字幕のダウンロードが bot チェックで失敗する場合は、ログイン済みの
   YouTube セッションから cookies.txt をエクスポートして、スクリプトと
   同じフォルダに置く。自動で使われる。

## 常駐化（systemd）

手動起動の代わりに、systemd のシステムサービスとして常駐させる。
Pi の再起動後に自動で上がり、異常終了時は自動で再起動する。
unit ファイルは repo の `systemd/` に置き、配置先ではコピーせず
`systemctl link` でリンクして使う（unit の内容を変えたら
`daemon-reload` が必要）。設定はアプリと同じフォルダの `.env` から
アプリ自身が読むため、unit 側に値は持たない。

1. 有効化して起動する:

   ```
   sudo systemctl link /srv/app/raspberry-pi-apis/systemd/raspberry-pi-apis.service
   sudo systemctl enable --now raspberry-pi-apis
   ```

2. 確認する:

   ```
   systemctl status raspberry-pi-apis
   curl http://127.0.0.1:8787/health
   journalctl -u raspberry-pi-apis -f   # ログを見る場合
   ```

3. 停止・無効化する:

   ```
   sudo systemctl disable --now raspberry-pi-apis
   ```

## エンドポイント

アプリレベルの認証はない。到達制御は Tailscale（参加できる端末の
制限）と、玄関の Apache の `Require` で行う前提の設計。

- `GET /health` — `{"ok": true}` を返す。
- `GET /subtitles?url=<YouTube URL>&langs=<言語コード>` — 字幕取得。
- `GET /youtube/videos?url=<チャンネル／プレイリスト URL>&limit=50&tab=videos`
  — yt-dlp の `--flat-playlist` による軽い動画一覧。動画 ID、
  タイトル、正規 URL、長さ、取得できる場合の投稿日・タイムスタンプ、
  チャンネル、再生数、ライブ状態などを返す。`limit` は既定 50、
  1〜500。チャンネル URL の既定は通常動画の `videos` タブで、
  `tab=streams` または `tab=shorts` を指定すると配信／Shorts に
  切り替わる。URL 自体にタブが付いていればそれを使い、`tab` 引数が
  あればそちらを優先する。プレイリスト URL に `tab` は指定できない。
  一覧取得では説明文や字幕有無まで各動画を個別に調べないため、
  投稿日などが欠ける場合がある。
- `GET /youtube/video?url=<YouTube 動画 URL>` — 動画 1 本の詳細。
  説明文、投稿日、長さ、チャンネル、チャプター、ライブ状態、手動字幕と
  自動字幕の言語一覧などを返す。動画本体、巨大な `formats`、
  サムネイル全件、コメントは返さない。
  YouTube メタデータの入力は、YouTube の固定した URL 形状だけを
  受け付け、検証済みの ID や名前から正規 URL を組み立て直して
  yt-dlp に渡す。任意の yt-dlp オプションは渡せない。
- `GET /x/status/<ツイートID>` — FxEmbed の単一ポスト取得を中継。
- `GET /x/profile/<ハンドル>/statuses` — FxEmbed のアカウント
  タイムライン取得を中継。
- `GET /x/search?q=<検索語>` — FxEmbed のキーワード検索を中継。
- `GET /monitor` — 外形監視のスナップショットを返す（RELAY_TOKEN
  認証が必要）。監視対象は環境変数 `MONITOR_URLS`（カンマ区切り）で
  指定し、`MONITOR_INTERVAL` 秒（既定 300）おきに各 URL へ GET して
  {ok, status, ms, checked_at, down_since} をメモリに保持する。
  `MONITOR_URLS` が未設定の環境では監視スレッド自体が起動せず、
  対象ゼロのスナップショットを返す。現在は Altare 上の複製でのみ
  有効化しており、Pi 本体では使っていない。
- `GET /garmin/health` — Garmin 中継の死活と、キーが設定済みか
  （`key_configured`）を返す。
- `GET /garmin/token-check` — Garmin Personal API キーの交換を
  実際に試し、成功で `{"ok": true}` を返す。
- `GET /garmin/activities?start=&end=&limit=` — アクティビティ
  検索を中継（既定は直近 7 日・20 件、limit は最大 100）。
- `GET /garmin/activity/<ID>` — アクティビティ詳細を中継。
- `GET /garmin/sleep?date=` — その日に終わった夜の睡眠を中継。
- `GET /garmin/hrv?date=` — HRV を中継。
- `GET /garmin/daily-summary?date=` — 1 日のサマリを中継。
- `GET /garmin/body-battery?start=&end=` — Body Battery を中継
  （最大 31 日）。
  Garmin のキーは `.env` の `GARMIN_PERSONAL_API_KEY` で渡す
  （`.env` は gitignore 済みで、リポジトリには入らない）。キーは
  中継内部で JWT へ交換され、メモリにだけ保持される。
- `POST /wol` — 登録済み機器へ Wake-on-LAN のマジックパケットを
  送る。Apache は Docker コンテナ内で動いており、コンテナ内から
  出した UDP ブロードキャストは自宅 LAN へ届かないため、送信だけを
  ホスト側で動くこのアプリが担う。Apache 経由では `POST /api/wol`。
  リクエストは機器名だけの JSON で、任意の MAC アドレスは指定
  できない（`mac` キーがあれば 400、未登録の機器は 404、設定が
  なければ 503）。成功応答はパケットを送信できたことだけを表し、
  機器が実際に起動したかまでは確認しない。

  ```
  curl -X POST -H 'Content-Type: application/json' \
      -d '{"device":"example"}' http://127.0.0.1:8787/wol
  ```

  機器の登録は `.env` で行う（実在の MAC や LAN の詳細は
  リポジトリに入れない）。`WOL_DEVICES` は「機器名=MAC」を
  カンマ区切りで並べ、`WOL_BROADCAST` は自宅 LAN の
  ブロードキャストアドレス（送信先のインターフェースを間違えない
  よう必須）、`WOL_PORT` は省略時 9:

  ```
  # .env の中身（ダミーの例）
  WOL_DEVICES=example=AA:BB:CC:DD:EE:FF
  WOL_BROADCAST=192.168.0.255
  WOL_PORT=9
  ```

  Pi への反映は、`.env` に上記を書いてから:

  ```
  cd /srv/app/raspberry-pi-apis
  git pull
  sudo systemctl restart raspberry-pi-apis
  ```

## 接続ルート

Muse からこの API への経路は Tailscale に決まった（2026-11-14
運用開始）。Pi の Apache を玄関として `/api/` 配下をこのサーバへ
プロキシし、到達できるのは tailnet 参加端末からのみ。公開側の
`/api/` は閉じている。

## VM での検証結果（2026-11-12）

- `GET /health` → 200 `{"ok": true}`
- トークンなし・誤ったトークン → 401
- トークン＋YouTube 以外の URL → 400
- 実際の字幕取得は VM からは未検証（YouTube が 429 を返すためで、
  それこそが Pi の自宅回線で動かす理由）
