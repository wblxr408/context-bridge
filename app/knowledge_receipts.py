"""Bounded connection-local receipt staging for the existing listener.

Only the optional reader uses these temporary tables. All source, access and
revision reads still use the live main catalog. A lost uncommitted indication
can cause another delivery, never a false acknowledgement.
"""
import sqlite3
import time

TABLES={"memory_hook_deliveries":"receipt","memory_hook_spans":"receipt,source_key,start",
        "memory_hook_costs":"receipt","memory_hook_claims":"receipt,unit,start"}
PREFIX="owner:"
SECONDARY=PREFIX+"alt:"


def busy(exc):
    return getattr(exc,"sqlite_errorcode",0)&255 in {sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED}


class Receipts:
    def __init__(self,db):
        self.db=db
        self.windows={}
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA busy_timeout=40")
        # Mirror the installed schema, including columns added by earlier upgrades.
        for table,key in TABLES.items():
            db.execute(f"CREATE TEMP TABLE {table} AS SELECT * FROM main.{table} LIMIT 0")
            db.execute(f"CREATE UNIQUE INDEX temp.{table}_key ON {table}({key})")
        db.executescript("""
        CREATE UNIQUE INDEX temp.delivery_request ON memory_hook_deliveries(identity);
        CREATE TEMP TABLE pending_receipts(receipt TEXT PRIMARY KEY);
        CREATE TEMP TRIGGER mark_pending AFTER UPDATE OF phase ON temp.memory_hook_deliveries
        WHEN new.phase IN ('prepared','flushed') BEGIN
            INSERT OR IGNORE INTO pending_receipts VALUES(new.receipt);
        END;
        CREATE TEMP TRIGGER forget_pending AFTER DELETE ON temp.memory_hook_deliveries BEGIN
            DELETE FROM pending_receipts WHERE receipt=old.receipt;
            DELETE FROM memory_hook_costs WHERE receipt=old.receipt;
            DELETE FROM memory_hook_claims WHERE receipt=old.receipt;
            DELETE FROM memory_hook_spans WHERE receipt=old.receipt;
        END;
        """)

    def begin_window(self,client,payload):
        from native_event_stream import window_record
        record=window_record(client,payload)
        if not record:return
        key=record[:4]
        if key not in self.windows and len(self.windows)>=96:
            if not self.flush():
                return
        if key not in self.windows or record[-1] in ('compact','clear','fork'):
            self.windows[key]=record
        self.flush()

    def load(self,lane):
        """Reads and TEMP writes never need the main WAL writer."""
        db=self.db
        self.flush()
        if db.execute("SELECT count(*) FROM pending_receipts").fetchone()[0]>=96:
            return False
        with db:
            db.execute("""DELETE FROM temp.memory_hook_deliveries WHERE receipt NOT IN
                          (SELECT receipt FROM pending_receipts)""")
            db.execute("""INSERT OR IGNORE INTO temp.memory_hook_deliveries
                          SELECT * FROM main.memory_hook_deliveries WHERE lane=? AND phase!='retrieving'
                          ORDER BY rowid DESC LIMIT 1024""",(lane,))
            # Previous-stage selection also needs event type and delivery time.
            for table in ("memory_hook_spans","memory_hook_claims","memory_hook_costs"):
                db.execute(f"""INSERT OR IGNORE INTO temp.{table} SELECT * FROM main.{table}
                      WHERE receipt IN (SELECT receipt FROM temp.memory_hook_deliveries WHERE lane=?)""",(lane,))
        return True

    def acknowledge(self,receipt):
        if not isinstance(receipt,str) or not receipt.startswith(PREFIX):
            return False
        receipt=receipt[len(PREFIX):]
        db=self.db
        with db:
            # A request for a different session can arrive between stdout and
            # acknowledgement. Restore that exact receipt only, never the newest.
            db.execute("""INSERT OR IGNORE INTO temp.memory_hook_deliveries
                        SELECT * FROM main.memory_hook_deliveries WHERE receipt=?""",(receipt,))
            db.execute("""UPDATE temp.memory_hook_deliveries SET phase='flushed'
                         WHERE receipt=? AND phase='prepared'""",(receipt,))
            row=db.execute("SELECT phase FROM temp.memory_hook_deliveries WHERE receipt=?",(receipt,)).fetchone()
        self.flush()
        return bool(row and row[0]=="flushed")

    def flush(self,wait_ms=0):
        """Opportunistic, atomic publication. A busy writer leaves the batch intact."""
        db=self.db
        if not self.windows and not db.execute("SELECT 1 FROM pending_receipts LIMIT 1").fetchone():
            return True
        db.execute(f"PRAGMA busy_timeout={int(wait_ms)}")
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                if self.windows:
                    from native_event_stream import save_hook_windows
                    save_hook_windows(db,self.windows.values())
                rows=db.execute("""SELECT d.receipt,d.identity,d.phase,d.lane FROM pending_receipts p
                    JOIN temp.memory_hook_deliveries d USING(receipt) ORDER BY p.rowid""").fetchall()
                for receipt,identity,phase,lane in rows:
                    if db.execute("SELECT 1 FROM main.memory_hook_deliveries WHERE receipt=?",(receipt,)).fetchone():
                        if phase=="flushed":
                            db.execute("""UPDATE main.memory_hook_deliveries SET phase='flushed'
                                          WHERE receipt=? AND phase='prepared'""",(receipt,))
                        continue
                    prior=db.execute("""SELECT receipt,phase,output FROM main.memory_hook_deliveries
                                      WHERE identity=?""",(identity,)).fetchone()
                    if prior and prior[1]=="flushed" and prior[2]!="{}":
                        db.execute("UPDATE main.memory_hook_deliveries SET identity=? WHERE receipt=?",
                                   ("flushed:"+prior[0],prior[0]))
                    elif prior:
                        db.execute("DELETE FROM main.memory_hook_spans WHERE receipt=?",(prior[0],))
                        db.execute("DELETE FROM main.memory_hook_deliveries WHERE receipt=?",(prior[0],))
                    for table in TABLES:
                        db.execute(f"INSERT INTO main.{table} SELECT * FROM temp.{table} WHERE receipt=?",(receipt,))
                db.execute("DELETE FROM pending_receipts")
                if rows:
                    lane=rows[-1][3]
                    old=db.execute("""SELECT receipt FROM main.memory_hook_deliveries
                        WHERE expires<? AND lane<>? ORDER BY expires LIMIT 128""",
                        (time.time()-30*86400,lane)).fetchall()
                    old.extend(db.execute("""SELECT receipt FROM main.memory_hook_deliveries WHERE
                        lane=? AND phase='flushed' AND output='{}' ORDER BY rowid DESC LIMIT 128 OFFSET 64""",
                        (lane,)).fetchall())
                    if old:
                        db.executemany("DELETE FROM main.memory_hook_spans WHERE receipt=?",old)
                        db.executemany("DELETE FROM main.memory_hook_deliveries WHERE receipt=?",old)
            self.windows.clear()
            return True
        except sqlite3.OperationalError as exc:
            if not busy(exc):
                raise
            return False
        finally:
            db.execute("PRAGMA busy_timeout=40")
