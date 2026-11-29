import asyncio
import logging
import httpx
import base64
import re
import json
from typing import Optional, Dict, Any, Tuple, List
from database import get_setting, get_all_rules
from rule_engine import is_session_target_match
from vault import retrieve_secret

from ai_key_pool import key_pool

DEFAULT_FALLBACK_REPLY = ""

_HTTPX_CLIENT: Optional[httpx.AsyncClient] = None

def get_shared_async_client() -> httpx.AsyncClient:
    """Returns pooled shared httpx.AsyncClient to eliminate TCP/TLS handshake latency."""
    global _HTTPX_CLIENT
    if _HTTPX_CLIENT is None or _HTTPX_CLIENT.is_closed:
        _HTTPX_CLIENT = httpx.AsyncClient(
            timeout=20.0,
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20)
        )
    return _HTTPX_CLIENT

# Default system context used only when user has NOT configured one in the AI Settings page.
_DEFAULT_SYSTEM_CONTEXT = (
    "You are a WhatsApp Business support assistant.\n"
    "Reply in polite English or Roman Urdu (Urdu written in English letters), matching the language the customer used.\n"
    "Keep replies short, clear, and professional."
)

_IGNORE_PHRASES = {
    "cannot_answer", "cannot answer", "cannot", "can not", "cannot.", "cannot_answer.",
    "i cannot", "i cannot answer", "i can not",
    "(no response)", "[no response]", "no response",
    "(no reply)", "[no reply]", "no reply", "(ignored)", "[ignored]", "ignored",
    "n/a", "none", "null"
}


def sanitize_ai_reply(reply: str) -> str:
    """
    Sanitizes raw AI output.
    Strips internal thinking blocks (<think>...</think>), orphaned closing tags (</think>),
    reasoning scratchpads, system prompt echoes, and filters out meta-responses like '(No response)' or 'CANNOT_ANSWER'.
    Also detects and blocks untagged chain-of-thought leaks from reasoning models (Nemotron, GPT-OSS, DeepSeek).
    Returns clean string to send to customer, or empty string "" to silently ignore.
    """
    if not reply or not reply.strip():
        return ""

    text = reply.strip()

    # 1. Remove XML/HTML thinking tags: <think>...</think> or <reasoning>...</reasoning>
    text = re.sub(r"<(think|reasoning|thought|scratchpad)>.*?</\1>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()

    # 2. Handle orphaned closing tags: if </think> or </reasoning> appears, everything before it was reasoning!
    if re.search(r"</(?:think|reasoning|thought|scratchpad)>", text, flags=re.IGNORECASE):
        parts = re.split(r"</(?:think|reasoning|thought|scratchpad)>", text, flags=re.IGNORECASE)
        text = parts[-1].strip()

    # 3. Handle orphaned opening tags: if <think> or <reasoning> is present without a closing tag, generation got cut off inside thought
    if re.search(r"<(?:think|reasoning|thought|scratchpad)>", text, flags=re.IGNORECASE):
        return ""

    # 3.5. Zero-tolerance JSON / schema leak blocker:
    # If the text contains JSON markers, curly braces, or structured output keys,
    # it must NEVER be sent as a customer-facing WhatsApp reply.
    if ("{" in text or "}" in text or
        "should_reply" in text.lower() or
        "confidence" in text.lower() or
        '"reply"' in text or "'reply'" in text):
        logging.warning(f"[sanitize] Blocked raw JSON/metadata leak to customer: {text[:80]!r}")
        return ""

    # Block standalone truncated tokens or keywords (e.g. 'CAN' from cut off 'CANNOT_ANSWER')
    clean_upper = text.strip().upper().strip("\"'.,;:")
    if clean_upper in ("CAN", "CANNOT", "CANNOT_ANSWER", "NULL", "NONE", "TRUE", "FALSE"):
        logging.info(f"[sanitize] Blocked standalone truncated meta-token: {text!r}")
        return ""

    if not text:
        return ""

    lower_text = text.lower()

    # 4. Detect untagged chain-of-thought / reasoning leaks from thinking models.
    #    These models (Nemotron, GPT-OSS, DeepSeek) sometimes output their scratchpad as
    #    plain text without any <think> tags. Detect by checking if the output contains
    #    clear meta-analysis phrases that no real reply would ever contain.
    untagged_reasoning_signals = (
        # Referencing the system prompt / guidelines directly
        "the guideline:",
        "the guidelines:",
        "guideline says",
        "according to the guideline",
        "according to guidelines",
        "operating guidelines",
        "pre-configured products",
        "pre-configured answer",
        "pre-configured answer:",
        "system knowledge base",
        # Reasoning about what to reply (not an actual reply)
        "we could respond",
        "we should respond",
        "we can respond",
        "we need to respond",
        "we need to follow",
        "we need to reply",
        "we should reply",
        "we should ignore",
        "we can use the pre-",
        "we must not invent",
        "also we must not",
        "the customer says it",
        "the customer says they",
        "they expected",
        "they say it",
        "with answer:",
        "with answer: \"",
        # Referencing rule names or rule contents verbatim
        "pre-configured answer:",
        "topic / product:",
        "keyword_payload",
        "response_message",
        "rule_name",
        "matching_operator",
        # Thinking process markers
        "here's a thinking process",
        "thinking process:",
        "chain of thought",
        "let me think",
        "let me reason",
        "the customer is asking about",
        "i need to check",
        "i should check",
    )

    for signal in untagged_reasoning_signals:
        if signal in lower_text:
            logging.warning(f"[sanitize] Blocked untagged reasoning leak detected (signal: {signal!r}). Raw: {text[:80]!r}")
            return ""

    # 5. Strip leading reasoning lines or meta-reasoning scratchpads
    lower_start = lower_text
    reasoning_prefixes = (
        "here's a thinking process",
        "we need to follow",
        "we need to respond",
        "we should ignore",
        "thinking process:",
        "according to guidelines",
        "the customer says",
        "the customer is",
        "let me think",
        "let me reason",
        "i need to check",
    )
    if any(lower_start.startswith(p) for p in reasoning_prefixes):
        match = re.search(r"(?:Thus answer:|Answer:|Final Reply:|Reply:)\s*[\"']?(.*?)[\"']?$", text, re.DOTALL | re.IGNORECASE)
        if match:
            text = match.group(1).strip()
        else:
            return ""

    # 6. Check for exact ignore tokens
    lower_clean = text.lower().strip().strip("\"'.,;:")
    if lower_clean in _IGNORE_PHRASES:
        return ""

    # 7. Check if text contains CANNOT_ANSWER, CANNOT, or meta-response phrases.
    #    Catches exact tokens, embedded variants, or standalone 'CANNOT' (which models shorten to).
    if ("cannot_answer" in lower_text or
        "cannot answer" in lower_text or
        lower_clean in _IGNORE_PHRASES or
        (re.search(r'\b(?:cannot|can\s+not)\b', lower_text) and len(lower_clean.split()) <= 5)):
        logging.info(f"[sanitize] Blocked CANNOT / meta-response token in reply: {text[:60]!r}")
        return ""
    if "(no response)" in lower_text or "[no response]" in lower_text or "(no reply)" in lower_text:
        return ""
    if lower_clean == "no response" or lower_clean == "no reply":
        return ""

    # 8. Prevent system prompt echoes (if model regurgitates prompt text)
    if ("operating guidelines" in lower_clean or
        "pre-configured products & answers" in lower_clean or
        "system knowledge base" in lower_clean or
        "pre-configured answer:" in lower_clean):
        return ""

    # 9. Dangerous commitment blocker (prevent sycophantic false promises on delivery or pricing)
    lower_for_check = lower_clean
    is_negated = any(neg in lower_for_check for neg in ("nahi", "not", "possible nahi", "mumkin nahi", "impossible", "kam nahi"))

    if not is_negated:
        # False commitments to deliver tomorrow or in 1-2 days
        fast_delivery_commitments = [
            r'\b(?:kal|tomorrow|1\s*day|2\s*days?|1\s*din|2\s*din)\s*(?:tak)?\s*(?:ho\s*jaye|mil\s*jaye|aa\s*jaye|pahunch|deliver|bhej|confirm)',
            r'\b(?:haan|ji|yes|ok|theek)\b.*?\b(?:kal|tomorrow)\b',
            r'\b(?:aaj\s*hi|turant|immediately|right\s*now)\s*(?:bhej|deliver|de\s*deta)',
            r'\b(?:bilkul|zaroor|pakka)\s*(?:kal|aaj|1\s*din)\b',
        ]
        for pat in fast_delivery_commitments:
            if re.search(pat, lower_for_check):
                logging.warning(f"[sanity_check] Blocked dangerous false delivery commitment: '{text}'")
                return ""

        # False commitments to unauthorized discounts
        discount_commitments = [
            r'\b(?:discount\s*de\s*deta|kam\s*kar\s*deta|special\s*discount\s*mila|price\s*kam\s*karta)\b',
        ]
        for pat in discount_commitments:
            if re.search(pat, lower_for_check):
                logging.warning(f"[sanity_check] Blocked unauthorized discount commitment: '{text}'")
                return ""

    return text



def parse_ai_structured_response(raw_text: str) -> Tuple[bool, float, str]:
    """
    Parses LLM response which could be JSON:
      {"should_reply": true/false, "confidence": 0.0-1.0, "reply": "..."}
    or plain text (backward compatibility fallback for legacy plain-text prompts).
    Returns (should_reply: bool, confidence: float, clean_reply: str).
    Only returns should_reply=True if confidence >= 0.80 and sanitized reply is non-empty.
    Strictly fails closed: any text resembling JSON or metadata will NEVER fall back to plain-text dispatch.
    """
    if not raw_text or not raw_text.strip():
        return False, 0.0, ""

    text = raw_text.strip()
    # Strip markdown code blocks if wrapped: ```json ... ```
    if "```" in text:
        match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
        if match:
            text = match.group(1).strip()
        else:
            text = re.sub(r"```[a-zA-Z]*", "", text).replace("```", "").strip()

    # Detect if response is JSON or intended to be structured output
    is_json_like = (
        text.startswith("{") or
        "should_reply" in text.lower() or
        "\"reply\"" in text or
        "'reply'" in text or
        re.search(r'\{\s*"should_reply"', text, re.IGNORECASE) is not None
    )

    if is_json_like:
        # Attempt 1: Standard complete JSON parse
        try:
            # Find the first { and last } to isolate valid JSON object if surrounded by chatter
            start_brace = text.find("{")
            end_brace = text.rfind("}")
            candidate_json = text[start_brace:end_brace+1] if (start_brace != -1 and end_brace > start_brace) else text
            data = json.loads(candidate_json)
            should_reply = bool(data.get("should_reply", False))
            confidence = float(data.get("confidence", 0.0))
            reply = str(data.get("reply", "") or "")
            clean = sanitize_ai_reply(reply)
            if should_reply and confidence >= 0.80 and clean:
                return True, confidence, clean
            return False, confidence, ""
        except Exception:
            pass

        # Attempt 2: Regex recovery for truncated or slightly malformed JSON
        # Check should_reply flag first
        match_should = re.search(r'"should_reply"\s*:\s*(true|false|1|0)', text, re.IGNORECASE)
        if match_should:
            val = match_should.group(1).lower()
            if val in ("false", "0"):
                return False, 0.0, ""
        else:
            # If should_reply is not even present in JSON-like text, fail closed
            if "confidence" in text.lower() and re.search(r'"confidence"\s*:\s*0(?:\.0+)?', text):
                return False, 0.0, ""

        # Check confidence score
        match_conf = re.search(r'"confidence"\s*:\s*([0-9]+(?:\.[0-9]+)?)', text)
        conf = float(match_conf.group(1)) if match_conf else 0.0
        if conf < 0.80:
            return False, conf, ""

        # Attempt to extract fully closed reply string: "reply": "..."
        # Requires the terminating double quote to ensure reply was not sliced mid-sentence!
        match_reply = re.search(r'"reply"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', text, re.DOTALL)
        if match_reply:
            try:
                extracted_reply = json.loads(f'"{match_reply.group(1)}"')
            except Exception:
                extracted_reply = match_reply.group(1).encode().decode('unicode_escape', errors='ignore')
            clean = sanitize_ai_reply(extracted_reply)
            if clean:
                return True, conf, clean

        # Fail closed: Truncated or malformed JSON must NEVER leak raw fragments to customers!
        logging.warning(f"[parse_ai] Rejected incomplete/malformed JSON output (fail-closed): {text[:80]!r}")
        return False, 0.0, ""

    # Fallback to plain text parsing ONLY for purely non-JSON outputs (legacy models)
    clean = sanitize_ai_reply(raw_text)
    if clean:
        # Zero-tolerance check: if clean still contains JSON syntax or brackets, discard it
        if "{" in clean or "}" in clean or "should_reply" in clean.lower():
            logging.warning(f"[parse_ai] Blocked residual JSON in plain-text fallback: {clean[:80]!r}")
            return False, 0.0, ""
        return True, 1.0, clean

    return False, 0.0, ""


_AI_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "should_reply": {"type": "BOOLEAN"},
        "confidence": {"type": "NUMBER"},
        "reply": {"type": "STRING"},
    },
    "required": ["should_reply", "confidence", "reply"],
}


def _format_user_turn_prompt(
    sender_id: str,
    inbound_body: str,
    source_hint: Optional[str] = None,
    quoted_body: Optional[str] = None,
    quoted_from_me: bool = False,
    prior_agent_context: Optional[str] = None,
    leading_assistant_turns: Optional[List[str]] = None,
) -> str:
    """Formats the inbound user turn cleanly with quoted & leading agent context."""
    parts = [f"Customer WhatsApp ID: {sender_id}." + (f" Channel: {source_hint}." if source_hint else "")]

    prior_lines: List[str] = []
    if leading_assistant_turns:
        prior_lines.extend(t.strip() for t in leading_assistant_turns if t and t.strip())
    if prior_agent_context and prior_agent_context.strip():
        pa = prior_agent_context.strip()
        if pa not in prior_lines:
            prior_lines.append(pa)
    if prior_lines:
        formatted_prior = "\n".join(f"- {line[:180]}" for line in prior_lines[-2:])
        parts.append(f"[Prior messages sent by agent before customer replied]:\n{formatted_prior}")

    if quoted_body and quoted_body.strip():
        who = "Agent's" if quoted_from_me else "Customer/Previous"
        parts.append(f'[Customer replied directly to {who} quoted message]: "{quoted_body.strip()[:180]}"')

    parts.append(f'Customer message: "{inbound_body}"')
    return "\n\n".join(parts)


def build_llm_request(
    rules_context: str,
    context_box_text: str,
    sender_id: str,
    source_hint,
    inbound_body: str,
    model_id: str,
    quoted_body: Optional[str] = None,
    quoted_from_me: bool = False,
    prior_agent_context: Optional[str] = None,
    leading_assistant_turns: Optional[List[str]] = None,
) -> dict:
    """
    Builds the LLM request payload.
    The AI is grounded to the Pre-configured Answers and Knowledge Base with Few-Shot examples.
    Requests structured JSON output {"should_reply": bool, "confidence": float, "reply": str}.
    """
    base_system = context_box_text.strip() if context_box_text and context_box_text.strip() else _DEFAULT_SYSTEM_CONTEXT

    system_instruction = (
        f"{base_system}\n\n"
        "=== OPERATING GUIDELINES ===\n"
        "1. QUESTIONS VS CUSTOMER SELECTIONS: Customers ask questions in Roman Urdu/Urdu/English. Answer ONLY when they are ASKING a question or inquiring about a product/price matching the knowledge base below. If the customer is answering our question, selecting a color/option (e.g. 'White', 'Black', 'Black color main', 'Black colar ho...'), or giving customization/name details, set should_reply false and reply ''. NEVER repeat available colors back to a customer who already stated their chosen color.\n"
        "2. QUOTED & PRIOR CONTEXT: Always check [Prior messages sent by agent] and [Customer replied directly to quoted message]. If customer quotes a product (e.g. 'Led Lights photo Frame') and asks 'Price', answer with that exact product's price. If customer quotes 'shawal black ya white?' and replies 'White', set should_reply false.\n"
        "3. NATURAL & ACCURATE: Reply politely in short Roman Urdu (1-2 sentences max, no bold/italic/emojis). Use ONLY prices, details, and policies from below; never invent prices or commitments.\n"
        "4. SILENCE & CANNOT_ANSWER UNIFICATION: Whenever the instructions above say CANNOT_ANSWER or ignore — including tracking, existing parcel status, complaints, discounts, addresses, pic requests, unclear queries, or color/customization selections — respond with {\"should_reply\": false, \"confidence\": 0.0, \"reply\": \"\"}.\n"
        "5. CRITICAL — NO REASONING OUTPUT: Output ONLY the JSON object. Never output thought process or meta-commentary.\n"
        "6. ANTI-REPETITION & CONVERSATIONAL CONTEXT: Check previous turns carefully. Do not repeat identical answers verbatim; set should_reply false if customer keeps looping.\n\n"
        "=== FEW-SHOT GROUNDING EXAMPLES ===\n"
        "Example 1 (Quoted Product Price):\n"
        "Customer (quoting 'Led Lights photo Frame'): 'Price'\n"
        "Output: {\"should_reply\": true, \"confidence\": 0.98, \"reply\": \"LED frame 2150 ka hai aur 200 delivery, total 2350.\"}\n\n"
        "Example 2 (Color Choice / Selection - MUST STAY SILENT):\n"
        "Customer (quoting 'shawal black ya white?' or stating): 'White' / 'Black main' / 'Black colar ho or gold colar k name ho'\n"
        "Output: {\"should_reply\": false, \"confidence\": 0.0, \"reply\": \"\"}\n\n"
        "Example 3 (Color Availability Question):\n"
        "Customer: 'Shawal ke aur kaun se colors available hain?'\n"
        "Output: {\"should_reply\": true, \"confidence\": 0.98, \"reply\": \"shawal black and white color ma ha.\"}\n\n"
        "Example 4 (Out of Scope: Tracking / Discount / Complaint / Address):\n"
        "Customer: 'Parcel kidr pohncha?' / '500 kam kar do' / 'House 14 street 2 lahore 03001234567'\n"
        "Output: {\"should_reply\": false, \"confidence\": 0.0, \"reply\": \"\"}\n\n"
        "=== OUTPUT FORMAT ===\n"
        "Respond with ONLY valid single-line JSON: {\"should_reply\": true|false, \"confidence\": 0.0-1.0, \"reply\": \"...\"}. If should_reply is false, reply MUST be \"\".\n\n"
        "=== [PRE-CONFIGURED PRODUCTS & ANSWERS] ===\n"
        f"{rules_context}"
    )

    user_content = _format_user_turn_prompt(
        sender_id=sender_id,
        inbound_body=inbound_body,
        source_hint=source_hint,
        quoted_body=quoted_body,
        quoted_from_me=quoted_from_me,
        prior_agent_context=prior_agent_context,
        leading_assistant_turns=leading_assistant_turns,
    )

    return {
        "model": model_id,
        "system_instruction": system_instruction,
        "messages": [
            {"role": "user", "content": user_content}
        ],
        "generation_config": {
            "max_output_tokens": 1024,
            "response_mime_type": "application/json",
            "temperature": 0.35
        }
    }


async def transcribe_audio_groq(audio_base64: str, mime_type: str = "audio/ogg") -> Optional[str]:
    """
    Transcribes audio using Groq Cloud Whisper Large V3 in ~300ms for free.
    Returns the clean text transcript in Urdu / English / Roman Urdu, or None if failed.
    """
    groq_key = key_pool.get_groq_key()
    if not groq_key or not audio_base64:
        return None

    try:
        raw_bytes = base64.b64decode(audio_base64)
        if not raw_bytes or len(raw_bytes) < 100:
            return None

        # Determine clean filename and content-type
        clean_ext = "ogg"
        if "wav" in mime_type:
            clean_ext = "wav"
        elif "mp3" in mime_type or "mpeg" in mime_type:
            clean_ext = "mp3"
        elif "m4a" in mime_type or "mp4" in mime_type:
            clean_ext = "m4a"

        files = {
            "file": (f"audio.{clean_ext}", raw_bytes, mime_type or "audio/ogg")
        }
        data = {
            "model": "whisper-large-v3",
            "prompt": "Urdu, Punjabi, Roman Urdu WhatsApp voice message regarding product prices, delivery time, and location.",
            "response_format": "json"
        }
        headers = {
            "Authorization": f"Bearer {groq_key}"
        }

        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.post("https://api.groq.com/openai/v1/audio/transcriptions", files=files, data=data, headers=headers)
            if resp.status_code == 200:
                transcript = resp.json().get("text", "").strip()
                if transcript:
                    logging.info(f"🎙️ Groq Whisper V3 successfully transcribed voice note in 0.3s: \"{transcript}\"")
                    return transcript
            else:
                logging.warning(f"Groq Whisper transcription HTTP {resp.status_code}: {resp.text[:120]}")
    except Exception as e:
        logging.warning(f"Groq Whisper transcription exception: {e}")
    return None

def build_gemini_contents(conversation_history: Optional[List[Dict[str, str]]], user_parts: list) -> list:
    """
    Constructs a Gemini API 'contents' array that strictly adheres to Google Gemini schema:
      1. Every turn role must be either 'user' or 'model'.
      2. The conversation must start with role 'user'.
      3. Consecutive turns must strictly alternate: 'user' -> 'model' -> 'user' -> 'model'...
         (consecutive identical roles are merged to prevent HTTP 400).
      4. The final turn must be role 'user' containing user_parts.
    """
    if not conversation_history:
        return [{"role": "user", "parts": user_parts}]

    raw_turns = []
    for turn in conversation_history:
        content = (turn.get("content") or "").strip()
        if not content:
            continue
        role = "model" if turn.get("role") == "assistant" else "user"
        raw_turns.append({"role": role, "parts": [{"text": content}]})

    # Append current inbound user message turn
    raw_turns.append({"role": "user", "parts": user_parts})

    # Drop leading 'model' turns until the first 'user' turn
    start_idx = 0
    while start_idx < len(raw_turns) and raw_turns[start_idx]["role"] != "user":
        start_idx += 1

    valid_turns = raw_turns[start_idx:]
    if not valid_turns:
        return [{"role": "user", "parts": user_parts}]

    # Merge consecutive identical roles to guarantee strict alternating sequence
    normalized_turns = []
    for turn in valid_turns:
        if not normalized_turns:
            normalized_turns.append(turn)
        elif normalized_turns[-1]["role"] == turn["role"]:
            # Merge parts into the previous turn of same role
            normalized_turns[-1]["parts"].extend(turn["parts"])
        else:
            normalized_turns.append(turn)

    # Ensure the final turn is 'user'
    if normalized_turns[-1]["role"] != "user":
        normalized_turns.append({"role": "user", "parts": user_parts})

    return normalized_turns

def build_openai_messages(
    system_instruction: str,
    conversation_history: Optional[List[Dict[str, str]]],
    current_user_content: str
) -> List[Dict[str, str]]:
    """
    Constructs OpenAI/Groq/OpenRouter compatible messages array:
      1. Prepend system instruction turn if provided.
      2. First non-system turn must be 'user' (drops leading 'assistant' turns).
      3. Consecutive turns with identical roles are merged into one turn.
      4. Ends with 'user' turn containing current_user_content.
    """
    messages = []
    if system_instruction:
        messages.append({"role": "system", "content": system_instruction})

    raw_turns = []
    if conversation_history:
        for turn in conversation_history:
            content = (turn.get("content") or "").strip()
            if not content:
                continue
            role = "assistant" if turn.get("role") == "assistant" else "user"
            raw_turns.append({"role": role, "content": content})

    raw_turns.append({"role": "user", "content": current_user_content})

    start_idx = 0
    while start_idx < len(raw_turns) and raw_turns[start_idx]["role"] != "user":
        start_idx += 1

    valid_turns = raw_turns[start_idx:]
    if not valid_turns:
        messages.append({"role": "user", "content": current_user_content})
        return messages

    merged_turns = []
    for turn in valid_turns:
        if not merged_turns:
            merged_turns.append(turn)
        elif merged_turns[-1]["role"] == turn["role"]:
            merged_turns[-1]["content"] += "\n" + turn["content"]
        else:
            merged_turns.append(turn)

    if merged_turns[-1]["role"] != "user":
        merged_turns.append({"role": "user", "content": current_user_content})

    messages.extend(merged_turns)
    return messages


async def generate_ai_response(
    sender_id: str,
    inbound_body: str,
    source_hint: Optional[str] = None,
    audio_base64: Optional[str] = None,
    audio_mime_type: Optional[str] = None,
    session_name: Optional[str] = None,
    conversation_history: Optional[List[Dict[str, str]]] = None,
    quoted_body: Optional[str] = None,
    quoted_from_me: bool = False,
    prior_agent_context: Optional[str] = None,
) -> str:
    """
    Generates AI response using a 3-Tier Multi-Provider Cascade:
      Tier 1: Google Gemini (3 Slots, Round-Robin)
      Tier 2: Groq Cloud Failover (Slot 5 - Llama 3.3 70B Versatile, sub-second latency)
      Tier 3: OpenRouter Failover (Slot 4 - Failover LLM)
    For voice notes: automatically uses Groq Whisper Large V3 (0.3s transcription) with Gemini multimodal fallback.
    conversation_history: Optional list of prior turns [{"role": "user"|"assistant", "content": "..."}]
                          injected into all provider requests for contextual awareness.
    """
    configured_gemini_model = get_setting("ai_model_name", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    audio_fallback_model = get_setting("ai_audio_fallback_model", "gemini-3.6-flash").strip() or "gemini-3.6-flash"

    # Check if voice auto-reply is enabled in settings
    voice_enabled = get_setting("ai_voice_enabled", "1") == "1"
    if audio_base64 and not voice_enabled:
        logging.info(f"Voice Note auto-reply is disabled in settings. Skipping message from {sender_id}.")
        return DEFAULT_FALLBACK_REPLY

    # Step 1: If it's a voice note and Groq key is present, transcribe it in 0.3s!
    if audio_base64:
        transcript = await transcribe_audio_groq(audio_base64, audio_mime_type or "audio/ogg")
        if transcript:
            inbound_body = transcript
            audio_base64 = None  # Now converted to text — 95% token savings & 100% provider compatibility!

    # Preserve leading assistant/agent messages that turn sanitizers drop so questions like 'shawal black ya white?' remain visible
    leading_assistant_turns: List[str] = []
    if conversation_history and not audio_base64:
        for turn in conversation_history:
            if turn.get("role") == "assistant":
                txt = (turn.get("content") or "").strip()
                if txt:
                    leading_assistant_turns.append(txt[:180])
            else:
                break
        if len(leading_assistant_turns) > 2:
            leading_assistant_turns = leading_assistant_turns[-2:]

    # Fetch active rules to provide AI with live Rule Book context (filtered for current account)
    rules = get_all_rules()
    rules_lines = []
    for r in rules:
        if not r.get('is_enabled', 1):
            continue
        target = r.get('account_target', 'ALL')
        # Include if global rule OR matches the current session
        if not target or target.upper() == 'ALL' or (session_name and is_session_target_match(target, session_name)):
            rules_lines.append(f"- Topic / Product: '{r['rule_name']}' | Keywords: {r['keyword_payload']} | Pre-configured Answer: \"{r['response_message']}\"")
    rules_context = "\n".join(rules_lines) if rules_lines else "No static rules configured."
    context_text = get_setting("ai_system_context", "")

    # =========================================================================
    # TIER 1: GOOGLE GEMINI (Slots 1, 2, 3 in Round-Robin)
    # =========================================================================
    gemini_keys = key_pool.get_gemini_keys()
    if gemini_keys:
        active_gemini_model = audio_fallback_model if audio_base64 else configured_gemini_model
        req_payload = build_llm_request(
            rules_context,
            context_text,
            sender_id,
            source_hint,
            inbound_body,
            active_gemini_model,
            quoted_body=quoted_body,
            quoted_from_me=quoted_from_me,
            prior_agent_context=prior_agent_context,
            leading_assistant_turns=leading_assistant_turns,
        )

        user_parts = []
        if audio_base64:
            clean_mime = audio_mime_type.split(";")[0].strip() if audio_mime_type else "audio/ogg"
            user_parts.append({
                "text": (
                    f"Customer WhatsApp ID: {sender_id}.\n"
                    "The customer sent the attached audio voice message. Listen carefully to what the customer is saying in Urdu, Roman Urdu, Punjabi, or English.\n"
                    "Answer their inquiry politely and concisely in Roman Urdu using our products, pricing, delivery policies, and business information."
                )
            })
            user_parts.append({
                "inlineData": {
                    "mimeType": clean_mime,
                    "data": audio_base64
                }
            })
            sys_text = (
                f"{context_text}\n\n"
                "=== VOICE NOTE OPERATING INSTRUCTIONS ===\n"
                "1. Understand the customer's spoken words in Urdu, Punjabi, Roman Urdu, or English.\n"
                "2. Answer their questions directly, politely, and realistically in concise Roman Urdu.\n"
                "3. Keep the reply short and natural like a real human support assistant.\n"
                "4. If tracking, parcel status, complaints, or unrelated question, respond with confidence 0.0 and should_reply false.\n\n"
                "=== [PRE-CONFIGURED PRODUCTS & ANSWERS] ===\n"
                f"{rules_context}"
            )
        else:
            user_parts.append({"text": req_payload["messages"][0]["content"]})
            sys_text = req_payload["system_instruction"]

        gen_config = dict(req_payload["generation_config"])
        # Ensure structured JSON output + OpenAPI schema enforcement for all Gemini text models
        if not audio_base64:
            gen_config["response_mime_type"] = "application/json"
            gen_config["response_schema"] = _AI_RESPONSE_SCHEMA

        # For Gemini 3.5 / 3.6+ models, remove deprecated temperature parameter
        if "gemini-3.5" in active_gemini_model.lower() or "gemini-3.6" in active_gemini_model.lower():
            gen_config.pop("temperature", None)
            gen_config["max_output_tokens"] = 1024
        elif audio_base64:
            gen_config["temperature"] = 0.4
            gen_config["max_output_tokens"] = 1024
        else:
            gen_config["max_output_tokens"] = 1024

        # Build Gemini contents array — strictly adhering to alternating user/model schema
        # History is skipped for raw audio fallback to keep multimodal binary payload clean.
        gemini_contents = build_gemini_contents(
            conversation_history if not audio_base64 else None,
            user_parts
        )

        gemini_body = {
            "contents": gemini_contents,
            "systemInstruction": {"parts": [{"text": sys_text}]},
            "generationConfig": gen_config
        }

        # Try up to 3 Gemini attempts across available keys
        for attempt in range(min(3, len(gemini_keys) * 2)):
            current_k = key_pool.get_next_gemini_key()
            if not current_k:
                break
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{active_gemini_model}:generateContent?key={current_k}"
            req_timeout = 25.0 if audio_base64 else 12.0

            try:
                client = get_shared_async_client()
                resp = await client.post(url, json=gemini_body, headers={"Content-Type": "application/json"}, timeout=req_timeout)
                if resp.status_code == 200:
                    data = resp.json()
                    candidates = data.get("candidates", [])
                    if candidates:
                        for cand in candidates:
                            finish_reason = cand.get("finishReason", "")
                            parts = cand.get("content", {}).get("parts", [])
                            if not parts and finish_reason in ("STOP", "SAFETY", "BLOCKLIST"):
                                logging.info(f"Gemini returned empty stop ({finish_reason}). Silently ignoring message from {sender_id}.")
                                return DEFAULT_FALLBACK_REPLY
                            for p in parts:
                                raw_reply = p.get("text", "")
                                should_reply, confidence, clean_reply = parse_ai_structured_response(raw_reply)
                                if should_reply and clean_reply:
                                    logging.info(f"✅ Reply successfully generated by Tier 1 (Gemini {active_gemini_model}, confidence: {confidence:.2f})!")
                                    return clean_reply
                                elif not should_reply and raw_reply.strip():
                                    logging.info(f"AI returned silence / low confidence / ignore ({raw_reply[:30]!r}). Silently ignoring for {sender_id}.")
                                    return DEFAULT_FALLBACK_REPLY
                            if finish_reason == "MAX_TOKENS":
                                logging.warning(f"Tier 1 (Gemini) hit MAX_TOKENS cutoff for {sender_id}. Discarding incomplete output safely.")

                # Handle 429 Rate Limiting, 401/403 Account Errors, or 400 Bad Request
                if resp.status_code == 429:
                    err_text = resp.text.lower()
                    is_quota = "quota" in err_text or "resource_exhausted" in err_text
                    cooldown = 1800.0 if is_quota else 30.0
                    key_pool.mark_rate_limited(current_k, cooldown_seconds=cooldown)
                    logging.warning(f"Tier 1 (Gemini) key 429 limit. Trying next slot...")
                elif resp.status_code in (401, 403):
                    key_pool.mark_rate_limited(current_k, cooldown_seconds=86400.0)
                    logging.warning(f"Tier 1 (Gemini) key unauthorized/disabled (HTTP {resp.status_code}). Removing key from rotation.")
                elif resp.status_code == 400:
                    logging.warning(f"Tier 1 (Gemini) HTTP 400 Bad Request: {resp.text[:150]}. Payload issue, NOT disabling key.")
                else:
                    logging.warning(f"Tier 1 (Gemini) attempt {attempt+1} status {resp.status_code}: {resp.text[:100]}")
            except Exception as e:
                logging.warning(f"Tier 1 (Gemini) exception attempt {attempt+1}: {e}")
                key_pool.mark_rate_limited(current_k, cooldown_seconds=30.0)

    # =========================================================================
    # TIER 2: GROQ CLOUD (Slot 5 Failover - Llama 3.3 70B Versatile, sub-second latency)
    # =========================================================================
    groq_key = key_pool.get_groq_key()
    if groq_key:
        groq_model = get_setting("groq_model_name", "llama-3.3-70b-versatile").strip() or "llama-3.3-70b-versatile"
        logging.info(f"🔄 Cascading to Tier 2: Groq Cloud Failover (Slot 5, Model: {groq_model})...")
        req_payload = build_llm_request(
            rules_context,
            context_text,
            sender_id,
            source_hint,
            inbound_body,
            groq_model,
            quoted_body=quoted_body,
            quoted_from_me=quoted_from_me,
            prior_agent_context=prior_agent_context,
            leading_assistant_turns=leading_assistant_turns,
        )

        groq_messages = build_openai_messages(req_payload["system_instruction"], conversation_history, req_payload["messages"][0]["content"])

        groq_body = {
            "model": groq_model,
            "messages": groq_messages,
            "max_tokens": 1024,
            "temperature": 0.35,
            "response_format": {"type": "json_object"}
        }
        groq_headers = {
            "Authorization": f"Bearer {groq_key}",
            "Content-Type": "application/json"
        }
        try:
            client = get_shared_async_client()
            resp = await client.post("https://api.groq.com/openai/v1/chat/completions", json=groq_body, headers=groq_headers, timeout=12.0)
            if resp.status_code == 200:
                data = resp.json()
                choices = data.get("choices", [])
                if choices:
                    raw_reply = choices[0].get("message", {}).get("content", "")
                    should_reply, confidence, clean_reply = parse_ai_structured_response(raw_reply)
                    if should_reply and clean_reply:
                        logging.info(f"✅ Reply successfully generated by Tier 2 (Groq {groq_model}, confidence: {confidence:.2f})!")
                        return clean_reply
                    elif not should_reply and raw_reply.strip():
                        logging.info(f"Groq returned silence / low confidence / ignore ({raw_reply[:30]!r}). Silently ignoring for {sender_id}.")
                        return DEFAULT_FALLBACK_REPLY
            elif resp.status_code == 429:
                key_pool.mark_rate_limited(groq_key, cooldown_seconds=60.0)
            elif resp.status_code in (401, 403):
                key_pool.mark_rate_limited(groq_key, cooldown_seconds=86400.0)
            elif resp.status_code == 400:
                logging.warning(f"Tier 2 (Groq) HTTP 400 Bad Request: {resp.text[:150]}. Payload issue, NOT disabling key.")
            logging.warning(f"Tier 2 (Groq) failed: {resp.status_code} {resp.text[:100]}")
        except Exception as e:
            logging.warning(f"Tier 2 (Groq) exception: {e}")
            key_pool.mark_rate_limited(groq_key, cooldown_seconds=30.0)

    # =========================================================================
    # TIER 3: OPENROUTER (Slot 4 Failover)
    # =========================================================================
    openrouter_key = key_pool.get_openrouter_key()
    if openrouter_key:
        or_model = get_setting("openrouter_model_name", "openrouter/free").strip() or "openrouter/free"
        logging.info(f"🔄 Cascading to Tier 3: OpenRouter Failover (Slot 4, Model: {or_model})...")
        req_payload = build_llm_request(
            rules_context,
            context_text,
            sender_id,
            source_hint,
            inbound_body,
            or_model,
            quoted_body=quoted_body,
            quoted_from_me=quoted_from_me,
            prior_agent_context=prior_agent_context,
            leading_assistant_turns=leading_assistant_turns,
        )

        or_messages = build_openai_messages(req_payload["system_instruction"], conversation_history, req_payload["messages"][0]["content"])

        or_body = {
            "model": or_model,
            "messages": or_messages,
            "max_tokens": 1024,
            "temperature": 0.35,
            "response_format": {"type": "json_object"}
        }
        or_headers = {
            "Authorization": f"Bearer {openrouter_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "http://localhost:8000",
            "X-Title": "CyberSolu Auto"
        }
        try:
            client = get_shared_async_client()
            resp = await client.post("https://openrouter.ai/api/v1/chat/completions", json=or_body, headers=or_headers, timeout=15.0)
            if resp.status_code == 200:
                data = resp.json()
                choices = data.get("choices", [])
                if choices:
                    raw_reply = choices[0].get("message", {}).get("content", "")
                    should_reply, confidence, clean_reply = parse_ai_structured_response(raw_reply)
                    if should_reply and clean_reply:
                        logging.info(f"✅ Reply successfully generated by Tier 3 (OpenRouter {or_model}, confidence: {confidence:.2f})!")
                        return clean_reply
                    elif not should_reply and raw_reply.strip():
                        logging.info(f"OpenRouter returned silence / low confidence / ignore ({raw_reply[:30]!r}). Silently ignoring for {sender_id}.")
                        return DEFAULT_FALLBACK_REPLY
            elif resp.status_code == 429:
                key_pool.mark_rate_limited(openrouter_key, cooldown_seconds=60.0)
            elif resp.status_code in (401, 403):
                key_pool.mark_rate_limited(openrouter_key, cooldown_seconds=86400.0)
            elif resp.status_code == 400:
                logging.warning(f"Tier 3 (OpenRouter) HTTP 400 Bad Request: {resp.text[:150]}. Payload issue, NOT disabling key.")
            logging.warning(f"Tier 3 (OpenRouter) failed: {resp.status_code} {resp.text[:100]}")
        except Exception as e:
            logging.warning(f"Tier 3 (OpenRouter) exception: {e}")
            key_pool.mark_rate_limited(openrouter_key, cooldown_seconds=30.0)

    logging.warning("All AI tiers (Gemini, Groq, OpenRouter) failed or returned empty response.")
    return DEFAULT_FALLBACK_REPLY


async def test_ai_connection(api_key: str, model_name: str = "gemini-3.5-flash-lite", provider: str = "gemini") -> Tuple[bool, str, float]:
    """
    Sends a test ping to the AI provider to verify connectivity and measure latency.
    Returns (success: bool, message: str, latency_seconds: float).
    """
    import time
    start_t = time.time()
    prov = provider.lower()
    try:
        if prov == "gemini":
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
            body = {
                "contents": [{"role": "user", "parts": [{"text": "Say 'OK' in one word."}]}],
                "generationConfig": {"max_output_tokens": 10, "temperature": 0.0}
            }
            headers = {"Content-Type": "application/json"}
        elif prov == "groq":
            url = "https://api.groq.com/openai/v1/chat/completions"
            body = {
                "model": model_name,
                "messages": [{"role": "user", "content": "Say 'OK' in one word."}],
                "max_tokens": 10,
                "temperature": 0.0
            }
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        else: # openrouter
            url = "https://openrouter.ai/api/v1/chat/completions"
            body = {
                "model": model_name,
                "messages": [{"role": "user", "content": "Say 'OK' in one word."}],
                "max_tokens": 10,
                "temperature": 0.0
            }
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "http://localhost:8000",
                "X-Title": "CyberSolu Auto"
            }

        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(url, json=body, headers=headers)
            elapsed = time.time() - start_t
            if resp.status_code == 200:
                return True, f"Connection verified in {elapsed:.2f}s!", elapsed
            else:
                return False, f"HTTP {resp.status_code}: {resp.text[:100]}", elapsed
    except Exception as e:
        elapsed = time.time() - start_t
        err_msg = str(e) or type(e).__name__
        return False, f"Network Error: {err_msg[:100]}", elapsed


