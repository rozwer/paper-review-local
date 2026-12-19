# Paper Review

論文の PDF で気になる一文をなぞって、コメントを書きます。Claude Code や Codex に、引用箇所と前後の本文をまとめて渡せます。共著者には注釈付き PDF を 1 ファイル送れば、いつもの PDF ビューアで指摘を読んでもらえます。

**[ブラウザでデモを試す](https://rozwer.github.io/paper-review-desktop/)**　·　[Windows x64 をダウンロード](https://github.com/rozwer/paper-review-desktop/releases/latest/download/Paper-Review-Windows-x64.zip)　·　[Mac（Apple Silicon）をダウンロード](https://github.com/rozwer/paper-review-desktop/releases/latest/download/Paper-Review-macOS-arm64.zip) · [Python 版の起動方法](#始め方)

[English](#english) · [简体中文](#简体中文) · [繁體中文](#繁體中文)

[![論文の本文をなぞって指摘を投稿し、「AIに渡す」で依頼文をコピーする様子](walkthrough.gif)](https://rozwer.github.io/paper-review-desktop/)

## サンプル論文で試す

1. [「行間の広さと文章の読みやすさ」](https://rozwer.github.io/paper-review-desktop/)を開き、概要の「短い説明文」をなぞります。スマホでは先に「指摘」を押します。
2. 「何文字くらいの文章ですか？」と書いて「投稿」を押します。スマホでは「一覧」でコメントを確認できます。
3. 「AIに渡す」から依頼文をコピーすると、本文と今書いたコメントが一緒に入ります。普段使っている AI に貼り付けてみてください。

デモの変更は開いているタブに保存されます。「最初に戻す」で元の 3 件に戻せます。[注釈付きのサンプル PDF](https://rozwer.github.io/paper-review-desktop/reviewed.pdf) をアプリで開くと、同じ 3 件に返信できます。

このリポジトリは Python 版です。上の Windows・Mac 用 ZIP と操作動画は [デスクトップ版](https://github.com/rozwer/paper-review-desktop) です。どちらも同じ注釈付き PDF を開けます。

## 始め方

1. [ZIPをダウンロード](https://github.com/rozwer/paper-review-local/archive/refs/heads/main.zip)して展開します。
2. 展開したフォルダでターミナルを開き、[uv](https://docs.astral.sh/uv/getting-started/installation/) で起動します。

```sh
uv run review_server.py
```

初回は必要なライブラリを自動で取得します。ブラウザが開いたら「開く」から原稿を選びます。終了するときはターミナルで Ctrl+C を押します。

Python 3.10 以上を直接使う場合は、次の 2 行でも起動できます。Windows では `python3` を `py` に置き換えてください。

```sh
python3 -m pip install "pymupdf>=1.26,<2" "qrcode>=8,<9"
python3 review_server.py
```

旧版から更新する場合は、起動中のサーバーを止めて、同じフォルダに最新版の `review_server.py`、`review_inputs.py`、`review_tailscale.py`、`review_i18n.py`、`messages.json`、`LICENSE`、`README.md` を置き、再起動します。これまでの PDF と `.review` フォルダはそのまま使えます。

## コメントを書く・直す

初回は端末やブラウザの言語に合わせて表示します。上部の言語メニューで日本語、英語、中国語（簡体字・繁体字）を切り替えられます。AI への依頼文と PDF の注釈ラベルも切り替わり、原稿やコメントの本文はそのまま残ります。

![本文の選択とコメントの一覧](screenshot.png)

- **本文**は文字の上からドラッグして選びます。複数行を選ぶと、該当する文章がコメントに自動で引用されます。
- **図表**は余白からドラッグして囲みます。文字の上から枠を引きたいときは Shift を押しながらドラッグします。
- **一点だけ**を指すときは、その場所をクリックしてピンを置きます。

指摘を書いて「投稿」を押すと一覧に追加されます。投稿後はコメントや返信の「編集」から修正できます。「保存」または ⌘/Ctrl + Enter で確定し、Esc で取り消します。

## 良かった点を伝える・対応した指摘をまとめて解決する

「この一文で研究の狙いが伝わった」など、残してほしい箇所には投稿欄で「良い点」を付けられます。次の投稿ではチェックが外れます。後から「編集」で切り替えることもできます。「良い点」は未解決の件数に入らず、共有用 PDF には「すべてのコメント」を選んだときに入ります。

「一括解決」を押すと未解決の指摘が並びます。対応したものだけを選んで確定します。たとえば、下の画面では 3 件のうち 2 件を解決し、残りの 1 件は後で見直せます。

![一括解決で対応した2件だけを選んだ画面](batch.png)

## AIにレビューを渡す

アプリで「AIに渡す」→「依頼文をコピー」を押し、アプリを開いたまま、同じ PC の Claude Code や Codex に貼り付けます。依頼文には本文やコメントを読み出すためのローカル URL が入ります。

たとえば、サンプル PDF の指摘から修正案だけを見たいときは、依頼文の最後にこう書き添えます。

> 指摘 #3 について、表 1 の数値を使って概要の一文を書き直してください。変更前と変更後を並べてください。

元の「参加者は行間の異なる三つの条件で短い説明文を読み、内容に関する設問に答える。」は、たとえば次のように直せます。

> 参加者は、行の高さを 18 pt、21 pt、24 pt に設定した 3 条件で短い説明文を読み、内容に関する設問に答える。

実際に原稿を編集してもらうときは「修正した指摘だけ解決するよう依頼」にチェックを入れてからコピーし、編集するファイルと範囲を伝えます。

> `main.tex` の概要だけを修正してください。文章の難易度をどう揃えたかは著者に確認するので、指摘 #2 は未解決のまま残してください。

![修正した指摘だけ解決するよう依頼する画面](ai.png)

依頼文の URL からは、ページ別の本文、コメント、返信、解決状態、切り抜き画像、登録した元ファイルの保存先を読み出せます。

- `GET /api/ai?doc=原稿名` で、現在の原稿とレビュー内容を取得します。
- `POST /api/ai/propose?doc=原稿名` に `X-Paper-Review: 1` と `Content-Type: application/json` のヘッダーを付けて送ると、提案を指摘として登録します。ページ番号は 1 から数えます。

下の JSON に含まれる `version` は取得した値に入れ替えてください。引用は同じページ内で 1 箇所だけに一致する長さを選びます。版違いや曖昧な引用があれば全件の登録を止めます。

```json
{"version":123,"suggestions":[{"page":1,"quote":"本文からの引用","text":"指摘と修正案"}]}
```

良かった点には提案ごとに `"positive": true` を付けられます。修正した指摘だけを解決するには、`GET /api/ai?doc=原稿名` の最新の `version` と該当するコメントの `id` を使い、次の形式の JSON を `POST /api/comments/resolve?doc=原稿名` に送ります。ヘッダーは `X-Paper-Review: 1` と `Content-Type: application/json` です。

```json
{"version":123,"ids":["1a2b3c4d5e","6f7a8b9c0d"]}
```

別環境の AI に渡すときは「JSONを保存」で書き出して渡し、戻ってきた提案を「AIの提案を取り込む」に貼り付けます。書き出す JSON には原稿全文とローカルのファイルパスが含まれます。

## 原稿を開く

| 選択するファイル | 動作 |
| --- | --- |
| PDF | そのまま表示します。元の TeX や PPTX も一緒に指定できます。 |
| TeX | PC の LuaLaTeX で PDF に変換します。画面から取り込めるのは単独でコンパイルできる原稿です。 |
| PPTX | PC の LibreOffice で PDF に変換します。フォントや配置が PowerPoint の表示と異なることがあります。 |

元ファイルはこの PC にコピーして保存します。左上の「元ファイル」から後から登録することもできます。登録後は「TEX 原稿」または「PPTX 原稿」から元ファイルを取り出したり、別のファイルに差し替えたりできます。

TeX のコンパイルは信頼できる原稿に限ってください。変換ソフトが入っていない環境や、著者が整えたレイアウトをそのまま保ちたい場合は、手元で作成した PDF と元ファイルを一緒に選べば変換ソフトなしで開けます。

## レビューを渡す

1. 右上の「共有用PDF」を押し、「すべてのコメント」か「未解決のみ」を選びます。
2. 「PDFを保存」を押し、ダウンロードした PDF を相手に渡します。
3. 受け取った人が返信する場合は、最新版の Paper Review の「開く」でその PDF を選びます。返信後に「共有用PDF」で保存し、送り返します。

共有用 PDF には、保存した時点の指摘、引用、返信、解決状態が入ります。改稿で位置を特定できなかった指摘には、位置不明と記載します。元の PDF に含まれていた注釈や添付ファイルはそのまま残ります。

別の PDF アプリで再保存すると、Paper Review 用の情報が失われることがあります。文章だけを渡したいときは、画面下の「未解決をコピー」が使えます。

## 執筆中の原稿を元の場所から開く

ブラウザの「開く」は取り込み時のコピーを使います。執筆中の PDF を直接参照したい場合は、起動時にファイルのパスを指定してください。元ファイルを登録するときだけ `--source` を付けます。

```sh
uv run review_server.py "draft/paper.pdf" --source "draft/main.tex"
```

同じパスに PDF を書き出すと、約 6 秒ごとに更新を検知してコメントの位置を探し直します。大幅に書き換えた箇所や画像だけのページでは、位置を特定できない場合があります。

図や別ファイルを参照する TeX は、メインの TeX ファイルを指定します。TeX と PPTX は起動時に変換するため、元ファイルを更新したら再起動してください。

```sh
uv run review_server.py "draft/main.tex" "slides.pptx"
```

TeX の先頭にある `% !TeX program = pdflatex` または `% !TeX program = xelatex` も認識します。BibTeX など追加の処理が必要な原稿は、普段の環境でビルドした PDF を開いてください。

## 保存先

画面から取り込んだ原稿は起動フォルダの `.paper-review` に保存します。同じフォルダから引数なしで起動すると、取り込んだ原稿とフォルダ内の PDF を開けます。画面から同じ名前のファイルを再度取り込むと、別の原稿として扱います。

PDF の隣に作られる `ファイル名.pdf.review` には、コメント、返信、Markdown の一覧、過去の本文の索引、切り抜き画像、登録した元ファイルが残ります。相手に渡すファイルは「共有用PDF」で保存した 1 ファイルだけで十分です。

## Tailscaleで共有する

スマホでは「段幅」で 2 段組の片側を拡大し、「全幅」で元に戻せます。2 本指でも倍率を調整できます。「指摘」を押して文字をなぞると、その部分を引用できます。図表は余白からドラッグして囲みます。タップするとピンを置けます。色の付いた箇所をタップすると、該当するコメントが開きます。「一覧」を閉じても、原稿上の色は残ります。

Tailscale に接続した PC で画面上部の「Tailscale」を押します。CLI は環境変数 `TAILSCALE_BIN`、PATH、macOS と Windows の標準インストール先から探します。

自分の端末でリンクを開くと、画面上部の「Tailscale」からリンクのコピー、共有時間の変更、共有の終了ができます。共有時間は選んだ時点から数えます。

- **自分の端末で開く**を選び、共有を開始します。同じアカウントの端末で QR コードかリンクを開くと、選んだ原稿の指摘を閲覧・編集できます。
- **友達と共同レビュー**では、この PC に接続できる相手の Tailscale ログイン名を指定し、表示されたリンクを渡します。相手は対象原稿と解決済みを含むコメントを読めて、新しいコメントや返信を追加できます。編集、削除、解決の操作は持ち主だけが行えます。端末の共有やアクセス権の設定は、あらかじめ Tailscale 側で済ませておく必要があります。
- **TaildropでPDFを送る**では、自分の端末を選んで注釈付き PDF を送ります。送信先の端末と内容を確認してから実行してください。

共有には [Serve](https://tailscale.com/docs/features/tailscale-serve) の HTTPS とログイン情報を使います。共有時間は 30 分、1 時間、3 時間から選べます。共有中は PC とアプリを起動したままにしてください。「共有を終了」を押すと、実行中の共有だけを停止できます。[Taildrop](https://tailscale.com/docs/features/taildrop) は同じユーザーの端末間専用です。

## ライセンス

[GNU AGPL v3.0 only](LICENSE) で公開しています。PDF の処理には [PyMuPDF](https://pymupdf.readthedocs.io/) を使います。レビュー画面右下の「ソース」から実行中のアプリのソースコードを取得できます。


## English

[Try the interactive demo](https://rozwer.github.io/paper-review-desktop/en.html) · [Windows x64](https://github.com/rozwer/paper-review-desktop/releases/latest/download/Paper-Review-Windows-x64.zip) · [Mac (Apple Silicon)](https://github.com/rozwer/paper-review-desktop/releases/latest/download/Paper-Review-macOS-arm64.zip)

[Download the ZIP](https://github.com/rozwer/paper-review-local/archive/refs/heads/main.zip), extract it and run `uv run review_server.py` in the extracted folder. Choose **English** in the top bar. Drag across text to quote it, Shift-drag to mark a figure, or click to leave a pin. Check **Praise** when you want to highlight a strength. **Resolve multiple** lets you select just the comments you have addressed.

**Share PDF** saves an annotated copy with quotes and replies. **Share with AI** prepares a prompt for a local agent. The JSON includes the full manuscript and local file paths.

## 简体中文

[在线试用](https://rozwer.github.io/paper-review-desktop/zh-Hans.html) · [Windows x64](https://github.com/rozwer/paper-review-desktop/releases/latest/download/Paper-Review-Windows-x64.zip) · [Mac (Apple Silicon)](https://github.com/rozwer/paper-review-desktop/releases/latest/download/Paper-Review-macOS-arm64.zip)

[下载 ZIP](https://github.com/rozwer/paper-review-local/archive/refs/heads/main.zip)，解压后在文件夹中运行 `uv run review_server.py`。在顶部选择「简体中文」。拖动选择文字即可引用，按住 Shift 拖动可框选图表，单击可标记位置。想肯定某处的写法时，勾选「亮点」即可。点击「批量解决」，只选择已处理的评论。

「分享 PDF」会生成带有批注、引文和回复的副本。「交给 AI」会为本机的 AI 助手准备提示词。导出的 JSON 包含稿件全文和本地文件路径。

## 繁體中文

[線上試用](https://rozwer.github.io/paper-review-desktop/zh-Hant.html) · [Windows x64](https://github.com/rozwer/paper-review-desktop/releases/latest/download/Paper-Review-Windows-x64.zip) · [Mac (Apple Silicon)](https://github.com/rozwer/paper-review-desktop/releases/latest/download/Paper-Review-macOS-arm64.zip)

[下載 ZIP](https://github.com/rozwer/paper-review-local/archive/refs/heads/main.zip)，解壓縮後在資料夾中執行 `uv run review_server.py`。在頂端選擇「繁體中文」。拖曳選取文字即可引用，按住 Shift 拖曳可框選圖表，點一下可標記位置。想肯定某處的寫法時，勾選「優點」即可。點選「批次解決」，只選擇已處理的留言。

「分享 PDF」會產生含有註解、引文與回覆的副本。「交給 AI」會為本機的 AI 助理準備提示詞。匯出的 JSON 包含稿件全文與本機檔案路徑。
