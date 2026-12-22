# Blissful Abodes Hotel Booking System — full source

## Hosted-Vercel
The exact deployed application source for https://blissful-abodes-goa.vercel.app/ with secure OTP and password reset, room bookings, role management and live staff occupancy. Deployment files match the production source checksums. Vercel Blob and SMTP configuration are supplied securely through environment variables; secret values are not included.

## AWS-EC2
Course-required Flask and Boto3 build using Amazon DynamoDB, SNS, scoped IAM role and EC2 configuration. SQLite local mode works independently of AWS. AWS deployment templates and automated tests are included. Real AWS deployment requires an authorized sandbox connection; do not claim it is already deployed on AWS.

## Run
Open one of the two folders; follow its README. Both keep Flask app logic in app.py. Use .venv and install requirements.txt. Run python app.py. The usual local URL is http://127.0.0.1:5000. Do not expose the local demo on the public internet.

The archive excludes actual user data, booking databases, session keys, credentials, environment secret files, dependency folders, and account-specific invitation values. No operational passwords are required to run the local demo.
