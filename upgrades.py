"""ENERGIA 3: exact CC3 aggregates, incident history, ML and PDF reporting."""
import io, math, os, threading, time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

TZ='Africa/Casablanca'
TURBINES=('T101','T102','T103')
ROOT=Path(__file__).resolve().parent
DEMO=ROOT/'demo_state'
DEMO.mkdir(exist_ok=True)


def cc3(col, start=None, end=None):
    # Same four pipelines as the CC3 document. Optional date interval for Q1-3 only.
    prefix=[{'$match':{'timestamp':{**({'$gte':start} if start else {}),**({'$lt':end} if end else {})}}}] if start or end else []
    def aggregate(stages, scoped=True):
        return list(col.aggregate((prefix if scoped else [])+stages, maxTimeMS=15000, allowDiskUse=True))
    def date(fmt): return {'$dateToString':{'format':fmt,'date':'$timestamp','timezone':TZ}}
    def grouped(field, ident, value, result, digits, order, extra=None):
        match={field:{'$type':'number'}}; match.update(extra or {})
        return aggregate([{'$match':match},{'$group':{'_id':ident,result:value,'mesures_valides':{'$sum':1}}},{'$set':{result:{'$round':['$'+result,digits]}}},{'$sort':order}])
    wind=grouped('wind_speed_ms',{'eolienne':'$turbine_id','heure':date('%Y-%m-%d %H:00 %z')},{'$avg':'$wind_speed_ms'},'vent_moyen_ms',3,{'_id.heure':1,'_id.eolienne':1})
    ratio=grouped('wind_speed_ms','$turbine_id',{'$avg':{'$divide':['$power_kw','$wind_speed_ms']}},'efficacite_moyenne',3,{'_id':1},{'wind_speed_ms':{'$type':'number','$gt':0},'power_kw':{'$type':'number'}})
    daily=grouped('energy_kwh',{'eolienne':'$turbine_id','jour':date('%Y-%m-%d')},{'$sum':'$energy_kwh'},'energie_quotidienne_kwh',2,{'_id.jour':1,'_id.eolienne':1})
    total=aggregate([{'$match':{'energy_kwh':{'$type':'number'}}},{'$group':{'_id':None,'energie_totale_exportee_kwh':{'$sum':'$energy_kwh'},'mesures_valides':{'$sum':1}}},{'$project':{'_id':0,'energie_totale_exportee_kwh':{'$round':['$energie_totale_exportee_kwh',2]},'mesures_valides':1}}],False)
    return {'wind':wind,'ratio':ratio,'daily':daily,'total':total[0] if total else {'energie_totale_exportee_kwh':None,'mesures_valides':0},'timezone':TZ,'scope':{'start':start.isoformat() if start else None,'end':end.isoformat() if end else None},'note':'Somme des valeurs simulées : facteur 0,25 h par message émis chaque seconde. Pas une production physique. Ratio pédagogique en kW/(m/s), pas un rendement.'}


def period(params):
    def parse(key):
        x=params.get(key,[''])[0]
        return datetime.strptime(x,'%Y-%m-%d').replace(tzinfo=ZoneInfo(TZ)).astimezone(timezone.utc) if x else None
    start,end=parse('start'),parse('end')
    if end:
        end=(end.astimezone(ZoneInfo(TZ))+timedelta(days=1)).astimezone(timezone.utc)
    if start and end and start>=end: raise ValueError('Période invalide')
    return start,end


class Journal:
    def __init__(self,db):
        self.col=db['alert_history']; self.states={}; self.session=''; self.lock=threading.Lock(); self.error=None
    def connect(self,session):
        with self.lock: self.states.clear(); self.session=session
    def write(self,key,value,topic,retained=False):
        with self.lock:
            previous=self.states.get(key)
            if previous==value and key!='command': return
            if key=='esp32' and value=='offline': self.states.pop('led',None)
            kind='retained_snapshot' if retained else 'first_observation' if previous is None else 'state_change' if previous!=value else 'repeat_command'
            doc={'timestamp':datetime.now(timezone.utc),'device':key if key in TURBINES else 'ESP32-CAM','type':{'esp32':'connection','led':'led','command':'command'}.get(key,'turbine' if key in TURBINES else key),'state':value,'previous_state':previous,'topic':topic,'retained':bool(retained),'kind':kind,'session_id':self.session,'source':'MQTT','demo_requested':bool(key in TURBINES and demo_state().get(key))}
            try:
                self.col.insert_one(doc); self.states[key]=value; self.error=None
            except Exception as e: self.error=str(e); print('Historique MQTT: erreur MongoDB',flush=True)
    def read(self,limit=100):
        def clean(d):
            d.pop('_id',None)
            if isinstance(d.get('timestamp'),datetime): d['timestamp']=d['timestamp'].isoformat()
            return d
        docs=[clean(d) for d in self.col.find({}, {'_id':0}).sort('timestamp',-1).limit(limit)]
        led=[d for d in docs if d.get('type')=='led' and not d.get('retained') and d.get('kind')=='state_change']
        last_on=next((d for d in led if d.get('state')=='ALERT'),None); last_off=next((d for d in led if d.get('state')=='OK'),None)
        duration=None
        if last_off:
            for d in led:
                if d.get('state')=='ALERT' and d.get('session_id')==last_off.get('session_id') and d['timestamp']<last_off['timestamp']:
                    duration=(datetime.fromisoformat(last_off['timestamp'])-datetime.fromisoformat(d['timestamp'])).total_seconds(); break
        return {'events':docs,'last_on':last_on,'last_off':last_off,'duration_seconds':duration,'logger_error':self.error,'note':'Horodatage de réception MQTT, pas de mesure optique. Durée uniquement si transitions observées dans la même session; historique limité aux derniers événements.'}


def demo_state():
    return {t:(DEMO/(t+'.pause')).exists() for t in TURBINES}


def demo_set(t,action):
    if t not in TURBINES or action not in ('pause','resume'): raise ValueError('Commande de démonstration invalide')
    p=DEMO/(t+'.pause')
    if action=='pause': p.write_text('simulation',encoding='utf-8')
    else: p.unlink(missing_ok=True)
    return demo_state()


def ml_analysis(groups):
    from sklearn.ensemble import IsolationForest, RandomForestRegressor
    from sklearn.metrics import mean_absolute_error
    result=[]
    for g in groups:
        rows=g['series']
        clean=[r for r in rows if all(isinstance(r.get(k),(int,float)) and math.isfinite(r[k]) for k in ('wind','power'))]
        if len(clean)<100:
            result.append({'turbine':g['id'],'status':'Données insuffisantes','n':len(clean)});continue
        cut=int(len(clean)*.8)
        train,test=clean[:cut],clean[cut:]
        iso=IsolationForest(n_estimators=80,contamination=.05,random_state=42,n_jobs=1).fit([[r['wind'],r['power']] for r in train])
        flags=iso.predict([[r['wind'],r['power']] for r in test])
        anomalies=[{'timestamp':r['timestamp'],'wind':r['wind'],'power':r['power']} for r,f in zip(test,flags) if f==-1]
        # next observed sample; never treat gaps as a regular forecast horizon
        pairs=[]
        for a,b in zip(rows,rows[1:]):
            if any(not isinstance(r.get(k),(int,float)) or not math.isfinite(r[k]) for r in (a,b) for k in ('wind','power')): continue
            dt=(datetime.fromisoformat(b['timestamp'])-datetime.fromisoformat(a['timestamp'])).total_seconds()
            if .2<=dt<=3: pairs.append(([a['wind'],a['power']],b['power'],b['timestamp']))
        out={'turbine':g['id'],'status':'OK','n':len(clean),'test_n':len(test),'anomalies_n':len(anomalies),'anomalies':anomalies[-20:]}
        if len(pairs)>=80:
            c=int(len(pairs)*.8); tr,te=pairs[:c],pairs[c:]
            rf=RandomForestRegressor(n_estimators=80,min_samples_leaf=5,random_state=42,n_jobs=1).fit([p[0] for p in tr],[p[1] for p in tr])
            y=[p[1] for p in te]; pred=rf.predict([p[0] for p in te]); baseline=[p[0][1] for p in te]
            mae=float(mean_absolute_error(y,pred)); base=float(mean_absolute_error(y,baseline))
            latest=rows[-1]
            valid=all(isinstance(latest.get(k),(int,float)) and math.isfinite(latest[k]) for k in ('wind','power'))
            # only publish model forecast when live and at least as good as persistence on holdout
            out.update(mae=mae,baseline_mae=base,forecast_test_n=len(te),forecast_kw=float(rf.predict([[latest['wind'],latest['power']]])[0]) if valid and g['status']=='recent' and mae<=base else None,forecast_note='Prochain échantillon (~1 s), modèle retenu si MAE <= persistance; aucune prévision si données anciennes ou modèle moins performant.',predictions=[{'timestamp':p[2],'actual':p[1],'predicted':float(v)} for p,v in zip(te[-60:],pred[-60:])])
        if out.get('forecast_kw') is not None:
            out['forecast_energy_kwh']=round(min({'T101':412,'T102':472,'T103':438}[g['id']],max(0,out['forecast_kw'])*.25),2)
        result.append(out)
    return {'generated_at':datetime.now(timezone.utc).isoformat(),'results':result,'note':'Simulation CC3. Split chronologique 80/20. Isolation Forest entraîné sur les premières données, contamination 5 %. Signaux statistiques, pas des pannes avérées. Prévision de puissance au prochain échantillon; énergie simulée par message calculée selon la formule et le plafond du générateur, pas une énergie physique.'}


def report_pdf(data,inc,ml=None):
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    from reportlab.lib.pagesizes import A4
    from xml.sax.saxutils import escape
    out=io.BytesIO(); styles=getSampleStyleSheet(); story=[]
    def p(s,style='BodyText'): story.append(Paragraph(escape(str(s)),styles[style]))
    def table(headers,rows,widths):
        t=Table([headers]+rows,colWidths=widths,repeatRows=1,hAlign='LEFT');t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#123746')),('TEXTCOLOR',(0,0),(-1,0),colors.white),('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.HexColor('#edf6f5'),colors.white]),('FONTSIZE',(0,0),(-1,-1),9),('BOTTOMPADDING',(0,0),(-1,-1),7)]));story.append(t);story.append(Spacer(1,10))
    p('ENERGIA | Rapport de supervision','Title');p('CC3 NoSQL · '+datetime.now(ZoneInfo(TZ)).strftime('%d/%m/%Y %H:%M:%S %Z'));p('Période Q1-Q3 : '+str(data['scope'])+' ; Q4 : base entière.');p(data['note'])
    p('Énergie globale exportée (simulation)','Heading2');p(f"{data['total']['energie_totale_exportee_kwh']} kWh · {data['total']['mesures_valides']} mesures valides")
    p('1. Vent moyen horaire (24 derniers groupes au maximum)','Heading2');table(['Heure Casablanca','Turbine','m/s','N'],[[r['_id']['heure'],r['_id']['eolienne'],r['vent_moyen_ms'],r['mesures_valides']] for r in data['wind'][-24:]],[185,75,90,80])
    p('2. Efficacité moyenne pédagogique','Heading2');
    if data['ratio']:
        best=max(data['ratio'],key=lambda x:x['efficacite_moyenne']); p(f"Sur la période, {best['_id']} présente le ratio moyen le plus élevé : {best['efficacite_moyenne']} kW/(m/s).")
    table(['Turbine','kW/(m/s)','N'],[[r['_id'],r['efficacite_moyenne'],r['mesures_valides']] for r in data['ratio']],[120,150,100])
    p('3. Énergie quotidienne (30 derniers groupes au maximum)','Heading2');table(['Jour','Turbine','kWh simulés','N'],[[r['_id']['jour'],r['_id']['eolienne'],r['energie_quotidienne_kwh'],r['mesures_valides']] for r in data['daily'][-30:]],[120,80,130,80])
    p('4. Incidents MQTT','Heading2');p(inc['note']);p('Dernière extinction observée : '+str((inc['last_off'] or {}).get('timestamp','Non observée')));p('Durée de la dernière alerte confirmée : '+str(inc['duration_seconds'])+' s' if inc['duration_seconds'] is not None else 'Durée non déterminée.')
    table(['Réception UTC','Type','État','Nature'],[[r['timestamp'][:19],r.get('device','') if r['type']=='turbine' else r['type'],r['state'],r.get('kind','')] for r in inc['events'][:20]],[135,85,70,150])
    if ml:
        p('5. Analyse ML expérimentale','Heading2');p(ml['note']);table(['Turbine','Anomalies/test','MAE modèle','MAE référence'],[[r['turbine'],str(r.get('anomalies_n','-'))+'/'+str(r.get('test_n','-')),round(r['mae'],2) if 'mae' in r else '-',round(r['baseline_mae'],2) if 'baseline_mae' in r else '-'] for r in ml['results']],[95,130,100,100])
    def footer(c,d): c.setFont('Helvetica',9);c.setFillColor(colors.HexColor('#45636d'));c.drawString(42,28,'ENERGIA · CC3 · Mesures simulées');c.drawRightString(550,28,str(d.page))
    SimpleDocTemplate(out,pagesize=A4,rightMargin=42,leftMargin=42,topMargin=40,bottomMargin=44).build(story,onFirstPage=footer,onLaterPages=footer)
    return out.getvalue()
