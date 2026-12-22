# Blissful Abodes – execution and brief verification

## Verified locally
- Python 3.12.16; .venv installed Flask 3.1.3, Boto3 1.45.6, Gunicorn 27.0.1, test packages Moto and Playwright. pip check: no broken requirements.
- Flask launched on http://127.0.0.1:5000 in the development workspace. Homepage, login, stylesheet and JavaScript each returned HTTP 200. Room availability API returned six sample room types.
- Integration suite passed in persistent SQLite local mode and in **Moto-emulated** DynamoDB/SNS mode. Tested CSRF, authentication, role authorization, CRUD, double-booking conflicts, concurrent reservations, cancellation, check-in/out, occupancy and simulated SNS permission/storage errors.
- Browser workflow passed at 1366, 768 and 375 px. Tested registration, booking, restarting the Flask process with records preserved, cancellation, staff check-in/check-out, live occupancy cards, room creation/edit/delete, role change and no page errors.
- CloudFormation YAML parsed successfully; static assertions confirmed restricted EC2 trust, required IMDSv2 and encrypted root volume. This is not live AWS validation.

## Requirements met in source
Single `app.py`, HTML templates, CSS/JS/images, local demo data, requirements and README; both DynamoDB and SNS use boto3 default credentials, no secrets embedded. Conditional DynamoDB writes protect reservation consistency. Staff and admin can review current occupancy; automatic UI refresh pauses when the tab is hidden.

## Remaining live AWS work
The AWS connection requested reauthentication when tested. No cloud resources were created, no EC2 instance launched, no real SNS emails or SMS were sent and no AWS charges were incurred by this task. Deploy the two templates in the approved Troven Labs sandbox after reconnection and budget verification, attach the runtime profile, install the source on EC2, configure a controlled HTTPS domain and authorized staff SNS subscriptions, and verify real IAM denial and message delivery. The local demo remains usable independently.
