"""
パンダロイヤル大会マネージャー - データベース管理モジュール (database.py)
SQLite3を使用したデータベースの初期化、接続、CRUD操作および
Google Cloud Storage (GCS) への自動バックアップ・復元を提供します。
"""

import json
import os
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "panda_royal.db")
LEGACY_DEFAULT_URL = "https://panda-royal.streamlit.app/"
GCS_USER_AGENT = "gcs-skills/1.0 (skill:google-cloud-storage-basics)"

_db_lock = threading.RLock()
_gcs_bootstrapped = False


class GCSDatabaseSync:
    """Cloud Run 環境向けに GCS バケットと SQLite DB ファイルを同期する軽量アダプタ。

    標準ライブラリのみを使用し、PANDA_GCS_BUCKET 未設定時はローカル専用として動作します。
    """

    METADATA_TOKEN_URL = (
        "http://metadata.google.internal/computeMetadata/v1/"
        "instance/service-accounts/default/token"
    )

    def __init__(self, bucket: str, object_name: str = "panda_royal/panda_royal.db") -> None:
        self.bucket = str(bucket or "").strip()
        self.object_name = str(object_name or "panda_royal/panda_royal.db").strip().lstrip("/")
        self._sync_lock = threading.Lock()
        self._cached_token: str = ""
        self._token_expiry_ts: float = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.bucket and self.object_name)

    def _get_access_token(self) -> Optional[str]:
        if not self.enabled:
            return None
        now_ts = time.time()
        if self._cached_token and now_ts < (self._token_expiry_ts - 60):
            return self._cached_token

        req = urllib.request.Request(
            self.METADATA_TOKEN_URL,
            headers={"Metadata-Flavor": "Google"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                tok = str(data.get("access_token") or "")
                exp = float(data.get("expires_in") or 3600)
                if tok:
                    self._cached_token = tok
                    self._token_expiry_ts = now_ts + exp
                    return tok
        except Exception:
            return None
        return None

    def download_db(self, dest_path: str) -> bool:
        """GCS 上に既存 DB があればダウンロードしてローカルへ配置します。"""
        if not self.enabled:
            return False
        token = self._get_access_token()
        if not token:
            return False

        encoded_obj = urllib.parse.quote(self.object_name, safe="")
        url = f"https://storage.googleapis.com/storage/v1/b/{self.bucket}/o/{encoded_obj}?alt=media"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "User-Agent": GCS_USER_AGENT,
            },
            method="GET",
        )
        tmp_path = f"{dest_path}.gcs_tmp"
        try:
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                raw_bytes = resp.read()
            if not raw_bytes or not raw_bytes.startswith(b"SQLite format 3\x00"):
                return False
            parent_dir = os.path.dirname(dest_path)
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            with open(tmp_path, "wb") as f:
                f.write(raw_bytes)
            os.replace(tmp_path, dest_path)
            return True
        except urllib.error.HTTPError:
            return False
        except Exception:
            return False
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def upload_db(self, src_path: str) -> bool:
        """SQLite オンラインバックアップを使って整合性のある DB を GCS へ保存します。"""
        if not self.enabled or not os.path.exists(src_path):
            return False
        token = self._get_access_token()
        if not token:
            return False

        with self._sync_lock:
            tmp_fd, tmp_snap = tempfile.mkstemp(prefix="panda_snap_", suffix=".db")
            os.close(tmp_fd)
            try:
                src_conn = sqlite3.connect(src_path, timeout=30.0)
                dst_conn = sqlite3.connect(tmp_snap, timeout=30.0)
                try:
                    src_conn.backup(dst_conn)
                finally:
                    dst_conn.close()
                    src_conn.close()

                with open(tmp_snap, "rb") as f:
                    raw_bytes = f.read()

                encoded_obj = urllib.parse.quote(self.object_name, safe="")
                url = (
                    f"https://storage.googleapis.com/upload/storage/v1/b/{self.bucket}/o"
                    f"?uploadType=media&name={encoded_obj}"
                )
                req = urllib.request.Request(
                    url,
                    data=raw_bytes,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/octet-stream",
                        "User-Agent": GCS_USER_AGENT,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=15.0) as resp:
                    return 200 <= resp.status < 300
            except Exception:
                return False
            finally:
                if os.path.exists(tmp_snap):
                    try:
                        os.remove(tmp_snap)
                    except OSError:
                        pass


def _get_gcs_sync() -> GCSDatabaseSync:
    bucket = os.getenv("PANDA_GCS_BUCKET", "").strip()
    obj = os.getenv("PANDA_GCS_OBJECT", "panda_royal/panda_royal.db").strip()
    return GCSDatabaseSync(bucket=bucket, object_name=obj)


def _sync_to_gcs() -> None:
    sync = _get_gcs_sync()
    if sync.enabled:
        sync.upload_db(DB_PATH)


def _get_default_public_url() -> str:
    return os.getenv("PANDA_PUBLIC_URL", "").strip() or LEGACY_DEFAULT_URL


def get_connection() -> sqlite3.Connection:
    """データベース接続を取得します（行ファクトリを行辞書型に設定）。"""
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.DatabaseError:
        pass
    return conn


def init_db() -> None:
    """テーブルが存在しない場合に初期化を作成します（GCS有効時は初回復元も実施）。"""
    global _gcs_bootstrapped
    with _db_lock:
        existed_before = os.path.exists(DB_PATH) and os.path.getsize(DB_PATH) > 0
        downloaded_from_gcs = False
        sync = _get_gcs_sync()
        if not _gcs_bootstrapped:
            _gcs_bootstrapped = True
            if sync.enabled and not existed_before:
                downloaded_from_gcs = sync.download_db(DB_PATH)

        conn = get_connection()
        cursor = conn.cursor()

        # 1. 参加者テーブル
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

        # 2. 座席割り当てテーブル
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

        # 3. スコアテーブル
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

        # 4. アプリケーション設定テーブル
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )

        env_public_url = os.getenv("PANDA_PUBLIC_URL", "").strip()
        default_url = env_public_url or LEGACY_DEFAULT_URL

        # デフォルト設定値の投入（存在しない場合のみ）
        default_settings = [
            ("admin_limit_champion", "3"),
            ("current_round", "予選1"),
            ("current_phase", "エントリーフェーズ"),
            ("custom_access_url", default_url),
        ]
        for key, value in default_settings:
            cursor.execute(
                "INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)",
                (key, value),
            )

        url_updated = False
        if env_public_url and env_public_url != LEGACY_DEFAULT_URL:
            cursor.execute("SELECT value FROM app_settings WHERE key = 'custom_access_url'")
            row = cursor.fetchone()
            if row and row["value"] == LEGACY_DEFAULT_URL:
                cursor.execute(
                    "UPDATE app_settings SET value = ? WHERE key = 'custom_access_url'",
                    (env_public_url,),
                )
                url_updated = True

        conn.commit()
        conn.close()

        if (not existed_before and not downloaded_from_gcs) or url_updated:
            _sync_to_gcs()


# ==========================================
# 設定関連
# ==========================================
def get_setting(key: str, default: str = "") -> str:
    """設定値を取得します。"""
    with _db_lock:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM app_settings WHERE key = ?", (key,))
        row = cursor.fetchone()
        conn.close()
        return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    """設定値を更新・保存します。"""
    with _db_lock:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )
        conn.commit()
        conn.close()
        _sync_to_gcs()


# ==========================================
# 参加者関連
# ==========================================
def add_player(tsunagate_id: str, name: str, role: str) -> Tuple[bool, str]:
    """参加者を新規登録します。"""
    with _db_lock:
        conn = get_connection()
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

        if added:
            _sync_to_gcs()
        return added, msg


def get_all_players() -> List[Dict[str, Any]]:
    """全参加者を登録順で取得します。"""
    with _db_lock:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM players ORDER BY id ASC")
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows


def update_player_role(player_id: int, role: str) -> None:
    """参加者の属性（運営: admin / 一般: general）を更新します。"""
    with _db_lock:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("UPDATE players SET role = ? WHERE id = ?", (role, player_id))
        conn.commit()
        conn.close()
        _sync_to_gcs()


def update_player_roles_bulk(role_dict: Dict[int, str]) -> None:
    """複数の参加者の属性を一括更新します。"""
    with _db_lock:
        conn = get_connection()
        cursor = conn.cursor()
        for player_id, role in role_dict.items():
            cursor.execute("UPDATE players SET role = ? WHERE id = ?", (role, player_id))
        conn.commit()
        conn.close()
        _sync_to_gcs()


def delete_player(player_id: int) -> None:
    """参加者を削除します（関連する座席・スコアも外部キーにより削除されます）。"""
    with _db_lock:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.execute("DELETE FROM players WHERE id = ?", (player_id,))
        conn.commit()
        conn.close()
        _sync_to_gcs()


# ==========================================
# 座席関連
# ==========================================
def save_seats(round_name: str, assignments: List[Dict[str, Any]]) -> None:
    """指定ラウンドの座席割り当てを一括保存します。既存データは上書きされます。"""
    with _db_lock:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM seats WHERE round = ?", (round_name,))
        for a in assignments:
            cursor.execute(
                """
                INSERT INTO seats (round, player_id, table_name, seat_number)
                VALUES (?, ?, ?, ?)
                """,
                (round_name, a["player_id"], a["table_name"], a["seat_number"]),
            )
        conn.commit()
        conn.close()
        _sync_to_gcs()


def get_seats_by_round(round_name: str) -> List[Dict[str, Any]]:
    """指定ラウンドの座席表をプレイヤー情報付きで取得します。"""
    with _db_lock:
        conn = get_connection()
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


def get_player_seat(round_name: str, player_id: int) -> Optional[Dict[str, Any]]:
    """特定プレイヤーの特定ラウンドの座席情報を取得します。"""
    with _db_lock:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT table_name, seat_number 
            FROM seats 
            WHERE round = ? AND player_id = ?
            """,
            (round_name, player_id),
        )
        row = cursor.fetchone()
        conn.close()
        return dict(row) if row else None


# ==========================================
# スコア関連
# ==========================================
def save_score(round_name: str, player_id: int, score: int, table_name: str) -> None:
    """スコアを登録または更新します。"""
    with _db_lock:
        conn = get_connection()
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
        _sync_to_gcs()


def delete_score(round_name: str, player_id: int) -> None:
    """指定ラウンド・プレイヤーのスコア記録を削除して未入力状態に戻します。"""
    with _db_lock:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM scores WHERE round = ? AND player_id = ?",
            (round_name, player_id),
        )
        conn.commit()
        conn.close()
        _sync_to_gcs()


def get_scores_by_round(round_name: str) -> List[Dict[str, Any]]:
    """指定ラウンドの全スコア一覧を取得します。"""
    with _db_lock:
        conn = get_connection()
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


def update_rank_points_in_db(round_name: str, rank_updates: List[Dict[str, Any]]) -> None:
    """計算された卓内順位と順位点をDBに反映します。"""
    with _db_lock:
        conn = get_connection()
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
        _sync_to_gcs()


def get_all_scores_summary() -> List[Dict[str, Any]]:
    """全ラウンドのスコア状況を取得します。"""
    with _db_lock:
        conn = get_connection()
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


# ==========================================
# データベースリセット / テストデータ
# ==========================================
def reset_all_data() -> None:
    """全テーブルのデータを削除します（大会の新規初期化用）。"""
    with _db_lock:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM scores")
        cursor.execute("DELETE FROM seats")
        cursor.execute("DELETE FROM players")
        cursor.execute("UPDATE app_settings SET value = '3' WHERE key = 'admin_limit_champion'")
        cursor.execute("UPDATE app_settings SET value = '予選1' WHERE key = 'current_round'")
        cursor.execute("UPDATE app_settings SET value = 'エントリーフェーズ' WHERE key = 'current_phase'")
        conn.commit()
        conn.close()
        _sync_to_gcs()


def get_db_bytes() -> bytes:
    """現在のSQLiteデータベースファイルのバイナリデータを取得します（バックアップダウンロード用）。"""
    with _db_lock:
        if not os.path.exists(DB_PATH):
            return b""
        tmp_fd, tmp_snap = tempfile.mkstemp(prefix="panda_dl_", suffix=".db")
        os.close(tmp_fd)
        try:
            src_conn = sqlite3.connect(DB_PATH, timeout=30.0)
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


def restore_db_from_bytes(data: bytes) -> bool:
    """アップロードされたバイナリデータを一時検証したうえで安全にデータベースファイルを復元・置換します。"""
    if not data or not data.startswith(b"SQLite format 3\x00"):
        return False

    with _db_lock:
        tmp_path = f"{DB_PATH}.restore_tmp"
        required_tables = {"players", "seats", "scores", "app_settings"}
        try:
            with open(tmp_path, "wb") as f:
                f.write(data)

            conn = sqlite3.connect(tmp_path)
            try:
                integrity = conn.execute("PRAGMA integrity_check").fetchone()
                if not integrity or integrity[0] != "ok":
                    return False

                rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                existing_tables = {r[0] for r in rows}
                if not required_tables.issubset(existing_tables):
                    return False
            finally:
                conn.close()

            # WAL/SHM の残骸があれば置換前に整理
            for suffix in ("-wal", "-shm"):
                sidecar = f"{DB_PATH}{suffix}"
                if os.path.exists(sidecar):
                    try:
                        os.remove(sidecar)
                    except OSError:
                        pass

            os.replace(tmp_path, DB_PATH)
            init_db()
            _sync_to_gcs()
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
