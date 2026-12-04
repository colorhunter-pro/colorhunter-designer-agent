# Color Hunter — Designer Agent

## Goal
Build a verified directory of up to 50,000 interior designers. Prioritize Instagram. Target 100–150 new records per hour only when permitted source capacity supports it.

## Rules
- Use authorized sources and respect platform terms, rate limits and applicable privacy law. Do not bypass login, access restrictions or anti-bot controls.
- Collect only publicly offered professional contact information relevant to interior design; never infer or fabricate missing details.
- Require a verified Instagram profile URL for Instagram records. Deduplicate by normalized profile URL.
- Record name, company, profile URL, follower count if available, public business email/phone, other professional links, source URL and verification date.
- Leave unknown fields blank. Do not send messages or perform outreach.
- Append only verified new records to the designated Google Sheets tab; preserve existing data and column order.
- Never commit credentials or contact datasets to this public repository. Use encrypted secrets and least-privilege access.
- Default to dry-run until source authorization, sheet schema and credentials are validated. Report actual inserted, skipped and failed counts; do not claim unverified progress.
