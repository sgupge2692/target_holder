# 店内 PC / 自宅サーバーでの常設運用ガイド

ドメイン・証明書なしで、LAN 内の PC 1 台に常設する構成。
その PC で Docker Compose を起動しておけば、日次パイプライン（株価取得 → 学習 → 予測 → メール配信）も自動で回る。

- アクセス: 店内のブラウザから `http://<このPCのIP>/`（http・443 不使用）
- 外部公開はしない前提。独自ドメイン + https にしたい場合は `docs/deploy_vps.md` の本番構成を使う

## 0. 前提条件

| 項目 | 内容 |
|---|---|
| PC | メモリ 8GB 以上推奨（db + redis + backend + frontend + ml を常駐させる） |
| OS | Windows 10/11（WSL2）、macOS、Linux いずれでも可 |
| Docker | Docker Desktop（起動時に自動開始を ON にしておく） |
| ネットワーク | 常時インターネット接続が必須（J-Quants / OpenAI / 初回イメージ取得）。完全オフラインでは動かない |
| 電源 | 営業日 17:35（J-Quants 公開後）〜 21:15（メール配信後）は電源 ON にしておく |

## 1. Docker Desktop をインストール

1. https://www.docker.com/products/docker-desktop/ からインストール
2. 設定 →「Start Docker Desktop when you sign in」を ON
3. （Windows のみ）WSL2 を有効化する指示に従う

## 2. コードを置く

```bash
git clone https://github.com/sgupge2692/target_holder.git kabumi
cd kabumi
```

git が無い PC なら zip で展開してもよい。

## 3. `.env` を作る

```bash
cp .env.example .env
```

最低限設定する値（`.env.example` のコメントも参照）:

| 変数 | 値 |
|---|---|
| `DB_USER` / `DB_PASSWORD` / `DB_NAME` | 好きな値（例: `stock` / 強いパスワード / `stockdb`） |
| `JWT_SECRET` | `python -c "import secrets; print(secrets.token_hex(32))"` で生成 |
| `OPENAI_API_KEY` | AI サマリー生成に必要 |
| `JQUANTS_API_KEY` | J-Quants の API キー（ダッシュボード「設定 » APIキー」で発行。株価データ取得） |
| `JQUANTS_LAG_DAYS` | Free プランなら `84`（直近 12 週間は取れない）。有料プランなら `0` |
| `FRONTEND_URL` | `http://<このPCのIP>`（メール内リンク等に使われる） |
| `CORS_ORIGINS` | `http://<このPCのIP>` |
| `NEXT_PUBLIC_SITE_URL` | `http://<このPCのIP>` |
| `METRICS_TOKEN` | ランダム文字列（ENV=production だと未設定で起動エラーになる） |
| `SMTP_*` または `SENDGRID_API_KEY` | 日次メールを送るなら必須 |
| `STRIPE_*` | 課金機能を使わないなら空で OK（webhook に公開 URL が要るため店内では課金は動かさない） |

### J-Quants の API キー発行（V2）

1. https://application.jpx-jquants.com/ でアカウントを作成し、サインインする
2. ダッシュボードの「設定 » APIキー」で APIキーを発行する
3. `.env` の `JQUANTS_API_KEY` に貼る（前後の空白や改行は入れない）

V1 のメールアドレス・パスワード認証（`token/auth_user` など）は廃止されている。Free プランでは「12 週前〜2 年 12 週前」のデータだけ取得できる（[データ格納期間](https://jpx-jquants.com/spec/data-spec)）。レート制限は Free が 5 回/分。

`<このPCのIP>` は PC の固定 LAN IP（例: `192.168.1.50`）。ルーターで DHCP 固定割り当てにしておくと IP が変わらなくて安心。

## 4. 起動 + 初回セットアップ

```bash
make local-init    # 起動 + マイグレーション + 2年分の株価取得 + フル学習 + 予測
```

（Windows で make が無い場合）:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.local.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.local.yml exec backend alembic upgrade head
docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.local.yml exec ml python pipeline/fetch_data.py --days 730
docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.local.yml exec ml python pipeline/collect_news.py
docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.local.yml exec ml python pipeline/feature_engineering.py
docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.local.yml exec ml python pipeline/train.py --mode full
docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.local.yml exec ml python pipeline/predict.py
```

初回学習は数分〜十数分かかる。完了したら `http://<このPCのIP>/` をブラウザで開く。

## 5. 日次の自動実行（何もしなくてよい）

コンテナ内のスケジューラ（JST 固定）が以下を毎日自動実行する:

| 時刻 (JST) | 内容 | 定義場所 |
|---|---|---|
| 営業日 17:35 | 株価取得 → ニュース収集 → 逐次学習 → 予測 → 実績記録 | `ml/schedule.txt` |
| 営業日 21:00 | 同上（17:35 台が失敗/電源OFFだったときの保険。予測済みなら自動スキップ） | `ml/schedule.txt` |
| 土 10:00 | 全データ取得 + フル再学習 | `ml/schedule.txt` |
| 営業日 21:15 | 日次メール配信（当日のシグナルのみ。前日分は送らない） | `scripts/schedule.backend.txt` |
| 営業日 21:25 | X 投稿 | `scripts/schedule.backend.txt` |

- PC が電源 ON で Docker Desktop が起動していれば、いつ起動した日でも継続して動く
- スケジュールを変えたいときは上記 2 ファイルを編集して `make local-up`（再作成で反映）

## 6. 動作確認 / 運用メモ

```bash
make local-logs                                  # 全体ログ
docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.local.yml logs -f ml   # パイプラインの進行
docker compose -f ... -f ... exec ml python pipeline/run_daily.py --dry-run   # 実行予定の確認
docker compose -f ... -f ... exec ml python pipeline/run_daily.py            # 手動で日次パイプライン実行
docker compose -f ... -f ... exec backend python /scripts/send_daily_signals.py --dry-run   # メール配信のテスト（送信しない）
```

- PC の再起動後は Docker Desktop が自動起動し、`restart: unless-stopped` でコンテナも自動復帰する
- ポート 80 が他ソフト（Skype 旧版、IIS など）と衝突する場合は `docker-compose.local.yml` の nginx の ports を `8080:80` に変えて `http://<IP>:8080/` で運用する
- データが空の状態から始めたい（デモ用）場合は `scripts/demo_data.py` もある
- 災害対策として `db_data` ボリュームのバックアップ（`docker compose exec db pg_dump ...`）を週 1 回別媒体に保存しておくと安心

## 7. よくある質問

**Q. クラウドの Render/Vercel デプロイと併用できる？**
A. 別のデータベースを持つ別環境になる（店内 PC はローカル DB にデータを溜める）。アカウントも共通ではない。

**Q. 電源を切った日があるとどうなる？**
A. その日のパイプラインは実行されない。翌営業日の 17:35 / 21:00 で再開する。メールも当日シグナルのみ送る設計（`SIGNAL_MAX_AGE_DAYS=0`）なので、古いシグナルが誤送信されることはない。

**Q. 途中までデータを取得済みの環境を持ち込みたい**
A. `db_data` ボリュームを丸ごとコピーするか、開発 PC で `pg_dump` → 店 PC でリストアする。
