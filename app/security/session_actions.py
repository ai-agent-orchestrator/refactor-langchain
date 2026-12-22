"""Request context check: the response must belong to the request that started it."""
from app.security.context import Envelope, RequestContext, fingerprint
from app.security.decisions import ActionDecision, SecurityError


class ContextActions:
    def validate_request_context(self, source: Envelope, *, expected: RequestContext) -> ActionDecision:
        context = source.context
        if (not isinstance(expected, RequestContext) or context != expected
                or not all((context.trace_id, context.session_id, context.snapshot,
                            context.profile, context.policy_version))
                or fingerprint(source.text) != source.digest):
            raise SecurityError("REQUEST_CONTEXT_MISMATCH", 500)
        return ActionDecision()

    def registry(self):
        return {"validate_request_context": self.validate_request_context}
