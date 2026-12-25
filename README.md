# ENERGIA PRO

**When a wind turbine sends nothing for ten seconds, is it down or just silent?**

ENERGIA PRO follows measurements from three simulated wind turbines in real time. It validates each message, queues it, stores it and reports a turbine that stops transmitting. I built it for the NoSQL module at CMC Casablanca-Settat in November and December 2026.

![ENERGIA PRO dashboard with power, average wind speed and the state of three simulated turbines](docs/captures/vue-ensemble.jpg)

<sub>Dashboard running in demo mode with simulated data. The interface is in French.</sub>

## The path of one measurement

```mermaid
flowchart LR
    G[3 Python generators<br/>about 1 message per second] -->|MQTT| V[Validation]
    V -->|XADD| R[(Redis Streams)]
    R -->|consumer group| M[(MongoDB)]
    M --> D[Dashboard]
    G -->|MQTT| S[Silence monitor<br/>10 seconds]
    S -->|ALERT or OK| L[ESP32-CAM LED]
```

1. A generator publishes wind speed, power and energy. About 8% of the values are deliberately missing.
2. `pipeline/mqtt_to_redis.py` checks the turbine, the topic and the data types. A missing value stays `null` and is never replaced by zero.
3. Redis Streams keeps the message until the storage worker has written it to MongoDB. The worker acknowledges a message only after the write.
4. A separate monitor watches the MQTT flow. After 10 seconds without a message from a turbine, it sends `ALERT` to the ESP32-CAM.

## Measured on 2 December 2026

| What | Value |
|---|---:|
| Messages recorded in the Redis stream | 129,625 |
| Measurements stored in MongoDB with a valid energy value | 105,208 |
| Period covered by the stored data | 24 November to 2 December 2026, 6 days with data |

The two totals differ because they are separate snapshots, and because the storage worker was 12,898 messages behind at one point that day. All data is simulated.

The LED was tested on the real board. An alert proves that messages stopped arriving. It does not prove that a turbine has failed, because a network cut looks the same.

## Try it without Docker

You need Python 3.12. This demo replaces MongoDB and Redis with in-memory versions and loads 300 simulated measurements per turbine.

```bash
git clone https://github.com/MouhcineAkerz/energia-pro.git
cd energia-pro
pip install -r requirements.txt -r requirements-demo.txt
python scripts/demo_sans_docker.py
```

Then open http://127.0.0.1:8765/. The same start-up is checked by GitHub Actions on every push.

![Power and wind speed charts for the three simulated turbines](docs/captures/graphiques.jpg)

## Run the full chain

The full chain needs Docker Desktop with Mosquitto, Redis and MongoDB, and an ESP32-CAM for the light.

**It cannot be started from this repository alone yet.** The storage worker (`redis_to_mongo.py`), the silence monitor (`surveillance_eoliennes.py`) and the ESP32 sketch are still missing here. `launch.py` looks for the two scripts on the computer and stops if it does not find them.

## Main files

| File | Role |
|---|---|
| `generators/` | One data generator per turbine |
| `pipeline/mqtt_to_redis.py` | Validation and writing to Redis Streams |
| `upgrades.py` | Four MongoDB aggregations, alert history, anomaly detection and PDF report |
| `app.py`, `web/` | Local web server and dashboard |
| `actions.py` | Assistant actions, each confirmed with a single-use token |
| `scripts/demo_sans_docker.py` | Demo without Docker |

## Limits

- The turbines are simulated, and the "energy per message" is not a physical amount of energy.
- Everything runs on one computer with a single Redis server, so high availability is not demonstrated.
- Anomaly detection uses an Isolation Forest set to flag about 5% of readings. These are statistical signals, not confirmed faults.
- The power forecast covers only the next reading. It is shown only when it does at least as well as repeating the last value.
- The OpenAI assistant is optional, needs your own API key and has no automated test.

## Security

The server listens on `127.0.0.1` only and checks the host, the origin and a random token created at each start. No API key is stored in the code.

---

[Mouhcine Akerzoul](https://github.com/MouhcineAkerz), Casablanca
