"""Bounded extraction of explicit policy statements and export to OPA v1."""
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

UNIT={'元':'CNY','人民币':'CNY','cny':'CNY','yuan':'CNY','欧元':'EUR','eur':'EUR','euros':'EUR','美元':'USD','usd':'USD','dollars':'USD','人':'persons','people':'persons','persons':'persons','小时':'hours','hours':'hours','天':'days','days':'days','%':'%','％':'%'}
ZH_MAX={'上限','最高限额','最高','不得超过','不超过'}
ZH_MIN={'下限','最低限额','最低','不得低于','不少于'}
ZH_MODE={'必须':'required','应当':'required','不得':'forbidden','禁止':'forbidden','不得不':'required','可以':'permitted','允许':'permitted','无需':'not_required','不必':'not_required'}
EN_MODE={'must':'required','must not':'forbidden','may not':'forbidden','must never':'forbidden','may':'permitted','does not have to':'not_required','do not have to':'not_required','need not':'not_required'}
OPS={'required','forbidden','permitted','not_required'}
MAX_NUMBER=r'([0-9]{1,9}(?:,[0-9]{3})*(?:\.[0-9]{1,4})?)'
UNITS='|'.join(sorted(map(re.escape,UNIT),key=len,reverse=True))
ZH_Q=re.compile(r'(.{1,70}?)(?:的)?('+'|'.join(sorted(ZH_MAX|ZH_MIN,key=len,reverse=True))+r')(?:为|是|为人民币|设为)?\s*'+MAX_NUMBER+r'\s*('+UNITS+r')',re.I)
EN_Q=re.compile(r'(.{1,74}?)\s+(maximum|cap|limit|minimum|floor)\s+(?:is|of)\s+'+MAX_NUMBER+r'\s*('+UNITS+r')',re.I)
ZH_O=re.compile(r'(.{1,42}?)('+'|'.join(sorted(ZH_MODE,key=len,reverse=True))+r')(.{1,90})')
EN_O=re.compile(r'(.{1,68}?)\s+('+'|'.join(sorted(EN_MODE,key=len,reverse=True))+r')\s+(.{1,100})',re.I)
TOPIC=re.compile(r'([\w.-]{1,80})\s*=\s*([^\n]{1,180})',re.UNICODE)

def claim_lines(body):
    """Only self-contained clauses, exact shared subjects/actions/units. Never infer synonyms."""
    for line in body.splitlines():
        line=line.strip()
        if not line:continue
        eq=TOPIC.fullmatch(line)
        if eq:
            yield eq[1].casefold(),eq[2].strip(),line,'field',None
            continue
        for raw in re.split(r'(?<=[。！？；;])\s*|(?<=[.!?])\s+(?=[A-Z])',line):
            q=raw.strip()
            if not q:continue
            sentence=q.rstrip('。！？；;.!?').strip()
            z=ZH_Q.fullmatch(sentence) or EN_Q.fullmatch(sentence)
            if z:
                subject,op,n,unit=z.groups();unit=UNIT[unit.casefold()]
                bound='min' if op.casefold() in ZH_MIN|{'floor','minimum'} else 'max'
                val=format(Decimal(n.replace(',','')).normalize(),'f')
                yield ' '.join(subject.casefold().split())+' · '+bound+' · '+unit,val,q,'quantity',unit
                continue
            z=ZH_O.fullmatch(sentence) or EN_O.fullmatch(sentence)
            if z:
                subj,verb,act=z.groups();value={**ZH_MODE,**EN_MODE}[verb.casefold()]
                yield ' '.join(subj.casefold().split())+' · '+' '.join(act.casefold().split()),value,q,'obligation',None

def clashes(a,b,kind):
    if a==b:return False
    if kind!='obligation':return True
    return frozenset((a,b)) in {frozenset(('required','forbidden')),frozenset(('required','not_required')),frozenset(('permitted','forbidden'))}

REGO='''package bridge.policy
import rego.v1

matches contains i if {
    some i
    clause := data.bridge_bundle.policy.clauses[i]
    every k, v in clause.when { object.get(input.facts, k, null) == v }
}
valid if {
    is_object(input.facts)
    is_string(input.decision_id)
    every k, v in input.facts { k in data.bridge_bundle.allowed_fields; is_string(v) }
}
chosen := {"outcome": data.bridge_bundle.policy.default, "clause_no": null} if { count(matches) == 0 }
chosen := {"outcome": data.bridge_bundle.policy.clauses[i].outcome, "clause_no": i + 1} if {
    count(matches) > 0
    i := min(matches)
}
decision := object.union(chosen, {"rule": data.bridge_bundle.rule, "version": data.bridge_bundle.version, "decision_id": input.decision_id}) if { valid }
'''
ENTRY='data.bridge.policy.decision'
def package(r,v,policy,allowed):
    return {'entrypoint':ENTRY,'rego':REGO,'data':{'bridge_bundle':{'rule':r,'version':v,'policy':policy,'allowed_fields':sorted(allowed)}}}
def call_opa(bundle,request,fail):
    executable=os.environ.get('BRIDGE_OPA_BINARY','')
    if not executable or not Path(executable).is_absolute():fail(503,'Configure an absolute host OPA v1 executable path')
    with tempfile.TemporaryDirectory(prefix='bridge-policy-') as tmp:
        src=Path(tmp)/'policy.rego';data=Path(tmp)/'data.json'
        src.write_text(bundle['rego'],encoding='utf-8');data.write_text(json.dumps(bundle['data'],ensure_ascii=False),encoding='utf-8')
        try:
            result=subprocess.run([executable,'eval','--format','json','--data',str(src),'--data',str(data),'--stdin-input',ENTRY],
                input=json.dumps(request).encode(),capture_output=True,timeout=8,check=False)
        except (OSError,subprocess.TimeoutExpired):fail(503,'Configured OPA evaluator unavailable or timed out')
    if result.returncode or len(result.stdout)>1000000:fail(503,'OPA could not evaluate the frozen bundle')
    try:return json.loads(result.stdout)['result'][0]['expressions'][0]['value']
    except (ValueError,KeyError,IndexError,TypeError):fail(503,'OPA returned no decision')
