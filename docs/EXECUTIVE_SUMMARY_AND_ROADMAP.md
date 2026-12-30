# LeapFar — Executive Summary & 10-Initiative Native Sales-Floor Roadmap

**Audience:** Vice President, Product Leadership, and SuperLeap / Dora Engineering Teams  
**Purpose:** Translate validated, first-hand calling-floor bottlenecks into **10 native platform initiatives** deliverable by a Tech / Forward Deployed Engineer (FDE) working directly with the **SuperLeap API** or the **Dora** engineering team.

---

## Executive Framing: Why Build Natively Instead of Patching from Outside?

Every workflow inside LeapFar started as a real bottleneck observed across hundreds of live learner counseling calls. Building a local Chrome Extension + proof-of-concept engine proved two things immediately:

1. **The ROI is real and immediate:** Removing repetitive clicks, cross-tab searching, and manual follow-up tracking reclaims **72–95 minutes per BDA per day** (roughly **3–4 full-time reps' worth of extra counseling capacity per 20-rep team**).
2. **External workarounds hit a ceiling:** Browser automation and external notification bots are fragile workarounds for missing native features. With direct **SuperLeap API** access or inside the **Dora** codebase, every one of these capabilities becomes faster, 100% compliant, zero-maintenance, and instantly available to the entire organization.

---

## The 10 Native Floor-Efficiency Initiatives

### 1. Automated WhatsApp Outreach & Google Meet Scheduling from CRM Dispositions
- **Floor Problem:** After every qualified call or unanswered dial, BDAs manually copy the learner's phone number into WhatsApp, paste a brochure template, open Google Calendar, create a Meet link, and paste it back into the CRM—adding 60–90 seconds of pure admin lag per lead.
- **Native Solution:** Trigger approved WhatsApp Business API templates (brochure, syllabus, fee breakdown, missed-call ping) and auto-generate Google Calendar + Google Meet invites directly from SuperLeap's Disposition Submit event (`Qualified`, `WhatsApp Follow up`, `Demo/VC Booked`).
- **Expected Impact:** Instant learner touchpoints within seconds of hanging up, higher VC show-up rates via automated calendar invites, and **15–20 minutes saved per rep per day**.

### 2. Embedded Dora Lead Summary Overlay Inside SuperLeap
- **Floor Problem:** BDAs constantly toggle between `<CRM_BASE_URL>` and `<DORA_BASE_URL>` before every dial to check course activity, webinar watch time, prior support tickets, and enrollment status—losing focus and asking learners repetitive discovery questions.
- **Native Solution:** Render a lightweight, read-only **Dora Context Card** directly inside SuperLeap's Lead Detail sidebar via an authenticated internal API keyed on the shared lead ID / E.164 identifier.
- **Expected Impact:** Cuts pre-call prep from ~50 seconds to **2 seconds**, eliminates tab clutter, and creates noticeably warmer, higher-trust first 30 seconds on every call.

### 3. Customizable Priority-Based Notification Sounds in Dora
- **Floor Problem:** In Dora today, a low-priority informational alert sounds identical to a high-intent freshly assigned lead or an overdue VC callback. BDAs either suffer notification fatigue (ignoring alerts) or constantly break mid-call concentration to check their screen.
- **Native Solution:** Add user-configurable audio profiles inside Dora's notification preferences so reps can map distinct, subtle sound cues to priority tiers (e.g., *Fresh/Reactive Lead* vs. *VC Starting in 10m* vs. *Overdue Follow-Up* vs. *Silent Info*).
- **Expected Impact:** Faster speed-to-lead on urgent enquiries while keeping BDAs calm and focused during live counseling conversations.

### 4. Unified Daily Calendar (All Follow-Ups & Scheduled VCs in One Place)
- **Floor Problem:** Follow-up promises live in SuperLeap dates, VC demo slots live in Google Calendar, and overdue reminders live in Dora notifications. Reps lack a single time-blocked view of their day, causing accidental double-bookings and forgotten callbacks.
- **Native Solution:** Ship a single **My Day Calendar** view inside Dora/SuperLeap that aggregates all due follow-ups, scheduled VCs, and SLA deadlines onto one chronological timeline with 1-click dial, reschedule, and mark-complete controls.
- **Expected Impact:** Higher follow-up completion rate, fewer missed VCs, and dramatically lower cognitive load for every counselor.

### 5. AI Pain-Point Extraction & Data-Backed Strategy Formation
- **Floor Problem:** Valuable learner objections (EMI hesitation, weekend timing constraints, placement skepticism, skill-level anxiety) stay trapped in unstructured call recordings or free-text notes, so winning rebuttals never compound across the team.
- **Native Solution:** Run an internal, DPDP-compliant pipeline over consented call summaries and historical conversion outcomes (extending the Empirical Bayes cohort lift model prototyped in `lead_performance_analyzer.py`) to extract structured pain points and surface **data-backed pitch recommendations** per lead profile (*source × product × webinar duration × objection*).
- **Expected Impact:** Turns top-performer intuition into repeatable playbooks, accelerates new-hire ramp time, and lifts conversion rates on high-potential lead cohorts.

### 6. Universal "Reactive Treatment" for Every Lead
- **Floor Problem:** High-intent reactive leads convert strongly because reps apply a disciplined **3-step outreach sequence** (CRM Telecaller dial → Direct Phone follow-up → personalized WhatsApp message). Regular leads rarely receive that same rigor simply because reps run out of time under heavy manual CRM drag.
- **Native Solution:** Once initiatives #1–#4 remove 70+ minutes of daily admin work, embed a guided **3-Step Outreach Sequence** directly into the CRM queue so every eligible lead receives timely telecaller, direct-call, and WhatsApp coverage automatically.
- **Expected Impact:** Lifts overall connect rates and extracts significantly more revenue from existing marketing spend without increasing lead acquisition cost.

### 7. Pre-Sales & Post-Sales Video Sales Letters (VSLs)
- **Floor Problem:** Reps repeat the exact same 10-minute course overview dozens of times a day, and even after a strong call, prospects frequently drop off during the EMI / fee-payment stage due to lingering trust or career-outcome doubts.
- **Native Solution:** Integrate two standardized, CRM-triggered video assets into the automated WhatsApp workflow:
  1. **Pre-Sales VSL (5–10 min):** Crisp overview of curriculum, mentorship, and learning structure sent before or right after initial contact so live calls focus on consultative closing rather than monologue pitching.
  2. **Post-Sales / Pre-EMI Proof VSL:** Authentic alumni transitions, placement outcomes, and mentor walkthroughs triggered automatically when a lead enters `Qualified` / `Agreed to Enroll` / `Payment Pending`.
- **Expected Impact:** Higher learner trust at checkout, lower EMI-stage drop-offs, and shorter live call cycles.

### 8. Fair Server-Side Overnight Reactive Routing
- **Floor Problem:** Learner enquiries that arrive or reactivate outside business hours (`21:00–09:00`) create unhealthy morning rushes, uneven rep workload, and anxiety over who claims which enquiry first.
- **Native Solution:** Replace manual board-watching with **server-side overnight routing rules**: queue overnight reactivations cleanly, distribute them via transparent round-robin or performance-weighted fairness at shift start, and enforce clear platform-managed SLA escalation timers (e.g., 24h standard / 7d `Follow-up 1`) with an explicit CRM `"Taking Care"` lock state to prevent teammate call collisions.
- **Expected Impact:** Eliminates overnight monitoring stress, guarantees zero uncontacted learners, and builds complete trust in lead distribution fairness.

### 9. Campaign Creative Visibility Inside the Lead Record
- **Floor Problem:** A learner who clicked a *"Switch from Non-Tech to Data Science in 6 Months"* Instagram reel expects a completely different conversation than someone who attended a 2-hour live GenAI workshop—yet BDAs typically only see a generic source tag.
- **Native Solution:** Pass and render the **exact campaign creative metadata** (ad headline, thumbnail/video reference, landing page promise, and webinar attendance duration) directly in the Lead Header / Dora Summary Card.
- **Expected Impact:** Counselors open every call referencing the exact message that caught the learner's attention—dramatically reducing early hang-ups and boosting first-call qualification rates.

### 10. Specialized Team Playbooks & Collaborative Transparency
- **Floor Problem:** Asking every single BDA to simultaneously excel at cold dialing, ₹999 entry-program enrollment, deep technical syllabus Q&A, and high-ticket VC closing creates burnout and zero-sum competition over leads.
- **Native Solution:** Use transparent platform handoff workflows and shared attribution metrics inside SuperLeap/Dora to support **specialized floor pods**:
  - **Outreach & Qualification Specialists** (high-velocity dialing + discovery)
  - **Entry-Product Specialists** (focused ₹999 / starter-track enrollment)
  - **Technical Counseling & VC Closers** (deep-dive career mapping + EMI closing)
  with clean CRM handoff notes and shared credit visibility so teammates win together rather than competing over the same record.
- **Expected Impact:** Higher close rates per funnel stage, healthier sales culture, lower BDA attrition, and clearer coaching visibility for managers.

---

## Suggested 30–60–90 Day Native Execution Plan (Tech / FDE Role)

| Horizon | Focus | Concrete Native Deliverables |
| :--- | :--- | :--- |
| **Days 1–30 (Immediate Floor Relief)** | Eliminate top daily clicks & tab switches | **#2** Dora Summary Overlay inside SuperLeap, **#3** Priority Notification Sounds in Dora, **#9** Campaign Creative Visibility in lead header. |
| **Days 31–60 (Conversion Velocity)** | Automate outreach & follow-up discipline | **#1** Native WhatsApp + Google Meet triggers on disposition, **#4** Unified Daily Calendar, **#7** Automated Pre-Sales & Post-Sales VSL triggers, **#8** Fair Server-Side Overnight Routing. |
| **Days 61–90 (Compounding Intelligence)** | Scale data-backed selling org-wide | **#5** AI Pain-Point Extraction & Cohort Pitch Engine, **#6** Universal 3-Step Outreach Sequences, **#10** Specialized Pod Handoff & Attribution Dashboards. |
