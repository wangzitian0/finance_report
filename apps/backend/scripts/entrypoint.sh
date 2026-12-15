#!/bin/bash
set -e

export PYTHONPATH=$PYTHONPATH:.
export PATH=$PATH:$(pwd)

echo "🚀 Starting container entrypoint..."

if [ -f /app/required-env.generated.json ]; then
    case "$(printf '%s' "${ENVIRONMENT:-}" | tr '[:upper:]' '[:lower:]')" in
        development|dev|local|test|testing|preview|pr-*|branch-*)
            python3 -m infra2_sdk.config assert /app/required-env.generated.json
            ;;
        *)
            python3 -m infra2_sdk.config assert /app/required-env.generated.json --deployed
            ;;
    esac
fi

python3 - << 'EOF'
import sys
import time
from alembic.config import Config
from alembic import command
from infra2_sdk.storage import Postgres
from infra2_sdk.telemetry import redact

def run_db_setup():
    pg = Postgres.from_env()
    redact_msg = lambda val: redact(val, extra_secrets=(pg.url, pg.dsn))
    sync_url = pg.dsn.replace("postgresql://", "postgresql+psycopg://", 1)

    print("⏳ Waiting for database...")
    conn = None
    last_error = None
    for i in range(60):
        try:
            conn = pg.connect(autocommit=True, connect_timeout=5)
            break
        except Exception as e:
            last_error = e
            if i == 0:
                print(f"  Database not ready: {type(e).__name__}")
                print(f"  Retrying connection...")
            if i % 10 == 9:
                print(f"  Still waiting ({i+1}/60)...")
                print(f"    Last error: {type(e).__name__}: {redact_msg(e)}")
            time.sleep(1)

    if not conn:
        print("❌ ERROR: Database connection timeout (60s)")
        if last_error:
            print(f"   Last error: {type(last_error).__name__}: {redact_msg(last_error)}")
        sys.exit(1)

    print("✅ Database connected")

    try:
        with conn.cursor() as cur:
            lock_id = 1862534
            print(f"🔒 Acquiring migration lock...")
            cur.execute("SELECT pg_advisory_lock(%s);", (lock_id,))

            try:
                cur.execute("""
                    SELECT count(*) FROM information_schema.tables
                    WHERE table_schema = 'public'
                    AND table_name != 'alembic_version'
                """)
                table_count = cur.fetchone()[0]

                cur.execute("""
                    SELECT EXISTS (
                        SELECT FROM information_schema.tables
                        WHERE table_schema = 'public' AND table_name = 'alembic_version'
                    )
                """)
                has_alembic = cur.fetchone()[0]

                alembic_cfg = Config("alembic.ini")
                alembic_cfg.set_main_option("sqlalchemy.url", sync_url)

                if table_count > 0 and not has_alembic:
                    print(f"⚠️  Stamping {table_count} existing tables...")
                    command.stamp(alembic_cfg, "head")

                print("🚀 Running migrations...")
                start = time.time()
                command.upgrade(alembic_cfg, "head")
                duration = time.time() - start
                print(f"✅ Database ready (migrations took {duration:.1f}s)")
            finally:
                # Explicitly release advisory lock to ensure clean handoff.
                # While PostgreSQL auto-releases locks on connection close,
                # explicit release prevents edge cases where connection pooling
                # or abnormal termination could delay lock release.
                cur.execute("SELECT pg_advisory_unlock(%s);", (lock_id,))

    except Exception as e:
        print(f"❌ Migration failed: {type(e).__name__}")
        print(f"   {redact_msg(e)}")
        import traceback
        print("\nStacktrace:")
        print(redact_msg(traceback.format_exc()), file=sys.stderr)
        sys.exit(1)
    finally:
        if conn: conn.close()

if __name__ == "__main__":
    run_db_setup()
EOF

echo "🎬 Starting application..."
if [ "$#" -eq 0 ]; then
    exec python3 -c 'from infra2_sdk.service import serve; from src.main import app; serve(app, timeout_keep_alive=120)'
fi
exec uvicorn src.main:app --host 0.0.0.0 --port "${PORT:-8000}" --timeout-keep-alive 120 --no-access-log --no-use-colors "$@"
