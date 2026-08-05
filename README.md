# WhatsApp GPS Support Bot

A FastAPI-based WhatsApp bot for handling fleet/GPS support interactions. It can:

- receive WhatsApp webhook events from Meta
- guide users through vehicle status flows
- trigger service booking flows for technician visits
- collect driver phone numbers and booking details
- process bulk multi-vehicle updates using an LLM-based extraction flow

## Features

- WhatsApp webhook verification and message handling
- Interactive button and list reply flows for service booking
- Vehicle status options such as Workshop, Battery Removed, Accident, and Parked
- Direct service flow for vehicles that are available for service
- Prefilled ticket parsing from pasted ticket-like text
- Bulk vehicle update processing via LLM-based extraction

## Project Structure

- `main.py` – FastAPI app, webhook routes, and conversation flow logic
- `bulk_processor.py` – bulk WhatsApp reply parsing and processing
- `schemas.py` – Pydantic models for structured extraction
- `ui_templates.py` – reusable WhatsApp interactive payload builders
- `requirements.txt` – Python dependencies
- `.env.example` – sample environment variables

## Tech Stack

- Python 3.10+
- FastAPI
- Uvicorn
- Requests
- Python dotenv
- LangChain + OpenAI-compatible model client (used in bulk processing)

## Setup

1. Create a virtual environment
   ```bash
   python -m venv venv
   .\venv\Scripts\activate
   ```

2. Install dependencies
   ```bash
   pip install -r requirements.txt
   ```

3. Create your environment file
   ```bash
   copy .env.example .env
   ```

4. Update the values in `.env`:
   ```env
   META_WA_TOKEN=your_whatsapp_business_bearer_token
   META_PHONE_NUMBER_ID=your_whatsapp_phone_number_id
   WEBHOOK_VERIFY_TOKEN=my_custom_secret_verify_token
   ```

> If you are using the bulk processing flow, make sure the required LLM-related environment variables are available as expected by the code in `bulk_processor.py`.

## Run the Server

From the project root:

```bash
uvicorn main:app --port 8000 --reload
```

Or:

```bash
python main.py
```

The app will start on `http://localhost:8000`.

## Webhook Configuration

Meta WhatsApp requires a webhook endpoint to receive incoming messages.

Typical callback URL:

```text
https://your-domain.com/webhook
```

The app exposes these endpoints:

- `GET /webhook` – webhook verification for Meta
- `POST /webhook` – incoming message handling

## How the Bot Works

1. A user sends a message through WhatsApp.
2. The FastAPI webhook receives the payload.
3. The app routes the interaction through the current session state.
4. The bot responds with interactive buttons or list menus for user selection.
5. For bulk updates, the text is processed through the LLM-based parser in `bulk_processor.py`.

## Example Flow

- User sends a vehicle number or service request
- Bot asks whether the vehicle is available for service
- User selects a city, date, and time slot
- Bot asks for the driver phone number
- Final service ticket confirmation is sent

## Notes

- The current app uses in-memory session storage, so restarting the server will reset active sessions.
- Approved cities are defined in `main.py` and `bulk_processor.py`.
- The service booking flow is currently demo-style and uses placeholder ticket IDs.

## Curl command to run for one vehicle
curl --location 'http://localhost:8000/webhook' \
--header 'Content-Type: application/json' \
--data '{
    "entry": [
      {
        "changes": [
          {
            "value": {
              "messages": [
                {
                  "from": "918882374849",
                  "type": "text",
                  "text": {
                    "body": "START"
                  }
                }
              ]
            }
          }
        ]
      }
    ]
  }'



## Curl command to run for bulk vehicle
curl --location 'http://localhost:8000/webhook' \
--header 'Content-Type: application/json' \
--data '{
    "entry": [
      {
        "changes": [
          {
            "value": {
              "messages": [
                {
                  "from": "918882374849",
                  "type": "text",
                  "text": {
                    "body": "BULK_START"
                  }
                }
              ]
            }
          }
        ]
      }
    ]
  }'

  