"""業種の判定と、リストから外す型(他業種 / 掲載予約サイト・本部の全店共通フォーム / 区外 / 別のサイト)。実行環境: Windows / Python 3.9+。
判定の順: 地図の業種区分 -> 会社名・公式ページの題名の言葉 -> 公式ページ本文の言葉 -> 未判定(推定で埋めない)。
外すのは、指定が美容室・ネイルサロンだけの回と、美容・サロンの回(wanted が空でない)。美容・サロンの回は、ホテル・小売・医療など
明らかな他業種だけを外し、理容・まつげ・エステ等は残す。ほかの業種の回は、判定の列を埋めるだけで何も外さない。
原理的に取りこぼす型: 区分も言葉も持たない店(未判定で残す)・店舗数を本文に書かないチェーンの共通フォーム・表に無い予約サイト・
地図の住所もページの住所も無い区外の店。"""
import re
import unicodedata
from urllib.parse import unquote, urlparse

import site_checker
import size_guess
import subareas

SALON_SPECS = {"美容室": "美容室", "美容院": "美容室", "ヘアサロン": "美容室", "ネイルサロン": "ネイルサロン"}
# 美容・サロン全体の指定。理容・まつげ・エステ等も合う店とし、明らかな他業種だけを外す
BROAD_SPECS = {"美容・サロン", "サロン"}
BROAD = "美容・サロン"
# 店名・題名にあれば、美容・サロンの店の側とみなす言葉
BROAD_NAME = re.compile(r"美容室|美容院|美容師|ヘア(?!レス)|理容|理髪|床屋|バーバー|ネイル|まつ[毛げ]|マツエク|アイラッシュ|エステ|脱毛|サロン|スパ(?!ー)|"
                        r"(?<![a-z])(?:hair(?!less)|nails?(?![a-z])|salon|barber|eyelash|esthe|spa(?![a-z]))", re.I)
BROAD_MEDICAL = re.compile(r"クリニック|病院|医院|皮膚科|歯科|美容外科|整形外科|治療院|整骨|接骨")
BROAD_OTHER = re.compile(r"ホテル|旅館|ゴルフ|ハワイアンバンド|観光|オートデスク|autodesk|通販|オンラインストア|靴|百貨店|スーパーマーケット|ドラッグストア|不動産", re.I)
CAT_BEAUTY = re.compile(r"美容(?!外科|皮膚)|ヘア|理容|理髪|床屋|バーバー|ネイル|まつ[毛げ]|アイラッシュ|エステ|脱毛|サロン|スパ|タトゥー|メイク|日焼け|整体|マッサージ|リラクゼーション")
CAT_OTHER = re.compile(r"ホテル|旅館|クリニック|病院|医院|外科|皮膚科|歯科|整骨|接骨|治療院|ペット|靴|衣料|服飾|化粧品|スーパー|コンビニ|ドラッグ|薬局|"
                       r"百貨店|レストラン|カフェ|居酒屋|不動産|学校")
# ページに美容の仕事の言葉があるかの判定。1つも無いページは別の会社・別の内容とみなすので、広めに取る
BEAUTY_WORDS = re.compile(r"美容|理容|髪|ヘア|ネイル|サロン|スパ|カット|カラー|パーマ|トリートメント|エステ|まつ[毛げ]|"
                          r"(?<![a-z])(?:hair|nail|salon|beauty|barber)", re.I)
OTHER_SITE_MIN_CHARS = 300  # 暫定(要確認): 読めた本文がこれより短い(描画頼みなど)ときは、言葉が無くても外さない
# ホームページ作成サービス。/hp/<店>/ の下が店のページで、その外の問い合わせはサービス側の共通ページ
BUILDER_SITE = re.compile(r"(^|\.)hp-ez\.com$", re.I)
# 予約システムの1店ページ。site_checker の表(全業種の判定に使う)は変えず、この絞り込みの回だけ足す
BOOKING_HOSTS = re.compile(r"(^|\.)(edisone\.jp|repitte\.jp|select-type\.com|beauty-park\.jp|kanzashi\.com|salonpos-net\.com|stekina\.com|reservia\.jp)$", re.I)
# 「○○店」と書かれていても店舗の名前ではない言葉
NOT_BRANCH = re.compile(r"(?:専門|代理|本|当|各|全|支|同|他|直営|系列|姉妹|理容|理髪|美容|商|飲食|喫茶|百貨|書|酒|"
                        r"認定|取扱|導入|加盟|有名|正規|人気|老舗|優良|提携|対象|実施|登録|該当|入|来|開|閉|出|路面|個人|量販|小売|販売|旗艦|密着|話題|繁盛|駅近|駅チカ|品|服|衣装)店$")
# サイト直下にある全体の問い合わせ窓口の形
SITE_WINDOW = re.compile(r"^/(?:contact|inquiry|contact-us|toiawase|otoiawase)(?:[-_]?(?:form|us))?(?:\.\w{2,5}|/(?:index\.\w+)?)?$", re.I)

# 地図の区分(空白を除いた文字)
CAT_MEDICAL = re.compile(r"クリニック|病院|医院|外科|皮膚科|歯科|鍼|灸|整骨|接骨|治療院")
CAT_HAIR = re.compile(r"美容室|美容院|ヘア|理美容")
CAT_NAIL = re.compile(r"ネイル")
CAT_GENERIC = re.compile(r"^(ビューティー?サロン|ビューティー?|サロン|美容|店舗|ショップ|サービス)$")

# 会社名・題名の言葉
T_MEDICAL = re.compile(r"クリニック|美容外科|皮膚科|歯科|鍼|灸|整骨|接骨|治療院")
T_HAIR = re.compile(r"美容室|美容院|ヘアサロン|ヘアーサロン|美容師|縮毛矯正|(?<![a-z])hair(?!less|[ -]?removal)", re.I)
T_NAIL = re.compile(r"ネイル|(?<![a-z])nails?(?![a-z])|nailsalon", re.I)
T_OTHER = re.compile(r"理容|床屋|理髪|エステ|脱毛|まつ毛|まつげ|マツエク|アイラッシュ|eyelash|整体|マッサージ|もみほぐし|リラクゼーション|"
                     r"ゴルフ|ハワイアンバンド|観光|オートデスク|autodesk", re.I)
N_KEEP = re.compile(r"美容室|美容院|ヘア(?!レス)|ネイル")  # 店名にあれば外さない
# 本文の言葉。弱い語(カット・カラーだけ)では美容室と言わない
B_HAIR = re.compile(r"美容室|美容院|ヘアサロン|ヘアーサロン")
B_NAIL = re.compile(r"ネイルサロン|ジェルネイル")
# 外すのを止める言葉(判定を美容室・ネイルと決めるには弱いが、外すには危ない)
B_KEEP = re.compile(r"美容室|美容院|ヘアサロン|ヘアーサロン|ヘアカット|ヘアカラー|ネイルサロン|ジェルネイル|ネイリスト")

# 美容・サロンの回で、店名・題名の言葉による除外を止める本文の言葉。施術・店の形が分かる言い方だけ(「カット」「カラー」だけでは止めない)
B_SALON = re.compile(r"(?:まつ[毛げ]|(?<![ぁ-ん])まつ)\s?(?:エク|パーマ)|マツエク|アイラッシュサロン|(?:フェイシャル|ボディ|痩身)エステ|エステサロン|脱毛サロン|"
                     r"理容室|理容店|理髪店|バーバーショップ")

# 「百貨店通り」「百貨店内 ○○」「通販もある」は場所や付け足しの言い方で、その業種の店ではない。
# 「通り」「前」「裏」などは後ろに何が続いても場所と読む(「観光通り店」「ホテル前店」の合う店を外さないため)。
# そのため「ビジネスホテル駅前」「ホテル裏磐梯」のような施設名は残る。迷うものは残す側に倒す
PLACE_USE = re.compile(r"(?:ホテル|旅館|百貨店|観光|公式通販|通販|靴屋?|不動産|ゴルフ)(?:"
                       r"通り|の近く|の隣|駅?前|横丁|裏|街|"
                       r"(?:近く|内|ビル\s?\d*(?:F|階)?)(?=[\s・|/()の]|$)|"
                       r"(?:通|町|横|あり)(?=[\s・|/()の])|"
                       r"も(?=ある|あります|始め|やって))")
# 指定の業種・言葉が美容の仕事かどうか(美容・サロンと一緒に足されたとき)
# 確定的な語は、語の一部でも一致してよい。短い語(カット・カラー等)は「カット野菜」「カラー印刷」「育毛剤」のように別の業種の言葉に入るので、
# 下の SPEC_BEAUTY_SHORT で形を限る(12-31 検証｜品質チェックの不合格を受けて)
SPEC_BEAUTY = re.compile(r"美容|眉|アイブロウ|マツパ|アイリスト|痩身|フェイシャル|ホワイトニング|ビューティ|着付|リラクゼーション|"
                         r"髪質改善|縮毛|白髪染め|まつパ|顔そり")
# 短い語は、語の全体が一致するか、決めた前置き・後ろの語が付く形だけ美容とみなす。迷うものは美容と見ない=絞り込まない(誰も外さない)側に倒す
# 「カットリング」(指輪)・「カラールーム」「メイクルーム」(貸し会議室)・「カラースクール」(色彩の学校)を美容と読まないため、リング・ルームは後ろの語に入れず、
# カラーの後ろのスクール・教室・講座も付けない。「カラーリング」だけは美容の語として許す(12-31 検証｜品質チェックの再検証の指摘)
SPEC_BEAUTY_SHORT = re.compile(r"(?:ヘア|ブライダル|メンズ)?(?:カット|カラーリング|カラー(?!スクール|教室|講座)|パーマ|メイク|育毛|発毛|よもぎ|シェービング|小顔|もみほぐし)"
                               r"(?:専門店|専門|矯正|蒸し|サロン|ケア|スクール|教室|講座|施術|エステ|スタジオ|アップ|促進)?")
SPEC_NOT_BEAUTY = re.compile(r"卸|販売|メーカー|商材|機器|脱毛器|オンライン(?:サロン|ストア|ショップ|販売|通販)|通販|ドッグ|トリミング|エステート|スパゲ|スパイス|整体|"
                             r"ディーラー|商社|代理店|サプリ|健康食品|美容液")

ADDRESS = re.compile(r"(?:東京都|北海道|大阪府|京都府|[一-龥]{2,3}県)?[一-龥]{1,5}[区市][ ]?[一-龥々ぁ-んァ-ヶ]{1,10}[ 　]?\d{1,4}(?:丁目|番|[-－‐−ー])")
STORE_PATH = re.compile(r"^(.*?/(?:salons?|shops?|stores?|studios?|tenpo|branch(?:es)?)/[^/]+)", re.I)
# 地方・都府県ごとに店舗ページを分けている形(全国展開の目印)
REGION_PATH = re.compile(r"/(?:salons?|shops?|stores?)/(?:[^/]+/)*(?:hokkaido|tohoku|kanto|chubu|kansai|chugoku|shikoku|kyushu)/", re.I)
STORE_COUNT = re.compile(r"(\d{1,4})\s*店舗")
CHAIN_MIN_STORES = 5  # 暫定(要確認): 本文に「N店舗」がこの数以上なら本部が多店舗を持つとみなす
CHAIN_MIN_NAMES = 8   # 暫定(要確認): 本文に別々の「○○店」がこの数以上なら同じ
STORE_NAME = re.compile(r"(?<!専門)(?<!代理)店(?:\s*[(【].*)?$")


def _n(s):
    return unicodedata.normalize("NFKC", str(s or ""))


def _beauty_spec(s):
    if SPEC_NOT_BEAUTY.search(s) or CAT_OTHER.search(s) or BROAD_MEDICAL.search(s):
        return False
    return bool(BROAD_NAME.search(s) or SPEC_BEAUTY.search(s) or SPEC_BEAUTY_SHORT.fullmatch(s))


def target_kinds(industries, keywords):
    """指定(業種・キーワードの入力のまま)が美容室・ネイルサロンだけなら、その集合。それに美容・サロンが加われば美容・サロン全体。
    ほかが1つでも混じれば空(絞り込まない)"""
    specs = [_n(s).replace(" ", "") for s in list(industries or []) + list(keywords or []) if str(s or "").strip()]
    if any(s in BROAD_SPECS for s in specs) and all(
            s in BROAD_SPECS or s in SALON_SPECS or _beauty_spec(s) for s in specs):
        return frozenset({BROAD})
    if not specs or any(s not in SALON_SPECS for s in specs):
        return frozenset()
    return frozenset(SALON_SPECS[s] for s in specs)


def history_marks(wanted):
    """探索履歴の組の鍵に足す印。絞り込みの回で外した会社を、絞り込まない回が「調べ済み」として飛ばさないため"""
    return [f"絞り込み:{k}" for k in sorted(wanted or ())]


def page_facts(text):
    """公式ページ(トップ・問い合わせ等)の本文から、判定に使う事実だけを取る(結果の保存に入れる小さな辞書)"""
    t = _n(text)
    return {"keep": list(dict.fromkeys(B_KEEP.findall(t)))[:5], "hair": list(dict.fromkeys(B_HAIR.findall(t))), "nail": list(dict.fromkeys(B_NAIL.findall(t))),
            "salon": list(dict.fromkeys(m.group() for m in B_SALON.finditer(t)))[:5],
            "addresses": list(dict.fromkeys(ADDRESS.findall(t)))[:20],
            "stores": max((int(m) for m in STORE_COUNT.findall(t)), default=0),
            "store_names": len(set(re.findall(r"[一-龥ァ-ヶ]{2,8}店(?![舗長内員頭])", t))),
            "branches": [x for x in dict.fromkeys(re.findall(r"[一-龥ァ-ヶー]{2,8}店(?![舗長内員頭])", t)) if not NOT_BRANCH.search(x)][:40],
            "chars": len(t), "beauty": len(BEAUTY_WORDS.findall(t))}


def _other_site(row, facts):
    """連絡先が、その店ではないサイトのものか(本文に美容の言葉が無い / 作成サービスの共通ページ)"""
    f = facts or {}
    if f.get("beauty") == 0 and f.get("chars", 0) >= OTHER_SITE_MIN_CHARS:
        return f"ホームページの本文{f['chars']}字に、美容の仕事の言葉が1つも無い"
    url, form = row.get("url") or "", row.get("form_url") or ""
    m = re.match(r"/hp/[^/]+/", urlparse(url).path)
    if m and form and not row.get("email") and BUILDER_SITE.search(_host(url)) and _host(form) == _host(url) \
            and not urlparse(form).path.startswith(m.group()):
        return "問い合わせ先がホームページ作成サービスの共通ページ"
    return ""


def classify(name, title, category, facts, use_page=True):
    """(業種の判定, 根拠)。判定は 美容室 / ネイルサロン / 美容室・ネイルサロン / 別の業種名 / 未判定。
    use_page=False(美容でない業種の回)は、地図の区分だけを見る"""
    cat = re.sub(r"\s+", "", _n(category))
    if not use_page:
        return (cat, f"地図の区分「{category}」") if cat else ("未判定", "地図の区分が取れていない")
    head = _n(f"{name} {title}")
    hair, nail = T_HAIR.search(head), T_NAIL.search(head)
    f = facts or {}
    named = N_KEEP.search(_n(name)) or T_HAIR.search(_n(name)) or T_NAIL.search(_n(name))
    keep = named.group() if named else next(iter(f.get("keep") or f.get("hair") or f.get("nail") or []), "")

    def veto(word):
        return "未判定", f"「{word}」があるが、店名か公式ページ本文に「{keep}」もある"

    if cat and not CAT_GENERIC.match(cat):
        basis = f"地図の区分「{category}」"
        if not CAT_MEDICAL.search(cat):
            if CAT_NAIL.search(cat):
                return "ネイルサロン", basis
            if CAT_HAIR.search(cat):
                return "美容室", basis
        # 区分が別の業種でも、店名・題名が美容室・ネイルサロンと言っていれば消さない(適合の店を消さない側に倒す)
        strong = re.search(r"美容室|美容院|ヘアサロン|ネイルサロン", head)
        if strong:
            kind = "ネイルサロン" if "ネイル" in strong.group() else "美容室"
            return kind, f"地図の区分は「{category}」だが、店名・題名に「{strong.group()}」"
        return veto(category) if keep else (cat, basis)
    med = T_MEDICAL.search(head)
    if med:
        return veto(med.group()) if keep else ("医療・治療院", f"店名・題名の言葉「{med.group()}」")
    if hair or nail:
        kind = "美容室・ネイルサロン" if hair and nail else ("美容室" if hair else "ネイルサロン")
        return kind, "店名・題名の言葉「" + "」「".join(m.group() for m in (hair, nail) if m) + "」"
    other = T_OTHER.search(head)
    if other:
        return veto(other.group()) if keep else (f"その他（{other.group()}）", f"店名・題名の言葉「{other.group()}」")
    if f.get("hair") or f.get("nail"):
        kind = "美容室・ネイルサロン" if f.get("hair") and f.get("nail") else ("美容室" if f.get("hair") else "ネイルサロン")
        return kind, "公式ページ本文の言葉「" + "」「".join((f.get("hair", []) + f.get("nail", []))[:3]) + "」"
    if cat:
        return "未判定", f"地図の区分「{category}」は広い区分で、公式ページにも美容室・ネイルの言葉が無い"
    return "未判定", "地図の区分も公式ページの言葉も無い"


def classify_broad(name, title, category, facts):
    """美容・サロンの回の判定。(判定, 根拠)。「他の業種(...)」だけを外す。迷うものは未判定"""
    nm, ttl = _n(name), _n(title)
    cat = re.sub(r"\s+", "", _n(category))
    f = facts or {}
    named = BROAD_NAME.search(nm)

    def other(word, why):
        return f"他の業種（{word}）", why

    if cat and not CAT_GENERIC.match(cat):
        basis = f"地図の区分「{category}」"
        bad = CAT_OTHER.search(cat)
        if bad:
            return ("未判定", f"{basis}だが、店名に「{named.group()}」") if named else other(category, basis)
        if CAT_BEAUTY.search(cat):
            return BROAD, basis
    med = BROAD_MEDICAL.search(nm) or (None if BROAD_NAME.search(ttl) else BROAD_MEDICAL.search(ttl))
    if med and not named:
        return other("医療・治療院", f"店名・題名の言葉「{med.group()}」")
    if named or (BROAD_NAME.search(ttl) and not med):
        hit = named or BROAD_NAME.search(ttl)
        return BROAD, f"店名・題名の言葉「{hit.group()}」"
    hair_nail = next(iter(f.get("keep") or f.get("hair") or f.get("nail") or []), "")
    body = hair_nail or next(iter(f.get("salon") or []), "")
    in_name = BROAD_OTHER.search(PLACE_USE.sub(" ", nm))
    bad = in_name or BROAD_OTHER.search(PLACE_USE.sub(" ", ttl))
    # 店名そのものがホテル・百貨店などなら、館内のエステや理容の記載では残さない(美容室・ネイルの言葉があれば残す)
    if bad and not (hair_nail if in_name else body):
        return other(bad.group(), f"店名・題名の言葉「{bad.group()}」")
    if body and not med:
        return BROAD, f"公式ページ本文の言葉「{body}」"
    return "未判定", "美容・サロンか他の業種かを決める言葉が足りない"


def _host(url):
    u = str(url or "")
    return urlparse(u if "//" in u else "//" + u).netloc.lower().split(":")[0]


def _listing(url):
    """予約・掲載サイトのページか。SNS(LINE公式・Instagram など)はその店自身の窓口なので含めない"""
    host = _host(url)
    if not host or any(host == h or host.endswith("." + h) for h in site_checker.SNS_HOSTS):
        return False
    return bool(site_checker.SOCIAL.search(host) or BOOKING_HOSTS.search(host))


def _common_form(row):
    """店のページとは別の場所にある問い合わせ先の形。(店のページのパス, フォームのパス, 親会社の別ホストか)。当たらなければ None"""
    form, url = row.get("form_url") or "", row.get("url") or ""
    if not form or row.get("email") or _listing(form):
        return None
    fh, uh = _host(form).removeprefix("www."), _host(url).removeprefix("www.")
    parent = uh != fh and "." in fh and uh.endswith("." + fh)
    path, fpath = urlparse(url).path, urlparse(form).path
    if (fh != uh and not parent) or (not parent and (not path.strip("/") or fpath.startswith(path.rstrip("/")))):
        return None
    return path, fpath, parent


def _own_branch(row, facts):
    """店名の指す店が、ほかの2店以上と同じページに並んでいるか(登録URLがチェーンのトップページの場合を含む)。
    問い合わせ先がサイト直下の全体の窓口(/contact/ など)のときだけ外す。店ごとの下の階層・番号つき・店別のサブドメインは残す"""
    form, url = row.get("form_url") or "", row.get("url") or ""
    if not form or row.get("email") or _listing(form):
        return ""
    fu, uu = urlparse(form), urlparse(url)
    host = _host(url).removeprefix("www.")
    store_host = host.count(".") >= 2 and not re.search(r"\.(?:co|or|ne)\.jp$", host) or host.count(".") >= 3
    if not SITE_WINDOW.match(fu.path) or fu.query or uu.query or store_host:
        return ""
    path = re.sub(r"/index\.\w+$", "/", uu.path).rstrip("/")
    if path and fu.path.startswith(path):
        return ""
    name, names = _n(row.get("name")), (facts or {}).get("branches") or []
    # 支店名を名乗らない店(店名が「〜店」で終わらない)は外さない。本文の「地域密着店」「話題店」を他の支店と読み違えないため
    tail = re.sub(r"[（(【\[〈《][^（()）【】\[\]〈〉《》]*[)）】\]〉》]", " ", name)  # 【髪質改善】などの飾り
    tail = re.split(r"[|｜~～〜]", tail.strip())[0].strip()  # 「｜ヘアサロン」「～まつげ～」は店名の後ろの説明
    if not tail.endswith("店") or NOT_BRANCH.search(tail):
        return ""
    own = [x for x in names if x[:-1] in name]
    others = [x for x in names if not any(x.endswith(o) or o.endswith(x) for o in own)]
    others = [x for x in others if not any(x != o and x.endswith(o) for o in others)]  # 同じ店の長い呼び方は数えない
    if own and len(others) >= 2:
        return f"公式ページに「{own[0]}」とほかの{len(others)}店が並び、問い合わせ先は店ごとに分かれていない"
    return ""


def _chain_window(row, facts):
    """店名が「○○店」でなくても、公式ページに別々の住所と支店名が3つ以上並び、問い合わせ先がサイト全体の窓口(/contact/ など)なら本部の窓口とみなす。
    「N店舗」の数は見ない(使っている商品の導入店数や、経歴の店舗数でも書かれるため)"""
    form, url = row.get("form_url") or "", row.get("url") or ""
    if not form or row.get("email") or _listing(form):
        return ""
    fu, uu = urlparse(form), urlparse(url)
    host = _host(url).removeprefix("www.")
    store_host = host.count(".") >= 2 and not re.search(r"\.(?:co|or|ne)\.jp$", host) or host.count(".") >= 3
    if not SITE_WINDOW.match(fu.path) or fu.query or uu.query or store_host:
        return ""
    path = re.sub(r"/index\.\w+$", "/", uu.path).rstrip("/")
    if path and fu.path.startswith(path):
        return ""
    f = facts or {}
    # 同じ住所の書き方違い(都県の有無・丁目とハイフン)は1件に数える: 区市より後の町名と最初の番号で比べる
    places = {re.sub(r"(?:丁目|番|[-－‐−ー])$|[ 　]", "", re.sub(r"^.*?[区市]", "", a)) for a in f.get("addresses", [])}
    if len(places) >= 3 and len(f.get("branches", [])) >= 3:
        return f"公式ページに住所が{len(places)}件と支店名が並び、問い合わせ先はサイト全体の窓口"
    return ""


def _shared_form(row, facts):
    """多店舗の本部の全店共通フォームか。店舗ページ・店舗の外にあるフォーム・多店舗の証拠、の3つがそろうときだけ"""
    why = _own_branch(row, facts) or _chain_window(row, facts)
    if why:
        return why
    shape = _common_form(row)
    if not shape:
        return ""
    path, fpath, parent = shape
    m = STORE_PATH.match(path)
    if m and not parent and fpath.startswith(m.group(1)):
        return ""
    plain = unquote(path)
    by_url = bool(m and (REGION_PATH.search(plain) or size_guess.STORE_URL.search(plain) or "店" in plain))
    if not by_url and not STORE_NAME.search(_n(row.get("name"))):
        return ""  # 1店ごとのページと分かる形(番号・地方の区切り・店名)でも、店名が「○○店」でもなければ、本部と言わない
    f = facts or {}
    if REGION_PATH.search(plain):
        return "地方ごとに店舗ページを分けたサイトの、店舗の外にあるフォーム"
    if f.get("stores", 0) >= CHAIN_MIN_STORES:
        return f"公式ページに「{f['stores']}店舗」"
    if f.get("store_names", 0) >= CHAIN_MIN_NAMES:
        return f"公式ページに別々の店舗名が{f['store_names']}件"
    if by_url and str(row.get("size", "")).startswith("大手"):
        return row.get("size_why") or "大手・チェーン"
    return ""


def check_note(row, facts):
    """外すほどの証拠は無いが、複数の店で共通の窓口かもしれない行に付ける印"""
    f = facts or {}
    if not _common_form(row):
        return ""
    if str(row.get("size", "")).startswith("大手") or f.get("stores", 0) >= 2 or f.get("store_names", 0) >= 3:
        return "要確認: 複数の店で共通の問い合わせ窓口の可能性"
    return ""


def _outside(row, area, facts):
    scopes = subareas.area_scopes(area or "")
    if not scopes:
        return ""
    if row.get("address"):
        return "" if subareas.address_in(row["address"], scopes) else f"地図の住所が指定の外（{row['address'][:30]}）"
    found = (facts or {}).get("addresses") or []
    title = subareas.fold(_n(f"{row.get('name', '')} {row.get('overview', '')}"))
    if not found or any(subareas.address_in(a, scopes) for a in found) or any(unit in title for _p, unit in scopes):
        return ""  # ページに指定の区の住所か区名があれば消さない
    towns = [t for t in (re.sub(r"^.*?[区市町村]", "", subareas.fold(x), count=1) for x in subareas.split(area)) if len(t) >= 2]
    if any(t in title for t in towns):
        return ""  # 店名に指定の区の町名があれば消さない(本部の住所だけを載せるページがある)
    return f"公式ページの住所がすべて指定の外（{found[0][:30]}）"


def exclude_reason(row, wanted, area, label, basis):
    """外す理由(「型: 根拠」)。空なら残す。未判定は他業種として外さない"""
    if not wanted:
        return ""
    facts = row.get("page_facts")
    if BROAD in wanted:
        if label.startswith("他の業種"):
            return f"他業種: {label}（{basis}）"
    elif label != "未判定" and not set(label.split("・")) & set(wanted):
        return f"他業種: {label}（{basis}）"
    why = _outside(row, area, facts)
    if why:
        return f"区外: {why}"
    url, form, mail = row.get("url", ""), row.get("form_url", ""), row.get("email", "")
    if not mail and ((form and _listing(form)) or (not form and _listing(url))):
        return f"掲載・予約サイトのページ: {_host(form or url)}"
    why = _other_site(row, facts)
    if why:
        return f"別のサイト: {why}"
    why = _shared_form(row, facts)
    if why:
        return f"本部の全店共通フォーム: {why}"
    return ""


def judge_row(row, wanted, area):
    """調べ終えた行に足す3つの値(要確認の印があるときは判定メモ note も)"""
    ind = str(row.get("industry", ""))
    use_page = bool(wanted) or ind in SALON_SPECS or "美容" in ind or "サロン" in ind
    args = (row.get("name", ""), row.get("overview", ""), row.get("map_category", ""), row.get("page_facts"))
    label, basis = classify_broad(*args) if BROAD in (wanted or ()) else classify(*args, use_page)
    out = {"judged_industry": label, "judged_basis": basis, "exclude_reason": exclude_reason(row, wanted, area, label, basis)}
    mark = check_note(row, row.get("page_facts")) if wanted and not out["exclude_reason"] else ""
    if mark:
        out["note"] = " / ".join(x for x in (row.get("note"), mark) if x)
    return out
