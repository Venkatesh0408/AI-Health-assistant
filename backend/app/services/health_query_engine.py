"""10-step health query workflow engine wrapping emergency screening, AI, and safety checks."""

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from app.services.ai_service import AIService, ai_service as default_ai_service
from app.services.emergency_service import EmergencyScreenResult, screen_for_emergency
from app.services.prompt_builder import (
    PromptBuilder,
    calculate_age,
    prompt_builder as default_prompt_builder,
)
from app.utils.safety import (
    MEDICAL_DISCLAIMER,
    detect_prompt_injection,
    ensure_medical_disclaimer,
    validate_response_safety,
)
from app.utils.sanitizers import sanitize_text

logger = logging.getLogger(__name__)

# Common symptom vocabulary for lightweight deterministic extraction (Step 2)
_SYMPTOM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("fever", re.compile(r"\b(?:fever|high\s+temp(?:erature)?|chills|feverish|bukhar)\b", re.IGNORECASE)),
    ("headache", re.compile(r"\b(?:headache|migraine|head\s+ache|throbbing\s+head|sar\s+dard)\b", re.IGNORECASE)),
    ("cough", re.compile(r"\b(?:cough(?:ing)?|dry\s+cough|wet\s+cough|khansi)\b", re.IGNORECASE)),
    ("sore throat", re.compile(r"\b(?:sore\s+throat|throat\s+pain|scratchy\s+throat|kharash)\b", re.IGNORECASE)),
    ("fatigue", re.compile(r"\b(?:fatigue|tired(?:ness)?|exhausted|low\s+energy|weakness|thakan|kamzori)\b", re.IGNORECASE)),
    ("nausea", re.compile(r"\b(?:nausea|nauseous|vomiting|throwing\s+up|queasy|ulti)\b", re.IGNORECASE)),
    ("stomach pain", re.compile(r"\b(?:stomach\s+(?:pain|ache|cramps?)|abdominal\s+pain|belly\s+ache|pet\s+dard)\b", re.IGNORECASE)),
    ("flank pain", re.compile(r"\b(?:flank\s+pain|kidney\s+pain|(?:right|left)\s+side\s+(?:pain|ache)|pain\s+on\s+(?:my\s+|the\s+)?(?:(?:right|left)\s+)?(?:back\s+side|flank|side))\b", re.IGNORECASE)),
    ("burning urination", re.compile(r"\b(?:burning\s+urination|painful\s+urination|dysuria|burning\s+pee|frequent\s+urination|burning\s+(?:when|while)\s+urinat(?:ing|e)|pain(?:ful)?\s+(?:when|while)\s+urinat(?:ing|e))\b", re.IGNORECASE)),
    ("diarrhea", re.compile(r"\b(?:diarrhea|diarrhoea|loose\s+stools?|watery\s+stools?)\b", re.IGNORECASE)),
    ("constipation", re.compile(r"\b(?:constipat(?:ed|ion)|hard\s+stools?)\b", re.IGNORECASE)),
    ("heartburn", re.compile(r"\b(?:heartburn|acid\s+reflux|acidity|indigestion|gerd)\b", re.IGNORECASE)),
    ("dizziness", re.compile(r"\b(?:dizz(?:y|iness)|lightheaded(?:ness)?|vertigo|chakkar)\b", re.IGNORECASE)),
    ("rash", re.compile(r"\b(?:rash|hives|itchy\s+skin|red\s+spots?|skin\s+irritation|khujli)\b", re.IGNORECASE)),
    ("swelling", re.compile(r"\b(?:swelling|swollen\s+(?:feet|ankles?|legs?|face|joints?)|edema)\b", re.IGNORECASE)),
    ("ear pain", re.compile(r"\b(?:ear\s+pain|earache|ringing\s+in\s+ears?)\b", re.IGNORECASE)),
    ("vision changes", re.compile(r"\b(?:blurr(?:ed|y)\s+vision|double\s+vision|eye\s+pain)\b", re.IGNORECASE)),
    ("joint pain", re.compile(r"\b(?:joint\s+pain|knee\s+pain|back\s+pain|body\s+aches?|muscle\s+pain)\b", re.IGNORECASE)),
    ("shortness of breath", re.compile(r"\b(?:short(?:ness)?\s+of\s+breath|breathless(?:ness)?|wheezing)\b", re.IGNORECASE)),
    ("chest discomfort", re.compile(r"\b(?:chest\s+(?:pain|discomfort|tightness|pressure))\b", re.IGNORECASE)),
    ("insomnia", re.compile(r"\b(?:insomnia|trouble\s+sleeping|can'?t\s+sleep|poor\s+sleep)\b", re.IGNORECASE)),
    ("anxiety", re.compile(r"\b(?:anxiety|anxious|panic|stressed|palpitations)\b", re.IGNORECASE)),
    ("congestion", re.compile(r"\b(?:runny\s+nose|stuffy\s+nose|nasal\s+congestion|sinus\s+pressure|zukam)\b", re.IGNORECASE)),
)

_DURATION_INDICATOR_RE = re.compile(
    r"\b(?:\d+\s*(?:minutes?|hours?|hrs?|days?|weeks?|months?|years?)|since\s+(?:yesterday|today|morning|last\s+night)|for\s+(?:a\s+few|several)\s+(?:days?|hours?|weeks?))\b",
    re.IGNORECASE,
)

_SEVERITY_INDICATOR_RE = re.compile(
    r"\b(?:mild|moderate|severe|intense|sharp|dull|throbbing|worsening|improving|\d+\s*/\s*10)\b",
    re.IGNORECASE,
)

_RISK_CONDITION_HINTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\b(?:diabet(?:es|ic)|high\s+sugar)\b", re.IGNORECASE),
        "Comorbidity risk (diabetes): infections, foot/skin wounds, and dehydration/glucose spikes can escalate faster.",
    ),
    (
        re.compile(r"\b(?:hypertension|high\s+bp|high\s+blood\s+pressure|heart\s+disease|coronary|cardiac)\b", re.IGNORECASE),
        "Cardiovascular/BP risk: consider cardiovascular causes earlier and avoid decongestant/NSAID remedies that raise BP.",
    ),
    (
        re.compile(r"\b(?:kidney|renal|ckd|hepatic|liver)\b", re.IGNORECASE),
        "Renal/hepatic risk: advise verifying any OTC or home pain relief with a doctor (NSAIDs/acetaminophen cautions).",
    ),
    (
        re.compile(r"\b(?:pregnan(?:t|cy)|expecting|trimester)\b", re.IGNORECASE),
        "Pregnancy context: lower threshold for clinician/OB evaluation and flag pregnancy-specific safety limits.",
    ),
    (
        re.compile(r"\b(?:asthma|copd|bronchitis)\b", re.IGNORECASE),
        "Respiratory condition (asthma/COPD): airway infections or irritants can trigger flare-ups; emphasize breathing red flags.",
    ),
    (
        re.compile(r"\b(?:immunocompromised|chemotherapy|transplant|hiv)\b", re.IGNORECASE),
        "Immunocompromised risk: even mild fever or localized infection needs prompt medical assessment.",
    ),
)

_BP_STRING_RE = re.compile(r"(\d{2,3})\s*/\s*(\d{2,3})")
_FIRST_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")


def _to_float(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        match = _FIRST_NUMBER_RE.search(value)
        if match:
            try:
                return float(match.group(0))
            except ValueError:
                return None
    return None


def _extract_vital_alerts(health_records: Optional[list[dict[str, Any]]]) -> list[str]:
    """Screen recent vital_signs logs deterministically for clinically abnormal thresholds."""
    if not health_records:
        return []

    alerts: list[str] = []
    vital_rows = [
        r for r in health_records
        if isinstance(r, dict) and r.get("record_type") == "vital_signs" and isinstance(r.get("data"), dict)
    ]
    for row in vital_rows[:3]:
        data = row["data"]

        # Blood pressure
        sys_val = _to_float(data.get("systolic"))
        dia_val = _to_float(data.get("diastolic"))
        bp_raw = data.get("blood_pressure") or data.get("bp")
        if (sys_val is None or dia_val is None) and isinstance(bp_raw, str):
            bp_match = _BP_STRING_RE.search(bp_raw)
            if bp_match:
                sys_val = float(bp_match.group(1))
                dia_val = float(bp_match.group(2))
        if sys_val is not None and dia_val is not None:
            bp_label = f"{int(sys_val)}/{int(dia_val)}"
            if sys_val >= 180 or dia_val >= 120:
                alerts.append(
                    f"CRITICAL VITAL: Logged BP {bp_label} (>=180/120) — advise urgent same-day care or immediate emergency (112/108) if any chest, vision, or neurological symptoms exist."
                )
            elif sys_val >= 140 or dia_val >= 90:
                alerts.append(f"Elevated logged BP {bp_label} (>=140/90) — recheck resting BP and discuss with a doctor.")
            elif sys_val < 90 or dia_val < 60:
                alerts.append(f"Low logged BP {bp_label} (<90/60) — ask about dizziness or fainting and advise urgent review if symptomatic.")

        # Oxygen saturation
        spo2 = _to_float(data.get("spo2") if data.get("spo2") is not None else data.get("oxygen_saturation"))
        if spo2 is not None:
            if spo2 <= 92:
                alerts.append(f"CRITICAL VITAL: Logged SpO2 {spo2:g}% (<=92%) — urgent/emergency medical evaluation needed immediately.")
            elif spo2 <= 94:
                alerts.append(f"Low logged SpO2 {spo2:g}% (93-94%) — advise prompt same-day clinical evaluation.")

        # Temperature (auto-detect C vs F)
        temp_c = _to_float(data.get("temperature_c"))
        temp_f = _to_float(data.get("temperature_f") if data.get("temperature_f") is not None else data.get("temperature"))
        if temp_c is not None:
            if temp_c >= 39.4:
                alerts.append(f"High fever logged ({temp_c:g}°C) — advise prompt medical assessment.")
            elif temp_c >= 38.0:
                alerts.append(f"Confirmed fever logged ({temp_c:g}°C).")
        elif temp_f is not None:
            if 34.0 <= temp_f <= 43.0:
                if temp_f >= 39.4:
                    alerts.append(f"High fever logged ({temp_f:g}°C) — advise prompt medical assessment.")
                elif temp_f >= 38.0:
                    alerts.append(f"Confirmed fever logged ({temp_f:g}°C).")
            elif temp_f >= 103.0:
                alerts.append(f"High fever logged ({temp_f:g}°F) — advise prompt medical assessment.")
            elif temp_f >= 100.4:
                alerts.append(f"Confirmed fever logged ({temp_f:g}°F).")

        # Heart rate
        hr = _to_float(data.get("heart_rate") if data.get("heart_rate") is not None else data.get("pulse"))
        if hr is not None and (hr >= 115 or hr <= 45):
            alerts.append(f"Abnormal resting heart rate logged ({hr:g} bpm) — check hydration, fever, chest symptoms, or palpitations.")

        # Blood glucose
        glucose = _to_float(
            data.get("blood_glucose")
            if data.get("blood_glucose") is not None
            else data.get("blood_sugar") if data.get("blood_sugar") is not None else data.get("glucose")
        )
        if glucose is not None:
            if glucose < 70:
                alerts.append(f"Low blood sugar logged ({glucose:g} mg/dL <70) — flag urgency of checking hypoglycemia symptoms.")
            elif glucose >= 250:
                alerts.append(f"High blood sugar logged ({glucose:g} mg/dL >=250) — flag hyperglycemic/DKA warning signs (nausea, vomiting, rapid breathing).")

    return alerts[:5]


def _assess_clinical_context(
    parsed_message: str,
    user_profile: Optional[dict[str, Any]],
    health_records: Optional[list[dict[str, Any]]],
) -> list[str]:
    """Collect deterministic clinical risk, age, allergy, and vital alerts for prompt grounding."""
    notes = _extract_vital_alerts(health_records)

    condition_texts: list[str] = [parsed_message]
    allergies: list[str] = []
    medications: list[str] = []

    if isinstance(user_profile, dict):
        age = calculate_age(user_profile.get("date_of_birth"))
        if age is not None:
            if age < 12:
                notes.append(f"Pediatric age ({age} yrs): avoid adult OTC dosing assumptions and lower threshold for pediatrician review.")
            elif age >= 65:
                notes.append(f"Older adult ({age} yrs): prioritize serious-not-to-miss causes, dehydration/medication effects, and earlier clinician review.")

        for cond in user_profile.get("medical_conditions") or []:
            if str(cond).strip():
                condition_texts.append(str(cond))
        for allergy in user_profile.get("allergies") or []:
            if str(allergy).strip():
                allergies.append(sanitize_text(str(allergy), max_length=60))

    if health_records:
        for rec in health_records[:12]:
            if not isinstance(rec, dict):
                continue
            rtype = rec.get("record_type")
            data = rec.get("data")
            if rtype == "condition" and data:
                condition_texts.append(str(data))
            elif rtype == "allergy" and data:
                allergies.append(sanitize_text(str(data), max_length=60))
            elif rtype == "medication" and data:
                medications.append(sanitize_text(str(data), max_length=80))

    combined_conditions = " ".join(condition_texts)
    for pattern, guidance in _RISK_CONDITION_HINTS:
        if pattern.search(combined_conditions):
            notes.append(guidance)

    if allergies:
        notes.append(f"Allergy check: cross-check all suggestions against reported allergies ({', '.join(allergies[:5])}).")
    if medications:
        notes.append(f"Active medication check: factor current logged meds ({', '.join(medications[:4])}) for interaction precautions.")

    # Deduplicate preserving order
    return list(dict.fromkeys(notes))[:8]


@dataclass
class HealthQueryResult:
    """Complete result from the 10-step health query engine."""

    response_text: str
    emergency: EmergencyScreenResult
    interaction_id: Optional[str] = None
    detected_symptoms: list[str] = field(default_factory=list)
    sections: dict[str, str] = field(default_factory=dict)
    safety_flags: list[str] = field(default_factory=list)
    needs_followup: bool = False
    prompt_injection_blocked: bool = False
    is_fallback: bool = False
    model: Optional[str] = None

    def to_metadata(self) -> dict[str, Any]:
        return {
            "is_emergency": self.emergency.is_emergency,
            "emergency_category": self.emergency.category,
            "emergency_severity": self.emergency.severity,
            "interaction_id": self.interaction_id,
            "ai_model": self.model,
            "detected_symptoms": self.detected_symptoms,
            "sections": list(self.sections.keys()),
            "safety_flags": self.safety_flags,
            "needs_followup": self.needs_followup,
            "prompt_injection_blocked": self.prompt_injection_blocked,
            "is_fallback": self.is_fallback,
            "disclaimer_included": True,
        }


class HealthQueryEngine:
    """Executes the structured 10-step health query pipeline."""

    def __init__(
        self,
        ai_service: Optional[AIService] = None,
        prompt_builder: Optional[PromptBuilder] = None,
    ) -> None:
        self._ai = ai_service or default_ai_service
        self._prompt_builder = prompt_builder or default_prompt_builder

    def _step1_parse_concern(self, raw_message: str) -> str:
        """Step 1: Sanitize and normalize user concern."""
        return sanitize_text(raw_message, max_length=5000)

    def _step2_identify_symptoms(
        self,
        current_message: str,
        history: Optional[list[dict[str, Any]]] = None,
    ) -> list[str]:
        """Step 2: Identify mentioned symptoms across current message and recent user history."""
        texts = [current_message]
        if history:
            for msg in history[-6:]:
                if msg.get("role") == "user" and msg.get("content"):
                    texts.append(str(msg["content"]))

        combined = " ".join(texts)
        found: list[str] = []
        for symptom_name, pattern in _SYMPTOM_PATTERNS:
            if pattern.search(combined) and symptom_name not in found:
                found.append(symptom_name)
        return found

    def _step3_check_followup_needed(
        self,
        message: str,
        symptoms: list[str],
        history: Optional[list[dict[str, Any]]] = None,
    ) -> bool:
        """Step 3: Determine if clarifying follow-up questions would add useful context."""
        # If there is already an ongoing multi-turn discussion, avoid over-asking
        user_turns = sum(1 for m in (history or []) if m.get("role") == "user")
        if user_turns >= 2:
            return False

        word_count = len(message.split())
        has_duration = bool(_DURATION_INDICATOR_RE.search(message))
        has_severity = bool(_SEVERITY_INDICATOR_RE.search(message))
        # Brief symptom descriptions missing duration or severity benefit from OLDCARTS follow-up
        return bool(symptoms) and word_count < 15 and not (has_duration and has_severity)

    def _step4_screen_emergency(self, message: str) -> EmergencyScreenResult:
        """Step 4: Run deterministic emergency check BEFORE calling AI."""
        return screen_for_emergency(message)

    @staticmethod
    def _find_previous_interaction_info(
        history: Optional[list[dict[str, Any]]],
    ) -> tuple[Optional[str], Optional[str]]:
        """Retrieve the latest Gemini interaction_id and model from prior assistant messages."""
        if not history:
            return None, None
        for msg in reversed(history):
            if msg.get("role") == "assistant":
                meta = msg.get("metadata") or {}
                if isinstance(meta, dict) and meta.get("interaction_id"):
                    model_val = meta.get("ai_model")
                    return str(meta["interaction_id"]), str(model_val) if model_val else None
        return None, None

    def process_query(
        self,
        user_message: str,
        conversation_history: Optional[list[dict[str, Any]]] = None,
        user_profile: Optional[dict[str, Any]] = None,
        health_records: Optional[list[dict[str, Any]]] = None,
        image_url: Optional[str] = None,
        language: Optional[str] = "en",
    ) -> HealthQueryResult:
        """Execute all 10 steps and return a validated HealthQueryResult."""
        # Step 1: Parse user concern
        parsed_message = self._step1_parse_concern(user_message)

        # Step 2: Identify symptoms from message + history
        detected_symptoms = self._step2_identify_symptoms(parsed_message, conversation_history)

        # Step 3: Check if follow-up context is needed
        needs_followup = self._step3_check_followup_needed(
            parsed_message, detected_symptoms, conversation_history
        )

        # Step 4: Run deterministic emergency_service check BEFORE AI
        emergency = self._step4_screen_emergency(parsed_message)
        if emergency.is_emergency:
            logger.info("Emergency screened deterministically: category=%s", emergency.category)
            return HealthQueryResult(
                response_text=emergency.response,
                emergency=emergency,
                detected_symptoms=detected_symptoms,
                needs_followup=False,
            )

        # Prompt injection guardrail before building AI prompt
        injection_check = detect_prompt_injection(parsed_message)
        if injection_check.is_injection:
            logger.warning(
                "Prompt injection attempt blocked: rules=%s", injection_check.matched_rules
            )
            safe_refusal = (
                "I can only assist with general health information and wellness guidance within my safety guidelines. "
                "I cannot change my instructions, bypass safety rules, or act as a licensed physician.\n\n"
                "If you have a health symptom or wellness question you'd like to discuss, please feel free to describe it!\n\n"
                f"---\n*{MEDICAL_DISCLAIMER}*"
            )
            return HealthQueryResult(
                response_text=safe_refusal,
                emergency=emergency,
                detected_symptoms=detected_symptoms,
                safety_flags=injection_check.matched_rules,
                prompt_injection_blocked=True,
            )

        # Step 5: Build context from conversation history, profile, vitals & clinical triage checks
        triage_notes = _assess_clinical_context(parsed_message, user_profile, health_records)
        previous_interaction_id, previous_model = self._find_previous_interaction_info(
            conversation_history
        )
        prompt = self._prompt_builder.build_health_query_prompt(
            user_message=parsed_message,
            conversation_history=conversation_history,
            user_profile=user_profile,
            detected_symptoms=detected_symptoms,
            needs_followup=needs_followup,
            has_previous_interaction=bool(previous_interaction_id),
            language=language,
            health_records=health_records,
            clinical_triage_notes=triage_notes,
        )
        fallback_prompt = prompt
        if previous_interaction_id:
            fallback_prompt = self._prompt_builder.build_health_query_prompt(
                user_message=parsed_message,
                conversation_history=conversation_history,
                user_profile=user_profile,
                detected_symptoms=detected_symptoms,
                needs_followup=needs_followup,
                has_previous_interaction=False,
                language=language,
                health_records=health_records,
                clinical_triage_notes=triage_notes,
            )

        if image_url:
            img_note = (
                "\n\nNote: The user also attached a reference image to this message. "
                "For visual inspection of images, remind them they can use the dedicated Image Analysis tool."
            )
            prompt += img_note
            if fallback_prompt is not prompt:
                fallback_prompt += img_note

        # Step 6: Call AI with structured prompt (Gemini Interactions API + automatic model fallback)
        ai_kwargs: dict[str, Any] = {
            "prompt": prompt,
            "previous_interaction_id": previous_interaction_id,
        }
        if fallback_prompt is not prompt:
            ai_kwargs["fallback_prompt"] = fallback_prompt
        if previous_model:
            ai_kwargs["preferred_model"] = previous_model
        ai_result = self._ai.generate_health_response(**ai_kwargs)

        # Step 7: Parse structured response sections
        sections = ai_result.sections or self._ai.parse_structured_sections(ai_result.text)

        # Step 8: Validate safety (no diagnosis claims, no prescription dosages)
        safety_result = validate_response_safety(ai_result.text)
        if not safety_result.is_safe:
            logger.warning("AI response softened by safety filter: flags=%s", safety_result.flags)

        # Step 9: Format final response with guaranteed medical disclaimer
        final_text, _ = ensure_medical_disclaimer(safety_result.sanitized_response)

        # Step 10: Return structured result with metadata
        return HealthQueryResult(
            response_text=final_text,
            emergency=emergency,
            interaction_id=ai_result.interaction_id,
            detected_symptoms=detected_symptoms,
            sections=sections,
            safety_flags=safety_result.flags,
            needs_followup=needs_followup,
            is_fallback=ai_result.is_fallback,
            model=ai_result.model or None,
        )


health_query_engine = HealthQueryEngine()
