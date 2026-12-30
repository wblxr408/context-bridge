"""Versioned capture boundary. MIT upstream patterns with local JSON/role adapters.

The shadow-span algorithm and credential patterns are ported from ai-memory
1bd866375b01031d63db54862a133376598d3701 (Fabio Akita, MIT).
See capture_sanitizer_NOTICES.md. This is a bounded known-pattern scrubber, not a
detector of arbitrary opaque or encoded secrets.
"""

from dataclasses import dataclass
import json
import math
import re

# Adapted from ai-memory sanitize.rs, MIT, Copyright (c) 2026 Fabio Akita.
# Pinned commit 1bd866375b01031d63db54862a133376598d3701.
# See capture_sanitizer_NOTICES.md and capture_sanitizer_LICENSE.txt.
BUILTIN_PATTERNS = (('(?s)-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----.*?-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----', 'private_key'), ('(?P<secret>-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----(?:(?:\\r?\\n|(?:\\\\r)?\\\\n)[ \\t]*(?:(?:Proc-Type|DEK-Info|Version|Comment|Hash):[^\\r\\n\\\\]*)?)*?(?:(?:\\r?\\n|(?:\\\\r)?\\\\n)[ \\t]*[A-Za-z0-9+/=]{16,}[ \\t]*)+)(?:\\r?(?m:$)|["\'\\\\…]|\\.\\.\\.)', 'private_key'), ('(?i)bearer\\s+[A-Za-z0-9._\\-+/=]{16,}', 'bearer_token'), ('sk-[A-Za-z0-9_\\-]{16,}', 'api_key'), ('(?:sk|rk)_live_[A-Za-z0-9_\\-]{16,}', 'stripe_key'), ('gh[pousr]_[A-Za-z0-9]{20,}', 'github_token'), ('github_pat_[A-Za-z0-9_]{20,}', 'github_token'), ('\\b(?:AKIA|ASIA)[0-9A-Z]{16}\\b', 'aws_key'), ('AIza[A-Za-z0-9_\\-]{30,}', 'google_api_key'), ('AQ\\.Ab[A-Za-z0-9_\\-]{30,}', 'google_api_key'), ('1//[0-9A-Za-z_\\-]{20,}', 'google_oauth'), ('EAA[A-Za-z0-9]{20,}', 'meta_token'), ('\\b\\d{6,10}:(?:AA[A-Za-z0-9_\\-]{30,}|[A-Za-z0-9_\\-]{34,35})\\b', 'telegram_token'), ('pit-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}', 'ghl_token'), ('xox[abprs]-[A-Za-z0-9\\-]{10,}', 'slack_token'), ('xapp-[A-Za-z0-9\\-]{10,}', 'slack_token'), ('eyJ[A-Za-z0-9_\\-]{16,}\\.[A-Za-z0-9_\\-]{16,}\\.[A-Za-z0-9_\\-]{16,}', 'jwt'), ('eyJ[A-Za-z0-9_\\-+/]{40,}={0,2}', 'base64_json_token'), ('[a-zA-Z][a-zA-Z0-9+\\-.]*://[^:/\\s]+:[^@\\s]+@[^\\s]+', 'url_credentials'), ('(?i)\\b[A-Za-z0-9_-]*(?:authentication|authorization|credentials?|password|passwd|apikey|accountkey|authtoken|[a-z0-9]*(?:api|auth|access|secret|security|private|session|refresh|client|consumer|subscription|app|bearer)-(?:key|token))"?\\s*[=:]\\s*(?:(?:basic|bearer|digest|token|apikey)\\s+)?"?[A-Za-z0-9._~+/=-]{8,}', 'auth_header'), ('(?i)(ANTHROPIC_API_KEY|OPENAI_API_KEY|OPENROUTER_API_KEY|VOYAGE_API_KEY|MISTRAL_API_KEY|GROQ_API_KEY|HF_TOKEN|HUGGINGFACE_TOKEN|AWS_(SECRET_)?ACCESS_KEY[A-Z_]*|GITHUB_TOKEN|GH_TOKEN|GITLAB_TOKEN|GOOGLE_API_KEY|GEMINI_API_KEY|OLLAMA_API_KEY)"?\\s*[=:]\\s*\\S+', 'env_secret'), ('(?i)\\b[A-Z][A-Z0-9_]*_(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|CREDENTIALS|PRIVATE_KEY)"?\\s*[=:]\\s*\\S+', 'env_secret'), ('\\b[A-Z][A-Z0-9_]*_(KEY_ID|PASSPHRASE|SIGNING_KEY|PEPPER|SALT)"?\\s*[=:]\\s*\\S+', 'env_secret'), ('(?i)(?:[A-Za-z]:)?(?:[\\\\/][^\\\\/\\s]+)*[\\\\/]\\.ssh(?:[\\\\/][^\\s]+)?', 'credential_path'), ('(?i)(?:[A-Za-z]:)?(?:[\\\\/][^\\\\/\\s]+)*[\\\\/]\\.aws(?:[\\\\/][^\\s]+)?', 'credential_path'), ('(?i)(?:[A-Za-z]:)?(?:[\\\\/][^\\\\/\\s]+)*[\\\\/]\\.kube(?:[\\\\/][^\\s]+)?', 'credential_path'), ('(?i)(?:[A-Za-z]:)?(?:[\\\\/][^\\\\/\\s]+)*[\\\\/]\\.config[\\\\/]gcloud(?:[\\\\/][^\\s]+)?', 'credential_path'), ('(?i)(?:[A-Za-z]:)?(?:[\\\\/][^\\\\/\\s]+)*[\\\\/]\\.gnupg(?:[\\\\/][^\\s]+)?', 'credential_path'))



POLICY = 'rail-capture-v2-ai-memory-1bd8663'
REDACTED = '[REDACTED]'
ROLES = frozenset({'user', 'assistant', 'tool', 'document', 'lifecycle', 'error', 'evidence', 'memory'})
_TOKEN = object()
_KEY = re.compile(r'authorization|authentication|password|passwd|(?:^|[._-])pwd(?:$|[._-])|'
                  r'api[-_]?key|access[-_]?token|refresh[-_]?token|auth[-_]?token|'
                  r'secret|credential|cookie|signature|private[-_]?key|bearer', re.I)
_ASSIGN = re.compile(r'''(?ix)(?P<label>\b(?:[\w.-]*(?:password|passwd|secret|credential|authorization|api[_-]?key|access[_-]?token|refresh[_-]?token)|[A-Z][A-Z0-9_]*_(?:KEY|TOKEN|KEY_ID|PASSPHRASE|PEPPER|SALT)))
    ["']?\s*[:=]\s*(?:"(?P<double>[^"\r\n]*)"|'(?P<single>[^'\r\n]*)'|(?P<bare>[^\s,;"'{}\[\]]+))''')
_ESCAPES = re.compile(r'\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]')
# ai-memory's \S+ env rules consume JSON delimiters and redact placeholders on
# retry. Replace only those rules with _ASSIGN's bounded value captures.
def _python_pattern(pattern, label):
    # Rust regex is linear-time; Python re backtracks. Avoid retrying an
    # unbounded scheme at every letter of a long word, and bound auth-header
    # name prefixes whose nested repetitions otherwise become quadratic.
    if label == 'url_credentials':
        pattern = r'(?<![A-Za-z0-9+.-])' + pattern
    if label == 'auth_header':
        pattern = pattern.replace('[A-Za-z0-9_-]*', '[A-Za-z0-9_-]{0,128}').replace('[a-z0-9]*', '[a-z0-9]{0,128}')
    return re.compile(pattern)


_PATTERNS = tuple((_python_pattern(p, label), label) for p, label in BUILTIN_PATTERNS if label != 'env_secret')


class CaptureError(ValueError):
    """Fixed, input-free rejection suitable for logs and error envelopes."""


@dataclass(frozen=True, init=False)
class ProcessedCapture:
    payload: str
    role: str
    policy: str

    def __init__(self, payload, role, *, _token=None):
        if _token is not _TOKEN:
            raise CaptureError('processed_capture_requires_sanitizer')
        object.__setattr__(self, 'payload', payload)
        object.__setattr__(self, 'role', role)
        object.__setattr__(self, 'policy', POLICY)

    @property
    def value(self):
        return json.loads(self.payload)

    def provenance(self):
        return {'policy': self.policy, 'role': self.role, 'state': 'processed',
                'range_basis': 'processed_value_only'}


_IGNORABLE = re.compile(
    r'[\xad\u034f\u061c\u115f\u1160\u17b4\u17b5\u3164\ufeff\uffa0'
    r'\u180b-\u180f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufe00-\ufe0f'
    r'\ufff0-\ufff8\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e0fff]')
_CONTROL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]')


def _visible(text):
    return text if text.isascii() else _IGNORABLE.sub('', text)


def _controls(text):
    if '\x1b' in text:
        text = _ESCAPES.sub('', text)
    return _CONTROL.sub('', text)


def _sensitive_key(key):
    # Retain original detections, including text inside an escape, and
    # recognize labels split by terminal formatting before learning echoes.
    return _KEY.search(_visible(key)) or (_CONTROL.search(key) and _KEY.search(_visible(_controls(key))))


def _positions(text):
    return [i for i, c in enumerate(text) if not _IGNORABLE.match(c)]


def _replace(text, pattern, label, shadow=None):
    # Character-index mapping is intentional: UTF-8 offsets are assigned only
    # when the processed artifact is encoded, never copied from raw evidence.
    indexes = None
    view = shadow if shadow is not None else text
    spans = []
    for match in pattern.finditer(view):
        start, end = match.span('secret') if 'secret' in pattern.groupindex else match.span()
        if start == end:
            continue
        if shadow is not None:
            if indexes is None:
                indexes = _positions(text)
            start, end = indexes[start], indexes[end - 1] + 1
        spans.append((start, end))
    for start, end in reversed(spans):
        text = text[:start] + '[REDACTED:' + label + ']' + text[end:]
    return text


def _assignment(match):
    value = next((match[g] for g in ('double', 'single', 'bare') if match[g] is not None), '')
    return match[0] if value.startswith('[REDACTED') else match['label'] + '=' + REDACTED


def _scrub(text, secrets):
    text = _controls(text)
    # Recognized values echoed elsewhere in the same capture (e.g. claims and
    # source quotes) must be processed consistently before quote validation.
    for secret in sorted(secrets, key=len, reverse=True):
        if len(secret) >= 6:
            text = text.replace(secret, REDACTED)
        elif text == secret:
            text = REDACTED
    visible = _visible(text)
    for pattern, label in _PATTERNS:
        if visible != text:
            replaced = _replace(text, pattern, label, visible)
            if replaced is not text:
                text = replaced
                visible = _visible(text)
        prior = text
        text = _replace(text, pattern, label)
        if text is not prior:
            visible = _visible(text)
    # Also recognize assignments split by invisible formatting characters.
    if ':' not in visible and '=' not in visible:
        return text
    for match in _ASSIGN.finditer(visible):
        start, end = match.span()
        if _assignment(match) == match[0]:
            continue
        if text == visible:
            a, b = start, end
        else:
            indexes = _positions(text)
            a, b = indexes[start], indexes[end - 1] + 1
        return _scrub(text[:a] + _assignment(match) + text[b:], secrets)
    return text


class CursorSanitizer:
    """Reuse only exact, unchanged clean strings in the same active stream.

    Keep one preceding cursor in this store, at most 64K characters. No
    bypass for JSON, structure limits, key checks or cross-field echoes.
    Never take a cleanliness assertion from serialized data.
    """
    def __init__(self):
        self._source = None
        self._clean = frozenset()

    def process(self, source, value):
        previous = self._clean if self._source == source else frozenset()
        self._source, self._clean = None, frozenset()
        clean = set()
        left = 65536
        def remember(item):
            nonlocal left
            if 128 <= len(item) <= left and item not in clean:
                clean.add(item)
                left -= len(item)
        result = _sanitize(value, 'memory', previous, remember)
        self._source, self._clean = source, frozenset(clean)
        return result


def sanitize_capture(value, role='document'):
    return _sanitize(value, role)


def _sanitize(value, role, previous=(), remember=None):
    if role not in ROLES:
        raise CaptureError('unsupported_capture_role')
    if isinstance(value, ProcessedCapture):
        if value.policy != POLICY or value.role != role:
            raise CaptureError('processed_capture_policy_or_role_mismatch')
        return value
    secrets, ancestors = set(), set()
    remaining = [20000, 4 * 1024 * 1024]

    def visit(item, depth=0, collect=True):
        remaining[0] -= 1
        if depth > 40 or remaining[0] < 0:
            raise CaptureError('capture_structure_limit')
        if isinstance(item, str):
            remaining[1] -= len(item.encode('utf-8'))
            if remaining[1] < 0:
                raise CaptureError('capture_text_limit')
            # A serialized document still has sensitive keys. Decode only a
            # complete JSON value; prose/malformed JSON uses text rules.
            if item.lstrip().startswith(('{', '[')):
                try:
                    parsed = json.loads(item)
                except (ValueError, RecursionError):
                    parsed = None
                if isinstance(parsed, (dict, list)):
                    result = visit(parsed, depth + 1, collect)
                    return item if collect else json.dumps(result, ensure_ascii=False, separators=(',', ':'))
            if collect:
                if ':' not in item and '=' not in item:
                    return item
                for match in _ASSIGN.finditer(_visible(_controls(item))):
                    for group in ('double', 'single', 'bare'):
                        if match[group] and not match[group].startswith('[REDACTED'):
                            secrets.add(match[group])
                return item
            if not secrets and item in previous:
                remember(item)
                return item
            scrubbed = _scrub(item, secrets)
            if remember and not secrets and scrubbed == item:
                remember(scrubbed)
            return scrubbed
        if item is None or type(item) in (bool, int):
            return item
        if type(item) is float and math.isfinite(item):
            return item
        if not isinstance(item, (dict, list)):
            raise CaptureError('unsupported_capture_value')
        if id(item) in ancestors:
            raise CaptureError('cyclic_capture_value')
        ancestors.add(id(item))
        try:
            if isinstance(item, list):
                out, hide = [], False
                for child in item:
                    if hide:
                        if collect:
                            learn(child)
                        out.append(REDACTED)
                        hide = False
                    else:
                        out.append(visit(child, depth + 1, collect))
                        hide = isinstance(child, str) and child.startswith('-') and '=' not in child and bool(_sensitive_key(child))
                return out
            out = {}
            for key, child in item.items():
                if not isinstance(key, str):
                    raise CaptureError('capture_keys_must_be_text')
                visit(key, depth + 1, collect)
                if _sensitive_key(key):
                    if collect:
                        learn(child)
                    out[_scrub(key, secrets) if not collect else key] = REDACTED
                else:
                    out[_scrub(key, secrets) if not collect else key] = visit(child, depth + 1, collect)
            return out
        finally:
            ancestors.remove(id(item))

    def learn(item):
        # Still validate secret-shaped subtrees: cycles or unsupported values
        # cannot bypass input limits merely by hiding under a sensitive key.
        visit(item, 1, True)
        if isinstance(item, str) and item and not item.startswith('[REDACTED'):
            secrets.add(item)

    try:
        visit(value)
        remaining[:] = [20000, 4 * 1024 * 1024]
        result = visit(value, collect=False)
        payload = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
        return ProcessedCapture(payload, role, _token=_TOKEN)
    except CaptureError:
        raise
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise CaptureError('invalid_capture_value') from None


def clean_text(text, limit=None):
    if not isinstance(text, str):
        raise CaptureError('capture_text_required')
    result = sanitize_capture(text, 'error').value
    return result if limit is None else result[:limit]


def require_safe_identity(value):
    if not isinstance(value, str) or clean_text(value) != value:
        raise CaptureError('credential_in_capture_identity')
    return value
