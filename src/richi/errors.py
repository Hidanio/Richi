"""Application exceptions shared by the runtime and storage layers."""

class MemoryError(Exception):
    """An error reported as {"error": message, "code": code}; an error with
    more fields keeps the whole JSON payload in details, as the launcher's
    errors do."""
    code = None


class ArtifactError(MemoryError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code = code
        self.details = details
