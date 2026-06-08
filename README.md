# extract_gdp

Extraction automatique des **Guides Particuliers de Port (GDP)** au format PDF vers une base de **fichiers JSON structurés**, prêts à alimenter l'application **ESCALE**.

Le script parcourt une arborescence de PDF (un par port), extrait le texte de chaque guide, puis interroge l'**API Mistral** pour structurer les informations selon un schéma normalisé : un bloc d'identité `port` + un bloc `guide_port` plat de 28 champs et 2 tableaux.

---

## Sommaire

- [Fonctionnement](#fonctionnement)
- [Arborescence](#arborescence)
- [Prérequis & installation](#prérequis--installation)
- [Configuration](#configuration)
- [Utilisation](#utilisation)
- [Format de sortie](#format-de-sortie)
- [Zones maritimes](#zones-maritimes)
- [Paramètres avancés](#paramètres-avancés)
- [Dépannage](#dépannage)

---

## Fonctionnement

```
Pays/<pays>/<port>/guide.pdf
        │
        ▼
  pdfplumber  ──►  extraction + nettoyage du texte
        │
        ▼
  API Mistral ──►  structuration en JSON plat (28 champs + 2 tableaux + zone)
        │
        ▼
  build_output ─►  { port: {...identité}, guide_port: {...plat} }
        │
        ▼
Results/<pays>/<port>/<port>.json
```

- **Identité du port** (`nom`, `pays`) : déduite du chemin du fichier (fiable, sans devinette).
- **Coordonnées** (`lat`, `lon`) : parsées en *floats* depuis le champ `port_coords`.
- **Zone maritime** : déduite par Mistral, puis **validée** contre la liste ESCALE autorisée.

---

## Arborescence

L'entrée doit respecter la structure `Pays/<pays>/<port>/<fichier>.pdf` :

```
extract_gdp/
├── Pays/
│   ├── Chypre/Larnaca/Larnaca-PCE_2024.pdf
│   ├── Israel/Haifa/HAIFA.pdf
│   ├── Italie/Palerme/Palerme.pdf
│   └── ...
├── Results/                      ← généré automatiquement
│   ├── Chypre/Larnaca/Larnaca.json
│   ├── Israel/Haifa/Haifa.json
│   └── ...
├── script.py
├── .env                          ← contient la clé API (jamais committé)
└── README.md
```

Le nom du fichier JSON et le nom du port proviennent du **dossier parent** du PDF (ex. `Pays/Malte/La Valette/...` → port `La Valette`).

---

## Prérequis & installation

- **Python 3.10+** (testé avec 3.14)
- Une **clé API Mistral** ([console.mistral.ai](https://console.mistral.ai))

Installer les dépendances :

```powershell
py -m pip install pdfplumber requests python-dotenv
```

---

## Configuration

Créer un fichier `.env` à la racine du projet :

```
MISTRAL_API_KEY=ta_cle_ici
```

> Le `.env` est listé dans `.gitignore` : la clé n'est jamais versionnée.

---

## Utilisation

Depuis le dossier du projet :

```powershell
py script.py
```

Le script :
1. recense tous les PDF sous `Pays/`,
2. les traite en parallèle (3 à la fois par défaut),
3. écrit un JSON par port dans `Results/`, en respectant l'arborescence.

> ⚠️ Chaque exécution **écrase** les JSON existants (pas de sauvegarde automatique). Faites une copie de `Results/` au préalable si besoin.

---

## Format de sortie

Chaque port produit un fichier JSON à deux blocs :

```json
{
  "port": {
    "nom": "Haïfa",
    "pays": "Israël",
    "zone": "MEDOR",
    "lat": 32.8189,
    "lon": 34.9896
  },
  "guide_port": {
    "port_coords": "32.8189, 34.9896",
    "port_apercu": "Haïfa est…",
    "att_carac": "L'atterrissage radar est facilité…",
    "att_senin": "",
    "veille_radio": [["16", "156.8 MHz", "Contact initial et urgences"]],
    "ep_salut": "Pas de salut à la terre.",
    "ep_pilotage_oblig": "Oui",
    "ep_pilotage_contact": "",
    "ep_pilotage_obs": "",
    "ep_remor_oblig": "",
    "ep_remor_nb": "",
    "ep_remor_obs": "",
    "rav_comb_dispo": "Oui",
    "rav_comb_types": "",
    "rav_comb_obs": "",
    "rav_eau_dispo": "",
    "rav_eau_qualite": "",
    "rav_eau_obs": "",
    "rav_elec_dispo": "",
    "rav_elec_spec": "",
    "rav_elec_obs": "",
    "med_ssp": "Service sanitaire du port…",
    "med_hopitaux": "",
    "telephones": [["Direction du port", "04/51.83.75", ""]],
    "cp_autorites": "Autorités du port…",
    "cp_circulation": "",
    "cp_locales": "",
    "cp_incendie": "",
    "cp_douane": "",
    "cp_autorisations": "",
    "cultes_lieux": "Messes en anglais…",
    "cultes_cimetiere": ""
  }
}
```

- **`port`** — bloc d'identité pour la création/mise à jour dans ESCALE.
- **`guide_port`** — objet *plat* calquant exactement le modèle (28 champs + les 2 tableaux `veille_radio` et `telephones`). Les tableaux suivent le format `[[col1, col2, col3], ...]`.

Un champ absent du PDF est laissé **vide** (`""` ou `[]`) — le script n'invente jamais de données.

---

## Zones maritimes

La `zone` est déduite par Mistral puis validée. Seuls ces codes ESCALE sont acceptés (toute autre valeur est remplacée par `""`) :

| Bassin | Codes |
|---|---|
| Méditerranée | `MEDOC`, `MEDCENT`, `MEDOR`, `MERNOIRE` |
| Atlantique | `ATLNO`, `ATLNE`, `ATLCO`, `ATLCE`, `ATLSO`, `ATLSE` |

Pour ajouter une zone, complétez l'ensemble `ZONES_VALIDES` dans `script.py`.

---

## Paramètres avancés

Réglables en haut de `script.py` :

| Paramètre | Défaut | Rôle |
|---|---|---|
| `MAX_WORKERS` | `3` | Nombre de PDF traités en parallèle |
| `REQUEST_DELAY` | `1` | Délai (s) entre les requêtes |
| `REQUEST_TIMEOUT` | `120` | Timeout (s) par appel API |
| `MAX_RETRIES` | `2` | Tentatives en cas de timeout/erreur réseau |
| `model` | `mistral-medium` | Modèle Mistral utilisé |
| `max_tokens` | `4096` | Taille max de la réponse (évite la troncature JSON) |

---

## Dépannage

| Symptôme | Cause probable | Solution |
|---|---|---|
| `No module named 'pdfplumber'` | Dépendances non installées | `py -m pip install pdfplumber requests python-dotenv` |
| `Read timed out` | Gros PDF / réseau lent | Augmenter `REQUEST_TIMEOUT`, baisser `MAX_WORKERS` |
| JSON tronqué (`Unterminated string`) | Réponse coupée | Augmenter `max_tokens` |
| `Aucun texte extrait` | PDF scanné (image) | OCR requis (non géré par le script) |
| `zone … non reconnue` | Mistral a renvoyé un code hors liste | Normal : la zone est mise à `""`, à compléter à la main |
| Utilisation API affichée à `0 %` | Arrondi / latence du dashboard | Consommation réelle visible dans **Billing/Invoices**, pas dans le % de quota |
