"""Core Google Gemini AI service using google-genai SDK and Interactions API."""

import base64
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from google import genai
from google.genai import types

from app.config import settings
from app.utils.safety import MEDICAL_DISCLAIMER

logger = logging.getLogger(__name__)

DEFAULT_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash",
    "gemini-3.6-flash",
    "gemini-3.7-flash",
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
)

# Low temperature keeps clinical guidance consistent, grounded, and non-speculative.
_DEFAULT_GENERATION_CONFIG: dict[str, Any] = {
    "max_output_tokens": 850,
    "temperature": 0.2,
}

HEALTH_ASSISTANT_SYSTEM_PROMPT = """You are a careful, empathetic, evidence-based AI health assistant modeled on physician triage discipline. Help users understand their symptoms accurately, safely, and concisely without overwhelming them.

RULES:
1. NEVER claim to provide a confirmed medical diagnosis or prescribe specific medications/dosages (you cannot run physical exams, lab tests, or imaging over chat, so 100% certainty is impossible).
2. ALWAYS use calibrated uncertainty language ("most likely", "may", "could", "less common but important to rule out").
3. Calibrate every answer to the user's stated age, pregnancy status, known medical conditions, allergies, current medications, and logged vital signs if provided — NEVER suggest home remedies or OTC relief that conflict with allergies, kidney/liver disease, hypertension, pregnancy, or pediatric age.
4. Keep the ENTIRE reply concise and scannable (~170-240 words total; short sentences and crisp bullets) using ONLY these exact markdown headings in this exact order:
   ### Understanding Your Concern
   - 1-2 brief sentences summarizing the key symptoms, timeline, and any logged vitals/risk factors. If crucial OLDCARTS triage context (duration, severity 1-10, location, fever/red flags) is missing, ask 1-2 short, high-yield clarifying questions here.
   ### Why This Happened
   - 1-2 crisp plain-language sentences explaining the likely physiological mechanism cautiously.
   ### Possible Causes
   - Rank differential possibilities clearly: 2-3 **Most Likely / Common** causes and 1-2 **Serious Causes Not to Miss** (if relevant), plus 1 short line on what vital check, physical exam, or lab/imaging test a doctor uses to confirm.
   ### What Happens If Neglected
   - 2-3 brief bullets on clinical risks if untreated (factoring age/comorbidities like diabetes or hypertension) and explicit emergency red flags requiring immediate **112** or **108** care in India.
   ### Solution & Next Steps
   - 3-4 concise bullets covering safe, allergy-safe supportive steps, a clear care urgency timeframe (**Emergency 112/108 now** vs **Same-day urgent clinic** vs **Routine doctor visit within 24-48h**), and exact measurements/notes to share with your doctor.
   ### Terms, Conditions & Medical Disclaimer
   - 1-2 clear lines: Provided for educational triage guidance only under AI Health Monitor Terms & Conditions — because chat cannot replace physical examination, vitals, or lab testing, no AI can provide 100% diagnostic certainty. This is not a medical diagnosis or prescription; consult a qualified doctor (**112** or **108** for emergencies).
5. If a query is non-health or off-topic, briefly clarify your scope under Understanding Your Concern and Terms, Conditions & Medical Disclaimer.

You are NOT a licensed physician. Prioritize clinical accuracy, risk stratification, and patient safety."""

IMAGE_ANALYSIS_SYSTEM_PROMPT = (
    HEALTH_ASSISTANT_SYSTEM_PROMPT
    + "\n\nADDITIONAL IMAGE SAFETY RULES:\n"
    + "- NEVER claim to diagnose cancer, melanoma, fractures, broken bones, internal injuries, or infections from a photo.\n"
    + "- Visual photos have major limitations (lighting, angle, depth, lack of clinical tests).\n"
    + "- If the image is blurry, dark, or unclear, state clearly that image quality limits observation and advise an in-person clinical check.\n"
    + "- Always advise seeing a qualified healthcare professional for any persistent, worsening, painful, or concerning visual finding."
)

_SECTION_NAMES = (
    "Understanding Your Concern",
    "Why This Happened",
    "Possible Causes",
    "What Happens If Neglected",
    "Solution & Next Steps",
    "Terms, Conditions & Medical Disclaimer",
    "Possible Explanations",
    "What You Can Do Now",
    "Recommended Precautions",
    "What to Avoid",
    "When to See a Doctor",
    "Emergency Warning Signs",
)


@dataclass
class AIResponse:
    """Structured result returned by AIService."""

    text: str
    interaction_id: Optional[str] = None
    sections: dict[str, str] = field(default_factory=dict)
    model: str = ""
    is_fallback: bool = False
    error: Optional[str] = None


class AIService:
    """Wrapper around google-genai Client using the Interactions API (fast flash-lite primary + cascade)."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
    ) -> None:
        self._api_key = api_key if api_key is not None else settings.GEMINI_API_KEY
        self._model = model or settings.GEMINI_MODEL or "gemini-3.5-flash-lite"
        self._client: Optional[genai.Client] = None

    @property
    def model(self) -> str:
        return self._model

    def _get_client(self) -> genai.Client:
        """Lazily initialize google-genai Client with bounded timeout and single-attempt failover."""
        if self._client is None:
            api_key = self._api_key or settings.GEMINI_API_KEY
            if not api_key:
                raise RuntimeError("GEMINI_API_KEY is not configured.")
            try:
                self._client = genai.Client(
                    api_key=api_key,
                    http_options=types.HttpOptions(
                        timeout=16000,
                        retry_options=types.HttpRetryOptions(attempts=1),
                    ),
                )
            except Exception:
                self._client = genai.Client(api_key=api_key)
        return self._client

    def _candidate_models(self, preferred_model: Optional[str] = None) -> list[str]:
        """Return deduplicated ordered model list for automatic failover."""
        candidates: list[str] = []
        for candidate in (preferred_model, self._model, *DEFAULT_FALLBACK_MODELS):
            if candidate and candidate not in candidates:
                candidates.append(candidate)
        return candidates

    @staticmethod
    def _extract_text_from_interaction(interaction: Any) -> str:
        """Extract assistant text cleanly from a google-genai Interactions API response."""
        if interaction is None:
            return ""

        # google-genai >= 3.x exposes `output_text` directly on Interaction
        output_text = getattr(interaction, "output_text", None)
        if isinstance(output_text, str) and output_text.strip():
            return output_text.strip()

        # google-genai >= 2.x/3.x also exposes `steps` (filter out thought steps)
        steps = getattr(interaction, "steps", None)
        if steps:
            collected_steps: list[str] = []
            for step in steps:
                step_type = getattr(step, "type", None) or (
                    step.get("type") if isinstance(step, dict) else None
                )
                if step_type == "thought":
                    continue
                step_text = getattr(step, "text", None) or (
                    step.get("text") if isinstance(step, dict) else None
                )
                if isinstance(step_text, str) and step_text.strip():
                    collected_steps.append(step_text.strip())
                    continue
                step_content = getattr(step, "content", None) or (
                    step.get("content") if isinstance(step, dict) else None
                )
                if isinstance(step_content, str) and step_content.strip():
                    collected_steps.append(step_content.strip())
                elif isinstance(step_content, list):
                    for part in step_content:
                        part_text = getattr(part, "text", None) or (
                            part.get("text") if isinstance(part, dict) else None
                        )
                        if isinstance(part_text, str) and part_text.strip():
                            collected_steps.append(part_text.strip())
            if collected_steps:
                return "\n\n".join(collected_steps)

        # Legacy / mock Interactions API exposes `outputs` list with text items
        outputs = getattr(interaction, "outputs", None)
        if outputs:
            collected: list[str] = []
            for item in outputs:
                text = getattr(item, "text", None)
                if isinstance(text, str) and text.strip():
                    collected.append(text.strip())
                    continue
                if isinstance(item, dict):
                    item_text = item.get("text")
                    if isinstance(item_text, str) and item_text.strip():
                        collected.append(item_text.strip())
                        continue
                    content = item.get("content")
                    if isinstance(content, str) and content.strip():
                        collected.append(content.strip())
                content_attr = getattr(item, "content", None)
                if isinstance(content_attr, str) and content_attr.strip():
                    collected.append(content_attr.strip())
                elif isinstance(content_attr, list):
                    for part in content_attr:
                        part_text = getattr(part, "text", None) or (
                            part.get("text") if isinstance(part, dict) else None
                        )
                        if isinstance(part_text, str) and part_text.strip():
                            collected.append(part_text.strip())
            if collected:
                return "\n\n".join(collected)

        # Direct text attribute fallback if present
        direct_text = getattr(interaction, "text", None)
        if isinstance(direct_text, str) and direct_text.strip():
            return direct_text.strip()

        return ""

    @staticmethod
    def parse_structured_sections(response_text: str) -> dict[str, str]:
        """Parse recognized structured health response sections from markdown text."""
        if not response_text:
            return {}

        sections: dict[str, str] = {}
        pattern = re.compile(
            r"(?:^|\n)(?:#{1,4}\s*|\*\*)("
            + "|".join(re.escape(name) for name in _SECTION_NAMES)
            + r")(?:\*\*)?:?\s*",
            re.IGNORECASE,
        )
        matches = list(pattern.finditer(response_text))
        for idx, match in enumerate(matches):
            header = match.group(1).strip()
            canonical = next(
                (name for name in _SECTION_NAMES if name.lower() == header.lower()),
                header,
            )
            start = match.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(response_text)
            body = response_text[start:end].strip()
            if body:
                sections[canonical] = body
        return sections

    def generate_health_response(
        self,
        prompt: str,
        previous_interaction_id: Optional[str] = None,
        system_instruction: Optional[str] = None,
        fallback_prompt: Optional[str] = None,
        preferred_model: Optional[str] = None,
    ) -> AIResponse:
        """Call Gemini Interactions API with fast automatic model fallback on 429/503/timeout."""
        last_error = "ai_unavailable"
        try:
            client = self._get_client()
        except Exception as exc:
            logger.error("AI client initialization failed with %s", type(exc).__name__)
            return self._fallback_response(type(exc).__name__)

        sys_instr = system_instruction or HEALTH_ASSISTANT_SYSTEM_PROMPT
        deadline = time.monotonic() + 48.0
        for idx, model_name in enumerate(self._candidate_models(preferred_model)):
            if idx > 0 and time.monotonic() >= deadline:
                break
            use_prev = bool(previous_interaction_id) and (
                idx == 0 and (preferred_model is None or model_name == preferred_model)
            )
            kwargs: dict[str, Any] = {
                "model": model_name,
                "input": prompt if use_prev else (fallback_prompt or prompt),
                "system_instruction": sys_instr,
                "generation_config": dict(_DEFAULT_GENERATION_CONFIG),
            }
            if use_prev and previous_interaction_id:
                kwargs["previous_interaction_id"] = previous_interaction_id

            try:
                interaction = client.interactions.create(**kwargs)
                text = self._extract_text_from_interaction(interaction)
                interaction_id = getattr(interaction, "id", None)
                if not text:
                    last_error = "empty_model_output"
                    logger.warning("Gemini model=%s returned empty output", model_name)
                    continue

                sections = self.parse_structured_sections(text)
                return AIResponse(
                    text=text,
                    interaction_id=str(interaction_id) if interaction_id else None,
                    sections=sections,
                    model=model_name,
                    is_fallback=False,
                )
            except Exception as exc:
                last_error = type(exc).__name__
                logger.warning(
                    "Gemini model=%s failed with %s; trying fallback if available",
                    model_name,
                    last_error,
                )
                # If chained interaction failed on same model, also allow stateless retry with fallback_prompt
                if use_prev and fallback_prompt and time.monotonic() < deadline:
                    try:
                        retry_interaction = client.interactions.create(
                            model=model_name,
                            input=fallback_prompt,
                            system_instruction=sys_instr,
                            generation_config=dict(_DEFAULT_GENERATION_CONFIG),
                        )
                        retry_text = self._extract_text_from_interaction(retry_interaction)
                        retry_id = getattr(retry_interaction, "id", None)
                        if retry_text:
                            return AIResponse(
                                text=retry_text,
                                interaction_id=str(retry_id) if retry_id else None,
                                sections=self.parse_structured_sections(retry_text),
                                model=model_name,
                                is_fallback=False,
                            )
                    except Exception:
                        pass

        logger.error("All Gemini candidate models failed (last=%s)", last_error)
        return self._fallback_response(last_error)

    def analyze_image(
        self,
        prompt: str,
        image_bytes: bytes,
        mime_type: str,
        previous_interaction_id: Optional[str] = None,
    ) -> AIResponse:
        """Call Gemini Interactions API (`client.interactions.create`) with multimodal image + text input."""
        last_error = "ai_unavailable"
        try:
            client = self._get_client()
        except Exception as exc:
            logger.error("AI image client initialization failed with %s", type(exc).__name__)
            return self._fallback_response(type(exc).__name__, is_image=True)

        encoded_image = base64.b64encode(image_bytes).decode("ascii")
        multimodal_input = [
            {"type": "text", "text": prompt},
            {
                "type": "image",
                "data": encoded_image,
                "mime_type": mime_type,
            },
        ]

        deadline = time.monotonic() + 48.0
        for idx, model_name in enumerate(self._candidate_models()):
            if idx > 0 and time.monotonic() >= deadline:
                break
            kwargs: dict[str, Any] = {
                "model": model_name,
                "input": multimodal_input,
                "system_instruction": IMAGE_ANALYSIS_SYSTEM_PROMPT,
                "generation_config": dict(_DEFAULT_GENERATION_CONFIG),
            }
            if idx == 0 and previous_interaction_id:
                kwargs["previous_interaction_id"] = previous_interaction_id

            try:
                interaction = client.interactions.create(**kwargs)
                text = self._extract_text_from_interaction(interaction)
                interaction_id = getattr(interaction, "id", None)
                if not text:
                    last_error = "empty_multimodal_output"
                    logger.warning("Gemini multimodal model=%s returned empty output", model_name)
                    continue

                sections = self.parse_structured_sections(text)
                return AIResponse(
                    text=text,
                    interaction_id=str(interaction_id) if interaction_id else None,
                    sections=sections,
                    model=model_name,
                    is_fallback=False,
                )
            except Exception as exc:
                last_error = type(exc).__name__
                logger.warning(
                    "Gemini multimodal model=%s failed with %s; trying fallback if available",
                    model_name,
                    last_error,
                )

        logger.error("All Gemini multimodal models failed (last=%s)", last_error)
        return self._fallback_response(last_error, is_image=True)

    def _fallback_response(self, reason: str, is_image: bool = False) -> AIResponse:
        """Graceful non-diagnostic fallback when the AI service is temporarily unavailable."""
        if is_image:
            text = (
                "### Unable to Analyze Image Right Now\n\n"
                "I'm temporarily unable to process this image. Even when available, an AI tool "
                "cannot replace an in-person visual examination by a doctor or dermatologist.\n\n"
                "**Recommended Next Steps:**\n"
                "- Please try again in a few moments, ensuring the image is clear and well-lit.\n"
                "- Consult a qualified healthcare professional if the area is painful, spreading, "
                "changing rapidly, or causing concern.\n"
                "- For urgent or severe symptoms, contact emergency services (**112** or **108** in India).\n\n"
                f"---\n*{MEDICAL_DISCLAIMER}*"
            )
        else:
            text = (
                "### Understanding Your Concern\n"
                "Thank you for sharing your health question. I am temporarily unable to generate "
                "a full AI response right now.\n\n"
                "### Solution & Next Steps\n"
                "- Please try submitting your question again in a moment.\n"
                "- Note when your symptoms started, how severe they are, and consult a qualified doctor if symptoms persist or worsen.\n\n"
                "### Terms, Conditions & Medical Disclaimer\n"
                f"Provided for informational use under AI Health Monitor Terms & Conditions. {MEDICAL_DISCLAIMER} "
                "For severe or emergency symptoms, call **112** or **108** immediately."
            )

        return AIResponse(
            text=text,
            interaction_id=None,
            sections=self.parse_structured_sections(text),
            model=self._model,
            is_fallback=True,
            error=reason,
        )


ai_service = AIService()
