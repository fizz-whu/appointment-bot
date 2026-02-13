import json
import os
import boto3
from decimal import Decimal
from datetime import datetime, timedelta

dynamodb = boto3.resource("dynamodb")
s3 = boto3.client("s3")
appointments_table = dynamodb.Table(
    os.environ.get("APPOINTMENTS_TABLE", "AppointmentsTable")
)


def decimal_to_float(obj):
    """Convert Decimal to float for JSON serialization."""
    if isinstance(obj, Decimal):
        return float(obj)
    raise TypeError


def get_business_config():
    """Fetch business configuration from S3."""
    bucket = os.environ.get("CONFIG_BUCKET")
    key = os.environ.get("CONFIG_KEY", "config.json")

    if not bucket:
        return None

    try:
        response = s3.get_object(Bucket=bucket, Key=key)
        return json.loads(response["Body"].read().decode("utf-8"))
    except Exception as e:
        print(f"Error fetching config: {e}")
        return None


def lambda_handler(event, context):
    print(f"Received event: {json.dumps(event)}")

    http_method = event.get("httpMethod", "")
    path = event.get("path", "")
    path_params = event.get("pathParameters", {}) or {}
    query_params = event.get("queryStringParameters", {}) or {}

    try:
        if http_method == "GET" and path == "/appointments":
            return get_all_appointments(query_params)
        elif (
            http_method == "GET"
            and path.startswith("/appointments/")
            and path_params.get("appointmentId")
        ):
            return get_appointment(path_params["appointmentId"])
        elif http_method == "POST" and path == "/appointments":
            return create_appointment(json.loads(event.get("body", "{}")))
        elif (
            http_method == "DELETE"
            and path.startswith("/appointments/")
            and path_params.get("appointmentId")
        ):
            return cancel_appointment(path_params["appointmentId"])
        elif http_method == "GET" and path == "/availability":
            return get_availability(query_params)
        elif http_method == "GET" and path == "/services":
            return get_services()
        elif http_method == "GET" and path == "/providers":
            return get_providers()
        elif http_method == "GET" and path == "/config":
            return get_config()
        else:
            return response(404, {"error": "Not found"})
    except Exception as e:
        print(f"Error: {type(e).__name__}: {e}")
        return response(500, {"error": str(e)})


def response(status_code, body):
    """Build API response with CORS headers."""
    return {
        "statusCode": status_code,
        "body": json.dumps(body, default=decimal_to_float),
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
        },
    }


def get_all_appointments(query_params):
    """Get all appointments or filter by date/email."""
    date_filter = query_params.get("date")
    email_filter = query_params.get("email")

    if email_filter:
        response = appointments_table.query(
            IndexName="ByEmail",
            KeyConditionExpression=boto3.dynamodb.conditions.Key("customerEmail").eq(
                email_filter.lower()
            ),
            ScanIndexForward=False,
        )
    elif date_filter:
        response = appointments_table.scan(
            FilterExpression=boto3.dynamodb.conditions.Attr("date").eq(date_filter)
        )
    else:
        response = appointments_table.scan()

    appointments = response.get("Items", [])
    appointments.sort(key=lambda x: x.get("createdAt", ""), reverse=True)

    return response(200, {"appointments": appointments, "count": len(appointments)})


def get_appointment(appointment_id):
    """Get a specific appointment by ID."""
    if not appointment_id:
        return response(400, {"error": "Appointment ID required"})

    response = appointments_table.query(
        KeyConditionExpression=boto3.dynamodb.conditions.Key("appointmentId").eq(
            appointment_id
        )
    )

    items = response.get("Items", [])
    if items:
        return response(200, {"appointment": items[0]})
    return response(404, {"error": "Appointment not found"})


def create_appointment(data):
    """Create a new appointment via API."""
    required_fields = [
        "service",
        "date",
        "time",
        "customerName",
        "customerEmail",
        "customerPhone",
    ]
    for field in required_fields:
        if not data.get(field):
            return response(400, {"error": f"{field} is required"})

    import uuid

    appointment_id = str(uuid.uuid4())
    created_at = datetime.utcnow().isoformat()

    date_str = data.get("date", "")
    time_str = data.get("time", "")
    datetime_iso = f"{date_str}T{time_str}:00"

    ttl_timestamp = int((datetime.utcnow() + timedelta(days=730)).timestamp())

    item = {
        "appointmentId": appointment_id,
        "createdAt": created_at,
        "status": "confirmed",
        "service": data.get("service", ""),
        "serviceId": data.get("serviceId", ""),
        "providerId": data.get("providerId", ""),
        "providerName": data.get("providerName", ""),
        "date": date_str,
        "time": time_str,
        "dateTimeISO": datetime_iso,
        "customerName": data.get("customerName", ""),
        "customerEmail": data.get("customerEmail", "").lower(),
        "customerPhone": data.get("customerPhone", ""),
        "notes": data.get("notes", ""),
        "ttl": ttl_timestamp,
    }

    appointments_table.put_item(Item=item)

    send_confirmation_email(item, appointment_id)

    return response(
        201, {"appointment": item, "confirmationCode": appointment_id[:8].upper()}
    )


def cancel_appointment(appointment_id):
    """Cancel an appointment."""
    if not appointment_id:
        return response(400, {"error": "Appointment ID required"})

    response = appointments_table.query(
        KeyConditionExpression=boto3.dynamodb.conditions.Key("appointmentId").eq(
            appointment_id
        )
    )

    items = response.get("Items", [])
    if not items:
        return response(404, {"error": "Appointment not found"})

    appointments_table.update_item(
        Key={"appointmentId": appointment_id, "createdAt": items[0]["createdAt"]},
        UpdateExpression="SET #status = :cancelled",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":cancelled": "cancelled"},
    )

    return response(
        200, {"message": "Appointment cancelled", "appointmentId": appointment_id}
    )


def get_availability(query_params):
    """Get available time slots for a date and optional service/provider."""
    config = get_business_config()
    if not config:
        return response(500, {"error": "Configuration not available"})

    date = query_params.get("date", datetime.now().strftime("%Y-%m-%d"))
    service_id = query_params.get("service")
    provider_id = query_params.get("provider")

    if not service_id:
        services = config.get("services", [])
        return response(
            200,
            {
                "message": "Please specify a service",
                "availableServices": [
                    {"id": s["id"], "name": s["name"]} for s in services
                ],
            },
        )

    service = next(
        (s for s in config.get("services", []) if s["id"] == service_id), None
    )
    if not service:
        return response(404, {"error": "Service not found"})

    duration = service.get("duration_minutes", 30)
    slot_duration = config.get("slot_duration_minutes", 30)

    try:
        target_date = datetime.strptime(date, "%Y-%m-%d").date()
    except ValueError:
        return response(400, {"error": "Invalid date format. Use YYYY-MM-DD"})

    day_name = target_date.strftime("%A").lower()

    providers = config.get("providers", [])
    if provider_id:
        providers = [p for p in providers if p["id"] == provider_id]

    eligible_providers = [p for p in providers if service_id in p.get("services", [])]

    if not eligible_providers:
        return response(
            200,
            {
                "availableSlots": [],
                "message": "No providers available for this service on this date",
            },
        )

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

            min_advance = config.get("booking_policy", {}).get("min_advance_hours", 2)
            if slot_datetime > datetime.now() + timedelta(hours=min_advance):
                available_slots.append(
                    {
                        "time": slot_time,
                        "providerId": provider["id"],
                        "providerName": provider["name"],
                    }
                )

            current += timedelta(minutes=slot_duration)

    booked_response = appointments_table.scan(
        FilterExpression=boto3.dynamodb.conditions.Attr("date").eq(date)
        & boto3.dynamodb.conditions.Attr("status").eq("confirmed")
    )
    booked = booked_response.get("Items", [])
    booked_times = {(b["providerId"], b["time"]) for b in booked}

    available_slots = [
        s for s in available_slots if (s["providerId"], s["time"]) not in booked_times
    ]

    return response(
        200,
        {
            "date": date,
            "service": service["name"],
            "availableSlots": available_slots,
            "slotDuration": duration,
        },
    )


def get_services():
    """Get list of available services."""
    config = get_business_config()
    if not config:
        return response(500, {"error": "Configuration not available"})

    services = config.get("services", [])
    return response(200, {"services": services})


def get_providers():
    """Get list of providers."""
    config = get_business_config()
    if not config:
        return response(500, {"error": "Configuration not available"})

    providers = config.get("providers", [])
    providers_summary = [
        {
            "id": p["id"],
            "name": p["name"],
            "role": p.get("role", ""),
            "services": p.get("services", []),
        }
        for p in providers
    ]
    return response(200, {"providers": providers_summary})


def get_config():
    """Get full business configuration."""
    config = get_business_config()
    if not config:
        return response(500, {"error": "Configuration not available"})

    safe_config = {k: v for k, v in config.items() if k != "prompts"}
    return response(200, safe_config)


def send_confirmation_email(appointment_data, appointment_id):
    """Send confirmation email via SES."""
    ses = boto3.client("ses")
    config = get_business_config()
    business = config.get("business", {}) if config else {}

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
        return True
    except Exception as e:
        print(f"Error sending email: {e}")
        return False
