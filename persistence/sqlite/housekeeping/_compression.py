"""Lossless shrinkage of the settled-result rows a live session keeps forever.

Every settled turn leaves one ``gateway.admission.result.v1.*`` row holding its reply plus a copy
of that turn's transcript. Nothing reclaims it while its session lives (``prune_retired_tombstones``
only reaches retired sessions), so the family grows with turn count, not with session age.

This pass does not change what any reader sees: each row keeps its exact bytes and is only stored
compressed (see ``terminal.store_result_text``). It is a one-off backfill for rows written before
the codec compressed on write, and a no-op afterwards.
"""

import time

_RESULT_GLOB = 'gateway.admission.result.v1.*'

#: Rows rewritten per write transaction. A 2.5 GB store carries hundreds of rows worth of savings and
#: each costs a few milliseconds to compress, so an unchunked pass would hold the store's writer for
#: seconds while settlements queue behind it.
BATCH_ROWS = 100


def compress_settled_results(conn, *, min_bytes=None, limit=None):
    """Compress stored result rows that are still text and still large enough; returns how many
    rows this transaction rewrote.

    A row is rewritten only when the compressed form is strictly smaller, so a repeat pass over the
    same rows rewrites nothing (they are already BLOBs). Rows below ``min_bytes`` are left as text
    on purpose: they carry single-digit kilobytes and would pay a decode on every read for it.
    ``limit`` bounds the transaction; the caller loops until a pass comes back short.
    """
    from persistence.sqlite.conversation._store.terminal import COMPRESS_MIN_BYTES, store_result_text
    floor = COMPRESS_MIN_BYTES if min_bytes is None else min_bytes
    sql = ('SELECT key, value FROM state_meta WHERE key GLOB ? AND typeof(value) = ? '
           'AND LENGTH(CAST(value AS BLOB)) >= ?')
    params: tuple = (_RESULT_GLOB, 'text', floor)
    if limit is not None and limit > 0:
        sql += ' LIMIT ?'
        params = (*params, int(limit))
    rewritten = 0
    for key, value in conn.execute(sql, params).fetchall():
        text = value if isinstance(value, str) else value.decode('utf-8')
        if len(text.encode('utf-8')) < floor:
            continue
        packed = store_result_text(text)
        if isinstance(packed, (bytes, bytearray)):
            conn.execute('UPDATE state_meta SET value=? WHERE key=?', (bytes(packed), key))
            rewritten += 1
    return rewritten


def settled_result_bytes(conn):
    """``(rows, stored bytes)`` of the settled-result family, for logs and tests."""
    row = conn.execute('SELECT COUNT(*), COALESCE(SUM(LENGTH(CAST(value AS BLOB))), 0) '
                       'FROM state_meta WHERE key GLOB ?', (_RESULT_GLOB,)).fetchone()
    return (row[0], row[1])


def mark_settled_result_compression(conn, *, now=None):
    """Stamp the pass so a caller can see when it last ran."""
    stamp = str(int(time.time() if now is None else now))
    conn.execute("INSERT INTO state_meta(key,value) VALUES('last_settled_result_compression',?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (stamp,))
    return stamp


def run_settled_result_compression(conn, *, now=None, batch=None):
    """One complete backfill in the caller's transaction: loop over batches, then stamp."""
    batch = BATCH_ROWS if batch is None else batch
    total = 0
    while True:
        done = compress_settled_results(conn, limit=batch)
        total += done
        if done < batch:
            break
    mark_settled_result_compression(conn, now=now)
    return total
