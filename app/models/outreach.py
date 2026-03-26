from sqlalchemy import Column, Integer, Text, ForeignKey, DateTime, String
from sqlalchemy.orm import relationship
from datetime import datetime
from .base import Base


class OutreachMessage(Base):
    __tablename__ = "outreach_messages"

    id        = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"))
    lead_id   = Column(Integer, ForeignKey("leads.id"))

    subject = Column(Text, nullable=False)
    body    = Column(Text, nullable=False)
    tone    = Column(String(50), default="professional")  # professional, casual, technical
    status  = Column(String(50), default="draft")         # draft, approved, sent

    # ── Follow-up tracking ───────────────────────────────────────────────────
    # Position in the sequence: initial | followup_1 | followup_2
    message_type = Column(
        String(20),
        default="initial",
        nullable=False,
        index=True,
    )
    # Timestamp set when the message transitions to "sent"
    sent_at = Column(DateTime, nullable=True)

    # Self-referential FK: follow-ups point back to the original initial message.
    # Enables LLM context injection ("In my previous email I mentioned...")
    parent_message_id = Column(
        Integer,
        ForeignKey("outreach_messages.id"),
        nullable=True,
    )

    created_at = Column(DateTime, default=datetime.utcnow)

    # ── Relationships ────────────────────────────────────────────────────────
    tenant = relationship("Tenant")
    lead   = relationship("Lead", back_populates="outreach_messages")

    # Self-referential: parent is the initial message this follow-up belongs to.
    # remote_side must be a Column reference (not a string) to satisfy SQLAlchemy mapper.
    parent = relationship(
        "OutreachMessage",
        foreign_keys=[parent_message_id],
        back_populates="followups",
        remote_side="[OutreachMessage.id]",   # ← correct string form
    )

    # Children: follow-up messages sent after this initial message
    followups = relationship(
        "OutreachMessage",
        foreign_keys=[parent_message_id],
        back_populates="parent",
        lazy="dynamic",
    )
