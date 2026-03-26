from sqlalchemy import Column, Integer, String, Text, ForeignKey, DateTime
from sqlalchemy.orm import relationship
from datetime import datetime
from .base import Base

class ScrapeResult(Base):
    __tablename__ = "scrape_results"

    id = Column(Integer, primary_key=True, index=True)
    lead_id = Column(Integer, ForeignKey("leads.id"), nullable=False)

    url = Column(String(500), nullable=False)
    raw_html = Column(Text, nullable=True)
    extracted_text = Column(Text, nullable=True)
    page_title = Column(String(500), nullable=True)
    meta_description = Column(Text, nullable=True)

    status = Column(String(50), default="pending")  # pending, success, failed
    error_message = Column(Text, nullable=True)
    scraped_at = Column(DateTime, default=datetime.utcnow)

    lead = relationship("Lead", back_populates="scrape_results")
