import sqlite3
import json
import os
import uuid
import threading
from datetime import datetime

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from dotenv import load_dotenv
from flask import (Flask, request, jsonify, render_template,
                   redirect, url_for, g, flash)

load_dotenv()   # load .env before anything reads os.environ

app = Flask(__name__)
app.secret_key = 'leadflow-demo-secret-2024'

DATABASE = os.path.join(os.path.dirname(__file__), 'leads.db')

# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------

def get_db():
    db = getattr(g, '_database', None)
    if db is None:
        db = g._database = sqlite3.connect(DATABASE)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys = ON')
    return db

@app.teardown_appcontext
def close_connection(exception):
    db = getattr(g, '_database', None)
    if db is not None:
        db.close()

def init_db():
    with app.app_context():
        db = get_db()
        db.executescript('''
            CREATE TABLE IF NOT EXISTS entities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                name TEXT,
                postcode TEXT,
                product_interest TEXT,
                marketing_consent INTEGER DEFAULT 0,
                first_utm_source TEXT,
                first_utm_medium TEXT,
                first_utm_campaign TEXT,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS activity_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entity_id INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                event_data TEXT,
                timestamp TEXT DEFAULT (datetime('now')),
                FOREIGN KEY (entity_id) REFERENCES entities(id)
            );

            CREATE TABLE IF NOT EXISTS consent_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entity_id INTEGER NOT NULL,
                consent_given INTEGER NOT NULL,
                source_url TEXT,
                timestamp TEXT DEFAULT (datetime('now')),
                FOREIGN KEY (entity_id) REFERENCES entities(id)
            );
        ''')
        db.commit()

        # Migration: add s3_path to activity_log for existing databases
        try:
            db.execute('ALTER TABLE activity_log ADD COLUMN s3_path TEXT')
            db.commit()
        except sqlite3.OperationalError:
            pass  # Column already exists — safe to ignore
def log_activity(db, entity_id, event_type, event_data=None):
    now     = datetime.utcnow().isoformat(timespec='seconds')
    s3_path = None

    if _s3_configured():
        ts_safe = now.replace(':', '-')
        s3_path = f'events/{now[:10]}/{entity_id}_{event_type}_{ts_safe}.json'

    db.execute(
        'INSERT INTO activity_log '
        '(entity_id, event_type, event_data, s3_path, timestamp) '
        'VALUES (?, ?, ?, ?, ?)',
        (entity_id, event_type,
         json.dumps(event_data) if event_data else None,
         s3_path,
         now)
    )

    if s3_path:
        _write_to_s3_async(s3_path, {
            'entity_id':  entity_id,
            'event_type': event_type,
            'timestamp':  now,
            's3_key':     s3_path,
            'event_data': event_data or {},
        })

def log_consent(db, entity_id, consent_given, source_url=None):
    db.execute(
        'INSERT INTO consent_audit (entity_id, consent_given, source_url, timestamp) VALUES (?, ?, ?, ?)',
        (entity_id, 1 if consent_given else 0, source_url,
         datetime.utcnow().isoformat(timespec='seconds'))
    )

def parse_activities(rows):
    """
    Convert sqlite3.Row list to plain dicts with:
      event_data        → parsed Python dict (for template logic)
      event_data_pretty → indented JSON string (for <pre> display)
    """
    result = []
    for row in rows:
        d = dict(row)
        raw = d.get('event_data')
        if raw:
            try:
                parsed = json.loads(raw)
                d['event_data']        = parsed
                d['event_data_pretty'] = json.dumps(parsed, indent=2)
            except (json.JSONDecodeError, TypeError):
                d['event_data']        = raw
                d['event_data_pretty'] = raw
        else:
            d['event_data']        = None
            d['event_data_pretty'] = None
        result.append(d)
    return result

def split_name(full_name):
    """
    Extract (first_name, last_name) from a full name string.
    Both returned values are lowercase and stripped.
    Middle names are ignored — only first and last token matter.
    Returns ('', '') when the name is absent or single-token.
    """
    parts = (full_name or '').strip().split()
    if len(parts) < 2:
        return '', ''
    return parts[0].lower(), parts[-1].lower()


# ---------------------------------------------------------------------------
# S3 helpers
# ---------------------------------------------------------------------------

def _s3_configured():
    """Return True only when real (non-placeholder) AWS credentials are loaded."""
    key = os.environ.get('AWS_ACCESS_KEY_ID', '')
    return bool(key and key != 'your_access_key_here')


def _s3_client():
    return boto3.client(
        's3',
        aws_access_key_id     = os.environ.get('AWS_ACCESS_KEY_ID'),
        aws_secret_access_key = os.environ.get('AWS_SECRET_ACCESS_KEY'),
        region_name           = os.environ.get('AWS_REGION', 'eu-west-2'),
    )


def _write_to_s3_async(s3_key, payload):
    """
    Upload *payload* (dict) to S3 at *s3_key* in a daemon thread.
    Failures are logged but never propagate to the caller.
    """
    def _upload():
        try:
            _s3_client().put_object(
                Bucket      = os.environ.get('S3_BUCKET_NAME', 'rb_lead_demo'),
                Key         = s3_key,
                Body        = json.dumps(payload, indent=2).encode('utf-8'),
                ContentType = 'application/json',
            )
            app.logger.info('S3 write OK: s3://%s/%s',
                            os.environ.get('S3_BUCKET_NAME'), s3_key)
        except (BotoCoreError, ClientError, Exception) as exc:
            app.logger.error('S3 write FAILED for %s: %s', s3_key, exc)

    threading.Thread(target=_upload, daemon=True).start()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route('/')
def dashboard():
    db = get_db()
    leads = db.execute('''
        SELECT e.*,
               COUNT(DISTINCT a.id) as activity_count,
               MAX(a.timestamp)     as last_activity
        FROM entities e
        LEFT JOIN activity_log a ON e.id = a.entity_id
        GROUP BY e.id
        ORDER BY e.updated_at DESC
    ''').fetchall()

    stats = db.execute('''
        SELECT
            COUNT(*)                   as total_leads,
            SUM(marketing_consent)     as consented,
            COUNT(DISTINCT product_interest) as unique_interests
        FROM entities
    ''').fetchone()

    recent_activity = db.execute('''
        SELECT a.*, e.email, e.name
        FROM activity_log a
        JOIN entities e ON a.entity_id = e.id
        ORDER BY a.timestamp DESC
        LIMIT 12
    ''').fetchall()

    return render_template('dashboard.html',
                           leads=leads,
                           stats=stats,
                           recent_activity=recent_activity)


@app.route('/lead/delete', methods=['POST'])
def delete_lead():
    entity_id = request.form.get('entity_id', type=int)
    if not entity_id:
        flash('No lead selected.', 'error')
        return redirect(url_for('dashboard'))

    db     = get_db()
    entity = db.execute('SELECT * FROM entities WHERE id = ?', (entity_id,)).fetchone()
    if not entity:
        flash('Lead not found.', 'error')
        return redirect(url_for('dashboard'))

    email = entity['email']
    # Delete child records first — schema has no ON DELETE CASCADE
    db.execute('DELETE FROM consent_audit WHERE entity_id = ?', (entity_id,))
    db.execute('DELETE FROM activity_log  WHERE entity_id = ?', (entity_id,))
    db.execute('DELETE FROM entities      WHERE id = ?',        (entity_id,))
    db.commit()

    flash(f'Lead "{email}" (ID #{entity_id}) deleted — activity and consent records removed.', 'success')
    return redirect(url_for('dashboard'))


@app.route('/lead/<int:entity_id>')
def lead_detail(entity_id):
    db = get_db()
    entity = db.execute('SELECT * FROM entities WHERE id = ?', (entity_id,)).fetchone()
    if not entity:
        flash('Lead not found', 'error')
        return redirect(url_for('dashboard'))

    activities_raw = db.execute(
        'SELECT * FROM activity_log WHERE entity_id = ? ORDER BY timestamp DESC',
        (entity_id,)
    ).fetchall()

    consents = db.execute(
        'SELECT * FROM consent_audit WHERE entity_id = ? ORDER BY timestamp DESC',
        (entity_id,)
    ).fetchall()

    activities = parse_activities(activities_raw)

    return render_template('lead_detail.html',
                           entity=entity,
                           activities=activities,
                           consents=consents)


@app.route('/demo')
def demo_form():
    return render_template('demo_form.html')

@app.route('/webhook/lead', methods=['POST'])
def webhook_lead():
    """Accept lead data and perform entity matching by email."""
    if request.is_json:
        data = request.get_json() or {}
    else:
        data = request.form.to_dict()

    email = (data.get('email') or '').strip().lower()
    if not email:
        if request.is_json:
            return jsonify({'error': 'email is required'}), 400
        flash('Email is required', 'error')
        return redirect(url_for('demo_form'))

    name             = (data.get('name') or '').strip()
    postcode         = (data.get('postcode') or '').strip().upper()
    product_interest = (data.get('product_interest') or '').strip()
    raw_consent      = data.get('marketing_consent', '')
    marketing_consent = raw_consent in (True, 'true', '1', 'on', 'yes')

    # UTM: query string takes precedence over body
    utm_source   = request.args.get('utm_source')   or data.get('utm_source', '')
    utm_medium   = request.args.get('utm_medium')   or data.get('utm_medium', '')
    utm_campaign = request.args.get('utm_campaign') or data.get('utm_campaign', '')

    source_url = (request.referrer
                  or request.args.get('source_url', '')
                  or 'direct')

    consent_explicitly_sent = ('marketing_consent' in data
                                or 'marketing_consent' in request.form)

    db  = get_db()
    now = datetime.utcnow().isoformat(timespec='seconds')

    # ── Primary match: exact email ───────────────────────────────────────
    matched_by = None
    existing   = db.execute('SELECT * FROM entities WHERE email = ?', (email,)).fetchone()
    if existing:
        matched_by = 'email'

    # ── Secondary match: first_name + last_name + postcode ───────────────
    # Only attempted when primary email match fails AND we have both fields.
    if not existing and name and postcode:
        fn, ln = split_name(name)
        if fn and ln:
            postcode_norm = postcode.replace(' ', '').upper()
            candidates = db.execute(
                "SELECT * FROM entities "
                "WHERE REPLACE(UPPER(COALESCE(postcode, '')), ' ', '') = ?",
                (postcode_norm,)
            ).fetchall()
            for candidate in candidates:
                cfn, cln = split_name(candidate['name'] or '')
                if cfn == fn and cln == ln:
                    existing   = candidate
                    matched_by = 'name_postcode'
                    break

    if existing:
        entity_id = existing['id']

        # Diff what changed
        changes = {}
        if name and name != existing['name']:
            changes['name'] = {'from': existing['name'], 'to': name}
        if postcode and postcode != existing['postcode']:
            changes['postcode'] = {'from': existing['postcode'], 'to': postcode}
        if product_interest and product_interest != existing['product_interest']:
            changes['product_interest'] = {'from': existing['product_interest'], 'to': product_interest}
        if consent_explicitly_sent and marketing_consent != bool(existing['marketing_consent']):
            changes['marketing_consent'] = {'from': bool(existing['marketing_consent']),
                                            'to': marketing_consent}

        db.execute('''
            UPDATE entities SET
                name             = COALESCE(NULLIF(?, ''), name),
                postcode         = COALESCE(NULLIF(?, ''), postcode),
                product_interest = COALESCE(NULLIF(?, ''), product_interest),
                marketing_consent = ?,
                updated_at       = ?
            WHERE id = ?
        ''', (name, postcode, product_interest,
              1 if marketing_consent else 0, now, entity_id))

        activity_data = {
            'changes':      changes,
            'utm_source':   utm_source,
            'utm_medium':   utm_medium,
            'utm_campaign': utm_campaign,
            'source_url':   source_url,
            'matched_by':   matched_by,
        }
        if matched_by == 'name_postcode':
            fn, ln = split_name(name)
            activity_data['incoming_email'] = email
            activity_data['matched_on']     = f'{fn} {ln} / {postcode}'

        log_activity(db, entity_id, 'lead_updated', activity_data)
        action = 'updated'

    else:
        cursor = db.execute('''
            INSERT INTO entities
                (email, name, postcode, product_interest, marketing_consent,
                 first_utm_source, first_utm_medium, first_utm_campaign,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (email, name, postcode, product_interest,
              1 if marketing_consent else 0,
              utm_source, utm_medium, utm_campaign, now, now))

        entity_id = cursor.lastrowid
        log_activity(db, entity_id, 'lead_created', {
            'utm_source':   utm_source,
            'utm_medium':   utm_medium,
            'utm_campaign': utm_campaign,
            'source_url':   source_url
        })
        action = 'created'

    if consent_explicitly_sent:
        log_consent(db, entity_id, marketing_consent, source_url)

    db.commit()

    if request.is_json:
        return jsonify({
            'status':    'ok',
            'action':    action,
            'entity_id': entity_id,
            'matched_by': matched_by,
        }), 200

    match_note = f' [matched by {matched_by}]' if action == 'updated' else ''
    flash(f'Lead {action} successfully (Entity ID: {entity_id}{match_note})', 'success')
    return redirect(url_for('dashboard'))

@app.route('/campaigns')
def campaigns():
    db = get_db()
    products = db.execute(
        "SELECT DISTINCT product_interest FROM entities "
        "WHERE product_interest != '' AND product_interest IS NOT NULL "
        "ORDER BY product_interest"
    ).fetchall()

    campaign_logs_raw = db.execute('''
        SELECT a.*, e.email, e.name
        FROM activity_log a
        JOIN entities e ON a.entity_id = e.id
        WHERE a.event_type = 'email_sent'
        ORDER BY a.timestamp DESC
        LIMIT 100
    ''').fetchall()
    campaign_logs = parse_activities(campaign_logs_raw)

    # Build per-campaign engagement stats from response webhook events
    engagement_rows = db.execute('''
        SELECT a.event_type, a.event_data
        FROM activity_log a
        WHERE a.event_type IN ('email_delivered', 'email_opened', 'email_clicked')
    ''').fetchall()

    engagement_stats = {}   # campaign_name → {delivered, opened, clicked}
    for row in engagement_rows:
        ed = {}
        if row['event_data']:
            try:
                ed = json.loads(row['event_data'])
            except (json.JSONDecodeError, TypeError):
                pass
        cname = ed.get('campaign_name', '')
        if not cname:
            continue
        if cname not in engagement_stats:
            engagement_stats[cname] = {'delivered': 0, 'opened': 0, 'clicked': 0}
        metric = row['event_type'].replace('email_', '')
        engagement_stats[cname][metric] = engagement_stats[cname].get(metric, 0) + 1

    return render_template('campaigns.html',
                           products=products,
                           campaign_logs=campaign_logs,
                           engagement_stats=engagement_stats)


@app.route('/campaigns/send', methods=['POST'])
def send_campaign():
    """Mock campaign execution - logs email_sent for each matched lead."""
    campaign_name    = request.form.get('campaign_name', 'Untitled Campaign').strip()
    product_filter   = request.form.get('product_interest', '').strip()
    consent_only     = request.form.get('consent_only', '0') == '1'
    subject          = request.form.get('subject', 'An update from us').strip()

    db = get_db()
    query  = 'SELECT * FROM entities WHERE 1=1'
    params = []

    if product_filter:
        query += ' AND product_interest = ?'
        params.append(product_filter)
    if consent_only:
        query += ' AND marketing_consent = 1'

    leads = db.execute(query, params).fetchall()

    sent_count = 0
    for lead in leads:
        message_id = str(uuid.uuid4())          # unique per-recipient ID for webhook correlation
        log_activity(db, lead['id'], 'email_sent', {
            'campaign_name':  campaign_name,
            'subject':        subject,
            'to':             lead['email'],
            'message_id':     message_id,
            'product_filter': product_filter or 'all',
            'consent_only':   consent_only,
            'mock':           True,
            'note':           'Simulated send - no real email was delivered',
        })
        sent_count += 1

    db.commit()
    flash(
        f'Campaign "{campaign_name}" dispatched to {sent_count} lead(s). '
        f'Use "Simulate Responses" to trigger mock delivery/open/click webhooks.',
        'success'
    )
    return redirect(url_for('campaigns'))

@app.route('/demo/seed', methods=['POST'])
def seed_demo():
    """Load a pre-built set of leads for a quick demo."""
    import urllib.request

    seed_leads = [
        {
            'email': 'alice@example.com', 'name': 'Alice Carter',
            'postcode': 'SW1A 1AA', 'product_interest': 'mortgage',
            'marketing_consent': True,
            'utm_source': 'google', 'utm_medium': 'cpc', 'utm_campaign': 'mortgage-q1'
        },
        {
            'email': 'bob@example.com', 'name': 'Bob Singh',
            'postcode': 'M1 1AE', 'product_interest': 'insurance',
            'marketing_consent': False,
            'utm_source': 'organic', 'utm_medium': 'seo', 'utm_campaign': ''
        },
        {
            'email': 'carol@example.com', 'name': 'Carol White',
            'postcode': 'EC1A 1BB', 'product_interest': 'remortgage',
            'marketing_consent': True,
            'utm_source': 'facebook', 'utm_medium': 'social', 'utm_campaign': 'remortgage-spring'
        },
        {
            'email': 'david@example.com', 'name': 'David Lee',
            'postcode': 'B1 1BB', 'product_interest': 'mortgage',
            'marketing_consent': True,
            'utm_source': 'email', 'utm_medium': 'newsletter', 'utm_campaign': 'feb-blast'
        },
    ]

    db  = get_db()
    now = datetime.utcnow().isoformat(timespec='seconds')

    for lead in seed_leads:
        existing = db.execute('SELECT id FROM entities WHERE email = ?', (lead['email'],)).fetchone()
        if existing:
            continue
        cursor = db.execute('''
            INSERT INTO entities
                (email, name, postcode, product_interest, marketing_consent,
                 first_utm_source, first_utm_medium, first_utm_campaign,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (lead['email'], lead['name'], lead['postcode'], lead['product_interest'],
              1 if lead['marketing_consent'] else 0,
              lead['utm_source'], lead['utm_medium'], lead['utm_campaign'], now, now))
        entity_id = cursor.lastrowid
        log_activity(db, entity_id, 'lead_created', {
            'utm_source': lead['utm_source'],
            'utm_medium': lead['utm_medium'],
            'utm_campaign': lead['utm_campaign'],
            'source_url': 'seed/demo'
        })
        if lead['marketing_consent'] is not None:
            log_consent(db, entity_id, lead['marketing_consent'], 'seed/demo')

    db.commit()
    flash('Demo data loaded - 4 sample leads added (existing leads skipped)', 'success')
    return redirect(url_for('dashboard'))


# ---------------------------------------------------------------------------
# Email webhook receiver  (simulates callbacks from an ESP like Mailgun)
# ---------------------------------------------------------------------------

@app.route('/api/webhook/email', methods=['POST'])
def api_webhook_email():
    """
    Receive a simulated email-service-provider webhook event.

    Expected JSON body:
        {
            "event":         "delivered" | "opened" | "clicked",
            "email":         "recipient@example.com",
            "campaign_name": "Spring Mortgage Blast",
            "message_id":    "uuid-from-send"
        }

    Logs an  email_delivered / email_opened / email_clicked  entry against
    the matched entity.  Returns 404 if the email doesn't map to any entity.
    """
    data = request.get_json(force=True) or {}

    event         = (data.get('event') or '').strip().lower()
    email         = (data.get('email') or '').strip().lower()
    campaign_name = data.get('campaign_name', '')
    message_id    = data.get('message_id', '')
    link_url      = data.get('url', '')          # for click events

    if not event or not email:
        return jsonify({'error': 'event and email are required'}), 400

    valid_events = {'delivered', 'opened', 'clicked'}
    if event not in valid_events:
        return jsonify({'error': f'unknown event "{event}"; must be one of {sorted(valid_events)}'}), 400

    db     = get_db()
    entity = db.execute('SELECT * FROM entities WHERE email = ?', (email,)).fetchone()
    if not entity:
        return jsonify({'error': 'no entity found for this email', 'email': email}), 404

    event_data = {
        'campaign_name': campaign_name,
        'message_id':    message_id,
        'email':         email,
        'source':        'esp_webhook',
        'note':          'Simulated ESP webhook — no real email was delivered',
    }
    if link_url:
        event_data['url'] = link_url

    log_activity(db, entity['id'], f'email_{event}', event_data)
    db.commit()

    return jsonify({'status': 'ok', 'entity_id': entity['id'], 'event': f'email_{event}'}), 200


@app.route('/api/campaigns/recipients')
def api_campaign_recipients():
    """
    Return the list of recipients for a given campaign_name, including
    the per-recipient message_id needed to fire webhook callbacks.

    Query param: ?campaign_name=<name>
    """
    campaign_name = request.args.get('campaign_name', '')
    db  = get_db()
    rows = db.execute('''
        SELECT a.event_data, e.email, e.id AS entity_id
        FROM activity_log a
        JOIN entities e ON a.entity_id = e.id
        WHERE a.event_type = 'email_sent'
        ORDER BY a.timestamp DESC
    ''').fetchall()

    result = []
    seen   = set()          # deduplicate (one entry per email per campaign)
    for row in rows:
        ed = {}
        if row['event_data']:
            try:
                ed = json.loads(row['event_data'])
            except (json.JSONDecodeError, TypeError):
                pass
        if ed.get('campaign_name') == campaign_name:
            key = (campaign_name, row['email'])
            if key not in seen:
                seen.add(key)
                result.append({
                    'email':         row['email'],
                    'entity_id':     row['entity_id'],
                    'message_id':    ed.get('message_id', ''),
                    'campaign_name': campaign_name,
                })

    return jsonify(result)


# ---------------------------------------------------------------------------
# S3 event viewer endpoint
# ---------------------------------------------------------------------------

@app.route('/api/s3/event')
def api_s3_event():
    """
    Proxy-fetch a single event payload from S3 and return it as JSON.
    Query param: ?key=events/YYYY-MM-DD/...json
    """
    key = request.args.get('key', '').strip()

    if not key or not key.startswith('events/'):
        return jsonify({'error': 'invalid or missing key — must start with events/'}), 400

    if not _s3_configured():
        return jsonify({'error': 'S3 is not configured — add credentials to .env'}), 503

    try:
        obj     = _s3_client().get_object(
            Bucket = os.environ.get('S3_BUCKET_NAME', 'rb_lead_demo'),
            Key    = key,
        )
        content = obj['Body'].read().decode('utf-8')
        return app.response_class(content, mimetype='application/json')
    except ClientError as exc:
        code = exc.response['Error']['Code']
        return jsonify({'error': f'S3 error ({code})', 'key': key}), 404 if code == 'NoSuchKey' else 500
    except Exception as exc:
        return jsonify({'error': str(exc), 'key': key}), 500


# ---------------------------------------------------------------------------
# JSON API endpoints (for debugging / integration)
# ---------------------------------------------------------------------------

@app.route('/api/leads')
def api_leads():
    db = get_db()
    rows = db.execute('SELECT * FROM entities ORDER BY created_at DESC').fetchall()
    return jsonify([dict(r) for r in rows])

@app.route('/api/activity/<int:entity_id>')
def api_activity(entity_id):
    db = get_db()
    rows = db.execute(
        'SELECT * FROM activity_log WHERE entity_id = ? ORDER BY timestamp DESC',
        (entity_id,)
    ).fetchall()
    return jsonify([dict(r) for r in rows])


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == '__main__':
    init_db()
    print()
    print('  LeadFlow Demo')
    print('  =============')
    print('  Dashboard : http://localhost:5000')
    print('  Demo Form : http://localhost:5000/demo')
    print('  Campaigns : http://localhost:5000/campaigns')
    print('  JSON API  : http://localhost:5000/api/leads')
    print()
    app.run(debug=True, port=5000)
