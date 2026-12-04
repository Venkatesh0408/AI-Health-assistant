"""Resilience tests: user-scoped RLS client fallback, CORS on 500 errors, auto-title, and error mapping."""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app.main import app
from app.middleware.auth import reset_request_access_token, set_request_access_token
from app.services.ai_service import AIResponse
from app.services.supabase_service import (
    SupabaseService,
    SupabaseServiceError,
    _map_supabase_exception,
)
from tests.conftest import TEST_USER_ID


class TestSupabaseUserScoping:
    def test_get_db_client_uses_user_jwt_when_service_role_missing(self, monkeypatch) -> None:
        monkeypatch.setattr("app.config.settings.SUPABASE_URL", "https://example.supabase.co")
        monkeypatch.setattr("app.config.settings.SUPABASE_ANON_KEY", "anon-key-test")
        monkeypatch.setattr("app.config.settings.SUPABASE_SERVICE_ROLE_KEY", "")

        svc = SupabaseService()
        token_ctx = set_request_access_token("user-jwt-abc")
        try:
            with patch("app.services.supabase_service.create_client") as mock_create:
                mock_create.return_value = MagicMock()
                svc._get_db_client()
                mock_create.assert_called_once()
                opts = mock_create.call_args.kwargs["options"]
                assert opts.headers["Authorization"] == "Bearer user-jwt-abc"
        finally:
            reset_request_access_token(token_ctx)

    def test_map_supabase_rls_and_auth_errors(self) -> None:
        rls_err = APIError({"code": "42501", "message": "new row violates row-level security policy"})
        mapped_rls = _map_supabase_exception(rls_err, "create_conversation")
        assert isinstance(mapped_rls, SupabaseServiceError)
        assert mapped_rls.status_code == 403

        jwt_err = APIError({"code": "PGRST301", "message": "JWT expired"})
        mapped_jwt = _map_supabase_exception(jwt_err, "get_conversation")
        assert mapped_jwt.status_code == 401

        dup_err = APIError({"code": "23505", "message": "duplicate key value"})
        mapped_dup = _map_supabase_exception(dup_err, "ensure_user_profile")
        assert mapped_dup.status_code == 409


class TestCorsAndUnhandledErrorShield:
    def test_cors_header_present_even_on_unhandled_500(self) -> None:
        app.dependency_overrides.clear()
        with TestClient(app, raise_server_exceptions=False) as tc:
            with patch(
                "app.services.voice_service.voice_service.get_status",
                side_effect=RuntimeError("unexpected boom"),
            ):
                resp = tc.get(
                    "/api/voice/status",
                    headers={"Origin": "https://ai-health-assistant-iota.vercel.app"},
                )
        assert resp.status_code == 500
        assert resp.headers.get("access-control-allow-origin") == "https://ai-health-assistant-iota.vercel.app"
        assert "status_code" in resp.json()


class TestChatAutoTitleForFrontendDefault:
    def test_auto_titles_new_health_consultation(self, authed_client: TestClient) -> None:
        now = datetime.now(timezone.utc).isoformat()
        conv_row = {
            "id": "33333333-3333-3333-3333-333333333333",
            "user_id": TEST_USER_ID,
            "title": "New Health Consultation",
            "status": "active",
            "created_at": now,
            "updated_at": now,
        }
        fake_ai = AIResponse(
            text="### Understanding Your Concern\nRest and hydrate.\n\n---\n*This is not a medical diagnosis.*",
            interaction_id="inter_1",
        )
        engine = __import__(
            "app.services.health_query_engine", fromlist=["health_query_engine"]
        ).health_query_engine

        def fake_add(user_id, conversation_id, role, content, metadata=None, image_url=None):
            return {
                "id": f"m-{role}",
                "conversation_id": conversation_id,
                "role": role,
                "content": content,
                "metadata": metadata or {},
                "image_url": image_url,
                "created_at": now,
            }

        with (
            patch("app.routers.chat.supabase_service.get_conversation", return_value=conv_row),
            patch("app.routers.chat.supabase_service.get_conversation_messages", return_value=[]),
            patch("app.routers.chat.supabase_service.get_user_profile", return_value=None),
            patch("app.routers.chat.supabase_service.add_message", side_effect=fake_add),
            patch("app.routers.chat.supabase_service.update_conversation_timestamp") as mock_title,
            patch.object(engine._ai, "generate_health_response", return_value=fake_ai),
        ):
            resp = authed_client.post(
                f"/api/chat/conversations/{conv_row['id']}/messages",
                json={"content": "Persistent sore throat since yesterday"},
            )

        assert resp.status_code == 201
        assert resp.json()["conversation_title"] == "Persistent sore throat since yesterday"
        mock_title.assert_called()


class TestAIModelCascade:
    def test_falls_back_to_next_model_when_primary_raises(self) -> None:
        from types import SimpleNamespace
        from app.services.ai_service import AIService

        svc = AIService(api_key="fake-key", model="gemini-4-hydrogen")
        fake_client = MagicMock()

        def side_effect(**kwargs):
            if kwargs["model"] == "gemini-4-hydrogen":
                raise RuntimeError("429 Rate limit exceeded")
            return SimpleNamespace(
                id="inter_fallback_1",
                output_text="### Understanding Your Concern\nRest well.\n\n---\n*Not a medical diagnosis.*",
            )

        fake_client.interactions.create.side_effect = side_effect
        svc._client = fake_client

        res = svc.generate_health_response("I have a mild cough")
        assert res.is_fallback is False
        assert res.model == "gemini-3.5-flash-lite"
        assert res.interaction_id == "inter_fallback_1"
        assert fake_client.interactions.create.call_count == 2


class TestConciseStructuredAIFormat:
    def test_default_model_uses_fast_flash_lite_and_token_budget(self, monkeypatch) -> None:
        from types import SimpleNamespace
        from app.config import settings
        from app.services.ai_service import AIService

        monkeypatch.setattr(settings, "GEMINI_MODEL", "gemini-3.5-flash-lite")
        svc = AIService(api_key="fake-key")
        assert svc.model == "gemini-3.5-flash-lite"

        fake_client = MagicMock()
        fake_client.interactions.create.return_value = SimpleNamespace(
            id="inter_fast_1",
            output_text=(
                "### Understanding Your Concern\nYou asked about a mild cough.\n\n"
                "### Why This Happened\nAirway irritation may trigger a cough reflex.\n\n"
                "### Possible Causes\n- Viral cold\n- Dry air\n\n"
                "### What Happens If Neglected\n- Could worsen; call 112/108 for trouble breathing.\n\n"
                "### Solution & Next Steps\n- Stay hydrated and rest; see a doctor if persistent.\n\n"
                "### Terms, Conditions & Medical Disclaimer\n"
                "Informational use under AI Health Monitor Terms & Conditions — not a medical diagnosis."
            ),
        )
        svc._client = fake_client

        res = svc.generate_health_response("I have a mild cough")
        assert res.is_fallback is False
        assert res.model == "gemini-3.5-flash-lite"
        call_kwargs = fake_client.interactions.create.call_args.kwargs
        assert call_kwargs["generation_config"]["max_output_tokens"] == 850
        assert call_kwargs["generation_config"]["temperature"] == 0.2
        for heading in (
            "Understanding Your Concern",
            "Why This Happened",
            "Possible Causes",
            "What Happens If Neglected",
            "Solution & Next Steps",
            "Terms, Conditions & Medical Disclaimer",
        ):
            assert heading in res.sections

    def test_system_prompt_requires_concise_six_part_structure(self) -> None:
        from app.services.ai_service import HEALTH_ASSISTANT_SYSTEM_PROMPT

        for required in (
            "Understanding Your Concern",
            "Why This Happened",
            "Possible Causes",
            "What Happens If Neglected",
            "Solution & Next Steps",
            "Terms, Conditions & Medical Disclaimer",
            "Terms & Conditions",
            "Most Likely",
            "Serious Causes Not to Miss",
            "100% diagnostic certainty",
        ):
            assert required in HEALTH_ASSISTANT_SYSTEM_PROMPT


class TestClinicalTriageAndVitals:
    def test_process_query_injects_vitals_allergies_and_comorbidity_triage(self) -> None:
        from app.services.health_query_engine import HealthQueryEngine

        fake_ai = MagicMock()
        fake_ai.generate_health_response.return_value = AIResponse(
            text="### Understanding Your Concern\nNoted.\n\n### Terms, Conditions & Medical Disclaimer\nNot a medical diagnosis.",
            interaction_id="inter_triage_1",
            model="gemini-3.5-flash-lite",
        )
        fake_ai.parse_structured_sections.return_value = {}
        engine = HealthQueryEngine(ai_service=fake_ai)

        profile = {
            "date_of_birth": "1957-05-01",
            "gender": "female",
            "medical_conditions": ["Type 2 diabetes"],
            "allergies": ["Penicillin"],
        }
        records = [
            {
                "record_type": "vital_signs",
                "recorded_at": "2026-12-04T09:00:00Z",
                "data": {"blood_pressure": "184/116", "spo2": 91, "temperature_f": 102.2},
            },
            {
                "record_type": "medication",
                "recorded_at": "2026-12-04T08:00:00Z",
                "data": {"name": "Metformin"},
            },
        ]

        res = engine.process_query(
            user_message="I have right flank pain and burning urination since yesterday.",
            user_profile=profile,
            health_records=records,
        )

        assert "flank pain" in res.detected_symptoms
        assert "burning urination" in res.detected_symptoms
        sent_prompt = fake_ai.generate_health_response.call_args.kwargs["prompt"]
        assert "184/116" in sent_prompt
        assert "SpO2 91%" in sent_prompt
        assert "102.2°F" in sent_prompt
        assert "Older adult" in sent_prompt
        assert "Comorbidity risk (diabetes)" in sent_prompt
        assert "Penicillin" in sent_prompt
        assert "Metformin" in sent_prompt

    def test_chat_endpoint_passes_records_and_survives_record_lookup_failure(
        self, authed_client: TestClient
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        conv_row = {
            "id": "44444444-4444-4444-4444-444444444444",
            "user_id": TEST_USER_ID,
            "title": "New Health Consultation",
            "status": "active",
            "created_at": now,
            "updated_at": now,
        }
        fake_ai = AIResponse(
            text="### Understanding Your Concern\nRest.\n\n### Terms, Conditions & Medical Disclaimer\nNot a medical diagnosis.",
            interaction_id="inter_rec_1",
        )
        engine = __import__(
            "app.services.health_query_engine", fromlist=["health_query_engine"]
        ).health_query_engine

        def fake_add(user_id, conversation_id, role, content, metadata=None, image_url=None):
            return {
                "id": f"m-{role}",
                "conversation_id": conversation_id,
                "role": role,
                "content": content,
                "metadata": metadata or {},
                "image_url": image_url,
                "created_at": now,
            }

        # Verify resilient fallback when list_health_records raises SupabaseServiceError
        with (
            patch("app.routers.chat.supabase_service.get_conversation", return_value=conv_row),
            patch("app.routers.chat.supabase_service.get_conversation_messages", return_value=[]),
            patch("app.routers.chat.supabase_service.get_user_profile", return_value=None),
            patch(
                "app.routers.chat.supabase_service.list_health_records",
                side_effect=SupabaseServiceError("temp unavailable", status_code=503),
            ),
            patch("app.routers.chat.supabase_service.add_message", side_effect=fake_add),
            patch("app.routers.chat.supabase_service.update_conversation_timestamp"),
            patch.object(engine._ai, "generate_health_response", return_value=fake_ai),
        ):
            resp = authed_client.post(
                f"/api/chat/conversations/{conv_row['id']}/messages",
                json={"content": "Mild acid reflux after dinner for 1 day."},
            )

        assert resp.status_code == 201
        assert "heartburn" in resp.json()["metadata"]["detected_symptoms"]
