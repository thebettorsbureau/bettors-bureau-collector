"""NCAAB lines export, v2 (Dec 24 2026, Change 28: closing-line repair + no public publication).
From the collector's Supabase snapshots -> one row per game: OPENER, and the TRUE CLOSE = the last eligible PREGAME
observation before the game's VERIFIED start. Spread (home) + moneyline (home/away).

Definitions (shared market-data standard, see docs: Market Data Definitions, Dec 24):
  verified start  = earliest of: the scheduled start (live_games.start_time), the first in-game score capture
                    (live_scores), the first in-game consensus odds capture (live_odds.is_live, book 15 home ML). Game-specific.
  eligible obs    = live_odds rows with is_live = false AND captured_at < verified start. Rows are stored on change, so the
                    last eligible row is the market as it stood at the start. Post-start rows are never used, even when
                    flagged is_live = false (they exist: Dec 24 audit).
  opener          = first eligible obs, book 30 (AN opener) else book 15 (consensus), per field.
  close           = last eligible obs, book 15 (consensus), per field. Missing -> empty (never filled from later rows).
  close_final     = 1 once the verified start has passed (before that the close columns hold the latest pregame line).
Publication: the file is NOT committed to this (public) repository any more. Rows for games starting in the last
LOOKBACK_H hours (default 96) and the next AHEAD_H hours (default 36) are sent to the private engine repository by
workflow_dispatch (ncaab_lines_ingest.yml), gzip+base64, in parts of <= 60,000 characters. Nothing is printed.
env: SUPABASE_URL, SUPABASE_KEY, ENGINE_PAT; optional SINCE / UNTIL (YYYY-MM-DD; rebuild window, e.g. one month per run), LOOKBACK_H, AHEAD_H"""
import os, io, csv, gzip, base64, json, time, requests, datetime as dt
import sys, traceback
def _hook(t, e, tb):   # failures are reported as annotations (run logs are not readable from our tooling); no secrets in messages
    print(f"::error title=ncaab export::{t.__name__}: {str(e)[:300]} at line {traceback.extract_tb(tb)[-1].lineno}", flush=True)
sys.excepthook=_hook
def die(msg):
    print(f"::error title=ncaab export::{msg}", flush=True); raise SystemExit(1)
from zoneinfo import ZoneInfo
SB_URL=(os.environ.get('SUPABASE_URL') or 'https://qkvkupbekkozhmqqvxqh.supabase.co').rstrip('/'); KEY=os.environ['SUPABASE_KEY']
SB={'apikey':KEY,'Authorization':f'Bearer {KEY}'}
ENGINE='thebettorsbureau/bettors-bureau-nba-engine'; PAT=os.environ.get('ENGINE_PAT','')
NOW=dt.datetime.now(dt.timezone.utc)
LB=float(os.environ.get('LOOKBACK_H') or 96); AH=float(os.environ.get('AHEAD_H') or 36)
SINCE=os.environ.get('SINCE') or ''
UNTIL=os.environ.get('UNTIL') or ''
FROM=(dt.datetime.fromisoformat(SINCE+'T00:00:00+00:00') if SINCE else NOW-dt.timedelta(hours=LB))
TO=(dt.datetime.fromisoformat(UNTIL+'T00:00:00+00:00') if UNTIL else NOW+dt.timedelta(hours=AH))
FIELDS=['game_id','date_et','start_utc','home','away','open_spread_home','close_spread_home','open_ml_home','open_ml_away','close_ml_home','close_ml_away',
        'first_seen_utc','home_score','away_score',
        'start_verified_utc','start_source','close_final','close_captured_utc','close_mins_before_start','open_captured_utc','definition']
def get(table,params):
    """Stable paging: a total ORDER BY is always set (Range offsets without an order skip rows while the collector inserts)."""
    out=[]; off=0; p=dict(params); p.setdefault('order','game_id.asc,id.asc')   # game_id first: keeps PostgREST on the game index (order=id alone scanned the pkey and timed out)
    while True:
        for k in range(4):
            try:
                r=requests.get(f'{SB_URL}/rest/v1/{table}',params=p,headers={**SB,'Range':f'{off}-{off+999}'},timeout=120); r.raise_for_status(); break
            except Exception:
                if k==3: raise
                time.sleep(5*(k+1))
        rows=r.json(); out+=rows
        if len(rows)<1000: return out
        off+=1000
ts=lambda s: dt.datetime.fromisoformat(s.replace('Z','+00:00'))
G=get('live_games',{'select':'game_id,start_time,home_team,away_team,status,home_score,away_score','sport':'eq.ncaab',
                    'and':f'(start_time.gte.{FROM.isoformat(timespec="seconds")},start_time.lt.{TO.isoformat(timespec="seconds")})','order':'game_id.asc'})
G=[g for g in G if g.get('start_time')]
ids=[g['game_id'] for g in G]; O=[]; S={}; L={}
for i in range(0,len(ids),25):
    chunk=','.join(str(x) for x in ids[i:i+25])
    O+=get('live_odds',{'select':'id,game_id,book_id,market,side,value,odds,captured_at','game_id':f'in.({chunk})','book_id':'in.(15,30)',
                        'market':'in.(spread,moneyline)','is_live':'eq.false','sport':'eq.ncaab'})
    for r in get('live_scores',{'select':'id,game_id,captured_at','game_id':f'in.({chunk})','sport':'eq.ncaab'}):
        c=ts(r['captured_at']); S[r['game_id']]=min(S.get(r['game_id'],c),c)
    # first in-game odds capture: consensus home-moneyline in-game rows (one per change; chunked, ordered)
    for r in get('live_odds',{'select':'id,game_id,captured_at','game_id':f'in.({chunk})','sport':'eq.ncaab','is_live':'eq.true',
                              'book_id':'eq.15','market':'eq.moneyline','side':'eq.home'}):
        c=ts(r['captured_at']); L[r['game_id']]=min(L.get(r['game_id'],c),c)
O.sort(key=lambda o:(o['captured_at'],o['id'])); by={}
for o in O: by.setdefault(o['game_id'],[]).append(o)
ET=ZoneInfo('America/New_York'); rows=[]
for g in G:
    sched=ts(g['start_time']); cands=[(sched,'scheduled')]+[(x,n) for x,n in ((S.get(g['game_id']),'first_score'),(L.get(g['game_id']),'first_live_odds')) if x]
    vs,src=min(cands,key=lambda c:c[0]); cut=min(vs,NOW)
    pre=[o for o in by.get(g['game_id'],[]) if ts(o['captured_at'])<cut]
    def pick(book,mk,side,f,last):
        x=[o for o in pre if o['book_id']==book and o['market']==mk and o['side']==side and o[f] is not None]
        return (x[-1] if last else x[0]) if x else None
    def op(mk,side,f):
        o=pick(30,mk,side,f,False) or pick(15,mk,side,f,False); return o
    v=lambda o,f: None if o is None else o[f]
    osp,omh,oma=op('spread','home','value'),op('moneyline','home','odds'),op('moneyline','away','odds')
    csp,cmh,cma=pick(15,'spread','home','value',True),pick(15,'moneyline','home','odds',True),pick(15,'moneyline','away','odds',True)
    cl=[o for o in (csp,cmh,cma) if o]; lastc=max((ts(o['captured_at']) for o in cl),default=None)
    opn=[o for o in (osp,omh,oma) if o]; firsto=min((ts(o['captured_at']) for o in opn),default=None)
    rows.append({'game_id':g['game_id'],'date_et':sched.astimezone(ET).strftime('%Y-%m-%d'),'start_utc':g['start_time'],'home':g['home_team'],'away':g['away_team'],
       'open_spread_home':v(osp,'value'),'close_spread_home':v(csp,'value'),'open_ml_home':v(omh,'odds'),'open_ml_away':v(oma,'odds'),
       'close_ml_home':v(cmh,'odds'),'close_ml_away':v(cma,'odds'),'first_seen_utc':pre[0]['captured_at'] if pre else None,
       'home_score':g.get('home_score'),'away_score':g.get('away_score'),'start_verified_utc':vs.isoformat(),'start_source':src,
       'close_final':int(vs<=NOW),'close_captured_utc':lastc.isoformat() if lastc else None,
       'close_mins_before_start':round((vs-lastc).total_seconds()/60,1) if lastc and vs<=NOW else None,
       'open_captured_utc':firsto.isoformat() if firsto else None,'definition':'v2'})
rows.sort(key=lambda r:(r['date_et'],str(r['game_id'])))
# --- hand over to the private engine repo (no file in this public repo; nothing printed but counts)
parts=[]; cur=[]
def enc(rs):
    b=io.StringIO(); w=csv.DictWriter(b,fieldnames=FIELDS); w.writeheader(); w.writerows(rs)
    return base64.b64encode(gzip.compress(b.getvalue().encode())).decode()
for r in rows:
    cur.append(r)
    if len(enc(cur))>60000: cur.pop(); parts.append(enc(cur)); cur=[r]
if cur: parts.append(enc(cur))
run=os.environ.get('GITHUB_RUN_ID','local')
print(f"::notice title=ncaab export::games {len(rows)} | parts {len(parts)} | window {FROM.date()} -> {TO.date()}",flush=True)
if not PAT: die('ENGINE_PAT missing: nothing sent')
GH={'Authorization':f'Bearer {PAT}','Accept':'application/vnd.github+json'}
WF=f'https://api.github.com/repos/{ENGINE}/actions/workflows/ncaab_lines_ingest.yml'
def wait_done(after):
    """Parts are sent one at a time: wait for the engine's ingest run of this part to finish (a concurrency group keeps
    only one pending run, so sending all parts at once would drop some)."""
    for _ in range(80):
        time.sleep(15)
        rs=requests.get(f'{WF}/runs',headers=GH,params={'per_page':5,'event':'workflow_dispatch'},timeout=30).json().get('workflow_runs',[])
        rs=[x for x in rs if x['created_at']>=after]
        if rs and all(x['status']=='completed' for x in rs):
            if any(x['conclusion']!='success' for x in rs): die('engine ingest run failed')
            return
    die('engine ingest run did not finish in 20 min')
for i,pl in enumerate(parts,1):
    after=dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    r=requests.post(f'{WF}/dispatches',headers=GH,json={'ref':'main','inputs':{'payload':pl,'part':str(i),'parts':str(len(parts)),'export_run':run}},timeout=30)
    if r.status_code!=204: die(f'dispatch part {i} failed: http {r.status_code} {r.text[:200]}')
    wait_done(after)
print(f'::notice title=ncaab export::sent and ingested {len(parts)} parts')
