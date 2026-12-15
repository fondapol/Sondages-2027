#!/usr/bin/env python3
"""
Script de mise à jour automatique des sondages depuis Wikipédia.

Ce script :
1. Récupère la page Wikipédia des sondages pour la présidentielle 2027
2. Repère les nouveaux sondages absents de data.json
3. Les ajoute à data.json en respectant la même structure que l'outil

IMPORTANT — limites connues (à lire avant de faire confiance à ce script) :
- La page Wikipédia change de colonnes (candidats) au fil du temps, en repartant sur
  un nouveau tableau à chaque fois qu'un candidat entre/sort de la course. Ce script
  ne traite QUE le tout premier tableau de la section "First-Round Polling"
  (le plus récent).
- Les noms de candidats sur Wikipédia sont différents des nôtres (ex. "Marine Le Pen"
  vs "Le Pen"). Le dictionnaire NAME_MAP fait la correspondance ; tout nom absent de
  ce dictionnaire déclenche désormais la création automatique du candidat (nom court
  dérivé + bloc politique ET tendance (subBloc) devinés via ses voisins de colonne,
  marqués "subBlocAuto": true pour être vérifiés — l'outil les signale « à vérifier »
  et la Pull Request automatique les liste).
- Wikipédia ne donne pas de nom à chaque hypothèse (contrairement à l'Excel d'origine).
  Ce script en génère un automatiquement, avec la même logique que le bouton "Ajouter
  un sondage" de l'outil (reconnaissance par signature de candidats testés).
- Ce script ne gère PAS le second tour (duels), uniquement le premier tour.
- Il ne modifie et ne supprime jamais les sondages existants : il ajoute des lignes
  qui n'existent pas encore (comparaison par institut + date + candidats testés).

En cas d'échec, le script s'arrête proprement sans modifier data.json — la mise à jour
suivante réessaiera automatiquement le lendemain.
"""

import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

import requests

WIKI_URL = "https://en.wikipedia.org/wiki/Opinion_polling_for_the_2027_French_presidential_election"
WIKI_API_URL = "https://en.wikipedia.org/w/api.php"
WIKI_PAGE_TITLE = "Opinion_polling_for_the_2027_French_presidential_election"
DATA_PATH = Path(__file__).parent.parent / "data.json"

NAME_MAP = {
    "Nathalie Arthaud": "Arthaud",
    "Philippe Poutou": "Poutou",
    "Fabien Roussel": "Roussel",
    "Jean-Luc Mélenchon": "Mélenchon",
    "François Ruffin": "Ruffin",
    "Olivier Faure": "Faure",
    "François Hollande": "Hollande",
    "Raphaël Glucksmann": "Glucksmann",
    "Marine Tondelier": "Tondelier",
    "Gabriel Attal": "Attal",
    "Édouard Philippe": "Philippe",
    "Dominique de Villepin": "Villepin",
    "Bruno Retailleau": "Retailleau",
    "Nicolas Dupont-Aignan": "Dupont-Aignan",
    "Marine Le Pen": "Le Pen",
    "Éric Zemmour": "Zemmour",
    "Sarah Knafo": "Knafo",
    "Jordan Bardella": "Bardella",
    "Xavier Bertrand": "Bertrand",
    "David Lisnard": "Lisnard",
    "Bruno Le Maire": "Le Maire",
    "Jean Lassalle": "Lasalle",
}

PARTICLES = {"de", "du", "des", "le", "la", "van", "von"}


def derive_short_name(full_name):
    parts = full_name.strip().split()
    if len(parts) <= 1:
        return full_name.strip()
    surname_parts = [parts[-1]]
    i = len(parts) - 2
    while i >= 0 and parts[i].lower() in PARTICLES:
        surname_parts.insert(0, parts[i])
        i -= 1
    return " ".join(surname_parts)


# Tendance par défaut quand aucun voisin du même bloc n'a de tendance connue.
DEFAULT_SUBBLOC = {
    "BLOC GAUCHE": "Gauche classique",
    "CENTRE": "Centre droit",
    "BLOC DROITE": "Droite classique",
}


def infer_classification(col_index, ordered_names, candidates_by_name):
    """Devine bloc + tendance (subBloc) d'un nouveau candidat à partir des colonnes
    voisines du tableau Wikipédia (classées de gauche à droite de l'échiquier).
    Renvoie (bloc, subBloc, confiant)."""
    left = None
    for j in range(col_index - 1, -1, -1):
        nm = ordered_names[j]
        if nm in candidates_by_name:
            left = candidates_by_name[nm]
            break
    right = None
    for j in range(col_index + 1, len(ordered_names)):
        nm = ordered_names[j]
        if nm in candidates_by_name:
            right = candidates_by_name[nm]
            break
    left_bloc = left["bloc"] if left else None
    right_bloc = right["bloc"] if right else None

    if left_bloc and left_bloc == right_bloc:
        bloc, confident = left_bloc, True
    elif left_bloc and not right_bloc:
        bloc, confident = left_bloc, True
    elif right_bloc and not left_bloc:
        bloc, confident = right_bloc, True
    elif left_bloc and right_bloc:
        bloc, confident = left_bloc, False
    else:
        bloc, confident = "CENTRE", False

    sub_left = left.get("subBloc") if left and left.get("bloc") == bloc else None
    sub_right = right.get("subBloc") if right and right.get("bloc") == bloc else None
    if sub_left and sub_right and sub_left != sub_right:
        confident = False
    sub_bloc = sub_left or sub_right
    if not sub_bloc:
        sub_bloc = DEFAULT_SUBBLOC.get(bloc, "Centre droit")
        confident = False
    return bloc, sub_bloc, confident


ANOMALY_TOTAL_RANGE = (97, 103)   # total d'une hypothèse (arrondis compris)
ANOMALY_JUMP = 10                 # écart (points) avec la moyenne récente du candidat
ANOMALY_RECENT_DAYS = 45


def find_anomalies(new_polls, existing, newly_created, skipped_rows):
    """Tout ce qui doit empêcher la publication automatique et demander une vérification."""
    out = []
    for wiki_name, name, bloc, sub_bloc, confident in newly_created:
        out.append(f"Nouveau candidat « {name} » (classé automatiquement {sub_bloc}) : classement à vérifier.")
    if skipped_rows:
        out.append("Lignes de Wikipédia écartées car mal lues : " + ", ".join(sorted(set(skipped_rows))) + ".")
    today = datetime.now()
    for p in new_polls:
        label = f"{p['institut']} ({p['date']}) — {p['hypothese'].split(':')[0].strip()}"
        vals = [float(v) for v in p["scores"].values() if _tested(v)]
        tot = sum(vals)
        if not (ANOMALY_TOTAL_RANGE[0] <= tot <= ANOMALY_TOTAL_RANGE[1]):
            out.append(f"{label} : total de {tot:g} % (attendu autour de 100 %).")
        if len(vals) < 5:
            out.append(f"{label} : seulement {len(vals)} candidats (ligne de second tour ou mal lue ?).")
        d = poll_day(p["date"])
        if d is None or d > today or (today - d).days > 60:
            out.append(f"{label} : date de terrain inattendue ({p['date']}).")
        # écart avec la moyenne récente de chaque candidat (tous instituts)
        for name, v in p["scores"].items():
            if not _tested(v):
                continue
            recent = [float(q["scores"][name]) for q in existing
                      if _tested(q["scores"].get(name)) and poll_day(q["date"]) and d
                      and 0 <= (d - poll_day(q["date"])).days <= ANOMALY_RECENT_DAYS]
            if len(recent) >= 3:
                avg = sum(recent) / len(recent)
                if abs(float(v) - avg) > ANOMALY_JUMP:
                    out.append(f"{label} : {name} à {float(v):g} % contre {avg:.1f} % en moyenne récente.")
    return out


def write_anomalies(items):
    """Écrit les anomalies (une par ligne) dans ANOMALIES_FILE ; fichier vide = rien d'anormal."""
    path = os.environ.get("ANOMALIES_FILE")
    for a in items:
        print(f"::warning::Anomalie : {a}")
    if path:
        with open(path, "w", encoding="utf-8") as f:
            f.write("".join(f"- {a}\n" for a in items))


def write_pr_notes(newly_created, known_candidates, skipped_rows=(), filled_starts=0):
    """Écrit un résumé Markdown (candidats créés / à vérifier) dans le fichier indiqué
    par PR_NOTES_FILE, repris dans la description de la Pull Request automatique."""
    path = os.environ.get("PR_NOTES_FILE")
    if not path:
        return
    lines = []
    if newly_created:
        lines.append("### 🆕 Nouveaux candidats créés automatiquement — classement à vérifier")
        lines.append("")
        lines.append("| Nom Wikipédia | Nom dans l'outil | Bloc deviné | Tendance devinée | Confiance |")
        lines.append("|---|---|---|---|---|")
        for wiki_name, name, bloc, sub_bloc, confident in newly_created:
            lines.append(f"| {wiki_name} | {name} | {bloc} | {sub_bloc} | {'voisins concordants' if confident else '⚠️ incertaine'} |")
        lines.append("")
    pending = [c for c in known_candidates if c.get("subBlocAuto")]
    if pending:
        lines.append("### ⚠️ Candidats dont le classement n'a pas encore été confirmé")
        lines.append("")
        lines.append(", ".join(f"**{c['name']}** ({c.get('subBloc')})" for c in pending))
        lines.append("")
        lines.append("Pour confirmer ou corriger : dans `data.json`, ajuster le champ `subBloc` du candidat "
                     "(Gauche radicale, Gauche classique, Centre gauche, Centre droit, Droite classique, "
                     "Divers droite, Droite radicale, Divers) et supprimer la ligne `\"subBlocAuto\": true`.")
        lines.append("")
    if skipped_rows:
        lines.append("### ⚠️ Lignes écartées (tableau Wikipédia mal lu, colonnes décalées)")
        lines.append("")
        lines.append(", ".join(skipped_rows) + " — à vérifier et à saisir à la main si besoin.")
        lines.append("")
    if filled_starts:
        lines.append(f"### 📅 Dates de début de terrain complétées depuis Wikipédia : {filled_starts} sondage(s)")
        lines.append("")
        lines.append("Seul le champ `debut` est ajouté à ces sondages ; leurs scores ne changent pas.")
        lines.append("")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


BLOC_OF = {}


def load_data():
    with open(DATA_PATH, encoding="utf-8") as f:
        return json.load(f)


def save_data(data):
    text = json.dumps(data, ensure_ascii=False, indent=1, allow_nan=False)
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        f.write(text)


def _tested(v):
    """Un candidat compte comme testé s'il a un score strictement positif
    (0, « – » et vide sont équivalents : Wikipédia et les notices ne les notent pas pareil)."""
    try:
        return v is not None and float(v) > 0
    except (TypeError, ValueError):
        return False


def candidate_signature(scores):
    names = sorted(n for n, v in scores.items() if _tested(v))
    return "|".join(names)


DUPLICATE_WINDOW_DAYS = 10


def poll_day(date_str):
    try:
        m, d, y = (int(x) for x in date_str.split("/"))
        return datetime(2000 + y if y < 100 else y, m, d)
    except (ValueError, AttributeError):
        return None


def same_scores(a, b):
    ka = {k: v for k, v in a.items() if _tested(v)}
    kb = {k: v for k, v in b.items() if _tested(v)}
    return ka.keys() == kb.keys() and all(abs(float(ka[k]) - float(kb[k])) < 1e-9 for k in ka)


def is_duplicate(institut, date_str, scores, polls):
    """Doublon : même institut et même hypothèse (mêmes candidats) à la même date,
    OU mêmes scores exacts à quelques jours près (le même sondage peut être daté du
    début de terrain d'un côté et de la fin de terrain de l'autre)."""
    sig = candidate_signature(scores)
    day = poll_day(date_str)
    for p in polls:
        if p["institut"].lower() != institut.lower():
            continue
        if p["date"] == date_str and candidate_signature(p["scores"]) == sig:
            return True
        other = poll_day(p["date"])
        if day and other and abs((day - other).days) <= DUPLICATE_WINDOW_DAYS and same_scores(scores, p["scores"]):
            return True
    return False


def next_hypothesis_number(polls):
    max_n = 0
    for p in polls:
        m = re.search(r"Hypoth[eè]se\s*(?:unique\s*)?(\d+)", p["hypothese"], re.IGNORECASE)
        if m:
            max_n = max(max_n, int(m.group(1)))
    return max_n + 1


def generate_hypothesis_label(scores, candidates_order, polls):
    names = [c["name"] for c in candidates_order if scores.get(c["name"]) is not None]
    n = next_hypothesis_number(polls)
    return f"Hypothèse {n} : " + ", ".join(names)


def find_matching_hypothesis(scores, polls):
    sig = candidate_signature(scores)
    if not sig:
        return None
    for p in polls:
        if candidate_signature(p["scores"]) == sig:
            return p["hypothese"]
    return None


def parse_percent(cell):
    cell = (cell or "").strip()
    if cell.lower() in ("", "–", "-", "—", "nan", "none"):
        return None
    cell = cell.replace("%", "").replace("<", "").strip()
    try:
        val = float(cell)
    except ValueError:
        return None
    if val != val:
        return None
    return val


def parse_sample(cell):
    cell = (cell or "").strip().replace(",", "").replace(".", "")
    if not cell or not cell.isdigit():
        return None
    return int(cell)


def parse_date_range(cell, ref_year_hint=None):
    cell = (cell or "").strip()
    months = {
        "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
        "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12
    }
    m = re.search(
        r"(?:\d{1,2}(?:\s*[-–]\s*\d{1,2})?\s+)?(\d{1,2})\s+([A-Za-z]{3})\s+(\d{4})\s*$",
        cell
    )
    if not m:
        return None
    day, mon, year = m.groups()
    mon_num = months.get(mon.lower()[:3])
    if not mon_num:
        return None
    return f"{mon_num}/{int(day)}/{str(year)[2:]}"


def parse_start_date(cell):
    """Début de terrain (M/J/AA) d'une cellule « 13–14 Oct 2026 » ou « 28 Sep – 2 Oct 2026 ».
    Renvoie None si la cellule ne contient qu'une seule date ou n'est pas lisible."""
    cell = (cell or "").strip()
    months = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
              "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
    m = re.search(r"^(\d{1,2})(?:\s+([A-Za-z]{3})[a-z]*)?(?:\s+(\d{4}))?\s*[-–—]\s*(\d{1,2})\s+([A-Za-z]{3})[a-z]*\s+(\d{4})\s*$", cell)
    if not m:
        return None
    d1, mon1, y1, _, mon2, y2 = m.groups()
    mon = months.get((mon1 or mon2).lower()[:3])
    if not mon:
        return None
    return f"{mon}/{int(d1)}/{str(y1 or y2)[2:]}"


def fetch_wikipedia_table():
    import io
    import pandas as pd

    resp = requests.get(
        WIKI_API_URL,
        params={
            "action": "parse",
            "page": WIKI_PAGE_TITLE,
            "format": "json",
            "formatversion": "2",
            "prop": "text",
        },
        headers={"User-Agent": "Mozilla/5.0 (compatible; poll-update-script/1.0; +github-actions)"},
        timeout=30,
    )
    resp.raise_for_status()
    payload = resp.json()
    if "error" in payload:
        raise RuntimeError(f"Erreur API MediaWiki : {payload['error']}")
    html = payload["parse"]["text"]

    tables = pd.read_html(io.StringIO(html))
    if not tables:
        raise RuntimeError("Aucun tableau trouvé sur la page.")
    print(f"[diag] {len(tables)} tableau(x) sur la page ; tailles : {[t.shape for t in tables[:8]]}")

    empty_match = False
    # Tous les tableaux de sondages non vides (mois précédents compris) servent à compléter
    # les dates de début de terrain ; seul le premier (le plus récent) sert à importer.
    OTHER_POLL_TABLES.clear()
    found = None
    for t in tables:
        t = normalize_table(t)
        if t is None:
            continue
        if len(t) > 0:
            if found is None:
                found = t
            else:
                OTHER_POLL_TABLES.append(t)
        elif found is None:
            empty_match = True
    if found is not None:
        print(f"[diag] {len(OTHER_POLL_TABLES)} autre(s) tableau(x) lu(s) pour les dates de début de terrain.")
        return found

    if empty_match:
        # Le tableau a le bon en-tête mais pandas n'y lit aucune ligne (lignes en <th>,
        # en-tête séparé du corps…) : on le reconstruit cellule par cellule.
        print("[diag] Tableau de sondages vide à la lecture standard : reconstruction ligne par ligne.")
        t = rebuild_poll_table(html, pd, io)
        if t is not None and len(t) > 0:
            return t

    raise RuntimeError(
        "Aucun tableau de sondages identifiable (colonnes 'firm'/'date' introuvables ou vides). "
        f"{len(tables)} tableau(x) trouvé(s) au total, aucun ne correspond."
    )


OTHER_POLL_TABLES = []


def fill_start_dates(df, polls):
    """Complète « debut » pour les sondages (même institut, même fin de terrain) d'un tableau."""
    filled = 0
    for _, row in df.iterrows():
        firm = str(row.get("Polling firm", "")).strip()
        field = str(row.get("Fieldwork date", "")).strip()
        if not firm or firm.lower() == "nan":
            continue
        end = parse_date_range(field)
        start = parse_start_date(field) or end
        if not end:
            continue
        for p in polls:
            if not p.get("debut") and p.get("date") == end and p.get("institut", "").lower() == firm.lower():
                p["debut"] = start
                filled += 1
    return filled


def normalize_table(t):
    """Aplatit l'en-tête et renomme les colonnes clés ; None si ce n'est pas un tableau de sondages."""
    import pandas as pd
    if isinstance(t.columns, pd.MultiIndex):
        t = t.copy()
        t.columns = [c[0] if isinstance(c, tuple) else c for c in t.columns]
    cols_lower = [str(c).lower() for c in t.columns]
    has_firm = any("firm" in c for c in cols_lower)
    has_date = any("date" in c or "fieldwork" in c for c in cols_lower)
    if not (has_firm and has_date):
        return None
    rename = {}
    for c in t.columns:
        cl = str(c).lower()
        if "firm" in cl:
            rename[c] = "Polling firm"
        elif "date" in cl or "fieldwork" in cl:
            rename[c] = "Fieldwork date"
        elif "sample" in cl:
            rename[c] = "Sample size"
    return t.rename(columns=rename)


DATE_CELL = re.compile(r"\b\d{1,2}\s+[A-Z][a-z]{2,8}\s+\d{4}\b")


def rebuild_poll_table(html, pd, io):
    """Reconstruit le premier tableau de sondages : l'en-tête = lignes avant la première
    date de terrain, le corps = toutes les lignes suivantes (y compris celles d'un tableau
    voisin si l'en-tête a été séparé du corps), toutes les cellules du corps en <td>."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    tables = soup.find_all("table")
    for i, table in enumerate(tables):
        rows = table.find_all("tr")
        head_text = " ".join(r.get_text(" ", strip=True).lower() for r in rows[:3])
        if "firm" not in head_text or ("date" not in head_text and "fieldwork" not in head_text):
            continue
        body_start = next((k for k, r in enumerate(rows) if DATE_CELL.search(r.get_text(" ", strip=True))), None)
        if body_start is None:
            # En-tête seul : le corps est dans le tableau suivant.
            nxt = tables[i + 1] if i + 1 < len(tables) else None
            if nxt is None:
                continue
            body_rows = nxt.find_all("tr")
            head_rows = rows
        else:
            head_rows, body_rows = rows[:body_start], rows[body_start:]
        if not head_rows or not body_rows:
            continue
        new = soup.new_tag("table")
        thead, tbody = soup.new_tag("thead"), soup.new_tag("tbody")
        for r in head_rows:
            for c in r.find_all("td"):
                c.name = "th"
            thead.append(r.extract() if r.parent else r)
        for r in body_rows:
            for c in r.find_all("th"):
                c.name = "td"
            tbody.append(r.extract() if r.parent else r)
        new.append(thead)
        new.append(tbody)
        try:
            t = pd.read_html(io.StringIO(str(new)), header=list(range(len(head_rows))))[0]
        except Exception as e:
            print(f"[diag] Reconstruction impossible : {e}")
            return None
        t = normalize_table(t)
        if t is not None:
            print(f"[diag] Tableau reconstruit : {len(t)} lignes ({len(head_rows)} ligne(s) d'en-tête).")
        return t
    return None


def main():
    data = load_data()
    known_candidates = data["candidates"]
    known_names = {c["name"] for c in known_candidates}

    try:
        df = fetch_wikipedia_table()
    except Exception as e:
        print(f"::warning::Échec de récupération de la page Wikipédia : {e}")
        write_anomalies([f"Le robot n'a pas pu lire le tableau des sondages sur Wikipédia : {e}"])
        sys.exit(0)

    print(f"[diag] Tableau trouvé : {len(df)} lignes.")
    print(f"[diag] Colonnes : {list(df.columns)}")
    if "Fieldwork date" in df.columns:
        print(f"[diag] 5 premières dates de terrain brutes : {df['Fieldwork date'].head(5).tolist()}")
        parsed = [parse_date_range(str(d)) for d in df["Fieldwork date"].head(5)]
        print(f"[diag] 5 premières dates converties : {parsed}")
    if "Polling firm" in df.columns:
        print(f"[diag] 5 premiers instituts : {df['Polling firm'].head(5).tolist()}")

    header = list(df.columns)
    # Colonnes sans vrai nom de candidat (ex. « Unnamed: 21_level_0 » créée par pandas
    # pour une cellule fusionnée, « Lead », « Others ») : jamais traitées comme candidat.
    NON_CANDIDATE = re.compile(r"unnamed|_level_\d|^\s*\d*\s*$|^(lead|others?|abs(?:t\w*)?\.?|blank|none|n/?a)\b", re.IGNORECASE)
    other_cols = [c for c in header if c not in ("Polling firm", "Fieldwork date", "Sample size")]
    junk_cols = [c for c in other_cols if NON_CANDIDATE.search(str(c))]
    # Seules les colonnes sans nom (cellule fusionnée mal lue) signalent une ligne décalée ;
    # « Abs. », « Lead »… sont de vraies colonnes, remplies normalement.
    unnamed_cols = [c for c in junk_cols if re.search(r"unnamed|_level_\d|^\s*\d*\s*$", str(c), re.IGNORECASE)]
    candidate_cols = [c for c in other_cols if c not in junk_cols]
    if junk_cols:
        print(f"[info] Colonnes ignorées (pas des candidats) : {junk_cols}")
    skipped_rows = []

    candidates_by_name = {c["name"]: c for c in known_candidates}
    resolved_names = []
    newly_created = []
    for col in candidate_cols:
        col_clean = col.strip()
        if col_clean in NAME_MAP and NAME_MAP[col_clean] in candidates_by_name:
            resolved_names.append(NAME_MAP[col_clean])
            continue
        derived = derive_short_name(col_clean)
        if derived in candidates_by_name:
            resolved_names.append(derived)
            continue
        resolved_names.append(derived)

    for idx, col in enumerate(candidate_cols):
        name = resolved_names[idx]
        if name in candidates_by_name:
            continue
        bloc, sub_bloc, confident = infer_classification(idx, resolved_names, candidates_by_name)
        new_candidate = {"name": name, "bloc": bloc, "subBloc": sub_bloc, "subBlocAuto": True}
        known_candidates.append(new_candidate)
        candidates_by_name[name] = new_candidate
        newly_created.append((col.strip(), name, bloc, sub_bloc, confident))

    known_names = {c["name"] for c in known_candidates}

    if newly_created:
        print(f"[info] {len(newly_created)} nouveau(x) candidat(s) créé(s) automatiquement :")
        for wiki_name, name, bloc, sub_bloc, confident in newly_created:
            flag = "" if confident else " ⚠️ classement incertain"
            print(f"  - {wiki_name} -> {name} ({bloc} / {sub_bloc}){flag} — à vérifier")

    new_polls = []
    current_institut, current_date, current_sample, current_start = None, None, None, None
    filled_starts = 0

    for _, row in df.iterrows():
        firm = str(row.get("Polling firm", "")).strip()
        field = str(row.get("Fieldwork date", "")).strip()
        sample_raw = str(row.get("Sample size", "")).strip()

        candidate_values = [row.get(c) for c in candidate_cols]
        non_empty = [v for v in candidate_values if str(v).strip() not in ("", "nan", "–", "-")]
        if len(non_empty) < 2 and not firm:
            continue

        if firm and firm.lower() != "nan":
            current_institut = firm
            current_date = parse_date_range(field)
            current_start = parse_start_date(field) or current_date  # terrain sur un seul jour : début = fin
            current_sample = parse_sample(sample_raw)
            # Complète la date de début des sondages déjà présents (même institut, même fin de terrain).
            if current_date and current_start:
                for p in data["polls"]:
                    if (not p.get("debut") and p.get("date") == current_date
                            and p.get("institut", "").lower() == current_institut.lower()):
                        p["debut"] = current_start
                        filled_starts += 1
        if not current_institut or not current_date:
            continue

        # Une valeur dans une colonne sans nom signale une ligne décalée (cellules
        # fusionnées mal lues) : on l'écarte plutôt que d'importer des scores faux.
        if any(parse_percent(str(row.get(c, ""))) is not None for c in unnamed_cols):
            skipped_rows.append(f"{current_institut} ({current_date})")
            print(f"::warning::Ligne écartée (colonnes décalées) : {current_institut} {current_date}")
            continue

        scores = {}
        for c in known_names:
            scores[c] = None
        any_score = False
        for idx, col in enumerate(candidate_cols):
            mapped = resolved_names[idx]
            val = parse_percent(str(row.get(col, "")))
            if val is not None:
                scores[mapped] = val
                any_score = True
        if not any_score:
            continue

        if is_duplicate(current_institut, current_date, scores, data["polls"] + new_polls):
            continue

        bloc_sums = {"BLOC GAUCHE": 0, "CENTRE": 0, "BLOC DROITE": 0}
        bloc_has = {"BLOC GAUCHE": False, "CENTRE": False, "BLOC DROITE": False}
        for c in known_candidates:
            v = scores.get(c["name"])
            if v is not None and c["bloc"] in bloc_sums:
                bloc_sums[c["bloc"]] += v
                bloc_has[c["bloc"]] = True
        final_bloc_sums = {b: round(v, 2) for b, v in bloc_sums.items() if bloc_has[b]}

        hyp = find_matching_hypothesis(scores, data["polls"] + new_polls)
        if not hyp:
            hyp = generate_hypothesis_label(scores, known_candidates, data["polls"] + new_polls)

        new_polls.append({
            "cle": "",
            "hypothese": hyp,
            "institut": current_institut,
            "date": current_date,
            "isReal": True,
            "scores": scores,
            "blocSums": final_bloc_sums,
            "sample": current_sample,
            "registered": None,
            "source": "wikipedia-auto",
            "ajoute": datetime.now().strftime("%Y-%m-%d"),
            **({"debut": current_start} if current_start else {}),
        })

    for t in OTHER_POLL_TABLES:
        filled_starts += fill_start_dates(t, data["polls"])

    write_pr_notes(newly_created, known_candidates, skipped_rows, filled_starts)
    write_anomalies(find_anomalies(new_polls, data["polls"], newly_created, skipped_rows))
    if filled_starts:
        print(f"{filled_starts} date(s) de début de terrain complétée(s).")

    if not new_polls and not newly_created and not filled_starts:
        print("Aucun nouveau sondage détecté.")
        return

    data["polls"].extend(new_polls)
    save_data(data)

    print(f"{len(new_polls)} nouveau(x) sondage(s) ajouté(s) :")
    for p in new_polls:
        print(f"  - {p['institut']} ({p['date']}) — {p['hypothese']}")


if __name__ == "__main__":
    main()
