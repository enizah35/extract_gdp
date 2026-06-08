import os
import json
import re
import pdfplumber
import requests
from pathlib import Path
from dotenv import load_dotenv
from concurrent.futures import ThreadPoolExecutor, as_completed
import time

# --- CONFIGURATION ---
load_dotenv()  # Charge MISTRAL_API_KEY depuis .env
MISTRAL_API_KEY = os.getenv("MISTRAL_API_KEY")
MISTRAL_API_URL = "https://api.mistral.ai/v1/chat/completions"

# Chemins relatifs au dossier extract_gdp/
INPUT_DIR = Path("pays")    # Dossier contenant les PDFs
OUTPUT_DIR = Path("results") # Dossier de sortie pour les JSON
OUTPUT_DIR.mkdir(exist_ok=True)

# Paramètres pour l'API Mistral
MAX_WORKERS = 3    # Nombre de PDFs traités en parallèle (réduit pour éviter les timeouts)
REQUEST_DELAY = 1 # Délai entre les requêtes (en secondes)
REQUEST_TIMEOUT = 120 # Timeout par requête API (en secondes) - gros PDFs lents
MAX_RETRIES = 2   # Nombre de tentatives en cas de timeout/erreur réseau

# Normalisation des noms de pays (dossier → libellé propre attendu par ESCALE).
# Les pays non listés conservent le nom du dossier tel quel.
PAYS_NORMALISATION = {
    "Israel": "Israël",
}

# Zones maritimes ESCALE autorisées. Toute valeur produite par Mistral hors de
# cet ensemble est rejetée (remplacée par "").
ZONES_VALIDES = {
    "MEDOC", "MEDCENT", "MEDOR", "MERNOIRE",       # Bassin méditerranéen
    "ATLNO", "ATLNE", "ATLCO", "ATLCE", "ATLSO", "ATLSE",  # Bassin atlantique
}

# --- PROMPT MISTRAL (optimisé pour tes 28 champs + 2 tableaux) ---
EXTRACTION_PROMPT = """
Tu es un expert en extraction d'informations depuis des **Guides Particuliers de Port (GDP)** militaires.
Analyse **uniquement** le texte suivant et extrais **les 28 champs + 2 tableaux** ci-dessous.
**Règles strictes** :
- **Synthétiser** les champs longs (`port_apercu`, `att_carac`, etc.) en **2-4 phrases max**.
- Pour les **tableaux** (`veille_radio`, `telephones`), respecter le format `[[val1, val2, val3], ...]`.
- Si une information est **absente**, laisser la valeur **vide** (`""` ou `[]`).
- **Ne JAMAIS inventer** d'informations. Si un champ n'est pas clair, laisser vide.
- Prioriser les **données récentes** (ex: si une info date de 2026, l'utiliser plutôt qu'une info de 2011).

**Format de sortie obligatoire** : réponds **uniquement** avec un objet JSON **plat** (un seul niveau, sans regroupement par section) respectant exactement les clés ci-dessous, dans cet ordre (aucun texte avant ou après) :
{{
  "zone": "Code de la zone maritime du port. Réponds avec EXACTEMENT l'un de ces codes (en majuscules), aucun autre : MEDOC = Méditerranée occidentale (Espagne, France, Italie du nord-ouest, Maghreb occidental) ; MEDCENT = Méditerranée centrale (Italie du sud/Sicile, Malte, Adriatique/Croatie, Tunisie, Libye) ; MEDOR = Méditerranée orientale (Grèce, Turquie, Chypre, Israël, Liban, Égypte) ; MERNOIRE = mer Noire ; ATLNO/ATLNE/ATLCO/ATLCE/ATLSO/ATLSE = secteurs Atlantique (Nord-Ouest, Nord-Est, Centre-Ouest, Centre-Est, Sud-Ouest, Sud-Est). Choisis le code le plus pertinent selon la position du port.",
  "port_coords": "latitude, longitude (ex: 35.8989, 14.5146)",
  "port_apercu": "Synthèse en 2-4 phrases des généralités géographiques (localisation, topographie, climat, ports principaux).",
  "att_carac": "Synthèse des caractéristiques particulières (obstacles, amers, courants).",
  "att_senin": "Corrections/écarts SENIN (ou vide).",
  "veille_radio": [["canal", "fréquence MHz", "usage"]],
  "ep_salut": "Protocole de salut (ex: 21 coups de canon).",
  "ep_pilotage_oblig": "Oui/Non/Recommandé",
  "ep_pilotage_contact": "Contact (VHF/téléphone).",
  "ep_pilotage_obs": "Observations sur le pilotage.",
  "ep_remor_oblig": "Oui/Non",
  "ep_remor_nb": "Nombre de remorqueurs disponibles.",
  "ep_remor_obs": "Observations sur le remorquage.",
  "rav_comb_dispo": "Oui/Non/Partiel",
  "rav_comb_types": "Types de combustibles (ex: F76, GO, MDO).",
  "rav_comb_obs": "Observations sur les combustibles.",
  "rav_eau_dispo": "Oui/Non",
  "rav_eau_qualite": "Potable/Non potable",
  "rav_eau_obs": "Observations sur l'eau.",
  "rav_elec_dispo": "Oui/Non",
  "rav_elec_spec": "Spécifications (ex: 220V/50Hz).",
  "rav_elec_obs": "Observations sur l'électricité.",
  "med_ssp": "Contacts urgences/ambulances.",
  "med_hopitaux": "Liste des hôpitaux (nom + coordonnées).",
  "telephones": [["désignation", "numéro", "remarque"]],
  "cp_autorites": "Autorités du port (noms + contacts).",
  "cp_circulation": "Règles de circulation du personnel.",
  "cp_locales": "Consignes locales spécifiques.",
  "cp_incendie": "Moyens incendie (numéros/contacts).",
  "cp_douane": "Informations douane/police.",
  "cp_autorisations": "Autorisations (plongée, hélico, etc.).",
  "cultes_lieux": "Lieux de culte (noms + adresses).",
  "cultes_cimetiere": "Cimetières français (localisation)."
}}

**Texte à analyser** :
---
{text}
---
"""

# --- FONCTIONS ---
def clean_text(text):
    """Nettoyer le texte extrait du PDF."""
    text = re.sub(r"DIFFUSION RESTREINTE\s*", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"\|\s*---\s*\|.*?\|\s*---\s*\|", "", text, flags=re.DOTALL)
    text = re.sub(r"<[^>]+>", "", text)
    return text.strip()

def extract_text_from_pdf(pdf_path):
    """Extraire le texte d'un PDF (non scanné)."""
    text = ""
    try:
        with pdfplumber.open(pdf_path) as pdf:
            for page in pdf.pages:
                text += page.extract_text() + "\n"
    except Exception as e:
        print(f"Erreur lors de l'extraction du texte pour {pdf_path}: {e}")
    return clean_text(text)

def get_port_name(pdf_path):
    """Extraire le nom du port depuis le chemin du fichier.

    Le nom du dossier parent (ex: pays/Malte/La Valette/...) est toujours
    propre et fiable, contrairement aux noms de fichiers qui contiennent des
    suffixes (ex: "Guide du port de La VALETTE-GPE-mars26.pdf"). On le
    privilégie donc systématiquement.
    """
    return pdf_path.parent.name

def parse_coords(coords_str):
    """Extraire (lat, lon) en floats depuis une chaîne 'lat, lon'.

    Renvoie (None, None) si la chaîne est vide ou non exploitable.
    """
    if not coords_str:
        return None, None
    nums = re.findall(r"-?\d+[.,]\d+", coords_str)
    if len(nums) >= 2:
        try:
            return float(nums[0].replace(",", ".")), float(nums[1].replace(",", "."))
        except ValueError:
            return None, None
    return None, None

def build_output(flat_result, pdf_path):
    """Construire la structure finale : bloc `port` (identité) + `guide_port` (plat).

    - nom / pays : déduits du chemin (pays/<pays>/<port>/fichier.pdf), fiables.
    - lat / lon  : parsés en floats depuis guide_port.port_coords.
    - zone       : laissée vide, à compléter manuellement.
    """
    parts = pdf_path.relative_to(INPUT_DIR).parts  # (<pays>, <port>, ..., fichier.pdf)
    pays_dossier = parts[0] if len(parts) >= 2 else ""
    pays = PAYS_NORMALISATION.get(pays_dossier, pays_dossier)
    lat, lon = parse_coords(flat_result.get("port_coords", ""))
    # `zone` est déduite par Mistral : on l'extrait du résultat plat pour la
    # placer dans le bloc `port`, afin que `guide_port` reste strictement les
    # 28 champs + 2 tableaux du modèle. On valide contre la liste ESCALE.
    zone = (flat_result.pop("zone", "") or "").strip().upper()
    if zone and zone not in ZONES_VALIDES:
        print(f"Zone '{zone}' non reconnue pour {pdf_path.parent.name} -> ignoree (vide)")
        zone = ""
    return {
        "port": {
            "nom": pdf_path.parent.name,
            "pays": pays,
            "zone": zone,
            "lat": lat,
            "lon": lon,
        },
        "guide_port": flat_result,
    }

def call_mistral_api(text, port_name):
    """Appeler l'API Mistral pour extraire les données."""
    headers = {
        "Authorization": f"Bearer {MISTRAL_API_KEY}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": "mistral-medium",
        "messages": [{"role": "user", "content": EXTRACTION_PROMPT.format(text=text, port_name=port_name)}],
        "temperature": 0.1,
        "max_tokens": 4096,            # Schéma large (28 champs + 2 tableaux) : éviter la troncature
        "response_format": {"type": "json_object"}  # Force une sortie JSON valide
    }

    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = requests.post(MISTRAL_API_URL, headers=headers, json=payload, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"]

            # Nettoyer la réponse pour extraire le JSON
            if "```json" in content:
                content = content.split("```json")[1].split("```")[0].strip()
            elif "```" in content:
                content = content.split("```")[1].split("```")[0].strip()

            # Parser le JSON
            try:
                return json.loads(content)
            except json.JSONDecodeError:
                print(f"Réponse non-JSON pour {port_name}. Tentative de correction...")
                content = content.replace("’", "'").replace("“", '"').replace("”", '"')
                return json.loads(content)
        except Exception as e:
            last_error = e
            print(f"Erreur avec Mistral pour {port_name} (tentative {attempt}/{MAX_RETRIES}): {e}")
            if attempt < MAX_RETRIES:
                time.sleep(REQUEST_DELAY * attempt)

    return {"error": str(last_error), "port": port_name}

def save_result(result, pdf_path, output_dir):
    """Sauvegarder le résultat dans un fichier JSON."""
    port_name = get_port_name(pdf_path)
    relative_path = pdf_path.relative_to(INPUT_DIR)
    output_path = output_dir / relative_path.parent / f"{port_name}.json"
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)
    print(f"Résultat sauvegardé: {output_path}")

def process_pdf(pdf_path):
    """Traiter un seul PDF."""
    port_name = get_port_name(pdf_path)
    print(f"Traitement de {port_name} ({pdf_path})...")

    text = extract_text_from_pdf(pdf_path)
    if not text:
        print(f"Aucun texte extrait pour {port_name}")
        return None

    result = call_mistral_api(text, port_name)
    if "error" in result:
        print(f"Erreur API pour {port_name}: {result['error']}")
        return None

    output = build_output(result, pdf_path)
    save_result(output, pdf_path, OUTPUT_DIR)
    return output

def process_all_pdfs():
    """Traiter tous les PDFs dans l'arborescence."""
    pdf_paths = list(INPUT_DIR.rglob("*.pdf"))
    print(f"{len(pdf_paths)} PDFs trouvés dans {INPUT_DIR}")

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = []
        for pdf_path in pdf_paths:
            time.sleep(REQUEST_DELAY)
            futures.append(executor.submit(process_pdf, pdf_path))

        for future in as_completed(futures):
            try:
                future.result()
            except Exception as e:
                print(f"Erreur dans le traitement: {e}")

    print("Tous les PDFs ont été traités !")

# --- EXÉCUTION ---
if __name__ == "__main__":
    process_all_pdfs()