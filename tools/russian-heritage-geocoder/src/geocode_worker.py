#!/usr/bin/env python3
"""RSLive geocoder v2 recovery: one-shot scheduler, no writes to places."""
import argparse
import datetime as dt
import email.utils
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import time
import unicodedata
import uuid
from dataclasses import dataclass
from urllib.parse import urlparse

P = 'public.data_russian_heritage_places'
Q = 'public.data_russian_heritage_geocode_queue'
U = 'public.data_russian_heritage_geocode_usage'
PROVIDERS = ('rgz', 'geoapify', 'locationiq', 'nominatim', 'radar')
PUBLIC_OSM = 'https://nominatim.openstreetmap.org/search'
LOCK = 'rslive.heritage.geocoder.v2.recovered'
UTC = dt.timezone.utc
LOG = logging.getLogger('geocoder')
SNAPSHOT = "jsonb_build_object('city',p.city,'name',p.name,'address',p.address,'name_en',p.name_en,'name_sr',p.name_sr,'category',p.category,'place_updated_at',p.updated_at)"
ELIGIBLE = "p.coordinate_quality='missing' AND p.review_status='research' AND NOT p.is_public"
FRESH = "(q.input->>'place_updated_at')::timestamptz = p.updated_at"
FREE = "(q.processing_owner IS NULL OR q.processed_time IS NULL OR q.processed_time <= now()-interval '1 hour')"


def now(): return dt.datetime.now(UTC)
def iso(t): return t.isoformat()
def parse_time(v): return dt.datetime.fromisoformat(v.replace('Z', '+00:00'))
def flag(name, default=False):
    v = os.getenv(name)
    if v is None: return default
    if v.lower() in ('1','true','yes','on'): return True
    if v.lower() in ('0','false','no','off'): return False
    raise ValueError(f'Invalid boolean: {name}')


def number(name, default, low=0, high=None, cast=int):
    v = cast(os.getenv(name, str(default)))
    if not v >= low or (high is not None and not v <= high) or v == float('inf'):
        raise ValueError(f'Invalid value: {name}')
    return v


def load_env(path):
    # No shell execution, no variable interpolation, no overriding environment.
    if not path.exists(): return
    for line in path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#'): continue
        k, sep, v = line.partition('=')
        if not sep or not re.fullmatch(r'[A-Z][A-Z0-9_]*', k.strip()):
            raise ValueError('Invalid .env syntax')
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"): v = v[1:-1]
        os.environ.setdefault(k.strip(), v)


@dataclass(frozen=True)
class Config:
    name: str
    chunk: int
    delay: float
    chunk_delay: float
    chunks: int
    run_cap: int
    daily_cap: int
    ttl: int
    attempts: int
    endpoint: str
    key: str
    cutoff: dt.datetime | None = None


def configs():
    # Conservative operator-selected defaults, NOT claims about provider plans.
    defaults = {
        'rgz': (100, 0, 0, 5, 500, 0, 720, ''),
        'geoapify': (20, 1, 20, 4, 200, 500, 720, 'https://api.geoapify.com/v1/geocode/search'),
        'locationiq': (20, 1, 20, 4, 200, 500, 24, 'https://eu1.locationiq.com/v1/search'),
        'nominatim': (10, 2, 30, 3, 90, 200, 720, ''),
        'radar': (10, 1, 30, 3, 90, 200, 168, 'https://api.radar.io/v1/geocode/forward'),
    }
    result = []
    for p, (chunk, delay, gap, chunks, run, daily, ttl, endpoint) in defaults.items():
        k = p.upper() + '_'
        if not flag(k+'ENABLED', p == 'rgz'): continue
        url = os.getenv(k+'URL', endpoint)
        cutoff = None
        key = os.getenv(k+'API_KEY', '')
        if p != 'rgz':
            if not url or urlparse(url).scheme != 'https' or not urlparse(url).hostname or urlparse(url).username or urlparse(url).query or urlparse(url).fragment: raise ValueError(f'{p}: HTTPS endpoint without embedded credentials/query required')
            if p == 'nominatim':
                if not flag('NOMINATIM_AUTHORIZED_ENDPOINT'): raise ValueError('Nominatim requires authorized endpoint')
                if urlparse(url).hostname.lower().rstrip('.') == 'nominatim.openstreetmap.org':
                    if url != PUBLIC_OSM or not os.getenv('NOMINATIM_PUBLIC_CUTOFF'):
                        raise ValueError('Nominatim requires explicit one-time cutoff')
                    cutoff = parse_time(os.environ['NOMINATIM_PUBLIC_CUTOFF'])
                    if cutoff.tzinfo is None or cutoff > now():
                        raise ValueError('Nominatim requires a past timestamp with timezone')
                if not os.getenv('GEOCODER_USER_AGENT'): raise ValueError('Set identifiable GEOCODER_USER_AGENT')
            elif not key: raise ValueError(f'{p}: API key required')
            if not flag(k+'TERMS_CONFIRMED'): raise ValueError(f'{p}: confirm permitted use and retention first')
        result.append(Config(p, number(k+'CHUNK_SIZE',chunk,1,500),number(k+'REQUEST_DELAY',delay,0,300,float),number(k+'CHUNK_DELAY',gap,0,3600,float),number(k+'MAX_CHUNKS',chunks,1,1000),number(k+'RUN_CAP',run,1,100000),number(k+'DAILY_CAP',daily,0 if p=='rgz' else 1,1000000),number(k+'RAW_TTL_HOURS',ttl,1,36 if p=='locationiq' else 696 if p=='radar' else 720),number(k+'MAX_ATTEMPTS',5,1,50),url,key,cutoff))
        if cutoff and (result[-1].delay < 20 or result[-1].run_cap > 10 or result[-1].daily_cap > 500):
            raise ValueError('Nominatim requires delay >=20s, run cap <=10 and daily cap <=500')
    return result


C = 'абвгдђежзијклљмнњопрстћуфхцчџш'
L = 'a b v g d đ e ž z i j k l lj m n nj o p r s t ć u f h c č dž š'.split()
MAP = str.maketrans(dict(zip(C,L)))
def fold(v): return ' '.join(unicodedata.normalize('NFC',v).casefold().translate(MAP).split()) if v is not None else None


def split_address(address):
    # Only exact street + house, preserve letters, compound numbers; no guess.
    if not address: return None
    m = re.fullmatch(r'(.+?)\s+(\d+(?:\s*[a-zа-яђћčćžšđ])?(?:[-/]\d+[a-zа-яђћčćžšđ]?)?)\s*', address.strip(), re.I)
    return (m[1].strip(), re.sub(r'\s+', '', m[2])) if m else None


class RGZ:
    def __init__(self,path):
        self.db = sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)
        self.db.row_factory=sqlite3.Row
        self.db.create_function('fold',1,fold,deterministic=True)
        self.db.execute('SELECT lat_e6,lon_e6,established FROM addresses LIMIT 1').fetchone()
        # Cache street+municipality/settlement mapping once per process.
        self.streets = {}
        for r in self.db.execute('SELECT s.id,m.name municipality,n.name settlement,s.name street FROM streets s JOIN settlements n ON n.id=s.settlement_id JOIN municipalities m ON m.id=n.municipality_id'):
            self.streets.setdefault(fold(r['street']), []).append(dict(r))
    def search(self, inp):
        addr=split_address(inp.get('address'))
        if not addr or not inp.get('city'): return [], 'no_exact_street_house_or_city'
        street,house=addr
        city=fold(inp['city']); par=re.fullmatch(r'(.+?)\s*\(([^)]+)\)',city)
        locality,mun=(par[1].strip(),par[2].strip()) if par else (city,None)
        ids=[]
        for r in self.streets.get(fold(street),[]):
            s,m=fold(r['settlement']),fold(r['municipality'])
            # Beograd has municipal subdivisions in the official registry. Do not collapse matches.
            if locality in (s,m) or (locality=='beograd' and s.startswith('beograd')):
                if mun is None or mun==m: ids.append(r['id'])
        out=[]
        for sid in ids:
            for r in self.db.execute('''SELECT a.id rgz_address_id,m.name municipality,n.name settlement,s.name street,s.rgz_id rgz_street_id,a.house_number,k.id cadastral_id,k.name cadastral_municipality,a.parcel,a.parcel_part,a.lat_e6/1000000.0 latitude,a.lon_e6/1000000.0 longitude,a.established FROM addresses a JOIN streets s ON s.id=a.street_id JOIN settlements n ON n.id=s.settlement_id JOIN municipalities m ON m.id=n.municipality_id LEFT JOIN cadastral_municipalities k ON k.id=a.cadastral_id WHERE a.street_id=? AND replace(fold(a.house_number),' ','')=? ORDER BY a.id''',(sid,fold(house))):
                out.append(dict(r))
        return out, 'exact_address_lookup'
    def close(self): self.db.close()


def queries(row, p):
    i=row['input']; city=(i.get('city') or '').strip(); address=(i.get('address') or '').strip()
    if p=='rgz': return [json.dumps({'city':city,'address':address},ensure_ascii=False,sort_keys=True)]
    candidates = list(row['queries'] or [])
    for name in (i.get('name_sr'),i.get('name_en'),i.get('name')):
        if name: candidates.append(', '.join(x for x in (name.strip(),city,'Serbia') if x))
    if address: candidates.insert(0, ', '.join(x for x in (address,city,'Serbia') if x))
    # Explicit queries take precedence after exact address; avoid cross-script duplicates.
    seen=set(); result=[]
    for q in candidates:
        q=' '.join(q.split())
        if q and fold(q) not in seen: seen.add(fold(q));result.append(q)
    return result[:number('MAX_QUERIES_PER_PLACE',4,1,20)]


def completed(responses):
    return {r['query'] for r in responses if isinstance(r,dict) and isinstance(r.get('query'),str) and isinstance(r.get('expires_at'),str) and parse_time(r['expires_at'])>now() and 'candidates' in r}


def envelope(p,q,raw,candidates,ttl,reason=None):
    t=now()
    return {'provider':p,'query':q,'fetched_at':iso(t),'expires_at':iso(t+dt.timedelta(hours=ttl)),'candidates':candidates,'response':raw,**({'note':reason} if reason else {})}


class ProviderError(Exception):
    def __init__(self,code,retry_after=0,global_scope=False,permanent=False):
        self.code=code;self.retry_after=retry_after;self.global_scope=global_scope;self.permanent=permanent


def retry_after(value):
    if not value: return 0
    try: return max(0,int(value))
    except ValueError:
        try: return max(0,int((email.utils.parsedate_to_datetime(value)-now()).total_seconds()))
        except (ValueError,TypeError,OverflowError): return 0


def request_spec(c,q):
    p=c.name
    if p=='nominatim': params={'q':q,'format':'jsonv2','addressdetails':1,'countrycodes':'rs','limit':10}
    elif p=='locationiq': params={'q':q,'format':'json','addressdetails':1,'countrycodes':'rs','limit':10,'key':c.key}
    elif p=='geoapify': params={'text':q,'filter':'countrycode:rs','format':'json','limit':10,'apiKey':c.key}
    elif p=='radar': params={'query':q,'country':'RS','layers':'place,address,coarse'}
    else: raise ValueError(p)
    headers={'Accept':'application/json','User-Agent':os.getenv('GEOCODER_USER_AGENT','RSLive-heritage-geocoder/2')}
    if p=='radar': headers['Authorization']=c.key
    return params,headers


def fetch(c,q):
    import requests
    params,headers=request_spec(c,q)
    try:
        # Do not follow redirects with credentials. Never log URLs or response errors.
        with requests.get(c.endpoint,params=params,headers=headers,timeout=(10,25),allow_redirects=False) as r:
            code=r.status_code
            if code==404 and c.name=='locationiq':
                try: body=r.json()
                except ValueError: raise ProviderError('http_404',3600,True)
                if isinstance(body,dict) and 'unable to geocode' in str(body.get('error','')).lower(): return body,[]
                raise ProviderError('http_404',3600,True)
            if code==429: raise ProviderError('http_429',max(60,retry_after(r.headers.get('Retry-After'))),True)
            if code in (401,403,402): raise ProviderError(f'http_{code}',3600,True)
            if code>=500: raise ProviderError(f'http_{code}',max(60,retry_after(r.headers.get('Retry-After'))),True)
            if code!=200: raise ProviderError(f'http_{code}',3600,True)
            try: raw=r.json()
            except ValueError: raise ProviderError('invalid_json',300,True)
    except requests.RequestException: raise ProviderError('network_error',60,True) from None
    if c.name in ('nominatim','locationiq'): arr=raw
    elif c.name=='geoapify': arr=raw.get('results') if isinstance(raw,dict) else None
    else: arr=raw.get('addresses') if isinstance(raw,dict) else None
    if not isinstance(arr,list) or any(not isinstance(x,dict) for x in arr): raise ProviderError('unexpected_response',300,True)
    # API responses may contain provider metadata; do not echo credentials if returned.
    def scrub(v):
        if isinstance(v,dict): return {k:scrub(x) for k,x in v.items() if k.lower() not in ('apikey','api_key','key','authorization','token','access_token')}
        if isinstance(v,list): return [scrub(x) for x in v]
        if isinstance(v,str) and c.key: return v.replace(c.key,'[redacted]')
        return v
    return scrub(raw),scrub(arr)


class DB:
    def __init__(self,dsn):
        import psycopg
        from psycopg.rows import dict_row
        from psycopg.types.json import Jsonb
        self.Jsonb=Jsonb
        from psycopg.conninfo import conninfo_to_dict
        params=conninfo_to_dict(dsn)
        if params.get('sslmode','require') not in ('require','verify-ca','verify-full'): raise ValueError('TLS sslmode must be require, verify-ca or verify-full')
        params.setdefault('sslmode','require')
        if str(params.get('port','5432'))=='6543': raise ValueError('Use session pooler or direct connection')
        self.conn=psycopg.connect(**{**params,'autocommit':True,'row_factory':dict_row,'connect_timeout':15,'application_name':'rslive_heritage_geocoder_v2'})
        self.conn.execute('SET statement_timeout = 30000')
        self.conn.execute('SET lock_timeout = 5000')
    def exec(self,sql,params=()): return self.conn.execute(sql,params)
    def one(self,sql,params=()): return self.exec(sql,params).fetchone()
    def lock(self): return self.one('SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS ok',(LOCK,))['ok']
    def close(self): self.conn.close()
    def enqueue(self):
        inserted=self.exec(f'''INSERT INTO {Q}(place_id,input) SELECT p.id,{SNAPSHOT} FROM {P} p WHERE {ELIGIBLE} ON CONFLICT(place_id) DO NOTHING''').rowcount
        unused=' AND '.join(f"q.{p}_attempts=0 AND q.{p}_status='pending' AND jsonb_array_length(q.{p}_response)=0" for p in PROVIDERS)
        refreshed=self.exec(f'''UPDATE {Q} q SET input={SNAPSHOT},updated_at=clock_timestamp() FROM {P} p WHERE p.id=q.place_id AND {ELIGIBLE} AND q.review_status='pending' AND {FREE} AND {unused} AND q.input IS DISTINCT FROM {SNAPSHOT}''').rowcount
        return inserted,refreshed
    def cached_osm(self, query):
        # Reuse positive and negative answers across processes, without extending TTL.
        hit = self.one(f'''SELECT item FROM {Q} q
            CROSS JOIN LATERAL jsonb_array_elements(q.nominatim_response) item
            WHERE item->>'endpoint'=%s AND item->>'query'=%s
            AND item ? 'candidates' AND (item->>'expires_at')::timestamptz > now()
            ORDER BY item->>'fetched_at' DESC LIMIT 1''', (PUBLIC_OSM,query))
        return hit['item'] if hit else None
    def claim(self,p,owner,cutoff=None):
        scope = 'AND q.created_at <= %s' if cutoff else ''
        args = (cutoff,owner) if cutoff else (owner,)
        return self.one(f'''WITH pick AS (SELECT q.place_id FROM {Q} q JOIN {P} p ON p.id=q.place_id WHERE {ELIGIBLE} AND {FRESH} AND {FREE} AND q.review_status='pending' AND q.{p}_status IN ('pending','retry') AND q.{p}_next_at<=now() {scope} ORDER BY q.priority DESC,q.created_at,q.place_id LIMIT 1 FOR UPDATE OF q SKIP LOCKED) UPDATE {Q} q SET processing_owner=%s,processed_time=clock_timestamp(),updated_at=clock_timestamp() FROM pick WHERE q.place_id=pick.place_id RETURNING q.*''',args)
    def save(self,row,p,owner,**fields):
        allowed={f'{p}_{s}' for s in ('response','status','attempts','next_at','error')}
        if not fields.keys()<=allowed: raise ValueError('unexpected fields')
        sets=', '.join(f'{k}=%s' for k in fields)
        vals=[self.Jsonb(v) if k.endswith(('_response','_error')) and v is not None else v for k,v in fields.items()]
        fresh=self.one(f'''UPDATE {Q} q SET {sets+', ' if sets else ''}processed_time=clock_timestamp(),updated_at=clock_timestamp() WHERE q.place_id=%s AND q.processing_owner=%s AND q.updated_at=%s AND q.processed_time>now()-interval '1 hour' AND q.review_status='pending' AND EXISTS (SELECT 1 FROM {P} p WHERE p.id=q.place_id AND {ELIGIBLE} AND {FRESH}) RETURNING q.*''',(*vals,row['place_id'],owner,row['updated_at']))
        if not fresh: raise LeaseLost()
        row.update(fresh)
    def release(self,row,owner):
        # Even if source changed, release ONLY our lease with matching optimistic version.
        self.exec(f'UPDATE {Q} SET processing_owner=NULL,processed_time=NULL,updated_at=clock_timestamp() WHERE place_id=%s AND processing_owner=%s AND updated_at=%s',(row['place_id'],owner,row['updated_at']))
    def cooldown(self,p):
        r=self.one(f"SELECT max({p}_next_at) AS until FROM {Q} WHERE {p}_error->>'scope'='provider' AND {p}_next_at>now()")
        return r['until']
    def usage(self,p):
        return self.one(f"SELECT coalesce(sum(requests) FILTER(WHERE day=(now() AT TIME ZONE 'UTC')::date),0) AS today,max(last_request_at) AS last FROM {U} WHERE provider=%s",(p,))
    def reserve(self,c):
        # Durable UTC accounting BEFORE I/O. Crash may overcount, never undercount.
        return self.one(f'''INSERT INTO {U} AS u(provider,day,requests,last_request_at) VALUES(%s,(now() AT TIME ZONE 'UTC')::date,1,clock_timestamp()) ON CONFLICT(provider,day) DO UPDATE SET requests=u.requests+1,last_request_at=clock_timestamp() WHERE u.requests<%s RETURNING requests''',(c.name,c.daily_cap)) is not None


class LeaseLost(Exception): pass
class BudgetStop(Exception): pass


def process(db,c,row,owner,rgz,state,deadline):
    p=c.name; rs=list(row[p+'_response']); qs=queries(row,p)
    try:
        if any(not isinstance(x,dict) or not all(k in x for k in ('query','expires_at','candidates')) for x in rs):
            db.save(row,p,owner,**{p+'_status':'failed',p+'_error':{'message':'unrecognized prior raw envelope; manual assessment required','at':iso(now())}});return
        done=completed(rs)
        if any(isinstance(x,dict) and 'expires_at' in x and parse_time(x['expires_at'])<=now() for x in rs):
            # Do not silently re-fetch purged/expired responses.
            db.save(row,p,owner,**{p+'_status':'failed',p+'_error':{'message':'partial raw expired; manual requeue required','at':iso(now())}});return
        for q in qs:
            if q in done: continue
            if time.monotonic()>=deadline: raise BudgetStop()
            cached=state.setdefault('cache',{}).get(q) if p!='rgz' else None
            if c.cutoff and not cached:
                cached=db.cached_osm(q)
            if cached and parse_time(cached['expires_at'])>now():
                rs.append(cached)
                db.save(row,p,owner,**{p+'_response':rs,p+'_error':None})
                continue
            if state['requests']>=c.run_cap: raise BudgetStop()
            if p!='rgz':
                usage=db.usage(p)
                if usage['today']>=c.daily_cap: raise BudgetStop()
                wait=max(0,c.delay-(now()-usage['last']).total_seconds()) if usage['last'] else 0
                if time.monotonic()+wait>=deadline: raise BudgetStop()
                if wait:
                    # Yield to other providers and release this lease in finally.
                    return time.monotonic()+wait
            db.save(row,p,owner) # renew and re-check source immediately before call
            if p!='rgz' and not db.reserve(c): raise BudgetStop()
            state['requests']+=1
            try:
                if p=='rgz':
                    candidates,reason=rgz.search(row['input']);raw={'matches':candidates,'point_type':'official address point, not building outline','note':reason}
                else: raw,candidates=fetch(c,q);reason=None
            except ProviderError as e:
                attempts=row[p+'_attempts']+1
                delay=max(e.retry_after,min(3600,60*2**min(attempts-1,6)))
                db.save(row,p,owner,**{p+'_attempts':attempts,p+'_status':'failed' if attempts>=c.attempts or e.permanent else 'retry',p+'_next_at':now()+dt.timedelta(seconds=delay),p+'_error':{'code':e.code,'scope':'provider' if e.global_scope else 'place','at':iso(now())}})
                if e.global_scope: state['blocked']=True
                LOG.warning('%s %s: %s; cooldown %ss',p,row['place_id'],e.code,delay);return
            item=envelope(p,q,raw,candidates,c.ttl,reason)
            if c.cutoff:
                item['endpoint']=PUBLIC_OSM
                item['attribution']='© OpenStreetMap contributors (ODbL) https://www.openstreetmap.org/copyright'
            rs.append(item)
            if p!='rgz': state['cache'][q]=item
            db.save(row,p,owner,**{p+'_response':rs,p+'_error':None})
        status='done' if any(r.get('candidates') for r in rs if isinstance(r,dict)) else 'empty'
        db.save(row,p,owner,**{p+'_status':status,p+'_attempts':row[p+'_attempts']+1,p+'_error':None})
        state['finished']+=1
        LOG.info('%s %s %s (%s queries)',p,row['place_id'],status,len(qs))
    except BudgetStop: state['blocked']=True
    except LeaseLost: LOG.warning('%s %s lost lease or stale snapshot; no overwrite',p,row['place_id'])
    finally: db.release(row,owner)


def run(db,cs,rgz,max_seconds):
    if not db.lock(): LOG.info('Another recovered v2 run is active');return
    LOG.info('enqueue inserted=%s refreshed=%s',*db.enqueue())
    owner=uuid.uuid4();deadline=time.monotonic()+max_seconds
    states={c.name:{'requests':0,'finished':0,'chunks':0,'blocked':False,'due':0.0} for c in cs}
    # Round robin per-provider chunks; no global row chunk and no global delay.
    while time.monotonic()<deadline:
        active=[c for c in cs if not states[c.name]['blocked'] and states[c.name]['chunks']<c.chunks and states[c.name]['requests']<c.run_cap]
        if not active: break
        for c in active:
            s=states[c.name]
            if time.monotonic()>=deadline: break
            if time.monotonic()<s['due']: continue
            if c.name!='rgz' and db.cooldown(c.name): s['blocked']=True;continue
            remaining=s.get('remaining',c.chunk)
            while remaining:
                if s['blocked'] or time.monotonic()>=deadline or s['requests']>=c.run_cap: break
                row=db.claim(c.name,owner,c.cutoff) if c.cutoff else db.claim(c.name,owner)
                if not row: s['blocked']=True;break
                due=process(db,c,row,owner,rgz,s,deadline)
                if due is not None:
                    s['due']=due
                    break
                remaining-=1
            if remaining:
                s['remaining']=remaining
            else:
                s.pop('remaining',None)
                s['chunks']+=1
                s['due']=time.monotonic()+c.chunk_delay
        active=[states[c.name]['due'] for c in cs if not states[c.name]['blocked'] and states[c.name]['chunks']<c.chunks and states[c.name]['requests']<c.run_cap]
        if active: time.sleep(max(0,min(min(active)-time.monotonic(),deadline-time.monotonic(),5)))
    LOG.info('Run summary: %s',json.dumps({p:{k:v for k,v in state.items() if k!='cache'} for p,state in states.items()}))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env',type=Path,default=Path(__file__).with_name('.env'))
    parser.add_argument('--check',action='store_true',help='read-only database and RGZ preflight; no API calls')
    parser.add_argument('--only',choices=PROVIDERS)
    args=parser.parse_args();logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    db=rgz=None
    try:
        load_env(args.env);cs=[c for c in configs() if args.only is None or args.only==c.name]
        if not cs: raise ValueError('No enabled provider selected')
        dsn=os.environ.get('DATABASE_URL')
        if not dsn: raise ValueError('DATABASE_URL required')
        if any(c.name=='rgz' for c in cs): rgz=RGZ(os.getenv('RGZ_DB',str(Path(__file__).with_name('rgz_geocoder.sqlite'))))
        db=DB(dsn)
        # Transaction pooler is incompatible with a session advisory lock.
        if db.conn.info.port==6543: raise ValueError('Use direct connection or session pooler, not transaction pooler')
        if args.check:
            print(json.dumps(db.one(f'''SELECT (SELECT count(*) FROM {P} WHERE coordinate_quality='missing' AND review_status='research' AND NOT is_public) AS missing,(SELECT count(*) FROM {Q} WHERE review_status='pending') AS pending,(SELECT count(*) FROM {U}) AS usage_rows'''),default=str));print('Enabled:',', '.join(c.name for c in cs));return 0
        run(db,cs,rgz,number('MAX_RUN_SECONDS',240,10,3300));return 0
    except KeyboardInterrupt: return 130
    except Exception as e:
        # Do not dump tracebacks with DSN/API credentials.
        LOG.error('Worker failed (%s). Check configuration, DB access and schema.',type(e).__name__)
        if isinstance(e,ValueError) and str(e).startswith(('Invalid boolean:', 'Invalid value:', 'Invalid .env', 'Nominatim requires', 'Set identifiable', 'No enabled', 'DATABASE_URL required', 'TLS sslmode', 'Use session pooler')): LOG.error('%s',str(e))
        return 1
    finally:
        if rgz: rgz.close()
        if db: db.close()


if __name__=='__main__': raise SystemExit(main())
