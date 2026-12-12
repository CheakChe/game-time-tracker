"""Провайдер достижений GOG Galaxy 2.0 (локальная SQLite-БД, слой library)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from tracker.io_utils import loads_json_bounded, open_sqlite_readonly

from ..models import GameMeta, make_achievement_item, slugify
from ..network import INTEGRATION_HEALTH
from ..scanners import find_gog_galaxy_db

__all__ = [
    "GogAchievementSource",
    "load_gog_galaxy_achievements",
]


def load_gog_galaxy_achievements(
    meta: GameMeta,
    db_path_override: Optional[Path] = None,
) -> Tuple[List[Dict], bool, str]:
    r"""
    Читает ачивки и личный прогресс из локальной SQLite-базы GOG Galaxy 2.0
    (C:\ProgramData\GOG.com\Galaxy\storage\galaxy-2.0.db) в режиме read-only.
    """
    db_path: Optional[Path] = None
    for cand in find_gog_galaxy_db(db_path_override):
        if cand.is_file():
            db_path = cand
            break
    if not db_path or not db_path.is_file():
        return [], False, "Локальная база GOG Galaxy (galaxy-2.0.db) не найдена"

    release_key = f"gog_{meta.app_id}" if (meta.store == "gog" and meta.app_id) else ""
    conn = None
    try:
        conn = open_sqlite_readonly(db_path, timeout=2.0)
        cur = conn.cursor()
        tables = {
            r[0].lower(): r[0]
            for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

        if not release_key and "limiteddetails" in tables:
            tbl = tables["limiteddetails"]
            cols = {c[1].lower() for c in cur.execute(f'PRAGMA table_info("{tbl}")').fetchall()}
            if "title" in cols and "productid" in cols:
                row = cur.execute(
                    f'SELECT productId FROM "{tbl}" WHERE lower(title) = lower(?) LIMIT 1',
                    (meta.title,),
                ).fetchone()
                if row and row[0]:
                    release_key = f"gog_{row[0]}"

        if not release_key:
            return [], False, "Не удалось определить GOG Product ID для этой игры"

        items: List[Dict] = []
        if "gamepieces" in tables and "gamepiecetypes" in tables:
            gp_tbl = tables["gamepieces"]
            gpt_tbl = tables["gamepiecetypes"]
            sql = (
                f'SELECT gp.value FROM "{gp_tbl}" gp '
                f'JOIN "{gpt_tbl}" gpt ON gp.gamePieceTypeId = gpt.id '
                "WHERE gp.releaseKey = ? AND lower(gpt.type) LIKE '%achiev%'"
            )
            rows = cur.execute(sql, (release_key,)).fetchall()
            for (val,) in rows:
                try:
                    parsed = loads_json_bounded(val, max_bytes=16 * 1024 * 1024, max_depth=24) if isinstance(val, str) else None
                except (json.JSONDecodeError, ValueError):
                    continue
                ach_list = parsed if isinstance(parsed, list) else (parsed.get("achievements") if isinstance(parsed, dict) else None)
                if not isinstance(ach_list, list):
                    continue
                for a in ach_list:
                    if not isinstance(a, dict):
                        continue
                    aid = str(a.get("achievement_key") or a.get("id") or a.get("name") or "").strip()
                    name = str(a.get("name") or aid).strip()
                    if not name:
                        continue
                    desc = str(a.get("description") or "").strip()
                    icon = str(a.get("image_url_unlocked") or a.get("icon") or "").strip()
                    icon_gray = str(a.get("image_url_locked") or icon).strip()
                    date_u = str(a.get("date_unlocked") or "").strip()
                    unlocked = bool(a.get("unlocked") or date_u)
                    pct = None
                    if a.get("rarity") is not None:
                        try:
                            pct = round(float(a.get("rarity")), 1)
                        except (TypeError, ValueError):
                            pct = None
                    items.append(make_achievement_item(
                        ach_id=aid or slugify(name),
                        name=name,
                        description=desc,
                        icon=icon,
                        icon_gray=icon_gray,
                        hidden=bool(a.get("visible") is False or a.get("hidden")),
                        percent=pct,
                        unlocked=unlocked,
                        unlocked_at=date_u[:19] if date_u else "",
                        auto_unlocked=unlocked,
                    ))

        if not items and "achievements" in tables:
            atbl = tables["achievements"]
            cols = [c[1] for c in cur.execute(f'PRAGMA table_info("{atbl}")').fetchall()]
            col_l = {c.lower(): c for c in cols}
            rk_col = col_l.get("releasekey") or col_l.get("gameid")
            if rk_col:
                q_rows = cur.execute(
                    f'SELECT * FROM "{atbl}" WHERE "{rk_col}" = ?',
                    (release_key,),
                ).fetchall()
                for row in q_rows:
                    rd = dict(zip([c.lower() for c in cols], row))
                    name = str(rd.get("name") or rd.get("title") or "").strip()
                    if not name:
                        continue
                    aid = str(rd.get("achievementkey") or rd.get("id") or slugify(name)).strip()
                    date_u = str(rd.get("dateunlocked") or rd.get("unlockdate") or "").strip()
                    unlocked = bool(rd.get("unlocked") or date_u)
                    items.append(make_achievement_item(
                        ach_id=aid,
                        name=name,
                        description=str(rd.get("description") or "").strip(),
                        icon=str(rd.get("imageurlunlocked") or rd.get("icon") or "").strip(),
                        icon_gray=str(rd.get("imageurllocked") or "").strip(),
                        hidden=bool(rd.get("hidden") or (rd.get("visible") == 0)),
                        unlocked=unlocked,
                        unlocked_at=date_u[:19] if date_u else "",
                        auto_unlocked=unlocked,
                    ))

        INTEGRATION_HEALTH.record_ok("gog_local", str(db_path))
        if not items:
            return [], False, "В базе GOG Galaxy нет ачивок для этой игры"
        return items, True, "Прогресс загружен автоматически из локальной базы GOG Galaxy"
    except (sqlite3.Error, OSError) as e:
        msg = str(e)
        cat = "db_locked" if "locked" in msg.lower() else ("schema_changed" if "no such" in msg.lower() else "local_io")
        INTEGRATION_HEALTH.record_error("gog_local", cat, f"Ошибка чтения ачивок GOG Galaxy: {msg}", context=str(db_path))
        return [], False, f"Не удалось прочитать базу GOG Galaxy: {e}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass



class GogAchievementSource:
    source_id: str = "gog"

    def search(self, query: str) -> List[Dict]:
        return []

    def fetch(self, source_ref: str | GameMeta) -> Tuple[List[Dict], str]:
        if isinstance(source_ref, GameMeta):
            meta = source_ref
        else:
            ref_str = str(source_ref or "").strip()
            if not ref_str:
                return [], "Не указан идентификатор игры GOG Galaxy"
            meta = GameMeta(
                slug="gog",
                title=ref_str,
                process_name="",
                store="gog",
                app_id=ref_str if ref_str.isdigit() else "",
            )
        items, _auto_prog, note = load_gog_galaxy_achievements(meta)
        return items, note
