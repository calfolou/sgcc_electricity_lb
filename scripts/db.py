"""数据库抽象层：统一 SQLite / MySQL 接口，子类只负责连接和 SQL 执行。

表结构（两种数据库一致）：
- daily{user_id}: date(PRIMARY KEY), usage(REAL)                      -- 每日总用电量
                  valley_usage / flat_usage / peak_usage / tip_usage  -- 每日分时（谷/平/峰/尖）
- data{user_id}:  name(PRIMARY KEY), value(TEXT)                      -- 扩展数据（月度/年度/用户信息等）

存量库升级：_migrate_daily_table() 会在启动时自动为旧表补齐 4 个分时列（历史行为 NULL）。
"""

import logging
import os
from typing import Optional

# ── SQLite ──
import sqlite3

# ── MySQL ──（可选，仅 DB_TYPE=mysql 时导入）
try:
    import mysql.connector
    _HAS_MYSQL = True
except ImportError:
    _HAS_MYSQL = False


# 每日表的分时字段（谷/平/峰/尖），顺序与建表语句一致
DAILY_TOU_COLUMNS = ("valley_usage", "flat_usage", "peak_usage", "tip_usage")


def _sql_num(value) -> str:
    """把数值转成 SQL 字面量；空值或非法值写 NULL。"""
    if value is None or value == "":
        return "NULL"
    try:
        return repr(float(value))
    except (TypeError, ValueError):
        return "NULL"


def _sql_text(value) -> str:
    """把字符串转成 SQL 字面量（单引号转义）。"""
    return "'" + str(value).replace("'", "''") + "'"


class DB:
    """数据库基类：定义统一数据操作接口。子类只需实现连接/执行/查询/关闭/建表。"""

    # ── 子类需覆写的方言属性 ──
    db_type: str = "base"
    float_type: str = "REAL"   # 分时列使用的浮点类型（MySQL 覆写为 DOUBLE）

    # ── 子类需实现的方法 ──

    def _connect(self):
        raise NotImplementedError

    def _execute(self, sql: str):
        """执行一条写 SQL 并 commit。"""
        raise NotImplementedError

    def _query(self, sql: str) -> list:
        """执行一条查询 SQL 并返回所有行。"""
        raise NotImplementedError

    def _close(self):
        raise NotImplementedError

    def _create_tables(self, user_id: str) -> bool:
        raise NotImplementedError

    def _table_columns(self, table: str) -> list:
        """返回表的现有列名列表，用于存量表迁移探测。"""
        raise NotImplementedError

    # ── 统一接口 ──

    def connect_user_db(self, user_id: str) -> bool:
        try:
            self._connect()
            self.table_name = f"daily{user_id}"
            self.table_expand_name = f"data{user_id}"
            if not self._create_tables(user_id):
                return False
            # CREATE TABLE IF NOT EXISTS 不会给已存在的表加列，需单独迁移
            self._migrate_daily_table()
            return True
        except Exception as e:
            logging.error(f"[{self.db_type}] 连接/建表失败: {e}")
            return False

    def _migrate_daily_table(self):
        """为已存在的旧表补齐分时列（谷/平/峰/尖），已存在则跳过。"""
        try:
            existing = {str(col).lower() for col in self._table_columns(self.table_name)}
        except Exception as e:
            logging.warning(f"[{self.db_type}] 读取表 {self.table_name} 结构失败，跳过分时列迁移: {e}")
            return
        for col in DAILY_TOU_COLUMNS:
            if col in existing:
                continue
            try:
                self._execute(
                    f"ALTER TABLE {self.table_name} "
                    f"ADD COLUMN {col} {self.float_type}")
                logging.info(f"[{self.db_type}] 表 {self.table_name} 已补充分时列 {col}")
            except Exception as e:
                logging.warning(f"[{self.db_type}] 为 {self.table_name} 添加列 {col} 失败: {e}")

    def close_connect(self):
        try:
            self._close()
        except Exception:
            pass

    # ── 数据写入方法（子类共用，无需覆写） ──

    def upsert_user(self, user_id: str, username: str, user_name: str):
        self._execute(
            f"INSERT OR REPLACE INTO {self.table_expand_name} VALUES"
            f"('user_info', '{user_id}|{username}|{user_name}')")

    def insert_balance_log(self, data: dict):
        self._execute(
            f"INSERT OR REPLACE INTO {self.table_expand_name} VALUES"
            f"('balance_{data.get('date', 'latest')}', "
            f"'{data.get('balance', 0)}|{data.get('user_name', '')}|"
            f"{data.get('as_of', '')}|{data.get('amount_due', '')}')")

    def insert_daily_data(self, data: dict):
        """写入每日用电量，含谷/平/峰/尖分时电量（缺省的分时字段写 NULL）。"""
        cols = ["date", "usage", *DAILY_TOU_COLUMNS]
        values = [
            _sql_text(data.get("date", "")),
            _sql_num(data.get("total_usage")),
            *(_sql_num(data.get(col)) for col in DAILY_TOU_COLUMNS),
        ]
        self._execute(
            f"INSERT OR REPLACE INTO {self.table_name}"
            f"({', '.join(cols)}) VALUES({', '.join(values)})")

    def insert_monthly_data(self, data: dict):
        month_key = data.get('month') or data.get('date', '')
        self._execute(
            f"INSERT OR REPLACE INTO {self.table_expand_name} VALUES"
            f"('month_{month_key}', "
            f"'{data.get('total_usage', 0)}|{data.get('total_charge', 0)}|"
            f"{data.get('valley_usage', '')}|{data.get('flat_usage', '')}|"
            f"{data.get('peak_usage', '')}|{data.get('tip_usage', '')}|"
            f"{data.get('user_name', '')}')")

    def insert_yearly_data(self, data: dict):
        self._execute(
            f"INSERT OR REPLACE INTO {self.table_expand_name} VALUES"
            f"('year_{data.get('year', '')}', "
            f"'{data.get('total_usage', 0)}|{data.get('total_charge', 0)}|"
            f"{data.get('user_name', '')}')")

    def get_monthly_tou_usage(self, user_id: str, month: str = "") -> Optional[dict]:
        """汇总指定自然月的谷/平/峰/尖用电量。"""
        if not month:
            return None
        if not self.connect_user_db(user_id):
            return None

        month_text = str(month).strip()
        if len(month_text) != 7:
            return None

        try:
            year = int(month_text[:4])
            month_num = int(month_text[5:7])
            if month_num == 12:
                next_month_text = f"{year + 1}-01"
            else:
                next_month_text = f"{year}-{month_num + 1:02d}"

            rows = self._query(
                f"SELECT "
                f"COALESCE(SUM(valley_usage), 0), "
                f"COALESCE(SUM(flat_usage), 0), "
                f"COALESCE(SUM(peak_usage), 0), "
                f"COALESCE(SUM(tip_usage), 0) "
                f"FROM {self.table_name} "
                f"WHERE date >= {_sql_text(month_text + '-01')} "
                f"AND date < {_sql_text(next_month_text + '-01')}")
            if not rows:
                return None

            return {
                "valley_usage": float(rows[0][0] or 0),
                "flat_usage": float(rows[0][1] or 0),
                "peak_usage": float(rows[0][2] or 0),
                "tip_usage": float(rows[0][3] or 0),
            }
        except Exception as e:
            logging.warning(f"[{self.db_type}] 查询用户 {user_id} 的 {month_text} 分时用电量失败: {e}")
            return None
        finally:
            self.close_connect()

    def insert_data(self, data: dict):
        """原始每日数据写入（兼容旧调用，无分时数据）"""
        self.insert_daily_data({
            "date": data["date"],
            "total_usage": data["usage"],
        })

    def insert_expand_data(self, data: dict):
        """原始扩展数据写入（兼容旧调用）"""
        self._execute(
            f"INSERT OR REPLACE INTO {self.table_expand_name} VALUES"
            f"('{data['name']}', '{data['value']}')")

    def cleanup_old_data(self):
        try:
            days = int(os.getenv("DATA_RETENTION_DAYS", 365))
            self._execute(
                f"DELETE FROM {self.table_name} "
                f"WHERE date < date('now', '-{days} days')")
        except Exception:
            pass


# ═══════════════════════════════════════════════════════════
# SQLite 实现
# ═══════════════════════════════════════════════════════════

class SqliteDB(DB):
    db_type = "sqlite"

    def _connect(self):
        db_name = os.getenv("DB_NAME", "homeassistant.db")
        if "PYTHON_IN_DOCKER" in os.environ:
            db_name = "/data/" + db_name
        self._conn = sqlite3.connect(db_name)
        logging.info(f"[sqlite] 已连接 {db_name}")

    def _execute(self, sql: str):
        self._conn.execute(sql)
        self._conn.commit()

    def _query(self, sql: str) -> list:
        return self._conn.execute(sql).fetchall()

    def _close(self):
        if getattr(self, "_conn", None):
            self._conn.close()
            self._conn = None
            logging.info("[sqlite] 已关闭")

    def _table_columns(self, table: str) -> list:
        # PRAGMA table_info 返回 (cid, name, type, notnull, dflt_value, pk)
        return [row[1] for row in self._query(f"PRAGMA table_info({table})")]

    def _create_tables(self, user_id: str) -> bool:
        self._conn.execute(f"""CREATE TABLE IF NOT EXISTS {self.table_name} (
            date DATE PRIMARY KEY NOT NULL,
            usage REAL NOT NULL,
            valley_usage REAL,
            flat_usage REAL,
            peak_usage REAL,
            tip_usage REAL)""")
        logging.info(f"[sqlite] 表 {self.table_name} OK")
        self._conn.execute(f"""CREATE TABLE IF NOT EXISTS {self.table_expand_name} (
            name TEXT PRIMARY KEY NOT NULL,
            value TEXT NOT NULL)""")
        self._conn.commit()
        logging.info(f"[sqlite] 表 {self.table_expand_name} OK")
        return True


# ═══════════════════════════════════════════════════════════
# MySQL 实现
# ═══════════════════════════════════════════════════════════

class MysqlDB(DB):
    db_type = "mysql"
    float_type = "DOUBLE"

    def _connect(self):
        if not _HAS_MYSQL:
            raise RuntimeError("mysql-connector-python 未安装")
        self._conn = mysql.connector.connect(
            host=os.getenv("MYSQL_HOST"),
            user=os.getenv("MYSQL_USER"),
            password=os.getenv("MYSQL_PASSWORD"),
            database=os.getenv("MYSQL_DATABASE"),
            port=int(os.getenv("MYSQL_PORT", 3306)),
        )
        if self._conn.is_connected():
            logging.info(f"[mysql] 已连接 {os.getenv('MYSQL_DATABASE')}")
        else:
            raise ConnectionError("MySQL 连接失败")

    def _execute(self, sql: str):
        # REPLACE INTO 语法替换
        sql = sql.replace("INSERT OR REPLACE INTO", "REPLACE INTO")
        cursor = self._conn.cursor()
        try:
            cursor.execute(sql)
            self._conn.commit()
        finally:
            cursor.close()

    def _query(self, sql: str) -> list:
        cursor = self._conn.cursor()
        try:
            cursor.execute(sql)
            return cursor.fetchall()
        finally:
            cursor.close()

    def _close(self):
        if getattr(self, "_conn", None) and self._conn.is_connected():
            self._conn.close()
            self._conn = None
            logging.info("[mysql] 已关闭")

    def _table_columns(self, table: str) -> list:
        db_name = os.getenv("MYSQL_DATABASE", "")
        rows = self._query(
            "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
            f"WHERE TABLE_SCHEMA = {_sql_text(db_name)} "
            f"AND TABLE_NAME = {_sql_text(table)}")
        return [row[0] for row in rows]

    def _create_tables(self, user_id: str) -> bool:
        self._execute(f"""CREATE TABLE IF NOT EXISTS `{self.table_name}` (
            `date` DATE PRIMARY KEY NOT NULL,
            `usage` DOUBLE NOT NULL,
            `valley_usage` DOUBLE,
            `flat_usage` DOUBLE,
            `peak_usage` DOUBLE,
            `tip_usage` DOUBLE)""")
        logging.info(f"[mysql] 表 {self.table_name} OK")
        self._execute(f"""CREATE TABLE IF NOT EXISTS `{self.table_expand_name}` (
            `name` varchar(100) PRIMARY KEY NOT NULL,
            `value` TEXT NOT NULL)""")
        logging.info(f"[mysql] 表 {self.table_expand_name} OK")
        return True


# ═══════════════════════════════════════════════════════════
# 工厂函数
# ═══════════════════════════════════════════════════════════

def create_db(db_type: str) -> DB:
    """根据配置创建数据库实例。"""
    t = db_type.lower()
    if t == "mysql":
        return MysqlDB()
    return SqliteDB()
