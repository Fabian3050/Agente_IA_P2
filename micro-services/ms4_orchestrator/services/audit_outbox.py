"""Insert audit delivery intent in the same transaction as its business mutation."""
import uuid
from models import OutboxEvent

SYSTEM_ACTOR_ID = "00000000-0000-4000-8000-000000000001"

def enqueue_audit(db, *, user_id, action, item_id=None, proposal_id=None, field_proposal_id=None,
                  previous_value=None, new_value=None, rejection_reason=None):
    event_id = uuid.uuid4()
    actor = str(uuid.UUID(str(user_id)))
    db.add(OutboxEvent(event_id=event_id, event_type="AUDIT_LOG", status="Pendiente", payload={
        "event_id": str(event_id), "user_id": actor, "action": action,
        "proposal_id": str(proposal_id or item_id) if (proposal_id or item_id) else None,
        "field_proposal_id": str(field_proposal_id) if field_proposal_id else None,
        "previous_value": previous_value, "new_value": new_value,
        "rejection_reason": rejection_reason,
    }))
