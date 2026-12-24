"""母集団DB(法人番号の一覧)を読み取り専用で引き、業種を判定する。実行環境: Windows / Python 3.9+。

formlist.py の --source population から呼ぶ。配布物にはこのコードだけが入り、母集団DB(データ)は入れない。
DBの無いPCで指定すると、理由を出して他の取得元の結果は残る。
外部への通信はしない。DBへの書き込みもしない。

業種の判定は根拠を2段に分けて返す(basis)。
  公的データ: 介護・障害福祉・医療の公開一覧に、法人番号が一致して載っている
  推定     : 会社名の語、または医療の一覧との名称の先頭一致
どちらでもない会社は業種を空にする。推測で埋めない。
法人番号は合うが名称が合わない行(number_name_mismatch)は、URLにも業種にも使わない。
"""
import os
import re
import sqlite3
from pathlib import Path

import subareas

PREFS = (
    "北海道 青森県 岩手県 宮城県 秋田県 山形県 福島県 茨城県 栃木県 群馬県 埼玉県 千葉県 東京都 神奈川県 "
    "新潟県 富山県 石川県 福井県 山梨県 長野県 岐阜県 静岡県 愛知県 三重県 滋賀県 京都府 大阪府 兵庫県 "
    "奈良県 和歌山県 鳥取県 島根県 岡山県 広島県 山口県 徳島県 香川県 愛媛県 高知県 福岡県 佐賀県 長崎県 "
    "熊本県 大分県 宮崎県 鹿児島県 沖縄県"
).split()

PUBLIC_KINDS = ("101", "201")  # 国の機関・地方公共団体
ROUTE_INDUSTRY = {"care": "福祉・介護", "welfare": "福祉・介護", "medical": "医療・健康"}

# 会社名の語 -> 業種。取り違えやすい短い語(「保険」「工業」「食品」など単独で業態が決まらないもの)は入れない
NAME_WORDS = (
    ("美容・サロン", ("美容室", "美容院", "ヘアサロン", "ネイル", "エステティック", "理容")),
    ("宿泊・観光", ("ホテル", "旅館")),
    ("住宅・不動産", ("不動産", "工務店", "ハウジング")),
    ("ブライダル・婚活", ("ブライダル", "ウェディング", "ウエディング", "結婚相談")),
    ("教育・学習", ("学校法人", "学習塾", "幼稚園")),
    ("福祉・介護", ("社会福祉法人", "介護", "デイサービス")),
    ("医療・健康", ("医療法人", "薬局", "整体院", "整骨院")),
    ("自動車・乗り物", ("自動車", "モータース")),
    ("金融・保険・士業", ("税理士法人", "弁護士法人", "司法書士法人", "社会保険労務士法人", "保険代理", "信用金庫", "銀行")),
    ("農業・食品・直売", ("農事組合法人", "農園", "ファーム")),
)


# 掲載サイト・事典の中の1ページは、住所が合っても会社のホームページではないので使わない(2026-12-01 破壊レビュー3周目)
LISTING_HOSTS = (
    "goo-net.com", "beauty-park.jp", "myclinic.ne.jp", "goobike.com",
    "store.shopping.yahoo.co.jp", "citydo.com", "ja.wikipedia.org", "hotfrog.jp",
)


def is_listing_page(url):
    host = re.sub(r"^https?://", "", url.lower()).split("/")[0].split("?")[0].split(":")[0]
    return any(host == h or host.endswith("." + h) for h in LISTING_HOSTS)


def default_db():
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "formlist-population" / "population.sqlite"


def connect(db_path=None):
    path = Path(db_path) if db_path else default_db()
    if not path.is_file():
        raise FileNotFoundError("会社の一覧のデータがありません(このパソコンには母集団DBがありません)")  # 利用者名の入る場所は出さない
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)


def judge_industries(name, routes):
    """routes は (route, match_method) の並び。戻り値は [(業種, 根拠), ...]。公的データが先"""
    found = {}
    for route, method in routes:
        industry = ROUTE_INDUSTRY.get(route)
        if not industry or method == "number_name_mismatch":
            continue
        basis = "公的データ" if method in ("number", "number_shared") else "推定"
        if found.get(industry) != "公的データ":
            found[industry] = basis
    for industry, words in NAME_WORDS:
        if industry not in found and any(w in name for w in words):
            found[industry] = "推定"
    return sorted(found.items(), key=lambda kv: kv[1] != "公的データ")


def _homepages(con, number):
    has = con.execute("SELECT 1 FROM sqlite_master WHERE name='homepage'").fetchone()
    if not has:
        return []
    return con.execute(
        "SELECT url, route, match_method FROM homepage WHERE corporate_number=? ORDER BY url, route", (number,)
    ).fetchall()


def industry_names():
    """公開データか会社名の語で判定できる業種"""
    return set(ROUTE_INDUSTRY.values()) | {i for i, _ in NAME_WORDS} | {"自治体・公共・団体"}


ALL_INDUSTRIES = "全業種"  # 画面で業種を選ばなかったときの名前。業種で絞らず、ホームページの分かる会社を全部出す
BIG_DB_BYTES = 200 * 2**20  # これより大きいDBは件数を数えない(配布用は1MB未満、保守PCの母集団DBは数GB)


def data_info(db_path=None):
    """画面に出す、この PC の一覧の状況。データが無ければ available=False。読めなければ理由を error に入れる(0件と区別する)"""
    path = Path(db_path) if db_path else default_db()
    if not path.is_file():
        return {"available": False, "companies": 0, "error": ""}
    try:
        con = connect(path)
        try:
            if path.stat().st_size > BIG_DB_BYTES:  # 保守PCの約100万社のDB: 数え上げは重いので、有無だけ見る(件数は 0=数えていない)
                has = con.execute("SELECT 1 FROM homepage LIMIT 1").fetchone()
                return {"available": bool(has), "companies": 0, "error": ""}
            n = con.execute("SELECT COUNT(DISTINCT corporate_number) FROM homepage").fetchone()[0]
        finally:
            con.close()
    except Exception as e:  # 壊れている・使用中。無いことにはしない
        return {"available": False, "companies": 0, "error": f"{type(e).__name__}: {e}"}
    return {"available": n > 0, "companies": n, "error": ""}


def search_area(area, industry, limit, db_path=None, require_url=True):
    """本体が受け取る地域の書き方(「東京都江東区」「東京23区」「東京都江東区豊洲」など)で引く。
    都道府県の無い地名は、どの県か決められないので断る。町名は住所に含まれる会社に絞る。
    industry が ALL_INDUSTRIES(または空)なら業種で絞らない。"""
    if industry == ALL_INDUSTRIES:
        industry = ""
    if industry and industry not in industry_names():
        raise ValueError(f"「{industry}」は公開データと会社名では判定できません。判定できる業種: " + "、".join(sorted(industry_names())))
    plans = []
    for it in subareas._parse(area):
        pref = it["pref"]
        if not pref:
            raise ValueError(f"「{it['part']}」は都道府県から入れてください(例: 東京都江東区)")
        plans.append((pref, it["part"][len(pref):], it["part"]))
    out = []
    for pref, rest, part in plans:
        city, town = "", ""
        if rest:
            con = connect(db_path)
            try:
                city, town = _split_city(con, f"{PREFS.index(pref) + 1:02d}", rest)
            finally:
                con.close()
            if not city:
                raise ValueError(f"「{part}」の市区町村が見つかりません(例: 東京都江東区)")
        out += search(pref, city, industry, limit=limit - len(out), db_path=db_path, require_url=require_url, town=town)
        if len(out) >= limit:
            break
    return out


def _cities(con, pref_code):
    """都道府県の中の (市区町村コード, 市区町村名)。索引をコードごとに1行だけ読む(会社の行を全部読むと遅い)"""
    last = ""
    while True:
        row = con.execute(
            "SELECT city_code, city FROM corporation WHERE pref_code=? AND city_code>? ORDER BY city_code LIMIT 1",
            (pref_code, last),
        ).fetchone()
        if not row:
            return
        last = row[0]
        yield row[0], row[1] or ""


def _plain(name):
    """市区町村名の比較用。字のゆれをそろえ、「西多摩郡瑞穂町」は「瑞穂町」にもできるようにする"""
    n = subareas.fold(name)
    return {n, re.sub(r"^.+?郡(?=.+[町村]$)", "", n)}


def _split_city(con, pref_code, rest):
    """都道府県より後ろの文字を (市区町村名, 町名) に分ける。見つからなければ ("", "")"""
    r = subareas.fold(rest)
    names = [name for _, name in _cities(con, pref_code)]
    if any(subareas.fold(n).startswith(r) for n in names):  # 「横浜市」は全部の区、「西多摩郡」は郡の町村
        return r, ""
    best = ("", "", 0)
    for name in names:
        for form in _plain(name):
            if r.startswith(form) and len(form) > best[2]:
                best = (subareas.fold(name), r[len(form):], len(form))
    return best[0], best[1]


def _town_key(s):
    """町名の比較用。「三丁目」を「3丁目」にそろえ、頭の「大字」「字」を外す"""
    digits = {c: i for i, c in enumerate("一二三四五六七八九", 1)}

    def number(m):
        tens, ten, ones = m.group(1), m.group(2), m.group(3)
        return str((digits.get(tens, 1) * 10 if ten else 0) + digits.get(ones, 0)) + "丁目"

    s = re.sub(r"(?:([二三四五六七八九]?)(十))?([一二三四五六七八九]?)(?<=[一二三四五六七八九十])丁目", number, subareas.fold(s))
    return re.sub(r"^(?:大字|字)", "", s)


def _city_codes(con, pref_code, city):
    """市区町村名が city で始まる(郡の町村は郡を外した形でも)市区町村コード。「鎌ケ谷」「鎌ヶ谷」などの字のゆれはそろえる"""
    c = subareas.fold(city)
    return [code for code, name in _cities(con, pref_code) if any(f.startswith(c) for f in _plain(name))]


def _overture(con, number, has_table):
    """Overture と突き合わせた候補のURL。使う側がサイトの住所か電話の一致を確かめる"""
    if not has_table:
        return ""
    row = con.execute("SELECT url FROM homepage_overture WHERE corporate_number=?", (number,)).fetchone()
    return row[0] if row else ""


def search(pref, city="", industry="", limit=100, db_path=None, require_url=False, town=""):
    """都道府県(必須)・市区町村・業種で引き、本体が受け取る行の形で返す。
    URLは法人番号と名称が合うものだけを url に入れる。名称の先頭一致の候補は url_candidate に分ける。"""
    if pref not in PREFS:
        raise ValueError(f"都道府県の名前が分かりません: {pref}")
    if limit < 1:
        return []
    sql = "SELECT corporate_number, name, kind, pref, city, street FROM corporation WHERE pref_code=?"
    args = [f"{PREFS.index(pref) + 1:02d}"]
    out = []
    con = connect(db_path)
    try:
        if city:
            codes = _city_codes(con, args[0], city)
            if not codes:
                return []
            sql += f" AND city_code IN ({','.join('?' * len(codes))})"
            args += codes
        sql += " ORDER BY city_code, corporate_number"
        has_overture = bool(con.execute("SELECT 1 FROM sqlite_master WHERE name='homepage_overture'").fetchone())
        for number, name, kind, p, c, street in con.execute(sql, args):
            if kind in PUBLIC_KINDS and industry != "自治体・公共・団体":
                continue
            if town and not _town_key(street).startswith(_town_key(town)):  # 「中町」で「東中町」を拾わない
                continue
            pages = _homepages(con, number)
            judged = judge_industries(name, [(r, m) for _, r, m in pages])
            if kind in PUBLIC_KINDS:
                judged = [("自治体・公共・団体", "公的データ")]
            basis = dict(judged).get(industry) if industry else (judged[0][1] if judged else "")
            if industry and not basis:
                continue
            own = [(u, m) for u, _, m in pages if not is_listing_page(u)]
            url = min((u for u, m in own if m == "number"), key=lambda u: (len(u), u), default="")  # 複数あるときは短い方(入口のページのことが多い)
            url_route = ("maps_name" if any(u == url and r == "maps_name" for u, r, m in pages) else "public") if url else ""  # 地図の会社名検索で見つけたURLは法人番号サイト由来と書かない
            if not url:
                url = _overture(con, number, has_overture)
                if is_listing_page(url):
                    url = ""
                url_route = "overture" if url else ""
            candidate = "" if url else next((u for u, m in own if m in ("name_prefix", "number_shared")), "")
            if require_url and not url:
                continue
            out.append({
                "name": name,
                "industry": industry or (judged[0][0] if judged else ""),
                "industry_basis": basis,
                "area": f"{p}{c}",
                "url": url,
                "url_candidate": candidate,
                "url_route": url_route,
                "source": {"overture": "法人番号公表サイトとOverture Mapsを加工", "maps_name": "法人番号の会社名でGoogleマップを検索して見つけたURLを加工"}.get(url_route, "法人番号公表サイトほか公開データを加工"),
                "source_key": "population",
                "source_detail": f"法人番号={number}",
                "osm_ref": "",
                "tel": "",
                "address": f"{p}{c}{street}",
                "email": "",
            })
            if len(out) >= limit:
                break
    finally:
        con.close()
    return out
