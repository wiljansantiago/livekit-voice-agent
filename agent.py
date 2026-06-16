import os
import re
import random
import logging
import aiohttp
from datetime import datetime
from typing import Annotated

from dotenv import load_dotenv
from livekit.agents import (
    AutoSubscribe,
    JobContext,
    JobProcess,
    WorkerOptions,
    cli,
    llm,
    metrics,
    stt as stt_pkg,
)
from livekit.agents.pipeline import AgentCallContext, VoicePipelineAgent
from livekit.rtc import ParticipantKind
from livekit.plugins import openai, deepgram, elevenlabs, silero, turn_detector

import sixtydb


load_dotenv(dotenv_path=".env.local")
logger = logging.getLogger("voice-agent")

# Provider selection (env-var switch). All providers stay available; pick one
# at startup. STT: "deepgram" (default) | "60db".  TTS: "elevenlabs" (default) | "60db".
STT_PROVIDER = os.environ.get("STT_PROVIDER", "deepgram").strip().lower()
TTS_PROVIDER = os.environ.get("TTS_PROVIDER", "elevenlabs").strip().lower()
_SIXTYDB_ALIASES = {"60db", "sixtydb", "60-db"}


def _build_stt(participant: "ParticipantKind", vad) -> stt_pkg.STT:
    """Return the configured STT, wrapping batch providers with a VAD-driven
    StreamAdapter so they work in the streaming pipeline."""
    if STT_PROVIDER in _SIXTYDB_ALIASES:
        logger.info("using 60db STT")
        # 60db STT is batch/HTTP -> adapt to the streaming pipeline via VAD
        return stt_pkg.StreamAdapter(stt=sixtydb.STT(), vad=vad)

    # default: Deepgram (true streaming STT)
    dg_model = "nova-2-general"
    if participant == ParticipantKind.PARTICIPANT_KIND_SIP:
        # use a model optimized for telephony
        dg_model = "nova-2-phonecall"
    logger.info(f"using Deepgram STT ({dg_model})")
    return deepgram.STT(model=dg_model)


def _build_tts():
    """Return the configured TTS provider."""
    if TTS_PROVIDER in _SIXTYDB_ALIASES:
        logger.info("using 60db TTS")
        return sixtydb.TTS()

    logger.info("using ElevenLabs TTS")
    return elevenlabs.TTS()


class AssistantFnc(llm.FunctionContext):
    # the llm.ai_callable decorator marks this function as a tool available to the LLM
    # by default, it'll use the docstring as the function's description
    @llm.ai_callable()
    async def get_weather(
        self,
        # by using the Annotated type, arg description and type are available to the LLM
        location: Annotated[
            str, llm.TypeInfo(description="The location to get the weather for")
        ],
    ):
        """Called when the user asks about the weather. This function will return the weather for the given location."""
        # Clean the location string of special characters
        location = re.sub(r"[^a-zA-Z0-9]+", " ", location).strip()

        # When a function call is running, there are a couple of options to inform the user
        # that it might take awhile:
        # Option 1: you can use .say filler message immediately after the call is triggered
        # Option 2: you can prompt the agent to return a text response when it's making a function call
        agent = AgentCallContext.get_current().agent

        if (
            not agent.chat_ctx.messages
            or agent.chat_ctx.messages[-1].role != "assistant"
        ):
            # skip if assistant already said something
            filler_messages = [
                "Let me check the weather in {location} for you.",
                "Let me see what the weather is like in {location} right now.",
                # LLM will complete this sentence if it is added to the end of the chat context
                "The current weather in {location} is ",
            ]
            message = random.choice(filler_messages).format(location=location)
            logger.info(f"saying filler message: {message}")

            # NOTE: set add_to_chat_ctx=True will add the message to the end
            #   of the chat context of the function call for answer synthesis
            speech_handle = await agent.say(message, add_to_chat_ctx=True)  # noqa: F841

        logger.info(f"getting weather for {location}")
        url = f"https://wttr.in/{location}?format=%C+%t"
        weather_data = ""
        async with aiohttp.ClientSession() as session:
            async with session.get(url) as response:
                if response.status == 200:
                    weather_data = (f"The weather in {location} is {await response.text()}.")
                    logger.info(f"weather data: {weather_data}")
                else:
                    raise f"Failed to get weather data, status code: {response.status}"
                
        # (optional) To wait for the speech to finish before giving results of the function call
        # await speech_handle.join()
        return weather_data
    
    @llm.ai_callable()
    def get_time(self):
        """called to retrieve the current local time"""
        return datetime.now().strftime("%H:%M:%S")


def prewarm(proc: JobProcess):
    proc.userdata["vad"] = silero.VAD.load()


async def entrypoint(ctx: JobContext):
    initial_ctx = llm.ChatContext().append(
        role="system",
        text=(
            "You are a voice assistant created by LiveKit. Your interface with users will be voice. "
            "You should use short and concise responses, and avoiding usage of unpronouncable punctuation. "
            "You were created as a demo to showcase the capabilities of LiveKit's agents framework."
        ),
    )

    logger.info(f"connecting to room {ctx.room.name}")
    await ctx.connect(auto_subscribe=AutoSubscribe.AUDIO_ONLY)

    # Wait for the first participant to connect
    participant = await ctx.wait_for_participant()
    logger.info(f"starting voice assistant for participant {participant.identity}")
    logger.info(f"participant.name: {participant.name}")
    logger.info(f"participant.attributes: {participant.attributes}")

    # Providers are selected via STT_PROVIDER / TTS_PROVIDER env vars.
    # Built-in: Deepgram STT, OpenAI LLM, ElevenLabs TTS. 60db is available as a
    # drop-in STT and/or TTS provider (see the sixtydb package).
    # Other providers exist like Cerebras, Cartesia, Groq, Play.ht, Rime, and more
    # https://docs.livekit.io/agents/plugins
    vad = ctx.proc.userdata["vad"]
    agent = VoicePipelineAgent(
        vad=vad,
        stt=_build_stt(participant.kind, vad),
        llm=openai.LLM(model="gpt-4o-mini"),
        tts=_build_tts(),
        turn_detector=turn_detector.EOUModel(),
        # minimum delay for endpointing, used when turn detector believes the user is done with their turn
        min_endpointing_delay=0.5,
        # maximum delay for endpointing, used when turn detector does not believe the user is done with their turn
        max_endpointing_delay=5.0,
        chat_ctx=initial_ctx,
        fnc_ctx=AssistantFnc(),
    )

    usage_collector = metrics.UsageCollector()

    @agent.on("metrics_collected")
    def on_metrics_collected(agent_metrics: metrics.AgentMetrics):
        metrics.log_metrics(agent_metrics)
        usage_collector.collect(agent_metrics)

    async def log_usage():
        summary = usage_collector.get_summary()
        logger.info(f"Summary Usage: {summary}")

    # At shutdown, generate and log the summary from the usage collector
    ctx.add_shutdown_callback(log_usage)

    agent.start(ctx.room, participant)

    # The agent greeting when the user joins
    await agent.say("Hey, how can I help you today?", allow_interruptions=True)


if __name__ == "__main__":
    cli.run_app(
        WorkerOptions(
            entrypoint_fnc=entrypoint,
            prewarm_fnc=prewarm,
            agent_name="inbound-agent",
        ),
    )
