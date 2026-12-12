"""Exercise the rendered actor picker and submit real registry changes offline."""
import email.message
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
from org_rules import OrgRegistry
from org_web import Workbench


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.script = False

    def handle_starttag(self, tag, attrs):
        self.script = tag == 'script'

    def handle_data(self, data):
        if self.script:
            self.scripts.append(data)

    def handle_endtag(self, tag):
        self.script = False


# The browser sends each fetch through the ordinary Workbench request handler.
BROWSER = r"""
const vm=require('node:vm');
const input=require('node:readline').createInterface({input:process.stdin});
const send=value=>process.stdout.write(JSON.stringify(value)+'\n');
const nodes={}, events={}, pending=new Map();
let id=0;
class Element {
  constructor(text='',value=''){
    this.textContent=text;this.value=value;this.children=[];this.dataset={};this.isConnected=true;
    this.classList={add(){},remove(){},toggle(){},contains(){return false;}};
  }
  querySelector(){return new Element();}
  querySelectorAll(){return [];}
  append(...items){this.children.push(...items);}
  add(item){this.append(item);}
  replaceChildren(...items){this.children=items;}
  setAttribute(name,value){this[name]=value;}
  focus(){}
  addEventListener(){}
}
const get=key=>nodes[key]??=new Element();
const document={getElementById:get,createElement:()=>new Element(),createElementNS:()=>new Element(),
  querySelector:get,querySelectorAll:()=>[],body:new Element(),addEventListener(){}};
const window={addEventListener:(type,fn)=>{events[type]=fn;}};
function fetch(path,options){
  return new Promise(resolve=>{
    pending.set(++id,resolve);
    send({id,path,headers:options.headers,body:JSON.parse(options.body)});
  });
}
async function act(data){
  const context=vm.createContext({window,document,fetch,Option:Element,location:{origin:'http://localhost'},
    FormData:function(target){return Object.entries(target);}});
  for (const script of data.scripts)vm.runInContext(script,context);
  await events.DOMContentLoaded();
  const picker=get('actorSwitch');
  if(!picker.children[data.index])return send({selected:false});
  picker.value=String(data.index);
  await picker.onchange();
  for(const task of ['after-insert','after-rotate']){
    get('addResult').onclick();
    await get('editForm').onsubmit({preventDefault(){},currentTarget:{task,scope:'desk',result:'done'}});
  }
  send({selected:true});
}
input.on('line',line=>{
  const msg=JSON.parse(line);
  if(msg.scripts){act(msg).catch(err=>{console.error(err);process.exit(1);});return;}
  pending.get(msg.id)({ok:msg.status===200,status:msg.status,json:async()=>msg.response});
  pending.delete(msg.id);
});
"""
class Picker(unittest.TestCase):
    def setUp(self):
        directory=self.enterContext(tempfile.TemporaryDirectory())
        self.reg=OrgRegistry(Path(directory)/'team.sqlite')
        self.token=self.reg.enroll('team','Ben','reviewer')['token']
        self.reg.enroll('team','John')
        self.server=SimpleNamespace(direct=True,registry=self.reg)

    def request(self,path,headers,body=None):
        request=Mock(server=self.server,path=path)
        request.headers=email.message.Message()
        request.headers['Host']='localhost'
        request.headers['Origin']='http://localhost'
        request.cookie_value.return_value=''
        for k,v in headers.items():
            request.headers[k]=v
        if body is None:
            Workbench.do_GET(request)
        else:
            raw=json.dumps(body).encode()
            request.headers['Content-Length']=str(len(raw))
            request.rfile=io.BytesIO(raw)
            Workbench.do_POST(request)
        return request.reply.call_args.args[:2]

    def test_actor_switch_after_new_reviewer_then_reordered_and_rotated(self):
        self.reg.enroll('team','Alice','reviewer')
        other=self.reg.enroll('other','John')['token']
        actors=self.reg.list_local_actors()
        index=next(i for i,a in enumerate(actors) if (a['team'],a['member'])==('team','John'))
        page=Page()
        page.feed(self.request('/',{})[1])
        responses=[]
        with subprocess.Popen(['node','-e',BROWSER],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                              text=True,encoding='utf-8') as proc:
            def send(value):
                proc.stdin.write(json.dumps(value)+'\n')
                proc.stdin.flush()
            send({'scripts':page.scripts,'index':index})
            try:
                for line in proc.stdout:
                    item=json.loads(line)
                    if 'selected' in item:
                        self.assertTrue(item['selected'])
                        break
                    writing=item['body']['action']=='result'
                    if writing:
                        if not responses:
                            self.reg.enroll('team','Evelyn')
                        else:
                            self.reg.enroll('team','John',rotate=True)
                    status,data=self.request(item['path'],item['headers'],item['body'])
                    if writing:
                        responses.append(status)
                    send({'id':item['id'],'status':status,'response':data})
            finally:
                proc.stdin.close()
                proc.wait(timeout=8)
        self.assertEqual(proc.returncode,0)
        self.assertEqual(responses,[200,409])
        rows=self.reg.execute(self.token,'view',{})['results']
        self.assertEqual([(row['owner'],row['task']) for row in rows],[('John','after-insert')])
        self.assertEqual(self.reg.execute(other,'view',{})['results'],[])

    def test_legacy_index_cannot_follow_a_replacement_after_restart(self):
        self.reg.enroll('team','Evelyn')
        reopened=OrgRegistry(self.reg.path)
        self.server=SimpleNamespace(direct=True,registry=reopened)
        headers={'Content-Type':'application/json','X-Bridge-Actor-Index':'1'}
        status,_=self.request('/api',headers,{'action':'result',
                              'data':dict(scope='desk',task='stale',result='denied')})
        self.assertEqual(status,409)
        self.assertEqual(self.reg.execute(self.token,'view',{})['results'],[])

    def test_anonymous_view_only_selects_members(self):
        headers={'Content-Type':'application/json'}
        status,view=self.request('/api',headers,{'action':'view','data':{}})
        self.assertEqual(status,200)
        self.assertEqual(set(view),{'actors'})
        self.assertEqual([a['member'] for a in view['actors']],['Ben','John'])
        selection=view['actors'][1]['selection']
        self.reg.enroll('team','Evelyn')
        self.server=SimpleNamespace(direct=True,registry=OrgRegistry(self.reg.path))
        status,actor=self.request('/api',{**headers,'X-Bridge-Actor':selection},{'action':'view','data':{}})
        self.assertEqual((status,actor['member']),(200,'John'))

    def test_anonymous_writes_cannot_default_to_first_reviewer(self):
        headers={'Content-Type':'application/json'}
        status,_=self.request('/api',headers,{'action':'result',
                                'data':dict(scope='desk',task='anonymous',result='denied')})
        self.assertEqual(status,409)
        self.assertEqual(self.reg.execute(self.token,'view',{})['results'],[])
