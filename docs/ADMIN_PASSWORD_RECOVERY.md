# Platform administrator password recovery

1. Open a recovery case and identify the target VentureOS account. Record a case reference and the target user ID.
2. Confirm the request through two independent, previously trusted channels. Use a registered phone number, a verified business contact, or in-person verification against an existing record. Initiate contact using details already on file. Stop if you cannot verify both channels or the details conflict.
3. Sign in to a tenantless platform-admin session. Submit `POST /api/admin/users/{id}/reset-link` with the case reference and the two channel identifiers. Valid identifiers are `registered_phone`, `verified_business_contact`, and `in_person`. The API checks the administrator's current role and records their attestation and the target in the same transaction that issues the link.
4. Share the returned one-time token only with the verified account holder through the confirmed recovery channel. The token expires after 24 hours. Keep the token, passwords, and personal verification evidence out of the case reference and audit notes.
5. Have the account holder submit the token and their new password through the recovery form or `POST /api/auth/links/consume` with `kind: reset`. A successful reset closes the link, revokes existing sessions and other reset links, and requires the account holder to sign in again.

The administrator performs the identity checks outside the application. The API validates and records the attestation.
