"""
パンダロイヤル大会マネージャー - データベース管理モジュール (database.py)
Cloud Firestore（無料枠配慮のキャッシュ＋バージョン同期・同時書き込み対応）および
ローカル開発用 SQLite3 の両バックエンドに対応した CRUD 操作を提供します。
"""

from __future__ import annotations

import datetime
import hashlib
import os
import random
import sqlite3
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "panda_royal.db")
LEGACY_DEFAULT_URL = "https://panda-royal.streamlit.app/"

DEFAULT_ADMIN_LIMIT = "3"
DEFAULT_ROUND = "予選1"
DEFAULT_PHASE = "エントリーフェーズ"

ROUND_KEY_MAP = {
    "予選1": "q1",
    "予選2": "q2",
    "決勝": "final",
}

_backend_lock = threading.RLock()
_sqlite_lock = threading.RLock()


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _get_default_public_url() -> str:
    return os.getenv("PANDA_PUBLIC_URL", "").strip() or LEGACY_DEFAULT_URL


def _round_doc_prefix(round_name: str) -> str:
    if round_name in ROUND_KEY_MAP:
        return ROUND_KEY_MAP[round_name]
    return hashlib.sha256(round_name.encode("utf-8")).hexdigest()[:12]


def _hash_key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _default_settings_dict() -> Dict[str, str]:
    return {
        "admin_limit_champion": DEFAULT_ADMIN_LIMIT,
        "current_round": DEFAULT_ROUND,
        "current_phase": DEFAULT_PHASE,
        "custom_access_url": _get_default_public_url(),
    }


def _create_sqlite_schema(conn: sqlite3.Connection) -> None:
    cursor = conn.cursor()
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS players (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tsunagate_id TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL UNIQUE,
            role TEXT NOT NULL CHECK(role IN ('admin', 'general')),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS seats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            round TEXT NOT NULL CHECK(round IN ('予選1', '予選2', '決勝')),
            player_id INTEGER NOT NULL,
            table_name TEXT NOT NULL,
            seat_number INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (player_id) REFERENCES players(id) ON DELETE CASCADE,
            UNIQUE(round, player_id)
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS scores (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            round TEXT NOT NULL CHECK(round IN ('予選1', '予選2', '決勝')),
            player_id INTEGER NOT NULL,
            score INTEGER NOT NULL,
            table_name TEXT NOT NULL,
            rank_in_table INTEGER,
            rank_points INTEGER,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (player_id) REFERENCES players(id) ON DELETE CASCADE,
            UNIQUE(round, player_id)
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    conn.commit()


def _validate_sqlite_backup_bytes(data: bytes) -> Optional[Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, str]]]:
    """アップロードされた SQLite バイナリを検証し、4テーブルの内容を抽出します。"""
    if not data or not data.startswith(b"SQLite format 3\x00"):
        return None

    tmp_fd, tmp_path = tempfile.mkstemp(prefix="panda_verify_", suffix=".db")
    os.close(tmp_fd)
    required_tables = {"players", "seats", "scores", "app_settings"}
    try:
        with open(tmp_path, "wb") as f:
            f.write(data)

        conn = sqlite3.connect(tmp_path)
        conn.row_factory = sqlite3.Row
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                return None

            rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            existing_tables = {r["name"] for r in rows}
            if not required_tables.issubset(existing_tables):
                return None

            players = [dict(r) for r in conn.execute("SELECT id, tsunagate_id, name, role, created_at FROM players ORDER BY id ASC").fetchall()]
            seats = [dict(r) for r in conn.execute("SELECT id, round, player_id, table_name, seat_number, created_at FROM seats ORDER BY id ASC").fetchall()]
            scores = [dict(r) for r in conn.execute("SELECT id, round, player_id, score, table_name, rank_in_table, rank_points, updated_at FROM scores ORDER BY id ASC").fetchall()]
            settings_rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
            settings = {str(r["key"]): str(r["value"]) for r in settings_rows}
            return players, seats, scores, settings
        finally:
            conn.close()
    except Exception as e:
        print(f"Validate backup error: {e}")
        return None
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _build_sqlite_bytes_from_data(
    players: List[Dict[str, Any]],
    seats: List[Dict[str, Any]],
    scores: List[Dict[str, Any]],
    settings: Dict[str, str],
) -> bytes:
    """メモリ上のデータから互換性のある SQLite バックアップバイナリを生成します。"""
    tmp_fd, tmp_path = tempfile.mkstemp(prefix="panda_export_", suffix=".db")
    os.close(tmp_fd)
    try:
        conn = sqlite3.connect(tmp_path)
        _create_sqlite_schema(conn)
        cur = conn.cursor()

        for p in players:
            cur.execute(
                "INSERT INTO players (id, tsunagate_id, name, role, created_at) VALUES (?, ?, ?, ?, ?)",
                (int(p["id"]), str(p["tsunagate_id"]), str(p["name"]), str(p["role"]), str(p.get("created_at") or _utc_now_iso())),
            )

        for s in seats:
            cur.execute(
                "INSERT INTO seats (round, player_id, table_name, seat_number, created_at) VALUES (?, ?, ?, ?, ?)",
                (str(s["round"]), int(s["player_id"]), str(s["table_name"]), int(s["seat_number"]), str(s.get("created_at") or _utc_now_iso())),
            )

        for sc in scores:
            cur.execute(
                "INSERT INTO scores (round, player_id, score, table_name, rank_in_table, rank_points, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    str(sc["round"]),
                    int(sc["player_id"]),
                    int(sc["score"]),
                    str(sc["table_name"]),
                    sc.get("rank_in_table"),
                    sc.get("rank_points"),
                    str(sc.get("updated_at") or _utc_now_iso()),
                ),
            )

        for k, v in settings.items():
            cur.execute(
                "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
                (str(k), str(v)),
            )

        conn.commit()
        conn.close()

        with open(tmp_path, "rb") as f:
            return f.read()
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


# ==============================================================================
# Cloud Firestore バックエンド（無料枠配慮・同時書き込み対応）
# ==============================================================================
class FirestoreBackend:
    """Cloud Firestore を利用した同時書き込み対応・低読み取り回数キャッシュ付きバックエンド。"""

    META_TTL_SECONDS = 1.5
    BATCH_LIMIT = 400

    def __init__(self, project_id: Optional[str], database_id: str, root_name: str) -> None:
        from google.cloud import firestore  # 遅延インポート（SQLite単独実行時は不要）

        self._firestore = firestore
        client_kwargs: Dict[str, Any] = {}
        if project_id:
            client_kwargs["project"] = project_id
        if database_id:
            client_kwargs["database"] = database_id

        self.client = firestore.Client(**client_kwargs)
        self.root_ref = self.client.collection("panda_royal").document(root_name)
        self.meta_ref = self.root_ref.collection("meta").document("state")

        self._lock = threading.RLock()
        self._id_lock = threading.Lock()
        self._last_generated_id = 0
        self._initialized_checked = False
        self._meta_checked_at = 0.0
        self._versions: Dict[str, int] = {
            "players_v": -1,
            "seats_v": -1,
            "scores_v": -1,
            "settings_v": -1,
        }
        self._players: List[Dict[str, Any]] = []
        self._seats: List[Dict[str, Any]] = []
        self._scores: List[Dict[str, Any]] = []
        self._settings: Dict[str, str] = {}

    def _col(self, name: str):
        return self.root_ref.collection(name)

    def _invalidate_cache(self, *sections: str) -> None:
        """書き込み直後のサーバー内キャッシュを無効化し、次回読み取りで最新を取得します。"""
        with self._lock:
            self._meta_checked_at = 0.0
            for sec in sections:
                key = f"{sec}_v"
                if key in self._versions:
                    self._versions[key] = -1

    def _commit_in_chunks(self, operations: List[Tuple[str, Any, Any]]) -> None:
        """Firestore の1バッチ上限(500件)を超えないよう分割コミットします。"""
        if not operations:
            return
        for idx in range(0, len(operations), self.BATCH_LIMIT):
            chunk = operations[idx : idx + self.BATCH_LIMIT]
            batch = self.client.batch()
            for op_type, ref, data in chunk:
                if op_type == "set":
                    batch.set(ref, data)
                elif op_type == "update":
                    batch.update(ref, data)
                elif op_type == "delete":
                    batch.delete(ref)
            batch.commit()

    def init_db(self) -> None:
        """初回のみ Firestore のメタ状態とデフォルト設定を初期化します。"""
        with self._lock:
            if self._initialized_checked:
                return

            meta_snap = self.meta_ref.get()
            env_public_url = os.getenv("PANDA_PUBLIC_URL", "").strip()
            defaults = _default_settings_dict()

            if not meta_snap.exists:
                batch = self.client.batch()
                batch.set(
                    self.meta_ref,
                    {
                        "initialized": True,
                        "players_v": 1,
                        "seats_v": 1,
                        "scores_v": 1,
                        "settings_v": 1,
                        "next_player_id": 1,
                    },
                )
                for k, v in defaults.items():
                    batch.set(self._col("settings").document(k), {"value": v})
                batch.commit()
                self._invalidate_cache("players", "seats", "scores", "settings")
            else:
                # custom_access_url が旧デフォルトのままで PANDA_PUBLIC_URL が指定されていれば更新
                if env_public_url and env_public_url != LEGACY_DEFAULT_URL:
                    url_ref = self._col("settings").document("custom_access_url")
                    url_snap = url_ref.get()
                    curr_val = (url_snap.to_dict() or {}).get("value", "") if url_snap.exists else ""
                    if not curr_val or curr_val == LEGACY_DEFAULT_URL:
                        batch = self.client.batch()
                        batch.set(url_ref, {"value": env_public_url})
                        batch.update(self.meta_ref, {"settings_v": self._firestore.Increment(1)})
                        batch.commit()
                        self._invalidate_cache("settings")

            self._initialized_checked = True

    def _ensure_fresh(self, *sections: str) -> None:
        """メタバージョンを確認し、変更があったコレクションのみ Firestore から再取得します。"""
        with self._lock:
            if not self._initialized_checked:
                self.init_db()

            now = time.monotonic()
            all_loaded = all(self._versions[f"{sec}_v"] >= 0 for sec in sections)
            if all_loaded and (now - self._meta_checked_at) < self.META_TTL_SECONDS:
                return

            meta_snap = self.meta_ref.get()
            if not meta_snap.exists:
                self._initialized_checked = False
                self.init_db()
                meta_snap = self.meta_ref.get()

            meta_data = meta_snap.to_dict() or {}
            for sec in sections:
                ver_key = f"{sec}_v"
                remote_ver = int(meta_data.get(ver_key, 0))
                if remote_ver != self._versions[ver_key]:
                    self._reload_section(sec)
                    self._versions[ver_key] = remote_ver

            self._meta_checked_at = time.monotonic()

    def _reload_section(self, sec: str) -> None:
        if sec == "settings":
            settings_map: Dict[str, str] = {}
            for doc in self._col("settings").stream():
                data = doc.to_dict() or {}
                settings_map[doc.id] = str(data.get("value", ""))
            self._settings = settings_map
        elif sec == "players":
            players_list: List[Dict[str, Any]] = []
            for doc in self._col("players").stream():
                data = doc.to_dict() or {}
                players_list.append(
                    {
                        "id": int(data["id"]),
                        "tsunagate_id": str(data["tsunagate_id"]),
                        "name": str(data["name"]),
                        "role": str(data["role"]),
                        "created_at": str(data.get("created_at") or ""),
                    }
                )
            players_list.sort(key=lambda x: x["id"])
            self._players = players_list
        elif sec == "seats":
            seats_list: List[Dict[str, Any]] = []
            for doc in self._col("seats").stream():
                data = doc.to_dict() or {}
                seats_list.append(
                    {
                        "id": int(data.get("id") or 0),
                        "round": str(data["round"]),
                        "player_id": int(data["player_id"]),
                        "table_name": str(data["table_name"]),
                        "seat_number": int(data["seat_number"]),
                        "created_at": str(data.get("created_at") or ""),
                    }
                )
            seats_list.sort(key=lambda x: (x["round"], x["table_name"], x["seat_number"]))
            self._seats = seats_list
        elif sec == "scores":
            scores_list: List[Dict[str, Any]] = []
            for doc in self._col("scores").stream():
                data = doc.to_dict() or {}
                scores_list.append(
                    {
                        "id": int(data.get("id") or 0),
                        "round": str(data["round"]),
                        "player_id": int(data["player_id"]),
                        "score": int(data["score"]),
                        "table_name": str(data["table_name"]),
                        "rank_in_table": data.get("rank_in_table"),
                        "rank_points": data.get("rank_points"),
                        "updated_at": str(data.get("updated_at") or ""),
                    }
                )
            scores_list.sort(key=lambda x: (x["round"], x["table_name"], -x["score"]))
            self._scores = scores_list

    # --- 設定 ---
    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock:
            self._ensure_fresh("settings")
            return self._settings.get(key, default)

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            self.init_db()
            batch = self.client.batch()
            batch.set(self._col("settings").document(key), {"value": str(value)})
            batch.update(self.meta_ref, {"settings_v": self._firestore.Increment(1)})
            batch.commit()
            self._invalidate_cache("settings")

    # --- 参加者 ---
    def _next_unique_player_id(self) -> int:
        """複数インスタンス間でも衝突しにくい単調増加の一意整数IDを生成します。"""
        with self._id_lock:
            candidate = (int(time.time() * 1_000_000) * 100) + random.randint(0, 99)
            if candidate <= self._last_generated_id:
                candidate = self._last_generated_id + 1
            self._last_generated_id = candidate
            return candidate

    def add_player(self, tsunagate_id: str, name: str, role: str) -> Tuple[bool, str]:
        tid_clean = tsunagate_id.strip()
        name_clean = name.strip()
        if not tid_clean:
            return False, "つなげーとIDを入力してください。"
        if not name_clean:
            return False, "ニックネームを入力してください。"
        if role not in ("admin", "general"):
            return False, f"不正な属性です: {role}"

        self.init_db()
        ut_ref = self._col("unique_tsunagate").document(_hash_key(tid_clean))
        un_ref = self._col("unique_name").document(_hash_key(name_clean))
        players_col = self._col("players")
        now_iso = _utc_now_iso()
        new_id = self._next_unique_player_id()
        player_ref = players_col.document(str(new_id))

        @self._firestore.transactional
        def _txn_add(txn) -> Tuple[bool, str]:
            ut_snap = ut_ref.get(transaction=txn)
            un_snap = un_ref.get(transaction=txn)

            if ut_snap.exists:
                return False, "このつなげーとIDは既に登録されています。"
            if un_snap.exists:
                return False, "この名前は既に登録されています。"

            txn.set(
                player_ref,
                {
                    "id": new_id,
                    "tsunagate_id": tid_clean,
                    "name": name_clean,
                    "role": role,
                    "created_at": now_iso,
                },
            )
            txn.set(ut_ref, {"player_id": new_id, "value": tid_clean})
            txn.set(un_ref, {"player_id": new_id, "value": name_clean})
            return True, "登録が完了しました！"

        from google.api_core import exceptions as gexc

        last_err: Optional[Exception] = None
        for attempt in range(6):
            transaction = self.client.transaction(max_attempts=10)
            try:
                ok, msg = _txn_add(transaction)
                if ok:
                    self.meta_ref.update({"players_v": self._firestore.Increment(1)})
                    self._invalidate_cache("players")
                return ok, msg
            except (gexc.Aborted, ValueError) as exc:
                last_err = exc
                time.sleep(random.uniform(0.05, 0.25) * (attempt + 1))

        raise RuntimeError(f"登録処理が混み合っているため完了できませんでした: {last_err}")

    def get_all_players(self) -> List[Dict[str, Any]]:
        with self._lock:
            self._ensure_fresh("players")
            return [dict(p) for p in self._players]

    def update_player_role(self, player_id: int, role: str) -> None:
        self.update_player_roles_bulk({player_id: role})

    def update_player_roles_bulk(self, role_dict: Dict[int, str]) -> None:
        if not role_dict:
            return
        with self._lock:
            self.init_db()
            batch = self.client.batch()
            updated = False
            for pid, role in role_dict.items():
                p_ref = self._col("players").document(str(int(pid)))
                if p_ref.get().exists:
                    batch.update(p_ref, {"role": str(role)})
                    updated = True
            if updated:
                batch.update(self.meta_ref, {"players_v": self._firestore.Increment(1)})
                batch.commit()
                self._invalidate_cache("players")

    def delete_player(self, player_id: int) -> None:
        pid_int = int(player_id)
        with self._lock:
            self.init_db()
            p_ref = self._col("players").document(str(pid_int))
            p_snap = p_ref.get()
            if not p_snap.exists:
                return
            p_data = p_snap.to_dict() or {}

            ops: List[Tuple[str, Any, Any]] = [("delete", p_ref, None)]
            tid = str(p_data.get("tsunagate_id") or "")
            name = str(p_data.get("name") or "")
            if tid:
                ops.append(("delete", self._col("unique_tsunagate").document(_hash_key(tid)), None))
            if name:
                ops.append(("delete", self._col("unique_name").document(_hash_key(name)), None))

            for seat_doc in self._col("seats").stream():
                if int((seat_doc.to_dict() or {}).get("player_id", -1)) == pid_int:
                    ops.append(("delete", seat_doc.reference, None))

            for score_doc in self._col("scores").stream():
                if int((score_doc.to_dict() or {}).get("player_id", -1)) == pid_int:
                    ops.append(("delete", score_doc.reference, None))

            ops.append(
                (
                    "update",
                    self.meta_ref,
                    {
                        "players_v": self._firestore.Increment(1),
                        "seats_v": self._firestore.Increment(1),
                        "scores_v": self._firestore.Increment(1),
                    },
                )
            )
            self._commit_in_chunks(ops)
            self._invalidate_cache("players", "seats", "scores")

    # --- 座席 ---
    def save_seats(self, round_name: str, assignments: List[Dict[str, Any]]) -> None:
        with self._lock:
            self.init_db()
            r_prefix = _round_doc_prefix(round_name)
            now_iso = _utc_now_iso()
            ops: List[Tuple[str, Any, Any]] = []

            new_doc_ids = set()
            for idx, a in enumerate(assignments, start=1):
                pid = int(a["player_id"])
                doc_id = f"{r_prefix}__{pid}"
                new_doc_ids.add(doc_id)
                ops.append(
                    (
                        "set",
                        self._col("seats").document(doc_id),
                        {
                            "id": idx,
                            "round": round_name,
                            "player_id": pid,
                            "table_name": str(a["table_name"]),
                            "seat_number": int(a["seat_number"]),
                            "created_at": now_iso,
                        },
                    )
                )

            for doc in self._col("seats").stream():
                data = doc.to_dict() or {}
                if data.get("round") == round_name and doc.id not in new_doc_ids:
                    ops.append(("delete", doc.reference, None))

            ops.append(("update", self.meta_ref, {"seats_v": self._firestore.Increment(1)}))
            self._commit_in_chunks(ops)
            self._invalidate_cache("seats")

    def get_seats_by_round(self, round_name: str) -> List[Dict[str, Any]]:
        with self._lock:
            self._ensure_fresh("players", "seats")
            player_map = {p["id"]: p for p in self._players}
            rows: List[Dict[str, Any]] = []
            for s in self._seats:
                if s["round"] != round_name:
                    continue
                p = player_map.get(s["player_id"])
                if not p:
                    continue
                rows.append(
                    {
                        "seat_id": s["id"],
                        "round": s["round"],
                        "table_name": s["table_name"],
                        "seat_number": s["seat_number"],
                        "player_id": p["id"],
                        "tsunagate_id": p["tsunagate_id"],
                        "player_name": p["name"],
                        "role": p["role"],
                    }
                )
            rows.sort(key=lambda x: (x["table_name"], x["seat_number"]))
            return rows

    def get_player_seat(self, round_name: str, player_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            self._ensure_fresh("seats")
            pid = int(player_id)
            for s in self._seats:
                if s["round"] == round_name and s["player_id"] == pid:
                    return {"table_name": s["table_name"], "seat_number": s["seat_number"]}
            return None

    # --- スコア ---
    def save_score(self, round_name: str, player_id: int, score: int, table_name: str) -> None:
        with self._lock:
            self.init_db()
            pid = int(player_id)
            doc_id = f"{_round_doc_prefix(round_name)}__{pid}"
            batch = self.client.batch()
            batch.set(
                self._col("scores").document(doc_id),
                {
                    "id": pid,
                    "round": round_name,
                    "player_id": pid,
                    "score": int(score),
                    "table_name": str(table_name),
                    "rank_in_table": None,
                    "rank_points": None,
                    "updated_at": _utc_now_iso(),
                },
            )
            batch.update(self.meta_ref, {"scores_v": self._firestore.Increment(1)})
            batch.commit()
            self._invalidate_cache("scores")

    def delete_score(self, round_name: str, player_id: int) -> None:
        with self._lock:
            self.init_db()
            doc_id = f"{_round_doc_prefix(round_name)}__{int(player_id)}"
            batch = self.client.batch()
            batch.delete(self._col("scores").document(doc_id))
            batch.update(self.meta_ref, {"scores_v": self._firestore.Increment(1)})
            batch.commit()
            self._invalidate_cache("scores")

    def get_scores_by_round(self, round_name: str) -> List[Dict[str, Any]]:
        with self._lock:
            self._ensure_fresh("players", "scores")
            player_map = {p["id"]: p for p in self._players}
            rows: List[Dict[str, Any]] = []
            for sc in self._scores:
                if sc["round"] != round_name:
                    continue
                p = player_map.get(sc["player_id"])
                if not p:
                    continue
                rows.append(
                    {
                        "score_id": sc["id"],
                        "round": sc["round"],
                        "player_id": sc["player_id"],
                        "score": sc["score"],
                        "table_name": sc["table_name"],
                        "rank_in_table": sc["rank_in_table"],
                        "rank_points": sc["rank_points"],
                        "updated_at": sc["updated_at"],
                        "player_name": p["name"],
                        "role": p["role"],
                    }
                )
            rows.sort(key=lambda x: (x["table_name"], -x["score"]))
            return rows

    def update_rank_points_in_db(self, round_name: str, rank_updates: List[Dict[str, Any]]) -> None:
        if not rank_updates:
            return
        with self._lock:
            self.init_db()
            r_prefix = _round_doc_prefix(round_name)
            ops: List[Tuple[str, Any, Any]] = []
            for item in rank_updates:
                doc_id = f"{r_prefix}__{int(item['player_id'])}"
                ops.append(
                    (
                        "update",
                        self._col("scores").document(doc_id),
                        {
                            "rank_in_table": item["rank_in_table"],
                            "rank_points": item["rank_points"],
                        },
                    )
                )
            ops.append(("update", self.meta_ref, {"scores_v": self._firestore.Increment(1)}))
            try:
                self._commit_in_chunks(ops)
            except Exception:
                # 同時削除などで一部ドキュメントが無くなっていた場合は存在確認して再実行
                safe_ops: List[Tuple[str, Any, Any]] = []
                for op_type, ref, data in ops[:-1]:
                    if ref.get().exists:
                        safe_ops.append((op_type, ref, data))
                if safe_ops:
                    safe_ops.append(ops[-1])
                    self._commit_in_chunks(safe_ops)
            self._invalidate_cache("scores")

    def get_all_scores_summary(self) -> List[Dict[str, Any]]:
        with self._lock:
            self._ensure_fresh("players", "scores")
            scores_by_player: Dict[int, List[Dict[str, Any]]] = {}
            for sc in self._scores:
                scores_by_player.setdefault(sc["player_id"], []).append(sc)

            rows: List[Dict[str, Any]] = []
            for p in self._players:
                pid = p["id"]
                p_scores = sorted(scores_by_player.get(pid, []), key=lambda x: x["round"])
                if not p_scores:
                    rows.append(
                        {
                            "player_id": pid,
                            "tsunagate_id": p["tsunagate_id"],
                            "player_name": p["name"],
                            "role": p["role"],
                            "round": None,
                            "score": None,
                            "table_name": None,
                            "rank_in_table": None,
                            "rank_points": None,
                        }
                    )
                else:
                    for sc in p_scores:
                        rows.append(
                            {
                                "player_id": pid,
                                "tsunagate_id": p["tsunagate_id"],
                                "player_name": p["name"],
                                "role": p["role"],
                                "round": sc["round"],
                                "score": sc["score"],
                                "table_name": sc["table_name"],
                                "rank_in_table": sc["rank_in_table"],
                                "rank_points": sc["rank_points"],
                            }
                        )
            return rows

    # --- リセット / バックアップ互換 ---
    def reset_all_data(self) -> None:
        with self._lock:
            self.init_db()
            ops: List[Tuple[str, Any, Any]] = []
            for col_name in ("players", "unique_tsunagate", "unique_name", "seats", "scores"):
                for doc in self._col(col_name).stream():
                    ops.append(("delete", doc.reference, None))

            ops.append(("set", self._col("settings").document("admin_limit_champion"), {"value": DEFAULT_ADMIN_LIMIT}))
            ops.append(("set", self._col("settings").document("current_round"), {"value": DEFAULT_ROUND}))
            ops.append(("set", self._col("settings").document("current_phase"), {"value": DEFAULT_PHASE}))
            ops.append(
                (
                    "set",
                    self.meta_ref,
                    {
                        "initialized": True,
                        "players_v": int(max(1, self._versions.get("players_v", 1)) + 1),
                        "seats_v": int(max(1, self._versions.get("seats_v", 1)) + 1),
                        "scores_v": int(max(1, self._versions.get("scores_v", 1)) + 1),
                        "settings_v": int(max(1, self._versions.get("settings_v", 1)) + 1),
                        "next_player_id": 1,
                    },
                )
            )
            self._commit_in_chunks(ops)
            self._invalidate_cache("players", "seats", "scores", "settings")

    def get_db_bytes(self) -> bytes:
        with self._lock:
            self._ensure_fresh("players", "seats", "scores", "settings")
            return _build_sqlite_bytes_from_data(self._players, self._seats, self._scores, self._settings)

    def restore_db_from_bytes(self, data: bytes) -> bool:
        parsed = _validate_sqlite_backup_bytes(data)
        if parsed is None:
            return False
        players, seats, scores, settings = parsed

        with self._lock:
            self.init_db()
            ops: List[Tuple[str, Any, Any]] = []
            for col_name in ("players", "unique_tsunagate", "unique_name", "seats", "scores", "settings"):
                for doc in self._col(col_name).stream():
                    ops.append(("delete", doc.reference, None))

            max_pid = 0
            for p in players:
                pid = int(p["id"])
                max_pid = max(max_pid, pid)
                tid = str(p["tsunagate_id"]).strip()
                name = str(p["name"]).strip()
                ops.append(
                    (
                        "set",
                        self._col("players").document(str(pid)),
                        {
                            "id": pid,
                            "tsunagate_id": tid,
                            "name": name,
                            "role": str(p["role"]),
                            "created_at": str(p.get("created_at") or _utc_now_iso()),
                        },
                    )
                )
                ops.append(("set", self._col("unique_tsunagate").document(_hash_key(tid)), {"player_id": pid, "value": tid}))
                ops.append(("set", self._col("unique_name").document(_hash_key(name)), {"player_id": pid, "value": name}))

            for idx, s in enumerate(seats, start=1):
                r_name = str(s["round"])
                pid = int(s["player_id"])
                ops.append(
                    (
                        "set",
                        self._col("seats").document(f"{_round_doc_prefix(r_name)}__{pid}"),
                        {
                            "id": int(s.get("id") or idx),
                            "round": r_name,
                            "player_id": pid,
                            "table_name": str(s["table_name"]),
                            "seat_number": int(s["seat_number"]),
                            "created_at": str(s.get("created_at") or _utc_now_iso()),
                        },
                    )
                )

            for idx, sc in enumerate(scores, start=1):
                r_name = str(sc["round"])
                pid = int(sc["player_id"])
                ops.append(
                    (
                        "set",
                        self._col("scores").document(f"{_round_doc_prefix(r_name)}__{pid}"),
                        {
                            "id": int(sc.get("id") or idx),
                            "round": r_name,
                            "player_id": pid,
                            "score": int(sc["score"]),
                            "table_name": str(sc["table_name"]),
                            "rank_in_table": sc.get("rank_in_table"),
                            "rank_points": sc.get("rank_points"),
                            "updated_at": str(sc.get("updated_at") or _utc_now_iso()),
                        },
                    )
                )

            merged_settings = _default_settings_dict()
            merged_settings.update(settings)
            for k, v in merged_settings.items():
                ops.append(("set", self._col("settings").document(k), {"value": str(v)}))

            ops.append(
                (
                    "set",
                    self.meta_ref,
                    {
                        "initialized": True,
                        "players_v": int(max(1, self._versions.get("players_v", 1)) + 1),
                        "seats_v": int(max(1, self._versions.get("seats_v", 1)) + 1),
                        "scores_v": int(max(1, self._versions.get("scores_v", 1)) + 1),
                        "settings_v": int(max(1, self._versions.get("settings_v", 1)) + 1),
                        "next_player_id": max_pid + 1,
                    },
                )
            )
            self._commit_in_chunks(ops)
            self._invalidate_cache("players", "seats", "scores", "settings")
            return True


# ==============================================================================
# SQLite3 バックエンド（ローカル開発・オフラインテスト用）
# ==============================================================================
class SQLiteBackend:
    """ローカル開発・オフライン単体テスト用の SQLite3 バックエンド。"""

    def __init__(self, db_path: str = DB_PATH) -> None:
        self.db_path = db_path

    def get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        try:
            conn.execute("PRAGMA journal_mode = WAL")
        except sqlite3.DatabaseError:
            pass
        return conn

    def init_db(self) -> None:
        with _sqlite_lock:
            conn = self.get_connection()
            _create_sqlite_schema(conn)
            cursor = conn.cursor()

            for key, value in _default_settings_dict().items():
                cursor.execute(
                    "INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)",
                    (key, value),
                )

            env_public_url = os.getenv("PANDA_PUBLIC_URL", "").strip()
            if env_public_url and env_public_url != LEGACY_DEFAULT_URL:
                cursor.execute("SELECT value FROM app_settings WHERE key = 'custom_access_url'")
                row = cursor.fetchone()
                if row and row["value"] == LEGACY_DEFAULT_URL:
                    cursor.execute(
                        "UPDATE app_settings SET value = ? WHERE key = 'custom_access_url'",
                        (env_public_url,),
                    )

            conn.commit()
            conn.close()

    def get_setting(self, key: str, default: str = "") -> str:
        with _sqlite_lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM app_settings WHERE key = ?", (key,))
            row = cursor.fetchone()
            conn.close()
            return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with _sqlite_lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO app_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )
            conn.commit()
            conn.close()

    def add_player(self, tsunagate_id: str, name: str, role: str) -> Tuple[bool, str]:
        with _sqlite_lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            try:
                cursor.execute(
                    "INSERT INTO players (tsunagate_id, name, role) VALUES (?, ?, ?)",
                    (tsunagate_id.strip(), name.strip(), role),
                )
                conn.commit()
                added = True
                msg = "登録が完了しました！"
            except sqlite3.IntegrityError as e:
                added = False
                err_msg = str(e)
                if "tsunagate_id" in err_msg:
                    msg = "このつなげーとIDは既に登録されています。"
                elif "name" in err_msg:
                    msg = "この名前は既に登録されています。"
                else:
                    msg = f"登録エラー: {err_msg}"
            finally:
                conn.close()
            return added, msg

    def get_all_players(self) -> List[Dict[str, Any]]:
        with _sqlite_lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM players ORDER BY id ASC")
            rows = [dict(r) for r in cursor.fetchall()]
            conn.close()
            return rows

    def update_player_role(self, player_id: int, role: str) -> None:
        with _sqlite_lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute("UPDATE players SET role = ? WHERE id = ?", (role, player_id))
            conn.commit()
            conn.close()

    def update_player_roles_bulk(self, role_dict: Dict[int, str]) -> None:
        with _sqlite_lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            for player_id, role in role_dict.items():
                cursor.execute("UPDATE players SET role = ? WHERE id = ?", (role, player_id))
            conn.commit()
            conn.close()

    def delete_player(self, player_id: int) -> None:
        with _sqlite_lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute("PRAGMA foreign_keys = ON")
            cursor.execute("DELETE FROM players WHERE id = ?", (player_id,))
            conn.commit()
            conn.close()

    def save_seats(self, round_name: str, assignments: List[Dict[str, Any]]) -> None:
        with _sqlite_lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute("DELETE FROM seats WHERE round = ?", (round_name,))
            for a in assignments:
                cursor.execute(
                    "INSERT INTO seats (round, player_id, table_name, seat_number) VALUES (?, ?, ?, ?)",
                    (round_name, a["player_id"], a["table_name"], a["seat_number"]),
                )
            conn.commit()
            conn.close()

    def get_seats_by_round(self, round_name: str) -> List[Dict[str, Any]]:
        with _sqlite_lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT
                    s.id AS seat_id,
                    s.round,
                    s.table_name,
                    s.seat_number,
                    p.id AS player_id,
                    p.tsunagate_id,
                    p.name AS player_name,
                    p.role
                FROM seats s
                JOIN players p ON s.player_id = p.id
                WHERE s.round = ?
                ORDER BY s.table_name ASC, s.seat_number ASC
                """,
                (round_name,),
            )
            rows = [dict(r) for r in cursor.fetchall()]
            conn.close()
            return rows

    def get_player_seat(self, round_name: str, player_id: int) -> Optional[Dict[str, Any]]:
        with _sqlite_lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute(
                "SELECT table_name, seat_number FROM seats WHERE round = ? AND player_id = ?",
                (round_name, player_id),
            )
            row = cursor.fetchone()
            conn.close()
            return dict(row) if row else None

    def save_score(self, round_name: str, player_id: int, score: int, table_name: str) -> None:
        with _sqlite_lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO scores (round, player_id, score, table_name, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(round, player_id) DO UPDATE SET
                    score = excluded.score,
                    table_name = excluded.table_name,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (round_name, player_id, score, table_name),
            )
            conn.commit()
            conn.close()

    def delete_score(self, round_name: str, player_id: int) -> None:
        with _sqlite_lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM scores WHERE round = ? AND player_id = ?",
                (round_name, player_id),
            )
            conn.commit()
            conn.close()

    def get_scores_by_round(self, round_name: str) -> List[Dict[str, Any]]:
        with _sqlite_lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT
                    s.id AS score_id,
                    s.round,
                    s.player_id,
                    s.score,
                    s.table_name,
                    s.rank_in_table,
                    s.rank_points,
                    s.updated_at,
                    p.name AS player_name,
                    p.role
                FROM scores s
                JOIN players p ON s.player_id = p.id
                WHERE s.round = ?
                ORDER BY s.table_name ASC, s.score DESC
                """,
                (round_name,),
            )
            rows = [dict(r) for r in cursor.fetchall()]
            conn.close()
            return rows

    def update_rank_points_in_db(self, round_name: str, rank_updates: List[Dict[str, Any]]) -> None:
        with _sqlite_lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            for item in rank_updates:
                cursor.execute(
                    """
                    UPDATE scores
                    SET rank_in_table = ?, rank_points = ?
                    WHERE round = ? AND player_id = ?
                    """,
                    (item["rank_in_table"], item["rank_points"], round_name, item["player_id"]),
                )
            conn.commit()
            conn.close()

    def get_all_scores_summary(self) -> List[Dict[str, Any]]:
        with _sqlite_lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT
                    p.id AS player_id,
                    p.tsunagate_id,
                    p.name AS player_name,
                    p.role,
                    s.round,
                    s.score,
                    s.table_name,
                    s.rank_in_table,
                    s.rank_points
                FROM players p
                LEFT JOIN scores s ON p.id = s.player_id
                ORDER BY p.id ASC, s.round ASC
                """
            )
            rows = [dict(r) for r in cursor.fetchall()]
            conn.close()
            return rows

    def reset_all_data(self) -> None:
        with _sqlite_lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute("DELETE FROM scores")
            cursor.execute("DELETE FROM seats")
            cursor.execute("DELETE FROM players")
            cursor.execute("UPDATE app_settings SET value = ? WHERE key = 'admin_limit_champion'", (DEFAULT_ADMIN_LIMIT,))
            cursor.execute("UPDATE app_settings SET value = ? WHERE key = 'current_round'", (DEFAULT_ROUND,))
            cursor.execute("UPDATE app_settings SET value = ? WHERE key = 'current_phase'", (DEFAULT_PHASE,))
            conn.commit()
            conn.close()

    def get_db_bytes(self) -> bytes:
        with _sqlite_lock:
            if not os.path.exists(self.db_path):
                return b""
            tmp_fd, tmp_snap = tempfile.mkstemp(prefix="panda_dl_", suffix=".db")
            os.close(tmp_fd)
            try:
                src_conn = sqlite3.connect(self.db_path, timeout=30.0)
                dst_conn = sqlite3.connect(tmp_snap, timeout=30.0)
                try:
                    src_conn.backup(dst_conn)
                finally:
                    dst_conn.close()
                    src_conn.close()
                with open(tmp_snap, "rb") as f:
                    return f.read()
            finally:
                if os.path.exists(tmp_snap):
                    try:
                        os.remove(tmp_snap)
                    except OSError:
                        pass

    def restore_db_from_bytes(self, data: bytes) -> bool:
        if _validate_sqlite_backup_bytes(data) is None:
            return False

        with _sqlite_lock:
            tmp_path = f"{self.db_path}.restore_tmp"
            try:
                with open(tmp_path, "wb") as f:
                    f.write(data)
                for suffix in ("-wal", "-shm"):
                    sidecar = f"{self.db_path}{suffix}"
                    if os.path.exists(sidecar):
                        try:
                            os.remove(sidecar)
                        except OSError:
                            pass
                os.replace(tmp_path, self.db_path)
                self.init_db()
                return True
            except Exception as e:
                print(f"Restore DB error: {e}")
                return False
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass


# ==============================================================================
# バックエンド選択・公開ファサード関数
# ==============================================================================
_backend_instance: Optional[Any] = None
_backend_signature: Optional[Tuple[str, str, str, str]] = None


def _resolve_backend_config() -> Tuple[str, str, str, str]:
    mode = os.getenv("PANDA_DB_BACKEND", "").strip().lower()
    project_id = os.getenv("PANDA_FIRESTORE_PROJECT", "").strip() or os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
    database_id = os.getenv("PANDA_FIRESTORE_DATABASE", "(default)").strip() or "(default)"
    root_name = os.getenv("PANDA_FIRESTORE_ROOT", "prod").strip() or "prod"

    if not mode:
        mode = "firestore" if project_id else "sqlite"
    if mode not in ("firestore", "sqlite"):
        raise ValueError(f"Unsupported PANDA_DB_BACKEND: {mode}")
    return mode, project_id, database_id, root_name


def _get_backend():
    global _backend_instance, _backend_signature
    sig = _resolve_backend_config()
    with _backend_lock:
        if _backend_instance is None or _backend_signature != sig:
            mode, project_id, database_id, root_name = sig
            if mode == "firestore":
                _backend_instance = FirestoreBackend(
                    project_id=project_id or None,
                    database_id=database_id,
                    root_name=root_name,
                )
            else:
                _backend_instance = SQLiteBackend(DB_PATH)
            _backend_signature = sig
        return _backend_instance


def init_db() -> None:
    _get_backend().init_db()


def get_setting(key: str, default: str = "") -> str:
    return _get_backend().get_setting(key, default)


def set_setting(key: str, value: str) -> None:
    _get_backend().set_setting(key, value)


def add_player(tsunagate_id: str, name: str, role: str) -> Tuple[bool, str]:
    return _get_backend().add_player(tsunagate_id, name, role)


def get_all_players() -> List[Dict[str, Any]]:
    return _get_backend().get_all_players()


def update_player_role(player_id: int, role: str) -> None:
    _get_backend().update_player_role(player_id, role)


def update_player_roles_bulk(role_dict: Dict[int, str]) -> None:
    _get_backend().update_player_roles_bulk(role_dict)


def delete_player(player_id: int) -> None:
    _get_backend().delete_player(player_id)


def save_seats(round_name: str, assignments: List[Dict[str, Any]]) -> None:
    _get_backend().save_seats(round_name, assignments)


def get_seats_by_round(round_name: str) -> List[Dict[str, Any]]:
    return _get_backend().get_seats_by_round(round_name)


def get_player_seat(round_name: str, player_id: int) -> Optional[Dict[str, Any]]:
    return _get_backend().get_player_seat(round_name, player_id)


def save_score(round_name: str, player_id: int, score: int, table_name: str) -> None:
    _get_backend().save_score(round_name, player_id, score, table_name)


def delete_score(round_name: str, player_id: int) -> None:
    _get_backend().delete_score(round_name, player_id)


def get_scores_by_round(round_name: str) -> List[Dict[str, Any]]:
    return _get_backend().get_scores_by_round(round_name)


def update_rank_points_in_db(round_name: str, rank_updates: List[Dict[str, Any]]) -> None:
    _get_backend().update_rank_points_in_db(round_name, rank_updates)


def get_all_scores_summary() -> List[Dict[str, Any]]:
    return _get_backend().get_all_scores_summary()


def reset_all_data() -> None:
    _get_backend().reset_all_data()


def get_db_bytes() -> bytes:
    return _get_backend().get_db_bytes()


def restore_db_from_bytes(data: bytes) -> bool:
    return _get_backend().restore_db_from_bytes(data)
