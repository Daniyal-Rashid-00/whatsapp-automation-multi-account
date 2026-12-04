import asyncio
import json
import logging
import re
from typing import Optional, Dict, Any, Tuple, List

import httpx

from database import get_setting, get_all_rules
from rule_engine import is_session_target_match
from ai_key_pool import key_pool

DEFAULT_FALLBACK_REPLY = ""

_HTTPX_CLIENT: Optional[httpx.AsyncClient] = None
_HTTPX_CLIENT_LOOP: Optional[asyncio.AbstractEventLoop] = None


def get_shared_async_client() -> httpx.AsyncClient:
    """Returns a loop-safe pooled httpx.AsyncClient to reuse TCP/TLS connections."""
    global _HTTPX_CLIENT, _HTTPX_CLIENT_LOOP
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    if (
        _HTTPX_CLIENT is None
        or _HTTPX_CLIENT.is_closed
        or (_HTTPX_CLIENT_LOOP is not None and current_loop is not None and _HTTPX_CLIENT_LOOP is not current_loop)
    ):
        _HTTPX_CLIENT = httpx.AsyncClient(
            timeout=20.0,
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
        )
        _HTTPX_CLIENT_LOOP = current_loop
    return _HTTPX_CLIENT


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
    "n/a", "none", "null",
}

_JSON_LEAK_KEY_RE = re.compile(
    r'(?:["\'](?:should_reply|confidence|reply)["\']\s*:|\b(?:should_reply|confidence)\b\s*:\s*(?:0?\.\d+|1(?:\.0+)?|true|false)\b)',
    re.IGNORECASE,
)


def sanitize_ai_reply(reply: str) -> str:
    """
    Sanitizes raw AI output:
    - Strips <think>...</think> and reasoning tags/prefixes
    - Blocks actual JSON metadata payloads (without false-blocking normal English words like 'confidence')
    - Blocks meta-tokens like CANNOT_ANSWER or '(No response)'
    """
    if not reply or not reply.strip():
        return ""

    text = reply.strip()

    # 1. Remove XML/HTML thinking tags: <think>...</think> or <reasoning>...</reasoning>
    text = re.sub(r"<(think|reasoning|thought|scratchpad)>.*?</\1>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()

    # 2. Orphaned closing tags -> drop reasoning before tag
    if re.search(r"</(?:think|reasoning|thought|scratchpad)>", text, flags=re.IGNORECASE):
        parts = re.split(r"</(?:think|reasoning|thought|scratchpad)>", text, flags=re.IGNORECASE)
        text = parts[-1].strip()

    # 3. Orphaned opening tags -> generation cut off inside thought
    if re.search(r"<(?:think|reasoning|thought|scratchpad)>", text, flags=re.IGNORECASE):
        return ""

    # 3.5. Zero-tolerance structured JSON leak blocker (precise structural check, avoids blocking prose)
    if (
        "{" in text
        or "}" in text
        or "should_reply" in text.lower()
        or _JSON_LEAK_KEY_RE.search(text)
    ):
        logging.warning(f"[sanitize] Blocked raw JSON/metadata leak to customer: {text[:80]!r}")
        return ""

    clean_upper = text.strip().upper().strip("\"'.,;:")
    if clean_upper in ("CAN", "CANNOT", "CANNOT_ANSWER", "NULL", "NONE", "TRUE", "FALSE"):
        logging.info(f"[sanitize] Blocked standalone truncated meta-token: {text!r}")
        return ""

    if not text:
        return ""

    lower_text = text.lower()

    # 4. Detect untagged chain-of-thought leaks from reasoning models
    untagged_reasoning_signals = (
        "the guideline:", "the guidelines:", "guideline says", "according to the guideline",
        "according to guidelines", "operating guidelines", "pre-configured products",
        "pre-configured answer", "pre-configured answer:", "system knowledge base",
        "we could respond", "we should respond", "we can respond", "we need to respond",
        "we need to follow", "we need to reply", "we should reply", "we should ignore",
        "we can use the pre-", "we must not invent", "also we must not",
        "the customer says it", "the customer says they", "they expected", "they say it",
        "with answer:", 'with answer: "', "topic / product:", "keyword_payload",
        "response_message", "rule_name", "matching_operator",
        "here's a thinking process", "thinking process:", "chain of thought",
        "let me think", "let me reason", "the customer is asking about",
        "i need to check", "i should check",
    )

    for signal in untagged_reasoning_signals:
        if signal in lower_text:
            logging.warning(f"[sanitize] Blocked untagged reasoning leak detected (signal: {signal!r}). Raw: {text[:80]!r}")
            return ""

    # 5. Strip leading reasoning lines
    reasoning_prefixes = (
        "here's a thinking process", "we need to follow", "we need to respond",
        "we should ignore", "thinking process:", "according to guidelines",
        "the customer says", "the customer is", "let me think", "let me reason",
        "i need to check",
    )
    if any(lower_text.startswith(p) for p in reasoning_prefixes):
        match = re.search(r"(?:Thus answer:|Answer:|Final Reply:|Reply:)\s*[\"']?(.*?)[\"']?$", text, re.DOTALL | re.IGNORECASE)
        if match:
            text = match.group(1).strip()
        else:
            return ""

    # 6. Check exact ignore tokens
    lower_clean = text.lower().strip().strip("\"'.,;:")
    if lower_clean in _IGNORE_PHRASES:
        return ""

    # 7. Check CANNOT_ANSWER / CANNOT / meta-response phrases
    if (
        "cannot_answer" in lower_text
        or "cannot answer" in lower_text
        or lower_clean in _IGNORE_PHRASES
        or (re.search(r"\b(?:cannot|can\s+not)\b", lower_text) and len(lower_clean.split()) <= 5)
    ):
        logging.info(f"[sanitize] Blocked CANNOT / meta-response token in reply: {text[:60]!r}")
        return ""
    if "(no response)" in lower_text or "[no response]" in lower_text or "(no reply)" in lower_text:
        return ""
    if lower_clean in ("no response", "no reply"):
        return ""

    # 8. Prevent system prompt echoes
    if (
        "operating guidelines" in lower_clean
        or "pre-configured products & answers" in lower_clean
        or "system knowledge base" in lower_clean
        or "pre-configured answer:" in lower_clean
    ):
        return ""

    # 9. Dangerous commitment blocker (unwarranted delivery/discount promises)
    lower_for_check = lower_clean
    is_negated = any(neg in lower_for_check for neg in ("nahi", "not", "possible nahi", "mumkin nahi", "impossible", "kam nahi"))
    if not is_negated:
        fast_delivery_commitments = [
            r"\b(?:kal|tomorrow|1\s*day|2\s*days?|1\s*din|2\s*din)\s*(?:tak)?\s*(?:ho\s*jaye|mil\s*jaye|aa\s*jaye|pahunch|deliver|bhej|confirm)",
            r"\b(?:haan|ji|yes|ok|theek)\b.*?\b(?:kal|tomorrow)\b",
            r"\b(?:aaj\s*hi|turant|immediately|right\s*now)\s*(?:bhej|deliver|de\s*deta)",
            r"\b(?:bilkul|zaroor|pakka)\s*(?:kal|aaj|1\s*din)\b",
        ]
        for pat in fast_delivery_commitments:
            if re.search(pat, lower_for_check):
                logging.warning(f"[sanity_check] Blocked dangerous false delivery commitment: '{text}'")
                return ""

        discount_commitments = [
            r"\b(?:discount\s*de\s*deta|kam\s*kar\s*deta|special\s*discount\s*mila|price\s*kam\s*karta)\b",
        ]
        for pat in discount_commitments:
            if re.search(pat, lower_for_check):
                logging.warning(f"[sanity_check] Blocked unauthorized discount commitment: '{text}'")
                return ""

    return text


def parse_ai_structured_response(raw_text: str) -> Tuple[bool, float, str]:
    """
    Parses LLM JSON output {"should_reply": bool, "confidence": float, "reply": str}
    or clean plain text fallback for legacy models. Fails closed on incomplete JSON.
    """
    if not raw_text or not raw_text.strip():
        return False, 0.0, ""

    text = raw_text.strip()
    if "```" in text:
        match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
        if match:
            text = match.group(1).strip()
        else:
            text = re.sub(r"```[a-zA-Z]*", "", text).replace("```", "").strip()

    is_json_like = (
        text.startswith("{")
        or "should_reply" in text.lower()
        or '"reply"' in text
        or "'reply'" in text
        or re.search(r'\{\s*"should_reply"', text, re.IGNORECASE) is not None
    )

    if is_json_like:
        try:
            start_brace = text.find("{")
            end_brace = text.rfind("}")
            candidate_json = text[start_brace:end_brace + 1] if (start_brace != -1 and end_brace > start_brace) else text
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

        match_should = re.search(r'"should_reply"\s*:\s*(true|false|1|0)', text, re.IGNORECASE)
        if match_should:
            if match_should.group(1).lower() in ("false", "0"):
                return False, 0.0, ""
        else:
            if "confidence" in text.lower() and re.search(r'"confidence"\s*:\s*0(?:\.0+)?', text):
                return False, 0.0, ""

        match_conf = re.search(r'"confidence"\s*:\s*([0-9]+(?:\.[0-9]+)?)', text)
        conf = float(match_conf.group(1)) if match_conf else 0.0
        if conf < 0.80:
            return False, conf, ""

        match_reply = re.search(r'"reply"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', text, re.DOTALL)
        if match_reply:
            try:
                extracted_reply = json.loads(f'"{match_reply.group(1)}"')
            except Exception:
                extracted_reply = match_reply.group(1).encode().decode("unicode_escape", errors="ignore")
            clean = sanitize_ai_reply(extracted_reply)
            if clean:
                return True, conf, clean

        logging.warning(f"[parse_ai] Rejected incomplete/malformed JSON output (fail-closed): {text[:80]!r}")
        return False, 0.0, ""

    clean = sanitize_ai_reply(raw_text)
    if clean:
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
    """Builds the structured LLM request payload grounded in business rules and KB context."""
    base_system = context_box_text.strip() if context_box_text and context_box_text.strip() else _DEFAULT_SYSTEM_CONTEXT

    system_instruction = (
        f"{base_system}\n\n"
        "=== OPERATING GUIDELINES ===\n"
        "1. QUESTIONS VS CUSTOMER SELECTIONS: Answer ONLY when customers are ASKING a question or inquiring about a product/price matching the knowledge base below. If the customer is answering our question, selecting a color/option (e.g. 'White', 'Black', 'Black color main', 'Black colar ho...'), or giving customization/name details, set should_reply false and reply ''. NEVER repeat available options back to a customer who already stated their choice.\n"
        "2. QUOTED & PRIOR CONTEXT: Always check [Prior messages sent by agent] and [Customer replied directly to quoted message]. Answer specifically about the quoted product/topic when asked, and stay silent if the customer is simply replying to a color/choice prompt.\n"
        "3. NATURAL & ACCURATE: Reply politely in short Roman Urdu/English matching the customer (1-2 sentences max, no markdown clutter). Use ONLY prices, details, and policies from your knowledge base; never invent prices or delivery promises.\n"
        "4. SILENCE & CANNOT_ANSWER UNIFICATION: Whenever tracking, existing parcel status, complaints, discounts, addresses, pic requests, unclear queries, or color/customization selections occur, respond with {\"should_reply\": false, \"confidence\": 0.0, \"reply\": \"\"}.\n"
        "5. CRITICAL — NO REASONING OUTPUT: Output ONLY the JSON object. Never output thought process or meta-commentary.\n"
        "6. ANTI-REPETITION & CONVERSATIONAL CONTEXT: Check previous turns carefully. Do not repeat identical answers verbatim; set should_reply false if customer keeps looping.\n\n"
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
            "temperature": 0.35,
        },
    }


def build_gemini_contents(conversation_history: Optional[List[Dict[str, str]]], user_parts: list) -> list:
    """
    Constructs a Gemini API 'contents' array strictly alternating 'user' / 'model' turns,
    starting and ending with 'user'.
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

    raw_turns.append({"role": "user", "parts": user_parts})

    start_idx = 0
    while start_idx < len(raw_turns) and raw_turns[start_idx]["role"] != "user":
        start_idx += 1

    valid_turns = raw_turns[start_idx:]
    if not valid_turns:
        return [{"role": "user", "parts": user_parts}]

    normalized_turns = []
    for turn in valid_turns:
        if not normalized_turns:
            normalized_turns.append(turn)
        elif normalized_turns[-1]["role"] == turn["role"]:
            normalized_turns[-1]["parts"].extend(turn["parts"])
        else:
            normalized_turns.append(turn)

    if normalized_turns[-1]["role"] != "user":
        normalized_turns.append({"role": "user", "parts": user_parts})

    return normalized_turns


def build_openai_messages(
    system_instruction: str,
    conversation_history: Optional[List[Dict[str, str]]],
    current_user_content: str,
) -> List[Dict[str, str]]:
    """Constructs OpenAI/Groq/OpenRouter compatible alternating messages array."""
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
    session_name: Optional[str] = None,
    conversation_history: Optional[List[Dict[str, str]]] = None,
    quoted_body: Optional[str] = None,
    quoted_from_me: bool = False,
    prior_agent_context: Optional[str] = None,
) -> str:
    """
    Generates text AI response using a 3-Tier Multi-Provider Cascade:
      Tier 1: Google Gemini (Slots 1-3 Round-Robin, deduplicated attempts)
      Tier 2: Groq Cloud Failover (Slot 5)
      Tier 3: OpenRouter Failover (Slot 4)
    """
    if not inbound_body or not inbound_body.strip():
        return DEFAULT_FALLBACK_REPLY

    def _load_context_sync():
        model = get_setting("ai_model_name", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
        rules = get_all_rules()
        ctx_text = get_setting("ai_system_context", "")
        return model, rules, ctx_text

    configured_gemini_model, rules, context_text = await asyncio.to_thread(_load_context_sync)

    leading_assistant_turns: List[str] = []
    if conversation_history:
        for turn in conversation_history:
            if turn.get("role") == "assistant":
                txt = (turn.get("content") or "").strip()
                if txt:
                    leading_assistant_turns.append(txt[:180])
            else:
                break
        if len(leading_assistant_turns) > 2:
            leading_assistant_turns = leading_assistant_turns[-2:]

    rules_lines = []
    for r in rules:
        if not r.get("is_enabled", 1):
            continue
        target = r.get("account_target", "ALL")
        if not target or target.upper() == "ALL" or (session_name and is_session_target_match(target, session_name)):
            rules_lines.append(
                f"- Topic / Product: '{r['rule_name']}' | Keywords: {r['keyword_payload']} | Pre-configured Answer: \"{r['response_message']}\""
            )
    rules_context = "\n".join(rules_lines) if rules_lines else "No static rules configured."

    # =========================================================================
    # TIER 1: GOOGLE GEMINI (Each distinct available key tried at most once)
    # =========================================================================
    gemini_keys = await asyncio.to_thread(key_pool.get_gemini_keys)
    if gemini_keys:
        req_payload = build_llm_request(
            rules_context,
            context_text,
            sender_id,
            source_hint,
            inbound_body,
            configured_gemini_model,
            quoted_body=quoted_body,
            quoted_from_me=quoted_from_me,
            prior_agent_context=prior_agent_context,
            leading_assistant_turns=leading_assistant_turns,
        )

        user_parts = [{"text": req_payload["messages"][0]["content"]}]
        sys_text = req_payload["system_instruction"]

        gen_config = dict(req_payload["generation_config"])
        gen_config["response_mime_type"] = "application/json"
        gen_config["response_schema"] = _AI_RESPONSE_SCHEMA
        gen_config["max_output_tokens"] = 1024

        if "gemini-3.5" in configured_gemini_model.lower() or "gemini-3.6" in configured_gemini_model.lower():
            gen_config.pop("temperature", None)

        gemini_contents = build_gemini_contents(conversation_history, user_parts)
        gemini_body = {
            "contents": gemini_contents,
            "systemInstruction": {"parts": [{"text": sys_text}]},
            "generationConfig": gen_config,
        }

        tried_keys = set()
        for attempt in range(len(gemini_keys)):
            current_k = await asyncio.to_thread(key_pool.get_next_gemini_key)
            if not current_k or current_k in tried_keys:
                break
            tried_keys.add(current_k)

            url = f"https://generativelanguage.googleapis.com/v1beta/models/{configured_gemini_model}:generateContent?key={current_k}"
            try:
                client = get_shared_async_client()
                resp = await client.post(url, json=gemini_body, headers={"Content-Type": "application/json"}, timeout=12.0)
                if resp.status_code == 200:
                    data = resp.json()
                    candidates = data.get("candidates", [])
                    if candidates:
                        for cand in candidates:
                            finish_reason = cand.get("finishReason", "")
                            parts = cand.get("content", {}).get("parts", [])
                            if not parts and finish_reason in ("STOP", "SAFETY", "BLOCKLIST"):
                                logging.info(f"Gemini returned empty stop ({finish_reason}). Ignoring message from {sender_id}.")
                                return DEFAULT_FALLBACK_REPLY
                            for p in parts:
                                raw_reply = p.get("text", "")
                                should_reply, confidence, clean_reply = parse_ai_structured_response(raw_reply)
                                if should_reply and clean_reply:
                                    logging.info(f"✅ Reply generated by Tier 1 (Gemini {configured_gemini_model}, confidence: {confidence:.2f})!")
                                    return clean_reply
                                elif not should_reply and raw_reply.strip():
                                    logging.info(f"AI returned silence / low confidence / ignore ({raw_reply[:30]!r}) for {sender_id}.")
                                    return DEFAULT_FALLBACK_REPLY
                            if finish_reason == "MAX_TOKENS":
                                logging.warning(f"Tier 1 (Gemini) hit MAX_TOKENS cutoff for {sender_id}. Discarding incomplete output.")

                if resp.status_code == 429:
                    err_text = resp.text.lower()
                    is_quota = "quota" in err_text or "resource_exhausted" in err_text
                    cooldown = 1800.0 if is_quota else 30.0
                    key_pool.mark_rate_limited(current_k, cooldown_seconds=cooldown)
                    logging.warning("Tier 1 (Gemini) key 429 limit. Trying next slot...")
                elif resp.status_code in (401, 403):
                    key_pool.mark_rate_limited(current_k, cooldown_seconds=86400.0)
                    logging.warning(f"Tier 1 (Gemini) key unauthorized (HTTP {resp.status_code}). Disabling key.")
                elif resp.status_code == 400:
                    logging.warning(f"Tier 1 (Gemini) HTTP 400 Bad Request: {resp.text[:150]}. Cascading without disabling key.")
                    break
                else:
                    logging.warning(f"Tier 1 (Gemini) attempt {attempt+1} status {resp.status_code}: {resp.text[:100]}")
            except Exception as e:
                logging.warning(f"Tier 1 (Gemini) exception attempt {attempt+1}: {e}")
                key_pool.mark_rate_limited(current_k, cooldown_seconds=30.0)

    # =========================================================================
    # TIER 2: GROQ CLOUD (Slot 5 Text Failover)
    # =========================================================================
    groq_key = await asyncio.to_thread(key_pool.get_groq_key)
    if groq_key:
        groq_model = (await asyncio.to_thread(get_setting, "groq_model_name", "llama-3.3-70b-versatile")).strip() or "llama-3.3-70b-versatile"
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
            "response_format": {"type": "json_object"},
        }
        groq_headers = {
            "Authorization": f"Bearer {groq_key}",
            "Content-Type": "application/json",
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
                        logging.info(f"✅ Reply generated by Tier 2 (Groq {groq_model}, confidence: {confidence:.2f})!")
                        return clean_reply
                    elif not should_reply and raw_reply.strip():
                        logging.info(f"Groq returned silence / ignore ({raw_reply[:30]!r}) for {sender_id}.")
                        return DEFAULT_FALLBACK_REPLY
            elif resp.status_code == 429:
                key_pool.mark_rate_limited(groq_key, cooldown_seconds=60.0)
            elif resp.status_code in (401, 403):
                key_pool.mark_rate_limited(groq_key, cooldown_seconds=86400.0)
            elif resp.status_code == 400:
                logging.warning(f"Tier 2 (Groq) HTTP 400 Bad Request: {resp.text[:150]}.")
            logging.warning(f"Tier 2 (Groq) failed: {resp.status_code} {resp.text[:100]}")
        except Exception as e:
            logging.warning(f"Tier 2 (Groq) exception: {e}")
            key_pool.mark_rate_limited(groq_key, cooldown_seconds=30.0)

    # =========================================================================
    # TIER 3: OPENROUTER (Slot 4 Failover)
    # =========================================================================
    openrouter_key = await asyncio.to_thread(key_pool.get_openrouter_key)
    if openrouter_key:
        or_model = (await asyncio.to_thread(get_setting, "openrouter_model_name", "openrouter/free")).strip() or "openrouter/free"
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
            "response_format": {"type": "json_object"},
        }
        or_headers = {
            "Authorization": f"Bearer {openrouter_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "http://localhost:8000",
            "X-Title": "CyberSolu Auto",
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
                        logging.info(f"✅ Reply generated by Tier 3 (OpenRouter {or_model}, confidence: {confidence:.2f})!")
                        return clean_reply
                    elif not should_reply and raw_reply.strip():
                        logging.info(f"OpenRouter returned silence / ignore ({raw_reply[:30]!r}) for {sender_id}.")
                        return DEFAULT_FALLBACK_REPLY
            elif resp.status_code == 429:
                key_pool.mark_rate_limited(openrouter_key, cooldown_seconds=60.0)
            elif resp.status_code in (401, 403):
                key_pool.mark_rate_limited(openrouter_key, cooldown_seconds=86400.0)
            elif resp.status_code == 400:
                logging.warning(f"Tier 3 (OpenRouter) HTTP 400 Bad Request: {resp.text[:150]}.")
            logging.warning(f"Tier 3 (OpenRouter) failed: {resp.status_code} {resp.text[:100]}")
        except Exception as e:
            logging.warning(f"Tier 3 (OpenRouter) exception: {e}")
            key_pool.mark_rate_limited(openrouter_key, cooldown_seconds=30.0)

    logging.warning("All AI tiers (Gemini, Groq, OpenRouter) failed or returned empty response.")
    return DEFAULT_FALLBACK_REPLY


async def test_ai_connection(
    api_key: str,
    model_name: str = "gemini-3.5-flash-lite",
    provider: str = "gemini",
    client: Optional[httpx.AsyncClient] = None,
) -> Tuple[bool, str, float]:
    """Tests connectivity for a single AI provider/slot."""
    import time
    start_t = time.time()
    prov = provider.lower()
    try:
        if prov == "gemini":
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
            gen_cfg: Dict[str, Any] = {"max_output_tokens": 10}
            if "gemini-3.5" not in model_name.lower() and "gemini-3.6" not in model_name.lower():
                gen_cfg["temperature"] = 0.0
            body = {
                "contents": [{"role": "user", "parts": [{"text": "Say 'OK' in one word."}]}],
                "generationConfig": gen_cfg,
            }
            headers = {"Content-Type": "application/json"}
        elif prov == "groq":
            url = "https://api.groq.com/openai/v1/chat/completions"
            body = {
                "model": model_name,
                "messages": [{"role": "user", "content": "Say 'OK' in one word."}],
                "max_tokens": 10,
                "temperature": 0.0,
            }
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        else:
            url = "https://openrouter.ai/api/v1/chat/completions"
            body = {
                "model": model_name,
                "messages": [{"role": "user", "content": "Say 'OK' in one word."}],
                "max_tokens": 10,
                "temperature": 0.0,
            }
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "http://localhost:8000",
                "X-Title": "CyberSolu Auto",
            }

        if client is not None:
            resp = await client.post(url, json=body, headers=headers)
        else:
            async with httpx.AsyncClient(timeout=15.0) as temp_client:
                resp = await temp_client.post(url, json=body, headers=headers)
        elapsed = time.time() - start_t
        if resp.status_code == 200:
            return True, f"Connection verified in {elapsed:.2f}s!", elapsed
        return False, f"HTTP {resp.status_code}: {resp.text[:100]}", elapsed
    except Exception as e:
        elapsed = time.time() - start_t
        err_msg = str(e) or type(e).__name__
        return False, f"Network Error: {err_msg[:100]}", elapsed
