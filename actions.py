"""Allowlisted assistant actions. The model only proposes; user confirms writes."""
import json, re, secrets, threading, time, unicodedata

ACTIONS={
 'led_on':'Activer le double flash LED (test manuel)',
 'led_off':'Éteindre la LED (fin du test manuel)',
 'led_status':'Lire l’état déclaré de la LED',
 'led_last_off':'Lire la dernière extinction observée',
 'pause_turbine':'Suspendre le générateur simulé',
 'resume_turbine':'Reprendre le générateur simulé',
 'report':'Télécharger le rapport PDF CC3 et incidents',
 'pipeline':'Vérifier le pipeline',
 'incidents':'Consulter les derniers incidents',
}
WRITES={'led_on','led_off','pause_turbine','resume_turbine'}
TURBINES={'T101','T102','T103'}
TOOL={'type':'function','name':'propose_energia_action','description':'Propose une seule action explicitement demandée dans le dernier message utilisateur. Jamais pour une citation, une question hypothétique, une négation ou une demande ambiguë. Les commandes physiques et simulations nécessitent confirmation humaine.', 'strict':True,'parameters':{'type':'object','properties':{'action':{'type':'string','enum':list(ACTIONS)},'turbine':{'type':['string','null'],'enum':[None,'T101','T102','T103']}},'required':['action','turbine'],'additionalProperties':False}}

def validate(action,turbine=None):
    if action not in ACTIONS: raise ValueError('Action non autorisée.')
    if action in {'pause_turbine','resume_turbine'}:
        if turbine not in TURBINES: raise ValueError('Choisir T101, T102 ou T103.')
    elif turbine is not None: raise ValueError('Paramètre turbine non applicable.')
    return action,turbine

def local_intent(q):
    # Deliberately match whole short phrases only; no action on negations or quoted text.
    s=''.join(c for c in unicodedata.normalize('NFKD',q.lower()) if not unicodedata.combining(c)).strip().rstrip('.!?').strip()
    s=re.sub(r'^energia[, :]+','',s)
    s=re.sub(r'\s+(s[’\']?il te plait|stp|please)$','',s)
    patterns=[('led_on',r'(?:allume|active|fais clignoter) (?:la |le )?led(?: de l[’\']esp32)?'),('led_off',r'(?:eteins|desactive|arrete) (?:la |le )?led(?: de l[’\']esp32)?'),('led_status',r'(?:quel est l[’\']etat de la led|etat (?:de la )?led|la led est elle allumee|la led est-elle allumee)'),('led_last_off',r'(?:quand la led a-t-elle ete eteinte(?: pour la derniere fois)?|quand la led a ete eteinte|derniere extinction(?: de la led)?)'),('report',r'(?:genere|telecharge|cree|donne-moi) (?:un |le )?rapport(?: pdf| de supervision| des incidents| cc3)?'),('pipeline',r'(?:verifie|diagnostique) (?:tout )?(?:le )?pipeline'),('incidents',r'(?:affiche|montre|consulte) (?:les |l[’\']historique des )?incidents')]
    for a,p in patterns:
        if re.fullmatch(p,s): return a,None
    for a,p in [('pause_turbine',r'(?:simule une panne de|suspends|mets en pause|arrete) (t10[123])'),('resume_turbine',r'(?:redemarre|relance|reprends|retablis) (t10[123])')]:
        m=re.fullmatch(p,s)
        if m:return a,m.group(1).upper()
    return None

class Pending:
    def __init__(self,clock=time.monotonic):self.clock=clock; self.lock=threading.Lock(); self.items={}
    def propose(self,action,turbine=None):
        action,turbine=validate(action,turbine)
        label=ACTIONS[action]+(' '+turbine if turbine else '')
        with self.lock:
            now=self.clock();self.items={k:v for k,v in self.items.items() if v[0]>now}
            if len(self.items)>=64: raise ValueError('Trop de confirmations en attente.')
            token=secrets.token_urlsafe(24);self.items[token]=(now+90,action,turbine)
        return {'answer':'Action proposée : '+label+'. Confirme pour exécuter.','confirmation':{'id':token,'label':label,'expires_seconds':90}}
    def consume(self,token):
        if not isinstance(token,str):raise ValueError('Confirmation invalide.')
        with self.lock:item=self.items.pop(token,None)
        if not item or item[0]<=self.clock():raise ValueError('Confirmation expirée, annulée ou déjà utilisée.')
        return item[1:]
    def cancel(self,token):
        if isinstance(token,str):
            with self.lock:self.items.pop(token,None)
