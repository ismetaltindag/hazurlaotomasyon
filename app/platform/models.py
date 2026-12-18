"""Control metadata only; independent SQLAlchemy metadata and migrations."""
from sqlalchemy import Boolean, ForeignKey, Integer, String, Text, LargeBinary
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Operator(Base):
    __tablename__ = "platform_operators"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    password_hash: Mapped[str] = mapped_column(String(256))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    failed_attempts: Mapped[int] = mapped_column(default=0)
    locked_until: Mapped[int] = mapped_column(default=0)


class OperatorSession(Base):
    __tablename__ = "platform_sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    operator_id: Mapped[int] = mapped_column(ForeignKey("platform_operators.id"))
    csrf: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[int] = mapped_column(Integer)


class Plan(Base):
    __tablename__ = "platform_plans"
    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    description: Mapped[str] = mapped_column(String(400), default="")
    monthly_price: Mapped[int] = mapped_column(default=0)  # kuruş; not collected revenue


class Business(Base):
    __tablename__ = "platform_businesses"
    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(48), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    owner_name: Mapped[str] = mapped_column(String(128))
    owner_email: Mapped[str] = mapped_column(String(254))
    plan_code: Mapped[str] = mapped_column(ForeignKey("platform_plans.code"))
    status: Mapped[str] = mapped_column(String(16), default="trial")
    subscription_end: Mapped[str] = mapped_column(String(10))  # inclusive UTC calendar day
    panel_url: Mapped[str | None] = mapped_column(String(255), unique=True)
    integration_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    database_identity: Mapped[str | None] = mapped_column(String(64), unique=True)
    last_seen: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[int] = mapped_column(Integer)
    version: Mapped[int] = mapped_column(default=1)


class Invitation(Base):
    __tablename__ = "platform_invitations"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("platform_businesses.id"))
    expires_at: Mapped[int] = mapped_column(Integer)
    used_at: Mapped[int | None] = mapped_column(Integer)


class Audit(Base):
    __tablename__ = "platform_audit"
    id: Mapped[int] = mapped_column(primary_key=True)
    actor: Mapped[str] = mapped_column(String(254))
    action: Mapped[str] = mapped_column(String(64))
    business_id: Mapped[int | None] = mapped_column(ForeignKey("platform_businesses.id"))
    detail: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[int] = mapped_column(Integer)


class BusinessProfile(Base):
    __tablename__ = "platform_business_profiles"
    business_id: Mapped[int] = mapped_column(ForeignKey("platform_businesses.id"), primary_key=True)
    settings_json: Mapped[str] = mapped_column(Text, default="{}")
    logo: Mapped[bytes | None] = mapped_column(LargeBinary)
    logo_version: Mapped[int] = mapped_column(default=0)
    revision: Mapped[int] = mapped_column(default=1)


class PlanPolicy(Base):
    __tablename__ = "platform_plan_policies"
    plan_code: Mapped[str] = mapped_column(ForeignKey("platform_plans.code"), primary_key=True)
    settings_json: Mapped[str] = mapped_column(Text, default="{}")


class TenantSnapshot(Base):
    __tablename__ = "platform_tenant_snapshots"
    business_id: Mapped[int] = mapped_column(ForeignKey("platform_businesses.id"), primary_key=True)
    payload: Mapped[str] = mapped_column(Text, default="{}")
    received_at: Mapped[int] = mapped_column(Integer)
    backup_json: Mapped[str | None] = mapped_column(Text)


class TenantCommand(Base):
    __tablename__ = "platform_tenant_commands"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("platform_businesses.id"), index=True)
    actor: Mapped[str] = mapped_column(String(254))
    payload: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    result: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(Integer)
    expires_at: Mapped[int] = mapped_column(Integer)


class SupportEntry(Base):
    __tablename__ = "platform_support_entries"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("platform_businesses.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # note, ticket, announcement
    title: Mapped[str] = mapped_column(String(160))
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="open")
    actor: Mapped[str] = mapped_column(String(254))
    created_at: Mapped[int] = mapped_column(Integer)


class SupportGrant(Base):
    __tablename__ = "platform_support_grants"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("platform_businesses.id"), index=True)
    operator_id: Mapped[int] = mapped_column(ForeignKey("platform_operators.id"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    session_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    reason: Mapped[str] = mapped_column(String(400))
    expires_at: Mapped[int] = mapped_column(Integer)
    used_at: Mapped[int | None] = mapped_column(Integer)
    revoked_at: Mapped[int | None] = mapped_column(Integer)
