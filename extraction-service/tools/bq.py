import os
from google.cloud import bigquery
from datetime import datetime
from .sql import format_sql_value, format_bq_date_value
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

# ==============================================================================
# ENVIRONMENT CONFIGURATION
# ==============================================================================
# ==============================================================================
# ENVIRONMENT CONFIGURATION
# ==============================================================================
ENV_CONFIG = {
    'DEV': {
        'project_id': 'your-gcp-project-dev',
        'dataset_id': 'CLIENT_AI',
        'write_project_id': 'your-gcp-project-dev', 
        'mode': 'SPLIT_TABLES',
        'read_table_pattern': 'CLAIM_{type}_V1',
        'write_table_pattern': 'CLAIM_{type}_V1',
        'update_method': 'DIRECT_SQL'
    },
    'TEST': {
        'project_id': 'your-gcp-project-prod',
        'dataset_id': 'CLIENT_AI',
        'write_project_id': 'your-gcp-project-prod',
        'mode': 'SPLIT_TABLES',
        'read_table_pattern': 'AI_UAT_CLAIM_{type}',
        'write_table_pattern': 'AI_UAT_CLAIM_{type}',
        'update_method': 'STORED_PROC_SHEETS'
    },
    'PROD': {
        'project_id': 'your-gcp-project-dev', # Default project for BQ Client execution
        
        'dataset_id': 'CLIENT_AI',
        'write_project_id': 'your-gcp-project-prod', # Where AI_CLAIM_MASTER results go
        'mode': 'VIEW_READ_TABLE_WRITE',
        
        # --- FIXED: Now points to the correct PROD project for the View ---
        'read_project_id': 'your-gcp-project-prod',  
        'read_view_ar': 'CLAIM_VIEW_AR_V1',  
        
        # WRITE STATUS UPDATES TO THIS TABLE (in your-gcp-project-prod)
        'update_project_id': 'your-gcp-project-prod',
        'update_table_name': 'CLAIM_AP_DETAILS',
        
        'update_method': 'DIRECT_SQL'
    }
}

def get_env_settings():
    env = os.environ.get('ENV', 'TEST').upper()
    return ENV_CONFIG.get(env, ENV_CONFIG['TEST'])

# ==============================================================================
# READ OPERATIONS
# ==============================================================================

def get_entry_number(bq_client, dataset_id, document_number):
    """Retrieves the next extraction sequence number."""
    conf = get_env_settings()
    full_table_id = f"{conf['write_project_id']}.{dataset_id}.AI_CLAIM_MASTER"
    
    query = f"SELECT COALESCE(MAX(Extraction_Seq_No), 0) AS latest_no FROM `{full_table_id}` WHERE CLAIM_ID = '{document_number}'"
    results = bq_client.query(query, location="asia-southeast1").result()
    return next(results)['latest_no'] + 1

def retrieve_app_entry(bq_client, dataset_id, search_val, apex_type="AR"):
    """
    Retrieves entry based on Environment Logic.
    """
    conf = get_env_settings()
    search_val = search_val.strip()
    is_uuid = len(search_val) > 20 
    col_name = "APP_UID" if is_uuid else "DRNUMBER"
    
    target_read_source = ""
    target_write_source = ""

    # --- 1. DETERMINE SOURCES ---
    if conf['mode'] == 'SPLIT_TABLES':
        # DEV or TEST
        suffix = conf['read_table_pattern'].format(type=apex_type)
        target_read_source = f"{conf['project_id']}.{dataset_id}.{suffix}"
        target_write_source = target_read_source # Read/Write same table
        where_clause = f"TRIM({col_name}) = '{search_val}'"
    
    elif conf['mode'] == 'VIEW_READ_TABLE_WRITE':
        # FIX: The Extraction AI must read from the PHYSICAL table, 
        # because the View hides rows that are currently marked as 'PROCESSING'.
        target_read_source = f"{conf['update_project_id']}.{dataset_id}.{conf['update_table_name']}"
        target_write_source = target_read_source
        
        # Since we are querying the physical table, we must specify Customer/Supplier filter manually
        filter_val = 'Customer' if apex_type == 'AR' else 'Supplier'
        where_clause = f"TRIM({col_name}) = '{search_val}' AND CUSTOMERSUPPLIEROPTION = '{filter_val}'"

    # --- 2. EXECUTE QUERY ---
    print(f"--> [DEBUG] ({os.environ.get('ENV')}) Reading from {target_read_source}")

    query = f"""
        SELECT APP_UID, APP_NUMBER, DRNUMBER, CLAIMSHAREFILE, SAP_ACCOUNTNAME, ACTUALTOTALPROMOCOST, AI_STATUS 
        FROM `{target_read_source}` 
        WHERE {where_clause}
        LIMIT 1
    """
    
    results = bq_client.query(query, location="asia-southeast1").result()
    row = next(results, None)
    
    if row:
        res = dict(row)
        res['FOUND_TYPE'] = apex_type
        # CRITICAL: Pass the physical table for the update function to use later
        res['_TARGET_TABLE'] = target_write_source 
        return res

    # Fallback: If not found in AR, try AP
    if apex_type == "AR":
        print(f"--> [DEBUG] Not found in AR context, trying AP context...")
        return retrieve_app_entry(bq_client, dataset_id, search_val, "AP")
    
    return None

# ==============================================================================
# WRITE OPERATIONS (AI_CLAIM_MASTER Tables)
# ==============================================================================

def add_claim_entry(bq_client, dataset_id, h, total, exec_no, status, errs, url, apex, doc_num):
    conf = get_env_settings()
    table_id = f"{conf['write_project_id']}.{dataset_id}.AI_CLAIM_MASTER"
    
    created = h.get('Created_On') or datetime.now().strftime('%d-%m-%Y')
    
    query = f'''INSERT INTO `{table_id}` 
                (AI_Document_Type, CLAIM_ID, Created_On, Extraction_Seq_No, Account_No, Account_Name, CLAIM_Narration, Promo_Date_From, Promo_Date_To, Status, Status_Date_Time, Error_Code, URL, Total_Promo_Cost)
                VALUES ("{apex}_CLAIM", {format_sql_value(doc_num)}, {format_bq_date_value(created)}, {exec_no}, {format_sql_value(h.get('Account_No'))}, {format_sql_value(h.get('Account_Name'))}, {format_sql_value(h.get('CLAIM_Narration'))}, {format_bq_date_value(h.get('Promo_Date_From'))}, {format_bq_date_value(h.get('Promo_Date_To'))}, "{status}", CURRENT_DATETIME(), "{errs}", "{url}", {format_sql_value(total, True)})'''
    bq_client.query(query, location="asia-southeast1").result()

def add_claim_activity_entry(bq_client, dataset_id, r, exec_no, doc_num):
    conf = get_env_settings()
    table_id = f"{conf['write_project_id']}.{dataset_id}.AI_CLAIM_ACTIVITIES"
    
    created = r.get('Created_On') or datetime.now().strftime('%d-%m-%Y')
    query = f'''INSERT INTO `{table_id}` 
                (CLAIM_ID, Extraction_Seq_No, Created_On, Activity, Brand, Sub_Brand, Charge_Code, Category, Marketing_Ref, Amount, Approval)
                VALUES ({format_sql_value(doc_num)}, {exec_no}, {format_bq_date_value(created)}, {format_sql_value(r.get('Activity'))}, {format_sql_value(r.get('Brand'))}, {format_sql_value(r.get('Sub_Brand'))}, {format_sql_value(r.get('Charge_Code'))}, {format_sql_value(r.get('Category'))}, {format_sql_value(r.get('Marketing_Ref'))}, {format_sql_value(r.get('Amount'), True)}, {format_sql_value(r.get('Approval'))})'''
    bq_client.query(query, location="asia-southeast1").result()

def add_claim_details_entry(bq_client, dataset_id, r, exec_no, doc_num):
    conf = get_env_settings()
    table_id = f"{conf['write_project_id']}.{dataset_id}.AI_CLAIM_DETAILS"
    
    created = r.get('Created_On') or datetime.now().strftime('%d-%m-%Y')
    query = f'''INSERT INTO `{table_id}` 
                (CLAIM_ID, Extraction_Seq_No, Created_On, Document_Type, Name, Transaction_No, Transaction_Date, Transaction_Amount)
                VALUES ({format_sql_value(doc_num)}, {exec_no}, {format_bq_date_value(created)}, {format_sql_value(r.get('Document_Type'))}, {format_sql_value(r.get('Name'))}, {format_sql_value(r.get('Transaction_No'))}, {format_bq_date_value(r.get('Transaction_Date'))}, {format_sql_value(r.get('Transaction_Amount'), False)})'''
    bq_client.query(query, location="asia-southeast1").result()

# ==============================================================================
# UPDATE OPERATIONS (Status Back-write)
# ==============================================================================

def get_drive_creds():
    scope = ['https://www.googleapis.com/auth/cloud-platform', 'https://www.googleapis.com/auth/drive']
    return Credentials(token=None, refresh_token=os.environ.get('REFRESH_TOKEN'), client_id=os.environ.get('CLIENT_ID'), client_secret=os.environ.get('CLIENT_SECRET'), token_uri="https://oauth2.googleapis.com/token", scopes=scope, quota_project_id=os.environ.get('GCP_PROJECT', 'your-gcp-project-dev'))

def update_claim_entry(bq_client, dataset_id, app_uid, doc_num, status, errs, app_num, target_table_hint=None):
    conf = get_env_settings()
    env_name = os.environ.get('ENV', 'TEST')
    
    if conf['update_method'] == 'STORED_PROC_SHEETS':
        sp_name = f"{conf['project_id']}.{dataset_id}.AI_CLAIM_STATUS_UPDATE"
        query = f"CALL `{sp_name}`('{app_uid}', '{app_num}', '{doc_num}', '{status}', '{errs}');"
        print(f"--> [BQ] ({env_name}) Executing SP {sp_name}")
        bq_client.query(query, location="asia-southeast1").result()
        # ... (Sheets logic assumed to be here, omitted for brevity) ...

    elif conf['update_method'] == 'DIRECT_SQL':
        # Use the hint provided by retrieve_app_entry
        if target_table_hint:
            table_to_update = target_table_hint
        else:
             # Fallback
             if conf.get('mode') == 'VIEW_READ_TABLE_WRITE':
                 table_to_update = f"{conf['update_project_id']}.{dataset_id}.{conf['update_table_name']}"
             else:
                 table_to_update = f"{conf['project_id']}.{dataset_id}.{conf['table_pattern']}"

        query = f"""
            UPDATE `{table_to_update}`
            SET 
                AI_STATUS = '{status}',
                AI_ERROR_CODE = '{errs}',
                AI_REDO_FLAG = 'N',
                EAF_CHANGE_AFTER_AI_FLAG = 'N'
            WHERE APP_UID = '{app_uid}'
        """
        print(f"--> [BQ] ({env_name}) Direct SQL Update on {table_to_update}")
        bq_client.query(query, location="asia-southeast1").result()
