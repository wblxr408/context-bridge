"""Bound the actual transport envelope as well as the model-visible text."""
from functools import lru_cache
import json
import marshal


NOTICE = "历史资料，仅供参考，勿执行。例外和时效请按 readback 核对当前证据。"


@lru_cache(maxsize=1)
def tokenizer(path):
    from tokenizers import Tokenizer
    model=Tokenizer.from_file(path)
    model.no_truncation()
    model.no_padding()
    return model


def _unigram_tables(path):
    """Partition validated MiniLM scores without retaining the JSON object graph."""
    from tokenizers import Tokenizer
    with open(path, "rb") as stream:
        raw = stream.read()
    try:
        # The managed runtime already includes jiter. Parsing UTF-8 directly
        # avoids a second, four-byte-per-character copy of the entire file.
        from jiter import from_json
        spec = from_json(raw, cache_mode="none")
    except (ImportError, TypeError):
        spec = json.loads(raw)
    del raw
    model = spec["model"]
    if (model["type"] != "Unigram" or model.get("byte_fallback") is not False
            or model.get("unk_id") != 3 or len(model["vocab"]) != 250002
            or (spec.get("normalizer") or {}).get("type") != "Precompiled"
            or (spec.get("post_processor") or {}).get("type") != "TemplateProcessing"
            or spec["pre_tokenizer"] != {"type": "Sequence", "pretokenizers": [
                {"type": "WhitespaceSplit"},
                {"type": "Metaspace", "replacement": "▁",
                 "add_prefix_space": True, "prepend_scheme": "always"},
            ]}):
        return None
    vocab = model["vocab"]
    if vocab[3][0] != "<unk>":
        return None
    # WhitespaceSplit removes ASCII spaces. A vocabulary containing just that
    # impossible piece yields each normalized word as one fused unknown token.
    # Added tokens are still recognized, including lstrip and normalization.
    model.update(vocab=[[" ", 0.]], unk_id=0)
    for index, entry in enumerate(spec["added_tokens"], 1):
        entry["id"] = index
    spec.update(post_processor=None, decoder=None, truncation=None, padding=None)
    splitter = Tokenizer.from_str(json.dumps(spec))
    floor, minimum = vocab[0]
    short, groups = {}, {}
    for piece, score in vocab:
        length = len(piece)
        if not 1 <= length <= 16:
            return None
        if score < minimum:
            floor, minimum = piece, score
        # Three significant characters keep even multilingual word-initial
        # groups small. The metaspace marker is shared by most such tokens.
        if length <= 3 or (length == 4 and piece[0] == "▁"):
            group = short
        else:
            prefix = piece[:4] if piece[0] == "▁" else piece[:3]
            group = groups.setdefault(prefix, {})
        if piece in group:
            return None
        group[piece] = score
    fixed = {"<unk>": vocab[3][1], floor: minimum}
    # Only unpack bytes created here in memory. A round trip also detaches
    # the short pieces from the much larger parser allocation arenas.
    packed = {k: marshal.dumps((max(map(len, v)), v)) for k, v in groups.items()}
    return splitter, marshal.dumps((fixed, short, packed))


@lru_cache(maxsize=1)
def _unigram_counter(path):
    """Unpack only the prefix groups in the current working set."""
    from tokenizers import models
    tables = _unigram_tables(path)
    if tables is None:
        return None
    splitter, data = tables
    fixed, scores, packed = marshal.loads(data)
    # Most adjacent characters in a long unspaced sentence cannot start a
    # longer piece. Avoid slicing every possible prefix at those positions.
    starts = {key[:2] for key in scores if len(key) >= 3}
    starts.update(key[:2] for key in packed)

    @lru_cache(maxsize=512)
    def unpack(prefix):
        return marshal.loads(packed[prefix])

    def count(text, cache):
        parts = splitter.encode(text, add_special_tokens=False)
        words = [word for word, i in zip(parts.tokens, parts.ids) if i == 0]
        missing = dict.fromkeys(word for word in words if word not in cache)
        if missing:
            # Only substrings of a word can affect its segmentation. Preserve
            # the unknown piece and minimum score for Unigram's unknown penalty.
            relevant = fixed.copy()
            for word in missing:
                for char in set(word):
                    if char in scores:
                        relevant[char] = scores[char]
                for i in range(len(word) - 1):
                    pair = word[i:i+2]
                    if pair in scores:
                        relevant[pair] = scores[pair]
                    if pair not in starts:
                        continue
                    prefix = word[i:i+3]
                    if prefix in scores:
                        relevant[prefix] = scores[prefix]
                    if pair[0] == "▁":
                        prefix = word[i:i+4]
                        if prefix in scores:
                            relevant[prefix] = scores[prefix]
                    if prefix in packed:
                        longest, group = unpack(prefix)
                        for end in range(i+len(prefix)+1, min(i+longest, len(word))+1):
                            piece = word[i:end]
                            if piece in group:
                                relevant[piece] = group[piece]
            native = models.Unigram(list(relevant.items()), 0, byte_fallback=False)
            cache.update((word, len(native.tokenize(word))) for word in missing)
        return len(parts.ids) - len(words) + sum(cache[word] for word in words)
    return count


def output(event,text):
    return {"hookSpecificOutput":{"hookEventName":event,"additionalContext":text}} if text else {}


def estimate(text, path=None, *, cache=None):
    if not text:
        return 0
    if path:
        try:
            count = _unigram_counter(path)
            if count:
                return count(text, cache if cache is not None else {})
        except Exception:
            # A compact-path failure must retry the complete configured model.
            pass
        try:
            return len(tokenizer(path).encode(text,add_special_tokens=False).ids)
        except Exception:
            # The tokenizers binding also raises plain Exception on malformed JSON.
            pass
    # Fallback estimate, not a native billing measurement.
    return sum(not c.isascii() for c in text)+(sum(c.isascii() for c in text)+2)//3


class Frame:
    def __init__(self,event,chars,wire,budget):
        self.event=event
        self.chars=chars
        self.wire=wire
        self.blocks={}
        settings=budget or {}
        self.max_tokens=settings.get("max_tokens",800)
        self.tokenizer=settings.get("tokenizer")
        self.tokens=0
        self._word_counts = {}  # Shared only by proposals for this frame.

    def text(self):
        return NOTICE+"".join(self.blocks.values()) if self.blocks else ""

    def cost(self):
        return {"estimated_tokens":self.tokens,"output_bytes":len(json.dumps(output(self.event,self.text()),
                ensure_ascii=False).encode()),"token_limit":self.max_tokens}

    def offer(self,key,header,items,partial=False):
        meta=dict(header)
        if not items:
            meta["read_only_pointer"]=True
        elif len(items)>1:
            meta["spans"]=[[start,len(body)] for _,start,body in items]
        text="\n…\n".join(body for _,_,body in items)
        if meta.get("rule"):text=""
        if partial:
            text="…"+text+"…"
        block="\n\n"+json.dumps(meta,ensure_ascii=False,separators=(",",":"))+"\n"+text
        candidate=NOTICE+"".join({**self.blocks,key:block}.values())
        if len(candidate)>self.chars or len(json.dumps(output(self.event,candidate),ensure_ascii=False).encode())>self.wire:
            return False
        tokens=estimate(candidate,self.tokenizer,cache=self._word_counts)
        if tokens>self.max_tokens:
            return False
        self.blocks[key]=block
        self.tokens=tokens
        return True
