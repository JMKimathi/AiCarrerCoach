"""Career exploration and assessment endpoints backed by synthetic pathways."""

from typing import List
from fastapi import APIRouter, HTTPException, Depends
from sqlalchemy.orm import Session

from backend.app.schemas import (
    CareerAssessmentRequest,
    CareerAssessmentResponse,
    CareerPredictionRequest,
    CareerPredictionResponse,
    RoleConfidence,
)
from backend.app.database import get_db, User, CareerAssessmentRecord
from backend.app.security import get_current_user
import json
import uuid
from backend.app.rag_engine import RAGEngine
from backend.app.career_assessment import ASSESSMENT_OPTIONS, ASSESSMENT_VERSION, CAREER_PATHS, assess_career_paths
from backend.app import recommender

# Every endpoint in this file starts with /api/career.
router = APIRouter(prefix="/career", tags=["Career Prediction & Assessment"])

# GET /api/career/assessment-options: the example answers shown as chips on the assessment screen.
@router.get("/assessment-options")
def get_assessment_options():
    """Return suggested answer tags while still accepting students' own wording."""
    return {"assessment_version": ASSESSMENT_VERSION, "options": ASSESSMENT_OPTIONS}


# POST /api/career/assess: the main assessment. The student must be signed in (get_current_user).
# request = what the student filled in; db = a database session for saving the result.
@router.post("/assess", response_model=CareerAssessmentResponse)
def assess_career_path(request: CareerAssessmentRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Rank career families from multiple student signals with visible evidence."""
    # Turn the form into the profile the recommender expects; the career goal goes in as the specialisation.
    profile = {"course": request.course or "", "specialisation": request.career_goal or "",
               "skills": request.skills, "interests": list(request.interests) + list(request.preferred_activities)}
    try:
        # Order the broad career areas with the same fine-tuned model.
        order = recommender.rank_pathways(profile, CAREER_PATHS)
    except Exception as exc:
        print(f"[Recommender] Pathway ranking skipped: {exc}")
        order = None
    # The specific careers from the catalogue that fit this profile best, with reasons from the student's answers.
    try:
        # The top 5 specific careers from the fine-tuned matcher (recommender.py).
        career_matches = recommender.recommend(profile)
    except Exception as exc:
        print(f"[Recommender] Skipped: {exc}")
        career_matches = []

    # Without the matcher there is no model ranking for the areas, so start from the answer-overlap order
    # (best first) and let the alignment step below put the roles' fields first in the same way.
    if not order and career_matches:
        try:
            by_overlap = assess_career_paths(request.model_dump(), top_k=len(CAREER_PATHS))["recommendations"]
            order = [item["role"] for item in by_overlap]
            order += [path["occupation_title"] for path in CAREER_PATHS if path["occupation_title"] not in order]
        except ValueError:
            order = None

    # Make the career areas follow the roles shown above them: first the best area in each role's field
    # (in the order the roles were ranked), then everything else in the order above.
    # Make sure the broad areas shown agree with the fields of the top careers.
    if order and career_matches:
        sector_of = {path["occupation_title"]: path["sector"] for path in CAREER_PATHS}
        first = []
        for field in dict.fromkeys(match["category"] for match in career_matches):
            best = next((title for title in order if sector_of.get(title) == field and title not in first), None)
            if best:
                first.append(best)
        order = first + [title for title in order if title not in first]

    try:
        # Build the two broad career areas shown on the results screen.
        result = assess_career_paths(request.model_dump(), top_k=2, order=order)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Retrieval only adds links to existing guidance; it does not determine the ranking.
    try:
        # For each area, attach the two most relevant guides from the knowledge base.
        rag = RAGEngine.get_instance()
        interests = " ".join(request.interests)
        skills = " ".join(request.skills)
        for recommendation in result["recommendations"]:
            retrieved = rag.retrieve(f"{recommendation['role']} career skills learning path {interests} {skills}", top_k=2)
            recommendation["related_resources"] = list(dict.fromkeys(
                item.get("title", "Career resource") for item in retrieved
            ))
    except Exception:
        # Assessment remains usable if optional retrieval assets are not installed.
        pass

    # Add the five specific careers to the response.
    result["career_matches"] = career_matches

    # Save the inputs and the results so the student can look back at them later.
    record = CareerAssessmentRecord(
        assessment_id=str(uuid.uuid4()),
        user_id=user.user_id,
        assessment_version=result["assessment_version"],
        input_json=json.dumps(request.model_dump()),
        result_json=json.dumps(result),
    )
    db.add(record)
    db.commit()
    # Send everything back to the app as JSON.
    return result


# POST /api/career/predict: an older, simpler endpoint kept for compatibility.
@router.post("/predict", response_model=CareerPredictionResponse)
def predict_career_path(
    request: CareerPredictionRequest,
    _user: User = Depends(get_current_user),
):
    """Run the career assessment for the answers the student submitted."""
    skills = request.skills.strip()
    if not skills:
        raise HTTPException(status_code=400, detail="Please provide at least one skill or career-related detail.")

    # Join skills, qualifications and experience into one profile.
    profile = [part.strip() for part in (skills, request.qualifications or "", request.experience or "") if part.strip()]
    ranked = assess_career_paths({"skills": profile})["recommendations"][:3]
    if not ranked:
        raise HTTPException(status_code=400, detail="Those details did not match the current pathway examples. Add a skill or interest in your own words.")

    path_by_role = {path["occupation_title"]: path for path in CAREER_PATHS}
    top_recommendations: List[RoleConfidence] = [
        RoleConfidence(role=item["role"], confidence_score=round(item["fit_score"] / 100, 4),
                       confidence_percentage=f"{item['fit_score']}% relative answer overlap")
        for item in ranked
    ]
    primary_role = top_recommendations[0].role
    primary_path = path_by_role[primary_role]
    advice_sections = [
        primary_path["role_summary"],
        "Study and qualification notes: " + primary_path["requirements_and_qualification_notes"],
        "Preparation ideas: " + "; ".join(primary_path["preparation_pathway"]),
        "CV focus: " + primary_path["cv_tailoring_guidance"],
        "Check locally: " + primary_path["local_verification_note"],
    ]

    # Sample interview questions for the top career, plus two guide snippets from the knowledge base.
    retrieved_interview_prep: List[str] = list(primary_path["sample_interview_questions"])
    try:
        rag = RAGEngine.get_instance()
        rag_query = f"{primary_role} interview questions {skills}"
        results = rag.retrieve(rag_query, top_k=2)
        for r in results:
            title = r.get("title", "Resource")
            snippet = r.get("content", "").split("\n\n")[0]
            retrieved_interview_prep.append(f"{title}: {snippet[:140]}...")
    except Exception:
        # Gracefully handle RAG offline
        pass

    return CareerPredictionResponse(
        primary_role=primary_role,
        advice="\n\n".join(advice_sections),
        retrieved_interview_prep=retrieved_interview_prep,
        confidence=top_recommendations[0].confidence_score,
        confidence_percentage=top_recommendations[0].confidence_percentage,
        top_3_recommendations=top_recommendations,
        interpretation_note="These rankings come from a synthetic illustrative dataset. The score is overlap with provided wording, not model confidence, probability of success, qualification, or employability. Verify local requirements.",
    )
