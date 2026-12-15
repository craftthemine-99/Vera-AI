# Vera AI Challenge — submission

## Approach

`bot.py` implements the challenge composer and all five judge endpoints with Python's standard library. Its deterministic rules use the category digest and voice, merchant identity/performance/offers, trigger payload, and customer relationship when provided. It chooses one grounded message and a single CTA, or returns no message when an outbound would lack consent or reliable facts.

Customer reminders require matching opt-in scope. Medication reminders report only the recorded medicine/date and do not give dosing advice. First-touch actions include a pre-approved-template name and parameters. The service tracks context versions, deduplicates suppression keys, remembers conversation state, exits on canned auto-replies or STOP, and clears state at `/v1/teardown`.

## Tradeoffs

The composer is deterministic and needs no paid model, API key, network access, or third-party package. That keeps the 30-second deadline predictable and prevents merchant/customer payloads leaving the process. The tradeoff is less linguistic variety than an LLM. It also does not execute booking, enrollment, billing, profile-edit, or message-delivery actions; it drafts and asks for confirmation where the required action system is absent.

The supplied dataset generator marks many generated trigger payloads as placeholders and many generated customer records lack the relevant consent scope. Those cases are recorded as “No message sent” in `submission.jsonl` and are suppressed by the API.

## Run

Start the HTTP service on port 8080:

```bash
python bot.py
```

Set `PORT` or `HOST` to change the bind address. The service exposes `GET /v1/healthz`, `GET /v1/metadata`, and `POST /v1/context`, `/v1/tick`, `/v1/reply`, plus the optional `POST /v1/teardown`.

`submission.jsonl` contains the 30 deterministic test pairs selected by `dataset/generate_dataset.py`; each line includes its test ID and context IDs alongside the composed result.

## Deploy to Render

The root `render.yaml` configures a free Python web service. In Render, choose **New → Blueprint**, connect this repository, and deploy the Blueprint. After deployment, check `https://YOUR-SERVICE.onrender.com/v1/healthz` and submit the base URL. Free instances can sleep or restart, which clears in-memory context; upgrade to an always-on plan before a scheduled judge run if reliability matters.

## Most useful additional context

The biggest improvement would come from a trusted action layer: verified appointment availability and booking confirmation, enrollment/renewal links, Google Business Profile write permissions, and merchant-approved customer messaging. Those capabilities would let Vera complete the next step after a YES instead of drafting or requesting confirmation.
