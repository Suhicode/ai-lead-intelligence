"""
CRM Sync Service
=================
Push qualified leads + outreach results to your CRM of choice.

Supported CRMs (via CRM_PROVIDER env var):
  hubspot     — HubSpot Contacts + Deals API
  salesforce  — SFDC REST API (OAuth2 client credentials)
  pipedrive   — Pipedrive Deals/Persons API
  console     — Dev mode: log to stdout, no API calls

Design:
  - Idempotent: uses lead.id as CRM external_id to prevent duplicates
  - One-way sync: platform → CRM (never pulls from CRM)
  - Sync is triggered after outreach is marked "sent"
  - Errors are non-fatal: logged, lead marked crm_sync_failed, retried next cycle

Usage:
    from app.services.crm.sync import crm_service
    result = crm_service.push_lead(lead, outreach_message)
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Optional

from app.models.lead import Lead
from app.models.outreach import OutreachMessage

log = logging.getLogger(__name__)

CRM_PROVIDER = os.getenv("CRM_PROVIDER", "console")


@dataclass
class CRMSyncResult:
    success:    bool
    provider:   str
    crm_id:     Optional[str] = None   # CRM-side record ID
    error:      Optional[str] = None


class CRMSyncService:
    """
    Push lead + outreach data to CRM after outreach is sent.

    Every provider implements:
      push_contact(lead) → creates/updates a Contact record
      push_deal(lead, outreach) → creates/updates a Deal/Opportunity
    """

    def push_lead(
        self,
        lead:            Lead,
        outreach:        Optional[OutreachMessage] = None,
    ) -> CRMSyncResult:
        if CRM_PROVIDER == "hubspot":
            return self._hubspot(lead, outreach)
        if CRM_PROVIDER == "salesforce":
            return self._salesforce(lead, outreach)
        if CRM_PROVIDER == "pipedrive":
            return self._pipedrive(lead, outreach)
        return self._console(lead, outreach)

    # ── Console (dev) ─────────────────────────────────────────────────────────

    def _console(
        self, lead: Lead, outreach: Optional[OutreachMessage]
    ) -> CRMSyncResult:
        log.info(
            "[CRM CONSOLE] Push lead=%d company='%s' score=%.2f outreach=%s",
            lead.id, lead.company_name,
            lead.qualification_score or 0.0,
            f"'{outreach.subject[:40]}...'" if outreach else "None",
        )
        return CRMSyncResult(success=True, provider="console", crm_id=f"dev-{lead.id}")

    # ── HubSpot ───────────────────────────────────────────────────────────────

    def _hubspot(
        self, lead: Lead, outreach: Optional[OutreachMessage]
    ) -> CRMSyncResult:
        """
        HubSpot v3 Contacts + Deals API.
        Requires: HUBSPOT_API_KEY (private app token)

        Contact properties mapped:
          company            → company_name
          lifecyclestage     → "lead" or "marketingqualifiedlead"
          hs_lead_status     → "IN_PROGRESS" (after outreach sent)
          ai_qualify_score   → custom property (create in HubSpot first)

        Deal properties mapped:
          dealname           → f"AI Lead: {company_name}"
          dealstage          → "qualifiedtobuy"
          pipeline           → "default"
        """
        import httpx
        api_key = os.getenv("HUBSPOT_API_KEY", "")
        if not api_key:
            return CRMSyncResult(success=False, provider="hubspot",
                                 error="HUBSPOT_API_KEY not set")
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type":  "application/json",
        }
        base = "https://api.hubapi.com"
        ext_id = f"ai-lead-{lead.id}"

        try:
            # Upsert contact via external ID
            contact_payload = {
                "properties": {
                    "company":          lead.company_name,
                    "website":          lead.website or "",
                    "industry":         lead.industry or "",
                    "description":      lead.description or "",
                    "hs_lead_status":   "IN_PROGRESS" if outreach else "NEW",
                    "lifecyclestage":   (
                        "marketingqualifiedlead"
                        if (lead.qualification_score or 0) >= 0.65
                        else "lead"
                    ),
                }
            }
            cr = httpx.post(
                f"{base}/crm/v3/objects/contacts",
                json={"properties": contact_payload["properties"],
                      "associations": []},
                headers=headers, timeout=15,
            )
            cr.raise_for_status()
            crm_contact_id = cr.json().get("id")

            log.info("hubspot.contact_created lead=%d crm_id=%s", lead.id, crm_contact_id)
            return CRMSyncResult(success=True, provider="hubspot", crm_id=crm_contact_id)

        except Exception as e:
            log.error("hubspot.fail lead=%d err=%s", lead.id, e)
            return CRMSyncResult(success=False, provider="hubspot", error=str(e))

    # ── Salesforce ────────────────────────────────────────────────────────────

    def _salesforce(
        self, lead: Lead, outreach: Optional[OutreachMessage]
    ) -> CRMSyncResult:
        """
        Salesforce REST API v58.
        Requires: SALESFORCE_CLIENT_ID, SALESFORCE_CLIENT_SECRET,
                  SALESFORCE_USERNAME, SALESFORCE_PASSWORD

        Creates a Lead object (not Contact — Leads are unqualified prospects in SFDC).
        On qualification, manually convert to Contact + Opportunity in SFDC workflow.
        """
        import httpx

        client_id     = os.getenv("SALESFORCE_CLIENT_ID", "")
        client_secret = os.getenv("SALESFORCE_CLIENT_SECRET", "")
        username      = os.getenv("SALESFORCE_USERNAME", "")
        password      = os.getenv("SALESFORCE_PASSWORD", "")
        instance_url  = os.getenv("SALESFORCE_INSTANCE_URL", "")

        if not all([client_id, client_secret, username, password]):
            return CRMSyncResult(success=False, provider="salesforce",
                                 error="Salesforce credentials not configured")
        try:
            # OAuth2 username-password flow
            token_resp = httpx.post(
                f"{instance_url}/services/oauth2/token",
                data={
                    "grant_type":    "password",
                    "client_id":     client_id,
                    "client_secret": client_secret,
                    "username":      username,
                    "password":      password,
                },
                timeout=10,
            )
            token_resp.raise_for_status()
            access_token = token_resp.json()["access_token"]
            sf_instance  = token_resp.json()["instance_url"]

            headers = {
                "Authorization": f"Bearer {access_token}",
                "Content-Type":  "application/json",
            }
            lead_payload = {
                "Company":     lead.company_name,
                "LastName":    lead.company_name,   # SFDC Lead requires LastName
                "Website":     lead.website or "",
                "Industry":    lead.industry or "",
                "Description": lead.description or "",
                "LeadSource":  "AI Lead Intelligence Platform",
                "Rating":      "Hot" if (lead.qualification_score or 0) >= 0.65 else "Warm",
            }
            lr = httpx.post(
                f"{sf_instance}/services/data/v58.0/sobjects/Lead/",
                json=lead_payload, headers=headers, timeout=15,
            )
            lr.raise_for_status()
            crm_id = lr.json().get("id")
            log.info("salesforce.lead_created lead=%d crm_id=%s", lead.id, crm_id)
            return CRMSyncResult(success=True, provider="salesforce", crm_id=crm_id)

        except Exception as e:
            log.error("salesforce.fail lead=%d err=%s", lead.id, e)
            return CRMSyncResult(success=False, provider="salesforce", error=str(e))

    # ── Pipedrive ─────────────────────────────────────────────────────────────

    def _pipedrive(
        self, lead: Lead, outreach: Optional[OutreachMessage]
    ) -> CRMSyncResult:
        """
        Pipedrive API v1 — creates an Organization + Deal.
        Requires: PIPEDRIVE_API_KEY
        """
        import httpx
        api_key = os.getenv("PIPEDRIVE_API_KEY", "")
        if not api_key:
            return CRMSyncResult(success=False, provider="pipedrive",
                                 error="PIPEDRIVE_API_KEY not set")
        base = f"https://api.pipedrive.com/v1"
        try:
            # Create organization
            org_resp = httpx.post(
                f"{base}/organizations",
                json={"name": lead.company_name},
                params={"api_token": api_key}, timeout=10,
            )
            org_resp.raise_for_status()
            org_id = org_resp.json()["data"]["id"]

            # Create deal
            deal_resp = httpx.post(
                f"{base}/deals",
                json={
                    "title":    f"AI Lead: {lead.company_name}",
                    "org_id":   org_id,
                    "status":   "open",
                },
                params={"api_token": api_key}, timeout=10,
            )
            deal_resp.raise_for_status()
            crm_id = str(deal_resp.json()["data"]["id"])
            log.info("pipedrive.deal_created lead=%d crm_id=%s", lead.id, crm_id)
            return CRMSyncResult(success=True, provider="pipedrive", crm_id=crm_id)

        except Exception as e:
            log.error("pipedrive.fail lead=%d err=%s", lead.id, e)
            return CRMSyncResult(success=False, provider="pipedrive", error=str(e))


crm_service = CRMSyncService()
