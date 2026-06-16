"""Verification / audit de la donnee extraite par script.py.

Lit les JSON produits dans Results/ et controle, sur les memes ports que
l'extraction (discover_ports), trois niveaux :

  1. STRUCTUREL (gratuit, toujours actif) : cles attendues, types des tableaux,
     zone/type/coords valides, quais en double, photos manquantes sur disque.
  2. COMPLETUDE (gratuit) : taux de remplissage par champ, score par port,
     reperage des ports quasi vides.
  3. EXACTITUDE vs source :
     - grounding gratuit (--grounding, actif par defaut) : les valeurs
       factuelles atomiques (telephones, frequences, longueurs de quai,
       passages) apparaissent-elles dans le texte source local ?
     - juge LLM (--llm, opt-in) : un appel Mistral par port compare le JSON
       au texte source et liste hallucinations / oublis / erreurs.

Le texte source local (sans OCR/API) est mis en cache dans
Results/<...>/_source.txt pour accelerer les re-executions.

Sorties : resume console + Results/_audit/audit_report.json + audit_report.csv

Usage :
    py audit.py                      # structurel + completude + grounding
    py audit.py --no-grounding       # instantane (JSON seuls)
    py audit.py --port odessa        # un port / pays / fragment de chemin
    py audit.py --llm --port odessa  # ajoute le juge LLM (payant)
"""

import argparse
import contextlib
import csv
import io
import json
import time

import requests

import script
from script import (
    GUIDE_FIELDS,
    OUTPUT_DIR,
    QUAI_FIELDS,
    TABLE_FIELDS,
    ZONES_VALIDES,
    build_port_text,
    discover_ports,
    extract_text_local,
    get_output_path,
    get_port_name,
    grounding_check,
    is_filled,
    port_fill,
)

# Tableaux attendus comme listes de triplets [col1, col2, col3] : TABLE_FIELDS
# (importe de script). Les helpers de grounding / completude sont eux aussi
# definis dans script.py et partages ici.
TOP_LEVEL_KEYS = ("port", "quais", "passages", "photos", "guide_port")
PORT_KEYS = ("nom", "pays", "zone", "lat", "lon")

# Plage geographique plausible (Mediterranee + mer Noire + Atlantique proche).
LAT_RANGE = (28.0, 50.0)
LON_RANGE = (-10.0, 45.0)

# Port juge "quasi vide" sous ce taux de remplissage des champs guide_port.
EMPTY_PORT_THRESHOLD = 0.15

AUDIT_DIR = OUTPUT_DIR / "_audit"


# --- niveau 1 : structurel --------------------------------------------------
def check_structure(data):
    """Retourne (erreurs, warnings) pour un JSON de port."""
    errors, warnings = [], []

    for key in TOP_LEVEL_KEYS:
        if key not in data:
            errors.append(f"cle top-level manquante: {key}")

    port = data.get("port", {})
    if isinstance(port, dict):
        for key in PORT_KEYS:
            if key not in port:
                errors.append(f"port.{key} manquant")
        if not str(port.get("nom", "")).strip():
            errors.append("port.nom vide")
        if not str(port.get("pays", "")).strip():
            errors.append("port.pays vide")
        zone = port.get("zone", "")
        if not zone:
            errors.append("port.zone vide (obligatoire)")
        elif zone not in ZONES_VALIDES:
            errors.append(f"port.zone invalide: {zone!r}")
        lat, lon = port.get("lat"), port.get("lon")
        if (lat is None) != (lon is None):
            errors.append("port.lat/lon incoherents (un seul renseigne)")
        if lat is None and lon is None:
            errors.append("port.lat/lon absents (obligatoires)")
        else:
            if isinstance(lat, (int, float)) and not (LAT_RANGE[0] <= lat <= LAT_RANGE[1]):
                errors.append(f"port.lat hors plage regionale: {lat}")
            if isinstance(lon, (int, float)) and not (LON_RANGE[0] <= lon <= LON_RANGE[1]):
                errors.append(f"port.lon hors plage regionale: {lon}")
    else:
        errors.append("port n'est pas un objet")

    gp = data.get("guide_port", {})
    if isinstance(gp, dict):
        missing = [f for f in GUIDE_FIELDS if f not in gp]
        if missing:
            errors.append(f"guide_port: champs manquants: {', '.join(missing)}")
        extra = [k for k in gp if k not in GUIDE_FIELDS]
        if extra:
            warnings.append(f"guide_port: champs inattendus: {', '.join(extra)}")
        for field in TABLE_FIELDS:
            value = gp.get(field, [])
            if not isinstance(value, list):
                errors.append(f"guide_port.{field} devrait etre une liste")
                continue
            for i, row in enumerate(value):
                if not isinstance(row, list) or len(row) != 3:
                    warnings.append(f"guide_port.{field}[{i}] n'est pas un triplet")
    else:
        errors.append("guide_port n'est pas un objet")

    quais = data.get("quais", [])
    if isinstance(quais, list):
        names = []
        for i, quai in enumerate(quais):
            if not isinstance(quai, dict):
                errors.append(f"quais[{i}] n'est pas un objet")
                continue
            missing = [f for f in QUAI_FIELDS if f not in quai]
            if missing:
                warnings.append(f"quais[{i}] champs manquants: {', '.join(missing)}")
            qtype = str(quai.get("type", "")).strip().lower()
            if qtype and qtype not in {"creux", "plein"}:
                errors.append(
                    f"quais[{i}].type invalide (creux/plein attendu): {qtype!r}")
            elif not qtype:
                # Le type creux/plein est rarement enonce dans les guides : son
                # absence est signalee (warning), pas bloquante. Voir le bloc
                # `fiabilite` du JSON (champs_absents / deduit).
                warnings.append(f"quais[{i}].type absent (creux/plein non determine)")
            if not str(quai.get("nom", "")).strip():
                errors.append(f"quais[{i}].nom vide (obligatoire)")
            if not any(is_filled(quai.get(f)) for f in QUAI_FIELDS):
                warnings.append(f"quais[{i}] entierement vide")
            nom = str(quai.get("nom", "")).strip().lower()
            if nom:
                names.append(nom)
        dups = sorted({n for n in names if names.count(n) > 1})
        if dups:
            warnings.append(f"quais: noms en double: {', '.join(dups)}")
    else:
        errors.append("quais n'est pas une liste")

    return errors, warnings


def _dedup_list(items, key):
    """Retire les doublons d'une liste en preservant l'ordre. `key` -> cle de hachage."""
    seen, kept, removed = set(), [], 0
    for item in items:
        k = key(item)
        if k in seen:
            removed += 1
            continue
        seen.add(k)
        kept.append(item)
    return kept, removed


def dedup_data(data):
    """Retire les quais/passages/photos strictement identiques (1re occurrence gardee).

    Modifie `data` en place et retourne (data, counts). Ne fusionne jamais deux
    entrees differentes : seuls les doublons exacts partent (zero perte d'info).
    """
    counts = {}
    quais = data.get("quais")
    if isinstance(quais, list):
        data["quais"], counts["quais"] = _dedup_list(
            quais, lambda q: json.dumps(q, sort_keys=True, ensure_ascii=False))
    else:
        counts["quais"] = 0
    passages = data.get("passages")
    if isinstance(passages, list):
        data["passages"], counts["passages"] = _dedup_list(
            passages, lambda p: tuple(p) if isinstance(p, list) else p)
    else:
        counts["passages"] = 0
    photos = data.get("photos")
    if isinstance(photos, list):
        data["photos"], counts["photos"] = _dedup_list(photos, lambda x: x)
    else:
        counts["photos"] = 0
    return data, counts


def write_json_backup(json_path, data):
    """Reecrit le JSON apres avoir sauvegarde l'original en .bak (une seule fois)."""
    backup = json_path.with_suffix(json_path.suffix + ".bak")
    if not backup.exists():
        backup.write_bytes(json_path.read_bytes())
    json_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def check_photos_exist(data, json_path):
    """Verifie que chaque chemin photos/... existe a cote du JSON."""
    missing = []
    for rel in data.get("photos", []) or []:
        if not isinstance(rel, str):
            missing.append(str(rel))
            continue
        if not (json_path.parent / rel).is_file():
            missing.append(rel)
    return missing


# Niveaux 2 (completude : port_fill) et 3a (grounding : grounding_check) sont
# definis dans script.py et importes ici (partages avec l'extraction).


# --- niveau 3b : juge LLM ---------------------------------------------------
LLM_AUDIT_PROMPT = """Tu controles une extraction JSON faite depuis un guide de port.
Compare le JSON au TEXTE SOURCE et reponds UNIQUEMENT par un objet JSON :
{{"ecarts": [{{"champ": "...", "type": "hallucination|oubli|erreur", "detail": "..."}}]}}
- "hallucination" : une valeur du JSON est absente / contredite par la source.
- "oubli" : une information importante de la source manque dans le JSON.
- "erreur" : valeur presente mais incorrecte (mauvaise unite, confusion, etc.).
Ne signale que les ecarts reels et importants. Liste vide si tout est coherent.
Ignore les champs de prose volontairement synthetises (apercu, observations).

TEXTE SOURCE :
---
{source}
---

JSON EXTRAIT :
---
{json_data}
---
"""


def llm_audit(data, source_text, port_name):
    """Un appel Mistral comparant JSON vs source. [] si pas de source/cle."""
    if not source_text or not script.MISTRAL_API_KEY:
        return []
    prompt = LLM_AUDIT_PROMPT.format(
        source=source_text[:120_000],
        json_data=json.dumps(data, ensure_ascii=False),
    )
    payload = {
        "model": script.MISTRAL_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1,
        "max_tokens": 4096,
        "response_format": {"type": "json_object"},
    }
    headers = {
        "Authorization": f"Bearer {script.MISTRAL_API_KEY}",
        "Content-Type": "application/json",
    }
    for attempt in range(1, script.MAX_RETRIES + 1):
        try:
            script.throttle_api()
            response = requests.post(
                script.MISTRAL_API_URL, headers=headers, json=payload,
                timeout=script.REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"]
            return json.loads(content).get("ecarts", [])
        except Exception as e:
            print(f"  Erreur juge LLM pour {port_name} "
                  f"(tentative {attempt}/{script.MAX_RETRIES}): {e}")
            if attempt < script.MAX_RETRIES:
                time.sleep(script.retry_delay(e, attempt))
    return []


# --- texte source (avec cache) ---------------------------------------------
def load_source_text(port_path, json_path, use_cache=True):
    """Texte source local du port, mis en cache dans _source.txt a cote du JSON."""
    cache = json_path.parent / "_source.txt"
    if use_cache and cache.is_file():
        return cache.read_text(encoding="utf-8")
    with contextlib.redirect_stdout(io.StringIO()):  # build_port_text est verbeux
        text = build_port_text(port_path, extractor=extract_text_local)
    if text:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(text, encoding="utf-8")
        except OSError:
            pass
    return text


# --- orchestration ----------------------------------------------------------
def audit_port(port_path, args):
    """Audite un port et retourne un dict de rapport."""
    json_path = get_output_path(port_path)
    rel = str(port_path.relative_to(script.INPUT_DIR))
    port_name = get_port_name(port_path)
    report = {
        "port": port_name, "chemin": rel, "json": str(json_path),
        "erreurs": [], "warnings": [], "fill_score": 0.0,
        "n_quais": 0, "n_photos": 0, "n_passages": 0,
        "filled": {}, "grounding_flags": [], "llm_flags": [],
    }
    if not json_path.exists():
        report["erreurs"].append("JSON absent (port non extrait)")
        return report

    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        report["erreurs"].append(f"JSON illisible: {e}")
        return report

    # Correction sure : retirer les doublons identiques (dedup en memoire ;
    # ecriture du JSON seulement avec --fix). Les controles suivants operent
    # ensuite sur la donnee deja deduppliquee.
    data, counts = dedup_data(data)
    report["doublons"] = counts
    total_dup = sum(counts.values())
    if total_dup:
        if getattr(args, "fix", False):
            write_json_backup(json_path, data)
            print(f"  {json_path.name}: {total_dup} doublon(s) retire(s)")
        else:
            report["warnings"].append(
                f"{total_dup} doublon(s) identique(s) — relancer avec --fix pour retirer")

    errors, warnings = check_structure(data)
    report["erreurs"].extend(errors)
    report["warnings"].extend(warnings)
    missing_photos = check_photos_exist(data, json_path)
    if missing_photos:
        report["warnings"].append(
            f"photos absentes sur disque: {len(missing_photos)} "
            f"(ex: {missing_photos[0]})")

    filled, score = port_fill(data)
    report["filled"] = filled
    report["fill_score"] = round(score, 3)
    report["n_quais"] = len(data.get("quais", []) or [])
    report["n_photos"] = len(data.get("photos", []) or [])
    report["n_passages"] = len(data.get("passages", []) or [])
    if score < EMPTY_PORT_THRESHOLD:
        report["warnings"].append(
            f"port quasi vide (remplissage {score:.0%}) : extraction a verifier")

    if args.grounding or args.llm:
        source = load_source_text(port_path, json_path, use_cache=not args.no_cache)
        if not source:
            report["warnings"].append("source non verifiable localement (scan/OCR)")
        else:
            if args.grounding:
                report["grounding_flags"] = grounding_check(data, source)
            if args.llm:
                report["llm_flags"] = llm_audit(data, source, port_name)

    return report


def field_fill_rates(reports):
    """Taux de remplissage par champ guide_port, sur les ports extraits."""
    extracted = [r for r in reports if r["filled"]]
    if not extracted:
        return {}
    rates = {}
    for field in GUIDE_FIELDS:
        n = sum(1 for r in extracted if r["filled"].get(field))
        rates[field] = n / len(extracted)
    return rates


def type_inconsistencies():
    """Champs guide_port dont le type varie selon les ports (info ESCALE)."""
    from collections import defaultdict
    shapes = defaultdict(set)
    for path in OUTPUT_DIR.rglob("*.json"):
        if "_audit" in path.parts:
            continue
        try:
            gp = json.loads(path.read_text(encoding="utf-8")).get("guide_port", {})
        except (OSError, json.JSONDecodeError):
            continue
        for field, value in gp.items():
            shapes[field].add(type(value).__name__)
    return {f: sorted(t) for f, t in shapes.items() if len(t) > 1}


def _write_or_fallback(path, write_fn):
    """Ecrit via write_fn(path) ; si le fichier est verrouille (ouvert dans Excel,
    etc.), bascule sur un nom horodate au lieu de planter. Retourne le chemin ecrit."""
    try:
        write_fn(path)
        return path
    except PermissionError:
        from datetime import datetime
        alt = path.with_name(f"{path.stem}_{datetime.now():%Y%m%d_%H%M%S}{path.suffix}")
        print(f"  {path.name} verrouille (ouvert ailleurs ?) -> ecrit dans {alt.name}")
        write_fn(alt)
        return alt


def write_reports(reports, rates, mixed_types):
    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    summary = {
        "n_ports": len(reports),
        "n_avec_erreurs": sum(1 for r in reports if r["erreurs"]),
        "n_avec_warnings": sum(1 for r in reports if r["warnings"]),
        "fill_rates": {k: round(v, 3) for k, v in rates.items()},
        "champs_type_incoherent": mixed_types,
    }
    out_json = _write_or_fallback(
        AUDIT_DIR / "audit_report.json",
        lambda p: p.write_text(
            json.dumps({"resume": summary, "ports": reports}, ensure_ascii=False, indent=2),
            encoding="utf-8"))

    def _write_csv(path):
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f, delimiter=";")
            header = (["chemin", "port", "fill_score", "n_erreurs", "n_warnings",
                       "n_grounding", "n_llm", "n_quais", "n_photos", "n_passages"]
                      + list(GUIDE_FIELDS))
            writer.writerow(header)
            for r in sorted(reports, key=lambda r: r["fill_score"]):
                row = [r["chemin"], r["port"], r["fill_score"],
                       len(r["erreurs"]), len(r["warnings"]),
                       len(r["grounding_flags"]), len(r["llm_flags"]),
                       r["n_quais"], r["n_photos"], r["n_passages"]]
                row += [1 if r["filled"].get(field) else 0 for field in GUIDE_FIELDS]
                writer.writerow(row)

    out_csv = _write_or_fallback(AUDIT_DIR / "audit_report.csv", _write_csv)
    return out_json, out_csv


def print_summary(reports, rates, mixed_types, out_json, out_csv, fixed=False):
    n = len(reports)
    err = [r for r in reports if r["erreurs"]]
    warn = [r for r in reports if r["warnings"]]
    print("\n" + "=" * 70)
    print(f"AUDIT : {n} port(s) | {len(err)} avec erreur(s) | "
          f"{len(warn)} avec warning(s)")
    print("=" * 70)

    if mixed_types:
        print("\nChamps guide_port a type incoherent entre ports "
              "(impact import ESCALE) :")
        for field, types in sorted(mixed_types.items()):
            print(f"  - {field}: {' / '.join(types)}")

    if rates:
        print("\nTaux de remplissage par champ (les 10 plus faibles) :")
        for field, rate in sorted(rates.items(), key=lambda kv: kv[1])[:10]:
            bar = "#" * int(rate * 20)
            print(f"  {field:<20} {rate:6.0%} {bar}")

    worst = sorted(reports, key=lambda r: r["fill_score"])[:10]
    print("\nPorts les plus vides (score de remplissage) :")
    for r in worst:
        print(f"  {r['fill_score']:6.0%}  {r['chemin']}")

    if err:
        print("\nPorts avec ERREURS :")
        for r in err:
            print(f"  - {r['chemin']}")
            for msg in r["erreurs"]:
                print(f"      x {msg}")

    n_dup = sum(sum(r.get("doublons", {}).values()) for r in reports)
    if n_dup:
        action = "retire(s)" if fixed else "detecte(s) — relancer avec --fix pour retirer"
        print(f"\nDoublons : {n_dup} entree(s) identique(s) {action}.")

    n_ground = sum(len(r["grounding_flags"]) for r in reports)
    n_llm = sum(len(r["llm_flags"]) for r in reports)
    if n_ground:
        print(f"\nGrounding : {n_ground} valeur(s) factuelle(s) non retrouvee(s) "
              f"dans la source (detail dans le rapport).")
    if n_llm:
        print(f"Juge LLM : {n_llm} ecart(s) signale(s) (detail dans le rapport).")

    print(f"\nRapports ecrits :\n  {out_json}\n  {out_csv}")


def main():
    parser = argparse.ArgumentParser(
        description="Audit de la donnee extraite (Results/*.json).")
    parser.add_argument("--port", help="Filtrer sur un pays, un port ou un fragment.")
    parser.add_argument("--llm", action="store_true",
                        help="Ajouter le juge LLM (1 appel Mistral par port, payant).")
    parser.add_argument("--no-grounding", dest="grounding", action="store_false",
                        help="Desactiver le grounding (audit instantane, JSON seuls).")
    parser.add_argument("--no-cache", action="store_true",
                        help="Ignorer le cache _source.txt et relire les sources.")
    parser.add_argument("--fix", action="store_true",
                        help="Retirer les doublons identiques en reecrivant le JSON (sauvegarde .bak).")
    args = parser.parse_args()

    port_paths = discover_ports()
    if args.port:
        needle = args.port.casefold()
        port_paths = [p for p in port_paths if needle in str(p).casefold()]
    print(f"{len(port_paths)} port(s) a auditer.")

    reports = []
    for i, port_path in enumerate(port_paths, 1):
        if args.grounding or args.llm:
            print(f"[{i}/{len(port_paths)}] {port_path.relative_to(script.INPUT_DIR)}")
        reports.append(audit_port(port_path, args))

    rates = field_fill_rates(reports)
    mixed_types = type_inconsistencies()
    out_json, out_csv = write_reports(reports, rates, mixed_types)
    print_summary(reports, rates, mixed_types, out_json, out_csv, fixed=args.fix)


if __name__ == "__main__":
    main()
