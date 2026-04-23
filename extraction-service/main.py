import functions_framework
import os
import json
import re
import time
from datetime import datetime, timezone
from dateutil import parser

# Google Cloud Libraries
from google.cloud import storage, bigquery
from google.api_core.exceptions import PreconditionFailed, BadRequest, ResourceExhausted, ServiceUnavailable
import vertexai
from vertexai.generative_models import GenerativeModel, Part, GenerationConfig

# Helper functions
from tools.bq import (
    get_entry_number, retrieve_app_entry, add_claim_entry, 
    add_claim_activity_entry, add_claim_details_entry, update_claim_entry,
    get_env_settings
)

# ==============================================================================
# 0. GLOBAL INIT
# ==============================================================================
AI_PROJECT_ID = 'your-gcp-project-dev' 
LOCATION = "asia-southeast1"

vertexai.init(project=AI_PROJECT_ID, location=LOCATION)

storage_client = storage.Client()

# Allow changing the model dynamically via Environment Variables (Cloud Run Console)
model_name = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
gen_model = GenerativeModel(model_name)

def get_credentials(CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN):
    from google.oauth2.credentials import Credentials
    scope = ['https://www.googleapis.com/auth/cloud-platform', 'https://www.googleapis.com/auth/drive']
    return Credentials(
        token=None,
        refresh_token=REFRESH_TOKEN,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        token_uri="https://oauth2.googleapis.com/token",
        scopes=scope,
        quota_project_id=os.environ.get('GCP_PROJECT', 'your-gcp-project-dev')
    )

# ==============================================================================
# 1. PROMPTS
# ==============================================================================

MAIN_PROMPT = """
You are a Data Extraction Specialist.
Your input is a PDF containing an internal 'Claim Approval Form' form (Page 1) and supporting Invoices/ Debit Notes/ Credit Notes (Page 2+).

**TASK 1: MASTER DATA (JSON Object: AI_CLAIM_MASTER)**
- Extract 'CLAIM_ID', 'Total_Promo_Cost' 'Account_No', 'Account_Name' (Customer Name), 'CLAIM_Narration', 'Promo_Date_From', 'Promo_Date_To', 'Promo_Date_From_Split', 'Promo_Date_To_Split', 'Created_On'.

**TASK 2: ACTIVITY TABLE (JSON Array: AI_CLAIM_ACTIVITIES)**
- Look at the table grid at the bottom of the SAF form.
- **ROW GROUPING RULE:** A single row is defined by its horizontal alignment. If text is stacked vertically within the same column boundaries (e.g., 'CLIENT' over 'BRAND_B' or 'MICHELLE' over 'WEE LAY KWAN'), you MUST concatenate them into a single string with a space.
- **COLUMN ALIGNMENT RULE:** Use 'N/A' markers as anchor points for column positioning. If 'N/A' appears in the Sub Brand column, do not shift preceding text (like 'BRAND_B') into that column; keep it in the Brand column.
- Extract Brand, Sub Brand, Category, Marketing Ref, Charge Code, Activity, Amount, and Approver.

**TASK 3: SUPPORTING DOCS (JSON Array: AI_CLAIM_DETAILS)**
- Find valid commercial documents: "Invoice", "Tax Invoice", "Debit Note", "Credit Note", "DEBIT NOTE / PURCHASE RETURN".
- **STRICT FILTER:** Only extract documents where the Customer/Bill-To is **"CLIENT_COMPANY_NAME"**.
- Extract the 'Transaction_No', 'Transaction_Date', and 'Transaction_Amount' (Total).

FORMATTING: Extract dates EXACTLY as they appear on the document (e.g., "04/10/2025" or "04-10-2025"). DO NOT convert to YYYY-MM-DD. Amounts String "1500.00".
"""

RETRY_HEADER_PROMPT = """
**RECOVERY TASK: HEADER METADATA**
The previous extraction failed to capture critical fields.
1. Look ONLY at the "Claim Approval Form" form.
2. Extract 'CLAIM_ID' (text box), 'Account_No', 'Account_Name' (Customer Name), and 'Total_Promo_Cost'.
"""

RETRY_ACTVT_PROMPT = """
**RECOVERY TASK: ACTIVITY GRID**
The previous extraction returned an EMPTY Activity table.
1. Look at the **bottom half** of the "Claim Approval Form" form.
2. Find the table grid listing the brand, activity, and amounts.
3. Extract every row.
"""

RETRY_DETAILS_PROMPT = """
**RECOVERY TASK: SUPPORTING DOCUMENTS**
The previous extraction found NO valid invoices or debit notes.
1. Search all pages for "INVOICE", "Invoice", "Tax Invoice", "Debit Note", "Credit Note", or "Debit Advice".
2. **CHECK FILTER:** Verify if the document is **addressed to** a CLIENT entity. 
   
   **CRITICAL TRADING CONTEXT:** 
   - In Trade Claims/Rebates (e.g. from external retailers), Client is the "Supplier" in their system.
   - Therefore, the document might label Client as **"Supplier"** or **"Vendor"** in the address block. 
   - **THIS IS VALID.** If Client's address/IDs appear, extract it.

   **IDENTIFIERS (Look for these in the Recipient/Address block):**
   
   **A. MALAYSIA (the Client):**
   - Reg No: "XXXXXXXX", "XXXXXX-X"
   - Tax/TIN: "XXXXXXXXXX", "XXXXXXXXXXXXXXXXXXX"
   - Address: "Client HQ Building", "Client Street Address"

   **B. INDONESIA (PT. Perusahaan Industri Ceres / PT. Nirwana Lestari):**
   - Address: "Client SEA Address 1", "Client SEA Address 2"
   - NPWP: "01.000" (prefix)

   **C. SINGAPORE (Client Limited):**
   - Reg No/UEN: "XXXXXXXXX"
   - Address: "Client SG Building"

   **D. PHILIPPINES (the Client, Inc.):**
   - Address: "Client PH Street", "Client PH City"

3. If ANY of these identifiers appear, extract 'Transaction_No', 'Transaction_Date', and 'Transaction_Amount'.
"""

RECLASSIFY_PROMPT = """
You previously identified a document as "E-Invoice". 
Look specifically at the document with Transaction No: "{t_no}" and Amount: "{t_amt}".
Read the EXACT title printed at the top of that document.
Classify it as either "Tax Invoice" or "Invoice".
If you are unsure, default to "Invoice".
"""

REINE_RETAILER_D_PROMPT = """
You extracted a Transaction Number "{t_no}" for supplier "RETAILER_D".
However, the extracted number contains only digits, and this supplier usually has a prefix (alphabets) in front of the numbers.
Look specifically at the document with Amount: "{t_amt}".
Locate the Invoice Number or Document Number again.
Return the FULL value, including any letters/prefixes (e.g., 'INV12345', 'M12345').
If the document truly has no prefix, return the number exactly as is.
"""

FIX_NAMES_PROMPT = """
The document with Transaction No "{t_no}" and Amount "{t_amt}" was extracted with "CLIENT_COMPANY" as the Supplier/Customer Name.
This is incorrect. We need the name of the EXTERNAL party (the Vendor or the Customer that is NOT Client).
Look at the logo, the letterhead, or the 'Bill To'/'From' fields.
Return the exact name of the other company (e.g. "RETAILER_A", "RETAILER_B", "RETAILER_C", "RETAILER_D").
"""

# ==============================================================================
# 2. SCHEMAS
# ==============================================================================

_FULL_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "AI_CLAIM_MASTER": {
            "type": "OBJECT",
            "properties": {
                "CLAIM_ID": {"type": "STRING"}, 
                "Master_Ref": {"type": "STRING"},
                "Created_On": {"type": "STRING"},
                "Account_No": {"type": "STRING"}, 
                "Account_Name": {"type": "STRING"},
                "CLAIM_Narration": {"type": "STRING"}, 
                "Promo_Date_From": {"type": "STRING"},
                "Promo_Date_To": {"type": "STRING"},
                "Promo_Date_From_Split": {"type": "STRING"},
                "Promo_Date_To_Split": {"type": "STRING"},
                "Total_Promo_Cost": {"type": "STRING"}
            }
        },
        "AI_CLAIM_ACTIVITIES": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "Activity": {"type": "STRING"}, "Brand": {"type": "STRING"}, "Sub_Brand": {"type": "STRING"},
                    "Charge_Code": {"type": "STRING"}, "Category": {"type": "STRING"}, "Marketing_Ref": {"type": "STRING"},
                    "Amount": {"type": "STRING"}, "Approval": {"type": "STRING"}
                }
            }
        },
        "AI_CLAIM_DETAILS": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "Document_Type": {"type": "STRING"}, "Supplier_Name": {"type": "STRING"},
                    "Customer_Name": {"type": "STRING"}, "Transaction_No": {"type": "STRING"},
                    "Transaction_Date": {"type": "STRING"}, "Transaction_Amount": {"type": "STRING"}
                }
            }
        }
    }
}

_HEADER_SCHEMA = { "type": "OBJECT", "properties": { "AI_CLAIM_MASTER": _FULL_SCHEMA["properties"]["AI_CLAIM_MASTER"] } }
_ACTVT_SCHEMA = { "type": "OBJECT", "properties": { "AI_CLAIM_ACTIVITIES": _FULL_SCHEMA["properties"]["AI_CLAIM_ACTIVITIES"] } }
_DETAILS_SCHEMA = { "type": "OBJECT", "properties": { "AI_CLAIM_DETAILS": _FULL_SCHEMA["properties"]["AI_CLAIM_DETAILS"] } }
_RECLASS_SCHEMA = { "type": "OBJECT", "properties": { "Document_Type": {"type": "STRING", "enum": ["Tax Invoice", "Invoice"]} } }
_RETAILER_D_SCHEMA = { "type": "OBJECT", "properties": { "Transaction_No": {"type": "STRING"} } }
_NAME_FIX_SCHEMA = { "type": "OBJECT", "properties": { "Counterparty_Name": {"type": "STRING"} } }

# ==============================================================================
# 3. CORE LOGIC
# ==============================================================================

def format_money(val):
    if not val or str(val).lower() in ["null", "none", ""]: return "0.00"
    clean = re.sub(r'[^\d.]', '', str(val))
    try: return "{:.2f}".format(float(clean)) if clean else "0.00"
    except: return "0.00"

def call_gemini_with_retry(inputs, schema, max_retries=4):
    """
    Wraps gen_model.generate_content with exponential backoff for 429/503 errors.
    """
    delay = 5 # Initial delay in seconds
    for attempt in range(max_retries):
        try:
            return gen_model.generate_content(
                inputs,
                generation_config=GenerationConfig(
                    temperature=0.0, 
                    response_mime_type="application/json", 
                    response_schema=schema
                )
            )
        except (ResourceExhausted, ServiceUnavailable) as e:
            if attempt < max_retries - 1:
                print(f"--> [QUOTA] 429/503 Error. Retrying in {delay}s...")
                time.sleep(delay)
                delay *= 2 # Exponential backoff: 5s, 10s, 20s, 40s
            else:
                print(f"--> [FAIL] Vertex AI Exhausted after {max_retries} attempts.")
                raise e
        except Exception as e:
            raise e

def clean_extracted_data(data):
    def format_date(val):
        if not val or str(val).lower() in ["null", "none", ""]: return None
        date_str = str(val).strip().upper()
        date_str = date_str.replace("SEPT-", "SEP-").replace("SEPT ", "SEP ")
        try:
            dt = parser.parse(date_str, dayfirst=True)
            return dt.strftime("%Y-%m-%d") 
        except Exception:
            print(f"--> [WARN] Could not parse date: {val}")
            return None 

    header = data.get("AI_CLAIM_MASTER", {}) or {}
    saf_id = str(header.get("CLAIM_ID", "")).strip()
    created_on = format_date(header.get("Created_On"))
    
    header["CLAIM_ID"] = saf_id
    header["Created_On"] = created_on
    header["Promo_Date_From"] = format_date(header.get("Promo_Date_From"))
    header["Promo_Date_To"] = format_date(header.get("Promo_Date_To"))
    header["Promo_Date_From_Split"] = format_date(header.get("Promo_Date_From_Split"))
    header["Promo_Date_To_Split"] = format_date(header.get("Promo_Date_To_Split"))
    header["Total_Promo_Cost"] = format_money(header.get("Total_Promo_Cost"))

    activities = data.get("AI_CLAIM_ACTIVITIES", []) or []
    for row in activities:
        row["CLAIM_ID"] = saf_id
        row["Created_On"] = created_on
        row["Amount"] = format_money(row.get("Amount"))

    details = data.get("AI_CLAIM_DETAILS", []) or []
    valid_details = []
    seen = set()
    
    VALID_TYPES = ["INVOICE", "CREDIT", "DEBIT", "PURCHASE RETURN"]
    INVALID_DOCS = ["ADVICE", "STATEMENT", "RETURN NOTE", "RETURN ADVISE"]
    
    for row in details:
        row["CLAIM_ID"] = saf_id
        row["Created_On"] = created_on
        t_no = str(row.get("Transaction_No", ""))
        t_amt = format_money(row.get("Transaction_Amount"))
        row["Transaction_Date"] = format_date(row.get("Transaction_Date"))
        
        raw_cust = str(row.get("Customer_Name", "")).strip()
        raw_supp = str(row.get("Supplier_Name", "")).strip()
        
        cust_upper = raw_cust.upper()
        supp_upper = raw_supp.upper()
        doc_type = str(row.get("Document_Type", "")).upper()

        if "CLIENT" not in cust_upper and "CLIENT" not in supp_upper: 
            continue

        if not any(valid in doc_type for valid in VALID_TYPES): continue
        if any(bad in doc_type for bad in INVALID_DOCS) and "PURCHASE RETURN" not in doc_type: continue
        
        external_party = ""
        if "CLIENT" in supp_upper:
            external_party = raw_cust 
        elif "CLIENT" in cust_upper:
            external_party = raw_supp 
        
        if external_party and "CLIENT" not in external_party.upper():
            row["Supplier_Name"] = external_party
            row["Customer_Name"] = external_party
            row["Name"] = external_party
        else:
            row["Name"] = raw_supp or raw_cust

        dedupe_key = f"{t_no}_{t_amt}"
        if dedupe_key in seen: continue
        seen.add(dedupe_key)
        
        row["Transaction_Amount"] = t_amt
        valid_details.append(row)

    return {"AI_CLAIM_MASTER": header, "AI_CLAIM_ACTIVITIES": activities, "AI_CLAIM_DETAILS": valid_details}

def refine_e_invoices(pdf_part, data, event_id):
    details = data.get("AI_CLAIM_DETAILS", [])
    if not details: return data
    dirty = False
    for i, row in enumerate(details):
        dtype = str(row.get("Document_Type", "")).lower()
        if "e-invoice" in dtype:
            t_no = row.get("Transaction_No", "Unknown")
            t_amt = row.get("Transaction_Amount", "0.00")
            print(f"--> [AI] Event {event_id}: Reclassifying E-Invoice (Ref: {t_no})...")
            try:
                prompt = RECLASSIFY_PROMPT.format(t_no=t_no, t_amt=t_amt)
                res = call_gemini_with_retry([pdf_part, prompt], _RECLASS_SCHEMA)
                new_type_json = json.loads(res.text)
                new_type = new_type_json.get("Document_Type")
                if new_type:
                    print(f"--> [AI] Refined: '{row.get('Document_Type')}' -> '{new_type}'")
                    row["Document_Type"] = new_type
                    dirty = True
            except Exception as e:
                print(f"--> [WARN] Reclassification failed for {t_no}: {e}")
                row["Document_Type"] = "Invoice" 

    if dirty: data["AI_CLAIM_DETAILS"] = details
    return data

def refine_multicare_invoices(pdf_part, data, event_id):
    details = data.get("AI_CLAIM_DETAILS", [])
    if not details: return data
    dirty = False
    for row in details:
        name = str(row.get("Name", "")).upper()
        if "RETAILER_D" in name:
            t_no = str(row.get("Transaction_No", "")).strip()
            if t_no.replace(" ", "").isdigit():
                t_amt = row.get("Transaction_Amount", "0.00")
                print(f"--> [AI] Event {event_id}: Refining Multicare Invoice (Ref: {t_no})...")
                try:
                    prompt = REINE_RETAILER_D_PROMPT.format(t_no=t_no, t_amt=t_amt)
                    res = call_gemini_with_retry([pdf_part, prompt], _RETAILER_D_SCHEMA)
                    result_json = json.loads(res.text)
                    new_no = str(result_json.get("Transaction_No", "")).strip()
                    if new_no and new_no != t_no:
                        print(f"--> [AI] Refined Multicare: '{t_no}' -> '{new_no}'")
                        row["Transaction_No"] = new_no
                        dirty = True
                    else:
                        print(f"--> [AI] Multicare confirmed no prefix exists.")
                except Exception as e:
                    print(f"--> [WARN] Multicare refinement failed: {e}")

    if dirty: data["AI_CLAIM_DETAILS"] = details
    return data

def refine_party_names(pdf_part, data, event_id):
    details = data.get("AI_CLAIM_DETAILS", [])
    if not details: return data
    dirty = False
    for row in details:
        current_name = str(row.get("Supplier_Name", "")).upper()
        if "CLIENT_COMPANY" in current_name or current_name == "":
            t_no = row.get("Transaction_No", "Unknown")
            t_amt = row.get("Transaction_Amount", "0.00")
            print(f"--> [AI] Event {event_id}: Fixing Self-Ref Name for {t_no} (Current: {current_name})...")
            try:
                prompt = FIX_NAMES_PROMPT.format(t_no=t_no, t_amt=t_amt)
                res = call_gemini_with_retry([pdf_part, prompt], _NAME_FIX_SCHEMA)
                result_json = json.loads(res.text)
                new_name = str(result_json.get("Counterparty_Name", "")).strip().upper()
                if new_name and "CLIENT" not in new_name:
                    print(f"--> [AI] Name Fixed: '{current_name}' -> '{new_name}'")
                    row["Supplier_Name"] = new_name
                    row["Customer_Name"] = new_name
                    row["Name"] = new_name
                    dirty = True
            except Exception as e:
                print(f"--> [WARN] Name fix failed: {e}")
    if dirty: data["AI_CLAIM_DETAILS"] = details
    return data

def cross_fill_and_heal(data, expected_saf_id=None):
    header = data.get("AI_CLAIM_MASTER", {})
    details = data.get("AI_CLAIM_DETAILS", [])
    
    party_name = header.get("Account_Name", "")
    
    # FIX: If Account_Name is missing OR mistakenly extracted as "Client", force heal it
    if not party_name or str(party_name).lower() in ["null", "none", ""] or "client" in str(party_name).lower():
        party_name = "" # Reset it
        for row in details:
            supp_name = row.get("Supplier_Name")
            if supp_name and str(supp_name).lower() not in ["null", "none", ""] and "client" not in str(supp_name).lower():
                party_name = supp_name
                break
    
    if party_name:
        header["Account_Name"] = party_name
        for row in details:
            if not row.get("Supplier_Name") or str(row.get("Supplier_Name")).lower() in ["null", "none", ""]:
                row["Supplier_Name"] = party_name
                row["Name"] = party_name

    current_saf_id = header.get("CLAIM_ID")
    if (not current_saf_id or str(current_saf_id).lower() in ["null", "none", ""]):
        if expected_saf_id:
            print(f"--> [HEAL] CLAIM_ID missing. Forcing ID from filename: {expected_saf_id}")
            header["CLAIM_ID"] = expected_saf_id
            header["_healed_id"] = True 
        
    final_id = header.get("CLAIM_ID")
    if final_id:
        for row in data.get("AI_CLAIM_ACTIVITIES", []): row["CLAIM_ID"] = final_id
        for row in details: row["CLAIM_ID"] = final_id

    data["AI_CLAIM_MASTER"] = header
    data["AI_CLAIM_DETAILS"] = details
    return data

def assess_completeness(data):
    header = data.get("AI_CLAIM_MASTER", {}) or {}
    actvt = data.get("AI_CLAIM_ACTIVITIES", []) or []
    details = data.get("AI_CLAIM_DETAILS", []) or []
    
    missing_flags = {"header": False, "actvt": False, "details": False}
    
    hid = header.get("CLAIM_ID")
    hacc = header.get("Account_No")
    htot = header.get("Total_Promo_Cost")
    
    if not hid or str(hid).lower() == "null": missing_flags["header"] = True
    elif not hacc or str(hacc).lower() == "null": missing_flags["header"] = True
    elif not htot or htot == "0.00": missing_flags["header"] = True
    
    if not actvt: missing_flags["actvt"] = True
    if not details: missing_flags["details"] = True
        
    return missing_flags

def extract_pdf_with_smart_recovery(pdf_path, event_id, expected_saf_id):
    with open(pdf_path, "rb") as f: 
        pdf_bytes = f.read()
    pdf_part = Part.from_data(pdf_bytes, "application/pdf")

    print(f"--> [AI] Event {event_id}: Attempt 1 (Full Scan)")
    try:
        res = call_gemini_with_retry([pdf_part, MAIN_PROMPT], _FULL_SCHEMA)
        current_data = clean_extracted_data(json.loads(res.text))
    except Exception as e:
        print(f"--> [ERR] Attempt 1 Failed: {e}")
        current_data = {"AI_CLAIM_MASTER": {}, "AI_CLAIM_ACTIVITIES": [], "AI_CLAIM_DETAILS": []}

    status = assess_completeness(current_data)
    
    if status["header"]:
        print(f"--> [AI] Recovering Header...")
        try:
            res_h = call_gemini_with_retry([pdf_part, RETRY_HEADER_PROMPT], _HEADER_SCHEMA)
            new_h_data = clean_extracted_data(json.loads(res_h.text))
            old_h = current_data["AI_CLAIM_MASTER"]
            new_h = new_h_data.get("AI_CLAIM_MASTER", {})
            for k, v in new_h.items():
                if v and str(v).lower() not in ["null", "none", "", "0.00"]:
                    old_h[k] = v
            current_data["AI_CLAIM_MASTER"] = old_h
        except Exception as e:
            print(f"--> [WARN] Header recovery failed: {e}")

    if status["actvt"]:
        print(f"--> [AI] Recovering Activity Table...")
        try:
            res_a = call_gemini_with_retry([pdf_part, RETRY_ACTVT_PROMPT], _ACTVT_SCHEMA)
            new_a_data = clean_extracted_data(json.loads(res_a.text))
            rows = new_a_data.get("AI_CLAIM_ACTIVITIES", [])
            if rows: current_data["AI_CLAIM_ACTIVITIES"] = rows
        except Exception as e:
            print(f"--> [WARN] Activity recovery failed: {e}")

    if status["details"]:
        print(f"--> [AI] Recovering Details...")
        try:
            res_d = call_gemini_with_retry([pdf_part, RETRY_DETAILS_PROMPT], _DETAILS_SCHEMA)
            new_d_data = clean_extracted_data(json.loads(res_d.text))
            docs = new_d_data.get("AI_CLAIM_DETAILS", [])
            if docs: current_data["AI_CLAIM_DETAILS"] = docs
        except Exception as e:
            print(f"--> [WARN] Details recovery failed: {e}")

    current_data = refine_e_invoices(pdf_part, current_data, event_id)
    current_data = refine_multicare_invoices(pdf_part, current_data, event_id)
    current_data = refine_party_names(pdf_part, current_data, event_id)

    return cross_fill_and_heal(current_data, expected_saf_id)

def reconcile_document(bucket_name, blob_name, event_id):
    parts = blob_name.replace(".pdf", "").split("_")
    raw_id = parts[1] if len(parts) > 1 else blob_name
    
    # Initialize variable for logging in catch block
    dr_number = "Unknown" 

    print(f"--> [START] Processing file: {blob_name} (Event: {event_id})")

    CLIENT_ID = os.environ['CLIENT_ID']
    CLIENT_SECRET = os.environ['CLIENT_SECRET']
    REFRESH_TOKEN = os.environ['REFRESH_TOKEN']
    creds = get_credentials(CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN)

    conf = get_env_settings()
    bq_client = bigquery.Client(
        credentials=creds, 
        project=conf['project_id'], 
        location="asia-southeast1"
    )
    bucket = storage_client.bucket(bucket_name)
    lock_blob = bucket.blob(f"worker_locks/{raw_id}.lock")
    
    if lock_blob.exists():
        try:
            lock_blob.reload()
            age = datetime.now(timezone.utc) - lock_blob.updated
            if age.total_seconds() > 60:
                print(f"--> [LOCK] Found stale lock for {blob_name} ({raw_id}). Age: {age}. Breaking it.")
                try: lock_blob.delete()
                except Exception: pass
            else:
                print(f"--> [SKIP] {blob_name} is currently locked (Age: {age}).")
                return "Locked"
        except Exception:
            return "Locked"

    try:
        lock_blob.upload_from_string(f"Locked by {event_id}", if_generation_match=0)
    except PreconditionFailed:
        print(f"--> [SKIP] {blob_name} was just locked by another worker.")
        return "Locked"

    local_pdf = f"/tmp/{event_id}.pdf"
    
    try:
        dataset_id = os.environ.get('DATASET_ID') 
        entry_data = retrieve_app_entry(bq_client, dataset_id, raw_id)
        
        if not entry_data:
            print(f"--> [EXIT] {raw_id} not found in BigQuery (Dataset: {dataset_id}). File: {blob_name}")
            return "Entry Not Found"

        # Capture DR Number for Logging
        dr_number = entry_data.get('DRNUMBER', 'Unknown_DR')

        if str(entry_data.get('AI_STATUS', '')).upper() == 'SUCCESS':
            print(f"--> [DONE] DR: {dr_number} already processed.")
            return "Done"

        blob = bucket.blob(blob_name)
        if not blob.exists(): return "Blob Missing"
        blob.download_to_filename(local_pdf)

        # Variables for Retry Logic
        final_pdf_json = None
        final_header = None
        final_status = 'FAILED'
        final_error_codes = ''
        
        target_saf_id = entry_data['DRNUMBER'] 
        bq_account_name = entry_data['SAP_ACCOUNTNAME'] 
        bq_total_cost = entry_data['ACTUALTOTALPROMOCOST'] 
        apex_type = entry_data['FOUND_TYPE'] 
        
        # --- RETRY LOOP FOR ENTIRE DOCUMENT (Extraction + Validation) ---
        MAX_RETRIES = 3 # Initial + 2 Retries
        for attempt in range(MAX_RETRIES):
            print(f"--> [ATTEMPT {attempt + 1}/{MAX_RETRIES}] Extracting content for DR: {dr_number}...")
            
            pdf_json = extract_pdf_with_smart_recovery(local_pdf, event_id, raw_id)
            header = pdf_json.get("AI_CLAIM_MASTER", {})
            if not header.get("CLAIM_ID"):
                 # If essential data missing, this attempt failed hard.
                 if attempt < MAX_RETRIES - 1:
                     print(f"--> [RETRY] Critical extraction failure (No CLAIM_ID). Retrying...")
                     continue

            print(f"--> [VALIDATE] Checking data for DR: {dr_number} (Attempt {attempt + 1})")
            
            extracted_saf_id = header.get("CLAIM_ID")
            extracted_account = header.get("Account_Name")
            
            error_list = []

            if extracted_account != bq_account_name:
                error_list.append(f'{apex_type}_ERR001')

            details_total_cost = 0.00
            for row in pdf_json.get('AI_CLAIM_DETAILS', []):
                try:
                    val = str(row.get('Transaction_Amount', '0')).replace(',', '')
                    details_total_cost += float(val)
                except ValueError:
                    pass
            
            try:
                if bq_total_cost is None: bq_cost_float = 0.00
                else: bq_cost_float = float(bq_total_cost)
            except (ValueError, TypeError):
                bq_cost_float = 0.00

            if f"{bq_cost_float:.2f}" != f"{details_total_cost:.2f}":
                 error_list.append(f'{apex_type}_ERR002')

            if (target_saf_id != extracted_saf_id) or header.get("_healed_id"):
                error_list.append(f'{apex_type}_ERR003')

            # Save state
            final_pdf_json = pdf_json
            final_header = header
            final_error_codes = ", ".join(error_list)

            if not error_list:
                final_status = 'SUCCESS'
                print(f"--> [SUCCESS] Validation Passed for DR: {dr_number}.")
                break # Exit loop immediately on success
            else:
                final_status = 'FAILED'
                print(f"--> [WARN] Validation Failed for DR: {dr_number} (Attempt {attempt + 1}): {final_error_codes}")
                
                # If not last attempt, wait briefly and retry
                if attempt < MAX_RETRIES - 1:
                    print(f"--> [RETRY] Retrying entire extraction due to validation failure...")
                    time.sleep(2)
        # -------------------------------------------------------------

        if final_header.get("CLAIM_ID") != target_saf_id:
            print(f"--> [WARN] Forcing DB ID {target_saf_id} over extracted ID {final_header.get('CLAIM_ID')} for storage.")
            final_header['CLAIM_ID'] = target_saf_id

        execution_no = get_entry_number(bq_client, dataset_id, target_saf_id)

        final_header.pop("Promo_Date_From_Split", None)
        final_header.pop("Promo_Date_To_Split", None)

        add_claim_entry(
            bq_client, dataset_id, 
            final_header, 
            final_header.get('Total_Promo_Cost', '0.00'), 
            execution_no, 
            final_status,       
            final_error_codes,  
            entry_data['CLAIMSHAREFILE'], 
            apex_type, 
            target_saf_id
        )
        
        for row in final_pdf_json['AI_CLAIM_ACTIVITIES']:
            row['CLAIM_ID'] = target_saf_id
            add_claim_activity_entry(bq_client, dataset_id, row, execution_no, target_saf_id)
            
        for row in final_pdf_json['AI_CLAIM_DETAILS']:
            row['CLAIM_ID'] = target_saf_id
            add_claim_details_entry(bq_client, dataset_id, row, execution_no, target_saf_id)
        
        target_table_hint = entry_data.get('_TARGET_TABLE') 
        max_retries = 5
        for attempt in range(max_retries):
            try:
                update_claim_entry(
                    bq_client, dataset_id, 
                    entry_data['APP_UID'], 
                    target_saf_id, 
                    final_status,       
                    final_error_codes, 
                    entry_data['APP_NUMBER'],
                    target_table_hint 
                )
                print(f"--> [DONE] DR: {dr_number} | Final Status: {final_status}.")
                break 
            except BadRequest as e:
                if "concurrent update" in str(e).lower():
                    if attempt < max_retries - 1:
                        sleep_time = (attempt + 1) * 2 
                        print(f"--> [BQ RETRY] Concurrent update conflict. Retrying in {sleep_time}s...")
                        time.sleep(sleep_time)
                        continue
                raise e

    except Exception as e:
        print(f"--> [FAIL] Error processing DR: {dr_number} (File: {blob_name}): {e}")
        raise e 
        
    finally:
        try:
            if lock_blob.exists():
                lock_blob.delete()
        except Exception as e:
            print(f"--> [WARN] Failed to release lock {raw_id}: {e}")
            
        if os.path.exists(local_pdf): os.remove(local_pdf)

    return "Success"

@functions_framework.cloud_event
def main(cloud_event):
    event_id = cloud_event["id"]
    timestamp = cloud_event["time"]
    
    if (datetime.now(timezone.utc) - parser.parse(timestamp)).total_seconds() > 300:
        return "Stale"

    data = cloud_event.data
    bucket_name = data["bucket"]
    blob_name = data["name"]
    
    if blob_name.lower().endswith(".pdf"):
        return reconcile_document(bucket_name, blob_name, event_id)
            
    return "Skipped"
