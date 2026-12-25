"""探索履歴: 同じエリア×業種で探し直すとき、前回の続きから集める(2026-11-03 ガイアの手紙 formlist-search-resume)。
実行環境: Windows / Linux / WSL2 クロスプラットフォーム(標準ライブラリと filelock のみ)。

組(エリア+業種+キーワード)ごとに、終えた検索の数(jobs_done)と、調べ済みの会社の鍵(checked)を 出力/探索履歴.json に残す。
会社の鍵の作り方は呼び出し側(formlist)が決める。ここは保存と「続きの計画」だけを持つ。
出力する会社の数の数え方(出力数=送れる会社の目標数)は変えない。前回が目標に届かなかったときだけ、前回の分を合わせて数える。
途中の行(partial_rows): 収集の回ごとに、その時点で見つかった送れる会社の行を、終えた検索の数(jobs_done)と同じ1回の書き込みで残す(2026-12-04)。
強制終了(PCの再起動など)で出力が書かれる前に止まっても、次の再開で出力に取り戻せる。正常に終わった回は空にする."""
import datetime as dt
import json
import re
import time
from pathlib import Path

import filelock

FILE_NAME = "探索履歴.json"
VERSION = 1


def group_key(area, industries, keywords):
    """同じ組かどうかの鍵。順番・空白・全角半角の違いでは別の組にしない"""
    def norm(s):
        return re.sub(r"\s+", "", str(s or "")).casefold()
    terms = sorted({norm(t) for t in list(industries or []) + list(keywords or []) if norm(t)})
    return norm(area) + "|" + ",".join(terms)


def _path(out_dir):
    return Path(out_dir) / FILE_NAME


def _read_all(out_dir):
    try:
        data = json.loads(_path(out_dir).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _clean_partial(rows):
    """途中の行。一覧で、全部が辞書のときだけ使う。形が違うものは無いものとして扱う(壊れた履歴から、ありえない会社を取り戻さない)"""
    if isinstance(rows, list) and all(isinstance(r, dict) for r in rows):
        return rows
    return []


def _row_id(r):
    """途中の行が「同じ会社の行」かを見分ける鍵。行の番号(_budget_line_id)は実行ごとに変わるので使わない"""
    parts = [str(r.get(k) or "") for k in ("name", "url", "osm_ref", "address", "area")]
    return json.dumps(parts if any(parts) else r, ensure_ascii=False, sort_keys=True, default=str)


def _merge_rows(cur, mine, run_id, settled):
    """途中の行を実行ごとに持つ。この実行が前に書いた行は今回の行に置き換え、ほかの実行(同時に走っている別の画面・強制終了した画面)の行は残す。
    どれかの実行が出力に出した会社(settled)は戻さない。戻り: (行, {行の鍵: 実行の印}, 出力に出した行の鍵)"""
    done = set(cur.get("settled") or []) | set(settled)
    owner = cur.get("row_runs") if isinstance(cur.get("row_runs"), dict) else {}
    mine = [r for r in _clean_partial(mine) if _row_id(r) not in done]
    mine_ids = {_row_id(r) for r in mine}
    kept = [r for r in _clean_partial(cur.get("partial_rows"))
            if _row_id(r) not in mine_ids and _row_id(r) not in done and owner.get(_row_id(r)) != run_id]
    runs = {_row_id(r): owner[_row_id(r)] for r in kept if _row_id(r) in owner}
    runs.update({i: run_id for i in mine_ids})
    return kept + mine, runs, sorted(done)


def load(out_dir, key):
    """この組の履歴。無い・壊れている・形が違うときは None(最初から探す)"""
    e = (_read_all(out_dir).get("groups") or {}).get(key)
    if not isinstance(e, dict) or not isinstance(e.get("checked"), dict):
        return None
    return {**e, "partial_rows": _clean_partial(e.get("partial_rows"))}


def _valid_gen(v):
    """世代として扱える値(0以上の整数。真偽値・負・浮動小数・文字列は扱わない)"""
    return isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 10**9


STARTED_MARGIN_NS = 24 * 3600 * 10**9  # 暫定・要確認: 開始時刻の上限は「いまの時刻+1日」。時計が未来のPC・壊れた巨大な値が、max で居座って別の計画を入れなくするのを防ぐ。1日の幅は実測値ではなく設計値(PC間の時計のずれは分〜時間の単位が普通で、壊れた値は桁違いに大きいので、1日で両者は分かれる)


def _valid_started(v):
    """実行の開始時刻として扱える値(正の整数で、いまの時刻+STARTED_MARGIN_NS 以下。真偽値・浮動小数・文字列・0・負・巨大な値は扱わない)"""
    return isinstance(v, int) and not isinstance(v, bool) and 0 < v <= time.time_ns() + STARTED_MARGIN_NS


def _generation(data, key):
    """この組を「最初からやり直す」で消した回数(世代番号)。無い・壊れているときは0。時刻でなく番号なのは、時計の刻みが粗い環境で前後を分けられないため"""
    f = data.get("forgotten")
    v = f.get(key) if isinstance(f, dict) else None
    return v if _valid_gen(v) else 0


def generation(out_dir, key):
    """実行が始まるとき(「最初からやり直す」のときはその forget のあと)に読む世代番号。make_entry の gen に渡す"""
    return _generation(_read_all(out_dir), key)


def _dump(data, groups):
    forgotten = data.get("forgotten") if isinstance(data.get("forgotten"), dict) else {}
    out = {"version": VERSION, "groups": groups}
    if forgotten:
        out["forgotten"] = forgotten
    return json.dumps(out, ensure_ascii=False, indent=1)


def save(out_dir, key, entry):
    """この組の履歴を書く。他の組は壊さない。書けなくても探した結果は壊さない(呼び出し側が例外を受ける)。
    戻り: 書いたら True。この実行が始まったあとに「最初からやり直す」で組が消されていた(いまの世代番号が、実行が持つ世代より大きい)ときは、古い画面の保存なので書かず False。
    履歴ファイルを消した・壊したあとは世代が0に戻るが、そのときは進行中の画面の保存を断らない(断るのは「持っている世代が小さい」ときだけ)"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = _path(out_dir)
    entry = dict(entry)
    run_id = entry.pop("run_id", None)  # この実行の印。あるときは、途中の行を実行ごとに持つ(_merge_rows)
    settled = entry.pop("settled_now", [])
    mine = entry.get("partial_rows")
    midrun = bool(entry.get("midrun"))  # 回の途中の保存か(make_entry の midrun)。「最後に書かれたのが途中保存か」としてファイルに残す
    with filelock.locked(path):
        data = _read_all(out_dir)
        groups = data.get("groups") if isinstance(data.get("groups"), dict) else {}
        if _valid_gen(entry.get("gen")) and entry["gen"] < _generation(data, key):
            return False  # forget より前に始まった実行の保存。捨てた調べ済み・行を復活させない
        cur = groups.get(key)
        if isinstance(cur, dict) and isinstance(cur.get("checked"), dict):
            # 開始時に読んだ履歴から作った entry をそのまま上書きすると、同じ組を同時に走らせた別の検索(別枠)や、途中の保存が書いた調べ済みが消える。
            # いま書かれている分と合わせる(調べ済みは和集合・終えた検索の数と回数は大きい方。それ以外は今回の entry)
            merged = dict(cur["checked"])
            merged.update(entry.get("checked") or {})
            cj, ej = int(cur.get("jobs_done") or 0), int(entry.get("jobs_done") or 0)
            if cur.get("n_all") and entry.get("n_all") and int(cur["n_all"]) != int(entry["n_all"]):
                # 検索の計画が変わった(検索の数が違う): 終えた数・行・目標の記録は、別の計画のものと混ぜず、あとに開始した実行の計画を使う。調べ済みの会社だけ両方から引き継ぐ。
                # 今回の entry が、いま書かれている記録より先に開始した古い画面のもの(開始時刻が小さい)なら、いま書かれている計画を残す(新しい計画の記録を、古い計画の画面が上書きしない)。
                # 開始時刻を持たない保存・同じ開始時刻は前後が分からないので、従来どおり今回の entry を使う
                runs = max(int(cur.get("runs") or 0), int(entry.get("runs") or 0))
                if _valid_started(entry.get("started")) and _valid_started(cur.get("started")) and entry["started"] < cur["started"]:
                    entry = {**cur, "checked": merged, "runs": runs}
                else:
                    entry = {**entry, "checked": merged, "runs": runs}
                    if not _valid_started(entry.get("started")) and _valid_started(cur.get("started")):
                        entry["started"] = cur["started"]  # 開始時刻を持たない保存が勝っても、いまの記録の開始時刻を消さない(続く古い計画が勝たないように)
            else:
                # 途中の行は、終えた検索の数が大きい方の保存のものを残す(終えた数と、その検索で見つかった行が食い違わないように)。
                # 途中保存は、いま書かれている方が最後の保存(途中ではない)で同じ数なら、いま書かれている方を残す(出力に出した行を取り戻し側へ復活させない)。
                # 途中保存どうしの同じ数は今回の entry(同じ実行が行を増やした回)
                # ただし、今回の entry の runs(開始時の履歴の回数+1)がいま書かれている方より大きければ、最後の保存の後に始まった新しい実行なので、その行を捨てない
                newer_run = int(entry.get("runs") or 0) > int(cur.get("runs") or 0)
                cur_ahead = cj > ej or (midrun and cj == ej and not cur.get("midrun") and not newer_run)
                ahead = cur if cur_ahead else entry
                # 目標に届いたか・前回までの送れる会社の数: 途中保存は開始時の古い値を持っているだけなので動かさない(いま書かれている方を残す)。
                # 最後の保存どうしは、終えた検索の数が大きい方(同じ数のときは今回の entry)。古い保存が完了済みの記録を巻き戻さない
                base = cur if midrun else ahead
                entry = {**entry, "checked": merged,
                         "jobs_done": max(cj, ej),
                         "runs": max(int(cur.get("runs") or 0), int(entry.get("runs") or 0)),
                         "sendable_prev": int(base.get("sendable_prev") or 0),
                         "goal_reached": bool(base.get("goal_reached")),
                         "partial_rows": _clean_partial(ahead.get("partial_rows"))}
                if bool(ahead.get("midrun")):
                    entry["midrun"] = True
                else:
                    entry.pop("midrun", None)
                # 開始時刻は、合流しても後退させない(より古い画面が合流したあと、別の計画との前後がひっくり返らないように)
                starts = [v for v in (cur.get("started"), entry.get("started")) if _valid_started(v)]
                if starts:
                    entry["started"] = max(starts)
        if run_id:
            old = cur if isinstance(cur, dict) else {}
            entry["partial_rows"], entry["row_runs"], entry["settled"] = _merge_rows(old, mine, run_id, settled)
        groups[key] = entry
        filelock.atomic_write(path, _dump(data, groups))
        return True


def why_no_history(out_dir, key):
    """この組の履歴が使えない(最初から集める)とき、画面・ログに出す理由の1行。履歴があるときは呼ばない"""
    area_key = key.split("|", 1)[0]
    groups = _read_all(out_dir).get("groups")
    if isinstance(groups, dict) and any(k != key and k.split("|", 1)[0] == area_key for k in groups):
        return "同じ場所の前回の記録はありますが、業種・キーワードの組み合わせが違うため、最初から集めます(組み合わせが前回と同じときだけ、続きから集めます)"
    return "この条件の前回の記録は無いため、最初から集めます"


def forget(out_dir, key):
    """この組の履歴を消す(最初からやり直す)"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = _path(out_dir)
    with filelock.locked(path):  # 履歴ファイルがまだ無くても印は書く(初回実行中の別画面の保存を断るため)
        if path.exists():  # 壊れた履歴は、書かずに例外にする(読めないまま書くと、他の組の記録まで消えるため)
            try:
                if not isinstance(json.loads(path.read_text(encoding="utf-8-sig")), dict):
                    raise ValueError("履歴の形が違います")
            except (OSError, ValueError) as e:
                raise ValueError(f"探索履歴が壊れているため、やり直しの印を書きませんでした: {e}") from e
        data = _read_all(out_dir)
        groups = data.get("groups") if isinstance(data.get("groups"), dict) else {}
        forgotten = data.get("forgotten") if isinstance(data.get("forgotten"), dict) else {}
        forgotten[key] = _generation(data, key) + 1  # この番号より前の世代で始まった実行の保存は、save が断る(組が無くても印は残す)
        groups.pop(key, None)
        data["forgotten"] = forgotten
        filelock.atomic_write(path, _dump(data, groups))


def resume_plan(entry, n_all, limit):
    """続きの計画。戻り: dict(start=検索を始める位置, skip=除く会社の鍵の集合, carry=今回の目標から引く前回の送れる会社の数,
    exhausted=前回までで全検索を終えている, note=画面・ログに出す1行)。entry が None なら最初から"""
    if not entry:
        return {"start": 0, "skip": set(), "carry": 0, "exhausted": False, "note": "", "restore": []}
    done = max(0, min(int(entry.get("jobs_done") or 0), n_all))
    skip = set(entry.get("checked") or {})
    prev_send = int(entry.get("sendable_prev") or 0)
    reached = bool(entry.get("goal_reached"))
    carry = 0 if reached else min(prev_send, max(limit - 1, 0))  # 目標を0以下にしない(今回少なくとも1社は探す)
    note = f"前回の続きから集めます(前回までに {len(skip)}社を調べ済み・検索は全{n_all}件のうち{done}件まで終えています)"
    if carry:
        note += f"。前回の送れる会社 {carry}社と合わせて目標{limit}社に届く形にします(今回の目標は {limit - carry}社)"
    exhausted = bool(n_all) and done >= n_all
    if exhausted:
        note = (f"前回までで、この地域・業種の検索 全{n_all}件をすべて終えています。調べ済みの{len(skip)}社は除きます。"
                "最初からやり直すときは「最初からやり直す」にチェックを入れてください")
    return {"start": done, "skip": skip, "carry": carry, "exhausted": exhausted, "note": note,
            "restore": _clean_partial(entry.get("partial_rows"))}  # 強制終了で出力に出なかった、送れる会社の行(呼び出し側が今回の出力に取り戻す)


def make_entry(prev, jobs_done, n_all, newly_checked, sendable_total, goal_reached, partial_rows=None, midrun=False, gen=None, started=None, run_id=None, settled_rows=()):
    """保存する履歴。newly_checked は {会社の鍵: "sendable"|"excluded"}。prev があれば調べ済みを引き継ぐ。
    partial_rows は、まだ出力に出ていない送れる会社の行(回の途中の保存だけが渡す。正常に終わった回の保存は渡さず、空にする)。
    gen は実行開始時の世代番号(generation)。midrun=True は回の途中の保存: sendable_total・goal_reached は開始時の値を持つだけなので、save は既に書かれた値を動かさない"""
    checked = dict((prev or {}).get("checked") or {})
    checked.update(newly_checked)
    e = {"jobs_done": int(jobs_done), "n_all": int(n_all), "checked": checked, "sendable_prev": int(sendable_total),
         "goal_reached": bool(goal_reached), "runs": int((prev or {}).get("runs") or 0) + 1,
         "partial_rows": list(partial_rows or []),
         "updated": dt.datetime.now().isoformat(timespec="seconds")}
    if midrun:
        e["midrun"] = True
    if run_id:
        e["run_id"] = str(run_id)
        e["settled_now"] = [_row_id(r) for r in settled_rows]  # この実行が出力に出した行(途中の行へ戻さない)
    if _valid_started(started):
        e["started"] = started  # この実行の開始時刻(time.time_ns())。検索の数が違う保存どうしで、あとに始まった実行の計画を残すために使う
    if _valid_gen(gen):
        e["gen"] = gen  # この実行が始まったときの世代番号(generation)。forget で進んでいたら save が書かない
    return e
