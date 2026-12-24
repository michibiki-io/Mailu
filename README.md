# Mailu fork / Mailu フォーク

## Table of Contents / 目次

- [English](#english)
  - [Overview](#overview)
  - [Fork images](#fork-images)
  - [OpenID Connect](#openid-connect)
  - [Web UI paths](#web-ui-paths)
  - [Mailbox identity for forwarding](#mailbox-identity-for-forwarding)
  - [Forms and shared workload Submission](#forms-and-shared-workload-submission)
  - [Contributing](#contributing)
- [日本語](#日本語)
  - [概要](#概要)
  - [フォークのイメージ](#フォークのイメージ)
  - [OpenID Connect の設定](#openid-connect-の設定)
  - [Web UI の公開パス](#web-ui-の公開パス)
  - [メールボックスのアドレスを使った転送](#メールボックスのアドレスを使った転送)
  - [Forms とワークロード向けの共有 Submission](#forms-とワークロード向けの共有-submission)
  - [コントリビューション](#コントリビューション)

## English

### Overview

<img src="docs/assets/logomark.png" alt="Mailu" height="200">

Mailu is a full-featured mail server distributed as Docker images. This fork adds OpenID Connect (OIDC) login, Web UI deployment under a shared URL path, mailbox-identity forwarding, Forms for static sites, and shared Submission for internal workloads.

- Mailu supports SMTP, Submission, IMAP, and client autoconfiguration.
- Mailbox features include aliases, domain aliases, custom routing, full-text attachment search, auto-reply, forwarding, account fetching, and ManageSieve.
- Users can access mail through Roundcube or SnappyMail. The administration interface supports global and delegated administrators, announcements, and quotas.
- Security and antispam features include TLS, Let's Encrypt, DANE, MTA-STS, DKIM, SPF, DMARC, greylisting, spam learning, antivirus, attachment filtering, and [Snuffleupagus](https://github.com/jvoisin/snuffleupagus/).

![Mailu domain administration](docs/assets/screenshots/domains.png)

Visit the [Mailu website and documentation](https://mailu.io), try the [demo](https://mailu.io/master/demo.html), or join the [Matrix room](https://matrix.to/#/#mailu:tedomum.net).

### Fork images

Use the same fork tag for front, Admin, Webmail and Postfix. If you deploy Forms, use that tag for Forms too. For all other Mailu images, including Dovecot and Fetchmail, use the corresponding upstream tag. Follow the [release notes for your tag](https://github.com/michibiki-io/Mailu/releases) for image overrides.

For example, the published release [2024.06.80-r2](https://github.com/michibiki-io/Mailu/releases/tag/2024.06.80-r2) includes all five images and is based on upstream Mailu `2024.06.80`. With the official Helm chart, set `mailuVersion: "2024.06.80"` and override the fork images with tag `2024.06.80-r2`.

| Service | Fork image |
| --- | --- |
| front | `ghcr.io/michibiki-io/mailu-nginx` |
| admin | `ghcr.io/michibiki-io/mailu-admin` |
| webmail | `ghcr.io/michibiki-io/mailu-webmail` |
| Postfix | `ghcr.io/michibiki-io/mailu-postfix` |
| Forms | `ghcr.io/michibiki-io/mailu-forms` |

The set of published images depends on the fork release.

| Fork release | Images published |
| --- | --- |
| Through `2024.06.79-r5` | 3 — front, Admin and Webmail |
| `2024.06.79-r6` through `2024.06.80-r1` | 4 — adds Postfix |
| From `2024.06.80-r2` | 5 — adds Forms |

When using upstream `2024.06.82` with Fetchmail STARTTLS accounts, mount the fork's [executable fetchmail.py](https://github.com/michibiki-io/Mailu/blob/52abfd980329958966be31e5077dafba8cca1462/optional/fetchmail/fetchmail.py) at `/fetchmail.py` to retain certificate hostname verification. This link is pinned to the revision for `2024.06.82`. In Compose, bind-mount the file read-only. With Helm chart 2.8.0, create a ConfigMap with the `fetchmail.py` key, mount it through `fetchmail.extraVolumes` with mode `0555`, and use `fetchmail.extraVolumeMounts` with `subPath: fetchmail.py` and `readOnly: true`. Recreate the Fetchmail container or Pod after updating the file.

Starting with upstream Mailu 2024.06.77, Dovecot disables Sieve's `editheader` extension and the default filter no longer rewrites `Delivered-To`. If you use custom Sieve rules with `addheader` or `deleteheader`, update those rules before upgrading.

### OpenID Connect

OIDC login and local passwords can coexist on the same Mailu account. With OIDC enabled, the login page offers an additional sign-in button. Configure the admin container with a confidential OIDC client and the provider's issuer URL. PyOIDC appends `/.well-known/openid-configuration`. Use the public hostname, with a port if needed, in `OIDC_REDIRECT_HOST`.

```dotenv
OIDC_ENABLED=true
OIDC_CLIENT_ID=mailu
OIDC_CLIENT_SECRET=<client secret>
OIDC_PROVIDER_INFO_URL=https://keycloak.example.com/realms/mailu
OIDC_BUTTON_NAME=Keycloak
OIDC_REDIRECT_HOST=mail.example.org
```

Register the exact HTTPS callback URI at the identity provider.

| Deployment | Callback URI |
| --- | --- |
| Root | `https://mail.example.org/sso/login/oidc` |
| `WEB_BASE_PATH=/mailu` | `https://mail.example.org/mailu/sso/login/oidc` |

The provider must support the authorization code flow, signed ID tokens, UserInfo, and token introspection. Discovery must advertise `introspection_endpoint`. See the [OIDC configuration and provider requirements](docs/oidc.rst).

### Web UI paths

Leave `WEB_BASE_PATH` unset or empty for a root deployment. To publish the Web UI under `/mailu`, set `WEB_BASE_PATH=/mailu` on front, admin, and the enabled webmail. With the default Web UI paths, admin is available at `/mailu/admin` and webmail at `/mailu/webmail/`. Autoconfiguration and WebDAV endpoints retain their root-level paths. See the [subpath deployment guide](docs/web-subpath.rst).

### Mailbox identity for forwarding

If your relay requires an approved sender, you can use the forwarding mailbox's canonical address for both the envelope sender and the `From` header on external automatic forwards. This mode is off by default.

Deploy matching fork images for Admin and Postfix and have your relay approve each forwarding mailbox's canonical address. Configure `RELAYHOST` before setting `FORWARD_AS_MAILBOX=true`. Without a relay host, Mailu defers these forwards. See the [mailbox forwarding guide](docs/mailbox-forwarding.rst).

### Forms and shared workload Submission

Forms and workload Submission are both off by default. Enable each separately.

- Set `FORMS_ENABLED=true` on front, Admin and Forms to accept inquiries from static sites. Forms validates input and delivers to the recipients you configure. Route public Forms requests through a gateway for IP-based rate limits and any required authentication. Allow web traffic to front only from the gateway. Reuse an `Idempotency-Key` when retrying the same submission to avoid duplicate delivery.
- Set `WORKLOAD_SUBMISSION_ENABLED=true` on Admin and Postfix to allow internal workloads to submit mail. Pass the same setting to Forms if deployed. Forms needs Submission to send mail. Other workloads can use Submission without Forms.

Keep Postfix TCP port `10028` internal. Clients must use STARTTLS and verify the server certificate chain and hostname. Both the envelope sender and the single visible `From` address must use domains managed by Mailu. Recipients may be internal or external.

The default `WORKLOAD_SUBMISSION_MODE=tunnel` keeps the Postfix listener on loopback and uses mutual TLS between a Ghostunnel sender and a stunnel receiver. Ghostunnel requires an exact DNS SAN match through `--verify-dns`. SMTP still requires STARTTLS inside the tunnel. Use `direct` only on Kubernetes with verified, externally managed workload admission.

See the [Forms deployment guide](docs/forms.rst) for Compose examples and sidecar examples for the official Helm chart.

### Contributing

Mailu is free and open-source software and welcomes suggestions and contributions. Mailu's code, Dockerfiles, and configuration are distributed under the [MIT license](LICENSE.md). See the [contribution guide](CONTRIBUTING.md).

## 日本語

### 概要

<img src="docs/assets/logomark.png" alt="Mailu" height="200">

Mailu は、Docker イメージで提供するメールサーバーです。
このフォークでは OpenID Connect（OIDC）でログインでき、Web UI を共通のサブパスで公開できます。メールボックスのアドレスを使った転送、静的サイト向けの Forms、内部ワークロード向けの共有 Submission にも対応しています。

- メールプロトコルと設定。SMTP、Submission、IMAP、メールクライアントの自動設定。
- メールボックス機能。エイリアス、ドメインエイリアス、カスタムルーティング、添付ファイルの全文検索、自動返信、転送、外部アカウントからのメール取得、ManageSieve。
- Web インターフェース。Roundcube または SnappyMail と、全体管理者、ドメインごとの権限委譲、告知、容量制限に対応する管理画面。
- セキュリティと迷惑メール対策。TLS、Let's Encrypt、DANE、MTA-STS、DKIM、SPF、DMARC、グレーリスティング、迷惑メールの学習、ウイルス検査、添付ファイルのフィルタリング、[Snuffleupagus](https://github.com/jvoisin/snuffleupagus/)。

![Mailu のドメイン管理画面](docs/assets/screenshots/domains.png)

[Mailu の公式サイトとドキュメント](https://mailu.io)、[デモ](https://mailu.io/master/demo.html)、[Matrix ルーム](https://matrix.to/#/#mailu:tedomum.net)を利用できます。

### フォークのイメージ

front、Admin、Webmail、Postfix には、フォークの同じタグを指定します。Forms を導入する場合も同じタグを使います。
Dovecot や Fetchmail など、ほかの Mailu イメージには対応する上流のタグを指定します。
イメージの上書き方法は、[使用するタグのリリースノート](https://github.com/michibiki-io/Mailu/releases)で確認してください。

たとえば、公開済みの [2024.06.80-r2](https://github.com/michibiki-io/Mailu/releases/tag/2024.06.80-r2) は、上流 Mailu `2024.06.80` をベースにしたリリースで、5 つのイメージをすべて含みます。
公式 Helm チャートでは `mailuVersion: "2024.06.80"` を設定し、フォークのイメージにはタグ `2024.06.80-r2` を指定して上書きします。

| サービス | フォークのイメージ |
| --- | --- |
| front | `ghcr.io/michibiki-io/mailu-nginx` |
| admin | `ghcr.io/michibiki-io/mailu-admin` |
| webmail | `ghcr.io/michibiki-io/mailu-webmail` |
| Postfix | `ghcr.io/michibiki-io/mailu-postfix` |
| Forms | `ghcr.io/michibiki-io/mailu-forms` |

公開するイメージの構成は、フォークのリリースによって異なります。

| フォークのリリース | 公開イメージ |
| --- | --- |
| `2024.06.79-r5` まで | 3 種類（front、Admin、Webmail） |
| `2024.06.79-r6` から `2024.06.80-r1` まで | 4 種類（Postfix を追加） |
| `2024.06.80-r2` 以降 | 5 種類（Forms を追加） |

上流 `2024.06.82` で Fetchmail の STARTTLS を使う場合は、証明書のホスト名検証を維持するため、フォークの[実行可能な fetchmail.py](https://github.com/michibiki-io/Mailu/blob/52abfd980329958966be31e5077dafba8cca1462/optional/fetchmail/fetchmail.py) を `/fetchmail.py` にマウントします。リンク先は `2024.06.82` に対応するリビジョンに固定しています。Compose では読み取り専用でバインドマウントします。Helm チャート 2.8.0 では `fetchmail.py` をキーとする ConfigMap を作り、`fetchmail.extraVolumes` でモード `0555` を指定します。`fetchmail.extraVolumeMounts` では `subPath: fetchmail.py` と `readOnly: true` を指定します。ファイルを更新した後は、Fetchmail コンテナまたは Pod を再作成します。

上流 Mailu 2024.06.77 以降では、Dovecot の Sieve 拡張 `editheader` が無効になり、既定のフィルターは `Delivered-To` を書き換えません。カスタムルールで `addheader` や `deleteheader` を使っている場合は、更新前にルールを見直してください。

### OpenID Connect の設定

同じ Mailu アカウントで、OIDC とローカルパスワードを併用できます。
OIDC を有効にすると、ログイン画面に OIDC 用のボタンが追加されます。
admin コンテナに、機密クライアントの情報と IdP の発行者（issuer）URL を設定します。
PyOIDC は発行者 URL に `/.well-known/openid-configuration` を追加します。
`OIDC_REDIRECT_HOST` には公開ホスト名を指定し、必要に応じてポート番号を付けます。

```dotenv
OIDC_ENABLED=true
OIDC_CLIENT_ID=mailu
OIDC_CLIENT_SECRET=<client secret>
OIDC_PROVIDER_INFO_URL=https://keycloak.example.com/realms/mailu
OIDC_BUTTON_NAME=Keycloak
OIDC_REDIRECT_HOST=mail.example.org
```

IdP に、構成に合った HTTPS コールバック URI を正確に登録します。

| 配備先 | コールバック URI |
| --- | --- |
| ルート | `https://mail.example.org/sso/login/oidc` |
| `WEB_BASE_PATH=/mailu` | `https://mail.example.org/mailu/sso/login/oidc` |

IdP には、認可コードフロー、署名付き ID トークン、UserInfo、トークンイントロスペクションが必要です。
ディスカバリー情報には `introspection_endpoint` が必要です。
詳細は [OIDC の設定と IdP の要件](docs/oidc.rst)を参照してください。

### Web UI の公開パス

ルートで公開する場合は、`WEB_BASE_PATH` を未設定または空にします。
`/mailu` 配下で公開する場合は、front、admin、有効な webmail に `WEB_BASE_PATH=/mailu` を設定します。
既定の設定では、管理画面は `/mailu/admin`、Web メールは `/mailu/webmail/` で利用できます。
メールクライアントの自動設定と WebDAV のエンドポイントは、引き続きルート直下の既存パスを使います。
詳細は[サブパスでの公開手順](docs/web-subpath.rst)を参照してください。

### メールボックスのアドレスを使った転送

SMTP リレーが承認済みの送信者を要求する場合、外部への自動転送時に、転送元メールボックスの正規アドレスをエンベロープ送信者と `From` ヘッダーの両方に使えます。既定では無効です。

Admin と Postfix には同じタグのフォークイメージを使い、転送元の各メールボックスの正規アドレスについてリレー側で承認を受けてください。
`RELAYHOST` を設定してから `FORWARD_AS_MAILBOX=true` を指定します。`RELAYHOST` が未設定の場合、Mailu は対象の転送を保留します。
詳細は[メールボックスの転送ガイド](docs/mailbox-forwarding.rst)を参照してください。

### Forms とワークロード向けの共有 Submission

Forms とワークロード向けの共有 Submission はどちらも既定では無効です。それぞれ個別に有効にします。

- 静的サイトからの問い合わせを受け付けるには、front、Admin、Forms に `FORMS_ENABLED=true` を設定します。Forms は入力を検証し、設定済みの宛先に配送します。公開する場合は Gateway で IP 別のレート制限や必要な認証を適用し、front の HTTP・HTTPS への接続を Gateway からだけ許可します。同じ投稿を再試行するときは、同じ `Idempotency-Key` を使って重複配送を防ぎます。
- 内部のワークロードからメールを送信するには、Admin と Postfix に `WORKLOAD_SUBMISSION_ENABLED=true` を設定します。Forms を導入する場合は Forms にも同じ値を設定します。Forms からのメール送信には Submission が必要です。ほかのワークロードは Forms を導入せずに Submission を利用できます。

Postfix の TCP ポート `10028` は内部専用です。クライアントは必ず STARTTLS を使い、サーバー証明書のチェーンとホスト名を検証してください。
エンベロープ送信者と `From` ヘッダーに指定する単一のアドレスには、いずれも Mailu が管理するドメインを使います。宛先には内部と外部のどちらも指定できます。

既定の `WORKLOAD_SUBMISSION_MODE=tunnel` では、Postfix の待受をループバックに限定し、送信側の Ghostunnel と受信側の stunnel の間で相互 TLS 認証を行います。
Ghostunnel は `--verify-dns` で受信側の証明書の DNS SAN が接続先名と完全に一致することを検証します。トンネル内の SMTP 通信にも STARTTLS が必要です。
`direct` は、ワークロードの接続を制御する外部ポリシーが機能することを確認済みの Kubernetes 環境で使用します。

Compose の構成例と公式 Helm チャートでのサイドカーの設定例は、[Forms の導入ガイド](docs/forms.rst)を参照してください。

### コントリビューション

Mailu は自由に使えるオープンソースソフトウェアです。提案やコントリビューションを歓迎します。
Mailu のコード、Dockerfile、設定ファイルは [MIT ライセンス](LICENSE.md)で配布しています。
参加方法は[コントリビューションガイド](CONTRIBUTING.md)を参照してください。
