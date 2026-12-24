"""
⛏ Fresh Miner — its own durable store.
=======================================

WHY A SEPARATE DATABASE
-----------------------
Pool Brain's tables live in core/db.py, which project_notes/CORE_RULES.md pins
byte-identical. So this section cannot add tables there. The project already
has a pattern for exactly this — rubika/autoeng_db.py keeps its own sqlite
file beside the core one — and this module follows it.

The core ledgers are still used, unchanged, through core/db.py's own helpers:
    db.was_leeched / db.mark_leeched         numbers probed before
    db.rubika_was_sent / db.rubika_mark_sent numbers messaged before
Those are the historical half of "a number is never probed twice", and nothing
here duplicates them.

TABLES
------
fm_jobs          one row per run: prefix, per-account quota, affine params,
                 the shared lease cursor, send mode/content, status
fm_job_accounts  one row per selected account: its own counters and status
fm_contacts      every contact built, bound to the account that built it,
                 with its freshness grade and when that grade was decided

DURABILITY / RESTART
--------------------
`cursor` is the single source of truth for which indexes have been handed out,
so a restart cannot re-probe a block (scenario 7). A contact whose grade is
still UNKNOWN is simply re-scanned later (scenario 8), and `sent=0` contacts
come back for the send phase (scenario 9).
"""
from __future__ import annotations

import os
import sqlite3
import time

import fresh_core as fc

# Sit next to the core database so backups pick both up. Falls back to this
# module's own folder when core/db.py is not importable (dev / tests).
try:  # pragma: no cover - import shape differs between master and worker
    import db as _coredb
    _DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(_coredb.__file__)),
                             "data")
except Exception:  # noqa: BLE001
    _DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")

DB_PATH = os.environ.get("FRESH_DB_PATH") or os.path.join(_DATA_DIR,
                                                          "fresh_miner.db")

# job status
S_MINING = "mining"
S_SENDING = "sending"
S_DONE = "done"
S_STOPPED = "stopped"

# per-account status
A_ACTIVE = "active"
A_QUOTA_MET = "quota_met"
A_SHORT = "short"            # space exhausted before the quota (scenario 2)
A_SENDING = "sending"
A_DONE = "done"
A_SHOT = "shot"              # session dead / no access (scenario 3)
A_WORKER_OLD = "worker_old"  # worker cannot grade freshness (scenario 4)


def _now() -> float:
    return time.time()


def _conn():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    return c


_READY = False


def ensure() -> None:
    """Create the schema once per process. Safe to call from anywhere."""
    global _READY
    if _READY:
        return
    c = _conn()
    c.execute(
        """
        CREATE TABLE IF NOT EXISTS fm_jobs (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_id      INTEGER,
            prefix        TEXT,
            quota         INTEGER,
            suffix_width  INTEGER,
            affine_a      INTEGER,
            affine_offset INTEGER,
            cursor        INTEGER DEFAULT 0,
            mode          TEXT DEFAULT 'text',
            content       TEXT DEFAULT '',
            status        TEXT DEFAULT 'mining',
            created_at    REAL
        )
        """
    )
    c.execute(
        """
        CREATE TABLE IF NOT EXISTS fm_job_accounts (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id     INTEGER,
            account_id INTEGER,
            phone      TEXT,
            worker_tag TEXT DEFAULT '',
            probes     INTEGER DEFAULT 0,
            mined      INTEGER DEFAULT 0,
            scans      INTEGER DEFAULT 0,
            status     TEXT DEFAULT 'active',
            note       TEXT DEFAULT '',
            UNIQUE(job_id, account_id)
        )
        """
    )
    c.execute(
        """
        CREATE TABLE IF NOT EXISTS fm_contacts (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id     INTEGER,
            account_id INTEGER,
            phone_norm TEXT,
            guid       TEXT,
            grade      TEXT DEFAULT 'unknown',
            built_at   REAL,
            graded_at  REAL,
            sent       INTEGER DEFAULT 0,
            UNIQUE(job_id, guid)
        )
        """
    )
    # One index per access path the engine actually uses, so a long run does
    # not degrade into full scans of fm_contacts.
    c.execute("CREATE INDEX IF NOT EXISTS ix_fmc_acc "
              "ON fm_contacts(job_id, account_id, grade)")
    c.execute("CREATE INDEX IF NOT EXISTS ix_fmc_unsent "
              "ON fm_contacts(job_id, account_id, sent)")
    c.commit()
    c.close()
    _READY = True


# --------------------------------------------------------------------------- #
# Jobs
# --------------------------------------------------------------------------- #
def create_job(owner_id, prefix, quota, width, affine_a, affine_offset,
               mode, content, accounts) -> int:
    """Create a job plus one row per selected account. Returns the job id.

    `accounts` are dicts with at least {id, phone} and optionally
    {worker_tag}; the same shape Pool Brain passes around.
    """
    ensure()
    c = _conn()
    cur = c.cursor()
    cur.execute(
        "INSERT INTO fm_jobs (owner_id, prefix, quota, suffix_width, affine_a, "
        "affine_offset, cursor, mode, content, status, created_at) "
        "VALUES (?,?,?,?,?,?,0,?,?,?,?)",
        (int(owner_id), str(prefix), int(quota), int(width), int(affine_a),
         int(affine_offset), str(mode or "text"), str(content or ""),
         S_MINING, _now()),
    )
    job_id = int(cur.lastrowid)
    for a in accounts or ():
        cur.execute(
            "INSERT OR IGNORE INTO fm_job_accounts "
            "(job_id, account_id, phone, worker_tag, status) VALUES (?,?,?,?,?)",
            (job_id, int(a["id"]), str(a.get("phone") or ""),
             str(a.get("worker_tag") or ""), A_ACTIVE),
        )
    c.commit()
    c.close()
    return job_id


def get_job(job_id):
    ensure()
    c = _conn()
    row = c.execute("SELECT * FROM fm_jobs WHERE id=?", (int(job_id),)).fetchone()
    c.close()
    return dict(row) if row else None


def set_status(job_id, status) -> None:
    ensure()
    c = _conn()
    c.execute("UPDATE fm_jobs SET status=? WHERE id=?",
              (str(status), int(job_id)))
    c.commit()
    c.close()


def list_open_jobs() -> list:
    """Jobs that were still running when the process stopped — used by boot
    recovery."""
    ensure()
    c = _conn()
    rows = c.execute("SELECT * FROM fm_jobs WHERE status IN (?,?) ORDER BY id",
                     (S_MINING, S_SENDING)).fetchall()
    c.close()
    return [dict(r) for r in rows]


def lease_block(job_id, block: int = fc.LEASE_BLOCK):
    """Hand out the next index block and persist the new cursor ATOMICALLY.

    The UPDATE carries its own `cursor=?` guard, so even if two callers race
    the second one's write fails and it retries with the fresh cursor. That
    makes "no index is handed out twice" hold at the DATABASE level, not only
    inside one process's lock (Pool Brain relies on a single-process
    asyncio.Lock; this is strictly stronger and costs nothing).

    Returns (start, end) or None when the space is exhausted.
    """
    ensure()
    for _ in range(50):
        c = _conn()
        row = c.execute("SELECT cursor, suffix_width FROM fm_jobs WHERE id=?",
                        (int(job_id),)).fetchone()
        if not row:
            c.close()
            return None
        cursor = int(row["cursor"])
        rng = fc.lease_range(cursor, int(row["suffix_width"]), block)
        if not rng:
            c.close()
            return None
        start, end = rng
        cur = c.cursor()
        cur.execute("UPDATE fm_jobs SET cursor=? WHERE id=? AND cursor=?",
                    (end, int(job_id), cursor))
        c.commit()
        changed = cur.rowcount
        c.close()
        if changed:
            return start, end
    return None


# --------------------------------------------------------------------------- #
# Accounts
# --------------------------------------------------------------------------- #
def list_accounts(job_id) -> list:
    ensure()
    c = _conn()
    rows = c.execute("SELECT * FROM fm_job_accounts WHERE job_id=? ORDER BY id",
                     (int(job_id),)).fetchall()
    c.close()
    return [dict(r) for r in rows]


def set_account_status(job_id, account_id, status, note: str = "") -> None:
    ensure()
    c = _conn()
    c.execute("UPDATE fm_job_accounts SET status=?, note=? "
              "WHERE job_id=? AND account_id=?",
              (str(status), str(note or "")[:300], int(job_id), int(account_id)))
    c.commit()
    c.close()


def bump_account(job_id, account_id, *, probes: int = 0, mined: int = 0,
                 scans: int = 0) -> None:
    """Add to the per-account cost counters. Additive so a restart never loses
    what was already spent."""
    ensure()
    c = _conn()
    c.execute("UPDATE fm_job_accounts SET probes=probes+?, mined=mined+?, "
              "scans=scans+? WHERE job_id=? AND account_id=?",
              (int(probes), int(mined), int(scans), int(job_id),
               int(account_id)))
    c.commit()
    c.close()


# --------------------------------------------------------------------------- #
# Contacts
# --------------------------------------------------------------------------- #
def add_contact(job_id, account_id, phone_norm, guid) -> bool:
    """Record a freshly built contact, bound to the account that built it.

    Returns True when it was new. UNIQUE(job_id, guid) makes a duplicate from a
    retrying worker a no-op (scenario 16) instead of inflating the count.
    """
    ensure()
    c = _conn()
    cur = c.cursor()
    cur.execute(
        "INSERT OR IGNORE INTO fm_contacts "
        "(job_id, account_id, phone_norm, guid, grade, built_at, sent) "
        "VALUES (?,?,?,?,?,?,0)",
        (int(job_id), int(account_id), str(phone_norm or ""), str(guid),
         fc.G_UNKNOWN, _now()),
    )
    c.commit()
    new = cur.rowcount > 0
    c.close()
    return new


def set_grades(job_id, account_id, grades: dict) -> int:
    """Write the freshness verdict for a batch. `grades` is {guid: grade}.

    `graded_at` is stamped so the report can say how old a verdict is. Rows
    already graded fresh are NOT downgraded by a later scan: the owner decided
    there is no re-verification before sending (decision 3), so the first real
    verdict is the one that counts and a contact cannot lose its place because
    it happened to be scanned again.
    """
    ensure()
    if not grades:
        return 0
    c = _conn()
    cur = c.cursor()
    n = 0
    for guid, grade in grades.items():
        if not guid:
            continue
        cur.execute(
            "UPDATE fm_contacts SET grade=?, graded_at=? "
            "WHERE job_id=? AND account_id=? AND guid=? AND grade IN (?,?)",
            (str(grade), _now(), int(job_id), int(account_id), str(guid),
             fc.G_UNKNOWN, fc.G_STALE),
        )
        n += cur.rowcount
    c.commit()
    c.close()
    return n


def grade_counts(job_id, account_id) -> dict:
    """{grade: n} for one account, every key present."""
    ensure()
    c = _conn()
    rows = c.execute(
        "SELECT grade, COUNT(*) AS n FROM fm_contacts "
        "WHERE job_id=? AND account_id=? GROUP BY grade",
        (int(job_id), int(account_id))).fetchall()
    c.close()
    out = {k: 0 for k in fc.GRADES}
    out[fc.G_STALE] = 0
    out[fc.G_UNKNOWN] = 0
    for r in rows:
        key = str(r["grade"] or "")
        out[key] = out.get(key, 0) + int(r["n"])
    return out


def fresh_count(job_id, account_id) -> int:
    """How many FRESH contacts this account has — the quota measure."""
    return fc.fresh_count(grade_counts(job_id, account_id))


def pending_guids(job_id, account_id, limit: int = 0) -> list:
    """Contacts still awaiting a freshness verdict, oldest first.

    Returns [{guid, built_at}] so the caller can apply the settle wait without
    a second query.
    """
    ensure()
    c = _conn()
    sql = ("SELECT guid, built_at FROM fm_contacts "
           "WHERE job_id=? AND account_id=? AND grade=? ORDER BY built_at")
    args = [int(job_id), int(account_id), fc.G_UNKNOWN]
    if limit and int(limit) > 0:
        sql += " LIMIT ?"
        args.append(int(limit))
    rows = c.execute(sql, args).fetchall()
    c.close()
    return [{"guid": r["guid"], "built_at": float(r["built_at"] or 0)}
            for r in rows]


def fresh_rows(job_id, account_id, unsent_only: bool = True) -> list:
    """This account's FRESH contacts as [{guid, grade}], for send ordering."""
    ensure()
    c = _conn()
    q = ("SELECT guid, grade FROM fm_contacts "
         "WHERE job_id=? AND account_id=? AND grade IN (?,?,?)")
    args = [int(job_id), int(account_id), *fc.GRADES]
    if unsent_only:
        q += " AND sent=0"
    q += " ORDER BY id"
    rows = c.execute(q, args).fetchall()
    c.close()
    return [{"guid": r["guid"], "grade": r["grade"]} for r in rows]


def mark_sent(job_id, guid) -> bool:
    """Mark ONE contact as confirmed-sent, and mirror it into the GLOBAL
    ledger so no future job ever messages that number again.

    Only confirmed successes reach here — the same rule Pool Brain follows.
    """
    ensure()
    c = _conn()
    cur = c.cursor()
    cur.execute("UPDATE fm_contacts SET sent=1 "
                "WHERE job_id=? AND guid=? AND sent=0",
                (int(job_id), str(guid)))
    c.commit()
    changed = cur.rowcount > 0
    row = c.execute("SELECT phone_norm FROM fm_contacts "
                    "WHERE job_id=? AND guid=?",
                    (int(job_id), str(guid))).fetchone()
    c.close()
    if changed and row and row["phone_norm"]:
        try:
            import db as _core
            _core.rubika_mark_sent(row["phone_norm"])
        except Exception:  # noqa: BLE001 - the global ledger is best-effort
            pass
    return changed


def sent_count(job_id, account_id) -> int:
    ensure()
    c = _conn()
    row = c.execute("SELECT COUNT(*) AS n FROM fm_contacts "
                    "WHERE job_id=? AND account_id=? AND sent=1",
                    (int(job_id), int(account_id))).fetchone()
    c.close()
    return int(row["n"]) if row else 0


def job_totals(job_id) -> dict:
    """Fleet roll-up for the final report."""
    ensure()
    c = _conn()
    accs = c.execute("SELECT COALESCE(SUM(probes),0) AS p, "
                     "COALESCE(SUM(mined),0) AS m, COALESCE(SUM(scans),0) AS s "
                     "FROM fm_job_accounts WHERE job_id=?",
                     (int(job_id),)).fetchone()
    rows = c.execute("SELECT grade, COUNT(*) AS n FROM fm_contacts "
                     "WHERE job_id=? GROUP BY grade", (int(job_id),)).fetchall()
    sent = c.execute("SELECT COUNT(*) AS n FROM fm_contacts "
                     "WHERE job_id=? AND sent=1", (int(job_id),)).fetchone()
    c.close()
    grades = {k: 0 for k in fc.GRADES}
    grades[fc.G_STALE] = 0
    grades[fc.G_UNKNOWN] = 0
    for r in rows:
        grades[str(r["grade"] or "")] = grades.get(str(r["grade"] or ""), 0) \
            + int(r["n"])
    return {
        "probes": int(accs["p"]) if accs else 0,
        "mined": int(accs["m"]) if accs else 0,
        "scans": int(accs["s"]) if accs else 0,
        "grades": grades,
        "fresh": fc.fresh_count(grades),
        "sent": int(sent["n"]) if sent else 0,
    }
