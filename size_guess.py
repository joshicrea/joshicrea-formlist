"""会社の規模の目安(推定)。大手・チェーンは、問い合わせフォームが本社の窓口で、担当者に届きにくい。
判定は「地図の登録情報」「会社名」「同じ検索結果に同じHPの店が複数ある」の3つだけで、売上や従業員数は見ていない。
対照: 大手に見えないのに大手の会社は取りこぼす(個別のホテルが運営会社だけ大手、など)。外れたら「送らない」で外す
陰性対照(大手にしない): 「グランドール美容室」「Hair salon JR前」「京急蒲田のサロン」のように、施設名・駅名を店名に含むだけの小さな店。
同じ店が町名ごとの検索に何回出ても、呼び出し側(formlist.dedupe_places)が先に1件にまとめるので「同じHPが3件」には数えない"""
import re
import unicodedata
from collections import Counter
from urllib.parse import urlparse

import ng_list

# 全国チェーン・大手運営会社の名前に出る語(部分一致)。増やすときは実在するものだけ入れる
BIG_NAMES = re.compile(
    "ヒルトン|ハイアット|マリオット|ウェスティン|シェラトン|ヒルトン|インターコンチネンタル|ホリデイ・イン|ハイアット|リッツ|ウォルドーフ|コンラッド|"
    "アパホテル|東横イン|東横INN|ルートイン|ドーミーイン|スーパーホテル|ホテルマイステイズ|相鉄フレッサ|サンルート|京王プラザ|"
    "プリンスホテル|ニューオータニ|帝国ホテル|オークラ|西鉄イン|ソラリア|ワシントンホテル|ホテルJALシティ|JAL ?シティ|ANAクラウンプラザ|"
    "三井ガーデン|三井不動産|三菱地所|イオン|ららぽーと|ルミネ|アトレ|パルコ|(?<![A-Za-z])PARCO(?![A-Za-z])|マルイ|"
    # 鉄道会社の名前は、駅名(京急蒲田・JR前・西武新宿駅前)として小さな店の名前にも入る。会社の事業名が続くか、名前がそこで終わるときだけ数える
    "(?:東急|西武|阪急|阪神|近鉄|京急|小田急|JR)(?=百貨店|不動産|交通社|東日本|西日本|東海|九州|北海道|四国|ストア|ハンズ|ホテル|イン|ステイ|プラザ|リバブル|ホームズ|$|[ 　])|"
    "高島屋|三越|伊勢丹|大丸|松坂屋|そごう|丸井|ダイソー|ユニクロ|無印良品|ニトリ|ヨドバシ|ビックカメラ|ヤマダ|"
    "QBハウス|(?<![A-Za-z])(?:EARTH|AFLOAT|TBC|LAVA)(?![A-Za-z])|ミュゼ|キレイモ|脱毛ラボ|ラ・ヴェリテ|ドクターシーラボ|カーブス|エニタイム|ホットペッパー|"
    "ドコモ|ソフトバンク|au |ａｕ|積水ハウス|大和ハウス|住友林業|旭化成ホームズ|ミサワホーム|パナソニック ホームズ|セキスイ|"
    "ゼクシィ|ツルハ|マツモトキヨシ|ウエルシア|サンドラッグ|スギ薬局|ココカラ|しまむら|ワークマン|ライフ |サミット|西友|"
    "ベルーナ|ナチュラルローソン|ファミリーマート|ローソン|セブン.イレブン|スターバックス|マクドナルド|ドトール|"
    # 全国に店舗がある飲食チェーン(店名が他の意味を持たない実在のものだけ。松屋・白木屋のように地名・人名にもなる名前は入れない)
    "一蘭|吉野家|すき家|なか卯|サイゼリヤ|ガスト(?!ロ)|バーミヤン|くら寿司|スシロー|はま寿司|丸亀製麺|日高屋|餃子の王将|大戸屋|"
    "CoCo壱番屋|ココ壱番屋|幸楽苑|やよい軒|びっくりドンキー|ケンタッキー|モスバーガー|コメダ珈琲|ミスタードーナツ|"
    "ロイヤルホスト|串カツ田中|鳥貴族|魚民|磯丸水産|"
    "一風堂|すしざんまい|魚べい|かっぱ寿司|銚子丸|元気寿司|リンガーハット|ほっともっと|オリジン弁当|ジョイフル|夢庵|華屋与兵衛|"
    "牛角|温野菜|焼肉きんぐ|しゃぶ葉|バーガーキング|フレッシュネスバーガー|ピザーラ|ピザハット|ドミノ・ピザ|築地銀だこ|"
    "銀のさら|ゆで太郎|いきなりステーキ|ペッパーランチ|ビッグボーイ|ステーキガスト|ステーキのあさくま|ココス|デニーズ")  # ガスト(?!ロ)=ガストロパブ等の個人店を外さない。ジョナサン・天下一品は個人店名と衝突しうるので入れない
# 英字の表記(QB HOUSE・Starbucks など)。大文字小文字・全角半角は区別しない。前後が英字のときは数えない(Hair QBhouse2 のような別の名前を避けるため単語の境目を見る)
BIG_NAMES_EN = re.compile(
    r"(?<![a-z])(?:QB ?HOUSE|UNIQLO|MUJI|STARBUCKS|AEON|LAWSON|FAMILY ?MART|MCDONALD'?S|DOUTOR|DAISO|NITORI|HILTON|MARRIOTT|HYATT|TOYOKO ?INN|APA ?HOTEL|MATSUMOTO ?KIYOSHI|SUGI ?DRUG|CURVES|ANYTIME ?FITNESS)(?![a-z])",
    re.I)
# 店舗ごとのページが並ぶ形のURL(/salon/1234・/shop/s012・/stores/tokyo-12)。数字を含む名前が続くときだけ数える(/shop/ だけのネットショップ等は数えない)
STORE_URL = re.compile(r"/(?:salons?|shops?|stores?|tenpo|branch(?:es)?)/[A-Za-z0-9_-]*\d[A-Za-z0-9_-]*/?(?:$|[?#])", re.I)
# 名前に含まれると大型施設とみなす語
# 「グランド」「タワー」「ステーション」「ラグジュアリー」は小さな店の名前にも使われる(グランドール美容室・ネイルステーション)。
# 施設の種類が続く形(グランドホテル・ステーションビル)か、名前の最後がタワーのときだけ数える
BIG_FACILITY = re.compile("(?:グランド|タワー|ステーション|ラグジュアリー)(?:ホテル|ビル|プラザ|シティ)|タワー$|グランヴィア|リゾート&|"
                          "コンベンション|ショッピングセンター|ショッピングモール|モール$|駅ビル|ターミナル|ヒルズ|アウトレット")


def _int(v):
    m = re.match(r"\d+", str(v or "").strip())
    return int(m.group()) if m else 0


def judge(row, tags=None, same_domain=1):
    """('大手・チェーン', 理由) か ('中小(推定)', '') を返す"""
    tags = tags or {}
    name = row.get("name", "")
    if tags.get("brand") or tags.get("brand:wikidata"):
        return "大手・チェーン", "地図にブランド(チェーン名)が登録されている"
    if tags.get("operator:wikidata") or tags.get("wikidata"):
        return "大手・チェーン", "地図で著名な施設・運営会社として登録されている"
    if _int(tags.get("rooms")) >= 150:
        return "大手・チェーン", f"客室{_int(tags.get('rooms'))}室"
    if _int(tags.get("stars")) >= 4:
        return "大手・チェーン", f"星{_int(tags.get('stars'))}つ"
    if _int(tags.get("building:levels")) >= 10:
        return "大手・チェーン", f"{_int(tags.get('building:levels'))}階建て"
    m = BIG_NAMES.search(name)
    if m:
        return "大手・チェーン", f"全国チェーン・大手の名前（{m.group().strip()}）"
    m = BIG_NAMES_EN.search(unicodedata.normalize("NFKC", name))
    if m:
        return "大手・チェーン", f"全国チェーン・大手の名前（{m.group().strip()}）"
    m = BIG_FACILITY.search(name)
    if m:
        return "大手・チェーン", f"大型施設の名前（{m.group()}）"
    m = STORE_URL.search(urlparse(unicodedata.normalize("NFKC", str(row.get("url", "") or ""))).path + ("?" if row.get("url") else ""))
    if m:
        return "大手・チェーン", f"店舗ごとのページが並ぶ形のホームページ（{m.group().strip('?')}）"
    if same_domain >= 3:
        return "大手・チェーン", f"同じホームページの店・施設が{same_domain}件ある"
    return "中小(推定)", ""


def mark(rows):
    """rows(取得した会社の辞書のリスト)に size・size_why を付ける。同じ検索結果で同じドメインが3件以上ならチェーンとみなす"""
    count = Counter(ng_list.domain(r["url"]) for r in rows if r.get("url"))
    for r in rows:
        d = ng_list.domain(r["url"]) if r.get("url") else ""
        r["size"], r["size_why"] = judge(r, r.pop("tags", None), count.get(d, 1) if d else 1)
    return rows
