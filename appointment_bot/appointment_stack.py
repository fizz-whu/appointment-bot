from aws_cdk import (
    Stack,
    CfnOutput,
    RemovalPolicy,
    aws_lex as lex,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_s3 as s3,
    aws_s3_deployment as s3deploy,
    aws_dynamodb as dynamodb,
    aws_apigateway as apigateway,
    aws_ses as ses,
    Duration,
)
from constructs import Construct


class SharedStack(Stack):
    """Shared resources that exist once per account."""

    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        github_oidc_provider_arn = f"arn:aws:iam::{self.account}:oidc-provider/token.actions.githubusercontent.com"
        github_oidc_provider = (
            iam.OpenIdConnectProvider.from_open_id_connect_provider_arn(
                self,
                "GitHubOIDCProvider",
                open_id_connect_provider_arn=github_oidc_provider_arn,
            )
        )

        github_actions_role = iam.Role(
            self,
            "GitHubActionsRole",
            assumed_by=iam.FederatedPrincipal(
                github_oidc_provider.open_id_connect_provider_arn,
                conditions={
                    "StringEquals": {
                        "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
                    },
                    "StringLike": {
                        "token.actions.githubusercontent.com:sub": "repo:your-org/appointment-bot:*",
                    },
                },
                assume_role_action="sts:AssumeRoleWithWebIdentity",
            ),
            description="IAM role for GitHub Actions to deploy CDK stacks",
        )

        github_actions_role.add_managed_policy(
            iam.ManagedPolicy.from_aws_managed_policy_name("AdministratorAccess")
        )

        CfnOutput(
            self,
            "GitHubActionsRoleArn",
            value=github_actions_role.role_arn,
            description="ARN of the IAM role for GitHub Actions",
            export_name="AppointmentBotGitHubActionsRoleArn",
        )


class BusinessStack(Stack):
    """Per-business stack: Lex bot, Lambda, DynamoDB, API Gateway, S3 config, SES."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        business_id: str,
        config_file: str,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        config_bucket = s3.Bucket(
            self,
            "ConfigBucket",
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
        )

        s3deploy.BucketDeployment(
            self,
            "DeployConfig",
            sources=[
                s3deploy.Source.asset("businesses", exclude=["*", f"!{config_file}"])
            ],
            destination_bucket=config_bucket,
        )

        appointments_table = dynamodb.Table(
            self,
            "AppointmentsTable",
            partition_key=dynamodb.Attribute(
                name="appointmentId", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="createdAt", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            time_to_live_attribute="ttl",
        )

        appointments_table.add_global_secondary_index(
            index_name="ByDateTime",
            partition_key=dynamodb.Attribute(
                name="providerId", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="dateTimeISO", type=dynamodb.AttributeType.STRING
            ),
        )

        appointments_table.add_global_secondary_index(
            index_name="ByEmail",
            partition_key=dynamodb.Attribute(
                name="customerEmail", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="createdAt", type=dynamodb.AttributeType.STRING
            ),
        )

        fulfillment_lambda = lambda_.Function(
            self,
            "FulfillmentLambda",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="lambda_handler.lambda_handler",
            code=lambda_.Code.from_asset("appointment_bot"),
            description=f"Appointment booking agent for {business_id}",
            timeout=Duration.seconds(60),
            memory_size=256,
            environment={
                "CONFIG_BUCKET": config_bucket.bucket_name,
                "CONFIG_KEY": config_file,
                "APPOINTMENTS_TABLE": appointments_table.table_name,
            },
        )

        fulfillment_lambda.add_permission(
            "LexPermission",
            principal=iam.ServicePrincipal("lexv2.amazonaws.com"),
            action="lambda:InvokeFunction",
        )

        fulfillment_lambda.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel", "bedrock:Converse"],
                resources=["*"],
            )
        )

        config_bucket.grant_read(fulfillment_lambda)

        fulfillment_lambda.add_to_role_policy(
            iam.PolicyStatement(
                actions=[
                    "dynamodb:PutItem",
                    "dynamodb:UpdateItem",
                    "dynamodb:Query",
                    "dynamodb:Scan",
                    "dynamodb:GetItem",
                ],
                resources=[
                    appointments_table.table_arn,
                    f"{appointments_table.table_arn}/index/*",
                ],
            )
        )

        lex_role = iam.Role(
            self,
            "LexBotRole",
            assumed_by=iam.ServicePrincipal("lexv2.amazonaws.com"),
            description=f"IAM role for {business_id} Lex bot",
        )

        bot_name = f"{business_id}-bot"

        general_intent = lex.CfnBot.IntentProperty(
            name="GeneralIntent",
            description="Catches all user messages and routes to LLM",
            sample_utterances=[
                lex.CfnBot.SampleUtteranceProperty(utterance="hello"),
                lex.CfnBot.SampleUtteranceProperty(utterance="hi"),
                lex.CfnBot.SampleUtteranceProperty(utterance="book an appointment"),
                lex.CfnBot.SampleUtteranceProperty(utterance="I need an appointment"),
                lex.CfnBot.SampleUtteranceProperty(utterance="schedule a visit"),
                lex.CfnBot.SampleUtteranceProperty(
                    utterance="I want to make a booking"
                ),
                lex.CfnBot.SampleUtteranceProperty(utterance="available times"),
                lex.CfnBot.SampleUtteranceProperty(
                    utterance="what services do you offer"
                ),
                lex.CfnBot.SampleUtteranceProperty(utterance="I need to see a dentist"),
                lex.CfnBot.SampleUtteranceProperty(utterance="can I come in today"),
                lex.CfnBot.SampleUtteranceProperty(
                    utterance="do you have openings tomorrow"
                ),
            ],
            fulfillment_code_hook=lex.CfnBot.FulfillmentCodeHookSettingProperty(
                enabled=True,
            ),
        )

        fallback_intent = lex.CfnBot.IntentProperty(
            name="FallbackIntent",
            description="Fallback for unmatched messages",
            parent_intent_signature="AMAZON.FallbackIntent",
            fulfillment_code_hook=lex.CfnBot.FulfillmentCodeHookSettingProperty(
                enabled=True,
            ),
        )

        bot = lex.CfnBot(
            self,
            "LexBot",
            name=bot_name,
            data_privacy={"ChildDirected": False},
            idle_session_ttl_in_seconds=300,
            role_arn=lex_role.role_arn,
            bot_locales=[
                lex.CfnBot.BotLocaleProperty(
                    locale_id="en_US",
                    nlu_confidence_threshold=0.4,
                    intents=[general_intent, fallback_intent],
                )
            ],
            auto_build_bot_locales=False,
        )

        bot_version = lex.CfnBotVersion(
            self,
            "BotVersion",
            bot_id=bot.attr_id,
            bot_version_locale_specification=[
                lex.CfnBotVersion.BotVersionLocaleSpecificationProperty(
                    locale_id="en_US",
                    bot_version_locale_details=lex.CfnBotVersion.BotVersionLocaleDetailsProperty(
                        source_bot_version="DRAFT",
                    ),
                )
            ],
        )
        bot_version.add_dependency(bot)

        bot_alias = lex.CfnBotAlias(
            self,
            "BotAlias",
            bot_id=bot.attr_id,
            bot_alias_name="live",
            bot_version=bot_version.attr_bot_version,
            bot_alias_locale_settings=[
                lex.CfnBotAlias.BotAliasLocaleSettingsItemProperty(
                    locale_id="en_US",
                    bot_alias_locale_setting=lex.CfnBotAlias.BotAliasLocaleSettingsProperty(
                        enabled=True,
                        code_hook_specification=lex.CfnBotAlias.CodeHookSpecificationProperty(
                            lambda_code_hook=lex.CfnBotAlias.LambdaCodeHookProperty(
                                code_hook_interface_version="1.0",
                                lambda_arn=fulfillment_lambda.function_arn,
                            ),
                        ),
                    ),
                )
            ],
        )
        bot_alias.add_dependency(bot_version)

        api_lambda = lambda_.Function(
            self,
            "ApiLambda",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="api_handler.lambda_handler",
            code=lambda_.Code.from_asset("appointment_bot"),
            description=f"REST API for {business_id} appointments",
            timeout=Duration.seconds(30),
            memory_size=128,
            environment={
                "APPOINTMENTS_TABLE": appointments_table.table_name,
                "CONFIG_BUCKET": config_bucket.bucket_name,
                "CONFIG_KEY": config_file,
            },
        )

        api_lambda.add_to_role_policy(
            iam.PolicyStatement(
                actions=[
                    "dynamodb:Query",
                    "dynamodb:Scan",
                    "dynamodb:GetItem",
                    "dynamodb:PutItem",
                    "dynamodb:DeleteItem",
                ],
                resources=[
                    appointments_table.table_arn,
                    f"{appointments_table.table_arn}/index/*",
                ],
            )
        )

        config_bucket.grant_read(api_lambda)

        ses_identity = ses.EmailIdentity(
            self,
            "EmailIdentity",
            identity=ses.Identity.email("noreply@yourdomain.com"),
        )

        api_lambda.add_to_role_policy(
            iam.PolicyStatement(
                actions=["ses:SendEmail", "ses:SendRawEmail"],
                resources=["*"],
            )
        )

        api = apigateway.LambdaRestApi(
            self,
            "AppointmentsApi",
            handler=api_lambda,
            proxy=False,
            deploy_options=apigateway.StageOptions(stage_name="prod"),
            default_cors_preflight_options=apigateway.CorsOptions(
                allow_origins=apigateway.Cors.ALL_ORIGINS,
                allow_methods=apigateway.Cors.ALL_METHODS,
            ),
        )

        appointments_resource = api.root.add_resource("appointments")
        appointments_resource.add_method("GET")
        appointments_resource.add_method("POST")

        appointment_id_resource = appointments_resource.add_resource("{appointmentId}")
        appointment_id_resource.add_method("GET")
        appointment_id_resource.add_method("DELETE")

        availability_resource = api.root.add_resource("availability")
        availability_resource.add_method("GET")

        services_resource = api.root.add_resource("services")
        services_resource.add_method("GET")

        providers_resource = api.root.add_resource("providers")
        providers_resource.add_method("GET")

        config_resource = api.root.add_resource("config")
        config_resource.add_method("GET")

        sessions_table = dynamodb.Table(
            self,
            "ChannelSessionsTable",
            partition_key=dynamodb.Attribute(
                name="sessionId", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
            time_to_live_attribute="ttl",
        )

        channel_lambda = lambda_.Function(
            self,
            "ChannelAdapterLambda",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="channel_adapter.lambda_handler",
            code=lambda_.Code.from_asset("channels"),
            description=f"Multi-channel adapter for {business_id}",
            timeout=Duration.seconds(30),
            memory_size=256,
            environment={
                "BOT_ID": bot.attr_id,
                "BOT_ALIAS_ID": bot_alias.attr_bot_alias_id,
                "BOT_LOCALE_ID": "en_US",
                "SESSIONS_TABLE": sessions_table.table_name,
                "TELEGRAM_BOT_TOKEN": "",
                "FACEBOOK_APP_SECRET": "",
                "FACEBOOK_VERIFY_TOKEN": "appointment-bot-verify",
                "FACEBOOK_PAGE_TOKEN": "",
            },
        )

        channel_lambda.add_to_role_policy(
            iam.PolicyStatement(
                actions=["lex:RecognizeText", "lex:RecognizeUtterance"],
                resources=[
                    f"arn:aws:lex:{self.region}:{self.account}:bot/{bot.attr_id}"
                ],
            )
        )

        channel_lambda.add_to_role_policy(
            iam.PolicyStatement(
                actions=["dynamodb:GetItem", "dynamodb:PutItem"],
                resources=[sessions_table.table_arn],
            )
        )

        chat_api = apigateway.LambdaRestApi(
            self,
            "ChatApi",
            handler=channel_lambda,
            proxy=False,
            deploy_options=apigateway.StageOptions(stage_name="prod"),
            default_cors_preflight_options=apigateway.CorsOptions(
                allow_origins=apigateway.Cors.ALL_ORIGINS,
                allow_methods=apigateway.Cors.ALL_METHODS,
            ),
        )

        chat_resource = chat_api.root.add_resource("chat")
        chat_resource.add_method("POST")

        telegram_resource = chat_api.root.add_resource("telegram")
        telegram_resource.add_method("POST")

        messenger_resource = chat_api.root.add_resource("messenger")
        messenger_resource.add_method("GET")
        messenger_resource.add_method("POST")

        CfnOutput(
            self,
            "BotId",
            value=bot.attr_id,
            description=f"ID of the {business_id} Lex bot",
        )

        CfnOutput(
            self,
            "BotAliasId",
            value=bot_alias.attr_bot_alias_id,
            description=f"ID of the {business_id} Lex bot alias",
        )

        CfnOutput(
            self,
            "AppointmentsApiUrl",
            value=api.url,
            description=f"URL of the {business_id} Appointments REST API",
        )

        CfnOutput(
            self,
            "ChatApiUrl",
            value=chat_api.url,
            description=f"URL of the {business_id} Chat API for web/telegram/messenger",
        )
