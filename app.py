#!/usr/bin/env python3
import json

import aws_cdk as cdk

from appointment_bot.appointment_stack import SharedStack, BusinessStack


app = cdk.App()

SharedStack(app, "AppointmentBotSharedStack")

with open("businesses.json") as f:
    businesses = json.load(f)

for business in businesses:
    business_id = business["id"]
    stack_name = "".join(word.capitalize() for word in business_id.split("-")) + "Stack"
    BusinessStack(
        app,
        stack_name,
        business_id=business_id,
        config_file=business["config_file"],
    )

app.synth()
