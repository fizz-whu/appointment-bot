import json
import os
import re
import ast
import boto3
import uuid
from datetime import datetime, timedelta
from botocore.exceptions import ClientError

bedrock = boto3.client("bedrock-runtime")
s3 = boto3.client("s3")
dynamodb = boto3.resource("dynamodb")
appointments_table = dynamodb.Table(
    os.environ.get("APPOINTMENTS_TABLE", "AppointmentsTable")
)

_config_cache = None


def get_business_config():
    """Fetch business configuration from S3 (cached)."""
    global _config_cache
    if _config_cache is not None:
        return _config_cache

    bucket = os.environ.get("CONFIG_BUCKET")
    key = os.environ.get("CONFIG_KEY", "config.json")

    if not bucket:
        return None

    try:
        response = s3.get_object(Bucket=bucket, Key=key)
        _config_cache = json.loads(response["Body"].read().decode("utf-8"))
        return _config_cache
    except Exception as e:
        print(f"Error fetching config: {e}")
        return None


def format_config_for_prompt(config):
    """Format business config as text for the LLM prompt."""
    if not config:
        return "Configuration not available."

    lines = []
    business = config.get("business", {})
    lines.append(f"Business: {business.get('name', 'Clinic')}")
    lines.append(f"Type: {business.get('type', 'clinic')}")
    lines.append(f"Address: {business.get('address', '')}")
    lines.append(f"Phone: {business.get('phone', '')}")
    lines.append("")

    lines.append("=== SERVICES ===")
    for service in config.get("services", []):
        price = f"${service['price']:.2f}"
        duration = f"{service.get('duration_minutes', 30)} min"
        desc = (
            f" - {service.get('description', '')}" if service.get("description") else ""
        )
        lines.append(f"  {service['name']} ({duration}): {price}{desc}")
    lines.append("")

    lines.append("=== PROVIDERS ===")
    for provider in config.get("providers", []):
        services = ", ".join(provider.get("services", []))
        lines.append(f"  {provider['name']} ({provider.get('role', '')})")
        lines.append(f"    Services: {services}")
    lines.append("")

    lines.append("=== BUSINESS HOURS ===")
    for day, hours in config.get("hours", {}).items():
        if hours:
            lines.append(
                f"  {day.capitalize()}: {hours.get('open')} - {hours.get('close')}"
            )
        else:
            lines.append(f"  {day.capitalize()}: Closed")
    lines.append("")

    policy = config.get("booking_policy", {})
    lines.append("=== BOOKING POLICY ===")
    lines.append(f"  Minimum advance: {policy.get('min_advance_hours', 2)} hours")
    lines.append(f"  Maximum advance: {policy.get('max_advance_days', 90)} days")
    lines.append(f"  Cancellation notice: {policy.get('cancellation_hours', 24)} hours")

    return "\n".join(lines)


def get_available_slots(config, service_id, provider_id=None, date=None):
    """Get available time slots for a service."""
    if not config or not service_id:
        return []

    service = next(
        (s for s in config.get("services", []) if s["id"] == service_id), None
    )
    if not service:
        return []

    duration = service.get("duration_minutes", 30)
    slot_duration = config.get("slot_duration_minutes", 30)

    providers = config.get("providers", [])
    if provider_id:
        providers = [p for p in providers if p["id"] == provider_id]

    eligible_providers = [p for p in providers if service_id in p.get("services", [])]

    if date:
        try:
            target_date = datetime.strptime(date, "%Y-%m-%d").date()
        except ValueError:
            target_date = datetime.now().date()
    else:
        target_date = datetime.now().date()

    day_name = target_date.strftime("%A").lower()
    available_slots = []

    for provider in eligible_providers:
        provider_hours = provider.get("availability", {}).get(day_name)
        if not provider_hours:
            continue

        start_time = datetime.strptime(provider_hours["start"], "%H:%M")
        end_time = datetime.strptime(provider_hours["end"], "%H:%M")

        current = start_time
        while current + timedelta(minutes=duration) <= end_time:
            slot_time = current.strftime("%H:%M")
            slot_datetime = datetime.combine(target_date, current.time())

            if slot_datetime > datetime.now() + timedelta(
                hours=config.get("booking_policy", {}).get("min_advance_hours", 2)
            ):
                available_slots.append(
                    {
                        "time": slot_time,
                        "provider_id": provider["id"],
                        "provider_name": provider["name"],
                        "date": date or target_date.isoformat(),
                    }
                )

            current += timedelta(minutes=slot_duration)

    return filter_booked_slots(available_slots, date or target_date.isoformat())


def filter_booked_slots(slots, date):
    """Filter out already booked slots."""
    try:
        response = appointments_table.scan(
            FilterExpression=boto3.dynamodb.conditions.Attr("date").eq(date)
            & boto3.dynamodb.conditions.Attr("status").eq("confirmed")
        )
        booked = response.get("Items", [])
        booked_times = {(b["providerId"], b["time"]) for b in booked}

        return [s for s in slots if (s["provider_id"], s["time"]) not in booked_times]
    except Exception as e:
        print(f"Error filtering booked slots: {e}")
        return slots


def build_system_prompt(config_text, business_name):
    """Build the system prompt for the appointment agent."""
    return f"""You are a friendly appointment booking assistant for {business_name}.

Your job is to:
1. Help customers understand available services and providers
2. Check availability for requested dates and times
3. Book appointments by collecting customer information
4. Confirm bookings and provide appointment details
5. Answer questions about services, hours, and policies

RULES:
- Only offer services listed in the configuration
- Always confirm all details before finalizing a booking
- Keep responses concise but friendly
- When checking availability, present available time slots clearly
- Collect customer name, email, and phone for bookings
- Verify the date, time, service, and provider before confirming

IMPORTANT - COLLECTING BOOKING INFORMATION:
When booking an appointment, you must collect:
1. Service type (which service they want)
2. Preferred date and time
3. Provider preference (optional - if not specified, suggest available providers)
4. Customer name
5. Customer email
6. Customer phone number

WHEN SAVING A BOOKING:
- When all information is collected and confirmed, output a JSON object
- Format: {{"type": "APPOINTMENT_CONFIRMED", "service": "...", "providerId": "...", "providerName": "...", "date": "YYYY-MM-DD", "time": "HH:MM", "customerName": "...", "customerEmail": "...", "customerPhone": "..."}}
- Include this JSON at the end of your response, separated by |||
- Example: "Your appointment is confirmed! ||| {{"type": "APPOINTMENT_CONFIRMED", ...}}"

BUSINESS CONFIGURATION:
{config_text}

When helping with availability, ask for the preferred date first, then check and present available slots."""


def parse_appointment_from_response(response_text):
    """Parse appointment JSON from response if present."""
    if "|||" in response_text:
        parts = response_text.split("|||")
        json_part = parts[-1].strip()
        try:
            return json.loads(json_part)
        except json.JSONDecodeError:
            pass
    return None


def save_appointment_to_dynamodb(appointment_data, session_id):
    """Save a confirmed appointment to DynamoDB."""
    from decimal import Decimal

    appointment_id = str(uuid.uuid4())
    created_at = datetime.utcnow().isoformat()
    date_str = appointment_data.get("date", "")
    time_str = appointment_data.get("time", "")

    try:
        date_obj = datetime.strptime(date_str, "%Y-%m-%d")
        datetime_iso = f"{date_str}T{time_str}:00"
    except ValueError:
        datetime_iso = created_at

    ttl_timestamp = int((datetime.utcnow() + timedelta(days=730)).timestamp())

    item = {
        "appointmentId": appointment_id,
        "createdAt": created_at,
        "sessionId": session_id,
        "status": "confirmed",
        "service": appointment_data.get("service", ""),
        "serviceId": appointment_data.get("serviceId", ""),
        "providerId": appointment_data.get("providerId", ""),
        "providerName": appointment_data.get("providerName", ""),
        "date": date_str,
        "time": time_str,
        "dateTimeISO": datetime_iso,
        "customerName": appointment_data.get("customerName", ""),
        "customerEmail": appointment_data.get("customerEmail", "").lower(),
        "customerPhone": appointment_data.get("customerPhone", ""),
        "notes": appointment_data.get("notes", ""),
        "ttl": ttl_timestamp,
    }

    try:
        appointments_table.put_item(Item=item)
        print(f"Saved appointment {appointment_id} to DynamoDB")
        return appointment_id
    except Exception as e:
        print(f"Error saving appointment to DynamoDB: {e}")
        return None


def send_confirmation_email(appointment_data, config, appointment_id):
    """Send confirmation email via SES."""
    ses = boto3.client("ses")
    business = config.get("business", {})

    subject = f"Appointment Confirmation - {business.get('name', 'Clinic')}"

    body = f"""
Dear {appointment_data.get("customerName", "Customer")},

Your appointment has been confirmed!

Appointment Details:
- Service: {appointment_data.get("service", "N/A")}
- Provider: {appointment_data.get("providerName", "N/A")}
- Date: {appointment_data.get("date", "N/A")}
- Time: {appointment_data.get("time", "N/A")}
- Confirmation #: {appointment_id[:8].upper()}

Business Information:
{business.get("name", "")}
{business.get("address", "")}
Phone: {business.get("phone", "")}

Please arrive 10 minutes early. To cancel or reschedule, please call us at least 24 hours in advance.

Thank you for choosing {business.get("name", "us")}!
"""

    try:
        ses.send_email(
            Source=f"noreply@{business.get('email', 'yourdomain.com').split('@')[-1]}",
            Destination={"ToAddresses": [appointment_data.get("customerEmail", "")]},
            Message={
                "Subject": {"Data": subject},
                "Body": {"Text": {"Data": body}},
            },
        )
        print(f"Sent confirmation email to {appointment_data.get('customerEmail', '')}")
        return True
    except Exception as e:
        print(f"Error sending email: {e}")
        return False


def lambda_handler(event, context):
    print(f"Received event: {json.dumps(event)}")

    input_text = event.get("inputTranscript", "")
    session_state = event.get("sessionState", {})
    session_attributes = session_state.get("sessionAttributes", {})
    intent_name = session_state.get("intent", {}).get("name", "GeneralIntent")
    session_id = event.get("sessionId", "")

    conversation_history = json.loads(
        session_attributes.get("conversation_history", "[]")
    )

    config = get_business_config()
    config_text = format_config_for_prompt(config)
    business_name = (
        config.get("business", {}).get("name", "our clinic") if config else "our clinic"
    )
    system_prompt = build_system_prompt(config_text, business_name)

    if not input_text:
        greeting = config.get("prompts", {}).get(
            "greeting", f"Welcome to {business_name}! How can I help you today?"
        )
        return build_response(session_attributes, greeting, intent_name)

    conversation_history.append({"role": "user", "content": [{"text": input_text}]})

    if len(conversation_history) > 20:
        conversation_history = conversation_history[-20:]

    try:
        response = bedrock.converse(
            modelId="openai.gpt-oss-20b-1:0",
            system=[{"text": system_prompt}],
            messages=conversation_history,
            inferenceConfig={
                "maxTokens": 512,
                "temperature": 0.7,
            },
            additionalModelRequestFields={
                "reasoning": False,
            },
        )
        print(f"Bedrock response: {json.dumps(response, default=str)}")

        output = response.get("output", {})
        message = output.get("message", {})
        content = message.get("content", [])

        response_text = None

        if content and isinstance(content, list):
            for content_item in content:
                if isinstance(content_item, dict) and "text" in content_item:
                    raw_text = content_item.get("text")
                    response_text = extract_final_response(raw_text)
                    break

        if not response_text:
            response_text = "How can I help you book an appointment?"

        appointment_data = parse_appointment_from_response(response_text)

        if appointment_data and appointment_data.get("type") == "APPOINTMENT_CONFIRMED":
            if "|||" in response_text:
                response_text = response_text.split("|||")[0].strip()

            appointment_id = save_appointment_to_dynamodb(appointment_data, session_id)

            if appointment_id:
                send_confirmation_email(appointment_data, config, appointment_id)

                response_text = f"""Your appointment has been booked!

Appointment Details:
- Service: {appointment_data.get("service", "N/A")}
- Provider: {appointment_data.get("providerName", "N/A")}
- Date: {appointment_data.get("date", "N/A")}
- Time: {appointment_data.get("time", "N/A")}
- Confirmation #: {appointment_id[:8].upper()}

A confirmation email has been sent to {appointment_data.get("customerEmail", "")}.

Thank you for booking with {business_name}!"""

        conversation_history.append(
            {"role": "assistant", "content": [{"text": response_text}]}
        )

    except ClientError as e:
        print(f"Bedrock ClientError: {e}")
        response_text = "I'm having trouble right now. Could you please try again?"
    except Exception as e:
        print(f"Unexpected error: {type(e).__name__}: {e}")
        response_text = (
            "Something went wrong. How can I help you with your appointment?"
        )

    session_attributes["conversation_history"] = json.dumps(conversation_history)

    return build_response(session_attributes, response_text, intent_name)


def extract_final_response(raw_text):
    """Extract the final response, filtering out reasoning/thinking content."""
    if not raw_text:
        return raw_text

    text = raw_text.strip()

    if "|||" in text and '"type": "APPOINTMENT_CONFIRMED"' in text:
        return text

    if text.startswith("{") and text.endswith("}"):
        try:
            parsed = ast.literal_eval(text)
            if isinstance(parsed, dict) and "reasoningContent" in parsed:
                reasoning = parsed.get("reasoningContent", {})
                reasoning_text = reasoning.get("reasoningText", {}).get("text", "")
                if reasoning_text:
                    return extract_answer_from_reasoning(reasoning_text)
        except (ValueError, SyntaxError):
            pass

    return text


def extract_answer_from_reasoning(reasoning_text):
    """Extract the actual answer from reasoning text."""
    if "|||" in reasoning_text and '"type": "APPOINTMENT_CONFIRMED"' in reasoning_text:
        patterns = [
            r'(?:respond|answer|reply|say)[:\s]+"([^"]+\|\|\|[^"]+)"',
            r"(?:respond|answer|reply|say)[:\s]+\'([^\']+\|\|\|[^\']+)\'",
        ]
        for pattern in patterns:
            match = re.search(pattern, reasoning_text, re.IGNORECASE | re.DOTALL)
            if match:
                return match.group(1)

    patterns = [
        r'(?:respond|answer|reply|say)[:\s]+"([^"]+)"',
        r"(?:respond|answer|reply|say)[:\s]+\'([^\']+)\'",
    ]

    for pattern in patterns:
        match = re.search(pattern, reasoning_text, re.IGNORECASE)
        if match:
            return match.group(1)

    return "Welcome! Would you like to book an appointment?"


def build_response(session_attributes, message, intent_name="GeneralIntent"):
    return {
        "sessionState": {
            "dialogAction": {
                "type": "Close",
            },
            "intent": {
                "name": intent_name,
                "state": "Fulfilled",
            },
            "sessionAttributes": session_attributes,
        },
        "messages": [
            {
                "contentType": "PlainText",
                "content": message,
            }
        ],
    }
