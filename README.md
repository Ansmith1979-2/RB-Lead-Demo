# LeadFlow — Lead Management Demo

A self-contained demonstration of a lead management system featuring entity matching,
activity logging, consent management, UTM attribution, and mock email campaigns.

**Stack:** Python 3 · Flask · SQLite · Bootstrap 5

---

## Quick Start

### 1. Prerequisites

- Python 3.9 or later
- `pip`

### 2. Install dependencies

```bash
cd RB_Lead_Demo
pip install -r requirements.txt
```

### 3. Run the app

```bash
python app.py
```

The first run automatically creates `leads.db` and all tables.

Open **http://localhost:5000** in your browser.

---

## Demo Walkthrough

Follow these steps to exercise every feature in order.

### Step 1 — Load demo data (optional fast-start)

On the dashboard, click **Load Demo Data**.
This inserts 4 pre-built leads (alice, bob, carol, david) so the dashboard
isn't empty and campaigns have targets to hit.

---

### Step 2 — Submit a new lead

1. Click **Demo Form** in the nav (or go to http://localhost:5000/demo)
2. Click the **"1. New Lead"** quick-scenario button — it fills the form with:
   - Email: `test@example.com`
   - Name: `Jane Smith`
   - Product: `mortgage`
   - UTM source: `google / cpc`
3. Click **Submit Lead**
4. You land on the Dashboard showing **1 new lead** with **1 activity** (`lead_created`)

---

### Step 3 — Entity matching (same email, new data)

1. Go back to **Demo Form**
2. Click **"2. Same Email, New Data"** — same email (`test@example.com`) but:
   - Name changed to `Jane Smith-Jones`
   - Postcode changed
   - Product interest changed to `remortgage`
   - UTM source now `facebook`
3. Click **Submit Lead**
4. Dashboard still shows **1 lead** (no duplicate created)
5. Click the lead row — the activity timeline shows:
   - `lead_updated` with a `changes` diff object showing exactly what changed
   - `lead_created` from the first submission
6. The **First-Touch Attribution** panel still shows `google / cpc` (never overwritten)

---

### Step 4 — Consent audit trail

1. Submit the **"3. No Consent Lead"** scenario (`noconsent@example.com`, consent unchecked)
2. Open that lead's detail page
3. The **Consent Audit Trail** panel shows a timestamped `Withdrawn` entry
4. Submit **"1. New Lead"** again with consent checked — a `Granted` entry appears

---

### Step 5 — Run a mock campaign

1. Go to **Campaigns** in the nav
2. Fill in:
   - Campaign name: `Spring Mortgage Blast`
   - Segment: `mortgage`
   - Leave **Consented leads only** ticked
3. Click **Execute Campaign (Mock)**
4. The send log table updates showing every matched recipient
5. Click any recipient's view button (👁) — their activity timeline now includes
   an `email_sent` event with full campaign metadata

---

## API Reference

All endpoints return JSON.

| Method | URL | Description |
|--------|-----|-------------|
| `GET`  | `/api/leads` | All entities as JSON array |
| `GET`  | `/api/activity/<id>` | Activity log for one entity |
| `POST` | `/webhook/lead` | Create or update a lead (JSON or form body) |

### Webhook payload (JSON)

```json
{
  "email":              "user@example.com",
  "name":               "Jane Smith",
  "postcode":           "SW1A 1AA",
  "product_interest":   "mortgage",
  "marketing_consent":  "1",
  "utm_source":         "google",
  "utm_medium":         "cpc",
  "utm_campaign":       "q1-mortgages"
}
```

UTM parameters can alternatively be passed as query-string parameters on the
webhook URL (mirroring real tracking-link behaviour):

```
POST /webhook/lead?utm_source=google&utm_medium=cpc&utm_campaign=q1-mortgages
```

### curl example

```bash
# Create a lead
curl -X POST http://localhost:5000/webhook/lead \
  -H "Content-Type: application/json" \
  -d '{"email":"api@example.com","name":"API Test","product_interest":"insurance","marketing_consent":"1"}'

# Update the same lead (entity match by email)
curl -X POST http://localhost:5000/webhook/lead \
  -H "Content-Type: application/json" \
  -d '{"email":"api@example.com","name":"API Test Updated","postcode":"EC1A 1BB"}'

# View all leads
curl http://localhost:5000/api/leads

# View activity for entity ID 1
curl http://localhost:5000/api/activity/1
```

---

## Database Schema

```sql
-- One row per unique email address
CREATE TABLE entities (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    email               TEXT UNIQUE NOT NULL,
    name                TEXT,
    postcode            TEXT,
    product_interest    TEXT,
    marketing_consent   INTEGER DEFAULT 0,   -- 0 or 1
    first_utm_source    TEXT,                -- never overwritten after creation
    first_utm_medium    TEXT,
    first_utm_campaign  TEXT,
    created_at          TEXT,
    updated_at          TEXT
);

-- Append-only log of everything that happens to a lead
CREATE TABLE activity_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id   INTEGER NOT NULL REFERENCES entities(id),
    event_type  TEXT NOT NULL,   -- lead_created | lead_updated | email_sent | ...
    event_data  TEXT,            -- JSON payload
    timestamp   TEXT
);

-- Immutable consent audit trail (GDPR / compliance)
CREATE TABLE consent_audit (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id       INTEGER NOT NULL REFERENCES entities(id),
    consent_given   INTEGER NOT NULL,   -- 1 = granted, 0 = withdrawn
    source_url      TEXT,
    timestamp       TEXT
);
```

---

## File Structure

```
RB_Lead_Demo/
├── app.py                  # Flask application (all routes + business logic)
├── requirements.txt        # pip dependencies
├── leads.db                # SQLite database (auto-created on first run)
├── templates/
│   ├── base.html           # Shared layout (Bootstrap 5 CDN)
│   ├── dashboard.html      # Lead list + stats + activity feed
│   ├── lead_detail.html    # Per-lead timeline, consent audit, UTM data
│   ├── demo_form.html      # Test form with quick-scenario buttons
│   └── campaigns.html      # Mock campaign builder + send log
└── README.md
```

---

## Extending for Production

| Feature | How to add |
|---------|-----------|
| Real email sending | Replace `_log_activity(..., 'email_sent')` block with a call to Mailgun / SendGrid API |
| PostgreSQL | Swap `sqlite3` for `psycopg2` and update connection string |
| Auth | Add Flask-Login; protect all routes except the webhook |
| Deduplication beyond email | Add phone/postcode fuzzy matching before the email lookup |
| Webhook security | Add HMAC signature verification on `POST /webhook/lead` |
| Rate limiting | Add Flask-Limiter to the webhook endpoint |
