# Blissful Abodes Hotel Booking System

A single-property reservation system for a fictional hotel in Goa. The project addresses double booking, delayed alerts, and stale staff permissions. Guests reserve a specific room and pay at the hotel. All dates use India time and rates are in INR.

## Run locally

Use Python 3.12 on Linux or macOS. From the project root run

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python app.py
```

On Windows use `py -3.12 -m venv .venv` and `.venv\Scripts\Activate.ps1` in PowerShell. Open http://127.0.0.1:5000. If occupied, run `PORT=5001 python app.py` in Bash. Local mode uses SQLite and requires no AWS account. Keep the demo on loopback because it offers passwordless demo roles. The first launch seeds six rooms. State survives restarts in instance/hotel.db. Keep the randomly generated instance/session.key private.

1. Select dates and guest count. Click Reserve and sign in, register, or choose Guest on the local sign-in page. Select the room again and confirm the total. My stays shows the reference and allows cancellation before check-in.
2. Sign out and use Staff. Filter the front desk by guest, reference, room or status. Check in during the booked dates, then check out to release the room. The desk refreshes every 30 seconds. Cancel unclaimed reservations manually.
3. Use Admin → Manage to create, edit or delete rooms, and assign roles to registered accounts. Fixed demo roles and your own role are protected. Active bookings block room changes. Photo numbers correspond to static/images/1.jpg through 6.jpg.
4. Check the terminal for simulated SNS messages. The local database contains test data only. To test from scratch set STATE_DIR to a new private directory.

## Source map and architecture

| Path | Purpose |
|---|---|
| app.py | All Flask routes, validation, sessions, SQLite, Boto3 transactions and SNS |
| templates/ | Jinja base, index, login, stays and manage pages |
| static/ | CSS, JavaScript and local hotel photos |
| instance/demo_data.json | Sample inventory for local startup or explicit cloud seed |
| requirements.txt, requirements-dev.txt | Runtime and additional test packages |
| deploy/ | CloudFormation stack, Ubuntu installer and systemd service |
| tests/ | Integration and Chromium tests |
| .gitignore | Excludes runtime state and virtual environment |

The browser uses same-origin JSON requests. Flask renders HTML and checks a signed, HTTP-only session and CSRF header. An eight-hour renewable session holds an account ID and CSRF token. Permissions are read from storage on each request. Werkzeug hashes passwords. On EC2, Caddy terminates HTTPS and proxies to Gunicorn on loopback. Boto3 uses its default credential chain with an attached instance profile. AWS mode has secure cookies and disables demo access. It never falls back to SQLite.

| API | Access |
|---|---|
| GET /api/rooms?arrival=YYYY-MM-DD&departure=YYYY-MM-DD&guests=2 | Public, 1–30 nights within a year |
| POST /api/auth/register, /login, /logout under /api/auth | Account management |
| GET, POST /api/stays | Own stays for guests, all stays for desk and admin. Creates a reservation for the signed-in account |
| PATCH /api/stays/{reference} | Owner cancellation, staff cancellation or arrival/departure |
| GET /api/rooms?all=1, POST /api/rooms, PATCH or DELETE /api/rooms/{id} | Admin inventory |
| GET /api/users, PATCH /api/users/{email} | Admin role management |

Mutations require a JSON object and X-CSRF from the page meta tag. A stale rate or room returns 409. Unauthorized access returns 401 or 403. Storage errors return 503. Check My stays before retrying after a network interruption.

## DynamoDB

One on-demand table with string partition key pk, string sort key sk, revision string rev and JSON string body. SQLite uses items(pk,sk,body) with the revision inside the document.

| pk | sk | Data inside body |
|---|---|---|
| USER | lowercase email | name, role, password hash |
| ROOM | room number | rate, capacity, details, image, active count, occupied reference and date-to-booking map |
| STAY | random reference | guest, email, room, arrival, departure, status, created time and total |
| GUEST#email | reference | Guest-specific copy of the reservation |

Checkout day is excluded. Each reservation or status change writes the calendar and both stay copies together using TransactWriteItems with revision checks. Concurrent calendar changes return a conflict. Local mode uses BEGIN IMMEDIATE. SNS runs after commit. An alert failure reports a warning and leaves the stay saved. There is no durable notification retry queue.

GetItem serves point reads. Query uses partition equality and follows LastEvaluatedKey. Guest reads avoid other guests' history. The desk reads the whole STAY partition and sorts in memory. Compare Server-Timing in browser network tools with DynamoDB SuccessfulRequestLatency, throttling, transaction conflicts and consumed capacity in CloudWatch. For large portfolios, partition inventory by property, split calendars by month and page reservations by date. This release targets one property and one EC2 host.

## AWS deployment

Use an authorized Troven Labs sandbox session in the permitted region. Check spend limits and lab expiration. Commands assume Bash and an authenticated AWS CLI on the provisioning machine. Do not supply long-lived keys to Flask. Choose a permitted region if Mumbai is unavailable.

```sh
export AWS_REGION=ap-south-1
aws sts get-caller-identity
aws cloudformation deploy --region "$AWS_REGION" --stack-name blissful-abodes --template-file deploy/stack.yaml --capabilities CAPABILITY_IAM
aws cloudformation describe-stacks --region "$AWS_REGION" --stack-name blissful-abodes --query 'Stacks[0].Outputs' --output table
```

The stack creates the table, standard SNS topic, EC2 trust role and profile. The inline policy in deploy/stack.yaml scopes GetItem, Query, PutItem and DeleteItem to the table and Publish to one topic. Transactions use the underlying item permissions. Resource creation and iam:PassRole belong to the provisioning operator. If labs disallow IAM creation, have the lab owner attach the same scoped policy to an approved profile. Create a standard topic and, only if provisioning manually, create the table with

```sh
aws dynamodb create-table --region "$AWS_REGION" --table-name BlissHotel --billing-mode PAY_PER_REQUEST --attribute-definitions AttributeName=pk,AttributeType=S AttributeName=sk,AttributeType=S --key-schema AttributeName=pk,KeyType=HASH AttributeName=sk,KeyType=RANGE
aws sns create-topic --region "$AWS_REGION" --name BlissStaff
```

1. Subscribe authorized hotel staff in the SNS console using email, confirm the email invitation, and optionally add an approved SMS endpoint subject to sandbox verification, restrictions and pricing. Everyone subscribed receives every event. Never subscribe guests to the shared topic. Guests see confirmations in My stays. Events include confirmation, cancellation, check-in and checkout. SNS acceptance does not prove delivery.
2. Launch a fresh Ubuntu 24.04 EC2 instance in the same region with the output instance profile, encrypted storage and IMDSv2 required. Use a public subnet with internet gateway and outbound HTTPS for this demo. Allow TCP 80/443 to the site and 22 only from your operator IP. Keep 5000 private. Point a controlled DNS name at its public IP. Use a dedicated host because the installer replaces the Caddy configuration.
3. Transfer source from the project root through your configured SSH agent. Substitute the actual hostname and stack outputs below.

```sh
HOST=hotel.example.org
tar czf - app.py requirements.txt templates static instance/demo_data.json deploy | ssh ubuntu@"$HOST" 'mkdir -p ~/hotel && tar xzf - -C ~/hotel'
ssh ubuntu@"$HOST"
cd ~/hotel
sudo bash deploy/install.sh ap-south-1 TABLE_NAME TOPIC_ARN hotel.example.org
sudo systemctl status bliss caddy
sudo journalctl -u bliss -n 40
```

4. Visit the HTTPS domain and register an account you control. Verify its identity before promotion because this application does not verify email ownership. On the instance run

```sh
cd /opt/bliss
sudo -u bliss bash -c 'set -a; source /etc/bliss.conf; .venv/bin/flask --app app promote operator@example.org'
```

5. Reload to see Manage. Test with separate guest and staff accounts. Confirm unauthorized role changes fail. Use IAM Policy Simulator to verify allowed table operations and denial on unrelated tables, topic ARNs and DeleteTable. Check SNS metrics and actual inbox or handset receipt for each event. Configure alarms for publish failures and server errors. Add rate limiting, account verification and backups before public production use.
6. At the end of the lab terminate EC2 and release unused addresses. Delete the stack when appropriate. The table is retained to avoid unintended data loss and may continue to incur charges. Back up and remove it separately when authorized.

### Configuration

| Variable | Value |
|---|---|
| MODE | local by default, aws for EC2 |
| AWS_REGION | ap-south-1 default |
| TABLE_NAME, SNS_TOPIC_ARN | Required in AWS mode, same region |
| STATE_DIR | Defaults to instance. Service uses /var/lib/bliss for the session key |
| PORT | Flask development port, default 5000 |

The installer writes non-secret configuration in /etc/bliss.conf. It seeds missing sample rooms. Use it for the initial lab setup. For subsequent releases copy updated source and restart bliss without reseeding deleted rooms.

## Verification

```sh
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m tests.integration
python -m playwright install chromium
python -m tests.browser
```

For an existing Chromium binary use `CHROMIUM=/path/to/chromium python -m tests.browser`. Tests isolate state in temporary directories. Integration tests intentionally log simulated permission failures and use Moto for AWS. Browser tests launch and restart a separate Flask process on port 5097. The AWS test label denotes emulation only. Live infrastructure, IAM enforcement and actual message delivery require the sandbox checks above.

References: [DynamoDB transaction IAM](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/transaction-apis-iam.html), [EC2 roles](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/iam-roles-for-amazon-ec2.html), [SNS email](https://docs.aws.amazon.com/sns/latest/dg/sns-email-notifications.html).

Sample photos from Unsplash [resort](https://images.unsplash.com/photo-1571896349842-33c89424de2d), [1](https://images.unsplash.com/photo-1611892440504-42a792e24d32), [2](https://images.unsplash.com/photo-1566665797739-1674de7a421a), [3](https://images.unsplash.com/photo-1582719478250-c89cae4dc85b), [4](https://images.unsplash.com/photo-1560448204-e02f11c3d0e2), [5](https://images.unsplash.com/photo-1590490360182-c33d57733427), [6](https://images.unsplash.com/photo-1618773928121-c32242e63f39).

## Project objective alignment (updated)

| Brief objective | Implemented evidence |
|---|---|
| Recall architecture | Single-file Flask backend, Jinja HTML, AWS architecture and table key diagrams above |
| Understand AWS | EC2 host, scoped runtime IAM profile, DynamoDB transactional reservations and SNS staff alerts |
| Apply Boto3 and APIs | GetItem, Query with pagination, conditional TransactWriteItems, SNS Publish; actual routes with validation, SQLite demo parity |
| Analyze workflow | Staff/admin-only GET /api/occupancy, 30-second updates, reservation and occupancy counts, Server-Timing and DynamoDB metric guidance |
| Evaluate security and notifications | CSRF, role checks per request, password hashing, HTTPS cookies, IMDSv2 deployment, emulated AccessDenied and SNS failure handling |
| Create/deploy | Local runnable Flask and separately parameterized cloud infrastructure; actual EC2 launch requires an authorized sandbox |

The occupancy dashboard distinguishes rooms occupied right now from bookings and arrivals, and reports unavailable data instead of displaying false zeros.

### Optional EC2 infrastructure template

In the authorized lab, create the data stack as above and then, **only after checking permission and budget**, deploy `deploy/ec2.yaml` with the lab's known public subnet/VPC, approved Ubuntu AMI, SSH key pair, operator IPv4 /32, and the InstanceProfile output. This creates a dedicated host with encrypted disk, IMDSv2 and only ports 80/443 public; port 22 is restricted. It does not configure DNS or copy source code. Use the SSH and installer commands above to complete app installation and HTTPS. Neither the template nor the application contains AWS credentials. Local mode does not require or provision any AWS resource.
