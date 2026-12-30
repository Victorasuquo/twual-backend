# Twual production security checklist

- [x] Argon2id password hashing and short-lived access tokens.
- [x] TLS-aware Supabase/Postgres connection handling.
- [x] Private object-storage abstraction with bounded, validated keys.
- [x] Request IDs, security headers, generic production errors, and structured request logs.
- [x] Redis-backed rate limiting with production fail-closed behavior.
- [x] SSRF-safe source fetching boundary and source provenance.
- [x] Tenant checks on Source membership and analytics routes.
- [x] Signed Paystack webhook validation and idempotent payment events.
- [x] Flutterwave webhooks: constant-time `verif-hash` check, then every charge re-verified with Flutterwave's API and every cancellation confirmed before it changes billing state; idempotent events; one provider's event can never redeem the other's checkout or subscription.
- [x] Account export and personal-data redaction flow.
- [x] Malware scanner adapter connected for uploaded CVs and media; production requires the configured scanner.
- [x] Error tracking and Prometheus-compatible metrics adapters available; deployment wiring remains.
- [ ] Independent OWASP ASVS review completed.
- [ ] Nigeria data-protection/DPO review completed.
