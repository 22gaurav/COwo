"""initial_schema

Revision ID: 0001
Revises: 
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = '0001'
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('users',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('external_auth_id', sa.String(length=255), nullable=True),
    sa.Column('email', sa.String(length=320), nullable=False),
    sa.Column('display_name', sa.String(length=200), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_users')),
    sa.UniqueConstraint('email', name=op.f('uq_users_email')),
    sa.UniqueConstraint('external_auth_id', name=op.f('uq_users_external_auth_id'))
    )
    op.create_table('workspaces',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('main_branch_id', sa.UUID(), nullable=True),
    sa.Column('billing_mode', sa.String(length=32), server_default='workspace_subscription', nullable=False),
    sa.Column('fallback_to_byok', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('default_provider', sa.String(length=32), server_default='auto', nullable=False),
    sa.Column('default_model', sa.String(length=128), server_default='auto', nullable=False),
    sa.Column('allow_downgrade_on_low_credits', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('allow_editor_merge_approve', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('shared_context', sa.Text(), server_default='', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("billing_mode IN ('workspace_subscription', 'workspace_byok', 'user_byok')", name=op.f('ck_workspaces_billing_mode_valid')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_workspaces'))
    )
    op.create_table('api_keys',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('workspace_id', sa.UUID(), nullable=False),
    sa.Column('owner_user_id', sa.UUID(), nullable=True),
    sa.Column('scope', sa.String(length=16), nullable=False),
    sa.Column('provider', sa.String(length=32), nullable=False),
    sa.Column('ciphertext', sa.LargeBinary(), nullable=False),
    sa.Column('nonce', sa.LargeBinary(), nullable=False),
    sa.Column('key_version', sa.Integer(), nullable=False),
    sa.Column('last4', sa.String(length=4), nullable=False),
    sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('last_verified_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("(scope = 'workspace' AND owner_user_id IS NULL) OR (scope = 'user' AND owner_user_id IS NOT NULL)", name=op.f('ck_api_keys_scope_owner_match')),
    sa.CheckConstraint("provider IN ('openai', 'anthropic', 'gemini')", name=op.f('ck_api_keys_provider_valid')),
    sa.CheckConstraint("scope IN ('workspace', 'user')", name=op.f('ck_api_keys_scope_valid')),
    sa.ForeignKeyConstraint(['owner_user_id'], ['users.id'], name=op.f('fk_api_keys_owner_user_id_users')),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_api_keys_workspace_id_workspaces')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_api_keys'))
    )
    op.create_index('uq_api_keys_active_user', 'api_keys', ['workspace_id', 'owner_user_id', 'provider'], unique=True, postgresql_where=sa.text("is_active AND scope = 'user'"))
    op.create_index('uq_api_keys_active_workspace', 'api_keys', ['workspace_id', 'provider'], unique=True, postgresql_where=sa.text("is_active AND scope = 'workspace'"))
    op.create_table('audit_events',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('workspace_id', sa.UUID(), nullable=False),
    sa.Column('actor_id', sa.UUID(), nullable=True),
    sa.Column('action', sa.String(length=64), nullable=False),
    sa.Column('target_type', sa.String(length=32), nullable=False),
    sa.Column('target_id', sa.Uuid(), nullable=True),
    sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['actor_id'], ['users.id'], name=op.f('fk_audit_events_actor_id_users')),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_audit_events_workspace_id_workspaces')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_audit_events'))
    )
    op.create_index(op.f('ix_audit_events_workspace_id_created_at_id'), 'audit_events', ['workspace_id', 'created_at', 'id'], unique=False)
    op.create_table('branches',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('workspace_id', sa.UUID(), nullable=False),
    sa.Column('title', sa.String(length=200), nullable=False),
    sa.Column('parent_branch_id', sa.UUID(), nullable=True),
    sa.Column('fork_message_id', sa.Uuid(), nullable=True),
    sa.Column('head_message_id', sa.Uuid(), nullable=True),
    sa.Column('version', sa.Integer(), server_default=sa.text('1'), nullable=False),
    sa.Column('base_main_version', sa.Integer(), server_default=sa.text('1'), nullable=False),
    sa.Column('owner_id', sa.UUID(), nullable=False),
    sa.Column('assigned_to_user_id', sa.UUID(), nullable=True),
    sa.Column('visibility', sa.String(length=16), server_default='team', nullable=False),
    sa.Column('status', sa.String(length=16), server_default='draft', nullable=False),
    sa.Column('model_provider', sa.String(length=32), nullable=False),
    sa.Column('model_name', sa.String(length=128), nullable=False),
    sa.Column('branch_cap_micro_usd', sa.BigInteger(), nullable=True),
    sa.Column('branch_used_micro_usd', sa.BigInteger(), server_default=sa.text('0'), nullable=False),
    sa.Column('branch_reserved_micro_usd', sa.BigInteger(), server_default=sa.text('0'), nullable=False),
    sa.Column('deleted_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('draft', 'open_pr', 'merged', 'archived')", name=op.f('ck_branches_status_valid')),
    sa.CheckConstraint("visibility IN ('private', 'team')", name=op.f('ck_branches_visibility_valid')),
    sa.ForeignKeyConstraint(['assigned_to_user_id'], ['users.id'], name=op.f('fk_branches_assigned_to_user_id_users')),
    sa.ForeignKeyConstraint(['owner_id'], ['users.id'], name=op.f('fk_branches_owner_id_users')),
    sa.ForeignKeyConstraint(['parent_branch_id'], ['branches.id'], name=op.f('fk_branches_parent_branch_id_branches')),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_branches_workspace_id_workspaces')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_branches'))
    )
    op.create_index(op.f('ix_branches_workspace_id_created_at_id'), 'branches', ['workspace_id', 'created_at', 'id'], unique=False)
    op.create_table('demo_usage_daily',
    sa.Column('workspace_id', sa.UUID(), nullable=False),
    sa.Column('usage_date', sa.Date(), nullable=False),
    sa.Column('turn_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_demo_usage_daily_workspace_id_workspaces')),
    sa.PrimaryKeyConstraint('workspace_id', 'usage_date', name=op.f('pk_demo_usage_daily'))
    )
    op.create_table('idempotency_keys',
    sa.Column('key', sa.String(length=300), nullable=False),
    sa.Column('workspace_id', sa.UUID(), nullable=False),
    sa.Column('endpoint', sa.String(length=200), nullable=False),
    sa.Column('request_hash', sa.String(length=64), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('response_code', sa.Integer(), nullable=True),
    sa.Column('response_body', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("status IN ('in_progress', 'completed')", name=op.f('ck_idempotency_keys_status_valid')),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_idempotency_keys_workspace_id_workspaces')),
    sa.PrimaryKeyConstraint('key', name=op.f('pk_idempotency_keys'))
    )
    op.create_index(op.f('ix_idempotency_keys_expires_at'), 'idempotency_keys', ['expires_at'], unique=False)
    op.create_table('workspace_members',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('workspace_id', sa.UUID(), nullable=False),
    sa.Column('user_id', sa.UUID(), nullable=False),
    sa.Column('role', sa.String(length=16), nullable=False),
    sa.Column('member_monthly_cap_micro_usd', sa.BigInteger(), nullable=True),
    sa.Column('member_period_used_micro_usd', sa.BigInteger(), server_default=sa.text('0'), nullable=False),
    sa.Column('member_period_reserved_micro_usd', sa.BigInteger(), server_default=sa.text('0'), nullable=False),
    sa.Column('status', sa.String(length=16), server_default='active', nullable=False),
    sa.Column('joined_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("role IN ('owner', 'admin', 'editor', 'viewer')", name=op.f('ck_workspace_members_role_valid')),
    sa.CheckConstraint("status IN ('active', 'removed')", name=op.f('ck_workspace_members_status_valid')),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_workspace_members_user_id_users')),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_workspace_members_workspace_id_workspaces')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_workspace_members')),
    sa.UniqueConstraint('workspace_id', 'user_id', name=op.f('uq_workspace_members_workspace_id_user_id'))
    )
    op.create_index(op.f('ix_workspace_members_user_id'), 'workspace_members', ['user_id'], unique=False)
    op.create_table('workspace_subscriptions',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('workspace_id', sa.UUID(), nullable=False),
    sa.Column('plan_code', sa.String(length=64), nullable=False),
    sa.Column('status', sa.String(length=16), server_default='active', nullable=False),
    sa.Column('period_start', sa.DateTime(timezone=True), nullable=False),
    sa.Column('period_end', sa.DateTime(timezone=True), nullable=False),
    sa.Column('max_seats', sa.Integer(), nullable=False),
    sa.Column('max_active_branches', sa.Integer(), nullable=False),
    sa.Column('pool_micro_usd', sa.BigInteger(), nullable=False),
    sa.Column('used_micro_usd', sa.BigInteger(), server_default=sa.text('0'), nullable=False),
    sa.Column('reserved_micro_usd', sa.BigInteger(), server_default=sa.text('0'), nullable=False),
    sa.Column('provider_customer_id', sa.String(length=255), nullable=True),
    sa.Column('provider_sub_id', sa.String(length=255), nullable=True),
    sa.Column('version', sa.Integer(), server_default=sa.text('1'), nullable=False),
    sa.CheckConstraint("status IN ('active', 'past_due', 'canceled')", name=op.f('ck_workspace_subscriptions_status_valid')),
    sa.CheckConstraint('used_micro_usd >= 0 AND reserved_micro_usd >= 0 AND used_micro_usd + reserved_micro_usd <= pool_micro_usd', name=op.f('ck_workspace_subscriptions_pool_never_negative')),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_workspace_subscriptions_workspace_id_workspaces')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_workspace_subscriptions')),
    sa.UniqueConstraint('workspace_id', name=op.f('uq_workspace_subscriptions_workspace_id'))
    )
    op.create_table('merge_requests',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('workspace_id', sa.UUID(), nullable=False),
    sa.Column('source_branch_id', sa.UUID(), nullable=False),
    sa.Column('target_branch_id', sa.UUID(), nullable=False),
    sa.Column('target_base_ver', sa.Integer(), nullable=False),
    sa.Column('previous_target_head_id', sa.Uuid(), nullable=True),
    sa.Column('mode', sa.String(length=16), nullable=False),
    sa.Column('selected_msg_ids', postgresql.ARRAY(sa.UUID()), server_default=sa.text("'{}'::uuid[]"), nullable=False),
    sa.Column('squash_summary', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('conflict_report', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('status', sa.String(length=16), server_default='analyzing', nullable=False),
    sa.Column('merged_version', sa.Integer(), nullable=True),
    sa.Column('reverted_version', sa.Integer(), nullable=True),
    sa.Column('author_id', sa.UUID(), nullable=False),
    sa.Column('reviewer_id', sa.UUID(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('merged_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("mode IN ('squash', 'cherry_pick')", name=op.f('ck_merge_requests_mode_valid')),
    sa.CheckConstraint("status IN ('analyzing', 'ready', 'conflicted', 'merged', 'rejected', 'reverted')", name=op.f('ck_merge_requests_status_valid')),
    sa.ForeignKeyConstraint(['author_id'], ['users.id'], name=op.f('fk_merge_requests_author_id_users')),
    sa.ForeignKeyConstraint(['reviewer_id'], ['users.id'], name=op.f('fk_merge_requests_reviewer_id_users')),
    sa.ForeignKeyConstraint(['source_branch_id'], ['branches.id'], name=op.f('fk_merge_requests_source_branch_id_branches')),
    sa.ForeignKeyConstraint(['target_branch_id'], ['branches.id'], name=op.f('fk_merge_requests_target_branch_id_branches')),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_merge_requests_workspace_id_workspaces')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_merge_requests'))
    )
    op.create_index(op.f('ix_merge_requests_target_branch_id_merged_version'), 'merge_requests', ['target_branch_id', 'merged_version'], unique=False)
    op.create_index(op.f('ix_merge_requests_workspace_id_created_at_id'), 'merge_requests', ['workspace_id', 'created_at', 'id'], unique=False)
    op.create_index('uq_merge_requests_open_source', 'merge_requests', ['source_branch_id'], unique=True, postgresql_where=sa.text("status IN ('analyzing', 'ready', 'conflicted')"))
    op.create_table('messages',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('workspace_id', sa.UUID(), nullable=False),
    sa.Column('branch_id', sa.UUID(), nullable=False),
    sa.Column('parent_message_id', sa.UUID(), nullable=True),
    sa.Column('origin_message_id', sa.Uuid(), nullable=True),
    sa.Column('role', sa.String(length=16), nullable=False),
    sa.Column('author_id', sa.UUID(), nullable=True),
    sa.Column('content', sa.Text(), nullable=False),
    sa.Column('token_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('metadata', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("role IN ('system', 'user', 'assistant', 'squash_commit', 'rebase_sync', 'compaction')", name=op.f('ck_messages_role_valid')),
    sa.CheckConstraint('parent_message_id IS DISTINCT FROM id', name=op.f('ck_messages_parent_not_self')),
    sa.ForeignKeyConstraint(['author_id'], ['users.id'], name=op.f('fk_messages_author_id_users')),
    sa.ForeignKeyConstraint(['branch_id'], ['branches.id'], name=op.f('fk_messages_branch_id_branches')),
    sa.ForeignKeyConstraint(['parent_message_id'], ['messages.id'], name=op.f('fk_messages_parent_message_id_messages')),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_messages_workspace_id_workspaces')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_messages'))
    )
    op.create_index(op.f('ix_messages_branch_id_created_at'), 'messages', ['branch_id', 'created_at'], unique=False)
    op.create_index(op.f('ix_messages_parent_message_id'), 'messages', ['parent_message_id'], unique=False)
    op.create_index(op.f('ix_messages_workspace_id_created_at'), 'messages', ['workspace_id', 'created_at'], unique=False)
    op.create_table('credit_ledger',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('workspace_id', sa.UUID(), nullable=False),
    sa.Column('user_id', sa.UUID(), nullable=True),
    sa.Column('branch_id', sa.UUID(), nullable=True),
    sa.Column('message_id', sa.UUID(), nullable=True),
    sa.Column('idempotency_key', sa.String(length=300), nullable=False),
    sa.Column('entry_type', sa.String(length=16), nullable=False),
    sa.Column('amount_micro_usd', sa.BigInteger(), nullable=False),
    sa.Column('token_breakdown', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("entry_type IN ('grant', 'topup', 'reserve', 'settle', 'release', 'period_reset')", name=op.f('ck_credit_ledger_entry_type_valid')),
    sa.ForeignKeyConstraint(['branch_id'], ['branches.id'], name=op.f('fk_credit_ledger_branch_id_branches')),
    sa.ForeignKeyConstraint(['message_id'], ['messages.id'], name=op.f('fk_credit_ledger_message_id_messages')),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_credit_ledger_user_id_users')),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_credit_ledger_workspace_id_workspaces')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_credit_ledger')),
    sa.UniqueConstraint('idempotency_key', name=op.f('uq_credit_ledger_idempotency_key'))
    )
    op.create_index('ix_credit_ledger_reserves', 'credit_ledger', ['created_at'], unique=False, postgresql_where=sa.text("entry_type = 'reserve'"))
    op.create_index(op.f('ix_credit_ledger_workspace_id_created_at'), 'credit_ledger', ['workspace_id', 'created_at'], unique=False)
    op.create_table('decisions',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('workspace_id', sa.UUID(), nullable=False),
    sa.Column('source_branch_id', sa.UUID(), nullable=False),
    sa.Column('source_message_id', sa.UUID(), nullable=True),
    sa.Column('merge_request_id', sa.UUID(), nullable=True),
    sa.Column('topic_key', sa.Text(), nullable=False),
    sa.Column('statement', sa.Text(), nullable=False),
    sa.Column('status', sa.String(length=16), server_default='active', nullable=False),
    sa.Column('superseded_by_id', sa.UUID(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('active', 'superseded')", name=op.f('ck_decisions_status_valid')),
    sa.ForeignKeyConstraint(['merge_request_id'], ['merge_requests.id'], name=op.f('fk_decisions_merge_request_id_merge_requests')),
    sa.ForeignKeyConstraint(['source_branch_id'], ['branches.id'], name=op.f('fk_decisions_source_branch_id_branches')),
    sa.ForeignKeyConstraint(['source_message_id'], ['messages.id'], name=op.f('fk_decisions_source_message_id_messages')),
    sa.ForeignKeyConstraint(['superseded_by_id'], ['decisions.id'], name=op.f('fk_decisions_superseded_by_id_decisions')),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_decisions_workspace_id_workspaces')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_decisions'))
    )
    op.create_index(op.f('ix_decisions_workspace_id_created_at_id'), 'decisions', ['workspace_id', 'created_at', 'id'], unique=False)
    op.create_index(op.f('ix_decisions_workspace_id_status_topic_key'), 'decisions', ['workspace_id', 'status', 'topic_key'], unique=False)

    # Circular FK workspaces.main_branch_id -> branches.id: added last, once both tables exist.
    # Nullable + DEFERRABLE INITIALLY DEFERRED lets one transaction insert the pair in any order.
    op.create_foreign_key(
        'fk_workspaces_main_branch_id_branches', 'workspaces', 'branches',
        ['main_branch_id'], ['id'], deferrable=True, initially='DEFERRED',
    )

    # OPTIONAL, not enabled in the MVP: semantic decision filtering with pgvector, for workspaces with
    # more than 50 active decisions. Add it as a new revision (the image must ship the extension,
    # e.g. pgvector/pgvector:pg16; on Azure, allow-list VECTOR in the azure.extensions parameter):
    #
    #   op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    #   op.execute("ALTER TABLE decisions ADD COLUMN embedding vector(768)")
    #   op.execute("CREATE INDEX ix_decisions_embedding ON decisions "
    #              "USING hnsw (embedding vector_cosine_ops) WHERE status = 'active'")


def downgrade() -> None:
    op.drop_constraint('fk_workspaces_main_branch_id_branches', 'workspaces', type_='foreignkey')
    op.drop_index(op.f('ix_decisions_workspace_id_status_topic_key'), table_name='decisions')
    op.drop_index(op.f('ix_decisions_workspace_id_created_at_id'), table_name='decisions')
    op.drop_table('decisions')
    op.drop_index(op.f('ix_credit_ledger_workspace_id_created_at'), table_name='credit_ledger')
    op.drop_index('ix_credit_ledger_reserves', table_name='credit_ledger', postgresql_where=sa.text("entry_type = 'reserve'"))
    op.drop_table('credit_ledger')
    op.drop_index(op.f('ix_messages_workspace_id_created_at'), table_name='messages')
    op.drop_index(op.f('ix_messages_parent_message_id'), table_name='messages')
    op.drop_index(op.f('ix_messages_branch_id_created_at'), table_name='messages')
    op.drop_table('messages')
    op.drop_index('uq_merge_requests_open_source', table_name='merge_requests', postgresql_where=sa.text("status IN ('analyzing', 'ready', 'conflicted')"))
    op.drop_index(op.f('ix_merge_requests_workspace_id_created_at_id'), table_name='merge_requests')
    op.drop_index(op.f('ix_merge_requests_target_branch_id_merged_version'), table_name='merge_requests')
    op.drop_table('merge_requests')
    op.drop_table('workspace_subscriptions')
    op.drop_index(op.f('ix_workspace_members_user_id'), table_name='workspace_members')
    op.drop_table('workspace_members')
    op.drop_index(op.f('ix_idempotency_keys_expires_at'), table_name='idempotency_keys')
    op.drop_table('idempotency_keys')
    op.drop_table('demo_usage_daily')
    op.drop_index(op.f('ix_branches_workspace_id_created_at_id'), table_name='branches')
    op.drop_table('branches')
    op.drop_index(op.f('ix_audit_events_workspace_id_created_at_id'), table_name='audit_events')
    op.drop_table('audit_events')
    op.drop_index('uq_api_keys_active_workspace', table_name='api_keys', postgresql_where=sa.text("is_active AND scope = 'workspace'"))
    op.drop_index('uq_api_keys_active_user', table_name='api_keys', postgresql_where=sa.text("is_active AND scope = 'user'"))
    op.drop_table('api_keys')
    op.drop_table('workspaces')
    op.drop_table('users')
