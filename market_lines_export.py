"""Market lines export, v3, all sports (Dec 25 2026, Change 31: closing-line integrity for NBA, NHL, NFL; NCAAB copy with totals).
Same definitions as the NCAAB v2 export (Market Data Definitions, Dec 24/25), extended to totals and prices:
  scheduled start = live_games.start_time
  verified start  = earliest of: the scheduled start, the first in-game score capture (live_scores), the first in-game
                    consensus odds capture (live_odds is_live, book 15 home moneyline). Game-specific. This is the CUTOFF.
  eligible obs    = live_odds rows with is_live = false AND captured_at < verified start (post-start rows are never
                    used, whatever their live flag).
  opener          = first eligible obs per field: book 30 (AN opener) else book 15.
  close           = last eligible obs per field, book 15 (AN consensus). Missing -> empty. Never filled from a later row,
                    another book or an earlier snapshot.
Cutoff review fields (not used for the close): actual_start_utc = earliest in-game capture (score or live odds);
  delay_mins = actual - scheduled. An ESPN first-play check (NBA, 19 games, Dec 25) put the true tip 10-18 min after the
  scheduled time and the in-game capture 0.5-5.0 min after the true tip. So rows captured before (actual - 6 min) are
  certainly pregame. late_obs = consensus not-live rows captured between the scheduled start and max(scheduled,
  actual - 6 min) (legitimate pregame observations that the conservative scheduled cutoff excludes); late_close_* = the
  close with that later, still-pregame cutoff. Reported side by side; the canonical close stays at the verified start.
Publication: nothing is committed to this public repository. One payload per part (all sports, `sport` column), gzip+base64,
<= 60,000 characters, dispatched to the private engine repository (market_lines_ingest.yml), one part at a time.
env: SUPABASE_URL, SUPABASE_KEY, ENGINE_PAT; SPORTS (default nba,nhl,nfl,ncaab); optional SINCE / UNTIL (YYYY-MM-DD), LOOKBACK_H, AHEAD_H"""
import os, io, csv, gzip, base64, time, requests, datetime as dt, sys, traceback
from zoneinfo import ZoneInfo
def _hook(t, e, tb):
    print(f"::error title=market export::{t.__name__}: {str(e)[:300]} at line {traceback.extract_tb(tb)[-1].lineno}", flush=True)
sys.excepthook=_hook
def die(msg): print(f"::error title=market export::{msg}", flush=True); raise SystemExit(1)
SB_URL=(os.environ.get('SUPABASE_URL') or 'https://qkvkupbekkozhmqqvxqh.supabase.co').rstrip('/'); KEY=os.environ['SUPABASE_KEY']
SB={'apikey':KEY,'Authorization':f'Bearer {KEY}'}
ENGINE='thebettorsbureau/bettors-bureau-nba-engine'; PAT=os.environ.get('ENGINE_PAT','')
SPORTS=[s.strip() for s in (os.environ.get('SPORTS') or 'nba,nhl,nfl,ncaab').split(',') if s.strip()]
if not set(SPORTS)<= {'nba','nhl','nfl','ncaab'}: die('bad SPORTS')
NOW=dt.datetime.now(dt.timezone.utc)
LB=float(os.environ.get('LOOKBACK_H') or 96); AH=float(os.environ.get('AHEAD_H') or 36)
SINCE=os.environ.get('SINCE') or ''; UNTIL=os.environ.get('UNTIL') or ''
FROM=(dt.datetime.fromisoformat(SINCE+'T00:00:00+00:00') if SINCE else NOW-dt.timedelta(hours=LB))
TO=(dt.datetime.fromisoformat(UNTIL+'T00:00:00+00:00') if UNTIL else NOW+dt.timedelta(hours=AH))
FIELDS=['sport','game_id','date_et','start_utc','home','away',
        'open_spread_home','open_ml_home','open_ml_away','open_total',
        'close_spread_home','close_spread_home_odds','close_spread_away_odds','close_ml_home','close_ml_away',
        'close_total','close_over_odds','close_under_odds',
        'home_score','away_score','first_seen_utc','open_captured_utc',
        'start_verified_utc','start_source','close_final','close_captured_utc','close_mins_before_start',
        'first_score_utc','first_live_odds_utc','actual_start_utc','delay_mins','late_obs',
        'late_close_spread_home','late_close_ml_home','late_close_ml_away','late_close_total','definition']
def get(table,params):
    out=[]; off=0; p=dict(params); p.setdefault('order','game_id.asc,id.asc')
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
ET=ZoneInfo('America/New_York'); rows=[]
for SP in SPORTS:
    G=get('live_games',{'select':'game_id,start_time,home_team,away_team,status,home_score,away_score','sport':f'eq.{SP}',
                        'and':f'(start_time.gte.{FROM.isoformat(timespec="seconds")},start_time.lt.{TO.isoformat(timespec="seconds")})','order':'game_id.asc'})
    G=[g for g in G if g.get('start_time')]; ids=[g['game_id'] for g in G]; O=[]; S={}; L={}
    for i in range(0,len(ids),25):
        chunk=','.join(str(x) for x in ids[i:i+25])
        O+=get('live_odds',{'select':'id,game_id,book_id,market,side,value,odds,captured_at','game_id':f'in.({chunk})','book_id':'in.(15,30)',
                            'market':'in.(spread,moneyline,total)','is_live':'eq.false','sport':f'eq.{SP}'})
        for r in get('live_scores',{'select':'id,game_id,captured_at','game_id':f'in.({chunk})','sport':f'eq.{SP}'}):
            c=ts(r['captured_at']); S[r['game_id']]=min(S.get(r['game_id'],c),c)
        for r in get('live_odds',{'select':'id,game_id,captured_at','game_id':f'in.({chunk})','sport':f'eq.{SP}','is_live':'eq.true',
                                  'book_id':'eq.15','market':'eq.moneyline','side':'eq.home'}):
            c=ts(r['captured_at']); L[r['game_id']]=min(L.get(r['game_id'],c),c)
    O.sort(key=lambda o:(o['captured_at'],o['id'])); by={}
    for o in O: by.setdefault(o['game_id'],[]).append(o)
    for g in G:
        gid=g['game_id']; sched=ts(g['start_time']); fs,fl=S.get(gid),L.get(gid)
        cands=[(sched,'scheduled')]+[(x,n) for x,n in ((fs,'first_score'),(fl,'first_live_odds')) if x]
        vs,src=min(cands,key=lambda c:c[0]); cut=min(vs,NOW)
        allo=by.get(gid,[]); pre=[o for o in allo if ts(o['captured_at'])<cut]
        def pick(rs,book,mk,side,f,last):
            x=[o for o in rs if o['book_id']==book and o['market']==mk and o['side']==side and o[f] is not None]
            return (x[-1] if last else x[0]) if x else None
        op=lambda mk,side,f: pick(pre,30,mk,side,f,False) or pick(pre,15,mk,side,f,False)
        v=lambda o,f: None if o is None else o[f]
        o_sp,o_mh,o_ma,o_t=op('spread','home','value'),op('moneyline','home','odds'),op('moneyline','away','odds'),op('total','over','value')
        c_sp,c_spa=pick(pre,15,'spread','home','value',True),pick(pre,15,'spread','away','value',True)
        c_mh,c_ma=pick(pre,15,'moneyline','home','odds',True),pick(pre,15,'moneyline','away','odds',True)
        c_to,c_tu=pick(pre,15,'total','over','value',True),pick(pre,15,'total','under','value',True)
        cl=[o for o in (c_sp,c_mh,c_ma,c_to) if o]; lastc=max((ts(o['captured_at']) for o in cl),default=None)
        opn=[o for o in (o_sp,o_mh,o_ma,o_t) if o]; firsto=min((ts(o['captured_at']) for o in opn),default=None)
        act=min([x for x in (fs,fl) if x],default=None)
        late={}; nlate=None; dly=None
        if act:
            dly=round((act-sched).total_seconds()/60,1); lc=max(sched,act-dt.timedelta(minutes=6))
            if lc>sched and act<=NOW:
                win=[o for o in allo if o['book_id']==15 and sched<=ts(o['captured_at'])<lc]; nlate=len(win)
                pa=[o for o in allo if ts(o['captured_at'])<lc]
                late={'late_close_spread_home':v(pick(pa,15,'spread','home','value',True),'value'),'late_close_ml_home':v(pick(pa,15,'moneyline','home','odds',True),'odds'),
                      'late_close_ml_away':v(pick(pa,15,'moneyline','away','odds',True),'odds'),'late_close_total':v(pick(pa,15,'total','over','value',True),'value')}
            else: nlate=0
        fin=vs<=NOW
        rows.append({'sport':SP,'game_id':gid,'date_et':sched.astimezone(ET).strftime('%Y-%m-%d'),'start_utc':g['start_time'],'home':g['home_team'],'away':g['away_team'],
            'open_spread_home':v(o_sp,'value'),'open_ml_home':v(o_mh,'odds'),'open_ml_away':v(o_ma,'odds'),'open_total':v(o_t,'value'),
            'close_spread_home':v(c_sp,'value'),'close_spread_home_odds':v(c_sp,'odds'),'close_spread_away_odds':v(c_spa,'odds'),
            'close_ml_home':v(c_mh,'odds'),'close_ml_away':v(c_ma,'odds'),'close_total':v(c_to,'value'),'close_over_odds':v(c_to,'odds'),'close_under_odds':v(c_tu,'odds'),
            'home_score':g.get('home_score'),'away_score':g.get('away_score'),'first_seen_utc':pre[0]['captured_at'] if pre else None,
            'open_captured_utc':firsto.isoformat() if firsto else None,'start_verified_utc':vs.isoformat(),'start_source':src,'close_final':int(fin),
            'close_captured_utc':lastc.isoformat() if lastc else None,'close_mins_before_start':round((vs-lastc).total_seconds()/60,1) if lastc and fin else None,
            'first_score_utc':fs.isoformat() if fs else None,'first_live_odds_utc':fl.isoformat() if fl else None,'actual_start_utc':act.isoformat() if act else None,
            'delay_mins':dly,'late_obs':nlate,**{k:late.get(k) for k in ('late_close_spread_home','late_close_ml_home','late_close_ml_away','late_close_total')},'definition':'v3'})
    print(f"::notice title=market export::{SP}: {len(G)} games",flush=True)
rows.sort(key=lambda r:(r['sport'],r['date_et'],str(r['game_id'])))
parts=[]; cur=[]
def enc(rs):
    b=io.StringIO(); w=csv.DictWriter(b,fieldnames=FIELDS); w.writeheader(); w.writerows(rs)
    return base64.b64encode(gzip.compress(b.getvalue().encode())).decode()
for r in rows:
    cur.append(r)
    if len(enc(cur))>60000: cur.pop(); parts.append(enc(cur)); cur=[r]
if cur: parts.append(enc(cur))
run=os.environ.get('GITHUB_RUN_ID','local')
print(f"::notice title=market export::rows {len(rows)} | parts {len(parts)} | window {FROM.date()} -> {TO.date()} | sports {','.join(SPORTS)}",flush=True)
if not PAT: die('ENGINE_PAT missing: nothing sent')
GH={'Authorization':f'Bearer {PAT}','Accept':'application/vnd.github+json'}
WF=f'https://api.github.com/repos/{ENGINE}/actions/workflows/market_lines_ingest.yml'
def wait_done(after):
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
print(f'::notice title=market export::sent and ingested {len(parts)} parts')
