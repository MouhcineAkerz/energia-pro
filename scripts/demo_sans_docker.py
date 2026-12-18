"""Lance le tableau de bord ENERGIA sans Docker, MongoDB ni Redis.

Remplace MongoDB par mongomock et Redis par fakeredis, remplit la base avec
300 mesures simulées par éolienne (mêmes lois que les générateurs), puis sert
l'interface sur http://127.0.0.1:8765/. MQTT reste « non connecté ».

    pip install -r requirements.txt -r requirements-demo.txt
    python scripts/demo_sans_docker.py
"""
import random
import sys
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

import fakeredis
import mongomock
import numpy as np
import pymongo
import redis

pymongo.MongoClient = mongomock.MongoClient
_SERVER = fakeredis.FakeServer()
redis.Redis = lambda *a, **k: fakeredis.FakeRedis(server=_SERVER, decode_responses=True)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app  # noqa: E402  (importé après les remplacements)


def remplir(nb=300):
    random.seed(1)
    np.random.seed(1)
    now = datetime.now(timezone.utc)
    docs = []
    for turbine in app.TURBINES:
        for i in range(nb):
            wind = float(np.clip(np.random.normal(5.98, 2.53), 0.1, 21.56))
            power = float(np.clip(wind * np.random.normal(90, 25), -15.41, 2068.89))
            if random.random() < 0.08:
                wind = None
            if random.random() < 0.05:
                power = None
            energy = 0.0 if power is None or power <= 0 else min(power * 0.25, 412)
            docs.append({
                "turbine_id": turbine,
                "timestamp": now - timedelta(seconds=nb - i),
                "wind_speed_ms": wind,
                "power_kw": power,
                "energy_kwh": round(energy, 2),
            })
    app.COL.insert_many(docs)


if __name__ == "__main__":
    remplir()
    server = ThreadingHTTPServer(("127.0.0.1", app.PORT), app.Handler)
    print(f"Démo prête : http://127.0.0.1:{app.PORT}/ (données simulées, Ctrl+C pour arrêter)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
