"""Compare Bridge's department permissions against an isolated real OpenFGA server."""
import json,os,socket,subprocess,sys,tempfile,time,uuid
from pathlib import Path
from urllib import request,error
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'app'))
from org_rules import OrgRegistry,RegistryError

def run():
    name='bridge-fga-'+uuid.uuid4().hex[:12]
    with tempfile.TemporaryDirectory() as d:
        r=OrgRegistry(Path(d)/'db');a=r.enroll('co','ada')['token'];rev=r.enroll('co','ben','reviewer')['token']
        r.execute(a,'propose-reviewed',dict(scope='quality',base=0,rule='policy',text='Check approval',source='guide',quote='Approval required.',source_text='Approval required.',fact_at='2026-12-01T00:00:00Z',operation='ship',outside_operation='park',outcome='allow'))
        r.execute(rev,'publish',dict(rule='policy',version=1))
        r.access_admin('project',team='co',scope='quality')
        for m in ('ada','ben'):r.access_admin('department-member',team='co',department='QA',member=m,enabled=True)
        r.access_admin('grant',team='co',subject_type='department',subject='QA',scope='quality',level='review')
        snap=r.access_admin('export-relations',team='co')
        image='openfga/openfga:v1.23.0'
        subprocess.run(['docker','run','--rm','--name',name,'-d','-p','127.0.0.1::8080',image,'run','--datastore-engine','memory','--playground-enabled=false'],check=True,stdout=subprocess.PIPE)
        try:
            mapping=subprocess.check_output(['docker','port',name,'8080/tcp'],text=True).strip()
            base='http://'+mapping
            def post(path,obj):
                q=request.Request(base+path,data=json.dumps(obj).encode(),headers={'Content-Type':'application/json'})
                try:
                    with request.urlopen(q,timeout=5) as resp:return json.load(resp)
                except error.HTTPError as e: raise ValueError(e.read().decode()[:800]) from e
            until=time.monotonic()+60
            while True:
                try: store=post('/stores',{'name':'temporary Bridge acceptance'})['id'];break
                except (OSError,error.URLError):
                    if time.monotonic()>=until:raise
                    time.sleep(.5)
            prefix='/stores/'+store
            ident=post(prefix+'/authorization-models',snap['authorization_model'])['authorization_model_id']
            post(prefix+'/write',{'writes':{'tuple_keys':snap['tuples']},'authorization_model_id':ident})
            target=snap['ids']['projects']['quality']
            def check(m,relation):
                return post(prefix+'/check',dict(authorization_model_id=ident,tuple_key=dict(user=snap['ids']['members'][m],relation=relation,object=target)))['allowed']
            assert check('ada','can_write') and not check('ada','can_review') and check('ben','can_review')
            os.environ['BRIDGE_FGA_CONFIG']=json.dumps({'co':{'endpoint':base,'store':store,'model':ident}})
            p=dict(scope='quality',rule='policy',version=1)
            assert r.execute(a,'rule-read',p)['text']=='Check approval'
            post(prefix+'/write',{'deletes':{'tuple_keys':[dict(user=snap['ids']['members']['ada'],relation='member',object=snap['ids']['departments']['QA'])]},'authorization_model_id':ident})
            try:r.execute(a,'rule-read',p)
            except RegistryError as e:assert e.status==403
            else:raise AssertionError('Binding ignored revoked OpenFGA grant')
            assert r.execute(rev,'rule-read',p)['status']=='active'
            r.revoke('co','ben')
            try:r.execute(rev,'rule-read',p)
            except RegistryError as e:assert e.status==401
            else:raise AssertionError('Local revocation ignored')
            print('Real OpenFGA accepted the native model, inherited writes, limited approvals, and denied the next Bridge read after remote grant removal.')
        finally:subprocess.run(['docker','stop','-t','1',name],stdout=subprocess.PIPE)
if __name__=='__main__':run()
