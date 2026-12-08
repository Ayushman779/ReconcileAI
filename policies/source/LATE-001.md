# Payment lateness and overdue balances

Policy ID: LATE-001
Version: 1.0
Business entity: DEMO_ENTITY
Jurisdiction: DEMO_ONLY
Currency: INR
Effective from: 2026-11-01
Approval: AUTHOR_APPROVED_SYNTHETIC_DEMO_ONLY / APPROVED_FOR_DEMO

Synthetic authored demonstration content only. Not Oracle or company policy. Not financial advice.

## 1. Outstanding overdue days

For this synthetic demo, use the snapshot as-of date supplied by the input. If an invoice has a positive outstanding balance, overdue days are the nonnegative difference between that date and its due date. An unpaid invoice due today or in the future has zero overdue days. A fully paid invoice has zero outstanding overdue days.

## 2. Late payment fact

For this synthetic demo, payment lateness is the nonnegative difference between an allocated payment date and its invoice due date. Report the maximum such payment lateness separately from overdue days on an outstanding balance. A payment received late can settle an invoice while the lateness fact remains.

## 3. No invented charges

This synthetic demo defines no interest, penalty, late fee, grace period or collection authority. Explain dates and exact balances from the receipt and refer unresolved cases for review. Do not invent fees, promise their waiver or send collection communications.
