"""Isolated private-Blob adapter test; no remote credentials or writes."""
import json, os, datetime
from unittest.mock import patch
from requests import Response

class FakeBlob:
    def __init__(self):
        self.data = None
        self.rev = 0
    def response(self,status,body=None):
        r=Response();r.status_code=status
        if body is not None:r._content=json.dumps(body).encode()
        r.headers['ETag']=str(self.rev)
        return r
    def get(self,*args,**kwargs):
        return self.response(404) if self.data is None else self.response(200,self.data)
    def put(self,*args,**kwargs):
        h=kwargs['headers']
        if self.data is not None and h.get('x-if-match') != str(self.rev):
            return self.response(412,{'error':'conflict'})
        self.data=json.loads(kwargs['data'])
        self.rev+=1
        return self.response(200,{'etag':str(self.rev)})

fake=FakeBlob()
# Dummy fixture value, only parsed locally. All Blob HTTP calls are intercepted.
with patch.dict(os.environ,{'BLOB_READ_WRITE_TOKEN':'fixture_blob_rw_example_local'},clear=False), patch('requests.get',side_effect=fake.get), patch('requests.put',side_effect=fake.put):
    import app as a
    a.app.testing=True
    def send(c,path,data,status=200,method='POST'):
        c.get('/')
        with c.session_transaction() as s:token=s['token']
        r=c.open('/api/'+path,method=method,json=data,headers={'X-CSRF':token})
        assert r.status_code==status,(path,r.status_code,r.json)
        return r.json
    guest=a.app.test_client();admin=a.app.test_client()
    assert guest.get('/api/occupancy').status_code==401
    for c,name in [(guest,'guest'),(admin,'admin')]:
        send(c,'auth/register',dict(name=name,email=name+'@example.org',password='test-password-unique'))
    assert guest.get('/api/occupancy').status_code==403
    with a.app.test_request_context('/'):
        user=a.read('USER','admin@example.org');user['role']='admin';a.save(('USER',user))
    assert admin.get('/api/occupancy').json['total_rooms']==6
    q=dict(room='101',arrival=str(a.today()),departure=str(a.today()+datetime.timedelta(days=1)),guests=2,rate=4200)
    booking=send(guest,'stays',q,201)
    send(guest,'stays',q,409)
    assert admin.get('/api/occupancy').json['reserved_today']==1
    send(admin,'stays/'+booking['id'],{'status':'Checked in'},method='PATCH')
    assert admin.get('/api/occupancy').json['occupied_rooms']==1
    send(admin,'stays/'+booking['id'],{'status':'Checked out'},method='PATCH')
    assert admin.get('/api/occupancy').json['occupied_rooms']==0
    assert guest.get('/api/stays').json[0]['status']=='Checked out'
    assert fake.rev>0
    print('PASS mocked hosted private Blob persistence, conditional updates, role protection, double booking and occupancy')
