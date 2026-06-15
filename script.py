import os
import json
import re
import argparse
import base64
import hashlib
import mimetypes
import pdfplumber
import requests
import shutil
import tempfile
import threading
import unicodedata
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from dotenv import load_dotenv
from concurrent.futures import ThreadPoolExecutor, as_completed
import time

# --- CONFIGURATION ---
load_dotenv()  # Charge MISTRAL_API_KEY depuis .env
MISTRAL_API_KEY = os.getenv("MISTRAL_API_KEY")
MISTRAL_API_URL = "https://api.mistral.ai/v1/chat/completions"
MISTRAL_OCR_URL = "https://api.mistral.ai/v1/ocr"
# Modèle daté plutôt que "-latest" : sur ce compte, l'alias mistral-medium-latest
# est plafonné à 25k tokens/min alors que mistral-medium-2508 a 356k tokens/min.
MISTRAL_MODEL = os.getenv("MISTRAL_MODEL", "mistral-medium-2508")
MISTRAL_OCR_MODEL = os.getenv("MISTRAL_OCR_MODEL", "mistral-ocr-latest")
MISTRAL_VISION_MODEL = os.getenv("MISTRAL_VISION_MODEL", "mistral-medium-2508")

# Chemins relatifs au dossier extract_gdp/
INPUT_DIR = Path("pays")    # Dossier contenant les PDFs
OUTPUT_DIR = Path("results") # Dossier de sortie pour les JSON
OUTPUT_DIR.mkdir(exist_ok=True)

# Paramètres pour l'API Mistral — réglés "lent mais fiable" : la limite du
# palier API porte aussi sur les tokens/minute, pas seulement les requêtes/s.
MAX_WORKERS = 1    # Un seul port à la fois : pas de rafales concurrentes
REQUEST_DELAY = 5 # Délai mini entre deux appels API, tous threads confondus (en secondes)
REQUEST_TIMEOUT = 120 # Timeout par requête API (en secondes) - gros PDFs lents
MAX_RETRIES = 5   # Nombre de tentatives en cas de timeout/erreur réseau
RATE_LIMIT_DELAY = 20 # Attente (s) x tentative après un 429/5xx (20, 40, 60, 80s)

# Normalisation des noms de pays (dossier → libellé propre attendu par ESCALE).
# Les pays non listés conservent le nom du dossier tel quel.
PAYS_NORMALISATION = {
    "Israel": "Israël",
}

# Zones maritimes ESCALE autorisées. Toute valeur produite par Mistral hors de
# cet ensemble est rejetée (remplacée par "").
PAYS_NORMALISATION.update({
    "ALBANIE": "Albanie",
    "ALGERIE": "Algérie",
    "BOSNIE": "Bosnie",
    "BULGARIE": "Bulgarie",
    "CHYPRE": "Chypre",
    "CROATIE": "Croatie",
    "EGYPTE": "Égypte",
    "ESPAGNE": "Espagne",
    "GEORGIE": "Géorgie",
    "GRECE": "Grèce",
    "ITALIE": "Italie",
    "LIBAN": "Liban",
    "LYBIE": "Libye",
    "MALTE": "Malte",
    "MONACO": "Monaco",
    "MONTENEGRO": "Monténégro",
    "ROUMANIE": "Roumanie",
    "RUSSIE": "Russie",
    "SLOVENIE": "Slovénie",
    "SYRIE": "Syrie",
    "TUNISIE": "Tunisie",
    "TURQUIE": "Turquie",
    "UKRAINE": "Ukraine",
})

MAX_INPUT_CHARS = 180_000
SUPPORTED_EXTENSIONS = {
    ".pdf", ".doc", ".docx", ".ppt", ".pptx", ".pps",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp",
}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".bmp"}
PPT_EXTENSIONS = {".ppt", ".pptx", ".pps"}
LEGACY_OFFICE_EXTENSIONS = {".doc", ".ppt", ".pps"}
GUIDE_FIELDS = [
    "port_coords", "port_apercu", "att_carac", "att_senin", "veille_radio",
    "ep_salut", "ep_pilotage_oblig", "ep_pilotage_contact", "ep_pilotage_obs",
    "ep_remor_oblig", "ep_remor_nb", "ep_remor_obs", "rav_comb_dispo",
    "rav_comb_types", "rav_comb_obs", "rav_eau_dispo", "rav_eau_qualite",
    "rav_eau_obs", "rav_elec_dispo", "rav_elec_spec", "rav_elec_obs",
    "med_ssp", "med_hopitaux", "telephones", "cp_autorites",
    "cp_circulation", "cp_locales", "cp_incendie", "cp_douane",
    "cp_autorisations", "cultes_lieux", "cultes_cimetiere",
]

# Champs du formulaire quai d'ESCALE : une entrée par quai/poste d'accostage.
QUAI_FIELDS = [
    "nom", "axe", "type", "longueur", "hauteur",
    "bollards", "defenses", "coupee",
]

ZONES_VALIDES = {
    "MEDOC", "MEDCENT", "MEDOR", "MERNOIRE",       # Bassin méditerranéen
    "ATLNO", "ATLNE", "ATLCO", "ATLCE", "ATLSO", "ATLSE",  # Bassin atlantique
}

# --- PROMPT MISTRAL (optimisé pour tes 28 champs + 2 tableaux) ---
EXTRACTION_PROMPT = """
Tu es un expert en extraction d'informations depuis des **Guides Particuliers de Port (GDP)** militaires.
Analyse **uniquement** le texte suivant et extrais **les 28 champs + 2 tableaux + la liste des quais** ci-dessous.
**Règles strictes** :
- **Synthétiser** les champs longs (`port_apercu`, `att_carac`, etc.) en **2-4 phrases max**.
- Pour les **tableaux** (`veille_radio`, `telephones`), respecter le format `[[val1, val2, val3], ...]`.
- Pour `quais` : créer **une entrée par quai/poste d'accostage** décrit dans le texte (quais, appontements, postes, mouillages utilisés). Liste vide `[]` si aucun quai n'est décrit.
- Si une information est **absente**, laisser la valeur **vide** (`""` ou `[]`).
- **Ne JAMAIS inventer** d'informations. Si un champ n'est pas clair, laisser vide.
- Prioriser les **données récentes** (ex: si une info date de 2026, l'utiliser plutôt qu'une info de 2011).

**Format de sortie obligatoire** : réponds **uniquement** avec un objet JSON **plat** (un seul niveau, sans regroupement par section) respectant exactement les clés ci-dessous, dans cet ordre (aucun texte avant ou après) :
{{
  "type_port": "Type du port (Base navale "BN", Port civil "PC")",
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
  "cultes_cimetiere": "Cimetières français (localisation).",
  "quais": [{{
    "nom": "Nom du quai ou poste (ex: Quai Ouest, Poste 4).",
    "axe": "Orientation/axe du quai (ex: 045°).",
    "type": "Type de construction du quai : EXACTEMENT \\"creux\\" ou \\"plein\\", ou vide \\"\\" si l'information n'est pas présente dans le texte.",
    "longueur": "Longueur utile en mètres.",
    "hauteur": "Hauteur du quai / tirant d'eau admissible.",
    "bollards": "Bollards (nombre, espacement).",
    "defenses": "Défenses (type, état).",
    "coupee": "Coupée (sens de mise en place, particularités)."
  }}]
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
                text += (page.extract_text() or "") + "\n"
    except Exception as e:
        print(f"Erreur lors de l'extraction du texte pour {pdf_path}: {e}")
    return clean_text(text)

def extract_text_from_ooxml(document_path):
    """Extract text from DOCX/PPTX XML without extra dependencies."""
    paragraphs = []
    try:
        with zipfile.ZipFile(document_path) as archive:
            names = archive.namelist()
            if document_path.suffix.lower() == ".docx":
                xml_names = [
                    name for name in names
                    if name == "word/document.xml"
                    or name.startswith("word/header")
                    or name.startswith("word/footer")
                ]
            else:
                xml_names = sorted(
                    (name for name in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", name)),
                    key=lambda name: int(re.search(r"(\d+)", Path(name).stem).group(1)),
                )
                xml_names += sorted(
                    name for name in names
                    if re.fullmatch(r"ppt/notesSlides/notesSlide\d+\.xml", name)
                )

            for xml_name in xml_names:
                root = ET.fromstring(archive.read(xml_name))
                values = [
                    node.text.strip()
                    for node in root.iter()
                    if node.tag.rsplit("}", 1)[-1] == "t"
                    and node.text
                    and node.text.strip()
                ]
                if values:
                    paragraphs.append(" ".join(values))
    except (OSError, zipfile.BadZipFile, ET.ParseError) as e:
        print(f"Erreur lors de l'extraction OOXML pour {document_path}: {e}")
    return clean_text("\n".join(paragraphs))

def retry_delay(exception, attempt):
    """Délai avant nouvelle tentative ; attente longue sur 429 (rate-limit)
    et sur les erreurs serveur 5xx (service Mistral saturé/indisponible).

    Respecte l'en-tête Retry-After si l'API le fournit.
    """
    response = getattr(exception, "response", None)
    if response is not None and (response.status_code == 429 or response.status_code >= 500):
        retry_after = (response.headers.get("Retry-After") or "").strip()
        if retry_after.isdigit():
            return max(int(retry_after), 1)
        return RATE_LIMIT_DELAY * attempt
    return REQUEST_DELAY * attempt

# Limiteur de débit global : un seul appel API toutes les REQUEST_DELAY
# secondes, tous threads confondus (extraction + OCR + vision), pour rester
# sous la limite de requêtes/seconde du palier API Mistral.
_THROTTLE_LOCK = threading.Lock()
_LAST_REQUEST_AT = [0.0]

def throttle_api():
    with _THROTTLE_LOCK:
        wait = REQUEST_DELAY - (time.monotonic() - _LAST_REQUEST_AT[0])
        if wait > 0:
            time.sleep(wait)
        _LAST_REQUEST_AT[0] = time.monotonic()

def encode_data_uri(document_path):
    """Encoder un fichier local en data-URI base64 pour les API Mistral."""
    mime_type = mimetypes.guess_type(document_path.name)[0] or "application/octet-stream"
    return (
        f"data:{mime_type};base64,"
        f"{base64.b64encode(document_path.read_bytes()).decode('ascii')}"
    )

def extract_text_with_mistral_ocr(document_path):
    """OCR a local document with Mistral Document AI."""
    if not MISTRAL_API_KEY:
        print("MISTRAL_API_KEY absente: OCR impossible.")
        return ""

    data_uri = encode_data_uri(document_path)
    document_type = "image_url" if document_path.suffix.lower() in IMAGE_EXTENSIONS else "document_url"
    payload = {
        "model": MISTRAL_OCR_MODEL,
        "document": {"type": document_type, document_type: data_uri},
        "table_format": "markdown",
        "include_image_base64": False,
    }

    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            throttle_api()
            response = requests.post(
                MISTRAL_OCR_URL,
                headers={
                    "Authorization": f"Bearer {MISTRAL_API_KEY}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            pages = response.json().get("pages", [])
            return clean_text("\n\n".join(page.get("markdown", "") for page in pages))
        except Exception as e:
            last_error = e
            print(
                f"Erreur OCR pour {document_path} "
                f"(tentative {attempt}/{MAX_RETRIES}): {e}"
            )
            if attempt < MAX_RETRIES:
                time.sleep(retry_delay(e, attempt))
    return ""

def _open_word():
    """Demarrer une instance Word invisible (COM)."""
    import pythoncom
    import win32com.client
    pythoncom.CoInitialize()
    app = win32com.client.DispatchEx("Word.Application")
    app.Visible = False
    app.DisplayAlerts = 0  # wdAlertsNone : jamais de boite de dialogue bloquante
    return app

def _open_powerpoint():
    """Demarrer une instance PowerPoint (COM). Ne pas toucher a Visible
    (PowerPoint refuse Visible=False) : on ouvre les fichiers sans fenetre."""
    import pythoncom
    import win32com.client
    pythoncom.CoInitialize()
    app = win32com.client.DispatchEx("PowerPoint.Application")
    app.DisplayAlerts = 1  # ppAlertsNone
    return app

def extract_text_from_legacy_office(document_path):
    """Lire le texte d'un .doc/.ppt/.pps via Word/PowerPoint installes.

    L'API OCR Mistral ne supporte pas ces formats binaires (503 systematique),
    on passe donc par Office en local. Renvoie "" en cas d'echec.
    """
    path = str(document_path.resolve())
    try:
        if document_path.suffix.lower() == ".doc":
            app = _open_word()
            try:
                doc = app.Documents.Open(
                    path, ReadOnly=True, ConfirmConversions=False, AddToRecentFiles=False
                )
                try:
                    text = doc.Content.Text
                finally:
                    doc.Close(False)
            finally:
                app.Quit()
        else:
            app = _open_powerpoint()
            try:
                # ReadOnly, Untitled=False, WithWindow=False
                pres = app.Presentations.Open(path, True, False, False)
                try:
                    chunks = []
                    for slide in pres.Slides:
                        for shape in slide.Shapes:
                            if shape.HasTextFrame and shape.TextFrame.HasText:
                                chunks.append(shape.TextFrame.TextRange.Text)
                    text = "\n".join(chunks)
                finally:
                    pres.Close()
            finally:
                app.Quit()
        return clean_text(text.replace("\r", "\n"))
    except Exception as e:
        print(f"Erreur Office/COM pour {document_path}: {e}")
        return ""

def convert_office_to_pdf(document_path):
    """Convertir un document Word/PowerPoint en PDF temporaire via Office.

    Utilise pour les documents pauvres en texte (scans, planches photos) :
    l'OCR Mistral n'accepte ni les .doc/.ppt (503) ni les .docx/.pptx (400),
    mais accepte le PDF. Renvoie None en cas d'echec.
    """
    pdf_path = Path(tempfile.gettempdir()) / f"gdp_{abs(hash(str(document_path)))}.pdf"
    path = str(document_path.resolve())
    try:
        if document_path.suffix.lower() in {".doc", ".docx"}:
            app = _open_word()
            try:
                doc = app.Documents.Open(
                    path, ReadOnly=True, ConfirmConversions=False, AddToRecentFiles=False
                )
                try:
                    doc.ExportAsFixedFormat(str(pdf_path), 17)  # wdExportFormatPDF
                finally:
                    doc.Close(False)
            finally:
                app.Quit()
        else:
            app = _open_powerpoint()
            try:
                pres = app.Presentations.Open(path, True, False, False)
                try:
                    pres.SaveAs(str(pdf_path), 32)  # ppSaveAsPDF
                finally:
                    pres.Close()
            finally:
                app.Quit()
        return pdf_path
    except Exception as e:
        print(f"Erreur conversion PDF pour {document_path}: {e}")
        return None

def ocr_office_via_pdf(document_path, fallback_text):
    """OCR un document Office pauvre en texte, en passant par un PDF temporaire."""
    pdf_path = convert_office_to_pdf(document_path)
    if pdf_path is None:
        return fallback_text
    try:
        ocr_text = extract_text_with_mistral_ocr(pdf_path)
        return ocr_text if len(ocr_text) > len(fallback_text) else fallback_text
    finally:
        pdf_path.unlink(missing_ok=True)

def extract_text(document_path):
    """Select the local extractor and use OCR when needed."""
    extension = document_path.suffix.lower()
    if extension == ".pdf":
        text = extract_text_from_pdf(document_path)
        return text if len(text) >= 100 else extract_text_with_mistral_ocr(document_path)
    if extension in {".docx", ".pptx"}:
        text = extract_text_from_ooxml(document_path)
        return text if len(text) >= 100 else ocr_office_via_pdf(document_path, text)
    if extension in LEGACY_OFFICE_EXTENSIONS:
        text = extract_text_from_legacy_office(document_path)
        return text if len(text) >= 100 else ocr_office_via_pdf(document_path, text)
    if extension in IMAGE_EXTENSIONS:
        return extract_text_with_mistral_ocr(document_path)
    return ""

def extract_text_local(document_path):
    """Extraire le texte sans aucun appel API (pas d'OCR Mistral).

    Utilise uniquement les lecteurs locaux (pdfplumber, OOXML, Office/COM).
    Suffisant pour reparser les passages, qui figurent dans des guides texte ;
    les fichiers purement scannes renvoient "" (aucun passage a y trouver)."""
    extension = document_path.suffix.lower()
    if extension == ".pdf":
        return extract_text_from_pdf(document_path)
    if extension in {".docx", ".pptx"}:
        return extract_text_from_ooxml(document_path)
    if extension in LEGACY_OFFICE_EXTENSIONS:
        return extract_text_from_legacy_office(document_path)
    return ""

PHOTO_TITLE_PROMPT = (
    "Décris cette image liée au port de {port} en 3 à 6 mots français, pour en "
    "faire un nom de fichier clair (ex: vue aerienne port, carte approche, "
    "amers jetee est, plan amarrage poste 4). Réponds uniquement avec ces "
    "quelques mots, sans ponctuation ni texte supplémentaire."
)

def slugify(text, max_length=60):
    """Normaliser un titre en nom de fichier (minuscules, ascii, tirets)."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return text[:max_length].rstrip("-")

def generate_photo_title(image_path, port_name):
    """Demander a Mistral (vision) un titre court decrivant la photo."""
    if not MISTRAL_API_KEY:
        return ""
    payload = {
        "model": MISTRAL_VISION_MODEL,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": PHOTO_TITLE_PROMPT.format(port=port_name)},
                {"type": "image_url", "image_url": encode_data_uri(image_path)},
            ],
        }],
        "temperature": 0.1,
        "max_tokens": 50,
    }
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            throttle_api()
            response = requests.post(
                MISTRAL_API_URL,
                headers={
                    "Authorization": f"Bearer {MISTRAL_API_KEY}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"].strip()
            return content.splitlines()[0] if content else ""
        except Exception as e:
            print(
                f"Erreur titre photo pour {image_path.name} "
                f"(tentative {attempt}/{MAX_RETRIES}): {e}"
            )
            if attempt < MAX_RETRIES:
                time.sleep(retry_delay(e, attempt))
    return ""

def list_port_photos(port_path):
    """List image files belonging to one port (Photos folders included)."""
    candidates = port_path.glob("*") if port_path.parent == INPUT_DIR else port_path.rglob("*")
    return sorted(
        path for path in candidates
        if path.is_file()
        and not path.name.startswith("~$")
        and path.suffix.lower() in IMAGE_EXTENSIONS
    )

def list_port_ppts(port_path):
    """List PowerPoint files belonging to one port (embedded photos)."""
    candidates = port_path.glob("*") if port_path.parent == INPUT_DIR else port_path.rglob("*")
    return sorted(
        path for path in candidates
        if path.is_file()
        and not path.name.startswith("~$")
        and path.suffix.lower() in PPT_EXTENSIONS
    )

def extract_images_from_ooxml(pptx_path, target_dir, name_stem=None):
    """Extraire les images embarquees (ppt/media/*) d'un .pptx vers target_dir.

    Les images sont stockees telles quelles dans le ZIP OOXML : extraction en
    pleine qualite, sans dependance. Les formats vectoriels (.emf/.wmf) sont
    ignores. Retourne la liste des fichiers extraits.
    """
    stem = name_stem or pptx_path.stem
    extracted = []
    try:
        with zipfile.ZipFile(pptx_path) as archive:
            media_names = sorted(
                name for name in archive.namelist()
                if name.startswith("ppt/media/")
                and Path(name).suffix.lower() in IMAGE_EXTENSIONS
            )
            for name in media_names:
                target = Path(target_dir) / f"{stem}-{Path(name).name}"
                target.write_bytes(archive.read(name))
                extracted.append(target)
    except (OSError, zipfile.BadZipFile) as e:
        print(f"Erreur extraction images pour {pptx_path}: {e}")
    return extracted

def extract_images_from_ppt(document_path, target_dir):
    """Extraire les images d'un PowerPoint vers target_dir.

    Les .pptx sont lus directement (ZIP). Les vieux .ppt/.pps binaires sont
    convertis en .pptx temporaire via PowerPoint (COM), comme pour le texte.
    Renvoie [] en cas d'echec (le port n'echoue pas pour autant).
    """
    if document_path.suffix.lower() == ".pptx":
        return extract_images_from_ooxml(document_path, target_dir)
    tmp_pptx = Path(tempfile.gettempdir()) / f"gdp_{abs(hash(str(document_path)))}.pptx"
    path = str(document_path.resolve())
    try:
        app = _open_powerpoint()
        try:
            pres = app.Presentations.Open(path, True, False, False)
            try:
                pres.SaveAs(str(tmp_pptx), 24)  # ppSaveAsOpenXMLPresentation
            finally:
                pres.Close()
        finally:
            app.Quit()
    except Exception as e:
        print(f"Erreur Office/COM pour {document_path}: {e}")
        return []
    try:
        return extract_images_from_ooxml(tmp_pptx, target_dir, name_stem=document_path.stem)
    finally:
        tmp_pptx.unlink(missing_ok=True)

def _add_photo(image_path, photos_dir, port_name, photos, seen_hashes):
    """Dedupliquer (SHA-1), titrer (vision) et copier une image vers photos_dir."""
    digest = hashlib.sha1(image_path.read_bytes()).hexdigest()
    if digest in seen_hashes:
        return
    seen_hashes.add(digest)
    title = generate_photo_title(image_path, port_name)
    slug = slugify(title) or slugify(image_path.stem) or "photo"
    extension = image_path.suffix.lower()
    photos_dir.mkdir(parents=True, exist_ok=True)
    target = photos_dir / f"{slug}{extension}"
    counter = 2
    while target.exists():
        target = photos_dir / f"{slug}-{counter}{extension}"
        counter += 1
    shutil.copy2(image_path, target)
    print(f"  Photo: {image_path.name} -> {target.name}")
    photos.append(f"photos/{target.name}")

def collect_photos(port_path, output_path, overwrite=False):
    """Copier les photos du port vers Results/<...>/photos/ avec un nom norme.

    Sources : les images en vrac du port, plus les images embarquees dans les
    PowerPoint (.ppt/.pptx/.pps). Chaque image est titree par le modele vision
    (fallback: nom d'origine slugifie) ; les doublons exacts (meme contenu) ne
    sont copies qu'une fois. Si le dossier photos/ existe deja et n'est pas
    vide, il est reutilise tel quel (pas de nouveaux appels API) sauf si
    overwrite=True. Retourne la liste des chemins relatifs au dossier du JSON.
    """
    photos_dir = output_path.parent / "photos"
    if photos_dir.is_dir():
        existing = sorted(path.name for path in photos_dir.iterdir() if path.is_file())
        if existing and not overwrite:
            return [f"photos/{name}" for name in existing]
        if overwrite:
            shutil.rmtree(photos_dir)

    photos = []
    seen_hashes = set()
    port_name = get_port_name(port_path)
    for image_path in list_port_photos(port_path):
        _add_photo(image_path, photos_dir, port_name, photos, seen_hashes)
    for ppt_path in list_port_ppts(port_path):
        with tempfile.TemporaryDirectory() as tmp_dir:
            extracted = extract_images_from_ppt(ppt_path, Path(tmp_dir))
            if extracted:
                print(f"  {ppt_path.name}: {len(extracted)} image(s) embarquee(s)")
            for image_path in extracted:
                _add_photo(image_path, photos_dir, port_name, photos, seen_hashes)
    return sorted(photos)

def get_port_name(port_path):
    """Extraire le nom du port depuis le chemin du fichier.

    Le nom du dossier parent (ex: pays/Malte/La Valette/...) est toujours
    propre et fiable, contrairement aux noms de fichiers qui contiennent des
    suffixes (ex: "Guide du port de La VALETTE-GPE-mars26.pdf"). On le
    privilégie donc systématiquement.
    """
    if port_path.parent == INPUT_DIR:
        direct_guides = [
            path for path in port_path.iterdir()
            if path.is_file() and path.suffix.lower() in {".doc", ".docx"}
        ]
        matching = [
            path for path in direct_guides
            if path.stem.casefold() == port_path.name.casefold()
        ]
        if matching:
            return matching[0].stem
        if direct_guides:
            return min(direct_guides, key=lambda path: len(path.stem)).stem
    return port_path.name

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

PASSAGE_ANCHOR = re.compile(r"ayant fait escale dans ce port\s*:?\s*", re.IGNORECASE)
PASSAGE_MONTHS = (
    r"janvier|f[ée]vrier|mars|avril|mai|juin|juillet|"
    r"ao[uû]t|septembre|octobre|novembre|d[ée]cembre"
)
PASSAGE_DATE_RE = re.compile(
    r"(?P<date>(?:" + PASSAGE_MONTHS + r")"
    r"(?:\s*/\s*(?:" + PASSAGE_MONTHS + r"))?\s+(?:19|20)\d{2})\s*$",
    re.IGNORECASE,
)

def parse_passages(text):
    """Extraire l'historique « Derniers bâtiments ayant fait escale dans ce port ».

    Repère le bloc, puis lit chaque ligne « NOM [:] Mois[/Mois] Année » jusqu'à
    la première ligne sans date (typiquement « Sommaire »). Renvoie une liste de
    paires [nom, date] attendue par ESCALE, ordonnée du plus récent au plus
    ancien (les guides listent les escales du plus ancien au plus récent, on
    inverse donc l'ordre source). [] si le bloc est absent.
    """
    match = PASSAGE_ANCHOR.search(text or "")
    if not match:
        return []
    passages = []
    for line in text[match.end():].splitlines():
        line = line.strip()
        if not line:
            continue
        date_match = PASSAGE_DATE_RE.search(line)
        if not date_match:
            break  # fin du bloc (ex: « Sommaire »)
        batiment = line[:date_match.start()].strip().rstrip(":").strip()
        if batiment:
            passages.append([batiment, date_match.group("date").strip()])
    passages.reverse()  # ESCALE attend le plus récent en premier
    return passages

def build_output(flat_result, port_path, photos=None, passages=None):
    """Construire la structure finale : `port` (identité) + `quais` + `photos` + `guide_port`.

    - nom / pays : déduits du chemin (pays/<pays>/<port>/fichier.pdf), fiables.
    - lat / lon  : parsés en floats depuis guide_port.port_coords.
    - zone       : laissée vide, à compléter manuellement.
    - quais      : liste d'objets aux 8 champs ESCALE (QUAI_FIELDS), assainie.
    - photos     : chemins relatifs des images copiées (collect_photos).
    """
    parts = port_path.relative_to(INPUT_DIR).parts
    pays_dossier = parts[0] if parts else ""
    pays = PAYS_NORMALISATION.get(pays_dossier, pays_dossier.title())
    lat, lon = parse_coords(flat_result.get("port_coords", ""))
    # `zone` est déduite par Mistral : on l'extrait du résultat plat pour la
    # placer dans le bloc `port`, afin que `guide_port` reste strictement les
    # 28 champs + 2 tableaux du modèle. On valide contre la liste ESCALE.
    zone = (flat_result.pop("zone", "") or "").strip().upper()
    if zone and zone not in ZONES_VALIDES:
        print(f"Zone '{zone}' non reconnue pour {port_path.name} -> ignoree (vide)")
        zone = ""
    # `quais` est extrait a part : on ne garde que les entrees exploitables,
    # projetees sur les 8 champs du formulaire ESCALE.
    quais_raw = flat_result.pop("quais", []) or []
    quais = [
        {field: str(entry.get(field, "") or "").strip() for field in QUAI_FIELDS}
        for entry in quais_raw
        if isinstance(entry, dict)
    ]
    quais = [quai for quai in quais if any(quai.values())]
    # `type` n'accepte que "creux" ou "plein" (formulaire ESCALE) : toute
    # autre valeur produite par Mistral est remplacée par "".
    for quai in quais:
        quai_type = quai["type"].lower()
        quai["type"] = quai_type if quai_type in {"creux", "plein"} else ""
    guide_port = {
        field: flat_result.get(field, [] if field in {"veille_radio", "telephones"} else "")
        for field in GUIDE_FIELDS
    }
    return {
        "port": {
            "nom": get_port_name(port_path),
            "pays": pays,
            "zone": zone,
            "lat": lat,
            "lon": lon,
        },
        "quais": quais,
        "passages": passages or [],
        "photos": photos or [],
        "guide_port": guide_port,
    }

def call_mistral_api(text, port_name):
    """Appeler l'API Mistral pour extraire les données."""
    headers = {
        "Authorization": f"Bearer {MISTRAL_API_KEY}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": MISTRAL_MODEL,
        "messages": [{"role": "user", "content": EXTRACTION_PROMPT.format(text=text, port_name=port_name)}],
        "temperature": 0.1,
        "max_tokens": 12288,            # Schéma large (28 champs + 2 tableaux + quais) : éviter la troncature
        "response_format": {"type": "json_object"}  # Force une sortie JSON valide
    }

    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            throttle_api()
            response = requests.post(MISTRAL_API_URL, headers=headers, json=payload, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            choice = response.json()["choices"][0]
            if choice.get("finish_reason") == "length":
                print(f"Reponse tronquee (max_tokens) pour {port_name}: augmenter max_tokens")
            content = choice["message"]["content"]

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
                time.sleep(retry_delay(e, attempt))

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

    output = build_output(result, pdf_path, passages=parse_passages(text))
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
def get_output_path(port_path, output_dir=OUTPUT_DIR):
    relative_path = port_path.relative_to(INPUT_DIR)
    port_name = get_port_name(port_path)
    if port_path.parent == INPUT_DIR:
        return output_dir / relative_path / port_name / f"{port_name}.json"
    return output_dir / relative_path / f"{port_name}.json"

def save_port_result(result, port_path, output_dir):
    """Save one consolidated JSON result per port."""
    output_path = get_output_path(port_path, output_dir)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)
    print(f"Resultat sauvegarde: {output_path}")

def list_port_documents(port_path):
    """List port sources, prioritizing guides over archives and photo folders."""
    candidates = port_path.glob("*") if port_path.parent == INPUT_DIR else port_path.rglob("*")
    documents = [
        path for path in candidates
        if path.is_file()
        and not path.name.startswith("~$")
        and path.suffix.lower() in SUPPORTED_EXTENSIONS
    ]

    def priority(path):
        relative = path.relative_to(port_path)
        lowered_parts = {part.casefold() for part in relative.parts[:-1]}
        archive_penalty = 3 if any("archive" in part for part in lowered_parts) else 0
        secondary_penalty = 2 if lowered_parts & {
            "photos", "photo", "fiches manoeuvre", "fiches manoeuvres"
        } else 0
        type_priority = {
            ".docx": 0, ".doc": 0, ".pdf": 1,
            ".pptx": 2, ".ppt": 2, ".pps": 2,
        }.get(path.suffix.lower(), 4)
        return archive_penalty + secondary_penalty + type_priority, -path.stat().st_mtime

    return sorted(documents, key=priority)

def build_port_text(port_path, extractor=extract_text):
    sections = []
    total_chars = 0
    for document_path in list_port_documents(port_path):
        if total_chars >= MAX_INPUT_CHARS:
            break
        print(f"  Extraction: {document_path.relative_to(port_path)}")
        text = extractor(document_path)
        if not text:
            continue
        remaining = MAX_INPUT_CHARS - total_chars
        section = f"\n\n### SOURCE: {document_path.name}\n{text[:remaining]}"
        sections.append(section)
        total_chars += len(section)
    return clean_text("".join(sections))

def process_port(port_path, overwrite=False):
    """Process all useful documents belonging to one port."""
    port_name = get_port_name(port_path)
    print(f"Traitement de {port_name} ({port_path})...")
    text = build_port_text(port_path)
    if not text:
        print(f"Aucun texte extrait pour {port_name}")
        return None

    result = call_mistral_api(text, port_name)
    if "error" in result:
        print(f"Erreur API pour {port_name}: {result['error']}")
        return None

    photos = collect_photos(port_path, get_output_path(port_path), overwrite=overwrite)
    output = build_output(result, port_path, photos=photos, passages=parse_passages(text))
    save_port_result(output, port_path, OUTPUT_DIR)
    return output

def discover_ports():
    """A port is an immediate child directory of a country directory."""
    ports = []
    for country_path in sorted(path for path in INPUT_DIR.iterdir() if path.is_dir()):
        direct_guides = [
            path for path in country_path.iterdir()
            if path.is_file() and path.suffix.lower() in {".doc", ".docx"}
        ]
        if direct_guides:
            ports.append(country_path)
        for port_path in sorted(path for path in country_path.iterdir() if path.is_dir()):
            if port_path.name.casefold() in {
                "photos", "photo", "archives", "archive",
                "fiches manoeuvre", "fiches manoeuvres",
            }:
                continue
            if list_port_documents(port_path):
                ports.append(port_path)
    return ports

def process_all_ports(overwrite=False, port_filter=None, dry_run=False):
    """Process missing ports by default."""
    port_paths = discover_ports()
    if port_filter:
        needle = port_filter.casefold()
        port_paths = [path for path in port_paths if needle in str(path).casefold()]
    if not overwrite:
        port_paths = [path for path in port_paths if not get_output_path(path).exists()]

    print(f"{len(port_paths)} ports a traiter dans {INPUT_DIR}")
    if dry_run:
        for port_path in port_paths:
            print(f"- {port_path.relative_to(INPUT_DIR)} ({len(list_port_documents(port_path))} fichiers)")
        return

    failures = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {
            executor.submit(process_port, port_path, overwrite): port_path
            for port_path in port_paths
        }
        for future in as_completed(futures):
            port_path = futures[future]
            try:
                if future.result() is None:
                    failures.append(port_path)
            except Exception as e:
                print(f"Erreur dans le traitement de {port_path.name}: {e}")
                failures.append(port_path)

    if failures:
        print(f"\n{len(failures)} port(s) en echec, relancer `py script.py` pour les reprendre :")
        for port_path in sorted(failures):
            print(f"- {port_path.relative_to(INPUT_DIR)}")
    else:
        print("Tous les ports ont ete traites !")

def process_photos_only(port_filter=None, overwrite=False):
    """Copier/renommer les photos et completer la cle `photos` des JSON existants.

    Aucune extraction de guide : seuls les appels vision (titre des photos)
    sont effectues, et uniquement pour les ports dont le dossier photos/
    n'existe pas encore (sauf --overwrite).
    """
    port_paths = discover_ports()
    if port_filter:
        needle = port_filter.casefold()
        port_paths = [path for path in port_paths if needle in str(path).casefold()]

    for port_path in port_paths:
        if not list_port_photos(port_path) and not list_port_ppts(port_path):
            continue
        output_path = get_output_path(port_path)
        print(f"Photos de {port_path.relative_to(INPUT_DIR)}...")
        photos = collect_photos(port_path, output_path, overwrite=overwrite)
        if not output_path.exists():
            print(f"  JSON absent ({output_path}): cle 'photos' ajoutee lors de l'extraction")
            continue
        with open(output_path, encoding="utf-8") as f:
            data = json.load(f)
        data["photos"] = photos
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        print(f"  JSON mis a jour: {output_path} ({len(photos)} photos)")

    print("Photos traitees !")

def process_passages_only(port_filter=None):
    """Reparser les passages et mettre a jour la cle 'passages' des JSON existants.

    Aucune extraction de guide via l'API : on relit le texte des sources en
    local (pas d'OCR) et on n'ecrit que la cle 'passages'. Les autres cles du
    JSON sont laissees intactes."""
    port_paths = discover_ports()
    if port_filter:
        needle = port_filter.casefold()
        port_paths = [path for path in port_paths if needle in str(path).casefold()]

    updated = 0
    for port_path in port_paths:
        output_path = get_output_path(port_path)
        if not output_path.exists():
            print(f"JSON absent ({output_path.relative_to(OUTPUT_DIR)}): port ignore")
            continue
        text = build_port_text(port_path, extractor=extract_text_local)
        passages = parse_passages(text)
        with open(output_path, encoding="utf-8") as f:
            data = json.load(f)
        data["passages"] = passages
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        print(f"  {output_path.relative_to(OUTPUT_DIR)}: {len(passages)} passage(s)")
        updated += 1

    print(f"Passages traites ! ({updated} JSON mis a jour)")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Extraction des guides de port vers JSON.")
    parser.add_argument("--overwrite", action="store_true", help="Retraiter les JSON existants.")
    parser.add_argument("--port", help="Filtrer sur un pays, un port ou un fragment de chemin.")
    parser.add_argument("--dry-run", action="store_true", help="Lister les ports sans appeler les API.")
    parser.add_argument(
        "--photos-only", action="store_true",
        help="Copier/renommer les photos et mettre a jour la cle 'photos' des JSON existants, sans extraction.",
    )
    parser.add_argument(
        "--passages-only", action="store_true",
        help="Reparser les passages (bâtiments ayant fait escale) et mettre a jour la cle 'passages' des JSON existants, sans appel API.",
    )
    args = parser.parse_args()
    if args.photos_only:
        process_photos_only(port_filter=args.port, overwrite=args.overwrite)
    elif args.passages_only:
        process_passages_only(port_filter=args.port)
    else:
        process_all_ports(overwrite=args.overwrite, port_filter=args.port, dry_run=args.dry_run)
