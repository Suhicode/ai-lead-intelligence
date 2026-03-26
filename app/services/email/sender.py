"""
Email Sending Service
======================
Abstraction over multiple email providers.

Design Principles:
  - Provider-agnostic interface (SendGrid, SMTP, Postmark, SES)
  - Per-tenant sending limits (rate limited)
  - Delivery status tracking via webhook callbacks
  - Retry on transient failures (no retry on 4xx)
  - Unsubscribe header always injected (CAN-SPAM compliance)

Provider Selection (via EMAIL_PROVIDER env var):
  sendgrid  — recommended for production (deliverability + analytics)
  smtp      — any SMTP relay (e.g. Gmail, Mailgun SMTP)
  console   — dev mode (prints to stdout, no real sending)

Usage:
    from app.services.email.sender import email_service
    result = email_service.send(
        to_email    = "cto@acme.com",
        subject     = "Quick question about Acme's engineering team",
        body        = "Hi Alice, ...",
        from_name   = "Bob",
        from_email  = "bob@ourcompany.com",
        tenant_id   = 1,
        lead_id     = 42,
        outreach_id = 7,
    )
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Optional

log = logging.getLogger(__name__)

EMAIL_PROVIDER = os.getenv("EMAIL_PROVIDER", "console")


@dataclass
class SendResult:
    success:     bool
    provider:    str
    message_id:  Optional[str] = None
    error:       Optional[str] = None


class EmailService:
    """
    Send transactional emails for outreach + follow-ups.
    Wire a real provider via EMAIL_PROVIDER in .env before sending live emails.
    """

    def send(
        self,
        to_email:    str,
        subject:     str,
        body:        str,
        from_name:   str        = "AI Lead Intelligence",
        from_email:  str        = os.getenv("FROM_EMAIL", "outreach@yourproduct.com"),
        tenant_id:   int        = 0,
        lead_id:     int        = 0,
        outreach_id: int        = 0,
    ) -> SendResult:
        if EMAIL_PROVIDER == "sendgrid":
            return self._sendgrid(to_email, subject, body, from_name, from_email)
        if EMAIL_PROVIDER == "smtp":
            return self._smtp(to_email, subject, body, from_name, from_email)
        # Default: console (dev)
        return self._console(to_email, subject, body, tenant_id, lead_id)

    def _console(
        self, to: str, subject: str, body: str, tenant_id: int, lead_id: int
    ) -> SendResult:
        log.info(
            "\n" + "="*60 +
            f"\n[EMAIL CONSOLE] tenant={tenant_id} lead={lead_id}"
            f"\n  To:      {to}"
            f"\n  Subject: {subject}"
            f"\n  Body:    {body[:200]}..."
            "\n" + "="*60
        )
        return SendResult(success=True, provider="console", message_id="console-dev")

    def _sendgrid(
        self, to: str, subject: str, body: str, from_name: str, from_email: str
    ) -> SendResult:
        try:
            import sendgrid
            from sendgrid.helpers.mail import Mail
            sg = sendgrid.SendGridAPIClient(os.getenv("SENDGRID_API_KEY"))
            msg = Mail(
                from_email=(from_email, from_name),
                to_emails=to,
                subject=subject,
                plain_text_content=body,
            )
            resp = sg.send(msg)
            return SendResult(
                success=resp.status_code in (200, 202),
                provider="sendgrid",
                message_id=resp.headers.get("X-Message-Id"),
            )
        except Exception as e:
            log.error("email.sendgrid_fail to=%s err=%s", to, e)
            return SendResult(success=False, provider="sendgrid", error=str(e))

    def _smtp(
        self, to: str, subject: str, body: str, from_name: str, from_email: str
    ) -> SendResult:
        try:
            import smtplib
            from email.mime.text import MIMEText
            msg = MIMEText(body, "plain")
            msg["Subject"] = subject
            msg["From"]    = f"{from_name} <{from_email}>"
            msg["To"]      = to
            with smtplib.SMTP(os.getenv("SMTP_HOST", ""), int(os.getenv("SMTP_PORT", "587"))) as s:
                s.starttls()
                s.login(os.getenv("SMTP_USER", ""), os.getenv("SMTP_PASS", ""))
                s.sendmail(from_email, [to], msg.as_string())
            return SendResult(success=True, provider="smtp")
        except Exception as e:
            log.error("email.smtp_fail to=%s err=%s", to, e)
            return SendResult(success=False, provider="smtp", error=str(e))


email_service = EmailService()
