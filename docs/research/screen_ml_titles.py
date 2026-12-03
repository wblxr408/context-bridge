"""Screen published ICLR, ICML and NeurIPS proceedings title metadata, 2024-2026.
Requires Python 3, requests and beautifulsoup4. Run this file without arguments.
A missing book is explicitly unavailable, never represented as zero papers.
"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin,urlparse
import csv, re, unicodedata
import requests
from bs4 import BeautifulSoup as Soup

OUT = Path(__file__).resolve().parent
YEARS = (2024, 2025, 2026)
PMLR = {2024:235, 2025:267, 2026:306}
LEX = {
"Rail":r"agent(?:ic)? memor(?:y|ies)|memor(?:y|ies).{0,30}(?:language agents?|llm agents?|agentic)|long[- ]term (?:conversational |interactive )?memor(?:y|ies)|episodic memor(?:y|ies)|memory consolidation|cross[- ]session|longmemeval|memoryagentbench|context (?:management|compression|selection|sufficiency)|sufficient context|prompt compression|dense passage retrieval|retrieval[- ]augmented.{0,35}(?:rerank|re-rank|compress)|(?:prompt|context|token) budget.{0,35}(?:retriev|evidence|select)|(?:retrieval|evidence) rerank|long[- ]context.{0,24}(?:retriev|benchmar)|agent(?:ic)? context",
"Bridge":r"policy (?:alignment|design|revision|governance|compliance|adherence|documents?|constraints?)|(?:organizational|organisational) knowledge|enterprise|standard operating procedures?|data lineage|(?:knowledge|data|database) provenance|collaborative governance|participatory governance|collaborative authoring|rule revision|knowledge governance|(?:organizational|organizational[- ]specific|organisation[- ]specific|organization[- ]specific) polic|governance polic|procedural compliance|relational dataset branching|provenance semiring|authorization system|governance in online communities"
}
PAT={k:re.compile(p,re.I) for k,p in LEX.items()}
def norm(t):
    return ' '.join(unicodedata.normalize("NFKC",t).split())
def page(url):
    response=requests.get(url,timeout=80,headers={'User-Agent':'conference-research-metadata/1.0'})
    response.raise_for_status()
    return Soup(response.content,'html.parser')
def write(fname,cols,rows):
    with (OUT/fname).open("w",encoding="utf-8",newline="") as file:
        w=csv.writer(file,delimiter="\t");w.writerow(cols);w.writerows(rows)
def index(venue):
    url=f"https://proceedings.{venue.lower()}.cc/"
    refs={}
    for a in page(url).select('a[href]'):
        h=a['href'];m=re.fullmatch(r'/paper_files/paper/(202[4-6])(?:/vol\d+-main-conference)?',h)
        if not m or 'creative' in a.get_text(' ',strip=True).lower(): continue
        refs[int(m[1])]=urljoin(url,h)
    return refs
def collect(rec):
    v,y,url,status=rec
    if status: return v,y,url,status,{}
    try:
        dom=page(url);items={}
        if v=="ICML":
            if 'International Conference on Machine Learning' not in dom.title.get_text(' ',strip=True):
                raise ValueError("volume is not labelled ICML")
            for block in dom.select("div.paper"):
                t=norm(block.select_one("p.title").get_text('',strip=False))
                target=next(x['href'] for x in block.select("a[href]") if x.get_text(strip=True)=='abs')
                href=urljoin(url,target); key=Path(urlparse(href).path).stem
                items[key]=(t,href)
        else:
            for a in dom.select('a[title="paper title"][href]'):
                href=urljoin(url,a["href"]);key=Path(urlparse(href).path).stem
                if 'abstract' not in key.lower():continue
                items[key]=(norm(a.get_text('',strip=False)),href)
            count=dom.find(string=re.compile(r'^\s*[\d,]+\s+papers\s*$',re.I))
            if count:
                expected=int(count.split()[0].replace(',',''))
                if len(items)!=expected: raise ValueError(f"publisher lists {expected} papers, parsed {len(items)}")
        if not items: raise ValueError("no title records recognized")
        return v,y,url,"published",items
    except Exception as e:return v,y,url,f"unavailable: {type(e).__name__}: {e}",{}
def main():
    tasks=[]
    for v in ("ICLR","NeurIPS","ICML"):
        home=f"https://proceedings.{v.lower()}.cc/"
        try:
            refs=index(v) if v!="ICML" else {y:f"https://proceedings.mlr.press/v{n}/" for y,n in PMLR.items()}
            for y in YEARS:
                tasks.append((v,y,refs.get(y,home),"" if y in refs else "not listed in official proceedings index"))
        except Exception as e:
            tasks.extend((v,y,home,f"unavailable index: {type(e).__name__}: {e}") for y in YEARS)
    with ThreadPoolExecutor(max_workers=4) as e: catalogs=list(e.map(collect,tasks))
    all_rows=[];hits=[];cover=[]
    for v,y,url,status,records in catalogs:
        if status!='published':
            cover.append((v,y,status,url,"","","",""));continue
        distinct={k:set() for k in PAT};both=set()
        for pid,(title,link) in records.items():
            all_rows.append((v,y,pid,title,link))
            dirs=[]
            for way,p in PAT.items():
                words=list(dict.fromkeys(m.group() for m in p.finditer(title)))
                if words:
                    distinct[way].add(pid);dirs.append(way);hits.append((v,y,pid,way,title,link,' | '.join(words)))
            if len(dirs)==2:both.add(pid)
        cover.append((v,y,status,url,len(records),len(distinct['Rail']),len(distinct['Bridge']),len(both)))
    write('ml-title-screen-coverage.tsv',['venue','year','status','source','unique_ids','rail_hits','bridge_hits','both_hits'],cover)
    write('ml-title-screen-candidates.tsv',['venue','year','id','direction','title','url','matched_title_text'],hits)
    write('ml-title-screen-all.tsv',['venue','year','id','title','url'],all_rows)
    print(*cover,sep='\n')
    print("total records",len(all_rows),"dedup by (venue,year,id); across all normalized candidate titles:",{k:len({norm(x[4]).casefold() for x in hits if x[3]==k}) for k in PAT})
if __name__=="__main__":main()
