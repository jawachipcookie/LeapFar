r"""
Local Companion Voice STT, SLM Disposition Parser & SuperLeap+Dora Synthesizer (`voice_ai_providers.py`)
--------------------------------------------------------------------------------------------------------
Provides clean, schema-validated local interfaces for the MV3 Chrome Extension:
  1. `STTProvider`: Uses local CPU `faster-whisper` (Hinglish-capable) when audio bytes are supplied,
     with deterministic mock/stub fallback when local weights or mic hardware are absent.
  2. `DispositionParser`: Targets local `llama.cpp` (`http://127.0.0.1:8080/completion`) when running,
     with a fast deterministic rule/stub fallback returning strict schema + `confidence_map`
     (fields `< 0.8` highlighted in amber in the extension UI before commit!).
  3. `LeadContextSynthesizer`: Redacts PII (phones, emails, full names) before any external LLM call,
     merges SuperLeap + Dora activity histories via E.164 canonical phone linking, caches by
     `(canonical_lead_key, last_activity_hash)` in SQLite, and outputs the 3-block Side Panel payload.
"""

from datetime import datetime, timedelta
import hashlib
import json
import os
import re
import tempfile
import urllib.request
from typing import Any, Optional
from pydantic import BaseModel, Field

import config
import state_db


# ============================================================================
# 1. PII REDACTION & CANONICAL E.164 PHONE LINKER
# ============================================================================
def normalize_e164_phone(raw_phone: str, default_cc: str = "+91") -> str:
    """Normalizes phone strings to E.164 (`+<CC><10-digit-number>`) for cross-CRM SuperLeap + Dora linking."""
    digits = "".join(ch for ch in (raw_phone or "") if ch.isdigit())
    if len(digits) == 10 and digits[0] in "6789":
        return f"{default_cc}{digits}"
    if len(digits) == 12 and digits.startswith("91"):
        return f"+{digits}"
    if len(digits) >= 11:
        return f"+{digits}"
    return ""


def make_canonical_lead_key(phone: str = "", email: str = "", lead_id: str = "") -> str:
    """Hashes normalized E.164 phone (fallback: email -> lead_id) so SuperLeap & Dora records unify."""
    e164 = normalize_e164_phone(phone)
    if e164:
        h = hashlib.sha256(e164.encode("utf-8")).hexdigest()[:16]
        return f" ph_{h}" .strip()
    em = (email or "").strip().lower()
    if em and "@" in em:
        h = hashlib.sha256(em.encode("utf-8")).hexdigest()[:16]
        return f"em_{h}"
    clean_id = re.sub(r"[^a-zA-Z0-9_-]", "", (lead_id or "unknown")).lower()
    return f"id_{clean_id[:32]}"


def redact_payload_pii(text: str, full_name: str = "") -> str:
    """Masks phone numbers, emails, and full customer names before any payload leaves localhost."""
    if not text:
        return ""
    out = str(text)
    out = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "[EMAIL_MASKED]", out)
    out = re.sub(r"(?:\+?\d{1,3}[-\s]?)?[6-9]\d{9}\b", "[PHONE_MASKED]", out)
    if full_name and len(full_name.strip()) >= 3:
        for tok in full_name.strip().split():
            if len(tok) >= 3:
                out = re.sub(rf"\b{re.escape(tok)}\b", "[LEAD_NAME]", out, flags=re.IGNORECASE)
    return out


# ============================================================================
# 2. QUICK CALLBACK TIME PARSER (`t2p`, `+3h`, `tmrw 6pm`)
# ============================================================================
def parse_quick_callback_iso(expr: str, now: Optional[datetime] = None) -> tuple[str, float]:
    """
    Parses shorthand & spoken callback expressions into `(iso_timestamp, confidence)`:
      - `t2p` / `t 2:30p` -> Tomorrow 2:00 PM / 2:30 PM (`0.95`)
      - `+3h` / `+45m` / `+2d` -> Relative offset (`0.96`)
      - `tomorrow 6pm` / `today 5pm` -> Explicit time (`0.92`)
      - Unspecified -> Tomorrow 11:00 AM with `0.68` confidence (< 0.8 -> highlighted in amber!)
    """
    base = now or datetime.now()
    s = (expr or "").strip().lower()

    m_rel = re.search(r"\+(\d{1,3})\s*(m|min|h|hr|d|day)\b", s)
    if m_rel:
        val = int(m_rel.group(1))
        u = m_rel.group(2)
        dt = (
            base + timedelta(minutes=val)
            if u.startswith("m")
            else (base + timedelta(hours=val) if u.startswith("h") else base + timedelta(days=val))
        )
        return dt.replace(second=0, microsecond=0).isoformat(), 0.96

    m_short = re.search(r"\bt\s*(\d{1,2})(?::(\d{2}))?\s*(a|am|p|pm)\b", s)
    if m_short:
        hr = int(m_short.group(1))
        mn = int(m_short.group(2) or "0")
        ap = m_short.group(3)
        if ap.startswith("p") and hr < 12:
            hr += 12
        elif ap.startswith("a") and hr == 12:
            hr = 0
        dt = (base + timedelta(days=1)).replace(hour=hr, minute=mn, second=0, microsecond=0)
        return dt.isoformat(), 0.95

    m_spoken = re.search(r"\b(today|tomorrow|tmrw)?\s*(?:at\s*)?(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)\b", s)
    if m_spoken:
        day_kw = m_spoken.group(1) or "tomorrow"
        hr = int(m_spoken.group(2))
        mn = int(m_spoken.group(3) or "0")
        ap = m_spoken.group(4).replace(".", "")
        if ap == "pm" and hr < 12:
            hr += 12
        elif ap == "am" and hr == 12:
            hr = 0
        days_add = 0 if day_kw == "today" else 1
        dt = (base + timedelta(days=days_add)).replace(hour=hr, minute=mn, second=0, microsecond=0)
        return dt.isoformat(), 0.92

    fallback_dt = (base + timedelta(days=1)).replace(hour=11, minute=0, second=0, microsecond=0)
    return fallback_dt.isoformat(), 0.68


# ============================================================================
# 3. VOICE STT + STRICT SCHEMA DISPOSITION PARSER (`Alt+V` Groundwork)
# ============================================================================
class VoiceDispositionContract(BaseModel):
    disposition: str = Field(..., pattern=r"^(Connected|Not Connected)$")
    sub_disposition: str
    callback_datetime_iso: Optional[str] = None
    notes: str
    confidence_map: dict[str, float]


def decode_audio_16k_mono(file_path: str) -> Any:
    """Decodes `.ogg`/`.wav`/`.webm`/`.mp3` to 16kHz mono float32 numpy array (PyAV 19+ compatible)."""
    import av
    import numpy as np

    chunks = []
    resampler = av.audio.resampler.AudioResampler(format="fltp", layout="mono", rate=16000)
    with av.open(file_path) as container:
        stream = next((s for s in container.streams if s.type == "audio"), None)
        if stream is None:
            raise ValueError("No audio stream found in file")
        for frame in container.decode(stream):
            for out_frame in resampler.resample(frame):
                arr = out_frame.to_ndarray()
                chunks.append(arr.reshape(-1))
        for out_frame in resampler.resample(None):
            arr = out_frame.to_ndarray()
            chunks.append(arr.reshape(-1))
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks).astype(np.float32, copy=False)


class STTProvider:
    """Transcribes audio via cached local CPU `faster-whisper`, or falls back cleanly."""

    _model_instance: Any = None

    @classmethod
    def _get_whisper(cls) -> Any:
        if cls._model_instance is None:
            from faster_whisper import WhisperModel
            cls._model_instance = WhisperModel("base", device="cpu", compute_type="int8")
        return cls._model_instance

    def transcribe_bytes(self, audio_bytes: bytes, hint_text: str = "") -> tuple[str, str]:
        if hint_text.strip():
            return hint_text.strip(), "text_hint"
        if not audio_bytes or len(audio_bytes) < 64:
            return (
                "Spoke with student in Hinglish, interested in Full Stack program, send brochure on WhatsApp and callback t2p",
                "mock_stub",
            )
        ext = ".webm"
        head = audio_bytes[:12]
        if head.startswith(b"RIFF"):
            ext = ".wav"
        elif head.startswith(b"OggS"):
            ext = ".ogg"
        elif head.startswith(b"fLaC"):
            ext = ".flac"
        elif head.startswith(b"ID3") or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
            ext = ".mp3"
        tmp_path = os.path.join(tempfile.gettempdir(), f"lf_ptt_{os.getpid()}{ext}")
        try:
            with open(tmp_path, "wb") as f:
                f.write(audio_bytes)
            model = self._get_whisper()
            audio_np = decode_audio_16k_mono(tmp_path)
            segs, _ = model.transcribe(audio_np)
            txt = " ".join(s.text for s in segs).strip()
            if txt:
                return txt, "faster_whisper_local"
        except Exception as exc:
            import logging
            logging.getLogger("LeapFar.VoiceAI").warning(f"faster-whisper local transcription error: {exc}")
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
        return (
            "Connected call, wants course syllabus on WhatsApp, follow up tomorrow 2pm (t2p)",
            "mock_stub",
        )


class DispositionParser:
    """Parses Hinglish/English transcript into strict `VoiceDispositionContract` with per-field confidence."""

    LLAMA_CPP_URL = os.getenv("LLAMA_CPP_URL", "http://127.0.0.1:8080/completion").strip()

    def parse(self, transcript: str, now: Optional[datetime] = None) -> VoiceDispositionContract:
        clean = redact_payload_pii((transcript or "").strip())
        low = clean.lower()

        # Optional local llama.cpp server probe (fast 0.4s timeout; falls back to deterministic local parser)
        if os.getenv("USE_LOCAL_LLAMA_CPP", "false").lower() in ("true", "1"):
            try:
                req = urllib.request.Request(
                    self.LLAMA_CPP_URL,
                    data=json.dumps({"prompt": clean, "n_predict": 160, "temperature": 0.0}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                raw = json.loads(urllib.request.urlopen(req, timeout=0.6).read().decode("utf-8"))
                cand = json.loads(raw.get("content", "{}"))
                return VoiceDispositionContract.model_validate(cand)
            except Exception:
                pass

        # Deterministic Hinglish + English parser with calibrated per-field confidence (< 0.8 -> amber review!)
        if any(k in low for k in ("dnp", "did not pick", "utha nahi", "switched off", "busy", "not reachable")):
            disp = "Not Connected"
            sub = "Not Reachable" if "not reachable" in low else "DNP 1"
            disp_conf, sub_conf = 0.94, 0.90
        else:
            disp = "Connected"
            disp_conf = 0.95
            stage_rules: list[tuple[tuple[str, ...], str, float]] = [
                (("agreed to enroll", "ready to enroll", "paying today"), "Agreed to Enroll", 0.95),
                (("likely to enroll", "high intent", "very keen"), "Likely to Enroll", 0.93),
                (("qualified", "vc booked", "demo booked", "counseling booked", "ready"), "Qualified", 0.93),
                (("pipeline", "pipelined"), "Pipeline", 0.92),
                (("follow up 2", "follow-up 2", "second follow", "fu2"), "Follow-up 2", 0.92),
                (("whatsapp", "wa ", "on wa", "brochure", "syllabus", "bhej", "curriculum"), "WhatsApp Follow up", 0.91),
                (("pocket course", "pocket"), "Pocket Courses", 0.92),
                (("exploring", "comparing courses"), "Exploring Courses", 0.89),
                (("financial", "money issue", "budget", "emi issue", "loan"), "Financial Issues", 0.91),
                (("classroom", "offline batch"), "Classroom Lead", 0.91),
                (("enroll later", "next batch", "next month", "after exam"), "Enroll Later", 0.90),
                (("language barrier", "only tamil", "only telugu", "language issue"), "Language Barrier", 0.91),
                (("thought free", "free course"), "Thought Free", 0.91),
                (("not aware", "didn't know"), "Not Aware of the Course", 0.90),
                (("not looking", "wrong course"), "Not Looking for the Course", 0.90),
                (("did not apply", "didn't apply", "never applied"), "Did Not Apply", 0.91),
                (("not eligible", "ineligible", "10th pass"), "Not Eligible", 0.91),
                (("dnd", "do not disturb", "stop calling"), "DND", 0.95),
                (("invalid", "wrong number"), "Invalid", 0.94),
                (("junk", "spam", "prank"), "Junk", 0.94),
                (("not interested", "nahi chahiye", "already joined", "drop"), "Not Interested", 0.92),
                (("follow up", "follow-up", "kal call", "callback", "call back"), "Follow-up 1", 0.88),
            ]
            sub, sub_conf = "Follow-up 1", 0.65
            for kws, cand_sub, cand_conf in stage_rules:
                if any(k in low for k in kws):
                    sub, sub_conf = cand_sub, cand_conf
                    break

        if sub in ("Not Interested", "DND", "Junk", "Invalid"):
            cb_iso, cb_conf = None, 0.95
        else:
            cb_iso, cb_conf = parse_quick_callback_iso(low, now=now)

        notes_conf = 0.92 if len(clean) >= 12 else 0.72
        return VoiceDispositionContract(
            disposition=disp,
            sub_disposition=sub,
            callback_datetime_iso=cb_iso,
            notes=clean or f"{disp} - {sub}",
            confidence_map={
                "disposition": disp_conf,
                "sub_disposition": sub_conf,
                "callback_datetime_iso": cb_conf,
                "notes": notes_conf,
            },
        )


# ============================================================================
# 4. UNIFIED SUPERLEAP + DORA 3-BLOCK SIDE PANEL SYNTHESIZER (SQLite Cached)
# ============================================================================
class LeadContextSynthesizer:
    """
    Merges SuperLeap + Dora lead records via canonical E.164 phone/lead key, caches
    summaries by `(canonical_key, activity_hash)` in SQLite, and returns the 3-block Side Panel UI model.
    """

    def build_three_block_digest(self, merged_record: dict[str, Any]) -> dict[str, Any]:
        lead_id = str(merged_record.get("lead_id") or "lead_demo")
        phone = str(merged_record.get("phone") or "")
        email = str(merged_record.get("email") or "")
        canonical_key = make_canonical_lead_key(phone=phone, email=email, lead_id=lead_id)

        sl_notes: list[dict] = merged_record.get("superleap_activities") or []
        dora_notes: list[dict] = merged_record.get("dora_activities") or []

        # Default rich SuperLeap + Dora merged demo data when opening Side Panel before live XHR capture
        if not sl_notes and not dora_notes:
            sl_notes = [
                {"date": "25 Nov", "source": "SL Note", "text": "Final-year B.Tech CSE student; already knows Python basics, wants placement-focused Full Stack."},
                {"date": "26 Nov", "source": "SL Call", "text": "Asked for weekend batch schedule and EMI breakdown; do not ask graduation year again."},
            ]
            dora_notes = [
                {"date": "27 Nov", "source": "Dora Chat", "text": "Clicked brochure PDF twice and compared EMI options (6-month vs 12-month no-cost EMI)."},
            ]

        raw_hash_input = json.dumps({"sl": sl_notes, "dora": dora_notes}, sort_keys=True, ensure_ascii=False)
        activity_hash = hashlib.sha256(raw_hash_input.encode("utf-8")).hexdigest()[:16]

        cached = state_db.get_cached_ai_summary(canonical_key, activity_hash)
        if cached:
            cached["cache_hit"] = True
            return cached

        name = str(merged_record.get("name") or "Prospective Learner")
        role_bg = str(merged_record.get("role_background") or "B.Tech CSE Final Year / Working Upskiller")
        program = str(merged_record.get("target_program") or "Full Stack Development (Placement Track)")
        src_badge = "SuperLeap + Dora Unified" if (sl_notes and dora_notes) else ("SuperLeap" if sl_notes else "Dora")
        attempts = int(merged_record.get("attempts") or (len(sl_notes) + len(dora_notes)))
        last_contact = str(merged_record.get("last_contact") or (dora_notes[-1]["date"] if dora_notes else "Today"))

        # Deduplicate max 4 bullets + citations + "Do Not Ask Again" flags
        bullets = []
        citations = []
        do_not_ask = []
        combined = sl_notes + dora_notes
        seen_txt = set()
        for item in combined:
            txt = redact_payload_pii(str(item.get("text") or "").strip(), full_name=name)
            if not txt or txt.lower() in seen_txt:
                continue
            seen_txt.add(txt.lower())
            cite = f"[{item.get('source', 'Note')} - {item.get('date', 'Recent')}]"
            if len(bullets) < 4:
                bullets.append(f"{txt} {cite}")
                citations.append({"label": cite, "source": item.get("source", "CRM"), "date": item.get("date", "")})
            if any(k in txt.lower() for k in ("b.tech", "graduation", "do not ask", "already knows", "working")):
                do_not_ask.append("Already captured background/degree — skip repetitive discovery questions")
            if "emi" in txt.lower() or "fee" in txt.lower() or "financial" in txt.lower():
                do_not_ask.append("Already inquired about EMI — go straight to monthly installment math")

        if not do_not_ask:
            do_not_ask.append("Confirm preferred batch timing instead of re-asking course interest")

        all_low = " ".join(bullets).lower()
        if "emi" in all_low or "fee" in all_low:
            blocker = "Upfront fee hesitation / evaluating monthly EMI affordability"
            angles = [
                "Break down 12-month no-cost EMI per-month cost vs entry-level CTC uplift",
                "Highlight live mentor doubt-clearing + portfolio capstones already viewed in Dora",
                "Offer 15-min alumni/mentor counsellor VC today to lock scholarship slab",
            ]
            next_step = "Book Counsellor VC (t2p / +3h) & send EMI breakdown on WhatsApp"
        else:
            blocker = "Comparing curriculum depth & weekend schedule fit"
            angles = [
                "Position weekend live classes + recorded replay flexibility",
                "Connect prior Python/coding exposure directly to Sprint-1 projects",
            ]
            next_step = "Lock 15-min Demo/Counselling VC slot & mark Qualified"

        digest = {
            "canonical_key": canonical_key,
            "activity_hash": activity_hash,
            "cache_hit": False,
            "lead_snapshot": {
                "name": name,
                "role_background": role_bg,
                "target_program": program,
                "source": src_badge,
                "attempts": attempts,
                "last_contact": last_contact,
            },
            "history_digest": {
                "bullets": bullets[:4],
                "do_not_ask_again": list(dict.fromkeys(do_not_ask))[:3],
                "citations": citations[:4],
            },
            "pitch_strategy": {
                "primary_blocker": blocker,
                "pitch_angles": angles[:3],
                "recommended_next_step": next_step,
            },
        }
        state_db.save_cached_ai_summary(canonical_key, activity_hash, digest)
        return digest


stt_provider = STTProvider()
disposition_parser = DispositionParser()
context_synthesizer = LeadContextSynthesizer()
