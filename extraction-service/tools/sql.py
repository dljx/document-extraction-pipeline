import datetime
import re

def format_sql_value(value, is_number=False):
    try:
        if value is None or str(value).lower() in ['none', 'null', '', 'nan']:
            return 'NULL'
            
        if is_number:
            clean_val = re.sub(r'[^\d.]', '', str(value))
            try:
                return f"{float(clean_val):.2f}"
            except ValueError:
                return 'NULL'
                
        val_str = str(value)
        val_str = val_str.replace('None', '')
        val_str = val_str.replace('"', "'")
        val_str = val_str.replace('\n', ' ').strip()
        
        return f'"{val_str}"'

    except Exception as e:
        print(f"Warning: Failed to format sql value: {value} | Error: {e}")
        return 'NULL'

def format_bq_date_value(date_string):
    if not date_string or str(date_string).lower() in ['none', 'null', '', 'nan']:
        return 'NULL'
    
    clean_date = str(date_string).strip().split(' ')[0] 
    
    date_formats = [
        '%Y-%m-%d', '%d-%m-%Y', '%m-%d-%Y', '%Y/%m/%d', '%d/%m/%Y', '%m/%d/%Y',
        '%d.%m.%Y', '%Y.%m.%d', '%d %b %Y', '%d %B %Y',
    ]
    
    for fmt in date_formats:
        try:
            parsed_date = datetime.datetime.strptime(clean_date, fmt).date()
            return f"DATE('{parsed_date.strftime('%Y-%m-%d')}')"
        except ValueError:
            continue
            
    print(f"Warning: Could not parse date string: {date_string}")
    return 'NULL'
