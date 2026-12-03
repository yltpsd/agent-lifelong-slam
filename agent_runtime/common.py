import hashlib
import json
import uuid


class RuntimeErrorA1(Exception):
    def __init__(self, code, message=''):
        super().__init__(message or code)
        self.code = code


def require(condition, code, message=''):
    if not condition:
        raise RuntimeErrorA1(code, message)


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def token(prefix):
    return prefix + '_' + uuid.uuid4().hex


def normalized(value):
    import unicodedata
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split())


def snippet(value, limit=384):
    return value.encode('utf-8')[:limit].decode('utf-8',errors='ignore')
