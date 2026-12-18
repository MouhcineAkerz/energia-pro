"""Windows launcher; no policy bypass, no container or data deletion."""
import argparse, json, os, re, socket, subprocess, sys, time, urllib.request
from pathlib import Path

ROOT=Path(__file__).resolve().parent
DOWNLOADS=Path.home()/'Downloads'
CONTAINERS=['mosquitto-cc3','redis-cc3','mongo-cc3']
NAMES=['redis_to_mongo.py','mqtt_to_redis.py','surveillance_eoliennes.py']

def run(*args,check=True):
    return subprocess.run(args,text=True,capture_output=True,check=check)

def wait(fn,seconds,description):
    deadline=time.monotonic()+seconds
    while time.monotonic()<deadline:
        try:
            if fn(): return
        except (OSError,subprocess.SubprocessError,ValueError): pass
        time.sleep(2)
    raise RuntimeError(description)

def port(n):
    try:
        with socket.create_connection(('127.0.0.1',n),timeout=1): return True
    except OSError: return False

def docker_ok(): return run('docker','info',check=False).returncode==0

def processes():
    q="Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*.exe' -or $_.Name -eq 'py.exe' } | Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"
    out=run('powershell.exe','-NoProfile','-Command',q).stdout.strip()
    d=json.loads(out) if out else []
    return [d] if isinstance(d,dict) else d

def match(proc,name):
    return bool(re.search(r'(?:^|[\\/\s\"])'+re.escape(name)+r'(?:$|[\s\"])',proc.get('CommandLine') or '',re.I))

def choose(name,explicit):
    if explicit:
        f=explicit/name
        if not f.is_file(): raise RuntimeError('Fichier absent : '+str(f))
        return f
    found=list(DOWNLOADS.rglob(name)); found=list(dict.fromkeys(f.resolve() for f in found if f.is_file()))
    if not found: raise RuntimeError('Fichier absent : '+name+' ; indique --pipeline "CHEMIN".')
    if len(found)==1: return found[0]
    print('Choisir la bonne version :',name)
    for i,f in enumerate(found,1): print(i,f)
    n=int(input('Numero : '))
    if not 1<=n<=len(found): raise ValueError('Choix invalide')
    return found[n-1]

def spawn(file):
    print('Lancement',file,flush=True)
    return subprocess.Popen([sys.executable,'-u',str(file)],cwd=file.parent,creationflags=getattr(subprocess,'CREATE_NEW_CONSOLE',0))

def count():
    q="db.getSiblingDB('wind_farm').measurements.countDocuments({})"
    return int(run('docker','exec','mongo-cc3','mongosh','--quiet','--eval',q).stdout.strip().splitlines()[-1])

def main():
    if os.name!='nt': raise RuntimeError('Ce lanceur est destine au PC Windows du CC3.')
    ap=argparse.ArgumentParser(); ap.add_argument('--pipeline',type=Path,help='dossier des 3 scripts CC3 existants'); ap.add_argument('--local-generators',action='store_true'); args=ap.parse_args()
    # Validate dependencies and old processes before making changes.
    import pymongo, paho.mqtt.client, redis, openai, keyring, sklearn, reportlab, numpy
    procs=processes()
    if port(8765): raise RuntimeError('Port 8765 deja occupe. Ferme le terminal de l ancien ENERGIA (Ctrl+C) puis relance.')
    if any(match(p,'alert_history.py') for p in procs): raise RuntimeError('Ferme l ancien alert_history.py (Ctrl+C). Le journal est integre a V3.')
    old=[p for p in procs if re.search(r'Tur(?:ib|bi)ne_10[123]_Data_Generator\.py',p.get('CommandLine') or '',re.I)]
    if old: raise RuntimeError('Des generateurs Python sont deja actifs. Ferme uniquement leurs terminaux avant de lancer V3.')
    pipeline={name:choose(name,args.pipeline) for name in NAMES if not any(match(p,name) for p in procs)}
    if not docker_ok():
        desktop=Path(os.environ.get('ProgramFiles',r'C:\Program Files'))/'Docker/Docker/Docker Desktop.exe'
        subprocess.Popen([str(desktop)])
        wait(docker_ok,180,'Docker indisponible')
    for name in CONTAINERS:
        r=run('docker','start',name,check=False)
        if r.returncode: raise RuntimeError(name+' : '+r.stderr.strip())
    for n in (1883,6380,27018): wait(lambda:port(n),60,f'Port {n} indisponible')
    wait(lambda:run('docker','exec','redis-cc3','redis-cli','PING',check=False).stdout.strip()=='PONG',45,'Redis ne repond pas')
    wait(lambda:count()>=0,60,'MongoDB ne repond pas')
    compose=['docker','compose','-f',str(ROOT/'compose.yaml')]
    if args.local_generators:
        active=run(*compose,'ps','--status','running','-q',check=False)
        if active.stdout.strip(): raise RuntimeError('Generateurs Compose actifs. Arrete-les avec docker compose stop avant le mode local.')
    # Reset only pause markers in our own new directory, never measurement data.
    for t in ('T101','T102','T103'):(ROOT/'demo_state'/f'{t}.pause').unlink(missing_ok=True)
    for name in NAMES:
        if name in pipeline:
            child=spawn(pipeline[name]);time.sleep(2)
            if child.poll() is not None: raise RuntimeError('Script arrete au demarrage : '+name)
        else: print(name,'deja actif')
    if args.local_generators:
        for f in sorted((ROOT/'generators').glob('*.py')):spawn(f)
    else:
        print('Docker Compose : generateurs avec redemarrage automatique',flush=True)
        subprocess.run([*compose,'up','-d','--build'],cwd=ROOT,check=True)
    before=count(); app=spawn(ROOT/'app.py')
    def app_ok():
        try:
            with urllib.request.urlopen('http://127.0.0.1:8765/',timeout=2) as r:return b'ENERGIA' in r.read()
        except OSError:return False
    wait(app_ok,45,'ENERGIA ne repond pas')
    try: wait(lambda:count()>before,35,'Aucune nouvelle mesure MongoDB: verifier les consoles et docker compose logs.')
    except RuntimeError as e: print('ATTENTION:',e)
    else:print('PIPELINE LIVE: MongoDB augmente.',flush=True)
    print('ENERGIA : http://127.0.0.1:8765 ; garder les consoles ouvertes.')
    print('ESP32 : verifier que son IP MQTT correspond a la nouvelle IP Wi-Fi. Aucun reflash automatique.')

if __name__=='__main__':
    try:main()
    except Exception as e:print('ERREUR:',e,file=sys.stderr);sys.exit(1)
