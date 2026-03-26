"""
Decision Maker Ranking Service
================================
Identifies and ranks decision makers from LinkedIn profile results.

Ranking Algorithm:
  Priority 1: Founder / Co-Founder  (they decide everything at startups)
  Priority 2: CTO / CEO / CPO       (C-suite technical buyers)
  Priority 3: VP Engineering/Product (senior ICs who control budgets)
  Priority 4: Head of Engineering    (large company gate-keepers)
  Priority 5: Technical Manager      (day-to-day decision authority)
  Priority 6: Principal/Staff Eng    (technical champions, influencers)
  Priority 99: Any other role

Tiebreaker:
  When two profiles have the same rank:
    → Higher engagement_score wins (more active on LinkedIn = more reachable)
    → Higher years_at_company wins (more established, less likely to bounce)

The primary decision maker (DM) is the one with the LOWEST rank number.
All recognized DMs are stored; the primary is flagged with is_primary_dm=True.

Usage:
    ranker = DecisionMakerRanker()
    ranked = ranker.rank(profiles)
    primary = ranker.get_primary(profiles)
"""
import logging
from typing import Optional

from app.services.linkedin.linkedin_mcp import LinkedInProfile
from app.models.linkedin_profile import rank_role, LinkedInProfile as DBLinkedInProfile
from sqlalchemy.orm import Session

log = logging.getLogger(__name__)

# Roles we recognise as decision makers (rank < 99)
DM_RANK_THRESHOLD = 7


class DecisionMakerRanker:
    """
    Takes a list of LinkedInProfile objects and:
      1. Computes rank for each profile
      2. Sorts by rank (ascending), then engagement (descending)
      3. Identifies the single primary DM
      4. Optionally persists all profiles to the DB
    """

    def rank(
        self,
        profiles: list[LinkedInProfile],
    ) -> list[LinkedInProfile]:
        """
        Return profiles sorted by decision-maker priority.
        Profiles with rank > DM_RANK_THRESHOLD are moved to the end.
        """
        def sort_key(p: LinkedInProfile):
            r = rank_role(p.job_title)
            # Lower rank = higher priority
            # Tiebreaker 1: higher engagement_score = better (negate for ascending sort)
            # Tiebreaker 2: higher years_at_company = preferred (negate)
            return (
                r,
                -(p.engagement_score or 0),
                -(p.years_at_company or 0),
            )

        sorted_profiles = sorted(profiles, key=sort_key)
        log.info(
            "dm_ranker.ranked count=%d top=%s rank=%d",
            len(sorted_profiles),
            sorted_profiles[0].job_title if sorted_profiles else "none",
            rank_role(sorted_profiles[0].job_title) if sorted_profiles else 99,
        )
        return sorted_profiles

    def get_primary(
        self,
        profiles: list[LinkedInProfile],
    ) -> Optional[LinkedInProfile]:
        """
        Return the single highest-priority decision maker.
        Returns None if no profiles are provided.
        """
        if not profiles:
            return None
        ranked = self.rank(profiles)
        primary = ranked[0]
        log.info(
            "dm_ranker.primary name='%s' title='%s' rank=%d",
            primary.full_name, primary.job_title, rank_role(primary.job_title)
        )
        return primary

    def persist_to_db(
        self,
        profiles:  list[LinkedInProfile],
        lead_id:   int,
        tenant_id: int,
        db:        Session,
    ) -> list[DBLinkedInProfile]:
        """
        Persist all ranked profiles to the linkedin_profiles table.

        Idempotent: if a profile with the same LinkedIn URL already exists
        for this lead, it is updated rather than duplicated.

        Returns the list of persisted LinkedInProfile ORM objects.
        """
        ranked = self.rank(profiles)
        persisted = []

        for idx, profile in enumerate(ranked):
            dm_rank     = rank_role(profile.job_title)
            is_primary  = (idx == 0)

            # Upsert: check if profile URL already exists for this lead
            existing = None
            if profile.linkedin_url:
                existing = db.query(LinkedInProfile).filter(
                    LinkedInProfile.lead_id      == lead_id,
                    LinkedInProfile.linkedin_url == profile.linkedin_url,
                ).first()

            if existing:
                # Update existing record
                existing.full_name        = profile.full_name
                existing.job_title        = profile.job_title
                existing.location         = profile.location
                existing.company_name     = profile.company_name
                existing.years_at_company = profile.years_at_company
                existing.recent_posts     = profile.recent_posts
                existing.post_topics      = profile.post_topics
                existing.engagement_score = profile.engagement_score
                existing.dm_rank          = dm_rank
                existing.is_primary_dm    = is_primary
                existing.raw_profile_data = profile.raw
                persisted.append(existing)
                log.debug("dm_ranker.upsert_update url=%s", profile.linkedin_url)
            else:
                # Insert new profile
                orm_obj = LinkedInProfile(
                    tenant_id        = tenant_id,
                    lead_id          = lead_id,
                    full_name        = profile.full_name,
                    job_title        = profile.job_title,
                    linkedin_url     = profile.linkedin_url,
                    location         = profile.location,
                    company_name     = profile.company_name,
                    years_at_company = profile.years_at_company,
                    recent_posts     = profile.recent_posts,
                    post_topics      = profile.post_topics,
                    engagement_score = profile.engagement_score,
                    dm_rank          = dm_rank,
                    is_primary_dm    = is_primary,
                    raw_profile_data = profile.raw,
                )
                db.add(orm_obj)
                persisted.append(orm_obj)
                log.debug("dm_ranker.upsert_insert name='%s'", profile.full_name)

        try:
            db.commit()
            log.info(
                "dm_ranker.persisted lead_id=%d count=%d",
                lead_id, len(persisted)
            )
        except Exception as e:
            db.rollback()
            log.error("dm_ranker.persist_fail lead_id=%d err=%s", lead_id, e)

        return persisted


# Module-level singleton
decision_maker_ranker = DecisionMakerRanker()
