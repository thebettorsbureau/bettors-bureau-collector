"""NCAAB lines export (Nov 28): from the 5-minute Supabase snapshots -> one row per game with the OPENER (book 30) and the
TRUE CLOSE (last consensus book-15 line captured before tip), spread + moneyline. Saved as
ncaab/an_lines_SEASON.csv in THIS repo (the engine downloads it), so the engine grades line value vs the real close and can
shadow-test past days. Incremental: games already exported and finished are kept, only newer games are queried.
env: SUPABASE_URL, SUPABASE_KEY"""
import os, csv, requests, datetime as dt
from zoneinfo import ZoneInfo
SB_URL=(os.environ.get('SUPABASE_URL') or 'https://qkvkupbekkozhmqqvxqh.supabase.co').rstrip('/'); KEY=os.environ['SUPABASE_KEY']
SB={'apikey':KEY,'Authorization':f'Bearer {KEY}'}
SINCE=os.environ.get('SINCE','2026-11-01'); SEASON=os.environ.get('SEASON','2026-27')
def get(table,params):
    out=[]; off=0
    while True:
        r=requests.get(f'{SB_URL}/rest/v1/{table}',params=params,headers={**SB,'Range':f'{off}-{off+999}'},timeout=120); r.raise_for_status()
        rows=r.json(); out+=rows
        if len(rows)<1000: return out
        off+=1000
OUTF=f'ncaab/an_lines_{SEASON}.csv'; os.makedirs('ncaab',exist_ok=True)
KEEP=[]
if os.path.exists(OUTF):
    cut=(dt.datetime.now(dt.timezone.utc)-dt.timedelta(hours=8)).isoformat()
    KEEP=[r for r in csv.DictReader(open(OUTF)) if r['start_utc'] and r['start_utc']<cut and r['close_spread_home']]
done={str(r['game_id']) for r in KEEP}
G=get('live_games',{'select':'game_id,start_time,home_team,away_team,status,home_score,away_score','sport':'eq.ncaab','start_time':f'gte.{SINCE}','order':'game_id.asc'})
G=[g for g in G if str(g['game_id']) not in done]
print('games to query',len(G),'| kept',len(KEEP),flush=True)
# the odds table is big: ask for a few games at a time (one big ordered query times out), sort here
ids=[g['game_id'] for g in G]; O=[]
for i in range(0,len(ids),25):
    chunk=','.join(str(x) for x in ids[i:i+25])
    O+=get('live_odds',{'select':'game_id,book_id,market,side,value,odds,captured_at','game_id':f'in.({chunk})','book_id':'in.(15,30)',
                        'market':'in.(spread,moneyline)','is_live':'eq.false','sport':'eq.ncaab'})   # Dec 9: sport filter lets Postgres use the (sport, game_id, market) index; without it the query passed the 8 s API timeout
O.sort(key=lambda o:o['captured_at'])
print('odds rows',len(O))
by={}
for o in O: by.setdefault(o['game_id'],[]).append(o)
ET=ZoneInfo('America/New_York'); rows=[]
for g in G:
    st=g['start_time']; os_=by.get(g['game_id'],[])
    if not st or not os_: continue
    stt=dt.datetime.fromisoformat(st.replace('Z','+00:00'))
    pre=[o for o in os_ if dt.datetime.fromisoformat(o['captured_at'].replace('Z','+00:00'))<stt]
    def first(book,mk,side,f):
        x=[o[f] for o in pre if o['book_id']==book and o['market']==mk and o['side']==side and o[f] is not None]; return x[0] if x else None
    def last(book,mk,side,f):
        x=[o[f] for o in pre if o['book_id']==book and o['market']==mk and o['side']==side and o[f] is not None]; return x[-1] if x else None
    r={'game_id':g['game_id'],'date_et':stt.astimezone(ET).strftime('%Y-%m-%d'),'start_utc':st,'home':g['home_team'],'away':g['away_team'],
       'open_spread_home':first(30,'spread','home','value') if first(30,'spread','home','value') is not None else first(15,'spread','home','value'),
       'close_spread_home':last(15,'spread','home','value'),
       'open_ml_home':first(30,'moneyline','home','odds') if first(30,'moneyline','home','odds') is not None else first(15,'moneyline','home','odds'),
       'open_ml_away':first(30,'moneyline','away','odds') if first(30,'moneyline','away','odds') is not None else first(15,'moneyline','away','odds'),
       'close_ml_home':last(15,'moneyline','home','odds'),'close_ml_away':last(15,'moneyline','away','odds'),
       'first_seen_utc':pre[0]['captured_at'] if pre else None,'home_score':g.get('home_score'),'away_score':g.get('away_score')}
    rows.append(r)
rows=KEEP+rows; rows.sort(key=lambda r:(r['date_et'],str(r['game_id'])))
with open(OUTF,'w',newline='') as fh:
    w=csv.DictWriter(fh,fieldnames=['game_id','date_et','start_utc','home','away','open_spread_home','close_spread_home','open_ml_home','open_ml_away',
                                    'close_ml_home','close_ml_away','first_seen_utc','home_score','away_score']); w.writeheader(); w.writerows(rows)
print('rows',len(rows),flush=True)
