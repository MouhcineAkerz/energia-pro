import json
import math
from datetime import datetime

import paho.mqtt.client as mqtt
import redis


STREAM_NAME = "wind:measurements"

redis_client = redis.Redis(
    host="127.0.0.1",
    port=6380,
    decode_responses=True,
    socket_connect_timeout=5,
    socket_timeout=5,
)


def clean_number(value):
    """Convertir les valeurs manquantes ou NaN en null."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Une mesure doit etre numerique")

    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def on_connect(client, userdata, flags, reason_code, properties):
    if reason_code.is_failure:
        print(f"Connexion MQTT refusee : {reason_code}", flush=True)
        return

    client.subscribe("wind/turbine/data/+")
    print("MQTT connecte. Ecoute de T101, T102 et T103.", flush=True)


def on_message(client, userdata, message):
    try:
        payload = json.loads(message.payload.decode("utf-8"))
        turbine_id = payload["turbine_id"]
        row_id = payload["# row"]
        data = payload["data"]

        if turbine_id not in ("T101", "T102", "T103"):
            raise ValueError("Identifiant d'eolienne inconnu")

        if message.topic != f"wind/turbine/data/{turbine_id}":
            raise ValueError("Le topic et l'identifiant ne correspondent pas")

        if not isinstance(data, dict):
            raise ValueError("Le champ data doit etre un objet JSON")

        if type(row_id) is not int or row_id < 0:
            raise ValueError("Numero de mesure invalide")

        # Les generateurs utilisent l'heure locale de ce meme PC.
        timestamp = datetime.fromisoformat(
            data["# Date and time"]
        ).astimezone().isoformat()

        measurement = {
            "_id": f"{turbine_id}|{timestamp}|{row_id}",
            "turbine_id": turbine_id,
            "row_id": row_id,
            "timestamp": timestamp,
            "wind_speed_ms": clean_number(data.get("Wind speed (m/s)")),
            "power_kw": clean_number(data.get("Power (kW)")),
            "energy_kwh": clean_number(data.get("Energy Export (kWh)")),
        }

        cleaned_json = json.dumps(measurement, allow_nan=False)

    except (KeyError, TypeError, ValueError, OverflowError) as error:
        print(f"Message invalide ignore : {error}", flush=True)
        return

    stream_id = redis_client.xadd(
        STREAM_NAME,
        {"payload": cleaned_json},
    )
    print(f"{turbine_id} -> Redis Streams | {stream_id}", flush=True)


if __name__ == "__main__":
    client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2
    )
    client.on_connect = on_connect
    client.on_message = on_message
    client.reconnect_delay_set(min_delay=1, max_delay=30)

    try:
        redis_client.ping()
        print("Redis connecte sur le port 6380.", flush=True)

        client.connect("127.0.0.1", 1883, keepalive=60)
        client.loop_forever()

    except KeyboardInterrupt:
        print("Collecte arretee.")

    except (OSError, redis.RedisError) as error:
        raise SystemExit(f"Collecte interrompue : {error}")

    finally:
        client.disconnect()
        redis_client.close()
