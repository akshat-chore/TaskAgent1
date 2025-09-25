from notion_client import Client
import os
from dotenv import load_dotenv

load_dotenv()
token = os.getenv("NOTION_TOKEN")
db_id = os.getenv("NOTION_DATABASE_ID")

if not token or not db_id:
    raise ValueError("NOTION_TOKEN or NOTION_DATABASE_ID not found in .env")

notion = Client(auth=token)

try:
    page = notion.pages.create(
        parent={"database_id": db_id},
        properties={
            "Name": {"title": [{"text": {"content": "Test Task from Gemini API"}}]},
            "Description": {"rich_text": [{"text": {"content": "Integration works!"}}]},
        }
    )
    print("Page created:", page["id"])
except Exception as e:
    print("Error:", str(e))