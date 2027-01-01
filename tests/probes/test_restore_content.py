"""Compare a finished import with a native restore on the disposable runner.

Source predictions for PHP v4.8.0-rc.2 and Go origin/laravel-go.
PHP import lines refer to app/Support/DatabaseImport/DatabaseImportCommandBuilder.php.
Go scripts are under backend/internal/databaseimport/scripts/.

70. Keep owners and privileges should restore the app's CONNECT and SELECT grants.
    PHP 367-368,400 and Go ../commands.go:90-91, postgresql_replace.sh:4 restore
    in place. Without --create, pg_restore skips the database grant. The option
    describes GRANTs in resources/views/livewire/project/database/import-form.blade.php:151-152
    and resources/js/inertia/components/database-import/ImportForm.svelte:369-370.
71. Restore a tenant report from plain SQL. PHP 378-383 and Go
    postgresql_replace.sh:19-24 run the dump's REFRESH MATERIALIZED VIEW
    in a temporary database. The report can stay empty after the rename.
72. Recover all versions of a MariaDB price. PHP app/Jobs/DatabaseBackupJob.php:888
    and Go backend/internal/jobs/backups/database_commands.go:171,181 omit
    --dump-history, so a successful backup may contain only the current price.
73-74. Import all application databases on MySQL and MariaDB. PHP 531-533
    and Go mysql_all.sh:24-26 create the main database with server defaults.
    The dump's CREATE DATABASE IF NOT EXISTS cannot restore its collation.
    A new table may then reject product codes that differ only by case.
75. Preserve embedded CRLF in a MySQL SQL file. PHP 475-480,504-508 and
    Go mysql.sh:9-19,26 stream it to the client without --binary-mode.
    The client can turn CRLF into LF even inside a quoted value.

Single PostgreSQL imports stop on SQL errors (PHP 379,393,400 and Go
postgresql.sh:4,11 and postgresql_replace.sh:4,20). A second active import
gets HTTP 409 (PHP app/Actions/Database/StartDatabaseImport.php:115-118,140-142
and Go backend/internal/databaseimport/start.go:227,240-249).
"""

from functools import wraps
from pathlib import Path
import signal

from ..bench import CheckFailed, check, name
from . import test_import_restore as imports
from . import test_running_backups as db
from .test_compose_apps import docker_checked


def _bounded(case):
    """Share one time limit across startup, the native control and Coolify."""
    class Expired(RuntimeError):
        pass

    def expire(*_):
        # Readiness probes can catch CheckFailed while waiting for the engine.
        raise Expired

    @wraps(case)
    def run(bench):
        previous = signal.signal(signal.SIGALRM, expire)
        try:
            signal.alarm(96)
            case(bench)
        except Expired:
            raise CheckFailed("The current step was still pending after 96 seconds in this case") from None
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

    return run


def _backup(bench, route):
    schedule = db._schedule(bench, route, databases_to_backup="shop")
    [row] = db._successful(bench, schedule)
    return db._backup_file(row)


def _import_sql(bench, route, container, **options):
    # Copy the native client's input byte for byte, including embedded CRLF.
    path = Path("/tmp") / (name() + ".sql")
    try:
        docker_checked("Could not copy the control dump to the server",
                       "cp", container + ":/tmp/recovery.sql", str(path))
        db._restore(bench, route, str(path), **options)
    finally:
        path.unlink(missing_ok=True)


@_bounded
def test_PRSJ_70(bench):
    """Restore the app's database and table grants with Keep owners and privileges on PostgreSQL."""
    route, container = db._db(bench, postgres_db="shop")

    def access():
        return db._query(container, "postgresql", """
            SELECT EXISTS (SELECT 1 FROM orders WHERE id = 21),
                   has_table_privilege('shop_reader', 'orders', 'SELECT'),
                   has_database_privilege('shop_reader', current_database(), 'CONNECT')
        """)

    bench.step = "Give the shop reader access to the database and its orders"
    db._query(container, "postgresql", """
        CREATE TABLE orders (id integer PRIMARY KEY);
        INSERT INTO orders VALUES (21);
        CREATE ROLE shop_reader LOGIN;
        REVOKE CONNECT ON DATABASE shop FROM PUBLIC;
        GRANT CONNECT ON DATABASE shop TO shop_reader;
        GRANT SELECT ON orders TO shop_reader;
    """)
    check(access() == "t|t|t", "The original order or an app grant is missing")
    path = _backup(bench, route)
    bench.step = "Restore the Coolify archive with pg_restore and database creation"
    imports._host("docker", "cp", path, container + ":/tmp/shop.dump")
    db._query(container, "postgresql", "DROP DATABASE shop WITH (FORCE)", "postgres")
    db._exec(container, "sh", "-ec", """
        PGPASSWORD="$POSTGRES_PASSWORD" pg_restore --create --exit-on-error \
            -U "$POSTGRES_USER" -d postgres /tmp/shop.dump
    """)
    check(access() == "t|t|t", "Native restore did not recover the order and both app grants")
    bench.step = "Remove the order and both grants before restoring the same archive"
    db._query(container, "postgresql", """
        DELETE FROM orders;
        REVOKE SELECT ON orders FROM shop_reader;
        REVOKE CONNECT ON DATABASE shop FROM shop_reader;
    """)
    check(access() == "f|f|f", "The order or a grant was still present before the import")
    db._restore(bench, route, path, keep_owners=True, replace_existing=True)
    bench.step = "Check that the app can connect and read the recovered order"
    state = access()
    missing = [label for label, value in zip(("order", "table SELECT", "database CONNECT"), state.split("|"))
               if value != "t"]
    check(state == "t|t|t", "Import finished with Keep owners and privileges. Missing " + ", ".join(missing))


@_bounded
def test_PRSJ_71(bench):
    """Recover a tenant's sales report when replacing a PostgreSQL database from plain SQL."""
    route, container = db._db(bench, postgres_db="shop")

    def totals():
        return db._query(container, "postgresql", """
            SELECT (SELECT count(*) FROM orders WHERE tenant = current_database()),
                   (SELECT count(*) FROM shop_sales),
                   (SELECT count(*) FROM shop_sales WHERE amount = 21)
        """)

    bench.step = "Export a populated materialized view for the current shop"
    db._query(container, "postgresql", """
        CREATE TABLE orders (tenant text, amount integer);
        INSERT INTO orders VALUES ('shop', 21), ('outlet', 36);
        CREATE MATERIALIZED VIEW shop_sales AS
            SELECT amount FROM orders WHERE tenant = current_database();
    """)
    check(totals() == "1|1|1", "The original report did not show just the shop order")
    db._exec(container, "sh", "-ec", """
        PGPASSWORD="$POSTGRES_PASSWORD" pg_dump -U "$POSTGRES_USER" \
            --format=plain -f /tmp/recovery.sql "$POSTGRES_DB"
    """)
    bench.step = "Restore the report directly in the shop database with psql"
    db._query(container, "postgresql", "DROP MATERIALIZED VIEW shop_sales; DROP TABLE orders")
    db._exec(container, "sh", "-ec", """
        PGPASSWORD="$POSTGRES_PASSWORD" psql -X -v ON_ERROR_STOP=1 --single-transaction \
            -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f /tmp/recovery.sql
    """)
    check(totals() == "1|1|1", "The native SQL restore did not recover the shop report")
    db._query(container, "postgresql", "DELETE FROM orders; REFRESH MATERIALIZED VIEW shop_sales")
    check(totals() == "0|0|0", "The old order or report remained before the import")
    _import_sql(bench, route, container, replace_existing=True)
    bench.step = "Compare the report with its source before and after a manual refresh"
    result = totals()
    if result == "1|0|0":
        db._query(container, "postgresql", "REFRESH MATERIALIZED VIEW shop_sales")
        recovered = totals() == "1|1|1"
        raise CheckFailed("Import finished with the order present and the sales report empty. " +
                          ("A manual refresh recovered the order" if recovered else "A manual refresh did not help"))
    check(result == "1|1|1", "Import finished without the original shop order and matching report")


@_bounded
def test_PRSJ_72(bench):
    """Recover the old and current price from a MariaDB table with system versioning."""
    route, container = db._db(bench, "mariadb", imports.MARIADB, mariadb_database="shop", mariadb_user="shop_user")

    def prices(target):
        return db._query(container, "mariadb", """
            SELECT GROUP_CONCAT(cents ORDER BY cents) FROM prices FOR SYSTEM_TIME ALL WHERE product = 7
        """, target)

    bench.step = "Keep the price before a price change in a system-versioned table"
    db._query(container, "mariadb", """
        CREATE TABLE prices (product int PRIMARY KEY, cents int) WITH SYSTEM VERSIONING;
        INSERT INTO prices VALUES (7, 120);
        CREATE DATABASE price_copy;
    """)
    db._query(container, "mariadb", "UPDATE prices SET cents = 170 WHERE product = 7")
    check(prices("shop") == "120,170", "MariaDB did not store the previous and current price")
    bench.step = "Restore a native dump made with history into a second database"
    db._exec(container, "sh", "-ec", """
        export MYSQL_PWD="$MARIADB_ROOT_PASSWORD"
        mariadb-dump -u root --dump-history shop prices > /tmp/prices.sql
        mariadb -u root price_copy < /tmp/prices.sql
    """)
    check(prices("price_copy") == "120,170", "The native dump with history did not recover both prices")
    path = _backup(bench, route)
    bench.step = "Remove the original price table before importing the Coolify backup"
    db._query(container, "mariadb", "DROP TABLE prices")
    db._restore(bench, route, path)
    bench.step = "Read all versions and the current price after the import"
    current = db._query(container, "mariadb", "SELECT cents FROM prices WHERE product = 7")
    check(current == "170", "Import finished but the current price is missing or wrong")
    history = prices("shop")
    check(history != "170", "Import finished with the current price only. The previous price is missing")
    check(history == "120,170", "Import finished with a different price history from the native restore")


def _product_codes(bench, engine):
    image = imports.MYSQL if engine == "mysql" else imports.MARIADB
    program = "mysqldump" if engine == "mysql" else "mariadb-dump"
    password = "$MYSQL_ROOT_PASSWORD" if engine == "mysql" else "$MARIADB_ROOT_PASSWORD"
    route, container = db._db(bench, engine, image, **{engine + "_database": "shop"})
    stores = ("shop", "outlet")

    def accepted(store):
        # A schema migration creates a new unique column with the database default.
        return db._query(container, engine, """
            CREATE TEMPORARY TABLE variants (sku varchar(12) UNIQUE);
            INSERT IGNORE INTO variants VALUES ('Box'), ('BOX');
            SELECT count(*) FROM variants;
        """, store)

    bench.step = "Give both stores case-sensitive product codes and distinct orders"
    db._query(container, engine, "CREATE DATABASE outlet")
    for store in stores:
        db._query(container, engine, f"ALTER DATABASE {store} CHARACTER SET utf8mb4 COLLATE utf8mb4_bin")
        db._write_row(container, engine, store, marker=store)
        check(accepted(store) == "2", "A store rejected a product code before the backup")
    bench.step = "Restore both user databases from one native SQL dump with no database preselected"
    db._exec(container, "sh", "-ec", f"""
        export MYSQL_PWD="{password}"
        {program} -u root --databases shop outlet > /tmp/recovery.sql
        {engine} -u root -e 'DROP DATABASE shop; DROP DATABASE outlet;'
        {engine} -u root < /tmp/recovery.sql
    """)
    for store in stores:
        check(db._query(container, engine, db.READ, store) == store and accepted(store) == "2",
              "The native restore did not recover the order and both product codes")
        db._change_row(container, engine, store)
    _import_sql(bench, route, container, dump_all=True)
    bench.step = "Check the orders and create the same product table in each restored store"
    for store in stores:
        check(db._query(container, engine, db.READ, store) == store,
              f"Import finished without the original order in {store}")
    main, second = map(accepted, stores)
    check((main, second) == ("2", "2"),
          f"Import finished with both orders. New tables accepted {int(main)} of 2 product codes "
          f"in the main database and {int(second)} of 2 in the second database")


@_bounded
def test_PRSJ_73(bench):
    """Keep case-sensitive product codes in new MySQL tables after importing all databases."""
    _product_codes(bench, "mysql")


@_bounded
def test_PRSJ_74(bench):
    """Keep case-sensitive product codes in new MariaDB tables after importing all databases."""
    _product_codes(bench, "mariadb")


@_bounded
def test_PRSJ_75(bench):
    """Keep Windows line breaks inside a MySQL text field and a binary attachment."""
    route, container = db._db(bench, "mysql", imports.MYSQL, mysql_database="shop", mysql_user="shop_user")
    # This SQL export contains literal line breaks inside the quotes. Never
    # send the file through a text-mode subprocess that normalizes newlines.
    text = "Order 📦\r\nShipped"
    attachment = "product,price\r\nbox,120\r\n"
    sql = ("SET NAMES utf8mb4;\n"
           "CREATE TABLE receipts (note TEXT CHARACTER SET utf8mb4, attachment VARBINARY(128));\n"
           f"INSERT INTO receipts VALUES ('{text}', '{attachment}');\n")
    bench.step = "Load the SQL file in binary mode with the same MySQL app user"
    path = Path(imports._file(sql))
    try:
        docker_checked("Could not copy the SQL file to MySQL", "cp", str(path), container + ":/tmp/recovery.sql")
    finally:
        path.unlink(missing_ok=True)
    db._exec(container, "sh", "-ec", """
        MYSQL_PWD="$MYSQL_PASSWORD" mysql --binary-mode=1 -u "$MYSQL_USER" "$MYSQL_DATABASE" < /tmp/recovery.sql
    """)

    def contents():
        return db._query(container, "mysql", "SELECT HEX(note), HEX(attachment) FROM receipts").split("\t")

    def expected(value):
        return value.encode("utf-8").hex().upper()

    original = [text, attachment]
    check(contents() == list(map(expected, original)), "The native import changed the receipt bytes")
    db._query(container, "mysql", "DROP TABLE receipts")
    _import_sql(bench, route, container)
    bench.step = "Compare the received message and attachment byte for byte"
    actual = contents()
    check(len(actual) == 2, "Import finished without the complete receipt")
    changes = []
    for label, value, data in zip(("message", "attachment"), original, actual):
        if data != expected(value):
            change = "CRLF became LF" if data == expected(value.replace("\r\n", "\n")) else "other bytes changed"
            changes.append(f"{label} {change}")
    check(not changes, "Import finished with changed data. " + ", ".join(changes))
