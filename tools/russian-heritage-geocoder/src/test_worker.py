import datetime as dt
import os
from pathlib import Path
import time
import unittest
from unittest.mock import patch
import geocode_worker as w


def cfg(p='geoapify', **kwargs):
    return w.Config(**{'name':p,'chunk':2,'delay':0,'chunk_delay':0,'chunks':1,'run_cap':10,'daily_cap':10,'ttl':24,'attempts':3,'endpoint':'https://example.org','key':'secret',**kwargs})


def row():
    return {'place_id':'test','input':{'city':'Beograd','address':'Cerska 31','name_sr':'Kuća','name':'Дом'},'queries':[], 'geoapify_response':[],'geoapify_attempts':0,'geoapify_status':'pending','updated_at':w.now()}


class FakeDB:
    def __init__(self): self.calls=[];self.count=0;self.released=False
    def save(self,r,p,owner,**fields): self.calls.append(fields);r.update(fields)
    def release(self,r,owner): self.released=True
    def usage(self,p): return {'today':self.count,'last':None}
    def reserve(self,c): self.count+=1;return self.count<=c.daily_cap


class Tests(unittest.TestCase):
    def test_fold(self): self.assertEqual(w.fold('ЂОРЂА  ЊЕГОША'),'đorđa njegoša')
    def test_house_suffix(self): self.assertEqual(w.split_address('Француска 16 а'),('Француска','16а'))
    def test_no_house(self): self.assertIsNone(w.split_address('Cerska bb'))
    def test_query_order(self): self.assertEqual(w.queries(row(),'geoapify')[0],'Cerska 31, Beograd, Serbia')
    def test_query_dedup(self):
        r=row();r['queries']=['Кућа, Beograd, Serbia','Kuća, Beograd, Serbia'];self.assertEqual(w.queries(r,'geoapify').count('Кућа, Beograd, Serbia'),1);self.assertNotIn('Kuća, Beograd, Serbia',w.queries(r,'geoapify'))
    def test_envelope_expiration(self):
        e=w.envelope('rgz','q',[],[],24);self.assertEqual(w.parse_time(e['expires_at'])-w.parse_time(e['fetched_at']),dt.timedelta(hours=24));self.assertEqual(w.completed([e]),{'q'})
    def test_retry_after(self): self.assertEqual(w.retry_after('120'),120);self.assertEqual(w.retry_after('invalid'),0)
    def test_radar_auth(self):
        p,h=w.request_spec(cfg('radar'),'x');self.assertEqual(h['Authorization'],'secret');self.assertNotIn('secret',str(p))
    def test_config_reject_public_nominatim(self):
        with patch.dict(os.environ,{'NOMINATIM_ENABLED':'true','NOMINATIM_URL':'https://nominatim.openstreetmap.org/search','NOMINATIM_AUTHORIZED_ENDPOINT':'true'},clear=True):
            with self.assertRaises(ValueError): w.configs()
    def test_public_limits(self):
        env=dict(NOMINATIM_ENABLED='true',NOMINATIM_TERMS_CONFIRMED='true',
                 NOMINATIM_AUTHORIZED_ENDPOINT='true',GEOCODER_USER_AGENT='RSLive test',
                 NOMINATIM_URL=w.PUBLIC_OSM,NOMINATIM_PUBLIC_CUTOFF='2026-01-01T00:00:00Z',
                 NOMINATIM_RUN_CAP='10',NOMINATIM_REQUEST_DELAY='20')
        with patch.dict(os.environ,env,clear=True):
            self.assertIsNotNone(w.configs()[-1].cutoff)
            for k,v in [('REQUEST_DELAY','19'),('RUN_CAP','11'),('DAILY_CAP','501'),('PUBLIC_CUTOFF','')]:
                with patch.dict(os.environ,{'NOMINATIM_'+k:v}):
                    with self.assertRaises(ValueError): w.configs()
    def test_persistent_empty_cache(self):
        d=FakeDB()
        d.cached_osm=lambda q:w.envelope('nominatim',q,[],[],720)
        r=dict(row(),nominatim_response=[],nominatim_attempts=0)
        with patch.object(w,'fetch') as f:
            w.process(d,cfg('nominatim',cutoff=w.now()),r,'owner',None,dict(requests=0,finished=0),time.monotonic()+30)
            f.assert_not_called()
        self.assertEqual(r['nominatim_status'],'empty')
        self.assertEqual(r['geoapify_status'],'pending')
    def test_delay_releases_lease(self):
        d=FakeDB()
        d.usage=lambda p:dict(today=1,last=w.now())
        with patch.object(w,'fetch') as f:
            due=w.process(d,cfg(delay=20),row(),'owner',None,dict(requests=0,finished=0),time.monotonic()+30)
            self.assertGreater(due,time.monotonic()+18)
            self.assertTrue(d.released)
            f.assert_not_called()
    def test_locationiq_ttl(self):
        with patch.dict(os.environ,{'LOCATIONIQ_ENABLED':'true','LOCATIONIQ_TERMS_CONFIRMED':'true','LOCATIONIQ_API_KEY':'x','LOCATIONIQ_RAW_TTL_HOURS':'48'},clear=True):
            with self.assertRaises(ValueError): w.configs()
    def test_provider_default_disabled(self):
        with patch.dict(os.environ,{},clear=True): self.assertEqual([c.name for c in w.configs()],['rgz'])
    def test_partial_resume(self):
        d=FakeDB();r=row();s={'requests':0,'finished':0,'blocked':False};end=time.monotonic()+30
        with patch.object(w,'fetch',return_value=({},[{'lat':1}])) as f:
            w.process(d,cfg(run_cap=1),r,'owner',None,s,end);self.assertEqual(d.count,1);self.assertTrue(d.released);self.assertEqual(len(r['geoapify_response']),1);self.assertEqual(r['geoapify_status'],'pending')
            s={'requests':0,'finished':0,'blocked':False};w.process(d,cfg(),r,'owner',None,s,end);self.assertEqual(r['geoapify_status'],'done');self.assertEqual(f.call_count,len(w.queries(r,'geoapify')))
    def test_empty(self):
        d=FakeDB();r=row();s={'requests':0,'finished':0,'blocked':False}
        with patch.object(w,'fetch',return_value=({},[])): w.process(d,cfg(),r,'owner',None,s,time.monotonic()+30)
        self.assertEqual(r['geoapify_status'],'empty');self.assertTrue(d.released)
    def test_429(self):
        d=FakeDB();r=row();s={'requests':0,'finished':0,'blocked':False};start=w.now()
        with patch.object(w,'fetch',side_effect=w.ProviderError('http_429',123,True)): w.process(d,cfg(),r,'owner',None,s,time.monotonic()+30)
        self.assertEqual(r['geoapify_status'],'retry');self.assertTrue(s['blocked']);self.assertGreaterEqual(r['geoapify_next_at'],start+dt.timedelta(seconds=123));self.assertEqual(d.count,1);self.assertTrue(d.released)
    def test_daily_cap(self):
        d=FakeDB();d.count=10;r=row();s={'requests':0,'finished':0,'blocked':False}
        with patch.object(w,'fetch') as f: w.process(d,cfg(),r,'owner',None,s,time.monotonic()+30);f.assert_not_called()
        self.assertEqual(r['geoapify_status'],'pending');self.assertTrue(d.released)
    def test_lost_lease(self):
        d=FakeDB();r=row();s={'requests':0,'finished':0,'blocked':False}
        with patch.object(d,'save',side_effect=w.LeaseLost),patch.object(w,'fetch') as f: w.process(d,cfg(),r,'owner',None,s,time.monotonic()+30);f.assert_not_called()
        self.assertTrue(d.released);self.assertEqual(d.count,0)
    def test_exact_cache_no_extra_request(self):
        d=FakeDB();r=row();s={'requests':0,'finished':0,'blocked':False}
        with patch.object(w,'fetch',return_value=({},[])) as f:
            w.process(d,cfg(),r,'owner',None,s,time.monotonic()+30);first=r['geoapify_response'];n=f.call_count
            r2=row();w.process(d,cfg(),r2,'owner',None,s,time.monotonic()+30);self.assertEqual(f.call_count,n);self.assertEqual(first,r2['geoapify_response'])
    def test_unknown_prior_raw_preserved(self):
        d=FakeDB();r=row();r['geoapify_response']=[{'legacy':True}];s={'requests':0,'finished':0,'blocked':False}
        with patch.object(w,'fetch') as f: w.process(d,cfg(),r,'owner',None,s,time.monotonic()+30);f.assert_not_called()
        self.assertEqual(r['geoapify_response'],[{'legacy':True}]);self.assertEqual(r['geoapify_status'],'failed')
    def test_scheduler_yields_and_resumes(self):
        class DB:
            def lock(self): return True
            def enqueue(self): return 0,0
            def cooldown(self,p): return None
            def claim(self,p,owner): return {'place_id':'sample'}
        calls=[]
        def step(db,c,row,owner,rgz,state,deadline):
            calls.append(c.name)
            if len(calls)==1: return time.monotonic()+0.01
            state['finished']+=1
        with patch.object(w,'process',side_effect=step):
            w.run(DB(),[cfg('nominatim',chunk=1),cfg('radar',chunk=1)],None,5)
        self.assertEqual(calls,['nominatim','radar','nominatim'])
    def test_scheduler_independent_provider_chunks(self):
        class SchedulerDB:
            def __init__(self): self.claims=[]
            def lock(self):return True
            def enqueue(self):return 0,0
            def cooldown(self,p):return None
            def claim(self,p,owner):self.claims.append(p);return {'place_id':str(len(self.claims))}
        d=SchedulerDB()
        def fake_process(db,c,r,o,rgz,s,deadline):s['requests']+=1;s['finished']+=1
        with patch.object(w,'process',side_effect=fake_process):w.run(d,[cfg('rgz',chunk=3,chunks=2),cfg('geoapify',chunk=1,chunks=2)],None,10)
        self.assertEqual(d.claims,['rgz']*3+['geoapify']+['rgz']*3+['geoapify'])


@unittest.skipUnless(os.getenv('TEST_RGZ_DB'),'set TEST_RGZ_DB to test actual supplied index')
class RGZTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.r=w.RGZ(os.environ['TEST_RGZ_DB'])
    @classmethod
    def tearDownClass(cls):cls.r.close()
    def lookup(self,a,c='Beograd'):return self.r.search({'address':a,'city':c})[0]
    def test_city(self):self.assertEqual(self.lookup('Hajduk Veljkova 37','Čačak')[0]['rgz_address_id'],5774622)
    def test_ambiguity(self):self.assertEqual(len(self.lookup('Kumanovska 12')),2)
    def test_municipality(self):self.assertEqual(len(self.lookup('Kumanovska 12','Beograd (Vračar)')),1)
    def test_suffix(self):self.assertEqual(self.lookup('Француска 16а')[0]['rgz_address_id'],3209773)
    def test_unestablished(self):self.assertEqual(self.lookup('Jove Ilića 16')[0]['established'],0)
    def test_missing(self):self.assertEqual(self.lookup('Botićeva 12'),[])

if __name__=='__main__':unittest.main()
