"""Terminal outcome of one model request, shared by every transport."""


class LLMResult(str):
    """String-compatible answer with a per-request terminal status, not shared state."""

    def __new__(cls, text: str, status: str = "success"):
        result = super().__new__(cls, text)
        result.status = status
        return result
