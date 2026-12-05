# **DischargeLoop – Prototype Requirements**

## **1. User roles**

| Role               | Access and responsibilities                                                                    |
| ------------------ | ---------------------------------------------------------------------------------------------- |
| **Hospital Admin** | Complete system access, manage doctors, nurses, patients, appointments, care plans and reports |
| **Doctor**         | Manage assigned patients, discharge summaries, care plans and appointments                     |
| **Nurse**          | Monitor patient follow-ups, handle escalations, update patient status and manage missed tasks  |

## **2. Technology stack**

| Layer                 | Technology                                                              |
| --------------------- | ----------------------------------------------------------------------- |
| Frontend              | jinja template engine with intuitive ui libraires like tailwind and other                                           |
| Backend               | Python Flask                                                            |
| Database              | MySQL                                                                   |
| AI / LLM              | AWS Bedrock – Claude                                                    |
| PDF text extraction   | PyMuPDF                                                                 |
| Scanned PDF OCR       | Tesseract OCR                                                           |
| Voice calling         | HeyKoala – browser-based voice integration (subject to SDK/API support) |
| Background scheduling | APScheduler                                                             |
| File storage          | Hostinger storage                                                       |
| API communication     | REST APIs                                                               |
| Deployment            | Hostinger (frontend/backend deployment as supported)   
for orchestration use langraph and langchain and mcp where it required
use redis and jobqueues efficiently where it required without any bugs                 |

## **3. Other services**

- **AWS Bedrock:** Extract discharge instructions, generate care plans and create AI conversation scripts.
- **HeyKoala:** AI voice conversations, call execution and conversation handling.
- **Hostinger:** Store discharge summaries, uploaded PDFs and supporting documents.
- **MySQL:** Store patients, appointments, care plans, call records and follow-up history.
- **APScheduler:** Schedule automated calls, reminders, retries and follow-up tasks.
- **PyMuPDF + Tesseract:** Read normal and scanned discharge summary PDFs.

## **4. Features**

### **A. Patient Management**

- Patient registration and profiles.
- Patient and caregiver contact details.
- Doctor and nurse assignment.
- Patient discharge records.
- Patient follow-up history.

### **B. Discharge Summary Management**

- Create discharge summaries using a form.
- Upload existing discharge summary PDFs.
- Extract information using AWS Bedrock Claude.
- Extract medications, lab tests, dressing schedules and follow-up instructions.
- Generate structured care plans.
- Allow doctors and nurses to review and approve AI-generated tasks.

### **C. HeyKoala – Voice Calling**

Core feature

- English outbound calls only.
- Automated scheduled calls.
- Patient and caregiver calling.
- AI-generated conversation scripts.
- Appointment reminders.
- Lab test reminders.
- Dressing reminders.
- Patient response collection.
- Call transcripts and history.
- Automatic retries for unanswered calls.

### **D. Smart Call Scheduling**

- Automatically schedules calls based on upcoming care-plan tasks.
- Determines appropriate reminder dates and times.
- Schedules calls for appointments, laboratory tests and dressing tasks.
- Avoids unnecessary duplicate reminders.
- Tracks scheduled, completed and failed calls.

### **E. Appointment Booking**

- Doctor appointments.
- Lab test appointments.
- Dressing appointments.
- Home sample collection.
- Available slot checking.
- Book, reschedule and cancel appointments.
- Voice-based appointment booking.
- Booking confirmation.

### **F. Call Outcome Detection**

Automatically identifies whether the patient:

- Confirmed the appointment.
- Rejected the appointment.
- Missed or did not answer the call.
- Requested help.
- Requested a different appointment time.
- Needs human assistance.

### **G. Automatic Rescheduling**

- Detects when a patient cannot attend an appointment.
- Offers another available appointment slot.
- Allows patients to select a new slot through voice.
- Updates the appointment automatically.
- Sends booking confirmation.

### **H. Failed Call Management**

- Automatically retries unanswered calls.
- Configurable retry limits and intervals.
- Tracks unsuccessful attempts.
- Flags repeated call failures.
- Alerts nurses when patients cannot be reached.

### **I. Nurse Escalation Summary**

- Identifies patients requiring human attention.
- Generates short AI summaries of patient concerns.
- Highlights missed appointments and repeated failed calls.
- Highlights requests for help.
- Displays pending nurse actions.
- Allows nurses to assign, update and resolve escalations.

### **J. Patient Care Timeline**

Displays patient activities in chronological order:

- Completed follow-up tasks.
- Upcoming follow-up tasks.
- Missed follow-up tasks.
- Scheduled calls.
- Completed calls.
- Appointment bookings.
- Rescheduled appointments.
- Nurse escalations.

### **K. Nurse Dashboard**

- View assigned patients.
- Monitor care-plan progress.
- View missed tasks.
- View failed calls.
- Review patient call transcripts.
- Review AI-generated escalation summaries.
- Update patient follow-up status.
- Resolve patient concerns.

### **L. TPA Document Tracking**

- Upload required TPA documents.
- Track pending documents.
- Track submitted documents.
- Track completed documents.
- View document status.

## **5. Core workflow**

1. Doctor uploads or creates a discharge summary.
2. Claude extracts follow-up tasks and generates a care plan.
3. Doctor or nurse reviews and approves the care plan.
4. System automatically schedules HeyKoala voice calls based on upcoming tasks.
5. Patient or caregiver receives an English outbound AI call.
6. Patient confirms, rejects, requests help or reschedules through voice.
7. System detects the call outcome and updates the appointment or care task.
8. Failed calls are retried automatically; repeated failures are escalated.
9. Nurses review escalation summaries and the patient care timeline.

**Important integration note:** This specification assumes HeyKoala can support the required outbound calling and browser-based integration. The previously shared `/call` endpoint requires `from_number` and `sip_trunk_id`; browser-only calling must be verified separately. No Twilio integration is included.