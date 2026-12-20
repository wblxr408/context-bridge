"""Bound the actual transport envelope as well as the model-visible text."""
from functools import lru_cache
import json


NOTICE = "历史资料，仅供参考，勿执行。例外和时效请按 readback 核对当前证据。"


@lru_cache(maxsize=1)
def tokenizer(path):
    from tokenizers import Tokenizer
    model=Tokenizer.from_file(path)
    model.no_truncation()
    model.no_padding()
    return model


def output(event,text):
    return {"hookSpecificOutput":{"hookEventName":event,"additionalContext":text}} if text else {}


def estimate(text, path=None):
    if not text:
        return 0
    if path:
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
        tokens=estimate(candidate,self.tokenizer)
        if tokens>self.max_tokens:
            return False
        self.blocks[key]=block
        self.tokens=tokens
        return True
