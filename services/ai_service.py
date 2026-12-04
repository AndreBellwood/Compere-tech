import os
import json
import re
import importlib
from openai import OpenAI
import config
from services.document_service import clean_company_name, extract_document_clues
from services.currency_service import get_live_rates


def _extract_price_from_text(text: str) -> dict:
    """
    Extracts a quoted price / contract value from vendor offer text.
    Returns {"amount": float, "currency": str, "raw": str} or {"amount": None, ...} if none found.
    Looks for patterns like: R 1,234,567, ZAR 1,234,567, USD 500,000, $500,000, €450,000, etc.
    """
    if not text:
        return {"amount": None, "currency": None, "raw": None}

    # Currency symbol / code prefixes
    currency_map = {
        r'\bZAR\b': 'ZAR',
        r'\bR\b': 'ZAR',
        r'\bUSD\b': 'USD',
        r'\bUS\$\b': 'USD',
        r'\$\b': 'USD',
        r'\bEUR\b': 'EUR',
        r'€\b': 'EUR',
        r'\bGBP\b': 'GBP',
        r'£\b': 'GBP',
        r'\bAED\b': 'AED',
        r'\bJPY\b': 'JPY',
        r'¥\b': 'JPY',
    }

    # Patterns: currency + number, or number + currency
    number_pat = r'[\d][\d,\s]*\.?\d*'
    patterns = []

    for cur_re, cur_code in currency_map.items():
        patterns.append((re.compile(fr'{cur_re}\s*({number_pat})', re.IGNORECASE), cur_code))
        patterns.append((re.compile(fr'({number_pat})\s*{cur_re}', re.IGNORECASE), cur_code))

    # Bare number with comma (likely a price) - low priority
    bare_pat = re.compile(rf'\b({number_pat})\b')

    best = None
    for pat, cur_code in patterns:
        m = pat.search(text)
        if m:
            raw_num = m.group(1)
            try:
                amount = float(raw_num.replace(',', '').replace(' ', ''))
            except ValueError:
                continue
            if best is None or amount > best["amount"]:
                best = {"amount": amount, "currency": cur_code, "raw": m.group(0)}

    # Fallback: bare large number (>= 1000) likely a price
    if best is None:
        for m in bare_pat.finditer(text):
            raw_num = m.group(1)
            try:
                amount = float(raw_num.replace(',', '').replace(' ', ''))
            except ValueError:
                continue
            if amount >= 1000:
                if best is None or amount > best["amount"]:
                    best = {"amount": amount, "currency": None, "raw": m.group(0)}

    return best or {"amount": None, "currency": None, "raw": None}


def get_ai_client():
    """Dynamically reloads config to pick up runtime updates to API keys/models.
    Returns (client, model_name, provider). Both OpenRouter and Gemini use the OpenAI-compatible client."""
    try:
        importlib.reload(config)
    except Exception:
        pass
    provider = config.LLM_PROVIDER
    if provider == "gemini":
        api_key = config.LLM_API_KEY
        if not api_key:
            raise ValueError(
                "LLM_PROVIDER=gemini but LLM_API_KEY is not configured. "
                "Set LLM_API_KEY in deployment secrets, or switch LLM_PROVIDER=openrouter for free models."
            )
        client = OpenAI(api_key=api_key, base_url=config.LLM_BASE_URL, timeout=180.0, max_retries=2)
        return client, config.LLM_MODEL, "gemini"
    # Default: OpenRouter (free models, no credit card required)
    api_key = config.OPENROUTER_API_KEY
    if not api_key:
        raise ValueError(
            "LLM_PROVIDER=openrouter but OPENROUTER_API_KEY is not configured. "
            "Set OPENROUTER_API_KEY in deployment secrets (free tier, no credit card required)."
        )
    client = OpenAI(api_key=api_key, base_url=config.LLM_BASE_URL, timeout=180.0, max_retries=2)
    return client, config.LLM_MODEL, "openrouter"


def _llm_error_tip(error_message: str) -> str:
    """Returns a provider-specific remediation tip based on the LLM error message."""
    emsg = str(error_message or "").lower()
    provider = str(getattr(config, "LLM_PROVIDER", "openrouter")).lower()

    is_gemini = provider == "gemini" or "gemini" in emsg or "generativelanguage" in emsg
    is_quota = (
        "402" in emsg
        or "resource_exhausted" in emsg
        or "quota" in emsg
        or "credits" in emsg
        or "depleted" in emsg
        or "prepayment" in emsg
    )
    is_auth = (
        "401" in emsg
        or "authentication" in emsg
        or "invalid api key" in emsg
        or "api key" in emsg
        or "unauthorized" in emsg
    )

    if provider == "gemini" or is_gemini:
        if is_quota:
            return (
                "Tip: Your Google Gemini prepayment credits are depleted. "
                "Go to https://ai.studio/projects to add billing, or switch to OpenRouter free models "
                "(set LLM_PROVIDER=openrouter and OPENROUTER_API_KEY in deployment secrets)."
            )
        if is_auth:
            return (
                "Tip: Your Google Gemini API key appears invalid. Verify LLM_API_KEY in deployment secrets, "
                "or switch to OpenRouter free models (LLM_PROVIDER=openrouter)."
            )
        return (
            "Tip: Google Gemini API call failed. Check LLM_API_KEY and LLM_BASE_URL in deployment secrets, "
            "or switch to OpenRouter free models (LLM_PROVIDER=openrouter)."
        )

    # OpenRouter (default provider)
    if is_quota:
        return (
            "Tip: OpenRouter credit/quota issue detected. Verify OPENROUTER_API_KEY and LLM_MODEL "
            "in deployment secrets. OpenRouter free models require no credit card."
        )
    if is_auth:
        return (
            "Tip: OpenRouter API key appears invalid. Verify OPENROUTER_API_KEY in deployment secrets."
        )
    return (
        "Tip: Verify that your LLM API key and model are properly configured in deployment secrets "
        "(LLM_PROVIDER, OPENROUTER_API_KEY / LLM_API_KEY, LLM_BASE_URL, LLM_MODEL)."
    )


def parse_llm_json(raw_content: str) -> dict:
    """Parses a JSON object from an LLM response, tolerating markdown code fences and surrounding text."""
    text = (raw_content or "").strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    try:
        data = json.loads(text)
    except Exception:
        json_match = re.search(r"\{.*\}", text, re.DOTALL)
        if not json_match:
            raise ValueError(f"LLM response contained no JSON object (length {len(raw_content or '')}): {(raw_content or '')[:300]}")
        try:
            data = json.loads(json_match.group(0))
        except Exception as e:
            raise ValueError(f"LLM response JSON could not be parsed (length {len(raw_content or '')}): {e}") from e
    if not isinstance(data, dict):
        raise ValueError("LLM response JSON was not an object")
    return data


def request_text_completion(client, model_name: str, provider: str, user_prompt: str, temperature: float = 0.1) -> str:
    """Sends a single-turn prompt to the configured provider and returns the response text.

    Both OpenRouter and Gemini expose an OpenAI-compatible chat-completions endpoint, so a
    single call path is used for every provider."""
    response = client.chat.completions.create(
        model=model_name,
        messages=[{"role": "user", "content": user_prompt}],
        temperature=temperature
    )
    return response.choices[0].message.content


def build_user_preferences_instructions(user_preferences: dict) -> str:
    """Builds explicit LLM instructions based on user-defined limits and preferences."""
    if not user_preferences:
        return ""

    instructions = []
    scope = user_preferences.get("equipment_scope", "")
    if isinstance(scope, list):
        if len(scope) < 7 and len(scope) > 0:
            scope_str = ", ".join(f"'{s}'" for s in scope)
            instructions.append(
                f"USER PREFERENCE - EQUIPMENT SCOPE LIMIT: The audit is strictly limited to the following selected equipment categories: {scope_str}. Only evaluate equipment units matching these designated categories. Omit other equipment types from schedules and scoring."
            )
    elif scope and "Auto-select" not in scope:
        if "10kW capacity" in scope:
            instructions.append(
                "USER PREFERENCE - EQUIPMENT SCOPE LIMIT: Focus exclusively on CHW Units, DX AHUs, Roof-top packages, and hybrid units larger than 10kW capacity. Omit smaller residential units, small splits, or non-HVAC systems."
            )
        elif "smaller than 10kW" in scope:
            instructions.append(
                "USER PREFERENCE - EQUIPMENT SCOPE LIMIT: Focus exclusively on splits, ducted splits, cassettes, and unitary units smaller than 10kW capacity. Omit large central AHUs or heavy central plant equipment."
            )
        else:
            instructions.append(f"USER PREFERENCE - EQUIPMENT SCOPE LIMIT: Filter and limit evaluation to: {scope}.")

    currency = user_preferences.get("preferred_currency", "Document Default")
    if currency and currency != "Document Default":
        rates = get_live_rates()
        curr_rate = rates.get(currency.upper(), 1.0)
        instructions.append(
            f"USER PREFERENCE - CURRENCY CONVERSION: Convert all equipment prices, rates, and costs into '{currency.upper()}' at prevailing daily spot rates. In tables and financial summaries, display the converted amount and the original quoted currency in brackets, e.g., '{currency} XX,XXX [Orig: ZAR/USD XX,XXX]'."
        )

    units_sys = user_preferences.get("preferred_units", "Document Default")
    if units_sys and units_sys != "Document Default":
        if "Imperial" in units_sys:
            instructions.append(
                "USER PREFERENCE - MEASUREMENT UNITS: Present all engineering values normalized in IMPERIAL units (Tons/BTU/h for cooling/heating, CFM for airflow, in.wg for static pressure, °F for DB/WB temperatures, inches for dimensions, lbs for weight)."
            )
        elif "Metric" in units_sys:
            instructions.append(
                "USER PREFERENCE - MEASUREMENT UNITS: Present all engineering values normalized in METRIC (SI) units (kW for cooling/heating, l/s or m³/s for airflow, Pa for static pressure, °C for DB/WB temperatures, mm for dimensions, kg for weight)."
            )
        elif "Asian" in units_sys:
            instructions.append(
                "USER PREFERENCE - MEASUREMENT UNITS: Present all engineering values normalized in ASIAN / REGIONAL units (RT or kcal/h for cooling, m³/h for airflow, mmAq or Pa for static pressure, °C for temperatures)."
            )
        elif "Mixed" in units_sys:
            instructions.append(
                "USER PREFERENCE - MEASUREMENT UNITS: Present all engineering values with DUAL / MIXED units (e.g. '56.4 kW (16.0 TR)', '5,300 l/s (11,230 CFM)', '24°C DB (75.2°F)', '250 Pa (1.0 in.wg)')."
            )

    if instructions:
        return "\n--- APPLIED USER PREFERENCES & LIMITS ---\n" + "\n".join(instructions) + "\n"
    return ""


def _ask_json(client, model_name, provider, prompt: str) -> dict:
    """Runs one small LLM call and returns its parsed JSON object."""
    return parse_llm_json(request_text_completion(client, model_name, provider, prompt))


def run_split_audit(client, model_name, provider, full_prompt, spec_text, clues_text, spec_proj_hints, vendor_id_rule, pref_instructions, offers_prompt_section) -> dict:
    """
    Runs the compliance audit as several small LLM calls instead of one large one, so each response
    returns quickly. Produces the same output shape as the single-call audit:
      - header call: project_name, offer_columns, executive_summary, specification_ambiguities, unit names
      - scope call: scope_table
      - one call per equipment unit: that unit's parameters and discrepancies
    """
    shared_context = f"""
You are an independent Principal HVAC Consulting Engineer conducting a professional technical compliance audit.
Objective: Audit the Vendor Submission(s) against the Engineering Specification. Normalize engineering units naturally (e.g., l/s to m³/s, kW, Pa, °C DB/WB).
{pref_instructions}
{vendor_id_rule}
Use these exact column names consistently. Keep status values to: Compliant, Marginal, or Non-Compliant.

--- EXTRACTED METADATA CLUES ---
{clues_text}

--- SPECIFICATION TEXT ---
{spec_text}

{offers_prompt_section}
"""

    header = _ask_json(client, model_name, provider, shared_context + f"""
TASK: Return ONLY this JSON object (no other text):
{{
  "project_name": "Accurately Identified Project Name (spec hints: {spec_proj_hints})",
  "offer_columns": ["Column 1", "Column 2"],
  "executive_summary": "**Tender Overview:** ... **Compliance & Variances:** ... **Adjudication Recommendation:** ... (under 140 words total)",
  "specification_ambiguities": [
    {{"item": "...", "ambiguity": "...", "impact": "...", "verification_action": "..."}}
  ],
  "unit_names": ["Unit 1: [Equipment Tag and Duty]", "Unit 2: ..."]
}}
""")

    scope = _ask_json(client, model_name, provider, shared_context + """
TASK: Return ONLY this JSON object (no other text) with the scope-of-supply / demarcation comparison:
{
  "scope_table": [
    {
      "Parameter": "Scope of Supply",
      "Spec_Requirement": "Detailed requirement from spec",
      "vendors": {
        "Column_Name": {"value": "Brief offered scope", "status": "Compliant / Marginal / Non-Compliant"}
      }
    }
  ]
}
""")

    units = []
    for unit_name in header.get("unit_names", []) or []:
        unit = _ask_json(client, model_name, provider, shared_context + f"""
TASK: Audit ONLY the equipment unit named "{unit_name}". Return ONLY this JSON object (no other text):
{{
  "unit_name": "{unit_name}",
  "parameters": [
    {{
      "Parameter": "Supply Airflow",
      "Spec_Requirement": "3.30 m³/s",
      "vendors": {{
        "Column_Name": {{"value": "3.33 m³/s", "status": "Compliant"}}
      }}
    }}
  ],
  "discrepancies": {{
    "Column_Name": ["Factual technical note regarding variances, options, or unaddressed items."]
  }}
}}
""")
        units.append(unit)

    data = {
        "project_name": header.get("project_name", ""),
        "offer_columns": header.get("offer_columns", []),
        "executive_summary": header.get("executive_summary", ""),
        "specification_ambiguities": header.get("specification_ambiguities", []),
        "scope_table": scope.get("scope_table", []),
        "units": units,
    }
    return data


def compare_spec_with_offers(spec_text: str, vendor_offers: list[dict], user_preferences: dict = None, specifier_company: str = "") -> dict:
    """
    Audits one or more vendor submissions against an engineering specification.
    Identifies common project name, extracts true vendor names from document clues,
    and splits multi-tier submissions (e.g. Premium vs Budget) into separate columns.
    
    vendor_offers is a list of dicts: [{"vendor_name": "...", "text": "...", "filename": "..."}]
    """
    client, model_name, provider = get_ai_client()
    
    spec_clues = extract_document_clues(spec_text, "Specification")
    
    offers_prompt_section = ""
    candidate_clues_summary = []
    vendor_declarations = []
    vendor_known_candidates = {}

    for idx, v in enumerate(vendor_offers, start=1):
        filename = v.get("filename", v.get("vendor_name", f"Submission_{idx}"))
        v_name = v.get("vendor_name", "").strip()
        v_text = v.get("text", "")
        clues = extract_document_clues(v_text, filename)

        email_str = ", ".join(clues["emails"]) if clues["emails"] else "None found"
        domain_str = ", ".join(clues["domains"]) if clues["domains"] else "None"
        ref_str = ", ".join(clues["quote_refs"]) if clues["quote_refs"] else "None"
        tier_str = ", ".join(clues["tier_hints"]) if clues["tier_hints"] else "Single standard offer"
        proj_str = ", ".join(clues["project_candidates"][:2]) if clues["project_candidates"] else "None explicit"
        cand_vendor = clues.get("vendor_candidate", "")

        name_note = ""
        if v_name and v_name != filename:
            name_note = f"  • USER-DECLARED VENDOR COMPANY NAME: '{v_name}' (Authoritative)\n"
            vendor_declarations.append(f"• Submission {idx} ('{filename}') is from: '{v_name}'")
            vendor_known_candidates[filename] = v_name
        elif cand_vendor:
            vendor_known_candidates[filename] = cand_vendor
            name_note = f"  • DETECTED VENDOR COMPANY NAME: '{cand_vendor}' (Vendor/Manufacturer company name)\n"

        candidate_clues_summary.append(
            f"Submission {idx} (File: {filename}):\n"
            f"{name_note}"
            f"  • Emails: {email_str} (Domains: {domain_str})\n"
            f"  • Quote References: {ref_str}\n"
            f"  • Project Indicators: {proj_str}\n"
            f"  • Potential Offer Tiers: {tier_str}\n"
            f"  • Header Preview:\n{clues['header_snippet'][:250]}"
        )

        offers_prompt_section += f"\n--- VENDOR SUBMISSION {idx} (File: {filename}) ---\n{v_text}\n"

    clues_text = "\n\n".join(candidate_clues_summary)
    spec_proj_hints = ", ".join(spec_clues["project_candidates"][:3]) if spec_clues["project_candidates"] else "Check spec text"
    pref_instructions = build_user_preferences_instructions(user_preferences)

    specifier_note = f"\n- Specifier / Consulting Engineering Firm: '{specifier_company}' (Consulting Engineer)." if specifier_company else ""
    vendor_decl_str = "\n   ".join(vendor_declarations) if vendor_declarations else ""
    if vendor_decl_str:
        vendor_id_rule = f"""2. AUTHORITATIVE VENDOR IDENTITY & SPECIFIER FIRM:
   {specifier_note}
   - The user has provided authoritative company names for the following submissions:
   {vendor_decl_str}
   - You MUST use these exact vendor company names as the column headers in 'offer_columns' and in all tables, scores, and discrepancies (unless splitting a vendor's offer into Premium vs Budget, in which case use '[Vendor] (Premium)' and '[Vendor] (Budget)')."""
    else:
        vendor_id_rule = f"""2. IN-DOCUMENT VENDOR IDENTITY EXTRACTION & NAMING HYGIENE:
   {specifier_note}
   - Each vendor offer MUST be identified strictly by its clean vendor/manufacturer company name (e.g. OEM brand or contractor entity).
   - NEVER use uploaded file names, quotation document references, or project titles as vendor names.
   - Distinguish the equipment vendor/manufacturer from the client, specifier engineer, or project name (e.g. in 'Quote_[Vendor]_[Project].pdf', the vendor is '[Vendor]', NOT '[Project]').
   - In 'executive_summary' narrative, refer to vendors STRICTLY by their clean company names. NEVER use uploaded file names or project names when referring to vendors."""

    user_prompt = f"""
You are an independent Principal HVAC Consulting Engineer conducting a professional technical compliance audit.

Objective:
Audit the Vendor Submission(s) against the Engineering Specification. Normalize engineering units naturally (e.g., l/s to m³/s, kW, Pa, °C DB/WB) to allow clean side-by-side comparison.
{pref_instructions}
Adjudication Intelligence Requirements:
1. ACCURATE PROJECT NAME IDENTIFICATION & STRICT SEPARATION:
   - Identify the overarching Project Name common across the specification and vendor quotations.
   - Spec Project Hints: {spec_proj_hints}
   - Set "project_name" at the top level of the JSON.
   - MANDATE - STRICT PROJECT SEPARATION:
     The Project Name is common to all submissions and belongs EXCLUSIVELY in 'project_name' and section headings.
     NEVER prepend, append, or include the Project Name in any vendor name, column label, or narrative reference!

{vendor_id_rule}

3. MULTI-VENDOR & SPLIT OFFER COLUMNS:
   - Each vendor offer MUST have its own column in the audit matrix.
   - IF A SINGLE VENDOR SUBMITS A PREMIUM OFFER AS WELL AS A BUDGET OFFER (or Option 1 vs Option 2, Inverter vs Fixed-speed, Base vs Alternative), SPLIT THAT VENDOR'S SUBMISSIONS INTO TWO COLUMNS!
     Example column labels:
     • "[Vendor] (Premium)" and "[Vendor] (Budget)"
     • "[Vendor] (Option 1)" and "[Vendor] (Option 2)"
   - If a vendor submits only a single standard offer, use their clean company name (e.g. "[Vendor]").
   - Use these exact clean column names consistently across "offer_columns", "scope_table", "units", and "discrepancies".

4. EXECUTIVE SUMMARY READABILITY & VENDOR NAMING:
   - Format the 'executive_summary' into short, readable paragraphs (3-4 lines each) with bold headings:
     - **Tender Overview:** High-level summary of scope, project, and bids received.
     - **Compliance & Variances:** Key thermal/mechanical deviations, capacity deficits, or exclusions.
     - **Adjudication Recommendation:** Concise conclusion and recommendation.
   - Keep total executive summary under 140 words.
   - MANDATORY VENDOR REFERENCE RULE:
     In the narrative, refer to vendors STRICTLY by their clean company names.
     NEVER use uploaded file names or project names when referring to vendors.

5. CONCISE NUMERICAL REQUIREMENTS:
   - In parameter grids, limit 'Spec_Requirement' strictly to a concise number and unit of measurement (e.g., '5300 l/s', '1000 Pa', '56.4 kW', '22.0 °C DB').
   - In each offer column, provide the matching offered number and unit. All descriptive remarks belong in 'discrepancies'.

6. STATUS CLASSIFICATIONS & CONTRACTOR DEMARCATION RULES:
   - 'Compliant': Satisfies specified duty within engineering tolerance (±5%).
   - 'Marginal':
     * Minor oversizing >15%, delivery to hub only, or off-loading omitted by OEM.
     * ACOUSTIC PERFORMANCE & NOISE CRITERIA: Mark as 'Marginal' (NOT 'Non-Compliant') if acoustic performance, sound power/pressure, or noise criteria are omitted, unaddressed, or unconfirmed by the vendor, because mechanical contractors routinely supply and install their own acoustic attenuators / silencers to achieve project acoustic targets.
     * SWITCHBOARDS & ELECTRICAL DISTRIBUTION BOARDS (DBs): Mark as 'Marginal' (NOT 'Non-Compliant') if electrical switchboards, local DBs, motor starters, or electrical supply demarcation are omitted, unaddressed, or marked as 'by others / excluded', because mechanical/electrical contractors frequently provide their own local DBs and switchboards for cost-saving and site coordination.
   - 'Non-Compliant': Substantive capacity deficit (< -5%), invalid design operating conditions, or missing core physical HVAC equipment.

7. SPECIFICATION AMBIGUITY & HUMAN VERIFICATION FLAGGING:
   - Carefully analyze the specification for ambiguous, contradictory, incomplete, or vague engineering duties (e.g., conflicting fluid temperatures, unspecified static pressure baselines, ambiguous airflow metrics, missing demarcation for electrical starters/VSDs or controls, or missing ambient baselines).
   - Flag every ambiguity in 'specification_ambiguities' so the human engineer can verify or issue a formal addendum.

--- EXTRACTED METADATA CLUES ---
{clues_text}

--- SPECIFICATION TEXT ---
{spec_text}

{offers_prompt_section}

Return your evaluation strictly as a valid JSON object matching this structure:
{{
  "project_name": "Accurately Identified Project Name",
  "offer_columns": ["Column 1", "Column 2"],
  "executive_summary": "Objective executive summary comparing vendor submissions against specification requirements.",
  "specification_ambiguities": [
    {{
      "item": "Affected Equipment Tag or Parameter",
      "ambiguity": "Precise description of the specification ambiguity or conflicting requirement",
      "impact": "Practical impact on equipment sizing, pricing, or compliance",
      "verification_action": "Specific human clarification action required by consulting engineer"
    }}
  ],
  "scope_table": [
    {{
      "Parameter": "Scope of Supply",
      "Spec_Requirement": "Detailed requirement from spec",
      "vendors": {{
        "Column_Name": {{
          "value": "Brief offered scope",
          "status": "Compliant / Marginal / Non-Compliant"
        }}
      }}
    }}
  ],
  "units": [
    {{
      "unit_name": "Unit 1: [Equipment Tag and Duty]",
      "parameters": [
        {{
          "Parameter": "Supply Airflow",
          "Spec_Requirement": "3.30 m³/s",
          "vendors": {{
            "Column_Name": {{
              "value": "3.33 m³/s",
              "status": "Compliant"
            }}
          }}
        }}
      ],
      "discrepancies": {{
        "Column_Name": [
          "Factual technical note regarding variances, options, or unaddressed items."
        ]
      }}
    }}
  ]
}}
"""
    
    try:
        raw_content = request_text_completion(client, model_name, provider, user_prompt)
        data = parse_llm_json(raw_content)
    except Exception as e:
        raise Exception(f"API Interface Exception: {str(e)}")

    # Validate / Fallback for project_name
    proj = data.get("project_name")
    if not proj or str(proj).strip().lower() in ["unknown", "accurately identified project name", "project", "none"]:
        candidate = None
        if spec_clues.get("project_candidates"):
            candidate = spec_clues["project_candidates"][0]
        else:
            for v in vendor_offers:
                v_clues = extract_document_clues(v.get("text", ""))
                if v_clues.get("project_candidates"):
                    candidate = v_clues["project_candidates"][0]
                    break
        data["project_name"] = candidate or "HVAC Engineering Project"
    else:
        data["project_name"] = str(proj).strip()

    proj_name = data["project_name"]
    if specifier_company:
        data["specifier_company"] = specifier_company.strip()

    # Build comprehensive vendor mapping from user overrides, detected clues, and cleaned filenames
    vendor_alias_map = {}
    known_vendors_list = []
    for v in vendor_offers:
        fn = v.get("filename", "").strip()
        vn = v.get("vendor_name", "").strip()
        clues = extract_document_clues(v.get("text", ""), fn)
        cand = clues.get("vendor_candidate", "").strip()

        target_name = ""
        if vn and vn != fn:
            target_name = vn
        elif cand:
            target_name = cand
        else:
            target_name = clean_company_name(fn, proj_name)

        if target_name:
            known_vendors_list.append(target_name)
            if fn:
                vendor_alias_map[fn] = target_name
                vendor_alias_map[os.path.splitext(fn)[0]] = target_name
                # Dynamically map non-noise, non-project words from filename to target_name
                p_toks = {w.lower() for w in re.split(r'[\s_\-,.]+', proj_name) if len(w) >= 3} if proj_name else set()
                fn_tokens = [w for w in re.split(r'[-_.]+', os.path.splitext(fn)[0]) if len(w) >= 3 and w.lower() not in {"quote", "quotation", "tender", "offer", "pdf"}]
                for ft in fn_tokens:
                    if ft.lower() not in p_toks:
                        vendor_alias_map[ft] = target_name

    def normalize_col(c: str) -> str:
        clean_c = clean_company_name(c, proj_name)
        for old_k, new_k in vendor_alias_map.items():
            if old_k.lower() == clean_c.lower() or old_k.lower() in c.lower() or old_k.lower() in clean_c.lower():
                if "(" in clean_c and ")" in clean_c:
                    tier = clean_c[clean_c.find("("):clean_c.rfind(")")+1]
                    return f"{new_k} {tier}".strip()
                return new_k
        if not clean_c or (proj_name and clean_c.lower() in proj_name.lower()):
            assigned = [col.lower() for col in data.get("offer_columns", []) if col.lower() not in proj_name.lower()]
            for cand in known_vendors_list:
                if cand.lower() not in assigned:
                    return cand
        return clean_c

    # Remap offer_columns
    raw_columns = data.get("offer_columns", [])
    clean_columns = [normalize_col(c) for c in raw_columns if c]
    data["offer_columns"] = clean_columns

    # Remap scope_table
    if "scope_table" in data and isinstance(data["scope_table"], list):
        for row in data["scope_table"]:
            if "vendors" in row and isinstance(row["vendors"], dict):
                row["vendors"] = {normalize_col(k): val for k, val in row["vendors"].items()}

    # Remap units & enforce contractor demarcation rule (acoustics & switchboards -> Marginal)
    contractor_demarcation_kws = ["acoustic", "sound", "noise", "attenuat", "db(a)", "switchboard", "distribution board", " db ", "starter", "motor control"]
    if "units" in data and isinstance(data["units"], list):
        for u in data["units"]:
            for p in u.get("parameters", []):
                p_name = str(p.get("Parameter", "")).lower()
                is_contractor_scope = any(kw in p_name for kw in contractor_demarcation_kws)
                if "vendors" in p and isinstance(p["vendors"], dict):
                    remap_v = {}
                    for vk, val in p["vendors"].items():
                        norm_k = normalize_col(vk)
                        # Demarcation enforcement: acoustics and switchboards unaddressed/omitted -> Marginal
                        if is_contractor_scope and isinstance(val, dict):
                            curr_status = str(val.get("status", "")).lower()
                            val_text = str(val.get("value", "")).lower()
                            if "non" in curr_status or "fail" in curr_status:
                                if any(term in val_text for term in ["not", "omit", "by other", "by contractor", "excluded", "unaddress", "unconfirm", "n/a", "none"]) or not val_text:
                                    val["status"] = "Marginal"
                        remap_v[norm_k] = val
                    p["vendors"] = remap_v

            if "discrepancies" in u and isinstance(u["discrepancies"], dict):
                u["discrepancies"] = {normalize_col(k): val for k, val in u["discrepancies"].items()}

    # Sanitize Executive Summary Narrative (Dynamic substitution: clean vendor names instead of filenames)
    exec_summary = data.get("executive_summary", "")
    if exec_summary and isinstance(exec_summary, str):
        # 1. Replace filename-based vendor references with clean vendor names
        for old_fn, clean_vn in sorted(vendor_alias_map.items(), key=lambda item: len(item[0]), reverse=True):
            if len(old_fn) >= 4 and old_fn.lower() != clean_vn.lower() and (not proj_name or old_fn.lower() not in proj_name.lower()):
                exec_summary = re.sub(re.escape(old_fn), clean_vn, exec_summary, flags=re.IGNORECASE)
                exec_summary = re.sub(re.escape(os.path.splitext(old_fn)[0]), clean_vn, exec_summary, flags=re.IGNORECASE)

        # 2. Replace project-name tokens used as vendor subjects in the narrative
        if proj_name:
            proj_tokens = set()
            proj_tokens.add(proj_name)
            for w in re.split(r'[\s_\-,.]+', proj_name):
                if len(w) >= 3 and w.lower() not in {
                    "refurbishment", "project", "specification", "and", "for",
                    "the", "with", "from", "of", "upgrade", "modernization"
                }:
                    proj_tokens.add(w)
                    proj_tokens.add(f"the{w}")
                    proj_tokens.add(f"The {w}")

            verb_pattern = r'(omits|deviates|prices|offers|submits|fails|excludes|proposes|is|has|provides|delivers|meets|exceeds|falls|lacks|includes|specifies|states|confirms|rejects|accepts|notes|reports|claims|asserts|indicates|shows|demonstrates|delivers|represents|falls|lags|misses|breaches|violates)'

            unassigned_pool = [kv for kv in known_vendors_list if kv.lower() not in exec_summary.lower()]
            if unassigned_pool:
                replacement_idx = 0
                for variant in sorted(proj_tokens, key=len, reverse=True):
                    if len(variant) < 3:
                        continue
                    pattern = re.compile(
                        r'\b' + re.escape(variant) + r'\b\.?\s+' + verb_pattern,
                        flags=re.IGNORECASE
                    )
                    while True:
                        match = pattern.search(exec_summary)
                        if not match:
                            break
                        replacement_vendor = unassigned_pool[replacement_idx % len(unassigned_pool)]
                        replacement_idx += 1
                        start, end = match.span()
                        exec_summary = exec_summary[:start] + f'{replacement_vendor} {match.group(1)}' + exec_summary[end:]

        # 3. Collapse repeated adjacent fragments (e.g. "The Square. The Square. The Square.")
        changed = True
        while changed:
            changed = False
            m = re.search(r'\b([A-Za-z][A-Za-z0-9&\- ]{2,40})\.\s+\1\b', exec_summary)
            if m:
                exec_summary = exec_summary[:m.start()] + m.group(1) + '.' + exec_summary[m.end():]
                changed = True

        data["executive_summary"] = exec_summary

    # Calculate automated percentage compliance scores for each identified offer column
    calculate_vendor_scores(data, clean_columns, proj_name)

    # Attach quoted price / contract value to each vendor score row (for leaderboard pricing)
    vendor_price_map = {}

    def _add_price_keys(name, price_info):
        """Register price info under multiple keys so vendor-name variations match."""
        if not name:
            return
        cleaned = clean_company_name(name, proj_name)
        candidates = set()
        for cand in (cleaned, str(name).strip()):
            c = cand.strip().lower()
            if not c:
                continue
            candidates.add(c)
            # Also register the first significant token so 'Rain RAIN' matches 'Rain'
            toks = [t for t in re.split(r"[^a-z0-9]+", c) if t]
            if toks:
                candidates.add(toks[0])
        for cand in candidates:
            vendor_price_map.setdefault(cand, price_info)

    for v in vendor_offers:
        price_info = _extract_price_from_text(v.get("text", ""))
        _add_price_keys(v.get("vendor_name", ""), price_info)
        fn_stem = os.path.splitext(v.get("filename", ""))[0]
        _add_price_keys(fn_stem, price_info)

    def _lookup_price(name):
        if not name:
            return {"amount": None, "currency": None, "raw": None}
        cleaned = clean_company_name(name, proj_name)
        # Build candidates in priority order: exact names first, then first-token fallbacks.
        lookup_keys = []
        def _push(k):
            if k and k not in lookup_keys:
                lookup_keys.append(k)
        for cand in (cleaned, str(name).strip()):
            _push(cand.strip().lower())
        for cand in (cleaned, str(name).strip()):
            toks = [t for t in re.split(r"[^a-z0-9]+", cand.strip().lower()) if t]
            if toks:
                _push(toks[0])
        for key in lookup_keys:
            if key in vendor_price_map:
                return vendor_price_map[key]
        return {"amount": None, "currency": None, "raw": None}

    for vrow in data.get("vendor_scores", []):
        price_info = _lookup_price(vrow.get("vendor_name", ""))
        vrow["price_amount"] = price_info.get("amount")
        vrow["price_currency"] = price_info.get("currency")
        vrow["price_raw"] = price_info.get("raw")
    return data


def calculate_vendor_scores(data: dict, vendor_names: list, project_name: str = ""):
    """
    Calculates numerical % compliance scores for each vendor / offer column across evaluated parameters.
    Score = (Passed + 0.5 * Marginal) / Total * 100

    Vendors whose cleaned names collapse to the same canonical key (case-insensitive,
    project-name tokens stripped) are MERGED into a single leaderboard entry so the
    report never shows duplicate rows for the same logical vendor.
    """
    def _canonical(name: str) -> str:
        return clean_company_name(name, project_name).lower().strip()

    def _display(name: str) -> str:
        return clean_company_name(name, project_name)

    # Build ordered list of unique canonical vendors (first-seen display name wins)
    canonical_order = []          # list of canonical keys in first-seen order
    canonical_display = {}        # canonical key -> display name
    for v in vendor_names:
        ck = _canonical(v)
        if ck and ck not in canonical_display:
            canonical_display[ck] = _display(v)
            canonical_order.append(ck)

    for unit in data.get("units", []):
        for param in unit.get("parameters", []):
            for vk in param.get("vendors", {}).keys():
                ck = _canonical(vk)
                if ck and ck not in canonical_display:
                    canonical_display[ck] = _display(vk)
                    canonical_order.append(ck)

    for row in data.get("scope_table", []):
        for vk in row.get("vendors", {}).keys():
            ck = _canonical(vk)
            if ck and ck not in canonical_display:
                canonical_display[ck] = _display(vk)
                canonical_order.append(ck)

    scores = {ck: {"passed": 0, "marginal": 0, "failed": 0, "total": 0} for ck in canonical_order}

    # Tally from units (merge by canonical key)
    for unit in data.get("units", []):
        for param in unit.get("parameters", []):
            vendors_dict = param.get("vendors", {})
            for v_name, v_data in vendors_dict.items():
                ck = _canonical(v_name)
                if not ck:
                    continue
                if ck not in scores:
                    scores[ck] = {"passed": 0, "marginal": 0, "failed": 0, "total": 0}
                    canonical_order.append(ck)
                    canonical_display[ck] = _display(v_name)
                status = str(v_data.get("status", "")).lower()
                scores[ck]["total"] += 1
                if "marginal" in status or "confirm" in status or "tbc" in status or "option" in status or "oversiz" in status:
                    scores[ck]["marginal"] += 1
                elif "non" in status or "fail" in status or "reject" in status or "exclud" in status:
                    scores[ck]["failed"] += 1
                elif "compliant" in status or "pass" in status or "meet" in status:
                    scores[ck]["passed"] += 1
                else:
                    scores[ck]["marginal"] += 1

    vendor_summary = []
    seen_display = set()
    for ck in canonical_order:
        counts = scores[ck]
        total = counts["total"]
        # Skip vendors with no evaluated parameters (placeholder rows with 0/0/0)
        if total == 0:
            continue
        if total > 0:
            pct = round(((counts["passed"] + 0.5 * counts["marginal"]) / total) * 100, 1)
        else:
            pct = 0.0
        display_name = canonical_display.get(ck, ck)
        # Deduplicate by display name: keep the entry with the most evaluated parameters
        if display_name in seen_display:
            # Replace existing entry if this one has more data
            for i, existing in enumerate(vendor_summary):
                if existing["vendor_name"] == display_name:
                    if total > existing["total_count"]:
                        vendor_summary[i] = {
                            "vendor_name": display_name,
                            "compliance_percent": pct,
                            "passed_count": counts["passed"],
                            "marginal_count": counts["marginal"],
                            "failed_count": counts["failed"],
                            "total_count": total
                        }
                    break
            continue
        seen_display.add(display_name)
        vendor_summary.append({
            "vendor_name": display_name,
            "compliance_percent": pct,
            "passed_count": counts["passed"],
            "marginal_count": counts["marginal"],
            "failed_count": counts["failed"],
            "total_count": total
        })

    data["vendor_scores"] = vendor_summary


def compare_spec_with_offer(spec_text: str, offer_text: str) -> dict:
    """Backward compatibility wrapper for single offer analysis."""
    return compare_spec_with_offers(spec_text, [{"vendor_name": "Vendor Offer", "text": offer_text}])


def extract_document_parameters(doc_text: str, filename: str = "", doc_type_hint: str = "auto", user_preferences: dict = None) -> dict:
    """
    Extracts all relevant HVAC and engineering parameters from a single specification or vendor quotation.
    Summarises and tabulates the data without comparison, grouping parameters by physical equipment units.
    """
    client, model_name, provider = get_ai_client()
    
    clues = extract_document_clues(doc_text, filename)
    email_str = ", ".join(clues["emails"]) if clues["emails"] else "None found"
    domain_str = ", ".join(clues["domains"]) if clues["domains"] else "None"
    ref_str = ", ".join(clues["quote_refs"]) if clues["quote_refs"] else "None"
    proj_str = ", ".join(clues["project_candidates"][:2]) if clues["project_candidates"] else "None explicit"

    hint_instruction = ""
    if doc_type_hint and doc_type_hint.lower() != "auto":
        hint_instruction = f"\nUser Document Nature Hint: Treat this document specifically as a '{doc_type_hint}'."
    
    pref_instructions = build_user_preferences_instructions(user_preferences)

    user_prompt = f"""
You are an independent Principal HVAC Consulting Engineer.

Objective:
Extract all relevant HVAC, mechanical, electrical, and control engineering parameters specified in this single technical document (which may be an Engineering Specification / Equipment Schedule or a Vendor Quotation / Tender Submission).
Normalise engineering units cleanly (e.g. l/s, m³/s, kW, Pa, °C DB/WB, mm, V/Ph/Hz, dB(A), kg).

IMPORTANT:
This is a STANDALONE extraction. Do NOT perform any comparative scoring, compliance pass/fail, or supplier adjudication.
Present all extracted information in an authoritative, structured, summarised, and tabulated format.
{hint_instruction}
{pref_instructions}

Document Clues:
• Source File: {filename}
• Detected Email Domains: {domain_str} ({email_str})
• Detected References: {ref_str}
• Potential Project Names: {proj_str}

Adjudication & Extraction Guidelines:
1. PROJECT & ENTITY IDENTIFICATION:
   - Identify Project Name / Facility / Site (e.g., "Metro Center Central Plant Modernization", "Horizon Medical Center").
   - Identify Document Nature: "Specification" or "Vendor Quotation".
   - Identify Entity Name: Consulting Engineering firm or Vendor / Manufacturer (e.g., "AeroClima", "Carrier", "Trane").
   - Identify Document Reference / Quote Number / Revision.

2. EXECUTIVE TECHNICAL SUMMARY:
   - Provide an objective, comprehensive narrative summary of the document.
   - Use bold markdown headings (e.g., **Document Overview:**, **Salient HVAC Duties:**, **Scope & Demarcation:**).

3. GENERAL SCOPE & DEMARCATION MATRIX:
   - Tabulate general installation, electrical supply, controls / BMS interface, refrigerant type, piping connections, rigging, delivery, warranty, and demarcation items.
   - Each row: "Parameter", "Value", "Notes".

4. MULTI-UNIT EQUIPMENT SCHEDULES:
   - Break down equipment by physical unit / schedule (e.g., "CRAH Units", "AHU-01", "Chiller CH-01").
   - For EACH unit, extract an exhaustive list of all relevant HVAC parameters:
     - Airflows (l/s, m³/s), static pressures (ESP, TSP in Pa).
     - Thermal duties (total cooling, sensible cooling, heating in kW).
     - Coil metrics (air temps °C DB/WB, fluid temps, rows, fin spacing, pressure drops).
     - Fans & motors (EC plug, motor kW, RPM, SFP).
     - Electrical parameters (V, Ph, Hz, FLA, MCA, MOCP).
     - Acoustic data (sound pressure dB(A), sound power LW).
     - Dimensions & weights (L x W x H mm, weight kg).
     - Refrigeration (refrigerant, circuits, compressors).
     - Filtration & casing (pre-filter, final filter, casing thickness, leakage).
     - Controls (integrated controller, BACnet/Modbus card).
   - For each parameter: "Parameter", "Value", "Notes".
   - For EACH unit: "technical_notes" (list of factual engineering notes, features, or observations).

OUTPUT SCHEMA (STRICT JSON ONLY, NO WRAPPER TEXT):
{{
  "project_name": "Identified Project Name",
  "document_type": "Specification" or "Vendor Quotation",
  "document_title": "Identified Document Title / Reference",
  "entity_name": "Identified Company / Engineer / Vendor Name",
  "reference_number": "Reference Number or 'N/A'",
  "executive_summary": "**Document Overview:** ...\\n**Salient HVAC Duties:** ...",
  "scope_table": [
    {{
      "Parameter": "Scope of Supply / Demarcation / Power Supply",
      "Value": "Detailed value / scope description",
      "Notes": "Criteria / Demarcation notes"
    }}
  ],
  "units": [
    {{
      "unit_name": "Equipment Unit Tag & Description",
      "parameters": [
        {{
          "Parameter": "Parameter Name",
          "Value": "Normalized Value with Units",
          "Notes": "Engineering criteria or operating condition"
        }}
      ],
      "technical_notes": [
        "Factual engineering note regarding construction or options."
      ]
    }}
  ]
}}

DOCUMENT TEXT TO EXTRACT:
{doc_text}
"""
    try:
        raw_content = request_text_completion(client, model_name, provider, user_prompt)
    except Exception as e:
        raise Exception(f"API Interface Exception: {str(e)}")

    data = parse_llm_json(raw_content)

    # Fallback / sanitize project name
    proj = data.get("project_name")
    if not proj or str(proj).strip().lower() in ["unknown", "accurately identified project name", "project", "none"]:
        candidate = clues["project_candidates"][0] if clues.get("project_candidates") else ""
        data["project_name"] = candidate or (clean_company_name(filename) if filename else "HVAC Engineering Project")
    else:
        data["project_name"] = str(proj).strip()

    # Fallback for entity name
    if not data.get("entity_name") or str(data.get("entity_name")).strip().lower() in ["unknown", "none", "entity"]:
        if clues.get("domains"):
            data["entity_name"] = clean_company_name(clues["domains"][0])
        elif filename:
            data["entity_name"] = clean_company_name(filename)
        else:
            data["entity_name"] = "Engineering Document"
    else:
        data["entity_name"] = clean_company_name(data["entity_name"])

    return data



