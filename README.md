# extract_gdp

## Formats pris en charge

Le script regroupe maintenant les documents d'un meme port avant de produire
un JSON unique. Les formats acceptes sont :

- PDF texte ou scanne ;
- Word `.doc` et `.docx` ;
- PowerPoint `.ppt`, `.pptx` et `.pps` ;
- images `.png`, `.jpg`, `.jpeg`, `.gif` et `.bmp`.

Les PDF texte, DOCX et PPTX sont lus localement. Les anciens formats Office
(`.doc`, `.ppt`, `.pps`) sont lus via Word/PowerPoint installes sur la machine
(COM, dependance `pywin32`) car l'API OCR Mistral ne les accepte pas (503) ;
s'ils contiennent surtout des scans, ils sont convertis en PDF puis envoyes a
l'OCR. Les images et les PDF scannes passent par l'OCR Mistral.

Par defaut, seuls les ports sans JSON dans `Results/` sont traites :

```powershell
# Controle sans appel API
py script.py --dry-run

# Un port ou un pays seulement
py script.py --port "detroits turcs"

# Inclure les JSON deja existants
py script.py --overwrite

# Copier/renommer uniquement les photos (pas d'extraction de guide)
py script.py --photos-only

# Mettre a jour uniquement la cle 'passages' des JSON existants (sans appel API)
py script.py --passages-only
```

Extraction automatique des **Guides Particuliers de Port (GDP)** au format PDF vers une base de **fichiers JSON structurés**, prêts à alimenter l'application **ESCALE**.

Le script parcourt une arborescence de PDF (un par port), extrait le texte de chaque guide, puis interroge l'**API Mistral** pour structurer les informations selon un schéma normalisé : un bloc d'identité `port` + une liste `quais` (8 champs ESCALE par quai) + une liste `photos` + un bloc `guide_port` plat de 28 champs et 2 tableaux.

Les photos du port sont copiées dans `Results/<pays>/<port>/photos/` avec un **nom normé généré par le modèle vision Mistral** (ex. `IMG_0216.JPG` → `vue-aerienne-canal-suez.jpg`), pour pouvoir être affichées dans les fiches ESCALE. Les images **embarquées dans les documents** sont aussi extraites en pleine qualité et suivent le même circuit :

- **PDF** — images extraites via PyMuPDF (`fitz`) ;
- **Word** `.docx` (dossier `word/media/`) et `.doc` (conversion PDF via Word COM) ;
- **PowerPoint** `.pptx` (dossier `ppt/media/`), `.ppt`/`.pps` (conversion `.pptx` temporaire via PowerPoint COM).

Les petites images décoratives (icônes, puces, logos, filets) sont **écartées par taille** (`is_real_photo`), et les doublons exacts (même contenu, hash SHA-1) ne sont copiés qu'une fois par port.

---

## Sommaire

- [Fonctionnement](#fonctionnement)
- [Arborescence](#arborescence)
- [Prérequis & installation](#prérequis--installation)
- [Configuration](#configuration)
- [Utilisation](#utilisation)
- [Vérification / audit](#vérification--audit)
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
py -m pip install pdfplumber requests python-dotenv pywin32 pymupdf Pillow
```

> `pywin32` sert a lire les anciens formats Office (`.doc`, `.ppt`, `.pps`)
> via Word/PowerPoint, qui doivent etre installes sur la machine.
> `pymupdf` + `Pillow` servent a extraire les images embarquees dans les PDF
> (et a filtrer les icones/logos par taille).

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
2. traite les ports un par un, avec au moins `REQUEST_DELAY` secondes entre chaque appel API (rate-limit Mistral),
3. écrit un JSON par port dans `Results/`, en respectant l'arborescence,
4. liste à la fin les ports en échec — il suffit de relancer `py script.py` pour les reprendre.

> ⚠️ Chaque exécution **écrase** les JSON existants (pas de sauvegarde automatique). Faites une copie de `Results/` au préalable si besoin.

---

## Vérification / audit

`audit.py` contrôle la donnée déjà produite dans `Results/` (sans la régénérer)
et écrit un rapport. Il réutilise les mêmes ports que l'extraction
(`discover_ports`) et couvre trois niveaux :

1. **Structurel** (gratuit, toujours actif) — clés attendues, types des tableaux
   (`veille_radio`/`telephones`), `zone`/`type` de quai valides, `lat`/`lon`
   dans la plage régionale, **quais en double**, photos référencées mais
   absentes du disque, et **incohérences de type** d'un champ entre ports
   (ex. `med_hopitaux` tantôt texte tantôt liste — utile à connaître avant
   l'import ESCALE).
2. **Complétude** (gratuit) — taux de remplissage par champ, score par port,
   repérage des **ports quasi vides** (extraction probablement ratée).
3. **Exactitude vs source** :
   - **grounding** (gratuit, actif par défaut) — les valeurs factuelles atomiques
     (téléphones, fréquences VHF, longueurs/hauteurs de quai, passages)
     apparaissent-elles dans le **texte source local** ? Sinon, elles sont
     signalées (hallucination possible). Les champs de prose synthétisée
     (`port_apercu`, `*_obs`, …) sont volontairement exclus de ce contrôle.
   - **juge LLM** (`--llm`, **payant**, opt-in) — un appel Mistral par port
     compare le JSON au texte source et liste hallucinations / oublis / erreurs.

Le texte source local (sans OCR ni API) est mis en cache dans
`Results/<…>/_source.txt` pour accélérer les ré-exécutions.

```powershell
# Audit complet gratuit (structurel + complétude + grounding)
py audit.py

# Audit instantané, JSON seuls (pas de relecture des sources)
py audit.py --no-grounding

# Un seul port / pays / fragment de chemin
py audit.py --port odessa

# Ajouter le juge LLM (1 appel API par port — coûteux, filtrer avec --port)
py audit.py --llm --port odessa

# Ignorer le cache et relire les sources
py audit.py --no-cache
```

Sorties (dans `Results/_audit/`) :

- **résumé console** — ports en erreur/warning, champs à type incohérent, taux
  de remplissage les plus faibles, ports les plus vides ;
- **`audit_report.json`** — détail par port : `erreurs`, `warnings`,
  `fill_score`, `grounding_flags`, `llm_flags` ;
- **`audit_report.csv`** (séparateur `;`, ouvrable Excel) — matrice
  ports × champs (1 = rempli, 0 = vide) + compteurs, triée du port le plus
  vide au plus complet.

---

## Format de sortie

Chaque port produit un fichier JSON à six blocs (`port`, `quais`, `passages`, `photos`, `fiabilite`, `guide_port`) :

```json
{
  "port": {
    "nom": "Haïfa",
    "pays": "Israël",
    "zone": "MEDOR",
    "lat": 32.8189,
    "lon": 34.9896
  },
  "quais": [
    {
      "nom": "Quai Ouest",
      "axe": "045°",
      "type": "creux",
      "longueur": "200 m",
      "hauteur": "TE 8 m",
      "bollards": "",
      "defenses": "Pneumatiques",
      "coupee": ""
    }
  ],
  "passages": [
    ["BSAM SEINE", "Août 2025"],
    ["TAAPE", "Octobre 2005"]
  ],
  "photos": ["photos/vue-aerienne-port.jpg", "photos/carte-approche.png"],
  "fiabilite": {
    "score_global": 0.78,
    "champs_absents": ["att_senin", "quais[1].type"],
    "champs_incertains": [
      {"champ": "quais[0].type", "severite": "deduit", "raison": "type deduit (non explicite dans le guide)"},
      {"champ": "telephones", "severite": "possible_hallucination", "raison": "non retrouve dans la source (Direction du port: 04/51.83.75)"}
    ]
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
- **`quais`** — une entrée par quai/poste d'accostage décrit dans les sources, avec les 8 champs du formulaire quai d'ESCALE (`nom`, `axe`, `type`, `longueur`, `hauteur`, `bollards`, `defenses`, `coupee`). Liste vide si aucun quai n'est décrit. Le `type` de construction (`creux`/`plein`) est rarement énoncé tel quel dans les guides : il est **résolu en trois temps** — valeur explicite du guide → **heuristique** par mots-clés (`appontement`, `sur pieux`, `ponton` → `creux` ; `quai-poids`, `caisson`, `remblai` → `plein`) → **2ᵉ passe Mistral ciblée** (un seul appel par port, uniquement s'il reste des quais sans type). Toute valeur non `creux`/`plein` reste `""`, et l'origine (déduit / absent) est tracée dans le bloc `fiabilite`.
- **`passages`** — liste des derniers bâtiments ayant fait escale, sous forme de paires `[nom, date]` (date en texte libre : `"Octobre 2005"`, `"Juin/Juillet 2008"`). Extraite par **parsing déterministe** (sans appel API) du bloc « Derniers bâtiments ayant fait escale dans ce port » du guide, et **ordonnée du plus récent au plus ancien** (les guides les listent dans l'ordre inverse). Liste vide `[]` si le bloc est absent.
- **`photos`** — chemins relatifs des images copiées dans `photos/` à côté du JSON, renommées d'après leur contenu (analyse vision). Le dossier `photos/` existant est réutilisé tel quel (pas de nouveaux appels API) sauf `--overwrite`.
- **`guide_port`** — objet *plat* calquant exactement le modèle (28 champs + les 2 tableaux `veille_radio` et `telephones`). Les tableaux suivent le format `[[col1, col2, col3], ...]` ; les autres champs sont **normalisés en chaînes** (une liste éventuelle est jointe par `« ; »`, un nombre est converti en texte), pour garantir un type cohérent d'un port à l'autre et fiabiliser un futur import en base.
- **`fiabilite`** — bloc de contrôle calculé à l'extraction :
  - `score_global` — taux de remplissage des 30 champs `guide_port` ;
  - `champs_absents` — champs `guide_port` vides + `port.zone/lat/lon` vides + `quais[i].type` non déterminés ;
  - `champs_incertains` — valeurs à vérifier : type de quai **déduit** (non explicite), et valeurs factuelles (téléphones, fréquences VHF, longueurs/hauteurs) **non retrouvées dans le texte source** (hallucination possible). Chaque entrée porte `champ`, `severite` et `raison`.

Un champ absent du PDF est laissé **vide** (`""` ou `[]`) — le script n'invente jamais de données ; les manques et incertitudes sont **listés dans `fiabilite`**.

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
| `MAX_WORKERS` | `1` | Nombre de ports traités en parallèle (1 = fiable vis-à-vis du rate-limit) |
| `REQUEST_DELAY` | `5` | Délai mini (s) entre deux appels API, tous threads confondus |
| `REQUEST_TIMEOUT` | `120` | Timeout (s) par appel API |
| `MAX_RETRIES` | `5` | Tentatives en cas de timeout/erreur réseau/429/5xx |
| `RATE_LIMIT_DELAY` | `20` | Attente (s) × tentative après un 429 ou une erreur 5xx |
| `model` | `mistral-medium` | Modèle Mistral utilisé |
| `max_tokens` | `8192` | Taille max de la réponse (évite la troncature JSON) |

---

## Dépannage

| Symptôme | Cause probable | Solution |
|---|---|---|
| `No module named 'pdfplumber'` | Dépendances non installées | `py -m pip install pdfplumber requests python-dotenv` |
| `Read timed out` | Gros PDF / réseau lent | Augmenter `REQUEST_TIMEOUT`, baisser `MAX_WORKERS` |
| JSON tronqué (`Unterminated string`) | Réponse coupée | Augmenter `max_tokens` |
| `Aucun texte extrait` | PDF scanné (image) | OCR requis (non géré par le script) |
| `503 Service Unavailable` sur `/v1/ocr` | Fichier `.doc`/`.ppt` envoyé à l'OCR (format non supporté) | Géré : lecture locale via Word/PowerPoint (`pywin32`) |
| `Erreur Office/COM` | Word/PowerPoint absent ou fichier corrompu | Installer Office, ou vérifier que le fichier s'ouvre à la main |
| `zone … non reconnue` | Mistral a renvoyé un code hors liste | Normal : la zone est mise à `""`, à compléter à la main |
| Utilisation API affichée à `0 %` | Arrondi / latence du dashboard | Consommation réelle visible dans **Billing/Invoices**, pas dans le % de quota |
