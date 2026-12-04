"""Contextual prompt builder for health queries, image analysis, and summaries."""

from datetime import date, datetime
from typing import Any, Optional

from app.utils.sanitizers import sanitize_text

SUPPORTED_LANGUAGES: dict[str, str] = {
    "en": "English",
    "hi": "Hindi (हिन्दी)",
    "ta": "Tamil (தமிழ்)",
    "te": "Telugu (తెలుగు)",
    "kn": "Kannada (ಕನ್ನಡ)",
    "ml": "Malayalam (മലയാളം)",
    "mr": "Marathi (मराठी)",
    "bn": "Bengali (বাংলা)",
    "gu": "Gujarati (ગુજરાતી)",
    "es": "Spanish (Español)",
    "fr": "French (Français)",
    "de": "German (Deutsch)",
    "ar": "Arabic (العربية)",
}


def build_language_instruction(language: Optional[str]) -> str:
    """Generate explicit language instructions for the AI model."""
    if not language:
        return ""
    code = language.strip().lower()
    if code in ("en", "english"):
        return ""
    lang_name = SUPPORTED_LANGUAGES.get(code, language)
    return (
        f"\n\nCRITICAL LANGUAGE INSTRUCTION:\n"
        f"You MUST respond entirely in {lang_name}. "
        f"Provide empathetic, natural, and medically accurate guidance in {lang_name}. "
        f"If medical terminology is technical, explain it simply in {lang_name} "
        f"(you may include the standard English medical term in parentheses for clinical clarity). "
        f"Include a clear medical disclaimer translated into {lang_name} at the end."
    )

HEALTH_QUERY_TEMPLATE = """{profile_block}{records_block}{triage_block}{history_block}{context_notes}
User's current health question:
\"\"\"{user_message}\"\"\"

Act with careful, evidence-based clinical reasoning calibrated to the user's age, known conditions, allergies, medications, and logged vitals above:
1. First confirm clearly that you understand their concern (and ask 1-2 targeted OLDCARTS clarifying questions such as onset, severity 1-10, location, or associated symptoms if critical context is missing).
2. Keep the entire reply crisp and scannable (~170-240 words total) under ONLY these exact headings: Understanding Your Concern, Why This Happened, Possible Causes, What Happens If Neglected, Solution & Next Steps, and Terms, Conditions & Medical Disclaimer.
3. Under Possible Causes, briefly distinguish **Most Likely Causes** from **Serious Causes Not to Miss**, and note what vital sign, exam, or test a clinician checks to confirm (never claim 100% certainty over chat).
4. Under Solution & Next Steps, give safe supportive care screened for allergies/conditions, state a clear urgency timeframe (emergency 112/108 vs same-day urgent vs 24-48h doctor visit), and never prescribe medications or dosages."""

FOLLOWUP_QUERY_TEMPLATE = """{profile_block}{records_block}{triage_block}{history_block}{context_notes}
The user shared a brief or general concern:
\"\"\"{user_message}\"\"\"

Act with careful, evidence-based clinical reasoning calibrated to any known age, conditions, allergies, medications, and logged vitals above:
1. Under Understanding Your Concern, warmly confirm their request AND ask 1-2 high-yield OLDCARTS clinical clarifying questions (e.g., exact duration, pain severity 1-10, fever/associated symptoms) needed to narrow possibilities safely.
2. Keep the entire reply concise (~170-240 words total) covering Why This Happened, Possible Causes (Most Likely vs. Serious Not to Miss + typical doctor check/test), What Happens If Neglected, Solution & Next Steps (with clear care timeframe), and Terms, Conditions & Medical Disclaimer."""

IMAGE_ANALYSIS_TEMPLATE = """{profile_block}The user uploaded a health-related image and asked:
\"\"\"{question}\"\"\"

Provide educational, non-diagnostic observations about the image following these strict rules:
1. NEVER claim to diagnose cancer, melanoma, fractures, infections, or any medical condition from a photo.
2. If the image is blurry, dark, low-resolution, or unclear, state that honestly and explain how better lighting/focus helps — still advise professional in-person evaluation.
3. Describe general visual characteristics cautiously using uncertainty language ("appears", "could potentially", "may").
4. Provide safe general next steps, precautions, when to see a doctor, and emergency warning signs.
5. Remind the user that visual inspection via photo cannot replace an in-person clinical exam."""

HEALTH_SUMMARY_TEMPLATE = """{profile_block}Below is a structured overview of the user's recent logged health records:

{records_block}

Please provide a clear, encouraging, educational Health Information Summary organized into:
- Overview of Recent Entries
- Notable Patterns or Observations (using cautious language: "may", "appears")
- General Wellness & Tracking Tips
- Questions to Consider Discussing with a Doctor
- When to Seek Medical Attention

Do NOT diagnose any condition or prescribe any treatment. Include a clear medical disclaimer."""


def _calculate_age(dob_value: Any) -> Optional[int]:
    """Compute age in years from a date or ISO date string."""
    if not dob_value:
        return None
    dob: Optional[date] = None
    if isinstance(dob_value, datetime):
        dob = dob_value.date()
    elif isinstance(dob_value, date):
        dob = dob_value
    elif isinstance(dob_value, str):
        try:
            dob = date.fromisoformat(dob_value[:10])
        except ValueError:
            return None
    if dob is None:
        return None
    today = date.today()
    age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
    return age if 0 <= age <= 130 else None


calculate_age = _calculate_age


def _format_health_records_lines(
    records: Optional[list[dict[str, Any]]],
    max_records: int,
) -> list[str]:
    """Serialize sanitized recent health records into compact clinical lines."""
    if not records:
        return []
    lines: list[str] = []
    for rec in records[:max_records]:
        if not isinstance(rec, dict):
            continue
        rec_type = sanitize_text(str(rec.get("record_type", "note")), max_length=40)
        recorded_at = str(rec.get("recorded_at", ""))[:19]
        data = rec.get("data") or {}
        if isinstance(data, dict):
            pairs = [
                f"{sanitize_text(str(k), max_length=40)}: {sanitize_text(str(v), max_length=120)}"
                for k, v in list(data.items())[:10]
                if v is not None and str(v).strip()
            ]
            data_str = "; ".join(pairs)
        else:
            data_str = sanitize_text(str(data), max_length=200)
        if data_str:
            lines.append(f"- [{recorded_at}] ({rec_type}) {data_str}")
    return lines


class PromptBuilder:
    """Builds sanitized, context-aware prompts for different health AI workflows."""

    def build_profile_context(self, user_profile: Optional[dict[str, Any]]) -> str:
        """Build a concise, sanitized profile context block (age, conditions, allergies)."""
        if not user_profile or not isinstance(user_profile, dict):
            return ""

        parts: list[str] = []
        age = _calculate_age(user_profile.get("date_of_birth"))
        if age is not None:
            parts.append(f"Age: {age}")

        gender = user_profile.get("gender")
        if gender and gender != "prefer_not_to_say":
            parts.append(f"Gender: {sanitize_text(str(gender), max_length=40)}")

        conditions = user_profile.get("medical_conditions") or []
        if isinstance(conditions, list) and conditions:
            clean_conditions = [
                sanitize_text(str(c), max_length=80) for c in conditions[:15] if str(c).strip()
            ]
            if clean_conditions:
                parts.append(f"Known conditions: {', '.join(clean_conditions)}")

        allergies = user_profile.get("allergies") or []
        if isinstance(allergies, list) and allergies:
            clean_allergies = [
                sanitize_text(str(a), max_length=80) for a in allergies[:15] if str(a).strip()
            ]
            if clean_allergies:
                parts.append(f"Known allergies: {', '.join(clean_allergies)}")

        if not parts:
            return ""

        return "User background context (self-reported):\n- " + "\n- ".join(parts) + "\n\n"

    def build_records_context(
        self,
        health_records: Optional[list[dict[str, Any]]],
        max_records: int = 8,
    ) -> str:
        """Build a bounded clinical summary of recent logged vitals, medications, and symptoms."""
        lines = _format_health_records_lines(health_records, max_records=max_records)
        if not lines:
            return ""
        return (
            "Recent logged vitals, medications & health records:\n"
            + "\n".join(lines)
            + "\n\n"
        )

    def build_triage_context(self, triage_notes: Optional[list[str]]) -> str:
        """Format deterministic clinical risk and vital-threshold alerts for AI guidance."""
        if not triage_notes:
            return ""
        clean_notes = [
            sanitize_text(str(note), max_length=240)
            for note in triage_notes[:10]
            if str(note).strip()
        ]
        if not clean_notes:
            return ""
        return (
            "Clinical risk & triage notes (must be considered carefully):\n- "
            + "\n- ".join(clean_notes)
            + "\n\n"
        )

    def build_history_context(
        self,
        history: Optional[list[dict[str, Any]]],
        max_messages: int = 8,
    ) -> str:
        """Format recent conversation messages into a bounded context snippet."""
        if not history:
            return ""

        recent = history[-max_messages:]
        lines: list[str] = []
        for msg in recent:
            role = str(msg.get("role", "user")).lower()
            if role not in ("user", "assistant"):
                continue
            label = "User" if role == "user" else "Assistant"
            content = sanitize_text(str(msg.get("content", "")), max_length=600)
            if content:
                lines.append(f"{label}: {content}")

        if not lines:
            return ""

        return "Recent conversation context:\n" + "\n".join(lines) + "\n\n"

    def build_health_query_prompt(
        self,
        user_message: str,
        conversation_history: Optional[list[dict[str, Any]]] = None,
        user_profile: Optional[dict[str, Any]] = None,
        detected_symptoms: Optional[list[str]] = None,
        needs_followup: bool = False,
        has_previous_interaction: bool = False,
        language: Optional[str] = "en",
        health_records: Optional[list[dict[str, Any]]] = None,
        clinical_triage_notes: Optional[list[str]] = None,
    ) -> str:
        """Build the prompt for a health chat turn."""
        clean_message = sanitize_text(user_message, max_length=4000)
        profile_block = self.build_profile_context(user_profile)
        records_block = self.build_records_context(health_records)
        triage_block = self.build_triage_context(clinical_triage_notes)
        # When continuing an Interactions API thread via previous_interaction_id,
        # keep history minimal to avoid redundant token usage.
        history_block = (
            ""
            if has_previous_interaction
            else self.build_history_context(conversation_history)
        )

        context_notes = ""
        if detected_symptoms:
            clean_symptoms = [sanitize_text(s, max_length=60) for s in detected_symptoms[:12]]
            context_notes = f"Symptoms mentioned so far: {', '.join(clean_symptoms)}\n\n"

        lang_instruction = build_language_instruction(language)
        if lang_instruction:
            context_notes += lang_instruction + "\n\n"

        template = FOLLOWUP_QUERY_TEMPLATE if needs_followup else HEALTH_QUERY_TEMPLATE
        return template.format(
            profile_block=profile_block,
            records_block=records_block,
            triage_block=triage_block,
            history_block=history_block,
            context_notes=context_notes,
            user_message=clean_message,
        )

    def build_image_analysis_prompt(
        self,
        question: str,
        user_profile: Optional[dict[str, Any]] = None,
    ) -> str:
        """Build the prompt for multimodal health image analysis."""
        clean_question = sanitize_text(question, max_length=1500)
        profile_block = self.build_profile_context(user_profile)
        return IMAGE_ANALYSIS_TEMPLATE.format(
            profile_block=profile_block,
            question=clean_question,
        )

    def build_health_summary_prompt(
        self,
        records: list[dict[str, Any]],
        user_profile: Optional[dict[str, Any]] = None,
    ) -> str:
        """Build the prompt for summarizing recent user health records."""
        profile_block = self.build_profile_context(user_profile)
        lines = _format_health_records_lines(records, max_records=30)
        records_block = "\n".join(lines) if lines else "No recent records available."
        return HEALTH_SUMMARY_TEMPLATE.format(
            profile_block=profile_block,
            records_block=records_block,
        )


prompt_builder = PromptBuilder()
