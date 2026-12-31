import os
import threading
import time
import psycopg2
from psycopg2 import pool
from psycopg2.extras import RealDictCursor
from dotenv import load_dotenv

load_dotenv()

DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PORT = int(os.getenv("DB_PORT", "5432"))
DB_NAME = os.getenv("DB_NAME", "food_operations")
DB_USER = os.getenv("DB_USER", "postgres")
DB_PASSWORD = os.getenv("DB_PASSWORD", "postgres")
DB_POOL_MAX = max(10, int(os.getenv("DB_POOL_MAX", "50")))

# Thread-safe singleton connection pool (prevents "trying to put unkeyed connection" on bursts)
db_pool = None
_POOL_LOCK = threading.Lock()

def get_db_pool():
    global db_pool
    if db_pool is None:
        with _POOL_LOCK:
            if db_pool is None:
                db_pool = psycopg2.pool.ThreadedConnectionPool(
                    minconn=2,
                    maxconn=DB_POOL_MAX,
                    host=DB_HOST,
                    port=DB_PORT,
                    dbname=DB_NAME,
                    user=DB_USER,
                    password=DB_PASSWORD
                )
    return db_pool

def get_db_connection(wait_timeout: float = 15.0):
    """Borrow a pooled connection, waiting briefly on sudden bursts instead of failing immediately."""
    p = get_db_pool()
    deadline = time.monotonic() + wait_timeout
    while True:
        try:
            return p.getconn()
        except pool.PoolError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.025)

def release_db_connection(conn):
    if db_pool and conn:
        try:
            db_pool.putconn(conn)
        except pool.PoolError:
            pass

def execute_query(query, params=None, fetch_all=True):
    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(query, params or ())
            if fetch_all:
                res = cur.fetchall()
            else:
                res = cur.fetchone()
            conn.commit()
            return res
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        release_db_connection(conn)

def execute_commit(query, params=None):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(query, params or ())
            conn.commit()
            return cur.rowcount
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        release_db_connection(conn)

def auto_migrate():
    """
    Automatically verifies and applies schema migrations on startup.
    Idempotent: safe to run multiple times across environments.
    """
    try:
        import sys
        backend_dir = os.path.dirname(os.path.abspath(__file__))
        if backend_dir not in sys.path:
            sys.path.insert(0, backend_dir)
        from migrate import run_migrations
        return run_migrations()
    except Exception as e:
        print(f"[AutoMigrate] Notice: {e}")
        return False


