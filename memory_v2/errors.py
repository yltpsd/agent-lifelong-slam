class MemoryErrorV2(Exception):
    def __init__(self, code, message='', **details):
        super().__init__(message or code)
        self.code, self.details = code, details


def require(condition, code, message='', **details):
    if not condition:
        raise MemoryErrorV2(code, message, **details)
