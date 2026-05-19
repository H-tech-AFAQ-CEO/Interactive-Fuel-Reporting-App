import os
import json
import sqlite3
import io
from flask import Flask, request, jsonify, send_file, send_from_directory
import pandas as pd
import pdfplumber
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, HRFlowable
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_LEFT, TA_RIGHT, TA_CENTER
from reportlab.pdfgen import canvas
from datetime import datetime
import re
import tempfile

app = Flask(__name__, static_folder='.', static_url_path='')

DB_PATH = 'fuel_management.db'

# ─────────────────────────── DATABASE ────────────────────────────

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    c = conn.cursor()
    c.executescript('''
        CREATE TABLE IF NOT EXISTS branches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL
        );
        CREATE TABLE IF NOT EXISTS fuel_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            branch TEXT NOT NULL,
            date TEXT,
            description TEXT,
            litres REAL DEFAULT 0,
            gross REAL DEFAULT 0,
            rebate REAL DEFAULT 0,
            net REAL DEFAULT 0,
            gst REAL DEFAULT 0,
            fuel_type TEXT,
            source TEXT,
            import_batch TEXT
        );
        CREATE TABLE IF NOT EXISTS billed_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            branch TEXT NOT NULL,
            date TEXT,
            description TEXT,
            litres REAL DEFAULT 0,
            amount REAL DEFAULT 0,
            import_batch TEXT
        );
        CREATE TABLE IF NOT EXISTS import_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT,
            file_type TEXT,
            imported_at TEXT,
            record_count INTEGER,
            batch_id TEXT
        );
    ''')
    conn.commit()
    conn.close()

init_db()

# ─────────────────────────── PARSERS ──────────────────────────────

def parse_farmlands_pdf(file_bytes):
    """Parse Farmlands fuel statement PDF"""
    records = []
    try:
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            for page in pdf.pages:
                text = page.extract_text() or ''
                lines = text.split('\n')
                for line in lines:
                    # Match transaction lines: date, card, inv, location, litres, fuel type, gross, rebate, net, gst
                    m = re.match(
                        r'(\d{2}\s+\w+\s+\d{2})\s+\d+\s+\w+:\s+\S+\s+(.+?)\s+'
                        r'Card\s+number\s+\d+\s+\d{4}\s+([\d.]+)\s+L\s+([\w\s]+?)\s+'
                        r'([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)',
                        line
                    )
                    if m:
                        records.append({
                            'date': m.group(1),
                            'description': m.group(2).strip(),
                            'litres': float(m.group(3)),
                            'fuel_type': m.group(4).strip(),
                            'gross': float(m.group(5)),
                            'rebate': float(m.group(6)),
                            'net': float(m.group(7)),
                            'gst': float(m.group(8)),
                        })

        # Also try table extraction for better results
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            for page in pdf.pages:
                tables = page.extract_tables()
                for table in tables:
                    for row in table:
                        if not row or len(row) < 6:
                            continue
                        try:
                            # Try to find rows with numeric litres/gross data
                            cells = [str(c or '').strip() for c in row]
                            # Look for rows with date pattern and numbers
                            if re.match(r'\d{2}\s+\w+\s+\d{2}', cells[0]) or \
                               re.match(r'\d{2}/\d{2}/\d{2}', cells[0]):
                                litres_val = None
                                gross_val = None
                                fuel_type = 'Unknown'
                                for cell in cells:
                                    l_match = re.search(r'([\d.]+)\s*L\s+([\w\s]+)', cell)
                                    if l_match:
                                        litres_val = float(l_match.group(1))
                                        fuel_type = l_match.group(2).strip()
                                # Extract numeric values
                                nums = []
                                for cell in cells:
                                    try:
                                        v = float(cell.replace(',', ''))
                                        nums.append(v)
                                    except:
                                        pass
                                if litres_val and len(nums) >= 3:
                                    loc = next((c for c in cells if 'Caltex' in c or 'Mobil' in c or 'Z ' in c), cells[1] if len(cells) > 1 else '')
                                    records.append({
                                        'date': cells[0],
                                        'description': loc,
                                        'litres': litres_val,
                                        'fuel_type': fuel_type,
                                        'gross': nums[-3] if len(nums) >= 3 else 0,
                                        'rebate': nums[-2] if len(nums) >= 2 else 0,
                                        'net': nums[-1] if nums else 0,
                                        'gst': 0,
                                    })
                        except Exception:
                            continue
    except Exception as e:
        print(f"PDF parse error: {e}")

    return records

def parse_farmlands_pdf_v2(file_bytes):
    """Improved Farmlands PDF parser using line-by-line approach"""
    records = []
    try:
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            full_text = ''
            for page in pdf.pages:
                full_text += (page.extract_text() or '') + '\n'

        lines = full_text.split('\n')
        i = 0
        current_date = None
        current_location = None
        current_card = None

        while i < len(lines):
            line = lines[i].strip()

            # Date line pattern: "01 Apr 26"
            date_m = re.match(r'^(\d{1,2}\s+\w+\s+\d{2})\s+\d+\s+\w+:', line)
            if date_m:
                current_date = date_m.group(1)
                # Location on same or next line
                loc_m = re.search(r'(Caltex\s+\S+(?:\s+\S+)?|Z\s+\S+(?:\s+\S+)?|Mobil\s+\S+)', line)
                if loc_m:
                    current_location = loc_m.group(1)
                card_m = re.search(r'Card\s+number\s+(\d+)', lines[i+1] if i+1 < len(lines) else '')
                if card_m:
                    current_card = card_m.group(1)

            # Fuel detail line: "1044   45.67 L 91 Unleaded   157.50   5.47   152.03   19.83"
            fuel_m = re.match(
                r'1044\s+([\d.]+)\s+L\s+([\w\s91]+?)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s*$',
                line
            )
            if fuel_m:
                records.append({
                    'date': current_date or '',
                    'description': current_location or 'Unknown',
                    'card': current_card or '',
                    'litres': float(fuel_m.group(1)),
                    'fuel_type': fuel_m.group(2).strip(),
                    'gross': float(fuel_m.group(3)),
                    'rebate': float(fuel_m.group(4)),
                    'net': float(fuel_m.group(5)),
                    'gst': float(fuel_m.group(6)),
                })
            i += 1
    except Exception as e:
        print(f"PDF v2 parse error: {e}")
    return records

def parse_mobilcard_pdf(file_bytes):
    """Parse Mobilcard statement PDF"""
    records = []
    try:
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            full_text = ''
            for page in pdf.pages:
                full_text += (page.extract_text() or '') + '\n'

        lines = full_text.split('\n')
        current_card_name = None

        for line in lines:
            # Card name line
            card_m = re.search(r'NAME:\s+(.+)', line)
            if card_m:
                current_card_name = card_m.group(1).strip()

            # Transaction line: "02/04/26 12:56 Mobil Junction 057878 7.74L Synergy Extra Unleaded 3.45 R 3.33 0.93 25.77 3.36"
            txn_m = re.match(
                r'(\d{2}/\d{2}/\d{2})\s+\d+:\d+\s+(.+?)\s+(\d+)\s+([\d.]+)L\s+(.+?)\s+'
                r'[\d.]+\s+[RNL]\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)',
                line
            )
            if txn_m:
                records.append({
                    'date': txn_m.group(1),
                    'description': txn_m.group(2).strip() + (f' [{current_card_name}]' if current_card_name else ''),
                    'card': current_card_name or '',
                    'litres': float(txn_m.group(4)),
                    'fuel_type': txn_m.group(5).strip(),
                    'gross': float(txn_m.group(8)),
                    'rebate': float(txn_m.group(7)),
                    'net': float(txn_m.group(8)),
                    'gst': float(txn_m.group(9)),
                })
    except Exception as e:
        print(f"Mobilcard parse error: {e}")
    return records

def detect_branch_from_card(card_name, location):
    """Map card/location names to branch names"""
    text = f"{card_name} {location}".upper()
    mappings = {
        'TAUPO': 'Taupo',
        'ROTORUA': 'Rotorua',
        'WHANGAREI': 'Whangarei',
        'KERIKERI': 'Kerikeri',
        'WANGANUI': 'Wanganui',
        'MT MAUNGANUI': 'Mt Maunganui',
        'TAURANGA': 'Tauranga',
        'NEW PLYMOUTH': 'New Plymouth',
        'AIRPORT': 'Airport',
        'RTR': 'Rotorua',
        'BAY OF PLENTY': 'Bay of Plenty',
    }
    for key, branch in mappings.items():
        if key in text:
            return branch
    return 'Unknown'

def parse_branch_litres_excel(file_bytes):
    """Parse branch litres Excel file"""
    records = []
    try:
        xl = pd.ExcelFile(io.BytesIO(file_bytes))
        print(f"Found sheets: {xl.sheet_names}")
        for sheet in xl.sheet_names:
            df = xl.parse(sheet, header=None)
            branch_name = sheet.strip()
            print(f"Processing sheet: {branch_name}, shape: {df.shape}")
            
            # Skip first few rows if they're headers
            data_start_row = 0
            for i, row in df.iterrows():
                vals = [str(v).strip() for v in row.values if str(v).strip() not in ('', 'nan', 'None')]
                # Look for row with actual data (has numbers that look like litres)
                has_litres = any(
                    re.match(r'^\d+\.?\d*$', str(v)) and float(v) > 0 and float(v) < 5000
                    for v in vals if str(v).replace('.', '').replace(',', '').isdigit()
                )
                if has_litres:
                    data_start_row = i
                    break
            
            print(f"Starting data extraction from row {data_start_row}")
            
            # Process data rows
            for idx, row in df.iterrows():
                if idx < data_start_row:
                    continue
                    
                vals = [str(v).strip() for v in row.values if str(v).strip() not in ('', 'nan', 'None')]
                if len(vals) >= 2:
                    print(f"Row {idx}: {vals[:8]}...")  # Debug first 8 values
                    
                    # Try to find date and litres
                    date_val = None
                    litres_val = None
                    
                    for v in vals:
                        # Look for date patterns
                        if re.match(r'\d{1,2}[/-]\d{1,2}[/-]\d{2,4}', v) or re.match(r'\d{4}-\d{2}-\d{2}', v):
                            date_val = v
                        # Look for litres (numbers between 0-5000)
                        elif re.match(r'^\d+\.?\d*$', v):
                            try:
                                n = float(v.replace(',', ''))
                                if 0 < n < 5000:
                                    litres_val = n
                            except:
                                pass
                    
                    if litres_val:
                        records.append({
                            'branch': branch_name,
                            'date': date_val or '',
                            'litres': litres_val,
                            'description': f'Branch sheet: {branch_name}',
                        })
                        print(f"Added record: {branch_name}, {litres_val}L")
    except Exception as e:
        print(f"Branch litres parse error: {e}")
        import traceback
        traceback.print_exc()
    return records

def parse_cars_excel(file_bytes):
    """Parse Cars+ export Excel file"""
    records = []
    try:
        df = pd.read_excel(io.BytesIO(file_bytes), header=0)  # Use first row as header
        print(f"Cars+ file shape: {df.shape}")
        print(f"Columns found: {list(df.columns)}")
        
        # Map actual column names to expected fields
        # Based on observed structure: 'RA Loc Out', 'RA Loc In', 'RA Number', 'Date in', 'Time In', etc.
        df.columns = [str(c).strip() for c in df.columns]
        
        # Try to identify columns by position and name
        branch_col = None
        date_col = None
        amount_col = None
        litres_col = None
        
        # Look for branch columns (RA Loc Out or RA Loc In)
        for col in df.columns:
            if 'Loc' in col:
                if branch_col is None:
                    branch_col = col
                elif date_col is None and 'Loc' in col:  # Use second location as fallback
                    date_col = col
        
        # Look for date/time columns
        for col in df.columns:
            if 'Date' in col:
                date_col = col
                break
        
        # Look for amount/litres columns (might be in later columns)
        for i, col in enumerate(df.columns):
            if i >= 5:  # Usually after the first few columns
                # Try to detect if this column contains numeric values
                try:
                    sample_values = df[col].dropna().head(10)
                    numeric_count = sum(1 for v in sample_values if isinstance(v, (int, float)) and v > 0)
                    if numeric_count > len(sample_values) * 0.5:  # If mostly positive numbers
                        if amount_col is None:
                            amount_col = col
                        elif litres_col is None:
                            litres_col = col
                except:
                    pass
        
        print(f"Column mapping: branch={branch_col}, date={date_col}, amount={amount_col}, litres={litres_col}")
        
        for idx, row in df.iterrows():
            try:
                # Get branch from either RA Loc Out or RA Loc In
                branch = ''
                if branch_col and pd.notna(row[branch_col]):
                    branch = str(row[branch_col]).strip()
                
                # Get date from Date column or use row index as fallback
                date = ''
                if date_col and pd.notna(row[date_col]):
                    date = str(row[date_col]).strip()
                    # Extract just the date part if it's datetime
                    if ' ' in date:
                        date = date.split(' ')[0]
                
                # Get amount and litres from numeric columns
                amount = 0
                litres = 0
                
                if amount_col and pd.notna(row[amount_col]):
                    try:
                        amount = float(row[amount_col])
                    except:
                        pass
                        
                if litres_col and pd.notna(row[litres_col]):
                    try:
                        litres = float(row[litres_col])
                    except:
                        pass
                
                # Skip empty rows
                if not branch or branch.lower() in ['nan', '']:
                    continue
                    
                if branch and (litres > 0 or amount > 0):
                    records.append({
                        'branch': branch,
                        'date': date,
                        'litres': litres,
                        'amount': amount,
                        'description': f'Cars+ transaction {row.get("RA Number", "")}',
                    })
                    print(f"Added Cars+ record: {branch}, {litres}L, ${amount}")
            except Exception as e:
                print(f"Error processing row {idx}: {e}")
                continue
    except Exception as e:
        print(f"Cars parse error: {e}")
        import traceback
        traceback.print_exc()
    return records

# ─────────────────────────── ROUTES ───────────────────────────────

@app.route('/')
def index():
    return send_from_directory('templates', 'index.html')

@app.route('/api/upload', methods=['POST'])
def upload_file():
    if 'file' not in request.files:
        return jsonify({'error': 'No file'}), 400

    f = request.files['file']
    file_type = request.form.get('type', 'auto')
    filename = f.filename.lower()
    file_bytes = f.read()
    batch_id = datetime.now().strftime('%Y%m%d%H%M%S')

    conn = get_db()
    c = conn.cursor()
    fuel_records = []
    billed_records = []
    detected_type = file_type

    try:
        if filename.endswith('.pdf'):
            if 'mobile' in filename or 'mobil' in filename or 'taupo' in filename:
                detected_type = 'mobilcard'
                raw = parse_mobilcard_pdf(file_bytes)
                for r in raw:
                    branch = r.get('card', detect_branch_from_card(r.get('card', ''), r.get('description', '')))
                    fuel_records.append({
                        'branch': branch,
                        'date': r.get('date', ''),
                        'description': r.get('description', ''),
                        'litres': r.get('litres', 0),
                        'gross': r.get('gross', 0),
                        'rebate': r.get('rebate', 0),
                        'net': r.get('net', 0),
                        'gst': r.get('gst', 0),
                        'fuel_type': r.get('fuel_type', ''),
                        'source': filename,
                        'batch': batch_id,
                    })
            else:
                detected_type = 'farmlands'
                raw = parse_farmlands_pdf_v2(file_bytes)
                if not raw:
                    raw = parse_farmlands_pdf(file_bytes)
                for r in raw:
                    branch = detect_branch_from_card(r.get('card', ''), r.get('description', ''))
                    fuel_records.append({
                        'branch': branch,
                        'date': r.get('date', ''),
                        'description': r.get('description', ''),
                        'litres': r.get('litres', 0),
                        'gross': r.get('gross', 0),
                        'rebate': r.get('rebate', 0),
                        'net': r.get('net', 0),
                        'gst': r.get('gst', 0),
                        'fuel_type': r.get('fuel_type', ''),
                        'source': filename,
                        'batch': batch_id,
                    })

        elif filename.endswith(('.xlsx', '.xls')):
            if 'car' in filename or 'statement' in filename:
                detected_type = 'cars'
                raw = parse_cars_excel(file_bytes)
                for r in raw:
                    billed_records.append({
                        'branch': r.get('branch', 'Unknown'),
                        'date': r.get('date', ''),
                        'description': r.get('description', ''),
                        'litres': r.get('litres', 0),
                        'amount': r.get('amount', 0),
                        'batch': batch_id,
                    })
            elif 'litre' in filename or 'branch' in filename:
                detected_type = 'branch_litres'
                raw = parse_branch_litres_excel(file_bytes)
                for r in raw:
                    fuel_records.append({
                        'branch': r.get('branch', 'Unknown'),
                        'date': r.get('date', ''),
                        'description': r.get('description', ''),
                        'litres': r.get('litres', 0),
                        'gross': 0, 'rebate': 0, 'net': 0, 'gst': 0,
                        'fuel_type': 'Unknown',
                        'source': filename,
                        'batch': batch_id,
                    })
            else:
                # Try Cars first
                raw_cars = parse_cars_excel(file_bytes)
                raw_litres = parse_branch_litres_excel(file_bytes)
                if raw_cars:
                    detected_type = 'cars'
                    for r in raw_cars:
                        billed_records.append({
                            'branch': r.get('branch', 'Unknown'),
                            'date': r.get('date', ''),
                            'description': r.get('description', ''),
                            'litres': r.get('litres', 0),
                            'amount': r.get('amount', 0),
                            'batch': batch_id,
                        })
                elif raw_litres:
                    detected_type = 'branch_litres'
                    for r in raw_litres:
                        fuel_records.append({
                            'branch': r.get('branch', 'Unknown'),
                            'date': r.get('date', ''),
                            'description': r.get('description', ''),
                            'litres': r.get('litres', 0),
                            'gross': 0, 'rebate': 0, 'net': 0, 'gst': 0,
                            'fuel_type': 'Unknown',
                            'source': filename,
                            'batch': batch_id,
                        })

        # Insert fuel records
        for r in fuel_records:
            c.execute('''INSERT INTO fuel_records
                (branch, date, description, litres, gross, rebate, net, gst, fuel_type, source, import_batch)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
                (r['branch'], r['date'], r['description'], r['litres'],
                 r['gross'], r['rebate'], r['net'], r['gst'],
                 r['fuel_type'], r['source'], r['batch']))
            # Ensure branch exists
            c.execute('INSERT OR IGNORE INTO branches (name) VALUES (?)', (r['branch'],))

        # Insert billed records
        for r in billed_records:
            c.execute('''INSERT INTO billed_records
                (branch, date, description, litres, amount, import_batch)
                VALUES (?,?,?,?,?,?)''',
                (r['branch'], r['date'], r['description'],
                 r['litres'], r['amount'], r['batch']))
            c.execute('INSERT OR IGNORE INTO branches (name) VALUES (?)', (r['branch'],))

        total = len(fuel_records) + len(billed_records)
        c.execute('''INSERT INTO import_history (filename, file_type, imported_at, record_count, batch_id)
                     VALUES (?,?,?,?,?)''',
                  (f.filename, detected_type, datetime.now().isoformat(), total, batch_id))
        conn.commit()

        return jsonify({
            'success': True,
            'message': f'Imported {total} records from {f.filename}',
            'file_type': detected_type,
            'fuel_records': len(fuel_records),
            'billed_records': len(billed_records),
            'batch_id': batch_id,
        })

    except Exception as e:
        conn.rollback()
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()

@app.route('/api/branches')
def get_branches():
    conn = get_db()
    c = conn.cursor()
    c.execute('SELECT name FROM branches ORDER BY name')
    branches = [row['name'] for row in c.fetchall()]
    conn.close()
    return jsonify(branches)

@app.route('/api/summary')
def get_summary():
    conn = get_db()
    c = conn.cursor()

    c.execute('''SELECT branch,
                 SUM(litres) as total_litres,
                 SUM(gross) as total_gross,
                 SUM(net) as total_net,
                 SUM(gst) as total_gst,
                 COUNT(*) as txn_count
                 FROM fuel_records GROUP BY branch ORDER BY branch''')
    fuel_summary = [dict(r) for r in c.fetchall()]

    c.execute('''SELECT branch,
                 SUM(litres) as billed_litres,
                 SUM(amount) as billed_amount,
                 COUNT(*) as txn_count
                 FROM billed_records GROUP BY branch ORDER BY branch''')
    billed_summary = {r['branch']: dict(r) for r in c.fetchall()}

    # Merge and calculate gaps
    result = []
    for fs in fuel_summary:
        b = fs['branch']
        bs = billed_summary.get(b, {'billed_litres': 0, 'billed_amount': 0})
        fuel_l = fs['total_litres'] or 0
        billed_l = bs.get('billed_litres') or 0
        gap = fuel_l - billed_l
        result.append({
            'branch': b,
            'fuel_litres': round(fuel_l, 2),
            'billed_litres': round(billed_l, 2),
            'gap_litres': round(gap, 2),
            'total_gross': round(fs['total_gross'] or 0, 2),
            'total_net': round(fs['total_net'] or 0, 2),
            'fuel_txns': fs['txn_count'],
        })

    c.execute('SELECT COUNT(*) as n FROM import_history')
    import_count = c.fetchone()['n']

    c.execute('SELECT SUM(litres) as t FROM fuel_records')
    total_litres = c.fetchone()['t'] or 0

    c.execute('SELECT SUM(gross) as t FROM fuel_records')
    total_gross = c.fetchone()['t'] or 0

    conn.close()
    return jsonify({
        'branches': result,
        'import_count': import_count,
        'total_litres': round(total_litres, 2),
        'total_gross': round(total_gross, 2),
    })

@app.route('/api/branch/<branch_name>')
def get_branch_detail(branch_name):
    conn = get_db()
    c = conn.cursor()

    c.execute('''SELECT * FROM fuel_records WHERE branch=? ORDER BY date''', (branch_name,))
    fuel = [dict(r) for r in c.fetchall()]

    c.execute('''SELECT * FROM billed_records WHERE branch=? ORDER BY date''', (branch_name,))
    billed = [dict(r) for r in c.fetchall()]

    conn.close()
    return jsonify({'fuel': fuel, 'billed': billed})

@app.route('/api/export/pdf/<branch_name>')
def export_pdf(branch_name):
    conn = get_db()
    c = conn.cursor()
    c.execute('SELECT * FROM fuel_records WHERE branch=? ORDER BY date', (branch_name,))
    fuel = [dict(r) for r in c.fetchall()]
    c.execute('SELECT * FROM billed_records WHERE branch=? ORDER BY date', (branch_name,))
    billed = [dict(r) for r in c.fetchall()]
    conn.close()

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4,
                            leftMargin=20*mm, rightMargin=20*mm,
                            topMargin=20*mm, bottomMargin=20*mm)

    styles = getSampleStyleSheet()
    story = []

    # Header style
    title_style = ParagraphStyle('Title', fontSize=18, fontName='Helvetica-Bold',
                                  textColor=colors.HexColor('#0A0A0A'), spaceAfter=4)
    sub_style = ParagraphStyle('Sub', fontSize=10, fontName='Helvetica',
                                textColor=colors.HexColor('#666666'), spaceAfter=16)
    section_style = ParagraphStyle('Section', fontSize=11, fontName='Helvetica-Bold',
                                    textColor=colors.HexColor('#0A0A0A'), spaceBefore=14, spaceAfter=6)
    body_style = ParagraphStyle('Body', fontSize=9, fontName='Helvetica',
                                 textColor=colors.HexColor('#333333'))

    story.append(Paragraph(f"McGlashen's Rental Services", title_style))
    story.append(Paragraph(f"Fuel Report — {branch_name}", sub_style))
    story.append(Paragraph(f"Generated: {datetime.now().strftime('%d %B %Y, %H:%M')}", body_style))
    story.append(Spacer(1, 8*mm))
    story.append(HRFlowable(width='100%', thickness=1, color=colors.HexColor('#E0E0E0')))
    story.append(Spacer(1, 4*mm))

    # Summary box
    total_fuel_l = sum(r.get('litres', 0) or 0 for r in fuel)
    total_gross = sum(r.get('gross', 0) or 0 for r in fuel)
    total_net = sum(r.get('net', 0) or 0 for r in fuel)
    total_billed_l = sum(r.get('litres', 0) or 0 for r in billed)
    total_billed_amt = sum(r.get('amount', 0) or 0 for r in billed)
    gap = total_fuel_l - total_billed_l

    summary_data = [
        ['', 'Litres', 'Gross ($)', 'Net ($)'],
        ['Fuel Purchases', f'{total_fuel_l:,.2f}', f'{total_gross:,.2f}', f'{total_net:,.2f}'],
        ['Billed (Cars+)', f'{total_billed_l:,.2f}', '—', f'{total_billed_amt:,.2f}'],
        ['GAP (Unbilled)', f'{gap:,.2f}', '—', '—'],
    ]
    summary_table = Table(summary_data, colWidths=[55*mm, 35*mm, 35*mm, 35*mm])
    summary_table.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#0A0A0A')),
        ('TEXTCOLOR', (0,0), (-1,0), colors.white),
        ('FONTNAME', (0,0), (-1,0), 'Helvetica-Bold'),
        ('FONTSIZE', (0,0), (-1,-1), 9),
        ('BACKGROUND', (0,3), (-1,3), colors.HexColor('#FFF3CD')),
        ('FONTNAME', (0,3), (-1,3), 'Helvetica-Bold'),
        ('TEXTCOLOR', (0,3), (-1,3), colors.HexColor('#856404')),
        ('GRID', (0,0), (-1,-1), 0.5, colors.HexColor('#E0E0E0')),
        ('ALIGN', (1,0), (-1,-1), 'RIGHT'),
        ('ROWBACKGROUNDS', (0,1), (-1,2), [colors.white, colors.HexColor('#F8F8F8')]),
        ('BOTTOMPADDING', (0,0), (-1,-1), 5),
        ('TOPPADDING', (0,0), (-1,-1), 5),
        ('LEFTPADDING', (0,0), (0,-1), 8),
    ]))
    story.append(summary_table)
    story.append(Spacer(1, 8*mm))

    # Fuel transactions
    if fuel:
        story.append(Paragraph('Fuel Transactions', section_style))
        fuel_data = [['Date', 'Location', 'Fuel Type', 'Litres', 'Gross ($)', 'Net ($)', 'GST ($)']]
        for r in fuel:
            fuel_data.append([
                r.get('date', ''),
                (r.get('description', '') or '')[:30],
                r.get('fuel_type', ''),
                f"{r.get('litres', 0):,.2f}",
                f"{r.get('gross', 0):,.2f}",
                f"{r.get('net', 0):,.2f}",
                f"{r.get('gst', 0):,.2f}",
            ])
        fuel_table = Table(fuel_data, colWidths=[20*mm, 45*mm, 22*mm, 20*mm, 22*mm, 22*mm, 18*mm])
        fuel_table.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#1A1A2E')),
            ('TEXTCOLOR', (0,0), (-1,0), colors.white),
            ('FONTNAME', (0,0), (-1,0), 'Helvetica-Bold'),
            ('FONTSIZE', (0,0), (-1,-1), 7.5),
            ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.white, colors.HexColor('#F8F9FA')]),
            ('GRID', (0,0), (-1,-1), 0.3, colors.HexColor('#E8E8E8')),
            ('ALIGN', (3,0), (-1,-1), 'RIGHT'),
            ('BOTTOMPADDING', (0,0), (-1,-1), 4),
            ('TOPPADDING', (0,0), (-1,-1), 4),
        ]))
        story.append(fuel_table)
        story.append(Spacer(1, 6*mm))

    # Billed records
    if billed:
        story.append(Paragraph('Billed Records (Cars+)', section_style))
        billed_data = [['Date', 'Description', 'Litres', 'Amount ($)']]
        for r in billed:
            billed_data.append([
                r.get('date', ''),
                (r.get('description', '') or '')[:50],
                f"{r.get('litres', 0):,.2f}",
                f"{r.get('amount', 0):,.2f}",
            ])
        billed_table = Table(billed_data, colWidths=[25*mm, 80*mm, 25*mm, 30*mm])
        billed_table.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#1A1A2E')),
            ('TEXTCOLOR', (0,0), (-1,0), colors.white),
            ('FONTNAME', (0,0), (-1,0), 'Helvetica-Bold'),
            ('FONTSIZE', (0,0), (-1,-1), 8),
            ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.white, colors.HexColor('#F8F9FA')]),
            ('GRID', (0,0), (-1,-1), 0.3, colors.HexColor('#E8E8E8')),
            ('ALIGN', (2,0), (-1,-1), 'RIGHT'),
            ('BOTTOMPADDING', (0,0), (-1,-1), 4),
            ('TOPPADDING', (0,0), (-1,-1), 4),
        ]))
        story.append(billed_table)

    # Gap analysis
    if gap > 0:
        story.append(Spacer(1, 6*mm))
        story.append(HRFlowable(width='100%', thickness=1, color=colors.HexColor('#FFC107')))
        story.append(Spacer(1, 3*mm))
        story.append(Paragraph(
            f'⚠ Unbilled Fuel Gap: {gap:,.2f} litres have been purchased but not billed through Cars+. '
            f'Please review and reconcile.',
            ParagraphStyle('Warning', fontSize=9, fontName='Helvetica',
                           textColor=colors.HexColor('#856404'),
                           backColor=colors.HexColor('#FFF3CD'),
                           borderPadding=8)
        ))

    doc.build(story)
    buf.seek(0)
    return send_file(buf, as_attachment=True,
                     download_name=f'fuel_report_{branch_name.replace(" ", "_")}_{datetime.now().strftime("%Y%m")}.pdf',
                     mimetype='application/pdf')

@app.route('/api/import_history')
def import_history():
    conn = get_db()
    c = conn.cursor()
    c.execute('SELECT * FROM import_history ORDER BY imported_at DESC LIMIT 20')
    history = [dict(r) for r in c.fetchall()]
    conn.close()
    return jsonify(history)

@app.route('/api/clear', methods=['POST'])
def clear_data():
    conn = get_db()
    c = conn.cursor()
    c.executescript('''
        DELETE FROM fuel_records;
        DELETE FROM billed_records;
        DELETE FROM branches;
        DELETE FROM import_history;
    ''')
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'message': 'All data cleared'})

if __name__ == '__main__':
    print("=" * 50)
    print("  McGlashen's Fuel Management System")
    print("  Running at: http://localhost:5000")
    print("=" * 50)
    app.run(debug=True, port=5000)
