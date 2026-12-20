import asyncio
import getpass
import logging
import os
import zoneinfo
from pathlib import Path
from typing import Any
from uuid import uuid4

import chainlit as cl
import logfire
from chainlit.config import config as cl_config
from chainlit.input_widget import Checkbox, InputWidget, Select, Tab, TextInput
from chainlit.oauth_providers import providers as oauth_providers
from chainlit.types import ThreadDict
from loguru import logger
from pydantic_ai import (
    Agent,
    AgentRunResultEvent,
    BinaryContent,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelSettings,
    PartEndEvent,
    TextPart,
    ToolCallEvent,
    ToolResultEvent,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.settings import ThinkingLevel
from starlette.datastructures import Headers
from ua_parser import parse_user_agent

from agent_penny import user_data, user_data_server
from agent_penny.agent import create as agent_create
from agent_penny.auth.google import ExtendedGoogleOAuthProvider
from agent_penny.available_models import (
    AVAILABLE_MODELS_BY_PROVIDER,
    MODEL_ENV_VARS_BY_PROVIDER,
    get_context_window,
)
from agent_penny.chainlit_utils import get_user
from agent_penny.data import LocalDataLayer
from agent_penny.logging import InterceptHandler, json_log_sink
from agent_penny.settings import settings

logger.remove()
logger.add(json_log_sink)
logging.basicConfig(handlers=[InterceptHandler()], force=True)

logfire.configure(
    service_name=settings.OTEL_SERVICE_NAME,
    # Do not send traces to logfire by default
    send_to_logfire=settings.LOGFIRE_SEND_TO_LOGFIRE,
    metrics=False,
)
logfire.instrument_pydantic_ai()
logfire.instrument_httpx()
logfire.instrument_requests()
logfire.instrument_aiohttp_client()

google_auth_enabled = bool(settings.OAUTH_GOOGLE_CLIENT_ID)
audio_input_enabled = bool(settings.WHISPER_MODEL)
conversation_history_enabled = settings.CONVERSATION_HISTORY_ENABLED
telegram_bot_enabled = bool(settings.TELEGRAM_BOT_TOKEN)
scheduling_disabled = settings.SCHEDULING_DISABLED

user_data_server.mount()


@cl.on_app_startup
@logfire.instrument()
async def on_app_startup():
    logger.debug("App started")

    if audio_input_enabled:
        from agent_penny import audio

        assert cl_config.features.audio is not None

        cl_config.features.audio.enabled = True

        audio.startup()

    if telegram_bot_enabled:
        from agent_penny import telegram_bot

        telegram_bot.startup()

    if not scheduling_disabled:
        from agent_penny.capabilities import scheduling

        scheduling.startup()


if google_auth_enabled:
    logger.debug("Google mode")

    # Replace the OAuth providers with the ExtendedGoogleOAuthProvider
    oauth_providers.clear()
    oauth_providers.append(ExtendedGoogleOAuthProvider())

    @cl.oauth_callback
    async def oauth_callback(
        provider_id: str,
        token: str,
        raw_user_data: dict[str, str],
        default_user: cl.User,
        id_token: str | None = None,
    ) -> cl.User | None:
        with logger.contextualize(user_id=default_user.identifier):
            logger.debug("User logged in", provider_id=provider_id)
            return default_user

else:
    logger.debug("Standalone mode")

    @cl.header_auth_callback
    async def header_auth_callback(headers: Headers) -> cl.User | None:
        return cl.User(
            identifier=getpass.getuser(), metadata={"provider": "standalone"}
        )


@cl.set_starters
async def set_starters(user: cl.User | None):
    return [
        cl.Starter(
            label="📝 Daily Brief",
            message="Create a daily brief",
        ),
        cl.Starter(
            label="📅 Today's Calendar",
            message="What's on my calendar today?",
        ),
        cl.Starter(
            label="✉️ Mail Summary",
            message="Summarize the latest 10 e-mails.",
        ),
    ]


async def render_settings():
    user_settings = user_data.load_settings()
    user_model = user_settings.get("model") or settings.MODEL
    user_timezone = user_settings.get("timezone")

    model_inputs: list[InputWidget] = []

    available_models = [
        model
        for provider, key in MODEL_ENV_VARS_BY_PROVIDER.items()
        if os.environ.get(key)
        for model in AVAILABLE_MODELS_BY_PROVIDER.get(provider, ())
    ]

    if available_models:
        model_inputs.append(
            Select(
                id="model",
                label="Model",
                description="Select a configured model.",
                values=available_models,
                initial_value=user_model,
            )
        )

    model_inputs.append(
        TextInput(
            id="custom_model",
            label="Custom Model",
            description="Override the selection with a Pydantic AI model ID.",
            initial=None if user_model in available_models else user_model,
        )
    )

    model_tab = Tab("model", "Model", model_inputs)

    search_tab = Tab(
        "search",
        "Search",
        [
            Checkbox(
                id="duckduckgo_search_enabled",
                label="DuckDuckGo Search",
                description="Enable DuckDuckGo search.",
                initial=user_settings.get("duckduckgo_search_enabled") or False,
            ),
            TextInput(
                id="exa_api_key",
                label="Exa API Key",
                description="Enable Exa search with an API key.",
                initial=user_settings.get("exa_api_key"),
            ),
            TextInput(
                id="tavily_api_key",
                label="Tavily API Key",
                description="Enable Tavily search with an API key.",
                initial=user_settings.get("tavily_api_key"),
            ),
            TextInput(
                id="perplexity_api_key",
                label="Perplexity API Key",
                description="Enable Perplexity search with an API key.",
                initial=user_settings.get("perplexity_api_key"),
            ),
        ],
    )

    preferences_tab = Tab(
        "preferences",
        "Preferences",
        [
            Select(
                id="timezone",
                label="Timezone",
                description="Used for dates, times, and scheduling.",
                initial_value=user_timezone,
                values=sorted(zoneinfo.available_timezones()),
            )
        ],
    )

    await cl.ChatSettings([model_tab, search_tab, preferences_tab]).send()


if conversation_history_enabled:
    logger.warning("Conversation history is a work in progress")

    @cl.data_layer
    def get_data_layer():
        return LocalDataLayer()


async def prepare_chat():
    await render_settings()

    # Define a Reasoning Effort picker
    reasoning_mode = cl.Mode(
        id="reasoning",
        name="Reasoning",
        options=[
            cl.ModeOption(
                id="none",
                name="None",
                description="Skip model reasoning for the fastest, most direct replies.",
                icon="circle-off",
            ),
            cl.ModeOption(
                id="minimal",
                name="Minimal",
                description="Use a tiny amount of reasoning for simple tasks with low latency.",
                icon="circle-dashed",
            ),
            cl.ModeOption(
                id="low",
                name="Low",
                description="Use light reasoning for everyday questions and straightforward edits.",
                icon="circle",
            ),
            cl.ModeOption(
                id="medium",
                name="Medium",
                description="Balance speed and reasoning depth for most tasks.",
                icon="brain",
            ),
            cl.ModeOption(
                id="high",
                name="High",
                description="Spend more effort on complex problems, planning, and careful analysis.",
                icon="brain-cog",
            ),
            cl.ModeOption(
                id="xhigh",
                name="X-High",
                description="Use maximum reasoning for the hardest tasks where quality matters most.",
                icon="brain-circuit",
            ),
        ],
    )

    default_reasoning = (
        settings.THINKING
        if not isinstance(settings.THINKING, bool)
        else {True: "medium", False: "none"}[settings.THINKING]
    )

    if default_option := reasoning_mode.get_option_by_id(default_reasoning):
        default_option.default = True

    # Send modes to the UI
    await cl.context.emitter.set_modes([reasoning_mode])

    agent = agent_create()
    cl.user_session.set("agent", agent)


@cl.on_chat_start
@logfire.instrument()
async def on_chat_start():
    user = get_user()

    with logger.contextualize(user_id=user.identifier):
        logger.debug("Chat started")

        await prepare_chat()


if conversation_history_enabled:

    @cl.on_chat_resume
    @logfire.instrument()
    async def on_chat_resume(thread: ThreadDict):
        user = get_user()

        with logger.contextualize(user_id=user.identifier):
            logger.debug(
                "Chat resumed",
                thread={k: v for k, v in thread.items() if k in ["id", "name"]},
            )

            await prepare_chat()

            message_history: list[ModelMessage] = []

            for step in thread["steps"]:
                if step["type"] == "user_message":
                    message_history.append(
                        ModelRequest([UserPromptPart(content=step["output"])])
                    )
                elif step["type"] == "assistant_message":
                    message_history.append(ModelResponse([TextPart(step["output"])]))

            cl.user_session.set("message_history", message_history)


@cl.on_settings_update
@logfire.instrument()
async def on_settings_update(chat_settings: dict[str, Any]):
    user = get_user()

    with logger.contextualize(user_id=user.identifier):
        logger.debug("Settings updated", chat_settings=chat_settings)

        custom_model = chat_settings.pop("custom_model", None)
        if custom_model:
            chat_settings["model"] = custom_model

        # Remove keys with empty values
        empty_keys = [k for k, v in chat_settings.items() if not v]
        for key in empty_keys:
            del chat_settings[key]

        # TODO: Validate that chat settings match the user-setting structure
        user_data.save_settings(chat_settings)  # type: ignore[arg-type,ty:invalid-argument-type]

        # Custom model handling affects setting rendering
        # by setting the model to blank if a custom model is provided
        if custom_model:
            await render_settings()

        # Recreate the agent
        agent = agent_create()
        cl.user_session.set("agent", agent)


@logfire.instrument()
async def process_message(
    message: cl.Message,
    additional_instructions: list[str] | None = None,
):
    user = get_user()
    user_settings = user_data.load_settings()

    steps: dict[str, cl.Step] = {}

    with logger.contextualize(
        user_id=user.identifier, message_id=message.id, user_settings=user_settings
    ):
        try:
            logger.debug("Message received")

            agent: Agent = cl.user_session.get("agent")

            context_window = get_context_window(agent.model)

            message_history = cl.user_session.get("message_history", [])

            logger.trace(
                "Message received",
                message=message.to_dict(),
                message_history=message_history,
            )

            attachments = [
                BinaryContent(data=Path(e.path).read_bytes(), media_type=e.mime)
                for e in message.elements
                if e.path and e.mime
            ]

            user_prompt = (
                message.content if not attachments else [message.content, *attachments]
            )

            model_settings: ModelSettings = {}

            thinking_level: ThinkingLevel = (
                message.modes["reasoning"] if message.modes else settings.THINKING  # type: ignore[assignment]
            )  # type: ignore[ty:invalid-assignment]
            if thinking_level == "none":
                thinking_level = False

            model_settings["thinking"] = thinking_level

            async with agent.run_stream_events(
                user_prompt,  # type: ignore[arg-type]
                message_history=message_history,
                instructions=additional_instructions,
                metadata={"skill_name": message.command},
                model_settings=model_settings,
            ) as stream:
                async for event in stream:
                    logger.trace("Event received", event=event)

                    if isinstance(event, AgentRunResultEvent):
                        usage = event.result.response.usage
                        await cl.Message(
                            event.result.output,
                            elements=[
                                cl.CustomElement(
                                    name="TokenUsage",
                                    props={
                                        "total_tokens": usage.total_tokens,
                                        "context_window": context_window,
                                    },
                                )
                            ],
                        ).send()

                        cl.user_session.set(
                            "message_history", event.result.all_messages()
                        )

                    if isinstance(event, PartEndEvent):
                        if event.part.part_kind == "thinking":
                            async with cl.Step(
                                "Thinking", type="llm", id=event.part.id
                            ) as step:
                                step.output = event.part.content
                        elif event.part.part_kind == "text":
                            async with cl.Step(
                                "Text", type="llm", id=event.part.id
                            ) as step:
                                step.output = event.part.content

                    elif isinstance(event, ToolCallEvent):
                        step = cl.Step(
                            event.part.tool_name, type="tool", id=event.tool_call_id
                        )
                        step.input = {"input": event.part.args_as_dict()}

                        steps[event.tool_call_id] = step

                        await step.__aenter__()

                    elif isinstance(event, ToolResultEvent):
                        step = steps.pop(event.tool_call_id)

                        assert isinstance(event.part, ToolReturnPart)

                        if event.part.outcome == "success":
                            step.output = {"output": event.part.model_response_object()}
                        else:
                            step.is_error = True
                            step.output = {"error": event.part.model_response_object()}

                        await step.__aexit__(None, None, None)

        except Exception as e:
            for step in steps.values():
                await step.__aexit__(type(e), e, e.__traceback__)

            # TODO: Sanitize exceptions
            await cl.Message(f"⚠️ **Error**: {type(e).__name__}: {e}").send()
            raise


@cl.on_message
@logger.catch
@logfire.instrument()
async def on_message(message: cl.Message):
    await process_message(message)


if audio_input_enabled:
    from agent_penny.audio import StreamingTranscriber, text_to_speech

    @cl.on_audio_start
    @logfire.instrument()
    async def on_audio_start():
        user = get_user()

        with logger.contextualize(user_id=user.identifier):
            logger.debug("Audio started")

            # Firefox can't override the microphone's sample rate, so we have to adapt to the original sample rate
            user_agent_header = cl.context.session.environ["HTTP_USER_AGENT"]
            user_agent = parse_user_agent(user_agent_header)
            sample_rate = (
                16000 if not user_agent or user_agent.family != "Firefox" else 44000
            )

            cl.user_session.set("sample_rate", sample_rate)
            cl.user_session.set("transcriber", StreamingTranscriber(sample_rate))

            return True

    @logfire.instrument()
    async def speak(text: str):
        track_id = str(uuid4())
        sample_rate: int = cl.user_session.get("sample_rate", 16000)

        for sentence in text.splitlines():
            if sentence:
                speech = text_to_speech(sentence, sample_rate)
                await cl.context.emitter.send_audio_chunk(
                    cl.OutputAudioChunk(
                        mimeType="pcm16",
                        data=speech,
                        track=track_id,
                    )
                )

    @logfire.instrument()
    async def on_transcription(text: str) -> None:
        message = cl.Message(type="user_message", content=text)

        await message.send()
        await process_message(
            message,
            [
                "You are a conversational assistant responding to a user's speech input.",
                "Provide a conversational response that can be converted to speech.",
                "DO NOT use any formatting in your responses as they will be spoken to the user.",
            ],
        )

        message_history: list[ModelMessage] = cl.user_session.get("message_history", [])
        if message_history:
            last_message = message_history[-1]

            if last_message.kind == "response" and last_message.text:
                asyncio.create_task(speak(last_message.text))

    @cl.on_audio_chunk
    async def on_audio_chunk(chunk: cl.InputAudioChunk):
        user = get_user()

        with logger.contextualize(user_id=user.identifier):
            assert chunk.mimeType == "pcm16"

            transcriber: StreamingTranscriber = cl.user_session.get("transcriber")
            text = await transcriber.add_chunk(chunk.data)
            if text:
                await on_transcription(text)

    @cl.on_audio_end
    @logfire.instrument()
    async def on_audio_end():
        user = get_user()

        with logger.contextualize(user_id=user.identifier):
            logger.debug("Audio ended")

            transcriber: StreamingTranscriber = cl.user_session.get("transcriber")
            text = await transcriber.transcribe()
            if text:
                await on_transcription(text)
