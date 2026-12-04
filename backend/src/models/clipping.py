"""Persistence for clipping reports, recomputations, outbound events,
supplementary recordings, rejudgments and recalls."""
from uuid import uuid4

from psycopg.types.json import Jsonb

from src.errors import Problem


# ---------------------------------------------------------------------------
# 共享单调序号：补报与出库确认在同一 run 内共用一个计数器。
# 调用方必须先持有该 run 的事务咨询锁，因此序号顺序即事务办成的先后。
# ---------------------------------------------------------------------------

def next_sequence(conn, run_id):
    row = conn.execute(
        """INSERT INTO workflow_counters(run_id, next_sequence)
        VALUES (%s, 1)
        ON CONFLICT (run_id) DO UPDATE SET next_sequence = workflow_counters.next_sequence + 1
        RETURNING next_sequence""",
        (run_id,),
    ).fetchone()
    return row["next_sequence"]


# ---------------------------------------------------------------------------
# 削顶补报
# ---------------------------------------------------------------------------

def insert_report(conn, run_id, dataset_id, sequence, window_ids, clipped_bells,
                  tainted_profiles, note, actor_id):
    report_id = uuid4()
    conn.execute(
        """INSERT INTO clipping_reports
        (id, run_id, dataset_id, sequence, window_ids, clipped_bells, tainted_profiles, note, actor_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (report_id, run_id, dataset_id, sequence, Jsonb(window_ids), Jsonb(clipped_bells),
         Jsonb(tainted_profiles), note, actor_id),
    )
    return get_report(conn, report_id)


def get_report(conn, report_id):
    return conn.execute("SELECT * FROM clipping_reports WHERE id=%s", (report_id,)).fetchone()


def list_reports(conn, run_id):
    return conn.execute(
        "SELECT * FROM clipping_reports WHERE run_id=%s ORDER BY sequence, id", (run_id,),
    ).fetchall()


# ---------------------------------------------------------------------------
# 重算放行快照
# ---------------------------------------------------------------------------

def insert_recomputation(conn, run_id, actor_id, report_ids, report_sequences,
                         excluded_window_ids, snapshot):
    recompute_id = uuid4()
    gate = snapshot["gate"]
    conn.execute(
        """INSERT INTO clipping_recomputations
        (id, run_id, actor_id, report_ids, report_sequences, excluded_window_ids, gate, snapshot)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (recompute_id, run_id, actor_id, Jsonb([str(value) for value in report_ids]),
         Jsonb(report_sequences), Jsonb(excluded_window_ids), Jsonb(gate), Jsonb(snapshot)),
    )
    return get_recomputation(conn, recompute_id)


def get_recomputation(conn, recompute_id):
    return conn.execute(
        "SELECT * FROM clipping_recomputations WHERE id=%s", (recompute_id,),
    ).fetchone()


def latest_recomputation(conn, run_id):
    return conn.execute(
        "SELECT * FROM clipping_recomputations WHERE run_id=%s ORDER BY created_at DESC, id DESC LIMIT 1",
        (run_id,),
    ).fetchone()


def list_recomputations(conn, run_id):
    return conn.execute(
        "SELECT id, run_id, actor_id, report_ids, report_sequences, excluded_window_ids, "
        "gate, created_at FROM clipping_recomputations WHERE run_id=%s ORDER BY created_at DESC, id DESC",
        (run_id,),
    ).fetchall()


# ---------------------------------------------------------------------------
# 出库确认与凭证事件
# ---------------------------------------------------------------------------

def insert_confirmation(conn, confirmation_id, run_id, sequence, bell_ids, note, actor_id):
    conn.execute(
        """INSERT INTO outbound_confirmations(id, run_id, sequence, bell_ids, note, actor_id)
        VALUES (%s,%s,%s,%s,%s,%s)""",
        (confirmation_id, run_id, sequence, Jsonb(bell_ids), note, actor_id),
    )
    return get_confirmation(conn, confirmation_id)


def get_confirmation(conn, confirmation_id):
    return conn.execute(
        "SELECT * FROM outbound_confirmations WHERE id=%s", (confirmation_id,),
    ).fetchone()


def list_confirmations(conn, run_id):
    return conn.execute(
        "SELECT * FROM outbound_confirmations WHERE run_id=%s ORDER BY sequence, id", (run_id,),
    ).fetchall()


def insert_outbound_event(conn, *, confirmation_id, run_id, dataset_id, sequence, bell,
                          profile, basis, judgment, report_watermark, used_window_ids,
                          detail, actor_id):
    event_id = uuid4()
    conn.execute(
        """INSERT INTO outbound_events
        (id, confirmation_id, run_id, dataset_id, sequence, bell, profile, basis, judgment,
         status, report_watermark, used_window_ids, detail, actor_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'outbound',%s,%s,%s,%s)""",
        (event_id, confirmation_id, run_id, dataset_id, sequence, bell, profile, basis,
         judgment, report_watermark, Jsonb(used_window_ids), Jsonb(detail), actor_id),
    )
    return get_outbound_event(conn, event_id)


def get_outbound_event(conn, event_id):
    return conn.execute("SELECT * FROM outbound_events WHERE id=%s", (event_id,)).fetchone()


def list_outbound_events(conn, run_id):
    return conn.execute(
        "SELECT * FROM outbound_events WHERE run_id=%s ORDER BY sequence, created_at, id",
        (run_id,),
    ).fetchall()


def active_outbound_event(conn, run_id, bell):
    """该铃当前仍在出库状态的最新凭证（召回后 status=recalled）。"""
    return conn.execute(
        """SELECT * FROM outbound_events
        WHERE run_id=%s AND bell=%s AND status='outbound'
        ORDER BY sequence DESC, created_at DESC, id DESC LIMIT 1""",
        (run_id, bell),
    ).fetchone()


def mark_event_recalled(conn, event_id):
    conn.execute(
        "UPDATE outbound_events SET status='recalled' WHERE id=%s", (event_id,),
    )


# ---------------------------------------------------------------------------
# 补录、复判、召回
# ---------------------------------------------------------------------------

def insert_supplementary(conn, run_id, dataset_id, bell, profile, rows, window_ids, note, actor_id):
    supplementary_id = uuid4()
    conn.execute(
        """INSERT INTO supplementary_recordings
        (id, run_id, dataset_id, bell, profile, recording_rows, window_ids, note, actor_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (supplementary_id, run_id, dataset_id, bell, profile, Jsonb(rows), Jsonb(window_ids),
         note, actor_id),
    )
    return get_supplementary(conn, supplementary_id)


def get_supplementary(conn, supplementary_id):
    return conn.execute(
        "SELECT * FROM supplementary_recordings WHERE id=%s", (supplementary_id,),
    ).fetchone()


def list_supplementary(conn, run_id):
    return conn.execute(
        "SELECT id, run_id, dataset_id, bell, profile, window_ids, note, actor_id, created_at "
        "FROM supplementary_recordings WHERE run_id=%s ORDER BY created_at, id",
        (run_id,),
    ).fetchall()


def insert_rejudgment(conn, run_id, supplementary_id, bell, previous_judgment,
                      current_judgment, gate_passed, used_window_ids, result):
    rejudgment_id = uuid4()
    conn.execute(
        """INSERT INTO rejudgments
        (id, run_id, supplementary_id, bell, previous_judgment, current_judgment,
         gate_passed, used_window_ids, result)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (rejudgment_id, run_id, supplementary_id, bell, previous_judgment, current_judgment,
         gate_passed, Jsonb(used_window_ids), Jsonb(result)),
    )
    return get_rejudgment(conn, rejudgment_id)


def get_rejudgment(conn, rejudgment_id):
    return conn.execute("SELECT * FROM rejudgments WHERE id=%s", (rejudgment_id,)).fetchone()


def list_rejudgments(conn, run_id):
    return conn.execute(
        "SELECT * FROM rejudgments WHERE run_id=%s ORDER BY created_at, id", (run_id,),
    ).fetchall()


def insert_recall(conn, run_id, outbound_event_id, rejudgment_id, bell, used_window_ids, actor_id):
    recall_id = uuid4()
    conn.execute(
        """INSERT INTO recalls
        (id, run_id, outbound_event_id, rejudgment_id, bell, reason, used_window_ids, actor_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (recall_id, run_id, outbound_event_id, rejudgment_id, bell,
         "normal_to_pending_relisten", Jsonb(used_window_ids), actor_id),
    )
    return get_recall(conn, recall_id)


def get_recall(conn, recall_id):
    return conn.execute("SELECT * FROM recalls WHERE id=%s", (recall_id,)).fetchone()


def list_recalls(conn, run_id):
    return conn.execute(
        """SELECT r.*, u.username AS actor_name FROM recalls r
        LEFT JOIN users u ON u.id=r.actor_id
        WHERE r.run_id=%s ORDER BY r.created_at, r.id""",
        (run_id,),
    ).fetchall()


def require_run(conn, run_id):
    row = conn.execute("SELECT id FROM runs WHERE id=%s", (run_id,)).fetchone()
    if row is None:
        raise Problem(404, "run_missing", "Run was not found.")
    return row
