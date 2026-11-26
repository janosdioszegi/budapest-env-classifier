import glob
import os
import sys

from transform_load import connect


def main():
    if len(sys.argv) < 2:
        raise SystemExit("Usage: apply_sql.py <PROJECT_ROOT>")

    files = sorted(glob.glob(os.path.join(sys.argv[1], "sql", "*.sql")))
    if not files:
        raise SystemExit("No .sql files found in the sql folder.")

    conn = connect()
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            for path in files:
                print("Applying", os.path.basename(path))
                with open(path, "r", encoding="utf-8") as f:
                    cur.execute(f.read())
    finally:
        conn.close()

    print("Done.")


if __name__ == "__main__":
    main()
