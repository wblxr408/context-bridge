"""Reproduce the ACL Anthology metadata screen. Writes title/URL only, not paper text."""
import csv
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
import re
import time
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parent
REV = "4edd38bec8994a6314e4bc3b2198581b134d8490"
VENUES = ("acl", "emnlp", "naacl", "eacl", "aacl")
RAIL = (r"agent(?:ic)? memor(?:y|ies)|long[- ]term (?:conversational |interactive )?memor(?:y|ies)|"
        r"memory consolidation|cross[- ]session|longmemeval|memoryagentbench|"
        r"context compression|context selection|context sufficiency|sufficient context|"
        r"dense passage retrieval|retrieval[- ]augmented.{0,26}(?:rerank|re-rank|compress)|"
        r"(?:prompt|context|token) budget.{0,35}(?:retriev|evidence|select)")
BRIDGE = (r"policy alignment|policy design|policy revision|policy governance|"
          r"organizational knowledge|organisational knowledge|enterprise workflow|"
          r"standard operating procedures?|data lineage|knowledge provenance|"
          r"collaborative governance|participatory governance|collaborative authoring|"
          r"policy compliance|policy adherence|rule revision|knowledge governance|"
          r"(?:organizational|organisation-specific|organization-specific) polic")
PATTERNS = {"Rail": re.compile(RAIL, re.I), "Bridge": re.compile(BRIDGE, re.I)}

def fetch(url):
    for attempt in range(3):
        try:
            with urlopen(Request(url,headers={"User-Agent":"research-metadata/1.0"}),timeout=50) as f:
                return f.read()
        except OSError:
            if attempt==2: raise
            time.sleep(2**attempt)

class Links(HTMLParser):
    def __init__(self):
        super().__init__(); self.href=None; self.buf=[]; self.volumes=[]
    def handle_starttag(self,tag,attrs):
        if tag=='a':
            self.href=dict(attrs).get('href',''); self.buf=[]
    def handle_data(self,data):
        if self.href: self.buf.append(data)
    def handle_endtag(self,tag):
        if tag=='a' and self.href:
            if self.href.startswith('/volumes/'):
                self.volumes.append((self.href.split('/')[2],''.join(self.buf)))
            self.href=None

def discover(venue):
    parser=Links(); parser.feed(fetch(f'https://aclanthology.org/venues/{venue}/').decode())
    out=[]
    for vol,title in parser.volumes:
        legacy=vol.split('-')[0] in ('P19','D19','N19')
        recent=re.match(r"202[0-6]\.",vol) and vol.split('-')[-1] in ('main','long','short')
        if not legacy and not recent: continue
        if re.search('workshop|tutorial|demonstration|industry|student research|shared task|findings|invited talk',title,re.I): continue
        out.append(vol)
    return out

def read_collection(item):
    collection, volumes = item
    url=f'https://raw.githubusercontent.com/acl-org/acl-anthology/{REV}/data/xml/{collection}.xml'
    entry=ET.fromstring(fetch(url))
    counts=[]; hits=[]
    for vol in entry.findall('volume'):
        prefix=collection+'-'+vol.get('id')
        if prefix not in volumes: continue
        count=0; abstract_count=0; matched=0
        for p in vol.findall('paper'):
            title=' '.join(''.join(p.find('title').itertext()).split())
            ab=p.find('abstract')
            abstract=' '.join(''.join(ab.itertext()).split()) if ab is not None else ''
            count+=1; abstract_count+=bool(abstract)
            fields=[]
            for name,pattern in PATTERNS.items():
                for where,txt in [('title',title),('abstract',abstract)]:
                    m=pattern.search(txt)
                    if m: fields.append((name,where,m.group(0))); break
            if fields:
                matched+=1
                pid=(prefix+str(p.get('id')).zfill(3) if len(collection)==3 else prefix+'.'+p.get('id'))
                hits.append([pid,title,'https://aclanthology.org/'+pid+'/',
                             '|'.join(x[0] for x in fields),'|'.join(x[1] for x in fields),'|'.join(x[2] for x in fields)])
        counts.append([prefix,count,abstract_count,matched,url])
    return counts,hits

def save(name,headers,rows):
    with (ROOT/name).open('w',newline='',encoding='utf-8') as f:
        w=csv.writer(f,delimiter='\t');w.writerow(headers);w.writerows(sorted(rows))

def main():
    grouped={}
    with ThreadPoolExecutor(max_workers=4) as ex:
        for vols in ex.map(discover,VENUES):
            for vol in vols:
                grouped.setdefault(vol.split('-')[0],set()).add(vol)
        counts=[];hits=[]
        for c,h in ex.map(read_collection,grouped.items()): counts.extend(c);hits.extend(h)
    missing=set.union(*grouped.values())-{c[0] for c in counts}
    if missing: raise ValueError(f'Unaccounted volumes: {missing}')
    save('acl-screen-coverage.tsv',['volume','papers','with_abstract','either_hit','xml'],counts)
    save('acl-screen-hits.tsv',['id','title','url','topics','fields','terms'],hits)
    print('volumes',len(counts),'papers',sum(c[1] for c in counts),'with abstract',sum(c[2] for c in counts),'unique candidates',len(hits))
    print({k:sum(k in h[3] for h in hits) for k in PATTERNS})

if __name__=='__main__':
    main()
