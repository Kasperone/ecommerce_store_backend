# Email Verification Setup Guide

## Overview

Registration mail goes out through [Resend](https://resend.com). `app/core/email.py` sends it: `send_verification_email` after a new account is created, and `send_welcome_email` after a token verifies. The From line is `{brand} <{EMAIL_FROM}>`, where the brand name comes from store config, then `EMAIL_FROM_NAME`.

If `RESEND_API_KEY` is empty, `send_email` does not call Resend. It logs a skip and returns `{"id": "skipped-no-api-key"}`. Registration still succeeds. The account stays unverified. Nothing in that path marks a user verified.

## Prerequisites

1. Create an account at [resend.com](https://resend.com).
2. Create an API key on the [API Keys page](https://resend.com/api-keys).

## Configuration

### 1. Backend environment variables

Copy the email block from `.env.example` into `.env`:

```bash
RESEND_API_KEY=re_your_api_key_here
EMAIL_FROM=noreply@yourdomain.com
EMAIL_FROM_NAME="E-commerce Store"
FRONTEND_URL=http://localhost:3000
```

If a variable is omitted, `app/core/config.py` falls back to `EMAIL_FROM=noreply@ecommerce.com`, `EMAIL_FROM_NAME=E-commerce Store`, and `FRONTEND_URL=http://localhost:3000`. The sample file uses `noreply@yourdomain.com` so a real domain is what you put in `.env`.

### 2. Email domain setup

#### Option A: Use Resend Test Domain (Development)

For testing, you can use Resend's default sender:

```bash
EMAIL_FROM=onboarding@resend.dev
```

**Note**: Test domain has limits:

- Can only send to your verified email
- Limited daily quota
- For development only

An empty `RESEND_API_KEY` is not this option. Empty means no HTTP call at all.

#### Option B: Add Your Own Domain (Production)

1. Go to [Resend Domains](https://resend.com/domains)
2. Click "Add Domain"
3. Enter your domain (e.g., `yourdomain.com`)
4. Add the DNS records shown by Resend:
   - SPF record
   - DKIM records (2 records)
5. Wait for verification (usually a few minutes)
6. Update `.env`:
   ```bash
   EMAIL_FROM=noreply@yourdomain.com
   EMAIL_FROM_NAME="E-commerce Store"
   FRONTEND_URL=https://yourdomain.com
   ```

`EMAIL_FROM` has to be an address on a domain Resend has verified, or `onboarding@resend.dev`. The sender name in the inbox is the brand resolved at send time, not a hard-coded string in the template.

## Testing the flow

Commands assume the repo directories `ecommerce_store_backend` and `ecommerce_store_frontend`. The virtualenv is `.venv`.

### 1. Start the backend

```bash
cd ecommerce_store_backend
source .venv/bin/activate   # Linux/macOS
# .venv\Scripts\activate    # Windows
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

### 2. Start the frontend

```bash
cd ecommerce_store_frontend
npm run dev
```

The dev server is `http://localhost:3000`.

### 3. Register

1. Open `http://localhost:3000/sign-up` (Polish UI: `http://localhost:3000/pl/sign-up`). There is no `/signup` route.
2. Submit the personal or business form.
3. The form navigates to `/verify-email-sent?email=...`.
4. The API always answers `200` with `If the email is available, a verification link has been sent.` That same sentence is returned when the address is already registered. An existing account gets an "already registered" mail instead of a verification link.
5. With a real `RESEND_API_KEY`, the new account's mail links to `{FRONTEND_URL}/verify-email?token=...`. The token value is a UUID string (`uuid.uuid4()`). The link has no `/pl/` prefix; `FRONTEND_URL` is concatenated as-is.
6. Opening that link calls `POST /api/v1/auth/verify-email`. On success the page counts down and sends the browser to `/login` (locale-prefixed when the UI is Polish).
7. Login before verification returns `403` with `Email not verified. Please check your email for verification link.`

`/verify-email-sent` can request another mail. The button's 60-second pause is only in the page. The API limit is below.

### 4. Backend logs

Watch the backend process for send success, the skip line when `RESEND_API_KEY` is empty, and verification failures. A failed send is logged and does not fail registration; the user can request another link.

## Email templates

Both bodies are HTML built in `app/core/email.py`.

### 1. Verification email

- **Sent**: after `POST /api/v1/auth/register` creates a user, and again from resend when the address belongs to an unverified user. `register-business` follows the same pattern.
- **Contains**: `{FRONTEND_URL}/verify-email?token={token}`.
- **Expires**: 24 hours (`VerificationToken.get_expiration_time`).
- **Function**: `send_verification_email`.

### 2. Welcome email

- **Sent**: after a successful verify, once `is_verified` is set and the token row is deleted.
- **Contains**: a welcome message and a link back to `FRONTEND_URL`.
- **Function**: `send_welcome_email`.
- A send failure here is logged. The account is already verified.

## Troubleshooting

### Emails not sending

1. **API key**: `RESEND_API_KEY` must be non-empty or the backend skips the call.
2. **Sender**: `EMAIL_FROM` must be `onboarding@resend.dev` or an address on a domain Resend has verified.
3. **Logs**: a skipped send is info; a Resend error is a warning with the recipient.
4. **Resend dashboard**: [Logs](https://resend.com/logs) shows delivery only for calls that actually left the process.

### Token expired

Tokens expire 24 hours after `create_for_user` / `replace_for_user`. The user can request another from `/verify-email-sent`. Resend deletes that user's existing token rows and inserts one new row in the same transaction.

### Email in spam

- Check the spam folder.
- In production, use your own verified domain (improves deliverability).
- Configure SPF, DKIM, and DMARC records properly.

### Rate limits

- Resend's published free tier is 100 emails/day. Paid tiers are higher. See [Resend Pricing](https://resend.com/pricing).
- This app already limits `POST /api/v1/auth/resend-verification` to `3/hour`, keyed by email or IP (`get_email_or_ip_key`). `POST /api/v1/auth/register` is `5/hour` per IP.

## API endpoints

### POST `/api/v1/auth/register`

- Creates the user when the email is new, stores a verification token, and tries to send the verification email.
- Always returns the generic message above, including when the email is already taken.
- Limited to 5 requests per hour per IP.

### POST `/api/v1/auth/verify-email`

```json
{
  "token": "uuid-string-from-the-email-link"
}
```

- `400` when the token is missing or expired.
- On success: sets `users.is_verified`, deletes that token row, sends the welcome email, returns `Email verified successfully`.
- If the user is already verified, returns `Email already verified` and does not send another welcome email.

### POST `/api/v1/auth/resend-verification`

```json
{
  "email": "user@example.com"
}
```

- Always returns the same generic message as register, whether or not the email exists and whether or not it is already verified.
- Sends a new link only when the user exists and `is_verified` is false. That call replaces any previous token for the user.
- Limited to 3 requests per hour per email or IP.

### POST `/api/v1/auth/login`

Form-encoded OAuth2 password flow (`username` is the email).

- Unverified users who present the right password get `403`.
- Verified users get an access token. Login itself is limited to 5 requests per 15 minutes, per IP and per email.

## Database schema

`User` and `VerificationToken` both extend `BaseModel`. Primary keys are integers, not UUIDs. `users.is_verified` is a boolean, default false. `User.verification_tokens` is the relationship.

`verification_tokens` matches `app/models/verification_token.py` after migration `9fe7e45d1e55` (token widened from `varchar(36)` to `varchar(255)`; timestamps are not null and have no server default):

```sql
CREATE TABLE verification_tokens (
    id INTEGER PRIMARY KEY,
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    token VARCHAR(255) NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at TIMESTAMP NOT NULL
);
```

`token` is a unique indexed string. The value written by `VerificationToken.generate_token()` is `str(uuid.uuid4())`. The column type is `String(255)`, not a UUID type. `user_id` is an integer foreign key. `id` is indexed (`ix_verification_tokens_id`). `token` is unique (`ix_verification_tokens_token`).

## Security considerations

1. **Token expiration**: 24 hours, from `get_expiration_time`.
2. **One-time use**: a successful verify deletes that token row. A resend deletes every token for that user before inserting the new one.
3. **Transmission**: the token is only in the email link. Serve the frontend over HTTPS in production (`FRONTEND_URL`).
4. **Cleanup**: `is_valid` calls `CRUDVerificationToken.cleanup_expired` (`app/crud/verification_token.py`) when `POST /api/v1/auth/verify-email` presents an expired token. That deletes every verification token whose `expires_at` is already past, and leaves tokens that have not expired. There is no scheduled job.
5. **Rate limiting**: resend is already `@limiter.limit("3/hour", key_func=get_email_or_ip_key)`. Register is `5/hour`.
6. **Email privacy**: register and resend share one generic `200` body, so neither endpoint tells you whether the address exists.

## Production checklist

- [ ] Add your own domain to Resend
- [ ] Configure DNS records (SPF, DKIM, DMARC)
- [ ] Set `EMAIL_FROM` to an address on that domain (see `.env.example`)
- [ ] Set `FRONTEND_URL` to the production origin
- [ ] Set `RESEND_API_KEY` to a real key (empty skips every send)
- [ ] Watch delivery in the Resend dashboard
- [ ] Leave the resend limiter at 3/hour; it is already on the route
- [ ] Confirm the verification link host matches `FRONTEND_URL`
- [ ] Send a test message to the providers you care about

## Additional resources

- [Resend Documentation](https://resend.com/docs)
- [Resend API Reference](https://resend.com/docs/api-reference)
- [Email Best Practices](https://resend.com/docs/knowledge-base/email-best-practices)
- [SPF, DKIM, DMARC Guide](https://resend.com/docs/knowledge-base/authentication)
