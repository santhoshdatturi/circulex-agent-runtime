# Reserve Bank of India (RBI)
## Master Direction — Know Your Customer (KYC) & AML Cash Transaction Reporting (Amendment), 2026

**Circular Reference:** `RBI/2026-27/114/DOR.AML.REC.42`
**Effective Date:** `2026-10-01`
**Applicability:** All Scheduled Commercial Banks, Payment Banks, and Regulated Financial Entities

---

### 1. Background & Scope
In alignment with updated Financial Intelligence Unit – India (FIU-IND) monitoring standards, regulated entities are directed to tighten cash transaction reporting thresholds, high-risk KYC refresh intervals, and structuring detection windows across core transaction-monitoring and regulatory-reporting systems.

### 2. Regulatory Clauses

#### Clause 3.1: Single & Cumulative Cash Transaction Reporting Thresholds (`AML-CTR-01`)
All regulated entities shall:
1. Lower the single-transaction cash reporting threshold from **INR 100,000** to **INR 50,000**.
2. Lower the calendar-month cumulative Cash Transaction Report (CTR) aggregation threshold from **INR 1,000,000** to **INR 500,000**.

#### Clause 3.2: Mandatory CTR Submission Payload Fields (`AML-CTR-02`)
Every outbound CTR payload generated for regulatory submission must include:
- `"threshold_currency": "INR"`
- `"reporting_channel": "FIU-IND"`
alongside existing `"amount"` and `"reporting_required"` fields.

#### Clause 3.3: High-Risk Customer Periodic KYC Refresh (`KYC-101`)
For customers classified under the `high` risk tier:
- Reduce the periodic KYC refresh interval from **24 months** to **12 months**.
- Reduce the post-due KYC grace period from **30 days** to **15 days**.

#### Clause 3.4: Structuring / Smurfing Lookback Window (`AML-STR-03`)
Transaction monitoring engines must evaluate split-cash structuring patterns over a **24-hour** rolling window (reduced from **48 hours**).
