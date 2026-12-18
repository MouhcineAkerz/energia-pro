import os, json, math, statistics, secrets, time, threading, webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs
from pymongo import MongoClient
from openai import OpenAI
import keyring
from collections import defaultdict
from zoneinfo import ZoneInfo
import redis
import paho.mqtt.client as mqtt
from pathlib import Path
import upgrades as up
import actions as act

PORT=int(os.getenv('ENERGIA_PORT','8765'))
HOST='127.0.0.1'
ORIGIN=f'http://{HOST}:{PORT}'
TOKEN=secrets.token_urlsafe(32)
MODEL=os.getenv('OPENAI_MODEL','gpt-4.1-mini')
TURBINES=['T101','T102','T103']
FIELDS={'_id':0,'turbine_id':1,'timestamp':1,'power_kw':1,'wind_speed_ms':1,'energy_kwh':1}
CLIENT=MongoClient(os.getenv('MONGO_URI','mongodb://127.0.0.1:27018/'),serverSelectionTimeoutMS=3000,tz_aware=True)
COL=CLIENT['wind_farm']['measurements']
SERVICE='ENERGIA Wind Intelligence'
JOURNAL=up.Journal(CLIENT['wind_farm'])
MQTT_CLIENT=None
ML_CACHE=None
ML_LOCK=threading.Lock()
TURBINE_SEEN={}
TURBINE_LOCK=threading.Lock()

def vault():
    if os.name=='nt':
        from keyring.backends.Windows import WinVaultKeyring
        return WinVaultKeyring()
    return keyring.get_keyring()

def api_key():
    if os.getenv('OPENAI_API_KEY'): return os.environ['OPENAI_API_KEY']
    try: return vault().get_password(SERVICE,'openai')
    except Exception: return None

def number(v):
    try:
        n=float(v); return n if math.isfinite(n) else None
    except (ValueError,TypeError): return None

def stamp(v):
    try:
        if not isinstance(v,datetime): v=datetime.fromisoformat(str(v).replace('Z','+00:00'))
        return (v if v.tzinfo else v.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except (ValueError,TypeError): return None

def avg(v):
    v=[x for x in v if x is not None]; return statistics.mean(v) if v else None

MQTT_STATE={'connected':False,'esp32':None,'led':None,'command':None,'updated':None}
MQTT_LOCK=threading.Lock()
MQTT_CONDITION=threading.Condition(MQTT_LOCK)
ACTION_LOCK=threading.Lock()
PENDING=act.Pending()
LED_EVENT={'seq':0,'state':None,'at':None,'monotonic':None}
COMMAND_SEQ=0
MANUAL_TEST=False

def recent_transmissions():
    with TURBINE_LOCK: seen=dict(TURBINE_SEEN)
    now=time.monotonic()
    return all(t in seen and now-seen[t]<=4 for t in TURBINES)

def local_time(iso):
    if not iso:return 'heure inconnue'
    return datetime.fromisoformat(iso).astimezone(ZoneInfo('Africa/Casablanca')).strftime('%d/%m/%Y %H:%M:%S')

def audit(action,turbine,result):
    try:
        CLIENT['wind_farm']['action_history'].insert_one({'timestamp':datetime.now(timezone.utc),'action':action,'turbine':turbine,'result':result})
    except Exception:
        print('Action: journal MongoDB indisponible',flush=True)
        result['answer']+=' Journal des actions non enregistré (MongoDB indisponible).'
    return result

def led_test(cmd):
    global MANUAL_TEST
    # All requests (chat and IoT buttons) share this lock and guard.
    if cmd not in ('ALERT','OK'):raise ValueError('Commande invalide.')
    if not MQTT_CLIENT or not MQTT_CLIENT.is_connected():return {'answer':'MQTT déconnecté. Aucune commande envoyée.','confirmed':False}
    with MQTT_LOCK: state=dict(MQTT_STATE); seq=LED_EVENT['seq']; commands=COMMAND_SEQ
    if state.get('esp32')!='online':return {'answer':'ESP32 hors ligne ou état inconnu. Aucune commande envoyée.','confirmed':False}
    if not recent_transmissions() or any(up.demo_state().values()):return {'answer':'Test refusé : transmission manquante ou démonstration active. L’alerte automatique reste prioritaire.','confirmed':False}
    if cmd=='ALERT' and (state.get('command') not in (None,'OK') or state.get('led')!='OK'):
        return {'answer':'Test refusé : état initial OK non confirmé.','confirmed':False}
    if cmd=='OK' and state.get('led')=='OK' and state.get('command') in (None,'OK'):
        MANUAL_TEST=False
        return {'answer':'Le dernier état déclaré est déjà OK. Aucune nouvelle commande envoyée.','confirmed':False}
    if cmd=='OK' and not MANUAL_TEST:return {'answer':'Extinction refusée : aucun test manuel actif identifié. L’alerte automatique doit se résoudre via la surveillance.','confirmed':False}
    # Recheck immediately before publishing. No retained test command.
    if not recent_transmissions() or any(up.demo_state().values()):return {'answer':'Test refusé : état du parc modifié.','confirmed':False}
    started=time.monotonic()
    with MQTT_LOCK:
        if COMMAND_SEQ!=commands or MQTT_STATE.get('esp32')!='online':return {'answer':'Test refusé : état MQTT modifié.','confirmed':False}
    try:
        info=MQTT_CLIENT.publish('wind/alerts/led',cmd,qos=1,retain=False)
        info.wait_for_publish(timeout=3)
        if not info.is_published():return {'answer':'Publication MQTT non confirmée. Vérifie la LED avant de réessayer.','confirmed':False}
    except Exception:return {'answer':'Publication non confirmée. État physique inconnu.','confirmed':False}
    # Track only tests initiated by this running server; an outside ALERT invalidates ownership.
    with MQTT_CONDITION:
        deadline=time.monotonic()+5
        while MQTT_STATE.get('connected') and MQTT_STATE.get('esp32')=='online':
            if LED_EVENT['seq']>seq and LED_EVENT['state']==cmd and LED_EVENT['monotonic']>=started and MQTT_STATE.get('led')==cmd:
                if not recent_transmissions() or any(up.demo_state().values()):
                    MANUAL_TEST=False
                    return {'answer':'État MQTT reçu mais incident concurrent détecté. L’alerte automatique reste prioritaire.','confirmed':False}
                MANUAL_TEST=cmd=='ALERT' and COMMAND_SEQ<=commands+1
                at=LED_EVENT['at']
                return {'answer':('Double flash' if cmd=='ALERT' else 'Extinction')+' déclaré par l’ESP32 à '+local_time(at)+' (Casablanca). État reçu via MQTT, pas une mesure optique.','confirmed':True,'timestamp':at}
            left=deadline-time.monotonic()
            if left<=0:break
            MQTT_CONDITION.wait(left)
    MANUAL_TEST=False
    return {'answer':'Commande publiée, mais aucun nouvel état correspondant reçu de l’ESP32. Ne pas considérer la LED comme confirmée.','confirmed':False}

def execute_action(action,turbine=None):
    global MANUAL_TEST
    action,turbine=act.validate(action,turbine)
    if action=='report':return {'answer':'Le rapport PDF sera calculé depuis MongoDB : quatre indicateurs CC3 et journal des incidents.','download':'report'}
    if action=='led_status':
        with MQTT_LOCK: state=dict(MQTT_STATE); event=dict(LED_EVENT)
        value=state.get('led') if state.get('connected') and state.get('esp32')=='online' else None
        when=event['at'] if event['state']==value else None
        return {'answer':('Dernier état déclaré : '+{'ALERT':'double flash','OK':'éteinte','WAITING':'attente'}.get(value,'inconnu')+'. '+('Message non retenu reçu le '+local_time(when)+'.' if when else 'Aucun horodatage de transition confirmé dans cette session.')+' La lumière physique n’est pas mesurée.') if value else 'État LED inconnu : MQTT/ESP32 hors ligne ou état non reçu.'}
    if action=='led_last_off':
        event=JOURNAL.col.find_one({'type':'led','state':'OK','kind':'state_change','retained':False},sort=[('timestamp',-1)])
        if not event:return {'answer':'Aucune transition vers OK observée et enregistrée. Je ne peux pas dater une extinction non confirmée.'}
        return {'answer':'Dernière extinction déclarée par l’ESP32 : '+local_time(event['timestamp'].isoformat())+' (Casablanca). Heure de réception MQTT, pas une mesure physique.'}
    if action=='pipeline':
        h=health();m=h['mqtt'];
        with TURBINE_LOCK: seen=dict(TURBINE_SEEN)
        active=[t for t in TURBINES if t in seen and time.monotonic()-seen[t]<=10] if m['connected'] else []
        return {'answer':f"MQTT : {'connecté' if m['connected'] else 'indisponible'}\nRedis : {'connecté' if h['redis'] else 'indisponible'}\nMongoDB : {h['total_documents'] if h['total_documents'] is not None else 'indisponible'} documents (dernière lecture ≤10 s)\nTurbines MQTT récentes (≤10 s) : {', '.join(active) or 'aucune'} ({len(active)}/3)\nESP32 : {m['esp32'] or 'inconnu'}\nLag Redis : {h['lag']} · Pending : {h['pending']}"}
    if action=='incidents':
        j=JOURNAL.read(15);lines=[local_time(x['timestamp'])+' · '+x['device']+' · '+x['type']+' · '+x['state']+' ('+x['kind']+')' for x in j['events']]
        return {'answer':'Derniers événements MongoDB (Casablanca) :\n'+('\n'.join(lines) if lines else 'Aucun événement enregistré.')+('\nDernière erreur journalisation détectée.' if j['logger_error'] else '')}
    with ACTION_LOCK:
        if action in ('led_on','led_off'):
            return audit(action,None,led_test('ALERT' if action=='led_on' else 'OK'))
        if action=='pause_turbine':
            if any(up.demo_state().values()) or not recent_transmissions() or not MQTT_CLIENT or not MQTT_CLIENT.is_connected():return audit(action,turbine,{'answer':'Simulation refusée : autre simulation active ou transmissions non stables.','confirmed':False})
            MANUAL_TEST=False
            up.demo_set(turbine,'pause')
            result={'answer':'Pause demandée au générateur simulé '+turbine+'. Attends le seuil de 10 secondes et vérifie la transmission, la LED et le journal. La panne réelle n’est pas affirmée.','confirmed':False}
        else:
            up.demo_set(turbine,'resume')
            result={'answer':'Reprise demandée au générateur simulé '+turbine+'. Le retour des messages et le passage LED à OK doivent être observés.','confirmed':False}
        return audit(action,turbine,result)

def propose_or_read(action,turbine=None):
    action,turbine=act.validate(action,turbine)
    return PENDING.propose(action,turbine) if action in act.WRITES else execute_action(action,turbine)

REDIS=redis.Redis(host='127.0.0.1',port=6380,decode_responses=True,socket_timeout=0.7,socket_connect_timeout=0.7)
HEALTH_CACHE={}; HEALTH_LOCK=threading.Lock()

def start_mqtt():
    c=mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,client_id='energia-agent-'+secrets.token_hex(4))
    def connect(client,userdata,flags,reason,properties):
        global MANUAL_TEST
        with MQTT_CONDITION:
            MQTT_STATE.update(connected=not reason.is_failure,esp32=None,led=None,command=None,updated=None); MANUAL_TEST=False; LED_EVENT.update(state=None,at=None,monotonic=None); MQTT_CONDITION.notify_all()
        if not reason.is_failure:
            JOURNAL.connect(secrets.token_hex(12))
            with TURBINE_LOCK: TURBINE_SEEN.clear(); TURBINE_SEEN['start']=time.monotonic()
            client.subscribe([('wind/esp32/status',1),('wind/esp32/led/state',1),('wind/alerts/led',1),('wind/turbine/data/+',0)])
    def disconnect(client,userdata,flags,reason,properties):
        global MANUAL_TEST
        with MQTT_CONDITION:
            MQTT_STATE.update(connected=False,esp32=None,led=None,command=None,updated=None); MANUAL_TEST=False; LED_EVENT.update(state=None,at=None,monotonic=None); MQTT_CONDITION.notify_all()
    def message(client,userdata,msg):
        global COMMAND_SEQ, MANUAL_TEST
        if msg.topic.startswith('wind/turbine/data/'):
            t=msg.topic.rsplit('/',1)[-1]
            if t in TURBINES and not msg.retain:
                with TURBINE_LOCK: TURBINE_SEEN[t]=time.monotonic()
            return
        key={'wind/esp32/status':'esp32','wind/esp32/led/state':'led','wind/alerts/led':'command'}.get(msg.topic)
        allowed={'esp32':{'online','offline'},'led':{'ALERT','OK','WAITING'},'command':{'ALERT','OK'}}
        v=msg.payload.decode('utf-8',errors='replace').strip()
        v=v.lower() if key=='esp32' else v.upper()
        if key and v in allowed[key]:
            with MQTT_CONDITION:
                now=datetime.now(timezone.utc).isoformat(); MQTT_STATE[key]=v; MQTT_STATE['updated']=now
                if key=='command':
                    COMMAND_SEQ+=1
                    if v=='ALERT' and MANUAL_TEST: MANUAL_TEST=False
                if key=='esp32' and v=='offline':
                    MQTT_STATE['led']=None; MANUAL_TEST=False; LED_EVENT.update(state=None,at=None,monotonic=None)
                if key=='led' and not msg.retain:
                    LED_EVENT.update(seq=LED_EVENT['seq']+1,state=v,at=now,monotonic=time.monotonic())
                    if v=='OK': MANUAL_TEST=False
                MQTT_CONDITION.notify_all()
            JOURNAL.write(key,v,msg.topic,msg.retain)
    def watch():
        while True:
            time.sleep(1)
            if not c.is_connected(): continue
            with TURBINE_LOCK: seen=dict(TURBINE_SEEN)
            now=time.monotonic()
            if 'start' not in seen or now-seen['start']<10: continue
            for t in TURBINES:
                state='TRANSMISSION_OK' if t in seen and now-seen[t]<=10 else 'NO_MESSAGE_10S'
                JOURNAL.write(t,state,'wind/turbine/data/'+t)
    threading.Thread(target=watch,daemon=True).start()
    c.on_connect=connect; c.on_disconnect=disconnect; c.on_message=message
    c.connect_async(os.getenv('MQTT_HOST','127.0.0.1'),int(os.getenv('MQTT_PORT','1883')),20); c.loop_start(); return c

def health():
    with HEALTH_LOCK:
        if time.monotonic()-HEALTH_CACHE.get('at',-100)>10:
            r={'redis':False,'stream_length':None,'lag':None,'pending':None,'total_documents':None}
            try:
                r['redis']=bool(REDIS.ping()); r['stream_length']=REDIS.xlen('wind:measurements')
                for g in REDIS.xinfo_groups('wind:measurements'):
                    if g['name']=='mongo-storage':r['lag']=g.get('lag');r['pending']=g.get('pending')
            except redis.RedisError:pass
            try:r['total_documents']=COL.count_documents({},maxTimeMS=1500)
            except Exception:pass
            HEALTH_CACHE.update(at=time.monotonic(),data=r)
        r=dict(HEALTH_CACHE['data'])
    with MQTT_LOCK:r['mqtt']=dict(MQTT_STATE)
    return r

def snapshot(limit=300):
    now=datetime.now(timezone.utc); groups=[]; allrows=[]; daily=defaultdict(list); alerts=[]
    for t in TURBINES:
        rows=[]
        for d in COL.find({'turbine_id':t},FIELDS).sort('timestamp',-1).limit(limit):
            ts=stamp(d.get('timestamp'))
            if ts is None: continue
            rows.append({'turbine':t,'timestamp':ts.isoformat(),'power':number(d.get('power_kw')),'wind':number(d.get('wind_speed_ms')),'energy':number(d.get('energy_kwh'))})
        rows.sort(key=lambda r:r['timestamp']); allrows.extend(rows)
        for row in rows:
            day=stamp(row['timestamp']).astimezone(ZoneInfo('Africa/Casablanca')).date().isoformat()
            if row['energy'] is not None:daily[(day,t)].append(row['energy'])
        p=[r['power'] for r in rows if r['power'] is not None]; e=[r['energy'] for r in rows if r['energy'] is not None]
        last=rows[-1] if rows else {}; age=(now-stamp(last['timestamp'])).total_seconds() if last else None
        pairs=[(r['wind'],r['power']) for r in rows if r['wind'] is not None and r['power'] is not None]
        corr=None
        if len(pairs)>2:
            try: corr=number(statistics.correlation(*zip(*pairs)))
            except statistics.StatisticsError: pass
        groups.append({'id':t,'count':len(rows),'last':last,'first_time':rows[0]['timestamp'] if rows else None,'age':age,'status':'recent' if age is not None and -15<=age<=60 else 'future' if age is not None and age< -15 else 'history' if rows else 'missing','avg_power':avg(p),'min_power':min(p) if p else None,'max_power':max(p) if p else None,'avg_wind':avg([r['wind'] for r in rows]),'energy_sum':sum(e) if e else None,'missing_pct':100*sum(r[k] is None for r in rows for k in ('power','wind','energy'))/(3*len(rows)) if rows else None,'correlation':corr,'series':rows})
        g=groups[-1]
        g.update(valid_power=len(p),valid_energy=len(e),valid_wind=sum(r['wind'] is not None for r in rows),std_power=statistics.pstdev(p) if len(p)>1 else None,median_power=statistics.median(p) if p else None,ratio_power_wind=avg([r['power']/r['wind'] for r in rows if r['power'] is not None and r['wind'] is not None and r['wind']>0]),negative_count=sum(any(r[k] is not None and r[k]<0 for k in ('power','wind','energy')) for r in rows))
        if g['status']!='recent':alerts.append({'turbine':t,'text':{'missing':'Aucune mesure','history':'Dernier horodatage ancien (>60 s)','future':'Horodatage futur : vérifier la simulation ou l’horloge'}[g['status']]})
        if g['missing_pct'] is not None and g['missing_pct']>10:alerts.append({'turbine':t,'text':'Plus de 10 % de champs numériques manquants (seuil de démonstration)'})
        if g['negative_count']:alerts.append({'turbine':t,'text':'Valeurs négatives à examiner ; ne constituent pas une preuve de panne'})
    return {'time':now.isoformat(),'limit':limit,'groups':groups,'count':len(allrows),'recent':sum(g['status']=='recent' for g in groups),'daily':[{'day':day,'turbine':t,'energy':sum(v),'count':len(v)} for (day,t),v in sorted(daily.items())],'alerts':alerts,'health':health()}


ROOT=Path(__file__).resolve().parent
HTML=(ROOT/'web'/'index.html').read_text(encoding='utf-8').replace('/*__STYLE__*/',(ROOT/'web'/'style.css').read_text(encoding='utf-8')).replace('/*__SCRIPT__*/',(ROOT/'web'/'app.js').read_text(encoding='utf-8'))

class Handler(BaseHTTPRequestHandler):
    def log_message(self,fmt,*args): pass
    def reply(self,obj,status=200,html=False):
        b=(obj if html else json.dumps(obj,ensure_ascii=False,allow_nan=False)).encode('utf-8')
        self.send_response(status);self.send_header('Content-Type','text/html; charset=utf-8' if html else 'application/json; charset=utf-8');self.send_header('Content-Length',str(len(b)));self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Referrer-Policy','no-referrer');self.send_header('X-Frame-Options','DENY');self.send_header('Content-Security-Policy',"default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; form-action 'self'; frame-ancestors 'none'; base-uri 'none'");self.end_headers();self.wfile.write(b)
    def allowed(self):
        return self.headers.get('Host')==f'{HOST}:{PORT}' and self.headers.get('X-Energia-Token')==TOKEN and self.headers.get('Origin',ORIGIN)==ORIGIN
    def do_GET(self):
        path=urlsplit(self.path)
        if self.headers.get('Host')!=f'{HOST}:{PORT}': return self.reply({'error':'Hôte refusé'},403)
        if path.path=='/':return self.reply(HTML.replace('__TOKEN__',TOKEN),html=True)
        if not self.allowed():return self.reply({'error':'Accès refusé'},403)
        try:
            if path.path=='/api/cc3': return self.reply(up.cc3(COL,*up.period(parse_qs(path.query))))
            if path.path=='/api/incidents': return self.reply({**JOURNAL.read(),'demo':up.demo_state()})
            if path.path=='/api/report':
                report=up.report_pdf(up.cc3(COL,*up.period(parse_qs(path.query))),JOURNAL.read(),ML_CACHE)
                self.send_response(200); self.send_header('Content-Type','application/pdf'); self.send_header('Content-Disposition','attachment; filename=ENERGIA_CC3.pdf'); self.send_header('Content-Length',str(len(report))); self.send_header('Cache-Control','no-store'); self.end_headers(); self.wfile.write(report); return
            if path.path=='/api/status': return self.reply({'configured':bool(api_key()),'model':MODEL})
            if path.path=='/api/data':return self.reply(snapshot(max(1,min(10000,int(parse_qs(path.query).get('limit',['300'])[0])))))
            return self.reply({'error':'Introuvable'},404)
        except ValueError as e: return self.reply({'error':str(e)},400)
        except Exception as e:
            print('Erreur lecture API',type(e).__name__,flush=True)
            return self.reply({'error':'Lecture ou génération impossible. Vérifie MongoDB (27018) et les dépendances.'},503)
    def do_POST(self):
        if not self.allowed():return self.reply({'error':'Accès refusé'},403)
        try:
            size=int(self.headers.get('Content-Length','0'))
            if not 0<size<=100000:return self.reply({'error':'Requête trop grande ou vide'},400)
            body=json.loads(self.rfile.read(size));path=urlsplit(self.path).path
            if path=='/api/ml':
                global ML_CACHE
                with ML_LOCK: ML_CACHE=up.ml_analysis(snapshot(1500)['groups'])
                return self.reply(ML_CACHE)
            if path=='/api/action/confirm':
                try: action,turbine=PENDING.consume(body.get('id'))
                except ValueError as e:return self.reply({'error':str(e)},409)
                return self.reply(execute_action(action,turbine))
            if path=='/api/action/cancel':
                PENDING.cancel(body.get('id'));return self.reply({'ok':True})
            if path=='/api/demo':
                a={'pause':'pause_turbine','resume':'resume_turbine'}.get(body.get('action'))
                if not a:return self.reply({'error':'Action invalide'},400)
                r=execute_action(a,body.get('turbine'));return self.reply({**r,'demo':up.demo_state()})
            if path=='/api/led':
                a={'ALERT':'led_on','OK':'led_off'}.get(body.get('command'))
                if not a:return self.reply({'error':'Commande invalide'},400)
                r=execute_action(a);return self.reply({**r,'message':r['answer']})
            if path=='/api/key':
                key=str(body.get('key','')).strip()
                if not key.startswith('sk-') or len(key)>500:return self.reply({'error':'Format de clé invalide'},400)
                try:vault().set_password(SERVICE,'openai',key)
                except Exception:return self.reply({'error':'Coffre Windows indisponible. Vérifie le paquet keyring ou utilise OPENAI_API_KEY.'},500)
                return self.reply({'ok':True})
            if path=='/api/delete-key':
                try:
                    v=vault()
                    if v.get_password(SERVICE,'openai'):v.delete_password(SERVICE,'openai')
                except Exception:return self.reply({'error':'Impossible de modifier le coffre'},500)
                return self.reply({'ok':True})
            if path not in ('/api/chat','/api/test'):return self.reply({'error':'Introuvable'},404)
            if path=='/api/chat':
                q=str(body.get('question','')).strip()[:2000]
                if not q:return self.reply({'error':'Question vide'},400)
                intent=act.local_intent(q)
                if intent:return self.reply(propose_or_read(*intent))
            key=api_key()
            if not key:return self.reply({'error':'Enregistre ta clé dans Paramètres.'},400)
            client=OpenAI(api_key=key,timeout=40,max_retries=0)
            if path=='/api/test':
                client.responses.create(model=MODEL,input='Réponds seulement OK.',max_output_tokens=32,store=False)
                return self.reply({'message':'Connexion OpenAI réussie · '+MODEL})
            q=str(body.get('question','')).strip()[:2000]
            if not q:return self.reply({'error':'Question vide'},400)
            limit=max(1,min(10000,int(body.get('limit',300))))
            try:s=snapshot(limit)
            except Exception:return self.reply({'error':'MongoDB inaccessible : analyse impossible sans données.'},503)
            context={**s,'groups':[{k:v for k,v in g.items() if k!='series'} for g in s['groups']]}
            context['cc3']=up.cc3(COL)
            context['cc3']['wind']=context['cc3']['wind'][-24:]
            context['cc3']['daily']=context['cc3']['daily'][-30:]
            context['incidents']=JOURNAL.read(40)
            context['ml']=ML_CACHE
            if context['ml']:
                context['ml']={**ML_CACHE,'results':[{k:v for k,v in a.items() if k not in ('predictions','anomalies')} for a in ML_CACHE['results']]}
            hist=[{'role':h['role'],'content':str(h.get('content',''))[:3000]} for h in body.get('history',[])[-8:] if isinstance(h,dict) and h.get('role') in ('user','assistant')]
            prompt='Tu es ENERGIA, assistant francophone de supervision du projet pédagogique CC3. Utilise exclusivement les statistiques fournies pour les affirmations chiffrées. Distingue observations et hypothèses, données récentes et historiques; aucune preuve de panne physique ou de maintenance prédictive sans références et historique appropriés. Ne confonds pas puissance et énergie. Les sommes CC3 sont des valeurs simulées et non une énergie physique (0,25 h par message chaque seconde). Distingue commandes MQTT et confirmations ESP32; les timestamps sont des réceptions UTC. Ne déduis jamais une extinction à partir d’une commande seule, ni une panne réelle d’une anomalie ML. Les tableaux CC3 Q1-Q3 sont globaux avec 24/30 derniers groupes pour vent/jours, Q4 est global. Le modèle ML est daté (generated_at) et ne doit pas être présenté comme une prévision actuelle après expiration. Tu peux seulement PROPOSER une action autorisée avec propose_energia_action, si le dernier message la demande explicitement. Une question sur la date ou un événement passé doit recevoir une réponse analytique, sans action. Ne prétends jamais avoir exécuté une commande. Toute écriture nécessite confirmation de l’utilisateur et garde-fous Python. Si les statistiques ne suffisent pas, dis-le. Réponds de manière claire, avec titres et chiffres utiles. Le ratio puissance/vent est un indicateur pédagogique, pas un rendement physique. Les alertes sont des règles indicatives. Le total de documents est global, les autres statistiques portent sur la fenêtre. Voici le contexte MongoDB de la fenêtre (horodatages UTC, jours Casablanca) : '+json.dumps(context,ensure_ascii=False,allow_nan=False)
            r=client.responses.create(model=MODEL,instructions=prompt,input=hist+[{'role':'user','content':q}],max_output_tokens=850,store=False,tools=[act.TOOL],parallel_tool_calls=False)
            calls=[item for item in r.output if item.type=='function_call']
            if calls:
                if len(calls)!=1 or calls[0].name!='propose_energia_action':return self.reply({'answer':'Une seule action autorisée à la fois.'})
                try:
                    args=json.loads(calls[0].arguments)
                    return self.reply(propose_or_read(args['action'],args['turbine']))
                except (ValueError,KeyError,TypeError):return self.reply({'answer':'Action invalide ou ambiguë. Précise ta demande.'})
            return self.reply({'answer':r.output_text or 'Réponse vide : réessaie avec une question plus courte.'})
        except Exception as e:
            code=getattr(e,'status_code',None)
            msg={401:'Clé OpenAI invalide ou révoquée.',403:'Accès OpenAI refusé.',404:'Modèle non disponible pour ce compte API.',429:'Quota ou limite API atteint : vérifie la facturation et les limites.'}.get(code,'Erreur de connexion ou de traitement. Vérifie Internet et tes dépendances.')
            print('Erreur API',type(e).__name__,flush=True)
            return self.reply({'error':msg},502)

if __name__=='__main__':
    print('ENERGIA | Site local : '+ORIGIN,flush=True)
    print('Laisse cette fenêtre ouverte. Ctrl+C pour arrêter.',flush=True)
    server=ThreadingHTTPServer((HOST,PORT),Handler)
    MQTT_CLIENT=mqtt_client=start_mqtt()
    threading.Timer(0.6,lambda:webbrowser.open(ORIGIN)).start()
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:mqtt_client.disconnect();mqtt_client.loop_stop();server.server_close();CLIENT.close()
