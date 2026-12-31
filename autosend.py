"""フォームリスト作成ツールが作ったCSVの「フォームあり」の会社へ、問い合わせフォームに自動で入力して送る。
実行環境: Windows / Python 3.9+ / playwright（py -m playwright install chromium）

画面と MCP からは、試走の道は無い(送る内容を出す→読む→承認→本番、の順だけ)。このファイルを直接動かしたときだけ、--send を付けなければ試走になる。
試走は、入力して画面を保存するだけで、送信ボタンは押さない。ただし試走でも実際のサイトの入力欄に入力するため、
サイトによっては入力の途中で内容が先方に送られる作り(入力中の自動保存・チェックで送信するUI等)があり得る。
「何も届かない」は保証できない。本番は --send を付け、
文面の全文と件数を見て「送信」と入力したときだけ送る。
使い方:
  py autosend.py 出力\\フォームリスト_xxx.csv --sender sender.json --message 文面.txt            (試走)
  py autosend.py 出力\\フォームリスト_xxx.csv --sender sender.json --message 文面.txt --send [--max 20]
sender.json: {"会社名":"","氏名":"","フリガナ":"","メール":"","電話":"","郵便番号":"","住所":"","件名":""}
文面.txt: {企業名} が先方の会社名に置き換わる。特電法のため、送信者の名前・連絡先・配信停止の案内を本文に入れる。

安全装置: 営業お断り表示の会社は送らない / NGリスト(formlist.pyの--ng)で除外済みの会社は元のCSVに出ない /
送信済みは送信ログ.csvに残り、2回送らない / captcha・必須の未知項目・選択式の必須があれば送らず「要手動」/
送る社数 --max(付けなければ対象の全社。固定の上限は無い) / 送信の間隔は30〜60秒。
対照(導入時に実測): 試走で入力欄が埋まり送信ボタンを押さないこと / captchaのあるフォームで「要手動」になること。
原理的に取りこぼす型: 項目名が画像のフォーム・複数ステップの独自UI・JSで描画が遅いフォームは「要手動」か「不明」になる。
「送信済み」は完了画面の文言を確認できたときだけ。確認できなければ「不明(要確認)」で、送れたかは先方次第。"""
import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import random
import re
import secrets
import sys
import time
import unicodedata
from collections import Counter
from pathlib import Path
from urllib.parse import urlparse


import channel_choice
import message_adoption
import placeholders
import proposal_links
import sales_records
import send_rules

# Explicit message-only CLI bypasses transport/browser/state imports.
# Normal module consumers and ordinary CLI retain the existing runtime imports.
_PURE_MESSAGE_CHECK = __name__ == "__main__" and any(
    arg == "--check-message-name" or arg.startswith("--check-message-name=")
    for arg in sys.argv[1:]
)
if not _PURE_MESSAGE_CHECK:
    from playwright.sync_api import sync_playwright
    import filelock
    import netguard
    import site_checker
    import state
    import ng_list
    import formlist
    from ng_state_store import NgStateStore

HERE = Path(__file__).resolve().parent
LOG = HERE / "出力" / "送信ログ.csv"
SHOTS = HERE / "出力" / "送信画面"
sys.path.insert(0, str(HERE))

LOG_COLS = sales_records.LOG_COLS  # 日時・企業名・フォームURL・結果・メモ・文面名

FIELD_MAP = [  # (正規表現, sender.jsonのキー)。上から順に最初に当たったもの
    (re.compile(r"確認|confirm|re-?mail|再入力", re.I), "メール"),
    (re.compile(r"メール|e-?mail|mail", re.I), "メール"),
    (re.compile(r"フリガナ|ふりがな|カナ|kana", re.I), "フリガナ"),
    (re.compile(r"会社|企業|法人|団体|company|corp|organization", re.I), "会社名"),
    (re.compile(r"件名|題名|subject|title", re.I), "件名"),
    (re.compile(r"電話|tel|phone", re.I), "電話"),
    (re.compile(r"郵便|zip|postal", re.I), "郵便番号"),
    (re.compile(r"住所|address", re.I), "住所"),
    (re.compile(r"氏名|お名前|担当者名|name", re.I), "氏名"),
]
CAPTCHA = re.compile(r"recaptcha|hcaptcha|turnstile|captcha", re.I)
DONE = re.compile(r"送信(が)?完了|送信しました|受け付けました|受付けました|お問い?合わせ(を)?(いただき|頂き)ありがとうございました|送信ありがとうございました|ご登録ありがとうございます|ご案内をお送りしました|has been sent|successfully", re.I)
CONSENT = re.compile(r"同意|承諾|プライバシー|個人情報|privacy|agree", re.I)


EXPAND_OFF = "業種展開.オフ"  # 文面フォルダにこのファイルがあるとき、業種ごとの文面は使わない(無い=使う。これまでの動きのまま)


PATTERN_OFF = "パターン不使用.json"  # 文面フォルダのこのファイル(業種名の一覧)にある業種は、割り当てたパターンの文面・件名を使わず標準にする(利用者の設定。パターンのファイルと業種ごとの文面は変えない)


def pattern_off_set(path):
    """パターンを使わない業種の名前の集まり(新しい分類の名前にそろえる)。ファイルが無い・読めないときは空(これまでの動き)"""
    import json
    import industries
    try:
        v = json.loads((Path(path) / PATTERN_OFF).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return set()
    return {industries.canonical(n) for n in v if isinstance(n, str)} if isinstance(v, list) else set()


def pick_message_source(path, industry):
    """(どの文面か, 本文)。どの文面か は「標準」か、業種ごとの文面の業種名(ファイルを1つ指定したときは「指定の文面」)。
    --message がフォルダなら 業種名.txt を優先し、無ければ割り当てた業種別パターン、それも無ければ default.txt"""
    p = Path(path)
    if p.is_dir() and (p / EXPAND_OFF).exists():  # 画面の「業種ごとの文面を使う」がオフ: 業種ごとの文面・割り当てパターンは使わず、標準(原本)だけを使う
        return "標準", (p / "default.txt").read_text(encoding="utf-8-sig")
    if p.is_dir():
        # 業種は、書かれたとおりの名前 → 新しい分類の名前(古い名前で作ったリストも、新しい分類の文面を使う) の順に探す
        import industries
        for name in dict.fromkeys([industry, industries.canonical(industry) if industry else industry]):
            f = p / f"{name}.txt"
            # CSVの業種は外部由来。「../」や絶対パスで文面フォルダの外を読ませない(区切り文字を含むか、解決後に直下でなければ default.txt)
            safe = name and not re.search(r'[\\/:*?"<>|]|\.\.', name) and f.resolve().parent == p.resolve()
            if safe and f.exists():
                return name, f.read_text(encoding="utf-8-sig")
        import patterns  # 専用の業種文面が無ければ、割り当てた業種別パターン。割り当てが無い業種は標準へ(人が送信前に確認する)
        off = pattern_off_set(p)  # 「この業種ではパターンを使わない」と利用者が決めた業種は、標準へ
        for name in dict.fromkeys([industry, industries.canonical(industry) if industry else industry]):
            text = patterns.text_for_industry(name) if name and industries.canonical(name) not in off else None
            if text:
                return name, text
        return "標準", (p / "default.txt").read_text(encoding="utf-8-sig")
    return "指定の文面", p.read_text(encoding="utf-8-sig")


def source_for_company(path, name, url, industry, use_industry=None):
    """(どの文面か, 本文)。その会社に実際に入る文面。会社ごとの指定(採用記録の assigned_only)があればその業種の文面(「指定: 業種」)、
    採用済みなら「承認済みの文面」、どちらも無ければ会社の業種欄で選ぶ(pick_message_source)"""
    case = message_adoption.case_for(name, url)
    if case and case.get("assigned_only"):
        label, text = pick_message_source(path, case.get("template_industry") or "")
        return "指定: " + label, text
    if case:
        return "承認済みの文面", message_adoption.resolve_row((name, url, industry, "", ""), path, {}, pick_message)[1]
    return pick_message_source(path, industry if use_industry is None else use_industry)


def _use_industry(v):
    """画面③・--use-industry の値を、文面を選ぶ業種に直す。None=選ばない / "default"(基本の文面)=空の業種 / それ以外=その業種名"""
    if v is None:
        return None
    v = str(v).strip()
    return "" if v in ("", "default") else v


def pick_message(path, industry):
    """--message がフォルダなら 業種名.txt を優先し、無ければ default.txt。ファイルならそれを使う"""
    return pick_message_source(path, industry)[1]


class EmptyOpenerError(ValueError):
    """書き出し差込がある会社の空欄。参照の有無までは判定しない。"""


def render(text, name, opener, sender):
    """{企業名}{書き出し}{署名}を置き換える。書き出し差込がある文面は、空欄なら停止する"""
    if "{書き出し}" in text and not opener.strip():
        # 文面に提案の語(制作体験・ワークショップ・体験・イベント)が1つも無いと、下書きは作れない。作り話の書き出しは入れず、
        # {書き出し}が単独の行なら、その行だけを外して送る(文の途中にある文面は、行を外すと文が壊れるので、今までどおり止める)
        import philosophy
        lines = text.split("\n")
        alone = [i for i, ln in enumerate(lines) if "{書き出し}" in ln and ln.strip() == "{書き出し}"]
        # 催しを開く提案を「はい」と選んでいない送信元は、提案の語があっても作り話の下書きを入れない(選んでもらう形。選んでいないことは画面と送る内容の注意に出る)
        yes = philosophy.event_offer_state(sender, text) == "yes"
        if alone and text.count("{書き出し}") == len(alone) and (not yes or not philosophy.proposal_phrases(text, philosophy.PROPOSAL_TERMS, strict=True)):
            text = "\n".join(ln for i, ln in enumerate(lines) if i not in alone)
            opener = ""
    if "{書き出し}" in text and not opener.strip():
        import philosophy
        if philosophy.event_offer_state(sender, text) != "yes" and philosophy.proposal_phrases(text, philosophy.PROPOSAL_TERMS, strict=True):
            raise EmptyOpenerError("書き出しが空欄のため、この会社には送りません（体験・イベントを開くご提案かを、まだ選んでいない(または文面が変わったあとで答え直していない)ため、自動の下書きを入れていません。"
                                   "送信元の「体験・イベントを開くご提案ですか」を選ぶか、書き出しを自分で書きます。書き出しが文の途中にある文面は、行を外せないので、書き出しが要ります）")
        raise EmptyOpenerError("書き出しが空欄のため、この会社には送りません（ホームページから特徴が取れず、送る文面にも提案の語が見つからないため、下書きを作れませんでした。文面に提案の語を入れるか、書き出しを直します）")
    text = text.replace("{企業名}", name.strip()).replace("{署名}", sender.get("署名", "")).replace("{書き出し}", opener.strip())
    if sender.get("資料URL"):  # 空のときは置き換えない: {資料URL}が残り、送信前の「差し込みの取り残し」で止まる
        # 資料URLに {識別} があれば、会社ごとの専用リンクにする(開かれたかを会社単位で数えるため)
        text = text.replace("{資料URL}", proposal_links.url_for(sender["資料URL"], name.strip()))  # 空白の有無で識別子が分かれると、開封数が別々に数えられる
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"


def auto_draft_keys(rows):
    """リストの行(辞書)のうち、書き出しが道具の自動の下書き(作り方の印が自動)の会社の (企業名, フォームURL)。人・AIが書いた行と、印の無い古い行は入らない"""
    import philosophy
    autos = set(philosophy.AUTO_OPENER_SOURCES.values())
    return {(r.get("企業名", ""), r.get("問い合わせフォームURL 無ければメール", "")) for r in rows if (r.get("書き出しの作り方") or "").strip() in autos}


def prepare_message_plan(todo, message_path, sender, use_industry=None, auto_keys=None):
    """会社単位の空書出しを除外し、対象と本文の対応を保つ。IO等の別障害は握りつぶさない。
    use_industry=画面③「今回使う文面」(今回の呼び出しだけ・保存しない。会社ごとの指定がある会社には効かない)
    auto_keys=書き出しが自動の下書きの会社の (企業名, フォームURL)(auto_draft_keys)。1社ずつの道は「送る内容を出す」を通らないので、
    その会社の文面で「催しを開く提案」が「はい」でないとき(更新前に作られた下書きなど)は、書き出しを空として扱う"""
    ready, bodies, rejected = [], [], []
    for row in todo:
        try:
            row, template, local_sender = message_adoption.resolve_row(row, message_path, sender, pick_message, use_industry)
            name, url, industry, opener, _hp = row
            _case = message_adoption.case_for(name, url)  # 本人が全文を採用した会社(文面の指定だけの記録は除く)の書き出しは、印が自動のままでも消さない
            if auto_keys and (name, url) in auto_keys and (opener or "").strip() and not (_case and not _case.get("assigned_only")):
                import philosophy
                if philosophy.event_offer_state(local_sender, template) != "yes":
                    opener = ""
                    row = (name, url, industry, opener, _hp)
            if "{書き出し}" in template and not (opener or "").strip():  # 空欄を理由に送れなくしない。業種の文面に沿った自動の下書きを入れる(画面では下書きの印が付く)
                import philosophy
                if philosophy.event_offer_state(local_sender, template) == "yes":  # 「催しを開く提案」を選んだ送信元だけ。選んでいなければ空のまま(render が書き出しの行を外す)
                    opener = philosophy.fallback_opener(template)
                    row = (name, url, industry, opener, _hp)
            body = render(template, name, opener, local_sender)
            message_adoption.validate_body(name, url, body, sender)
        except (EmptyOpenerError, message_adoption.AdoptionError) as exc:
            name, url = row[:2]
            rejected.append((name, url, str(exc)))
            continue
        ready.append(row)
        bodies.append(body)
    return ready, bodies, rejected



def plan_digest(todo, bodies, sender, message_path=None):
    """送る会社・各社の全文・送信元(フォームに入れる値を全部含む。業種別の件名も入る)の照合番号。確認(--preview)と本番(--send --expect)で同じ関数を使う"""
    rows = [(t[0], t[1], b, message_adoption.effective_sender(t[0], t[1], sender, subject_industry(message_path, t[2], t[0], t[1]))) for t, b in zip(todo, bodies)]
    return hashlib.sha256(json.dumps({"rows": rows, "sender": sender, "adoptions": message_adoption.record_digest()}, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


CONTACT = re.compile(r"@|\d{2,4}-\d{2,4}-\d{3,4}")  # 最終の本文に送信者の連絡先(メールか電話)があるか


def subject_industry(message_path, industry, name="", url="", use_industry=None):
    """件名を業種別にしてよいときだけ業種名を返す(それ以外は None=送信元設定の件名)。
    業種ごとの文面がオフ(EXPAND_OFF)・文面が1ファイル指定のときは標準の文面なので、業種別の件名にしない"""
    if not message_path:
        return None
    p = Path(message_path)
    if not p.is_dir() or (p / EXPAND_OFF).exists():
        return None
    if use_industry is not None:  # 画面③「今回使う文面」。本文と同じ決め方で、会社ごとの指定が無い会社だけ(下の指定が上書きする)
        industry = use_industry
    if name and url:  # 会社ごとに文面を指定した会社は、指定した文面の業種の件名(本文と同じ決め方)
        assigned = message_adoption.assigned_industry(name, url)
        if assigned is not None:
            industry = assigned
    if not industry:
        return None
    import industries
    import patterns
    off = pattern_off_set(p)
    for n in dict.fromkeys([industry, industries.canonical(industry)]):
        if n and patterns.pattern_for(n) and industries.canonical(n) not in off:
            return n
    return None


def subject_for(name, url, sender, industry=None):
    """その会社に実際に入れる件名(採用記録の送信元・業種別の件名を反映し、{企業名}を置き換えたもの)。industry は subject_industry の結果"""
    return message_adoption.effective_sender(name, url, sender, industry).get("件名", "").replace("{企業名}", name.strip())


MASK = "〇"  # 仮の文字の検査で、相手の会社名・書き出しの部分の代わりに置く1文字(括弧ではないので、それ自体は止まらない)


def _masked(text, *parts):
    """text の中の parts(相手の会社名・書き出し)を MASK に置き換える。長いものから置き換える(書き出しの中の会社名を先に崩さない)"""
    for p in sorted({(p or "").strip() for p in parts} - {""}, key=len, reverse=True):
        text = text.replace(p, MASK)
    return text


def body_leftovers(body, name, opener, words=None, headings=None):
    """全文に残った仮の文字。ただし相手の会社名と書き出し(ホームページの題から作る)の部分は見ない。
    「【公式】ホテル…」のような題・会社名は相手の側の文字で、文面の仮の文字ではないため(勝利条件 D7: 事実と違う理由で外さない)。
    陽性対照: 書き出しに【公式】があり、文面にも【拠点エリア】が残る → 【拠点エリア】で止まる。
    誤爆の対照: 書き出し「ホームページの「【公式】ホテルhotel」を拝見しました」・会社名「【公式】hotel」だけ → 止まらない。
    原理的に取りこぼす型: 会社名か書き出しの文字列と一字一句同じ仮の文字が文面にある場合(例: 会社名が「【屋号】」の行)。
    その部分も会社名として見ないため。会社名を括弧で囲む文面「【{企業名}】」は MASK を囲む【〇】として止まる"""
    return placeholders.leftovers(_masked(body, name, opener), words, headings=headings)


def subject_leftovers(name, url, sender, words=None, industry=None):
    """件名に残った仮の文字。{企業名} に入る相手の会社名の部分は見ない(会社名の【公式】で「件名が置き換わらない」と言わない)"""
    template = message_adoption.effective_sender(name, url, sender, industry).get("件名", "")
    return placeholders.leftovers(template.replace("{企業名}", MASK), words, allow_heading=False)


SKIP_TEXT = (  # target_skip_reasons の理由 → (reason_code, 利用者向けの文)。上から先に当たったもの
    ("送信済み", "sent", "このフォームには、すでに送ったか、リストの別の会社と同じフォームです(同じフォームへは1回だけ送ります)"),
    ("営業お断り", "refuse", "ホームページに営業お断りの表示があるため、送りません"),
    ("NGリスト", "ng", "送らない会社に入っているため、送りません"),
    ("検索補完", "hp_supplemented", "ホームページを検索で補った会社のため、自動では送りません(別の会社のページの恐れがあるため)"),
    ("HPの照合", "hp_verify", "ホームページがこの会社のものか(電話番号か住所の一致で)確かめきれていないため、自動では送りません"),
    ("http", "form_url", "問い合わせフォームのアドレスが正しい形ではないため、送りません"),
)


def _skip_item(why):
    """target_skip_reasons の理由を、画面の skipped の形にする。フォームなしの行(フォーム判定がフォームありではない)は、送る対象の候補ではないので None。
    送らない会社(NGリスト)も None: 利用者が自分で「送らない」に入れた会社で、結果の一覧からも外れる。既存の試験
    (test_app_offline.test_api_targets_and_send_preview_use_official_research_output_with_isolated_state の skipped == [])がこの扱いを固定している"""
    if why.startswith("フォーム判定") or "NGリスト" in why:
        return None
    for head, code, text in SKIP_TEXT:
        if head in why:
            return {"reason_code": code, "text": text, "fix": "none"}
    return {"reason_code": "other", "text": "自動では送らない会社です: " + why[:60], "fix": "none"}


def build_plan(csv_path, include_supplemented, gate, max_count, message_path, sender, apply_rules=True, explain=False):
    """送る会社と各社の全文を決める、ただ1つの関数。確認(画面の「送る内容を出す」・--preview)と本番(--send)は、必ずこれを通す。
    順序: 送る候補(targets: 送らない会社・送信済み・重複を外す) → 同じ会社への間隔(company_refusal) →
          文面を作る(prepare_message_plan) → 件名と本文の検査(placeholders.leftovers・連絡先) → max_count で切る(None なら切らない。対象の全社。送れない会社を外したあとで切る) → 確認番号。
    apply_rules=False は試走だけ(間隔を掛けない。以前の main と同じ)。explain=True のときだけ、送信済み・重複で外した会社も skipped に入れる(画面の表示用。確認番号は変わらない)。
    返す形: {"todo": [(会社名, フォームURL, 業種, 書き出し, HP)], "bodies": [全文], "subjects": [件名], "labels": [どの文面か],
             (labels は explain=True のときだけ埋まる)
             "skipped": [{"name", "url", "reason_code", "text", "fix": "sender"|"message"|"none"}], "digest": 確認番号(送る会社が0なら None),
             "over_limit": max_count で外れた社数(max_count が None なら 0), "stop": 1社も送れない理由(無ければ "")}
    reason_code: "sent"(送信済み・重複) "company"(同じ会社の間隔) "opener"(書き出しが空) "adoption"(採用記録との不一致) "subject"(件名の仮の文字) "message"(文面の仮の文字) "sender_url"(資料URLが空) "contact"(本文に連絡先が無い)
    陽性対照(test_send_flow_offline): 14日以内に送った会社・2回送った会社・送信済み・見本の語の残った文面・件名の記号 → skipped に理由つきで出て todo に無い。
    誤爆の対照: 見出し1行の【企業・団体向け提案書】だけの文面は todo に入る。
    原理的に取りこぼす型: 送信ログに無い送信(別のパソコン・手で送って記録しなかった分)。会社名の大きな表記違い(send_rules の守備範囲と同じ)
    件名・全文の仮の文字の検査は、相手の会社名と書き出しの部分を見ない(subject_leftovers・body_leftovers。【公式】の題で文面のせいにしない)。
    explain=True の skipped には、お断り・HPの照合が弱い・検索で補ったHP・フォームのアドレスの形で外した会社も理由つきで入る(フォームなしの行と送らない会社(NG)は入れない)。
    同じ会社(会社名の株式会社の有無・フォームかHPのドメインが同じ)がリストに2行以上あれば、2行目以降を "company" で外す(本番の1社ごとの見直しと同じ数え方)。
    max_count は運用者が画面で指定した数。None は未指定で、対象の全社が入る(固定の上限は置かない)"""
    skipped = []
    if explain:
        for n, u, why in target_skip_reasons(csv_path, include_supplemented, gate=gate):
            item = _skip_item(why)
            if item:
                skipped.append(dict(item, name=n, url=u))
    todo = targets(csv_path, include_supplemented, gate=gate) if gate is not None else targets(csv_path, include_supplemented)
    over = 0
    if getattr(gate, "db_path", None):
        send_rules.register_send_db(gate.db_path)  # 「送信試行」が押されたかを、この関門のDBでも確かめる(company_refusal)
    if apply_rules:  # 同じ会社へ送りすぎない(09 送信ルール2)。確認と本番で同じ絞り方にする(確認番号を合わせるため)
        kept, seen_names, seen_doms = [], set(), set()
        for row in todo:
            why = send_rules.company_refusal(LOG, row[0], row[1], row[4])
            key = send_rules.company_key(row[0])
            doms = {send_rules.form_domain(row[1]), send_rules.form_domain(row[4])} - {""}
            # 会社名をそろえた形が同じなら、ホームページが違っても同じ会社として先の行だけに送る(1社が会社のサイトと別のサイトを持つことがあるため・二重送信を防ぐ側)
            if not why and doms & seen_doms:  # 本番では1社目を送ったあと、2社目は「同じ会社」で飛ばされる。確認でも同じに数える
                why = "リストの中に同じ会社がもう1行あります(ホームページが同じ)。同じ会社へは1回だけ送るので、先の行だけに送ります"
            elif not why and key and key in seen_names:
                why = ("リストの中に、会社名が同じ会社がもう1行あります。同じ会社の可能性があるので、先の行だけに送ります。"
                       "別の会社でしたら、この会社はそのフォームをブラウザで開いて、手で1社ずつ送ってください")
            if why:
                skipped.append({"name": row[0], "url": row[1], "reason_code": "company", "text": why, "fix": "none"})
            else:
                kept.append(row)
                seen_names |= {key} - {""}
                seen_doms |= doms
        todo = kept
    todo, bodies, rejected = prepare_message_plan(todo, message_path, sender)
    for name, url, reason in rejected:
        code = "opener" if "書き出し" in reason else "adoption"
        skipped.append({"name": name, "url": url, "reason_code": code, "text": "書き出しが空です" if code == "opener" else reason, "fix": "none"})
    words = placeholders.sample_words()
    headings = placeholders.heading_words(words=words)
    keep_todo, keep_bodies, subjects, labels = [], [], [], []
    for row, body in zip(todo, bodies):
        name, url = row[0], row[1]
        sub_ind = subject_industry(message_path, row[2], row[0], row[1])
        subject = subject_for(name, url, sender, sub_ind)
        left_subject = subject_leftovers(name, url, sender, words, sub_ind)
        left_body = body_leftovers(body, name, row[3], words, headings)
        if left_subject:
            item = {"reason_code": "subject", "text": f"件名の「{left_subject[0]['match']}」の部分が置き換わりません", "fix": "sender"}
        elif any(w["match"] == "{資料URL}" for w in left_body) and not str(sender.get("資料URL") or "").strip():
            item = {"reason_code": "sender_url", "text": "文面に資料のリンクがありますが、送信元の「資料URL」が空です", "fix": "sender"}
        elif left_body:
            w = left_body[0]
            item = {"reason_code": "message", "text": (f"文面に見本の「{w['word']}」が残っています" if w["kind"] == "見本"
                                                       else f"文面の「{w['match']}」の行が、見本の書き込み欄のままに見えます(業種ごとの文面の見出しではありません)。中身を書き入れるか、行を消してください" if w["kind"] == "見出しでない1行"
                                                       else f"文面に置き換わらない「{w['match']}」が残っています"), "fix": "message"}
        elif not CONTACT.search(body):
            item = {"reason_code": "contact", "text": "文面に送信者の連絡先(メールか電話)が入っていません", "fix": "sender"}
        else:
            keep_todo.append(row)
            keep_bodies.append(body)
            subjects.append(subject)
            if explain:  # どの文面を使うか(画面の表示用)。本文は上の prepare_message_plan と同じ選び方で決まっている
                labels.append(source_for_company(message_path, name, url, row[2])[0])
            continue
        skipped.append(dict(item, name=name, url=url))
    if max_count is not None:  # 送れない会社(書き出し・文面・件名・連絡先)を外したあとで切る。10社と指定したら、送れる会社が10社あれば10社になる
        over += max(0, len(keep_todo) - max_count)
        keep_todo, keep_bodies, subjects, labels = keep_todo[:max_count], keep_bodies[:max_count], subjects[:max_count], labels[:max_count]
    stop = "" if keep_todo else ("送れる会社がありません" if not skipped else "送れる会社がありません(送らない会社と理由は、送る内容の「送らない会社」に会社ごとに出ます)")
    return {"todo": keep_todo, "bodies": keep_bodies, "subjects": subjects, "labels": labels, "skipped": skipped,
            "digest": plan_digest(keep_todo, keep_bodies, sender, message_path) if keep_todo else None, "over_limit": over, "stop": stop}


class LogError(Exception):
    pass


STATE = {"clicked": False}  # 送信ボタンを押したあとか。押したあとの失敗は「要手動」ではなく「不明(要確認)」にする


def message_label(message_path, name, url, industry):
    """送信ログの「文面名」。採用済みの会社は採用した文面のファイル名、それ以外は pick_message_source の名前(標準・業種名・指定の文面)。
    取れなくても送信は止めない(空にする)"""
    try:
        case = message_adoption.case_for(name, url)
        if case and not case.get("assigned_only"):
            return Path(case["template_name"]).stem
        return source_for_company(message_path, name, url, industry)[0]
    except Exception:
        return ""


def _append_log(row):
    new = not LOG.exists()
    if not new and len(row) > 5:  # 文面名の列を足した行を、古い見出し(5列)のログへ足すときは、見出しを先に広げる
        sales_records.widen_log(LOG)
    with open(LOG, "a", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(LOG_COLS)
        w.writerow(row)


def log_row(row):
    try:
        LOG.parent.mkdir(exist_ok=True)
        with filelock.locked(LOG):  # 新規判定・見出しの追加・行の追加を、他の実行と交ぜずに行う
            _append_log(row)
    except (OSError, TimeoutError) as e:
        raise LogError(repr(e))


def claim_mail_attempt(row, addr):
    """メールの「送信試行」の行を書く。ただし送信の記録がまだ無いときだけ。確認と書き込みを同じ鍵の中で行う
    (2つの実行が同時に動いても、同じアドレスへ両方が送らない)。書いたら True、すでに記録があれば書かずに False"""
    try:
        LOG.parent.mkdir(exist_ok=True)
        with filelock.locked(LOG):
            if ng_list.norm_email(addr) in _sent_mail_addrs():
                return False
            _append_log(row)
        return True
    except (OSError, TimeoutError) as e:
        raise LogError(repr(e))


def now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M")


def sent_urls(results_only=False):
    """送信ログに「押した」記録があるフォームの鍵。results_only=True は結果の行(送信済み・不明・入力エラー)だけ。
    results_only=False(コマンド版)は「送信試行」の行も入れるが、押していないと確かに言える行(send_rules.pressed_rows が外す行)は入れない"""
    if not LOG.exists():
        return set()
    after = ("届いた(本人確認)", "届いていない(本人確認)", "手で送信済み")  # 送ったあとに本人が記録した結果(sales_records)。自動では送り直さない
    kinds = ("送信済み", "不明(要確認)", INPUT_ERROR_RESULT) + after
    with open(LOG, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    attempts = set() if results_only else {id(r) for r in send_rules.pressed_rows(rows, want=lambda r: r.get("結果") == send_rules.ATTEMPT)}
    # 企業名がある行は「会社名＋フォームURL」の複合鍵(同じURLでも別の会社名は別件)。企業名が空の行だけ、URLのみの鍵(どの会社名でも止める)
    return {k for r in rows if r["結果"] in kinds or id(r) in attempts for k in state.keys_of([r["フォームURL"]], r.get("企業名") or "")}


def _gate_blocked_keys(gate):
    if gate is None or not gate.db_path.exists():
        return set()
    import sqlite3
    c = sqlite3.connect(str(gate.db_path), timeout=30)  # 既定の5秒では、送信中の書き込みと重なったときに「DBが使用中」で止まる(波2 E)
    try:
        return {r[0] for r in c.execute("SELECT key FROM sends WHERE state != ?", (state.PREPARED,))}
    finally:
        c.close()


def _form_value(row):
    return row.get(formlist.LEDGER_COLS[7], "")


def _target_is_ng(row, gate):
    form = _form_value(row)
    if gate is not None:
        return gate.is_ng([row.get("HP URL") or "", form])
    return ng_list.is_ng_row(row) or ng_list.is_ng(form)


def _supplemented_reason(row):
    """取得元に「補完」が付いた行の、送らない理由。検索で見つけたHPと、地図のHPを照合で外した行(formlist が「補完扱い」を足す)を分ける。どちらも確認なしでは送らない"""
    src = row.get("取得元", "")
    if "補完" not in src:
        return ""
    if "Bing検索でHPを補完" not in src and ("地図のHPが照合不一致" in src or "地図のHPは照合できず" in src):
        return "HPの照合が合わないため未承認(地図のHP)"
    if "Bing検索でHPを補完" not in src and "公開データのHPは照合が弱い" in src:
        return "HPの照合が合わないため未承認(公開データのHP)"
    return "検索補完HPのため未承認"


def _hp_verify_skip_reason(row):
    ev = (row.get("HPの照合") or "").strip()
    if not ev:
        return "HPの照合が未確認"
    if re.fullmatch(r"(?:(?:地図|公開データ)に登録のHP|地図データと突き合わせたHP)（(?:電話一致|住所一致)）", ev):
        return ""
    if re.fullmatch(r"検索で発見・(?:電話一致|住所一致)：.+", ev):
        return ""
    if any(x in ev for x in ("名前のみ", "不一致", "未確認", "照合なし", "needs_review", "要確認")):
        return "HPの照合が自動送信には弱い: " + ev[:80]
    return "HPの照合が検証済みの電話一致/住所一致ではない: " + ev[:80]


def _row_key(row):
    """この行を「送った」と記録するときの鍵(会社名＋フォームURLの複合鍵)。URLが無ければ空文字"""
    return (state.keys_of([row.get(formlist.LEDGER_COLS[7], "")], row.get("企業名") or "") or [""])[0]


def _row_hit(done, row):
    """この行が、送信済みの鍵の集合 done に当たるか。複合鍵と、URLのみの旧鍵(会社名の無い旧記録はどの会社名でも止める)で当たる。
    別会社の複合鍵には当たらない。この行の企業名が空なら、同じURLの記録はどの会社名のものでも当たる"""
    return state.hit(done, [row.get(formlist.LEDGER_COLS[7], "")], row.get("企業名") or "")


def _target_skip_reason(row, include_supplemented=False, gate=None, done=None):
    if row.get(formlist.EXTRA_COLS[0]) != next(iter(formlist.ORDER)):
        return "フォーム判定がフォームありではない"
    if row.get(formlist.EXTRA_COLS[1]):
        return "営業お断り表示あり"
    if _target_is_ng(row, gate):
        return "NGリスト対象"
    why = _supplemented_reason(row)
    if why and not include_supplemented:
        return why
    hp_reason = _hp_verify_skip_reason(row)
    if hp_reason:
        return hp_reason
    url = row.get(formlist.LEDGER_COLS[7], "")
    if not url.startswith("http"):
        return "フォームURLがhttp(s)ではない"
    if done is not None and _row_hit(done, row):
        return "送信済みまたは同一回の重複(同じ会社名＋同じフォームURL)"
    if _mail_available() and _mail_addr_ok(row):  # フォームとメールの両方がある会社
        ck = _choice_key(row)
        if "form" not in channel_choice.allowed_channels(True, True, ck):
            return "フォームとメールの両方があります。メールで送る方を選んでいます" if channel_choice.get(ck) == "mail" else "フォームとメールの両方があります。どちらで送るかを選ぶと送れます"
    if _mail_available() and channel_choice.rule_enabled() and done is not None:  # メールで送った記録(アドレス・会社名・メールのドメイン=この会社のHP)があれば、フォームへは送らない
        hp = _hp_root(row)
        if ("mail:" + ng_list.norm_email(_mail_of(row)) in done and _mail_of(row)) or "mailname:" + state.company_norm(row.get("企業名")) in done or (hp and "maildom:" + hp in done):  # 会社名は送信状態のDBと同じ形(state.company_norm)で比べる
            return "この会社には、メールで送った記録があります(同じ会社へ二重に送らない規則)"
    return ""


_FREE_MAIL = re.compile(r"@(?:gmail\.com|yahoo\.co\.jp|yahoo\.com|outlook\.\w+|hotmail\.\w+|icloud\.com|docomo\.ne\.jp|ezweb\.ne\.jp|softbank\.ne\.jp|au\.com|nifty\.com|live\.jp)$", re.I)


def _mail_of(row):
    """メールのみの行の宛先。列「メールアドレス」を優先し、無ければ連絡先の列(フォームURL無ければメール)がアドレスの形のときそれを使う。
    推測では作らない(HPに出ていたものだけ)。全角・mailto:・前後の空白をそろえる。複数並んでいるものはそのまま返す(形が不正として落ちる)"""
    m = (row.get(formlist.EXTRA_COLS[3]) or "").strip()
    if not m:
        m = _form_value(row).strip()
        if "@" not in m or m.lower().startswith("http"):
            return ""
    m = unicodedata.normalize("NFKC", m).strip()
    return m[len("mailto:"):].strip() if m.lower().startswith("mailto:") else m


def _mail_available():
    """メール送信の部品がこの版にあるか(公開版には、実送信の前提が揃うまで入れていない)。無いときは、フォームの会社にメールの選択を求めない"""
    import importlib.util
    return importlib.util.find_spec("mail_channel") is not None


def _mail_addr_ok(row):
    """メールで送れる形のアドレスがHPに載っているか(形・採用や個人情報の窓口ではない・フリーメール以外はHPと同じドメイン)"""
    mail = _mail_of(row)
    if not mail or not site_checker.EMAIL.fullmatch(mail) or site_checker.BAD_MAIL.search(mail):
        return False
    hp_root = _hp_root(row)
    return not (hp_root and not _FREE_MAIL.search(mail) and hp_root != _mail_root(mail))


def _choice_key(row):
    return channel_choice.company_key(row.get("企業名", ""), row.get("HP URL", ""))


def _block_key(row):
    """同じ会社へフォームとメールの両方が行かないよう「止める」ための会社の鍵(会社名は state.company_norm)。どの会社を選んだかの照合は _choice_key(書いたままの会社名)"""
    return channel_choice.block_key(row.get("企業名", ""), row.get("HP URL", ""))


def row_channel(row):
    """連絡のチャネル。フォームあり=フォーム、フォームが無く公開アドレスがある(メールのみ)=メール、どちらでもなければ なし"""
    verdict = (row.get(formlist.EXTRA_COLS[0]) or "").strip()
    if verdict == next(iter(formlist.ORDER)):
        return "フォーム"
    if verdict == "メールのみ" and _mail_of(row):
        return "メール"
    return "なし"


def _mail_root(mail):
    return site_checker._root(mail.rsplit("@", 1)[-1])


def _hp_root(row):
    host = urlparse(row.get("HP URL") or "").netloc
    return site_checker._root(host) if host else ""


def _mail_is_ng(row, mail, gate):
    """HPとアドレスの両方を見る。アドレスのドメインがNGドメインでも止める(gateの有無で結果を変えない)"""
    if gate is not None:
        return gate.is_ng([row.get("HP URL") or "", mail])
    return ng_list.is_ng_row(row) or ng_list.is_ng_email(mail) or ng_list.is_ng("https://" + mail.rsplit("@", 1)[-1] + "/")


def mail_skip_reason(row, include_supplemented=False, gate=None, done=None, ignore_choice=False):
    """メール対象にならない理由。空なら対象。条件は、HPの照合が電話一致か住所一致・営業お断りの表示なし・NGリスト外(HPとアドレスの両方)・
    採用や個人情報の窓口ではない・HPに公開された自社のアドレス(フリーメール以外はHPと同じドメイン)・同じ会社に重複して送らない。
    done には、送ったアドレス(正規化)と、送った/送る会社の目印 "site:<HPの登録ドメイン>" を入れる"""
    if row_channel(row) != "メール":
        verdict = (row.get(formlist.EXTRA_COLS[0]) or "").strip()
        if row_channel(row) == "フォーム" and _mail_addr_ok(row):  # フォームとメールの両方がある会社は、メールを選んだときだけ
            ck = _choice_key(row)
            if not ignore_choice and "mail" not in channel_choice.allowed_channels(True, True, ck):
                return "フォームとメールの両方があります。フォームで送る方を選んでいます" if channel_choice.get(ck) == "form" else "フォームとメールの両方があります。どちらで送るかを選ぶと送れます"
        elif verdict == "要目視" and _mail_addr_ok(row):  # フォームは一般の問い合わせ用ではない会社は、メールへ移したときだけ
            if not ignore_choice and channel_choice.get(_choice_key(row)) != "mail":
                return "フォームは一般の問い合わせ用ではありません。「メールで送る」へ移すと送れます"
        else:
            return "メールのみではない"
    mail = _mail_of(row)
    if not site_checker.EMAIL.fullmatch(mail):
        return "メールアドレスの形が不正"
    if site_checker.BAD_MAIL.search(mail):
        return "採用・個人情報などの窓口のアドレス"
    if row.get(formlist.EXTRA_COLS[1]):
        return "営業お断り表示あり"
    if (row.get("sales_permission") or "").startswith("営業不可"):
        return "営業不可候補: " + row["sales_permission"][:60]
    if _mail_is_ng(row, mail, gate):
        return "NGリスト対象"
    why = _supplemented_reason(row)
    if why and not include_supplemented:
        return why
    hp_reason = _hp_verify_skip_reason(row)
    if hp_reason:
        return hp_reason
    hp_root = _hp_root(row)
    if hp_root and not _FREE_MAIL.search(mail) and hp_root != _mail_root(mail):
        return "アドレスのドメインがHPと違う(制作会社・掲載先のアドレスの疑い)"
    if done is not None:
        if ng_list.norm_email(mail) in done:
            return "送信済みまたは同一回の重複アドレス"
        if hp_root and "co:" + _block_key(row) in done:
            return "同じ会社(HP)に、フォームかメールで送る・送った行がある"
    return ""


def _mail_channel():
    """メール送信の部品を読む。公開版には含めていない(実送信の前提が揃うまで)ので、importlib で読み、無ければ ImportError"""
    import importlib
    return importlib.import_module("mail_channel")


MAILTO = "mailto:"  # メールの送信ログの「フォームURL」欄は mailto:アドレス で書く(フォームの鍵と混ざらない)


def _sent_mail_addrs():
    """メールを送った(押した)アドレス(正規化)。送信ログの、試行・送信済み・不明に入ったアドレスは送り直さない。
    外れるのは、送信試行の行の試行の印と同じ印を持つ「要手動」(run_mail で送信関数が送っていないと返した失敗だけが書く。send_rules.not_sent_memo)
    がある、その試行だけ(規則の正本は send_rules.pressed_rows。14日・2回の数え方と同じ)。並び(次の行か)では決めない。
    関門(送信の記録がある・NG・同じ会社)・組み立ての失敗・別の実行が書いた「要手動」には印が無いので、送信済みの印も試行の印も消さない"""
    if not LOG.exists():
        return set()
    with open(LOG, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    return {ng_list.norm_email(r["フォームURL"][len(MAILTO):]) for r in send_rules.pressed_rows(rows, want=lambda r: (r.get("フォームURL") or "").startswith(MAILTO))}


def optout_destination_missing(text, sender):
    """受信拒否の連絡先(送信元のメールアドレスか URL)が、配信停止の案内の近くに無ければ True。メールは本文が唯一の表示の場"""
    t = unicodedata.normalize("NFKC", text)
    mail = unicodedata.normalize("NFKC", str(sender.get("メール") or "")).strip().lower()
    for m in send_rules.OPT_OUT.finditer(t):
        window = t[max(0, m.start() - 200): m.end() + 200]
        if (mail and mail in window.lower()) or re.search(r"https?://", window):
            return False
    return True


def _mail_scan(csv_path, include_supplemented=False, gate=None, ignore_choice=False):
    """メールのみの行を1回だけ走査し、(対象, 対象外) を返す(対象と内訳を別々に数えない)。
    同じ会社へフォームとメールの両方が行かないよう、フォームで送る行・送信済みの行のHPを先に目印として入れる"""
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    form_done = _done_keys(gate)
    done = _sent_mail_addrs()  # すでにメールを送った(押した)アドレス。次の回で同じ宛先へ送り直さない
    for r in rows:
        if ignore_choice:
            break  # 文面を見るだけ(選択を見ない)なら、フォームで送る会社の目印は要らない
        if row_channel(r) == "フォーム" and not (_mail_available() and not channel_choice.rule_enabled() and _mail_addr_ok(r)):
            if (_row_hit(form_done, r) or not _target_skip_reason(r, include_supplemented=include_supplemented, gate=gate, done=set())) and _hp_root(r):
                done.add("co:" + _block_key(r))
    targets_, skips = [], []
    for r in rows:
        verdict = (r.get(formlist.EXTRA_COLS[0]) or "").strip()
        if verdict != "メールのみ" and not (verdict in ("フォームあり", "要目視") and _mail_available() and _mail_addr_ok(r)):
            continue  # メールのみの会社と、フォームもメールもある会社(選んだときだけ送る)
        mail = _mail_of(r)
        reason = mail_skip_reason(r, include_supplemented=include_supplemented, gate=gate, done=done, ignore_choice=ignore_choice)
        if reason:
            skips.append((r.get("企業名", ""), mail, reason))
            continue
        done.add(ng_list.norm_email(mail))
        if _hp_root(r):
            done.add("co:" + _block_key(r))
        targets_.append((r.get("企業名", ""), mail, r.get("業種", ""), r.get("書き出し", ""), r.get("HP URL", "")))
    return targets_, skips


def mail_target_skip_reasons(csv_path, include_supplemented=False, gate=None):
    """メールのみの行のうち、メール対象にならないものの (企業名, アドレス, 理由)。件数の内訳に使う"""
    return _mail_scan(csv_path, include_supplemented, gate)[1]


def mail_targets(csv_path, include_supplemented=False, gate=None, only=None, ignore_choice=False):
    """メール対象の (企業名, アドレス, 業種, 書き出し, HP URL)。リストの順。only は会社の鍵(channel_choice.company_key)の集合(画面で選んだ会社だけに絞る。会社名では絞らない)。ignore_choice は文面を見るだけのとき(送り方の選択を見ない)"""
    found = _mail_scan(csv_path, include_supplemented, gate, ignore_choice)[0]
    return [t for t in found if channel_choice.company_key(t[0], t[4]) in only] if only else found


def _sent_mail_marks():
    """メールで送った(押した)会社の目印: アドレス・会社名・メールのドメイン(フリーメール以外)。フォーム側が、別の行・作り直したリストでも同じ会社を外すため"""
    addrs = _sent_mail_addrs()
    marks = {"mail:" + a for a in addrs}
    marks |= {"maildom:" + _mail_root(a) for a in addrs if not _FREE_MAIL.search(a)}
    if addrs and LOG.exists():
        with open(LOG, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                u = r.get("フォームURL") or ""
                if u.startswith(MAILTO) and ng_list.norm_email(u[len(MAILTO):]) in addrs:
                    marks.add("mailname:" + state.company_norm(r.get("企業名")))
    return marks


def _done_keys(gate):
    """送らないフォームの鍵。画面版(gate)でも、コマンド版が送信ログに残した結果(送信済み・不明・入力エラー)を含める"""
    mails = _sent_mail_marks()  # メールで送った会社。フォームでは二重に送らない(規則が有効なとき)
    if gate is not None:
        return _gate_blocked_keys(gate) | sent_urls(results_only=True) | state.blocked_keys() | mails
    return sent_urls() | state.blocked_keys() | mails


def target_skip_reasons(csv_path, include_supplemented=False, gate=None):
    done = _done_keys(gate)
    out = []
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            reason = _target_skip_reason(r, include_supplemented=include_supplemented, gate=gate, done=done)
            if reason:
                out.append((r.get("企業名", ""), r.get(formlist.LEDGER_COLS[7], ""), reason))
                continue
            done.add(_row_key(r))  # 同じ回の中の重複は、同じ会社名＋同じURLだけ(会社名が違えば別件)
    return out


def targets(csv_path, include_supplemented=False, gate=None):
    """検索で補ったHP(取得元に「補完」)は別の会社の可能性が残るため、明示しない限り対象にしない"""
    done = _done_keys(gate)
    out = []
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            if _target_skip_reason(r, include_supplemented=include_supplemented, gate=gate, done=done):
                continue
            url = r.get(formlist.LEDGER_COLS[7], "")
            key = _row_key(r)
            if url.startswith("http") and key not in done:
                done.add(key)  # 同じ回の中の重複は、同じ会社名＋同じURLの2行目だけ1回にする。チェーンの共通フォームでも会社名が違えば別件として送る(2026-11-16 の変更。以前はURLだけで1回にしていた)
                out.append((r["企業名"], url, r.get("業種", ""), r.get("書き出し", ""), r.get("HP URL", "")))
    return out


def label_of(el):
    """入力欄の名前の手がかり: name/id/placeholder/aria-label/紐づくlabel/直前の文字"""
    return el.evaluate(
        """e => { const g = a => e.getAttribute(a) || ''; let t = [g('name'), g('id'), g('placeholder'), g('aria-label')];
        if (e.id) { const l = document.querySelector('label[for="' + e.id + '"]'); if (l) t.push(l.innerText); }
        let p = e.parentElement;
        for (let i = 0; p && i < 4; i++, p = p.parentElement) {
          if (p.querySelectorAll('input:not([type=hidden]):not([type=submit]):not([type=button]), textarea, select').length !== 1) break;
          let s = (p.innerText || '').trim();
          if (!s && p.previousElementSibling) s = (p.previousElementSibling.innerText || '').trim();
          if (s) { t.push(s.slice(0, 60)); break; }
        }
        return t.join(' '); }""")


PREF = re.compile(r"^(北海道|東京都|(?:京都|大阪)府|.{2,3}県)")
CITY = re.compile(r"^(.+?[市区町村])(?=.)")


def split_address(addr):
    """住所を (都道府県, 市区町村, それ以降) に分ける。分けられなければ空文字で返す"""
    m = PREF.match(addr)
    if not m:
        return "", "", addr
    rest = addr[m.end():]
    c = CITY.match(rest)
    return (m.group(1), c.group(1), rest[c.end():]) if c else (m.group(1), "", rest)


def own_attrs(el):
    """その入力欄自身の name/id/placeholder だけ。周りの文字(姓と名が同じ枠に入る等)を混ぜない"""
    return el.evaluate("e => [e.name, e.id, e.placeholder].join(' ')")


def fit_length(el, value):
    """maxlengthに収まらないときは、ハイフンを除く(郵便番号・電話番号の7桁・11桁指定への対応)"""
    ml = el.evaluate("e => e.maxLength")
    return value.replace("-", "") if ml and 0 < ml < len(value) else value


def _same_value(got, want, key):
    """欄から読み戻した値が、入れた値と同じか。本文は改行コード(\\r\\n と \\n)だけを揃えて、一字一句で比べる。
    本文以外の欄は全角半角(NFKC)と空白を揃えて比べ、電話・郵便番号は数字だけで比べる(サイトの自動整形で区切りが変わっても同じ値とみなす)。
    フリガナはひらがなとカタカナの違いを見ない"""
    if key == "本文":
        return (got or "").replace("\r\n", "\n") == (want or "").replace("\r\n", "\n")

    def norm(s):
        s = re.sub(r"\s", "", unicodedata.normalize("NFKC", s or ""))
        if key in ("電話", "郵便番号"):
            s = re.sub(r"\D", "", s)
        if key == "フリガナ":
            s = "".join(chr(ord(c) + 0x60) if "ぁ" <= c <= "ゖ" else c for c in s)
        return s
    return norm(got) == norm(want)


def _put(el, value, key):
    """欄に値を入れ、入った値を読み戻して入れた値と同じかを確かめる。同じなら None、違えば利用者向けの理由。
    入れる前に maxlength を見て、値がそれより長ければ入れずに止める(本文が切れて署名・配信停止の案内が落ちたまま送らないため)。
    陽性対照(test_send_flow_offline): 本文欄 maxlength=120 に約240字の本文 → 理由が返り、送信ボタンは押されない。
    誤爆の対照: maxlength の無い本文欄・十分な maxlength → None。電話欄が自動でハイフンを付けても None。
    原理的に取りこぼす型: 入れた直後は全文が入っていて、送信ボタンを押したとき(サーバー側)に切られるもの。画面に見えない別の欄へ値を写すサイトの作り"""
    want = value or ""
    try:
        ml = el.evaluate("e => e.maxLength")
    except Exception:
        ml = -1
    js_len = len(want.replace("\r\n", "\n").encode("utf-16-le")) // 2  # ブラウザの maxlength は UTF-16 の長さで数える
    if isinstance(ml, int) and 0 < ml < js_len:
        return f"「{key}」の欄が{ml}文字までで、入れる{key}({js_len}文字)が入りきらない(入力欄の文字数の上限)"
    el.fill(want)
    try:
        got = el.input_value()
    except Exception:
        return f"「{key}」の欄に入った値を読み戻せない"
    if not _same_value(got, want, key):
        return f"「{key}」の欄に入った値が、入れた値と違う(入力欄の文字数の上限などで入りきらなかった)"
    return None


SEI = re.compile(r"last|sei|family|姓|surname", re.I)
MEI = re.compile(r"first|mei|given|(?<![姓氏])名(?!前)", re.I)
ADDR_PART = re.compile(r"address|addr|住所|市区町村|番地|city|street", re.I)


NEUTRAL_OPTION = re.compile(r"^(その他|その他(の|のご)?(相談|質問|お問い?合わせ)?|まだ決まっていない(です)?|未定|特になし|ご相談|ご質問|お問い?合わせ|一般(の|のご)?(相談|質問|お問い?合わせ)?)$")


def neutral_option(el):
    """必須の選択式で、どの用件にも当てはまる「その他・まだ決まっていない・一般のお問い合わせ」系の選択肢が、ちょうど1つあるときだけ、その文言を返す。
    0個・2個以上・判断がつかないときは None(呼び出し側で「要手動」にする)"""
    try:
        opts = el.evaluate("e => Array.from(e.options).filter(o => o.value !== '' && !o.disabled).map(o => o.textContent.trim())")
    except Exception:
        return None
    hits = [o for o in opts if NEUTRAL_OPTION.match(re.sub(r"[\s　]+", "", o))]
    return hits[0] if len(hits) == 1 else None


def split_name_guess(full):
    """区切りの無い氏名は分けない(常に None)。埋められない項目は推測で入れず、空のまま手動の経路へ回して理由を出す(2026-11-02 の方針)"""
    return None


def fill_form(page, sender, message, skipped=None):
    """戻り値: (成功, メモ)。埋められない必須項目があれば送らない。
    skipped にリストを渡すと、埋められない必須項目で止まらず、理由をそこへ集めて残りを入力する(手動経路用。送らない前提)"""
    def _cannot(reason):
        if skipped is None:
            return False, reason
        skipped.append(reason)
        return None

    name_parts = [p for p in re.split(r"[ 　]+", sender.get("氏名", "").strip()) if p]
    guessed = len(name_parts) == 1 and split_name_guess(name_parts[0]) is not None  # 区切りが無い4文字の氏名を、姓2文字・名2文字に分ける(推測であることをメモに残す)
    if guessed:
        name_parts = split_name_guess(name_parts[0])
    kana_parts = [p for p in re.split(r"[ 　]+", sender.get("フリガナ", "").strip()) if p]
    pref, city, rest_addr = split_address(sender.get("住所", ""))
    n_addr = sum(1 for e in page.locator("input:visible[type=text], input:visible:not([type])").all() if ADDR_PART.search(own_attrs(e)))
    addr_seen = 0
    if CAPTCHA.search(page.content()):
        if skipped is None:
            return False, "captchaあり"
        skipped.append("captcha(手で解いてください)")  # 手動経路は、人が解く前提で入力を続ける
    scope, err = pick_form(page)
    if scope is None:
        return False, err
    filled = []

    def put(el, value, key):
        """入れて読み戻す。違えば、本番は押さずに止める理由を返し、手動経路は未入力の一覧へ足して続ける"""
        why = _put(el, value, key)
        if why and skipped is not None:  # 手動経路は人が直す前提。入るところまで入れておき(欄の上限で切れる)、切れたことを一覧に出す
            try:
                el.fill(value or "")
            except Exception:
                pass
        return _cannot(why + "。送信ボタンは押さず、フォームで送る会社へ回します" if skipped is None else why + "(手で直してください)") if why else None

    generic = []  # 欄の名前だけで割り当てた項目(同じ項目が2欄以上に入るなら、分割欄で誤入力の恐れ)
    used_guess = False
    zip_digits = re.sub(r"\D", "", sender.get("郵便番号", ""))
    zip_n = sum(1 for e in page.locator("input:visible[type=text], input:visible[type=tel], input:visible:not([type])").all() if re.search(r"郵便|zip|postal", label_of(e) + " " + own_attrs(e), re.I)) if len(zip_digits) == 7 else 0
    zip_seen = 0  # 郵便番号が前3桁・後4桁の2欄に分かれている形
    body_idx, why = message_textarea([label_of(t) for t in scope.locator("textarea:visible").all()])
    if body_idx is None:
        if skipped is None:
            return False, why
        skipped.append(why + "(最初の複数行の欄に入れました。手で確かめてください)")
        body_idx = 0  # 手動経路は人が見て直す前提
    ta_seen = 0
    for el in scope.locator("input:visible, textarea:visible, select:visible").all():
        tag = el.evaluate("e => e.tagName.toLowerCase()")
        typ = (el.get_attribute("type") or "text").lower()
        if typ in ("hidden", "submit", "button", "image", "search", "password"):
            continue
        lab = label_of(el)
        required = el.get_attribute("required") is not None or "必須" in lab or "required" in lab.lower()
        if typ == "checkbox":
            if CONSENT.search(lab):
                el.check()
            elif required:
                r = _cannot("必須のチェック項目: " + lab[:30])
                if r:
                    return r
            continue
        if tag == "select" and pref and re.search(r"pref|都道府県", own_attrs(el) + lab, re.I):
            try:
                el.select_option(label=pref)
                filled.append("都道府県")
                continue
            except Exception:
                pass  # 選べなければ下の必須判定へ
        if typ in ("radio", "file") or tag == "select":
            if required and not (tag == "select" and el.input_value()):
                pick = neutral_option(el) if tag == "select" else None  # 判断がつくものだけ自動で選ぶ。つかなければ要手動
                r = None
                if pick is None:
                    r = _cannot("必須の選択項目: " + lab[:30])
                else:
                    try:
                        el.select_option(label=pick)
                        filled.append("選択:" + pick)
                    except Exception:
                        r = _cannot("必須の選択項目: " + lab[:30])
                if r:
                    return r
            continue
        if tag == "textarea":
            ta_seen += 1
            if ta_seen - 1 != body_idx:  # 本文の欄ではない複数行の欄(住所・備考など)には営業文を入れない。必須なら推測で埋めず止める
                if required:
                    r = _cannot("必須の複数行の欄(本文ではない): " + lab[:30])
                    if r:
                        return r
                continue
            r = put(el, message, "本文")  # 入った値を読み戻す。欄の文字数の上限で切れたまま(署名・配信停止の案内が落ちたまま)押さない
            if r:
                return r
            filled.append("本文")
            continue
        own = own_attrs(el)
        is_sei = bool(SEI.search(own) and not MEI.search(own))
        is_mei = bool(MEI.search(own) and not SEI.search(own))
        if (is_sei or is_mei) and not re.search(r"mail|tel|company|corp", own, re.I):  # 姓・名が別々の欄
            kana = re.search(r"kana|カナ|かな|furigana|フリガナ", own, re.I)
            parts = (kana_parts if len(kana_parts) == 2 else None) if kana else (name_parts if len(name_parts) == 2 else None)
            if parts is not None:
                r = put(el, parts[0] if is_sei else parts[1], "氏名" if not kana else "フリガナ")
                if r:
                    return r
                used_guess = used_guess or (guessed and not kana)
                filled.append("氏名" if not kana else "フリガナ"); continue
            # 区切りが無くて分けられない。フルネームを姓の欄にも名の欄にも入れない(実機で、両方にフルネームが入る不具合があった)
            if kana:
                if required:
                    r = _cannot("姓・名が別々のふりがな欄ですが、送信元のフリガナに姓と名の区切り(空白)がありません")
                    if r:
                        return r
                continue  # 任意の欄は空のまま。漢字やフルネームを入れない
            r = _cannot("姓・名が別々の欄ですが、送信元の氏名に姓と名の区切り(空白)がなく、分けられません")
            if r:
                return r
            continue
        if ADDR_PART.search(own) and pref:  # 住所が複数欄に分かれている形
            addr_seen += 1
            if n_addr >= 2:
                val = city if addr_seen == 1 and city else rest_addr if city else sender["住所"]
                r = put(el, val, "住所")
                if r:
                    return r
                filled.append("住所"); continue
        key = next((k for rx, k in FIELD_MAP if rx.search(lab)), None)
        if key == "郵便番号" and zip_n == 2 and sender.get(key):  # 前3桁・後4桁の2欄: それぞれの桁だけを入れる(全桁を両方に入れて切れた「1351350」を作らない)
            zip_seen += 1
            r = put(el, zip_digits[:3] if zip_seen == 1 else zip_digits[3:], "郵便番号")
            if r:
                return r
            filled.append("郵便番号"); continue
        if key and sender.get(key):
            r = put(el, fit_length(el, sender[key]) if key in ("郵便番号", "電話") else sender[key], key)
            if r:
                return r
            filled.append(key)
            generic.append(key)
        elif typ == "email" and sender.get("メール"):
            r = put(el, sender["メール"], "メール")
            if r:
                return r
            filled.append("メール")
        elif required:
            r = _cannot("必須の未知項目: " + lab[:30])
            if r:
                return r
    dup = [k for k in ("氏名", "フリガナ", "電話", "郵便番号", "会社名", "住所") if generic.count(k) > 1]
    if dup:
        return False, "同じ種類の欄が複数あり判別できない: " + "・".join(dup)
    if "本文" not in filled:
        return False, "本文を入れられない"
    return True, "入力: " + "・".join(dict.fromkeys(filled)) + (("／未入力%d件: " % len(skipped) + "、".join(skipped)) if skipped else "") + ("／姓と名は2文字ずつに分けて入れました(送信元の氏名に区切りが無いため。違うときは氏名の姓と名の間に空白を入れてください)" if used_guess else "")


# 自動記入の対応表(正本)。フォームの項目 → sender.json のキー → 見分ける手がかり。fill_form はこの表のとおりに動く。
# 表に無い必須項目は推測で埋めず、止める(本番)か、未入力として一覧に出す(手動経路)。
COVERAGE = [
    ("メール(確認用の再入力欄を含む)", "メール", "欄のラベルに メール/mail/確認、または type=email"),
    ("フリガナ", "フリガナ", "ラベルに フリガナ/カナ。姓・名が別欄なら分けて入れる(読みが未設定なら入れない)"),
    ("会社名・団体名", "会社名", "ラベルに 会社/企業/法人/団体/company"),
    ("件名・題名", "件名", "ラベルに 件名/題名/subject"),
    ("電話番号", "電話", "ラベルに 電話/tel。桁数の制限は欄の長さに合わせる"),
    ("郵便番号", "郵便番号", "ラベルに 郵便/zip"),
    ("住所(1欄・分割欄)", "住所", "ラベルに 住所/address。都道府県のプルダウンは選ぶ。複数欄に分かれていれば市区町村・番地に分ける"),
    ("氏名(1欄・姓名の分割欄)", "氏名", "ラベルに 氏名/お名前/担当者名。姓・名が別欄なら分ける"),
    ("本文(textarea)", "(送る文面)", "textarea に画面で確認した全文を入れる"),
    ("同意チェック(個人情報・規約)", "(不要)", "ラベルに 同意/承諾/プライバシー のものだけチェックする"),
    ("必須のプルダウン", "(中立の選択肢)", "「その他」「お問い合わせ」など判断のつく選択肢だけ選ぶ。つかなければ未入力として止める"),
    ("上記以外の必須項目", "(なし)", "推測で埋めない。本番の送信は止め、手動経路では未入力として理由を出す"),
]


def coverage_text():
    return "\n".join("%s ← %s(%s)" % row for row in COVERAGE)


def goto_dom(page, url, goto_ms=30000, form_ms=8000):
    """ページを開く。応答を受けた時点(commit)で進み、入力欄が現れるまでを上限つきで待つ。goto 既定の「load 完了待ち」にしない:
    終わらない画像・外部スクリプトを抱えるページ(lotus-marriage.com/contact/ など)で、load を待ち続けて項目に進めなかった(Q888)。
    domcontentloaded でも足りない(末尾の同期スクリプトが応答しないと、そのイベントも来ない)ので、欄の出現を待つ。
    接続できない・応答が来ないときは従来どおり例外のまま出す(握りつぶさない)。欄が上限までに出なければ、そのまま返し、後段の判定(フォームが見つからない)に任せる"""
    page.goto(url, timeout=goto_ms, wait_until="commit")
    try:
        page.wait_for_selector("input, textarea, select", state="attached", timeout=form_ms)
    except Exception:
        pass


def settle(page, settle_ms=10000):
    """読み込みが落ち着くのを、上限つきで待つ。上限までに落ち着かなくても失敗にせず、項目の入力へ進む"""
    try:
        page.wait_for_load_state("networkidle", timeout=settle_ms)
    except Exception:
        pass


def open_page(page, url, goto_ms=30000, settle_ms=10000, form_ms=8000):
    goto_dom(page, url, goto_ms, form_ms)
    settle(page, settle_ms)


MANUAL_WAIT_LIMIT_S = 1800  # 自動挿入で開いたフォームを待つ上限(30分)。超えたら画面を閉じて終わる(何も送らない・波2 C)
MANUAL_STOP_REASONS = {
    "stopped": "画面の「ここで止める」が押されたため、開いていたフォームの画面を閉じて終わりました。ツールは送信ボタンを押していません。ご自身で送った場合は、その送信結果を確認してください",
    "timeout": "フォームを開いてから{m}分たっても画面が閉じられなかったため、画面を閉じて終わりました。ツールは送信ボタンを押していません。ご自身で送った場合は、その送信結果を確認してください。まだ送っていなくて送るときは、もう一度「フォームで送る(自動挿入)」を押します",
}


def wait_manual_close(page, limit_s=None, stop_flag=None, step_ms=1000, clock=time.monotonic):
    """自動挿入で開いた画面が人の手で閉じられるのを待つ。上限と止める印を1秒ごとに見る。
    戻り値: "closed"(人が閉じた) / "stopped"(画面の「ここで止める」) / "timeout"(上限を超えた)"""
    limit_s = MANUAL_WAIT_LIMIT_S if limit_s is None else limit_s
    stop_flag = stop_flag if stop_flag is not None else os.environ.get("FORMLIST_MANUAL_STOP_FLAG", "")
    deadline = clock() + limit_s
    is_closed = getattr(page, "is_closed", lambda: False)
    while True:
        if is_closed():
            return "closed"
        if stop_flag and Path(stop_flag).exists():
            return "stopped"
        if clock() >= deadline:
            return "timeout"
        try:
            page.wait_for_event("close", timeout=step_ms)
            return "closed"
        except Exception:  # 1秒のうちに閉じられなかった(待ち切れの例外)。印と上限を見直す
            pass


def prefill_manual(url, sender, message, outcome=None):
    """手動経路: ブラウザを開いて入力できる項目を埋めるところまで。送信ボタンは押さない。画面を閉じるまで待つ(上限・止める印つき)。
    戻り値: (入力メモ, 未入力の一覧)。outcome(dict)を渡すと、終わり方を outcome["how"] に入れる("closed"/"stopped"/"timeout")。
    実行環境: Windows / Mac / Linux(画面が出る環境)"""
    skipped = []
    with sync_playwright() as p:
        br = p.chromium.launch(headless=False)
        try:
            page = br.new_context().new_page()
            open_page(page, url)
            ok, memo = fill_form(page, sender, message, skipped)
            how = wait_manual_close(page)  # 人が内容を確かめて、自分の手で送る。ここでは押さない
            if outcome is not None:
                outcome["how"] = how
        finally:
            br.close()
    return memo, skipped


def manual_precheck(csv_path, sender_path, message_path, company_name, use_industry=None):
    """「フォームで送る(自動挿入)」を始める前の確認(通信しない)。戻り値: (row, bodies, 問題)。問題は (理由, 直し方) か None。
    画面の入口(/api/manual)と manual_prefill_company が同じ確認を使う(始める前に理由と直し方を返すため)"""
    sender = json.loads(Path(sender_path).read_text(encoding="utf-8-sig"))
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        rows = [r for r in csv.DictReader(f) if message_adoption.norm_name(r.get("企業名")) == message_adoption.norm_name(company_name)]
    if len(rows) != 1:
        return None, None, ("指定した会社が1行に決まらないため、手動入力を始めません", "「2 結果を見る」で会社を選び直してください")
    r = rows[0]
    row = (r["企業名"], r.get("問い合わせフォームURL 無ければメール", ""), r.get("業種", ""), r.get("書き出し", ""), r.get("HP URL", ""))
    if not re.match(r"https?://", row[1]):
        return row, None, ("この会社はフォームのURLがありません(メールのみ)。手動入力の対象外です", "この会社はメールで送る方で扱います。「メールで送る」を使ってください")
    todo, bodies, rejected = prepare_message_plan([row], message_path, sender, use_industry, auto_keys=auto_draft_keys(rows))
    if rejected or len(todo) != 1:
        whys ="、".join(f"{n}: {why}" for n, _u, why in rejected)
        fix = ("「2 結果を見る」でこの会社の書き出しを入れてから、もう一度押してください(書き出しの下書きを使うこともできます)"
               if any("書き出しが空欄" in why for _n, _u, why in rejected) else "「文面」の画面で、この会社に使う文面を確かめてください")
        return row, None, ("本文を作れないため停止: " + (whys or "この会社の文面を決められません"), fix)
    return row, bodies, None


def manual_prefill_company(csv_path, sender_path, message_path, company_name, use_industry=None):
    """画面の「手で送る」。1社のフォームを開いて入力できる項目を埋め、送信ボタンは押さずに、画面を閉じるまで待つ。
    use_industry=画面③「今回使う文面」(この1回だけ・保存しない)"""
    sender = json.loads(Path(sender_path).read_text(encoding="utf-8-sig"))
    row, bodies, problem = manual_precheck(csv_path, sender_path, message_path, company_name, use_industry)
    if problem:
        print(problem[0])
        return 5
    ok_url, why_url = netguard.check_url(row[1])
    if not ok_url:
        print("宛先が公開サイトではないため開きません: " + why_url)
        return 5
    sub_ind = subject_industry(message_path, row[2], row[0], row[1], use_industry)
    eff = dict(message_adoption.effective_sender(row[0], row[1], sender, sub_ind), 件名=subject_for(row[0], row[1], sender, sub_ind))
    print(f"手動入力: {row[0]} のフォームを開きます。入力できる項目だけ自動で埋めます。送信ボタンは押しません。")
    outcome = {}
    memo, skipped = prefill_manual(row[1], eff, bodies[0], outcome)
    print("入力のメモ: " + str(memo))
    if skipped:
        print("自動で入れられなかった必須項目(手で入れてください): " + "、".join(map(str, skipped)))
    how = outcome.get("how", "closed")
    if how in MANUAL_STOP_REASONS:  # 止めた・上限を超えた。画面は最後の行を理由として出すので、理由を最後に書く(波2 C)
        print(MANUAL_STOP_REASONS[how].format(m=max(1, MANUAL_WAIT_LIMIT_S // 60)))
        return 6
    print("手動入力を終えました")
    return 0


NOT_INQUIRY_ATTR = re.compile(r"reserv|booking|review|survey|recruit|entry|newsletter|subscribe|予約|口コミ|クチコミ|アンケート|応募|エントリー|メルマガ", re.I)
INQUIRY_WORD = re.compile(r"問い?合わ?せ|contact|inquiry|enquiry|ご相談|お問合", re.I)


BODY_LABEL = re.compile(r"本文|内容|問い?合わ?せ|お問合|ご相談|ご質問|ご要望|用件|メッセージ|message|inquiry|enquiry|content|body|comment|detail|詳細", re.I)
BODY_STRONG = re.compile(r"本文|内容|message|inquiry|enquiry|content|body", re.I)
NOT_BODY_LABEL = re.compile(r"住所|address|郵便|zip|件名|subject|会社|company|お名前|氏名|電話|tel", re.I)


def message_textarea(labels):
    """フォームの複数行の欄(labels: 各欄の label_of の文字、画面の順)のうち、営業文を入れる本文の欄の番号。戻り値: (番号, 決められない理由)。
    1つだけならそれ。2つ以上なら、名前が本文らしい欄(BODY_LABEL かつ住所・件名などでない)が1つならそれ。2つ以上なら、より強い語(本文・内容・message 等)で1つに絞る。
    絞れなければ (None, 理由): 本番は押さない(違う欄に営業文を入れない)。
    陽性対照: ["ご住所", "お問い合わせ内容"] → 1。誤爆の対照: ["ご用件"] → 0(1つだけ)。["備考1", "備考2"] → None。
    原理的に取りこぼす型: 名前が画像だけ・名前の無い欄が2つ以上ある形(決められず止まる)"""
    if len(labels) == 1:
        return 0, ""
    if not labels:
        return None, "本文欄が見つからない"
    cands = [i for i, t in enumerate(labels) if BODY_LABEL.search(t or "") and not NOT_BODY_LABEL.search(t or "")]
    if len(cands) > 1:
        strong = [i for i in cands if BODY_STRONG.search(labels[i] or "")]
        cands = strong if len(strong) == 1 else cands
    if len(cands) == 1:
        return cands[0], ""
    return None, "複数行の欄が%d個あり、どれが本文の欄か決められない" % len(labels)


def pick_form(page):
    """本文欄(textarea)を持つ可視のフォームから、問い合わせ用を1つ選ぶ。戻り値: (範囲, エラー文)。
    予約・口コミ・アンケート等のフォームは選ばない。問い合わせ用が2つ以上あって決められないときも選ばない(違うフォームへ送らない)"""
    cands = {}
    for ta in page.locator("textarea:visible").all():
        form = ta.locator("xpath=ancestor::form[1]")
        if not form.count():
            cands.setdefault("page", (page, ""))
            continue
        f = form.first
        key = f.evaluate("f => { if (!f.dataset.pfk) f.dataset.pfk = String(Math.random()); return f.dataset.pfk; }")
        if key in cands:
            continue
        attrs = f.evaluate("f => [f.id, f.className, f.getAttribute('action') || ''].join(' ')")
        head = f.evaluate("f => (f.innerText || '').slice(0, 300)")
        cands[key] = (f, attrs + " " + head)
        if NOT_INQUIRY_ATTR.search(attrs):
            cands[key] = None
        elif NOT_INQUIRY_ATTR.search(head) and not INQUIRY_WORD.search(attrs + " " + head):
            cands[key] = None
    if not cands:
        return None, "本文欄が見つからない"
    ok = [v for v in cands.values() if v]
    if not ok:
        return None, "本文欄のあるフォームが予約・口コミ・アンケート用で、問い合わせ用が見つからない"
    try:
        page_ev = page.url + " " + page.title()
    except Exception:
        page_ev = page.url
    if len(ok) > 1:
        pref = [v for v in ok if v[1] and INQUIRY_WORD.search(v[1])]
        if len(pref) != 1:
            return None, "問い合わせ用の候補が複数あり決められない"
        ok = pref
    elif not INQUIRY_WORD.search((ok[0][1] or "") + " " + page_ev):  # 単独でも、問い合わせだと言える証拠(フォーム内の文言・属性・ページのURLや題名)が要る
        return None, "本文欄のあるフォームが1つあるが、問い合わせ用だと言える証拠が無い"
    return ok[0][0], ""


SEND_BTN = re.compile(r"確認|送信|送る|submit|send", re.I)
CLEAR_BTN = re.compile(r"消去|クリア|リセット|取消|取り消し|キャンセル|clear|reset|cancel", re.I)


def find_submit(page):
    scope, _ = pick_form(page)
    if scope is None:
        return None
    cands = []
    for b in scope.locator("button:visible, input[type=submit]:visible, input[type=button]:visible").all():
        label = (b.inner_text() or b.get_attribute("value") or "").strip()
        typ = (b.get_attribute("type") or "").lower()
        if typ in ("reset", "image") or BACK_BTN.search(label) or CLEAR_BTN.search(label):
            continue
        cands.append((b, label, typ))
    sends = [b for b, label, _ in cands if SEND_BTN.search(label)]
    if len(sends) == 1:
        return sends[0]
    if not sends:  # 文言で決められないときは、submit が1つだけのときに限る
        subs = [b for b, _, typ in cands if typ == "submit" or typ == ""]
        return subs[0] if len(subs) == 1 else None
    return None  # 送信らしいボタンが複数あるときは押さない


def click_submit(btn, page):
    STATE["clicked"] = True
    btn.click()
    try:
        page.wait_for_load_state("networkidle", timeout=20000)
    except Exception:
        pass  # 押したあとの待ち時間切れは失敗ではない。結果は完了画面の有無で判定する
    return True


def _new_hits(pattern, body):
    """押す前の画面に無かった文言(押したあとに新しく出たもの)だけを返す。押す前の画面を取っていなければ、全部を新しいものとして扱う"""
    before = STATE.get("before_text")
    if before is None:  # 押す前の画面が無ければ「新しく出た」と言えない。完了とも入力エラーとも言わず「不明」に倒す
        return set()
    return {m.group(0) for m in pattern.finditer(body)} - {m.group(0) for m in pattern.finditer(before)}


DONE_NEG = re.compile(r"(でき|出来)(ません|なかった)|失敗|エラー|not been sent|failed|unable", re.I)


def is_done(page):
    """押したあとに新しく出た完了の文言があり、入力欄(本文)がもう無いときだけ完了とみなす。
    入力画面や確認画面のステップ表示(「入力→確認→送信完了」)・案内文の「送信完了」は、押す前から画面にあるので数えない"""
    body = page.inner_text("body")
    return bool(_new_hits(DONE, body)) and not _new_hits(DONE_NEG, body) and page.locator("textarea:visible").count() == 0 and not _submit_still_offered(page)


# 完了画面にあってよいボタン(戻る・閉じる・同意・検索・メニュー)。これ以外のボタンが見えている画面は、まだ先がある(確認画面など)とみなす
SEND_WORD = re.compile(r"送信|送る|問い?合わせる|申し?込む|確定|submit|send", re.I)
HARMLESS_BUTTON = re.compile(r"トップ|戻る|ホーム|閉じる|メニュー|検索|同意|許可|拒否|cookie|accept|close|menu|search|top|home|back|^ok$|^x$|^×$", re.I)


def _submit_still_offered(page):
    """まだ押すボタンが出ている画面は、完了画面ではない。確認画面のステップ表示の「送信完了」(ボタンの文言が「この内容で問い合わせる」のように送信の語を含まない場合)を、送信済みにしない。
    見えて押せるボタンのうち、戻る・閉じる・同意・検索・メニュー以外があれば True。画面を読めないときは False(従来の判定に任せる)。
    完了画面に別のボタンがあって完了と判定できなくなる側(誤って「不明(要確認)」になる)は、自動で再送しないので安全側"""
    try:
        labels = page.eval_on_selector_all(
            "button:not([disabled]), input[type=submit]:not([disabled]), input[type=button]:not([disabled]), [role=button]",
            "els => els.filter(e => e.offsetParent !== null).map(e => ((e.innerText || e.value || e.getAttribute('aria-label') || '') + '').trim())")
        links = page.eval_on_selector_all(  # a タグ・画像ボタンは、送信の語を含むものだけ数える(完了画面のふつうのリンクで「不明」にしない)
            "a, input[type=image]:not([disabled])",
            "els => els.filter(e => e.offsetParent !== null).map(e => ((e.innerText || e.value || e.getAttribute('alt') || e.getAttribute('aria-label') || '') + '').trim())")
    except Exception:
        return False
    return any(l and not HARMLESS_BUTTON.search(l) for l in labels) or any(l and SEND_WORD.search(l) and not BACK_BTN.search(l) for l in links)


# 送信後も本文欄が残っていて、入力エラーの表示がある。「不明」と分けて記録する(先方に届いていない可能性が高いが、自動では再送しない)
INPUT_ERROR = re.compile(r"必須項目|必須です|入力(して|を)ください|入力されていません|未入力|正しく入力|正しい形式|入力内容に(誤り|不備)|入力エラー|エラーが(あります|ございます|発生)|is required|please (enter|fill)|invalid", re.I)
INPUT_ERROR_RESULT = "入力エラー(要確認)"


SUCCESS_HINT = re.compile(r"送信(さ)?れました|送信しました|送信完了|ありがとうございました|has been sent|was sent|successfully|thank you", re.I)


def has_input_error(page):
    """送信ボタンを押したあと、本文欄がまだ見えていて、押す前には無かった入力エラーの文言が新しく出ている。
    成功らしい文言も新しく出ているとき(Contact Form 7 型の「メッセージは送信されました」で本文欄が残る等)は、
    入力エラーと言い切れないので False(「不明」に倒す)。判別できなければ False"""
    try:
        if page.locator("textarea:visible").count() == 0:
            return False
        body = page.inner_text("body")
        return bool(_new_hits(INPUT_ERROR, body)) and not _new_hits(SUCCESS_HINT, body)
    except Exception:
        return False


CONFIRM_TEXT = re.compile(r"入力内容(の)?(ご)?確認|内容(を|に)?(ご)?確認|以下の内容で|この内容で|確認画面|confirm", re.I)
BACK_BTN = re.compile(r"戻る|修正|back", re.I)


def confirm_button(page, before_url, message=""):
    """1回目のクリック後が確認画面だと言えるときだけ、2回目に押す送信ボタンを返す。言えなければ None(押さない)。
    確認画面の条件: 本文欄がもう無い(入力エラー・処理中のフォームではない) かつ 確認の文言がある かつ
    「戻る/修正」ボタンと「送信」ボタンが両方ある。入力エラーのまま同じフォームに居るときは押さない"""
    try:
        if page.locator("textarea:visible").count() != 0:
            return None
        body_text = page.inner_text("body")
        if not CONFIRM_TEXT.search(body_text):
            return None
        if _new_hits(DONE, body_text):  # 押したあとに「送信しました」等が新しく出た。受け付け済みの恐れがあるので二度押さない
            return None
        snippet = re.sub(r"\s+", "", message)[:20]
        if snippet and snippet not in re.sub(r"\s+", "", body_text):  # 確認画面なら、入れた本文がそのまま表示されている
            return None
        btns = page.locator("button:visible, input[type=submit]:visible, input[type=button]:visible, input[type=image]:visible, a:visible")
        labels = [(b, (b.inner_text() or b.get_attribute("value") or b.get_attribute("alt") or "").strip()) for b in btns.all()]
        if not any(BACK_BTN.search(t) for _, t in labels):
            return None
        sends = [b for b, t in labels if re.search(r"送信|送る|submit|send", t, re.I) and not BACK_BTN.search(t)]
        return sends[0] if len(sends) == 1 else None
    except Exception:
        return None


_SEND_GATE = None


def set_send_gate(gate):
    """送らない会社と送信状態の正本(DB)を関門にする。画面(app.py)から起動したときは必ずこれを使う(--ng-state-db)。
    None のときはテキストのNGリストと送信状態.db(コマンドから試すとき・テスト用)"""
    global _SEND_GATE
    prev = _SEND_GATE
    _SEND_GATE = gate
    if getattr(gate, "db_path", None):  # 同じ会社の14日・2回の数え方で、「送信試行」が押されたかをこのDBでも確かめる
        send_rules.register_send_db(gate.db_path)
    return prev


def _gate_is_ng(gate, urls):
    if gate is not None:
        return gate.is_ng([u for u in urls if u])
    return any(ng_list.is_ng(u) or ng_list.is_ng_form(u) for u in urls if u)


def _gate_reserve(gate, urls, name):
    if gate is not None and hasattr(gate, "reserve_send"):
        return gate.reserve_send(urls, name)
    token = gate.reserve(urls, name) if gate is not None else state.reserve(urls, name)
    if token:
        return token, None
    return None, ("スキップ", "このフォームは別の実行が送信中か送信済み(送らない)")


def _gate_start_click(gate, urls, token, name=""):
    if gate is not None and hasattr(gate, "start_click_send"):
        return gate.start_click_send(urls, token, name)
    ok = gate.start_click(urls, token, name) if gate is not None else state.start_click(urls, token, name)
    if ok:
        return True, None
    return False, ("スキップ", "確保が別の実行へ引き継がれたため送らない")


def _gate_mark(gate, urls, result_state, memo, token, name=""):
    if gate is not None:
        return gate.mark(urls, result_state, memo, token, name)
    return state.mark(urls, result_state, memo, token, name)


def _gate_ng_result():
    return "要手動", "送信の直前にNGリストへ追加されていたため送らない"


def send_one(page, name, url, sender, message, do_send, hp=""):
    if do_send:
        message_adoption.validate_send(name, url, message, sender)
    else:
        message_adoption.validate_body(name, url, message, sender)
    sender = message_adoption.effective_sender(name, url, sender)
    gate = _SEND_GATE
    STATE["clicked"] = False  # 前の会社のクリックを持ち越さない(goto が失敗しても、押していない会社を「不明」にしない)
    STATE["gate"] = gate
    STATE["token"] = None
    STATE["before_text"] = None
    STATE["targets"] = [url]
    ok_url, why_url = netguard.check_url(url)
    if not ok_url:
        return "要手動", "宛先が公開サイトではないため開かない: " + why_url
    goto_dom(page, url)
    message_adoption.validate_destination(name, url, page.url)
    settle(page, 20000)  # 落ち着かないページでも上限で進む(以前は時間切れの例外で、その会社が止まった)
    refuse = site_checker.refuse_in(page.inner_text("body"))  # フォーム自体の「営業お断り」。入力より前に見る
    if refuse:
        return "お断り表示(送らない)", refuse.group(0)[:40]
    kind, kind_why = site_checker.form_kind_result(site_checker.BeautifulSoup(page.content(), "html.parser"), page.url, page.title())  # 一覧作成と同じ判定を、いま開いているフォームにも掛ける
    if kind in ("purpose", "unknown"):
        return "要手動", ("用途限定のフォーム(営業の送り先にしない)" if kind == "purpose" else "フォームの用途を判定できない") + ": " + kind_why
    if placeholders.leftovers(sender.get("件名", "").replace("{企業名}", MASK), allow_heading=False):  # 会社名(【公式】など)の部分は見ない
        return "要手動", "件名に置き換わらない仮の文字が残っている"
    sender = dict(sender, 件名=sender.get("件名", "").replace("{企業名}", name))  # 件名にも会社名を差し込む
    ok, memo = fill_form(page, sender, message)
    SHOTS.mkdir(parents=True, exist_ok=True)
    shot = SHOTS / (time.strftime("%Y%m%d_%H%M%S_") + re.sub(r'[\\/:*?"<>|#\s]', "_", name)[:30] + ".png")
    page.screenshot(path=str(shot), full_page=True)
    if not ok:
        return "要手動", memo
    if not do_send:
        return "試走OK", memo + "（送信ボタンは押していない）"
    btn = find_submit(page)
    if btn is None:
        return "要手動", "送信ボタンが見つからない"
    late = send_rules.window_refusal()  # ページを開くあいだに送れる時間を過ぎていたら押さない
    if late:
        return "要手動", late + "(送れる時間を過ぎたため、送信ボタンは押していない。次の平日の時間内に送れます)"
    if _gate_is_ng(gate, [url, page.url, hp]):  # 長い送信の途中で追加されたNGも、押す直前に見る(会社のHPのドメインも)
        return _gate_ng_result()
    if state.hit(sent_urls(results_only=True) | state.blocked_keys(), [url, page.url], name):  # 会社名＋リダイレクト後のURLの複合鍵と、URLのみの旧鍵で止める  # 画面版・コマンド版のどちらで押したものも、送信ログの結果行で止める
        return "スキップ", "このフォームは送信ログに結果(送信済み・不明・入力エラー)があるため送らない"
    return _press(page, name, url, message, hp, gate, btn, memo, shot)


def _press(page, name, url, message, hp, gate, btn, memo, shot):
    token, refusal = _gate_reserve(gate, [url, page.url], name)
    if not token:  # 別のプロセスが同じフォームを送信中か送信済み
        return refusal
    STATE["token"] = token
    log_row([now(), name, url, "送信試行", "送信ボタンを押す直前に記録(二重送信を防ぐ)"])  # 書けなければここで止まり、送らない(状態は「準備」のまま=押していない)
    targets_now = [url, page.url]
    STATE["targets"] = targets_now
    if _gate_is_ng(gate, targets_now + [hp]):  # ログ書き込みの間に追加されたNGも、押す直前にもう一度見る
        return _gate_ng_result()
    started, refusal = _gate_start_click(gate, targets_now, token, name)
    if not started:  # ログ書き込み等に時間がかかり、確保が別の実行へ引き継がれていたら押さない
        return refusal
    try:
        before = page.url
        try:
            STATE["before_text"] = page.inner_text("body")  # 押す前の画面。押したあとに新しく出た文言だけを完了・入力エラーの根拠にする
        except Exception:
            STATE["before_text"] = None
        click_submit(btn, page)
    except Exception:
        if not STATE.get("clicked"):  # 「クリック開始」にしたが、ボタンを押す前に落ちた。準備に戻す(押していない会社を14日・2回に数えない)
            _gate_mark(gate, targets_now, state.PREPARED, "押す前に止まった(クリック開始のあと、ボタンを押す前の例外)", token, name)
        raise
    note = ""
    nxt = confirm_button(page, before, message)  # 確認画面の判定を、完了の判定より先に行う(確認画面の案内文の「送信完了」を完了にしない)
    stuck = False
    if nxt is not None and _gate_is_ng(gate, targets_now + [page.url, hp]):  # 確認画面にいるあいだに別経路で追加されたNGも、本送信の直前に見る
        final = ("要手動", memo + " 確認画面の送信ボタンを押す直前にNGリストへ追加されていたため、2回目(本送信)を押していない")
        _gate_mark(gate, targets_now, final[0], final[1], token, name)
        return final
    if nxt is not None:  # 確認画面だと識別できたときだけ、もう一段押す
        try:
            STATE["before_text"] = page.inner_text("body")  # 確認画面の案内文・ステップ表示も「押す前」に含める
        except Exception:
            STATE["before_text"] = None
        nxt.click()
        try:
            page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            pass
        if confirm_button(page, before, message) is not None:  # 押したのに確認画面のまま(確認ダイアログ・同意未チェック・CAPTCHA等)
            stuck = True
            note = " 確認画面の送信ボタンを押したが確認画面のまま"
    elif not is_done(page):
        note = " 確認画面かどうか判別できず、再クリックしていない"
    page.screenshot(path=str(shot.with_name(shot.stem + "_送信後.png")), full_page=True)
    if not stuck and is_done(page):
        final = ("送信済み", memo)
    elif not stuck and has_input_error(page):
        final = (INPUT_ERROR_RESULT, memo + " 送信後もフォームが残り、入力エラーの表示がある。先方に届いていない可能性が高いが、自動では再送しない" + note)
    else:
        final = ("不明(要確認)", memo + " 完了画面の文言を確認できず" + note)
    _gate_mark(gate, targets_now, final[0], final[1], token, name)
    return final


BROWSER_MAX_BYTES = 30_000_000  # ブラウザ側の1通信の上限。申込フォームのページとして十分な大きさ


def block_internal(route):
    """ブラウザが出す全ての通信を、1件ずつ確かめてから通す。
    宛先の名前を引いて、内部・私設のアドレス(localhost.・nip.io 型の名前・古い書き方のIP・IPv6 埋め込みを含む)なら止める。引けない名前も止める。
    転送(3xx)はここでは自動で辿らず、転送先を確かめてからブラウザに返す(ブラウザは転送先へ改めて出すので、そこでもこの関門を通る)"""
    url = route.request.url
    if not url.startswith(("http://", "https://")):
        return route.continue_()  # data: blob: about: など。ネットワークには出ない
    ok, _why = netguard.check_url_cached(url, strict=True)
    if not ok:
        return route.abort()
    try:
        resp = route.fetch(max_redirects=0)
    except Exception:
        return route.abort()
    try:
        if int(resp.headers.get("content-length", "0")) > BROWSER_MAX_BYTES:
            return route.abort()  # 巨大な応答はメモリに溜めない
    except ValueError:
        return route.abort()
    loc = resp.headers.get("location")
    if 300 <= resp.status < 400 and loc:
        from urllib.parse import urljoin
        ok2, _why2 = netguard.check_url_cached(urljoin(url, loc), strict=True)
        if not ok2:
            return route.abort()
    route.fulfill(response=resp)


def block_ws(ws):
    """WebSocket はこの道具の用途で要らない。何もしない=サーバーへつながない(つなぐ処理を書かなければ、ページ側の接続は実在せず、どこにも出ない。
    ws.close() を呼ぶと同期 API では止まるので呼ばない。実測: 登録しないと内部サーバーに /ws が届く)"""
    return None


def plain_failure(e):
    """押す前に止まった理由を、利用者の言葉と原文で"""
    raw = repr(e)[:120]
    if "Timeout" in raw:
        return "ページを開けないか、時間内に表示されませんでした。手で開いて送ってください。原文: " + raw
    if "ERR_NAME_NOT_RESOLVED" in raw or "ERR_CONNECTION" in raw or "net::" in raw:
        return "このページにつながりませんでした(アドレスが変わったか、サイトが止まっている)。原文: " + raw
    return "途中で止まりました。手で開いて送ってください。原文: " + raw


def positive_int(s):
    """--max は1以上の整数だけ。負数は Python のスライスで「最後の1社以外」になり、大量送信になる"""
    if not re.fullmatch(r"\d+", s.strip()) or int(s) < 1:
        raise argparse.ArgumentTypeError(f"--max は1以上の整数で指定してください(指定: {s})")
    return int(s)


def check_adopted_message(csv_path, sender_path, message_path, company_name):
    """本文だけを検査。NG・送信履歴・企業適格性は未検証。ブラウザ/DBには触れない。"""
    sender = json.loads(Path(sender_path).read_text(encoding="utf-8-sig"))
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        rows = [r for r in csv.DictReader(f) if message_adoption.norm_name(r.get("企業名")) == message_adoption.norm_name(company_name)]
    if len(rows) != 1:
        print("指定企業が1行に確定しないため本文検査を停止")
        return 5
    r = rows[0]
    row = (r["企業名"], r.get("問い合わせフォームURL 無ければメール", ""), r.get("業種", ""), r.get("書き出し", ""), r.get("HP URL", ""))
    try:
        if message_adoption.case_for(row[0], row[1]) is None:
            raise message_adoption.AdoptionError("採用記録のない企業は本文検査対象外")
        todo, bodies, rejected = prepare_message_plan([row], message_path, sender, auto_keys=auto_draft_keys(rows))
        if rejected or len(todo) != 1:
            print("本文生成を停止:", rejected)
            return 5
        body = bodies[0]
        effective = message_adoption.effective_sender(row[0], row[1], sender)
        print("本文検査のみ・企業適格性未検証・送信しません")
        print("件名: " + effective.get("件名", "").replace("{企業名}", row[0]))
        print(body)
        print("採用本文・差込・送信者照合: PASS")
        message_adoption.validate_send(row[0], row[1], body, sender)
        print("実送信承認あり（検査終了・送信動作なし）")
        return 0
    except message_adoption.AdoptionError as exc:
        print("停止:", str(exc))
        return 4


def _unlisted_reasons(csv_path, only, found_names, scan_reasons):
    """指定された会社のうち、メール対象に入らなかった会社の {name, url, text}。理由は走査で付いたもの、無ければ判定からの説明"""
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    out, seen = [], set()
    for r in rows:
        name = r.get("企業名", "")
        if channel_choice.company_key(name, r.get("HP URL", "")) not in only or name in found_names or name in seen:
            continue
        seen.add(name)
        verdict = (r.get(formlist.EXTRA_COLS[0]) or "").strip()
        why = scan_reasons.get(name) or ("メールアドレスが見つかっていません(判定: " + (verdict or "未判定") + ")。フォームで送る会社です" if not _mail_of(r) else "メールで送る対象に入っていません(判定: " + (verdict or "未判定") + ")")
        out.append({"name": name, "url": _mail_of(r), "text": why})
    return out


def build_mail_plan(csv_path, include_supplemented, gate, max_count, message_path, sender, only=None, ignore_choice=False):
    """メール対象(フォーム無し・公開アドレスあり)の送る計画。文面は業種別を土台に会社ごとに生成し、件名は本文1行目の「件名:」、
    無ければ業種別・送信元設定の件名。仮の文字が残る・件名が空・連絡先が無い会社は、理由つきで外す(止めずに次へ)"""
    mail_channel = _mail_channel()
    found, scan_skips = _mail_scan(csv_path, include_supplemented, gate, ignore_choice)
    targets_ = [t for t in found if channel_choice.company_key(t[0], t[4]) in only] if only else found  # 選んだ会社は書いたままの会社名の鍵で照合する(表記ゆれをそろえた鍵で選ぶと、選んでいない別会社まで入る)
    todo, bodies, rejected = prepare_message_plan(targets_, message_path, sender)
    skipped = [{"name": n, "url": u, "text": "書き出しが空です" if "書き出し" in w else w} for n, u, w in rejected]
    if only:  # 画面で指定したのに対象にならなかった会社は、黙って消さず理由を出す(文面が出ない理由が分からなくなる)
        skipped += _unlisted_reasons(csv_path, only, {t[0] for t in found}, {n: why for n, _a, why in scan_skips})
    words = placeholders.sample_words()
    headings = placeholders.heading_words(words=words)
    settings_error = ""
    try:
        settings = mail_channel.load_settings()
    except mail_channel.MailError as e:
        settings, settings_error = None, str(e)  # 確認の段階では無くても出せる(本番の前に必ず要る)。あれば実際の送信元を確認番号に入れる
    identity = mail_channel.sender_identity(settings, sender)
    keep, keep_bodies, subjects = [], [], []
    for row, body in zip(todo, bodies):
        name, addr, ind, opener = row[0], row[1], row[2], row[3]
        line_subject, text = mail_channel.split_subject(body)
        subject = line_subject or subject_for(name, addr, sender, subject_industry(message_path, ind, name, addr))
        why = ""
        if not subject.strip():
            why = "件名が空です(文面の1行目の「件名:」か、送信元の件名が要ります)"
        elif placeholders.leftovers(_masked(subject, name), words, allow_heading=False):
            why = "件名に置き換わらない仮の文字が残っています"
        elif body_leftovers(text, name, opener, words, headings):
            why = "文面に置き換わらない仮の文字が残っています"
        elif not CONTACT.search(text):
            why = "文面に送信者の連絡先(メールか電話)が入っていません"
        else:
            missing = send_rules.legal_missing(dict(sender, 署名=text))  # 署名の欄ではなく、実際に送る本文を見る
            mismatch = send_rules.signature_mismatch(dict(sender, 署名=text))
            if missing:
                why = "送る本文に法定表示が足りません: " + "、".join(m.split("(")[0] for m in missing)
            elif mismatch:
                why = "送る本文の連絡先が送信元の設定と食い違っています: " + "、".join(k for k, _v in mismatch)
            elif optout_destination_missing(text, sender):
                why = "送る本文の配信停止の案内の近くに、受信拒否の連絡先(送信元のメールアドレスかURL)がありません"
            else:
                try:
                    mail_channel.build_message(settings or {}, sender, addr, subject, text)  # 送る段階で落ちる宛先・件名(特殊な改行文字など)を確認で外す
                except (mail_channel.MailError, ValueError) as e:
                    why = "メールを組み立てられません: " + str(e)  # 原文を切らない(理由が途中で切れて読めなくなるのを防ぐ)
        if why:
            skipped.append({"name": name, "url": addr, "text": why})
            continue
        keep.append(row)
        keep_bodies.append(text)
        subjects.append(subject)
    if max_count is not None:  # フォームの build_plan と同じく、送れない会社を外したあとで切る
        keep, keep_bodies, subjects = keep[:max_count], keep_bodies[:max_count], subjects[:max_count]
    digest =hashlib.sha256(json.dumps({"channel": "mail", "rows": [(r[0], r[1], s, b) for r, s, b in zip(keep, subjects, keep_bodies)], "sender": sender, "identity": identity},
                                       ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest() if keep else None
    return {"todo": keep, "bodies": keep_bodies, "subjects": subjects, "skipped": skipped, "digest": digest, "identity": identity, "settings_error": settings_error}



STOP_ENV = "FORMLIST_SEND_STOP_FLAG"  # 画面の「ここで止める」が置く印のファイル。ある間は、次の会社に進まない(今の1社は終える)


def stop_requested():
    p = os.environ.get(STOP_ENV)
    return bool(p) and os.path.exists(p)


def pause(sec):
    """会社と会社の間の待ち。止める指示が出たら、待ちの途中でも切り上げる(1秒ごとに見る)"""
    left = sec
    while left > 0:
        if stop_requested():
            return
        step = min(1.0, left)
        time.sleep(step)
        left -= step


def stop_notice(i, total):
    """止める指示で次の会社に進まないときの1文(画面はこの文を見て「止めました」と出す)。i は次に送るはずだった会社の番号"""
    return f"止める指示があったため、ここで止めます。残り{total - i + 1}社には送っていません(次の「送る内容を出す」に、残りの会社が出ます)"


def run_mail(a, sender, gate):
    """--channel mail。確認(--preview か付けない)は送らず全文と確認番号を出す。本番(--send)はフォームと同じ承認の鍵が要る。
    会社ごとに、時刻・同じ会社の間隔・NGをもう一度見て、1通ずつ個別に送る。1社の失敗は飛ばして理由を記録し、SMTPの設定の失敗は全体を止める"""
    mail_channel = _mail_channel()
    only = set(getattr(a, "only_company", None) or []) or None  # 画面で選んだ会社だけ(無ければ対象の全社)
    plan = build_mail_plan(a.csv, a.include_supplemented, gate, a.max, a.message, sender, only=only)
    for s in plan["skipped"]:
        print(f"送らない会社: {s['name']} <{s['url']}>  {s['text']}")
    todo, bodies, subjects = plan["todo"], plan["bodies"], plan["subjects"]
    print(f"メール対象 {len(todo)}社（フォーム無し・公開アドレスあり・お断り表示なし・送信ログに無い）")
    if not todo:
        return 0
    legal = send_rules.legal_missing(sender)
    if not a.send:
        if legal:
            print("注意: 署名に次の表示がありません。このままでは本番で送れません(特定電子メール法): " + "、".join(legal))
        for (name, addr, ind, _o, _hp), subject, body in zip(todo, subjects, bodies):
            print(f"\n===== 送る文面 {name} <{addr}>（業種「{ind or '指定なし'}」）=====\n件名: {subject}\n{body}=====")
        who = plan["identity"]
        print(f"\n送信者: {sender['会社名']} {sender['氏名']} {sender['メール']}")
        print("実際の送信元(SMTP): " + (f"{who['from_name']} <{who['from_addr']}> / {who['host']}:{who['port']}({who['security']})" if who else "未設定または不備(" + (plan["settings_error"] or "smtp.json がありません") + ")。本番の前に設定が要ります"))
        print(f"以上 {len(todo)}社が送信対象です（まだ送っていません）。\n確認番号: {plan['digest']}")
        return 0
    import approval
    if legal:
        print("署名に次の表示がないため、送りません(特定電子メール法): " + "、".join(legal))
        return 1
    late = send_rules.window_refusal()
    if late:
        print(late)
        return 6
    if a.expect and a.expect != plan["digest"]:
        print("送る内容を出したあとで、送る会社・文面・送信元のどれかが変わりました。送らずに止めます。もう一度「送る内容を出す」を押します")
        return 4
    if not (a.expect and approval.consume_ticket(approval.env_token(), a.expect)):
        print("本番の送信は、ツールの画面で人が全文を確認して承認したあとにだけ始められます。このコマンドからは送れません")
        return 5
    try:
        settings = mail_channel.load_settings()
    except mail_channel.MailError as e:
        print(str(e))
        return 1
    if mail_channel.sender_identity(settings, sender) != plan["identity"]:  # 確認のあとで smtp.json の送信元・接続先が変わった
        print("確認のあとで、メール送信の設定(送信元・接続先)が変わりました。送らずに止めます。もう一度「送る内容を出す」を押します")
        return 4
    if input("送ってよければ「送信」と入力してください > ").strip() != "送信":
        print("中止しました")
        return 0
    ok, memo = mail_channel.check_login(settings)  # 1通も書く前に、接続と認証だけ試す(失敗でどの会社も「送った」扱いにしない)
    if not ok:
        print(memo)
        print("メール送信の設定を直してから、もう一度やり直してください(送信ログには何も書いていません)")
        return 3
    results = []
    for i, ((name, addr, ind, opener, hp), subject, body) in enumerate(zip(todo, subjects, bodies), 1):
        if stop_requested():
            print(stop_notice(i, len(todo)))
            break
        stop = send_rules.window_refusal()
        if stop:
            print(f"{stop}。残りの会社には送らず、ここで止めます")
            break
        label = message_label(a.message, name, MAILTO + addr, ind)
        again = send_rules.company_refusal(LOG, name, "", hp)
        if again:
            res, memo = "要手動", "同じ会社のため送りません: " + again
        elif _mail_is_ng({"HP URL": hp, "企業名": name}, addr, gate):
            res, memo = "要手動", "NGリストに入ったため送りません"
        else:
            try:
                msg = mail_channel.build_message(settings, sender, addr, subject, body)
            except (mail_channel.MailError, ValueError) as e:
                res, memo = "要手動", str(e)  # 原文を切らない
            else:
                try:
                    aid = secrets.token_hex(4)  # この試行の印。送信関数が「送っていない」と返した失敗の行にだけ同じ印を書く(send_rules.pressed_rows が、印の合う失敗の行があるときだけこの試行を外す)
                    claimed = claim_mail_attempt([now(), name, MAILTO + addr, "送信試行", send_rules.attempt_memo(subject, aid), label], addr)  # 送る前に書く: 確認と書き込みは同じ鍵の中。落ちても二重に送らない
                except LogError as e:
                    print("送信ログに書けません（Excelで開いていませんか）。二重送信を防ぐため、ここで止めます:", e)
                    return 2
                if not claimed:
                    res, memo = "要手動", "このアドレスには送信の記録があるため送りません"
                else:
                    ok, memo = mail_channel.send(settings, msg)
                    res = "送信済み" if ok else ("不明(要確認)" if memo.startswith("不明") else "要手動")
                    setting_failure = not ok and mail_channel.is_setting_failure(memo)
                    if res == "要手動":  # 送信関数が送っていないと返した失敗。この試行の印を付ける(関門・組み立ての要手動には付かない)
                        memo = send_rules.not_sent_memo(memo, aid)
                    if setting_failure:
                        try:
                            log_row([now(), name, MAILTO + addr, res, memo, label])
                        except LogError as e:
                            print("送信ログに書けません（Excelで開いていませんか）。止めます:", e)
                            return 2
                        print(f"[{i}/{len(todo)}] {res}  {name}  {memo}\nメール送信の設定の失敗のため、残りの会社には送らず、ここで止めます")
                        return 3
        results.append(res)
        print(f"[{i}/{len(todo)}] {res}  {name}  {memo}")
        try:
            log_row([now(), name, MAILTO + addr, res, memo, label])
        except LogError as e:
            print("送信ログに書けません（Excelで開いていませんか）。二重送信を防ぐため、ここで止めます:", e)
            return 2
        if i < len(todo):
            pause(random.uniform(30, 60))
    c = Counter(results)
    print(f"\n結果の集計（全{len(results)}社中）: " + " / ".join(f"{k} {v}社" for k, v in c.items()) + f"\n\n記録: {LOG}")
    return 0


def preview_event_notice(sender, message_path, todo):
    """送る内容を出す(--preview)の先頭に出す、催しを開く提案の注意(無ければ空)。対象の各社が実際に使う文面の本文(業種ごと・パターン・標準)で決める"""
    import philosophy
    try:
        texts = [pick_message(message_path, row[2]) for row in todo]
    except (OSError, ValueError):
        texts = []
    return philosophy.event_offer_notice(sender, texts)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv")
    ap.add_argument("--sender", required=True)
    ap.add_argument("--message", required=True)
    ap.add_argument("--send", action="store_true", help="本番送信。付けなければ試走")
    ap.add_argument("--preview", action="store_true", help="送る対象と各社の文面の全文を出して終わる(送らない・ブラウザも開かない)")
    ap.add_argument("--max", type=positive_int, default=None, help="送る社数。付けなければ対象の全社(固定の上限は無い)")
    ap.add_argument("--expect", help="確認(--preview)が出した確認番号。本番で送る会社・全文・送信元が、これと違えば送らずに止める")
    ap.add_argument("--include-supplemented", action="store_true", help="検索で補ったHPの会社も対象にする(別会社の恐れあり)")
    ap.add_argument("--ng-state-db", help="Explicit isolated NG/state DB used by the UI handoff; omitted keeps the normal text NG/state defaults.")
    ap.add_argument("--only-company", action="append", default=None, help="--channel mail のとき、この会社の鍵(画面が渡す。company_key)だけを対象にする(何度でも指定できる)")
    ap.add_argument("--channel", choices=("form", "mail"), default="form", help="mail=フォームの無い会社へメールで1通ずつ送る(smtp.json が要る)。付けなければフォーム")
    ap.add_argument("--use-industry", default=None, help="画面③「今回使う文面」の業種名(基本の文面は default)。この1回だけ。会社ごとの指定がある会社には効かず、何も保存しない")
    ap.add_argument("--manual-company", help="画面の「手で送る」。この会社のフォームを開いて入力だけ自動で行う(送信ボタンは押さない)")
    ap.add_argument("--check-message-name", help="採用済み企業1社の本文検査のみ。NG/履歴/企業適格性は未検証。DB・ブラウザ・送信動作なし")
    a = ap.parse_args()
    if a.send:  # 画面を通らない直接実行でも、利用許可の確認を通す(本番送信だけ。試走・確認は止めない)
        import license_check
        ok, why = license_check.gate()
        if not ok:
            print(why)
            return 7
    if a.use_industry is not None and not a.manual_company:
        ap.error("--use-industry は --manual-company と一緒にだけ使えます(それ以外の送信では、黙って無視しないため止めます)")
    if a.manual_company:
        if a.send or a.preview:
            ap.error("--manual-company は --send/--preview と併用できません")
        return manual_prefill_company(a.csv, a.sender, a.message, a.manual_company, _use_industry(a.use_industry))
    if a.check_message_name is not None:
        if not a.check_message_name.strip():
            ap.error("--check-message-name に企業名が必要です")
        if a.send or a.preview or a.ng_state_db:
            ap.error("--check-message-name は --send/--preview/--ng-state-db と併用できません")
        return check_adopted_message(a.csv, a.sender, a.message, a.check_message_name)
    gate = None
    if a.ng_state_db:
        gate = NgStateStore(a.ng_state_db)
        set_send_gate(gate)
    sender = json.loads(Path(a.sender).read_text(encoding="utf-8-sig"))
    problems = send_rules.sender_problems(sender)  # 画面・保存・MCP と同じ関門(欄の名前つき)。文面が使う資料URLは、下の build_plan が会社ごとに見る
    if problems:
        print("送信元に、送る前に直すところがあります: " + " / ".join(p["text"] for p in problems))
        return 1
    if a.channel == "mail":
        try:
            _mail_channel()
        except ImportError:
            print("メールでの送信は、この版ではまだ使えません(フォームの無い会社には、いまはメールでは送りません)")
            return 1
        return run_mail(a, sender, gate)
    plan = build_plan(a.csv, a.include_supplemented, gate, a.max, a.message, sender, apply_rules=bool(a.send or a.preview))
    for s in plan["skipped"]:
        print(f"送らない会社: {s['name']}  {s['text']}")
    todo, bodies = plan["todo"], plan["bodies"]
    print(f"対象 {len(todo)}社（フォームあり・お断り表示なし・送信ログに無い{'・検索で補ったHPを含む' if a.include_supplemented else '・検索で補ったHPは除く'}）")
    if not todo:
        return 0
    got = plan["digest"]
    if a.send and a.expect and got != a.expect:  # 確認のあとで、送る会社・文面・送信元が変わった。確認していない相手に送らない
        print("送る内容を出したあとで、送る会社・文面・送信元のどれかが変わりました。送らずに止めます。もう一度「送る内容を出す」を押します")
        return 4
    if a.send:
        try:
            for row, body in zip(todo, bodies):
                message_adoption.validate_send(row[0], row[1], body, sender)
        except message_adoption.AdoptionError as exc:
            print(str(exc))
            return 4
    legal = send_rules.legal_missing(sender)
    if a.preview and legal:
        print("注意: 署名に次の表示がありません。このままでは本番で送れません(特定電子メール法): " + "、".join(legal))
    if a.preview:
        note = preview_event_notice(sender, a.message, todo)
        if note:  # 画面を見ない人(Claude Code・MCP)にも、まだ選んでいないことが送る内容の前に届く
            print("注意: " + note)
        for (name, url, ind, opener, _hp), body in zip(todo, bodies):
            print(f"\n===== 送る文面 {name}（業種「{ind or '指定なし'}」）=====")
            print("件名: " + subject_for(name, url, sender, subject_industry(a.message, ind, name, url)))
            print(body + "=====")
        print(f"\n送信者: {sender['会社名']} {sender['氏名']} {sender['メール']}\n以上 {len(todo)}社が送信対象です（まだ送っていません）。")
        print(f"確認番号: {got}")
        return 0
    if a.send:
        # 本番は、ツールの画面で人が承認したあとに発行される使い切りの鍵が要る。コマンドの直接実行では送れない
        import approval
        if legal:
            print("署名に次の表示がないため、送りません(特定電子メール法): " + "、".join(legal) + "。送信元の署名を直してから、もう一度「確認する」からやり直してください")
            return 1
        late = send_rules.window_refusal()
        if late:
            print(late)
            return 6
        if not (a.expect and approval.consume_ticket(approval.env_token(), a.expect)):
            print("本番の送信は、ツールの画面（または AI から formlist_send）で、人が全文を確認して承認したあとにだけ始められます。このコマンドからは送れません")
            return 5
        for (name, url, ind, opener, _hp), body in zip(todo, bodies):
            print(f"\n===== 送る文面 {name}（業種「{ind or '指定なし'}」）=====")
            print("件名: " + subject_for(name, url, sender, subject_industry(a.message, ind, name, url)))
            print(body + "=====")
        print(f"送信者: {sender['会社名']} {sender['氏名']} {sender['メール']}\n{len(todo)}社へ送ります。")
        if input("送ってよければ「送信」と入力してください > ").strip() != "送信":
            print("中止しました")
            return 0
    with sync_playwright() as p:
        br = p.chromium.launch(headless=True)
        ctx = page = None
        results = []
        for i, (name, url, ind, opener, hp) in enumerate(todo, 1):
            if a.send and stop_requested():
                print(stop_notice(i, len(todo)))
                break
            if a.send:  # 1社ごとに、時刻・同じ会社の間隔をもう一度見る(待ち時間や並行実行の間に変わるため)
                stop = send_rules.window_refusal()
                if stop:
                    print(f"{stop}。残りの会社には送らず、ここで止めます")
                    break
                again = send_rules.company_refusal(LOG, name, url, hp)
                if again:
                    print(f"[{i}/{len(todo)}] 同じ会社のため送りません: {name}  {again}")
                    continue
            STATE["clicked"] = False
            STATE["gate"] = _SEND_GATE
            STATE["token"] = None
            STATE["targets"] = [url]
            body = bodies[i - 1]
            if body_leftovers(body, name, opener):  # 置き換わらない記号・見本の仮の文字が残った文面は送らない(build_plan で外しているが、押す前にもう一度見る)
                res, memo = "要手動", "文面に置き換わらない仮の文字が残っているので送らない(フォームは開いていない)"
            elif not CONTACT.search(body):  # 送信者の連絡先が最終の本文に無い(署名の設定は有っても、文面から消えている)
                res, memo = "要手動", "文面に送信者の連絡先(メールか電話)が入っていない"
            else:
                try:
                    if ctx is not None:
                        ctx.close()  # 会社ごとに新しい状態で始める(cookie・保存された下書き・同意状態を次の会社へ持ち越さない)
                    ctx = br.new_context(user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120 Safari/537.36", service_workers="block")
                    ctx.route("**/*", block_internal)
                    ctx.route_web_socket("**/*", block_ws)
                    page = ctx.new_page()
                    res, memo = send_one(page, name, url, message_adoption.effective_sender(name, url, sender, subject_industry(a.message, ind, name, url)), body, a.send, hp)
                except LogError as e:  # 記録が書けないまま送ると、次の回にもう一度送る。ここで止める
                    print("送信ログに書けません（Excelで開いていませんか）。二重送信を防ぐため、ここで止めます:", e)
                    br.close()
                    return 2
                except Exception as e:  # 1社の失敗で止めない。原文を残す
                    res, memo = ("不明(要確認)", "送信ボタンを押した後に止まりました。届いたかは手で確かめてください。原文: " + repr(e)[:90]) if STATE["clicked"] else ("要手動", plain_failure(e))
                    if STATE["clicked"] and STATE.get("token"):
                        gate = STATE.get("gate")
                        targets_for_mark = STATE.get("targets") if gate is not None else [url]
                        _gate_mark(gate, targets_for_mark or [url], res, memo, STATE["token"], name)
            results.append(res)
            print(f"[{i}/{len(todo)}] {res}  {name}  {memo}")
            try:
                log_row([now(), name, url, res, memo, message_label(a.message, name, url, ind)])
            except LogError as e:
                print("送信ログに書けません（Excelで開いていませんか）。二重送信を防ぐため、ここで止めます:", e)
                br.close()
                return 2
            if res.startswith("お断り"):
                if ng_list.add(hp or url, "営業お断り表示(フォーム画面)「" + memo[:30] + "」", name):
                    print("  営業お断りの会社として NGリストに追加しました")
                if gate is not None:
                    gate.add_domain_ng(hp or url, "営業お断り表示(フォーム画面)", name)
            elif res == "要手動" and ("captcha" in memo or "本文欄が見つからない" in memo):  # 一時的な失敗(Timeout等)は入れない
                if ng_list.add_form(url, "自動で送れない: " + memo[:20], name):
                    print("  このフォームをNGリストに追加しました（今後は一覧に出しません）")
                if gate is not None:
                    gate.add_form_ng(url, "自動で送れない", name)
            if a.send and i < len(todo):
                pause(random.uniform(30, 60))
        br.close()
    c = Counter(results)
    print(f"\n結果の集計（全{len(results)}社中）: " + " / ".join(f"{k} {v}社（{100 * v // len(results)}%）" for k, v in c.items()))
    print(f"\n記録: {LOG}\n画面の保存: {SHOTS}")
    return 0


if __name__ == "__main__":
    sys.exit(main())


