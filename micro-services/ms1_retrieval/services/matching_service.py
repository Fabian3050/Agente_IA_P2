import os
import re
import unicodedata
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Tuple

# Parámetros de diseño fijos a priori (Observación 5 - Sección 1)
WEIGHT_TITLE = 0.65
WEIGHT_AUTHOR = 0.20
WEIGHT_YEAR = 0.15
TITLE_VETO_MIN = float(os.getenv("MATCH_TITLE_VETO_MIN", "0.50"))
AMBIGUITY_MARGIN = float(os.getenv("MATCH_AMBIGUITY_MARGIN", "0.05"))
TAU_DOI = float(os.getenv("MATCH_TAU_DOI", "0.80"))

# Umbrales calibrables externamente por variables de entorno (Observación 5 - Sección 1)
TAU_AUTO = float(os.getenv("MATCH_TAU_AUTO", "0.95"))
TAU_DUBIOUS = float(os.getenv("MATCH_TAU_DUBIOUS", "0.70"))

if not (0 <= TAU_DUBIOUS <= TAU_AUTO <= 1 and 0 <= TAU_DOI <= 1
        and 0 <= TITLE_VETO_MIN <= 1 and 0 <= AMBIGUITY_MARGIN <= 1):
    raise ValueError("Umbrales de correspondencia bibliográfica inválidos")

STOPWORDS = {
    # Español
    "el", "la", "los", "las", "un", "una", "unos", "unas", "de", "del", "al",
    "y", "e", "o", "u", "en", "con", "por", "para", "sobre", "entre", "a",
    # Inglés
    "the", "of", "and", "in", "to", "a", "an", "for", "on", "with", "by", "from", "as",
    # Portugués
    "os", "as", "um", "uma", "uns", "umas", "do", "da", "dos", "das",
    "no", "na", "nos", "nas", "em", "ao", "aos", "pelo", "pela", "pelos", "pelas",
    "ou", "nao", "sem", "sob",
}

SOURCE_TRUST_RANK = {
    "crossref": 5,
    "openalex": 4,
    "unpaywall": 3,
    "semanticscholar": 2,
    "europepmc": 1,
}


def _norm_source_key(source_name: Optional[str]) -> str:
    return (source_name or "").strip().lower().replace(" ", "")


def normalize_text(text: Optional[str]) -> str:
    """
    Normaliza una cadena de texto mediante descomposición Unicode NFKD, minúsculas,
    eliminación de puntuación y colapso de espacios.
    """
    if not text:
        return ""
    nfkd = unicodedata.normalize("NFKD", text.lower())
    ascii_text = "".join(c for c in nfkd if not unicodedata.combining(c))
    clean = re.sub(r"[^a-z0-9\s]", " ", ascii_text)
    return re.sub(r"\s+", " ", clean).strip()


def tokenize(text: Optional[str]) -> List[str]:
    norm = normalize_text(text)
    return [tok for tok in norm.split() if len(tok) > 1 and tok not in STOPWORDS]


def token_sort_ratio(s1: Optional[str], s2: Optional[str]) -> float:
    t1 = " ".join(sorted(tokenize(s1)))
    t2 = " ".join(sorted(tokenize(s2)))
    if not t1 or not t2:
        return 0.0
    return SequenceMatcher(None, t1, t2).ratio()


def token_set_ratio(s1: Optional[str], s2: Optional[str]) -> float:
    set1 = set(tokenize(s1))
    set2 = set(tokenize(s2))
    if not set1 or not set2:
        return 0.0

    inter = sorted(set1 & set2)
    diff1 = sorted(set1 - set2)
    diff2 = sorted(set2 - set1)

    inter_str = " ".join(inter)
    comb1 = " ".join(inter + diff1).strip()
    comb2 = " ".join(inter + diff2).strip()

    scores = [
        SequenceMatcher(None, inter_str, comb1).ratio(),
        SequenceMatcher(None, inter_str, comb2).ratio(),
        SequenceMatcher(None, comb1, comb2).ratio(),
    ]
    return max(scores)


def compute_title_similarity(dspace_titles: List[Optional[str]], candidate_title: Optional[str]) -> float:
    """
    Evalúa el título candidato contra [dc.title, dc.title.alternative] y conserva el máximo:
    S_title = max(0.60 * TokenSetRatio + 0.40 * TokenSortRatio).
    """
    if not candidate_title:
        return 0.0
    best = 0.0
    for dt in dspace_titles:
        if not dt:
            continue
        t_set = token_set_ratio(dt, candidate_title)
        t_sort = token_sort_ratio(dt, candidate_title)
        score = 0.60 * t_set + 0.40 * t_sort
        if score > best:
            best = score
    return best


def jaro_winkler_similarity(s1: str, s2: str, p: float = 0.1) -> float:
    """Similitud Jaro-Winkler en [0, 1] para comparación robusta de apellidos."""
    if not s1 or not s2:
        return 0.0
    if s1 == s2:
        return 1.0

    len1, len2 = len(s1), len(s2)
    match_dist = max(len1, len2) // 2 - 1
    if match_dist < 0:
        match_dist = 0

    s1_matches = [False] * len1
    s2_matches = [False] * len2
    matches = 0

    for i in range(len1):
        start = max(0, i - match_dist)
        end = min(i + match_dist + 1, len2)
        for j in range(start, end):
            if s2_matches[j] or s1[i] != s2[j]:
                continue
            s1_matches[i] = True
            s2_matches[j] = True
            matches += 1
            break

    if matches == 0:
        return 0.0

    k = 0
    transpositions = 0
    for i in range(len1):
        if not s1_matches[i]:
            continue
        while not s2_matches[k]:
            k += 1
        if s1[i] != s2[k]:
            transpositions += 1
        k += 1

    jaro = (
        (matches / len1) + (matches / len2) + ((matches - transpositions / 2) / matches)
    ) / 3.0

    prefix = 0
    for i in range(min(4, len1, len2)):
        if s1[i] == s2[i]:
            prefix += 1
        else:
            break
    return jaro + prefix * p * (1.0 - jaro)


def extract_primary_surname(author_name: Optional[str]) -> str:
    if not author_name:
        return ""
    if "," in author_name:
        surname_part = normalize_text(author_name.split(",", 1)[0])
        tokens = surname_part.split()
        return tokens[0] if tokens else ""
    clean = normalize_text(author_name)
    tokens = clean.split()
    return tokens[-1] if tokens else ""


def compute_author_similarity(
    dspace_first_author: Optional[str],
    candidate_authors: Optional[List[str]],
) -> float:
    s_d = extract_primary_surname(dspace_first_author)
    if not s_d or not candidate_authors:
        return 0.0
    best = 0.0
    for cand_auth in candidate_authors:
        s_c = extract_primary_surname(cand_auth)
        if s_c:
            ratio = jaro_winkler_similarity(s_d, s_c)
            if ratio > best:
                best = ratio
    return best


def compute_year_score(dspace_year: Optional[int], candidate_year: Optional[int]) -> float:
    if dspace_year is None or candidate_year is None:
        return 0.0
    diff = abs(int(dspace_year) - int(candidate_year))
    if diff == 0:
        return 1.0
    if diff == 1:
        return 0.7
    return 0.0


def score_candidate(
    dspace_titles: List[Optional[str]],
    dspace_first_author: Optional[str],
    dspace_year: Optional[int],
    candidate: Any,
) -> Tuple[float, Dict[str, float]]:
    """
    Calcula la similitud compuesta S_total en [0, 1] con veto por título (< TITLE_VETO_MIN)
    y renormalización dinámica de pesos según disponibilidad de autor y año.
    """
    cand_title = getattr(candidate, "title", None)
    cand_authors = getattr(candidate, "authors", None) or []
    cand_year = getattr(candidate, "year", None)

    s_title = compute_title_similarity(dspace_titles, cand_title)
    if s_title < TITLE_VETO_MIN:
        return 0.0, {"s_title": round(s_title, 4), "s_author": 0.0, "s_year": 0.0}

    has_author = bool(dspace_first_author and cand_authors)
    has_year = bool(dspace_year is not None and cand_year is not None)

    s_author = compute_author_similarity(dspace_first_author, cand_authors) if has_author else 0.0
    s_year = compute_year_score(dspace_year, cand_year) if has_year else 0.0

    w_t = WEIGHT_TITLE
    w_a = WEIGHT_AUTHOR if has_author else 0.0
    w_y = WEIGHT_YEAR if has_year else 0.0

    total = (w_t * s_title + w_a * s_author + w_y * s_year) / (w_t + w_a + w_y)
    return round(total, 4), {
        "s_title": round(s_title, 4),
        "s_author": round(s_author, 4),
        "s_year": round(s_year, 4),
    }


def _are_same_entity(c1: Any, c2: Any) -> bool:
    doi1 = getattr(c1, "doi", None)
    doi2 = getattr(c2, "doi", None)
    if doi1 and doi2:
        d1 = str(doi1).lower().replace("https://doi.org/", "").replace("http://doi.org/", "").strip()
        d2 = str(doi2).lower().replace("https://doi.org/", "").replace("http://doi.org/", "").strip()
        if d1 and d2:
            return d1 == d2

    y1 = getattr(c1, "year", None)
    y2 = getattr(c2, "year", None)
    if y1 is not None and y2 is not None and abs(int(y1) - int(y2)) > 1:
        return False

    t1 = getattr(c1, "title", None)
    t2 = getattr(c2, "title", None)
    return token_set_ratio(t1, t2) >= 0.90


def resolve_multi_source_candidates(
    scored_candidates: List[Tuple[float, str, Any]],
    tau_auto: float = TAU_AUTO,
    tau_dubious: float = TAU_DUBIOUS,
) -> Tuple[str, List[Tuple[float, str, Any]], float]:
    """
    Agrupa candidatos equivalentes entre fuentes, detecta ambigüedad entre entidades distintas
    y devuelve (outcome, winning_cluster_items, max_score).
    """
    viable = [(sc, src, cand) for sc, src, cand in scored_candidates if sc >= tau_dubious]
    if not viable:
        max_sc = max((sc for sc, _, _ in scored_candidates), default=0.0)
        return "SIN_DATOS", [], max_sc

    viable.sort(
        key=lambda x: (x[0], SOURCE_TRUST_RANK.get(_norm_source_key(x[1]), 0)),
        reverse=True,
    )

    clusters: List[List[Tuple[float, str, Any]]] = []
    for sc, src, cand in viable:
        placed = False
        for cluster in clusters:
            if any(_are_same_entity(cand, existing) for _, _, existing in cluster):
                cluster.append((sc, src, cand))
                placed = True
                break
        if not placed:
            clusters.append([(sc, src, cand)])

    clusters.sort(
        key=lambda cl: (
            max(sc for sc, _, _ in cl),
            len(cl),
            max(SOURCE_TRUST_RANK.get(_norm_source_key(src), 0) for _, src, _ in cl),
        ),
        reverse=True,
    )

    top_cluster = clusters[0]
    top_score = max(sc for sc, _, _ in top_cluster)

    if len(clusters) > 1:
        second_score = max(sc for sc, _, _ in clusters[1])
        if (top_score - second_score) < AMBIGUITY_MARGIN:
            return "COINCIDENCIA_DUDOSA", top_cluster, top_score

    if top_score < tau_auto:
        return "COINCIDENCIA_DUDOSA", top_cluster, top_score

    return "ALTA_COINCIDENCIA", top_cluster, top_score


def calculate_similarity(text1: Optional[str], text2: Optional[str]) -> float:
    """Compatibilidad: calcula similitud de título basada en tokens normalizados."""
    return round(compute_title_similarity([text1], text2), 4)


def evaluate_doi_match(
    dspace_title: Optional[str],
    candidate_title: Optional[str],
    threshold: float = TAU_DOI,
) -> Tuple[float, bool]:
    score = calculate_similarity(dspace_title, candidate_title)
    is_valid = score >= threshold
    return score, is_valid


def evaluate_no_doi_match(
    dspace_title: Optional[str],
    candidate_title: Optional[str],
    acceptance_threshold: float = TAU_AUTO,
    doubtful_threshold: float = TAU_DUBIOUS,
) -> Tuple[float, str]:
    score = calculate_similarity(dspace_title, candidate_title)
    if score >= acceptance_threshold:
        return score, "ACEPTADA"
    elif score >= doubtful_threshold:
        return score, "DUDOSA"
    else:
        return score, "DESCARTADA"
