-- 削顶补报、重算放行、并发出库确认、补录复判与召回的完整谱系。
-- 补报与出库确认共用每个 run 的单调序号（workflow_counters），
-- 序号在事务咨询锁内分配，顺序即各动作事务办成（提交）的先后。

CREATE TABLE workflow_counters (
    run_id uuid PRIMARY KEY REFERENCES runs(id),
    next_sequence integer NOT NULL DEFAULT 1 CHECK (next_sequence >= 1)
);

-- 削顶补报：一条补报列出若干涉事短窗（观测行 id）。
CREATE TABLE clipping_reports (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id),
    dataset_id uuid NOT NULL REFERENCES datasets(id),
    sequence integer NOT NULL,
    window_ids jsonb NOT NULL CHECK (jsonb_typeof(window_ids) = 'array'
                                     AND jsonb_array_length(window_ids) >= 1),
    clipped_bells jsonb NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(clipped_bells) = 'array'),
    tainted_profiles jsonb NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(tainted_profiles) = 'array'),
    note text NOT NULL DEFAULT '',
    actor_id uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, sequence),
    CHECK (char_length(note) <= 600)
);

-- 重算放行快照：按当时已生效的全部补报取并集失效窗，重算倒谱与整件结论。
CREATE TABLE clipping_recomputations (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id),
    actor_id uuid REFERENCES users(id),
    report_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
    report_sequences jsonb NOT NULL DEFAULT '[]'::jsonb,
    excluded_window_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
    gate jsonb NOT NULL,
    snapshot jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- 出库确认单：一次确认可含多件铃，共享一个确认序号。
CREATE TABLE outbound_confirmations (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id),
    sequence integer NOT NULL,
    bell_ids jsonb NOT NULL CHECK (jsonb_typeof(bell_ids) = 'array'
                                   AND jsonb_array_length(bell_ids) >= 1),
    note text NOT NULL DEFAULT '',
    actor_id uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, sequence),
    CHECK (char_length(note) <= 600)
);

-- 每件铃一条出库凭证事件；basis 记录成交时依据的是原判音还是重算口径，
-- used_window_ids 记录该凭证判音实际使用的录音短窗，供回读溯源。
CREATE TABLE outbound_events (
    id uuid PRIMARY KEY,
    confirmation_id uuid NOT NULL REFERENCES outbound_confirmations(id),
    run_id uuid NOT NULL REFERENCES runs(id),
    dataset_id uuid NOT NULL REFERENCES datasets(id),
    sequence integer NOT NULL,
    bell text NOT NULL,
    profile text NOT NULL,
    basis text NOT NULL CHECK (basis IN ('original','recomputed')),
    judgment text NOT NULL CHECK (judgment IN ('normal','pending_relisten')),
    status text NOT NULL DEFAULT 'outbound' CHECK (status IN ('outbound','recalled')),
    report_watermark integer NOT NULL DEFAULT 0 CHECK (report_watermark >= 0),
    used_window_ids jsonb NOT NULL CHECK (jsonb_typeof(used_window_ids) = 'array'),
    detail jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(detail) = 'object'),
    actor_id uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now()
);

-- 补录录音：技师为等待/召回的铃补交的新短窗帧。
CREATE TABLE supplementary_recordings (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id),
    dataset_id uuid NOT NULL REFERENCES datasets(id),
    bell text NOT NULL,
    profile text NOT NULL,
    recording_rows jsonb NOT NULL CHECK (jsonb_typeof(recording_rows) = 'array'
                                         AND jsonb_array_length(recording_rows) >= 1),
    window_ids jsonb NOT NULL CHECK (jsonb_typeof(window_ids) = 'array'),
    note text NOT NULL DEFAULT '',
    actor_id uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (char_length(note) <= 600)
);

-- 补录复判：记录复判前后整件判音与所用补录录音。
CREATE TABLE rejudgments (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id),
    supplementary_id uuid NOT NULL REFERENCES supplementary_recordings(id),
    bell text NOT NULL,
    previous_judgment text NOT NULL CHECK (previous_judgment IN ('normal','pending_relisten')),
    current_judgment text NOT NULL CHECK (current_judgment IN ('normal','pending_relisten')),
    gate_passed boolean NOT NULL,
    used_window_ids jsonb NOT NULL CHECK (jsonb_typeof(used_window_ids) = 'array'),
    result jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- 召回：仅当已出库凭证的原判音为正常、补录复判转为待复听时生成。
CREATE TABLE recalls (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id),
    outbound_event_id uuid NOT NULL REFERENCES outbound_events(id),
    rejudgment_id uuid NOT NULL REFERENCES rejudgments(id),
    bell text NOT NULL,
    reason text NOT NULL DEFAULT 'normal_to_pending_relisten',
    used_window_ids jsonb NOT NULL CHECK (jsonb_typeof(used_window_ids) = 'array'),
    actor_id uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (outbound_event_id, rejudgment_id)
);

CREATE INDEX clipping_reports_run ON clipping_reports (run_id, sequence);
CREATE INDEX clipping_recomputations_run ON clipping_recomputations (run_id, created_at DESC);
CREATE INDEX outbound_confirmations_run ON outbound_confirmations (run_id, sequence);
CREATE INDEX outbound_events_run_bell ON outbound_events (run_id, bell, created_at DESC);
CREATE INDEX outbound_events_confirmation ON outbound_events (confirmation_id);
CREATE INDEX supplementary_run_bell ON supplementary_recordings (run_id, bell);
CREATE INDEX rejudgments_run_bell ON rejudgments (run_id, bell, created_at DESC);
CREATE INDEX recalls_run_bell ON recalls (run_id, bell, created_at DESC);
