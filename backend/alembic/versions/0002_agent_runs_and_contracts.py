"""agent runs and contracts

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


DOMAINS = "('frontend', 'backend', 'security', 'infra', 'general')"


def _replace_check(table: str, column: str, values: str) -> None:
    name = op.f(f"ck_{table}_{column}_valid")
    op.drop_constraint(name, table, type_="check")
    op.create_check_constraint(name, table, f"{column} IN {values}")


def _replace_open_source_index(statuses: str) -> None:
    op.drop_index("uq_merge_requests_open_source", table_name="merge_requests")
    op.create_index(
        "uq_merge_requests_open_source",
        "merge_requests",
        ["source_branch_id"],
        unique=True,
        postgresql_where=sa.text(f"status IN {statuses}"),
    )


def upgrade() -> None:
    op.create_table('security_invariants',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('workspace_id', sa.UUID(), nullable=False),
    sa.Column('rule_key', sa.String(length=120), nullable=False),
    sa.Column('severity', sa.String(length=16), nullable=False),
    sa.Column('statement', sa.Text(), nullable=False),
    sa.Column('rule_spec', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('owner_domain', sa.String(length=16), server_default='security', nullable=False),
    sa.Column('status', sa.String(length=16), server_default='active', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("owner_domain IN ('frontend', 'backend', 'security', 'infra', 'general')", name=op.f('ck_security_invariants_owner_domain_valid')),
    sa.CheckConstraint("severity IN ('blocker', 'warning')", name=op.f('ck_security_invariants_severity_valid')),
    sa.CheckConstraint("status IN ('active', 'disabled')", name=op.f('ck_security_invariants_status_valid')),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_security_invariants_workspace_id_workspaces')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_security_invariants')),
    sa.UniqueConstraint('workspace_id', 'rule_key', name=op.f('uq_security_invariants_workspace_id_rule_key'))
    )
    op.create_index(op.f('ix_security_invariants_workspace_id_status'), 'security_invariants', ['workspace_id', 'status'], unique=False)
    op.create_table('agent_runs',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('workspace_id', sa.UUID(), nullable=False),
    sa.Column('branch_id', sa.UUID(), nullable=False),
    sa.Column('goal', sa.Text(), nullable=False),
    sa.Column('status', sa.String(length=24), server_default='queued', nullable=False),
    sa.Column('current_driver_id', sa.UUID(), nullable=False),
    sa.Column('handoff_target_user_id', sa.UUID(), nullable=True),
    sa.Column('handoff_target_domain', sa.String(length=16), nullable=True),
    sa.Column('handoff_note', sa.Text(), nullable=True),
    sa.Column('next_steer_seq', sa.Integer(), server_default=sa.text('1'), nullable=False),
    sa.Column('current_step_index', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('max_steps', sa.Integer(), server_default=sa.text('12'), nullable=False),
    sa.Column('pending_approval_payload', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('state_version', sa.Integer(), server_default=sa.text('1'), nullable=False),
    sa.Column('error_reason', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("handoff_target_domain IN ('frontend', 'backend', 'security', 'infra', 'general')", name=op.f('ck_agent_runs_handoff_target_domain_valid')),
    sa.CheckConstraint("status IN ('queued', 'running', 'paused', 'awaiting_handoff', 'awaiting_approval', 'completed', 'failed', 'canceled')", name=op.f('ck_agent_runs_status_valid')),
    sa.ForeignKeyConstraint(['branch_id'], ['branches.id'], name=op.f('fk_agent_runs_branch_id_branches')),
    sa.ForeignKeyConstraint(['current_driver_id'], ['users.id'], name=op.f('fk_agent_runs_current_driver_id_users')),
    sa.ForeignKeyConstraint(['handoff_target_user_id'], ['users.id'], name=op.f('fk_agent_runs_handoff_target_user_id_users')),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_agent_runs_workspace_id_workspaces')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_agent_runs'))
    )
    op.create_index('ix_agent_runs_branch_id_created_at', 'agent_runs', ['branch_id', sa.literal_column('created_at DESC')], unique=False)
    op.create_index(op.f('ix_agent_runs_workspace_id_created_at_id'), 'agent_runs', ['workspace_id', 'created_at', 'id'], unique=False)
    op.create_index(op.f('ix_agent_runs_workspace_id_status'), 'agent_runs', ['workspace_id', 'status'], unique=False)
    op.create_index('uq_agent_runs_open_branch', 'agent_runs', ['branch_id'], unique=True, postgresql_where=sa.text("status IN ('queued', 'running', 'paused', 'awaiting_handoff', 'awaiting_approval')"))
    op.create_table('branch_contracts',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('workspace_id', sa.UUID(), nullable=False),
    sa.Column('branch_id', sa.UUID(), nullable=False),
    sa.Column('contract_type', sa.String(length=16), nullable=False),
    sa.Column('contract_key', sa.Text(), nullable=False),
    sa.Column('action', sa.String(length=16), nullable=False),
    sa.Column('schema_json', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("action IN ('define', 'use', 'remove')", name=op.f('ck_branch_contracts_action_valid')),
    sa.CheckConstraint("contract_type IN ('api_route', 'db_table', 'env_var', 'shared_type')", name=op.f('ck_branch_contracts_contract_type_valid')),
    sa.ForeignKeyConstraint(['branch_id'], ['branches.id'], name=op.f('fk_branch_contracts_branch_id_branches')),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_branch_contracts_workspace_id_workspaces')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_branch_contracts')),
    sa.UniqueConstraint('branch_id', 'contract_type', 'contract_key', name=op.f('uq_branch_contracts_branch_id_contract_type_contract_key'))
    )
    op.create_index(op.f('ix_branch_contracts_workspace_id_contract_type_contract_key'), 'branch_contracts', ['workspace_id', 'contract_type', 'contract_key'], unique=False)
    op.create_table('workspace_artifacts',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('workspace_id', sa.UUID(), nullable=False),
    sa.Column('branch_id', sa.UUID(), nullable=False),
    sa.Column('file_path', sa.Text(), nullable=False),
    sa.Column('content', sa.Text(), nullable=False),
    sa.Column('content_hash', sa.String(length=64), nullable=False),
    sa.Column('is_merged', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['branch_id'], ['branches.id'], name=op.f('fk_workspace_artifacts_branch_id_branches')),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_workspace_artifacts_workspace_id_workspaces')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_workspace_artifacts')),
    sa.UniqueConstraint('branch_id', 'file_path', name=op.f('uq_workspace_artifacts_branch_id_file_path'))
    )
    op.create_table('contracts',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('workspace_id', sa.UUID(), nullable=False),
    sa.Column('contract_type', sa.String(length=16), nullable=False),
    sa.Column('contract_key', sa.Text(), nullable=False),
    sa.Column('schema_json', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('version', sa.Integer(), server_default=sa.text('1'), nullable=False),
    sa.Column('owner_branch_id', sa.UUID(), nullable=True),
    sa.Column('owner_domain', sa.String(length=16), nullable=False),
    sa.Column('status', sa.String(length=16), server_default='active', nullable=False),
    sa.Column('superseded_by_id', sa.UUID(), nullable=True),
    sa.Column('merge_request_id', sa.UUID(), nullable=True),
    sa.Column('retired_by_merge_id', sa.UUID(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("contract_type IN ('api_route', 'db_table', 'env_var', 'shared_type')", name=op.f('ck_contracts_contract_type_valid')),
    sa.CheckConstraint("owner_domain IN ('frontend', 'backend', 'security', 'infra', 'general')", name=op.f('ck_contracts_owner_domain_valid')),
    sa.CheckConstraint("status IN ('active', 'superseded')", name=op.f('ck_contracts_status_valid')),
    sa.ForeignKeyConstraint(['merge_request_id'], ['merge_requests.id'], name=op.f('fk_contracts_merge_request_id_merge_requests')),
    sa.ForeignKeyConstraint(['owner_branch_id'], ['branches.id'], name=op.f('fk_contracts_owner_branch_id_branches')),
    sa.ForeignKeyConstraint(['retired_by_merge_id'], ['merge_requests.id'], name=op.f('fk_contracts_retired_by_merge_id_merge_requests')),
    sa.ForeignKeyConstraint(['superseded_by_id'], ['contracts.id'], name=op.f('fk_contracts_superseded_by_id_contracts')),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_contracts_workspace_id_workspaces')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_contracts'))
    )
    op.create_index(op.f('ix_contracts_workspace_id_created_at_id'), 'contracts', ['workspace_id', 'created_at', 'id'], unique=False)
    op.create_index(op.f('ix_contracts_workspace_id_status_contract_type_contract_key'), 'contracts', ['workspace_id', 'status', 'contract_type', 'contract_key'], unique=False)
    op.create_index('uq_contracts_active_key', 'contracts', ['workspace_id', 'contract_type', 'contract_key'], unique=True, postgresql_where=sa.text("status = 'active'"))
    op.create_table('run_steps',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('run_id', sa.UUID(), nullable=False),
    sa.Column('workspace_id', sa.UUID(), nullable=False),
    sa.Column('branch_id', sa.UUID(), nullable=False),
    sa.Column('step_index', sa.Integer(), nullable=False),
    sa.Column('step_type', sa.String(length=16), nullable=False),
    sa.Column('status', sa.String(length=16), server_default='running', nullable=False),
    sa.Column('actor_driver_id', sa.UUID(), nullable=False),
    sa.Column('input_summary', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('output_content', sa.Text(), server_default='', nullable=False),
    sa.Column('proposed_contracts', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('token_usage', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("status IN ('running', 'completed', 'failed', 'canceled')", name=op.f('ck_run_steps_status_valid')),
    sa.CheckConstraint("step_type IN ('plan', 'execute', 'tool_call', 'contract_check', 'artifact_write', 'approval_gate', 'summary')", name=op.f('ck_run_steps_step_type_valid')),
    sa.ForeignKeyConstraint(['actor_driver_id'], ['users.id'], name=op.f('fk_run_steps_actor_driver_id_users')),
    sa.ForeignKeyConstraint(['branch_id'], ['branches.id'], name=op.f('fk_run_steps_branch_id_branches')),
    sa.ForeignKeyConstraint(['run_id'], ['agent_runs.id'], name=op.f('fk_run_steps_run_id_agent_runs')),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_run_steps_workspace_id_workspaces')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_run_steps')),
    sa.UniqueConstraint('run_id', 'step_index', name=op.f('uq_run_steps_run_id_step_index'))
    )
    op.create_index(op.f('ix_run_steps_workspace_id_started_at'), 'run_steps', ['workspace_id', 'started_at'], unique=False)
    op.create_table('steer_messages',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('run_id', sa.UUID(), nullable=False),
    sa.Column('workspace_id', sa.UUID(), nullable=False),
    sa.Column('author_id', sa.UUID(), nullable=False),
    sa.Column('seq', sa.Integer(), nullable=False),
    sa.Column('content', sa.Text(), nullable=False),
    sa.Column('consumed_at_step_index', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['author_id'], ['users.id'], name=op.f('fk_steer_messages_author_id_users')),
    sa.ForeignKeyConstraint(['run_id'], ['agent_runs.id'], name=op.f('fk_steer_messages_run_id_agent_runs')),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_steer_messages_workspace_id_workspaces')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_steer_messages')),
    sa.UniqueConstraint('run_id', 'seq', name=op.f('uq_steer_messages_run_id_seq'))
    )
    op.create_table('drift_alerts',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('workspace_id', sa.UUID(), nullable=False),
    sa.Column('source_branch_id', sa.UUID(), nullable=False),
    sa.Column('source_run_id', sa.UUID(), nullable=True),
    sa.Column('source_step_id', sa.UUID(), nullable=True),
    sa.Column('affected_branch_ids', postgresql.ARRAY(sa.UUID()), server_default=sa.text("'{}'::uuid[]"), nullable=False),
    sa.Column('alert_type', sa.String(length=40), nullable=False),
    sa.Column('severity', sa.String(length=16), nullable=False),
    sa.Column('contract_key', sa.Text(), nullable=True),
    sa.Column('invariant_rule_key', sa.String(length=120), nullable=True),
    sa.Column('fingerprint', sa.String(length=64), nullable=False),
    sa.Column('diff_payload', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('message', sa.Text(), nullable=False),
    sa.Column('status', sa.String(length=16), server_default='open', nullable=False),
    sa.Column('overridden_by_id', sa.UUID(), nullable=True),
    sa.Column('override_reason', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("alert_type IN ('BREAKING_API_CHANGE', 'DB_SCHEMA_DRIFT', 'ENV_VAR_MISSING', 'SECURITY_INVARIANT_VIOLATION', 'SEMANTIC_CONFLICT', 'PATH_OWNERSHIP_OVERLAP')", name=op.f('ck_drift_alerts_alert_type_valid')),
    sa.CheckConstraint("severity IN ('blocker', 'warning', 'info')", name=op.f('ck_drift_alerts_severity_valid')),
    sa.CheckConstraint("status IN ('open', 'resolved', 'overridden')", name=op.f('ck_drift_alerts_status_valid')),
    sa.ForeignKeyConstraint(['overridden_by_id'], ['users.id'], name=op.f('fk_drift_alerts_overridden_by_id_users')),
    sa.ForeignKeyConstraint(['source_branch_id'], ['branches.id'], name=op.f('fk_drift_alerts_source_branch_id_branches')),
    sa.ForeignKeyConstraint(['source_run_id'], ['agent_runs.id'], name=op.f('fk_drift_alerts_source_run_id_agent_runs')),
    sa.ForeignKeyConstraint(['source_step_id'], ['run_steps.id'], name=op.f('fk_drift_alerts_source_step_id_run_steps')),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_drift_alerts_workspace_id_workspaces')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_drift_alerts'))
    )
    op.create_index(op.f('ix_drift_alerts_workspace_id_created_at_id'), 'drift_alerts', ['workspace_id', 'created_at', 'id'], unique=False)
    op.create_index(op.f('ix_drift_alerts_workspace_id_status_severity'), 'drift_alerts', ['workspace_id', 'status', 'severity'], unique=False)
    op.create_index('uq_drift_alerts_live', 'drift_alerts', ['source_branch_id', 'fingerprint'], unique=True, postgresql_where=sa.text("status IN ('open', 'overridden')"))
    op.add_column('branches', sa.Column('domain_role', sa.String(length=16), server_default='general', nullable=False))
    op.add_column('branches', sa.Column('owned_paths', postgresql.ARRAY(sa.Text()), server_default=sa.text("'{}'::text[]"), nullable=False))
    op.add_column('credit_ledger', sa.Column('run_step_id', sa.UUID(), nullable=True))
    op.create_foreign_key(op.f('fk_credit_ledger_run_step_id_run_steps'), 'credit_ledger', 'run_steps', ['run_step_id'], ['id'])
    op.alter_column('decisions', 'source_branch_id',
               existing_type=sa.UUID(),
               nullable=True)
    op.add_column('merge_requests', sa.Column('proposed_contract_changes', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False))
    op.add_column('workspace_members', sa.Column('domain_role', sa.String(length=16), server_default='general', nullable=False))
    op.add_column('workspaces', sa.Column('enforce_path_ownership', sa.Boolean(), server_default=sa.text('true'), nullable=False))
    op.add_column('workspaces', sa.Column('integration_token_hash', sa.String(length=64), nullable=True))

    for table in ("branches", "workspace_members"):
        op.create_check_constraint(
            op.f(f"ck_{table}_domain_role_valid"), table, f"domain_role IN {DOMAINS}"
        )
    # An unmerged branch used to be a "draft". It is now "active".
    op.drop_constraint(op.f("ck_branches_status_valid"), "branches", type_="check")
    op.execute("UPDATE branches SET status = 'active' WHERE status = 'draft'")
    op.alter_column("branches", "status", server_default="active")
    op.create_check_constraint(
        op.f("ck_branches_status_valid"), "branches", "status IN ('active', 'open_pr', 'merged', 'archived')"
    )
    _replace_check(
        "messages",
        "role",
        "('system', 'user', 'assistant', 'steer', 'handoff', 'squash_commit', 'rebase_sync', 'compaction')",
    )
    _replace_check(
        "merge_requests",
        "status",
        "('analyzing', 'ready', 'conflicted', 'blocked_by_drift', 'merged', 'rejected', 'reverted')",
    )
    _replace_open_source_index("('analyzing', 'ready', 'conflicted', 'blocked_by_drift')")


def downgrade() -> None:
    op.execute("UPDATE merge_requests SET status = 'conflicted' WHERE status = 'blocked_by_drift'")
    _replace_open_source_index("('analyzing', 'ready', 'conflicted')")
    _replace_check(
        "merge_requests", "status", "('analyzing', 'ready', 'conflicted', 'merged', 'rejected', 'reverted')"
    )
    op.execute("UPDATE messages SET role = 'user' WHERE role IN ('steer', 'handoff')")
    _replace_check(
        "messages",
        "role",
        "('system', 'user', 'assistant', 'squash_commit', 'rebase_sync', 'compaction')",
    )
    op.drop_constraint(op.f("ck_branches_status_valid"), "branches", type_="check")
    op.execute("UPDATE branches SET status = 'draft' WHERE status = 'active'")
    op.alter_column("branches", "status", server_default="draft")
    op.create_check_constraint(
        op.f("ck_branches_status_valid"), "branches", "status IN ('draft', 'open_pr', 'merged', 'archived')"
    )
    op.drop_column('workspaces', 'integration_token_hash')
    op.drop_column('workspaces', 'enforce_path_ownership')
    op.drop_column('workspace_members', 'domain_role')
    op.drop_column('merge_requests', 'proposed_contract_changes')
    op.alter_column('decisions', 'source_branch_id',
               existing_type=sa.UUID(),
               nullable=False)
    op.drop_constraint(op.f('fk_credit_ledger_run_step_id_run_steps'), 'credit_ledger', type_='foreignkey')
    op.drop_column('credit_ledger', 'run_step_id')
    op.drop_column('branches', 'owned_paths')
    op.drop_column('branches', 'domain_role')
    op.drop_index('uq_drift_alerts_live', table_name='drift_alerts', postgresql_where=sa.text("status IN ('open', 'overridden')"))
    op.drop_index(op.f('ix_drift_alerts_workspace_id_status_severity'), table_name='drift_alerts')
    op.drop_index(op.f('ix_drift_alerts_workspace_id_created_at_id'), table_name='drift_alerts')
    op.drop_table('drift_alerts')
    op.drop_table('steer_messages')
    op.drop_index(op.f('ix_run_steps_workspace_id_started_at'), table_name='run_steps')
    op.drop_table('run_steps')
    op.drop_index('uq_contracts_active_key', table_name='contracts', postgresql_where=sa.text("status = 'active'"))
    op.drop_index(op.f('ix_contracts_workspace_id_status_contract_type_contract_key'), table_name='contracts')
    op.drop_index(op.f('ix_contracts_workspace_id_created_at_id'), table_name='contracts')
    op.drop_table('contracts')
    op.drop_table('workspace_artifacts')
    op.drop_index(op.f('ix_branch_contracts_workspace_id_contract_type_contract_key'), table_name='branch_contracts')
    op.drop_table('branch_contracts')
    op.drop_index('uq_agent_runs_open_branch', table_name='agent_runs', postgresql_where=sa.text("status IN ('queued', 'running', 'paused', 'awaiting_handoff', 'awaiting_approval')"))
    op.drop_index(op.f('ix_agent_runs_workspace_id_status'), table_name='agent_runs')
    op.drop_index(op.f('ix_agent_runs_workspace_id_created_at_id'), table_name='agent_runs')
    op.drop_index('ix_agent_runs_branch_id_created_at', table_name='agent_runs')
    op.drop_table('agent_runs')
    op.drop_index(op.f('ix_security_invariants_workspace_id_status'), table_name='security_invariants')
    op.drop_table('security_invariants')
