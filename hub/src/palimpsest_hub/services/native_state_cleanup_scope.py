"""The cleanup arm gate checks a consumed, operation-bound permit, not a local request."""

CLEANUP_SCOPE = """
EXISTS (
    SELECT 1 FROM palimpsest_native_admin_receipts c
    WHERE c.installation_id=v_installation AND c.environment_id=p_environment
      AND c.action='claim-cleanup' AND c.receipt_id=p_operation
      AND c.receipt_digest=v_intent
      AND JSON_CONTAINS(JSON_EXTRACT(c.evidence_json,'$.scope'),JSON_OBJECT(
        'action',p_action,'binding_digest',p_binding,'provider_id',p_resource))
)
"""
