import json
import os
import boto3
import hashlib
import hmac
import urllib.parse
from datetime import datetime

lex = boto3.client("lexv2-runtime")
dynamodb = boto3.resource("dynamodb")
sessions_table = dynamodb.Table(
    os.environ.get("SESSIONS_TABLE", "ChannelSessionsTable")
)

BOT_ID = os.environ.get("BOT_ID")
BOT_ALIAS_ID = os.environ.get("BOT_ALIAS_ID")
BOT_LOCALE_ID = os.environ.get("BOT_LOCALE_ID", "en_US")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
FACEBOOK_APP_SECRET = os.environ.get("FACEBOOK_APP_SECRET", "")


def lambda_handler(event, context):
    print(f"Received event: {json.dumps(event)}")

    channel = event.get("channel") or detect_channel(event)

    if channel == "web":
        return handle_web_chat(event)
    elif channel == "telegram":
        return handle_telegram(event)
    elif channel == "messenger":
        return handle_messenger(event)
    else:
        return response(400, {"error": "Unknown channel"})


def detect_channel(event):
    if "body" in event and isinstance(event.get("body"), str):
        body = json.loads(event.get("body", "{}"))
        if "message" in body and "chat" in body.get("message", {}):
            return "telegram"
        if "entry" in body:
            return "messenger"
    if "message" in event and "sessionId" in event:
        return "web"
    return None


def handle_web_chat(event):
    body = (
        json.loads(event.get("body", "{}"))
        if isinstance(event.get("body"), str)
        else event
    )
    message = body.get("message", "")
    session_id = body.get("sessionId", "web-default")

    lex_response = send_to_lex(message, session_id, "web")
    reply = extract_lex_message(lex_response)

    return cors_response(
        200,
        {
            "message": reply,
            "sessionId": session_id,
            "intent": lex_response.get("sessionState", {})
            .get("intent", {})
            .get("name"),
            "dialogState": lex_response.get("sessionState", {})
            .get("dialogAction", {})
            .get("type"),
        },
    )


def handle_telegram(event):
    body = (
        json.loads(event.get("body", "{}"))
        if isinstance(event.get("body"), str)
        else event.get("body", event)
    )

    if body.get("message", {}).get("text", "").startswith("/start"):
        return send_telegram_message(
            body["message"]["chat"]["id"],
            "Welcome! I'm your appointment assistant. How can I help you today?",
        )

    message = body.get("message", {}).get("text", "")
    chat_id = body.get("message", {}).get("chat", {}).get("id")
    user_id = str(body.get("message", {}).get("from", {}).get("id", chat_id))

    if not message or not chat_id:
        return response(200, {"status": "ignored"})

    session_id = f"telegram-{user_id}"

    lex_response = send_to_lex(message, session_id, "telegram")
    reply = extract_lex_message(lex_response)

    return send_telegram_message(chat_id, reply)


def handle_messenger(event):
    body = (
        json.loads(event.get("body", "{}"))
        if isinstance(event.get("body"), str)
        else event.get("body", event)
    )

    if event.get("httpMethod") == "GET":
        return handle_messenger_webhook_verification(event)

    for entry in body.get("entry", []):
        for messaging in entry.get("messaging", []):
            sender_id = messaging.get("sender", {}).get("id")
            message_text = messaging.get("message", {}).get("text", "")

            if not message_text or not sender_id:
                continue

            session_id = f"messenger-{sender_id}"
            lex_response = send_to_lex(message_text, session_id, "messenger")
            reply = extract_lex_message(lex_response)
            send_messenger_message(sender_id, reply)

    return response(200, {"status": "ok"})


def handle_messenger_webhook_verification(event):
    verify_token = os.environ.get("FACEBOOK_VERIFY_TOKEN", "appointment-bot-verify")
    query = event.get("queryStringParameters", {}) or {}

    mode = query.get("hub.mode")
    token = query.get("hub.verify_token")
    challenge = query.get("hub.challenge")

    if mode == "subscribe" and token == verify_token:
        return response(200, int(challenge))

    return response(403, {"error": "Verification failed"})


def send_to_lex(message, session_id, channel):
    session_state = get_session_state(session_id)

    try:
        response = lex.recognize_text(
            botId=BOT_ID,
            botAliasId=BOT_ALIAS_ID,
            localeId=BOT_LOCALE_ID,
            sessionId=session_id,
            text=message,
            sessionState=session_state,
        )

        save_session_state(session_id, response.get("sessionState", {}))
        return response
    except Exception as e:
        print(f"Lex error: {e}")
        return {
            "sessionState": {},
            "messages": [{"content": f"Sorry, I encountered an error: {str(e)}"}],
        }


def get_session_state(session_id):
    try:
        response = sessions_table.get_item(Key={"sessionId": session_id})
        return response.get("Item", {}).get("sessionState", {})
    except Exception:
        return {}


def save_session_state(session_id, session_state):
    try:
        sessions_table.put_item(
            Item={
                "sessionId": session_id,
                "sessionState": session_state,
                "updatedAt": datetime.utcnow().isoformat(),
            }
        )
    except Exception as e:
        print(f"Error saving session: {e}")


def extract_lex_message(lex_response):
    messages = lex_response.get("messages", [])
    if messages:
        return "\n".join(m.get("content", "") for m in messages if m.get("content"))
    return "I didn't understand that. Could you please rephrase?"


def send_telegram_message(chat_id, text):
    import urllib.request

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    data = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")

    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}
    )

    try:
        with urllib.request.urlopen(req) as response:
            result = json.loads(response.read().decode("utf-8"))
            print(f"Telegram response: {result}")
    except Exception as e:
        print(f"Telegram error: {e}")

    return response(200, {"status": "ok"})


def send_messenger_message(recipient_id, text):
    import urllib.request

    page_access_token = os.environ.get("FACEBOOK_PAGE_TOKEN", "")
    url = (
        f"https://graph.facebook.com/v18.0/me/messages?access_token={page_access_token}"
    )
    data = json.dumps(
        {"recipient": {"id": recipient_id}, "message": {"text": text}}
    ).encode("utf-8")

    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}
    )

    try:
        with urllib.request.urlopen(req) as response:
            result = json.loads(response.read().decode("utf-8"))
            print(f"Messenger response: {result}")
    except Exception as e:
        print(f"Messenger error: {e}")


def response(status_code, body):
    return {
        "statusCode": status_code,
        "body": json.dumps(body) if not isinstance(body, str) else body,
        "headers": {"Content-Type": "application/json"},
    }


def cors_response(status_code, body):
    return {
        "statusCode": status_code,
        "body": json.dumps(body),
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
        },
    }
