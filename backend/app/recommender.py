"""Career recommender: ranks every career in the catalogue for one student profile.

Three signals are combined (see Section 5.4.2 of the report and Part 9 of the evaluation notebook):
  - classifier: Logistic Regression trained on labelled synthetic profiles (probability per career);
  - skills overlap: skills the student shares with a career, weighted by their importance to it;
  - profile similarity: TF-IDF similarity between the profile and the career's description, skills and tasks.
When the classifier is confident its ranking leads; when it is unsure, the two content signals take over.
The trained classifier is cached in ml/models/career_recommender.joblib and rebuilt if missing (about 30 s).

If the fine-tuned career matcher (ml/models/career-matcher, trained with ml/notebooks/career_matcher_training.ipynb)
is present, it is used instead: one transformer model that compares the profile with every career's description,
so it can also rank careers it never saw in training. Without that folder the hybrid above is used.
"""

from __future__ import annotations

# Standard library: CSV reading, text patterns, thread safety and file paths.
import csv
import re
import threading
from pathlib import Path

# joblib saves and loads the trained fallback classifier; numpy does the vector maths.
import joblib
import numpy as np
# scikit-learn supplies TF-IDF (word-weighting) and Logistic Regression for the fallback.
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression

from backend.app.config import ML_DIR

# Where the career data files and the trained models live.
CAREERS_DIR: Path = ML_DIR / "data" / "careers"
MODEL_PATH: Path = ML_DIR / "models" / "career_recommender.joblib"
MATCHER_DIR: Path = ML_DIR / "models" / "career-matcher"
# The profile fields the classifier was trained on, in the same order.
PROFILE_COLUMNS = ["course", "specialisation", "skills", "interests", "experience_level", "certifications", "preferred_industry"]
SKILLS_SHARE = 0.3          # share of the content score given to skills overlap (rest: profile similarity)
CONFIDENCE_THRESHOLD = 0.6  # classifier probability at which its ranking is fully trusted
CLASSIFIER_SHARE = 0.8      # weight of the classifier inside the confident blend

# A lock so two requests arriving together don't load the models twice.
# _state holds the fallback data, _matcher holds the fine-tuned model and the saved career vectors.
_lock = threading.Lock()
_state: dict | None = None
_matcher: dict | None = None


def _rows(name: str) -> list[dict]:
    """Read one of the career CSV files into a list of rows."""
    with open(CAREERS_DIR / name, encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def _profile_text(profile: dict) -> str:
    """Same tagged text the classifier was trained on: each item appears with its column tag."""
    parts = []
    for column in PROFILE_COLUMNS:
        tag = column.split("_")[0]
        for item in str(profile.get(column) or "").split(";"):
            item = item.strip()
            if item:
                parts.append(f"{tag}_{re.sub(r'[^a-z0-9]+', '_', item.lower())} {item}")
    return " ".join(parts)


def train_classifier() -> dict:
    """Train the backup Logistic Regression model if the saved one is missing."""
    # Only the training split is used, so the test profiles stay unseen.
    rows = [row for row in _rows("career_training_data.csv") if row.get("split") == "train"]
    # TF-IDF turns each profile into word weights (single words and word pairs).
    vectorizer = TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, min_df=2, max_features=15000)
    features = vectorizer.fit_transform([_profile_text(row) for row in rows])
    # Logistic Regression learns which words point to which career.
    model = LogisticRegression(C=10, max_iter=300).fit(features, [row["target_career_id"] for row in rows])
    # Smaller numbers make the saved file lighter without changing the results.
    model.coef_ = model.coef_.astype(np.float32)
    bundle = {"vectorizer": vectorizer, "model": model}
    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Save the trained model so it is only trained once.
    joblib.dump(bundle, MODEL_PATH, compress=3)
    return bundle


def _load() -> dict:
    """Load everything the recommender needs once and keep it in memory."""
    global _state
    with _lock:
        # Already loaded: reuse it instead of reading the files again.
        if _state is not None:
            return _state
        if MODEL_PATH.exists():
            bundle = joblib.load(MODEL_PATH)
        else:
            print("[Recommender] Training the career classifier (about 30 seconds, once)...")
            bundle = train_classifier()
        # The career catalogue: one row per career with its title, category and description.
        catalog = {row["career_id"]: row for row in _rows("career_catalog.csv")}
        career_ids = [c for c in bundle["model"].classes_ if c in catalog]
        # Each career's skills with how important each one is.
        skills: dict[str, list[tuple[str, float]]] = {}
        for row in _rows("career_skills.csv"):
            skills.setdefault(row["career_id"], []).append((row["skill"].strip(), float(row["importance"] or 1)))
        # Each career's typical tasks.
        tasks: dict[str, list[str]] = {}
        for row in _rows("career_tasks.csv"):
            tasks.setdefault(row["career_id"], []).append(row["task"])
        # One text per career (title, description, skills and tasks) for the TF-IDF similarity signal.
        documents = [" ".join([catalog[c]["role_title"], catalog[c].get("specialisation", ""), catalog[c].get("description", ""),
                               " ".join(s for s, _ in skills.get(c, [])), " ".join(tasks.get(c, []))]) for c in career_ids]
        doc_vectorizer = TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, stop_words="english").fit(documents)
        model = bundle["model"]
        _state = {
            "vectorizer": bundle["vectorizer"], "model": model, "catalog": catalog, "career_ids": career_ids,
            # The classifier only knows careers it was trained on; the career matcher can rank every career in
            # the catalogue, including ones added later, because it works from their descriptions.
            "all_ids": list(catalog),
            "class_index": [list(model.classes_).index(c) for c in career_ids],
            "skills": skills, "doc_vectorizer": doc_vectorizer, "doc_matrix": doc_vectorizer.transform(documents),
            "skill_totals": np.array([sum(w for _, w in skills.get(c, [])) or 1.0 for c in career_ids]),
            "career_words": {c: _stems(" ".join([catalog[c]["role_title"], catalog[c].get("specialisation", ""),
                                                 catalog[c].get("description", ""), " ".join(tasks.get(c, [])),
                                                 " ".join(s for s, _ in skills.get(c, []))]))
                             for c in catalog},
        }
        print(f"[Recommender] Ready: {len(catalog)} careers ({len(career_ids)} known to the classifier).")
        return _state


_STOP = {"with", "from", "that", "this", "your", "work", "working", "about", "into", "other", "their", "them", "have",
         "using", "skills", "people", "things", "being", "more", "they", "such", "will", "able", "also"}


_SUFFIXES = ("ations", "ation", "ings", "ing", "ical", "ists", "ist", "ers", "er", "ies", "es", "ed", "al", "s")


def _root(word: str) -> str:
    """Strip one common ending so 'farming', 'farmer' and 'farms' all become 'farm'.

    We used to cut every word to its first five letters, but that made unrelated words collide
    ('community' and 'communication' both became 'commu'), which produced reasons that weren't true."""
    for suffix in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[:-len(suffix)]
    return word


# Words that appear in many course names and say nothing about a particular career.
_COURSE_WORDS = {"science", "sciences", "studies", "bachelor", "bachelors", "master", "masters", "diploma",
                 "certificate", "degree", "applied", "general", "honours", "program", "programme"}


def _stems(text: str) -> set[str]:
    """Word roots of a piece of text, ignoring very short and very common words."""
    return {_root(w) for w in re.findall(r"[a-z]{4,}", text.lower()) if w not in _STOP}


def _reasons(clean: dict, career_id: str, state: dict, student_skills: set[str]) -> list[str]:
    """Explain a suggestion only with answers the student actually gave."""
    reasons = []
    # Skills the student typed that this career also needs, most important first.
    shared = sorted(((w, s) for s, w in state["skills"].get(career_id, []) if s.lower() in student_skills), reverse=True)
    if shared:
        reasons.append("Uses your skills in " + ", ".join(s for _, s in shared[:3]))
    words = state["career_words"].get(career_id, set())
    # An interest or course only counts when every meaningful word in it appears in the career's text,
    # so "community events" needs both "community" and "event", not just one of them.
    def found(phrase: str, ignore: set[str] = frozenset()) -> bool:
        """True when every meaningful word of the phrase appears in this career's text."""
        roots = _stems(" ".join(w for w in phrase.lower().split() if w not in ignore))
        return bool(roots) and roots <= words
    # Interests the student gave that clearly appear in this career's text (at most three).
    linked = [item.strip() for item in clean.get("interests", "").split(";") if item.strip() and found(item)][:3]
    if linked:
        reasons.append("Linked to what you said you enjoy: " + ", ".join(linked))
    # The course counts only when its meaningful words appear in the career's text.
    course = clean.get("course", "").strip()
    if course and found(course, _COURSE_WORDS):
        reasons.append(f"Related to your course ({course})")
    return reasons


def _label(rank: int, score: int, cut: int) -> str:
    """Scores are relative to this student's best match, so the wording avoids sounding certain."""
    if rank == 0:
        return "Top suggestion"
    return "Also worth exploring" if score >= cut else "Related option"


def _scale(values: np.ndarray) -> np.ndarray:
    """Squash a list of scores into the 0 to 1 range so they can be combined."""
    # Min-max scaling: the lowest score becomes 0 and the highest becomes 1.
    low, high = values.min(), values.max()
    return (values - low) / (high - low) if high > low else np.zeros_like(values)


def _career_text(row: dict, skills: list[tuple[str, float]], tasks: list[str]) -> str:
    """Must match career_text() in the training notebook."""
    # Skills are listed most important first, the same way the model saw them in training.
    ordered = [s for s, _ in sorted(skills, key=lambda item: -item[1])]
    return (f"{row['role_title']}. {row.get('category', '')}. Skills: {', '.join(ordered)}. "
            f"{row.get('description', '')} Tasks: {' '.join(tasks)}")


def _profile_sentence(profile: dict) -> str:
    """Must match profile_to_text() in the training notebook."""
    labels = (("course", "Course"), ("specialisation", "Specialisation"), ("skills", "Skills"), ("interests", "Interests"),
              ("certifications", "Certifications"), ("preferred_industry", "Preferred industry"))
    # Join only the fields the student filled in, e.g. 'Course: BSc ICS. Skills: Python, SQL'.
    return ". ".join(f"{label}: {str(profile.get(key, '')).replace(';', ',')}" for key, label in labels if str(profile.get(key, "")).strip())


def _load_matcher() -> dict | None:
    """Load the fine-tuned career matcher if it is available on disk."""
    global _matcher
    if not (MATCHER_DIR / "modules.json").is_file():
        return None
    state = _load()
    with _lock:
        if _matcher is None:
            # Imported here, not at the top, so the server starts fast even before the model is needed.
            from sentence_transformers import SentenceTransformer
            # Load my fine-tuned model from ml/models/career-matcher (runs on the CPU).
            model = SentenceTransformer(str(MATCHER_DIR), device="cpu")
            tasks: dict[str, list[str]] = {}
            for row in _rows("career_tasks.csv"):
                tasks.setdefault(row["career_id"], []).append(row["task"])
            # Build one text per career: title, category, skills, description and tasks.
            texts = [_career_text(state["catalog"][c], state["skills"].get(c, []), tasks.get(c, [])) for c in state["all_ids"]]
            # Encode all 482 careers once and keep the vectors in memory (the bi-encoder advantage).
            # normalize_embeddings=True makes a plain dot product equal to cosine similarity.
            _matcher = {"model": model, "vectors": model.encode(texts, batch_size=64, normalize_embeddings=True)}
            print(f"[Recommender] Career matcher loaded from {MATCHER_DIR}")
        return _matcher


def rank_pathways(profile: dict, paths: list[dict]) -> list[str] | None:
    """Order the broad career pathways with the same model that ranks the roles, so both agree.
    Returns None when the career matcher is not installed (the word-overlap order is then kept)."""
    matcher = _load_matcher()
    if matcher is None or not paths:
        return None
    # Encode the broad pathways once, the first time they are needed.
    if "path_vectors" not in matcher:
        texts = [f"{p['occupation_title']}. {p.get('sector', '')}. Skills: {', '.join(p.get('skills', []))}. {p.get('role_summary', '')}"
                 for p in paths]
        matcher["path_titles"] = [p["occupation_title"] for p in paths]
        matcher["path_vectors"] = matcher["model"].encode(texts, batch_size=64, normalize_embeddings=True)
    clean = {key: "; ".join(value) if isinstance(value, (list, tuple)) else (value or "") for key, value in profile.items()}
    # Turn the student's profile into a vector with the same model.
    query = matcher["model"].encode([_profile_sentence(clean)], normalize_embeddings=True)[0]
    # Cosine similarity with every pathway, then sort from closest to furthest.
    similarity = matcher["path_vectors"] @ query
    return [matcher["path_titles"][i] for i in np.argsort(-similarity)]


def warm_up() -> None:
    """Load the models at start-up so the first assessment does not wait for them."""
    try:
        _load()
        _load_matcher()
    except Exception as exc:
        print(f"[Recommender] Not loaded yet: {exc}")


def recommend(profile: dict, top_k: int = 5) -> list[dict]:
    """profile keys: course, specialisation, skills, interests, certifications, preferred_industry
    (lists or semicolon-separated strings). Returns the top careers with the reasons behind each."""
    state = _load()
    # Lists from the app become one semicolon-separated string per field.
    clean = {key: "; ".join(value) if isinstance(value, (list, tuple)) else (value or "") for key, value in profile.items()}
    # The student's skills in lower case, for exact matching against career skills.
    student_skills = {s.strip().lower() for s in clean.get("skills", "").split(";") if s.strip()}
    # A career goal on its own is enough to rank careers, so it counts as an answer here too.
    if not student_skills and not any(clean.get(key, "").strip() for key in ("interests", "course", "specialisation")):
        return []

    # Main path: the fine-tuned career matcher.
    matcher = _load_matcher()
    if matcher is not None:
        # Step 1: the student's profile becomes a 384-number vector.
        query = matcher["model"].encode([_profile_sentence(clean)], normalize_embeddings=True)[0]
        # Step 2: similarity with all 482 career vectors in one multiplication.
        similarity = matcher["vectors"] @ query
        # The best and the middle similarity, used to turn raw similarity into a 0-100 score.
        top, middle = float(similarity.max()), float(np.median(similarity))
        results = []
        # Step 3: sort from most to least similar and keep the top five.
        for rank, index in enumerate(np.argsort(-similarity)[:top_k]):
            career_id = state["all_ids"][index]
            row = state["catalog"][career_id]
            # Score relative to this student's own results: the best match is 100, the median career is 0.
            score = int(round(100 * max(0.0, (float(similarity[index]) - middle) / (top - middle)))) if top > middle else 0
            # Only reasons we can point to in the student's own answers. If there are none, the app says the
            # role was suggested from the answers as a whole rather than inventing a reason.
            reasons = _reasons(clean, career_id, state, student_skills)
            # Step 4: send back the career, its score, a label and the reasons.
            results.append({
                "career_id": str(career_id), "role_title": row["role_title"], "category": row.get("category", ""),
                "match_score": score, "match_label": _label(rank, score, 65), "reasons": reasons,
            })
        return results

    # Fallback path (used only if the fine-tuned matcher is missing).
    # Signal 1: the classifier's probability for each career.
    probabilities = state["model"].predict_proba(state["vectorizer"].transform([_profile_text(clean)]))[0][state["class_index"]]
    # Signal 2: how much of each career's skill weight the student already has.
    overlap = np.array([sum(w for s, w in state["skills"].get(c, []) if s.lower() in student_skills)
                        for c in state["career_ids"]]) / state["skill_totals"]
    plain = " ".join(clean.get(k, "") for k in ("course", "specialisation", "skills", "interests", "certifications", "preferred_industry"))
    # Signal 3: TF-IDF similarity between the student's words and each career's text.
    similarity = (state["doc_vectorizer"].transform([plain]) @ state["doc_matrix"].T).toarray()[0]

    # Combine the two content signals: 30% skills overlap, 70% text similarity.
    content = SKILLS_SHARE * _scale(overlap) + (1 - SKILLS_SHARE) * _scale(similarity)
    # How far to trust the classifier: full trust at 60% probability or more.
    trust = min(float(probabilities.max()) / CONFIDENCE_THRESHOLD, 1.0)
    # Confident classifier: mostly its ranking. Unsure classifier: mostly the content signals.
    scores = trust * (CLASSIFIER_SHARE * _scale(probabilities) + (1 - CLASSIFIER_SHARE) * content) + (1 - trust) * content

    results = []
    # Take the five highest scores, best first.
    for rank, index in enumerate(np.argsort(-scores)[:top_k]):
        career_id = state["career_ids"][index]
        row = state["catalog"][career_id]
        # Same rule as the matcher: only reasons we can point to in the student's answers.
        reasons = _reasons(clean, career_id, state, student_skills)
        score = int(round(float(scores[index]) * 100))
        results.append({
            "career_id": str(career_id),
            "role_title": row["role_title"],
            "category": row.get("category", ""),
            "match_score": score,
            "match_label": _label(rank, score, 25),
            "reasons": reasons,
        })
    return results
