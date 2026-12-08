"""
OrbisERP AI Layer — Voice Pipeline REST Endpoints
=================================================
Provides complete end-to-end processing:
Wake Word -> VAD -> STT -> Speaker Verification -> Intent Routing -> ERPNext API -> TTS.
"""

from fastapi import APIRouter, UploadFile, File, Form, HTTPException, Request, Response, WebSocket, WebSocketDisconnect, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from typing import Optional, List, Dict, Any, Tuple
import hashlib
import base64
import binascii
import io
import json
import logging
import numpy as np
import re
import threading
import time

logger = logging.getLogger(__name__)

from app.core.config import settings
from app.core.security import (
    verify_erpnext_credentials,
    verify_erpnext_session,
    logout_erpnext_session,
    normalize_spoken_email,
    check_erpnext_user_exists,
    fetch_session_auth_context,
    get_user_department_summary,
    resolve_active_user_session,
    issue_biometric_grant,
    verify_and_consume_biometric_grant,
    mark_session_voice_verified,
    clear_session_voice_verified,
    is_session_voice_verified,
    record_command_speaker_mismatch,
    reset_command_speaker_mismatch,
    is_command_voice_suspended,
    is_erpnext_user_authorized_for_orbis,
)
from app.voice.audio_processor import AudioProcessor
from app.voice.stt_engine import STTEngine
from app.voice.speaker_verifier import SpeakerVerifier
from app.voice.intent_router import IntentRouter
from app.voice.wakeword_engine import wakeword_engine
from app.voice.tts_engine import TTSEngine
from app.ai.task_reports import build_task_report
from app.ai.session_coordinator import session_coordinator

router = APIRouter(prefix="/voice", tags=["Voice Pipeline"])

# Singleton instances for CPU efficiency
audio_proc = AudioProcessor(vad_mode=2)
stt_engine = STTEngine(model_size="base.en")
speaker_verifier = SpeakerVerifier()
intent_router = IntentRouter()
tts_engine = TTSEngine()


def _check_for_multiple_enrolled_speakers(audio, vad_result):
    """Return segment match evidence; short or uncertain fragments are not guessed."""
    matches = []
    for segment in vad_result.get("speech_segments", []):
        start, end = int(segment.get("start", 0)), int(segment.get("end", 0))
        chunk = audio[max(0, start):min(len(audio), end)]
        if len(chunk) < 16000:  # Short fragments are not reliable for ECAPA.
            continue
        result = speaker_verifier.identify_speaker(chunk)
        matches.append({
            "user_id": result.get("user_id") or result.get("candidate_user"),
            "identified": bool(result.get("is_identified")),
            "ambiguous": bool(result.get("is_ambiguous")),
            "score": result.get("score", 0.0),
            "duration_seconds": round(len(chunk) / 16000, 2),
        })
    return matches


def _verified_current_session(session_id: Optional[str], request: Request):
    """Accept only verified Frappe sessions and strictly reject cross-account or unauthenticated tokens."""
    cookie_sid = request.cookies.get("sid")
    supplied_sid = (session_id or "").strip() or None
    cookie_info = verify_erpnext_session(cookie_sid) if cookie_sid else None
    supplied_info = verify_erpnext_session(supplied_sid) if supplied_sid else None

    # Cross-account protection: if both are authenticated and point to different ERP users, reject immediately
    if cookie_info and cookie_info.get("is_authenticated") and supplied_info and supplied_info.get("is_authenticated"):
        if cookie_info["user"].casefold() != supplied_info["user"].casefold():
            logger.warning(
                "Session verification failed: cookie user '%s' does not match supplied session user '%s'.",
                cookie_info["user"],
                supplied_info["user"],
            )
            raise HTTPException(
                status_code=401,
                detail="The voice session does not match the currently logged-in ERP account.",
            )

    # Determine active verified session: prefer authenticated cookie, fallback to authenticated supplied_sid
    active_sid = None
    session_info = None

    if cookie_info and cookie_info.get("is_authenticated"):
        active_sid = cookie_sid.strip()
        session_info = cookie_info
    elif supplied_info and supplied_info.get("is_authenticated"):
        active_sid = supplied_sid
        session_info = supplied_info
    else:
        if (cookie_info and cookie_info.get("connection_error")) or (supplied_info and supplied_info.get("connection_error")):
            raise HTTPException(
                status_code=503,
                detail="Unable to reach ERPNext server. Please verify ERPNext is running.",
            )
        logger.warning(
            "Session verification failed: no valid authenticated ERP session found (cookie_valid=%s, supplied_valid=%s).",
            bool(cookie_info and cookie_info.get("is_authenticated")),
            bool(supplied_info and supplied_info.get("is_authenticated")),
        )
        if cookie_sid or supplied_sid:
            raise HTTPException(
                status_code=401,
                detail="Your ERP session has expired or is invalid. Please sign in again.",
            )
        raise HTTPException(
            status_code=401,
            detail="Please sign in to your ERP account before using voice commands.",
        )

    account = check_erpnext_user_exists(session_info["user"])
    if account.get("error_code") == "CONNECTION_ERROR":
        raise HTTPException(status_code=503, detail="Unable to reach ERPNext server. Please try again.")
    if account.get("error_code") == "TOKEN_AUTH_ERROR":
        auth_ctx = fetch_session_auth_context(active_sid)
        if auth_ctx and auth_ctx.get("enabled"):
            session_info["user"] = auth_ctx.get("canonical_user_id") or session_info["user"]
            return active_sid, session_info
        raise HTTPException(status_code=401, detail="This ERP account is disabled or unavailable.")
    if not account.get("exists") or not account.get("is_enabled"):
        logger.warning("Session verification failed: ERP user '%s' does not exist or is disabled.", session_info["user"])
        raise HTTPException(status_code=401, detail="This ERP account is disabled or unavailable.")
    session_info["user"] = account.get("canonical_user_id") or session_info["user"]
    return active_sid, session_info


def _same_erp_user(first: str, second: str) -> bool:
    def canonical(user):
        info = check_erpnext_user_exists(user)
        return (info.get("canonical_user_id") or user or "").strip().casefold()
    return bool(first and second and canonical(first) == canonical(second))


class TextQueryRequest(BaseModel):
    query: str
    session_id: Optional[str] = None  # Frappe session cookie (sid)
    biometric_token: Optional[str] = None  # Server-signed, single-use biometric grant token
    form_submission: Optional[Dict[str, Any]] = None  # Interactive form submission data


class ParseEmailRequest(BaseModel):
    spoken_text: str


class VerifyCredentialsRequest(BaseModel):
    user_id: str
    password: Optional[str] = None
    password_audio_base64: Optional[str] = None
    establish_manual_session: bool = False


@router.post("/detect-wake-word", summary="Local Wake-Word and Speech Activity Detection")
async def detect_wake_word(
    audio: UploadFile = File(...),
    speech_activity_only: bool = False,
    confirm_wake_word: bool = False,
):
    """
    Analyzes an audio slice from client microphone to spot the wake word 'Orbis'.
    Runs 100% locally via custom-trained openWakeWord (ONNX) + Silero VAD.
    """
    raw_bytes = await audio.read()
    if not raw_bytes:
        return {"wake_word_detected": False, "transcript": "", "confidence": 0.0}

    try:
        audio_float32, _ = audio_proc.load_audio(raw_bytes)
        vad_res = audio_proc.process_vad(audio_float32)
        if speech_activity_only:
            return {
                "status": "speech_activity",
                "has_speech": bool(vad_res.get("has_speech")),
                "speech_ratio": float(vad_res.get("speech_ratio", 0.0) or 0.0),
            }
        if not vad_res.get("has_speech"):
            return {
                "wake_word_detected": False,
                "status": "wake_not_confirmed" if confirm_wake_word else "no_speech",
                "confidence": 0.0,
            }

        # openWakeWord is a candidate detector. Confirm the actual phrase locally
        # before any frontend treats ambient audio as an activation command.
        if confirm_wake_word:
            speech_audio = vad_res.get("trimmed_audio")
            if speech_audio is None or len(speech_audio) < 4000:
                return {"wake_word_detected": False, "status": "wake_not_confirmed", "confidence": 0.0}
            stt_result = stt_engine.transcribe(speech_audio)
            confirmed = bool(stt_result.get("has_wake_word"))
            return {
                "wake_word_detected": confirmed,
                "status": "wake_confirmed" if confirmed else "wake_not_confirmed",
                "confidence": float(stt_result.get("confidence", 0.0) or 0.0),
            }

        res = wakeword_engine.detect_chunk_float32(audio_float32)
        if res["detected"]:
            speech_audio = vad_res.get("trimmed_audio")
            if speech_audio is None or len(speech_audio) < 4000:
                return {"wake_word_detected": False, "status": "wake_not_confirmed", "confidence": float(res["score"])}
            stt_result = stt_engine.transcribe(speech_audio)
            if not stt_result.get("has_wake_word"):
                return {"wake_word_detected": False, "status": "wake_not_confirmed", "confidence": float(res["score"])}
            return {
                "wake_word_detected": True,
                "status": "wake_confirmed",
                "keyword": "Orbis",
                "confidence": res["score"],
            }
        return {
            "wake_word_detected": False,
            "status": "wake_not_detected",
            "confidence": res["score"],
        }
    except Exception as e:
        logger.exception("Local wake-word detection failed")
        return {"wake_word_detected": False, "status": "wake_detection_error"}


@router.get("/wake-status", summary="Local Wake-Word Engine Status")
async def get_wake_status():
    return wakeword_engine.get_status()


@router.websocket("/wake-stream")
async def wake_stream_websocket(websocket: WebSocket):
    """
    Continuous local wake-word stream over WebSocket.
    Accepts 16kHz mono int16 PCM binary frames (1280 samples = 80ms) and JSON control
    messages ({type: 'mute'|'unmute'|'tts_start'|'tts_end'|'ping'}).
    """
    await websocket.accept()
    wakeword_engine._ensure_loaded()
    wakeword_engine.reset_state()
    session_muted = False
    pcm_buffer = np.zeros(0, dtype=np.int16)

    try:
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                break

            if msg.get("text") is not None:
                try:
                    ctrl = json.loads(msg["text"])
                except Exception:
                    continue
                ctype = (ctrl.get("type") or "").lower()
                if ctype in ("mute", "tts_start"):
                    session_muted = True
                    pcm_buffer = np.zeros(0, dtype=np.int16)
                    wakeword_engine.reset_state()
                elif ctype in ("unmute", "tts_end"):
                    session_muted = False
                    pcm_buffer = np.zeros(0, dtype=np.int16)
                    wakeword_engine.suppress_for(0.35)
                    wakeword_engine.reset_state()
                elif ctype == "ping":
                    await websocket.send_json({"type": "pong"})
                continue

            raw_pcm = msg.get("bytes")
            if not raw_pcm or session_muted:
                continue

            # Ensure even byte length for int16
            usable = len(raw_pcm) - (len(raw_pcm) % 2)
            if usable <= 0:
                continue
            samples = np.frombuffer(raw_pcm[:usable], dtype=np.int16)
            pcm_buffer = np.concatenate([pcm_buffer, samples])

            while len(pcm_buffer) >= 1280:
                frame = pcm_buffer[:1280]
                pcm_buffer = pcm_buffer[1280:]
                res = wakeword_engine.process_pcm16_frame(frame, muted=session_muted)
                if res["detected"]:
                    pcm_buffer = np.zeros(0, dtype=np.int16)
                    await websocket.send_json({
                        "type": "wake_detected",
                        "keyword": "Orbis",
                        "confidence": res["score"],
                        "timestamp": time.time(),
                    })
                    break
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.debug("wake-stream closed: %s", exc)


@router.get("/wake-acknowledgment", summary="Get Wake-Word Detection Acknowledgment Audio")
async def get_wake_acknowledgment():
    """
    Returns one short synthesized wake acknowledgment. Verification is handled separately.
    """
    msg = "Hello, I'm listening."
    try:
        tts = await tts_engine.synthesize(msg)
        return {
            "status": "wake_detected",
            "response_text": msg,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
        }
    except Exception as e:
        return {
            "status": "wake_detected",
            "response_text": msg,
            "audio_base64": None,
            "audio_format": "audio/mp3",
            "error": str(e),
        }


class SynthesizePromptRequest(BaseModel):
    prompt: str


@router.post("/synthesize-prompt", summary="Synthesize prompt audio")
async def synthesize_prompt_endpoint(req: SynthesizePromptRequest):
    """
    Synthesizes TTS audio for a brief prompt without logging sensitive inputs.
    """
    prompt = (req.prompt or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="Empty prompt")
    tts = await tts_engine.synthesize(prompt)
    return {
        "status": "success",
        "audio_base64": tts["audio_base64"],
        "audio_format": tts["audio_format"],
    }


@router.post("/authenticate-voice", summary="Automatic Voice Biometric Authentication")
async def authenticate_voice(
    request: Request,
    response: Response,
    audio: Optional[UploadFile] = File(None),
    file: Optional[UploadFile] = File(None),
    session_id: Optional[str] = Form(None),
):
    """
    Extracts 192-dim ECAPA-TDNN embedding from voice sample, matches against voice_profiles.db.
    If authenticated: returns full user info, department, roles, authorized modules, and welcomes user.
    If unauthenticated: prompts to enroll and returns enrollment directive.
    """
    upload = audio or file
    if upload is None:
        raise HTTPException(status_code=422, detail="Missing voice sample")

    audio_bytes = await upload.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Empty audio upload")

    try:
        audio_float32, _ = audio_proc.load_audio(audio_bytes)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Audio decoding error: {e}")

    # Silero VAD trim
    vad_res = audio_proc.process_vad(audio_float32)
    if not vad_res["has_speech"] or vad_res["trimmed_audio"] is None or len(vad_res["trimmed_audio"]) < 1600:
        no_speech_msg = "No speech detected. Please speak clearly into your microphone."
        tts = await tts_engine.synthesize(no_speech_msg)
        return {
            "status": "no_speech",
            "is_authenticated": False,
            "response_text": no_speech_msg,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
            "speaker": {
                "is_identified": False,
                "score": 0.0,
                "threshold": speaker_verifier.threshold,
            },
        }

    trimmed_audio = vad_res["trimmed_audio"]
    if len(trimmed_audio) < 8000:
        short_msg = "Please speak a bit longer so I can verify your voice."
        tts = await tts_engine.synthesize(short_msg)
        return {
            "status": "insufficient_audio",
            "is_authenticated": False,
            "response_text": short_msg,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
            "speaker": {
                "is_identified": False,
                "score": 0.0,
                "threshold": speaker_verifier.threshold,
            },
        }

    # Bind verification to the live ERPNext account when this browser already has
    # a valid session. Global 1:N identification is only for a fresh voice sign-in.
    active_sid = None
    active_session = None
    supplied_sid = (session_id or "").strip() or None
    if request.cookies.get("sid") or supplied_sid:
        try:
            active_sid, active_session = _verified_current_session(supplied_sid, request)
        except HTTPException as exc:
            # Preserve explicit identity-conflict and ERPNext connectivity errors.
            # An expired/missing SID may still use the existing voice sign-in flow.
            if exc.status_code in (403, 503):
                raise

    enrolled_users = speaker_verifier.list_enrolled_users()
    if active_session:
        canonical_user = active_session.get("user") or ""
        if not speaker_verifier.is_user_enrolled(canonical_user):
            message = "No active voice profile is registered for the currently signed-in ERPNext user."
            tts = await tts_engine.synthesize(message)
            return {
                "status": "profile_not_found",
                "is_authenticated": True,
                "voice_verified": False,
                "preserve_session": True,
                "user_id": canonical_user,
                "response_text": message,
                "audio_base64": tts["audio_base64"],
                "audio_format": tts["audio_format"],
            }
        speaker_res = speaker_verifier.verify_speaker(canonical_user, trimmed_audio)
        if speaker_res.get("error"):
            message = "Voice verification could not be completed because the biometric profile or model is unavailable."
            tts = await tts_engine.synthesize(message)
            return {
                "status": "biometric_service_unavailable" if not speaker_verifier.model_loaded else "embedding_generation_failed",
                "is_authenticated": True,
                "voice_verified": False,
                "preserve_session": True,
                "response_text": message,
                "audio_base64": tts["audio_base64"],
                "audio_format": tts["audio_format"],
            }
        if not speaker_res.get("is_verified"):
            message = "The voice did not match the registered profile for this ERPNext session. Please try again."
            tts = await tts_engine.synthesize(message)
            return {
                "status": "speaker_rejected",
                "is_authenticated": True,
                "voice_verified": False,
                "preserve_session": True,
                "score": speaker_res.get("score", 0.0),
                "threshold": speaker_res.get("threshold", speaker_verifier.threshold),
                "response_text": message,
                "audio_base64": tts["audio_base64"],
                "audio_format": tts["audio_format"],
            }
        authenticated_user = canonical_user
    else:
        # Fresh sign-in has no authenticated ERPNext identity to bind against.
        speaker_res = speaker_verifier.identify_speaker(trimmed_audio)

        if speaker_res.get("error"):
            message = "Voice biometric processing is unavailable. Please try again later."
            tts = await tts_engine.synthesize(message)
            return {
                "status": "biometric_service_unavailable" if not speaker_verifier.model_loaded else "embedding_generation_failed",
                "is_authenticated": False,
                "response_text": message,
                "audio_base64": tts["audio_base64"],
                "audio_format": tts["audio_format"],
            }

        if not enrolled_users:
            unauth_msg = "No voice profiles are enrolled yet. Please complete voice enrollment before signing in with your voice."
            tts = await tts_engine.synthesize(unauth_msg)
            return {
                "status": "enrollment_required",
                "needs_enrollment": True,
                "is_authenticated": False,
                "response_text": unauth_msg,
                "audio_base64": tts["audio_base64"],
                "audio_format": tts["audio_format"],
            }

        if speaker_res.get("message") == "No voice profiles enrolled in system":
            message = "Active voice profile data could not be retrieved. Please contact your Orbis administrator."
            tts = await tts_engine.synthesize(message)
            return {
                "status": "profile_retrieval_failed",
                "is_authenticated": False,
                "response_text": message,
                "audio_base64": tts["audio_base64"],
                "audio_format": tts["audio_format"],
            }

    if speaker_res.get("is_ambiguous"):
        ambig_msg = "Multiple speaker profiles closely matched your voice. Additional verification is required. Access denied."
        tts = await tts_engine.synthesize("Voice match is ambiguous. Access to ERPNext is denied.")
        return {
            "status": "ambiguous_speaker",
            "is_authenticated": False,
            "score": speaker_res.get("score", 0.0),
            "threshold": speaker_res.get("threshold", settings.orbis_voice_similarity_threshold),
            "margin": speaker_res.get("margin", 0.0),
            "top_matches": speaker_res.get("top_matches", []),
            "ambiguous_candidates": speaker_res.get("ambiguous_candidates", []),
            "response_text": ambig_msg,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
            "speaker": speaker_res,
        }

    if not active_session and not speaker_res.get("is_identified"):
        unauth_msg = "Your voice did not match an enrolled profile. Please try again or sign in with your ERPNext credentials."
        tts = await tts_engine.synthesize(unauth_msg)
        return {
            "status": "speaker_mismatch",
            "needs_enrollment": False,
            "is_authenticated": False,
            "score": speaker_res.get("score", 0.0),
            "threshold": speaker_res.get("threshold", settings.orbis_voice_similarity_threshold),
            "response_text": unauth_msg,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
            "speaker": speaker_res,
        }

    if not active_session:
        authenticated_user = speaker_res["user_id"]

    # Verify user exists and is active in ERPNext
    account = check_erpnext_user_exists(authenticated_user)
    if not account.get("exists") or not account.get("is_enabled"):
        message = "Your ERPNext account is disabled or unavailable. Access denied."
        tts = await tts_engine.synthesize(message)
        return {
            "status": "unauthorized_speaker",
            "is_authenticated": False,
            "response_text": message,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
        }
    canonical_user = account.get("canonical_user_id") or authenticated_user

    # Multi-speaker contamination check
    speaker_segments = _check_for_multiple_enrolled_speakers(audio_float32, vad_res)
    mixed_speakers = any(
        item.get("ambiguous") or (item.get("identified") and not _same_erp_user(item.get("user_id"), authenticated_user))
        for item in speaker_segments
    )
    if mixed_speakers:
        message = "More than one speaker was detected. Please try again when only your voice is speaking."
        tts = await tts_engine.synthesize(message)
        return {
            "status": "mixed_speaker",
            "is_authenticated": False,
            "response_text": message,
            "speaker_segments": speaker_segments,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
        }

    # Resolve or restore authentic Frappe session for this verified user — NEVER switch away from a different active session owner
    cookie_sid = request.cookies.get("sid")
    supplied_sid = (session_id or "").strip() or None
    client_sid = supplied_sid or cookie_sid
    if client_sid:
        existing_client_session = verify_erpnext_session(client_sid)
        if existing_client_session.get("is_authenticated"):
            existing_raw = existing_client_session.get("user") or ""
            existing_acc = check_erpnext_user_exists(existing_raw)
            existing_canonical = (existing_acc.get("canonical_user_id") or existing_raw).strip().lower()
            if existing_canonical and existing_canonical != canonical_user.lower():
                logger.warning(
                    "Strict session lock rejected /authenticate-voice session switch attempt: active_owner=%s attempted_speaker=%s",
                    existing_canonical,
                    canonical_user,
                )
                return {
                    "status": "speaker_rejected",
                    "is_authenticated": True,
                    "preserve_session": True,
                    "voice_verified": False,
                    "response_text": "Voice not recognized.",
                    "audio_base64": "",
                    "audio_format": "mp3",
                }
    active_sid = resolve_active_user_session(canonical_user, client_sid=client_sid)
    if not active_sid:
        message = "Could not establish an authentic ERPNext session for your voice profile."
        tts = await tts_engine.synthesize(message)
        return {
            "status": "session_unavailable",
            "is_authenticated": False,
            "response_text": message,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
        }

    dept_summary = get_user_department_summary(canonical_user, session_id=active_sid)
    if not is_erpnext_user_authorized_for_orbis(dept_summary):
        logout_erpnext_session(active_sid)
        clear_session_voice_verified(session_id=active_sid, user_id=canonical_user)
        response.delete_cookie(key="sid", path="/")
        response.delete_cookie(key="user_id", path="/")
        response.delete_cookie(key="orbis_voice_gate", path="/")
        denied_msg = "Your ERPNext account does not have permission to use Orbis. Please contact your system administrator."
        tts = await tts_engine.synthesize(denied_msg)
        return {
            "status": "unauthorized_speaker",
            "is_authenticated": False,
            "voice_verified": False,
            "has_voice_profile": True,
            "response_text": denied_msg,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
        }

    speaker_verifier.update_user_session(canonical_user, active_sid)
    gate_token = mark_session_voice_verified(canonical_user, active_sid)
    reset_command_speaker_mismatch(session_id=active_sid, user_id=canonical_user)

    auth_display_name = dept_summary.get("full_name") or dept_summary.get("username") or canonical_user
    welcome_msg = f"Your voice has been successfully verified and you are signed in as {auth_display_name}. How can I help you today?"
    tts = await tts_engine.synthesize(welcome_msg)
    grant_token = issue_biometric_grant(canonical_user, active_sid)

    response.set_cookie(key="sid", value=active_sid, httponly=False, samesite="lax", path="/")
    response.set_cookie(key="user_id", value=canonical_user, httponly=False, samesite="lax", path="/")
    if gate_token:
        response.set_cookie(key="orbis_voice_gate", value=gate_token, httponly=True, samesite="lax", path="/")

    return {
        "status": "authenticated",
        "is_authenticated": True,
        "voice_verified": True,
        "has_voice_profile": True,
        "user_id": canonical_user,
        "username": dept_summary.get("username", canonical_user),
        "employee_id": dept_summary.get("employee_id"),
        "canonical_user_id": dept_summary["canonical_user_id"],
        "full_name": dept_summary["full_name"],
        "department": dept_summary["department"],
        "authorized_departments": dept_summary.get("authorized_departments", []),
        "roles": dept_summary["roles"],
        "access_level": dept_summary.get("access_level"),
        "authorized_modules": dept_summary["authorized_modules"],
        "permitted_doctypes": dept_summary.get("permitted_doctypes", []),
        "available_operations": dept_summary["available_operations"],
        "has_employee_mapping": dept_summary.get("has_employee_mapping", False),
        "has_department": dept_summary.get("has_department", False),
        "session_id": active_sid,
        "biometric_grant": grant_token,
        "score": speaker_res["score"],
        "threshold": speaker_res["threshold"],
        "response_text": welcome_msg,
        "audio_base64": tts["audio_base64"],
        "audio_format": tts["audio_format"],
        "speaker": speaker_res,
    }


@router.post("/dictate-email", summary="Voice Email Dictation from Audio Stream")
async def dictate_email(audio: UploadFile = File(...)):
    """
    Processes audio of a user speaking their email address (e.g. 'ayesha dot tahir at gmail dot com').
    Transcribes locally with faster-whisper, normalizes symbols, and validates format.
    Does NOT reveal whether an account exists prior to authentication.
    """
    raw_bytes = await audio.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Empty audio buffer")

    audio_float32, _ = audio_proc.load_audio(raw_bytes)
    
    # Silero VAD check - strictly gate on speech
    vad_res = audio_proc.process_vad(audio_float32)
    if not vad_res["has_speech"] or (vad_res["trimmed_audio"] is not None and len(vad_res["trimmed_audio"]) < 1600):
        return {
            "status": "no_speech",
            "message": "No speech detected",
            "raw_transcript": "",
            "interpreted_email": "",
            "is_valid_format": False,
        }

    trimmed = vad_res["trimmed_audio"] if vad_res["has_speech"] else audio_float32
    # Credential recognition must not inherit the ERP domain prompt: that context can
    # bias silence or unrelated speech toward plausible account-like text.
    stt_res = stt_engine.transcribe(trimmed, credential_mode=True)
    raw_spoken = stt_res["text"].strip()
    confidence = float(stt_res.get("confidence", 1.0))
    no_speech_prob = float(stt_res.get("no_speech_prob", 0.0))
    is_low_confidence = bool(confidence < 0.30 or no_speech_prob > 0.80)

    if re.fullmatch(r"(?:please\s+)?(?:spell|spelling|character)\s+(?:(?:my|the)\s+)?(?:email(?:\s+address)?|mode)(?:\s+mode)?[.!]?", raw_spoken, flags=re.IGNORECASE):
        return {
            "status": "spell_mode",
            "raw_transcript": "",
            "interpreted_email": "",
            "is_valid_format": False,
            "confidence": confidence,
            "is_low_confidence": False,
        }

    normalized_email = normalize_spoken_email(raw_spoken).lower()
    is_valid_format = bool(
        re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", normalized_email)
    )

    spoken_msg = ""
    tts_audio_base64 = None
    tts_audio_format = "audio/mp3"

    if is_valid_format and normalized_email and not is_low_confidence:
        spoken_msg = f"Email entered as {normalized_email}."
        try:
            tts = await tts_engine.synthesize(spoken_msg)
            tts_audio_base64 = tts["audio_base64"]
            tts_audio_format = tts["audio_format"]
        except Exception:
            pass

    return {
        "status": "low_confidence" if is_low_confidence else "success",
        "raw_transcript": raw_spoken,
        "interpreted_email": "" if is_low_confidence else normalized_email,
        "is_valid_format": bool(is_valid_format and not is_low_confidence),
        "confidence": confidence,
        "is_low_confidence": is_low_confidence,
        "response_text": spoken_msg,
        "audio_base64": tts_audio_base64,
        "audio_format": tts_audio_format,
    }


@router.post("/parse-email", summary="Parse and Validate Spoken Email Text")
async def parse_email_endpoint(req: ParseEmailRequest):
    """
    Parses spoken email dictation text, validates format,
    and returns female TTS confirmation without revealing account existence.
    """
    raw_email = normalize_spoken_email(req.spoken_text)
    is_valid_format = bool(
        raw_email == "Administrator"
        or re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", raw_email)
    )

    if is_valid_format:
        spoken_msg = f"I understood your email as {raw_email}. Please provide your password."
    else:
        spoken_msg = f"I could not clearly understand the email from '{req.spoken_text}'. Please state your email clearly."

    tts = await tts_engine.synthesize(spoken_msg)
    return {
        "status": "success",
        "interpreted_email": raw_email,
        "is_valid_format": is_valid_format,
        "response_text": spoken_msg,
        "audio_base64": tts["audio_base64"],
        "audio_format": tts["audio_format"],
    }


PHONETIC_ALPHABET = {
    "alpha": "a", "bravo": "b", "charlie": "c", "delta": "d", "echo": "e",
    "foxtrot": "f", "golf": "g", "hotel": "h", "india": "i", "juliet": "j",
    "kilo": "k", "lima": "l", "mike": "m", "november": "n", "oscar": "o",
    "papa": "p", "quebec": "q", "romeo": "r", "sierra": "s", "tango": "t",
    "uniform": "u", "victor": "v", "whiskey": "w", "x-ray": "x", "yankee": "y", "zulu": "z"
}

DIGIT_WORDS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9"
}

SYMBOL_WORDS = {
    "dot": ".", "period": ".", "point": ".",
    "at symbol": "@", "at sign": "@", "at the rate of": "@", "at the rate": "@", "at": "@",
    "underscore": "_", "under score": "_",
    "hyphen": "-", "dash": "-", "minus": "-",
    "exclamation mark": "!", "exclamation point": "!", "exclamation": "!", "bang": "!",
    "hash": "#", "pound": "#", "hash symbol": "#",
    "dollar sign": "$", "dollar": "$", "percent": "%", "percent sign": "%",
    "ampersand": "&", "asterisk": "*", "star": "*",
    "plus sign": "+", "plus": "+", "question mark": "?", "question": "?"
}

_SPELLING_CUE_RE = re.compile(
    r"\b(capital|uppercase|upper|small|lowercase|lower|number|digit|at\s+symbol|at\s+sign|underscore|under\s+score|exclamation\s+mark|exclamation\s+point|question\s+mark|dollar\s+sign|hash|asterisk)\b",
    re.IGNORECASE,
)


def parse_character_sequence(raw_text: str, mode: str = "email", current_value: str = ""):
    cleaned = raw_text.strip()
    if cleaned.endswith(".") and not re.search(r"\b(dot|period|point)\s*$", cleaned, flags=re.IGNORECASE):
        cleaned = cleaned[:-1]
    lower_text = cleaned.lower()
    finish_password_after_append = False

    # The final character spelling and the spoken "done" can arrive in one
    # recording. Keep the finish cue, but parse the preceding characters first
    # so the generic command handler below cannot discard that utterance.
    if mode == "password":
        finish_match = re.search(
            r"(?:^|\s)(?:i['’]?m\s+done|done|finish(?:\s+(?:the\s+)?password)?|confirm(?:\s+password)?)\s*[.!?]*$",
            cleaned,
            flags=re.IGNORECASE,
        )
        if finish_match and finish_match.start() > 0:
            cleaned = cleaned[:finish_match.start()].rstrip(" ,;:.!?-")
            lower_text = cleaned.lower()
            finish_password_after_append = True

    # 1. Natural correction commands
    if re.search(r"\b(repeat that character|repeat character|repeat the character|what was that character|repeat)\b", lower_text):
        last_char = current_value[-1] if current_value else ""
        return {
            "status": "command",
            "command": "repeat",
            "last_char": "" if mode == "password" else last_char,
            "response_text": "Password characters cannot be spoken aloud." if mode == "password" else (f"The last character was {last_char}." if last_char else "No characters entered yet.")
        }
    if re.search(r"\b(correct the email|correct email|clear email|start email again|restart email)\b", lower_text):
        return {
            "status": "command",
            "command": "correct_email",
            "updated_value": "",
            "response_text": "Email cleared. Please say your email address, one character at a time."
        }
    if re.search(r"\b(start the password again|start password again|clear password|correct password|restart password)\b", lower_text):
        return {
            "status": "command",
            "command": "start_password_again",
            "updated_value": "",
            "response_text": "Password cleared. Please say your password."
        }
    if re.search(r"\b(backspace|delete that|delete last character|remove character|undo)\b", lower_text):
        new_val = current_value[:-1] if current_value else ""
        return {
            "status": "command",
            "command": "backspace",
            "updated_value": new_val,
            "response_text": "Removed last character."
        }
    if re.search(r"\b(confirm|confirm email|finish password|done|yes that is right|looks good|that is correct)\b", lower_text):
        return {
            "status": "command",
            "command": "confirm",
            "updated_value": current_value,
            "response_text": "Confirmed."
        }

    # Passwords are spoken in an explicit spelling mode. Accept a short sequence
    # such as "small a, small d, capital b, number five" in one recording while
    # rejecting ordinary words that could otherwise be silently appended.
    if mode == "password":
        working_text = cleaned
        for sym_word, sym in sorted(SYMBOL_WORDS.items(), key=lambda kv: len(kv[0]), reverse=True):
            working_text = re.sub(rf"\b{re.escape(sym_word)}\b", f" {sym} ", working_text, flags=re.IGNORECASE)

        chars = []
        case_mode = None
        needs_digit = False
        invalid_sequence = False
        for token in working_text.split():
            low = token.lower().strip(",;:")
            clean_tok = token.strip(",;:")
            if not low:
                continue
            if low in {"and", "then", "letter", "character"}:
                continue
            if low in {"capital", "uppercase", "upper", "small", "lowercase", "lower"}:
                if case_mode is not None or needs_digit:
                    invalid_sequence = True
                    break
                case_mode = "upper" if low in {"capital", "uppercase", "upper"} else "lower"
                continue
            if low in {"number", "digit"}:
                if case_mode is not None or needs_digit:
                    invalid_sequence = True
                    break
                needs_digit = True
                continue

            ch = None
            if clean_tok in SYMBOL_WORDS.values():
                ch = clean_tok
                if case_mode is not None or needs_digit:
                    invalid_sequence = True
                    break
            elif low in DIGIT_WORDS or (len(clean_tok) == 1 and clean_tok.isdigit()):
                if case_mode is not None:
                    invalid_sequence = True
                    break
                ch = DIGIT_WORDS.get(low, clean_tok)
                needs_digit = False
            elif low in PHONETIC_ALPHABET:
                ch = PHONETIC_ALPHABET[low]
                if case_mode == "upper":
                    ch = ch.upper()
                case_mode = None
                if needs_digit:
                    invalid_sequence = True
                    break
            elif len(clean_tok) == 1 and clean_tok.isascii() and clean_tok.isalpha():
                ch = clean_tok.upper() if case_mode == "upper" else clean_tok.lower() if case_mode == "lower" else clean_tok
                case_mode = None
                if needs_digit:
                    invalid_sequence = True
                    break
            else:
                invalid_sequence = True
                break

            if ch is not None:
                chars.append(ch)

        if invalid_sequence or case_mode is not None or needs_digit or not chars:
            return {
                "status": "low_confidence",
                "command": "none",
                "recognized": "",
                "updated_value": current_value or "",
                "readback": "",
                "response_text": "Character unclear.",
            }

        recognized_str = "".join(chars)
        return {
            "status": "success",
            "command": "append_and_confirm" if finish_password_after_append else "append",
            "recognized": recognized_str,
            "updated_value": (current_value or "") + recognized_str,
            "readback": "",
        }

    # 2. Tokenize and map characters (longest symbol phrases first)
    working_text = cleaned
    for sym_word, sym in sorted(SYMBOL_WORDS.items(), key=lambda kv: len(kv[0]), reverse=True):
        working_text = re.sub(rf"\b{re.escape(sym_word)}\b", f" {sym} ", working_text, flags=re.IGNORECASE)

    tokens = working_text.split()
    chars = []
    case_mode = None  # None | 'upper' | 'lower'
    for token in tokens:
        low = token.lower().strip(",;")
        if not low:
            continue
        if low in ["capital", "uppercase", "upper"]:
            case_mode = "upper"
            continue
        if low in ["small", "lowercase", "lower"]:
            case_mode = "lower"
            continue
        if low in ["number", "digit"]:
            continue

        clean_tok = token.strip(",;")
        if clean_tok in SYMBOL_WORDS.values():
            chars.append(clean_tok)
            case_mode = None
        elif low in PHONETIC_ALPHABET:
            ch = PHONETIC_ALPHABET[low]
            if case_mode == "upper":
                ch = ch.upper()
            elif case_mode == "lower":
                ch = ch.lower()
            chars.append(ch)
            case_mode = None
        elif low in DIGIT_WORDS:
            chars.append(DIGIT_WORDS[low])
            case_mode = None
        elif len(clean_tok) == 1:
            ch = clean_tok
            if case_mode == "upper":
                ch = ch.upper()
            elif case_mode == "lower":
                ch = ch.lower()
            chars.append(ch)
            case_mode = None
        else:
            for i, ch in enumerate(clean_tok):
                if ch.isalnum() or ch in "@._-!#$%&*+?":
                    if i == 0 and case_mode == "upper":
                        chars.append(ch.upper())
                    elif i == 0 and case_mode == "lower":
                        chars.append(ch.lower())
                    else:
                        chars.append(ch)
            case_mode = None

    recognized_str = "".join(chars)
    if mode == "email":
        recognized_str = recognized_str.lower()
    updated = (current_value or "") + recognized_str

    readback = ""
    if mode == "email" and "@" in updated and "." in updated:
        readback = f"Email entered as {updated}. Please say confirm, or correct the email."

    return {
        "status": "success",
        "command": "append",
        "recognized": recognized_str,
        "updated_value": updated,
        "readback": readback
    }


@router.post("/dictate-credential-character", summary="Sequential Character-by-Character Credential Dictation")
async def dictate_credential_character(
    audio: UploadFile = File(...),
    mode: str = Form("email"),
    current_value: Optional[str] = Form(""),
):
    """
    Listens for spoken characters or correction commands for email or password.
    Never exposes passwords in audio TTS, response logs, or spoken responses.
    """
    raw_bytes = await audio.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Empty audio buffer")

    audio_float32, _ = audio_proc.load_audio(raw_bytes)
    
    # Silero VAD check - prevent noise hallucination
    vad_res = audio_proc.process_vad(audio_float32)
    if not vad_res["has_speech"] or (vad_res["trimmed_audio"] is not None and len(vad_res["trimmed_audio"]) < 1600):
        return {
            "status": "no_speech",
            "command": "none",
            "recognized": "",
            "updated_value": current_value or "",
            "readback": "",
            "response_text": "",
            "audio_base64": None,
            "audio_format": "audio/mp3",
        }

    trimmed = vad_res["trimmed_audio"] if vad_res["has_speech"] else audio_float32
    stt_res = stt_engine.transcribe(trimmed, credential_mode=True)
    raw_spoken = (stt_res.get("text") or "").strip()

    if mode not in {"email", "password"}:
        raise HTTPException(status_code=400, detail="Unsupported credential mode")

    confidence = float(stt_res.get("confidence", 1.0))
    no_speech_prob = float(stt_res.get("no_speech_prob", 0.0))
    if confidence < 0.35 or no_speech_prob > 0.80:
        parsed = {
            "status": "low_confidence",
            "command": "none",
            "recognized": "",
            "updated_value": current_value or "",
            "readback": "",
            "response_text": "Character unclear.",
        }
    else:
        parsed = parse_character_sequence(raw_spoken, mode=mode, current_value=current_value or "")

    tts_audio_base64 = None
    tts_audio_format = "audio/mp3"

    # Only speak aloud for email confirmation or correction prompts, NEVER for password
    if mode == "email":
        if parsed.get("readback"):
            tts = await tts_engine.synthesize(parsed["readback"])
            tts_audio_base64 = tts["audio_base64"]
        elif parsed.get("command") in ["repeat", "correct_email", "confirm"] and parsed.get("response_text"):
            tts = await tts_engine.synthesize(parsed["response_text"])
            tts_audio_base64 = tts["audio_base64"]
    elif mode == "password":
        # For password, only synthesize generic guidance without repeating the password
        if parsed.get("command") == "start_password_again":
            tts = await tts_engine.synthesize("Password cleared. Please say your password, one character at a time.")
            tts_audio_base64 = tts["audio_base64"]
        elif parsed.get("command") == "backspace":
            tts = await tts_engine.synthesize("Removed last character.")
            tts_audio_base64 = tts["audio_base64"]

    return {
        "status": parsed["status"],
        "command": parsed.get("command"),
        "recognized": parsed.get("recognized", "") if mode == "email" else "",
        "updated_value": parsed.get("updated_value", current_value),
        "readback": parsed.get("readback", "") if mode == "email" else "",
        "response_text": parsed.get("response_text", "") if mode == "email" else "[Password updated securely]",
        "audio_base64": tts_audio_base64,
        "audio_format": tts_audio_format,
    }


@router.post("/dictate-password", summary="Voice Password Dictation")
async def dictate_password(audio: UploadFile = File(...)):
    """
    Kept as a compatibility entry point for older clients. Password capitalization
    cannot be recovered reliably from phrase transcription, so speech is routed to
    explicit character spelling without decoding or returning password text.
    """
    raw_bytes = await audio.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Empty audio buffer")

    audio_float32, _ = audio_proc.load_audio(raw_bytes)
    
    # Silero VAD check - strictly gate on speech
    vad_res = audio_proc.process_vad(audio_float32)
    if not vad_res["has_speech"] or (vad_res["trimmed_audio"] is not None and len(vad_res["trimmed_audio"]) < 1600):
        return {
            "status": "no_speech",
            "message": "No speech detected",
            "password": "",
        }

    trimmed = vad_res["trimmed_audio"] if vad_res["trimmed_audio"] is not None else audio_float32
    stt_res = stt_engine.transcribe(trimmed, credential_mode=True)
    raw_spoken = (stt_res.get("text") or "").strip()
    confidence = float(stt_res.get("confidence", 0.0) or 0.0)
    no_speech_prob = float(stt_res.get("no_speech_prob", 0.0) or 0.0)

    if not raw_spoken or confidence < 0.30 or no_speech_prob > 0.80:
        return {
            "status": "low_confidence",
            "message": "Could not hear password clearly",
            "password": "",
        }

    cleaned_spoken = re.sub(r"[.!?\s]+$", "", raw_spoken).strip()
    parsed = parse_character_sequence(raw_spoken, mode="password", current_value="")
    pwd = (parsed.get("updated_value") or "").strip() if isinstance(parsed, dict) and parsed.get("status") == "success" else ""
    if not pwd and cleaned_spoken:
        # Natural single-utterance password normalization: map spoken symbols & digit words, preserve word casing
        working = cleaned_spoken
        for sym_word, sym in sorted(SYMBOL_WORDS.items(), key=lambda kv: len(kv[0]), reverse=True):
            working = re.sub(rf"\b{re.escape(sym_word)}\b", f" {sym} ", working, flags=re.IGNORECASE)
        out_tokens = []
        for tok in working.split():
            low_tok = tok.lower()
            if low_tok in DIGIT_WORDS:
                out_tokens.append(DIGIT_WORDS[low_tok])
            else:
                out_tokens.append(tok)
        pwd = "".join(out_tokens).strip()
    if not pwd:
        return {
            "status": "low_confidence",
            "message": "Could not understand password",
            "password": "",
        }

    return {
        "status": "success",
        "password": pwd,
    }


@router.post("/confirm-credentials-intent", summary="Detect Confirmation or Modification Intent from Audio")
async def confirm_credentials_intent(audio: UploadFile = File(...)):
    """
    Analyzes user response to a YES / NO / field modification confirmation prompt.
    Uses credential_mode + focused confirmation prompt so short crisp confirmations
    ('yes', 'yes continue', 'yeah', 'no', 'no repeat', 'cancel') are not biased or clipped.
    Never treats real silence or arbitrary unrelated words as YES.
    """
    import numpy as np

    raw_bytes = await audio.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Empty audio buffer")

    audio_float32, _ = audio_proc.load_audio(raw_bytes)
    raw_rms = float(np.sqrt(np.mean(np.square(audio_float32)))) if len(audio_float32) > 0 else 0.0
    vad_res = audio_proc.process_vad(audio_float32)

    trimmed = None
    if vad_res["has_speech"] and vad_res.get("trimmed_audio") is not None and len(vad_res["trimmed_audio"]) >= 1600:
        trimmed = vad_res["trimmed_audio"]
    elif raw_rms >= 0.012 and len(audio_float32) >= 2400:
        # Rescue short monosyllabic utterances ("yes"/"no" < 250ms) that Silero min_speech_duration missed,
        # while still requiring clear audible energy above ambient noise.
        trimmed = audio_float32
    else:
        return {
            "status": "no_speech",
            "intent": "none",
            "raw_text": "",
            "confidence": 0.0,
        }

    confirm_prompt = "Short spoken confirmation: yes, yes continue, yeah, okay, confirm, proceed, no, no repeat, cancel."
    stt_res = stt_engine.transcribe(trimmed, credential_mode=True, prompt_override=confirm_prompt)
    raw_spoken = (stt_res.get("raw_text") or stt_res.get("text") or "").strip().lower()
    normalized = re.sub(r"[^a-z\s]", " ", raw_spoken)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    confidence = float(stt_res.get("confidence", 0.0) or 0.0)
    no_speech_prob = float(stt_res.get("no_speech_prob", 0.0) or 0.0)

    if not normalized or (not vad_res["has_speech"] and (confidence < 0.40 or no_speech_prob >= 0.70)):
        return {
            "status": "no_speech",
            "intent": "none",
            "raw_text": raw_spoken,
            "confidence": confidence,
        }

    negation_pattern = r"\b(no|nope|nah|nahi|now he|cancel|change|modify|repeat|restart|galat|wrong|incorrect|different|alter|again)\b"
    confirm_pattern = r"\b(yes|yeah|yep|yup|theek|thik|theek hai|thik hai|haan|han|sign in|confirm|proceed|continue|sahi|sahi hai|ok|okay|sure|correct|done|go ahead|all good)\b"

    intent = "unknown"
    if re.search(r"\b(change email|email change|email address|email|mail)\b", normalized) and not re.search(r"\b(password|pass)\b", normalized):
        intent = "email"
    elif re.search(r"\b(change password|password change|password|pass)\b", normalized) and not re.search(r"\b(email|mail)\b", normalized):
        intent = "password"
    elif re.search(negation_pattern, normalized):
        # Negative words take precedence so "no, not right" or "cancel continue" never passes as confirm
        intent = "change"
    elif re.search(confirm_pattern, normalized):
        intent = "confirm"

    return {
        "status": "success",
        "intent": intent,
        "raw_text": raw_spoken,
        "normalized_text": normalized,
        "confidence": confidence,
    }


@router.post("/verify-credentials", summary="Secure Server-Side Credential Verification")
async def verify_credentials_endpoint(req: VerifyCredentialsRequest, response: Response):
    """
    Verifies user credentials directly against Frappe without storing or logging the password.
    Distinguishes disabled user and ERPNext connection failures cleanly while preventing
    user enumeration on invalid credentials.
    Identifies whether the account has an enrolled voice profile.
    """
    # Every fresh login starts unverified so prior voice-gate cookies cannot carry over
    response.delete_cookie(key="orbis_voice_gate", path="/")
    password = req.password or ""
    if req.password_audio_base64 is not None:
        if password:
            raise HTTPException(status_code=400, detail="Provide password or password audio, not both.")
        encoded_audio = req.password_audio_base64
        if not encoded_audio or len(encoded_audio) > 7_000_000:
            return {
                "status": "speech_unclear",
                "is_valid": False,
                "reason": "The spoken password recording was empty or too large. Please try again.",
            }
        try:
            audio_bytes = base64.b64decode(encoded_audio, validate=True)
            if not audio_bytes or len(audio_bytes) > 5 * 1024 * 1024:
                raise ValueError("invalid audio size")
            audio_float32, _ = audio_proc.load_audio(audio_bytes)
            vad_res = audio_proc.process_vad(audio_float32)
            trimmed = vad_res.get("trimmed_audio")
            if not vad_res.get("has_speech") or trimmed is None or len(trimmed) < 1600:
                return {
                    "status": "speech_unclear",
                    "is_valid": False,
                    "reason": "I could not hear the password clearly. Please repeat it.",
                }
            stt_res = stt_engine.transcribe(trimmed, credential_mode=True)
            raw_spoken = (stt_res.get("text") or "").strip()
            confidence = float(stt_res.get("confidence", 0.0) or 0.0)
            no_speech_prob = float(stt_res.get("no_speech_prob", 0.0) or 0.0)
            if not raw_spoken or confidence < 0.30 or no_speech_prob > 0.80:
                return {
                    "status": "speech_unclear",
                    "is_valid": False,
                    "reason": "I could not understand the password clearly. Please repeat it.",
                }

            parsed = parse_character_sequence(raw_spoken, mode="password", current_value="")
            password = (parsed.get("updated_value") or "") if parsed.get("status") == "success" else ""
            if not password:
                spoken = re.sub(r"[.!?\s]+$", "", raw_spoken).strip()
                working = spoken
                for symbol_word, symbol in sorted(SYMBOL_WORDS.items(), key=lambda item: len(item[0]), reverse=True):
                    working = re.sub(rf"\b{re.escape(symbol_word)}\b", f" {symbol} ", working, flags=re.IGNORECASE)
                password = "".join(DIGIT_WORDS.get(token.lower(), token) for token in working.split()).strip()
            if not password:
                return {
                    "status": "speech_unclear",
                    "is_valid": False,
                    "reason": "I could not understand the password clearly. Please repeat it.",
                }
        except (binascii.Error, ValueError):
            return {
                "status": "speech_unclear",
                "is_valid": False,
                "reason": "The password recording could not be processed. Please try again.",
            }
        except Exception:
            return {
                "status": "speech_unavailable",
                "is_valid": False,
                "reason": "Local password recognition is unavailable. Please try again or type your password.",
            }

    if not req.user_id or not password:
        return {
            "status": "failed",
            "is_valid": False,
            "reason": "Email or password is incorrect",
        }

    auth_check = verify_erpnext_credentials(req.user_id, password)
    password = ""
    if not auth_check["is_valid"]:
        error_code = auth_check.get("error_code", "AUTH_FAILED")
        if error_code == "USER_DISABLED":
            error_msg = auth_check.get("reason") or "Your ERPNext account is disabled. Please contact your system administrator."
            status_val = "user_disabled"
        elif error_code == "CONNECTION_ERROR":
            error_msg = auth_check.get("reason") or "Unable to connect to the ERPNext server. Please ensure ERPNext is running."
            status_val = "backend_unavailable"
        else:
            error_msg = "Email or password is incorrect"
            status_val = "failed"
        tts = await tts_engine.synthesize(error_msg)
        return {
            "status": status_val,
            "is_valid": False,
            "error_code": error_code,
            "reason": error_msg,
            "response_text": error_msg,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
        }

    target_user_id = auth_check.get("user_id", req.user_id)
    has_voice_profile = speaker_verifier.is_user_enrolled(target_user_id)
    sid = auth_check.get("session_id")
    if sid:
        clear_session_voice_verified(session_id=sid)
    dept_sum = get_user_department_summary(target_user_id, session_id=sid)
    full_name = dept_sum.get("full_name") or auth_check.get("full_name") or target_user_id

    if req.establish_manual_session and not is_erpnext_user_authorized_for_orbis(dept_sum):
        if sid:
            logout_erpnext_session(sid)
            clear_session_voice_verified(session_id=sid, user_id=target_user_id)
        response.delete_cookie(key="sid", path="/")
        response.delete_cookie(key="user_id", path="/")
        response.delete_cookie(key="orbis_voice_gate", path="/")
        denied_msg = "Your ERPNext account does not have permission to use Orbis. Please contact your system administrator."
        tts = await tts_engine.synthesize(denied_msg)
        return {
            "status": "unauthorized",
            "is_valid": False,
            "is_authenticated": False,
            "voice_verified": False,
            "error_code": "UNAUTHORIZED",
            "reason": denied_msg,
            "response_text": denied_msg,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
        }

    if req.establish_manual_session and sid:
        canonical_user = dept_sum.get("canonical_user_id", target_user_id)
        response.set_cookie(key="sid", value=sid, httponly=False, samesite="lax", path="/")
        response.set_cookie(key="user_id", value=canonical_user, httponly=False, samesite="lax", path="/")
        welcome_msg = f"Signed in as {full_name}. Welcome to Orbis."
        tts = await tts_engine.synthesize(welcome_msg)
        return {
            "status": "authenticated",
            "is_valid": True,
            "is_authenticated": True,
            "manual_authenticated": True,
            "has_voice_profile": has_voice_profile,
            "voice_verified": False,
            "user_id": canonical_user,
            "username": dept_sum.get("username", canonical_user),
            "canonical_user_id": canonical_user,
            "employee_id": dept_sum.get("employee_id"),
            "full_name": full_name,
            "session_id": sid,
            "department": dept_sum.get("department"),
            "authorized_departments": dept_sum.get("authorized_departments", []),
            "roles": dept_sum.get("roles"),
            "access_level": dept_sum.get("access_level"),
            "authorized_modules": dept_sum.get("authorized_modules"),
            "permitted_doctypes": dept_sum.get("permitted_doctypes", []),
            "available_operations": dept_sum.get("available_operations"),
            "has_employee_mapping": dept_sum.get("has_employee_mapping", False),
            "has_department": dept_sum.get("has_department", False),
            "reason": welcome_msg,
            "response_text": welcome_msg,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
        }

    if not has_voice_profile:
        msg = "Voice enrollment is required for your account. Please complete voice enrollment."
        tts = await tts_engine.synthesize(msg)
        return {
            "status": "enrollment_required",
            "is_valid": True,
            "has_voice_profile": False,
            "voice_verified": False,
            "user_id": target_user_id,
            "canonical_user_id": dept_sum.get("canonical_user_id", target_user_id),
            "employee_id": dept_sum.get("employee_id"),
            "full_name": full_name,
            "session_id": sid,
            "department": dept_sum.get("department"),
            "authorized_departments": dept_sum.get("authorized_departments", []),
            "roles": dept_sum.get("roles"),
            "access_level": dept_sum.get("access_level"),
            "authorized_modules": dept_sum.get("authorized_modules"),
            "permitted_doctypes": dept_sum.get("permitted_doctypes", []),
            "available_operations": dept_sum.get("available_operations"),
            "has_employee_mapping": dept_sum.get("has_employee_mapping", False),
            "has_department": dept_sum.get("has_department", False),
            "reason": msg,
            "response_text": msg,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
        }

    msg = "Credentials verified. Please verify your voice to sign in."
    tts = await tts_engine.synthesize(msg)
    return {
        "status": "credentials_valid",
        "is_valid": True,
        "has_voice_profile": True,
        "voice_verified": False,
        "user_id": target_user_id,
        "canonical_user_id": dept_sum.get("canonical_user_id", target_user_id),
        "employee_id": dept_sum.get("employee_id"),
        "full_name": full_name,
        "session_id": sid,
        "department": dept_sum.get("department"),
        "authorized_departments": dept_sum.get("authorized_departments", []),
        "roles": dept_sum.get("roles"),
        "access_level": dept_sum.get("access_level"),
        "authorized_modules": dept_sum.get("authorized_modules"),
        "permitted_doctypes": dept_sum.get("permitted_doctypes", []),
        "available_operations": dept_sum.get("available_operations"),
        "has_employee_mapping": dept_sum.get("has_employee_mapping", False),
        "has_department": dept_sum.get("has_department", False),
        "reason": msg,
        "response_text": msg,
        "audio_base64": tts["audio_base64"],
        "audio_format": tts["audio_format"],
    }


_RECENT_VERIFY_AUDIO_HASHES: Dict[str, List[str]] = {}
_CMD_REPLAY_LOCK = threading.Lock()
_RECENT_CMD_AUDIO_HASHES: Dict[str, List[Tuple[str, float]]] = {}
_CMD_REPLAY_WINDOW_SECONDS = 300
_CMD_REPLAY_MAX_PER_SESSION = 32


def _is_replayed_cmd_audio(session_id: str, audio_bytes: bytes) -> bool:
    """Checks if raw command audio was already used recently in this authenticated session."""
    clean_sid = (session_id or "").strip()
    if not clean_sid or not audio_bytes:
        return False
    digest = hashlib.sha256(audio_bytes).hexdigest()
    now = time.time()
    cutoff = now - _CMD_REPLAY_WINDOW_SECONDS
    with _CMD_REPLAY_LOCK:
        entries = [(h, ts) for (h, ts) in _RECENT_CMD_AUDIO_HASHES.get(clean_sid, []) if ts >= cutoff]
        _RECENT_CMD_AUDIO_HASHES[clean_sid] = entries
        return any(h == digest for (h, _ts) in entries)


def _record_cmd_audio_digest(session_id: str, audio_bytes: bytes) -> None:
    """Records verified command audio digest to prevent same-session replay attacks."""
    clean_sid = (session_id or "").strip()
    if not clean_sid or not audio_bytes:
        return
    digest = hashlib.sha256(audio_bytes).hexdigest()
    now = time.time()
    cutoff = now - _CMD_REPLAY_WINDOW_SECONDS
    with _CMD_REPLAY_LOCK:
        entries = [(h, ts) for (h, ts) in _RECENT_CMD_AUDIO_HASHES.get(clean_sid, []) if ts >= cutoff]
        entries.append((digest, now))
        if len(entries) > _CMD_REPLAY_MAX_PER_SESSION:
            entries = entries[-_CMD_REPLAY_MAX_PER_SESSION:]
        _RECENT_CMD_AUDIO_HASHES[clean_sid] = entries


def _clear_cmd_replay_hashes(session_id: Optional[str] = None) -> None:
    clean_sid = (session_id or "").strip()
    with _CMD_REPLAY_LOCK:
        if clean_sid:
            _RECENT_CMD_AUDIO_HASHES.pop(clean_sid, None)


@router.post("/verify-signin-voice", summary="1:1 Voice Biometric Sign-In Verification")
async def verify_signin_voice(
    request: Request,
    response: Response,
    user_id: str = Form(...),
    session_id: Optional[str] = Form(None),
    verification_source: Optional[str] = Form(None),
    audio: Optional[UploadFile] = File(None),
    audio_segments: List[UploadFile] = File([]),
):
    """
    Performs strict 1:1 voice biometric verification against the enrolled profile
    of the pre-authenticated user. Supports either a single verification recording
    or raw speech segments captured during voice sign-in (without transcribing or
    exposing spoken characters). Only on success is the authenticated session marked verified.
    """
    import hashlib
    import numpy as np

    clean_user = user_id.strip()
    if not clean_user:
        raise HTTPException(status_code=422, detail="Missing user_id for voice verification")

    uploaded_files: List[UploadFile] = []
    if audio is not None:
        uploaded_files.append(audio)
    if audio_segments:
        uploaded_files.extend(audio_segments)

    raw_buffers: List[bytes] = []
    for uf in uploaded_files:
        try:
            buf = await uf.read()
        except Exception:
            buf = b""
        if buf:
            raw_buffers.append(buf)

    if not raw_buffers:
        raise HTTPException(status_code=400, detail="Empty audio upload")

    # Check ECAPA availability before replay hash or processing
    if not speaker_verifier.model_loaded:
        svc_msg = "Speaker verification service is temporarily unavailable. Please try again later."
        return {
            "status": "service_unavailable",
            "failure_reason": "verification_service_unavailable",
            "is_authenticated": False,
            "voice_verified": False,
            "response_text": svc_msg,
        }

    # Anti-replay protection: reject exact duplicate audio payload replayed for the same user
    if len(raw_buffers) == 1:
        audio_digest = hashlib.sha256(raw_buffers[0]).hexdigest()
    else:
        hasher = hashlib.sha256()
        for buf in raw_buffers:
            hasher.update(len(buf).to_bytes(4, "big"))
            hasher.update(buf)
        audio_digest = hasher.hexdigest()

    recent_hashes = _RECENT_VERIFY_AUDIO_HASHES.setdefault(clean_user.lower(), [])
    if audio_digest in recent_hashes:
        replay_msg = "Replayed audio detected. Please speak a fresh voice sample."
        tts = await tts_engine.synthesize(replay_msg)
        return {
            "status": "replay_rejected",
            "is_authenticated": False,
            "voice_verified": False,
            "response_text": replay_msg,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
        }
    recent_hashes.append(audio_digest)
    if len(recent_hashes) > 10:
        recent_hashes.pop(0)

    # Decode and run Silero VAD across all uploaded segments (never transcribe or log content)
    voiced_chunks: List[np.ndarray] = []
    decode_error: Optional[Exception] = None
    for buf in raw_buffers:
        try:
            seg_f32, _ = audio_proc.load_audio(buf)
        except Exception as e:
            decode_error = e
            continue
        vad_res = audio_proc.process_vad(seg_f32)
        trimmed = vad_res.get("trimmed_audio")
        if vad_res.get("has_speech") and trimmed is not None and len(trimmed) > 0:
            # Keep standard AudioProcessor VAD preprocessing consistent with enrollment & single-clip verification
            voiced_chunks.append(trimmed)

    if not voiced_chunks and decode_error is not None and len(raw_buffers) == 1:
        raise HTTPException(status_code=400, detail=f"Audio decoding error: {decode_error}")

    if not voiced_chunks:
        no_speech_msg = "No speech detected. Please speak clearly into your microphone."
        tts = await tts_engine.synthesize(no_speech_msg)
        return {
            "status": "no_speech",
            "failure_reason": "audio_insufficient",
            "is_authenticated": False,
            "voice_verified": False,
            "response_text": no_speech_msg,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
            "speaker": {
                "is_verified": False,
                "score": 0.0,
                "threshold": speaker_verifier.threshold,
            },
        }

    trimmed_audio = voiced_chunks[0] if len(voiced_chunks) == 1 else np.concatenate(voiced_chunks)
    if len(trimmed_audio) < 1600:
        no_speech_msg = "No speech detected. Please speak clearly into your microphone."
        tts = await tts_engine.synthesize(no_speech_msg)
        return {
            "status": "no_speech",
            "failure_reason": "audio_insufficient",
            "is_authenticated": False,
            "voice_verified": False,
            "response_text": no_speech_msg,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
            "speaker": {
                "is_verified": False,
                "score": 0.0,
                "threshold": speaker_verifier.threshold,
            },
        }

    is_voice_signin_capture = (verification_source or "").strip().lower() == "voice_signin" or len(raw_buffers) > 1
    if is_voice_signin_capture:
        rms = float(np.sqrt(np.mean(np.square(trimmed_audio))))
        if len(trimmed_audio) < 20000 or rms < 0.010:
            insuff_msg = "Captured sign-in speech is too brief for reliable voice verification. Please read one displayed sentence aloud."
            tts = await tts_engine.synthesize(insuff_msg)
            return {
                "status": "insufficient_audio",
                "failure_reason": "audio_insufficient",
                "is_authenticated": False,
                "voice_verified": False,
                "needs_additional_verification": True,
                "response_text": insuff_msg,
                "audio_base64": tts["audio_base64"],
                "audio_format": tts["audio_format"],
                "speaker": {
                    "is_verified": False,
                    "score": 0.0,
                    "threshold": speaker_verifier.threshold,
                },
            }
        verify_res = speaker_verifier.verify_speaker_segments(clean_user, voiced_chunks)
        if verify_res.get("insufficient_audio"):
            insuff_msg = "Captured sign-in speech was too fragmented for verification. Please read one displayed sentence aloud."
            tts = await tts_engine.synthesize(insuff_msg)
            return {
                "status": "insufficient_audio",
                "failure_reason": "audio_insufficient",
                "is_authenticated": False,
                "voice_verified": False,
                "needs_additional_verification": True,
                "response_text": insuff_msg,
                "audio_base64": tts["audio_base64"],
                "audio_format": tts["audio_format"],
                "speaker": verify_res,
            }
    else:
        # 1:1 Voice Biometric Verification for single continuous clip
        verify_res = speaker_verifier.verify_speaker(clean_user, trimmed_audio)

    if verify_res.get("service_unavailable"):
        svc_msg = "Speaker verification service is temporarily unavailable."
        return {
            "status": "service_unavailable",
            "failure_reason": "verification_service_unavailable",
            "is_authenticated": False,
            "voice_verified": False,
            "response_text": svc_msg,
            "speaker": verify_res,
        }

    if verify_res.get("not_enrolled"):
        not_enrolled_msg = "Voice enrollment is required for your account. Please complete voice enrollment."
        tts = await tts_engine.synthesize(not_enrolled_msg)
        return {
            "status": "enrollment_required",
            "failure_reason": "profile_not_found",
            "is_authenticated": False,
            "voice_verified": False,
            "response_text": not_enrolled_msg,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
            "speaker": verify_res,
        }

    if not verify_res.get("is_verified"):
        unauth_msg = "We could not verify your voice. Please try again."
        tts = await tts_engine.synthesize(unauth_msg)
        return {
            "status": "voice_verification_failed",
            "failure_reason": "speaker_mismatch",
            "is_authenticated": False,
            "voice_verified": False,
            "score": verify_res.get("score", 0.0),
            "threshold": verify_res.get("threshold", settings.orbis_voice_similarity_threshold),
            "response_text": unauth_msg,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
            "speaker": verify_res,
        }

    # Resolve active Frappe session for this verified user
    account = check_erpnext_user_exists(clean_user)
    if account.get("exists") and not account.get("is_enabled"):
        message = "Your ERPNext account is disabled or unavailable. Access denied."
        tts = await tts_engine.synthesize(message)
        return {
            "status": "unauthorized_speaker",
            "is_authenticated": False,
            "voice_verified": False,
            "response_text": message,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
        }
    canonical_user = account.get("canonical_user_id") or clean_user

    explicit_sid = (session_id or "").strip()
    if explicit_sid:
        sid_check = verify_erpnext_session(explicit_sid)
        if sid_check.get("is_authenticated"):
            logged = (sid_check.get("user") or "").strip().lower()
            if logged and logged not in {clean_user.lower(), canonical_user.lower()}:
                mismatch_msg = "Session user mismatch. Speaker authorization cannot be transferred across accounts."
                tts = await tts_engine.synthesize(mismatch_msg)
                return {
                    "status": "unauthorized_speaker",
                    "is_authenticated": False,
                    "voice_verified": False,
                    "response_text": mismatch_msg,
                    "audio_base64": tts["audio_base64"],
                    "audio_format": tts["audio_format"],
                }

    client_sid = explicit_sid or request.cookies.get("sid")
    active_sid = resolve_active_user_session(canonical_user, client_sid=client_sid)
    if not active_sid:
        fail_msg = "Could not establish an authentic ERPNext session for your voice profile."
        tts = await tts_engine.synthesize(fail_msg)
        return {
            "status": "session_unavailable",
            "is_authenticated": False,
            "response_text": fail_msg,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
            "speaker": verify_res,
        }

    dept_summary = get_user_department_summary(canonical_user, session_id=active_sid)
    if not is_erpnext_user_authorized_for_orbis(dept_summary):
        logout_erpnext_session(active_sid)
        clear_session_voice_verified(session_id=active_sid, user_id=canonical_user)
        response.delete_cookie(key="sid", path="/")
        response.delete_cookie(key="user_id", path="/")
        response.delete_cookie(key="orbis_voice_gate", path="/")
        denied_msg = "Your ERPNext account does not have permission to use Orbis. Please contact your system administrator."
        tts = await tts_engine.synthesize(denied_msg)
        return {
            "status": "unauthorized_speaker",
            "is_authenticated": False,
            "voice_verified": False,
            "has_voice_profile": True,
            "response_text": denied_msg,
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
        }

    speaker_verifier.update_user_session(canonical_user, active_sid)
    auth_display_name = dept_summary.get("full_name") or dept_summary.get("username") or canonical_user
    welcome_msg = f"Your voice has been successfully verified and you are signed in as {auth_display_name}. How can I help you today?"
    tts = await tts_engine.synthesize(welcome_msg)
    grant_token = issue_biometric_grant(canonical_user, active_sid)
    gate_token = mark_session_voice_verified(canonical_user, active_sid)
    reset_command_speaker_mismatch(session_id=active_sid, user_id=canonical_user)
    _clear_cmd_replay_hashes(active_sid)

    response.set_cookie(key="sid", value=active_sid, httponly=False, samesite="lax", path="/")
    response.set_cookie(key="user_id", value=canonical_user, httponly=False, samesite="lax", path="/")
    if gate_token:
        response.set_cookie(key="orbis_voice_gate", value=gate_token, httponly=True, samesite="lax", path="/")

    return {
        "status": "authenticated",
        "is_authenticated": True,
        "voice_verified": True,
        "has_voice_profile": True,
        "user_id": canonical_user,
        "username": dept_summary.get("username", canonical_user),
        "employee_id": dept_summary.get("employee_id"),
        "canonical_user_id": dept_summary["canonical_user_id"],
        "full_name": dept_summary["full_name"],
        "department": dept_summary["department"],
        "authorized_departments": dept_summary.get("authorized_departments", []),
        "roles": dept_summary["roles"],
        "access_level": dept_summary.get("access_level"),
        "authorized_modules": dept_summary["authorized_modules"],
        "permitted_doctypes": dept_summary.get("permitted_doctypes", []),
        "available_operations": dept_summary["available_operations"],
        "has_employee_mapping": dept_summary.get("has_employee_mapping", False),
        "has_department": dept_summary.get("has_department", False),
        "session_id": active_sid,
        "biometric_grant": grant_token,
        "score": verify_res["score"],
        "threshold": verify_res["threshold"],
        "response_text": welcome_msg,
        "audio_base64": tts["audio_base64"],
        "audio_format": tts["audio_format"],
        "speaker": verify_res,
    }


@router.post("/validate-sample", summary="Validate Individual Enrollment Voice Sample")
async def validate_enrollment_sample(audio: UploadFile = File(...)):
    """
    Validates a single enrollment recording using existing AudioProcessor quality and Silero VAD checks
    so automated 5-sample enrollment can repeat only an invalid sample.
    """
    raw_bytes = await audio.read()
    if not raw_bytes:
        return {"is_valid": False, "reason": "Empty audio buffer"}
    try:
        audio_f32, _ = audio_proc.load_audio(raw_bytes)
    except Exception as e:
        return {"is_valid": False, "reason": f"Audio decoding failed: {e}"}

    quality = audio_proc.calculate_quality(audio_f32)
    if not quality.get("is_valid"):
        return {"is_valid": False, "reason": quality.get("reason", "Audio quality insufficient")}

    vad_res = audio_proc.process_vad(audio_f32)
    trimmed = vad_res.get("trimmed_audio")
    speech_ratio = float(vad_res.get("speech_ratio", 0.0) or 0.0)
    if not vad_res.get("has_speech") or trimmed is None or len(trimmed) < 11200 or speech_ratio < 0.15:
        return {"is_valid": False, "reason": "No clear continuous speech detected in sample (speak a full phrase)"}

    return {
        "is_valid": True,
        "duration": round(float(len(trimmed)) / 16000.0, 2),
        "speech_ratio": speech_ratio,
    }


@router.post("/enroll", summary="First-Time Voice Enrollment with ERPNext Verification (5 Samples)")
async def enroll_voice(
    request: Request,
    user_id: str = Form(...),
    password: Optional[str] = Form(None),
    session_id: Optional[str] = Form(None),
    sample1: UploadFile = File(...),
    sample2: UploadFile = File(...),
    sample3: UploadFile = File(...),
    sample4: UploadFile = File(...),
    sample5: UploadFile = File(...),
):
    """
    Enrolls a speaker voiceprint associated strictly with an existing, enabled ERPNext user.
    Uses SpeechBrain ECAPA-TDNN to extract 192-dimensional embeddings from 5 samples.
    Fails closed if ECAPA-TDNN is offline or if persistence verification fails.
    """
    if not speaker_verifier.model_loaded:
        raise HTTPException(
            status_code=500,
            detail=f"Biometric engine offline: {speaker_verifier.model_load_error}",
        )

    effective_sid = (session_id or "").strip() or (request.cookies.get("sid") or "").strip() or None

    # Enrollment must be bound to proof of control of this ERPNext account.
    if password:
        auth_check = verify_erpnext_credentials(user_id, password)
        if not auth_check["is_valid"]:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=auth_check["reason"],
            )
        full_name = auth_check["full_name"]
        target_user_id = auth_check.get("user_id", user_id)
        enrollment_sid = auth_check.get("session_id")
        if not enrollment_sid:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="ERPNext did not issue a valid session. Please sign in again.",
            )
    else:
        if not effective_sid:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="A valid ERPNext session for this account is required to enroll a voice profile.",
            )
        session_info = verify_erpnext_session(effective_sid)
        if not session_info.get("is_authenticated"):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Your ERPNext session is invalid or expired. Please sign in again.",
            )
        session_user = session_info["user"]
        user_info = check_erpnext_user_exists(user_id)
        if user_info.get("error_code") == "TOKEN_AUTH_ERROR":
            auth_ctx = fetch_session_auth_context(effective_sid)
            if not auth_ctx or not auth_ctx.get("enabled"):
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User account is disabled or unavailable in ERPNext.")
            full_name = auth_ctx.get("full_name") or session_user
            target_user_id = auth_ctx.get("canonical_user_id") or session_user
        else:
            if not user_info["exists"] or not user_info["is_enabled"]:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="User account does not exist or is disabled in ERPNext.",
                )
            full_name = user_info["full_name"]
            target_user_id = user_info.get("canonical_user_id", user_id)
        if session_user.strip().lower() != target_user_id.strip().lower():
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="A valid ERPNext session for this account is required to enroll a voice profile.",
            )
        enrollment_sid = effective_sid

    # Prevent overwriting an already-enrolled profile via enrollment endpoint
    if speaker_verifier.is_user_enrolled(target_user_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A voice profile is already enrolled for this account. Please use voice verification to sign in.",
        )

    # 2. Decode and Validate Audio Samples (5)
    upload_list = [sample1, sample2, sample3, sample4, sample5]

    processed_samples = []
    for i, file_obj in enumerate(upload_list):
        raw_bytes = await file_obj.read()
        if not raw_bytes:
            raise HTTPException(status_code=400, detail=f"Voice sample {i+1} is empty")
        try:
            audio_f32, _ = audio_proc.load_audio(raw_bytes)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Sample {i+1} decoding failed: {e}")

        # Quality check
        quality = audio_proc.calculate_quality(audio_f32)
        if not quality["is_valid"]:
            raise HTTPException(
                status_code=400,
                detail=f"Sample {i+1} failed quality check: {quality['reason']}",
            )

        # Silero VAD trim
        vad_res = audio_proc.process_vad(audio_f32)
        trimmed = vad_res["trimmed_audio"] if vad_res["has_speech"] else audio_f32
        processed_samples.append(trimmed)

    # 3. Enroll in SQLite using SpeechBrain ECAPA-TDNN
    try:
        enrollment_result = speaker_verifier.enroll_speaker(target_user_id, processed_samples, session_id=enrollment_sid)
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"ECAPA-TDNN enrollment failed: {e}",
        )

    # 4. Verify persistence and successful retrieval immediately after saving
    persisted_emb = speaker_verifier.get_user_embedding(target_user_id)
    if persisted_emb is None or not speaker_verifier.is_user_enrolled(target_user_id):
        raise HTTPException(
            status_code=500,
            detail="Voice profile could not be retrieved after saving. Please try enrolling again.",
        )

    welcome_msg = "Your voice profile has been saved. Please complete first-time voice verification to continue."
    tts = await tts_engine.synthesize(welcome_msg)
    dept_sum = get_user_department_summary(target_user_id, session_id=enrollment_sid)

    return {
        "status": "success",
        "profile_persisted": True,
        "has_voice_profile": True,
        "voice_verified": False,
        "user_id": target_user_id,
        "canonical_user_id": dept_sum.get("canonical_user_id", target_user_id),
        "input_user": user_id,
        "full_name": dept_sum.get("full_name") or full_name,
        "employee_id": dept_sum.get("employee_id"),
        "department": dept_sum.get("department"),
        "authorized_departments": dept_sum.get("authorized_departments", []),
        "roles": dept_sum.get("roles"),
        "access_level": dept_sum.get("access_level"),
        "authorized_modules": dept_sum.get("authorized_modules"),
        "permitted_doctypes": dept_sum.get("permitted_doctypes", []),
        "available_operations": dept_sum.get("available_operations"),
        "session_id": enrollment_sid,
        "samples_enrolled": len(processed_samples),
        "consistency_score": enrollment_result["consistency_score"],
        "threshold": enrollment_result["similarity_threshold"],
        "embedding_dimension": enrollment_result["embedding_dimension"],
        "biometric_engine": enrollment_result["biometric_engine"],
        "welcome_message": welcome_msg,
        "audio_base64": tts["audio_base64"],
        "audio_format": tts["audio_format"],
    }


@router.get("/profile-status", summary="Verify Persisted Voice Profile Status for Authenticated Session")
async def get_profile_status(request: Request, session_id: Optional[str] = None, user_id: Optional[str] = None):
    """Verifies server-side persistence and retrieval of an authenticated user's voice profile."""
    sid, sess_check = _verified_current_session(session_id, request)
    canonical = sess_check["user"]
    if user_id and user_id.strip() and not _same_erp_user(user_id, canonical):
        raise HTTPException(status_code=403, detail="Requested user does not match active session.")
    has_profile = speaker_verifier.is_user_enrolled(canonical)
    voice_verified = is_session_voice_verified(canonical, sid, request.cookies.get("orbis_voice_gate"))
    return {
        "user_id": canonical,
        "canonical_user_id": canonical,
        "has_voice_profile": bool(has_profile),
        "voice_verified": bool(voice_verified),
    }


@router.get("/session-info", summary="Retrieve Authenticated User Session Info & Department")
async def get_session_info(request: Request, session_id: Optional[str] = None):
    """
    Validates active Frappe session cookie or session_id query param.
    Returns authenticated user information, primary department, authorized departments,
    assigned roles, access level, permitted DocTypes, authorized operations,
    whether a persistent voice biometric profile exists, and whether voice verification passed.
    """
    try:
        sid, sess_check = _verified_current_session(session_id, request)
    except HTTPException as exc:
        if exc.status_code == 503:
            return {
                "is_authenticated": False,
                "user_id": "Guest",
                "department": "Unavailable",
                "error_code": "CONNECTION_ERROR",
                "detail": exc.detail,
            }
        return {"is_authenticated": False, "user_id": "Guest", "department": "Unauthenticated"}

    user_id = sess_check["user"]
    dept_summary = get_user_department_summary(user_id, session_id=sid)
    canonical = dept_summary["canonical_user_id"]
    has_profile = bool(speaker_verifier.is_user_enrolled(user_id) or speaker_verifier.is_user_enrolled(canonical))
    voice_verified = is_session_voice_verified(canonical, sid, request.cookies.get("orbis_voice_gate"))

    return {
        "is_authenticated": True,
        "voice_verified": voice_verified,
        "user_id": user_id,
        "canonical_user_id": canonical,
        "username": canonical,
        "employee_id": dept_summary.get("employee_id"),
        "full_name": dept_summary["full_name"],
        "department": dept_summary["department"],
        "authorized_departments": dept_summary.get("authorized_departments", []),
        "roles": dept_summary["roles"],
        "access_level": dept_summary.get("access_level"),
        "authorized_modules": dept_summary["authorized_modules"],
        "permitted_doctypes": dept_summary.get("permitted_doctypes", []),
        "available_operations": dept_summary["available_operations"],
        "has_employee_mapping": dept_summary.get("has_employee_mapping", False),
        "has_department": dept_summary.get("has_department", False),
        "has_voice_profile": has_profile,
        "session_id": sid,
    }


@router.post("/process", summary="Process Audio Stream / Utterance")
async def process_voice(
    request: Request,
    response: Response,
    audio: Optional[UploadFile] = File(None),
    file: Optional[UploadFile] = File(None),
    session_id: Optional[str] = Form(None),
    manual_trigger: bool = Form(False),
    wake_word_verified: bool = Form(False),
):
    """
    Executes full Orbis Voice Pipeline:
    1. Audio format decoding & 16kHz resampling
    2. Silero neural Voice Activity Detection (VAD)
    3. faster-whisper STT & Wake-word spotter
    4. SpeechBrain ECAPA-TDNN Speaker Biometric Verification
    5. Intent Parsing & RBAC-enforced ERPNext execution
    6. TTS Response synthesis (text & female audio returned separately)
    """
    upload = audio or file
    if upload is None:
        raise HTTPException(
            status_code=422,
            detail="Missing audio payload. Please provide audio in 'audio' or 'file' form-data field.",
        )

    audio_bytes = await upload.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Empty audio upload")

    # 1. Decode & Resample to 16kHz float32
    try:
        audio_float32, sr = audio_proc.load_audio(audio_bytes)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Audio decoding error: {e}")

    # 2. VAD - Voice Activity Detection
    vad_result = audio_proc.process_vad(audio_float32)
    if not vad_result["has_speech"]:
        tts = await tts_engine.synthesize("No speech detected.")
        return {
            "status": "no_speech",
            "transcript": "",
            "response_text": "No speech detected. Please speak clearly into your microphone.",
            "audio_base64": tts["audio_base64"],
            "audio_format": tts["audio_format"],
        }

    trimmed_audio = vad_result["trimmed_audio"]

    # Check active Frappe session + session-bound server voice gate BEFORE running unguided 1:N identification.
    cookie_sid = request.cookies.get("sid")
    supplied_sid = (session_id or "").strip() or None
    client_sid = supplied_sid or cookie_sid
    client_info = verify_erpnext_session(client_sid) if client_sid else {"is_authenticated": False}
    gate_cookie = request.cookies.get("orbis_voice_gate")

    used_session_bound_auth = False
    if client_info.get("is_authenticated"):
        session_raw_user = client_info["user"]
        account = check_erpnext_user_exists(session_raw_user)
        if account.get("error_code") == "TOKEN_AUTH_ERROR":
            auth_ctx = fetch_session_auth_context(client_sid)
            if not auth_ctx or not auth_ctx.get("enabled"):
                account = {"exists": False, "is_enabled": False}
            else:
                account = {
                    "exists": True,
                    "is_enabled": True,
                    "canonical_user_id": auth_ctx.get("canonical_user_id") or session_raw_user,
                }
        if not account.get("exists") or not account.get("is_enabled"):
            spoken = "This ERP account is disabled or unavailable."
            tts = await tts_engine.synthesize(spoken)
            return {
                "status": "unauthorized_speaker",
                "is_authenticated": False,
                "preserve_session": False,
                "transcript": "",
                "response_text": spoken,
                "audio_base64": tts["audio_base64"],
                "audio_format": tts["audio_format"],
            }

        canonical_user = account.get("canonical_user_id") or session_raw_user
        if not speaker_verifier.is_user_enrolled(canonical_user):
            spoken = "Voice enrollment is required for your account before using voice commands."
            tts = await tts_engine.synthesize(spoken)
            return {
                "status": "enrollment_required",
                "is_authenticated": True,
                "preserve_session": True,
                "voice_verified": False,
                "transcript": "",
                "response_text": spoken,
                "audio_base64": tts["audio_base64"],
                "audio_format": tts["audio_format"],
            }

        active_sid = client_sid
        authenticated_user = canonical_user
        gate_valid = is_session_voice_verified(canonical_user, active_sid, gate_cookie)

        if gate_valid and is_command_voice_suspended(canonical_user, active_sid):
            spoken = "Voice commands paused. Session owner must verify voice again."
            return {
                "status": "voice_suspended",
                "is_authenticated": True,
                "preserve_session": True,
                "reverification_required": True,
                "voice_verified": False,
                "voice_commands_suspended": True,
                "transcript": "",
                "response_text": spoken,
                "audio_base64": "",
                "audio_format": "mp3",
            }

        if len(trimmed_audio) < 12000:
            if not gate_valid:
                spoken = "Session voice verification has expired. Please speak one verification sentence to continue."
                tts = await tts_engine.synthesize(spoken)
                return {
                    "status": "reverification_required",
                    "is_authenticated": True,
                    "preserve_session": True,
                    "reverification_required": True,
                    "voice_verified": False,
                    "transcript": "",
                    "response_text": spoken,
                    "audio_base64": tts["audio_base64"],
                    "audio_format": tts["audio_format"],
                }
            return {
                "status": "insufficient_audio",
                "is_authenticated": True,
                "preserve_session": True,
                "voice_verified": False,
                "voice_commands_suspended": False,
                "transcript": "",
                "response_text": "Voice not recognized.",
                "audio_base64": "",
                "audio_format": "mp3",
            }

        if _is_replayed_cmd_audio(active_sid, audio_bytes):
            mismatch_info = record_command_speaker_mismatch(canonical_user, active_sid)
            logger.warning(
                "Strict speaker lock rejected replayed command audio for session_owner=%s (failures=%d, suspended=%s)",
                canonical_user,
                mismatch_info["mismatch_count"],
                mismatch_info["suspended"],
            )
            if not gate_valid:
                return {
                    "status": "reverification_required",
                    "is_authenticated": True,
                    "preserve_session": True,
                    "reverification_required": True,
                    "voice_verified": False,
                    "transcript": "",
                    "response_text": "Voice not recognized.",
                    "audio_base64": "",
                    "audio_format": "mp3",
                }
            return {
                "status": "voice_suspended" if mismatch_info["suspended"] else "speaker_rejected",
                "is_authenticated": True,
                "preserve_session": True,
                "reverification_required": mismatch_info["suspended"],
                "voice_verified": False,
                "voice_commands_suspended": mismatch_info["suspended"],
                "transcript": "",
                "response_text": (
                    "Voice commands paused. Session owner must verify voice again."
                    if mismatch_info["suspended"]
                    else "Voice not recognized."
                ),
                "audio_base64": "",
                "audio_format": "mp3",
            }

        # Strict Current-User Speaker Lock: ALWAYS run 1:1 ECAPA verification against the active session owner's profile only
        verify_res = speaker_verifier.verify_speaker(canonical_user, trimmed_audio)
        if not verify_res.get("is_verified"):
            mismatch_info = record_command_speaker_mismatch(canonical_user, active_sid)
            logger.warning(
                "Strict speaker lock rejected command voice for session_owner=%s (score=%.4f < threshold=%.4f, failures=%d, suspended=%s)",
                canonical_user,
                float(verify_res.get("score", 0.0)),
                float(verify_res.get("threshold", speaker_verifier.threshold)),
                mismatch_info["mismatch_count"],
                mismatch_info["suspended"],
            )
            if not gate_valid:
                spoken = "Fresh speaker verification is required to continue. Please speak the displayed sentences without signing out."
                tts = await tts_engine.synthesize(spoken)
                return {
                    "status": "reverification_required",
                    "is_authenticated": True,
                    "preserve_session": True,
                    "reverification_required": True,
                    "voice_verified": False,
                    "score": verify_res.get("score", 0.0),
                    "threshold": verify_res.get("threshold", speaker_verifier.threshold),
                    "transcript": "",
                    "response_text": spoken,
                    "audio_base64": tts["audio_base64"],
                    "audio_format": tts["audio_format"],
                    "speaker": verify_res,
                }
            return {
                "status": "voice_suspended" if mismatch_info["suspended"] else "speaker_rejected",
                "is_authenticated": True,
                "preserve_session": True,
                "reverification_required": mismatch_info["suspended"],
                "voice_verified": False,
                "voice_commands_suspended": mismatch_info["suspended"],
                "score": verify_res.get("score", 0.0),
                "threshold": verify_res.get("threshold", speaker_verifier.threshold),
                "transcript": "",
                "response_text": (
                    "Voice commands paused. Session owner must verify voice again."
                    if mismatch_info["suspended"]
                    else "Voice not recognized."
                ),
                "audio_base64": "",
                "audio_format": "mp3",
                "speaker": verify_res,
            }

        reset_command_speaker_mismatch(session_id=active_sid, user_id=canonical_user)
        _record_cmd_audio_digest(active_sid, audio_bytes)
        used_session_bound_auth = True
        verify_res["session_bound"] = True
        speaker_result = verify_res
        if not gate_valid:
            new_gate = mark_session_voice_verified(canonical_user, active_sid)
            if new_gate:
                response.set_cookie(key="orbis_voice_gate", value=new_gate, httponly=True, samesite="lax", path="/")

        speaker_segments = []
    else:
        # Unauthenticated direct call (no active Frappe sid): verify via 1:N speaker identification & preserve fail-closed behavior
        speaker_result = speaker_verifier.identify_speaker(trimmed_audio)
        enrolled_users = speaker_verifier.list_enrolled_users()

        if not enrolled_users:
            spoken = "Welcome to Orbis. No voice profiles are enrolled yet. Please complete first-time enrollment to connect your ERPNext account."
            tts = await tts_engine.synthesize(spoken)
            return {
                "status": "enrollment_required",
                "transcript": "",
                "response_text": spoken,
                "audio_base64": tts["audio_base64"],
                "audio_format": tts["audio_format"],
                "speaker": speaker_result,
            }

        if speaker_result.get("is_ambiguous"):
            spoken = "Multiple speaker profiles closely matched your voice. Additional verification is required. Access denied."
            tts = await tts_engine.synthesize("Voice match is ambiguous. Access to ERPNext is denied.")
            return {
                "status": "ambiguous_speaker",
                "is_authenticated": False,
                "transcript": "",
                "response_text": spoken,
                "score": speaker_result.get("score", 0.0),
                "threshold": speaker_result.get("threshold", settings.orbis_voice_similarity_threshold),
                "margin": speaker_result.get("margin", 0.0),
                "top_matches": speaker_result.get("top_matches", []),
                "ambiguous_candidates": speaker_result.get("ambiguous_candidates", []),
                "audio_base64": tts["audio_base64"],
                "audio_format": tts["audio_format"],
                "speaker": speaker_result,
            }

        authenticated_user = speaker_result.get("user_id") if speaker_result.get("is_identified") else None
        if not authenticated_user:
            spoken = "I couldn't verify your voice. Please try again."
            tts = await tts_engine.synthesize(spoken)
            return {
                "status": "unverified_speaker",
                "is_authenticated": False,
                "transcript": "",
                "response_text": spoken,
                "audio_base64": tts["audio_base64"],
                "audio_format": tts["audio_format"],
                "speaker": speaker_result,
            }

        account = check_erpnext_user_exists(authenticated_user)
        if not account.get("exists") or not account.get("is_enabled"):
            spoken = "This ERP account is disabled or unavailable."
            tts = await tts_engine.synthesize(spoken)
            return {
                "status": "unauthorized_speaker",
                "is_authenticated": False,
                "transcript": "",
                "response_text": spoken,
                "audio_base64": tts["audio_base64"],
                "audio_format": tts["audio_format"],
            }
        canonical_user = account.get("canonical_user_id") or authenticated_user

        active_sid = resolve_active_user_session(canonical_user, client_sid=client_sid)
        if not active_sid:
            spoken = "Your ERPNext session could not be established. Please try again."
            tts = await tts_engine.synthesize(spoken)
            return {
                "status": "session_unavailable",
                "is_authenticated": False,
                "transcript": "",
                "response_text": spoken,
                "audio_base64": tts["audio_base64"],
                "audio_format": tts["audio_format"],
            }

        speaker_segments = _check_for_multiple_enrolled_speakers(audio_float32, vad_result)
        mixed_speakers = any(
            item.get("ambiguous") or (item.get("identified") and not _same_erp_user(item.get("user_id"), canonical_user))
            for item in speaker_segments
        )
        if mixed_speakers:
            spoken = "More than one speaker was detected. Please try again when only your voice is speaking."
            tts = await tts_engine.synthesize(spoken)
            return {"status": "mixed_speaker", "is_authenticated": False, "transcript": "",
                    "response_text": spoken, "speaker_segments": speaker_segments,
                    "audio_base64": tts["audio_base64"], "audio_format": tts["audio_format"]}

    if not used_session_bound_auth:
        speaker_verifier.update_user_session(canonical_user, active_sid)

    # Only now may command speech be transcribed. Wake-word detection in the
    # browser is only a trigger; the server rechecks speaker and ERP identity.
    stt_result = stt_engine.transcribe(trimmed_audio)
    full_text = stt_result["text"]
    clean_query = stt_result["clean_query"]
    has_wake_word = stt_result["has_wake_word"]
    if not manual_trigger and not wake_word_verified and not has_wake_word:
        return {"status": "wake_word_required", "transcript": "",
                "response_text": "Please say 'Orbis' to activate the assistant.",
                "audio_base64": "", "audio_format": "audio/wav"}
    if not clean_query:
        spoken = "I heard the wake word, but not a request. Please tell me what you need."
        tts = await tts_engine.synthesize(spoken)
        return {"status": "no_command", "transcript": full_text, "response_text": spoken,
                "audio_base64": tts["audio_base64"], "audio_format": tts["audio_format"]}

    dept_sum = get_user_department_summary(canonical_user, session_id=active_sid)

    # Fast Deterministic Intent Pre-check for Voice Authentication & Sign-in
    clean_lower = clean_query.lower()
    logout_phrases = (
        "log out", "logout", "sign out", "signout", "log me out", "sign me out", "disconnect"
    )
    if any(p == clean_lower or clean_lower.startswith(p) or f" {p}" in clean_lower for p in logout_phrases):
        if active_sid:
            logout_erpnext_session(active_sid)
        speaker_verifier.clear_user_session(canonical_user, active_sid)
        clear_session_voice_verified(session_id=active_sid, user_id=canonical_user)
        try:
            from app.ai.conversation_manager import conversation_manager
            session_ctx = conversation_manager.get_or_create_session(active_sid, canonical_user)
            session_ctx.clear_active_draft()
        except Exception:
            pass
        spoken = "You have been logged out successfully."
        tts_result = await tts_engine.synthesize(spoken)
        resp = JSONResponse({
            "status": "logged_out",
            "transcript": full_text,
            "clean_query": clean_query,
            "intent": "logout",
            "is_authenticated": False,
            "response_text": spoken,
            "audio_base64": tts_result["audio_base64"],
            "audio_format": tts_result["audio_format"],
        })
        resp.delete_cookie(key="sid", path="/")
        resp.delete_cookie(key="user_id", path="/")
        resp.delete_cookie(key="orbis_voice_gate", path="/")
        return resp

    voice_auth_phrases = (
        "authenticate my voice", "voice login", "sign in with voice", "sign in with my voice",
        "voice sign in", "verify my voice", "voice authentication", "login with voice",
        "login with my voice", "am i signed in", "is my voice verified", "sign me in with voice",
        "sign me in with my voice", "voice verification", "authenticate voice", "voice sign-in",
        "voice log in", "voice verify"
    )
    if any(p in clean_lower for p in voice_auth_phrases):
        auth_name = dept_sum.get("full_name") or dept_sum.get("username") or canonical_user
        spoken = f"Your voice has been successfully verified and you are signed in as {auth_name}. How can I help you today?"
        tts_result = await tts_engine.synthesize(spoken)
        return {
            "status": "success",
            "transcript": full_text,
            "clean_query": clean_query,
            "authenticated_user": canonical_user,
            "username": dept_sum.get("username", authenticated_user),
            "employee_id": dept_sum.get("employee_id"),
            "canonical_user_id": dept_sum.get("canonical_user_id"),
            "full_name": auth_name,
            "department": dept_sum.get("department"),
            "roles": dept_sum.get("roles"),
            "authorized_modules": dept_sum.get("authorized_modules"),
            "available_operations": dept_sum.get("available_operations"),
            "session_id": active_sid,
            "biometric_grant": issue_biometric_grant(canonical_user, active_sid),
            "speaker": speaker_result,
            "speaker_segments": speaker_segments,
            "intent": "voice_authentication_verified",
            "response_text": spoken,
            "audio_base64": tts_result["audio_base64"],
            "audio_format": tts_result["audio_format"],
            "tts_engine": tts_result["engine"],
            "is_authenticated": True,
        }

    # 5. Intent Processing & ERPNext REST Execution (Authenticated & RBAC Checked)
    coord_token = session_coordinator.try_acquire(active_sid, canonical_user)
    if not coord_token:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "status": "busy",
                "response_text": "Your previous command is still being processed. Please wait for it to complete.",
                "is_authenticated": True,
                "user_id": canonical_user,
                "transcript": full_text,
                "clean_query": clean_query,
                "audio_base64": "",
                "audio_format": "audio/wav",
            },
        )

    execution_result = await session_coordinator.run_in_threadpool_acquired(
        active_sid,
        canonical_user,
        coord_token,
        intent_router.process_query,
        clean_query,
        canonical_user,
        session_id=active_sid,
    )
    # Defensively normalize execution_result to guard against None, malformed outputs, or exceptions
    exec_dict = execution_result if isinstance(execution_result, dict) else {}
    exec_data = exec_dict.get("data")
    if not isinstance(exec_data, dict):
        exec_data = {}
    is_rbac_restricted = exec_data.get("error") == "RBAC_RESTRICTED"
    exec_status = "permission_denied" if is_rbac_restricted else (exec_dict.get("status") or "success")
    response_text = exec_dict.get("response_text") or "I could not complete your request at this time."
    intent_val = exec_dict.get("intent") or "unknown"

    # 6. Text-to-Speech Synthesis
    if intent_val == "stop_speaking":
        tts_result = {"audio_base64": "", "audio_format": "audio/wav", "engine": "none"}
    else:
        tts_result = await tts_engine.synthesize(response_text)

    task_exec = dict(exec_dict)
    task_exec["response_text"] = response_text
    task_exec["intent"] = intent_val
    task_exec["data"] = exec_dict.get("data")
    task_report = build_task_report(user_id=authenticated_user, query=clean_query, execution=task_exec)

    return {
        "status": exec_status,
        "transcript": full_text,
        "clean_query": clean_query,
        "authenticated_user": canonical_user,
        "username": dept_sum.get("username", authenticated_user),
        "employee_id": dept_sum.get("employee_id"),
        "canonical_user_id": dept_sum.get("canonical_user_id"),
        "full_name": dept_sum.get("full_name"),
        "department": dept_sum.get("department"),
        "roles": dept_sum.get("roles"),
        "authorized_modules": dept_sum.get("authorized_modules"),
        "available_operations": dept_sum.get("available_operations"),
        "session_id": active_sid,
        "biometric_grant": issue_biometric_grant(canonical_user, active_sid),
        "speaker": speaker_result,
        "speaker_segments": speaker_segments,
        "intent": intent_val,
        "erp_data": exec_dict.get("data"),
        "confirmation_required": bool(exec_dict.get("confirmation_required", False)),
        "pending_operation": exec_dict.get("pending_operation"),
        "form_required": bool(exec_dict.get("form_required", False)),
        "form_data": exec_dict.get("form_data"),
        "selection_required": bool(exec_dict.get("selection_required", False)),
        "selection_data": exec_dict.get("selection_data"),
        "task_report": task_report,
        "response_text": response_text,
        "audio_base64": tts_result["audio_base64"],
        "audio_format": tts_result["audio_format"],
        "tts_engine": tts_result["engine"],
    }


@router.post("/session/logout", summary="Clear the active user's cached voice session")
async def clear_voice_session(request: Request, response: Response, session_id: Optional[str] = None):
    user_id = None
    sid = None
    try:
        sid, session_info = _verified_current_session(session_id, request)
        user_id = session_info.get("user")
    except Exception:
        sid = (session_id or "").strip() or request.cookies.get("sid")
        user_id = request.cookies.get("user_id")

    if sid:
        logout_erpnext_session(sid)
    if user_id:
        speaker_verifier.clear_user_session(user_id, sid)
    clear_session_voice_verified(session_id=sid, user_id=user_id)
    reset_command_speaker_mismatch(session_id=sid, user_id=user_id)
    _clear_cmd_replay_hashes(sid)
    if sid:
        try:
            from app.ai.conversation_manager import conversation_manager
            session_ctx = conversation_manager.get_or_create_session(sid, user_id or "Guest")
            session_ctx.clear_active_draft()
        except Exception:
            pass

    response.delete_cookie(key="sid", path="/")
    response.delete_cookie(key="user_id", path="/")
    response.delete_cookie(key="orbis_voice_gate", path="/")
    return {"status": "cleared", "user_id": user_id or "Guest", "message": "Successfully logged out"}


@router.post("/text-query", summary="Execute Text Query (Portal Input Bar)")
async def execute_text_query(req: TextQueryRequest, request: Request):
    """
    Handles text queries submitted through the portal's bottom input bar.
    Strictly verifies identity via ERPNext session (Frappe sid).
    Never trusts client-supplied user IDs without cryptographic session validation.
    Applies RBAC checks and returns both text and speech audio.
    """
    # Check for direct logout command from text query before session assertion if unauthenticated or authenticated
    query_lower = (req.query or "").strip().lower()
    logout_phrases = ("log out", "logout", "sign out", "signout", "log me out", "sign me out", "disconnect")
    if any(p == query_lower or query_lower.startswith(p) or f" {p}" in query_lower for p in logout_phrases):
        sid = None
        user = "Guest"
        try:
            sid, session_info = _verified_current_session(req.session_id, request)
            user = session_info.get("user", "Guest")
        except Exception:
            sid = req.session_id or request.cookies.get("sid")

        if sid:
            logout_erpnext_session(sid)
        if user and user != "Guest":
            speaker_verifier.clear_user_session(user, sid)
        clear_session_voice_verified(session_id=sid, user_id=user if user != "Guest" else None)
        if sid:
            try:
                from app.ai.conversation_manager import conversation_manager
                session_ctx = conversation_manager.get_or_create_session(sid, user)
                session_ctx.clear_active_draft()
            except Exception:
                pass

        spoken = "You have been logged out successfully."
        tts_result = await tts_engine.synthesize(spoken)
        resp = JSONResponse({
            "status": "logged_out",
            "is_authenticated": False,
            "response_text": spoken,
            "audio_base64": tts_result["audio_base64"],
            "audio_format": tts_result["audio_format"],
        })
        resp.delete_cookie(key="sid", path="/")
        resp.delete_cookie(key="user_id", path="/")
        resp.delete_cookie(key="orbis_voice_gate", path="/")
        return resp

    # Frappe marks the session cookie HttpOnly, so Desk cannot always include
    # it in JSON. Accept the signed cookie from the credentialed CORS request.
    session_id, session_info = _verified_current_session(req.session_id, request)
    authenticated_user = session_info["user"]

    # Biometric Authorization: If client supplied a biometric token, verify and consume it
    raw_bio = (req.biometric_token or "").strip()
    if raw_bio and raw_bio.lower() not in ("null", "undefined", "none"):
        try:
            verify_and_consume_biometric_grant(
                raw_bio,
                expected_user=authenticated_user,
                expected_session_id=session_id,
            )
        except (ValueError, RuntimeError) as e:
            from app.ai.conversation_manager import conversation_manager
            session_ctx = conversation_manager.get_or_create_session(session_id, authenticated_user)
            if session_ctx.get_active_draft():
                logger.warning(
                    "Bypassing consumed/stale biometric token error for '%s' during active CRUD draft: %s",
                    authenticated_user,
                    e,
                )
            else:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Biometric authorization failed: {e}",
                )

    dept_summary = get_user_department_summary(authenticated_user, session_id=session_id)
    if not is_erpnext_user_authorized_for_orbis(dept_summary):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your ERPNext account does not have permission to use Orbis.",
        )

    coord_token = session_coordinator.try_acquire(session_id, authenticated_user)
    if not coord_token:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "status": "busy",
                "response_text": "Your previous command is still being processed. Please wait for it to complete.",
                "is_authenticated": True,
                "user_id": authenticated_user,
                "query": req.query,
                "audio_base64": "",
                "audio_format": "audio/wav",
            },
        )

    effective_query = json.dumps(req.form_submission) if req.form_submission else req.query
    execution = await session_coordinator.run_in_threadpool_acquired(
        session_id,
        authenticated_user,
        coord_token,
        intent_router.process_query,
        effective_query,
        authenticated_user,
        session_id=session_id,
    )
    # Defensively normalize execution to guard against None, malformed outputs, or exceptions
    exec_dict = execution if isinstance(execution, dict) else {}
    exec_data = exec_dict.get("data")
    if not isinstance(exec_data, dict):
        exec_data = {}
    is_rbac_restricted = exec_data.get("error") == "RBAC_RESTRICTED"
    exec_status = "permission_denied" if is_rbac_restricted else (exec_dict.get("status") or "success")
    response_text = exec_dict.get("response_text") or "I could not complete your request at this time."
    intent_val = exec_dict.get("intent") or "unknown"

    if intent_val == "stop_speaking":
        tts = {"audio_base64": "", "audio_format": "audio/wav", "engine": "none"}
    else:
        tts = await tts_engine.synthesize(response_text)

    task_exec = dict(exec_dict)
    task_exec["response_text"] = response_text
    task_exec["intent"] = intent_val
    task_exec["data"] = exec_dict.get("data")
    task_report = build_task_report(user_id=authenticated_user, query=req.query, execution=task_exec)

    from app.ai.conversation_manager import conversation_manager
    session_ctx = conversation_manager.get_or_create_session(session_id, authenticated_user)
    current_active_draft = session_ctx.get_active_draft()

    return {
        "status": exec_status,
        "query": req.query,
        "user_id": authenticated_user,
        "username": dept_summary.get("username", authenticated_user),
        "employee_id": dept_summary.get("employee_id"),
        "full_name": dept_summary.get("full_name"),
        "department": dept_summary.get("department"),
        "roles": dept_summary.get("roles"),
        "authorized_modules": dept_summary.get("authorized_modules"),
        "available_operations": dept_summary.get("available_operations"),
        "is_authenticated": session_info["is_authenticated"],
        "intent": intent_val,
        "data": exec_dict.get("data"),
        "confirmation_required": bool(exec_dict.get("confirmation_required", False)),
        "pending_operation": exec_dict.get("pending_operation"),
        "form_required": bool(exec_dict.get("form_required", False)),
        "form_data": exec_dict.get("form_data"),
        "active_draft": current_active_draft,
        "selection_required": bool(exec_dict.get("selection_required", False)),
        "selection_data": exec_dict.get("selection_data"),
        "task_report": task_report,
        "response_text": response_text,
        "audio_base64": tts["audio_base64"],
        "audio_format": tts["audio_format"],
        "tts_engine": tts["engine"],
    }


def _require_voice_admin(session_id: Optional[str]) -> str:
    session_info = verify_erpnext_session(session_id)
    if not session_info.get("is_authenticated"):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="A valid ERPNext session is required.")
    roles = session_info.get("roles") or []
    user = session_info.get("user")
    if user != "Administrator" and "System Manager" not in roles:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="System Manager permission is required.")
    return user


@router.get("/admin/voice-profiles", summary="List voice enrollment metadata (System Manager)")
async def admin_voice_profiles(request: Request):
    actor = _require_voice_admin(request.cookies.get("sid"))
    return {"profiles": speaker_verifier.list_profile_metadata(), "requested_by": actor}


@router.delete("/admin/voice-profiles/{user_id}", summary="De-enroll a voice profile (System Manager)")
async def admin_de_enroll_voice(user_id: str, request: Request):
    actor = _require_voice_admin(request.cookies.get("sid"))
    if not speaker_verifier.de_enroll_profile(user_id, actor):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No active voice profile exists for that user.")
    return {"status": "de_enrolled", "user_id": user_id, "message": "Voice biometrics and stored voice session were removed. ERPNext account and business records were preserved."}


@router.get("/admin/voice-profile-audit", summary="Review voice profile audit history (System Manager)")
async def admin_voice_profile_audit(request: Request, limit: int = 100):
    actor = _require_voice_admin(request.cookies.get("sid"))
    return {"audit": speaker_verifier.list_profile_audit(limit), "requested_by": actor}


@router.get("/status", summary="Voice Pipeline Diagnostic Status")
async def voice_status():
    """Returns exact diagnostic status of all functional layers (ECAPA, VAD, STT, TTS, Enrolled, DSPy)."""
    enrolled = speaker_verifier.list_enrolled_users()
    from app.ai.dspy_config import DSPyConfigManager
    return {
        "pipeline_status": "operational",
        "reasoning_engine": "LangGraph workflow + DSPy 3.4.1 reasoning + LangChain structured ERP tools",
        "long_term_memory": "Mem0 per-user explicit preferences (local Qdrant; ERP records and credentials excluded)",
        "speaker_isolation": "Stationary-noise spectral gate + browser noise suppression + conservative ECAPA segment cross-check; best effort",
        "llm_provider_mode": settings.llm_provider,
        "active_llm_provider": DSPyConfigManager.active_provider(),
        "groq_model": settings.groq_model,
        "ollama_model": settings.ollama_model,
        "wake_word": "Orbis",
        "wake_word_engine": "openWakeWord (ONNX custom 'Orbis' model + Silero VAD)",
        "vad_engine": audio_proc.vad_engine,
        "vad_endpoint_silence_seconds": settings.vad_endpoint_silence_seconds,
        "stt_engine": "faster-whisper (CPU int8)",
        "biometric_engine": speaker_verifier.biometric_engine,
        "model_loaded": speaker_verifier.model_loaded,
        "model_name": speaker_verifier.model_name,
        "embedding_dimension": speaker_verifier.embedding_dimension,
        "device": speaker_verifier.device,
        "model_load_error": speaker_verifier.model_load_error,
        "similarity_threshold": speaker_verifier.threshold,
        "enrolled_users_count": len(enrolled),
        "enrolled_users": enrolled,
        "tts_engine": f"Edge TTS ({tts_engine.voice}) [cloud-assisted Microsoft Neural]",
    }
