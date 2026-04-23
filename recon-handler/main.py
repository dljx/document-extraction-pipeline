import functions_framework
import os
import io
import re
import time
from datetime import datetime, timezone
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from google.cloud import storage, bigquery
from PyPDF2 import PdfWriter, PdfReader

# ==============================================================================
# 0. CONFIGURATION MAP
# ==============================================================================
# ==============================================================================
# 0. CONFIGURATION MAP
# ==============================================================================
ENV_CONFIG = {
    'DEV': {
        'project_id': 'your-gcp-project-dev',
        'dataset_id': 'CLIENT_AI',
        'mode': 'SPLIT_TABLES',
        'read_pattern': 'CLAIM_{type}_V1',
        'write_pattern': 'CLAIM_{type}_V1',
        'update_method': 'DIRECT_SQL'
    },
    'TEST': {
        'project_id': 'your-gcp-project-prod',
        'dataset_id': 'CLIENT_AI',
        'mode': 'SPLIT_TABLES',
        'read_pattern': 'AI_UAT_CLAIM_{type}',
        'write_pattern': 'AI_UAT_CLAIM_{type}',
        'update_method': 'SHEETS_API'
    },
    'PROD': {
        'dataset_id': 'CLIENT_AI',
        'mode': 'VIEW_READ_TABLE_WRITE',
        
        # --- FIXED: Now points to the correct PROD project for the View ---
        'read_project_id': 'your-gcp-project-prod',
        'read_view_ar': 'CLAIM_VIEW_AR_V1',
        
        # WRITE TO (Physical Table)
        'update_project_id': 'your-gcp-project-prod',
        'update_table_name': 'CLAIM_AP_DETAILS',
        
        'update_method': 'DIRECT_SQL'
    }
}

def get_env_settings():
    env = os.environ.get('ENV', 'PROD').upper()
    return ENV_CONFIG.get(env, ENV_CONFIG['PROD'])

# ==============================================================================
# 1. AUTHENTICATION
# ==============================================================================
def get_credentials(CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN):
    scope = ['https://www.googleapis.com/auth/cloud-platform', 'https://www.googleapis.com/auth/drive']
    return Credentials(
        token=None, refresh_token=REFRESH_TOKEN, client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET, token_uri="https://oauth2.googleapis.com/token",
        scopes=scope, quota_project_id=os.environ.get('GCP_PROJECT', 'your-gcp-project-dev')
    )

# ==============================================================================
# 2. STATUS UPDATE HELPERS (SQL vs SHEETS)
# ==============================================================================

def update_status_sql(bq_client, rows, status):
    if not rows: return
    
    updates_by_table = {}
    for r in rows:
        t = r['_write_target']
        if t not in updates_by_table: updates_by_table[t] = []
        updates_by_table[t].append(f"'{r['APP_UID']}'")
    
    for table_id, uids in updates_by_table.items():
        uid_list = ",".join(uids)
        query = f"""
            UPDATE `{table_id}`
            SET AI_STATUS = '{status}'
            WHERE APP_UID IN ({uid_list})
        """
        print(f"--> [SQL] Marking {len(uids)} rows as {status} in {table_id}")
        bq_client.query(query).result()

def update_status_sheets(creds, spreadsheet_id, rows, status):
    if not rows: return
    print(f"--> [SHEET] Finding {len(rows)} UIDs for status update...")
    try:
        service = build('sheets', 'v4', credentials=creds)
        SHEET_NAME = "AR" 
        STATUS_COL = 'AL' 

        result = service.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id, range=f"{SHEET_NAME}!B:B"
        ).execute()
        id_column = result.get('values', [])

        uids_to_find = {row['APP_UID'] for row in rows}
        data_updates = []

        for idx, row_data in enumerate(id_column):
            if row_data and row_data[0] in uids_to_find:
                row_num = idx + 1
                data_updates.append({
                    'range': f"{SHEET_NAME}!{STATUS_COL}{row_num}",
                    'values': [[status]]
                })

        if data_updates:
            body = {'valueInputOption': 'RAW', 'data': data_updates}
            service.spreadsheets().values().batchUpdate(spreadsheetId=spreadsheet_id, body=body).execute()
            print(f"--> [SHEET] Updated {len(data_updates)} rows.")
            
    except Exception as e:
        print(f"--> [SHEET ERROR] {str(e)}")

# ==============================================================================
# 3. GDRIVE & PDF HELPERS
# ==============================================================================
def get_pdf(drive_service, file_id):
    file_stream = io.BytesIO()
    try:
        request = drive_service.files().get_media(fileId=file_id)
        downloader = MediaIoBaseDownload(file_stream, request)
        done = False
        while not done: _, done = downloader.next_chunk()
        return file_stream.getvalue()
    except Exception: return None

def get_folder_pdf(drive_service, folder_id):
    try:
        query = f"'{folder_id}' in parents and mimeType='application/pdf'"
        results = drive_service.files().list(
            q=query, 
            fields="files(id, name)", 
            includeItemsFromAllDrives=True, 
            supportsAllDrives=True,
            orderBy='name'
        ).execute()
        
        pdfs = results.get('files', [])
        if not pdfs: return None
        
        writer = PdfWriter()
        files_merged_count = 0

        for pdf_file in pdfs:
            file_name = pdf_file.get('name', '')
            if "A&P" in file_name:
                print(f"--> [EXCLUDED] Skipping file: {file_name}")
                continue
            
            raw = get_pdf(drive_service, pdf_file['id'])
            if raw: 
                try:
                    writer.append_pages_from_reader(PdfReader(io.BytesIO(raw)))
                    files_merged_count += 1
                except Exception as e:
                    print(f"--> [ERROR] Corrupt PDF skipped: {file_name} ({e})")

        if files_merged_count == 0: return None

        merged = io.BytesIO()
        writer.write(merged)
        return merged.getvalue()
        
    except Exception as e: 
        print(f"Folder merge error: {e}")
        return None

# ==============================================================================
# 4. ENTRY POINT
# ==============================================================================
@functions_framework.cloud_event
def main(cloud_event):
    conf = get_env_settings()
    ENV = os.environ.get('ENV', 'PROD')
    SPREADSHEET_ID = os.environ.get('SPREADSHEET_ID')
    DATASET_ID = os.environ.get('DATASET_ID', conf['dataset_id']) 
    DEFAULT_PROJECT = conf.get('project_id', os.environ.get('GCP_PROJECT', 'your-gcp-project-dev'))

    print(f"--> [START] Mode: {ENV} | Method: {conf['update_method']}")

    try:
        creds = get_credentials(os.environ['CLIENT_ID'], os.environ['CLIENT_SECRET'], os.environ['REFRESH_TOKEN'])
        bq_client = bigquery.Client(credentials=creds, project=DEFAULT_PROJECT, location="asia-southeast1")
        drive_service = build("drive", "v3", credentials=creds)
        bucket = storage.Client().bucket('claim-documents')

        all_rows = []

        # --- STEP 1: FIND PENDING ROWS ---
        def fetch_pending(apex_type):
            read_table = ""
            write_table = ""
            query = ""

            # --- A. PROD: VIEW READ / TABLE WRITE ---
            if conf['mode'] == 'VIEW_READ_TABLE_WRITE':
                if apex_type == 'AR':
                    read_table = f"{conf['read_project_id']}.{DATASET_ID}.{conf['read_view_ar']}"
                    write_table = f"{conf['update_project_id']}.{DATASET_ID}.{conf['update_table_name']}"
                    
                    # UPDATED PROD QUERY: 
                    # Python enforces the strict AI_STATUS logic here so the client doesn't have to in the View.
                    query = f"""
                        SELECT APP_UID, APP_NUMBER, DRNUMBER, CLAIMSHAREFILE 
                        FROM `{read_table}` 
                        WHERE (
                            AI_STATUS IS NULL 
                            OR TRIM(CAST(AI_STATUS AS STRING)) IN ('', 'null') 
                            OR (AI_STATUS = 'FAILED' AND AI_REDO_FLAG = 'Y')
                        )
                        LIMIT 50
                    """
                else:
                    write_table = f"{conf['update_project_id']}.{DATASET_ID}.{conf['update_table_name']}"
                    read_table = write_table
                    query = f"""
                        SELECT APP_UID, APP_NUMBER, DRNUMBER, CLAIMSHAREFILE 
                        FROM `{read_table}` 
                        WHERE CUSTOMERSUPPLIEROPTION = 'Supplier'
                        AND (
                            AI_STATUS IS NULL 
                            OR TRIM(CAST(AI_STATUS AS STRING)) IN ('', 'null') 
                            OR (AI_STATUS = 'FAILED' AND AI_REDO_FLAG = 'Y')
                        )
                        AND APPROVED_FLAG = 'Y'
                        LIMIT 50
                    """

            # --- B. DEV/TEST: SPLIT TABLES ---
            else:
                read_table = f"{conf['project_id']}.{DATASET_ID}.{conf['read_pattern'].format(type=apex_type)}"
                write_table = read_table 
                
                query = f"""
                    SELECT APP_UID, APP_NUMBER, DRNUMBER, CLAIMSHAREFILE 
                    FROM `{read_table}` 
                    WHERE (
                        AI_STATUS IS NULL 
                        OR TRIM(CAST(AI_STATUS AS STRING)) IN ('', 'null') 
                        OR (AI_STATUS = 'FAILED' AND AI_REDO_FLAG = 'Y')
                    )
                    AND APPROVED_FLAG = 'Y' 
                    LIMIT 50
                """

            print(f"--> [QUERY] Scanning {read_table} for {apex_type}...")
            results = list(bq_client.query(query).result())
            
            cleaned_results = []
            for r in results:
                d = dict(r)
                d['_apex_type'] = apex_type
                d['_read_source'] = read_table
                d['_write_target'] = write_table
                cleaned_results.append(d)
            return cleaned_results

        # Fetch work
        all_rows.extend(fetch_pending('AR'))

        if not all_rows:
            print("--> [IDLE] No pending documents found.")
            return "No work"

        print(f"--> [FOUND] Total documents to process: {len(all_rows)}")

        # --- STEP 2: MARK AS PROCESSING ---
        if conf['update_method'] == 'DIRECT_SQL':
            update_status_sql(bq_client, all_rows, "PROCESSING")
        elif conf['update_method'] == 'SHEETS_API':
            update_status_sheets(creds, SPREADSHEET_ID, all_rows, "PROCESSING")

        # --- STEP 3: DOWNLOAD & UPLOAD ---
        for row in all_rows:
            app_uid = row.get('APP_UID')
            gdrive_url = row.get('CLAIMSHAREFILE')
            prefix = row.get('_apex_type')
            
            print(f"--> [ACTION] Processing {app_uid} ({prefix})")
            
            if not gdrive_url:
                print(f"--> [SKIP] No GDrive URL for {app_uid}")
                continue

            file_match = re.search(r'/d/([^/]+)', gdrive_url)
            folder_match = re.search(r'(?<=folders\/)[^?]+', gdrive_url)
            gdrive_id = file_match.group(1) if file_match else (folder_match.group(0) if folder_match else None)
            
            if not gdrive_id:
                print(f"--> [SKIP] Unparseable URL: {gdrive_url}")
                continue

            # Download
            pdf_data = get_pdf(drive_service, gdrive_id) if file_match else get_folder_pdf(drive_service, gdrive_id)
            
            if pdf_data:
                blob_name = f"{prefix}_{app_uid}_{gdrive_id}.pdf"
                bucket.blob(blob_name).upload_from_string(pdf_data, content_type="application/pdf")
                print(f"--> [UPLOADED] {blob_name}")
                time.sleep(0.5) 
            else:
                print(f"--> [ERROR] PDF Download failed for {app_uid}")

        return "Success"

    except Exception as e:
        print(f"--> [CRITICAL ERROR] {str(e)}")
        raise e
