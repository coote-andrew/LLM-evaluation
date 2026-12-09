# Cicada: Digital Innovation Support Guide

**Audience:** Digital Innovation (DI) helpdesk and IT staff  
**Service level:** Research tool — non-critical, support during business hours  
**Last reviewed:** October 2026

## 1. What Cicada is

Cicada (Clinical Informatics Centre AI-Driven Analysis) is a web-based research tool used by the Clinical Informatics Centre to test and compare large language model (LLM) or agent responses against prepared clinical test data.

It helps researchers answer questions such as:

- Does a prompt produce the expected result?
- Which approved model performs best for a defined task?
- How accurate are the results against a labelled reference dataset?

It is **not an operational clinical system**. It does not provide patient care functions, make production decisions, or feed results into another clinical system.

## 2. Service scope and impact

| Area | Support expectation |
| --- | --- |
| Criticality | Non-critical research service |
| Support hours | Business hours only |
| Effect of an outage | Researchers cannot upload data, run evaluations, or view results until service is restored |
| Clinical / operational impact | No direct clinical or operational impact is expected |
| Related services | A Cicada issue does not, by itself, indicate an issue with other CIC applications or systems |
| Hosting | Its own Cicada server, which also hosts other CIC applications; as at October 2026, no other CIC application on that server is productionised |

Treat reports as a standard in-hours application-support issue. Escalate sooner only if there is a potential privacy, security, or inappropriate-data-access concern.

## 3. How it works at a high level

Researchers manually upload a prepared CSV or Excel spreadsheet, create a prompt and model configuration, then start an evaluation run. Cicada sends the prompt and test inputs to the selected LLM or agent service and records the response and scoring results.

```text
Researcher browser
       |
       v
Cicada web application -----> PostgreSQL database
       |
       v
Background worker -----> Approved LLM / agent endpoint
```

The web application, background worker, and Redis message service are separate components. A user may be able to open the site while an evaluation run cannot start if the background worker or Redis is unavailable.

### Data handling and integrations

- Data is imported **manually by an authorised user** through the Cicada web interface.
- There are **no automated imports** and no connections to the data warehouse, EMR, or other enterprise data sources.
- Uploaded datasets are stored with the research project and versioned so prior uploads remain available.
- Cicada can make outbound calls to configured LLM or agent endpoints when a user starts a run.
- Model API credentials are stored encrypted by the application.

## 4. Access and authentication

### Who can sign in

Users sign in with RMH single sign-on (Microsoft Entra ID) using the **Cicada Entra Enterprise Application assignment / approved SSO group**.

The specific group display name is managed in Entra configuration and is not hard-coded in the application. If a user needs access:

1. Confirm they have a legitimate research need.
2. Request that the appropriate Entra administrator add them to the group or assign them to the Cicada Enterprise Application.
3. If they can sign in but cannot see a project, ask the project owner to share the project with them. SSO access alone does not provide access to every Cicada project.

Some local administrator accounts may exist for break-glass administration. These are not the normal access path and should not be issued as a workaround for a routine SSO-access request.

### Access levels after sign-in

Project access is controlled within Cicada:

| Access level | What it allows |
| --- | --- |
| Project owner | Manage the project, its data, and sharing |
| Shared editor | Work with a project that its owner has shared |
| Shared viewer | View a shared project without editing it |
| Staff administrator | Administrative access across the application |

## 5. First-line triage

Capture the user's name, the time of the issue, the page or action involved, a screenshot or exact error message, and whether the issue affects one person or multiple people. Do not ask users to send passwords, access tokens, API keys, or clinical data in a ticket.

### A. User cannot sign in

1. Confirm whether the user is using the RMH SSO option.
2. Check whether the user has been assigned to the Cicada Enterprise Application / approved SSO group.
3. If they can sign in but see no projects, treat this as a project-sharing request, not an SSO failure.
4. If several authorised users cannot sign in, record the time and error message and escalate.

Common causes include a missing Entra assignment, an SSO configuration issue, or a temporary application outage.

### B. Website does not load or returns an error

1. Determine whether the issue affects everyone or one user.
2. Record the URL, error text, and time.
3. Check the application web-service health using the normal server/platform monitoring process, if DI has access.
4. Escalate with the details below if the issue persists.

### C. Test run is pending, stuck, or fails

The site may remain available even when runs cannot execute. Check the run detail page for an error message.

Likely causes include:

- the background worker or Redis service is unavailable;
- the selected LLM endpoint is unavailable, slow, rate-limited, or has invalid credentials;
- the user no longer has access to the selected project or model;
- a project containing PHI was run against a model that has not been approved for PHI;
- an uploaded attachment is missing or invalid.

Do not retry repeatedly if an LLM provider is reporting errors or rate limiting. Capture the run ID, model name, time, and displayed error, then escalate.

### D. Dataset upload fails

Confirm that the user is uploading CSV or Excel data and that it contains at least one `input_` column. Expected answers for scoring use `output_` columns. For example:

```text
input_clinical_note,output_expected_code
```

If the upload includes `file_` columns, the user must also provide the matching attachment ZIP bundle. Reject or escalate malformed files rather than altering source data in the helpdesk process.

## 6. What a failure means

| Failure | Meaning | Expected response |
| --- | --- | --- |
| Web application unavailable | Users cannot access Cicada | In-hours restore and escalate |
| SSO failure | Eligible users may be unable to log in | Check assignment/group; escalate if widespread or configuration-related |
| Background worker / Redis failure | Users can browse Cicada, but new runs may not execute | In-hours restore and escalate |
| Database failure | Data, login, and run functions may fail | In-hours restore and escalate |
| LLM or agent endpoint failure | Affected evaluations cannot call that external endpoint; Cicada itself may still be available | Escalate with provider/model and run details |
| Upload failure | A dataset cannot be added or updated | Check file conventions, then escalate if valid input still fails |

These failures do **not** indicate that clinical systems, the data warehouse, or other CIC applications are affected. Investigate them as a Cicada-specific issue unless independent evidence suggests otherwise.

## 7. Escalation

### Standard application or access escalation

Escalate in business hours to:

**Andrew Coote**  
Andrew.Coote@mh.org.au  
0409 513 744

Include:

- affected user(s);
- time and timezone;
- URL/page and action attempted;
- screenshot or exact error message;
- run ID and selected model, if the issue is with an evaluation;
- whether it affects one person or multiple users;
- any relevant platform health information.

### Escalate urgently through normal security/privacy channels as well

Use the organisation's normal security or privacy incident process if there is evidence of:

- unauthorised access to a project or uploaded data;
- accidental exposure of API keys, passwords, tokens, or other secrets;
- data being sent to an unapproved external model endpoint;
- a suspected PHI handling or data-disclosure incident.

Then advise Andrew Coote with the incident reference. Do not include sensitive content in the notification.

## 8. Technical reference for DI

| Component | Purpose |
| --- | --- |
| Django / Gunicorn web service | Serves the Cicada interface and login |
| PostgreSQL | Stores users, project data, runs, and results |
| Celery worker | Runs LLM and evaluation jobs in the background |
| Redis | Queues work from the web service to the background worker |
| Persistent storage | Retains uploaded spreadsheets and permitted attachments |
| Microsoft Entra ID | Provides SSO authentication |

Deployment configuration, secrets, and service logs are required for detailed investigation. Do not change encryption keys, SSO settings, LLM credentials, or database configuration as part of first-line support; these changes can make stored credentials unreadable or interrupt access.

## 9. Useful terminology

| Term | Meaning |
| --- | --- |
| Project | A researcher-owned collection of test data and evaluations |
| Dataset version | One manually uploaded version of a CSV or Excel dataset |
| Prompt | Instructions sent to an LLM together with test inputs |
| Model configuration | The approved model endpoint and its connection settings |
| Test run | An asynchronous job that sends each dataset row to a model |
| Evaluation | Scoring applied to the results of a test run |
