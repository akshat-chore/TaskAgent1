# main.py - Gmail → Notion Task Agent using Gemini API
import os
import json
import time
import base64
import asyncio
import re
from typing import Optional
os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"


from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, PlainTextResponse

from google_auth_oauthlib.flow import Flow
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

from notion_client import Client as NotionClient
import requests
from dotenv import load_dotenv

load_dotenv()

# CONFIG
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "text-bison-001")
NOTION_TOKEN = os.getenv("NOTION_TOKEN")
NOTION_DB = os.getenv("NOTION_DATABASE_ID")
CLIENT_SECRETS_FILE = os.getenv("CLIENT_SECRETS_FILE", "client_secrets.json")
TOKEN_FILE = os.getenv("TOKEN_FILE", "token.json")
REDIRECT_URI = os.getenv("REDIRECT_URI", "http://localhost:8000/oauth2callback")
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "30"))
SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]

notion = NotionClient(auth=NOTION_TOKEN)

app = FastAPI(title="Gmail→Notion Task Agent (Gemini)")

# ---------- Gmail OAuth routes ----------
@app.get("/authorize")
def authorize():
    flow = Flow.from_client_secrets_file(
        CLIENT_SECRETS_FILE,
        scopes=SCOPES,
        redirect_uri=REDIRECT_URI
    )
    auth_url, _ = flow.authorization_url(
        access_type='offline',
        include_granted_scopes='true',
        prompt='consent'
    )
    return RedirectResponse(auth_url)

@app.get("/oauth2callback")
def oauth2callback(request: Request):
    flow = Flow.from_client_secrets_file(
        CLIENT_SECRETS_FILE,
        scopes=SCOPES,
        redirect_uri=REDIRECT_URI
    )
    flow.fetch_token(authorization_response=str(request.url))
    creds = flow.credentials
    with open(TOKEN_FILE, "w") as f:
        f.write(creds.to_json())
    return PlainTextResponse("Authorized. Close this tab; polling will start automatically.")

# ---------- Helpers ----------
def load_credentials() -> Optional[Credentials]:
    if os.path.exists(TOKEN_FILE):
        return Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    return None

def get_service(creds: Credentials):
    return build("gmail", "v1", credentials=creds)

def decode_part(data_b64: str) -> str:
    return base64.urlsafe_b64decode(data_b64.encode("ASCII")).decode("utf-8", errors="replace")

def extract_text_from_payload(payload) -> str:
    if "parts" in payload:
        for part in payload["parts"]:
            if part.get("mimeType") == "text/plain" and part.get("body", {}).get("data"):
                return decode_part(part["body"]["data"])
        # fallback to html
        for part in payload["parts"]:
            if "html" in part.get("mimeType","") and part.get("body", {}).get("data"):
                html = decode_part(part["body"]["data"])
                return re.sub("<[^>]+>", "", html)
    else:
        body = payload.get("body", {})
        data = body.get("data")
        if data:
            return decode_part(data)
    return ""

def get_header(payload, key):
    for h in payload.get("headers", []):
        if h.get("name","").lower() == key.lower():
            return h.get("value")
    return ""

# ---------- Gemini LLM task extractor ----------
def extract_task_via_gemini(subject: str, body: str, sender: str):
    """
    Calls Gemini API to extract task from email.
    Returns dict: title, description, deadline, priority
    """
    prompt = (
        "Extract a single actionable task from this email. "
        "Output JSON only with keys: title (string or null), description (string or null), "
        "deadline (ISO date YYYY-MM-DD or null), priority (low/medium/high or null).\n\n"
        f"EMAIL SUBJECT:\n{subject}\n\nEMAIL BODY:\n{body}\n\nSENDER:\n{sender}\n\n"
        "If the email contains no actionable task, set all values to null."
    )

    headers = {
        "Authorization": f"Bearer {GEMINI_API_KEY}",
        "Content-Type": "application/json"
    }
    data = {
        "model": GEMINI_MODEL,
        "prompt": prompt,
        "temperature": 0
    }
    resp = requests.post("https://api.gemini.com/v1/generate", headers=headers, json=data)
    if resp.status_code != 200:
        return {"title": None, "description": None, "deadline": None, "priority": None}

    text = resp.json().get("text", "")
    try:
        m = re.search(r"(\{[\s\S]*\})", text)
        json_text = m.group(1) if m else text
        payload = json.loads(json_text)
        return payload
    except Exception:
        return {"title": None, "description": None, "deadline": None, "priority": None}

# ---------- Notion writer ----------
def create_notion_task(task_json: dict):
    if not task_json.get("title"):
        return None
    properties = {
        "Name": {"title": [{"text": {"content": task_json["title"]}}]},
    }
    if task_json.get("deadline"):
        properties["Deadline"] = {"date": {"start": task_json["deadline"]}}
    if task_json.get("priority"):
        properties["Priority"] = {"select": {"name": task_json["priority"].capitalize()}}
    if task_json.get("description"):
        properties["Description"] = {"rich_text":[{"text":{"content": task_json["description"]}}]}
    page = notion.pages.create(parent={"database_id": NOTION_DB}, properties=properties)
    return page

# ---------- Main Gmail poller ----------
async def poll_inbox_loop():
    print("Poller started")
    while True:
        creds = load_credentials()
        if not creds:
            print("No Gmail credentials. Visit /authorize")
            await asyncio.sleep(5)
            continue
        service = get_service(creds)

        # ensure label exists
        labels = service.users().labels().list(userId="me").execute().get("labels", [])
        label_map = {l["name"]: l["id"] for l in labels}
        processed_label = "TaskCreated"
        label_id = label_map.get(processed_label)
        if not label_id:
            lab = {"name": processed_label, "labelListVisibility": "labelShow", "messageListVisibility": "show"}
            label_id = service.users().labels().create(userId="me", body=lab).execute()["id"]

        # list unread messages not labeled TaskCreated
        res = service.users().messages().list(userId="me", q="is:unread -label:TaskCreated").execute()
        messages = res.get("messages", [])
        if messages:
            print(f"Found {len(messages)} unread msg(s)")
        for m in messages:
            try:
                msg = service.users().messages().get(userId="me", id=m["id"], format="full").execute()
                payload = msg.get("payload", {})
                subject = get_header(payload, "Subject")
                sender = get_header(payload, "From")
                text = extract_text_from_payload(payload)
                task = extract_task_via_gemini(subject, text, sender)
                if task.get("title"):
                    create_notion_task(task)
                # mark processed
                service.users().messages().modify(
                    userId="me",
                    id=m["id"],
                    body={"addLabelIds":[label_id], "removeLabelIds":["UNREAD"]}
                ).execute()
            except Exception as e:
                print("Error processing message:", e)
        await asyncio.sleep(POLL_INTERVAL)

# ---------- Startup ----------
@app.on_event("startup")
async def startup_event():
    asyncio.create_task(poll_inbox_loop())

@app.get("/")
def root():
    return {"status": "running", "authorize": "/authorize"}
