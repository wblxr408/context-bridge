"""Exercise actual Keycloak token introspection and Bridge revocation in an isolated local realm.
Requirements: Docker, Python cryptography. Neither configures a user's provider nor writes to a shared tenant.
"""
import base64, datetime, ipaddress, json, os, secrets, socket, subprocess, sys, tempfile, time, uuid
from pathlib import Path
from urllib import error,parse,request
from cryptography import x509
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'app'))
from org_rules import OrgRegistry, RegistryError

def run():
    with tempfile.TemporaryDirectory() as temp, socket.socket() as port_picker:
        d=Path(temp); port_picker.bind(('127.0.0.1',0));port=port_picker.getsockname()[1];port_picker.close()
        user_id=str(uuid.uuid4());secret=secrets.token_urlsafe(24);password=secrets.token_urlsafe(24)
        realm={'realm':'bridge','enabled':True,'sslRequired':'all','users':[{'id':user_id,'username':'ada','enabled':True,'email':'ada@example.test','emailVerified':True,'firstName':'Ada','lastName':'Test','credentials':[{'type':'password','value':password,'temporary':False}]}],
            'clients':[{'clientId':'bridge','secret':secret,'enabled':True,'protocol':'openid-connect','publicClient':False,'directAccessGrantsEnabled':True,
              'protocolMappers':[{'name':'bridge-audience','protocol':'openid-connect','protocolMapper':'oidc-audience-mapper',
                'config':{'included.client.audience':'bridge','access.token.claim':'true','introspection.token.claim':'true'}}]}]}
        (d/'bridge-realm.json').write_text(json.dumps(realm),'utf8')
        key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'localhost')]);now=datetime.datetime.now(datetime.timezone.utc)
        cert=(x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(x509.random_serial_number())
              .not_valid_before(now-datetime.timedelta(minutes=2)).not_valid_after(now+datetime.timedelta(days=1))
              .add_extension(x509.SubjectAlternativeName([x509.DNSName('localhost'),x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),False)
              .add_extension(x509.BasicConstraints(ca=True,path_length=None),True).sign(key,hashes.SHA256()))
        (d/'cert.pem').write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        (d/'key.pem').write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
        issuer='https://localhost:'+str(port)+'/realms/bridge'; name='bridge-identity-'+uuid.uuid4().hex[:12]
        image='quay.io/keycloak/keycloak:26.8.2'
        # Keep the registry and member secrets outside the mounted realm directory.
        with tempfile.TemporaryDirectory() as workspace:
            opts=['docker','run','--rm','-d','--name',name,'-p',f'127.0.0.1:{port}:8443']
            for src,target in [('bridge-realm.json','data/import/bridge-realm.json'),('key.pem','conf/tls.key'),('cert.pem','conf/tls.crt')]:
                opts+=['--mount',f'type=bind,source={d/src},target=/opt/keycloak/{target},readonly']
            opts += [image,'start-dev','--import-realm','--https-certificate-file=/opt/keycloak/conf/tls.crt','--https-certificate-key-file=/opt/keycloak/conf/tls.key','--hostname=https://localhost:'+str(port)]
            subprocess.run(opts,check=True,stdout=subprocess.PIPE)
            try:
                os.environ.update(SSL_CERT_FILE=str(d/'cert.pem'),BRIDGE_OIDC_ISSUER=issuer,BRIDGE_OIDC_AUDIENCE='bridge',BRIDGE_OIDC_CLIENT_ID='bridge',BRIDGE_OIDC_CLIENT_SECRET=secret)
                endpoint=issuer+'/protocol/openid-connect/token'
                req=request.Request(endpoint,data=parse.urlencode({'grant_type':'password','username':'ada','password':password,'client_id':'bridge','client_secret':secret}).encode())
                until=time.monotonic()+120
                while True:
                    try:
                        with request.urlopen(req,timeout=5) as resp:tokens=json.load(resp)
                        break
                    except error.HTTPError as e:
                        if e.code not in (404,502,503):raise RuntimeError('Keycloak rejected fixture sign-in: '+str(e.code)) from e
                    except (error.URLError,OSError):pass
                    if time.monotonic()>until:raise RuntimeError('Keycloak did not issue a token in the time allowed')
                    time.sleep(1)
                reg=OrgRegistry(Path(workspace)/'org.db');reg.enroll('demo','ada');reg.enroll('demo','ben')
                reg.access_admin('identity',team='demo',member='ada',issuer=issuer,subject=user_id)
                actual='oidc:'+tokens['access_token']
                assert reg.execute(actual,'view',{})['member']=='ada'
                os.environ['BRIDGE_OIDC_AUDIENCE']='another-service'
                try:reg.execute(actual,'view',{})
                except RegistryError as e:assert e.status==401
                else:raise AssertionError('Unrelated audience was accepted')
                os.environ['BRIDGE_OIDC_AUDIENCE']='bridge';reg.revoke('demo','ada')
                try:reg.execute(actual,'view',{})
                except RegistryError as e:assert e.status==401
                else:raise AssertionError('Revoked member could still read')
                print('Keycloak 26.8.2 issued and introspected a real user token over TLS. Bound user accepted, different audience and revoked membership denied.')
            finally:subprocess.run(['docker','stop','-t','1',name],stdout=subprocess.PIPE)
if __name__=='__main__':run()
