<p align="center"><img src="docs/banniere.svg" alt="ENERGIA PRO : supervision temps réel d'un parc éolien" width="100%"></p>

<p align="center">
  <a href="https://github.com/MouhcineAkerz/energia-pro/actions/workflows/ci.yml"><img alt="ci" src="https://github.com/MouhcineAkerz/energia-pro/actions/workflows/ci.yml/badge.svg"></a>
  <img alt="Python" src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white">
  <img alt="MQTT" src="https://img.shields.io/badge/MQTT-Mosquitto-660066?logo=eclipsemosquitto&logoColor=white">
  <img alt="Redis" src="https://img.shields.io/badge/Redis-Streams-DC382D?logo=redis&logoColor=white">
  <img alt="MongoDB" src="https://img.shields.io/badge/MongoDB-agrégations-47A248?logo=mongodb&logoColor=white">
  <img alt="Docker" src="https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white">
  <img alt="scikit-learn" src="https://img.shields.io/badge/scikit--learn-ML-F7931E?logo=scikitlearn&logoColor=white">
  <img alt="ESP32" src="https://img.shields.io/badge/ESP32--CAM-IoT-E7352C?logo=espressif&logoColor=white">
</p>

Plateforme Big Data et IoT qui suit 3 éoliennes simulées en temps réel. Chaque mesure part d'un générateur Python, passe par MQTT, est nettoyée puis mise en file dans Redis Streams, et finit dans MongoDB. Un tableau de bord web lit la base, calcule les indicateurs, détecte une éolienne muette et peut faire clignoter la LED d'un ESP32-CAM.

> Projet du module NoSQL / Big Data (CC3), CMC Casablanca-Settat. Les données sont simulées : ce n'est pas un vrai parc.

<p align="center"><img src="docs/captures/vue-ensemble.jpg" alt="Vue d'ensemble du tableau de bord ENERGIA : puissance, vent moyen, 3 turbines sur 3 avec des données récentes" width="100%"></p>

## Points clés

- **Pipeline événementiel complet** : 3 générateurs → MQTT (Mosquitto) → nettoyage → Redis Streams (consumer group) → MongoDB.
- **Plus de 129 000 événements traités** ; retard du consumer group ramené de 12 898 à 464 messages (environ 96 %).
- **4 agrégations MongoDB** : vent moyen par heure, ratio puissance / vent, énergie quotidienne et totale par éolienne.
- **Détection d'une éolienne muette** (plus de 10 s sans message) et **alerte physique** sur la LED d'un ESP32-CAM, pilotée par MQTT.
- **Machine learning** : Isolation Forest pour les anomalies, Random Forest pour prévoir la puissance, découpage chronologique et comparaison à une référence naïve.
- **Assistant IA** (OpenAI, function calling) : il répond sur les données et propose des actions (LED, pause d'une turbine), chacune confirmée par un jeton à usage unique valable 90 s.
- **Rapport PDF** généré localement avec ReportLab, sans appel à l'IA.

## Architecture

```mermaid
flowchart LR
    subgraph Sources["Éoliennes simulées (Docker Compose)"]
        T1[T101] & T2[T102] & T3[T103]
    end
    T1 & T2 & T3 -- "wind/turbine/data/T10x<br/>1 msg/s" --> M[(Mosquitto<br/>MQTT :1883)]
    M --> E["pipeline/mqtt_to_redis.py<br/>validation + nettoyage"]
    E -- XADD --> R[(Redis Streams<br/>wind:measurements :6380)]
    R -- "consumer group<br/>mongo-storage" --> DB[(MongoDB<br/>wind_farm.measurements :27018)]
    DB --> A["app.py<br/>tableau de bord :8765"]
    M <--> A
    A -- "wind/alerts/led<br/>ALERT / OK" --> L[ESP32-CAM<br/>LED GPIO 4]
    A --> IA[Assistant IA<br/>OpenAI]
    A --> PDF[Rapport PDF]
```

| Étape | Fichier | Rôle |
|---|---|---|
| Génération | `generators/Turibne_10x_Data_Generator.py` | Une mesure par seconde (vent, puissance, énergie), 8 % de valeurs nulles, pause possible pour la démo |
| Ingestion | `pipeline/mqtt_to_redis.py` | Vérifie turbine, topic et types, remplace les NaN par `null`, écrit dans le stream |
| Stockage | `redis_to_mongo.py` (bientôt dans `pipeline/`) | Lit le stream avec le groupe `mongo-storage` et insère dans MongoDB |
| Supervision | `app.py`, `upgrades.py`, `actions.py`, `web/` | Serveur HTTP local, indicateurs, journal MQTT, ML, PDF, assistant |
| Orchestration | `compose.yaml`, `launch.py`, `scripts/ENERGIA_START.ps1` | Conteneurs des générateurs, lancement et contrôles au démarrage |

## Captures

<table>
  <tr>
    <td><img src="docs/captures/graphiques.jpg" alt="Courbes de puissance et de vent des 3 turbines, tableau d'état et de performances"></td>
    <td><img src="docs/captures/analyses.jpg" alt="Analyses détaillées : puissance moyenne et énergie par turbine, nuage vent / puissance"></td>
  </tr>
  <tr>
    <td align="center"><sub>Courbes temps réel et état des turbines</sub></td>
    <td align="center"><sub>Analyses par turbine</sub></td>
  </tr>
</table>

<sub>Captures prises avec `scripts/demo_sans_docker.py`, sur des données simulées.</sub>

## Essayer en 1 minute, sans Docker

Le script de démo remplace MongoDB et Redis par des versions en mémoire et remplit la base avec 300 mesures simulées par turbine.

```bash
pip install -r requirements.txt -r requirements-demo.txt
python scripts/demo_sans_docker.py
# puis ouvrir http://127.0.0.1:8765/
```

## Lancer la vraie chaîne (Windows)

Prérequis : Docker Desktop, Python 3.12, et 3 conteneurs `mosquitto-cc3` (port 1883), `redis-cc3` (port 6380) et `mongo-cc3` (port 27018).

```powershell
python -m pip install -r requirements.txt
python launch.py                      # vérifie Docker, les ports et lance ce qui manque
# ou, si Docker Compose ne peut pas construire l'image :
python launch.py --local-generators
```

Le lanceur redémarre les conteneurs, vérifie les `PING` Redis et MongoDB, démarre les générateurs puis ouvre le tableau de bord sur http://127.0.0.1:8765. Il contrôle aussi que Redis et MongoDB reçoivent de nouveaux messages.

Clé OpenAI (facultative) : variable `OPENAI_API_KEY`, ou saisie dans l'onglet Paramètres, qui la range dans le coffre Windows via `keyring`. Les commandes exactes du chatbot (« Allume la LED. », « Simule une panne de T102. ») marchent sans clé.

### Topics MQTT

| Topic | Valeurs | Rôle |
|---|---|---|
| `wind/turbine/data/T101..T103` | JSON | Mesures des éoliennes |
| `wind/alerts/led` | `ALERT` / `OK` | Consigne envoyée à l'ESP32 |
| `wind/esp32/status` | `online` / `offline` | État de la liaison de la carte |
| `wind/esp32/led/state` | `WAITING` / `ALERT` / `OK` | Dernière consigne reconnue par la carte |

## Sécurité

- Le serveur n'écoute que sur `127.0.0.1` et vérifie `Host`, `Origin` et un jeton aléatoire tiré à chaque démarrage.
- Aucune clé dans le code : l'API OpenAI passe par une variable d'environnement ou le coffre Windows.
- Chaque action d'écriture proposée par l'assistant demande une confirmation explicite.

## Limites

- Données simulées ; l'« énergie par message » n'est pas une énergie physique.
- Une confirmation MQTT de l'ESP32 n'est pas une mesure optique de la LED.
- La prévision ML porte sur l'échantillon suivant uniquement, et seulement si le modèle bat la référence naïve.

## Structure

```
energia-pro/
├── app.py                 serveur HTTP et API du tableau de bord
├── upgrades.py            agrégations MongoDB, journal MQTT, ML, PDF
├── actions.py             actions de l'assistant et confirmations
├── launch.py              lanceur avec contrôles
├── compose.yaml           générateurs en conteneurs
├── generators/            3 générateurs de mesures
├── pipeline/              ingestion MQTT → Redis Streams
├── web/                   interface (HTML, CSS, JavaScript sans framework)
├── scripts/               démo sans Docker, lanceur PowerShell
└── docs/                  bannière et captures
```

---

<p align="center">Réalisé par <a href="https://github.com/MouhcineAkerz">Mouhcine Akerzoul</a> · Casablanca</p>
