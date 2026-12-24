# Blissful Abodes Hotel Booking System

A cloud-native, full-stack hotel reservation, live room occupancy tracking, automated notification, and role-based administration platform built with **Python Flask**, **Boto3**, **Amazon DynamoDB**, **Amazon SNS**, **AWS IAM Roles & Instance Profiles**, and **Amazon EC2**.

> **Security First:** Zero hardcoded AWS access keys or secret keys exist anywhere in this codebase. On EC2, Boto3 authenticates exclusively through the attached **IAM Instance Profile** using the default credential provider chain.

---

## 1. Project Overview

**Blissful Abodes** modernizes boutique hotel operations by connecting guests, front-desk staff, and administrators to one consistent live availability layer. It runs in two cleanly separated modes:

- **Local Demo Mode** (`APP_MODE=local`, default fallback when AWS credentials are unavailable): persists all rooms, users, bookings, reviews, and simulated SNS alerts in `instance/demo_data.json` with thread-safe atomic writes across restarts.
- **AWS Cloud Mode** (`APP_MODE=aws` on EC2 with an IAM Instance Profile): persists all data in **Amazon DynamoDB** and dispatches real notifications through **Amazon SNS**.

## 2. Problem Statement

Traditional hotel reservation processes suffer from uncoordinated room availability tracking, delayed booking confirmations, and insecure role administration. Staff members frequently struggle to maintain live occupancy data, leading to overbooking and administrative friction. Blissful Abodes solves this with:

- Real-time room availability and overlap-checked bookings to prevent double bookings.
- Automated booking confirmation, cancellation, check-in, check-out, and role-change notifications via Amazon SNS.
- Centralized role-based access control (**Guest**, **Staff**, **Admin**) persisted in DynamoDB.
- Built-in query latency telemetry to analyze Boto3/DynamoDB performance.

## 3. Key Features

### Guest Experience
- Luxury boutique landing page with live search bar (dates, guests, suite collection).
- Dynamic room catalog with date-range availability, keyword search, capacity, price cap, and sorting filters.
- Room detail pages displaying amenities, reserved date windows, guest reviews, dynamic tax/price calculator (12% hospitality GST/tax), and conflict-checked booking form.
- Guest portal (`/my-bookings`) to view reservations, inspect receipts and SNS notification history, cancel confirmed stays, and update contact info.

### Staff Desk (`/staff`)
- Real-time occupancy KPIs (occupancy rate, committed rate, available/occupied/reserved/cleaning/maintenance counts, today's arrivals & departures).
- Visual live room status board with instant status transitions and housekeeping notes.
- Reservations management table with one-click **Check In**, **Check Out**, **Cancel**, and **Resend SNS** actions.
- Walk-in reservation creation for front-desk guests with automated SNS receipt dispatch.

### Admin Console (`/admin`)
- Gross and recognized revenue analytics, occupancy breakdown, and suite revenue charts.
- Full **CRUD** room management (create, edit, update status, delete rooms with active-booking protection).
- Centralized User & Role Administration (provision accounts, change roles between Guest / Staff / Admin, activate/deactivate accounts).
- SNS notification gateway log with one-click **Test SNS Alert** action.
- **AWS Health & Query Telemetry** tab exposing non-secret environment config, DynamoDB table names, and live Boto3/local query latency (`avg`, `P95`, `max`, error count).

## 4. Technology Stack

| Layer | Technology |
| :--- | :--- |
| Backend Framework | Python 3.10+, Flask 3.1, Werkzeug Security |
| AWS SDK | Boto3 & Botocore (default credential chain) |
| Frontend | HTML5, Jinja2 Templates, CSS3, Vanilla JavaScript |
| Cloud Database | Amazon DynamoDB (5 tables + GSIs) |
| Notifications | Amazon SNS (email / SMS topic subscriptions) |
| Access Management | AWS IAM Roles & EC2 Instance Profiles |
| Cloud Compute | Amazon EC2 (Gunicorn + optional Nginx) |
| Local Persistence | Thread-safe JSON store (`instance/demo_data.json`) |

## 5. Project Folder Structure

```text
Blissful Abodes Hotel Booking System/
├── app.py                     # Single-file Flask backend (DB, SNS, RBAC, routes, APIs, telemetry)
├── requirements.txt           # Python dependencies
├── iam-policy.json            # Least-privilege AWS IAM policy template
├── .env.example               # Non-secret environment variable reference
├── .gitignore
├── README.md
├── templates/
│   ├── base.html              # Shared layout, navbar, mode badge, toasts, footer
│   ├── index.html             # Luxury landing page & search bar
│   ├── rooms.html             # Filterable room catalog
│   ├── room_detail.html       # Room specs, reviews & booking form
│   ├── login.html             # Sign-in + local demo role shortcuts
│   ├── register.html          # Guest registration
│   ├── my_bookings.html       # Guest reservations & profile portal
│   ├── staff_dashboard.html   # Live occupancy desk & front-desk console
│   ├── admin_dashboard.html   # Analytics, room CRUD, RBAC, SNS & latency telemetry
│   └── error.html             # Styled 403/404/500 error page
├── static/
│   ├── css/style.css          # Responsive design system
│   ├── js/script.js           # Shared API client, escaping, toasts, tabs & modals
│   └── images/                # Local hero/room photography & architectural SVGs
└── instance/
    └── demo_data.json         # Persistent local demo database (auto-seeded on startup)
```

> **Note on Single-File Architecture:** All backend application layers — routing, DynamoDB wrapper (`BlissfulAbodesDB`), SNS notifier (`SNSNotifier`), RBAC, and latency telemetry (`QueryTelemetry`) — are cleanly consolidated inside `app.py` for streamlined deployment and compliance with single-module backend guidelines.

## 6. Application Architecture

```text
  [ Browser (Guest / Staff / Admin) ]
                   │  HTTPS / JSON
                   ▼
  [ Amazon EC2: Gunicorn + Flask (app.py) ]
      │  (Attached IAM Instance Profile)
      ├──► [ Amazon DynamoDB ]
      │       ├── BlissfulAbodesRooms
      │       ├── BlissfulAbodesUsers (GSI: email-index)
      │       ├── BlissfulAbodesBookings (GSIs: user_id-index, room_id-index)
      │       ├── BlissfulAbodesNotifications
      │       └── BlissfulAbodesReviews
      │
      └──► [ Amazon SNS Topic: BlissfulAbodesBookingAlerts ]
              ├── Email Subscribers (Guests / Operations)
              └── SMS Subscribers (Optional)
```

## 7. DynamoDB Table Design

| Table Name (env var) | Partition Key | Sort Key | Global Secondary Indexes |
| :--- | :--- | :--- | :--- |
| `BlissfulAbodesRooms` (`DYNAMODB_ROOMS_TABLE`) | `room_id` (S) | — | — |
| `BlissfulAbodesUsers` (`DYNAMODB_USERS_TABLE`) | `user_id` (S) | — | `email-index` (PK: `email` S) |
| `BlissfulAbodesBookings` (`DYNAMODB_BOOKINGS_TABLE`) | `booking_id` (S) | — | `user_id-index` (PK: `user_id` S), `room_id-index` (PK: `room_id` S) |
| `BlissfulAbodesNotifications` (`DYNAMODB_NOTIFICATIONS_TABLE`) | `notification_id` (S) | `created_at` (S) | — |
| `BlissfulAbodesReviews` (`DYNAMODB_REVIEWS_TABLE`) | `room_id` (S) | `review_id` (S) | — |

### AWS CLI Table Creation Commands

```bash
export AWS_REGION=us-east-1

aws dynamodb create-table --region $AWS_REGION \
  --table-name BlissfulAbodesRooms \
  --attribute-definitions AttributeName=room_id,AttributeType=S \
  --key-schema AttributeName=room_id,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST

aws dynamodb create-table --region $AWS_REGION \
  --table-name BlissfulAbodesUsers \
  --attribute-definitions AttributeName=user_id,AttributeType=S AttributeName=email,AttributeType=S \
  --key-schema AttributeName=user_id,KeyType=HASH \
  --global-secondary-indexes '[{"IndexName":"email-index","KeySchema":[{"AttributeName":"email","KeyType":"HASH"}],"Projection":{"ProjectionType":"ALL"}}]' \
  --billing-mode PAY_PER_REQUEST

aws dynamodb create-table --region $AWS_REGION \
  --table-name BlissfulAbodesBookings \
  --attribute-definitions AttributeName=booking_id,AttributeType=S AttributeName=user_id,AttributeType=S AttributeName=room_id,AttributeType=S \
  --key-schema AttributeName=booking_id,KeyType=HASH \
  --global-secondary-indexes '[{"IndexName":"user_id-index","KeySchema":[{"AttributeName":"user_id","KeyType":"HASH"}],"Projection":{"ProjectionType":"ALL"}},{"IndexName":"room_id-index","KeySchema":[{"AttributeName":"room_id","KeyType":"HASH"}],"Projection":{"ProjectionType":"ALL"}}]' \
  --billing-mode PAY_PER_REQUEST

aws dynamodb create-table --region $AWS_REGION \
  --table-name BlissfulAbodesNotifications \
  --attribute-definitions AttributeName=notification_id,AttributeType=S AttributeName=created_at,AttributeType=S \
  --key-schema AttributeName=notification_id,KeyType=HASH AttributeName=created_at,KeyType=RANGE \
  --billing-mode PAY_PER_REQUEST

aws dynamodb create-table --region $AWS_REGION \
  --table-name BlissfulAbodesReviews \
  --attribute-definitions AttributeName=room_id,AttributeType=S AttributeName=review_id,AttributeType=S \
  --key-schema AttributeName=room_id,KeyType=HASH AttributeName=review_id,KeyType=RANGE \
  --billing-mode PAY_PER_REQUEST
```

## 8. IAM Role and Permission Requirements

1. Open **AWS Console → IAM → Policies → Create Policy** (JSON tab).
2. Paste the contents of [`iam-policy.json`](iam-policy.json) and save as `BlissfulAbodesLeastPrivilegePolicy`.
3. Open **IAM → Roles → Create Role**:
   - Trusted entity: **AWS service → EC2**.
   - Attach `BlissfulAbodesLeastPrivilegePolicy`.
   - Name the role `BlissfulAbodesEC2Role`.
4. Attach `BlissfulAbodesEC2Role` to your EC2 instance as its **IAM Instance Profile**.

> Never create static IAM user access keys for this application when running on EC2.

## 9. SNS Topic Configuration

```bash
export AWS_REGION=us-east-1

# 1. Create standard SNS topic
aws sns create-topic --region $AWS_REGION --name BlissfulAbodesBookingAlerts

# 2. Subscribe an email endpoint (confirm via inbox link)
aws sns subscribe --region $AWS_REGION \
  --topic-arn arn:aws:sns:us-east-1:<ACCOUNT_ID>:BlissfulAbodesBookingAlerts \
  --protocol email \
  --notification-endpoint operations@example.com
```

Copy the resulting Topic ARN into the `SNS_TOPIC_ARN` environment variable on your EC2 instance.

## 10. Local Installation Instructions

### Windows (PowerShell)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

### Linux / macOS
```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
```

## 11. Running Locally

```powershell
# Runs cleanly in Local Demo Mode using instance/demo_data.json
python app.py
```

Open **http://127.0.0.1:5000** in your browser.

### Local Demo Accounts (Evaluation Only)

| Role | Email | Password |
| :--- | :--- | :--- |
| Admin | `admin@blissfulabodes.com` | `Admin@123` |
| Staff | `staff@blissfulabodes.com` | `Staff@123` |
| Guest | `guest@blissfulabodes.com` | `Guest@123` |

## 12. AWS EC2 Deployment Steps

1. **Launch EC2 Instance:** Amazon Linux 2023 or Ubuntu 22.04+, `t3.small` (or `t2.micro` for lab/free tier).
2. **Security Group Inbound Rules:**
   - SSH (`22/tcp`) from your IP only.
   - HTTP (`80/tcp`) or custom app port (`5000/tcp`) from required clients.
3. **Attach IAM Instance Profile:** `BlissfulAbodesEC2Role`.
4. **Install Python & Deploy Code:**
   ```bash
   sudo dnf update -y && sudo dnf install -y python3 python3-pip git
   git clone <your-repo-url> blissful-abodes && cd blissful-abodes
   python3 -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt
   ```
5. **Configure Non-Secret Environment Variables:**
   ```bash
   cp .env.example .env
   nano .env
   # Set APP_MODE=aws, AWS_REGION=us-east-1, SNS_TOPIC_ARN=arn:aws:sns:..., and a strong SECRET_KEY
   ```
6. **Run with Gunicorn:**
   ```bash
   gunicorn --workers 3 --bind 0.0.0.0:5000 app:app
   ```
7. *(Optional)* Configure `systemd` and Nginx reverse proxy on port 80 with TLS via ACM/Let's Encrypt.

## 13. Environment Variable Configuration

| Variable | Example | Description |
| :--- | :--- | :--- |
| `APP_MODE` | `auto` / `local` / `aws` | Runtime persistence mode (`auto` falls back safely to local demo mode when no EC2/IAM runtime is present) |
| `AWS_REGION` | `us-east-1` | Target AWS Region |
| `SECRET_KEY` | `<random-secret>` | Flask session signing key |
| `DYNAMODB_ROOMS_TABLE` | `BlissfulAbodesRooms` | Rooms table name |
| `DYNAMODB_USERS_TABLE` | `BlissfulAbodesUsers` | Users & RBAC table name |
| `DYNAMODB_BOOKINGS_TABLE` | `BlissfulAbodesBookings` | Bookings table name |
| `DYNAMODB_NOTIFICATIONS_TABLE` | `BlissfulAbodesNotifications` | Notification audit log table name |
| `DYNAMODB_REVIEWS_TABLE` | `BlissfulAbodesReviews` | Reviews table name |
| `SNS_TOPIC_ARN` | `arn:aws:sns:...` | Target Amazon SNS topic ARN |
| `FLASK_HOST` / `FLASK_PORT` | `127.0.0.1` / `5000` | Server bind address & port |

## 14. Testing Instructions

1. **Smoke test health endpoint:** `GET /api/health` → confirms mode (`local` or `aws`), table names, SNS status, and latency summary.
2. **RBAC enforcement:** confirm unauthenticated calls to `/api/bookings` return `401` and guest calls to `/api/admin/users` return `403`.
3. **End-to-end reservation flow:** register/sign in → filter rooms by dates → book a room → attempt an overlapping booking on the same room/dates and verify `409 Conflict` (overbooking prevented!).
4. **Staff lifecycle:** sign in as Staff → check in guest (room flips to `OCCUPIED`) → check out guest (room flips to `CLEANING`) → inspect SNS notification log.
5. **Admin CRUD & telemetry:** create/edit/delete a room, update a user role, trigger a test SNS alert, and verify latency entries appear in **AWS & Query Latency**.
6. **Persistence across restarts:** restart `python app.py` and confirm newly created bookings, rooms, and notification logs remain intact in `instance/demo_data.json`.

> **Note:** Real AWS DynamoDB and SNS integration require provisioning the AWS resources above in your AWS account (e.g., Troven Labs sandbox). All automated tests performed locally validate Local Demo Mode and simulated SNS delivery.
