import logging
from sqlalchemy.orm import Session
from app.models.conversation import LeadConversation
from app.services.llm_client import call_llm

logger = logging.getLogger(__name__)

class MemorySummarizer:
    @staticmethod
    def condense_history(db: Session, lead_id: int, tenant_id: int, max_raw_messages: int = 3) -> str:
        """
        Retrieves lead conversation history. If there are more than `max_raw_messages`,
        it summarizes the older ones to save context window tokens, while keeping the
        most recent ones raw for exact contextual replies.
        """
        conversations = db.query(LeadConversation).filter(
            LeadConversation.lead_id == lead_id,
            LeadConversation.tenant_id == tenant_id
        ).order_by(LeadConversation.created_at.asc()).all()
        
        if not conversations:
            return ""
            
        recent_messages = conversations[-max_raw_messages:]
        older_messages = conversations[:-max_raw_messages]
        
        summary = ""
        if older_messages:
            # We need to summarize
            older_text = "\n".join([f"[{msg.created_at}] {msg.actor_type}: {msg.content}" for msg in older_messages])
            
            prompt = f"""
            Summarize the following previous interactions with a lead. 
            Focus on objections, agreements, context, and the current state of the relationship.
            Keep it under 3-4 bullet points.
            
            RAW HISTORY:
            {older_text}
            """
            
            try:
                summary = call_llm(
                    prompt=prompt,
                    system="You are an expert sales assistant summarizing CRM histories.",
                    max_tokens=200,
                    agent_name="memory_summarizer",
                    tenant_id=tenant_id,
                    lead_id=lead_id,
                    db=db
                )
                summary = f"SUMMARY OF PAST INTERACTIONS:\n{summary}\n\n"
            except Exception as e:
                logger.warning(f"Memory summarization failed for lead {lead_id}: {e}")
                summary = "Failed to summarize older history.\n"
                
        recent_text = "RECENT EXACT MESSAGES:\n"
        for msg in recent_messages:
            recent_text += f"[{msg.created_at.strftime('%Y-%m-%d %H:%M')}] {msg.actor_type} ({msg.channel}):\n{msg.content}\n\n"
            
        return summary + recent_text
